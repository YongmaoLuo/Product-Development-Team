"""System-wide stop and start — one call for every plan.

Restarting the backend is a two-step operation: stop everything that is
running, then start everything that was paused. Done per plan that is N
calls and N chances to forget one, and the plan that was forgotten
either keeps a subprocess alive across the restart or — the other way
round — is never resumed, and the operator is left with a plan that
"quietly stopped doing something".

What is pinned here:

1. **stop_all stops every running plan, of either kind.** An execution
   and a verification are two different subsystems; the operator should
   not have to know which one a plan is in.
2. **One plan's failure is one row, not a 500.** A plan that cannot be
   stopped (a conflict, say) is reported as ``ok: false`` and the other
   plans are still stopped — a global stop that gives up half way
   through is worse than one that reports what it could not do.
3. **start_all resumes the batch the stop recorded**, dispatching each
   plan to the start that matches its kind — and nothing else. A
   checkpoint left on disk by an earlier, unrelated stop is not
   resumed; the restart belongs to the batch.
4. **start_all also picks up the orphans a hard kill leaves behind** — a
   verification whose state was recovered from disk and whose thread is
   gone. Such a plan has no checkpoint (it was killed, not stopped), and
   without this source it could never be started again: its recovered
   state still says "running", so the start endpoint answers 409 forever.
   It is resumed only when the batch names it.
5. **No batch is an empty answer**, not an error.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi import HTTPException
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

import pause_state
import server
from routes import execution as routes_execution
from routes import plans as routes_plans
from routes import verification as routes_verification
from server import app
from state_machine.db.connection import open as open_db
from state_machine.db.schema import migrate
from tests.fixtures.authority_harness import insert_plan_routing_row

EXEC_PLAN_ID = "20261020-sysall-exec"
VERIF_PLAN_ID = "20261020-sysall-verif"
ORPHAN_PLAN_ID = "20261020-sysall-orphan"

#: The batch record the global stop writes and the global start reads.
BATCH_FILENAME = "stop_all_batch.json"


class Recorder:
    """Stands in for a stop/start route: records what it was asked to do.

    ``error`` makes it raise — the way a conflicting CAS does.
    ``outcome`` makes it return a fixed value — the way a verification
    stop answers a conflict (a 409 response, not an exception).
    """

    def __init__(
        self,
        error: Optional[BaseException] = None,
        outcome: Any = None,
    ) -> None:
        self.error = error
        self.outcome = outcome
        self.calls: List[Dict[str, Any]] = []

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        plan_id = args[0] if args else kwargs.get("plan_id")
        self.calls.append({"plan_id": plan_id, "args": args, "kwargs": kwargs})
        if self.error is not None:
            raise self.error
        if self.outcome is not None:
            return self.outcome
        return {"plan_id": plan_id, "stopped": True}

    @property
    def plan_ids(self) -> List[Any]:
        return [call["plan_id"] for call in self.calls]


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Per-test PLANS_DIR + state.db isolation, both state dicts emptied."""
    plans_dir = tmp_path / "plans"
    plans_dir.mkdir()
    db_path = tmp_path / "state.db"
    conn = open_db(db_path)
    migrate(conn)

    monkeypatch.setattr(server, "PLANS_DIR", plans_dir)
    monkeypatch.setattr(server, "_state_db_path", lambda request=None: db_path)
    # 2026-11-25 (the state-authority migration): the authority
    # (``state_authority``) is the writer of the routing row, and it
    # resolves the database through ``config_paths.resolve_state_db_path()``
    # — i.e. through ``PDT_STATE_DB_PATH`` — NOT through
    # ``server._state_db_path``.  Patching the latter alone leaves the
    # authority writing to a DIFFERENT file than the one this fixture
    # seeds, so the row the route moves is not the row the test reads
    # back.  Both seams have to point at the same file — the same
    # pairing ``backend/tests/conftest.py``'s ``isolated_plans_dir``
    # installs.
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(db_path))
    server._execution_state.clear()
    server._verification_state.clear()
    # 2026-11-28 (VP-013): the legacy registry is where the ROUND's own
    # facts live (status, round, thread, the recovered marker) — the
    # handle table above carries handles only.  It is cleared here for
    # the same reason: one case's seeded round must not answer another
    # case's question.
    server._verification_legacy_state.clear()

    yield plans_dir, db_path, conn

    server._execution_state.clear()
    server._verification_state.clear()
    server._verification_legacy_state.clear()
    conn.close()


