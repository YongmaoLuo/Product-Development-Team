"""2026-10-30: ``POST /api/execution/{id}/stop`` must kill the plan's tree.

The bug
-------
``_stop_running_execution`` killed exactly one thing: the process
handle in ``_execution_state``.  That handle dies with the backend
process, so after a restart the endpoint had nothing to kill — and it
answered ``{"status": "stopped"}`` anyway.  The plan was marked
stopped, the phase was parked, a checkpoint was written, and every
process the plan still owned went on running: the executor, its
sub-agents, the VP services.  A stop that kills nothing and says
"stopped" is worse than no stop at all, because the operator believes
the work is over.

The ledger (``backend/process_ledger.py``) is the durable answer to
"which pids does this plan still own", and the reaper
(``backend/process_reaper.py``) is what acts on it: children first,
every signal preceded by an identity check (a pid alone does not
identify a process), and a process that cannot be identified reported
rather than guessed at.

What is pinned here:

  1. **the ledger is the authority** — with no handle in memory, the
     stop still kills what the ledger records.
  2. **a survivor keeps the plan stopping** — ``kill_incomplete`` is
     not a field of the answer any more: the stop answers
     ``stopping`` and names the surviving pid, and the BACKGROUND layer
     refuses to park a plan that is still working.
  3. **an incomplete stop keeps the pid** — the row must not claim the
     plan is stopped while its process is still alive.
  4. **no ledger, no handle, no kill** — the idle semantics stay
     exactly as they were, and nothing pretends to have been killed.

The stop is a process, not an instant: the request closes the gate and
answers, and the kill happens on the background worker.  So every case
below waits for that worker before it reads a side effect of the
shutdown.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections import deque
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi.testclient import TestClient

import process_identity
import process_ledger as ledger
import process_reaper
import server
import stop_state
import stop_supervisor
import verification_cancel
from state_machine.db.connection import open as open_db
from state_machine.db.schema import migrate
from state_machine.repositories.execution_repository import ExecutionRepository
from state_machine.repositories.routing_repository import RoutingRepository
from verification_quiesce import Survivor


PLAN_ID = "20261030-stop-uses-ledger"

#: The quiet window the background layer waits for before it may park
#: the plan.  Short here on purpose: the window is a policy of the
#: deployment, not a contract of the stop.
QUIET_SECONDS = 0.2


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


#: The command line the test child is spawned with.  It is the argv of
#: the spawn, which is what the spawn path falls back to when the live
#: reading comes back empty (see ``executor_runtime``).
_CHILD_ARGV = (sys.executable, "-c", "import time; time.sleep(300)")


def _spawn_child():
    """A real, detached child process — one process of this plan.

    ``start_new_session=True`` gives it a process group of its own,
    which is what a detached PDT layer looks like.  The reaper refuses
    to signal the caller's own group, so a child that is to be
    signalled at all has to detach — exactly like the real tree.
    """
    return subprocess.Popen(
        list(_CHILD_ARGV),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _cleanup(*procs):
    """Kill and reap every child the test started."""
    for proc in procs:
        if proc is None:
            continue
        try:
            if proc.poll() is None:
                proc.kill()
        except Exception:  # noqa: BLE001 — cleanup must not fail the test
            pass
        try:
            proc.wait(timeout=10)
        except Exception:  # noqa: BLE001
            pass


def _stable_identity(pid, tries=40, delay=0.05):
    """Probe ``pid`` until two consecutive readings agree.

    On macOS the framework launcher rewrites ``argv[0]`` shortly after
    the exec, so a reading taken the instant a process is spawned can
    spell the command line differently from a reading taken a moment
    later.  The identity check compares command lines, so the
    *recorded* one has to be the settled one.
    """
    previous = None
    for _ in range(tries):
        ident = process_identity.probe(pid)
        if ident is not None:
            if previous is not None and ident.cmdline == previous.cmdline:
                return ident
            previous = ident
        time.sleep(delay)
    return previous


def _stable_identity_with_cmdline(pid, tries=40, delay=0.05):
    """Probe ``pid`` until two consecutive readings agree on a command
    line that is **not empty**.

    The criterion is the one :func:`_stable_identity` uses — two
    readings that agree are a settled reading — with one more condition
    on top of it.  Agreement alone does not prove the process has
    exec-ed: between the fork and the exec the kernel reports an
    **empty** command line, and two empty readings agree with each
    other exactly as well as two real ones do.  A reading taken in that
    window therefore looks settled and carries nothing, and every
    comparison built on it says "not a match" about everything — the
    ruler measures nothing at all.

    The window is narrow on an idle machine and wide under load, which
    is why a hosted CI run hit it where a local run did not.

    Returns the settled identity.  When no reading ever agreed the
    answer is the last identity read — which may well carry an empty
    command line, and the caller then has to say what to record.
    """
    previous = None
    for _ in range(tries):
        ident = process_identity.probe(pid)
        if ident is not None:
            if (
                ident.cmdline
                and previous is not None
                and ident.cmdline == previous.cmdline
            ):
                return ident
            previous = ident
        time.sleep(delay)
    return previous


def _record_in_ledger(plan_dir: Path, proc, *, role: str = "executor",
                      plan_id: str = PLAN_ID):
    """Write a spawn record for ``proc`` into the plan's ledger."""
    ident = _stable_identity(proc.pid)
    assert ident is not None, "the test child has no readable identity"
    record = ledger.ProcessRecord(
        plan_id=plan_id,
        role=role,
        pid=proc.pid,
        pgid=ident.pgid if ident.pgid else proc.pid,
        create_time=ident.create_time,
        cmdline=list(ident.cmdline),
        cwd=ident.cwd or "",
        owner_pid=os.getpid(),
        owner_role="backend",
    )
    ledger.record_spawn(plan_dir, record)
    return record


