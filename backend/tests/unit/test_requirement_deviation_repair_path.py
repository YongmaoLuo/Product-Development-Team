"""2026-12-12 — a requirement deviation enters the repair path like a failure.

背景
----
一轮验证的 ``verification_report.json`` 里有两张表：

  * ``verification_results`` —— 每个验证点的判决（PASSED / FAILED / …）；
  * ``requirement_deviations`` —— "这个点没有做到要求说的那件事"。

判据层早就把 deviation 算进了失败集合
（``orchestrator._extract_failed_ids``，2026-09-08 起），终局判决也按它
算；但**修复候选**只从 ``verification_results`` 里收
（``verification_report_reader.extract_failed_vps_with_paths``）。于是出现
了最坏的组合：

    有失败、0 条修复任务。

自动循环读到的是"本轮有失败项，却没人把它们变成任务"，写下
``failures_without_repair_tasks`` 的终局判决，把计划交给人工 —— 而人工
看到的是一份 29 PASSED + 1 PARTIAL + 3 条 deviation 的报告：**看得见
失败，却看不见任何一条被修**。

本文件钉住修复：deviation 就是要改的失败，和 FAILED 一样进修复路径。

覆盖
----
1. reader（path 版）：2 条 PASSED + 各自的 deviation → 2 条候选
2. reader：FAILED + **同一个** VP 的 deviation → 只 1 条，两段文字都在
3. reader（内联版）：同上两条断言
4. orchestrator 失败历史：只有 deviation 的报告也有历史记录
5. 端到端：0 FAILED + 2 条 deviation → 有修复任务，且**不**走
   ``failures_without_repair_tasks``
6. 拆分绕过：带标记的候选即使 judge 判 ``split`` 也不拆

第 5 条是本文件的核心回归：它从**生产的真实入口**
（``check_cycle_conditions`` → 真 reader → 真分流 → 真拆分判定）跑一遍，
只 mock 掉 LLM 那一步。候选集合与 stop_reason 都是真实代码算出来的。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from verification.orchestrator import VerificationOrchestrator  # noqa: E402
from verification.verification_report_reader import (  # noqa: E402
    extract_failed_vps_from_report,
    extract_failed_vps_with_paths,
)


PLAN_ID = "plan-deviation-repair"

DEVIATION_ONE = (
    "交付物内部文档口径未随实现更新：模块 docstring 仍写着过期说法。"
)
DEVIATION_TWO = (
    "调度侧与解析器的对照用例退化为自指比对，测试契约偏离。"
)


# ---------------------------------------------------------------------------
# Helpers — the artefacts on disk
# ---------------------------------------------------------------------------


def _plan_points(*vp_ids: str, test_command: str = "") -> Dict[str, Any]:
    points = []
    for vp_id in vp_ids:
        point = {
            "id": vp_id,
            "title": f"point {vp_id}",
            "priority": "high" if vp_id == "VP-001" else "medium",
            "verification_method": "automated_test",
        }
        if test_command:
            point["test_command"] = test_command
        points.append(point)
    return {"verification_points": points}


def _deviation(vp_id: str, description: str, idx: int) -> Dict[str, Any]:
    return {
        "verification_point_id": vp_id,
        "type": "changed",
        "description": description,
        "severity": "low",
    }


@pytest.fixture
def plan_dir(tmp_path):
    d = tmp_path / "plans" / PLAN_ID
    d.mkdir(parents=True, exist_ok=True)
    return d


def _write(plan_dir: Path, report: Dict[str, Any], plan: Dict[str, Any]):
    (plan_dir / "verification_report.json").write_text(
        json.dumps(report, ensure_ascii=False), encoding="utf-8"
    )
    (plan_dir / "verification_plan.json").write_text(
        json.dumps(plan, ensure_ascii=False), encoding="utf-8"
    )


# ---------------------------------------------------------------------------
# 1. The path-based reader: a deviation is a failure candidate
# ---------------------------------------------------------------------------


class TestPathReader:
    """``extract_failed_vps_with_paths`` — the reader the repair path uses."""

    def test_two_passed_points_with_a_deviation_each_are_two_candidates(
        self, plan_dir,
    ):
        """A PASSED point with a deviation is a failure like any other.

        The two points in this report **passed** their checks — they just
        do not do what the requirement asked.  That is a broken
        deliverable, and a broken deliverable buys a repair task.
        """
        report = {
            "overall_status": "PARTIAL",
            "verification_results": [
                {"id": "VP-001", "status": "PASSED",
                 "actual_result": "ok", "evidence": "e"},
                {"id": "VP-002", "status": "PASSED",
                 "actual_result": "ok", "evidence": "e"},
            ],
            "requirement_deviations": [
                _deviation("VP-001", DEVIATION_ONE, 0),
                _deviation("VP-002", DEVIATION_TWO, 1),
            ],
        }
        _write(plan_dir, report, _plan_points("VP-001", "VP-002"))

        failed = extract_failed_vps_with_paths(
            plan_dir / "verification_report.json",
            plan_dir / "verification_plan.json",
        )

        assert len(failed) == 2, failed
        assert [f["id"] for f in failed] == ["VP-001", "VP-002"], failed

        for entry, description, idx in (
            (failed[0], DEVIATION_ONE, 0),
            (failed[1], DEVIATION_TWO, 1),
        ):
            # The class is the one that buys a repair task, and the
            # source says it was earned rather than assumed.
            assert entry["failure_class"] == "deliverable_defect", entry
            assert entry["failure_class_source"] == "deterministic", entry
            # The marker the split judge reads.
            assert entry["requirement_deviation"] is True, entry
            # A deviation is a statement about a criterion that exists.
            assert entry["definition_missing"] is False, entry
            # The plan overlay still applies.
            assert entry["priority"] in ("high", "medium"), entry
            assert entry["title"], entry
            # The description is what the repair prompt has to work from.
            assert description in entry["actual_result_summary"], entry
            # And the pointer says where the full text lives.
            pointer = (
                f"{plan_dir / 'verification_report.json'}"
                f"#/requirement_deviations/{idx}/description"
            )
            assert pointer in entry["evidence_paths"], entry

    def test_a_report_without_deviations_is_unchanged(self, plan_dir):
        """No deviations → the reader's output is exactly what it was.

        The zero-regression side: a report that says nothing about
        deviations must produce the same candidates it produced before
        the change.
        """
        report = {
            "verification_results": [
                {"id": "VP-001", "status": "PASSED"},
                {"id": "VP-002", "status": "FAILED",
                 "actual_result": "broken", "evidence": "traceback"},
            ],
            "requirement_deviations": [],
        }
        _write(plan_dir, report, _plan_points("VP-001", "VP-002"))

        failed = extract_failed_vps_with_paths(
            plan_dir / "verification_report.json",
            plan_dir / "verification_plan.json",
        )

        assert [f["id"] for f in failed] == ["VP-002"], failed
        assert "requirement_deviation" not in failed[0], failed[0]
        assert failed[0]["actual_result_summary"] == "broken", failed[0]

    def test_a_failed_point_with_a_deviation_is_one_failure(self, plan_dir):
        """FAILED **and** deviant is ONE failure, not two.

        The point is broken twice over: it failed its check and it does
        not do what was asked.  It may buy **one** repair task — and that
        task has to know about both.
        """
        report = {
            "verification_results": [
                {"id": "VP-001", "status": "FAILED",
                 "actual_result": "the assertion did not hold",
                 "evidence": "traceback"},
            ],
            "requirement_deviations": [
                _deviation("VP-001", DEVIATION_ONE, 0),
            ],
        }
        _write(plan_dir, report, _plan_points("VP-001"))

        failed = extract_failed_vps_with_paths(
            plan_dir / "verification_report.json",
            plan_dir / "verification_plan.json",
        )

        assert len(failed) == 1, (
            f"a point that is both FAILED and deviant is one failure, "
            f"not two: {failed}"
        )
        entry = failed[0]
        assert entry["id"] == "VP-001", entry
        # Both halves of the failure are in the summary the repair model
        # reads.
        assert "the assertion did not hold" in entry["actual_result_summary"], entry
        assert DEVIATION_ONE in entry["actual_result_summary"], entry
        assert entry["requirement_deviation"] is True, entry
        # And the deviation's own pointer is reachable.
        pointer = (
            f"{plan_dir / 'verification_report.json'}"
            f"#/requirement_deviations/0/description"
        )
        assert pointer in entry["evidence_paths"], entry


# ---------------------------------------------------------------------------
# 2. The inlining reader — the same question, the same answer
# ---------------------------------------------------------------------------


class TestInliningReader:
    """``extract_failed_vps_from_report`` — the reader's inline sibling."""

    def test_a_deviation_becomes_a_candidate(self, plan_dir):
        report = {
            "verification_results": [
                {"id": "VP-001", "status": "PASSED"},
            ],
            "requirement_deviations": [
                _deviation("VP-001", DEVIATION_ONE, 0),
            ],
        }
        _write(plan_dir, report, _plan_points("VP-001"))

        failed = extract_failed_vps_from_report(
            plan_dir / "verification_report.json",
            plan_dir / "verification_plan.json",
        )

        assert len(failed) == 1, failed
        entry = failed[0]
        assert entry["id"] == "VP-001", entry
        assert entry["actual_result"] == DEVIATION_ONE, entry
        assert entry["evidence"] == "", entry
        assert entry["requirement_deviation"] is True, entry

    def test_a_failed_point_with_a_deviation_is_one_failure(self, plan_dir):
        report = {
            "verification_results": [
                {"id": "VP-001", "status": "FAILED",
                 "actual_result": "the assertion did not hold",
                 "evidence": "traceback"},
            ],
            "requirement_deviations": [
                _deviation("VP-001", DEVIATION_ONE, 0),
            ],
        }
        _write(plan_dir, report, _plan_points("VP-001"))

        failed = extract_failed_vps_from_report(
            plan_dir / "verification_report.json",
            plan_dir / "verification_plan.json",
        )

        assert len(failed) == 1, failed
        entry = failed[0]
        assert "the assertion did not hold" in entry["actual_result"], entry
        assert DEVIATION_ONE in entry["actual_result"], entry
        assert entry["requirement_deviation"] is True, entry


