"""作废验证点的旧判词不能把一轮全绿的验证判成失败（2026-12-15 事故）。

背景
====

计划 ``20261210-refiner-dep-graph-convergence`` 的验证轮 3（2026-12-15
04:16–06:05）**判了 56 个验证点，56 个全 PASSED**（轮次日志里 56 条
``vp_complete``，无一不是 PASSED）。但这一轮写出来的报告说的是
``overall_status: FAILED``，而报告里有 **59** 条 ``verification_results`` ——
比这一轮判过的多 **3** 条：VP-019 / VP-026 / VP-027。

这 3 条是计划在第 1 轮就作废掉的判据（``obsolete: true``、
``obsoleted_round: 1``），本轮**没有执行**（轮次日志里没有它们的任何执行
事件），VP-027 那条写的是 2026-12-13 一次远端 CI 的**旧**判词（那次 CI 的
根因早已修好，该用例现在 6 passed）。

于是判据层走的是失败路径：失败集合里只有这些作废点 → 修复任务 0 条 →
自动循环问了一句「1 个失败项（VP-027）」的死胡同问题 → 计划死在
``verification_repairing``。**一轮全绿的验证被判成失败，连续三轮
（12-13 / 12-14 / 12-15）都是同一个原因。**

这 3 条判词是**怎么**进报告的
==========================

不是账本带进来的：

* 本轮的信封（这一轮判过什么的账）里**只有 56 条**，没有这 3 条
  （``executor_facts.jsonl``：epoch 34 / seq 4210，``verification_points``
  56、``execution_results`` 56，全 PASSED）；
* 轮次日志里 56 条 ``vp_complete``，**没有** VP-027 / VP-026 的执行事件；
* 执行器与投影层早就过滤了作废点
  （``verification_executor.collect_verdicts`` 与
  ``verification_agent._build_execution_results_from_executor``）。

进报告的是**判定层自己写的**：Phase 3 的判定 LLM 是一个带全套工具的
coding agent（``ClaudeCodingTool(cwd=project_dir, scene="verification")``，
判定调用没有限制 ``allowed_tools``），它读了计划目录里的
``verification_plan.json``（59 条，其中 3 条标着 obsolete）和**上一轮的**
``verification_report.json``（里面还写着 VP-027 FAILED），然后给这一轮
根本没问过的 3 条判据**编**了条目。报告里它自己写的证据行就是逐字证据::

    verifier ledger (plans/20261210-refiner-dep-graph-convergence/
    verification_report.json#/verification_results/VP-027)

判定层可以**判**这一轮的结果，但不可以**加**判据。这一轮判过什么的账是
执行器的账本 —— 关于这一轮没问过的判据的判词不是这一轮的证据，是一份旧
文件的复印件。

本文件钉住三层
==============

* **判定层（根因）**：判定 LLM 给这一轮没问过的判据写的条目，不进报告；
  报告的判决按剩下的条目重推（条目才是证据）。
* **判据层（出口）**：一份 FAILED 判决**全部**落在作废判据上的报告，
  判据层不得把它算成失败 —— 它已经数过一次失败（``failed_count``），
  判决却没跟着数，两处说的不是同一件事。
* **循环层**：``_round_failed_vp_ids`` / ``_round_failure_summary``
  报的是这一轮**仍然被要求**的失败项。

负控：真的失败（生效验证点 FAILED / 需求偏离）照旧走失败路径、照旧进修复
通道。

纯规则测试：不调模型、不起子进程，唯一副作用是 pytest 自己的 ``tmp_path``。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import pytest


# Ensure backend/ is on sys.path so ``import verification.orchestrator``
# works regardless of the test runner's entry point.
_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from verification.orchestrator import VerificationOrchestrator  # noqa: E402


#: 计划里**仍然生效**的验证点 —— 负控用。
LIVE_VP_ID = "VP-001"

#: 计划自己作废的那个点（本轮没执行，报告里却有一条旧的 FAILED）。
RETIRED_VP_ID = "VP-027"

#: 本轮真的失败的判据文本 —— 负控用。
REAL_FAILURE_TEXT = "assert 1 == 2  —— 交付物真的不满足判据"


# ---------------------------------------------------------------------------
# 一轮全绿 + 一条作废判据的旧判词 —— 2026-12-15 的形状
# ---------------------------------------------------------------------------


def _write_plan(plan_dir: Path, live_ids, retired_ids=()) -> Path:
    """一份验证计划：``live_ids`` 生效，``retired_ids`` 被计划自己作废。"""
    points = [
        {
            "id": vp_id,
            "title": f"{vp_id} 的判据",
            "verification_method": "code_review",
            "expected_result": "PASSED",
        }
        for vp_id in live_ids
    ]
    points.extend({
        "id": vp_id,
        "title": f"{vp_id} 的判据（计划第 1 轮作废）",
        "verification_method": "code_review",
        "expected_result": "PASSED",
        "obsolete": True,
        "obsolete_reason": "计划属主作废：判据改写，由后面的点承接",
        "obsoleted_round": 1,
    } for vp_id in retired_ids)
    path = plan_dir / "verification_plan.json"
    path.write_text(
        json.dumps({"verification_points": points}, ensure_ascii=False),
        encoding="utf-8",
    )
    return path


def _make_report(results, overall_status="FAILED") -> dict:
    """一份报告：``results`` 是 ``(id, status)`` 或 ``(id, status, text)``。"""
    entries = []
    for item in results:
        vp_id, status = item[0], item[1]
        actual = item[2] if len(item) > 2 else ""
        entries.append({
            "id": vp_id,
            "status": status,
            "title": f"{vp_id} 的判据",
            "actual_result": actual,
            "evidence": "",
        })
    return {
        "overall_status": overall_status,
        "summary": "单元测试的报告",
        "verification_results": entries,
        "requirement_deviations": [],
    }


def _write_report(plan_dir: Path, report: dict) -> Path:
    """把报告落盘 —— 修复通道读的是**文件**，不是传进来的那份 dict。"""
    path = plan_dir / "verification_report.json"
    path.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    return path


class _PlanStateStub:
    """``PlanState`` double：判据层用到的记账，别的都不管。"""

    def __init__(self, round_number: int = 1, max_rounds: int = 3):
        self.round_number = round_number
        self.max_rounds = max_rounds
        self.calls: list = []

    def reload(self):
        self.calls.append("reload")

    def verification_passed(self):
        self.calls.append("verification_passed")

    def verification_failed(self):
        self.calls.append("verification_failed")

    def transition_to(self, phase):
        self.calls.append(f"transition_to:{phase}")

    def force_set_phase(self, phase):
        self.calls.append(f"force_set_phase:{phase}")

    def get_verification_round(self):
        return self.round_number

    def get_verification_max_rounds(self):
        return self.max_rounds

    def stop_verification_loop(self, reason):
        self.calls.append(f"stop_verification_loop:{reason}")


class _RepairGeneratorStub:
    """``RepairTaskGenerator`` double：记下被问到的失败点，不调模型。"""

    def __init__(self):
        self.asked: list = []

    def generate_repair_contents(self, candidates, round_number, **kwargs):
        self.asked.append([str(c.get("id") or "") for c in candidates or []])
        return []


@pytest.fixture
def plan_dir(tmp_path) -> Path:
    path = tmp_path / "plans" / "test-plan"
    path.mkdir(parents=True, exist_ok=True)
    return path


@pytest.fixture
def project_dir(tmp_path) -> Path:
    path = tmp_path / "projects" / "test-project"
    path.mkdir(parents=True, exist_ok=True)
    return path


@pytest.fixture
def orchestrator(plan_dir: Path, project_dir: Path) -> VerificationOrchestrator:
    """一个只够跑判据层的 orchestrator（不碰模型、不起子进程）。"""
    with patch("verification.orchestrator.VerificationAgent"), \
         patch("verification.orchestrator.RepairTaskGenerator"):
        orch = VerificationOrchestrator(plan_dir, project_dir, Mock())
    orch.plan_state = _PlanStateStub()
    orch.repair_generator = _RepairGeneratorStub()
    return orch


#: 一轮「56 条生效判据全过 + 一条作废判据的旧判词」的报告。
#:
#: 计划的形状照 2026-12-15 那份：``VP-001``..``VP-059`` 共 59 条，其中
#: ``VP-019`` / ``VP-026`` / ``VP-027`` 在第 1 轮被作废，本轮判的是剩下
#: 的 **56** 条。
_RETIRED_VP_IDS = ("VP-019", "VP-026", "VP-027")
_LIVE_IDS = [
    f"VP-{n:03d}" for n in range(1, 60)
    if f"VP-{n:03d}" not in _RETIRED_VP_IDS
]
_GREEN_ROUND_RESULTS = (
    [(vp_id, "PASSED") for vp_id in _LIVE_IDS]
    + [(RETIRED_VP_ID, "FAILED", "[full_ci] 2026-12-13 的旧 CI 判词")]
)


# ---------------------------------------------------------------------------
# F1 — 判据层：作废判据的旧判词不得把全绿的一轮判成失败
# ---------------------------------------------------------------------------


def test_a_green_round_with_a_retired_verdict_is_passed(
    plan_dir, project_dir, orchestrator,
):
    """56 条生效判据全过 + 1 条作废判据的旧 FAILED → 这一轮判过。

    这就是 2026-12-15 的形状：报告的判决是 FAILED（判定层照抄了一条旧
    文件里的判词），而失败计数是 0（那条判词落在作废判据上）。判据层必须
    按**它自己数出来的失败数**说话：一条计划不再要求的判据，不是一次失败。
    """
    _write_plan(plan_dir, _LIVE_IDS, retired_ids=list(_RETIRED_VP_IDS))
    report = _make_report(_GREEN_ROUND_RESULTS, overall_status="FAILED")
    _write_report(plan_dir, report)

    result = orchestrator.check_cycle_conditions(report, round_number=3)

    assert result["status"] == "passed", (
        "一条作废判据的旧判词把一轮全绿的验证判成了失败 —— "
        f"结果：{result.get('status')!r}"
    )
    assert "verification_passed" in orchestrator.plan_state.calls, (
        "判过的轮次必须真的推进计划状态"
    )
    assert result["void_vp_ids"] == sorted(_RETIRED_VP_IDS), (
        "作废的点必须在出口报出来，否则没人知道它为什么没算"
    )
    assert orchestrator.repair_generator.asked == [], (
        "没有可修的东西时不得凭空问修复模型"
    )


def test_the_green_round_does_not_move_the_same_cause_counter(
    plan_dir, project_dir, orchestrator,
):
    """同因计数器不得被一条作废判据的旧判词推动。

    同因计数是「同一个判据连续失败了几轮」。一个已经作废的判据没有
    「连续失败」可言 —— 12-13 / 12-14 / 12-15 三轮都是同一条旧判词，
    正是它把这条链推到了死胡同。
    """
    _write_plan(plan_dir, _LIVE_IDS, retired_ids=list(_RETIRED_VP_IDS))
    report = _make_report(_GREEN_ROUND_RESULTS, overall_status="FAILED")
    _write_report(plan_dir, report)

    orchestrator.check_cycle_conditions(report, round_number=3)

    counted = sorted(orchestrator._same_failure_counts)
    assert not any(key.startswith(RETIRED_VP_ID) for key in counted), (
        f"作废的点不得推动同因计数器，却出现在 {counted} 里"
    )


# ---------------------------------------------------------------------------
# F2 — 负控：真的失败照旧走失败路径
# ---------------------------------------------------------------------------


def test_a_live_failure_still_fails_the_round(
    plan_dir, project_dir, orchestrator,
):
    """生效验证点的 FAILED —— 照旧算失败、照旧进修复通道。

    这是上面那条规则的另一半：判据层不得因为「放过作废点」而把**真的**
    失败也放过。
    """
    _write_plan(plan_dir, _LIVE_IDS, retired_ids=list(_RETIRED_VP_IDS))
    results = [
        (vp_id, "PASSED") for vp_id in _LIVE_IDS if vp_id != LIVE_VP_ID
    ]
    results.append((LIVE_VP_ID, "FAILED", REAL_FAILURE_TEXT))
    results.append((RETIRED_VP_ID, "FAILED", "[full_ci] 2026-12-13 的旧 CI 判词"))
    report = _make_report(results, overall_status="FAILED")
    _write_report(plan_dir, report)

    result = orchestrator.check_cycle_conditions(report, round_number=3)

    assert result["status"] != "passed", (
        "真的失败了就得留在失败通道里"
    )
    assert result["status"] == "verification_failed", (
        f"真的失败必须走失败路径，实际是 {result.get('status')!r}"
    )
    assert orchestrator.repair_generator.asked == [[LIVE_VP_ID]], (
        "真的失败了的点必须进修复通道"
    )


def test_a_live_requirement_deviation_still_fails_the_round(
    plan_dir, project_dir, orchestrator,
):
    """生效验证点的需求偏离 —— 照旧算失败。

    偏离是「这一点没有做到需求要求的事」，它是交付物的一次失败
    （2026-09-08 起判据层就这么算的）。
    """
    _write_plan(plan_dir, _LIVE_IDS, retired_ids=list(_RETIRED_VP_IDS))
    report = _make_report(_GREEN_ROUND_RESULTS, overall_status="FAILED")
    report["requirement_deviations"] = [{
        "verification_point_id": LIVE_VP_ID,
        "type": "missing",
        "description": "交付物没有做到需求要求的事",
        "severity": "high",
    }]
    _write_report(plan_dir, report)

    result = orchestrator.check_cycle_conditions(report, round_number=3)

    assert result["status"] == "verification_failed", (
        f"需求偏离必须走失败路径，实际是 {result.get('status')!r}"
    )


def test_a_report_that_says_failed_without_a_failed_entry_is_untouched(
    plan_dir, project_dir, orchestrator,
):
    """判决是 FAILED、但报告里**一条 FAILED 条目都没有** —— 不是这一类。

    规则放的是「判决**全部**落在作废判据上」的那种报告。一份自称 FAILED
    却没有任何失败条目的报告不是它：它的失败没有着落，行为保持原样
    （仍然走失败路径）。
    """
    _write_plan(plan_dir, _LIVE_IDS, retired_ids=list(_RETIRED_VP_IDS))
    report = _make_report(
        [(vp_id, "PASSED") for vp_id in _LIVE_IDS], overall_status="FAILED",
    )
    _write_report(plan_dir, report)

    result = orchestrator.check_cycle_conditions(report, round_number=3)

    assert result["status"] != "passed", (
        "一份没有任何失败条目的 FAILED 报告不得靠这条规则被放过"
    )


# ---------------------------------------------------------------------------
# F3 — 循环层：失败清单只报仍然被要求的失败项
# ---------------------------------------------------------------------------


def test_round_failed_vp_ids_does_not_report_a_retired_verdict(
    plan_dir, project_dir, orchestrator,
):
    """``_round_failed_vp_ids`` 报的是这一轮**仍然被要求**的失败项。

    2026-12-15 的自动循环拿到的就是「1 个失败项（VP-027）」，然后据此
    问出了那句死胡同问题。作废判据的旧判词不是这一轮的失败项。
    """
    import verification_loop

    _write_plan(plan_dir, _LIVE_IDS, retired_ids=list(_RETIRED_VP_IDS))
    report = _make_report(_GREEN_ROUND_RESULTS, overall_status="FAILED")

    failed = verification_loop._round_failed_vp_ids(orchestrator, report)

    assert failed == set(), (
        f"作废判据的旧判词被报成了这一轮的失败项：{failed!r}"
    )


def test_round_failure_summary_says_zero_failures_for_a_green_round(
    plan_dir, project_dir, orchestrator,
):
    """``_round_failure_summary`` 同样只认仍然被要求的失败项。"""
    import verification_loop

    _write_plan(plan_dir, _LIVE_IDS, retired_ids=list(_RETIRED_VP_IDS))
    report = _make_report(_GREEN_ROUND_RESULTS, overall_status="FAILED")

    has_failures, summary = verification_loop._round_failure_summary(
        orchestrator, report, {"status": "verification_failed"},
    )

    assert has_failures is False, (
        f"全绿的一轮被报成有失败项：{summary!r}"
    )
    assert "0 个失败项" in summary, summary


def test_round_failed_vp_ids_still_reports_a_live_failure(
    plan_dir, project_dir, orchestrator,
):
    """负控：真的失败照旧报出来。"""
    import verification_loop

    _write_plan(plan_dir, _LIVE_IDS, retired_ids=list(_RETIRED_VP_IDS))
    results = [
        (vp_id, "PASSED") for vp_id in _LIVE_IDS if vp_id != LIVE_VP_ID
    ]
    results.append((LIVE_VP_ID, "FAILED", REAL_FAILURE_TEXT))
    results.append((RETIRED_VP_ID, "FAILED", "[full_ci] 2026-12-13 的旧 CI 判词"))
    report = _make_report(results, overall_status="FAILED")

    failed = verification_loop._round_failed_vp_ids(orchestrator, report)

    assert failed == {LIVE_VP_ID}, (
        f"真的失败必须照旧报出来：{failed!r}"
    )


# ---------------------------------------------------------------------------
# 判定层（根因）：判定 LLM 不得给这一轮没问过的判据写条目
# ---------------------------------------------------------------------------


def test_the_judgment_layer_cannot_add_criteria_the_round_never_asked(
    plan_dir,
):
    """判定层可以**判**这一轮的结果，但不可以**加**判据。

    2026-12-15 的报告里有 59 条 ``verification_results``，而这一轮判过的
    只有 56 条。多出来的 3 条是判定 LLM 从计划文件和**上一轮的报告**里读
    出来编的（它自己写的证据行：「verifier ledger (…/verification_report.json
    #/verification_results/VP-027)」）。

    报告的条目集合就是这一轮的判决集合 —— 它必须是账本的那一份。
    """
    from verification_agent import VerificationAgent

    _write_plan(plan_dir, _LIVE_IDS, retired_ids=list(_RETIRED_VP_IDS))
    _write_report(plan_dir, _make_report(_GREEN_ROUND_RESULTS))

    agent = VerificationAgent(
        plan_dir=plan_dir,
        project_dir=plan_dir.parent,
        coding_tool=Mock(),
    )

    # 这一轮的信封：56 条生效判据，全 PASSED —— 没有那 3 条。
    envelope = {
        "verification_points": [
            {"id": vp_id, "title": f"{vp_id} 的判据",
             "verification_method": "code_review", "priority": "high",
             "expected_result": "PASSED"}
            for vp_id in _LIVE_IDS
        ],
        "execution_results": [
            {"id": vp_id, "status": "PASSED", "actual_result": "ok",
             "evidence": "e"}
            for vp_id in _LIVE_IDS
        ],
        "executed_at": "2026-12-15T06:05:49",
    }

    # 判定层照抄了三条它不该写的条目 —— 照 2026-12-15 的原文。
    agent.coding_tool.query_json.return_value = {
        "overall_status": "FAILED",
        "summary": "59 planned verification points: 58 PASSED, 1 FAILED (VP-027)",
        "verification_results": [
            {"id": vp_id, "status": "PASSED", "actual_result": "ok",
             "evidence": "e"}
            for vp_id in _LIVE_IDS
        ] + [
            {"id": "VP-019", "status": "PASSED", "actual_result": "…",
             "evidence": "e"},
            {"id": "VP-026", "status": "PASSED", "actual_result": "…",
             "evidence": "e"},
            {
                "id": RETIRED_VP_ID,
                "status": "FAILED",
                "actual_result": (
                    "[full_ci] `bash scripts/ci_gate.sh` exited 1 … run "
                    "49175028481 finished with conclusion=failure …"
                ),
                "evidence": (
                    "verifier ledger (plans/20261210-refiner-dep-graph-"
                    "convergence/verification_report.json#/verification_results/"
                    "VP-027)"
                ),
            },
        ],
        "requirement_deviations": [],
    }

    report = agent.generate_verification_report(envelope)

    ids = [r.get("id") for r in report.get("verification_results", [])]
    assert RETIRED_VP_ID not in ids, (
        "作废判据的旧判词进了报告 —— 判定层不得给这一轮没问过的判据写条目"
    )
    assert "VP-019" not in ids, ids
    assert "VP-026" not in ids, ids
    assert len(ids) == len(_LIVE_IDS), ids
    assert report["overall_status"] == "PASSED", (
        "剩下的条目全过，判决就得跟着剩下的条目走："
        f"{report.get('overall_status')!r}"
    )


def test_the_judgment_layer_cannot_add_a_deviation_about_an_unasked_point(
    plan_dir,
):
    """偏离也一样：关于这一轮没问过的判据的偏离不是这一轮的偏离。"""
    from verification_agent import VerificationAgent

    _write_plan(plan_dir, _LIVE_IDS, retired_ids=list(_RETIRED_VP_IDS))

    agent = VerificationAgent(
        plan_dir=plan_dir,
        project_dir=plan_dir.parent,
        coding_tool=Mock(),
    )

    envelope = {
        "verification_points": [
            {"id": vp_id, "title": f"{vp_id} 的判据",
             "verification_method": "code_review", "priority": "high",
             "expected_result": "PASSED"}
            for vp_id in _LIVE_IDS
        ],
        "execution_results": [
            {"id": vp_id, "status": "PASSED", "actual_result": "ok",
             "evidence": "e"}
            for vp_id in _LIVE_IDS
        ],
        "executed_at": "2026-12-15T06:05:49",
    }

    agent.coding_tool.query_json.return_value = {
        "overall_status": "PARTIAL",
        "summary": "…",
        "verification_results": [
            {"id": vp_id, "status": "PASSED", "actual_result": "ok",
             "evidence": "e"}
            for vp_id in _LIVE_IDS
        ],
        "requirement_deviations": [{
            "verification_point_id": RETIRED_VP_ID,
            "type": "missing",
            "description": "旧判词带来的偏离",
            "severity": "high",
        }],
    }

    report = agent.generate_verification_report(envelope)

    assert report.get("requirement_deviations") == [], (
        "关于这一轮没问过的判据的偏离不得留在报告里"
    )
    assert report["overall_status"] == "PASSED", (
        f"判决得跟着剩下的条目走：{report.get('overall_status')!r}"
    )


def test_a_round_without_a_ledger_is_not_touched(plan_dir):
    """这一轮没有账（没有计划、没有执行结果）—— 判定层说的一个字都不删。

    范围未知时，框架分不出「编出来的条目」和「真的条目」。宁可留着，
    也不替这一轮做它没做的判断。
    """
    from verification_agent import VerificationAgent

    agent = VerificationAgent(
        plan_dir=plan_dir,
        project_dir=plan_dir.parent,
        coding_tool=Mock(),
    )

    agent.coding_tool.query_json.return_value = {
        "overall_status": "FAILED",
        "summary": "…",
        "verification_results": [
            {"id": "VP-001", "status": "FAILED", "actual_result": "…",
             "evidence": "e"},
        ],
        "requirement_deviations": [],
    }

    report = agent.generate_verification_report(
        {"verification_points": [], "execution_results": []},
    )

    assert len(report.get("verification_results", [])) == 1, (
        "没有账的时候不得删判定层写的条目"
    )
    assert report["overall_status"] == "FAILED", (
        "没有账的时候不得改写判决"
    )