@pytest.fixture
def client():
    return TestClient(app)


def _declare_executor(
    conn,
    plan_id: str,
    *,
    phase: str,
    role: str,
    token: str,
) -> None:
    """Write the executor identity into the plan's authority row.

    2026-11-25 (the state-authority migration): the roster the
    system-wide stop enumerates comes from the authority's record —
    ``plan_routing``'s executor columns — and NOT from the two
    in-memory registries the endpoint used to read (its own comment
    says so: "not the two in-memory registries this endpoint used to
    read").  A test that wants a plan on that roster therefore has to
    declare the executor in the record, the way a dispatch does.

    The row is written through the authority harness
    (``insert_plan_routing_row``): it is the one writer of an
    authority row in the test tree, and the static gate
    ``test_no_handwritten_authority_inserts`` says so.

    ``executor_pid`` is this process's pid on purpose: the roster only
    counts a plan whose executor is ALIVE, so a pid nobody owns would
    answer "nothing is running" and the plan would never reach the
    stop.
    """
    insert_plan_routing_row(
        conn,
        plan_id,
        current_phase=phase,
        version=1,
        executor_role=role,
        executor_pid=os.getpid(),
        executor_epoch=1,
        executor_token=token,
        executor_started_at="2026-10-20T11:00:00+00:00",
    )
    conn.commit()


def _mark_execution_running(plans_dir: Path, conn, plan_id: str) -> Path:
    """A plan the executor is working on right now.

    Two facts, and they live in two places since the migration:

    * the **live execution record** (``server._execution_state``) — the
      subprocess handle the backend process holds.  It is also what
      tells a reader that the ``executing`` phase is not a stale row
      (``plan_status`` refutes ``executing`` when nothing is running
      behind it);
    * the **executor identity** in the authority's row — who owns the
      plan.  This is what the system-wide stop enumerates.

    Old contract: the two in-memory registries were the only places a
    plan could be, so seeding one of them was enough.
    New contract: the ownership lives in the authority's record, so it
    has to be declared there.
    """
    plan_dir = plans_dir / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    server._execution_state[plan_id] = {
        "status": "running",
        "process": None,
        "ended_at": None,
        "logs": [],
        "project_dir": str(plan_dir / "project"),
        "started_at": "2026-10-20T11:00:00",
        "pid": None,
    }
    _declare_executor(
        conn, plan_id,
        phase="executing", role="execution", token=f"exec-token-{plan_id}",
    )
    return plan_dir


def _mark_verification_running(plans_dir: Path, conn, plan_id: str) -> Path:
    """A plan whose verification round is cycling right now.

    The **handle registry** (``server._verification_state``) carries the
    handle — the process, the role, the generation, the token and the
    plan directory — and nothing else.  The round's own facts (status,
    round number, timestamps) are not here any more: they live in the
    database, and the handle is only "who is running it".

    Old contract: this dictionary carried the round's facts
    (``verification_status`` / ``verification_round`` / ``thread``).
    New contract: it carries handle fields only, and the ownership
    that the system-wide stop reads is declared in the authority's row.
    """
    plan_dir = plans_dir / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    server._verification_state[plan_id] = {
        "role": "verification",
        "epoch": 1,
        "token": f"verif-token-{plan_id}",
        "plan_dir": str(plan_dir),
        "process": None,
    }
    _declare_executor(
        conn, plan_id,
        phase="verification_running", role="verification",
        token=f"verif-token-{plan_id}",
    )
    return plan_dir


def _write_checkpoint(
    plans_dir: Path,
    plan_id: str,
    *,
    kind: str = "execution",
) -> Path:
    """A paused plan directory: the checkpoint is what is left behind."""
    plan_dir = plans_dir / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    pause_state.write_pause_checkpoint(
        plan_dir,
        kind=kind,
        project_dir=str(plan_dir / "project"),
        reason="user_requested",
        interrupted_tasks=[
            {
                "task_id": "1",
                "status": "in_progress",
                "phase": kind,
                "session_id": "sess-1",
                "paused_at": None,
                "strategy": "session_resume",
                "reason": "session_id_available",
            },
        ],
        unfinished_tasks=[{"task_id": "2", "status": "pending"}],
    )
    return plan_dir


def _write_batch(db_path: Path, plan_ids: List[str]) -> Path:
    """The batch record a global stop would have written."""
    path = db_path.parent / BATCH_FILENAME
    path.write_text(
        json.dumps({
            "version": 1,
            "written_at": "2026-10-20T12:00:00+00:00",
            "plan_ids": list(plan_ids),
        }),
        encoding="utf-8",
    )
    return path