# ---------------------------------------------------------------------------
# 3. The failure history — the next round's prompt has to be able to read it
# ---------------------------------------------------------------------------


def test_the_failure_history_carries_a_deviation(plan_dir):
    """A deviation the history never saw is a deviation the model cannot read.

    The history is what the next round's repair prompt shows as
    "上次方案完全无效".  A point that only deviated has to be in it.
    """
    orch = VerificationOrchestrator.__new__(VerificationOrchestrator)

    report = {
        "verification_results": [
            {"id": "VP-001", "status": "PASSED"},
        ],
        "requirement_deviations": [
            _deviation("VP-001", DEVIATION_ONE, 0),
        ],
    }

    out = orch._extract_failed_vps_with_evidence(report)

    assert "VP-001" in out, out
    record = out["VP-001"]
    assert record["actual_result"] == DEVIATION_ONE, record
    assert record["evidence"] == "", record
    assert record["failure_class"] == "deliverable_defect", record
    assert record["failure_class_source"] == "deterministic", record


# ---------------------------------------------------------------------------
# 4. The split judge must not split a deviation
# ---------------------------------------------------------------------------


class _StubJudge:
    """A judge that says "split" for everything it is asked about."""

    def __init__(self):
        self.asked: List[List[Any]] = []

    def plan_entry(self, vp_id: str):
        return {}

    def decide(self, candidates):
        self.asked.append([c.get("id") for c in candidates])
        return {
            str(c.get("id")): {
                "action": "split",
                "split_hint": "by_directory",
                "reason": "这个点太大",
            }
            for c in candidates
        }