def _seed_plan(plans_dir: Path, db_path: Path, *, plan_id: str = PLAN_ID,
               phase: str = "executing", exec_status: str = "running",
               exec_pid: Optional[int] = None):
    """A plan mid-flight, with a routing row, a phase and a run state."""
    plan_dir = plans_dir / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "logs").mkdir(exist_ok=True)
    project_dir = plan_dir / "project"
    project_dir.mkdir(parents=True, exist_ok=True)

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
        ExecutionRepository(conn).insert(
            plan_id=plan_id,
            project_dir=str(project_dir),
            exec_status=exec_status,
            exec_pid=exec_pid,
        )
    finally:
        conn.close()

    return plan_dir, project_dir


def _mark_running_without_handle(plan_id: str, project_dir: Path,
                                 pid: Optional[int] = None):
    """The state a backend restart leaves behind: running, no handle.

    ``_restore_execution_state`` puts ``process: None`` back on purpose
    — the handle died with the backend, and the ledger, not this dict,
    is what says which pids the plan still owns.
    """
    server._execution_state[plan_id] = {
        "status": "running",
        "logs": deque(maxlen=100),
        "project_dir": str(project_dir),
        "process": None,
        "started_at": "2026-10-30T04:20:00",
        "ended_at": None,
        "pid": pid,
        "stop_reason": None,
    }


def _read_exec_row(plan_id: str, db_path: Path) -> Dict[str, Any]:
    """The execution row as it is on disk right now."""
    conn = open_db(db_path)
    try:
        migrate(conn)
        row = ExecutionRepository(conn).summary(plan_id)
    finally:
        conn.close()
    return dict(row or {})


