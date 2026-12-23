"""A verification round the server took down with it is INTERRUPTED, not crashed.

Background
----------
2026-12-23, the content-hub plan (``20261221-content-hub-1.-RESTf``).
Verification round 3/4 was running; the operator restarted the backend
on :8000, so the server was SIGTERM'd while the round's worker was
alive.  What the plan was left with:

* ``plans/20261221-content-hub-1.-RESTf/pause_state.json`` said
  ``{"kind": "verification", "reason": "server_shutdown",
  "verification_round": 3, "paused_at": "2026-12-23T04:53:25.935922Z"}``
  — a FRESH checkpoint: the round started at ``04:17:35Z``;
* the ``plan_verification`` row said ``verification_status='failed'``,
  ``verification_stop_reason='post_repair_verification_crashed'`` — a
  CRASH terminal, written by the writer that was racing the shutdown;
* the next server wrote **no** ``Recovered verification runtime state``
  line at all: the startup scan had seen nothing.

Two defects, one incident.

**Defect A — the startup recovery never ran.**  The scan read the
plan's own row through ``_load_verification_runtime_state``, and that
reader answers ``None`` for every plan whose ``runtime_state`` column
is NULL.  Nothing on the normal verification path writes that column
(only the quota park does), so in production it is NULL for **every**
plan — and the scan skipped every plan.  Both recoveries it carries
(the 2026-10-29 shutdown requeue and the 2026-11-13 "failed" + fresh
checkpoint recovery) had never run once in production.

**Defect B — the interruption was written as a crash.**  The worker
died with the server, the parent read the non-zero exit as "failed",
and the crash verdict landed on a round that had merely been put down.

What these tests pin
--------------------
* the startup recovery reads the plan's own **row** (a real SQLite row
  with ``runtime_state IS NULL``) and requeues the plan, taking the
  erroneous crash terminal with it;
* the negative controls — a stale checkpoint, a ``user_requested``
  stop, an ``execution`` checkpoint and no checkpoint at all leave the
  plan exactly where it was;
* a plan whose row says ``running`` but which carries no runtime state
  is still NOT loaded into memory (the conservative half of the fix);
* a worker killed by the server's shutdown is classified as
  INTERRUPTED, and a worker that died on its own is still ``failed``;
* the in-process post-repair callback writes no crash verdict while the
  server is shutting down, and still writes it for a real crash;
* ``server._begin_shutdown`` leaves the verification side the same
  evidence the execution side has had since 2026-09-23.

Everything here goes through the REAL persistence layer: a real SQLite
file (``VerificationRepository`` + the state-machine schema), a real
``pause_state.json``, and the real recovery scan.  The only thing that
is stubbed is the child PROCESS, because the question is what the
parent does with the exit status it is handed.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional
from unittest.mock import MagicMock

import pytest

import server as server_mod
import verification_loop
from pause_state import PAUSE_CHECKPOINT_FILENAME, write_pause_checkpoint
from plan_state import PlanState
from routes import verification as routes_verification
from shutdown_checkpoint import SHUTDOWN_STOP_REASON


PLAN_ID = "20261221-content-hub-1.-RESTf"

#: The round the plan had reached when the server went down.
ROUND_N = 3

#: The crash terminal the racing writer stamped on the round.
CRASH_REASON = "post_repair_verification_crashed"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _naive_local(moment: datetime) -> str:
    """``moment`` (aware) spelled the way the row spells its start stamp."""
    return moment.astimezone().replace(tzinfo=None).isoformat()


def _stamps(*, fresh: bool) -> tuple[str, str]:
    """``(started_at, paused_at)`` for a run and the checkpoint that ended it.

    ``fresh=True`` is a checkpoint written *during* the run (the server
    went down under it); ``fresh=False`` is a checkpoint left over from
    an earlier run of the same plan, which says nothing about this one.
    """
    paused = datetime.now(timezone.utc)
    started = paused - timedelta(minutes=1) if fresh else paused + timedelta(minutes=1)
    return _naive_local(started), paused.isoformat()


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A plan tree and a state database that belong to THIS test.

    The database is a real SQLite file, redirected through the one
    resolver (``PDT_STATE_DB_PATH``) so that the server, the plan state
    and the repository all read the same one.  Nothing here touches the
    operator's own database.
    """
    plans_root = tmp_path / "plans"
    plans_root.mkdir()
    db_path = tmp_path / "state.db"
    plan_dir = plans_root / PLAN_ID
    plan_dir.mkdir()
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(db_path))
    monkeypatch.setattr(server_mod, "PLANS_DIR", plans_root)
    monkeypatch.setattr(server_mod, "_plan_dir", lambda pid: plans_root / pid)
    monkeypatch.setattr(server_mod, "_verification_state", {})
    monkeypatch.setattr(server_mod, "_verification_legacy_state", {})
    server_mod._reset_shutdown_flag()
    yield {
        "plans_root": plans_root,
        "db_path": db_path,
        "plan_dir": plan_dir,
    }
    server_mod._reset_shutdown_flag()