def test_a_deviation_candidate_is_never_split():
    """A deviation answers a different question than "is this point too big".

    Splitting asks "this verification point is too big to check in one
    piece".  A deviation asks "this point checks out, but the deliverable
    does not do what the requirement asked" — there is nothing to break
    down, the criterion is fine and the product is wrong.

    The judge is still asked (the bypass ignores its answer; it does not
    hide the question), but its "split" cannot take effect.
    """
    orch = VerificationOrchestrator.__new__(VerificationOrchestrator)
    orch.coding_tool = None
    orch.plan_dir = Path("/nonexistent")
    orch.project_dir = Path("/nonexistent")
    orch.verif_repo = None
    orch._failure_history = {}

    candidate = {
        "id": "VP-001",
        "title": "point VP-001",
        "priority": "high",
        "actual_result_summary": DEVIATION_ONE,
        "requirement_deviation": True,
    }

    judge = _StubJudge()
    with patch("vp_split.VpSplitJudge", return_value=judge), \
         patch("vp_split.VpSplitter") as mock_splitter:
        repair_candidates, vp_splits = orch._judge_and_split(
            [candidate], round_number=2,
        )

    assert judge.asked, "the judge must have been asked"
    assert vp_splits == [], f"a deviation must not be split: {vp_splits}"
    assert mock_splitter.return_value.split.call_count == 0, (
        "the splitter must not have been called for a deviation"
    )
    assert [c["id"] for c in repair_candidates] == ["VP-001"], repair_candidates
    # ``originals[vp_id]`` keeps its meaning: the candidate that came in
    # is the one that goes out, not the enriched copy.
    assert repair_candidates[0] is candidate, (
        "the repair candidate must be the original record"
    )