def _the_process_refuses_to_die(monkeypatch):
    """Make the reaper see the process as still alive after SIGKILL.

    Nothing survives SIGKILL for real, so the sweep is told the
    process is still there.  That is what a survivor looks like to
    the reaper: it escalated and the process did not go away.
    """
    monkeypatch.setattr(process_reaper, "_alive", lambda pid: True)
    monkeypatch.setattr(process_reaper, "_KILL_GRACE_SECONDS", 0.05)
    monkeypatch.setattr(
        server, "_resolve_stop_grace_seconds",
        lambda grace_seconds=None: 0.05,
    )


def _killed_pids(plan_dir: Path) -> List[int]:
    """The pids the ledger says the stop killed."""
    return [
        int(event["pid"])
        for event in ledger.read_events(plan_dir)
        if event.get("event") == "killed" and event.get("pid") is not None
    ]


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clean_stop_state(monkeypatch):
    """The stop's process-local state is global — do not leak it.

    ``stop_state`` (the stop record), ``stop_supervisor`` (the
    supervisor threads) and ``verification_cancel`` (the cancel flag)
    are process-wide and indexed by plan id, and this suite reuses ONE
    plan id — so a record or a supervisor left behind by one case
    decides the next case's stop behaviour.

    The quiet window is shortened for the same reason the deployment
    may choose it: the window is a policy, not a contract, and the
    cases below must not pay five seconds per stop.
    """
    real_start = stop_supervisor.start

    def _start(plan_id, **kwargs):
        kwargs["quiet_seconds"] = QUIET_SECONDS
        return real_start(plan_id, **kwargs)

    monkeypatch.setattr(stop_supervisor, "start", _start)

    stop_state._reset_for_tests()
    stop_supervisor._reset_for_tests()
    verification_cancel._reset_for_tests()
    yield
    stop_supervisor._reset_for_tests()
    stop_state._reset_for_tests()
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
    server._execution_state.clear()
    yield plans_dir, db_path
    server._execution_state.clear()


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.fixture
def captured_supervisor(monkeypatch):
    """Capture the finalize callback the route hands to the supervisor.

    The background layer's verdict is what decides whether a plan that
    is still working may be parked — and that verdict is made on the
    supervisor's own thread, minutes away when the plan stays busy.
    So the callback is captured here and driven by the case, which is
    exactly the shape the supervisor uses when it hands live work over.
    """
    calls: List[Dict[str, Any]] = []

    def _record_start(plan_id, *, finalize, scan=None, **kwargs):
        calls.append({"plan_id": plan_id, "finalize": finalize, "scan": scan})
        return None

    monkeypatch.setattr(stop_supervisor, "start", _record_start)
    return calls


def _wait_for_stop_worker(plan_id: str = PLAN_ID, timeout: float = 60.0) -> None:
    """Wait for the background worker that shuts the plan's tree down.

    The stop answers as soon as the gate is closed; the kill and the
    checkpoint happen on the worker's own thread.  So every side effect
    of the shutdown — the kill, the checkpoint, the row, the ledger
    events — is read AFTER this wait, never before it.
    """
    deadline = time.monotonic() + timeout
    while server._routes_execution._stop_worker_running(plan_id):
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"the stop's background worker is still running after "
                f"{timeout:.0f}s"
            )
        time.sleep(0.05)


def _read_phase(db_path: Path, plan_id: str = PLAN_ID) -> str:
    """The routing row's ``current_phase``, read back on its own connection."""
    conn = open_db(db_path)
    try:
        row = RoutingRepository(conn).current(plan_id)
    finally:
        conn.close()
    return (row or {}).get("current_phase")


# ---------------------------------------------------------------------------
# 1) the ledger is the authority
# ---------------------------------------------------------------------------


