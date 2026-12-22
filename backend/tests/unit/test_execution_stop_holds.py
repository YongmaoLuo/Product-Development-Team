"""2026-10-23: ``POST /api/execution/{id}/stop`` must actually HOLD.

The live plan ``20261022-932bd42d-2`` answered the operator's stop
with a clean ``200 {"status": "stopped", "paused": true,
"interrupted_task_count": 1}`` — and then re-entered verification
**0.9 seconds later**, ran four more verification rounds, manufactured
another repair batch and spawned a fresh executor
(``execution_started total_tasks=18``).

The chain, every hop of it:

    routes/execution.py::stop_execution
      -> _stop_running_execution            (kills the executor's pgid)
      -> the killed process's ``wait()`` callback returns ``rc=-15``
    verification_loop.py::_on_repair_complete(returncode)
      -> the ONLY stop gate: ``verification_cancel.is_cancelled(plan_id)``
      -> begin_verification(round_n=4)
      -> start_verification_cycle -> _run_repair_execution_async
      -> a NEW executor subprocess

The gate was RIGHT — its own comment says "if the operator stopped the
plan while this repair was running, do NOT re-enter verification". It
never fired because **nothing ever set the flag**:
``POST /api/execution/{id}/stop`` never called
``verification_cancel.request_cancel``. Only
``POST /api/verification/{id}/stop`` did.

What is pinned here:

  1. **P1** — the execution stop requests the cooperative cancel.
  2. **P1 + the gate** — a repair executor killed by the stop
     (``rc=-15``) does NOT re-enter verification and does NOT spawn a
     new executor. This is the regression that produced the live
     timeline.
  3. **P2** — a start clears the flag again. Without this the stop
     would be a one-way door: every later start of the plan would be
     born cancelled and the verification chain would never run again.
  4. **P5** — a stop that cannot park the phase says so
     (``phase_transition_error`` in the body, ERROR in the log)
     instead of silently swallowing the refusal.

The tests drive the real HTTP endpoints — the flag has to be set by
the endpoint the operator actually calls, not by a helper the test
calls directly.
"""

from __future__ import annotations

import json
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi.testclient import TestClient

import plan_state
import server
import stop_state
import stop_supervisor
import verification_cancel
import verification_loop
from routes import execution as execution_routes
from shutdown_checkpoint import SHUTDOWN_STOP_REASON
from state_machine.db.connection import open as open_db
from state_machine.db.schema import migrate
from state_machine.repositories.execution_repository import ExecutionRepository
from state_machine.repositories.plan_task_repository import PlanTaskRepository
from state_machine.repositories.routing_repository import RoutingRepository

PLAN_ID = "20261023-stop-must-hold"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class FakeProc:
    """A live process handle — the route only ever asks it ``poll()``."""

    def __init__(self, pid: int = 4242) -> None:
        self.pid = pid
        self.alive = True
        self.returncode = None

    def poll(self) -> Optional[int]:
        return None if self.alive else (self.returncode or 0)

    def wait(self, timeout=None) -> int:
        # The start endpoint's watcher thread parks here; it must not
        # race the assertions of the test.
        threading.Event().wait(timeout=30)
        return 0


class FakeSpawnedProc:
    """The executor subprocess the chain spawns.

    ``wait()`` returns ``-15`` straight away: the executor was killed,
    which is exactly what the stop does to the repair executor. The
    watcher thread that waits on it therefore fires its callback
    immediately and finishes — no worker outlives the test.
    """

    def __init__(self) -> None:
        self.pid = 5150
        self.returncode = -15
        self._gate = threading.Event()
        self._gate.set()

    def poll(self) -> Optional[int]:
        return self.returncode

    def wait(self, timeout=None) -> int:
        self._gate.wait(timeout=1)
        return self.returncode

    def release(self) -> None:
        self._gate.set()

    def terminate(self) -> None:
        self._gate.set()


def _worker_threads() -> List[Any]:
    """The application worker threads that are alive right now."""
    return [
        t for t in threading.enumerate()
        if getattr(t, "_target", None) is server._run_in_plan_ctx
    ]


def _wait_for_new_workers_to_settle(
    before: set, timeout: float = 15.0
) -> None:
    """Wait until the workers this test started have finished.

    The repair dispatch runs its watcher on a background thread; that
    thread is the one that would call back into the chain. The test
    must not end while it is still running — a worker that outlives
    its test resolves its runtime paths against a LATER test.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        alive = [t for t in _worker_threads() if t.ident not in before]
        if not alive:
            return
        time.sleep(0.02)
    raise AssertionError(
        f"worker threads still alive after the test: {alive!r}"
    )


@pytest.fixture(autouse=True)
def _clean_cancel_flags():
    verification_cancel._reset_for_tests()
    yield
    verification_cancel._reset_for_tests()


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Per-test PLANS_DIR + state.db isolation."""
    plans_dir = tmp_path / "plans"
    plans_dir.mkdir()
    db_path = tmp_path / "state.db"
    conn = open_db(db_path)
    migrate(conn)
    conn.close()

    monkeypatch.setattr(server, "PLANS_DIR", plans_dir)
    monkeypatch.setattr(server, "_state_db_path", lambda *a, **k: db_path)
    # The quiet window the background layer waits for before it may
    # park the plan.  It is a deployment's to choose; the tests choose a
    # short one so they do not have to wait for it.
    monkeypatch.setenv("PDT_STOP_QUIET_SECONDS", "0.2")
    server._execution_state.clear()
    yield plans_dir, db_path
    server._execution_state.clear()
    stop_supervisor._reset_for_tests()
    stop_state._reset_for_tests()


@pytest.fixture
def client():
    return TestClient(server.app)


def _seed_plan(
    plans_dir: Path,
    db_path: Path,
    *,
    plan_id: str = PLAN_ID,
    phase: str = "executing",
):
    """A plan with a routing row, a phase and a running execution."""
    plan_dir = plans_dir / plan_id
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
            "plan_id": plan_id,
            "current_phase": phase,
            "completed_phases": ["execution"],
            "review_rounds": {"prd": 0, "arch": 0, "test": 0},
            "flags": {"arch_enabled": False, "test_enabled": False},
        }),
        encoding="utf-8",
    )

    conn = open_db(db_path)
    try:
        migrate(conn)
        RoutingRepository(conn).insert(plan_id, phase)
    finally:
        conn.close()

    return plan_dir, project_dir


def _mark_running(plan_id: str, project_dir: Path) -> None:
    """Put the plan into the state the stop endpoint sees as in-flight."""
    server._execution_state[plan_id] = {
        "status": "running",
        "logs": deque(maxlen=100),
        "project_dir": str(project_dir),
        "process": FakeProc(),
        "started_at": "2026-10-23T04:20:00",
        "ended_at": None,
        "pid": 4242,
        "stop_reason": None,
    }


def _read_phase(db_path: Path, plan_id: str = PLAN_ID) -> str:
    """The routing row's phase — the phase's one source of truth."""
    conn = open_db(db_path)
    try:
        row = RoutingRepository(conn).current(plan_id)
    finally:
        conn.close()
    return (row or {}).get("current_phase")


def _read_version(db_path: Path, plan_id: str = PLAN_ID) -> int:
    """The routing row's version — the state a refusal was made against."""
    conn = open_db(db_path)
    try:
        row = RoutingRepository(conn).current(plan_id)
    finally:
        conn.close()
    return int((row or {}).get("version") or 0)


