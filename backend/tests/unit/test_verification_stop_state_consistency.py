"""A stop that froze a verification round must not leave it looking alive.

The 2026-12-29 hand-off incident (plan ``20261023-PDT-MiniMax-Code-CLI``)
------------------------------------------------------------------------
Round 2 was refused by the base-drift preflight, so the loop handed the
plan to a repair executor and **returned** — the round's thread was over,
and nothing of that round was running.  Its in-memory record, however,
still said ``verification_status="running"``; a record says that for as
long as nobody changes it.

Two readers took the string at face value, and they disagreed with the
world in opposite ways:

1. **The automatic verification entry skipped the round.**  Its
   duplicate-start guard asked "does the record say running?" and skipped
   the round nobody was running.  The plan sat there with nothing running
   it.
2. **The watchdog wrote the plan ``failed``.**  It asked the *live* fact
   (the thread), found it dead, found no execution in flight and no
   quota park — and declared
   ``verification_thread_died_unexpectedly``.

So a stop that froze a round turned into a failure, and the round that
was frozen never came back on its own: the plan had to be re-queued by
hand.

What is pinned here:

* the duplicate-start guard asks a **live fact**, not a status string:
  a live round still blocks a second start (and the refusal still keeps
  the plan from being completed underneath it), a hand-off and a quota
  park are still not deaths, and a round whose thread is **gone** is
  resumed instead of skipped;
* a stop converges the record of the round it interrupted — the round is
  frozen ("pending"), it keeps its number and its verdicts, and it is
  never written off as a failure;
* the stop's checkpoint names the round it froze and does not throw away
  the verdicts a verification-side checkpoint had already recorded;
* the lifecycle facade's liveness probe sees the **legacy** in-process
  round, so ``lifecycle/stop`` and ``routes.execution.stop_execution``
  answer the same question with the same judgement.

Test command::

    cd backend && python3 -m pytest \
        tests/unit/test_verification_stop_state_consistency.py -v
"""

from __future__ import annotations

import json
import sys
import threading
import time
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import pytest

# ``backend/`` 进 sys.path，``import verification_loop`` 才成立 ——
# 与仓库里其它测试文件同一套做法，从哪个目录起 pytest 都一样。
_BACKEND_DIR = Path(__file__).resolve().parents[2]
_REPO_ROOT = _BACKEND_DIR.parent
for _entry in (_BACKEND_DIR, _REPO_ROOT):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

import server as server_mod  # noqa: E402,F401  (imported for its side effect)
import stop_state  # noqa: E402
import stop_supervisor  # noqa: E402
import verification_cancel  # noqa: E402
import verification_loop  # noqa: E402
from pause_state import checkpoint_path, read_pause_checkpoint  # noqa: E402
from routes import execution as routes_execution  # noqa: E402
from routes import verification as routes_verification  # noqa: E402
from state_machine.db.connection import open as open_db  # noqa: E402
from state_machine.db.schema import migrate  # noqa: E402
from state_machine.repositories.routing_repository import (  # noqa: E402
    RoutingRepository,
)
from state_machine.repositories.verification_repository import (  # noqa: E402
    VerificationRepository,
)

pytestmark = pytest.mark.unit

#: The plan this file judges.  Not a date-shaped id: the privacy scan
#: rejects those in new files.
PLAN_ID = "verify-stop-state-consistency"

#: The round the plan had reached when the stop interrupted it.
INTERRUPTED_ROUND = 2

#: The verdicts the interrupted round had already reached.  They are the
#: round's own work: a stop must not throw them away.
ROUND_VERDICTS = [
    {
        "vp_id": "VP-001",
        "status": "PASSED",
        "worker_id": "executor",
        "seq": 1,
        "reasons": [],
        "evidence": {},
    },
    {
        "vp_id": "VP-002",
        "status": "FAILED",
        "worker_id": "executor",
        "seq": 2,
        "reasons": ["500"],
        "evidence": {},
    },
]

#: The round's own summary, as the legacy record keeps it.
ROUND_RESULTS = {
    "pytest_summary": "1 passed, 1 failed",
    "llm_findings": "",
    "performance_metrics": {},
}


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def hermetic(tmp_path, monkeypatch):
    """A hermetic plan directory + state database + project tree.

    The state database is the plan's own truth (``plan_verification``), so
    a developer's ``state.db`` must never be read or written by a test.
    """
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    project_dir = tmp_path / "project"
    project_dir.mkdir(parents=True, exist_ok=True)

    db_path = tmp_path / "state.db"
    conn = open_db(db_path)
    try:
        migrate(conn)
    finally:
        conn.close()

    monkeypatch.setattr(server_mod, "_state_db_path", lambda: db_path)
    monkeypatch.setattr(server_mod, "_plan_dir", lambda pid: plan_dir)
    monkeypatch.setattr(server_mod, "create_coding_tool", lambda *a, **k: None)

    # The in-memory round tables are process-global: a round this file
    # started would otherwise make the NEXT test look like a duplicate
    # auto-start.
    legacy_before = dict(server_mod._verification_legacy_state)
    handles_before = dict(server_mod._verification_state)
    execution_before = dict(server_mod._execution_state)
    yield SimpleNamespace(
        plan_dir=plan_dir,
        project_dir=project_dir,
        db_path=db_path,
    )
    with server_mod._verification_lock:
        server_mod._verification_legacy_state.clear()
        server_mod._verification_legacy_state.update(legacy_before)
        server_mod._verification_state.clear()
        server_mod._verification_state.update(handles_before)
    server_mod._execution_state.clear()
    server_mod._execution_state.update(execution_before)


