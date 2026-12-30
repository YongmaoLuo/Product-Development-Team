"""The infra terminal belongs to **this round** (2026-12-30).

What happened
=============

The 2026-12-30 round report (17:59 CST) listed VP-007 / VP-027 / VP-028
as::

    status=BLOCKED, failure_class=infra, infrastructure_unresolved=true,
    reason_code=infrastructure_unresolved

— with the **passing** ``actual_result`` / ``evidence`` text still
attached.  The judgment layer had passed all three; the report said the
environment never let them be judged.  Three HITL questions followed
(the same three points had been asked on 2026-12-25), each auto-defaulted
to ``retry_more`` after thirty minutes, and the next round did it again.

Why
===

The terminal was decided by the **ledger** — a cross-round book of "how
many times has the environment eaten this point" — and the marker
rewrote **every** entry the ledger named, whatever the entry said.  So
a point the round had *passed* came out of the report carrying a verdict
that contradicts the round's own, and a question was asked about a point
that had been judged.

The terminal is a claim about **this round**: "the environment kept this
point from being judged *here*".  A point this round judged — passed or
failed — does not have that claim, however many times the environment
ate it in an earlier round.

What this file pins
===================

* an exhausted ledger + a point this round **passed** → the entry stays
  ``PASSED``, with no terminal and no infra class;
* an exhausted ledger + a point this round **failed for infra reasons**
  → still marked ``BLOCKED`` / ``infrastructure_unresolved`` (the
  behaviour that must not regress);
* an exhausted ledger + a point this round **failed as a real defect**
  → not marked: a broken deliverable keeps its own verdict;
* the marker itself refuses to rewrite a ``PASSED`` entry, whoever named
  it;
* no HITL question is asked about the passed point — the question is the
  point of the terminal, so a terminal that was not written means no
  question.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import Mock

import pytest

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import verification_agent  # noqa: E402
from verification_agent import Orchestrator  # noqa: E402
from verification.orchestrator import VerificationOrchestrator  # noqa: E402


#: The failure class of an attempt that malfunctioned.
INFRA = "infra"

#: The failure class of a deliverable that is genuinely wrong.
DELIVERABLE_DEFECT = "deliverable_defect"

#: The terminal the contract names.
INFRA_UNRESOLVED_TERMINAL = "infrastructure_unresolved"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _StubCodingTool:
    """A coding-tool stand-in that carries the provider chain only."""

    def __init__(self, provider_priority: Optional[List[str]] = None) -> None:
        self.provider_priority = list(provider_priority or [])

    def query_json(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        raise AssertionError(
            "this stand-in must not be asked for a judgment here"
        )


class _ReportingTool(_StubCodingTool):
    """A coding-tool stand-in whose judgment answers with a report."""

    def __init__(self, report: Dict[str, Any]) -> None:
        super().__init__(provider_priority=[])
        self.report = report

    def query_json(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        return json.loads(json.dumps(self.report))


class _FakePersistence:
    """A persistence stand-in that keeps the report in memory."""

    def __init__(self) -> None:
        self.reports: List[Dict[str, Any]] = []

    def write_verification_point_log(self, *args: Any, **kwargs: Any) -> None:
        return None

    def update_report(self, report_data: Dict[str, Any]) -> None:
        self.reports.append(report_data)


def _make_orchestrator(tmp_path: Path, coding_tool: Any = None) -> Orchestrator:
    """An orchestrator over a throwaway plan directory."""
    plan_dir = tmp_path / "plan"
    project_dir = tmp_path / "project"
    plan_dir.mkdir(parents=True, exist_ok=True)
    project_dir.mkdir(parents=True, exist_ok=True)
    orchestrator = Orchestrator(
        plan_dir=plan_dir,
        project_dir=project_dir,
        coding_tool=coding_tool or _StubCodingTool(),
    )
    orchestrator.persistence = _FakePersistence()
    return orchestrator


def _judgment_report(*entries: Dict[str, Any]) -> Dict[str, Any]:
    """The report the judgment LLM hands back."""
    return {
        "overall_status": "FAILED",
        "summary": "the judgment LLM's own words",
        "verification_results": list(entries),
        "requirement_deviations": [],
    }


def _execution_results(*entries: Dict[str, Any]) -> Dict[str, Any]:
    """The executor's results for the round."""
    return {
        "verification_points": [],
        "execution_results": list(entries),
    }


