"""A FAILED repair-task generation must not be read as "no repair tasks"
by the POST-REPAIR callback.

The defect
----------
``_make_repair_on_complete``'s ``_on_repair_complete`` re-enters
verification after a repair execution finished.  It read the round's result
for ``repair_tasks`` only, so a round whose repair-task GENERATION had
failed arrived with an empty task list and no way to tell it apart from a
round that had nothing to repair.

The empty list then took the "no repair tasks — routing to executing to
drain" branch: the plan was routed to ``executing``, the executor found
nothing to run, the chain came back to the callback, and the round budget
ran out.  The plan's verdict said ``max_rounds_reached`` — a statement
about the budget — while the thing that actually went wrong was a
generation call that died.

The main loop has always told the two apart (``repair_generation_error`` /
``repair_generation_error_kind`` on the result).  This callback is the
second half of the same chain, so it has to make the same distinction:
a generation failure is a transient fault (or an answer that needs a
human), not a verdict about the plan.

The contract pinned here
------------------------
  * a failed generation does NOT take the drain route: no
    ``confirm_repair_and_rerun``, no ``_dead_end_terminal``, no executor
    dispatch;
  * the failure is RECORDED as ``repair_generation_failed`` — on the
    round's own record and on ``plan_verification`` — and it does not
    close the chain;
  * with budget left, the round is RETRIED (the callback re-enters
    verification for the next round);
  * with the budget spent, the plan stops with ``loop_stopped`` /
    ``max_rounds_reached`` and the operator is ASKED first;
  * ``empty_parse`` asks a human (the model answered, so a retry asks the
    same question); ``call_failed`` does not (the fault may be transient).

Hermeticity
-----------
The round counter lives in a real SQLite row, so the budget is only
visible when the read and the write hit the SAME store.  Everything here
runs against a real (per-test) state database: the row is seeded through
the production repository and the callback runs for real.  Only the
round's collaborators (the coding tool, the orchestrator, the dispatch,
the verdict writer, the two questions) are stand-ins.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Set
from unittest.mock import MagicMock

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

# ``server`` first: ``verification_loop`` imports it and ``server`` imports
# back, so importing the inner one first trips the cycle.
import server  # noqa: E402
import verification_loop as vl  # noqa: E402
import round_process_ledger  # noqa: E402
from state_machine.repositories.verification_repository import (  # noqa: E402
    VerificationRepository,
)


# ---------------------------------------------------------------------------
# The results the orchestrator answers with
# ---------------------------------------------------------------------------

#: A round whose repair-task generation FAILED.  The task list is empty —
#: that is what the generator leaves behind when it breaks — and the error
#: says why.
_GEN_ERROR_RESULT: Dict[str, Any] = {
    "repair_tasks": [],
    "repair_generation_error": "boom",
    "repair_generation_error_kind": "call_failed",
    "status": "verification_failed",
    "stop_reason": None,
}

#: A round the orchestrator gave up on.  It ends the chain cleanly, so a
#: scripted run stops at a known place instead of running away.
_LOOP_STOPPED_RESULT: Dict[str, Any] = {
    "repair_tasks": [],
    "repair_generation_error": None,
    "repair_generation_error_kind": None,
    "status": "loop_stopped",
    "stop_reason": "same_failure_repeated_after_max_attempts",
}


# ---------------------------------------------------------------------------
# The recorder
# ---------------------------------------------------------------------------


class _World:
    """Everything the callback touched, recorded as it happened."""

    def __init__(
        self, plan_id: str, plan_dir: Path, project_dir: Path,
    ) -> None:
        self.plan_id = plan_id
        self.plan_dir = plan_dir
        self.project_dir = project_dir
        #: the scripted results, consumed in order
        self.results: List[Dict[str, Any]] = []
        #: the result every call answers with once the script runs out
        #: (``None`` ends the chain at a known place instead)
        self.repeat: Optional[Dict[str, Any]] = None
        #: the RP-* tasks the repair queue still holds
        self.pending_in_db: List[Any] = []
        #: the VP ids this round judged FAILED — the orchestrator's own
        #: notion of "failed", which is what the dead end reads
        self.failed_ids: Set[str] = set()
        #: every ``check_cycle_conditions`` call, with its round number
        self.cycles: List[Dict[str, Any]] = []
        #: every round the callback dispatched
        self.dispatched: List[Dict[str, Any]] = []
        #: every terminal verdict the callback wrote
        self.terminals: List[Dict[str, Any]] = []
        #: the drain route — the round was routed to ``executing``
        self.drain_routes: List[str] = []
        #: every dead-end terminal the callback wrote
        self.dead_ends: List[Dict[str, Any]] = []
        #: every executor dispatch
        self.executor_dispatches: List[Any] = []
        #: the "the model answered with nothing usable" question
        self.unusable_questions: List[Dict[str, Any]] = []
        #: the "the budget ran out on a failing generator" question
        self.budget_questions: List[Dict[str, Any]] = []
        #: the "failures, but nobody turned them into a task" question
        self.dead_end_questions: List[Dict[str, Any]] = []
        #: the chain-ending terminal writes
        self.persisted_terminals: List[Dict[str, Any]] = []
        #: whether the dead-end writer runs for real (the terminal it
        #: writes is then observable)
        self.dead_end_writes_through = False

    @property
    def stop_reasons(self) -> List[Optional[str]]:
        return [t.get("stop_reason") for t in self.terminals]


# ---------------------------------------------------------------------------
# The world
# ---------------------------------------------------------------------------


@pytest.fixture
def world(monkeypatch: Any, tmp_path: Path, isolated_data_root, make_plan):
    """Wire the callback's world and hand back the recorder."""
    plan_id = make_plan(phase="executing", plan_id="p-post-repair-gen-error")
    plan_dir = isolated_data_root.plan_dir(plan_id)
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    w = _World(plan_id, plan_dir, project_dir)

    round_process_ledger.reset_for_tests()

    # --- the round counter's row ------------------------------------------
    # ``init_round`` is the production write path: it inserts the row when
    # the plan has none and re-numbers it when the plan has one, so the
    # budget a test declares is the budget the callback reads.
    def _seed_row(round_n: int = 0, max_rounds: int = 5) -> None:
        conn = isolated_data_root.connect()
        try:
            VerificationRepository(conn).init_round(
                plan_id, round_n=round_n, max_rounds=max_rounds,
            )
        finally:
            conn.close()

    w.seed_row = _seed_row
    _seed_row()

    # --- the plan ----------------------------------------------------------
    monkeypatch.setattr(server, "_plan_dir", lambda _pid: plan_dir)
    monkeypatch.setattr(
        server, "create_coding_tool", lambda *_a, **_kw: MagicMock(),
    )

    def _no_verification_state():
        raise RuntimeError("this test has no verification state")

    monkeypatch.setattr(
        server, "_open_verification_state", _no_verification_state,
    )

    # --- the orchestrator --------------------------------------------------
    class _Orchestrator:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def check_cycle_conditions(
            self, _report: Any, round_number: Optional[int] = None,
        ) -> Dict[str, Any]:
            w.cycles.append({"round_number": round_number})
            if w.results:
                return dict(w.results.pop(0))
            if w.repeat is not None:
                return dict(w.repeat)
            # The script ran out: end the chain at a known place rather
            # than answering the same result for ever.
            return dict(_LOOP_STOPPED_RESULT)

        def confirm_repair_and_rerun(self) -> None:
            w.drain_routes.append("confirm_repair_and_rerun")

        def _live_failed_ids(self, _report: Any) -> set:
            """The orchestrator's own notion of "failed" this round.

            The dead end reads this set: an empty repair queue with
            failures in it is a different event from an empty repair
            queue without them.
            """
            return set(w.failed_ids)

    monkeypatch.setattr(server, "VerificationOrchestrator", _Orchestrator)

    # --- the terminal write ------------------------------------------------
    def _record_terminal(
        _pid: str, status: str, stop_reason: Optional[str], **kwargs: Any,
    ) -> None:
        w.terminals.append({
            "status": status,
            "stop_reason": stop_reason,
            **kwargs,
        })

    monkeypatch.setattr(
        server, "_record_verification_terminal", _record_terminal,
    )

    # --- the reap, the executor, the dead end ------------------------------
    monkeypatch.setattr(
        server, "_reap_managed_services", lambda *_a, **_kw: None,
    )

    def _executor_dispatch(*_a: Any, **_kw: Any) -> None:
        w.executor_dispatches.append(True)

    monkeypatch.setattr(
        server, "_run_repair_execution_async", _executor_dispatch,
    )

    def _dead_end(plan_id: str, reason: str, **kwargs: Any) -> None:
        w.dead_ends.append({"plan_id": plan_id, "reason": reason, **kwargs})
        if w.dead_end_writes_through:
            _real_dead_end(plan_id, reason, **kwargs)

    _real_dead_end = vl._dead_end_terminal
    monkeypatch.setattr(vl, "_dead_end_terminal", _dead_end)

    # --- the chain-ending terminal write -----------------------------------
    def _persist_terminal(
        _pid: str, status: str, stop_reason: Optional[str], **kwargs: Any,
    ) -> None:
        w.persisted_terminals.append({
            "status": status,
            "stop_reason": stop_reason,
            **kwargs,
        })

    monkeypatch.setattr(
        server, "_persist_verification_terminal", _persist_terminal,
    )

    # --- the questions -----------------------------------------------------
    def _ask_unusable(*args: Any, **kwargs: Any) -> str:
        w.unusable_questions.append({"args": args, "kwargs": kwargs})
        return "decision-unusable"

    monkeypatch.setattr(vl, "_ask_human_about_unusable_repair", _ask_unusable)

    def _ask_budget(*args: Any, **kwargs: Any) -> str:
        w.budget_questions.append({"args": args, "kwargs": kwargs})
        return "decision-budget"

    monkeypatch.setattr(
        vl, "_ask_human_about_repair_budget_exhausted", _ask_budget,
    )

    def _ask_dead_end(*args: Any, **kwargs: Any) -> str:
        w.dead_end_questions.append({"args": args, "kwargs": kwargs})
        return "decision-dead-end"

    monkeypatch.setattr(
        vl, "_ask_human_about_dead_end_without_repair", _ask_dead_end,
    )

    # --- the repair path ---------------------------------------------------
    monkeypatch.setattr(vl, "_repair_path_stop_reason", lambda _pid: "")
    monkeypatch.setattr(
        vl, "_get_pending_repair_tasks",
        lambda *_a, **_kw: list(w.pending_in_db),
    )

    # --- the dispatch ------------------------------------------------------
    def _dispatch(
        _pid: str, _plan_dir: Path, _orch: Any, round_number: int,
        **kwargs: Any,
    ):
        w.dispatched.append({
            "round_number": round_number,
            "resume": kwargs.get("resume"),
        })
        return {}, None

    monkeypatch.setattr(vl, "_dispatch_verification_round", _dispatch)

    import verification_cancel as _vc_mod

    monkeypatch.setattr(_vc_mod, "is_cancelled", lambda _pid: False)

    yield w

    # The callback may leave the plan in the process-wide registries; a
    # leftover entry keeps a later module's "every registry is empty"
    # early exit from firing, so give the registries back as they were.
    server._verification_legacy_state.pop(plan_id, None)
    server._verification_state.pop(plan_id, None)
    round_process_ledger.reset_for_tests()