def _seed_row(
    db_path: Path,
    plan_id: str,
    status: str,
    *,
    started_at: str,
    stop_reason: Optional[str] = None,
    runtime_state: Any = None,
) -> None:
    """A ``plan_verification`` row, written through the real repository.

    ``runtime_state`` defaults to ``None`` — which is what the column
    holds for EVERY plan in production, because nothing on the normal
    verification path writes it.
    """
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.routing_repository import RoutingRepository
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    conn = open_db(str(db_path))
    try:
        migrate(conn)
        if RoutingRepository(conn).current(plan_id) is None:
            RoutingRepository(conn).insert(plan_id, "verification_running")
        VerificationRepository(conn).insert(
            plan_id,
            status,
            round=ROUND_N,
            max_rounds=5,
            verification_stop_reason=stop_reason,
            runtime_state=runtime_state,
            results={"status": status, "recorded_by": "_persist_verification_terminal"},
            started_at=started_at,
        )
    finally:
        conn.close()


def _row(db_path: Path, plan_id: str) -> Dict[str, Any]:
    """The plan's own ``plan_verification`` row, as the database sees it."""
    from state_machine.db.connection import open as open_db
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    conn = open_db(str(db_path))
    try:
        row = VerificationRepository(conn).current(plan_id)
    finally:
        conn.close()
    assert row is not None, "the plan's verification row must still be there"
    return row


def _write_checkpoint(
    plan_dir: Path,
    *,
    kind: str = "verification",
    reason: str = SHUTDOWN_STOP_REASON,
    paused_at: str,
) -> Dict[str, Any]:
    """Write the checkpoint the shutdown path would have written.

    It goes through the public writer -- which owns the schema version --
    and then rewrites the one field the test needs to pin.
    """
    plan_dir.mkdir(parents=True, exist_ok=True)
    document = dict(
        write_pause_checkpoint(plan_dir, kind=kind, reason=reason)
    )
    document["paused_at"] = paused_at
    (plan_dir / PAUSE_CHECKPOINT_FILENAME).write_text(
        json.dumps(document), encoding="utf-8"
    )
    return document


def _stub_the_worker(monkeypatch, exit_code: int) -> None:
    """Make the round's child process and the bookkeeping around it harmless.

    The round's own steps are NOT stubbed — only the things around them
    (the child process, the fact pump, the database).  What the parent
    DOES with the exit status is what is under test.
    """
    handle = MagicMock()
    handle.pid = 4242

    monkeypatch.setattr(
        routes_verification, "spawn_verification_worker",
        lambda *a, **k: handle,
    )
    monkeypatch.setattr(
        routes_verification, "wait_verification_worker",
        lambda handle, budget_seconds=None: exit_code,
    )
    monkeypatch.setattr(
        routes_verification, "pump_verification_facts",
        lambda plan_id, directory, after_seq=0: (3, 7, {"report": {"ok": True}}),
    )
    monkeypatch.setattr(
        routes_verification, "_release_worker_sandbox", lambda handle: None,
    )

    import executor_runtime

    monkeypatch.setattr(executor_runtime, "wait_and_record", lambda handle: None)
    monkeypatch.setattr(server_mod, "_claim_verification_round", lambda plan_id: None)
    monkeypatch.setattr(server_mod, "_release_verification_round", lambda plan_id: None)
    monkeypatch.setattr(server_mod, "_clear_verification_handle", lambda plan_id: None)