def _infra_execution(vp_id: str = "VP-006") -> Dict[str, Any]:
    """One executor result that failed for infra reasons."""
    return {
        "id": vp_id,
        "status": "FAILED",
        "actual_result": "the dispatch timed out",
        "evidence": json.dumps({
            "vp_id": vp_id,
            "reason_code": "coding_tool_call_failed",
        }),
        "failure_class": INFRA,
    }


def _defect_execution(vp_id: str = "VP-006") -> Dict[str, Any]:
    """One executor result that failed because the deliverable is wrong."""
    return {
        "id": vp_id,
        "status": "FAILED",
        "actual_result": "the assertion failed",
        "evidence": json.dumps({
            "vp_id": vp_id,
            "reason_code": "assertion failed",
        }),
        "failure_class": DELIVERABLE_DEFECT,
    }


def _passed_execution(vp_id: str = "VP-006") -> Dict[str, Any]:
    """One executor result that passed."""
    return {
        "id": vp_id,
        "status": "PASSED",
        "actual_result": "everything the check asked for was there",
        "evidence": json.dumps({"vp_id": vp_id}),
    }


def _book_attempts(
    orchestrator: Orchestrator, vp_id: str, rounds: List[int],
) -> None:
    """Book one infra attempt per round in the retry ledger."""
    for round_number in rounds:
        orchestrator._infra_retry_ledger.record_attempt(
            vp_id, round_number, provider="vendor-a-pro",
            reason_code="coding_tool_call_failed",
        )


def _exhausted_orchestrator(tmp_path: Path, judgment: Dict[str, Any]):
    """An orchestrator whose ledger budget for VP-006 is already used up."""
    orchestrator = _make_orchestrator(tmp_path, coding_tool=_ReportingTool(judgment))
    orchestrator._current_round = 3
    _book_attempts(orchestrator, "VP-006", [1, 2, 3])
    return orchestrator


# ---------------------------------------------------------------------------
# 1. 判过通过的点不被改写
# ---------------------------------------------------------------------------


def test_a_point_passed_this_round_keeps_its_verdict(tmp_path):
    """账本用完了预算，但这一轮判它通过 → 条目仍然是 PASSED。

    这是 2026-12-30 那份报告的形状：判断层判了通过，报告里却是
    ``BLOCKED / infrastructure_unresolved / infra``，通过的证据还挂在
    条目上。修好之后，这一轮的判决就是这一轮的判决。
    """
    orchestrator = _make_orchestrator(
        tmp_path,
        coding_tool=_ReportingTool(_judgment_report({
            "id": "VP-006", "status": "PASSED", "actual_result": "ok",
        })),
    )
    orchestrator._current_round = 3
    _book_attempts(orchestrator, "VP-006", [1, 2, 3])

    report = orchestrator.generate_verification_report(
        _execution_results(_passed_execution()),
    )

    entry = report["verification_results"][0]
    assert entry["status"] == "PASSED", report
    assert "infrastructure_unresolved" not in entry, report
    assert "failure_terminal" not in entry, report
    assert entry.get("failure_class") != INFRA, report


def test_a_point_passed_by_the_judgment_keeps_its_verdict(tmp_path):
    """判断层判通过、执行器说环境失败 —— 判决仍然以判断层为准。

    现场就是这个形状：判断层判了通过，而执行器那一轮确实撞了环境。
    判定层看到的是「这个点过了」，报告就必须这么写。
    """
    orchestrator = _make_orchestrator(
        tmp_path,
        coding_tool=_ReportingTool(_judgment_report({
            "id": "VP-006", "status": "PASSED", "actual_result": "ok",
        })),
    )
    orchestrator._current_round = 3
    _book_attempts(orchestrator, "VP-006", [1, 2, 3])

    report = orchestrator.generate_verification_report(
        _execution_results(_infra_execution()),
    )

    entry = report["verification_results"][0]
    assert entry["status"] == "PASSED", report
    assert "infrastructure_unresolved" not in entry, report
    assert "failure_terminal" not in entry, report
    assert entry.get("failure_class") != INFRA, report