def _callback(world: _World):
    """The repair-complete callback, as the auto-loop builds it."""
    return vl._make_repair_on_complete(
        world.plan_id, world.project_dir,
        round_token="verification_loop-PREV",
    )


# ---------------------------------------------------------------------------
# The named cases
# ---------------------------------------------------------------------------


def test_generation_failure_is_not_routed_to_executing_to_drain(
    world: _World,
) -> None:
    """The failure must not be mistaken for "there is nothing to repair".

    The drain route is the silent strand: the plan is routed to
    ``executing``, the executor finds no work, the chain comes back here
    and the round budget runs out — with a verdict that names the budget
    instead of the fault.
    """
    world.results = [dict(_GEN_ERROR_RESULT), dict(_LOOP_STOPPED_RESULT)]

    _callback(world)(0)

    assert world.drain_routes == [], (
        "the round was routed to executing to drain — a failed generation "
        "is not an empty repair queue"
    )
    assert world.dead_ends == [], (
        "the round wrote a dead-end terminal — a failed generation is not "
        f"a dead end; the dead ends were {world.dead_ends}"
    )
    assert world.executor_dispatches == [], (
        "the executor was dispatched — there is no repair work to run "
        "after a failed generation"
    )


def test_generation_failure_is_recorded_as_repair_generation_failed(
    world: _World,
) -> None:
    """The failure must be recorded — and it must not close the chain.

    ``repair_generation_failed`` is the reason an operator greps for, and
    it is deliberately not a chain-ending verdict: the loop is still
    working the plan.
    """
    world.results = [dict(_GEN_ERROR_RESULT), dict(_LOOP_STOPPED_RESULT)]

    _callback(world)(0)

    assert "repair_generation_failed" in world.stop_reasons, (
        "the generation failure was not recorded; the terminals were "
        f"{world.terminals}"
    )
    recorded = [
        t for t in world.terminals
        if t.get("stop_reason") == "repair_generation_failed"
    ][0]
    assert recorded["status"] == "failed"
    assert recorded.get("chain_ending") is False, (
        "the failure closed the chain — the round is retried, so the plan "
        "is still being worked on"
    )
    # The round's own in-memory record names the fault too.
    legacy = server._legacy_round_record(world.plan_id) or {}
    assert legacy.get("repair_generation_error") == "boom", (
        "the round's own record does not carry the generation error; it "
        f"carries {legacy.get('repair_generation_error')!r}"
    )
    assert legacy.get("updated_at"), (
        "the round's own record was not stamped — a reader cannot tell "
        "when the round failed"
    )