@pytest.fixture
def live_threads():
    """Threads this file started, and their stop switches."""
    started: List[Any] = []
    yield started
    for thread, switch in started:
        switch.set()
        thread.join(timeout=5)


@pytest.fixture
def legacy_slot():
    """Install a legacy round record; restore the table afterwards.

    The legacy table is process-global, so a record left behind would
    make the NEXT test look like a plan with a round in flight.
    """
    before = dict(server_mod._verification_legacy_state)

    def _install(record: Dict[str, Any]) -> Dict[str, Any]:
        with server_mod._verification_lock:
            server_mod._verification_legacy_state[PLAN_ID] = record
        return record

    yield _install
    with server_mod._verification_lock:
        server_mod._verification_legacy_state.clear()
        server_mod._verification_legacy_state.update(before)


def _ended_thread() -> threading.Thread:
    """A thread that has already finished — the hand-off's round thread."""
    thread = threading.Thread(target=lambda: None)
    thread.start()
    thread.join(timeout=5)
    assert not thread.is_alive(), "the test's thread must really be over"
    return thread


def _live_thread(live_threads) -> threading.Thread:
    """A thread that is still running — a round that owns the plan."""
    switch = threading.Event()
    thread = threading.Thread(target=switch.wait, daemon=True)
    thread.start()
    live_threads.append((thread, switch))
    assert thread.is_alive()
    return thread


def _legacy_record(
    *,
    thread: Any,
    status: str = "running",
    round_no: int = INTERRUPTED_ROUND,
    **extra: Any,
) -> Dict[str, Any]:
    """The legacy in-process round's record, as the production writes it."""
    record: Dict[str, Any] = {
        "plan_id": PLAN_ID,
        "verification_status": status,
        "verification_round": round_no,
        "verification_max_rounds": 5,
        "results": dict(ROUND_RESULTS),
        "repair_tasks": [],
        "started_at": "2026-12-29T20:37:28",
        "updated_at": "2026-12-29T20:37:32",
        "orchestrator": None,
        "thread": thread,
        "stop_reason": None,
    }
    record.update(extra)
    return record


def _seed_row(db_path: Path, *, round_no: int, status: str) -> None:
    """The plan's own verification row — the fact the start judgment reads."""
    conn = open_db(db_path)
    try:
        migrate(conn)
        repo = VerificationRepository(conn)
        repo.insert(PLAN_ID, status, round=round_no, max_rounds=5)
        conn.commit()
    finally:
        conn.close()


def _capture_the_dispatch(monkeypatch, seen: Dict[str, Any]) -> None:
    """Stop the loop right after it has chosen the round.

    The loop dispatches the round through ``_dispatch_verification_round``;
    replacing it with a recorder turns "did the automatic entry start the
    round?" into a question with an answer, and stops the loop before it
    spends a token.
    """

    def _fake(plan_id, plan_dir, orch, round_number, **kwargs):
        seen["round"] = round_number
        seen["resume"] = kwargs.get("resume")
        raise verification_loop.VerificationCancelled(plan_id, "test stop")

    monkeypatch.setattr(
        verification_loop, "_dispatch_verification_round", _fake,
    )


def _run_the_auto_entry(hermetic, outcome=None) -> Any:
    """Drive the production entry — no round number is passed in."""
    outcome = outcome or verification_loop._VerificationLoopOutcome()
    verification_loop._run_auto_verification_loop_inner(
        PLAN_ID, hermetic.plan_dir, hermetic.project_dir,
        max_rounds=5, outcome=outcome,
    )
    return outcome