def _wait_for_execution_stop(
    plan_dir: Path, timeout: float = 30.0
) -> Dict[str, Any]:
    """Wait for the background stop to leave the plan's resume point behind.

    The global stop answers as soon as the hand-over is made: the tree is
    shut down on a worker thread of its own, because the kill takes
    seconds (a SIGTERM grace, then an escalation) and the answer has to
    come back in milliseconds.  The resume point is written by that
    worker, and only after the termination was confirmed — so a case
    that reads it straight after the request reads a file that is not
    there yet.

    So the case waits for the **terminal condition** — the plan is
    stopped *and* the checkpoint is on disk — and not for a fixed number
    of seconds.  The wait is bounded, and it polls.

    Returns the checkpoint, or raises when the terminal condition did not
    arrive in time: a timeout is a failure, not an excuse to assert on
    a half-finished stop.
    """
    deadline = time.monotonic() + timeout
    while True:
        state = server._execution_state.get(EXEC_PLAN_ID) or {}
        checkpoint = pause_state.read_pause_checkpoint(plan_dir)
        if state.get("status") == "stopped" and checkpoint is not None:
            return checkpoint
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"the global stop did not reach its terminal condition "
                f"within {timeout}s (status={state.get('status')!r}, "
                f"checkpoint={'written' if checkpoint else 'missing'})"
            )
        time.sleep(0.02)


# ---------------------------------------------------------------------------
# 1) stop_all stops every running plan, of either kind
# ---------------------------------------------------------------------------


def test_stop_all_two_plans(env, client, monkeypatch):
    """One execution and one verification, both stopped by one call."""
    plans_dir, _db_path, conn = env
    _mark_execution_running(plans_dir, conn, EXEC_PLAN_ID)
    _mark_verification_running(plans_dir, conn, VERIF_PLAN_ID)

    exec_stop = Recorder()
    verif_stop = Recorder()
    monkeypatch.setattr(routes_execution, "stop_execution", exec_stop)
    monkeypatch.setattr(routes_verification, "stop_verification", verif_stop)

    resp = client.post("/api/system/stop_all")
    assert resp.status_code == 200, resp.text
    body = resp.json()

    assert set(body) == {"results"}, body
    results = {row["plan_id"]: row for row in body["results"]}
    assert set(results) == {EXEC_PLAN_ID, VERIF_PLAN_ID}, body

    # A success carries no "error" key at all — a consumer must not have
    # to check for one to know the plan was stopped.
    assert results[EXEC_PLAN_ID] == {
        "plan_id": EXEC_PLAN_ID, "type": "execution", "ok": True,
    }, body
    assert results[VERIF_PLAN_ID] == {
        "plan_id": VERIF_PLAN_ID, "type": "verification", "ok": True,
    }, body

    assert exec_stop.plan_ids == [EXEC_PLAN_ID], exec_stop.calls
    assert verif_stop.plan_ids == [VERIF_PLAN_ID], verif_stop.calls


# ---------------------------------------------------------------------------
# 2) one plan's failure is one row, not a 500
# ---------------------------------------------------------------------------


def test_stop_all_isolates_failure(env, client, monkeypatch):
    """A plan that refuses to stop does not stop the others."""
    plans_dir, _db_path, conn = env
    _mark_execution_running(plans_dir, conn, EXEC_PLAN_ID)
    _mark_verification_running(plans_dir, conn, VERIF_PLAN_ID)

    exec_stop = Recorder(error=HTTPException(409, "conflict"))
    verif_stop = Recorder()
    monkeypatch.setattr(routes_execution, "stop_execution", exec_stop)
    monkeypatch.setattr(routes_verification, "stop_verification", verif_stop)

    resp = client.post("/api/system/stop_all")
    assert resp.status_code == 200, resp.text
    body = resp.json()

    results = {row["plan_id"]: row for row in body["results"]}
    assert set(results) == {EXEC_PLAN_ID, VERIF_PLAN_ID}, body

    failed = results[EXEC_PLAN_ID]
    assert failed["ok"] is False, failed
    assert failed["error"] == "conflict", failed

    # The other plan was still stopped — the failure is isolated.
    assert results[VERIF_PLAN_ID]["ok"] is True, results[VERIF_PLAN_ID]
    assert verif_stop.plan_ids == [VERIF_PLAN_ID], verif_stop.calls