def test_the_exhausted_list_still_answers_the_ledger(tmp_path):
    """账本本身的名单没有变 —— 变的是「谁配得上这个终态」。

    ``_exhausted_infra_vp_ids`` 说的是**历史**（「这个点被环境吃过几次」），
    它一个字都不改；这一轮配不配得上终态是另一件事，由
    ``_infra_terminal_vp_ids`` 回答。
    """
    orchestrator = _make_orchestrator(tmp_path)
    _book_attempts(orchestrator, "VP-006", [1, 2, 3])

    assert orchestrator._exhausted_infra_vp_ids() == ["VP-006"]
    assert orchestrator._infra_terminal_vp_ids({
        "verification_results": [
            {"id": "VP-006", "status": "PASSED", "failure_class": ""},
        ],
    }) == []


# ---------------------------------------------------------------------------
# 2. 控制组：这一轮真的没判到的点，仍然落终态
# ---------------------------------------------------------------------------


def test_a_point_failed_for_infra_reasons_is_still_marked(tmp_path):
    """这一轮撞了环境 → 仍然落成基础设施未解决（既有行为不许回归）。

    这是控制组：修的不是「终态没有了」，是「终态只写在这一轮没收住的点上」。
    """
    orchestrator = _make_orchestrator(
        tmp_path,
        coding_tool=_ReportingTool(_judgment_report({
            "id": "VP-006", "status": "FAILED", "actual_result": "timeout",
        })),
    )
    orchestrator._current_round = 3
    _book_attempts(orchestrator, "VP-006", [1, 2, 3])

    report = orchestrator.generate_verification_report(
        _execution_results(_infra_execution()),
    )

    entry = report["verification_results"][0]
    assert entry["status"] == "BLOCKED", report
    assert entry["infrastructure_unresolved"] is True, report
    assert entry["failure_terminal"] == INFRA_UNRESOLVED_TERMINAL, report
    assert entry["failure_class"] == INFRA, report


def test_a_point_failed_as_a_real_defect_is_not_marked(tmp_path):
    """这一轮是交付物自己的问题 → 不落基础设施终态。

    环境的锅不能盖住产品的锅：一个真的坏了的交付物必须仍然是缺陷，
    否则它拿不到修复任务，产品就一直坏着。
    """
    orchestrator = _make_orchestrator(
        tmp_path,
        coding_tool=_ReportingTool(_judgment_report({
            "id": "VP-006", "status": "FAILED", "actual_result": "assert",
        })),
    )
    orchestrator._current_round = 3
    _book_attempts(orchestrator, "VP-006", [1, 2, 3])

    report = orchestrator.generate_verification_report(
        _execution_results(_defect_execution()),
    )

    entry = report["verification_results"][0]
    assert entry["status"] == "FAILED", report
    assert "infrastructure_unresolved" not in entry, report
    assert "failure_terminal" not in entry, report
    assert entry["failure_class"] == DELIVERABLE_DEFECT, report


def test_a_point_the_round_did_not_judge_is_not_marked(tmp_path):
    """这一轮没有判过的点 → 不落终态（本轮没有它的条目可改）。"""
    orchestrator = _make_orchestrator(
        tmp_path,
        coding_tool=_ReportingTool(_judgment_report({
            "id": "VP-002", "status": "PASSED", "actual_result": "ok",
        })),
    )
    orchestrator._current_round = 3
    _book_attempts(orchestrator, "VP-006", [1, 2, 3])

    report = orchestrator.generate_verification_report(
        _execution_results(_passed_execution("VP-002")),
    )

    assert orchestrator._exhausted_infra_vp_ids() == ["VP-006"]
    entry = report["verification_results"][0]
    assert entry["status"] == "PASSED", report
    assert "infrastructure_unresolved" not in entry, report