def _wait_until(predicate, timeout: float = 30.0) -> bool:
    """Wait for a terminal condition — a stop is a process, not an instant."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return bool(predicate())


# ---------------------------------------------------------------------------
# 1. The duplicate-start guard asks a live fact, not a status string
# ---------------------------------------------------------------------------


def test_a_dead_threads_record_does_not_skip_the_round(hermetic, monkeypatch):
    """The incident: the hand-off ended, the record still said "running".

    Nothing of the round is running any more — its thread is over and no
    repair execution is in flight — so the round nobody was running must
    be RESUMED, not skipped.
    """
    _seed_row(
        hermetic.db_path, round_no=INTERRUPTED_ROUND, status="running",
    )
    with server_mod._verification_lock:
        server_mod._verification_legacy_state[PLAN_ID] = _legacy_record(
            thread=_ended_thread(),
        )
    seen: Dict[str, Any] = {}
    _capture_the_dispatch(monkeypatch, seen)

    outcome = _run_the_auto_entry(hermetic)

    assert seen.get("round") == INTERRUPTED_ROUND, (
        "the round nobody was running must be started — the automatic "
        f"entry dispatched nothing at all: {seen!r}"
    )
    assert seen.get("resume") is True, (
        "the interrupted round is resumed in place — it keeps the "
        f"conclusions it already reached (resume={seen.get('resume')!r})"
    )
    assert outcome.refused is False, (
        "this run's round is not a refusal — the round was started"
    )


def test_the_resumed_round_keeps_its_number_and_its_verdicts(
    hermetic, monkeypatch,
):
    """The demotion must not throw the round's own work away.

    The record is demoted, not replaced: the round number and the
    results are the round's, and the next start resumes THAT round.
    """
    _seed_row(
        hermetic.db_path, round_no=INTERRUPTED_ROUND, status="running",
    )
    record = _legacy_record(thread=_ended_thread())
    with server_mod._verification_lock:
        server_mod._verification_legacy_state[PLAN_ID] = record
    _capture_the_dispatch(monkeypatch, {})

    _run_the_auto_entry(hermetic)

    with server_mod._verification_lock:
        after = server_mod._verification_legacy_state[PLAN_ID]
    assert after is record, (
        "the record must be demoted, not replaced by a fresh one — a fresh "
        "record knows nothing about the round that was interrupted"
    )
    assert after.get("results") == ROUND_RESULTS, (
        "the round's own results must survive the resume — they are the "
        f"round's work: {after.get('results')!r}"
    )


def test_a_live_round_still_skips_the_duplicate_start(
    hermetic, monkeypatch, live_threads,
):
    """A round that really is running keeps the duplicate-start guard.

    The guard is not the bug — a second round on top of a live one is
    worse than a skipped round.  Only a round that is KNOWN to be gone
    releases the plan.
    """
    _seed_row(
        hermetic.db_path, round_no=INTERRUPTED_ROUND, status="running",
    )
    with server_mod._verification_lock:
        server_mod._verification_legacy_state[PLAN_ID] = _legacy_record(
            thread=_live_thread(live_threads),
        )
    seen: Dict[str, Any] = {}
    _capture_the_dispatch(monkeypatch, seen)

    outcome = _run_the_auto_entry(hermetic)

    assert not seen, (
        f"a live round must still block the duplicate auto-start: {seen!r}"
    )
    assert outcome.refused is True, (
        "a duplicate start that dispatches nothing is a REFUSAL — the "
        "plan's verification workflow is still running, it is just not "
        "this run"
    )


def test_a_thread_that_cannot_be_asked_still_owns_the_plan(
    hermetic, monkeypatch,
):
    """A thread that cannot answer is not known to be dead.

    The guard's question is "may a SECOND round start on top of this
    one?", and its conservative direction is the opposite of the status
    counters': a round whose handle cannot be asked still owns the plan.
    """
    _seed_row(
        hermetic.db_path, round_no=INTERRUPTED_ROUND, status="running",
    )
    with server_mod._verification_lock:
        server_mod._verification_legacy_state[PLAN_ID] = _legacy_record(
            thread=object(),
        )
    seen: Dict[str, Any] = {}
    _capture_the_dispatch(monkeypatch, seen)

    outcome = _run_the_auto_entry(hermetic)

    assert not seen, (
        "a round whose thread cannot be asked must still block the "
        f"duplicate auto-start: {seen!r}"
    )
    assert outcome.refused is True


def test_a_hand_off_in_flight_is_not_a_dead_round(hermetic, monkeypatch):
    """The round's thread is gone, but its repair execution is running.

    That is the hand-off: the round gave the plan over and is not over.
    Starting a second round on top of it would run the same plan twice.
    """
    _seed_row(
        hermetic.db_path, round_no=INTERRUPTED_ROUND, status="running",
    )
    record = _legacy_record(thread=_ended_thread())
    with server_mod._verification_lock:
        server_mod._verification_legacy_state[PLAN_ID] = record
    # The repair executor is still in flight.
    server_mod._execution_state[PLAN_ID] = {
        "status": "running", "ended_at": None,
    }
    seen: Dict[str, Any] = {}
    _capture_the_dispatch(monkeypatch, seen)

    outcome = _run_the_auto_entry(hermetic)

    assert not seen, (
        "a hand-off in flight is not a dead round — a second round over "
        f"it would run the same plan twice: {seen!r}"
    )
    assert outcome.refused is True
    assert record.get("verification_status") == "running", (
        "the hand-off still owns the plan — its record must not be "
        f"demoted: {record.get('verification_status')!r}"
    )


def test_a_parked_round_is_not_a_dead_round(hermetic, monkeypatch):
    """Waiting for a quota window is not death either.

    A parked round must not be judged dead and must not be started a
    second time.
    """
    _seed_row(
        hermetic.db_path, round_no=INTERRUPTED_ROUND, status="running",
    )
    record = _legacy_record(thread=_ended_thread())
    with server_mod._verification_lock:
        server_mod._verification_legacy_state[PLAN_ID] = record
    server_mod._execution_state[PLAN_ID] = {"status": "waiting_for_quota"}
    seen: Dict[str, Any] = {}
    _capture_the_dispatch(monkeypatch, seen)

    outcome = _run_the_auto_entry(hermetic)

    assert not seen, (
        f"a parked round must not be started a second time: {seen!r}"
    )
    assert outcome.refused is True
    assert record.get("verification_status") == "running", (
        "a parked round still owns the plan — its record must not be "
        f"demoted: {record.get('verification_status')!r}"
    )


def test_the_recovered_ghost_is_still_demoted_and_resumed(
    hermetic, monkeypatch,
):
    """The 2026-12-24 ghost keeps working: recovered, no thread.

    The boot-299 incident's fix must not be weakened by this one.
    """
    _seed_row(
        hermetic.db_path, round_no=INTERRUPTED_ROUND, status="running",
    )
    with server_mod._verification_lock:
        server_mod._verification_legacy_state[PLAN_ID] = _legacy_record(
            thread=None,
            recovered=True,
            resumed_from_shutdown=True,
        )
    seen: Dict[str, Any] = {}
    _capture_the_dispatch(monkeypatch, seen)

    outcome = _run_the_auto_entry(hermetic)

    assert seen.get("round") == INTERRUPTED_ROUND, (
        f"the recovered ghost must be resumed, not skipped: {seen!r}"
    )
    assert outcome.refused is False


def test_the_auto_entry_writes_the_tool_onto_the_round_it_owns(
    hermetic, monkeypatch,
):
    """The tool belongs to the round's own record.

    The auto loop's record lives in the legacy table, so a tool written
    onto (and read back from) the handle table was lost — and the round
    that follows a base merge ran with the default tool instead of the
    tool of the round it follows.
    """
    _seed_row(
        hermetic.db_path, round_no=INTERRUPTED_ROUND, status="running",
    )
    _capture_the_dispatch(monkeypatch, {})

    verification_loop._run_auto_verification_loop_inner(
        PLAN_ID, hermetic.plan_dir, hermetic.project_dir,
        max_rounds=5, tool="claude",
    )

    with server_mod._verification_lock:
        record = server_mod._verification_legacy_state[PLAN_ID]
    assert record.get("tool") == "claude", (
        "the tool this run uses must be written onto the record the run "
        f"owns: {record.get('tool')!r}"
    )


# ---------------------------------------------------------------------------
# 2. The stop boundary converges the record it interrupted
# ---------------------------------------------------------------------------


def test_a_stopped_round_is_not_judged_dead_by_the_watchdog(
    hermetic, monkeypatch,
):
    """A frozen round must not be written off as a death.

    The watchdog's ladder judges DEAD rounds; a converged round is not
    dead — it is frozen, and the next start resumes it.
    """
    record = _legacy_record(thread=_ended_thread())
    with server_mod._verification_lock:
        server_mod._verification_legacy_state[PLAN_ID] = record

    converged = server_mod._converge_stopped_verification_round(
        PLAN_ID, reason="test stop",
    )

    assert converged is record
    assert record.get("verification_status") == "pending", (
        "a stopped round must not keep saying 'running' — the string is "
        "what the guard and the watchdog both read"
    )
    with patch.object(
        server_mod, "_persist_verification_terminal",
    ) as persist:
        verification_loop._lazy_check_verification(PLAN_ID)
    assert not persist.called, (
        "a stopped round was written off as a death — a stop is a pause, "
        "not a verdict"
    )


def test_the_convergence_keeps_the_round_number_and_the_verdicts(legacy_slot):
    """What is converged is the STATUS — not the round's own work."""
    record = legacy_slot(_legacy_record(
        thread=_ended_thread(),
        repair_tasks=[{"task_id": "RP-001"}],
        stop_reason="repair_dispatched",
        repair_generation_error="boom",
    ))

    converged = server_mod._converge_stopped_verification_round(
        PLAN_ID, reason="test stop",
    )

    assert converged is record
    assert record.get("verification_status") == "pending"
    assert record.get("verification_round") == INTERRUPTED_ROUND, (
        "the round number is the contract the verdicts are written "
        f"against — it must survive the stop: {record.get('verification_round')!r}"
    )
    assert record.get("results") == ROUND_RESULTS, (
        f"the round's own results must survive: {record.get('results')!r}"
    )
    assert record.get("repair_tasks") == [], (
        "the leftovers of the interrupted round must not be rendered as "
        "the next round's work"
    )
    assert "stop_reason" not in record
    assert "repair_generation_error" not in record