def test_generation_failure_with_budget_left_retries_the_round(
    world: _World,
) -> None:
    """A transient generation failure is retried, like any other fault.

    The retry re-enters verification for the NEXT round and resumes it,
    so only the failed VPs are re-measured and the generation is
    attempted again.
    """
    world.results = [dict(_GEN_ERROR_RESULT), dict(_LOOP_STOPPED_RESULT)]

    _callback(world)(0)

    assert len(world.cycles) == 2, (
        "the round was not retried — check_cycle_conditions ran "
        f"{len(world.cycles)} time(s)"
    )
    assert [c["round_number"] for c in world.cycles] == [1, 2], (
        "the retry did not advance to the next round; the rounds were "
        f"{[c['round_number'] for c in world.cycles]}"
    )
    assert world.dispatched, "the retry never dispatched a round"
    assert world.dispatched[-1]["resume"] is True, (
        "the re-entered round did not resume — a resume re-runs only the "
        "failed VPs"
    )
    assert world.drain_routes == []


def test_generation_failure_at_the_round_cap_stops_with_max_rounds_reached(
    world: _World,
) -> None:
    """With the budget spent, the plan stops — and asks first.

    The budget is the plan's own; the question goes out before the
    terminal write so the operator is handed a decision rather than a
    closed plan.
    """
    # The row says round 2 of 3 — so the round about to run IS the last
    # one the budget allows.
    world.seed_row(round_n=2, max_rounds=3)
    world.results = [dict(_GEN_ERROR_RESULT)]

    _callback(world)(0)

    assert world.budget_questions, (
        "the operator was not asked about the exhausted budget"
    )
    assert world.terminals[-1]["status"] == "loop_stopped", (
        "the plan did not stop when the budget ran out; the terminals "
        f"were {world.terminals}"
    )
    assert world.terminals[-1]["stop_reason"] == "max_rounds_reached"
    assert world.drain_routes == [], (
        "the exhausted budget still routed the plan to executing"
    )