def test_stop_all_reports_a_conflict_response(env, client, monkeypatch):
    """A conflict answered as a 409 response is still a failure.

    The verification routes answer a CAS conflict with a 409 response
    rather than by raising, so a dispatcher that only catches
    exceptions would report that plan as stopped — which it was not.

    Old contract: the refusal body was
    ``{"error": "conflict", "reason": "stage_mismatch"}`` — a
    per-endpoint shape with one free-text reason.
    New contract (2026-11-25, repair-07): the ONE refusal envelope
    ``{"error": {"code", "current_phase", "version"}}``, whose code is
    machine-decidable.  The row the dispatcher reports repeats that
    code, so the operator's answer says WHICH refusal it was — the old
    row said only "conflict".
    """
    plans_dir, _db_path, conn = env
    _mark_verification_running(plans_dir, conn, VERIF_PLAN_ID)

    verif_stop = Recorder(
        outcome=JSONResponse(
            status_code=409,
            content={
                "error": {
                    "code": "STATE_NOT_ALLOWED",
                    "current_phase": "verification_running",
                    "version": 1,
                },
            },
        ),
    )
    monkeypatch.setattr(routes_verification, "stop_verification", verif_stop)

    resp = client.post("/api/system/stop_all")
    assert resp.status_code == 200, resp.text
    body = resp.json()

    results = {row["plan_id"]: row for row in body["results"]}
    assert results[VERIF_PLAN_ID]["ok"] is False, body
    assert "STATE_NOT_ALLOWED" in results[VERIF_PLAN_ID]["error"], body


def test_stop_all_handles_one_plan_once(env, client, monkeypatch):
    """A plan that is somehow both kinds is stopped once, not twice.

    Old contract: the two registries were independent, so a plan could
    be listed as an execution and as a verification at the same time.
    Stopping it twice would stop a phase that has already been stopped,
    and the second stop would report a conflict for a plan that is in
    fact fine.

    New contract (2026-11-25): the roster comes from the authority's
    record — ONE routing row per plan, carrying ONE executor role — so
    a plan cannot be two kinds at the same time any more.  The
    dispatcher still guards with its ``handled`` set, and the state the
    old contract allowed (a live execution AND a verification handle
    for the same plan) still exists in the process — it just no longer
    produces a second listing.

    The facts pinned are the old ones and one more: the plan is
    stopped once, by the stop that owns its kind, and the roster that
    produced the listing names the plan once.
    """
    plans_dir, _db_path, conn = env
    _mark_execution_running(plans_dir, conn, EXEC_PLAN_ID)
    # The same plan also owns a verification handle — the state the
    # old contract allowed, and still reachable in the process.
    server._verification_state[EXEC_PLAN_ID] = {
        "role": "verification",
        "epoch": 1,
        "token": "verif-token-dual",
        "plan_dir": str(plans_dir / EXEC_PLAN_ID),
        "process": None,
    }

    exec_stop = Recorder()
    verif_stop = Recorder()
    monkeypatch.setattr(routes_execution, "stop_execution", exec_stop)
    monkeypatch.setattr(routes_verification, "stop_verification", verif_stop)

    resp = client.post("/api/system/stop_all")
    assert resp.status_code == 200, resp.text
    body = resp.json()

    assert len(body["results"]) == 1, body
    assert body["results"][0]["plan_id"] == EXEC_PLAN_ID, body
    assert exec_stop.plan_ids == [EXEC_PLAN_ID], exec_stop.calls
    assert verif_stop.calls == [], verif_stop.calls

    # And the roster itself names the plan once — the listing the
    # dispatcher walks is one row per plan, not one row per registry.
    details = routes_plans.get_active_tasks()["details"]
    assert [detail["plan_id"] for detail in details] == [EXEC_PLAN_ID], details


# ---------------------------------------------------------------------------
# 3) start_all resumes every pause checkpoint
# ---------------------------------------------------------------------------