def test_the_convergence_leaves_a_live_round_alone(live_threads, legacy_slot):
    """A round that is still running is not stopped by a stop."""
    record = legacy_slot(_legacy_record(thread=_live_thread(live_threads)))

    converged = server_mod._converge_stopped_verification_round(
        PLAN_ID, reason="test stop",
    )

    assert converged is None
    assert record.get("verification_status") == "running"


def test_the_convergence_leaves_a_round_it_cannot_ask_alone(legacy_slot):
    """A thread that cannot be asked is not known to be stopped."""
    record = legacy_slot(_legacy_record(thread=object()))

    converged = server_mod._converge_stopped_verification_round(
        PLAN_ID, reason="test stop",
    )

    assert converged is None
    assert record.get("verification_status") == "running"


def test_the_convergence_ignores_a_record_that_is_not_running(legacy_slot):
    """A record that is not running has nothing to converge."""
    record = legacy_slot(
        _legacy_record(thread=_ended_thread(), status="pending"),
    )

    converged = server_mod._converge_stopped_verification_round(
        PLAN_ID, reason="test stop",
    )

    assert converged is None
    assert record.get("verification_status") == "pending"


def test_the_repair_completion_stop_branch_converges_the_record(
    hermetic, monkeypatch,
):
    """The repair's own callback converges the round it stopped.

    The callback used to return on the stop gate and leave the record
    saying "running" — the lie that outlived the stop.
    """
    record = _legacy_record(thread=_ended_thread())
    with server_mod._verification_lock:
        server_mod._verification_legacy_state[PLAN_ID] = record
    verification_cancel.request_cancel(PLAN_ID)

    callback = verification_loop._make_repair_on_complete(
        PLAN_ID, hermetic.project_dir,
    )
    with patch.object(
        server_mod, "_persist_verification_terminal",
    ) as persist:
        callback(-15)

    assert record.get("verification_status") == "pending", (
        "the stopped round's record must be converged — it is the record "
        "the automatic entry and the watchdog both read"
    )
    assert record.get("verification_round") == INTERRUPTED_ROUND
    assert not persist.called, (
        "a stop is not a verdict — the callback must not write a terminal "
        "verdict for the plan"
    )