def test_a_persistent_generation_failure_stops_at_the_round_cap(
    world: _World,
) -> None:
    """A generator that keeps failing cannot be retried for ever.

    The retry is bounded by the plan's round budget: the chain re-enters
    the next round, the generation fails again, and the round the budget
    allows is the last one — so the plan ends with a verdict that names
    the fault and the budget, instead of a silent strand.
    """
    world.seed_row(round_n=0, max_rounds=2)
    world.repeat = dict(_GEN_ERROR_RESULT)

    _callback(world)(0)

    assert [c["round_number"] for c in world.cycles] == [1, 2], (
        "the retries did not walk the budget's rounds; the rounds were "
        f"{[c['round_number'] for c in world.cycles]}"
    )
    assert world.terminals[-1]["status"] == "loop_stopped", (
        "the plan did not stop when the budget ran out; the terminals "
        f"were {world.terminals}"
    )
    assert world.terminals[-1]["stop_reason"] == "max_rounds_reached"
    assert world.budget_questions, (
        "the operator was not asked about the exhausted budget"
    )
    assert world.drain_routes == [], (
        "the exhausted budget still routed the plan to executing"
    )


def test_pending_db_tasks_win_over_a_generation_failure(world: _World) -> None:
    """The DB's pending RP-* tasks are merged FIRST, as the main loop does.

    A queue that still holds repair work is drained, not retried: the
    generation failed, but there is work the executor can still run.  The
    main loop merges ``_pending_db`` into the round's task list before it
    looks at ``repair_generation_error``, and this callback has to make
    the same call — otherwise the same round would take two different
    routes depending on which of the two loops ran it.
    """
    world.results = [dict(_GEN_ERROR_RESULT)]
    world.pending_in_db = [{"task_id": "RP-1", "title": "fix it"}]

    _callback(world)(0)

    assert world.executor_dispatches, (
        "the pending repair queue was not drained — the round took the "
        "generation-failure branch although there was repair work to run"
    )
    assert len(world.cycles) == 1, (
        "the round was retried although the repair queue still held work; "
        f"the rounds were {[c['round_number'] for c in world.cycles]}"
    )
    assert world.unusable_questions == [], (
        "the round asked a human although there was repair work to drain"
    )
    assert world.budget_questions == []
    assert "repair_generation_failed" not in world.stop_reasons, (
        "the generation failure was recorded although the round had "
        "repair work to run; the terminals were "
        f"{world.terminals}"
    )
    assert world.drain_routes == []