def test_stop_without_handle_kills_from_ledger(env, client):
    """No handle in memory; the ledger still says who to kill.

    This is the shape a backend restart leaves behind: the in-memory
    handle is gone, the ledger is not.  The old code marked the plan
    stopped, wrote a checkpoint, parked the phase — and killed nothing.
    """
    plans_dir, db_path = env
    plan_dir, project_dir = _seed_plan(plans_dir, db_path)
    child = _spawn_child()
    try:
        _record_in_ledger(plan_dir, child, role="executor")
        _mark_running_without_handle(PLAN_ID, project_dir, pid=child.pid)

        resp = client.post(f"/api/execution/{PLAN_ID}/stop")

        assert resp.status_code == 200, resp.text
        # The stop is a process: the request closes the gate and answers
        # "stopping" — the shutdown happens on the background worker.
        assert resp.json()["status"] == "stopping", resp.json()

        _wait_for_stop_worker(PLAN_ID)

        child.wait(timeout=15)
        assert child.poll() is not None, (
            "the stop answered 'stopping' but the process the ledger "
            "records for this plan is still running"
        )
        assert _killed_pids(plan_dir) == [child.pid], (
            "the kill did not come from the ledger"
        )
    finally:
        _cleanup(child)


def test_stop_without_any_state_still_kills_from_the_ledger(env, client):
    """The plan is not in memory at all — the ledger is still enough.

    The handle is not the only way a plan can own processes: a
    sub-agent or a VP service the backend started outlives the
    backend.  A plan the backend has no record of must still be
    stoppable.
    """
    plans_dir, db_path = env
    plan_dir, project_dir = _seed_plan(plans_dir, db_path)
    child = _spawn_child()
    try:
        _record_in_ledger(plan_dir, child, role="subagent")
        server._execution_state.pop(PLAN_ID, None)

        resp = client.post(f"/api/execution/{PLAN_ID}/stop")

        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "stopping", resp.json()

        _wait_for_stop_worker(PLAN_ID)

        child.wait(timeout=15)
        assert child.poll() is not None, (
            "the plan was not in memory, so the stop killed nothing — "
            "and said 'stopping' anyway"
        )
    finally:
        _cleanup(child)


# ---------------------------------------------------------------------------
# 2) "stopped" has to mean dead
# ---------------------------------------------------------------------------


def test_stop_returns_kill_incomplete_when_survivor_remains(
    env, client, monkeypatch, captured_supervisor
):
    """A process that survived keeps the plan in the stopping phase.

    ``kill_incomplete`` is not a field of the answer any more: the stop
    answers ``stopping`` and the BACKGROUND layer makes the verdict.  A
    plan that is still working is not a stopped plan, so the phase
    stays at ``user_stopping`` — and the answer names the process that
    is still running, because an operator who sees "stopped" stops
    looking, and the process that is still burning tokens is then
    nobody's problem.
    """
    plans_dir, db_path = env
    plan_dir, project_dir = _seed_plan(plans_dir, db_path)
    child = _spawn_child()
    try:
        _record_in_ledger(plan_dir, child, role="executor")
        _mark_running_without_handle(PLAN_ID, project_dir, pid=child.pid)
        _the_process_refuses_to_die(monkeypatch)

        resp = client.post(f"/api/execution/{PLAN_ID}/stop")

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "stopping", body
        assert [s["pid"] for s in body["survivors"]] == [child.pid], body

        _wait_for_stop_worker(PLAN_ID)

        # The background layer's verdict: the plan is still busy, so it
        # must NOT be parked at "stopped".
        finalize = stop_supervisor._bind_finalize(
            captured_supervisor[0]["finalize"], PLAN_ID,
        )
        finalize([
            Survivor(pid=child.pid, kind="execution_executor", detail=""),
        ])
        assert _read_phase(db_path) == "user_stopping", (
            "the stop parked a plan that is still working — the phase "
            f"claims the work stopped while it is still running: "
            f"{_read_phase(db_path)!r}"
        )
    finally:
        _cleanup(child)