# ---------------------------------------------------------------------------
# 3. The stop's checkpoint names the round it froze
# ---------------------------------------------------------------------------


class _FakeProc:
    """A live process handle — the route only ever asks it ``poll()``."""

    def __init__(self, pid: int = 4242) -> None:
        self.pid = pid
        self.alive = True
        self.returncode = None

    def poll(self) -> Optional[int]:
        return None if self.alive else (self.returncode or 0)

    def wait(self, timeout=None) -> int:
        threading.Event().wait(timeout=30)
        return 0

    def terminate(self) -> None:
        self.alive = False


@pytest.fixture
def stop_env(tmp_path, monkeypatch):
    """Per-test PLANS_DIR + state.db isolation for the stop endpoint."""
    plans_dir = tmp_path / "plans"
    plans_dir.mkdir()
    db_path = tmp_path / "state.db"
    conn = open_db(db_path)
    migrate(conn)
    conn.close()

    monkeypatch.setattr(server_mod, "PLANS_DIR", plans_dir)
    monkeypatch.setattr(server_mod, "_state_db_path", lambda *a, **k: db_path)
    monkeypatch.setenv("PDT_STOP_QUIET_SECONDS", "0.2")
    monkeypatch.setattr(
        server_mod, "_kill_process_tree", lambda *a, **k: True,
    )
    monkeypatch.setattr(server_mod, "create_coding_tool", lambda *a, **k: None)
    server_mod._execution_state.clear()
    verification_cancel._reset_for_tests()
    stop_state._reset_for_tests()
    stop_supervisor._reset_for_tests()
    legacy_before = dict(server_mod._verification_legacy_state)
    yield SimpleNamespace(plans_dir=plans_dir, db_path=db_path)
    server_mod._execution_state.clear()
    server_mod._verification_legacy_state.clear()
    server_mod._verification_legacy_state.update(legacy_before)
    stop_supervisor._reset_for_tests()
    stop_state._reset_for_tests()
    verification_cancel._reset_for_tests()