# ---------------------------------------------------------------------------
# 5. End to end: a round whose only failures are deviations gets repaired
# ---------------------------------------------------------------------------


class _Tool:
    """A coding tool that wants to split everything, and repairs it."""

    def __init__(self):
        self.prompts: List[str] = []

    def query_json(self, prompt, system_instruction, timeout=None):
        self.prompts.append(prompt)
        if "repair 或 split" in prompt:
            return {"decisions": [{
                "vp_id": vp_id, "action": "split",
                "split_hint": "by_directory", "reason": "整树太大",
            } for vp_id in ("VP-001", "VP-002")]}
        return {"tasks": [{
            "failed_vp_id": vp_id,
            "title": f"修 {vp_id} 的偏离",
            "description": DEVIATION_ONE,
            "acceptance_criteria": "偏离消失",
            "files_to_modify": ["backend/agent.py"],
        } for vp_id in ("VP-001", "VP-002")]}


class _PlanState:
    def __init__(self):
        self.calls: List[str] = []

    def get_verification_round(self) -> int:
        return 4

    def get_verification_max_rounds(self) -> int:
        return 6

    def __getattr__(self, name):
        def _c(*a, **k):
            self.calls.append(name)
        return _c


class _Repo:
    def __init__(self):
        self.verdicts: List[Dict[str, Any]] = []

    def summary(self, plan_id):
        return {"verdicts": []}

    def append_verdict(self, plan_id, verdict):
        self.verdicts.append(verdict)


