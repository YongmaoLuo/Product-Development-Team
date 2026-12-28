"""covers 缺失 fail-closed 与可观测原因（缺陷 3）。

背景（2026-12-20）
------------------
缺陷 3：``may_reuse``（:func:`verification_round_scope.may_reuse`）在
``covers_paths`` 为空时**静默回退** —— "作者没声明范围"与"范围与变更集不相交"
在读侧长得一模一样，都是"不复用"。于是"这条验证点没有范围"这个**计划缺陷**
被降级成了"每轮重跑"，从日志与报告里读不出来（读侧只看得见"没复用"，
看不见"为什么没复用"）。

契约（arch 决策点 6）
---------------------
* :func:`may_reuse` 仍是**布尔**判据 —— 缺范围 → ``False``（不复用）；
* 新增 :func:`covers_missing_reason` 回答"为什么"：缺范围 → ``"covers_missing"``；
* 执行器把这条原因**暴露出来**（可读），不自己静默回退；
* **存量** ``verification_plan.json`` 一律不改：不回填、不重写 —— 前后
  sha256 逐字节一致（存量计划里缺 covers 的验证点按 fail closed 处理，
  但**不许**为了让它"好看"而改写盘上的文件）。

测试命令::

    cd backend && python3 -m pytest tests/unit/test_covers_fail_closed_vloop_fixes.py -v
"""

from __future__ import annotations

import hashlib
import json
import logging
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

# ``backend/`` 进 sys.path，``import verification_executor`` 才成立 ——
# 与仓库里其它测试文件同一套做法，从哪个目录起 pytest 都一样。
_BACKEND_DIR = Path(__file__).resolve().parents[2]
_REPO_ROOT = _BACKEND_DIR.parent
for _entry in (_BACKEND_DIR, _REPO_ROOT):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

import server as server_mod  # noqa: E402,F401  (imported for its side effect)
from verification_executor import (  # noqa: E402
    COVERS_MISSING_REASON,
    VerificationExecutor,
)
from verification_round_scope import (  # noqa: E402
    covers_missing_reason,
    may_reuse,
    record_round_scope,
)

pytestmark = pytest.mark.unit

#: 计划 id（每个用例一份独立的 plan 目录，所以 id 相同也不会串行）。
PLAN_ID = "covers-fail-closed"

#: 当前轮与上一轮。上一轮是 1 —— 1 是正数，不是假值。
CURRENT_ROUND = 2
PREV_ROUND = 1

#: 本轮改到的文件 —— 落在下面的范围**之内**（与范围相交 → 不可复用）。
CHANGED = ("backend/verification/worker.py",)

#: 本轮改到的文件 —— 与范围**不相交**，也不命中共享面（可复用的那一种）。
DISJOINT = ("backend/server.py",)

#: 一条验证点**声明了**的范围（目录前缀）。
COVERS = ("backend/verification/",)


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _plan(*vp_ids: str, covers: Optional[Dict[str, List[str]]] = None) -> Dict[str, Any]:
    """一份只含给定验证点的计划。

    ``covers`` 里没提到的验证点**不带** ``covers_paths`` 键 —— 那正是
    "作者没声明范围"的形状（缺键与空列表同义）。
    """
    scope = covers or {}
    vps: List[Dict[str, Any]] = []
    for vp_id in vp_ids:
        vp: Dict[str, Any] = {
            "id": vp_id,
            "title": f"验证点 {vp_id}",
            "related_prd_criteria": ["AC-001"],
            "verification_method": "api_test",
            "verification_phase": 1,
            "priority": "medium",
            "expected_result": "通过",
        }
        if vp_id in scope:
            vp["covers_paths"] = list(scope[vp_id])
        vps.append(vp)
    return {
        "plan_id": PLAN_ID,
        "vps": vps,
        "criteria": [{"id": "AC-001", "text": "系统可用"}],
    }