def _seed_stoppable_plan(plans_dir: Path, db_path: Path):
    """A plan with a routing row, a phase and a running execution."""
    plan_dir = plans_dir / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "logs").mkdir(exist_ok=True)
    project_dir = plan_dir / "project"
    project_dir.mkdir(exist_ok=True)
    (plan_dir / "tasks.json").write_text(
        json.dumps({"tasks": [{"id": "1", "title": "first task"}]}),
        encoding="utf-8",
    )
    (plan_dir / "plan_state.json").write_text(
        json.dumps({
            "plan_id": PLAN_ID,
            "current_phase": "executing",
            "completed_phases": ["execution"],
            "review_rounds": {"prd": 0, "arch": 0, "test": 0},
            "flags": {"arch_enabled": False, "test_enabled": False},
        }),
        encoding="utf-8",
    )
    conn = open_db(db_path)
    try:
        migrate(conn)
        RoutingRepository(conn).insert(PLAN_ID, "executing")
    finally:
        conn.close()
    server_mod._execution_state[PLAN_ID] = {
        "status": "running",
        "logs": deque(maxlen=100),
        "project_dir": str(project_dir),
        "process": _FakeProc(),
        "started_at": "2026-12-29T20:48:00",
        "ended_at": None,
        "pid": 4242,
        "stop_reason": None,
    }
    return plan_dir, project_dir


def _read_phase(db_path: Path) -> str:
    conn = open_db(db_path)
    try:
        row = RoutingRepository(conn).current(PLAN_ID)
    finally:
        conn.close()
    return (row or {}).get("current_phase")


def _seed_verification_row(
    db_path: Path, *, round_no: int, status: str, verdicts=(),
) -> None:
    """The plan's own verification row — the durable trace of the round.

    The executor appends the round's verdicts to this row as it goes, one
    VP at a time, and the row's ``round`` is what a later start resolves
    the round from.
    """
    conn = open_db(db_path)
    try:
        migrate(conn)
        repo = VerificationRepository(conn)
        repo.insert(PLAN_ID, status, round=round_no, max_rounds=5)
        for verdict in verdicts:
            repo.append_verdict(PLAN_ID, verdict)
        conn.commit()
    finally:
        conn.close()


def _read_verification_row(db_path: Path) -> Dict[str, Any]:
    conn = open_db(db_path)
    try:
        repo = VerificationRepository(conn)
        row = dict(repo.current(PLAN_ID) or {})
        # 裁决账本已经搬到 ``plan_verdict_ledger``（一行一条裁决），
        # ``plan_verification.verdicts`` 这一列不再存历史。测试断言的
        # 是"这一轮收过的裁决还在不在"，所以这里从账本把完整历史取回
        # 放在同一个键上——列的位置换了，断言的语义不变。
        row["verdicts"] = repo.verdicts(PLAN_ID)
        return row
    finally:
        conn.close()


def test_the_execution_stop_converges_the_round_it_interrupted(stop_env):
    """A stop that froze a round must not leave the record saying "running".

    This is the production endpoint the operator pressed, driven through
    the HTTP surface: the stop kills the plan's tree, and the round the
    stop interrupted is frozen.
    """
    plan_dir, _project_dir = _seed_stoppable_plan(
        stop_env.plans_dir, stop_env.db_path,
    )
    record = _legacy_record(thread=_ended_thread())
    with server_mod._verification_lock:
        server_mod._verification_legacy_state[PLAN_ID] = record

    from fastapi.testclient import TestClient

    client = TestClient(server_mod.app)
    response = client.post(f"/api/execution/{PLAN_ID}/stop")
    assert response.status_code == 200, response.text

    assert _wait_until(
        lambda: _read_phase(stop_env.db_path) == "stopped",
    ), "the stop must land"

    assert record.get("verification_status") == "pending", (
        "a stopped round must not keep saying 'running' — the string is "
        "what the automatic entry and the watchdog both read"
    )
    assert record.get("verification_round") == INTERRUPTED_ROUND, (
        "the interrupted round keeps its number so the next start resumes "
        f"it: {record.get('verification_round')!r}"
    )
    assert record.get("results") == ROUND_RESULTS


def test_the_stop_checkpoint_names_the_round_it_froze(stop_env):
    """The pause point says which round the stop interrupted."""
    plan_dir, _project_dir = _seed_stoppable_plan(
        stop_env.plans_dir, stop_env.db_path,
    )
    record = _legacy_record(thread=_ended_thread())
    with server_mod._verification_lock:
        server_mod._verification_legacy_state[PLAN_ID] = record

    from fastapi.testclient import TestClient

    client = TestClient(server_mod.app)
    response = client.post(f"/api/execution/{PLAN_ID}/stop")
    assert response.status_code == 200, response.text
    assert _wait_until(
        lambda: _read_phase(stop_env.db_path) == "stopped",
    ), "the stop must land"

    checkpoint = read_pause_checkpoint(plan_dir)
    assert checkpoint is not None, (
        "the stop must leave a resume point behind — 'stop is a pause' is "
        "the whole contract"
    )
    assert checkpoint.get("verification_round") == INTERRUPTED_ROUND, (
        "the pause point must name the verification round the stop "
        f"froze: {checkpoint.get('verification_round')!r}"
    )
    assert "verification" in (checkpoint.get("kinds") or []), (
        "the pause covered a verification round as well as the execution — "
        f"the kinds must say so: {checkpoint.get('kinds')!r}"
    )