@pytest.fixture
def deviation_orch(plan_dir, tmp_path, monkeypatch):
    """An orchestrator whose round failed only by **deviation**.

    The report on disk is the accident: two points passed their checks,
    both deviate from the requirement, and nothing is FAILED.  Before
    the fix this round produced **no** repair candidate at all, so the
    auto-loop wrote ``failures_without_repair_tasks`` and handed the
    plan to a human.
    """
    project_dir = tmp_path / "proj"
    project_dir.mkdir()

    report = {
        "overall_status": "PARTIAL",
        "verification_results": [
            {"id": "VP-001", "status": "PASSED",
             "actual_result": "ok", "evidence": "e"},
            {"id": "VP-002", "status": "PASSED",
             "actual_result": "ok", "evidence": "e"},
        ],
        "requirement_deviations": [
            _deviation("VP-001", DEVIATION_ONE, 0),
            _deviation("VP-002", DEVIATION_TWO, 1),
        ],
    }
    _write(
        plan_dir, report,
        _plan_points("VP-001", "VP-002", test_command="pytest tests/ -v"),
    )
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate

    db = tmp_path / "state.db"
    conn = open_db(db)
    migrate(conn)
    conn.close()
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(db))

    # The split has to be **possible** here, or the round would pass for
    # the wrong reason: a declined split leaves the point in the repair
    # set anyway, so a bug that let the deviations be split would hide.
    # With a collectable tree the judge can really split them — and the
    # fix is what stops it.
    from vp_split import VpSplitter
    monkeypatch.setattr(
        VpSplitter, "collect_test_files",
        lambda self, scope, timeout=300: [
            "tests/visual/test_a.py", "tests/bench/test_b.py",
        ],
    )

    o = VerificationOrchestrator.__new__(VerificationOrchestrator)
    o.plan_dir = plan_dir
    o.project_dir = project_dir
    o.coding_tool = _Tool()
    o.plan_state = _PlanState()
    o.verif_repo = _Repo()
    o._failure_history = {}
    o._previous_failed_ids = None
    o._consecutive_same_failure_rounds = 0
    o._MAX_CONSECUTIVE_SAME_FAILURE_ROUNDS = 3
    o._current_repair_tasks = []
    o._current_vp_splits = []
    o._waiting_for_user = False
    o._unjudged_streak = 0
    o.logger = None

    class _Gen:
        coding_tool = o.coding_tool

        def generate_repair_contents(self, failed_vps, round_number,
                                     previous_failure_feedback=None,
                                     repair_outcomes=None):
            from repair_generator import _build_repair_contents_prompt
            prompt = _build_repair_contents_prompt(
                failed_vps, round_number, plan_dir, project_dir,
                previous_failure_feedback=previous_failure_feedback,
                repair_outcomes=repair_outcomes,
            )
            return o.coding_tool.query_json(prompt, "", 600).get("tasks", [])

    o.repair_generator = _Gen()
    return o


def test_a_round_of_pure_deviations_gets_repair_tasks(deviation_orch):
    """0 FAILED + 2 deviations → repair tasks, and no dead end.

    This is the accident's regression test.  The candidate set and the
    stop reason are computed by the production code; only the LLM call
    is a double.
    """
    report = json.loads(
        (deviation_orch.plan_dir / "verification_report.json").read_text(
            encoding="utf-8"
        )
    )

    result = deviation_orch.check_cycle_conditions(report, round_number=4)

    # The round repaired the deviating points.
    assert [t.get("failed_vp_id") for t in result["repair_tasks"]] == [
        "VP-001", "VP-002",
    ], result["repair_tasks"]

    # Nothing was split — a deviation is not "too big to check".
    assert result["vp_splits"] == [], result["vp_splits"]

    # And the round did not end in a stop reason of its own.
    assert result["stop_reason"] is None, result["stop_reason"]

    # The auto-loop's dead end is ``failures_without_repair_tasks``:
    # "this round had failures and nobody turned them into tasks".  The
    # round DOES have failures (the orchestrator's own failure set
    # counts the deviations), so the only thing that keeps the plan
    # from being handed to a human is that the failures became tasks.
    from verification_loop import _round_failure_summary

    has_failures, failure_text = _round_failure_summary(
        deviation_orch, report, result,
    )
    assert has_failures is True, (
        f"the round has failures by the orchestrator's own definition: "
        f"{failure_text}"
    )
    assert result["repair_tasks"], (
        "the failures must have become tasks — otherwise the auto-loop "
        "writes the failures_without_repair_tasks dead end"
    )


def test_the_round_says_out_loud_that_it_treated_deviations_as_failures(
    deviation_orch, capsys,
):
    """The round names the deviations it treated as failures.

    An operator reading the round has to be able to tell "the product
    failed its check" from "the product does not do what was asked".
    """
    report = json.loads(
        (deviation_orch.plan_dir / "verification_report.json").read_text(
            encoding="utf-8"
        )
    )

    deviation_orch.check_cycle_conditions(report, round_number=4)

    out = capsys.readouterr().out
    assert (
        "[Repair] round 4: 2 requirement deviation(s) treated as failures: "
        "VP-001, VP-002"
    ) in out, out