def _terminal_reasons(terminal: MagicMock) -> list[str]:
    """The stop reasons a terminal recorder was handed."""
    return [
        call.args[2] for call in terminal.call_args_list if len(call.args) > 2
    ]


# ---------------------------------------------------------------------------
# 1. Defect A — the startup recovery reads the plan's OWN row
# ---------------------------------------------------------------------------


def test_a_fresh_checkpoint_requeues_a_plan_whose_row_has_no_runtime_state(
    env,
):
    """The crash terminal the racing writer left is taken back.

    This is the content-hub shape exactly: the row says ``failed`` with
    ``post_repair_verification_crashed``, its ``runtime_state`` column is
    NULL (every plan's is), and the checkpoint on disk is fresh.

    Before the fix the scan never even looked at the plan: it read the
    row through a reader that answers ``None`` for a NULL
    ``runtime_state``, so the plan kept the crash terminal for ever.
    """
    started_at, paused_at = _stamps(fresh=True)
    _seed_row(
        env["db_path"], PLAN_ID, "failed",
        started_at=started_at, stop_reason=CRASH_REASON,
    )
    _write_checkpoint(env["plan_dir"], paused_at=paused_at)

    server_mod._recover_verification_states(env["plans_root"])

    assert PlanState(env["plan_dir"]).get_current_phase() == "queued", (
        "the plan the server took down with it goes back to the queue"
    )
    assert _row(env["db_path"], PLAN_ID)["verification_status"] == "pending", (
        "the erroneous crash terminal has to go WITH the requeue — a row "
        "that still says 'failed' is what the next boot re-matches, so the "
        "plan would be requeued again and again, for ever"
    )
    assert _row(env["db_path"], PLAN_ID)["verification_stop_reason"] is None


def test_the_recovery_reads_the_row_through_a_reader_that_does_not_need_the_runtime_state(
    env,
):
    """The reader the scan falls back to answers for a NULL runtime_state.

    The gate belongs to the RUNTIME STATE reader ("is there an in-memory
    round to rebuild?"), not to the row.  This pins the two apart.
    """
    started_at, _paused_at = _stamps(fresh=True)
    _seed_row(
        env["db_path"], PLAN_ID, "running", started_at=started_at,
    )

    assert server_mod._load_verification_runtime_state(PLAN_ID) is None, (
        "the runtime-state reader keeps its gate — a plan with no runtime "
        "state has no in-memory round to rebuild"
    )
    facts = verification_loop._load_verification_row_state(PLAN_ID)
    assert facts is not None, (
        "the row reader must answer for a row whose runtime_state is NULL — "
        "that is the whole fix"
    )
    assert facts["verification_status"] == "running"
    assert facts["started_at"] == started_at


def test_a_running_plan_with_a_fresh_checkpoint_is_recovered_with_the_shutdown_marker(
    env,
):
    """A ``running`` round the shutdown interrupted is rebuilt and marked.

    The marker says "this round was resumed after the server went down",
    which is not the same thing as "this round was recovered from disk
    because it crashed".
    """
    started_at, paused_at = _stamps(fresh=True)
    _seed_row(env["db_path"], PLAN_ID, "running", started_at=started_at)
    _write_checkpoint(env["plan_dir"], paused_at=paused_at)

    server_mod._recover_verification_states(env["plans_root"])

    registry = server_mod._verification_legacy_state
    assert PLAN_ID in registry, (
        "a running round the shutdown interrupted is still recovered — the "
        "plan's round is not lost"
    )
    assert registry[PLAN_ID].get("resumed_from_shutdown") is True
    assert registry[PLAN_ID]["verification_round"] == ROUND_N