def test_the_stop_keeps_the_verdicts_a_verification_checkpoint_recorded(
    stop_env,
):
    """The lifecycle's "both" branch must not lose the round's verdicts.

    That branch stops the verification FIRST and the execution SECOND, so
    the execution's write lands on top of the verification's document.
    The verdicts are the round's work: a resume that lost them re-asks
    the verification points the round had already answered.
    """
    plan_dir, _project_dir = _seed_stoppable_plan(
        stop_env.plans_dir, stop_env.db_path,
    )
    routes_verification._write_verification_checkpoint(
        plan_dir,
        project_dir=str(plan_dir / "project"),
        round_n=INTERRUPTED_ROUND,
        verdicts=ROUND_VERDICTS,
        interrupted_tasks=[],
        reason="user_stopped",
    )

    from fastapi.testclient import TestClient

    client = TestClient(server_mod.app)
    response = client.post(f"/api/execution/{PLAN_ID}/stop")
    assert response.status_code == 200, response.text
    assert _wait_until(
        lambda: _read_phase(stop_env.db_path) == "stopped",
    ), "the stop must land"

    checkpoint = read_pause_checkpoint(plan_dir)
    assert checkpoint is not None
    assert checkpoint.get("verification_round") == INTERRUPTED_ROUND, (
        "the verification round must survive the execution's write: "
        f"{checkpoint.get('verification_round')!r}"
    )
    assert checkpoint.get("verdicts") == ROUND_VERDICTS, (
        "the round's verdicts must survive the execution's write — they "
        f"are the round's own work: {checkpoint.get('verdicts')!r}"
    )


# ---------------------------------------------------------------------------
# 4. The whole chain: a stop freezes the round and the next start resumes it
# ---------------------------------------------------------------------------


def test_a_stopped_round_is_resumed_by_the_next_auto_entry(
    stop_env, monkeypatch,
):
    """Stop freezes, the next start resumes — the whole chain, end to end.

    This is the claim the incident turned on: the stop froze the round,
    and the next automatic entry has to pick THAT round up — not skip it
    (the stale "running" string) and not start a fresh one (round 1).

    The round's identity lives in the plan's own row: it names the round
    that was in flight and holds the verdicts the executor appended as it
    went.  The stop must not disturb it, and the next entry must read
    it.
    """
    plan_dir, project_dir = _seed_stoppable_plan(
        stop_env.plans_dir, stop_env.db_path,
    )
    _seed_verification_row(
        stop_env.db_path,
        round_no=INTERRUPTED_ROUND,
        status="running",
        verdicts=ROUND_VERDICTS,
    )
    record = _legacy_record(thread=_ended_thread())
    with server_mod._verification_lock:
        server_mod._verification_legacy_state[PLAN_ID] = record

    from fastapi.testclient import TestClient

    client = TestClient(server_mod.app)
    response = client.post(f"/api/execution/{PLAN_ID}/stop")
    assert response.status_code == 200, response.text
    assert _wait_until(
        lambda: _read_phase(stop_env.db_path) == "stopped",
    ), "the stop must land"

    # The round is frozen — not failed, and not written off.
    assert record.get("verification_status") == "pending"

    # The plan's own row still names the round that was in flight, and it
    # still holds the verdicts the round had reached.
    #
    # The row's STATUS is the state authority's own word for "the round
    # was interrupted": the phase transition into ``stopped`` closes the
    # live verification row with ``loop_stopped`` — and that is one of
    # the three states a start resumes from ("running" /
    # "loop_stopped" / "waiting_for_quota" with a round > 0).
    row = _read_verification_row(stop_env.db_path)
    assert row.get("round") == INTERRUPTED_ROUND, (
        f"the stop must not disturb the round the row names: {row.get('round')!r}"
    )
    assert row.get("verification_status") == "loop_stopped", (
        "the row must carry an INTERRUPTED word — that is what makes the "
        "next start resume this round instead of starting a new one: "
        f"{row.get('verification_status')!r}"
    )
    assert row.get("verdicts") == ROUND_VERDICTS, (
        f"the round's verdicts must survive the stop: {row.get('verdicts')!r}"
    )

    # The next automatic entry resumes THAT round.
    #
    # A start clears the stop's cancel flag first (``start_execution`` →
    # ``verification_cancel.clear`` — ``backend/routes/execution.py``),
    # and only then may a round run again.  The flag is what the loop
    # checks at the top of every round.
    verification_cancel.clear(PLAN_ID)
    seen: Dict[str, Any] = {}
    _capture_the_dispatch(monkeypatch, seen)
    verification_loop._run_auto_verification_loop_inner(
        PLAN_ID, plan_dir, project_dir, max_rounds=5,
    )

    assert seen.get("round") == INTERRUPTED_ROUND, (
        "the interrupted round must be resumed in place — the automatic "
        f"entry dispatched round {seen.get('round')!r} ({seen!r})"
    )
    assert seen.get("resume") is True, (
        "a resumed round is a resume: it keeps the conclusions it already "
        f"reached (resume={seen.get('resume')!r})"
    )
    assert _read_verification_row(stop_env.db_path).get("round") == (
        INTERRUPTED_ROUND
    ), "the row must still name the round after the resume"