def _wait_for_phase(
    db_path: Path, phase: str, *, plan_id: str = PLAN_ID, timeout: float = 30.0,
) -> bool:
    """Wait for the plan's phase to reach ``phase``; True when it did.

    The stop is a process (2026-11-20): the request parks the plan at
    the plan-level stopping phase and answers, and the background layer
    lands the terminal phase once the plan has really fallen silent.
    So the terminal phase is *waited for*, not read straight after the
    answer.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _read_phase(db_path, plan_id) == phase:
            return True
        time.sleep(0.05)
    return _read_phase(db_path, plan_id) == phase


@pytest.fixture
def spawn_recorder(monkeypatch):
    """Record every executor spawn; never spawn a real one.

    ``server._spawn_executor_subprocess`` IS
    ``routes/execution.py::_spawn_executor_subprocess`` — the single
    place an executor subprocess comes into existence.
    """
    calls: List[Dict[str, Any]] = []

    def _spawn(**kwargs):
        calls.append(kwargs)
        return (
            FakeSpawnedProc(),
            Path(str(kwargs.get("log_path") or "/dev/null")),
        )

    monkeypatch.setattr(server, "_spawn_executor_subprocess", _spawn)
    return calls


@pytest.fixture
def begin_verification_recorder(monkeypatch):
    """Record every ``PlanState.begin_verification`` call.

    The spy is attached to the class the PRODUCTION code runs on —
    ``server.PlanState`` — and not to ``plan_state.PlanState``.  The
    two name the same object until something re-imports ``plan_state``:
    a module reload rebinds ``plan_state.PlanState`` to a NEW class
    while every consumer (and ``server``) keeps the original one, and a
    spy attached to the new class then records NOTHING while the
    production call happens.  That is a false negative: the assertion
    reads "the chain never re-entered verification" when it did.
    """
    calls: List[Optional[int]] = []
    original = server.PlanState.begin_verification

    def _spy(self, round_n=None):
        calls.append(round_n)
        return original(self, round_n=round_n)

    monkeypatch.setattr(server.PlanState, "begin_verification", _spy)
    return calls


@pytest.fixture
def orchestrator_recorder(monkeypatch):
    """Record every verification round the chain starts.

    The chain builds a fresh ``VerificationOrchestrator`` for each
    re-entered round; that construction IS the "a new verification
    round started" event, and it is what leads to a new executor.

    The FIRST round answers "still failing" — the verdict that makes
    the chain dispatch the NEXT repair executor. Later rounds answer
    "passed", so a chain that really does re-enter terminates instead
    of looping for ever.
    """
    built: List[Any] = []

    class _FakeOrchestrator:
        def __init__(self, *args, **kwargs):
            built.append(args)
            self.round_number = None

        def start_verification_cycle(self, **kwargs):
            self.round_number = kwargs.get("round_number")
            return {"verification_results": []}

        def check_cycle_conditions(self, report, **kwargs):
            if not built[:-1]:
                # "still failing" — the branch that dispatches the
                # NEXT repair executor. This is the chain the stop
                # has to cut.
                return {
                    "status": "failed",
                    "repair_tasks": [
                        {"id": "repair-r4-01", "title": "fix it"},
                    ],
                }
            return {"status": "passed", "repair_tasks": []}

    monkeypatch.setattr(server, "VerificationOrchestrator", _FakeOrchestrator)
    monkeypatch.setattr(server, "create_coding_tool", lambda *a, **k: None)
    return built


def _drive_repair_callback(
    plan_id: str, project_dir: Path, returncode: int
) -> None:
    """Feed ``returncode`` into the REAL post-repair callback.

    ``_make_repair_on_complete`` is the factory that builds the
    ``on_complete`` callback the repair dispatcher hands to the
    executor watcher thread — the very callback that fires with
    ``rc=-15`` when the stop kills the repair executor.
    """
    callback = verification_loop._make_repair_on_complete(
        plan_id, project_dir, tool=None,
    )
    callback(returncode)


# ---------------------------------------------------------------------------
# P1 — the execution stop requests the cooperative cancel
# ---------------------------------------------------------------------------


def test_execution_stop_requests_the_verification_cancel(env, client, monkeypatch):
    """P1: ``POST /api/execution/{id}/stop`` flips the cancel flag.

    This is the missing half of a contract that was already half
    written: the gate in ``_on_repair_complete`` asks
    ``verification_cancel.is_cancelled(plan_id)``, and only the
    *verification* stop ever set it. The execution stop killed the
    process and left the flag alone, so the gate could never fire for
    an execution stop.
    """
    plans_dir, db_path = env
    plan_dir, project_dir = _seed_plan(plans_dir, db_path)
    _mark_running(PLAN_ID, project_dir)
    monkeypatch.setattr(server, "_kill_process_tree", lambda *a, **k: True)

    resp = client.post(f"/api/execution/{PLAN_ID}/stop")

    assert resp.status_code == 200, resp.text
    assert verification_cancel.is_cancelled(PLAN_ID) is True, (
        "the execution stop must request the cooperative cancel — the "
        "verification chain's only stop gate reads this flag, and "
        "nothing else sets it for an execution stop"
    )


def test_the_flag_is_set_before_the_executor_is_killed(env, client, monkeypatch):
    """The flag has to be in place BEFORE the kill.

    The kill is what makes the executor's ``wait()`` callback fire
    with ``rc=-15``. If the flag were set after the kill, the
    callback could win the race and re-enter verification before the
    flag exists.

    (2026-11-20: the kill moved to the background layer — the request
    closes the gate and answers in milliseconds.  The kill is therefore
    *waited for*; what is pinned is unchanged: the flag is already in
    place when the kill happens.)
    """
    plans_dir, db_path = env
    plan_dir, project_dir = _seed_plan(plans_dir, db_path)
    _mark_running(PLAN_ID, project_dir)

    seen_at_kill: List[bool] = []

    def _kill(proc, grace_seconds=None):
        seen_at_kill.append(verification_cancel.is_cancelled(PLAN_ID))
        proc.alive = False
        return True

    monkeypatch.setattr(server, "_kill_process_tree", _kill)

    resp = client.post(f"/api/execution/{PLAN_ID}/stop")

    assert resp.status_code == 200, resp.text

    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline and not seen_at_kill:
        time.sleep(0.02)

    assert seen_at_kill == [True], (
        "the cancel flag must be set before the executor is killed; "
        f"at kill time it was {seen_at_kill!r}"
    )


# ---------------------------------------------------------------------------
# P1 + the gate — the regression that produced the live timeline
# ---------------------------------------------------------------------------


def test_killed_repair_executor_does_not_re_enter_verification(
    env,
    client,
    monkeypatch,
    spawn_recorder,
    begin_verification_recorder,
    orchestrator_recorder,
):
    """The live timeline, reproduced and pinned.

    Stop -> the repair executor is killed -> its ``wait()`` callback
    fires with ``rc=-15`` -> the chain must NOT re-enter verification
    and must NOT spawn a new executor.

    Without P1 the flag is never set, the gate never fires, and the
    callback walks straight into ``begin_verification`` -> a new
    verification round -> a new repair executor. That is exactly what
    the live plan did (round 4 started 0.9s after the stop).
    """
    plans_dir, db_path = env
    plan_dir, project_dir = _seed_plan(plans_dir, db_path)
    _mark_running(PLAN_ID, project_dir)
    monkeypatch.setattr(server, "_kill_process_tree", lambda *a, **k: True)

    resp = client.post(f"/api/execution/{PLAN_ID}/stop")
    assert resp.status_code == 200, resp.text

    before = {t.ident for t in _worker_threads()}
    # The repair executor's watcher thread fires with rc=-15.
    _drive_repair_callback(PLAN_ID, project_dir, -15)
    _wait_for_new_workers_to_settle(before)

    assert begin_verification_recorder == [], (
        "the killed repair executor's callback re-entered verification — "
        "begin_verification was called; the stop did not hold"
    )
    assert orchestrator_recorder == [], (
        "a new verification round was started after the stop"
    )
    assert spawn_recorder == [], (
        "a new executor was spawned after the stop — the chain the "
        "operator asked to stop kept running"
    )


def test_the_stop_gate_is_not_vacuous(
    env,
    client,
    monkeypatch,
    spawn_recorder,
    begin_verification_recorder,
    orchestrator_recorder,
):
    """The control: WITHOUT the stop, the same callback DOES re-enter.

    This is what makes the assertions of the test above meaningful.
    If the chain never re-entered anyway, "the stop did not hold"
    would be indistinguishable from "the chain was dead to begin
    with".
    """
    plans_dir, db_path = env
    plan_dir, project_dir = _seed_plan(plans_dir, db_path)
    _mark_running(PLAN_ID, project_dir)
    monkeypatch.setattr(server, "_kill_process_tree", lambda *a, **k: True)

    # No stop: no cancel flag, so the gate lets the callback through.
    before = {t.ident for t in _worker_threads()}
    _drive_repair_callback(PLAN_ID, project_dir, 0)
    _wait_for_new_workers_to_settle(before)

    assert begin_verification_recorder, (
        "without a stop the post-repair callback MUST re-enter "
        "verification — otherwise the stop test above proves nothing"
    )
    assert orchestrator_recorder, (
        "without a stop a new verification round MUST start"
    )
    assert spawn_recorder, (
        "without a stop the chain MUST dispatch the next repair "
        "executor — the stop test above would otherwise be vacuous"
    )


# ---------------------------------------------------------------------------
# P2 — a start clears the flag again
# ---------------------------------------------------------------------------


def test_start_clears_the_verification_cancel_flag(
    env, client, monkeypatch, spawn_recorder
):
    """P2: the stop's flag must not outlive the stop.

    The flag is what P1 sets. Without clearing it on the next start,
    the flag would be permanent: every later start of this plan would
    be born cancelled and the verification chain would exit at its
    first check. P1 and P2 are two halves of one contract.

    (2026-11-20: the stop is asynchronous — the plan sits at the
    plan-level stopping phase until the background layer has seen it
    fall silent, and a start is refused while the stop is still in
    progress.  So the resume waits for the stop to land first.)
    """
    plans_dir, db_path = env
    plan_dir, project_dir = _seed_plan(plans_dir, db_path)
    _mark_running(PLAN_ID, project_dir)
    monkeypatch.setattr(server, "_kill_process_tree", lambda *a, **k: True)

    resp = client.post(f"/api/execution/{PLAN_ID}/stop")
    assert resp.status_code == 200, resp.text
    assert verification_cancel.is_cancelled(PLAN_ID) is True

    assert _wait_for_phase(db_path, "stopped"), (
        "the stop never landed — the plan is still "
        f"{_read_phase(db_path)!r}, so the resume below would be refused"
    )

    resp = client.post(
        f"/api/execution/{PLAN_ID}/start",
        json={"project_dir": str(project_dir)},
    )
    assert resp.status_code == 200, resp.text

    assert verification_cancel.is_cancelled(PLAN_ID) is False, (
        "the start must clear the cancel flag — otherwise every later "
        "start of this plan is born cancelled and the verification "
        "chain can never run again"
    )
    assert len(spawn_recorder) == 1, spawn_recorder


def test_stop_then_start_lets_the_verification_chain_run_again(
    env,
    client,
    monkeypatch,
    spawn_recorder,
    begin_verification_recorder,
    orchestrator_recorder,
):
    """The whole contract, end to end: stop holds, resume works.

    1. stop -> the flag is set, the killed repair executor's callback
       does NOT re-enter verification;
    2. start -> the flag is cleared and the chain is live again, so a
       later callback DOES re-enter verification.

    Without step 2 the plan would be permanently wedged: the operator
    could not resume at all. Without step 1 the operator could not
    stop at all.

    (2026-11-20: the resume waits for the stop to land — while the plan
    is parked at the plan-level stopping phase, a start is refused.)
    """
    plans_dir, db_path = env
    plan_dir, project_dir = _seed_plan(plans_dir, db_path)
    _mark_running(PLAN_ID, project_dir)
    monkeypatch.setattr(server, "_kill_process_tree", lambda *a, **k: True)

    # --- 1. the stop holds -------------------------------------------
    resp = client.post(f"/api/execution/{PLAN_ID}/stop")
    assert resp.status_code == 200, resp.text
    before = {t.ident for t in _worker_threads()}
    _drive_repair_callback(PLAN_ID, project_dir, -15)
    _wait_for_new_workers_to_settle(before)
    assert begin_verification_recorder == [], begin_verification_recorder
    assert orchestrator_recorder == [], orchestrator_recorder
    assert spawn_recorder == [], spawn_recorder

    assert _wait_for_phase(db_path, "stopped"), (
        "the stop never landed — the plan is still "
        f"{_read_phase(db_path)!r}, so the resume below would be refused"
    )

    # --- 2. the resume works -----------------------------------------
    resp = client.post(
        f"/api/execution/{PLAN_ID}/start",
        json={"project_dir": str(project_dir)},
    )
    assert resp.status_code == 200, resp.text
    assert verification_cancel.is_cancelled(PLAN_ID) is False

    before = {t.ident for t in _worker_threads()}
    _drive_repair_callback(PLAN_ID, project_dir, 0)
    _wait_for_new_workers_to_settle(before)

    assert begin_verification_recorder, (
        "after the resume the chain must be able to re-enter "
        "verification again — the stop's cancel flag was not cleared"
    )
    assert orchestrator_recorder, (
        "after the resume a new verification round must be possible"
    )


# ---------------------------------------------------------------------------
# P5 — the stop reports a phase it could not park
# ---------------------------------------------------------------------------


def test_stop_reports_a_refused_phase_transition(
    env, client, monkeypatch, caplog
):
    """P5: a stop that cannot park the phase must say so.

    ``transition_to("stopped")`` raises ``ValueError`` from a phase
    that has no edge to ``stopped`` (``completed`` is one). The old
    code swallowed it, so the endpoint answered a clean 200 for a
    stop that did not hold: the work was killed, but the plan still
    sat in the phase it had before.
    """
    plans_dir, db_path = env
    # ``completed`` has no edge to ``stopped`` — by design.
    plan_dir, project_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _mark_running(PLAN_ID, project_dir)
    monkeypatch.setattr(server, "_kill_process_tree", lambda *a, **k: True)

    with caplog.at_level("ERROR"):
        resp = client.post(f"/api/execution/{PLAN_ID}/stop")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "phase_transition_error" in body, (
        f"the stop could not park the plan in 'stopped' and said "
        f"nothing about it; body={body!r}"
    )
    assert "completed" in body["phase_transition_error"], body
    errors = [
        r for r in caplog.records
        if r.levelname == "ERROR" and PLAN_ID in r.getMessage()
    ]
    assert errors, (
        "the refusal must be logged at ERROR level with the plan id; "
        f"records={[r.getMessage() for r in caplog.records]!r}"
    )


def test_a_clean_stop_does_not_report_a_phase_transition_error(
    env, client, monkeypatch
):
    """The key is only there when the stop did not hold.

    (2026-11-20: the answer is the *stopping* answer — the request
    parks the plan at the plan-level stopping phase and the background
    layer lands the terminal phase once the plan has fallen silent.
    The guarantee is unchanged: a stop that held says nothing about a
    phase it could not park, and the phase it parks is the stopped
    one.)
    """
    plans_dir, db_path = env
    plan_dir, project_dir = _seed_plan(plans_dir, db_path)
    _mark_running(PLAN_ID, project_dir)
    monkeypatch.setattr(server, "_kill_process_tree", lambda *a, **k: True)

    resp = client.post(f"/api/execution/{PLAN_ID}/stop")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "phase_transition_error" not in body, body
    assert body["status"] == "stopping", body
    assert set(body) == {
        "status", "plan_id", "stop_scope", "previous_phase", "survivors",
        "stopped_at", "reason", "paused", "still_running",
    }, body

    # The plan is parked at the stopping phase while the stop is in
    # progress: "stopping" and "stopped" are two different moments.
    assert _read_phase(db_path) == "user_stopping", (
        f"the phase is {_read_phase(db_path)!r} — the stop did not park "
        "the plan at the plan-level stopping phase"
    )
    assert _wait_for_phase(db_path, "stopped"), (
        f"the plan never reached the stopped phase — it is "
        f"{_read_phase(db_path)!r}"
    )


# ---------------------------------------------------------------------------
# The idle path — a stop of a plan that is not running parks the phase too
# ---------------------------------------------------------------------------


def test_idle_stop_parks_a_non_terminal_phase(env, client):
    """A plan that is not running is still parked in ``stopped``.

    The idle path used to leave the phase completely alone, so a plan
    sitting in ``verification_repairing`` kept a phase that says
    "live" after the operator stopped it.
    """
    plans_dir, db_path = env
    plan_dir, _project_dir = _seed_plan(
        plans_dir, db_path, phase="verification_repairing",
    )

    resp = client.post(f"/api/execution/{PLAN_ID}/stop")

    assert resp.status_code == 200, resp.text
    assert "phase_transition_error" not in resp.json(), resp.json()
    ps = plan_state.PlanState(plan_dir)
    ps.reload()
    assert ps.get_current_phase() == "stopped", (
        f"the idle stop must park the plan; phase is "
        f"{ps.get_current_phase()!r}"
    )


def test_idle_stop_reports_a_phase_it_cannot_park(env, client, caplog):
    """A phase with no edge to ``stopped`` is REFUSED, not swallowed.

    The idle path touches the phase, so a plan parked in a phase the
    table does not connect to ``stopped`` (the early workflow phases)
    cannot be parked.

    2026-11-28 (VP-015): nothing was stopped — the idle path kills
    no work — so the answer is a REFUSAL, and it speaks the one
    envelope every refusal travels in: ``{"error": {"code",
    "current_phase", "version"}}`` with the code ``STATE_NOT_ALLOWED``.
    The running path keeps its own shape (200 + a prose
    ``phase_transition_error``), because there the work WAS killed and
    only the parking failed: that is a partial result, not a refusal.
    """
    plans_dir, db_path = env
    plan_dir, _project_dir = _seed_plan(
        plans_dir, db_path, phase="interview",
    )

    with caplog.at_level("ERROR"):
        resp = client.post(f"/api/execution/{PLAN_ID}/stop")

    assert resp.status_code == 409, resp.text
    body = resp.json()
    assert set(body) == {"error"}, body
    assert set(body["error"]) == {"code", "current_phase", "version"}, body
    assert body["error"]["code"] == "STATE_NOT_ALLOWED", body
    assert body["error"]["current_phase"] == "interview", body
    assert body["error"]["version"] == _read_version(db_path), body
    assert any(
        r.levelname == "ERROR" and PLAN_ID in r.getMessage()
        for r in caplog.records
    ), [r.getMessage() for r in caplog.records]


def test_idle_stop_with_a_checkpoint_parks_the_phase_too(env, client):
    """The checkpoint branch parks the phase as well.

    The checkpoint branch is the one a repeated stop takes; it must
    not be the branch where the phase is left alone.
    """
    import pause_state

    plans_dir, db_path = env
    plan_dir, project_dir = _seed_plan(
        plans_dir, db_path, phase="verification_repairing",
    )
    pause_state.write_pause_checkpoint(
        plan_dir,
        kind="execution",
        project_dir=str(project_dir),
        reason="user_requested",
        interrupted_tasks=[],
        unfinished_tasks=[],
    )

    resp = client.post(f"/api/execution/{PLAN_ID}/stop")

    assert resp.status_code == 200, resp.text
    assert resp.json()["paused"] is True, resp.json()
    ps = plan_state.PlanState(plan_dir)
    ps.reload()
    assert ps.get_current_phase() == "stopped", (
        f"the idle stop must park the plan even with a checkpoint; "
        f"phase is {ps.get_current_phase()!r}"
    )


# ---------------------------------------------------------------------------
# 2026-11-21 — one stop is one cancel, and the stop's own ledger
#
# The stop became a *process* on 2026-11-21: the request closes the
# gate and answers, and a background worker does the killing.  Two
# things came with that and both of them are pinned here.
#
# 1. **One stop, one cancel.**  The request thread asks for the
#    cooperative cancel before it hands the shutdown over.  The
#    background half used to ask for it AGAIN, on its own thread, and
#    nothing ordered that against the resume's ``clear()``: a
#    background half that arrived late re-raised the flag on a plan
#    that had already been resumed, and the resumed plan was born
#    cancelled — the verification chain could never run again.
#
# 2. **The plan is quiet when the LAST stop is done.**  The ledger
#    that says "this plan's stop is still running" kept ONE entry per
#    plan.  Two overlapping stops overwrote each other's entry and the
#    first one to finish popped the second one's, so the quiet
#    judgement believed the plan had fallen silent while a stop was
#    still running: the plan was parked in the ``stopped`` phase and a
#    resume was let through, while the stop that was still running
#    could go on to change the plan's state.
# ---------------------------------------------------------------------------


def _wait_for_stop_worker_to_finish(
    plan_id: str, timeout: float = 30.0,
) -> None:
    """Wait until the stop's background worker is done.

    The worker is registered before the stop answers, so "not running"
    once the answer is in means the background half has finished —
    which is what makes the cancel count readable: the half that used
    to ask for a second cancel had to have run by then.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not execution_routes._stop_worker_running(plan_id):
            return
        time.sleep(0.02)
    raise AssertionError(
        f"the stop's background worker for {plan_id} did not finish"
    )


