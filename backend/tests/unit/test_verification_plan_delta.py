"""验证计划**增量**评估（每轮增减 VP）的单元测试。

（2026-09-16）：

* 每次验证开始前重新评估 VP 方案是否合理，需要增减就增减；
* 新增/废弃只需要日志记录，不要人工审批；
* **绝不允许修改已有 VP**（会因指纹失效作废已挣到的结论）；
* 数量不设上限，以现实为准。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest


_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))


def _plan(*vps):
    return {"verification_points": list(vps)}


def _vp(vp_id, title="t", **extra):
    vp = {
        "id": vp_id,
        "title": title,
        "verification_method": "automated_test",
        "test_command": f"pytest tests/{vp_id}.py",
        "related_prd_criteria": "验收标准 1",
        "verification_phase": 1,
    }
    vp.update(extra)
    return vp


# ---------------------------------------------------------------------------
# 输入采集
# ---------------------------------------------------------------------------

def test_collect_new_tasks_returns_only_unseen(tmp_path: Path) -> None:
    from verification_plan_delta import collect_new_tasks
    (tmp_path / "tasks.json").write_text(json.dumps({
        "tasks": [
            {"id": "1", "title": "原始任务"},
            {"id": "repair-r1-01", "title": "修复：补 VP-009 覆盖"},
        ],
    }, ensure_ascii=False), encoding="utf-8")

    fresh, all_ids = collect_new_tasks(tmp_path, ["1"])
    assert [t["id"] for t in fresh] == ["repair-r1-01"]
    assert all_ids == ["1", "repair-r1-01"]


def test_collect_new_tasks_tolerates_missing_file(tmp_path: Path) -> None:
    from verification_plan_delta import collect_new_tasks
    assert collect_new_tasks(tmp_path, []) == ([], [])


def test_collect_acceptance_reads_prd(tmp_path: Path) -> None:
    from verification_plan_delta import collect_acceptance
    (tmp_path / "prd.json").write_text(json.dumps({
        "acceptance": [
            "AC-1: 9/3 14:09 盘整信号 marker 必须发出",
            {"criteria": "AC-2: 9/2 三个 spurious 不被发出"},
        ],
    }, ensure_ascii=False), encoding="utf-8")
    out = collect_acceptance(tmp_path)
    assert len(out) == 2
    assert "AC-1" in out[0]


def test_next_vp_id_avoids_collisions() -> None:
    from verification_plan_delta import next_vp_id
    assert next_vp_id(_plan(_vp("VP-001"), _vp("VP-030"))) == "VP-031"
    assert next_vp_id(_plan()) == "VP-001"


# ---------------------------------------------------------------------------
# 硬约束：不允许修改已有 VP
# ---------------------------------------------------------------------------

def test_add_reusing_existing_id_is_rejected() -> None:
    from verification_plan_delta import parse_delta_payload
    plan = _plan(_vp("VP-001"))
    delta = parse_delta_payload({
        "add": [{
            "id": "VP-001",                      # ← 复用已有 id = 改已有 VP
            "title": "换个说法",
            "reason": "我觉得断言应该更严",
            "test_command": "pytest tests/other.py",
        }],
    }, plan)
    assert delta.added == []
    assert delta.rejected_modifications
    assert "VP-001" in delta.rejected_modifications[0]["id"]


def test_add_without_reason_is_rejected() -> None:
    from verification_plan_delta import parse_delta_payload
    delta = parse_delta_payload({
        "add": [{"title": "顺手加一条", "test_command": "pytest tests/x.py"}],
    }, _plan(_vp("VP-001")))
    assert delta.added == []
    assert delta.rejected_additions
    assert "reason" in delta.rejected_additions[0]["why"]


def test_add_with_reason_is_accepted() -> None:
    from verification_plan_delta import parse_delta_payload
    delta = parse_delta_payload({
        "add": [{
            "title": "修复任务 repair-r1-01 引入的新行为验收",
            "related_prd_criteria": "repair-r1-01",
            "reason": "本轮新增了该任务，当前没有任何 VP 覆盖它",
            "test_command": "pytest tests/test_new.py -k test_new",
        }],
    }, _plan(_vp("VP-001")))
    assert len(delta.added) == 1


# ---------------------------------------------------------------------------
# 废弃
# ---------------------------------------------------------------------------

def test_obsolete_marks_without_deleting() -> None:
    from verification_plan_delta import apply_delta, parse_delta_payload
    plan = _plan(_vp("VP-001"), _vp("VP-002"))
    delta = parse_delta_payload(
        {"obsolete": [{"id": "VP-002", "reason": "该功能已从计划范围移除"}]},
        plan,
    )
    summary = apply_delta(plan, delta, round_number=3)

    assert summary["obsoleted"] == [
        {"id": "VP-002", "reason": "该功能已从计划范围移除"}
    ]
    # 标记而非删除 —— 审计要用
    assert len(plan["verification_points"]) == 2
    vp2 = plan["verification_points"][1]
    assert vp2["obsolete"] is True
    assert vp2["obsolete_reason"] == "该功能已从计划范围移除"
    assert vp2["obsoleted_round"] == 3


def test_obsolete_unknown_id_is_rejected() -> None:
    from verification_plan_delta import parse_delta_payload
    delta = parse_delta_payload(
        {"obsolete": [{"id": "VP-999", "reason": "x"}]}, _plan(_vp("VP-001")),
    )
    assert delta.obsoleted == []
    assert delta.rejected_obsoletes


def test_obsolete_missing_reason_is_rejected() -> None:
    from verification_plan_delta import parse_delta_payload
    delta = parse_delta_payload(
        {"obsolete": [{"id": "VP-001"}]}, _plan(_vp("VP-001")),
    )
    assert delta.obsoleted == []
    assert delta.rejected_obsoletes


def test_obsolete_is_idempotent() -> None:
    from verification_plan_delta import parse_delta_payload
    plan = _plan(_vp("VP-001", obsolete=True))
    delta = parse_delta_payload(
        {"obsolete": [{"id": "VP-001", "reason": "again"}]}, plan,
    )
    assert delta.obsoleted == []


# ---------------------------------------------------------------------------
# 应用：新增 VP 的形态
# ---------------------------------------------------------------------------

def test_applied_vps_land_in_phase_one_with_audit_fields() -> None:
    from verification_plan_delta import apply_delta, parse_delta_payload
    from verification_phases import PHASE_CORE
    plan = _plan(_vp("VP-001"))
    delta = parse_delta_payload({
        "add": [{
            "title": "新行为验收", "reason": "repair-r1-02 引入",
            "verification_method": "code_review",
            "expected_result": "审查对象：tests/security/example.py —— 判据",
            "test_command": "pytest tests/test_x.py -k test_y",
        }],
    }, plan)
    summary = apply_delta(plan, delta, round_number=2)

    new_vp = plan["verification_points"][-1]
    assert new_vp["id"] == "VP-002"
    assert new_vp["verification_phase"] == PHASE_CORE   # 新增落 Phase 1
    assert new_vp["added_reason"] == "repair-r1-02 引入"
    assert new_vp["added_round"] == 2
    assert summary["added"][0]["id"] == "VP-002"


def test_multiple_additions_get_distinct_ids() -> None:
    from verification_plan_delta import apply_delta, parse_delta_payload
    plan = _plan(_vp("VP-001"))
    delta = parse_delta_payload({
        "add": [
            {"title": "a", "reason": "r1", "verification_method": "code_review",
             "expected_result": "审查对象：tests/security/example_a.py —— 判据",
             "test_command": "pytest a"},
            {"title": "b", "reason": "r2", "verification_method": "code_review",
             "expected_result": "审查对象：tests/security/example_b.py —— 判据",
             "test_command": "pytest b"},
        ],
    }, plan)
    apply_delta(plan, delta, round_number=2)
    ids = [vp["id"] for vp in plan["verification_points"]]
    assert len(ids) == len(set(ids)) == 3


def test_delta_summary_counts_rejections_for_audit() -> None:
    """新增/废弃只需日志，但必须能回溯 —— 拒绝也要计数。"""
    from verification_plan_delta import apply_delta, parse_delta_payload
    plan = _plan(_vp("VP-001"))
    delta = parse_delta_payload({
        "add": [
            {"id": "VP-001", "title": "改已有", "reason": "x"},
            {"title": "没依据"},
        ],
        "obsolete": [{"id": "VP-404"}],
    }, plan)
    summary = apply_delta(plan, delta, round_number=2)
    assert summary["added"] == [] and summary["obsoleted"] == []
    assert summary["rejected_modifications"] == 1
    assert summary["rejected_additions"] == 1
    assert summary["rejected_obsoletes"] == 1


# ---------------------------------------------------------------------------
# 提示词与状态
# ---------------------------------------------------------------------------

def test_delta_prompt_lists_existing_vps_and_new_tasks() -> None:
    from verification_plan_delta import build_delta_prompt
    prompt = build_delta_prompt(
        _plan(_vp("VP-001", title="旧验证点")),
        [{"id": "repair-r1-01", "title": "修复任务", "description": "d"}],
        ["AC-1: 某某"],
        round_number=2,
    )
    assert "VP-001" in prompt
    assert "repair-r1-01" in prompt
    assert "AC-1" in prompt
    assert "禁止修改" in prompt


def test_delta_state_roundtrip(tmp_path: Path) -> None:
    from verification_plan_delta import load_delta_state, save_delta_state
    save_delta_state(tmp_path, {"seen_task_ids": ["1", "repair-r1-01"]})
    assert load_delta_state(tmp_path)["seen_task_ids"] == ["1", "repair-r1-01"]


def test_load_delta_state_tolerates_garbage(tmp_path: Path) -> None:
    from verification_plan_delta import load_delta_state
    (tmp_path / "verification_plan_delta_state.json").write_text("{not json", encoding="utf-8")
    assert load_delta_state(tmp_path) == {}


# ---------------------------------------------------------------------------
# 执行器：废弃 VP 不跑
# ---------------------------------------------------------------------------

def test_executor_skips_obsolete_vps(tmp_path: Path) -> None:
    import asyncio
    from verification_executor import VerificationExecutor

    plan = {"vps": [
        {"id": "VP-001", "method": "automated_test", "title": "a",
         "test_command": "pytest a"},
        {"id": "VP-002", "method": "automated_test", "title": "b",
         "test_command": "pytest b", "obsolete": True},
    ]}
    calls = []

    async def runner(vp):
        calls.append(vp["id"])
        return {"status": "PASSED", "reasons": ["ok"], "evidence": {}}

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    ex = VerificationExecutor(
        verification_plan=plan, plan_id="p", plan_dir=plan_dir,
        sub_agent_runner=runner, verif_repo=None,
    )
    asyncio.run(ex.run(max_parallel=1))
    assert calls == ["VP-001"], "废弃的 VP 不该被执行"


# ---------------------------------------------------------------------------
# 方法词汇表 + 阶段声明（2026-09-19）
# ---------------------------------------------------------------------------


def test_added_vp_without_a_method_does_not_default_to_the_retired_one() -> None:
    """省略 method 时不再凭空造出退休的 ``automated_test``。

    那个默认值会让一条 method 缺失的新增变成**永远跑不出结论**的 VP：方法
    已不在 ``SUPPORTED_METHODS`` 里，只能被 retired / SKIPPED。空串会让
    ``_maybe_evaluate_plan_delta`` 的护栏把它整条丢掉。

    2026-10-26：更进一步 —— 缺 method 的条目**连号都不占**。占了号却没有
    定义，比不占号更糟：那个 id 在计划里查不到，执行器无定义可分派，它
    此前挣到的失败又会被沿用（VP-031）。
    已不在 ``SUPPORTED_METHODS`` 里，只能被 retired / SKIPPED。

    2026-10-24（VP-031）：这条曾经以"空 method 落进计划、再由护栏整条丢掉"
    的形态存在 —— 但 id 已经发出去��了。发出去的号没有定义，就是分配账本上
    的一个占位，而执行器对"有 id、无定义"的条目没有分派前校验。现在发号
    之前先看这条新增能不能产出完整定义：不能，就**不发号**。
    """
    from verification_plan_delta import apply_delta, parse_delta_payload

    plan = _plan(_vp("VP-001"))
    delta = parse_delta_payload(
        {"add": [{"title": "没有写方法", "reason": "依据"}]}, plan,
    )
    summary = apply_delta(plan, delta, round_number=2)

    assert summary["added"] == [], (
        "a method-less addition cannot be executed, so it must not land"
    )
    assert [vp["id"] for vp in plan["verification_points"]] == ["VP-001"], (
        "a method-less addition must not consume a VP id: the id would be "
        "allocated without a definition behind it"
    )
    assert summary["allocated_vp_ids"] == [], (
        "a definition-less item must not occupy a VP id: "
        f"{[vp['id'] for vp in plan['verification_points']]!r}"
    )
    assert summary["rejected_incomplete"], summary
    assert summary["rejected_definitionless"], (
        "the rejection must leave a trace: a definition-less addition is "
        "dropped silently otherwise"
    )

def test_allocator_never_emits_definitionless_id() -> None:
    """分配器不给"产不出完整定义"的条目发号。

    2026-10-24（VP-031）：增量条目缺 method（或方法已退休）时曾经照样拿到
    一个 id（VP-031），随后被护栏整条丢掉 —— 于是分配账本上留下一个**没有
    定义**的占位 id，而执行器对"有 id、无定义"的条目没有分派前校验，直接
    按缺省方法把它派给了 coding tool。

    现在：``next_vp_id`` 只由**能同时产出完整定义**的 added 条目调用 ——
    产不出完整定义的条目连号都拿不到。
    """
    from verification_plan_delta import apply_delta, parse_delta_payload

    plan = _plan(_vp("VP-001"))
    delta = parse_delta_payload({
        "add": [
            {"title": "没有写方法的条目", "reason": "依据"},
            {"title": "方法已退休的条目", "reason": "依据",
             "verification_method": "automated_test"},
            {"title": "完整的新增", "reason": "依据",
             "verification_method": "code_review",
             "expected_result": "审查对象：tests/security/example.py —— 判据"},
        ],
        "obsolete": [],
    }, plan)

    summary = apply_delta(plan, delta, round_number=3)

    ids = [vp["id"] for vp in plan["verification_points"]]
    assert ids == ["VP-001", "VP-002"], (
        f"only an addition that yields a complete definition may consume an "
        f"id; landed: {ids}"
    )
    assert [entry["id"] for entry in summary["added"]] == ["VP-002"]
    assert len(summary["rejected_definitionless"]) == 2, (
        f"both definition-less additions must be recorded; "
        f"got {summary['rejected_definitionless']!r}"
    )
    for entry in summary["rejected_definitionless"]:
        assert entry["gaps"], "a rejection must say what was missing"


def test_an_api_test_with_a_bare_json_path_never_lands() -> None:
    """裸 ``json_path`` 的新增**连号都拿不到**。

    2026-11-06（VP-018）：``lookup_json_path`` 只认以 ``$`` 开头的路径，
    而增量 LLM 写出来的 ``json_path`` 有时是裸成员名（``decision_id``）。
    这种新增落进计划就是一条**永远跑不出结论**的判据 —— 它跑出来的失败是
    「subject not found」，读起来像产品缺陷（VP-018 就是这么被修了一轮的）。
    挡在发号之前，它连计划都进不去。
    """
    from verification_plan_delta import apply_delta, parse_delta_payload

    plan = _plan(_vp("VP-001"))
    delta = parse_delta_payload({
        "add": [
            {
                "title": "裸路径的 api_test",
                "reason": "依据",
                "verification_method": "api_test",
                "request": {"method": "GET", "url": "http://x/y"},
                "assertions": [
                    {"name": "返回 decision_id", "json_path": "decision_id",
                     "exists": True},
                ],
            },
        ],
        "obsolete": [],
    }, plan)

    summary = apply_delta(plan, delta, round_number=4)

    assert summary["added"] == [], (
        "a bare json_path cannot be resolved by the runner, so it must not land"
    )
    assert [vp["id"] for vp in plan["verification_points"]] == ["VP-001"], (
        "a definition-less addition must not consume a VP id"
    )
    assert summary["rejected_definitionless"], (
        "the rejection must leave a trace: an unusable addition dropped "
        "silently leaves no audit"
    )
    [entry] = summary["rejected_definitionless"]
    assert any(
        "json_path" in gap and "$" in gap for gap in entry["gaps"]
    ), entry["gaps"]


def test_the_delta_prompt_teaches_the_dollar_root() -> None:
    """提示词必须教 ``$`` 根 —— 判据写错这件事要从源头少发生。

    2026-11-06（VP-018）：提示词只说了 ``json_path`` 是合法主体，没说
    路径长什么样，于是增量 LLM 写出了裸成员名。
    """
    from verification_plan_delta import DELTA_SYSTEM_PROMPT

    assert "json_path" in DELTA_SYSTEM_PROMPT
    assert "$.decision_id" in DELTA_SYSTEM_PROMPT


def test_added_vp_has_no_test_command_field() -> None:
    """VP 早已没有 ``test_command``（C8），增量路径不许把它塞回来。"""
    from verification_plan_delta import apply_delta, parse_delta_payload

    plan = _plan(_vp("VP-001"))
    delta = parse_delta_payload(
        {
            "add": [{
                "title": "新行为验收", "reason": "依据",
                "verification_method": "api_test",
                "expected_result": "服务按契约应答",
                "test_command": "pytest tests/test_x.py",
            }],
        },
        plan,
    )
    apply_delta(plan, delta, round_number=2)

    assert "test_command" not in plan["verification_points"][-1]


def test_added_vp_honours_a_declared_phase_two() -> None:
    """声明为 Phase 2 的全量关卡必须落在 Phase 2。

    增量路径原来硬编码 Phase 1，于是一条「Nightly CI 全过」被按 Phase 1
    排进去 —— 在每条子功能都还没验完时就开跑，整轮只能 SKIPPED。
    """
    from verification_plan_delta import apply_delta, parse_delta_payload
    from verification_phases import PHASE_FINAL_GATE

    plan = _plan(_vp("VP-001"))
    delta = parse_delta_payload(
        {
            "add": [{
                "title": "Nightly CI 全过", "reason": "本轮新增门禁要求",
                "verification_method": "full_ci",
                "verification_phase": 2,
                "expected_result": "整仓门禁退出码为 0",
                "ci_entry": "python scripts/ci_local.py",
            }],
        },
        plan,
    )
    apply_delta(plan, delta, round_number=2)

    new_vp = plan["verification_points"][-1]
    assert new_vp["verification_phase"] == PHASE_FINAL_GATE, (
        "a VP that declares itself a Phase-2 gate must not be scheduled "
        "into Phase 1"
    )


def test_added_vp_with_an_illegal_phase_falls_back_to_phase_one() -> None:
    """非法 ``verification_phase`` 退回 Phase 1，而不是崩掉增量评估。"""
    from verification_plan_delta import apply_delta, parse_delta_payload
    from verification_phases import PHASE_CORE

    plan = _plan(_vp("VP-001"))
    delta = parse_delta_payload(
        {
            "add": [{
                "title": "x", "reason": "r",
                "verification_method": "api_test",
                "expected_result": "x 被验到",
                "verification_phase": "two",
            }],
        },
        plan,
    )
    apply_delta(plan, delta, round_number=2)

    assert plan["verification_points"][-1]["verification_phase"] == PHASE_CORE


def test_delta_prompt_teaches_the_current_method_vocabulary() -> None:
    """Delta prompt 是第二条生成路径，方法清单必须跟上。

    它曾经仍写着 ``automated_test``、漏掉 ``e2e``/``full_ci``、还把已删除的
    ``test_command`` 描述成必填 —— 于是增量生成的 VP 会带着退休方法进计划。
    """
    from verification_plan_delta import DELTA_SYSTEM_PROMPT
    from verification_subagent import SUPPORTED_METHODS

    assert "automated_test" not in DELTA_SYSTEM_PROMPT
    assert "test_command" not in DELTA_SYSTEM_PROMPT
    for method in SUPPORTED_METHODS:
        assert method in DELTA_SYSTEM_PROMPT, (
            f"{method!r} missing from the delta prompt"
        )
    assert "verification_phase" in DELTA_SYSTEM_PROMPT


def test_added_api_test_keeps_the_fields_that_make_it_runnable() -> None:
    """新增的 api_test VP 必须**原样**落进计划，否则整条路是堵死的。

    2026-10-14（本 plan 的 VP-009 退休）：``apply_delta`` 的 add 分支按一份
    写死白名单建 VP，``request`` / ``assertions`` / ``target_url`` /
    ``timeout_seconds`` / ``execution_group`` 从不被读取 —— 于是 delta 明明
    写了，落地却消失。新 VP 因缺 ``request`` 被
    ``verification_api_runner.validate_vp`` 在 schema 阶段判为不可运行，
    又被 ``verification_agent._maybe_evaluate_plan_delta`` 的护栏**整条丢弃**。

    后果不是「少一条 VP」，而是「作废旧 VP + 新增一条表达正确的」这条路在框架层
    根本不存在 —— 只能看着旧判据继续失败。所以这里钉的是**透传**：计划里
    落地的那条 VP，经 ``validate_vp`` 检查必须零 issue。
    """
    from verification_api_runner import validate_vp
    from verification_plan_delta import apply_delta, parse_delta_payload

    plan = _plan(_vp("VP-009"))
    item = {
        "title": "空窗与数据源故障可区分",
        "reason": "接替已作废的 VP-009",
        "related_prd_criteria": "PRD 验收 1 / 测试设计决策点 9",
        "verification_method": "api_test",
        "expected_result": "200 + 空数组；同形状注入故障时是 5xx",
        "request": {
            "method": "GET",
            "url": "http://127.0.0.1:1/never-reached",
            "headers": {"Accept": "application/json"},
            "body": None,
            "timeout_seconds": 240,
        },
        "assertions": [{"name": "状态码 200（不是 5xx）", "status": 200}],
        "target_url": "http://127.0.0.1:1/never-reached",
        "timeout_seconds": 3600,
        "execution_group": 0,
    }

    apply_delta(plan, parse_delta_payload({"add": [item], "obsolete": []}, plan), 4)

    added = plan["verification_points"][-1]
    assert added["id"] == "VP-010"
    for key in ("request", "assertions", "target_url",
                "timeout_seconds", "execution_group"):
        assert key in added, (
            f"apply_delta dropped {key!r}: it builds the new VP from a fixed "
            f"whitelist, so the delta's {key!r} lands nowhere and the VP "
            f"comes out unrunnable. 落地键: {sorted(added)}"
        )
        assert added[key] == item[key], (
            f"{key!r} was carried but rewritten: {added[key]!r} != {item[key]!r}"
        )

    issues = validate_vp(added)
    assert issues == [], (
        "an api_test VP added through the delta must survive schema "
        "validation, otherwise _maybe_evaluate_plan_delta's guardrail drops "
        f"the whole VP and 'obsolete + add' is a dead end: "
        f"{[i.detail for i in issues]}"
    )


def test_added_vp_without_the_optional_execution_fields_stays_clean() -> None:
    """透传是**有条件**的：delta 没写的键不能凭空长出来。

    白名单扩了不等于要给每条新增 VP 塞五个键 —— 一条没有 ``request`` 的
    ``code_review`` VP 不应该因为框架改了就被塞进 ``timeout_seconds: None``。
    """
    from verification_plan_delta import apply_delta, parse_delta_payload

    plan = _plan(_vp("VP-001"))
    apply_delta(plan, parse_delta_payload({
        "add": [{
            "title": "代码审查",
            "reason": "本轮新增了批处理路径",
            "verification_method": "code_review",
            "expected_result": "审查对象：tests/security/example.py —— 判据",
        }],
        "obsolete": [],
    }, plan), 5)

    added = plan["verification_points"][-1]
    for key in ("request", "assertions", "target_url", "execution_group"):
        assert key not in added, (
            f"{key!r} appeared on a VP whose delta never mentioned it"
        )


# ---------------------------------------------------------------------------
# 2026-10-26：发出去的号必须带着定义落地，裁决必须钉住"判它的那次提交"
# ---------------------------------------------------------------------------
#
# 事故（VP-031）：增量评估发过 VP-031 / 032 / 033 这三个号，但它们的定义
# 从未落进 ``verification_plan.json``（那份文件至今仍是 30 条）。于是
#
#   * 执行器**无定义可分派** —— 那三条 VP 这一轮一次都没跑；
#   * 它们此前挣到的失败被原样沿用，报告里 VP-031 的 title /
#     expected_result 是空的，失败却是"真的"；
#   * 而结果里不记"判它的是哪次提交"，跨提交沿用这件事根本无从发现。
#
# 修的不是机制（写前备份 + 多入口重放那条路 r3-11 已经落地），修的是
# **凭什么沿用一条旧裁决**：号与定义必须一起落地，裁决必须带着出处。


def test_delta_added_vp_is_materialized_into_plan_file(tmp_path: Path) -> None:
    """增量发出去的 id 必须**带着定义**落进 ``verification_plan.json``。

    只在内存里发号是不够的：下一轮（以及任何别的进程）读到的仍然是那份
    没有这条定义的计划，于是执行器无定义可分派。落盘必须是**原子**的 ——
    写一半的计划文件比没有更坏。
    """
    from verification_plan_delta import apply_delta, parse_delta_payload

    plan_file = tmp_path / "verification_plan.json"
    plan = _plan(_vp("VP-001"))
    plan_file.write_text(
        json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8",
    )

    delta = parse_delta_payload({
        "add": [{
            "title": "注入不得静默失效",
            "reason": "repair-r4-11 引入了恢复日志重放路径",
            "verification_method": "code_review",
            # 2026-12-23（合并 base 6fca90ee）：**新增**的 ``code_review``
            # 必须点名审查对象（见 ``require_code_review_target``）—— 判据里
            # 那个仓库相对路径就是审查对象。只写散文的判据在**生成侧**拿不到
            # 号（既有计划里的旧式散文判据不受影响，那条规则不追溯）。
            "expected_result": (
                "审查对象：tests/security/example.py —— "
                "SIGKILL / 崩溃后 .mcp.json 由恢复日志在下次启动时重放还原"
            ),
        }],
    }, plan)

    summary = apply_delta(
        plan, delta, round_number=7, plan_file=plan_file, head="abc1234",
    )

    on_disk = json.loads(plan_file.read_text(encoding="utf-8"))
    ids = [vp["id"] for vp in on_disk["verification_points"]]
    assert "VP-002" in ids, (
        "the delta's new VP never reached the plan file: "
        f"{ids!r} — the executor has no definition to dispatch"
    )
    added = next(
        vp for vp in on_disk["verification_points"] if vp["id"] == "VP-002"
    )
    assert added["title"] == "注入不得静默失效"
    assert added["verification_method"] == "code_review"
    assert added["expected_result"].startswith("审查对象：tests/security/example.py")
    assert "SIGKILL" in added["expected_result"]
    assert added["defined_at_head"] == "abc1234", (
        "the definition must record the commit it was written at, otherwise "
        "nobody can tell which tree judged it"
    )
    assert summary["written_head"] == "abc1234"
    assert summary["allocated_vp_ids"] == ["VP-002"]


def test_definitionless_item_never_gets_an_id() -> None:
    """定义不完整的条目**不许占号**。

    占了号却没有定义，比不占号更糟：多出来的那个 id 在计划里查不到，
    执行器无定义可分派，它的失败又会被沿用（VP-031）。
    """
    from verification_plan_delta import apply_delta, parse_delta_payload

    plan = _plan(_vp("VP-001"))
    delta = parse_delta_payload({
        "add": [{"title": "只有标题没有方法", "reason": "依据"}],
    }, plan)

    summary = apply_delta(plan, delta, round_number=7)

    assert [vp["id"] for vp in plan["verification_points"]] == ["VP-001"], (
        "an item without a complete definition must not occupy a VP id"
    )
    assert summary["added"] == []
    assert summary["allocated_vp_ids"] == []
    assert summary["rejected_incomplete"], (
        "the rejection must leave an audit trail: "
        f"{summary!r}"
    )
    assert any(
        "verification_method" in str(entry.get("why"))
        for entry in delta.rejected_additions
    ), delta.rejected_additions


def test_an_addition_without_an_expected_result_never_gets_an_id() -> None:
    """缺 ``expected_result`` 的新增**不许占号**（VP-035）。

    2026-10-26（VP-031）：占了号却没有定义的验证点谁也分派不了 —— 它此前
    挣到的失败还会被沿用成别的轮次的结论。发号之前那道闸门以前只查标题与
    方法：一条 ``expected_result`` 是空的条目照样拿到号、写进计划，而框架
    **没有办法核对**一条没有预期结果的结论 —— 它既不知道跑出来的算不算
    数。

    增量提示词的硬规则 10 早就写着「标题、方法、预期结果三样缺一不可」，
    框架却不兑现它：这里补上。
    """
    from verification_plan_delta import apply_delta, parse_delta_payload

    plan = _plan(_vp("VP-001"))
    delta = parse_delta_payload({
        "add": [{
            "title": "没有写预期结果",
            "reason": "依据",
            "verification_method": "code_review",
        }],
    }, plan)

    summary = apply_delta(plan, delta, round_number=1)

    assert summary["allocated_vp_ids"] == [], (
        "an addition without an expected_result must not occupy a VP id: "
        f"{summary['allocated_vp_ids']!r}"
    )
    assert [vp["id"] for vp in plan["verification_points"]] == ["VP-001"], (
        "the definitionless item must not be written into the plan"
    )
    assert summary["added"] == [], summary
    assert summary["rejected_incomplete"], (
        f"the rejection must leave an audit trail: {summary!r}"
    )
    assert any(
        "expected_result" in str(entry)
        for entry in summary["rejected_incomplete"]
    ), summary["rejected_incomplete"]
    assert any(
        "expected_result" in str(entry)
        for entry in summary["rejected_definitionless"]
    ), summary["rejected_definitionless"]
    assert any(
        "expected_result" in str(entry.get("why"))
        for entry in delta.rejected_additions
    ), delta.rejected_additions


def test_a_replacement_inherits_the_expected_result_it_replaces() -> None:
    """替换条目继承被替换那条的预期结果（VP-035）。

    2026-10-29（VP-035）：发号前的闸门要求三样齐全（标题、方法、预期
    结果），而编排器只把**提案**的标题、方法与载荷搬进增量条目
    （``verification/orchestrator.py`` 的 ``_apply_criterion_replacement``
    —— 提案的 ``expected_result`` 没有被搬过来）。没有继承的话，每一个
    替换条目都拿不到号 —— 「作废旧 VP + 新增一条」这条路整个不存在。

    继承的规矩与编排器那边一致：**提案写了以提案为准，提案没写就继承被
    替换那条的**（继承，而不是凭空发明）。只对**替换**条目生效：普通新增
    缺预期结果仍然拿不到号（见 :func:`missing_definition_fields`）。
    """
    from verification_plan_delta import apply_delta, parse_delta_payload

    plan = _plan(
        _vp(
            "VP-001",
            title="旧判据",
            verification_method="api_test",
            expected_result="响应符合 schema",
        ),
    )
    delta = parse_delta_payload({
        "add": [{
            "title": "改写后的判据",
            "reason": "依据：旧判据断言了一个接口从来没有的 schema",
            "verification_method": "api_test",
            "replacement_for": "VP-001",
        }],
    }, plan)

    summary = apply_delta(plan, delta, round_number=1)

    assert summary["allocated_vp_ids"] == ["VP-002"], (
        f"the replacement must get an id: {summary!r}"
    )
    added = [vp for vp in plan["verification_points"] if vp["id"] == "VP-002"]
    assert len(added) == 1, plan
    assert added[0]["expected_result"] == "响应符合 schema", (
        "the replacement inherits the criterion's expected result: "
        f"{added[0]!r}"
    )


def test_a_replacement_keeps_the_expected_result_it_states() -> None:
    """提案自己写了预期结果，就以提案为准（VP-035）。

    继承只是**兜底**：提案写了就一个字都不改 —— 否则"继承"就变成了
    "覆盖"，替换就再也改不动判据了。
    """
    from verification_plan_delta import apply_delta, parse_delta_payload

    plan = _plan(
        _vp(
            "VP-001",
            title="旧判据",
            verification_method="api_test",
            expected_result="响应符合 schema",
        ),
    )
    delta = parse_delta_payload({
        "add": [{
            "title": "改写后的判据",
            "reason": "依据",
            "verification_method": "api_test",
            "expected_result": "接口返回 200",
            "replacement_for": "VP-001",
        }],
    }, plan)

    summary = apply_delta(plan, delta, round_number=1)

    assert summary["allocated_vp_ids"] == ["VP-002"], summary
    added = [vp for vp in plan["verification_points"] if vp["id"] == "VP-002"]
    assert len(added) == 1, plan
    assert added[0]["expected_result"] == "接口返回 200", added[0]


def test_allocated_id_without_definition_is_blocked_not_carried(tmp_path: Path) -> None:
    """发过号但没定义的 VP：不分派、旧结论**不进报告**。

    2026-10-26（VP-031）：增量评估发过号，定义从未落盘。执行器无定义可
    分派，于是把上一轮那条失败原样沿用 —— 报告里 VP-031 的 title /
    expected_result 是空的，失败却是"真的"。框架必须把这件事显式记成
    "没有定义"，而不是让一条旧失败冒充今天的结论。

    2026-10-26（merge）：**契约按 main 的写法**。

    分支侧原本要求这条裁决以 ``BLOCKED_DEFINITION_MISSING`` 出现在报告里
    —— "有个谁也跑不了的 id"是可见的，这正是分支侧当初的诉求。main 后来
    把同一条裁决改成**整条丢掉**：它是上一轮的孤儿，每轮原样流进报告，
    修复生成器把它读成"本轮失败"，修复环因此永远收敛不了。

    丢掉比标成 BLOCKED 更彻底 —— 它不依赖"这条裁决被标成什么"就已经不
    在报告里了 —— 而且它就是 main 交付的契约。所以断言按 main 改写：
    报告里**没有**这条 id，上一轮那条失败也一个字都不能留下。
    """
    import asyncio
    from unittest.mock import Mock

    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )
    from verification_agent import (
        VerificationAgent,
    )
    from verification_executor import VerificationExecutor

    plan_id = "plan-vp031-20261026"
    plan_dir = tmp_path / plan_id
    plan_dir.mkdir(parents=True)

    # 计划里只有 VP-001 —— VP-031 的定义从未落盘。
    plan_data = {
        "verification_points": [{
            "id": "VP-001",
            "title": "健康检查",
            "verification_method": "code_review",
            "priority": "high",
            "expected_result": "服务按契约应答",
        }],
    }

    conn = open_db(tmp_path / "state.db")
    migrate(conn)
    repo = VerificationRepository(conn)
    repo.insert(plan_id, verification_status="running")
    # 上一轮 VP-031 的失败（它没有定义，因此这一轮分派不了它）。
    repo.append_verdict(plan_id, {
        "vp_id": "VP-031",
        "status": "FAILED",
        "reasons": ["上一轮在旧代码上的失败"],
        "evidence": {},
    })
    conn.commit()

    ran = []

    async def _runner(vp_node):
        ran.append(vp_node["id"])
        return {"status": "PASSED", "reasons": ["ok"], "evidence": {}}

    executor = VerificationExecutor(
        verification_plan={"vps": plan_data["verification_points"]},
        plan_id=plan_id,
        plan_dir=plan_dir,
        sub_agent_runner=_runner,
        verif_repo=repo,
    )
    agent = VerificationAgent(
        plan_dir=plan_dir,
        project_dir=tmp_path,
        coding_tool=Mock(),
        verif_repo=repo,
    )

    asyncio.run(executor.run(max_parallel=1))
    assert "VP-031" not in ran, (
        "a VP without a definition must not be dispatched"
    )

    envelope = agent._build_execution_results_from_executor(plan_data, executor)
    rows = {r["id"]: r for r in envelope["execution_results"]}
    # 2026-10-26（merge）：main 的契约 —— 计划没有定义的裁决**不进报告**。
    assert "VP-031" not in rows, (
        "a verdict for a VP the plan does not define must not enter the "
        f"report: {sorted(rows)!r}"
    )
    # 而且它一个字都不能留下 —— 上一轮那条失败不能换一种样子回来。
    assert "上一轮在旧代码上的失败" not in json.dumps(
        envelope, ensure_ascii=False,
    ), envelope


def test_failed_result_from_another_head_is_reexecuted(
    tmp_path: Path, monkeypatch,
) -> None:
    """在别的提交上判出来的失败必须重跑 —— 而且这件事必须看得见。

    2026-10-26（VP-031）：那条失败结论绑在 dfd1c27 上，而当前 HEAD 已经是
    876fb19 —— 那是**旧代码上的**失败，当前这份代码还没被它验过。两件事
    必须同时成立：

    1. 每条结果都记着"判它的那次提交"（``judged_head``），否则跨提交沿用
       这件事根本无从发现；
    2. 与当前 HEAD 不一致的失败必须**重跑**，不能被当成这一轮的结论沿用。
    """
    import asyncio
    from unittest.mock import Mock

    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )
    from verification_agent import (
        JUDGED_HEAD_FIELD,
        VerificationAgent,
        requires_reexecution,
        stamp_judged_head,
    )
    from verification_executor import VerificationExecutor

    plan_id = "plan-head-20261026"
    plan_dir = tmp_path / plan_id
    plan_dir.mkdir(parents=True)

    plan_data = {
        "verification_points": [{
            "id": "VP-001",
            "title": "注入不得静默失效",
            "verification_method": "code_review",
            "priority": "high",
            "expected_result": (
                "SIGKILL / 崩溃后 .mcp.json 由恢复日志在下次启动时重放还原"
            ),
        }],
    }

    conn = open_db(tmp_path / "state.db")
    migrate(conn)
    repo = VerificationRepository(conn)
    repo.insert(plan_id, verification_status="running")
    # 上一轮在旧提交上判出来的失败。
    repo.append_verdict(plan_id, {
        "vp_id": "VP-001",
        "status": "FAILED",
        "reasons": ["旧代码上的失败"],
        "evidence": {JUDGED_HEAD_FIELD: "old-head-sha"},
    })
    conn.commit()

    agent = VerificationAgent(
        plan_dir=plan_dir,
        project_dir=tmp_path,
        coding_tool=Mock(),
        verif_repo=repo,
    )
    monkeypatch.setattr(
        agent, "_current_project_head", lambda: "new-head-sha",
    )

    # (1) 那条旧失败被认出来：判它的提交不是当前 HEAD → 必须重跑。
    executor = VerificationExecutor(
        verification_plan={"vps": plan_data["verification_points"]},
        plan_id=plan_id,
        plan_dir=plan_dir,
        sub_agent_runner=Mock(return_value={
            "status": "PASSED", "reasons": ["ok"], "evidence": {},
        }),
        verif_repo=repo,
    )
    envelope = agent._build_execution_results_from_executor(plan_data, executor)
    row = next(
        r for r in envelope["execution_results"] if r["id"] == "VP-001"
    )
    assert row[JUDGED_HEAD_FIELD] == "old-head-sha", (
        "every result must record the commit that judged it: " f"{row!r}"
    )
    assert row.get("reexecute_required") is True, (
        "a failure judged on another commit must be re-executed, not carried "
        f"over as this round's conclusion: {row!r}"
    )
    assert requires_reexecution(
        {"status": "FAILED", JUDGED_HEAD_FIELD: "old"}, "new",
    ) is True
    assert requires_reexecution(
        {"status": "FAILED", JUDGED_HEAD_FIELD: "new"}, "new",
    ) is False

    # (2) 重跑：这条 VP 这一轮真的被重新分派了。
    ran = []

    async def _runner(vp_node):
        ran.append(vp_node["id"])
        return stamp_judged_head(
            {"status": "PASSED", "reasons": ["ok"], "evidence": {}},
            "new-head-sha",
        )

    executor2 = VerificationExecutor(
        verification_plan={"vps": plan_data["verification_points"]},
        plan_id=plan_id,
        plan_dir=plan_dir,
        sub_agent_runner=_runner,
        verif_repo=repo,
    )
    asyncio.run(executor2.run(max_parallel=1))
    assert ran == ["VP-001"], (
        "the stale failure must be re-executed on the current tree: "
        f"{ran!r}"
    )

    # (3) 重跑之后的结果记着**当前** HEAD —— 下一轮据此判断它是不是过期。
    envelope2 = agent._build_execution_results_from_executor(
        plan_data, executor2,
    )
    row2 = next(
        r for r in envelope2["execution_results"] if r["id"] == "VP-001"
    )
    assert row2[JUDGED_HEAD_FIELD] == "new-head-sha", row2
    assert not row2.get("reexecute_required"), row2


def test_dispatch_without_a_definition_is_blocked(tmp_path: Path) -> None:
    """分派前按 id 查定义：查不到就**不分派**，记 ``BLOCKED_DEFINITION_MISSING``。

    2026-10-26（VP-031）：执行器无定义可分派时，那条 VP 这一轮一次都没跑，
    它此前挣到的失败却被原样沿用。分派这一层必须自己守住 —— 派一条没有
    定义的 VP 出去，子 agent 只能去猜"这条要验什么"，猜出来的结论与这条
    VP 无关，却占着它的名字进了报告。
    """
    import asyncio
    from unittest.mock import Mock

    from verification_agent import (
        BLOCKED_DEFINITION_MISSING,
        VerificationAgent,
    )

    plan_dir = tmp_path / "plan-dispatch-guard-20261026"
    plan_dir.mkdir(parents=True)
    plan_data = {
        "verification_points": [{
            "id": "VP-001",
            "title": "注入不得静默失效",
            "verification_method": "code_review",
            "expected_result": "SIGKILL 之后 .mcp.json 被重放还原",
        }],
    }
    agent = VerificationAgent(
        plan_dir=plan_dir,
        project_dir=tmp_path,
        coding_tool=Mock(),
    )
    executor = agent._build_verification_executor(plan_data)

    # VP-031 在计划里查不到定义 —— 不许分派。
    verdict = asyncio.run(
        executor.sub_agent_runner({"id": "VP-031", "method": "code_review"})
    )
    assert verdict["status"] == "BLOCKED", verdict
    assert BLOCKED_DEFINITION_MISSING in verdict["actual_result"], verdict
    assert verdict["evidence"]["blocked_reason"] == BLOCKED_DEFINITION_MISSING


def test_an_id_allocated_but_not_written_is_blocked_with_the_marker(
    tmp_path: Path,
) -> None:
    """号发出去了、定义没落盘 → 不分派，旧结论**不沿用**（VP-035）。

    2026-10-26（VP-031）：增量评估发过号，定义从未落进计划文件。执行器
    无定义可分派，于是上一轮挣到的失败被原样沿用 —— 报告里那条 VP 的
    title / expected_result 是空的，失败却是"真的"。

    2026-10-29（VP-035）：这条裁决以前**不带** ``BLOCKED_DEFINITION_MISSING``
    标记 —— 它走的是 ``vp_dispatch_gaps`` 那条分支（计划文件里查不到这个
    id），而标记只写在"计划文件整个缺失"那条分支上。于是同一个事实有两
    种形状：报告里读不出"这条没有定义"，只能读出"没有可判定的判据"。
    """
    import asyncio
    from unittest.mock import Mock

    from verification_agent import (
        BLOCKED_DEFINITION_MISSING,
        VerificationAgent,
    )

    plan_dir = tmp_path / "plan-dispatch-gap-20261029"
    plan_dir.mkdir(parents=True)
    # 磁盘上的计划**没有** VP-031 —— 它的定义从未落盘。
    on_disk = {"verification_points": [{
        "id": "VP-001",
        "title": "注入不得静默失效",
        "verification_method": "code_review",
        "expected_result": "SIGKILL 之后 .mcp.json 被重放还原",
    }]}
    (plan_dir / "verification_plan.json").write_text(
        json.dumps(on_disk, ensure_ascii=False), encoding="utf-8",
    )
    # 内存里却多了一条 —— 它占过号，但磁盘上没有它的定义。
    in_memory = {"verification_points": on_disk["verification_points"] + [{
        "id": "VP-031",
        "title": "发过号但没落盘",
        "verification_method": "code_review",
        "expected_result": "这条定义从未落进计划文件",
    }]}

    agent = VerificationAgent(
        plan_dir=plan_dir, project_dir=tmp_path, coding_tool=Mock(),
    )
    executor = agent._build_verification_executor(in_memory)

    verdict = asyncio.run(
        executor.sub_agent_runner({"id": "VP-031", "method": "code_review"})
    )

    assert verdict["status"] == "BLOCKED", verdict
    assert BLOCKED_DEFINITION_MISSING in verdict["actual_result"], verdict
    assert verdict["evidence"]["blocked_reason"] == BLOCKED_DEFINITION_MISSING
    assert verdict.get("failure_class") == "criterion_defect", verdict


def test_a_plan_entry_without_an_expected_result_is_not_dispatched(
    tmp_path: Path,
) -> None:
    """计划里的定义**不完整**时也不许分派（VP-035）。

    "定义存在"与"定义完整"是两件事：一条 ``expected_result`` 是空的
    条目，框架**没有办法核对**跑出来的结论 —— 它既不知道该跑什么，也
    不知道跑出来的算不算数。分派前的闸门必须按**同一把尺子**
    （``missing_definition_fields``）判这两种情况。
    """
    import asyncio
    from unittest.mock import Mock

    from verification_agent import (
        BLOCKED_DEFINITION_MISSING,
        VerificationAgent,
    )

    plan_dir = tmp_path / "plan-incomplete-definition-20261029"
    plan_dir.mkdir(parents=True)
    on_disk = {"verification_points": [{
        "id": "VP-001",
        "title": "缺预期结果的验证点",
        "verification_method": "code_review",
        "expected_result": "",
    }]}
    (plan_dir / "verification_plan.json").write_text(
        json.dumps(on_disk, ensure_ascii=False), encoding="utf-8",
    )

    agent = VerificationAgent(
        plan_dir=plan_dir, project_dir=tmp_path, coding_tool=Mock(),
    )
    executor = agent._build_verification_executor(on_disk)

    verdict = asyncio.run(
        executor.sub_agent_runner({"id": "VP-001", "method": "code_review"})
    )

    assert verdict["status"] == "BLOCKED", verdict
    assert BLOCKED_DEFINITION_MISSING in verdict["actual_result"], verdict
    assert verdict["evidence"]["blocked_reason"] == BLOCKED_DEFINITION_MISSING


def test_delta_state_records_allocated_ids_and_the_written_head() -> None:
    """delta state 必须记下"发出去过哪些号"与"写在哪次提交上"。

    2026-10-26（VP-031）：``allocated_vp_ids`` 是"哪些号是增量评估发的"的
    唯一记录；而"写在哪次提交上"让跨提交沿用这件事**看得见** —— 没有它，
    一条旧裁决从哪棵树来、现在该信几分，无从判断。
    """
    from verification_plan_delta import build_delta_state

    state = build_delta_state(
        {"allocated_vp_ids": ["VP-030"], "written_head": "old-head"},
        seen_task_ids=["t1"],
        round_number=2,
        summary={"allocated_vp_ids": ["VP-031"], "written_head": "new-head"},
        head="new-head",
    )
    assert state["allocated_vp_ids"] == ["VP-030", "VP-031"], state
    assert state["written_head"] == "new-head", state
    assert state["seen_task_ids"] == ["t1"], state
    assert state["round"] == 2, state

    # 下一轮没有新增时，这两个字段**不许被清空** —— 它们是累计的。
    kept = build_delta_state(
        state, seen_task_ids=["t1", "t2"], round_number=3,
    )
    assert kept["allocated_vp_ids"] == ["VP-030", "VP-031"], kept
    assert kept["written_head"] == "new-head", kept


def test_a_lost_lease_stops_the_vp_before_the_definition_guard(
    tmp_path: Path,
) -> None:
    """租约丢失的轮次**先**停下来 —— 定义缺失的门禁不许把它改写成 BLOCKED。

    2026-10-26：这条是回归见证。租约丢失是**轮次级**事故：服务被别的进程
    收走以后，本轮什么都不该再跑，被停下来的验证点"没有裁决"（SKIPPED）。
    定义缺失的门禁是**每条**验证点的事，它排在租约检查前面，就会把一次
    轮次级事故写成一条"判据缺陷"，把"没跑"这件事的原因改得面目全非 ——
    读报告的人会以为这条验证点没写清楚，而真相是服务没了。

    门禁的顺序因此是：租约（轮次级，先停）→ 定义（每条，后判）。
    """
    import asyncio
    from unittest.mock import Mock

    from verification_agent import (
        BLOCKED_DEFINITION_MISSING,
        VerificationAgent,
    )

    plan_dir = tmp_path / "plan-lease-guard-20261026"
    plan_dir.mkdir(parents=True)
    plan_data = {
        "verification_points": [{
            "id": "VP-001",
            "title": "健康检查",
            "verification_method": "code_review",
            "expected_result": "服务按契约应答",
        }],
    }
    agent = VerificationAgent(
        plan_dir=plan_dir, project_dir=tmp_path, coding_tool=Mock(),
    )
    # 本轮丢失了对声明服务的租约。
    agent._round_lease_lost = {"reason": "服务被别的进程收走"}

    executor = agent._build_verification_executor(plan_data)
    # VP-009 在计划里查不到定义 —— 但这一轮先轮到的不是这件事。
    verdict = asyncio.run(
        executor.sub_agent_runner({"id": "VP-009", "method": "code_review"})
    )

    assert verdict["status"] == "SKIPPED", verdict
    assert BLOCKED_DEFINITION_MISSING not in str(verdict), (
        "the definition guard must not overwrite a round-level stop: "
        f"{verdict!r}"
    )


def test_the_definition_guard_needs_a_plan_to_judge_against() -> None:
    """计划一条 VP 都没有时，不下"没有定义"的判断。

    没有计划可比对，"查不到"就分不清是"定义没落盘"（VP-031）还是"压根
    没有计划"（退化输入）。这种时候下判断只会凭空造出一条
    ``BLOCKED_DEFINITION_MISSING`` —— 那不是任何人的结论。

    这条规则**只写一处**：分派前与投影前用的是同一个判据。
    """
    import verification_agent

    assert hasattr(
        verification_agent, "definition_missing",
    ), "the 'is this id defined?' rule must exist as one shared function"
    rule = verification_agent.definition_missing

    assert rule({}, "VP-009") is False, (
        "an empty plan has no definitions to compare against — the guard "
        "must not judge"
    )
    assert rule({"VP-001": {"id": "VP-001"}}, "VP-009") is True
    assert rule({"VP-001": {"id": "VP-001"}}, "VP-001") is False
# 增量提示词的输出契约（2026-10-24）
# ---------------------------------------------------------------------------
#
# 2026-10-14（VP-009 退休）修了一半：``ADD_THROUGH_FIELDS`` 让 ``request`` /
# ``assertions`` 能原样搬进新 VP，**提示词却仍然只要 title / expected_result /
# reason** —— 增量 LLM 因此从不产出判据载荷，新 VP 缺 ``request``，被
# ``verification_api_runner.validate_vp`` 判为不可运行，又被
# ``verification_agent._maybe_evaluate_plan_delta`` 的护栏整条丢弃。
#
# 后果不是「少一条 VP」，而是「作废一条写错的 VP + 新增一条表达正确的」这条
# sanctioned 路径在框架层根本不存在：旧判据继续红，而唯一合法的修法（改判据）
# 被硬规则禁止。下面这几条钉的是提示词契约。


def test_delta_prompt_demands_the_api_test_payload() -> None:
    """增量提示词必须要求 api_test 带 ``request`` + ``assertions``。

    少了输出契约里的这两项，增量 LLM 只会写标题和预期结果 —— 落地时判据载荷
    消失，那条新 VP 永远跑不出结论。
    """
    from verification_api_runner import SUBJECT_KEYS
    from verification_plan_delta import DELTA_SYSTEM_PROMPT

    assert "request" in DELTA_SYSTEM_PROMPT, (
        "the delta prompt must ask for the request object of an api_test VP"
    )
    assert "assertions" in DELTA_SYSTEM_PROMPT, (
        "the delta prompt must ask for the assertions of an api_test VP"
    )
    for subject in SUBJECT_KEYS:
        assert subject in DELTA_SYSTEM_PROMPT, (
            f"the delta prompt must teach the assertion subject {subject!r} — "
            "an api_test VP naming an unknown subject is dropped by the "
            "schema guard"
        )


def test_delta_prompt_names_the_mandatory_guard_header() -> None:
    """打 ``/api/*`` 的 api_test 必须显式带上仓库强制的请求头。

    ``backend/request_guard.py`` 对 ``/api/*`` 强制要求 ``X-PDT-Request: 1``：
    不带就 403，响应体是错误信封而不是业务数据 —— 那条验证点的断言因此永远
    无法满足。提示词不教这件事，增量 LLM 就会再造一条同样漏头的验证点
    （本轮 VP-004 就是这么来的）。
    """
    from request_guard import REQUEST_HEADER, REQUEST_HEADER_VALUE
    from verification_plan_delta import DELTA_SYSTEM_PROMPT

    assert f"{REQUEST_HEADER}: {REQUEST_HEADER_VALUE}" in DELTA_SYSTEM_PROMPT, (
        f"the delta prompt must name the mandatory guard header "
        f"{REQUEST_HEADER!r}; without it the LLM writes api_test VPs whose "
        "assertions can never hold"
    )


def test_delta_prompt_offers_obsolete_plus_add_instead_of_editing() -> None:
    """已有 VP 写错了时的 sanctioned 路径必须写在提示词里：作废 + 新增。

    框架硬规则是「绝不修改已有验证点」（改了它此前挣到的结论就因出处指纹
    失效而作废，整轮重跑）。于是「一条验证点的请求规格写错了」只剩一条出路：
    ``obsolete`` 掉它 + ``add`` 一条表达正确的。提示词不教这条路，增量 LLM
    只会照着「不要改已有 VP」硬编，最后什么都不做 —— 旧判据继续红。
    """
    from verification_plan_delta import DELTA_SYSTEM_PROMPT

    assert "作废" in DELTA_SYSTEM_PROMPT, (
        "the delta prompt must teach the sanctioned replacement path: "
        "obsolete the broken verification point + add a correct one"
    )
    assert "obsolete" in DELTA_SYSTEM_PROMPT
    assert "assertions" in DELTA_SYSTEM_PROMPT, (
        "the replacement path is only usable if the added VP can carry its "
        "own payload"
    )


def test_build_delta_prompt_gives_the_whole_new_task_description() -> None:
    """新增任务的描述必须给全 —— 截断到 200 字会把判据依据切掉。

    描述是「新增必须有依据」的依据来源：被截断的描述让增量 LLM 猜一个请求
    规格出来，而不是照着任务真正要求的接口写。
    """
    from verification_plan_delta import build_delta_prompt

    description = "任务要求服务在 spawn 后就绪，并暴露 /health 与 /api/plans。" * 12
    assert len(description) > 200

    prompt = build_delta_prompt(
        _plan(),
        [{"id": "repair-r1-01", "title": "修复任务", "description": description}],
        [],
        round_number=2,
    )

    assert description in prompt, (
        "the new task's description was truncated — the LLM cannot write a "
        "correct request spec from a half description"
    )


def test_build_delta_prompt_shows_the_request_spec_of_existing_vps() -> None:
    """清单里必须看得见已有 VP 的请求规格。

    增量 LLM 要判断「这条已有 VP 的请求规格是不是漏了必需请求头」，前提是
    它看得见那条请求长什么样。原来的清单只给 id / method / title / 依据，
    请求头根本没进提示词 —— 漏头这件事因此**不可见**，也就无从作废。
    """
    from verification_plan_delta import build_delta_prompt

    broken = _vp(
        "VP-004",
        verification_method="api_test",
        request={
            "method": "GET",
            "url": "{{svc.pdt.url}}/api/plans",
            "headers": {"Accept": "application/json"},
        },
    )

    prompt = build_delta_prompt(_plan(broken), [], [], round_number=2)

    assert "{{svc.pdt.url}}/api/plans" in prompt, (
        "the existing VP's request spec must reach the prompt — otherwise a "
        "missing mandatory header is invisible to the delta LLM"
    )
    assert "Accept" in prompt


def test_build_delta_prompt_states_the_obsolete_plus_add_rule() -> None:
    """用户提示词也要把「作废 + 新增」和必需请求头说清楚。"""
    from verification_plan_delta import build_delta_prompt

    prompt = build_delta_prompt(_plan(), [], [], round_number=2)

    assert "作废" in prompt
    assert "X-PDT-Request" in prompt, (
        "the prompt must name the mandatory header so the LLM can spot the "
        "verification points whose request spec is missing it"
    )


def test_obsolete_plus_add_replaces_a_broken_api_test_verification_point() -> None:
    """sanctioned 路径的端到端形状：作废写错的那条 + 新增一条可运行的。

    这是「作废 + 新增」这条路的验收形状：

    * 旧 VP **一个字节都没被改**（只多了 obsolete 标记）——「绝不修改已有
      验证点」的硬规则仍然成立；
    * 新 VP 带上了必需请求头，且经 ``validate_vp`` 零 issue —— 否则护栏会
      把它整条丢弃，「作废 + 新增」就白做了。
    """
    from verification_api_runner import validate_vp
    from verification_plan_delta import apply_delta, parse_delta_payload

    broken_request = {
        "method": "GET",
        "url": "{{svc.pdt.url}}/api/plans",
        "headers": {"Accept": "application/json"},
        "body": None,
        "timeout_seconds": 30,
    }
    broken_assertions = [{"name": "列表接口返回 200", "status": 200}]
    plan = _plan(_vp(
        "VP-004",
        verification_method="api_test",
        request=broken_request,
        assertions=broken_assertions,
    ))

    delta = parse_delta_payload({
        "obsolete": [{
            "id": "VP-004",
            "reason": "请求规格漏了必需请求头，断言永远无法满足",
        }],
        "add": [{
            "title": "API 契约：/api/plans 返回 JSON 数组（带跨源守卫头）",
            "related_prd_criteria": "集成验证：计划列表 API 可用",
            "verification_method": "api_test",
            "verification_phase": 1,
            "priority": "medium",
            "expected_result": "200 + JSON 数组",
            "reason": "接替请求规格写错的 VP-004",
            "request": {
                "method": "GET",
                "url": "{{svc.pdt.url}}/api/plans",
                "headers": {
                    "Accept": "application/json",
                    "X-PDT-Request": "1",
                },
                "body": None,
                "timeout_seconds": 30,
            },
            "assertions": [
                {"name": "列表接口返回 200", "status": 200},
                {"name": "响应体是数组", "body_contains": "["},
            ],
            "execution_group": 0,
        }],
    }, plan)

    summary = apply_delta(plan, delta, round_number=2)

    assert summary["obsoleted"] and summary["obsoleted"][0]["id"] == "VP-004"
    assert summary["added"] and summary["added"][0]["id"] == "VP-005"

    old = plan["verification_points"][0]
    assert old["obsolete"] is True
    assert old["request"] == broken_request, (
        "the retired VP's request spec must stay byte-identical — the "
        "framework never edits an existing verification point"
    )
    assert old["assertions"] == broken_assertions

    added = plan["verification_points"][-1]
    assert added["request"]["headers"]["X-PDT-Request"] == "1"
    assert validate_vp(added) == [], (
        "the added api_test VP must survive schema validation, otherwise the "
        "guardrail drops it and 'obsolete + add' stays a dead end"
    )
# ---------------------------------------------------------------------------
#
# 事故：验证框架把上一轮的 VP id 又发了一遍。
#
# 基础计划（磁盘上的 ``verification_plan.json``）每轮都被整份复用，增量条目
# 只活在内存里 —— 于是 ``next_vp_id`` 每轮都从**基础计划**的最大值重新算，
# 同一个 id 被分了两轮：第 3 轮分出去的 VP-021/VP-022 在第 4 轮被又分了一次
# （标题、判据完全不同）。而这两个 id 上一轮已经是 PASSED，resume 路径按
# id 跳过执行，报告里留下的就是上一轮的 actual_result，被拿去和新
# expected_result 比对后判成「验证对象错位」。
#
# 修法：历轮分配出去的 id 记在 delta state 里（``allocated_vp_ids``），
# 下一轮分配时跳过它们。占位**只落在 delta state** —— 基础计划不能被改写
# （它是「这一轮判据是什么」的唯一权威）。


def test_next_vp_id_skips_reserved_ids() -> None:
    """历轮分配出去的 id 必须被跳过。"""
    from verification_plan_delta import next_vp_id

    plan = _plan(_vp("VP-001"), _vp("VP-020"))
    assert next_vp_id(plan) == "VP-021"
    assert next_vp_id(plan, reserved_ids={"VP-021"}) == "VP-022"
    assert next_vp_id(plan, reserved_ids={"VP-021", "VP-022"}) == "VP-023"
    # 基础计划里没有、但上一轮分出去的 id 同样要跳过
    assert next_vp_id(_plan(_vp("VP-001")), reserved_ids={"VP-002"}) == "VP-003"


def test_round_two_delta_allocates_fresh_ids() -> None:
    """第二轮增量不能复用上一轮已经分出去的 id。

    复现事故的两轮：每轮都从**同一份基础计划**出发（基础计划没被改写，
    增量条目只活在内存里），第二轮必须拿到 VP-023 而不是 VP-021。
    """
    from verification_plan_delta import apply_delta, parse_delta_payload

    base = _plan(*[_vp(f"VP-{i:03d}") for i in range(1, 21)])

    # 第 3 轮：增量新增两条
    #
    # 两条都带一个受支持的方法**和预期结果**：发号之前先看这条新增能不能
    # 产出**完整**定义（见 ``missing_definition_fields``）—— 产不出来的
    # 条目连号都拿不到，所以"只写标题"的新增在这里根本走不到发号那一步。
    round3 = json.loads(json.dumps(base))
    summary3 = apply_delta(
        round3,
        parse_delta_payload({"add": [
            {"title": "第一轮新增 A", "reason": "依据",
             "verification_method": "code_review",
             "expected_result": "审查对象：tests/security/example_a.py —— 判据"},
            {"title": "第一轮新增 B", "reason": "依据",
             "verification_method": "code_review",
             "expected_result": "审查对象：tests/security/example_b.py —— 判据"},
        ]}, round3),
        round_number=3,
    )
    assert [a["id"] for a in summary3["added"]] == ["VP-021", "VP-022"]

    # 第 4 轮：又从同一份基础计划出发，历轮的 id 作为占位传进去
    round4 = json.loads(json.dumps(base))
    reserved = {a["id"] for a in summary3["added"]}
    summary4 = apply_delta(
        round4,
        parse_delta_payload({"add": [
            {"title": "第二轮新增 C", "reason": "依据",
             "verification_method": "code_review",
             "expected_result": "审查对象：tests/security/example_c.py —— 判据"},
        ]}, round4, reserved_ids=reserved),
        round_number=4,
        reserved_ids=reserved,
    )
    new_ids = [a["id"] for a in summary4["added"]]
    assert new_ids == ["VP-023"], (
        f"round 4 reused an id allocated in round 3: {new_ids} vs {reserved}"
    )
    assert not reserved & set(new_ids)


def test_delta_state_persists_allocated_vp_ids(tmp_path: Path) -> None:
    """历轮分配过的 id 必须落在 delta state 里，下一轮才拿得到。"""
    from verification_plan_delta import (
        allocated_vp_ids,
        apply_delta,
        load_delta_state,
        merge_allocated_ids,
        parse_delta_payload,
        save_delta_state,
    )

    state: dict = {"seen_task_ids": ["1"], "round": 3}
    plan = _plan(_vp("VP-001"))
    summary = apply_delta(
        plan,
        parse_delta_payload(
            {"add": [{"title": "x", "reason": "依据",
                      "verification_method": "code_review",
                      "expected_result": "审查对象：tests/security/example_x.py —— 判据"}]},
            plan,
        ),
        round_number=3,
    )
    state["allocated_vp_ids"] = merge_allocated_ids(state, summary)
    save_delta_state(tmp_path, state)

    reloaded = load_delta_state(tmp_path)
    assert reloaded["allocated_vp_ids"] == ["VP-002"]
    assert allocated_vp_ids(reloaded) == {"VP-002"}

    # 下一轮：占位从 state 里读出来，分配必须跳过它
    reserved = allocated_vp_ids(reloaded)
    plan2 = _plan(_vp("VP-001"))
    summary2 = apply_delta(
        plan2,
        parse_delta_payload(
            {"add": [{"title": "y", "reason": "依据",
                      "verification_method": "code_review",
                      "expected_result": "审查对象：tests/security/example_y.py —— 判据"}]}, plan2,
            reserved_ids=reserved,
        ),
        round_number=4,
        reserved_ids=reserved,
    )
    assert [a["id"] for a in summary2["added"]] == ["VP-003"]
    state2 = dict(reloaded)
    state2["allocated_vp_ids"] = merge_allocated_ids(reloaded, summary2)
    assert state2["allocated_vp_ids"] == ["VP-002", "VP-003"]


def test_add_naming_a_previously_allocated_id_is_rejected() -> None:
    """LLM 复用上一轮的 VP id → 按「修改已有 VP」拒绝。"""
    from verification_plan_delta import parse_delta_payload

    plan = _plan(_vp("VP-001"))
    delta = parse_delta_payload({
        "add": [{
            "id": "VP-021",                       # ← 上一轮已经分出去过
            "title": "换个说法",
            "reason": "依据",
        }],
    }, plan, reserved_ids={"VP-021"})

    assert delta.added == []
    assert delta.rejected_modifications
    assert delta.rejected_modifications[0]["id"] == "VP-021"


def test_agent_delta_allocates_fresh_ids_across_rounds(tmp_path: Path) -> None:
    """端到端：增量 id 跨轮单调，且基础计划文件不被改写。

    单元测试只钉住纯函数；这里钉住**接线** —— 占位必须真的落进 delta
    state 并被下一轮读回来，否则同一个 id 照样会被分两轮。
    """
    from verification_agent import Orchestrator
    from verification_plan_delta import load_delta_state

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    # 2026-12-23：增量新增的 code_review 必须点名一个**仓库里真实存在**的
    # 审查对象文件 —— 代理的 project_dir 就是 tmp_path，所以那个文件得真的
    # 在那儿。
    (tmp_path / "tests" / "security").mkdir(parents=True)
    (tmp_path / "tests" / "security" / "example.py").write_text(
        "# reviewed\n", encoding="utf-8",
    )
    base = _plan(*[_vp(f"VP-{i:03d}") for i in range(1, 21)])
    plan_file = plan_dir / "verification_plan.json"
    plan_file.write_text(
        json.dumps(base, ensure_ascii=False), encoding="utf-8",
    )

    class _FakeCodingTool:
        def __init__(self) -> None:
            self.calls = 0

        def query_json(self, prompt, system_instruction=None, scene=None,
                       **kwargs):
            self.calls += 1
            return {
                "add": [{
                    "title": "新增行为的验收",
                    "reason": "本轮新增了任务，当前没有 VP 覆盖它",
                    "verification_method": "code_review",
                    # 定义三样缺一不可（见 ``missing_definition_fields``）：
                    # 缺任何一样这条新增都占不到号。
                    #
                    # 2026-12-23（合并 base 6fca90ee）：**新增**的 code_review
                    # 还必须点名审查对象（见 ``require_code_review_target``）——
                    # 所以这条判据写的是一个仓库里真实存在的路径，不是散文。
                    "expected_result": (
                        "审查对象：tests/security/example.py —— 判据"
                    ),
                }],
                "obsolete": [],
            }

    def _write_tasks(*ids: str) -> None:
        (plan_dir / "tasks.json").write_text(
            json.dumps(
                {"tasks": [{"id": i, "title": "任务"} for i in ids]},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    orch = Orchestrator(
        plan_dir=plan_dir, project_dir=tmp_path,
        coding_tool=_FakeCodingTool(),
    )

    # 第 1 轮：只记基线，不评估
    _write_tasks("1")
    orch._current_round = 1
    orch._maybe_evaluate_plan_delta(json.loads(json.dumps(base)))
    assert load_delta_state(plan_dir)["seen_task_ids"] == ["1"]

    # 第 2 轮：出现新任务 → 分配 VP-021
    _write_tasks("1", "repair-r1-01")
    orch._current_round = 2
    summary = orch._maybe_evaluate_plan_delta(json.loads(json.dumps(base)))
    assert [a["id"] for a in summary["added"]] == ["VP-021"]
    assert load_delta_state(plan_dir)["allocated_vp_ids"] == ["VP-021"]

    # 第 3 轮：又从**同一份基础计划**出发 → 必须拿到 VP-022
    _write_tasks("1", "repair-r1-01", "repair-r1-02")
    orch._current_round = 3
    summary = orch._maybe_evaluate_plan_delta(json.loads(json.dumps(base)))
    assert [a["id"] for a in summary["added"]] == ["VP-022"], (
        "the second delta round reused an id allocated by the first one"
    )

    # 占位（发号账本）落在 delta state —— 基础计划文件里是**这一轮增量
    # 落盘后的内容**，不是基础计划本身。
    #
    # 增量是**原子落盘**的（``apply_delta_persisted``）：作废下一轮就复活、
    # 替换 VP 跟着消失，都是"增量只活在内存里"造成的。所以磁盘上的计划
    # 带着本轮新增的 VP —— 而**发号账本**仍然只住在 delta state，基础计划
    # 里没有被写进任何"占位"。
    on_disk = json.loads(plan_file.read_text(encoding="utf-8"))
    assert [vp["id"] for vp in on_disk["verification_points"]] == [
        *[
            f"VP-{i:03d}" for i in range(1, 21)
        ],
        "VP-022",
    ], (
        "the delta is persisted into the plan file atomically, so the "
        "round's addition is on disk; the id ledger stays in delta state"
    )
    assert load_delta_state(plan_dir)["allocated_vp_ids"] == [
        "VP-021", "VP-022",
    ], (
        "the ledger of issued ids must outlive the round and must never "
        "lose an id that was already handed out"
    )


# ---------------------------------------------------------------------------
# full_ci 的判据载荷：ci_entry（2026-11-08，repair-04 / VP-024）
# ---------------------------------------------------------------------------
#
# VP-024 是 round 2 用来替换已废弃的 VP-022 时新增的那条 full_ci 验证点，
# 它**没有 ci_entry** —— 替换时漏抄了这个字段。于是整仓门禁（连同既有
# 500+ 用例的回归）一次都没跑过：那条 VP 在 schema 校验阶段就被拒了
# （``schema:ci_entry_missing``），一个用例都没派发。
#
# 根因在代码层：``vp_definition_gaps`` 只看 title 与 method，不看**方法自己
# 必需的字段**。于是这条没有 ci_entry 的 full_ci VP 在 ``apply_delta`` 里照样
# 拿到 id、落进计划 —— 判据没表达完整的条目进了计划。
#
# 下面这几条钉的是：full_ci 缺 ci_entry 就是**产不出完整定义**，它在发号之前
# 就该被拒（落进 ``rejected_definitionless``），而不是带着一个空壳 id 进计划。

#: 操作者重新声明时建议用的本地复刻入口（不外推探针分支、不外发）。
LOCAL_CI_ENTRY = "bash scripts/run_ci_lanes_in_container.sh unit e2e wallclock"


def test_full_ci_without_ci_entry_is_definitionless() -> None:
    """full_ci 缺 ci_entry = 产不出完整定义。

    整仓门禁的判定依据**就是**这条入口的退出码：没有入口，这条 VP 跑不出
    任何结论 —— 重做交付物也救不了它，只能由操作者重新表达。

    三种"没给入口"的写法都算没给：字段缺失、空串、纯空白；给了非空入口的
    同款条目仍然是完整定义（判据不能把合法的也拒掉）。
    """
    from verification_plan_delta import vp_definition_gaps

    without_entry = {
        "id": "VP-024",
        "title": "整仓门禁在 CI 复刻容器内全量跑绿",
        "verification_method": "full_ci",
    }

    gaps = vp_definition_gaps(dict(without_entry))

    assert gaps, (
        "a full_ci point without a ci_entry cannot be executed, so it is "
        "not a complete definition"
    )
    assert any("ci_entry" in gap for gap in gaps), (
        f"the gap must name the missing field; got {gaps!r}"
    )
    assert any("整仓门禁的判定依据" in gap for gap in gaps), (
        f"the gap must say why the entry is the criterion; got {gaps!r}"
    )

    for blank in ("", "   "):
        blank_gaps = vp_definition_gaps(dict(without_entry, ci_entry=blank))
        assert any("ci_entry" in gap for gap in blank_gaps), (
            f"ci_entry={blank!r} is not a usable entry; got {blank_gaps!r}"
        )

    with_entry = vp_definition_gaps(
        dict(without_entry, ci_entry=LOCAL_CI_ENTRY)
    )
    assert with_entry == [], (
        f"a full_ci point that names its entry is complete; got "
        f"{with_entry!r}"
    )


@pytest.mark.parametrize("entry", [None, 123, ["bash x.sh"]])
def test_a_non_string_ci_entry_is_a_gap_too(entry) -> None:
    """非字符串的 ci_entry 也算"没给入口"。

    ``verification_ci_runner.validate_vp`` 判的是同一件事（非空字符串）——
    两处口径必须一致，否则同一条 VP 在一处被判不可运行、在另一处被判完整。
    """
    from verification_plan_delta import vp_definition_gaps

    gaps = vp_definition_gaps({
        "id": "VP-024",
        "title": "整仓门禁",
        "verification_method": "full_ci",
        "ci_entry": entry,
    })

    assert any("ci_entry" in gap for gap in gaps), (
        f"ci_entry={entry!r} is not a usable entry; got {gaps!r}"
    )


def test_apply_delta_rejects_full_ci_addition_without_ci_entry() -> None:
    """没有 ci_entry 的 full_ci 新增：**连号都拿不到**。

    以前它照样拿到 id、落进计划（``rejected_definitionless`` 是空的）——
    于是计划里多了一条永远跑不出结论的整仓门禁，而门禁一次都没跑过。
    """
    from verification_plan_delta import apply_delta, parse_delta_payload

    plan = _plan(_vp("VP-001"))
    delta = parse_delta_payload({
        "add": [{
            "title": "整仓门禁全量跑绿", "reason": "PRD 第4节的整仓验收",
            "verification_method": "full_ci",
            "verification_phase": 2,
        }],
        "obsolete": [],
    }, plan)

    summary = apply_delta(plan, delta, round_number=2)

    assert summary["added"] == [], (
        "a full_ci addition without an entry cannot be executed, so it must "
        "not land in the plan"
    )
    assert [vp["id"] for vp in plan["verification_points"]] == ["VP-001"], (
        "a definition-less addition must not consume a VP id"
    )
    assert summary["allocated_vp_ids"] == [], (
        "the id ledger must not record an id that was never handed out"
    )
    assert len(summary["rejected_definitionless"]) == 1, (
        f"the rejection must leave a trace; got "
        f"{summary['rejected_definitionless']!r}"
    )
    gaps = summary["rejected_definitionless"][0]["gaps"]
    assert any("ci_entry" in gap for gap in gaps), (
        f"the rejection must say which field was missing; got {gaps!r}"
    )


def test_definition_gaps_existing_rules_unchanged() -> None:
    """加 ci_entry 这条判据**不能误伤**原有规则。

    空标题、非法 method 照旧是 gap；api_test、以及给了入口的 full_ci 照旧是
    完整定义（gaps == []）。

    ``code_review`` 自 2026-12-23 起多了一条：它的 ``expected_result`` 必须
    点名审查对象文件（见下面那条新规则）。所以这里的 ``code_review`` 夹具
    带着一条**点名到位**的判据 —— 它断言的是"别的规则没有误伤它"，不是"它
    没有别的规则"。

    ``require_code_review_target=True`` 是**开着**的：不打开的话，``code_review``
    这一支的 ``gaps == []`` 就是白纸一句（规则 1 没跑，断言恒真），这条用例
    什么也没钉住。
    """
    from verification_plan_delta import vp_definition_gaps

    empty_title = vp_definition_gaps({
        "id": "VP-900", "title": "  ", "verification_method": "api_test",
    })
    assert any("title" in gap for gap in empty_title), (
        f"an empty title is still a gap; got {empty_title!r}"
    )

    illegal_method = vp_definition_gaps({
        "id": "VP-901", "title": "整仓门禁", "verification_method": "retired_method",
    })
    assert any("verification_method" in gap for gap in illegal_method), (
        f"an unsupported method is still a gap; got {illegal_method!r}"
    )

    for method in ("api_test", "code_review"):
        gaps = vp_definition_gaps({
            "id": "VP-902", "title": "一条普通验证点", "verification_method": method,
            "expected_result": "审查对象：tests/security/example.py —— ① 判据",
        }, require_code_review_target=True)
        assert gaps == [], (
            f"{method} needs no extra payload; got {gaps!r}"
        )

    full_ci = vp_definition_gaps({
        "id": "VP-903", "title": "整仓门禁", "verification_method": "full_ci",
        "ci_entry": LOCAL_CI_ENTRY,
    })
    assert full_ci == [], (
        f"a full_ci point that names its entry is complete; got {full_ci!r}"
    )


def test_added_full_ci_keeps_the_ci_entry_it_declared() -> None:
    """增量写了 ci_entry，它就必须**原样**落进计划。

    不透传它，落地的新 VP 就是一条空壳：``vp_definition_gaps`` 会说
    "缺 ci_entry"，而增量 LLM 明明写了 —— 那条 gap 就是一句假话，操作者照着
    它重声明多少次都过不去。
    """
    from verification_ci_runner import validate_vp
    from verification_plan_delta import apply_delta, parse_delta_payload

    plan = _plan(_vp("VP-001"))
    delta = parse_delta_payload({
        "add": [{
            "title": "整仓门禁全量跑绿", "reason": "PRD 第4节的整仓验收",
            "verification_method": "full_ci",
            "verification_phase": 2,
            "ci_entry": LOCAL_CI_ENTRY,
        }],
        "obsolete": [],
    }, plan)

    summary = apply_delta(plan, delta, round_number=2)

    assert len(summary["added"]) == 1, (
        f"a full_ci addition that names its entry is runnable; got "
        f"{summary!r}"
    )
    new_vp = plan["verification_points"][-1]
    assert new_vp["verification_method"] == "full_ci"
    assert new_vp["ci_entry"] == LOCAL_CI_ENTRY, (
        "the declared entry must survive the delta; otherwise the landed "
        "point is an empty shell that can never run"
    )
    assert validate_vp(
        new_vp, project_dir=None, require_single_entry=False,
    ) == [], (
        "the landed point must pass the same schema check the runner uses"
    )


def test_the_dispatch_guard_also_refuses_a_hollow_full_ci_point() -> None:
    """分派前的护栏（``vp_dispatch_gaps``）走的是同一个判据。

    两条路径必须说同一件事：``apply_delta`` 在**发号之前**拒掉它，
    ``vp_dispatch_gaps`` 在**分派之前**拒掉它 —— 否则一条空壳 full_ci 仍
    能被派给执行器（2026-10-24 的 VP-031：空壳被按缺省方法派了出去）。
    """
    from verification_agent import vp_dispatch_gaps

    hollow = {
        "id": "VP-024",
        "title": "整仓门禁在 CI 复刻容器内全量跑绿",
        "verification_method": "full_ci",
    }

    gaps = vp_dispatch_gaps(dict(hollow), {"VP-024": dict(hollow)})

    assert gaps, (
        "a hollow full_ci point must not be dispatched: the framework would "
        "invent a criterion for it"
    )
    assert any("ci_entry" in gap for gap in gaps), (
        f"the gap must name the missing field; got {gaps!r}"
    )


def test_apply_delta_rejects_full_ci_addition_with_an_inconsistent_entry() -> None:
    """入口与验收文本对不上 —— 连号都拿不到（2026-11-09，VP-025）。

    以前这种形式冲突静默通过：``vp_definition_gaps`` 只看"是不是非空字符串"，
    于是 VP-025 那条入口写着绝对路径的 ``scripts/ci_gha.sh``、验收文本点名的
    却是 ``run_tests.sh`` 的判据照样拿号落进计划 —— 跑起来才发现入口跑的
    不是验收文本说的那件事。

    与"缺 ci_entry"同级：定义不完整就不该占号（占了号却不落进计划的占位，
    就是分配账本上的一个洞）。
    """
    from verification_plan_delta import apply_delta, parse_delta_payload

    plan = _plan(_vp("VP-001"))
    delta = parse_delta_payload({
        "add": [{
            "title": "整仓门禁全量跑绿", "reason": "PRD 第4节的整仓验收",
            "verification_method": "full_ci",
            "verification_phase": 2,
            "ci_entry": "bash /abs/scripts/ci_gha.sh",
            "expected_result": "run_tests.sh 全绿",
        }],
        "obsolete": [],
    }, plan)

    summary = apply_delta(plan, delta, round_number=2)

    assert summary["added"] == [], (
        "an entry that contradicts the criterion cannot be executed, so it "
        f"must not land in the plan; got {summary!r}"
    )
    assert [vp["id"] for vp in plan["verification_points"]] == ["VP-001"], (
        "an inconsistent addition must not consume a VP id"
    )
    assert summary["allocated_vp_ids"] == [], (
        "the id ledger must not record an id that was never handed out"
    )
    assert len(summary["rejected_definitionless"]) == 1, (
        f"the rejection must leave a trace; got "
        f"{summary['rejected_definitionless']!r}"
    )
    gaps = summary["rejected_definitionless"][0]["gaps"]
    assert any("repo-relative" in gap for gap in gaps), (
        f"the rejection must say the entry is not repo-relative; got {gaps!r}"
    )
    # 2026-12-14：这条判据被拒的理由**只有**绝对路径那一条了 —— 曾经还有
    # 一条「入口没跑点名的脚本」，那条**名字匹配**规则已被语义审计取代。
    assert not any("run_tests.sh" in gap for gap in gaps), (
        f"the removed script-name rule must not survive here; got {gaps!r}"
    )


def test_a_repo_relative_entry_covering_the_named_script_still_lands() -> None:
    """正向锚点：入口说得清时，这条新增照旧拿号落进计划。

    新规则不许把合法的判据也拒掉 —— 拒掉合法的增量，计划就永远长不出
    该长的验证点。
    """
    from verification_plan_delta import apply_delta, parse_delta_payload

    plan = _plan(_vp("VP-001"))
    delta = parse_delta_payload({
        "add": [{
            "title": "整仓门禁全量跑绿", "reason": "PRD 第4节的整仓验收",
            "verification_method": "full_ci",
            "verification_phase": 2,
            "ci_entry": "bash scripts/run_tests.sh",
            "expected_result": "run_tests.sh 全绿",
        }],
        "obsolete": [],
    }, plan)

    summary = apply_delta(plan, delta, round_number=2)

    assert len(summary["added"]) == 1, (
        f"a consistent full_ci addition is runnable; got {summary!r}"
    )
    new_vp = plan["verification_points"][-1]
    assert new_vp["ci_entry"] == "bash scripts/run_tests.sh", (
        "the declared entry must survive the delta"
    )
    assert new_vp["expected_result"] == "run_tests.sh 全绿", (
        "the declared criterion must survive the delta"
    )


# ---------------------------------------------------------------------------
# code_review 的审查对象（2026-12-23）
# ---------------------------------------------------------------------------
#
# 缺陷：增量新增的 code_review 验证点，``expected_result`` 里没有点名真正被
# 审查的仓库文件（只写了函数名、``<fake>/...`` 占位路径，以及判据括号里顺带
# 提到的工具脚本）。对题检查只以 ``expected_result`` 里**仓库中真实存在**的
# 路径作为「审查对象」—— 于是那个工具脚本被当成了审查对象，裁决没写它的
# 名字就被改判 FAILED。
#
# 修法在生成侧：不允许一条 code_review 的 expected_result 不点名审查对象
# 文件。
#
# 生效面（2026-12-23 收窄）：这条规则**只在"新增 VP"的判据校验里**跑 ——
# ``vp_definition_gaps(..., require_code_review_target=True)``，由
# ``apply_delta`` 打开。分派护栏（``verification_agent.vp_dispatch_gaps``）
# 走默认（关）：它校验的是**既有计划里的条目**，在那里跑这条规则等于追溯
# 否决老计划（散文判据的旧 code_review VP 会被整批判成 criterion_defect）。

#: 那条被误判的验证点（VP-042 形状）。
VP_042_EXPECTED_RESULT = (
    "审查权限隔离是否生效；判据⑤：工具脚本 scripts/ci/check_skips.py 也要看"
)
VP_042_TARGET_PATH = "tests/security/test_db_permissions.py"

#: 一条 2026-12-23 之前写下的**散文**判据：没有点名任何仓库文件路径。
#:
#: 这就是既有计划里 code_review VP 的常见形状（content-hub 那份计划 22 条
#: code_review 里有 18 条是它）。它必须**继续可分派** —— 规则只约束生成侧。
LEGACY_PROSE_EXPECTED_RESULT = (
    "citations.json 给出凭据服务的保存/查询实现出处：保存接口的响应体只含平台、"
    "凭据类型、脱敏摘要、状态与更新时间，不含提交的明文 secret"
)


def _code_review_vp(expected_result: str = VP_042_EXPECTED_RESULT, **extra):
    vp = {
        "id": "VP-042",
        "title": "数据库权限隔离",
        "verification_method": "code_review",
        "expected_result": expected_result,
        "related_prd_criteria": VP_042_TARGET_PATH,
    }
    vp.update(extra)
    return vp


def test_a_code_review_point_that_names_no_review_target_is_a_gap() -> None:
    """只写函数名/常量名 —— 没有点名审查对象文件。

    这条判据跑起来时，框架不知道"这次到底审了谁"：对题检查会拿判据里恰好
    存在的那个文件当审查对象，裁决没写它的名字就被改判 FAILED。

    ``require_code_review_target=True`` —— 这条规则**只在生成侧**跑（见本节
    顶上那段）。不传它就是默认关闭，判据不算 gap。
    """
    from verification_plan_delta import (
        VP_DEFINITION_GAP_CODE_CODE_REVIEW_NO_REVIEW_TARGET,
        vp_definition_gaps,
    )

    gaps = vp_definition_gaps(
        _code_review_vp("check_db_permissions() 里的 DB_ROLE 判断是否正确"),
        require_code_review_target=True,
    )

    assert any(
        gap.startswith(VP_DEFINITION_GAP_CODE_CODE_REVIEW_NO_REVIEW_TARGET)
        for gap in gaps
    ), (
        "a code_review criterion that names no review target is a gap; "
        f"got {gaps!r}"
    )


def test_a_placeholder_path_is_not_a_review_target() -> None:
    """``<fake>/...`` 这类仓库里不存在的占位路径不算点名。

    正控：把同一个路径换成真实存在的仓库文件，同一条判据就完整了。
    """
    from verification_plan_delta import (
        VP_DEFINITION_GAP_CODE_CODE_REVIEW_NO_REVIEW_TARGET,
        vp_definition_gaps,
    )

    gaps = vp_definition_gaps(
        _code_review_vp(
            "审查对象：<fake>/tests/security/test_db_permissions.py —— ① 权限隔离",
        ),
        require_code_review_target=True,
    )

    assert any(
        gap.startswith(VP_DEFINITION_GAP_CODE_CODE_REVIEW_NO_REVIEW_TARGET)
        for gap in gaps
    ), (
        "a placeholder path is not a review target; got "
        f"{gaps!r}"
    )

    # 正控：同样的形状，路径是真的。
    ok = vp_definition_gaps(
        _code_review_vp(
            "审查对象：tests/security/test_db_permissions.py —— ① 权限隔离",
        ),
        require_code_review_target=True,
    )
    assert ok == [], (
        f"naming a real repo path is a complete definition; got {ok!r}"
    )


def test_the_vp_042_shape_is_refused_when_it_names_only_a_tool_script() -> None:
    """VP-042 形状：判据里顺带提到的工具脚本被当成了审查对象。

    它**真实存在**，所以只按"点名了一个仓库路径"来判是拦不住它的 —— 真正
    拦住它的是第二条规则：审查对象必须落在**本轮改动范围**内。
    """
    from verification_plan_delta import (
        VP_DEFINITION_GAP_CODE_CODE_REVIEW_NO_REVIEW_TARGET,
        vp_definition_gaps,
    )

    gaps = vp_definition_gaps(
        _code_review_vp(),
        target_paths=[VP_042_TARGET_PATH],
        require_code_review_target=True,
    )

    assert any(
        gap.startswith(VP_DEFINITION_GAP_CODE_CODE_REVIEW_NO_REVIEW_TARGET)
        for gap in gaps
    ), (
        "naming a file this round did not touch is a gap; got "
        f"{gaps!r}"
    )
    assert any("本轮改动" in gap for gap in gaps), (
        f"the gap must say the target is out of this round's scope; got "
        f"{gaps!r}"
    )


def test_the_vp_042_shape_passes_once_it_names_the_changed_file() -> None:
    """正控：点名本轮真的改了的那个文件，这条判据就完整了。"""
    from verification_plan_delta import vp_definition_gaps

    gaps = vp_definition_gaps(
        _code_review_vp(
            "审查对象：tests/security/test_db_permissions.py —— ① 权限隔离",
        ),
        target_paths=[VP_042_TARGET_PATH],
        require_code_review_target=True,
    )

    assert gaps == [], (
        f"naming the file this round changed is a complete definition; got "
        f"{gaps!r}"
    )


def test_without_target_paths_only_the_first_rule_applies() -> None:
    """没给本轮改动范围时，只跑第一条规则 —— 第二条需要"本轮改了什么"。

    规则 1（点名审查对象）与规则 2（审查对象落在本轮改动范围内）不是一回事：
    规则 2 的前提是调用方知道本轮改了哪些文件，没给 ``target_paths`` 时它
    就没有依据，不该拦。

    规则 1 仍然跑 —— 它是**生成侧**的约束（``require_code_review_target``）。
    """
    from verification_plan_delta import vp_definition_gaps

    # 规则 2 不跑：点名了真实存在的路径，但没给本轮改动范围 → 不是 gap。
    ok = vp_definition_gaps(
        _code_review_vp(
            "审查对象：tests/security/test_db_permissions.py —— ① 权限隔离",
        ),
        require_code_review_target=True,
    )
    assert ok == [], (
        "without target_paths rule 2 does not apply, and rule 1 is "
        f"satisfied here; got {ok!r}"
    )

    # 规则 1 仍然跑：点不到名 → 还是 gap。
    gaps = vp_definition_gaps(
        _code_review_vp("check_db_permissions() 里的 DB_ROLE 判断是否正确"),
        require_code_review_target=True,
    )
    assert any(
        "code_review_no_review_target" in gap for gap in gaps
    ), (
        "without target_paths rule 1 still applies; got "
        f"{gaps!r}"
    )


def test_a_review_target_that_does_not_exist_in_the_repo_is_not_a_target(
    tmp_path: Path,
) -> None:
    """给了仓库根时，点名的路径必须在仓库里**真实存在**。

    正控：同一个路径在仓库里真的存在，同一条判据就完整了。
    """
    from verification_plan_delta import vp_definition_gaps

    repo = tmp_path / "repo"
    (repo / "tests" / "security").mkdir(parents=True)
    (repo / "tests" / "security" / "test_db_permissions.py").write_text(
        "# real\n", encoding="utf-8",
    )

    missing = vp_definition_gaps(
        _code_review_vp(
            "审查对象：tests/security/test_not_there.py —— ① 权限隔离",
        ),
        repo_root=repo,
        require_code_review_target=True,
    )
    assert missing, (
        "a path that does not exist in the repo is not a review target; got "
        f"{missing!r}"
    )

    present = vp_definition_gaps(
        _code_review_vp(
            "审查对象：tests/security/test_db_permissions.py —— ① 权限隔离",
        ),
        repo_root=repo,
        require_code_review_target=True,
    )
    assert present == [], (
        f"a path that exists in the repo is a review target; got {present!r}"
    )


def test_apply_delta_refuses_a_code_review_point_with_no_review_target() -> None:
    """点不到名的 code_review —— 连号都拿不到（发号之前拦下）。

    与"缺 ci_entry 的 full_ci"同级：定义不完整就不该占号（占了号却不落进
    计划的占位，就是分配账本上的一个洞）。
    """
    from verification_plan_delta import apply_delta, parse_delta_payload

    plan = _plan(_vp("VP-001"))
    delta = parse_delta_payload({
        "add": [{
            "title": "数据库权限隔离审查",
            "reason": "repair-r1-02 改了权限校验，需要审一遍",
            "verification_method": "code_review",
            "expected_result": VP_042_EXPECTED_RESULT,
        }],
        "obsolete": [],
    }, plan)

    summary = apply_delta(
        plan, delta, round_number=2,
        target_paths=[VP_042_TARGET_PATH],
    )

    assert summary["added"] == [], (
        "a code_review point that names no review target must not land in "
        f"the plan; got {summary!r}"
    )
    assert [vp["id"] for vp in plan["verification_points"]] == ["VP-001"], (
        "a refused addition must not consume a VP id"
    )
    assert summary["allocated_vp_ids"] == [], (
        "the id ledger must not record an id that was never handed out"
    )
    assert len(summary["rejected_definitionless"]) == 1, (
        f"the rejection must leave a trace; got "
        f"{summary['rejected_definitionless']!r}"
    )
    gaps = summary["rejected_definitionless"][0]["gaps"]
    assert any("审查对象" in gap for gap in gaps), (
        f"the rejection must say the review target is missing; got {gaps!r}"
    )


def test_apply_delta_lands_a_code_review_point_that_names_the_target() -> None:
    """正控：点名到位的 code_review 照旧拿号落进计划。

    新规则不许把合法的判据也拒掉 —— 拒掉合法的增量，计划就永远长不出该长
    的验证点。
    """
    from verification_plan_delta import apply_delta, parse_delta_payload

    plan = _plan(_vp("VP-001"))
    delta = parse_delta_payload({
        "add": [{
            "title": "数据库权限隔离审查",
            "reason": "repair-r1-02 改了权限校验，需要审一遍",
            "verification_method": "code_review",
            "expected_result": (
                "审查对象：tests/security/test_db_permissions.py —— ① 权限隔离"
            ),
        }],
        "obsolete": [],
    }, plan)

    summary = apply_delta(
        plan, delta, round_number=2,
        target_paths=[VP_042_TARGET_PATH],
    )

    assert len(summary["added"]) == 1, (
        f"a code_review addition that names its target is runnable; got "
        f"{summary!r}"
    )
    new_vp = plan["verification_points"][-1]
    assert new_vp["verification_method"] == "code_review"
    assert VP_042_TARGET_PATH in new_vp["expected_result"]


def test_the_other_methods_are_not_touched_by_the_review_target_rule() -> None:
    """api_test / full_ci 不受新规则影响。

    负控：新规则只对 code_review 生效 —— 别的方法的判据里没有仓库路径，
    也不该因此被判成 gap。开关**打开**着（生成侧就是这个状态）。
    """
    from verification_plan_delta import vp_definition_gaps

    api = vp_definition_gaps({
        "id": "VP-101", "title": "一条接口验收", "verification_method": "api_test",
        "request": {"method": "GET", "url": "http://x/y"},
        "assertions": [{"name": "状态码", "status": 200}],
    }, target_paths=[VP_042_TARGET_PATH], require_code_review_target=True)
    assert api == [], f"api_test is untouched by the review-target rule; got {api!r}"

    ci = vp_definition_gaps({
        "id": "VP-102", "title": "整仓门禁", "verification_method": "full_ci",
        "ci_entry": LOCAL_CI_ENTRY,
    }, target_paths=[VP_042_TARGET_PATH], require_code_review_target=True)
    assert ci == [], f"full_ci is untouched by the review-target rule; got {ci!r}"


def test_a_legacy_prose_code_review_point_is_not_retroactively_refused() -> None:
    """旧计划里的散文判据**不追溯**否决 —— 但新增时仍被拒。

    这条规则的目标是**生成侧**：新生成的 ``code_review`` 必须点名审查对象。
    它一旦在**分派护栏**上生效（``vp_dispatch_gaps`` 走的是同一个判据），
    就会把既有计划里的旧式散文 VP 整批判成 BLOCKED / criterion_defect ——
    content-hub 那份计划 22 条 code_review 里有 18 条是散文判据。

    负控：分派不被拦（默认判据 + 真正的分派护栏）。
    正控：同一条 VP 走 ``apply_delta`` 新增时仍被拒（生成侧仍拦）。
    """
    from verification_agent import vp_dispatch_gaps
    from verification_plan_delta import (
        VP_DEFINITION_GAP_CODE_CODE_REVIEW_NO_REVIEW_TARGET,
        apply_delta,
        parse_delta_payload,
        vp_definition_gaps,
    )

    legacy = _code_review_vp(LEGACY_PROSE_EXPECTED_RESULT)

    # 负控（分派路径）：默认判据不跑规则 1。
    assert vp_definition_gaps(dict(legacy)) == [], (
        "the default judgement must not refuse a legacy prose code_review; "
        f"got {vp_definition_gaps(dict(legacy))!r}"
    )

    # 负控（真正的分派护栏）：老计划里的旧 VP 照常可分派。
    dispatch_gaps = vp_dispatch_gaps(
        dict(legacy), {"VP-042": dict(legacy)},
    )
    assert dispatch_gaps == [], (
        "the dispatch guard must not refuse a legacy prose code_review; "
        f"got {dispatch_gaps!r}"
    )

    # 正控（生成侧）：同一条判据**新增**时仍被拒 —— 它连号都拿不到。
    plan = _plan(_vp("VP-001"))
    delta = parse_delta_payload({
        "add": [{
            "title": "凭据服务审查",
            "reason": "本轮改了凭据服务，需要审一遍",
            "verification_method": "code_review",
            "expected_result": LEGACY_PROSE_EXPECTED_RESULT,
        }],
        "obsolete": [],
    }, plan)

    summary = apply_delta(plan, delta, round_number=2)

    assert summary["added"] == [], (
        "a newly added code_review must still name its review target; "
        f"got {summary!r}"
    )
    assert summary["allocated_vp_ids"] == [], (
        "a refused addition must not consume a VP id"
    )
    assert len(summary["rejected_definitionless"]) == 1, (
        f"the rejection must leave a trace; got "
        f"{summary['rejected_definitionless']!r}"
    )
    gaps = summary["rejected_definitionless"][0]["gaps"]
    assert any(
        gap.startswith(VP_DEFINITION_GAP_CODE_CODE_REVIEW_NO_REVIEW_TARGET)
        for gap in gaps
    ), (
        f"the rejection must name the missing review target; got {gaps!r}"
    )


def test_build_delta_prompt_shows_the_files_to_modify_of_the_new_tasks() -> None:
    """任务清单里必须带 ``files_to_modify``。

    增量 LLM 看不见本轮改了哪个文件，就只能猜 —— 或者写一个 ``<fake>/...``
    占位路径。"点名审查对象"这条硬规则无从遵守。
    """
    from verification_plan_delta import build_delta_prompt

    prompt = build_delta_prompt(
        _plan(),
        [{
            "id": "repair-r1-02",
            "title": "修权限隔离",
            "description": "把权限校验补上",
            "files_to_modify": [
                "tests/security/test_db_permissions.py",
                "backend/security.py",
            ],
        }],
        [],
        round_number=2,
    )

    assert "files_to_modify" in prompt, prompt[-1500:]
    assert "tests/security/test_db_permissions.py" in prompt, prompt[-1500:]
    assert "backend/security.py" in prompt, prompt[-1500:]


def test_build_delta_prompt_tolerates_a_task_without_files_to_modify() -> None:
    """任务没声明 ``files_to_modify`` 时不报错 —— 只是少一列。"""
    from verification_plan_delta import build_delta_prompt

    prompt = build_delta_prompt(
        _plan(),
        [{"id": "repair-r1-02", "title": "修权限隔离", "description": "补上校验"}],
        [],
        round_number=2,
    )

    assert "repair-r1-02" in prompt
    assert "修权限隔离" in prompt


def test_the_delta_system_prompt_states_the_code_review_review_target_rule() -> None:
    """增量提示词必须教这条规则 —— 模型看不到的规则不会被遵守。"""
    from verification_plan_delta import DELTA_SYSTEM_PROMPT

    assert "code_review" in DELTA_SYSTEM_PROMPT
    assert "审查对象" in DELTA_SYSTEM_PROMPT, (
        "the delta prompt must tell the model to name the review target"
    )
    # 负向约束也要写进去：占位路径与"顺带提到的工具脚本"都不算点名。
    assert "占位" in DELTA_SYSTEM_PROMPT, (
        "the delta prompt must say a placeholder path is not a review target"
    )
    assert "顺带" in DELTA_SYSTEM_PROMPT, (
        "the delta prompt must say a tool script mentioned in passing is not "
        "a review target"
    )
    # 示例的形状：JSON schema 里的 expected_result 必须点名审查对象。
    assert '"expected_result": "审查对象：' in DELTA_SYSTEM_PROMPT, (
        "the JSON example must show the named-review-target shape"
    )


def test_the_verification_plan_system_prompt_states_the_same_rule() -> None:
    """初始计划路径（``prompts.py``）必须说同一件事。

    两条生成路径（初始计划 / 增量）产出的是同一种验证点 —— 规则不一样，
    就会出现"初始计划写对了、增量写错了"的缝。
    """
    from prompts import VERIFICATION_PLAN_SYSTEM_PROMPT

    assert "code_review" in VERIFICATION_PLAN_SYSTEM_PROMPT
    assert "审查对象" in VERIFICATION_PLAN_SYSTEM_PROMPT, (
        "the plan prompt must tell the model to name the review target"
    )
    assert "占位" in VERIFICATION_PLAN_SYSTEM_PROMPT, (
        "the plan prompt must say a placeholder path is not a review target"
    )