def test_a_running_plan_without_a_checkpoint_is_not_loaded_into_memory(env):
    """The conservative half of the fix: a plan with no runtime state and
    no shutdown evidence keeps the behaviour it always had.

    There are plans in the field whose row says ``running`` while their
    phase says ``executing`` — a stale row, not a live round.  Loading
    one into memory because of this fix would make the API report a live
    verification for a plan that is executing.
    """
    started_at, _paused_at = _stamps(fresh=True)
    _seed_row(env["db_path"], PLAN_ID, "running", started_at=started_at)

    server_mod._recover_verification_states(env["plans_root"])

    assert PLAN_ID not in server_mod._verification_legacy_state, (
        "a plan with no runtime state and no shutdown checkpoint must not "
        "be loaded into memory — the recovery scan has never done that, "
        "and this fix must not start"
    )


def test_a_stale_checkpoint_leaves_the_plan_alone(env):
    """A checkpoint from an earlier run says nothing about this one."""
    started_at, paused_at = _stamps(fresh=False)
    _seed_row(
        env["db_path"], PLAN_ID, "failed",
        started_at=started_at, stop_reason=CRASH_REASON,
    )
    _write_checkpoint(env["plan_dir"], paused_at=paused_at)

    server_mod._recover_verification_states(env["plans_root"])

    assert PlanState(env["plan_dir"]).get_current_phase() == "verification_running"
    assert _row(env["db_path"], PLAN_ID)["verification_status"] == "failed"


def test_a_user_requested_stop_leaves_the_plan_alone(env):
    """Somebody pressed stop — that is not the server going down."""
    started_at, paused_at = _stamps(fresh=True)
    _seed_row(
        env["db_path"], PLAN_ID, "failed",
        started_at=started_at, stop_reason=CRASH_REASON,
    )
    _write_checkpoint(env["plan_dir"], reason="user_requested", paused_at=paused_at)

    server_mod._recover_verification_states(env["plans_root"])

    assert PlanState(env["plan_dir"]).get_current_phase() == "verification_running"
    assert _row(env["db_path"], PLAN_ID)["verification_status"] == "failed"


def test_an_execution_checkpoint_leaves_the_plan_alone(env):
    """A checkpoint about the execution side must not wash a verification."""
    started_at, paused_at = _stamps(fresh=True)
    _seed_row(
        env["db_path"], PLAN_ID, "failed",
        started_at=started_at, stop_reason=CRASH_REASON,
    )
    _write_checkpoint(env["plan_dir"], kind="execution", paused_at=paused_at)

    server_mod._recover_verification_states(env["plans_root"])

    assert PlanState(env["plan_dir"]).get_current_phase() == "verification_running"
    assert _row(env["db_path"], PLAN_ID)["verification_status"] == "failed"


def test_a_plan_without_a_checkpoint_leaves_the_plan_alone(env):
    """No checkpoint means the work died: the verdict stands."""
    started_at, _paused_at = _stamps(fresh=True)
    _seed_row(
        env["db_path"], PLAN_ID, "failed",
        started_at=started_at, stop_reason=CRASH_REASON,
    )

    server_mod._recover_verification_states(env["plans_root"])

    assert PlanState(env["plan_dir"]).get_current_phase() == "verification_running"
    assert _row(env["db_path"], PLAN_ID)["verification_status"] == "failed"


# ---------------------------------------------------------------------------
# 2. Defect B — the worker exit is classified by the shutdown
# ---------------------------------------------------------------------------


def test_a_worker_killed_by_the_shutdown_is_interrupted_not_failed(env, monkeypatch):
    """The exit the shutdown caused is an INTERRUPTION.

    The child died with the server; the round said nothing about the
    product, and the crash verdict the caller writes for a failed round
    is a terminal answer about a round that was merely put down.
    """
    _stub_the_worker(monkeypatch, exit_code=-15)
    server_mod._verification_legacy_state[PLAN_ID] = {
        "verification_status": "running",
        "verification_round": ROUND_N,
    }
    server_mod._begin_shutdown()

    outcome = routes_verification.run_verification_round_in_child(
        PLAN_ID, env["plan_dir"], env["plans_root"],
        round_number=ROUND_N, token="tok", epoch=3,
    )

    assert outcome["status"] == "interrupted_by_shutdown", (
        "a worker the server's own shutdown killed was interrupted, not "
        f"failed; got {outcome['status']!r}"
    )