#: A round with no repair task at all — and no generation failure.
_NO_TASKS_RESULT: Dict[str, Any] = {
    "repair_tasks": [],
    "repair_generation_error": None,
    "repair_generation_error_kind": None,
    "status": "verification_failed",
    "stop_reason": None,
}


# ---------------------------------------------------------------------------
# The dead end — an empty repair queue says two different things
# ---------------------------------------------------------------------------
#
# The main loop has split them since 2026-11-22:
#
#   * failures, but nobody turned them into a task → an operator decides;
#   * no failures, nothing to repair → drain whatever execution work
#     remains.
#
# The post-repair callback used to send BOTH down the second road, which
# is the silent spin: the plan goes to ``executing``, the executor finds
# no work, the chain comes back, and nothing ever says why.


def test_failures_without_repair_tasks_go_to_an_operator(world: _World) -> None:
    """Failures and no repair task → the operator decides.

    The plan must not go back to ``executing``: there is nothing there to
    run, and the round that has real failures and zero repair work is
    exactly the case the operator has to answer.
    """
    world.results = [dict(_NO_TASKS_RESULT)]
    world.failed_ids = {"VP-021"}
    world.dead_end_writes_through = True

    _callback(world)(0)

    assert world.dead_end_questions, (
        "nobody was asked — the plan stopped without a decision reaching "
        "anybody"
    )
    assert world.dead_ends, "no dead end was recorded at all"
    dead_end = world.dead_ends[-1]
    assert dead_end["reason"] == vl.FAILURES_WITHOUT_REPAIR_TASKS_STOP_REASON, (
        "the dead end named the wrong reason; it was "
        f"{dead_end['reason']!r}"
    )
    assert dead_end["chain_ending"] is True, (
        "the dead end did not end the chain — going back to executing only "
        "spins the chain again"
    )
    assert dead_end["rollback_to_ready"] is False
    assert world.drain_routes == [], (
        "the plan was routed to executing although the round had failures "
        "and no repair task — that is the silent spin"
    )
    assert world.executor_dispatches == [], (
        "the executor was dispatched although there is no repair work"
    )
    # The terminal was really written — the dead-end writer ran.
    assert world.persisted_terminals, (
        "no chain-ending terminal was written; the plan's verdict is still "
        "the one the previous round left"
    )
    persisted = world.persisted_terminals[-1]
    assert persisted["stop_reason"] == (
        vl.FAILURES_WITHOUT_REPAIR_TASKS_STOP_REASON
    )
    assert persisted["chain_ending"] is True