def test_one_stop_asks_for_one_cancel_on_the_request_thread(
    env, client, monkeypatch
):
    """A stop is ONE request for ONE cancel, asked on the request thread.

    The asynchronous stop asked for the cooperative cancel twice — once
    on the request thread (before the hand-off) and once on the
    background stop worker (from inside the shutdown half).  The second
    request had no ordering guarantee against the resume's ``clear()``.
    """
    plans_dir, db_path = env
    plan_dir, project_dir = _seed_plan(plans_dir, db_path)
    _mark_running(PLAN_ID, project_dir)
    monkeypatch.setattr(server, "_kill_process_tree", lambda *a, **k: True)

    asked_on: List[str] = []
    monkeypatch.setattr(
        verification_cancel,
        "request_cancel",
        lambda plan_id: asked_on.append(threading.current_thread().name),
    )

    resp = client.post(f"/api/execution/{PLAN_ID}/stop")
    assert resp.status_code == 200, resp.text

    # The background half has to be done before the count is read: it
    # is the half that used to ask for a second cancel.
    _wait_for_stop_worker_to_finish(PLAN_ID)

    assert len(asked_on) == 1, (
        f"one stop must ask for one cancel; it asked {len(asked_on)} "
        f"times, on threads {asked_on!r}"
    )
    assert asked_on[0] != f"execution-stop:{PLAN_ID}", (
        "the cancel must be asked for on the request thread, not on the "
        f"background stop worker; it was asked for on {asked_on[0]!r}"
    )