def test_start_all_resumes_checkpoints(env, client, monkeypatch):
    """Each checkpoint of the batch is resumed by the start that matches its kind."""
    plans_dir, db_path, conn = env
    _write_checkpoint(plans_dir, EXEC_PLAN_ID, kind="execution")
    _write_checkpoint(plans_dir, VERIF_PLAN_ID, kind="verification")
    _write_batch(db_path, [EXEC_PLAN_ID, VERIF_PLAN_ID])

    exec_start = Recorder()
    verif_start = Recorder()
    monkeypatch.setattr(routes_execution, "start_execution", exec_start)
    monkeypatch.setattr(routes_verification, "start_verification", verif_start)

    resp = client.post("/api/system/start_all")
    assert resp.status_code == 200, resp.text
    body = resp.json()

    results = {row["plan_id"]: row for row in body["results"]}
    assert set(results) == {EXEC_PLAN_ID, VERIF_PLAN_ID}, body
    assert results[EXEC_PLAN_ID] == {
        "plan_id": EXEC_PLAN_ID, "type": "execution", "ok": True,
    }, body
    assert results[VERIF_PLAN_ID] == {
        "plan_id": VERIF_PLAN_ID, "type": "verification", "ok": True,
    }, body

    assert exec_start.plan_ids == [EXEC_PLAN_ID], exec_start.calls
    assert verif_start.plan_ids == [VERIF_PLAN_ID], verif_start.calls

    # The execution start is handed an explicitly empty request: the
    # checkpoint carries the project directory, and a request that named
    # one would redirect the resumed work somewhere else.
    request = exec_start.calls[0]["args"][1]
    assert isinstance(request, server.StartExecutionRequest), request
    assert request.project_dir is None, request


def test_start_all_ignores_a_checkpoint_outside_the_batch(env, client, monkeypatch):
    """A checkpoint the batch does not name is not resumed.

    A checkpoint is durable: it outlives the stop that wrote it. The
    global start belongs to the batch, not to every pause that ever
    happened — otherwise a restart wakes up plans an unrelated stop
    left days ago.
    """
    plans_dir, db_path, conn = env
    _write_checkpoint(plans_dir, EXEC_PLAN_ID, kind="execution")
    _write_checkpoint(plans_dir, VERIF_PLAN_ID, kind="verification")
    _write_batch(db_path, [EXEC_PLAN_ID])

    exec_start = Recorder()
    verif_start = Recorder()
    monkeypatch.setattr(routes_execution, "start_execution", exec_start)
    monkeypatch.setattr(routes_verification, "start_verification", verif_start)

    resp = client.post("/api/system/start_all")
    assert resp.status_code == 200, resp.text
    body = resp.json()

    results = {row["plan_id"]: row for row in body["results"]}
    assert set(results) == {EXEC_PLAN_ID}, body
    assert exec_start.plan_ids == [EXEC_PLAN_ID], exec_start.calls
    assert verif_start.calls == [], verif_start.calls


# ---------------------------------------------------------------------------
# 4) start_all picks up the orphans a hard kill leaves behind
# ---------------------------------------------------------------------------


def test_start_all_includes_recovered_verification(env, client, monkeypatch):
    """A verification whose thread is gone is started again.

    The backend was killed mid-round: the state was recovered from
    disk, so it still says "running" while nothing is running it. The
    start endpoint would answer 409 for that plan forever, so the
    global start has to name it explicitly.

    The batch filters it too: a recovered verification the batch does
    not name is not started.
    """
    plans_dir, db_path, conn = env
    plan_dir = plans_dir / ORPHAN_PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    # 2026-11-28 (VP-013): the recovered round's facts live in the
    # LEGACY registry — that is where the production recovery path
    # writes them (``_recover_verification_states``).  The handle
    # table carries handles and nothing else, so seeding it here would
    # test a shape production never produces.
    server._verification_legacy_state[ORPHAN_PLAN_ID] = {
        "verification_status": "running",
        "verification_round": 2,
        "recovered": True,
        "thread": None,
    }
    _write_batch(db_path, [ORPHAN_PLAN_ID])

    exec_start = Recorder()
    verif_start = Recorder()
    monkeypatch.setattr(routes_execution, "start_execution", exec_start)
    monkeypatch.setattr(routes_verification, "start_verification", verif_start)

    resp = client.post("/api/system/start_all")
    assert resp.status_code == 200, resp.text
    body = resp.json()

    assert body["results"] == [
        {
            "plan_id": ORPHAN_PLAN_ID, "type": "verification", "ok": True,
        },
    ], body
    assert verif_start.plan_ids == [ORPHAN_PLAN_ID], verif_start.calls
    assert exec_start.calls == [], exec_start.calls