# ---------------------------------------------------------------------------
# 3. 标记器自己：不改写判过通过的条目
# ---------------------------------------------------------------------------


def test_the_marker_refuses_to_rewrite_a_passed_entry():
    """标记器被点名了一个 PASSED 的条目 → 那一条原样留着。

    名单是谁给的，这一层不再问；这一层只守一条：判过通过的点不被改写。
    """
    report = {
        "verification_results": [
            {
                "id": "VP-006",
                "status": "PASSED",
                "actual_result": "ok",
                "failure_class": "",
            },
        ],
    }

    out = verification_agent._mark_infrastructure_unresolved(
        report, ["VP-006"],
    )

    assert out["verification_results"][0] == {
        "id": "VP-006",
        "status": "PASSED",
        "actual_result": "ok",
        "failure_class": "",
    }, out


def test_the_marker_still_rewrites_the_failed_entry_next_to_it():
    """同一个名单里，判过失败的条目照旧落终态 —— 守的不是「全部不改」。"""
    report = {
        "verification_results": [
            {"id": "VP-006", "status": "PASSED"},
            {"id": "VP-007", "status": "FAILED"},
        ],
    }

    out = verification_agent._mark_infrastructure_unresolved(
        report, ["VP-006", "VP-007"],
    )

    assert out["verification_results"][0]["status"] == "PASSED", out
    assert out["verification_results"][1]["status"] == "BLOCKED", out
    assert out["verification_results"][1]["failure_terminal"] == (
        INFRA_UNRESOLVED_TERMINAL
    ), out


# ---------------------------------------------------------------------------
# 4. 没有人被问：判过通过的点不产生问题
# ---------------------------------------------------------------------------


class _DecisionSpy:
    """``hitl.service.create_decision``'s replacement."""

    def __init__(self) -> None:
        self.requests = []

    def __call__(self, request, plan_dir, *args: Any, **kwargs: Any):
        self.requests.append(request)
        return SimpleNamespace(decision_id="DEC-{0}".format(len(self.requests)))


@pytest.fixture
def spy(monkeypatch):
    """Put the decision recorder in place."""
    recorder = _DecisionSpy()
    monkeypatch.setattr("hitl.service.create_decision", recorder)
    return recorder


@pytest.fixture
def state_db(tmp_path, monkeypatch):
    """Point plan-state persistence at a hermetic per-test SQLite file."""
    db = tmp_path / "state.db"
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(db))
    return db


def _orchestration_layer(tmp_path, monkeypatch) -> VerificationOrchestrator:
    """An orchestration layer whose heavy dependencies are replaced."""
    monkeypatch.setattr(
        "verification.orchestrator.VerificationAgent",
        lambda *args, **kwargs: Mock(),
    )
    monkeypatch.setattr(
        "verification.orchestrator.RepairTaskGenerator",
        lambda *args, **kwargs: Mock(),
    )
    plan_dir = tmp_path / "plans" / "test-plan"
    plan_dir.mkdir(parents=True, exist_ok=True)
    return VerificationOrchestrator(
        plan_dir=plan_dir, project_dir=tmp_path, coding_tool=Mock(),
    )


def test_no_question_is_asked_about_a_point_that_passed(
    tmp_path, spy, state_db, monkeypatch,
):
    """判过通过的点不产生 HITL 问题。

    问题是这个终态的产物：终态没有写下去，就没有东西可问。现场里
    同一批点被反复问（2026-12-25 问过，2026-12-30 又问），每次都自动
    落到 ``retry_more``。
    """
    agent = _make_orchestrator(
        tmp_path,
        coding_tool=_ReportingTool(_judgment_report({
            "id": "VP-006", "status": "PASSED", "actual_result": "ok",
        })),
    )
    agent._current_round = 3
    _book_attempts(agent, "VP-006", [1, 2, 3])

    report = agent.generate_verification_report(
        _execution_results(_passed_execution()),
    )

    orchestration = _orchestration_layer(tmp_path, monkeypatch)
    asked = orchestration._ask_humans_about_infra_terminals(
        report["verification_results"], 3,
    )

    assert asked == [], asked
    assert spy.requests == [], spy.requests