def test_the_stop_background_half_cannot_re_raise_the_flag_after_a_resume(
    env, client, monkeypatch,
    begin_verification_recorder, orchestrator_recorder,
):
    """The resume's clear is the last word on the cancel flag.

    The stop's background half used to ask for the cooperative cancel
    itself, on its own thread.  The resume clears the flag on the
    request thread and nothing ordered the two, so a background half
    that arrived after the clear re-raised the flag: the resumed plan
    was born cancelled and the verification chain could never run
    again.

    The background half is run here directly — it is the very function
    the stop hands over to its own thread (``_stop_execution_worker``)
    — and running it after the resume is what "the half arrived late"
    means.
    """
    plans_dir, db_path = env
    plan_dir, project_dir = _seed_plan(plans_dir, db_path)
    _mark_running(PLAN_ID, project_dir)
    monkeypatch.setattr(server, "_kill_process_tree", lambda *a, **k: True)

    resp = client.post(f"/api/execution/{PLAN_ID}/stop")
    assert resp.status_code == 200, resp.text
    assert verification_cancel.is_cancelled(PLAN_ID) is True

    assert _wait_for_phase(db_path, "stopped"), (
        "the stop never landed — the plan is still "
        f"{_read_phase(db_path)!r}, so the resume below would be refused"
    )

    # --- the resume ----------------------------------------------------
    resp = client.post(
        f"/api/execution/{PLAN_ID}/start",
        json={"project_dir": str(project_dir)},
    )
    assert resp.status_code == 200, resp.text
    assert verification_cancel.is_cancelled(PLAN_ID) is False, (
        "the resume must clear the cancel flag"
    )

    # --- the stop's background half, arriving late ---------------------
    execution_routes._stop_execution_worker(
        PLAN_ID, plan_dir,
        {"status": "running", "project_dir": str(project_dir)},
        FakeProc(),
        discard=False,
    )

    assert verification_cancel.is_cancelled(PLAN_ID) is False, (
        "the stop's background half re-raised the cancel flag after the "
        "resume cleared it — the resumed plan is born cancelled and the "
        "verification chain can never run again"
    )

    # --- and the chain is still live -----------------------------------
    before = {t.ident for t in _worker_threads()}
    _drive_repair_callback(PLAN_ID, project_dir, 0)
    _wait_for_new_workers_to_settle(before)

    assert begin_verification_recorder, (
        "after the resume the chain must be able to re-enter "
        "verification again — the stop's cancel flag was not cleared"
    )
    assert orchestrator_recorder, (
        "after the resume a new verification round must be possible"
    )