def test_stop_keeps_exec_pid_when_incomplete(
    env, client, monkeypatch, captured_supervisor
):
    """An incomplete stop must not clear the pid.

    The row is marked "stopped" *before* the kill — the executor's
    watcher thread and the heartbeat watchdog both act on a row that
    still says "running".  When the kill does not hold, that mark is a
    lie: the plan is still running, and the row has to say so, with
    the pid that is still alive.
    """
    plans_dir, db_path = env
    plan_dir, project_dir = _seed_plan(plans_dir, db_path)
    child = _spawn_child()
    try:
        _record_in_ledger(plan_dir, child, role="executor")
        _mark_running_without_handle(PLAN_ID, project_dir, pid=child.pid)
        conn = open_db(db_path)
        try:
            migrate(conn)
            ExecutionRepository(conn).update_fields(
                PLAN_ID, exec_status="running", exec_pid=child.pid,
            )
        finally:
            conn.close()
        _the_process_refuses_to_die(monkeypatch)

        resp = client.post(f"/api/execution/{PLAN_ID}/stop")

        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "stopping", resp.json()

        _wait_for_stop_worker(PLAN_ID)

        row = _read_exec_row(PLAN_ID, db_path)
        assert row["exec_pid"] == child.pid, (
            f"the incomplete stop cleared exec_pid; row={row!r}"
        )
        assert row["exec_status"] != "stopped", (
            f"the incomplete stop marked the plan stopped; row={row!r}"
        )

        # And the plan is not a stopped plan either — the phase stays
        # at the stopping phase while the work is still running.
        finalize = stop_supervisor._bind_finalize(
            captured_supervisor[0]["finalize"], PLAN_ID,
        )
        finalize([
            Survivor(pid=child.pid, kind="execution_executor", detail=""),
        ])
        assert _read_phase(db_path) == "user_stopping", (
            f"the stop parked a plan that is still running: "
            f"{_read_phase(db_path)!r}"
        )
    finally:
        _cleanup(child)


# ---------------------------------------------------------------------------
# 3) nothing to kill — the idle semantics stay as they were
# ---------------------------------------------------------------------------


def test_stop_without_handle_and_without_ledger_keeps_idle_semantics(
    env, client
):
    """No handle, no ledger: the old idle answer, and no invented kill.

    The ledger only ever *adds* to what a stop knows.  A plan the
    ledger says nothing about is a plan with nothing to kill, and the
    answer must not claim that anything was killed.
    """
    plans_dir, db_path = env
    plan_dir, project_dir = _seed_plan(
        plans_dir, db_path, exec_status="not_started",
    )
    server._execution_state.pop(PLAN_ID, None)

    resp = client.post(f"/api/execution/{PLAN_ID}/stop")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "stopped", body
    assert body["paused"] is False, body
    assert body["interrupted_task_count"] == 0, body
    assert "surviving_pids" not in body, body
    assert _killed_pids(plan_dir) == [], (
        "a stop that killed nothing must not write a killed event"
    )
    assert not (plan_dir / "pause_state.json").exists(), (
        "the idle path writes no resume point"
    )


# ---------------------------------------------------------------------------
# 4) the identity check recognises the process this run spawned
# ---------------------------------------------------------------------------
#
# macOS's CPython launcher re-executes the interpreter and rewrites
# ``argv[0]`` from ``<venv>/bin/python`` to
# ``.../Python.app/Contents/MacOS/Python`` — measured on this machine:
# the spelling changes within ~70ms of the spawn, while the process'
# start time does not move at all (a delta of 0.000000s).
#
# A comparison that reads ``argv[0]`` as a *path* therefore says "not
# the same process" from that moment on, for ever.  Three things broke
# at once: the startup reconcile refused to adopt the executor it had
# just spawned, the reaper refused to kill the survivors it was told to
# kill (``identity_mismatch``), and the next start of the same plan
# answered 409 because the orphan was still alive.
#
# What is pinned here: a process this run spawned must be recognisable
# as itself at every point after the spawn — and a pid that has been
# *recycled* must still not be recognisable.


