"""A restart must leave a plan's state as if there had been no restart.

**The failure this file exists to prevent** (2026-12-27).  The backend
was restarted twice while a verification round was in flight, and both
times the round that was in flight simply stopped:

* 00:47 — the server went down under the round.  The restart found no
  trace of it: the plan sat there, and an operator had to promote it by
  hand at 02:27 (an hour and forty minutes of a round that was neither
  running nor queued);
* 03:23 — the same thing again.  This time the round was recovered,
  but it was never picked up: the watchdog held its "recovered" entry
  for an hour ("stale hold — no VP in flight but thread alive", every
  30 seconds), and then the divergence sweep and the terminal writer
  spun on it for another seventeen minutes, every 30 seconds, writing a
  verdict that was refused every time;
* 11:06 — the same shutdown, and this time the scheduler admitted four
  plans within a second of the startup.  That is what "as if there had
  been no restart" looks like.

The chain is: the shutdown writes a checkpoint → the restart's scan
finds the plan → the plan is requeued → the scheduler admits it → the
round runs again.  Three links of it were broken, and this file pins the
three that are visible from here:

* **the checkpoint hid the verification.**  There is one checkpoint file
  per plan and it carries a single ``kind``.  A plan whose shutdown
  took down an execution *and* a verification round has room for one
  of them there — and the sweep used to write the first and skip the
  second, so the verification's own recovery was blind.  The file now
  lists the kinds it covers.
* **the watchdog held the recovered round for an hour.**  A recovered
  entry is a ghost: the process that ran the round is gone, and it says
  "running" only because the row it was rebuilt from says so.  The
  optimistic default ("a missing thread object must not be treated as
  dead") said "alive" about a round nobody was running, and the
  post-execution branch held the plan for the whole hard cap.  The
  judgement is now made for the round the **shutdown** took down —
  and only for that one.
* **the divergence sweep converged the plan every thirty seconds.**  A
  plan that is waiting in the queue has no verdict to converge: the
  write is refused by the shutdown evidence that queued it, the refusal
  requeues it again, and the loop repeats for as long as the plan sits
  there.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

import server as _server_mod
import verification_loop as _verification_loop
from pause_state import PAUSE_CHECKPOINT_FILENAME, write_pause_checkpoint
from plan_state import PlanState
from shutdown_checkpoint import (
    SHUTDOWN_STOP_REASON,
    is_shutdown_interrupted,
    reset_shutdown_checkpoint_state,
    write_shutdown_checkpoints,
)


PLAN_ID = "verify-transparent-restart"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _naive_local(moment: datetime) -> str:
    """``moment`` (aware) spelled the way the runtime state spells it."""
    return moment.astimezone().replace(tzinfo=None).isoformat()


def _stamps(*, fresh: bool) -> tuple[str, str]:
    """``(started_at, paused_at)`` for a run and the checkpoint that ended it."""
    paused = datetime.now(timezone.utc)
    started = (
        paused - timedelta(minutes=1) if fresh else paused + timedelta(minutes=1)
    )
    return _naive_local(started), paused.isoformat()


def _plan_dir_for(root, *plan_ids):
    for plan_id in plan_ids:
        (root / plan_id).mkdir(parents=True, exist_ok=True)
    return lambda plan_id: root / plan_id


def _no_interruption(plan_id, plan_dir):
    return [], []


def _seed_plan(plans_dir, plan_id: str, phase: str):
    plan_dir = plans_dir / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    PlanState(plan_dir).force_set_phase(phase)
    return plan_dir


def _runtime_state(status: str, started_at: str, *, round_no: int = 3) -> dict:
    """What ``_load_verification_runtime_state`` answers for this plan."""
    return {
        "verification_status": status,
        "verification_round": round_no,
        "verification_max_rounds": 5,
        "results": {},
        "started_at": started_at,
        "updated_at": started_at,
    }


@pytest.fixture()
def recover(monkeypatch):
    """Run the startup scan over a plans directory, in isolation."""
    legacy: dict = {}
    handles: dict = {}
    monkeypatch.setattr(_server_mod, "_verification_legacy_state", legacy)
    monkeypatch.setattr(_server_mod, "_verification_state", handles)

    def _run(plans_dir, plan_id=None, runtime=None, runtimes=None) -> dict:
        table = dict(runtimes or {})
        if plan_id is not None:
            table[plan_id] = runtime
        monkeypatch.setattr(
            _server_mod,
            "_load_verification_runtime_state",
            lambda asked: table.get(asked),
        )
        _server_mod._recover_verification_states(plans_dir)
        return legacy

    return _run


@pytest.fixture(autouse=True)
def _isolate_written_plan_ids():
    reset_shutdown_checkpoint_state()
    yield
    reset_shutdown_checkpoint_state()


# ---------------------------------------------------------------------------
# The checkpoint covers every kind the shutdown took down
# ---------------------------------------------------------------------------


def test_a_plan_with_an_execution_and_a_verification_in_flight_is_covered(
    tmp_path,
):
    """One file, one ``kind`` field — and a plan that had both.

    The sweep used to write the first kind it came to and skip the
    second, so the kind the file did not name was invisible to its own
    recovery.  The file now lists every kind it covers.
    """
    plan_dir = tmp_path / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)

    result = write_shutdown_checkpoints(
        {PLAN_ID: {"status": "running", "project_dir": "/w/app"}},
        {PLAN_ID: {"verification_status": "running", "verification_round": 4}},
        plan_dir_for=_plan_dir_for(tmp_path, PLAN_ID),
        interruption_for=_no_interruption,
    )

    assert result["written"] == [PLAN_ID]
    from pause_state import read_pause_checkpoint

    checkpoint = read_pause_checkpoint(plan_dir)
    assert checkpoint is not None
    assert checkpoint["kind"] == "execution"
    assert sorted(checkpoint["kinds"]) == ["execution", "verification"]
    # The execution's facts are still the file's facts.
    assert checkpoint["project_dir"] == "/w/app"
    # And the verification's are not lost.
    assert checkpoint["verification_round"] == 4


def test_the_predicate_recognises_the_verification_of_a_two_kind_checkpoint(
    tmp_path,
):
    """The verification's recovery is not blind any more.

    The predicate asks "did the server go down under a **verification**
    of this plan?" — and the file now says which kinds it covers.
    """
    plan_dir = tmp_path / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    write_shutdown_checkpoints(
        {PLAN_ID: {"status": "running", "project_dir": "/w/app"}},
        {PLAN_ID: {"verification_status": "running", "verification_round": 4}},
        plan_dir_for=_plan_dir_for(tmp_path, PLAN_ID),
        interruption_for=_no_interruption,
    )

    paused = datetime.now(timezone.utc)
    started_at = _naive_local(paused - timedelta(minutes=1))

    assert is_shutdown_interrupted(
        plan_dir, kind="verification", run_started_at=started_at,
    ) is True


def test_a_checkpoint_of_one_kind_is_not_claimed_to_cover_another(tmp_path):
    """The list is not a licence to wash one kind with another.

    A verification-only checkpoint still says "execution: no".
    """
    plan_dir = tmp_path / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    write_pause_checkpoint(plan_dir, kind="verification", reason=SHUTDOWN_STOP_REASON)

    paused = datetime.now(timezone.utc)
    started_at = _naive_local(paused - timedelta(minutes=1))

    assert is_shutdown_interrupted(
        plan_dir, kind="execution", run_started_at=started_at,
    ) is False


# ---------------------------------------------------------------------------
# The restart finds the plan and puts it back in the queue
# ---------------------------------------------------------------------------


def test_the_restart_finds_a_plan_whose_checkpoint_is_an_execution_one(
    tmp_path, recover
):
    """The plan's evidence is an execution checkpoint that also covers
    the verification — and the plan is recovered and requeued.

    This is the 00:47 case: the round was in flight, an execution was
    in flight too, and the plan was invisible to the recovery until an
    operator promoted it by hand.
    """
    plans_dir = tmp_path / "plans"
    plan_dir = _seed_plan(plans_dir, PLAN_ID, "verification_running")
    started_at, paused_at = _stamps(fresh=True)

    # The checkpoint the shutdown path writes for a plan that had both
    # an execution and a verification in flight.
    write_shutdown_checkpoints(
        {PLAN_ID: {"status": "running", "project_dir": "/w/app"}},
        {PLAN_ID: {"verification_status": "running", "verification_round": 4}},
        plan_dir_for=lambda plan_id: plans_dir / plan_id,
        interruption_for=_no_interruption,
    )
    document = json.loads(
        (plan_dir / PAUSE_CHECKPOINT_FILENAME).read_text(encoding="utf-8")
    )
    document["paused_at"] = paused_at
    (plan_dir / PAUSE_CHECKPOINT_FILENAME).write_text(
        json.dumps(document), encoding="utf-8"
    )

    registry = recover(plans_dir, PLAN_ID, _runtime_state("running", started_at))

    assert PLAN_ID in registry, "the interrupted round is recovered"
    assert PlanState(plan_dir).get_current_phase() == "queued"


def test_a_plan_whose_execution_was_in_flight_keeps_its_phase(
    tmp_path, recover
):
    """The verification recovery does not touch a phase the execution side owns.

    A plan has ONE phase.  An execution started while its verification
    round was in flight — the base-drift repair task is exactly that —
    moves the phase to ``executing``, and the verification recovery
    leaves that phase alone: the **execution** side owns it
    (``routes.execution._recover_execution_states`` parks an interrupted
    run as ``queued``, the phase the scheduler waits on), and two lists
    requeueing the same plan would start it twice.

    What the verification recovery still does is keep the **round**: the
    plan is recovered into memory, so the round it had reached is not
    thrown away.
    """
    plans_dir = tmp_path / "plans"
    plan_dir = _seed_plan(plans_dir, PLAN_ID, "executing")
    started_at, paused_at = _stamps(fresh=True)
    document = dict(
        write_pause_checkpoint(
            plan_dir, kind="verification", reason=SHUTDOWN_STOP_REASON
        )
    )
    document["paused_at"] = paused_at
    (plan_dir / PAUSE_CHECKPOINT_FILENAME).write_text(
        json.dumps(document), encoding="utf-8"
    )

    registry = recover(plans_dir, PLAN_ID, _runtime_state("running", started_at))

    assert PlanState(plan_dir).get_current_phase() == "executing"
    assert PLAN_ID in registry, "the interrupted round is still recovered"


def test_a_finished_plan_is_still_not_requeued(tmp_path, recover):
    """The gate that protects a finished plan stays shut.

    ``executing`` joins the requeueable phases because the shutdown
    proves the server went down under this plan — but a plan whose
    phase is terminal is a plan that is DONE, and it must not come back
    to life on every boot.
    """
    plans_dir = tmp_path / "plans"
    plan_dir = _seed_plan(plans_dir, PLAN_ID, "completed")
    started_at, paused_at = _stamps(fresh=True)
    document = dict(
        write_pause_checkpoint(
            plan_dir, kind="verification", reason=SHUTDOWN_STOP_REASON
        )
    )
    document["paused_at"] = paused_at
    (plan_dir / PAUSE_CHECKPOINT_FILENAME).write_text(
        json.dumps(document), encoding="utf-8"
    )

    recover(plans_dir, PLAN_ID, _runtime_state("running", started_at))

    assert PlanState(plan_dir).get_current_phase() == "completed"


# ---------------------------------------------------------------------------
# The watchdog does not hold a recovered round for an hour
# ---------------------------------------------------------------------------


@pytest.fixture()
def ghost_plan(tmp_path, monkeypatch):
    """A plan whose round was recovered from disk and is not running.

    The round's ``thread`` is ``None`` — the process that ran it is
    gone — and the entry says ``recovered``, which is exactly what the
    startup scan writes.
    """
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True)
    tmp_root = tmp_path / "tmp"
    tmp_root.mkdir()
    monkeypatch.setattr(_server_mod, "PLANS_DIR", tmp_path / "plans")
    monkeypatch.setattr(_server_mod, "_VP_TMP_ROOT", tmp_root)
    monkeypatch.setattr(
        _server_mod, "_vp_artifact_processes", lambda vp_id: []
    )
    _server_mod._WATCHDOG_STATS["per_plan_last_action_ts"].pop(PLAN_ID, None)
    _server_mod._verification_state[PLAN_ID] = {
        "verification_status": "running",
        "verification_round": 1,
        "thread": None,
        "recovered": True,
        "resumed_from_shutdown": True,
        "started_at": "2026-12-27T03:23:26",
        "started_at_ts": time.time() - 7200.0,
    }
    # A round log that is stale — but NOT past the hard cap: this is the
    # window in which the watchdog holds a plan instead of judging it
    # ("stale hold — no VP in flight but thread alive").  Without the
    # fix, the ghost is held here for the rest of the hour.
    logs = plan_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    log = logs / "verification_1_20261227_032326.log"
    log.write_text(
        json.dumps({
            "verification_point_id": "VP-010",
            "event_type": "vp_complete",
            "timestamp": "2026-12-27T03:23:30",
        }) + "\n",
        encoding="utf-8",
    )
    old = time.time() - 1200.0
    os.utime(log, (old, old))
    yield plan_dir
    _server_mod._verification_state.pop(PLAN_ID, None)


def _run_lazy_check() -> Mock:
    """Drive the real watchdog entry point with the terminal write visible."""
    with patch.object(_server_mod, "_persist_verification_terminal") as persist, \
         patch.object(_server_mod, "_mark_verification_failed_dead"), \
         patch.object(_server_mod, "_kill_orphaned_vp_processes", return_value=[]), \
         patch.object(_server_mod, "_kill_sub_agent_process"), \
         patch.object(_server_mod, "_cleanup_dead_verification_processes"):
        _server_mod._lazy_check_verification(PLAN_ID)
    return persist


def test_a_recovered_round_is_not_held_for_an_hour(ghost_plan):
    """A recovered entry is a ghost — and a ghost is not a live round.

    The optimistic default ("a missing thread object must not be treated
    as dead") said "alive" about a round nobody was running, and the
    post-execution branch held the plan for the whole hard cap: an hour
    of "stale hold", every 30 seconds, for a plan whose round was not
    running and was not queued either.
    """
    persist = _run_lazy_check()

    assert persist.called, (
        "the recovered round was held instead of being judged: the "
        "watchdog must see that nothing of it is running"
    )


def test_a_recovered_round_without_the_shutdown_evidence_is_still_held(
    ghost_plan,
):
    """A recovered plan that the shutdown did not take down keeps the old rule.

    A ``recovered`` entry is not only a shutdown's: the startup scan also
    rebuilds one from the plan's own side-channel file when that file says
    "running" and no checkpoint says the shutdown ended the round.  For
    such a plan the round may still be resumed by a person, so the plan
    is held — the hour of "stale hold" is the operator's window to start
    it — and the watchdog does NOT judge it dead.
    """
    _server_mod._verification_state[PLAN_ID].pop("resumed_from_shutdown", None)

    persist = _run_lazy_check()

    assert not persist.called, (
        "a recovered plan the shutdown did not take down was written off: "
        "the judgement belongs to the shutdown's own recovery, and to "
        "nobody else"
    )


def test_a_parked_recovered_round_is_not_judged(ghost_plan):
    """A park is not a death — not for a recovered round either.

    The 2026-11-15 post-mortem: a plan parked for capacity is WAITING.
    The thread-death branch asks the park question before it judges
    anything, and the recovered-round branch asks it now too — otherwise
    a plan that is waiting for a quota window is written off the moment
    the server comes back.
    """
    _server_mod._execution_state[PLAN_ID] = {"status": "waiting_for_quota"}
    try:
        persist = _run_lazy_check()
    finally:
        _server_mod._execution_state.pop(PLAN_ID, None)

    assert not persist.called, (
        "a round that is parked for quota was written off: a park is a "
        "wait, not a death"
    )


# ---------------------------------------------------------------------------
# A plan that is waiting in the queue is not converged, every 30 seconds
# ---------------------------------------------------------------------------


@pytest.fixture()
def queued_plan(tmp_path, monkeypatch):
    """A plan whose round the shutdown interrupted, waiting in the queue.

    Its verification row still says ``running`` — the requeue leaves the
    round's own record alone — its thread is gone and nothing of it is
    executing.  That is the shape the divergence sweep kept converging,
    every thirty seconds, for seventeen minutes.
    """
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.routing_repository import RoutingRepository
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    plans_root = tmp_path / "plans"
    plans_root.mkdir()
    db_path = tmp_path / "state.db"
    monkeypatch.setattr(_server_mod, "PLANS_DIR", plans_root)
    monkeypatch.setattr(
        _server_mod, "_state_db_path", lambda *a, **k: str(db_path),
    )
    plan_dir = plans_root / PLAN_ID
    plan_dir.mkdir()
    conn = open_db(str(db_path))
    try:
        migrate(conn)
        RoutingRepository(conn).insert(PLAN_ID, "queued")
        VerificationRepository(conn).init_round(
            PLAN_ID, round_n=1, max_rounds=3,
        )
    finally:
        conn.close()
    _server_mod._execution_state.pop(PLAN_ID, None)
    yield {"plan_dir": plan_dir, "db_path": db_path}
    _server_mod._execution_state.pop(PLAN_ID, None)


def test_a_plan_that_is_waiting_in_the_queue_is_not_converged(queued_plan):
    """A plan in the queue has no verdict to converge.

    The verdict the sweep would write is refused by the very shutdown
    evidence that put the plan in the queue, and the refusal requeues it
    again — so the row still says ``running`` on the next tick and the
    whole thing repeats every thirty seconds, converging nothing and
    writing nothing.
    """
    state = {
        "verification_status": "verification_failed",
        "stop_reason": "verification_log_stale",
        "thread": None,
    }

    with patch.object(_server_mod, "_persist_verification_terminal") as persist:
        assert _verification_loop._divergence_gates_pass(PLAN_ID, state) is False, (
            "a plan that is waiting in the queue must not be converged: "
            "the queue owns it now"
        )
        assert _verification_loop._reconcile_divergent_verdict(PLAN_ID, state) is False

    assert persist.call_count == 0, (
        "the convergence wrote a verdict the shutdown evidence refuses — "
        "that refusal is the thirty-second loop"
    )


# ---------------------------------------------------------------------------
# The requeued plan is one the scheduler picks up by itself
# ---------------------------------------------------------------------------
#
# The chain the incident names: the shutdown writes a checkpoint → the
# restart's scan finds the plan → the plan is requeued → **the scheduler
# admits it** → the round runs again.
#
# The links above are the recovery's; this one is the scheduler's, and it
# is asked from the **consumer's** side.  "The phase is ``queued``" is a
# promise about the database, and a promise about the database is not a
# promise about behaviour: a reader that filters something else, a join
# that stops matching, a queue table that stops being consulted — each
# of those keeps the phase at ``queued`` and still empties the queue.
# Only the scheduler's own reader (``PlanFactsReader.queued_plans``) and
# the scheduler's own tick can say that the plan is really picked up.
#
# The 2026-12-27 evidence is what this pins: the plan was requeued and
# still sat there for an hour and forty minutes until somebody promoted
# it by hand.


class _RecordingSink:
    """A sink that writes the tick's decisions down and carries none out."""

    def __init__(self) -> None:
        self.decisions: list = []

    def apply(self, decisions):
        """Remember the decisions and hand back what they produced."""
        batch = [dict(decision) for decision in decisions]
        self.decisions.extend(batch)
        return batch

    def admitted(self) -> list:
        """The plans the tick decided to admit, in order."""
        return [
            str(decision.get("plan_id"))
            for decision in self.decisions
            if decision.get("action") == "admit"
        ]


class _NoLifecycle:
    """A lifecycle that stops nothing.

    The tick does not call it — only the operator's four commands do — so
    it is here to keep the command executor whole.
    """

    def pause_plan(self, plan_id: str):
        """Nothing to pause."""
        return None

    def requeue_plan(self, plan_id: str):
        """Nothing to requeue."""
        return None

    def stop_plan(self, plan_id: str, requeue: bool = False):
        """Nothing to stop."""
        return None


def _scheduler(plans_root: Path, db_path: Path, *, capacity: int = 2):
    """The scheduler's own engine, on this test's database.

    The store, the facts reader, the ledger and the command executor are
    the production ones; the sink records the decisions instead of
    carrying them out, and the clock is the wall clock.

    The tick is an hour apart on purpose: the worker's **first** tick
    runs at once, and this test is about that one.  A second tick would
    admit the same plan again — the recording sink does not carry the
    decision out, so the plan's phase never leaves ``queued`` — and the
    count would say nothing the first one does not.
    """
    from plan_scheduler.capacity import CapacityLedger
    from plan_scheduler.commands import CommandExecutor
    from plan_scheduler.config import SchedulerConfig
    from plan_scheduler.engine import PlanSchedulerEngine
    from plan_scheduler.facts import PlanFactsReader
    from plan_scheduler.store import SqliteSchedulerStore
    from state_machine.db.connection import open as open_db

    conn = open_db(db_path)
    store = SqliteSchedulerStore()
    facts = PlanFactsReader(conn, plans_root)
    ledger = CapacityLedger(store, facts, conn=conn)
    sink = _RecordingSink()

    class _StaticConfig:
        """A configuration loader that always answers the same snapshot."""

        def current(self):
            return SchedulerConfig(
                enabled=True,
                capacity=capacity,
                min_runtime_seconds=600.0,
                tick_seconds=3600.0,
            )

    engine = PlanSchedulerEngine(
        _StaticConfig(),
        store=store,
        facts=facts,
        ledger=ledger,
        commands=CommandExecutor(
            store,
            ledger,
            _NoLifecycle(),
            facts=facts,
            conn=conn,
            capacity=capacity,
            min_runtime_seconds=600.0,
        ),
        sink=sink,
        conn=conn,
        plans_dir=plans_root,
    )
    return engine, sink, conn


@pytest.fixture()
def interrupted_round(tmp_path):
    """A plan whose verification round the server's own shutdown took down.

    The world is the production one, and every part of it is a fact the
    incident had:

    * the plan's directory, with its routing row at ``verification_running``
      — the phase the round was in when the server went down;
    * the plan's verification row, still saying ``running`` — the round's
      own record, which the requeue deliberately leaves alone;
    * the checkpoint the shutdown wrote beside it — the evidence that the
      server went down **under this round** and not that the round died.
    """
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.routing_repository import RoutingRepository
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    plans_root = tmp_path / "plans"
    plan_dir = plans_root / PLAN_ID
    plan_dir.mkdir(parents=True)
    db_path = tmp_path / "state.db"

    started_at, paused_at = _stamps(fresh=True)

    conn = open_db(str(db_path))
    try:
        migrate(conn)
        RoutingRepository(conn).insert(PLAN_ID, "verification_running")
        VerificationRepository(conn).insert(
            PLAN_ID,
            "running",
            round=1,
            max_rounds=3,
            started_at=started_at,
        )
    finally:
        conn.close()

    # The checkpoint the shutdown path writes for a plan that had a round
    # in flight.
    document = dict(
        write_pause_checkpoint(
            plan_dir, kind="verification", reason=SHUTDOWN_STOP_REASON
        )
    )
    document["paused_at"] = paused_at
    (plan_dir / PAUSE_CHECKPOINT_FILENAME).write_text(
        json.dumps(document), encoding="utf-8"
    )

    return {"plans_root": plans_root, "plan_dir": plan_dir, "db_path": db_path}


def _restart(interrupted_round):
    """The restart's own scan, over the plans tree the shutdown left."""
    _server_mod._recover_verification_states(interrupted_round["plans_root"])


def test_the_requeued_plan_is_one_the_scheduler_is_waiting_for(interrupted_round):
    """The scheduler's own reader calls the requeued plan waiting.

    This is the consumer's side of the requeue: the reader the scheduler
    itself reads.  A plan the reader cannot see is a plan no tick will
    ever admit, and the plan waits for a person.
    """
    from plan_scheduler.facts import PlanFactsReader
    from state_machine.db.connection import open as open_db

    _restart(interrupted_round)

    conn = open_db(interrupted_round["db_path"])
    try:
        reader = PlanFactsReader(conn, interrupted_round["plans_root"])
        waiting = [entry["plan_id"] for entry in reader.queued_plans()]
    finally:
        conn.close()

    assert waiting == [PLAN_ID], (
        "the interrupted round is not in the waiting set the scheduler "
        f"reads: {waiting!r}"
    )


def test_the_scheduler_admits_the_requeued_plan_without_a_promote(
    interrupted_round,
):
    """The next tick admits the plan — nobody promotes it by hand.

    This is the whole point of the chain: the requeue is not a verdict
    and not a note, it is the plan's way back into the line.  A plan
    that is requeued and then waits for an operator is a plan that needs
    a person to be transparent, and that is what the incident measured —
    an hour and forty minutes of waiting for a hand.
    """
    engine, sink, conn = _scheduler(
        interrupted_round["plans_root"], interrupted_round["db_path"]
    )
    try:
        # The restart's scan runs first — the server recovers the plan
        # before the scheduler starts, exactly as ``server.py`` does.
        _restart(interrupted_round)

        engine.start()
        try:
            deadline = time.monotonic() + 10.0
            while engine.ticks < 1 and time.monotonic() < deadline:
                time.sleep(0.01)
            assert engine.ticks >= 1, "the scheduler never ran a tick"
        finally:
            engine.stop()

        assert sink.admitted() == [PLAN_ID], (
            "the requeued plan was not admitted by the scheduler: "
            f"{sink.decisions!r}"
        )
    finally:
        conn.close()

