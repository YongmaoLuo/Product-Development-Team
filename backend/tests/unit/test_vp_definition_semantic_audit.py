"""``full_ci`` 判据的**语义**审计（2026-12-14）。

背景
====

2026-11-09（VP-025）在 ``verification_plan_delta.vp_definition_gaps`` 里加过
一条**名字匹配**规则：``expected_result`` 点名的每个 ``*.sh`` / ``*.py``
脚本名，必须出现在 ``ci_entry`` 的脚本集合里。

它是**代理指标** —— 比的是名字，不是"入口真的在跑哪件事"：

* **误报**：入口经 ``exec`` / ``source`` 把活儿转交给另一个脚本时，那个脚本
  的名字**不在** ``ci_entry`` 里，转交却是真的。VP-013 就是这么被拦的：
  ``ci_entry`` 是 ``bash scripts/ci_gate.sh``，而 ``scripts/ci_gate.sh``
  的正文第 24-25 行就是 ``exec bash "${SCRIPT_DIR}/ci_gha.sh" "$@"``。
* **漏报**：同名空脚本、验收文本压根不写脚本名、或者只用注释提一句。

2026-12-14 用户裁定：**删掉名字匹配，改成读脚本正文的语义审计**。

本文件钉住的契约
================

1. **委托链抓取**：入口脚本沿 ``exec`` / ``source`` 的委托链往下跟 1-2 跳，
   每个脚本的正文都带行号回来（``file:line`` 引用要靠它）；读不到的文件
   **跳过**而不是报错；超限时**截断**并注明。
2. **判定口径**：只有**明确** ``consistent: false`` **且**带至少一条
   ``file:line`` 引用才产出 gap。``true`` / ``null`` / ``false`` 但没引用 /
   调用异常 —— 一律 **fail-open**（不拦）。
3. **调用形状**：``query_json`` 必须带 ``scene="vp_definition_audit"`` 与
   ``system_instruction=VP_DEFINITION_CI_AUDIT_SYSTEM_PROMPT``。
4. **接线**：审计判 false 且带引用时，那条验证点走**与形式缺口完全相同**的
   BLOCKED 路径（同一个 signal、同一个 failure_class）；其余情况继续原派发
   路径。

**不调真 provider**：所有用例都用 fake coding tool 捕获调用。
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest


_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))


from prompts import VP_DEFINITION_CI_AUDIT_SYSTEM_PROMPT
from verification_plan_delta import (
    VP_DEFINITION_GAP_CODE_CI_ENTRY_SEMANTIC_MISMATCH,
)


@pytest.fixture(autouse=True)
def _clear_audit_cache():
    """审计缓存是**进程级**的 —— 每个用例开始前清空。

    缓存键是「判据文本 + 脚本正文」，而每个用例都在自己的 ``tmp_path`` 里
    造同一批脚本：正文一样，键就一样。不清缓存的话，后一个用例会拿到前
    一个用例的结论 —— 一个用例的 provider 调用变成零次，测试却还是绿的。
    """
    import vp_definition_audit

    vp_definition_audit._AUDIT_CACHE.clear()
    yield
    vp_definition_audit._AUDIT_CACHE.clear()


# ---------------------------------------------------------------------------
# Fake provider — 捕获调用，不打网络
# ---------------------------------------------------------------------------


class _FakeCodingTool:
    """一个只记账的 coding tool。

    它**不会**真的去问任何 provider：``query_json`` 把参数记下来，返回
    预先摆好的答案。
    """

    def __init__(self, answer: Any = None, raises: Optional[Exception] = None):
        self.answer = answer
        self.raises = raises
        self.calls: List[Dict[str, Any]] = []

    def query_json(self, prompt: str, system_instruction: Optional[str] = None,
                   **kwargs: Any) -> Dict[str, Any]:
        self.calls.append({
            "prompt": prompt,
            "system_instruction": system_instruction,
            "kwargs": dict(kwargs),
        })
        if self.raises is not None:
            raise self.raises
        return self.answer

    @property
    def scene(self) -> Optional[str]:
        return self.calls[-1]["kwargs"].get("scene") if self.calls else None


# ---------------------------------------------------------------------------
# 委托链抓取
# ---------------------------------------------------------------------------


def _write(root: Path, relative: str, text: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_the_delegation_chain_is_followed(tmp_path: Path) -> None:
    """入口 ``ci_gate.sh`` 转交给 ``ci_gha.sh`` —— 两个都要回来。

    这就是 VP-013 的形状：``ci_entry`` 里只看得见 ``ci_gate.sh``，而验收
    文本点名的是 ``ci_gha.sh``。审计要能**顺着委托链**找到它，读的才是
    "入口到底在跑什么"。
    """
    from vp_definition_audit import collect_ci_entry_scripts

    _write(tmp_path, "scripts/ci_gate.sh", (
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        "\n"
        'SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"\n'
        "\n"
        'exec bash "${SCRIPT_DIR}/ci_gha.sh" "$@"\n'
    ))
    _write(tmp_path, "scripts/ci_gha.sh", (
        "#!/usr/bin/env bash\n"
        "echo dispatching the workflow\n"
    ))

    scripts = collect_ci_entry_scripts(tmp_path, "bash scripts/ci_gate.sh")

    paths = [entry["path"] for entry in scripts]
    assert paths == ["scripts/ci_gate.sh", "scripts/ci_gha.sh"], (
        f"the delegation chain must be followed; got {paths!r}"
    )

    gate = scripts[0]
    assert gate["text_lines"][-1] == {
        "line": 6,
        "text": 'exec bash "${SCRIPT_DIR}/ci_gha.sh" "$@"',
    }, (
        "the delegation line must be readable **with its line number** — "
        f"the audit has to cite file:line; got {gate['text_lines'][-1]!r}"
    )
    assert all(
        isinstance(line["line"], int) and line["line"] >= 1
        for line in gate["text_lines"]
    ), f"every line must carry its number; got {gate['text_lines']!r}"


def test_source_and_plain_bash_delegations_are_followed(tmp_path: Path) -> None:
    """``source`` 与同目录相对路径的 ``bash`` 也算转交。"""
    from vp_definition_audit import collect_ci_entry_scripts

    _write(tmp_path, "scripts/entry.sh", (
        "#!/usr/bin/env bash\n"
        'source "$(dirname "$0")/lib.sh"\n'
        "bash ./helper.sh\n"
    ))
    _write(tmp_path, "scripts/lib.sh", "#!/usr/bin/env bash\ntrue\n")
    _write(tmp_path, "scripts/helper.sh", "#!/usr/bin/env bash\ntrue\n")

    paths = [
        entry["path"]
        for entry in collect_ci_entry_scripts(tmp_path, "bash scripts/entry.sh")
    ]

    assert paths == [
        "scripts/entry.sh", "scripts/lib.sh", "scripts/helper.sh",
    ], f"every delegation form must be followed; got {paths!r}"


def test_a_missing_script_is_skipped_not_raised(tmp_path: Path) -> None:
    """文件不存在 —— 跳过，不报错。

    读不到只说明"这一条引用我们看不到"，不说明判据有问题。抛异常会把
    一次判据检查变成一次崩溃。
    """
    from vp_definition_audit import (
        collect_ci_entry_script_chain,
        collect_ci_entry_scripts,
    )

    _write(tmp_path, "scripts/entry.sh", (
        "#!/usr/bin/env bash\n"
        "bash scripts/does_not_exist.sh\n"
    ))

    chain = collect_ci_entry_script_chain(tmp_path, "bash scripts/entry.sh")

    assert [entry["path"] for entry in chain["scripts"]] == [
        "scripts/entry.sh",
    ], f"only the readable script comes back; got {chain['scripts']!r}"
    assert chain["missing"] == ["scripts/does_not_exist.sh"], (
        f"the unreadable reference must be recorded, not hidden; got "
        f"{chain['missing']!r}"
    )
    assert collect_ci_entry_scripts(tmp_path, "bash scripts/nope.sh") == []


def test_the_char_budget_truncates_and_says_so(tmp_path: Path) -> None:
    """正文超过预算 —— 截断，并**注明**截断了。

    截断必须被看见：模型不知道正文被截断，就会把"我没看到"当成"那里没有"
    —— 于是它会对着半截脚本下结论。
    """
    from vp_definition_audit import collect_ci_entry_script_chain

    _write(tmp_path, "scripts/big.sh", "x" * 5_000 + "\n" + "y" * 5_000)

    chain = collect_ci_entry_script_chain(
        tmp_path, "bash scripts/big.sh", max_chars=100,
    )

    assert chain["truncated"] is True, (
        f"a truncated collection must say so; got {chain['truncated']!r}"
    )
    assert chain["scripts"][0]["truncated"] is True
    assert chain["scripts"][0]["text_lines"][-1]["line"] == 1


def test_the_file_budget_stops_the_walk(tmp_path: Path) -> None:
    """文件数上限 —— 到顶就不再往下跟（宽度的闸）。"""
    from vp_definition_audit import collect_ci_entry_script_chain

    _write(tmp_path, "scripts/entry.sh", (
        "#!/usr/bin/env bash\n"
        "bash scripts/a.sh\n"
        "bash scripts/b.sh\n"
        "bash scripts/c.sh\n"
    ))
    for name in ("a", "b", "c"):
        _write(tmp_path, f"scripts/{name}.sh", "#!/usr/bin/env bash\ntrue\n")

    chain = collect_ci_entry_script_chain(
        tmp_path, "bash scripts/entry.sh", max_files=2,
    )

    assert len(chain["scripts"]) == 2, (
        f"the file budget must bound the collection; got "
        f"{[entry['path'] for entry in chain['scripts']]!r}"
    )
    assert chain["dropped"] >= 1, (
        "the references that were dropped must be counted, not silently lost"
    )


def test_the_hop_budget_bounds_the_depth(tmp_path: Path) -> None:
    """跳数上限 —— 链再深也不追（深度的闸）。"""
    from vp_definition_audit import collect_ci_entry_scripts

    _write(tmp_path, "scripts/l0.sh", "#!/usr/bin/env bash\nbash scripts/l1.sh\n")
    _write(tmp_path, "scripts/l1.sh", "#!/usr/bin/env bash\nbash scripts/l2.sh\n")
    _write(tmp_path, "scripts/l2.sh", "#!/usr/bin/env bash\nbash scripts/l3.sh\n")
    _write(tmp_path, "scripts/l3.sh", "#!/usr/bin/env bash\ntrue\n")

    paths = [
        entry["path"]
        for entry in collect_ci_entry_scripts(tmp_path, "bash scripts/l0.sh")
    ]

    assert paths == ["scripts/l0.sh", "scripts/l1.sh", "scripts/l2.sh"], (
        f"the hop budget must bound the depth; got {paths!r}"
    )


# ---------------------------------------------------------------------------
# 判定口径
# ---------------------------------------------------------------------------


def _vp(**over: Any) -> Dict[str, Any]:
    vp = {
        "id": "VP-013",
        "title": "整仓门禁",
        "verification_method": "full_ci",
        "ci_entry": "bash scripts/ci_gate.sh",
        "expected_result": "转交 scripts/ci_gha.sh 后整仓门禁全绿",
    }
    vp.update(over)
    return vp


def _project(tmp_path: Path) -> Path:
    project = tmp_path / "project"
    project.mkdir(exist_ok=True)
    _write(project, "scripts/ci_gate.sh", (
        "#!/usr/bin/env bash\n"
        'exec bash "${SCRIPT_DIR}/ci_gha.sh" "$@"\n'
    ))
    _write(project, "scripts/ci_gha.sh", "#!/usr/bin/env bash\necho ok\n")
    return project


def test_a_consistent_verdict_produces_no_gap(tmp_path: Path) -> None:
    """判 ``true`` —— 没有 gap。"""
    from vp_definition_audit import audit_full_ci_definition, audit_gap

    tool = _FakeCodingTool({"consistent": True, "reason": "入口在跑门禁"})
    result = audit_full_ci_definition(_vp(), _project(tmp_path), tool)

    assert result == {"consistent": True, "reason": "入口在跑门禁"}
    assert audit_gap(result) is None, (
        f"a consistent criterion must not be blocked; got {audit_gap(result)!r}"
    )


def test_a_false_verdict_with_a_citation_produces_the_gap(tmp_path: Path) -> None:
    """判 ``false`` 且带 ``file:line`` —— 产出 gap，code 是语义那一条。"""
    from vp_definition_audit import audit_full_ci_definition, audit_gap

    tool = _FakeCodingTool({
        "consistent": False,
        "reason": "入口只转交，没有跑验收文本说的那件事",
        "citations": ["scripts/ci_gate.sh:2"],
    })
    result = audit_full_ci_definition(_vp(), _project(tmp_path), tool)

    gap = audit_gap(result)

    assert gap is not None, "a false verdict with a citation must be a gap"
    assert gap.startswith(
        f"{VP_DEFINITION_GAP_CODE_CI_ENTRY_SEMANTIC_MISMATCH}: "
    ), f"the gap must carry its own code; got {gap!r}"
    assert "scripts/ci_gate.sh:2" in gap, (
        f"the gap must carry the citation; got {gap!r}"
    )


def test_a_false_verdict_without_a_citation_produces_no_gap(tmp_path: Path) -> None:
    """判 ``false`` 但**给不出引用** —— 不拦。

    没有引用的 ``false`` 只是一句意见：拦一条好判据的代价（丢一条证据）
    比放过一条坏判据的代价（少一条告警）大得多。
    """
    from vp_definition_audit import audit_full_ci_definition, audit_gap

    tool = _FakeCodingTool({
        "consistent": False,
        "reason": "看起来没在跑",
        "citations": [],
    })
    result = audit_full_ci_definition(_vp(), _project(tmp_path), tool)

    assert audit_gap(result) is None, (
        f"a false verdict without a citation must not block; got "
        f"{audit_gap(result)!r}"
    )


def test_a_null_verdict_produces_no_gap(tmp_path: Path) -> None:
    """判 ``null``（拿不准）—— 不拦。"""
    from vp_definition_audit import audit_full_ci_definition, audit_gap

    tool = _FakeCodingTool({
        "consistent": None, "reason": "正文被截断，看不出来",
    })
    result = audit_full_ci_definition(_vp(), _project(tmp_path), tool)

    assert audit_gap(result) is None, (
        f"an inconclusive verdict must not block; got {audit_gap(result)!r}"
    )


def test_a_failing_provider_call_produces_no_gap(tmp_path: Path) -> None:
    """provider 抛异常 —— 不拦，也不往上抛。"""
    from vp_definition_audit import audit_full_ci_definition, audit_gap

    tool = _FakeCodingTool(raises=RuntimeError("provider is down"))
    result = audit_full_ci_definition(_vp(), _project(tmp_path), tool)

    assert result is None, (
        f"a failing provider call must be swallowed; got {result!r}"
    )
    assert audit_gap(result) is None


def test_a_malformed_provider_answer_produces_no_gap(tmp_path: Path) -> None:
    """返回不是 dict / 缺 ``consistent`` —— 不拦。"""
    from vp_definition_audit import audit_full_ci_definition, audit_gap

    for answer in ("not a dict", {"reason": "没有判定字段"}, {"results": []}):
        tool = _FakeCodingTool(answer)
        result = audit_full_ci_definition(_vp(), _project(tmp_path), tool)

        assert result is None, (
            f"the malformed answer {answer!r} must not become a verdict; got "
            f"{result!r}"
        )
        assert audit_gap(result) is None


def test_a_non_full_ci_verification_point_is_not_audited(tmp_path: Path) -> None:
    """不是 ``full_ci`` —— **不调用** provider。

    不是所有验证点都有"入口脚本"可言；每次分派都白花一次 provider 调用
    是纯浪费。
    """
    from vp_definition_audit import audit_full_ci_definition

    tool = _FakeCodingTool({"consistent": False, "citations": ["x.py:1"]})
    result = audit_full_ci_definition(
        _vp(verification_method="api_test", request={}), _project(tmp_path), tool,
    )

    assert result is None
    assert tool.calls == [], (
        f"a non-full_ci point must not cost a provider call; got {tool.calls!r}"
    )


# ---------------------------------------------------------------------------
# 调用形状
# ---------------------------------------------------------------------------


def test_the_audit_call_carries_its_scene_and_prompt(tmp_path: Path) -> None:
    """``query_json`` 必须带 scene 与 system_instruction。"""
    from vp_definition_audit import audit_full_ci_definition

    tool = _FakeCodingTool({"consistent": True})
    audit_full_ci_definition(_vp(), _project(tmp_path), tool)

    assert len(tool.calls) == 1, f"exactly one call; got {tool.calls!r}"
    call = tool.calls[0]
    assert call["system_instruction"] == VP_DEFINITION_CI_AUDIT_SYSTEM_PROMPT, (
        "the audit must run under its own system prompt — a different one "
        "would ask the model a different question"
    )
    assert call["kwargs"].get("scene") == "vp_definition_audit", (
        f"the audit must route to its own scene (low tier); got "
        f"{call['kwargs'].get('scene')!r}"
    )


def test_the_prompt_carries_the_entry_and_the_script_bodies(tmp_path: Path) -> None:
    """提示词里必须有入口、正文与行号 —— 引用要靠它。"""
    from vp_definition_audit import audit_full_ci_definition

    tool = _FakeCodingTool({"consistent": True})
    audit_full_ci_definition(_vp(), _project(tmp_path), tool)

    payload = json.loads(tool.calls[0]["prompt"])
    point = payload["verification_points"][0]

    assert point["ci_entry"] == "bash scripts/ci_gate.sh"
    assert point["expected_result"] == _vp()["expected_result"]
    paths = [entry["path"] for entry in point["scripts"]]
    assert "scripts/ci_gate.sh" in paths, (
        f"the entry script must be in the payload; got {paths!r}"
    )
    assert "scripts/ci_gha.sh" in paths, (
        f"the delegated script must be in the payload; got {paths!r}"
    )
    assert all(
        "line" in line and "text" in line
        for entry in point["scripts"]
        for line in entry["text_lines"]
    ), "every line must carry its number and its text"


def test_the_same_criterion_is_audited_once(tmp_path: Path) -> None:
    """同一条判据重审 —— 不再打第二次 provider。

    缓存键把**脚本正文**也算进去，所以脚本改了缓存自然失效 —— 拿旧结论
    判新脚本是最糟的一种缓存。
    """
    from vp_definition_audit import audit_full_ci_definition

    project = _project(tmp_path)
    tool = _FakeCodingTool({"consistent": True})

    audit_full_ci_definition(_vp(), project, tool)
    audit_full_ci_definition(_vp(), project, tool)

    assert len(tool.calls) == 1, (
        f"the same criterion must not be audited twice; got {tool.calls!r}"
    )

    _write(project, "scripts/ci_gha.sh", "#!/usr/bin/env bash\necho changed\n")
    audit_full_ci_definition(_vp(), project, tool)

    assert len(tool.calls) == 2, (
        f"a changed script must invalidate the cache; got {tool.calls!r}"
    )


# ---------------------------------------------------------------------------
# 接线：分派路径
# ---------------------------------------------------------------------------


def _make_agent(tmp_path: Path, tool: _FakeCodingTool):
    """一个装着假 provider 的真 agent（生产路径）。"""
    from verification_agent import VerificationAgent

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir(exist_ok=True)
    project_dir = tmp_path / "project"
    (project_dir / "scripts").mkdir(parents=True, exist_ok=True)
    _write(project_dir, "scripts/ci_gate.sh", (
        "#!/usr/bin/env bash\n"
        'exec bash "${SCRIPT_DIR}/ci_gha.sh" "$@"\n'
    ))
    _write(project_dir, "scripts/ci_gha.sh", "#!/usr/bin/env bash\necho ok\n")

    agent = VerificationAgent(
        plan_dir=plan_dir,
        project_dir=project_dir,
        coding_tool=tool,
    )
    plan = {
        "verification_points": [{
            "id": "VP-013",
            "title": "整仓门禁",
            "verification_method": "full_ci",
            "ci_entry": "bash scripts/ci_gate.sh",
            "expected_result": "转交 scripts/ci_gha.sh 后整仓门禁全绿",
        }],
    }
    (plan_dir / "verification_plan.json").write_text(
        json.dumps(plan, ensure_ascii=False), encoding="utf-8",
    )
    return agent


def _runner(agent, vp: dict):
    """这一轮自己的分派入口（生产路径）。"""
    executor = agent._build_verification_executor(
        {"verification_points": [vp]},
    )
    return executor.sub_agent_runner


def _vp_node() -> dict:
    """执行器 schema 的那条（``method`` 而不是 ``verification_method``）。"""
    return {
        "id": "VP-013",
        "method": "full_ci",
        "title": "整仓门禁",
        "expected_result": "转交 scripts/ci_gha.sh 后整仓门禁全绿",
        "ci_entry": "bash scripts/ci_gate.sh",
    }


def _stub_execution(agent) -> List[str]:
    """把**真正执行**判据的那一段换成记录器。

    ``full_ci`` 由框架自己跑（``_run_full_ci_vp``），``code_review`` 走子
    agent（``_run_single_vp_async``）之后还要过一遍证据核对
    （``_apply_evidence_check``）。本文件要测的是**审计的接线**，不是执行
    本身 —— 所以这三段都换成记录器：判据**派发了没有**才是这里的问题。
    """
    spawned: List[str] = []

    def _fake_full_ci(vp: dict) -> dict:
        # ``_run_full_ci_vp`` 是**同步**的（框架自己跑门禁，读退出码）。
        spawned.append(str(vp.get("id")))
        return {
            "id": vp.get("id"), "status": "PASSED", "reasons": [],
            "evidence": {},
        }

    async def _fake_sub_agent(vp: dict) -> dict:
        spawned.append(str(vp.get("id")))
        return {
            "id": vp.get("id"), "status": "PASSED", "reasons": [],
            "evidence": {},
        }

    agent._run_full_ci_vp = _fake_full_ci
    agent._run_single_vp_async = _fake_sub_agent
    agent._apply_evidence_check = lambda vp, result: result
    return spawned


def test_a_false_verdict_blocks_the_dispatch(tmp_path: Path) -> None:
    """审计判 false 且带引用 —— 那条验证点走 BLOCKED。

    走的是**与形式缺口完全相同**的路：同一个 signal、同一个
    ``criterion_defect`` 分类、同一句"请由计划属主重新表达这条验证点"。
    """
    from verification_agent import VP_DEFINITION_MISSING_SIGNAL

    tool = _FakeCodingTool({
        "consistent": False,
        "reason": "入口只转交，没有跑验收文本说的那件事",
        "citations": ["scripts/ci_gate.sh:2"],
    })
    agent = _make_agent(tmp_path, tool)
    spawned = _stub_execution(agent)

    verdict = asyncio.run(_runner(agent, _vp_node())(_vp_node()))

    assert verdict["status"] == "BLOCKED", (
        f"an inconsistent criterion must be blocked; got {verdict!r}"
    )
    assert verdict["evidence"]["signal"] == VP_DEFINITION_MISSING_SIGNAL, (
        f"it must carry the same signal as a formal gap; got {verdict!r}"
    )
    assert verdict["failure_class"] == "criterion_defect", (
        f"it must be classified as a criterion defect; got {verdict!r}"
    )
    assert any(
        VP_DEFINITION_GAP_CODE_CI_ENTRY_SEMANTIC_MISMATCH in gap
        for gap in verdict["evidence"]["gaps"]
    ), f"the gap must carry the semantic code; got {verdict['evidence']!r}"
    assert spawned == [], (
        f"a blocked point must not be dispatched; got {spawned!r}"
    )


def test_an_inconclusive_audit_lets_the_dispatch_through(tmp_path: Path) -> None:
    """审计判不出来 —— 正常派发。

    fail-open 是这条审计的全部意义：它自己坏了、被限流了、拿不准了，都
    不该把一条好判据变成 BLOCKED。
    """
    tool = _FakeCodingTool({"consistent": None, "reason": "拿不准"})
    agent = _make_agent(tmp_path, tool)
    spawned = _stub_execution(agent)

    verdict = asyncio.run(_runner(agent, _vp_node())(_vp_node()))

    assert verdict["status"] == "PASSED", (
        f"an inconclusive audit must not block; got {verdict!r}"
    )
    assert spawned == ["VP-013"], (
        f"the point must still be dispatched; got {spawned!r}"
    )


def test_a_failing_audit_lets_the_dispatch_through(tmp_path: Path) -> None:
    """provider 抛异常 —— 正常派发。"""
    tool = _FakeCodingTool(raises=RuntimeError("provider is down"))
    agent = _make_agent(tmp_path, tool)
    spawned = _stub_execution(agent)

    verdict = asyncio.run(_runner(agent, _vp_node())(_vp_node()))

    assert verdict["status"] == "PASSED", (
        f"a failing audit must not block; got {verdict!r}"
    )
    assert spawned == ["VP-013"]


def test_a_non_full_ci_point_is_never_audited_on_the_dispatch_path(
    tmp_path: Path,
) -> None:
    """不是 ``full_ci`` 的验证点 —— 分派路径上一次 provider 都不打。"""
    tool = _FakeCodingTool({"consistent": False, "citations": ["x.py:1"]})
    agent = _make_agent(tmp_path, tool)
    spawned = _stub_execution(agent)

    node = _vp_node()
    node["method"] = "code_review"
    plan = {
        "verification_points": [{
            "id": "VP-013",
            "title": "整仓门禁",
            "verification_method": "code_review",
        }],
    }
    (agent.plan_dir / "verification_plan.json").write_text(
        json.dumps(plan, ensure_ascii=False), encoding="utf-8",
    )

    verdict = asyncio.run(_runner(agent, node)(node))

    assert verdict["status"] == "PASSED", f"got {verdict!r}"
    assert tool.calls == [], (
        f"a code_review point must not cost a provider call; got {tool.calls!r}"
    )
    assert spawned == ["VP-013"]