def test_two_overlapping_stops_keep_the_stop_worker_in_the_survivors(env):
    """Two stops of the same plan: the plan is quiet only when the LAST
    of them is done.

    The ledger kept ONE entry per plan, so the second stop overwrote
    the first one's entry and the first stop to finish popped the
    SECOND's entry.  The quiet judgement then believed the plan had
    fallen silent while a stop was still running — and parked it in the
    ``stopped`` phase, which is what let a resume through.
    """
    plans_dir, db_path = env
    plan_dir, _project_dir = _seed_plan(plans_dir, db_path)

    execution_routes._stop_worker_started(PLAN_ID)   # the first stop
    execution_routes._stop_worker_started(PLAN_ID)   # the second stop
    try:
        execution_routes._stop_worker_finished(PLAN_ID)  # the first is done

        assert execution_routes._stop_worker_running(PLAN_ID) is True, (
            "one of the plan's stops is still running — the plan is not "
            "quiet yet and must not be parked in the 'stopped' phase"
        )
        survivors = execution_routes._execution_stop_survivors(PLAN_ID)
        assert any(
            getattr(s, "kind", "") == execution_routes._KIND_STOP_WORKER
            for s in survivors
        ), (
            "the stop that is still running must be reported as a "
            f"survivor; the survivors were {survivors!r}"
        )
    finally:
        execution_routes._stop_worker_finished(PLAN_ID)


# ---------------------------------------------------------------------------
# The stop-reason lifecycle of a repair round (2026-12-20, arch decision 2)
# ---------------------------------------------------------------------------


class _RepairProc:
    """A repair executor whose end the test controls.

    ``wait()`` parks on :meth:`release`, so the round can be observed
    while it is still running: the startup write and the exit write are
    two different moments, and only a round that is still running shows
    the first one.
    """

    def __init__(self, returncode: int) -> None:
        self.pid = 5151
        self.returncode = returncode
        self._gate = threading.Event()

    def poll(self) -> Optional[int]:
        return None

    def wait(self, timeout=None) -> int:
        self._gate.wait(timeout=30)
        return self.returncode

    def release(self) -> None:
        self._gate.set()


def _seed_execution_row(
    db_path: Path,
    plan_id: str = PLAN_ID,
    **fields: Any,
) -> None:
    """The ``plan_execution`` row a previous run left behind."""
    conn = open_db(db_path)
    try:
        migrate(conn)
        ExecutionRepository(conn).insert(plan_id, **fields)
    finally:
        conn.close()


def _read_execution_row(
    db_path: Path, plan_id: str = PLAN_ID,
) -> Dict[str, Any]:
    """The ``plan_execution`` row, as the readers see it."""
    conn = open_db(db_path)
    try:
        row = ExecutionRepository(conn).summary(plan_id)
    finally:
        conn.close()
    return dict(row or {})


def _wait_for_execution_row(
    db_path: Path,
    predicate: Any,
    *,
    plan_id: str = PLAN_ID,
    timeout: float = 15.0,
) -> Dict[str, Any]:
    """Wait for the row to satisfy ``predicate``; return what it says."""
    deadline = time.monotonic() + timeout
    row: Dict[str, Any] = {}
    while time.monotonic() < deadline:
        row = _read_execution_row(db_path, plan_id)
        if predicate(row):
            return row
        time.sleep(0.02)
    raise AssertionError(
        f"the plan_execution row never reached the expected shape; "
        f"the last row was {row!r}"
    )


def _spawn_repair_proc(monkeypatch, proc: _RepairProc) -> None:
    """Make the repair dispatch spawn ``proc`` instead of an executor."""
    monkeypatch.setattr(
        server,
        "_spawn_executor_subprocess",
        lambda **kw: (
            proc,
            Path(str(kw.get("log_path") or "/dev/null")),
        ),
    )


def test_repair_start_clears_stale_shutdown_stop_reason(env, monkeypatch):
    """A run that starts says nothing about why the PREVIOUS run ended.

    The row carries ``stop_reason='server_shutdown'`` — the reason the
    server wrote when it took the last run down.  The new run clears it
    in the same write that stamps ``running``: a reason belongs to the
    run that wrote it, and a row that still carries it while the new run
    is alive answers "why did this run stop?" with the previous run's
    answer.
    """
    plans_dir, db_path = env
    _plan_dir, project_dir = _seed_plan(plans_dir, db_path)
    _seed_execution_row(
        db_path,
        exec_status="stopped",
        exec_pid=None,
        stop_reason=SHUTDOWN_STOP_REASON,
        project_dir=str(project_dir),
    )

    proc = _RepairProc(returncode=0)
    _spawn_repair_proc(monkeypatch, proc)

    before = {t.ident for t in _worker_threads()}
    server._run_repair_execution_async(
        PLAN_ID, project_dir, on_complete=lambda rc: None,
    )

    # The round is still running: its exit has not been written yet.
    row = _wait_for_execution_row(
        db_path, lambda r: r.get("exec_status") == "running",
    )
    assert row.get("exec_status") == "running", (
        f"the repair never reached the running state; the row is {row!r}"
    )
    assert row.get("stop_reason") is None, (
        "the stale 'server_shutdown' survived into the new run — the row "
        "still answers 'why did this run stop?' with the previous run's "
        f"answer: {row!r}"
    )

    proc.release()
    _wait_for_new_workers_to_settle(before)