def test_a_worker_that_died_on_its_own_is_still_failed(env, monkeypatch):
    """The negative control: a real crash is still a crash.

    Nothing about the server's shutdown is true here — the flag is down
    and no plan is in flight — so the exit must be read as the crash it
    is.
    """
    _stub_the_worker(monkeypatch, exit_code=-15)

    outcome = routes_verification.run_verification_round_in_child(
        PLAN_ID, env["plan_dir"], env["plans_root"],
        round_number=ROUND_N, token="tok", epoch=3,
    )

    assert outcome["status"] == "failed", (
        "a worker that died on its own is a failed round; got "
        f"{outcome['status']!r}"
    )


def test_the_dispatch_raises_the_interruption_signal_not_a_crash(env, monkeypatch):
    """The parent must not turn the shutdown interruption into a RuntimeError.

    The ``RuntimeError`` the ``failed`` status produces is what the
    post-repair callback catches and answers with
    ``post_repair_verification_crashed``.
    """
    monkeypatch.setattr(
        routes_verification,
        "run_verification_round_in_child",
        lambda *a, **k: {
            "status": "interrupted_by_shutdown",
            "report": None,
            "exit_code": -15,
        },
    )
    monkeypatch.setattr(verification_loop, "_open_round_phase", lambda *a, **k: None)

    with pytest.raises(verification_loop.VerificationInterruptedByShutdown):
        verification_loop._dispatch_round_in_child(
            PLAN_ID, env["plan_dir"], MagicMock(), ROUND_N,
            resume=False, force=False, project_dir=None,
            tool_type=None, round_token="tok",
        )


# ---------------------------------------------------------------------------
# 3. Defect B — the in-process post-repair callback
# ---------------------------------------------------------------------------


def _post_repair_callback(env, monkeypatch, boom: Exception) -> MagicMock:
    """Drive the production post-repair callback with ``boom`` raised.

    The callback is the production entry
    (:func:`verification_loop._make_repair_on_complete`); only the round
    DISPATCH is replaced, by the failure the test injects.
    """
    terminal = MagicMock()
    monkeypatch.setattr(server_mod, "_record_verification_terminal", terminal)

    def _raise(*args, **kwargs):
        raise boom

    monkeypatch.setattr(verification_loop, "_dispatch_verification_round", _raise)

    callback = verification_loop._make_repair_on_complete(
        PLAN_ID, env["plans_root"],
    )
    callback(0)
    return terminal


def test_the_post_repair_callback_writes_no_crash_verdict_during_a_shutdown(
    env, monkeypatch,
):
    """The server is going down: the round is interrupted, not crashed.

    The crash verdict is a terminal answer about the product, and this
    round never said anything about the product.
    """
    server_mod._verification_legacy_state[PLAN_ID] = {
        "verification_status": "running",
        "verification_round": ROUND_N,
    }
    server_mod._begin_shutdown()

    terminal = _post_repair_callback(
        env, monkeypatch, RuntimeError("the worker died with the server"),
    )

    assert CRASH_REASON not in _terminal_reasons(terminal), (
        "a round the server's own shutdown ended must not get a crash "
        f"verdict (reasons={_terminal_reasons(terminal)!r})"
    )


def test_the_post_repair_callback_still_writes_the_crash_verdict_for_a_real_crash(
    env, monkeypatch,
):
    """The negative control: a real crash keeps its own terminal.

    Nothing about the shutdown is true here, so the behaviour must be
    exactly what it was before the fix.
    """
    terminal = _post_repair_callback(
        env, monkeypatch, RuntimeError("the judgment call blew up"),
    )

    assert CRASH_REASON in _terminal_reasons(terminal), (
        "a genuine crash must still write its own terminal verdict "
        f"(reasons={_terminal_reasons(terminal)!r})"
    )