def _spawned_child_identity(pid: int):
    """The identity of ``pid``, spelled the way the spawn path spells it.

    The spawn path writes the command line down the instant the process
    exists, and on macOS that is the moment *before* the framework
    launcher has rewritten ``argv[0]``.  So the recorded spelling is
    the interpreter's own path, and the live spelling is the framework
    binary — two spellings of one program.

    The reading is waited out until it is settled **and** carries a
    command line: the kernel reports an empty command line for a
    process that exists but has not exec-ed yet, and the spawn path
    falls back to the argv it was asked to run in that case (that is
    what ``executor_runtime`` does).  A recording made from an empty
    reading has nothing to compare against, so every comparison built
    on it says "not a match" about everything — the control would pass
    because the ruler could not read anything, not because the two
    programs differ.
    """
    live = _stable_identity_with_cmdline(pid)
    assert live is not None, "the test child has no readable identity"
    recorded = list(live.cmdline) if live.cmdline else list(_CHILD_ARGV)
    recorded[0] = sys.executable
    return live, recorded


def test_a_spawned_child_is_recognised_as_itself_after_the_spawn():
    """判据-2: the identity check recognises the process at 0s / 0.3s / 1s.

    The start time is the evidence that decides the question — the
    re-exec does not move it — and the executable's *identity* is what
    the command line has to agree on, not the path it happens to spell.
    """
    proc = _spawn_child()
    try:
        live, recorded = _spawned_child_identity(proc.pid)
        assert live.create_time is not None, (
            "the kernel did not report a start time for the test child"
        )

        for delay in (0.0, 0.3, 1.0):
            if delay:
                time.sleep(delay)
            current = process_identity.probe(proc.pid)
            assert current is not None, (
                f"the test child has no readable identity at {delay}s"
            )
            assert current.matches(
                create_time=live.create_time, cmdline=recorded,
            ), (
                f"the identity check does not recognise the process it "
                f"spawned, {delay}s after the spawn: recorded={recorded!r} "
                f"live={list(current.cmdline)!r}"
            )
    finally:
        _cleanup(proc)


def test_a_recycled_pid_is_not_recognised_as_the_recorded_process():
    """The negative control: the same pid, a different life, is not a match.

    A pid is not an identity — the start time is.  A process that
    inherited the number of a recorded process has a different start
    time, and the check has to say so even when the command line is
    word for word the same.

    The control needs a ruler that works.  The recorded process has to
    be recognised first, so that the mismatch of the start time is
    what the second half measures — a control that ran against a ruler
    which could not read the live side would say "not a match" about
    every process, and the start time would never have been consulted.
    """
    proc = _spawn_child()
    try:
        live, recorded = _spawned_child_identity(proc.pid)
        assert live.create_time is not None
        assert live.matches(
            create_time=live.create_time, cmdline=recorded,
        ), (
            f"the identity check does not recognise the process it "
            f"spawned: recorded={recorded!r} live={list(live.cmdline)!r}"
        )

        recycled = process_identity.ProcessIdentity(
            pid=proc.pid,
            create_time=live.create_time + 3600.0,
            cmdline=tuple(recorded),
        )
        assert not recycled.matches(
            create_time=live.create_time, cmdline=recorded,
        ), (
            "a pid that was recycled was recognised as the recorded "
            "process: the start time is the evidence, and it says these "
            "are two different lives"
        )
    finally:
        _cleanup(proc)