def test_repair_shutdown_exit_writes_stopped_and_server_shutdown(
    env, monkeypatch,
):
    """A round the server took down is PARKED, and the row says so.

    The row that names a shutdown-parked run has ONE shape:
    ``exec_status='stopped'`` TOGETHER WITH
    ``stop_reason='server_shutdown'``.  The repair exit wrote neither:
    the round's status stayed ``running`` and no reason was written at
    all, so the row could not be recognised as a shutdown park and the
    plan was stranded in a phase nobody owns.
    """
    plans_dir, db_path = env
    _plan_dir, project_dir = _seed_plan(plans_dir, db_path)
    _seed_execution_row(
        db_path,
        exec_status="running",
        exec_pid=None,
        stop_reason=None,
        project_dir=str(project_dir),
    )

    proc = _RepairProc(returncode=-15)
    _spawn_repair_proc(monkeypatch, proc)
    # The server is on its way out…
    monkeypatch.setattr(server, "_shutdown_in_progress", True)

    before = {t.ident for t in _worker_threads()}
    server._run_repair_execution_async(
        PLAN_ID, project_dir, on_complete=lambda rc: None,
    )
    # …and it is what killed THIS plan's work.
    server._mark_shutdown_interrupted(PLAN_ID)
    proc.release()

    row = _wait_for_execution_row(
        db_path,
        lambda r: (
            r.get("exec_status") == "stopped"
            and r.get("stop_reason") == SHUTDOWN_STOP_REASON
        ),
    )
    assert row.get("exec_status") == "stopped", (
        "a round the server took down must be parked, not left running: "
        f"the row is {row!r}"
    )
    assert row.get("stop_reason") == SHUTDOWN_STOP_REASON, (
        "the parked row must name the server as the reason — the shape "
        "the shutdown predicate recognises is the PAIR "
        f"(stopped, {SHUTDOWN_STOP_REASON}): the row is {row!r}"
    )

    with server._execution_state_lock:
        state = dict(server._execution_state[PLAN_ID])
    assert state["status"] == "stopped", (
        f"the in-memory state must agree with the row; it says {state!r}"
    )
    assert state["stop_reason"] == SHUTDOWN_STOP_REASON, (
        f"the in-memory state must agree with the row; it says {state!r}"
    )

    _wait_for_new_workers_to_settle(before)


def test_repair_non_shutdown_exit_keeps_existing_semantics(env, monkeypatch):
    """A crash that is not the server's doing keeps its own verdict.

    The shutdown park is a verdict about the SERVER, and it belongs to
    the round the server ended.  A round that ended on its own — the
    executor crashed and nothing else — is judged by the batch
    classifier as it always was, and the row never carries the
    shutdown's word.
    """
    plans_dir, db_path = env
    _plan_dir, project_dir = _seed_plan(plans_dir, db_path)
    _seed_execution_row(
        db_path,
        exec_status="running",
        exec_pid=None,
        stop_reason=None,
        project_dir=str(project_dir),
    )

    proc = _RepairProc(returncode=1)
    _spawn_repair_proc(monkeypatch, proc)

    before = {t.ident for t in _worker_threads()}
    server._run_repair_execution_async(
        PLAN_ID, project_dir, on_complete=lambda rc: None,
    )
    proc.release()

    row = _wait_for_execution_row(
        db_path, lambda r: r.get("exec_status") == "failed",
    )
    assert row.get("exec_status") == "failed", (
        "a crash that is not the server's doing must keep the failure "
        f"verdict it always had; the row is {row!r}"
    )
    assert row.get("stop_reason") != SHUTDOWN_STOP_REASON, (
        "a round the server did not take down must never be parked as a "
        f"shutdown park; the row is {row!r}"
    )

    with server._execution_state_lock:
        state = dict(server._execution_state[PLAN_ID])
    assert state["status"] == "failed", (
        f"the in-memory state must agree with the row; it says {state!r}"
    )
    assert state["stop_reason"] != SHUTDOWN_STOP_REASON, (
        f"the in-memory state must agree with the row; it says {state!r}"
    )
    assert state.get("stop_reason"), (
        "a round that ended on its own still has a reason — the batch "
        f"classifier's verdict; the state says {state!r}"
    )
    assert row.get("stop_reason") == state.get("stop_reason"), (
        "the row must carry THIS run's reason and not a stale or empty "
        "answer: the exit persists the round's own verdict, so the column "
        "is cleared when the round starts and rewritten when it ends; "
        f"the row is {row!r} and the state says {state!r}"
    )

    _wait_for_new_workers_to_settle(before)


# ---------------------------------------------------------------------------
# The NORMAL execution path
# ---------------------------------------------------------------------------
#
# The repair path (``_run_repair_execution_async``) already learned to
# clear the column when it starts a round: a reason belongs to the run
# that wrote it.  The NORMAL path — ``POST /api/execution/{id}/start``
# and the watcher that ends the run — never did, so a row that carried
# the shutdown's reason (``server_shutdown``, written when the server
# took the previous run down) kept it through the next run: the start
# did not clear it, the normal ending did not clear it, and the row
# answered "why did this run stop?" with the PREVIOUS run's answer.
#
# What is pinned here:
#
#   1. A normal START clears the column in the same write that stamps
#      ``running``.
#   2. A normal COMPLETION clears it too — the run has no reason of its
#      own, and the column must not keep the last writer's.
#   3. A normal FAILURE with no reason of its own clears it as well:
#      "the caller has no reason" means "clear the column", not "keep
#      whatever was there".
#   4. A normal failure that DOES have a reason of its own still writes
#      it — the fix must not turn every failure into a reason-less one.
#   5. The shutdown PARK still carries its reason — the negative
#      control: the fix must not clear the one verdict that names the
#      server.
#   6. The read surface (``GET /api/execution/{id}/status``) shows no
#      stale shutdown reason.

NORMAL_PLAN_ID = "20261221-normal-stop-reason"


class _NormalProc:
    """The executor subprocess of a NORMAL run.

    ``wait()`` parks on :meth:`release`, so the round can be observed
    while it is still running: the start write and the ending write are
    two different moments, and only a round that is still running shows
    the first one.
    """

    def __init__(self, returncode: int = 0) -> None:
        self.pid = 6161
        self.returncode = returncode
        self._gate = threading.Event()

    def poll(self) -> Optional[int]:
        return None if not self._gate.is_set() else self.returncode

    def wait(self, timeout=None) -> int:
        self._gate.wait(timeout=30)
        return self.returncode

    def release(self) -> None:
        self._gate.set()

    def terminate(self) -> None:
        self._gate.set()


def _seed_normal_plan(
    plans_dir: Path,
    db_path: Path,
    plan_id: str,
    *,
    tasks: Optional[List[Dict[str, Any]]] = None,
    phase: str = "stopped",
):
    """A plan a NORMAL execution may start from.

    The phase is ``stopped`` — the phase a plan the server took down is
    parked at, and one of the phases a start may begin from.
    """
    plan_dir = plans_dir / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "logs").mkdir(exist_ok=True)
    project_dir = plan_dir / "project"
    project_dir.mkdir(exist_ok=True)
    (plan_dir / "tasks.json").write_text(
        json.dumps({"tasks": list(tasks or [])}), encoding="utf-8",
    )
    (plan_dir / "plan_state.json").write_text(
        json.dumps({
            "plan_id": plan_id,
            "current_phase": phase,
            "completed_phases": ["execution"],
            "review_rounds": {"prd": 0, "arch": 0, "test": 0},
            "flags": {"arch_enabled": False, "test_enabled": False},
        }),
        encoding="utf-8",
    )
    conn = open_db(db_path)
    try:
        migrate(conn)
        RoutingRepository(conn).insert(plan_id, phase)
    finally:
        conn.close()
    return plan_dir, project_dir