def test_no_failures_still_routes_to_executing(world: _World) -> None:
    """No failures and no repair task → the drain route, unchanged.

    This is the zero-regression side: an empty repair queue with no
    failures in it really does mean "there is nothing to repair", and
    the round still goes and drains whatever execution work remains.
    """
    world.results = [dict(_NO_TASKS_RESULT)]
    world.failed_ids = set()

    _callback(world)(0)

    assert world.drain_routes == ["confirm_repair_and_rerun"], (
        "a round without failures must still route to executing — the "
        "empty repair queue meant 'nothing to repair' there"
    )
    assert world.executor_dispatches, (
        "the executor was not dispatched — the drain route has to hand the "
        "chain to it"
    )
    assert world.dead_end_questions == [], (
        "a round without failures asked a human — only failures with no "
        "repair task do"
    )
    assert not [
        d for d in world.dead_ends
        if d["reason"] == vl.FAILURES_WITHOUT_REPAIR_TASKS_STOP_REASON
    ], "a round without failures must not be terminalised"


def test_empty_parse_generation_failure_asks_a_human(world: _World) -> None:
    """``empty_parse`` means the model ANSWERED — a retry asks the same
    question and gets the same answer, so a human is needed."""
    result = dict(_GEN_ERROR_RESULT)
    result["repair_generation_error_kind"] = "empty_parse"
    world.results = [result, dict(_LOOP_STOPPED_RESULT)]

    _callback(world)(0)

    assert world.unusable_questions, (
        "the unusable-repair question was not asked — the round will be "
        "retried against the same answer until the budget runs out"
    )


def test_call_failed_generation_failure_does_not_ask(world: _World) -> None:
    """The counterweight: ``call_failed`` keeps today's behaviour.

    A timeout or an outage is transient, so the round is simply retried
    and nobody is woken up for it.
    """
    world.results = [dict(_GEN_ERROR_RESULT), dict(_LOOP_STOPPED_RESULT)]

    _callback(world)(0)

    assert world.unusable_questions == [], (
        "a transient call failure asked a human — only an unusable ANSWER "
        "does"
    )
    assert world.budget_questions == []