def test_a_shutdown_that_took_other_plans_down_does_not_excuse_this_crash(
    env, monkeypatch,
):
    """The shutdown evidence is about THIS plan, not about the process.

    The server's shutdown flag is process-level, so it says "this
    server is going away" — not "this plan was among the work it took
    down".  A round that really crashed while some OTHER plan's
    shutdown was tearing down is still a crash, and the guard may only
    excuse a shutdown it can prove for the plan it is judging.
    """
    server_mod._begin_shutdown()

    terminal = _post_repair_callback(
        env, monkeypatch, RuntimeError("the judgment call blew up"),
    )

    assert CRASH_REASON in _terminal_reasons(terminal), (
        "a crash of a plan the shutdown never touched must keep its own "
        "terminal verdict — the process-level flag is not evidence about "
        f"this plan (reasons={_terminal_reasons(terminal)!r})"
    )


def test_an_operator_stop_writes_no_crash_verdict(env, monkeypatch):
    """The operator's stop is an interruption too.

    The arm that used to write the crash verdict caught the
    cancellation signal as well, because it caught every exception.
    """
    terminal = _post_repair_callback(
        env, monkeypatch,
        verification_loop.VerificationCancelled(PLAN_ID, "the operator stopped it"),
    )

    assert CRASH_REASON not in _terminal_reasons(terminal), (
        "a round the operator stopped must not get a crash verdict "
        f"(reasons={_terminal_reasons(terminal)!r})"
    )


# ---------------------------------------------------------------------------
# 4. The content-hub shape, end to end
# ---------------------------------------------------------------------------


def test_the_content_hub_shape_leaves_no_crash_terminal(env, monkeypatch):
    """Checkpoint first, crash writer second — and no crash terminal.

    This is the incident's own order:

    * the round is in flight (the row says ``running``, round 3, started
      at ``T0``);
    * the server is SIGTERM'd and the shutdown writes the checkpoint
      (``paused_at`` is not older than ``T0``);
    * the writer that was racing the shutdown writes the crash verdict.

    The plan must not end up carrying that verdict — and the next boot
    must find the plan waiting in the queue instead of failed.
    """
    started_at, paused_at = _stamps(fresh=True)
    _seed_row(
        env["db_path"], PLAN_ID, "running", started_at=started_at,
    )
    _write_checkpoint(env["plan_dir"], paused_at=paused_at)
    server_mod._verification_legacy_state[PLAN_ID] = {
        "verification_status": "running",
        "verification_round": ROUND_N,
    }
    server_mod._begin_shutdown()

    # The writer that was racing the shutdown.  The production terminal
    # writer, against the real database.
    server_mod._record_verification_terminal(PLAN_ID, "failed", CRASH_REASON)

    assert _row(env["db_path"], PLAN_ID)["verification_status"] != "failed", (
        "a round the server took down with it must not carry a crash "
        "terminal"
    )

    # The next boot.
    server_mod._verification_legacy_state.clear()
    server_mod._reset_shutdown_flag()
    server_mod._recover_verification_states(env["plans_root"])

    assert PlanState(env["plan_dir"]).get_current_phase() == "queued"
    assert _row(env["db_path"], PLAN_ID)["verification_status"] != "failed", (
        "the plan must not carry a crash terminal after the restart"
    )