def _start_normal_run(
    client,
    monkeypatch,
    plan_id: str,
    project_dir: Path,
    proc: _NormalProc,
) -> None:
    """Start a NORMAL execution with a faked executor process."""
    monkeypatch.setattr(
        server,
        "_spawn_executor_subprocess",
        lambda **kw: (
            proc,
            Path(str(kw.get("log_path") or "/dev/null")),
        ),
    )
    # The auto-verification hand-off is not what this file is about, and
    # a real one would spawn a repair round of its own.
    monkeypatch.setattr(
        server,
        "_run_auto_verification_loop",
        lambda *a, **kw: server._VerificationLoopOutcome(),
    )
    monkeypatch.setattr(
        server, "_refresh_usage_report", lambda *a, **kw: None,
    )
    resp = client.post(
        f"/api/execution/{plan_id}/start",
        json={"project_dir": str(project_dir)},
    )
    assert resp.status_code == 200, (
        f"the normal start was refused: {resp.status_code} {resp.text}"
    )


def _write_stale_shutdown_reason(db_path: Path, plan_id: str) -> None:
    """Another writer leaves the shutdown reason on the row.

    The reason belongs to the run that wrote it.  A row that still
    carries it while a LATER run is finishing answers "why did this run
    stop?" with the previous run's answer — so the ending write of the
    run that is finishing has to clear it.
    """
    conn = open_db(db_path)
    try:
        migrate(conn)
        ExecutionRepository(conn).update_fields(
            plan_id, stop_reason=SHUTDOWN_STOP_REASON,
        )
    finally:
        conn.close()


def test_a_normal_start_clears_a_previous_stop_reason(
    env, client, monkeypatch,
):
    """A normal run that starts says nothing about the PREVIOUS run.

    The row carries ``stop_reason='server_shutdown'`` — the reason the
    server wrote when it took the last run down.  The new run clears it
    in the same write that stamps ``running``: a reason belongs to the
    run that wrote it, and a row that still carries it while the new run
    is alive answers "why did this run stop?" with the previous run's
    answer.
    """
    plans_dir, db_path = env
    plan_id = f"{NORMAL_PLAN_ID}-start"
    _plan_dir, project_dir = _seed_normal_plan(plans_dir, db_path, plan_id)
    _seed_execution_row(
        db_path,
        plan_id,
        exec_status="stopped",
        exec_pid=None,
        stop_reason=SHUTDOWN_STOP_REASON,
        project_dir=str(project_dir),
    )

    proc = _NormalProc(returncode=0)
    before = {t.ident for t in _worker_threads()}
    _start_normal_run(client, monkeypatch, plan_id, project_dir, proc)

    # The round is still running: its ending has not been written yet.
    row = _wait_for_execution_row(
        db_path, lambda r: r.get("exec_status") == "running",
        plan_id=plan_id,
    )
    assert row.get("exec_status") == "running", (
        f"the normal run never reached the running state; the row is {row!r}"
    )
    assert row.get("stop_reason") is None, (
        "the stale 'server_shutdown' survived into the new run — the row "
        "still answers 'why did this run stop?' with the previous run's "
        f"answer: {row!r}"
    )

    proc.release()
    _wait_for_new_workers_to_settle(before)


def test_a_normal_start_keeps_a_reason_that_is_not_the_park_reason(
    env, client, monkeypatch,
):
    """A normal start takes the PARK reason off the row — and only that.

    The clear is NARROWED by reason.  ``server_shutdown`` names the park
    state ("the server took the last run down"), so it must not survive
    into a normal round; a reason with a different meaning — the
    startup reconcile's ``startup_reconcile`` — belongs to another
    semantic, and erasing it would break the contract that a caller
    with no reason to report leaves the column exactly as it found it
    (``update_status``'s "None means leave it", and the watcher
    regression that pins it).
    """
    plans_dir, db_path = env
    plan_id = f"{NORMAL_PLAN_ID}-start-keeps-other-reason"
    _plan_dir, project_dir = _seed_normal_plan(plans_dir, db_path, plan_id)
    _seed_execution_row(
        db_path,
        plan_id,
        exec_status="stopped",
        exec_pid=None,
        stop_reason="startup_reconcile",
        project_dir=str(project_dir),
    )

    proc = _NormalProc(returncode=0)
    before = {t.ident for t in _worker_threads()}
    _start_normal_run(client, monkeypatch, plan_id, project_dir, proc)

    row = _wait_for_execution_row(
        db_path, lambda r: r.get("exec_status") == "running",
        plan_id=plan_id,
    )
    assert row.get("stop_reason") == "startup_reconcile", (
        "the clear is narrowed by reason: a reason that is not the park "
        "reason must survive a normal round — the row is "
        f"{row!r}"
    )

    proc.release()
    _wait_for_new_workers_to_settle(before)


def test_a_normal_failure_keeps_a_reason_that_is_not_the_park_reason(
    env, client, monkeypatch,
):
    """A normal failure with no reason of its own keeps the other ones.

    The failure verdict says "this run failed for its own reasons" by
    having no reason at all.  That is not a licence to erase what
    another writer left on the row: the PARK reason (the server's
    shutdown) has to go, because it would report a shutdown for a run
    that was never shut down — but the startup reconcile's
    ``startup_reconcile`` is another semantic's business and stays.
    """
    plans_dir, db_path = env
    plan_id = f"{NORMAL_PLAN_ID}-failed-keeps-other-reason"
    # One task that the executor never started: the run exits cleanly
    # with work still outstanding, which is the normal failure.
    _plan_dir, project_dir = _seed_normal_plan(
        plans_dir, db_path, plan_id,
        tasks=[{"id": "1", "title": "first task"}],
    )
    _seed_execution_row(
        db_path,
        plan_id,
        exec_status="running",
        exec_pid=None,
        stop_reason="startup_reconcile",
        project_dir=str(project_dir),
    )

    proc = _NormalProc(returncode=0)
    before = {t.ident for t in _worker_threads()}
    _start_normal_run(client, monkeypatch, plan_id, project_dir, proc)
    proc.release()

    row = _wait_for_execution_row(
        db_path, lambda r: r.get("exec_status") == "failed",
        plan_id=plan_id,
    )
    assert row.get("stop_reason") == "startup_reconcile", (
        "the clear is narrowed by reason: a failure with no reason of "
        "its own must not erase the reasons that mean something else — "
        f"the row is {row!r}"
    )

    _wait_for_new_workers_to_settle(before)


def test_a_normal_completion_clears_a_previous_stop_reason(
    env, client, monkeypatch,
):
    """A normal run that completes carries no reason of its own.

    The run ended the way it was supposed to, so it has no reason to
    report — and the column must not keep the last writer's.  A row
    that says ``completed`` with ``stop_reason='server_shutdown'``
    reports a shutdown for a run that was never shut down.
    """
    plans_dir, db_path = env
    plan_id = f"{NORMAL_PLAN_ID}-completed"
    _plan_dir, project_dir = _seed_normal_plan(plans_dir, db_path, plan_id)

    proc = _NormalProc(returncode=0)
    before = {t.ident for t in _worker_threads()}
    _start_normal_run(client, monkeypatch, plan_id, project_dir, proc)
    _wait_for_execution_row(
        db_path, lambda r: r.get("exec_status") == "running",
        plan_id=plan_id,
    )
    # Another writer leaves the shutdown reason on the row while this
    # run is still going.
    _write_stale_shutdown_reason(db_path, plan_id)
    proc.release()

    row = _wait_for_execution_row(
        db_path, lambda r: r.get("exec_status") == "completed",
        plan_id=plan_id,
    )
    assert row.get("exec_status") == "completed", (
        f"the normal run never reached the completed state; the row is {row!r}"
    )
    assert row.get("stop_reason") is None, (
        "a run that completed on its own carries no reason — the column "
        "must not keep the last writer's: the row still names the "
        f"shutdown: {row!r}"
    )

    _wait_for_new_workers_to_settle(before)