# ---------------------------------------------------------------------------
# 5. The lifecycle facade sees the legacy in-process round
# ---------------------------------------------------------------------------


@pytest.fixture
def lifecycle_plan(tmp_path, monkeypatch):
    """A plan directory the lifecycle facade can stop."""
    plans_dir = tmp_path / "plans"
    plan_dir = plans_dir / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "plan_state.json").write_text(
        json.dumps({"plan_id": PLAN_ID, "current_phase": "queued"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(server_mod, "PLANS_DIR", plans_dir)
    legacy_before = dict(server_mod._verification_legacy_state)
    handles_before = dict(server_mod._verification_state)
    execution_before = dict(server_mod._execution_state)
    yield plan_dir
    server_mod._verification_legacy_state.clear()
    server_mod._verification_legacy_state.update(legacy_before)
    server_mod._verification_state.clear()
    server_mod._verification_state.update(handles_before)
    server_mod._execution_state.clear()
    server_mod._execution_state.update(execution_before)


@pytest.fixture
def handler_calls(monkeypatch):
    """The two stop endpoints, replaced by recorders.

    ``import server`` must come before ``from routes import ...``: the
    routes import ``server`` at module level and ``server`` imports the
    routes at its end — the other order is a half-initialised circular
    import.
    """
    import server  # noqa: F401  (import order is load-bearing)

    calls: List[Any] = []

    monkeypatch.setattr(
        routes_execution, "stop_execution",
        lambda plan_id, discard=False: calls.append(("execution", plan_id)),
    )
    monkeypatch.setattr(
        routes_verification, "stop_verification",
        lambda plan_id: calls.append(("verification", plan_id)),
    )
    return calls


def test_the_lifecycle_probe_sees_a_legacy_round(
    lifecycle_plan, handler_calls, live_threads,
):
    """A legacy in-process round must be visible to the lifecycle facade.

    The facade used to read the handle table only, so a round that runs
    in-process was invisible to it: ``lifecycle/stop`` and
    ``routes.execution.stop_execution`` answered the same question with
    two different judgements.
    """
    from plan_lifecycle_service import PlanLifecycleService

    with server_mod._verification_lock:
        server_mod._verification_legacy_state[PLAN_ID] = _legacy_record(
            thread=_live_thread(live_threads),
        )

    assert PlanLifecycleService._verification_alive(PLAN_ID) is True, (
        "a live legacy round must be visible to the lifecycle probe"
    )
    result = PlanLifecycleService().stop_plan(PLAN_ID)

    assert result.dispatched == "verification", (
        "a live verification round must be stopped by the verification "
        f"side, not by the execution side: {result.dispatched!r}"
    )
    assert handler_calls == [("verification", PLAN_ID)]


def test_the_lifecycle_probe_does_not_see_a_dead_legacy_round(
    lifecycle_plan, handler_calls,
):
    """A round whose thread is gone does not own the plan."""
    from plan_lifecycle_service import PlanLifecycleService

    with server_mod._verification_lock:
        server_mod._verification_legacy_state[PLAN_ID] = _legacy_record(
            thread=_ended_thread(),
        )

    assert PlanLifecycleService._verification_alive(PLAN_ID) is False, (
        "a round whose thread is gone must not be read as a live round"
    )


def test_the_lifecycle_probe_stops_the_verification_first_when_both_are_alive(
    lifecycle_plan, handler_calls, live_threads,
):
    """Both sides in flight → the verification is stopped first.

    The verification is the outer loop: it does not stop, it starts a
    new round as soon as the execution is stopped.
    """
    from plan_lifecycle_service import PlanLifecycleService

    with server_mod._verification_lock:
        server_mod._verification_legacy_state[PLAN_ID] = _legacy_record(
            thread=_live_thread(live_threads),
        )
    server_mod._execution_state[PLAN_ID] = {
        "status": "running", "ended_at": None,
    }

    result = PlanLifecycleService().stop_plan(PLAN_ID)

    assert result.dispatched == "verification"
    assert result.detail == "both"
    assert handler_calls == [
        ("verification", PLAN_ID),
        ("execution", PLAN_ID),
    ]