def test_the_content_hub_shape_end_to_end_through_the_callback(env, monkeypatch):
    """The incident's own order, driven through the production callback.

    The incident was not a bare terminal write — it was the post-repair
    callback, waiting on a round that was in flight when the server was
    SIGTERM'd.  The order was:

    * the callback starts the round (the row's start stamp moves to
      the round it just opened);
    * the server goes down and the shutdown's checkpoint pass stamps
      the plan — the checkpoint is written AFTER the round started, so
      it is FRESH about the round that was in flight;
    * the worker dies with the server, and the writer that was racing
      the shutdown tries to write the crash verdict.

    The plan must not end up carrying that verdict, and the next boot
    must find it waiting in the queue.
    """
    started_at, _paused_at = _stamps(fresh=True)
    _seed_row(
        env["db_path"], PLAN_ID, "running", started_at=started_at,
    )
    server_mod._verification_legacy_state[PLAN_ID] = {
        "verification_status": "running",
        "verification_round": ROUND_N,
    }
    server_mod._begin_shutdown()

    def _the_worker_died_with_the_server(*args, **kwargs):
        # The shutdown's checkpoint pass runs while the round is in
        # flight — the checkpoint is stamped now, so it is fresh about
        # the round the callback just opened.
        _write_checkpoint(
            env["plan_dir"],
            paused_at=datetime.now(timezone.utc).isoformat(),
        )
        raise verification_loop.VerificationInterruptedByShutdown(
            PLAN_ID, "the worker died with the server",
        )

    terminal = MagicMock()
    monkeypatch.setattr(server_mod, "_record_verification_terminal", terminal)
    monkeypatch.setattr(
        verification_loop, "_dispatch_verification_round",
        _the_worker_died_with_the_server,
    )

    callback = verification_loop._make_repair_on_complete(
        PLAN_ID, env["plans_root"],
    )
    callback(0)

    assert CRASH_REASON not in _terminal_reasons(terminal), (
        "the round the server took down with it must not get a crash "
        f"verdict (reasons={_terminal_reasons(terminal)!r})"
    )

    # The next boot.
    server_mod._verification_legacy_state.clear()
    server_mod._reset_shutdown_flag()
    server_mod._recover_verification_states(env["plans_root"])

    assert PlanState(env["plan_dir"]).get_current_phase() == "queued", (
        "the plan the server took down with it goes back to the queue"
    )
    assert _row(env["db_path"], PLAN_ID)["verification_status"] != "failed", (
        "the plan must not carry a crash terminal after the restart"
    )


def test_the_content_hub_shape_without_a_shutdown_keeps_the_crash_terminal(env):
    """The negative control: with no shutdown to prove, the verdict stands.

    The guard is one-sided on purpose — it may only excuse a shutdown
    it can prove.  A round that really crashed keeps its verdict, and a
    plan with no checkpoint and no shutdown is exactly that.
    """
    started_at, _paused_at = _stamps(fresh=True)
    _seed_row(
        env["db_path"], PLAN_ID, "running", started_at=started_at,
    )

    server_mod._record_verification_terminal(PLAN_ID, "failed", CRASH_REASON)

    assert _row(env["db_path"], PLAN_ID)["verification_status"] == "failed", (
        "without a checkpoint and without a shutdown there is no proof of "
        "an interruption, so the crash verdict stands"
    )


# ---------------------------------------------------------------------------
# 5. The shutdown leaves the verification side the evidence
# ---------------------------------------------------------------------------


def test_begin_shutdown_marks_the_in_flight_verification_round(env):
    """The verification side gets the mark the execution side has.

    Without it, the writer that judges the dead worker cannot tell the
    server's own kill from a crash.
    """
    server_mod._verification_legacy_state[PLAN_ID] = {
        "verification_status": "running",
        "verification_round": ROUND_N,
    }
    server_mod._verification_legacy_state["other-plan"] = {
        "verification_status": "pending",
    }

    server_mod._begin_shutdown()

    assert server_mod._verification_shutdown_interrupted(PLAN_ID) is True
    assert server_mod._verification_shutdown_interrupted("other-plan") is False


def test_the_mark_only_counts_while_the_server_is_going_down(env):
    """The mark is one half of the answer; the flag is the other half.

    A flag left over from another shutdown must not excuse a crash that
    happens later.
    """
    server_mod._verification_legacy_state[PLAN_ID] = {
        "verification_status": "running",
    }
    server_mod._begin_shutdown()
    server_mod._reset_shutdown_flag()

    assert server_mod._verification_shutdown_interrupted(PLAN_ID) is False