def test_a_normal_failure_clears_a_previous_stop_reason(
    env, client, monkeypatch,
):
    """A normal failure with no reason of its own clears the column.

    "The caller has no reason" means "clear the column" — not "keep
    whatever was there".  A row that says ``failed`` with
    ``stop_reason='server_shutdown'`` reports a shutdown for a run that
    failed for its own reasons.
    """
    plans_dir, db_path = env
    plan_id = f"{NORMAL_PLAN_ID}-failed"
    # One task that the executor never started: the run exits cleanly
    # with work still outstanding, which is the normal failure.
    _plan_dir, project_dir = _seed_normal_plan(
        plans_dir, db_path, plan_id,
        tasks=[{"id": "1", "title": "first task"}],
    )

    proc = _NormalProc(returncode=0)
    before = {t.ident for t in _worker_threads()}
    _start_normal_run(client, monkeypatch, plan_id, project_dir, proc)
    _wait_for_execution_row(
        db_path, lambda r: r.get("exec_status") == "running",
        plan_id=plan_id,
    )
    # Another writer leaves the shutdown reason on the row while this
    # run is still going.
    _write_stale_shutdown_reason(db_path, plan_id)
    proc.release()

    row = _wait_for_execution_row(
        db_path, lambda r: r.get("exec_status") == "failed",
        plan_id=plan_id,
    )
    assert row.get("exec_status") == "failed", (
        f"the normal run never reached the failed state; the row is {row!r}"
    )
    assert row.get("stop_reason") is None, (
        "a failure with no reason of its own must clear the column — the "
        "stale shutdown reason survived into this run's verdict: "
        f"{row!r}"
    )

    _wait_for_new_workers_to_settle(before)


def test_a_normal_failure_still_writes_its_own_reason(
    env, client, monkeypatch,
):
    """A normal failure that has a reason still writes it.

    The fix clears the column when the run has no reason — it must not
    clear it when the run HAS one.  An executor that died with a
    non-zero exit code has a reason of its own, and it is the only
    thing that tells exit 1 from exit 7.
    """
    plans_dir, db_path = env
    plan_id = f"{NORMAL_PLAN_ID}-crashed"
    _plan_dir, project_dir = _seed_normal_plan(plans_dir, db_path, plan_id)

    proc = _NormalProc(returncode=1)
    before = {t.ident for t in _worker_threads()}
    _start_normal_run(client, monkeypatch, plan_id, project_dir, proc)
    _wait_for_execution_row(
        db_path, lambda r: r.get("exec_status") == "running",
        plan_id=plan_id,
    )
    proc.release()

    row = _wait_for_execution_row(
        db_path, lambda r: r.get("exec_status") == "failed",
        plan_id=plan_id,
    )
    assert row.get("exec_status") == "failed", (
        f"the crashed run never reached the failed state; the row is {row!r}"
    )
    assert row.get("stop_reason") == "non_zero_exit:1", (
        "a crash that has a reason of its own must write it — the reason "
        "carries the number that ended the run: the row is "
        f"{row!r}"
    )

    _wait_for_new_workers_to_settle(before)


def test_the_shutdown_park_row_still_carries_its_reason(env):
    """The park still names the server — the fix must not touch it.

    The negative control.  ``('stopped', 'server_shutdown')`` is the ONE
    shape that means "the server took this run down", and the whole
    recovery depends on recognising it.  A fix that cleared the column
    everywhere would leave a parked run indistinguishable from a run the
    operator stopped.
    """
    plans_dir, db_path = env
    plan_id = f"{NORMAL_PLAN_ID}-park"
    plan_dir, project_dir = _seed_normal_plan(plans_dir, db_path, plan_id)
    _seed_execution_row(
        db_path,
        plan_id,
        exec_status="running",
        exec_pid=None,
        stop_reason=None,
        project_dir=str(project_dir),
    )

    execution_routes._park_shutdown_interrupted(plan_id, plan_dir=plan_dir)

    row = _read_execution_row(db_path, plan_id)
    assert row.get("exec_status") == "stopped", (
        f"a run the server took down must be parked, not left running: "
        f"the row is {row!r}"
    )
    assert row.get("stop_reason") == SHUTDOWN_STOP_REASON, (
        "the parked row must name the server as the reason — the shape "
        "the shutdown predicate recognises is the PAIR "
        f"(stopped, {SHUTDOWN_STOP_REASON}): the row is {row!r}"
    )


def test_the_execution_status_read_surface_shows_no_stale_shutdown_reason(
    env, client, monkeypatch,
):
    """The read surface shows no stale shutdown reason.

    The row is not a private file: ``GET /api/execution/{id}/status`` is
    where an operator (and the scheduler) reads "why did this run stop?"
    from.  A normal run that finished must not answer with the previous
    run's shutdown.
    """
    plans_dir, db_path = env
    plan_id = f"{NORMAL_PLAN_ID}-status"
    _plan_dir, project_dir = _seed_normal_plan(plans_dir, db_path, plan_id)

    proc = _NormalProc(returncode=0)
    before = {t.ident for t in _worker_threads()}
    _start_normal_run(client, monkeypatch, plan_id, project_dir, proc)
    _wait_for_execution_row(
        db_path, lambda r: r.get("exec_status") == "running",
        plan_id=plan_id,
    )
    # Another writer leaves the shutdown reason on the row while this
    # run is still going.
    _write_stale_shutdown_reason(db_path, plan_id)
    proc.release()
    _wait_for_execution_row(
        db_path, lambda r: r.get("exec_status") == "completed",
        plan_id=plan_id,
    )

    resp = client.get(f"/api/execution/{plan_id}/status")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body.get("stop_reason") != SHUTDOWN_STOP_REASON, (
        "the status surface still reports the previous run's shutdown — "
        f"the answer is {body!r}"
    )
    assert body.get("stop_reason") is None, (
        f"a run that completed on its own has no reason to report: {body!r}"
    )

    _wait_for_new_workers_to_settle(before)


def test_a_partial_completion_writes_its_own_reason(
    env, client, monkeypatch,
):
    """A partial completion writes the reason it computed.

    The run finished what it could and skipped what a failed upstream
    blocked — that IS the run's reason, so the row carries it.  It must
    not carry the previous run's shutdown instead, and it must not be
    left without any reason at all.
    """
    plans_dir, db_path = env
    plan_id = f"{NORMAL_PLAN_ID}-partial"
    _plan_dir, project_dir = _seed_normal_plan(
        plans_dir, db_path, plan_id,
        tasks=[
            {"id": "1", "title": "mid", "depends_on": ["0"]},
            {"id": "2", "title": "leaf", "depends_on": ["1"]},
        ],
    )
    # The runtime overlay: the upstream task "0" failed, and "1" failed
    # with it.  Task "2" was never started — the executor gave up on a
    # subtree a failed upstream blocks for good.
    conn = open_db(db_path)
    try:
        migrate(conn)
        overlay = PlanTaskRepository(conn)
        overlay.update_task(plan_id, "0", {"status": "failed"})
        overlay.update_task(plan_id, "1", {"status": "failed"})
    finally:
        conn.close()

    proc = _NormalProc(returncode=0)
    before = {t.ident for t in _worker_threads()}
    _start_normal_run(client, monkeypatch, plan_id, project_dir, proc)
    _wait_for_execution_row(
        db_path, lambda r: r.get("exec_status") == "running",
        plan_id=plan_id,
    )
    # Another writer leaves the shutdown reason on the row while this
    # run is still going.
    _write_stale_shutdown_reason(db_path, plan_id)
    proc.release()

    row = _wait_for_execution_row(
        db_path, lambda r: r.get("exec_status") == "completed",
        plan_id=plan_id,
    )
    assert row.get("stop_reason") == "partial_completion:2_blocked_tasks_skipped", (
        "a partial completion has a reason of its own — the row must "
        "carry it, and it must not be the previous run's shutdown: the "
        f"row is {row!r}"
    )

    _wait_for_new_workers_to_settle(before)