def test_start_all_skips_a_live_verification(env, client, monkeypatch):
    """A verification that still owns a thread is not started again.

    The recovered marker is what makes a hard-killed plan resumable; a
    round that is genuinely running has a live thread and must be left
    alone, or the global start would run two rounds over one plan.
    """
    plans_dir, db_path, conn = env
    plan_dir = plans_dir / ORPHAN_PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    # The facts live in the LEGACY registry (VP-013) — the handle table
    # carries handles and nothing else.
    server._verification_legacy_state[ORPHAN_PLAN_ID] = {
        "verification_status": "running",
        "verification_round": 2,
        "recovered": True,
        "thread": object(),
    }
    _write_batch(db_path, [ORPHAN_PLAN_ID])

    verif_start = Recorder()
    monkeypatch.setattr(routes_verification, "start_verification", verif_start)

    resp = client.post("/api/system/start_all")
    assert resp.status_code == 200, resp.text
    body = resp.json()

    # The plan of the batch was not resumed — it owns a live thread —
    # and it is reported rather than dropped.
    assert [row["plan_id"] for row in body["results"]] == [ORPHAN_PLAN_ID], body
    assert body["results"][0]["ok"] is False, body
    assert verif_start.calls == [], verif_start.calls


# ---------------------------------------------------------------------------
# 5) the dispatch reaches the real routes
# ---------------------------------------------------------------------------


def test_stop_all_reaches_the_real_execution_stop(env, client):
    """The global stop really stops the plan — checkpoint and all.

    The other tests patch the stop routes, so they prove the
    *dispatch*; this one runs the real one. A plan the executor is
    working on is stopped, and the pause it leaves behind is the same
    checkpoint a single-plan stop would leave — otherwise a restart
    would lose the resume point of every plan it stopped.
    """
    plans_dir, _db_path, conn = env
    plan_dir = _mark_execution_running(plans_dir, conn, EXEC_PLAN_ID)

    resp = client.post("/api/system/stop_all")
    assert resp.status_code == 200, resp.text
    body = resp.json()

    # The stop is asynchronous: the answer says the hand-over was made,
    # and the worker writes the resume point after it confirmed the
    # termination.  So the case waits for that terminal condition before
    # it reads the plan's state.
    checkpoint = _wait_for_execution_stop(plan_dir)

    results = {row["plan_id"]: row for row in body["results"]}
    assert results[EXEC_PLAN_ID] == {
        "plan_id": EXEC_PLAN_ID, "type": "execution", "ok": True,
    }, body
    assert server._execution_state[EXEC_PLAN_ID]["status"] == "stopped"

    assert checkpoint is not None, "the global stop left no resume point"
    assert checkpoint["kind"] == "execution", checkpoint


def test_start_all_reaches_the_real_execution_start(env, client):
    """The global start really reaches the execution start.

    The plan carries a checkpoint but no tasks, so the real start
    refuses it — and the refusal is reported as a failed row rather
    than swallowed. A global start that hid the refusal would tell the
    operator a plan was resumed when it was not.
    """
    plans_dir, db_path, conn = env
    _write_checkpoint(plans_dir, EXEC_PLAN_ID, kind="execution")
    _write_batch(db_path, [EXEC_PLAN_ID])

    resp = client.post("/api/system/start_all")
    assert resp.status_code == 200, resp.text
    body = resp.json()

    results = {row["plan_id"]: row for row in body["results"]}
    assert results[EXEC_PLAN_ID]["ok"] is False, body
    assert "Tasks not found" in results[EXEC_PLAN_ID]["error"], body


# ---------------------------------------------------------------------------
# 6) no batch is an empty answer
# ---------------------------------------------------------------------------


def test_start_all_empty(env, client):
    """No batch on record: an empty list, not an error."""
    resp = client.post("/api/system/start_all")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "results": [],
        "batch": None,
        "detail": "no stop_all batch on record",
    }, resp.text


def test_stop_all_empty(env, client):
    """Nothing running: an empty list, not an error."""
    resp = client.post("/api/system/stop_all")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"results": []}, resp.text


def test_stop_all_records_the_batch_it_stopped(env, client, monkeypatch):
    """The stop writes down the plans it stopped, for the start to use."""
    plans_dir, db_path, conn = env
    _mark_execution_running(plans_dir, conn, EXEC_PLAN_ID)
    _mark_verification_running(plans_dir, conn, VERIF_PLAN_ID)

    monkeypatch.setattr(routes_execution, "stop_execution", Recorder())
    monkeypatch.setattr(routes_verification, "stop_verification", Recorder())

    resp = client.post("/api/system/stop_all")
    assert resp.status_code == 200, resp.text

    batch = json.loads((db_path.parent / BATCH_FILENAME).read_text())
    assert batch["version"] == 1, batch
    assert set(batch["plan_ids"]) == {EXEC_PLAN_ID, VERIF_PLAN_ID}, batch