def _verdict(
    vp_id: str,
    status: str = "PASSED",
    *,
    round_no: int = PREV_ROUND,
    covers: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """一条裁决。``covers`` 传 ``[]`` = 没声明范围（缺范围的那一种）。"""
    return {
        "vp_id": vp_id,
        "status": status,
        "reasons": [f"{status} in round {round_no}"],
        "evidence": {},
        "round": round_no,
        "covers_paths": list(covers if covers is not None else COVERS),
    }


def _plan_dir(tmp_path: Path) -> Path:
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    return plan_dir


def _write_scope(plan_dir: Path, round_no: int, changed: Any = ()) -> None:
    """记下某一轮的轮次作用域（HEAD / 上一轮 HEAD / 变更集）。"""
    record_round_scope(
        plan_dir,
        round_no,
        head_sha=f"sha-of-round-{round_no}",
        prev_head_sha=f"sha-of-round-{max(round_no - 1, 0)}",
        changed=changed,
    )


async def _runner(vp: Dict[str, Any]) -> Dict[str, Any]:
    """本文件不真跑验证点 —— 这个 runner 只是为了让构造器有东西可包。"""
    return {"status": "PASSED", "reasons": ["ok"], "evidence": {}}


def _executor(
    plan_dir: Path,
    plan: Dict[str, Any],
    *,
    round_no: Optional[int] = CURRENT_ROUND,
    project_dir: Optional[Path] = None,
) -> VerificationExecutor:
    return VerificationExecutor(
        verification_plan=plan,
        plan_id=PLAN_ID,
        plan_dir=plan_dir,
        sub_agent_runner=_runner,
        verif_repo=None,
        round_no=round_no,
        project_dir=project_dir,
    )


def _project_tree(tmp_path: Path) -> Path:
    """一棵最小的项目树：``backend/verification/worker.py`` 存在，其余不存在。"""
    project = tmp_path / "project"
    (project / "backend" / "verification").mkdir(parents=True)
    (project / "backend" / "verification" / "worker.py").write_text(
        "x = 1\n", encoding="utf-8",
    )
    return project


#: 范围指向树内**不存在**的路径 —— 第三种输入形态。
MISSING_PATH = "backend/definitely_not_a_dir_zzz"


# ---------------------------------------------------------------------------
# 1. 判定内核：缺 covers → False + covers_missing
# ---------------------------------------------------------------------------


def test_may_reuse_empty_covers_is_false_with_covers_missing() -> None:
    """空 covers → 不复用，且原因读得出是 ``covers_missing``。

    布尔判据与"为什么"分开：``may_reuse`` 答"能不能复用"，新增的
    ``covers_missing_reason`` 答"是不是因为没声明范围"。缺范围与"范围与
    变更集相交"必须能分开 —— 否则前者被静默降级成后者。
    """
    prev_status = "PASSED"
    covers_paths: List[str] = []
    shared_hit = False

    assert may_reuse(prev_status, covers_paths, CHANGED, shared_hit) is False
    assert (
        covers_missing_reason(prev_status, covers_paths, CHANGED, shared_hit)
        == "covers_missing"
    )
    # 缺键（``None``）与空列表同义。
    assert covers_missing_reason(prev_status, None, CHANGED, shared_hit) == "covers_missing"

    # 范围齐全 → 没有"缺范围"这条原因；其它不可复用的理由照旧。
    assert covers_missing_reason(prev_status, list(COVERS), CHANGED, shared_hit) is None
    assert (
        may_reuse(prev_status, list(COVERS), DISJOINT, shared_hit) is True
    )
    assert may_reuse(prev_status, list(COVERS), CHANGED, shared_hit) is False


# ---------------------------------------------------------------------------
# 2. 执行器：拒绝复用 + 原因可读
# ---------------------------------------------------------------------------


def test_executor_fail_closed_reason_is_visible(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """执行器对缺范围的验证点：拒绝复用，且**原因读得出来**。

    读侧能读到三样东西：判定（``covers_missing``）、执行器记下的原因表、
    以及日志里的原因字样。三样都缺就等于"静默回退"。
    """
    # 计划里没声明范围，裁决里也没有 → 三个来源都答不出来。
    plan = _plan("VP-001")
    plan_dir = _plan_dir(tmp_path)
    # 上一轮也要有自己的作用域记录 —— 「上一轮」现在按**轮次实例**说：
    # 执行顺序上紧挨着当前轮的那一个。没有它就**没有**上一轮，拒绝复用的
    # 原因会退化成「没有上一轮」，``covers_missing`` 就读不出来了。
    _write_scope(plan_dir, PREV_ROUND)
    _write_scope(plan_dir, CURRENT_ROUND, CHANGED)
    ex = _executor(plan_dir, plan)
    ex._adopt_loaded_verdicts(
        [("VP-001", _verdict("VP-001", "PASSED", round_no=PREV_ROUND, covers=[]))]
    )

    with caplog.at_level(logging.WARNING):
        reused = ex._seed_reused_verdicts(PREV_ROUND)

    assert reused == set(), "缺范围 → 拒绝复用"
    assert ex._covers_missing_reason_for_vp("VP-001") == "covers_missing"
    assert ex.covers_missing_reasons()["VP-001"] == "covers_missing"
    assert "covers_missing" in caplog.text, (
        f"the refusal reason must be readable in the log: {caplog.text!r}"
    )
    # 模块级的标识与判定内核是同一个值。
    assert COVERS_MISSING_REASON == "covers_missing"


# ---------------------------------------------------------------------------
# 3. 存量验证计划只读：不回填、不改写
# ---------------------------------------------------------------------------


def test_existing_verification_plan_sha256_unchanged(tmp_path: Path) -> None:
    """存量 ``verification_plan.json`` 前后 sha256 逐字节一致。

    存量计划里缺 covers 的验证点**按缺 covers 处理**（fail closed），但
    **不许**为了让它"好看"而回填 —— 回填就是改写历史计划的内容。
    """
    plan_dir = _plan_dir(tmp_path)
    legacy = {
        "verification_points": [
            {
                "id": "VP-001",
                "title": "存量验证点",
                "verification_method": "api_test",
                "expected_result": "通过",
                "related_prd_criteria": ["AC-001"],
            },
        ],
        "criteria": [{"id": "AC-001", "text": "系统可用"}],
    }
    plan_file = plan_dir / "verification_plan.json"
    original = json.dumps(legacy, ensure_ascii=False, indent=2).encode("utf-8")
    plan_file.write_bytes(original)
    before = hashlib.sha256(plan_file.read_bytes()).hexdigest()

    plan = _plan("VP-001")
    # 上一轮也要有自己的作用域记录 —— 「上一轮」现在按**轮次实例**说：
    # 执行顺序上紧挨着当前轮的那一个。没有它就**没有**上一轮，拒绝复用的
    # 原因会退化成「没有上一轮」，``covers_missing`` 就读不出来了。
    #
    # 两条记录都写在执行器**之前**：执行器一构造就要读盘上的实例记录来回答
    # 「本轮是哪一个」「上一轮是哪一个」。写在之后就晚了 —— 那时执行器读到的
    # 是空的实例表，复用判据根本走不起来（这条用例于是**空转**：它断言的
    # ``covers_missing`` 是读侧现算的，与复用判据有没有跑过无关）。
    _write_scope(plan_dir, PREV_ROUND)
    _write_scope(plan_dir, CURRENT_ROUND, CHANGED)
    ex = _executor(plan_dir, plan)
    ex._adopt_loaded_verdicts(
        [("VP-001", _verdict("VP-001", "PASSED", round_no=PREV_ROUND, covers=[]))]
    )

    # 走一遍所有读范围的入口（复用判定 + 盖章 + 盘上计划读取）。
    ex._seed_reused_verdicts(PREV_ROUND)
    # 复用判据**自己**记下的拒绝理由 —— 此刻另外两个读入口（盖章、盘上
    # 计划读取）还没跑过，所以这条记录只可能来自复用判据。
    #
    # 这一条钉住的是「复用判据真的跑了」：只断言读侧那条
    # ``_covers_missing_reason_for_vp`` 的话，即使复用判据一步没走
    # （没有上一轮 → 早退）这条用例也是绿的 —— 它于是**空转**。
    assert ex.covers_missing_reasons().get("VP-001") == "covers_missing", (
        "the reuse judgement must have run and recorded its refusal: "
        f"{ex.covers_missing_reasons()!r}"
    )
    ex._stamp_covers_paths("VP-001", _verdict("VP-001", "PASSED", covers=[]))
    ex._disk_plan_covers_paths()

    after = hashlib.sha256(plan_file.read_bytes()).hexdigest()
    assert after == before, "存量验证计划不许被回填 / 改写"
    assert plan_file.read_bytes() == original
    # 缺范围这件事照样被读出来（读侧 fail closed，文件不动）。
    assert ex._covers_missing_reason_for_vp("VP-001") == "covers_missing"


# ---------------------------------------------------------------------------
# 4. 畸形范围：按缺 covers 处理，且不抛异常
# ---------------------------------------------------------------------------


def test_malformed_scope_treated_as_covers_missing() -> None:
    """范围/变更集形状认不出来 → 当"缺范围"，**不许抛异常**。

    畸形持久化输入必须走到"拒绝"这一侧（fail closed），而不是把执行器
    带崩 —— 崩了就是另一种 fail-open：这一轮什么都不复用，但也没人说得清
    发生了什么。
    """
    for malformed in (123, {"backend": "x"}, object(), [None, 5, ""], ("   ",)):
        assert (
            covers_missing_reason("PASSED", malformed, CHANGED, False)
            == "covers_missing"
        ), f"malformed covers must read as covers_missing: {malformed!r}"
        assert may_reuse("PASSED", malformed, CHANGED, False) is False

    # 畸形变更集 → "不知道变了什么" → 同样拒绝复用（不抛异常）。
    assert may_reuse("PASSED", list(COVERS), 123, False) is False
    assert covers_missing_reason("PASSED", list(COVERS), 123, False) is None


# ---------------------------------------------------------------------------
# 5. 第三种形态：范围指向树内**不存在**的路径
# ---------------------------------------------------------------------------


def test_covers_pointing_at_a_missing_path_is_not_reusable(tmp_path: Path) -> None:
    """范围指向树内不存在的路径 → 不复用，且原因读得出（covers_missing）。

    第三种形态：范围不空、形状也认得出来，但它指向的路径在项目树里**不
    存在**。这样的范围永远匹配不上任何变更路径 —— 它等于"没有范围"，
    只是**看起来像**声明过。读侧必须按 fail closed 处理：拒绝复用，且
    原因要能说清是"路径不存在"（``path_not_found``），而不只是"缺范围"。
    """
    project = _project_tree(tmp_path)
    covers = [MISSING_PATH]
    # 变更集与范围**不相交**：唯一该拒绝的理由只能是"路径不存在"。
    changed = ["backend/server.py"]

    assert may_reuse(
        "PASSED", covers, changed, False, project_root=project,
    ) is False, "指向不存在路径的范围不得被复用"

    reason = covers_missing_reason(
        "PASSED", covers, changed, False, project_root=project,
    )
    assert reason is not None, "路径不存在这件事必须读得出"
    assert "covers_missing" in reason, reason
    assert "path_not_found" in reason, reason
    assert MISSING_PATH in reason, reason

    # 指向**存在**的具体文件不受这条判据影响（口径不被放宽）。
    # 2026-12-28：范围只接受具体文件 —— 这里用树里真实存在的一个文件。
    ok_reason = covers_missing_reason(
        "PASSED", ["backend/verification/worker.py"], changed, False,
        project_root=project,
    )
    assert ok_reason is None, ok_reason
    assert may_reuse(
        "PASSED", ["backend/verification/worker.py"], changed, False,
        project_root=project,
    ) is True


def test_executor_refuses_reuse_for_a_missing_covers_path(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """执行器：范围指向不存在的路径 → 拒绝复用 + 原因可读。

    原因字符串带既有匹配口径（``covers_missing``）与可读细节
    （``path_not_found``），日志里读得到 —— 静默回退等于没修。
    """
    project = _project_tree(tmp_path)
    plan_dir = _plan_dir(tmp_path)
    # 上一轮也要有自己的作用域记录 —— 「上一轮」现在按**轮次实例**说：
    # 执行顺序上紧挨着当前轮的那一个。没有它就**没有**上一轮，拒绝复用的
    # 原因会退化成「没有上一轮」，``covers_missing`` 就读不出来了。
    _write_scope(plan_dir, PREV_ROUND)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT)
    plan = _plan("VP-001", covers={"VP-001": [MISSING_PATH]})
    ex = _executor(plan_dir, plan, project_dir=project)
    ex._adopt_loaded_verdicts([
        (
            "VP-001",
            _verdict(
                "VP-001", "PASSED", round_no=PREV_ROUND, covers=[MISSING_PATH],
            ),
        ),
    ])

    with caplog.at_level(logging.WARNING):
        reused = ex._seed_reused_verdicts(PREV_ROUND)

    assert reused == set(), "指向不存在路径的范围不得被复用"
    reason = ex.covers_missing_reasons().get("VP-001", "")
    assert "covers_missing" in reason, reason
    assert "path_not_found" in reason, reason
    assert "covers_missing" in caplog.text, caplog.text


def test_report_renders_the_covers_refusal_reason() -> None:
    """被拒的验证点与它的原因出现在**渲染出的验证报告**里。

    原因此前只落在执行日志里：报告构建链无人读它，于是"这条验证点没有
    范围"这个计划缺陷在报告里查不到 —— 报告看上去一切正常。
    """
    from verification_report_md import render

    report = {
        "final_verdict": "passed",
        "verification_results": [
            {"id": "VP-001", "status": "PASSED", "actual_result": "ok"},
        ],
        "covers_missing_reasons": {
            "VP-002": f"covers_missing:path_not_found:{MISSING_PATH}",
        },
    }

    markdown = render(report)

    assert "VP-002" in markdown, markdown
    assert "covers_missing" in markdown, markdown
    assert "path_not_found" in markdown, markdown
    assert MISSING_PATH in markdown, markdown


# ---------------------------------------------------------------------------
# 6. 供数链路：原因真的进了这一轮的报告（不是只测渲染函数）
# ---------------------------------------------------------------------------


def test_loop_writes_the_refusal_reason_into_the_plan_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """轮次报告里的原因 → 盘上的报告 JSON + 它的 Markdown 视图 + 计划日志。

    钉的是**链路**而不是渲染函数：原因此前只活在执行日志里 —— 报告构建链
    无人读它，报告看上去一切正常，"这条验证点没有可用范围"这个计划缺陷就
    查不到。这条链断掉的样子，正是这里钉住的东西。
    """
    from verification_loop import _record_round_covers_missing

    # 计划日志按 ``PDT_PLANS_DIR`` 定位（``execution_logger`` 的解析口径）。
    monkeypatch.setenv("PDT_PLANS_DIR", str(tmp_path))
    plan_dir = tmp_path / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "verification_report.json").write_text(
        json.dumps({"final_verdict": "passed"}, ensure_ascii=False),
        encoding="utf-8",
    )

    reasons = {"VP-002": f"covers_missing:path_not_found:{MISSING_PATH}"}
    recorded = _record_round_covers_missing(
        PLAN_ID, plan_dir, {"covers_missing_reasons": reasons},
    )

    assert recorded == reasons, recorded

    on_disk = json.loads(
        (plan_dir / "verification_report.json").read_text(encoding="utf-8")
    )
    assert on_disk["covers_missing_reasons"] == reasons, on_disk

    markdown = (plan_dir / "verification-report.md").read_text(encoding="utf-8")
    assert "covers_missing" in markdown, markdown
    assert MISSING_PATH in markdown, markdown

    log_text = (plan_dir / "execution.log").read_text(encoding="utf-8")
    assert "covers_missing" in log_text, log_text
    assert MISSING_PATH in log_text, log_text


def test_loop_leaves_an_already_reported_reason_untouched(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """源报告里已经带着原因 → 不重复写（既有报告逐字节不变）。"""
    from verification_loop import _record_round_covers_missing

    monkeypatch.setenv("PDT_PLANS_DIR", str(tmp_path))
    plan_dir = tmp_path / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    reasons = {"VP-002": f"covers_missing:path_not_found:{MISSING_PATH}"}
    report_file = plan_dir / "verification_report.json"
    report_file.write_text(
        json.dumps(
            {"final_verdict": "passed", "covers_missing_reasons": reasons},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    before = report_file.read_bytes()

    _record_round_covers_missing(
        PLAN_ID, plan_dir, {"covers_missing_reasons": reasons},
    )

    assert report_file.read_bytes() == before, "已经带着原因的报告不许被改写"