def test_a_different_program_is_not_recognised_as_the_recorded_process():
    """The other negative control: another program is not the recorded one.

    The executable's identity is compared, so a shell is not a python
    — the relaxation of the path comparison did not become a relaxation
    of the program comparison.

    The control has to have something to measure.  The live side of
    the ruler has to carry a command line, the recorded side has to
    carry one to rewrite, and the same ruler has to recognise the
    recorded process — otherwise "not a match" would be the answer of a
    ruler that could read neither side, and the program comparison
    would never have been consulted.
    """
    proc = _spawn_child()
    try:
        live, recorded = _spawned_child_identity(proc.pid)
        assert live.create_time is not None
        assert live.cmdline, (
            "the live command line is empty, so this control has nothing "
            "to measure: the child exists but has not exec-ed yet"
        )
        assert recorded, (
            "the recorded command line is empty, so this control has "
            "nothing to rewrite"
        )

        # The same ruler, on the process it was recorded for: it has to
        # say yes.  Without this the assertion below could be true for
        # the wrong reason — a ruler that cannot read the live side
        # says "not a match" about everything.
        assert live.matches(
            create_time=live.create_time, cmdline=recorded,
        ), (
            f"the identity check does not recognise the process it "
            f"spawned: recorded={recorded!r} live={list(live.cmdline)!r}"
        )

        other = list(recorded)
        other[0] = "/bin/sh"
        assert not live.matches(
            create_time=live.create_time, cmdline=other,
        ), (
            f"a different program was recognised as the recorded one: "
            f"{other!r}"
        )
    finally:
        _cleanup(proc)


# ---------------------------------------------------------------------------
# The ledger and the live process are compared under one ruler
# ---------------------------------------------------------------------------


def test_the_ledger_records_the_executable_identity_of_what_it_registered(
    tmp_path: Path,
):
    """A row carries the *identity* of its executable, not only its path.

    macOS's framework launcher rewrites ``argv[0]`` a moment after the
    exec, so the spelling a row carries is not the spelling the kernel
    reports later — and a comparison made on the spelling alone can
    never succeed.  The row therefore carries the identity of the
    executable next to the spelling, and the identity is what the
    comparison uses.
    """
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    record = ledger.ProcessRecord(
        plan_id="p",
        role="vp_service",
        pid=4242,
        pgid=4242,
        create_time=1700000000.0,
        cmdline=(
            "/opt/homebrew/Frameworks/Python.framework/Versions/3.11/"
            "Resources/Python.app/Contents/MacOS/Python",
            "-m", "http.server",
        ),
        cwd=".",
        owner_pid=os.getpid(),
        owner_role="backend",
    )
    ledger.record_spawn(plan_dir, record)

    live = ledger.live_records(plan_dir)[4242]
    assert live.argv0_alias == "python", (
        "the row does not carry the identity of the executable it "
        f"registered: {live.argv0_alias!r}"
    )
    # The spelling is kept too: the alias is an addition, not a
    # replacement, and a reader still wants to see what was run.
    assert live.cmdline[0].endswith("MacOS/Python"), live.cmdline


def test_a_row_written_before_the_alias_existed_is_normalised_when_it_is_read(
    tmp_path: Path,
):
    """A row from an older ledger is read under the same ruler.

    The alias was added to the ledger after the rows had been written,
    so most rows on disk do not carry it.  Reading one must not make it
    unreadable: the identity is taken from the spelling the row does
    carry, at the moment it is read.
    """
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    payload = {
        "event": ledger.EVENT_SPAWN,
        "ts": 1700000000.0,
        "terminal": False,
        "pid": 4242,
        "record": {
            "plan_id": "p",
            "role": "vp_service",
            "pid": 4242,
            "pgid": 4242,
            "create_time": 1700000000.0,
            "cmdline": ["/usr/bin/python3", "-m", "http.server"],
            "cwd": ".",
            "owner_pid": 4242,
            "owner_role": "backend",
            "state": ledger.STATE_ALIVE,
            "created_at": 1700000000.0,
            "ended_at": None,
        },
    }
    (plan_dir / ledger.LEDGER_FILENAME).write_text(
        json.dumps(payload) + "\n", encoding="utf-8"
    )

    live = ledger.live_records(plan_dir)[4242]
    assert live.argv0_alias == "python", (
        "a row written before the alias existed was not normalised when "
        f"it was read: {live.argv0_alias!r}"
    )