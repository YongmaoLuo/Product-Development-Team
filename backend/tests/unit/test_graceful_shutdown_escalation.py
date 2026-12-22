"""Escalation contract of ``ClaudeCodingTool._graceful_shutdown``.

The shutdown is three phases: stdin EOF → wait → SIGTERM the process
group → SIGKILL the process group.

The bug this file pins: phase 2 sent SIGTERM to the *group* but phase 3
escalated with ``process.kill()``, which signals only the lead process.
Its children survived the shutdown and the group kept running.  The fix
escalates through the same group helper, so both signals land on the
process group.

The three tests below are the contract:

  * ``test_sigkill_follows_sigterm_when_still_alive`` — SIGTERM did not
    reap the process → SIGKILL must follow, on the group.
  * ``test_no_sigkill_when_sigterm_reaped`` — SIGTERM reaped it → no
    SIGKILL (escalating a dead process is pointless signalling).
  * ``test_stdin_closed_first`` — stdin is closed before any signal is
    sent (stdin EOF is the cheapest way to stop a well-behaved child).

A second contract lives in the same file: the VERIFICATION side of the
same shutdown — the helpers in ``backend/verification_loop.py`` that
decide whether a verification round was taken down by the server, put
the plan back into the waiting set, and refuse a terminal verdict that
a writer racing the shutdown stamped over an interrupted round.  The
execution side of that event is pinned in
``backend/tests/unit/test_shutdown_recovery_is_auto_schedulable.py``;
these three are the verification side:

  * ``test_verification_shutdown_interrupted_truth_table`` — the
    judgement, in both of its shapes (the row's own verdict, and the
    checkpoint on disk).
  * ``test_verification_requeue_is_idempotent`` — the recovery writes
    once.
  * ``test_verification_terminal_refusal_negative_control`` — a verdict
    is refused only when the shutdown can be proven.
"""

import json
import signal
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

import server
import verification_loop as vl
from coding_tool import ClaudeCodingTool
from pause_state import PAUSE_CHECKPOINT_FILENAME, write_pause_checkpoint
from shutdown_checkpoint import SHUTDOWN_STOP_REASON
from state_machine.db.connection import open as open_db
from state_machine.db.schema import migrate
from state_machine.repositories.routing_repository import RoutingRepository

#: The checkout these tests run in.  Every coding tool built
#: in this file names it as its working root — the tool cannot be
#: born without one, and a root that is not named runs the child
#: in the backend server's directory instead.
_REPO_ROOT = Path(__file__).resolve().parents[3]


def _make_tool() -> ClaudeCodingTool:
    """Build a tool without touching the provider database."""
    with patch.object(ClaudeCodingTool, "_load_provider_from_db", return_value={}):
        return ClaudeCodingTool( cwd=_REPO_ROOT)


class _FakeStdin:
    """Just enough of ``Popen.stdin`` to observe the close."""

    def __init__(self, events):
        self._events = events
        self.closed = False

    def close(self):
        self.closed = True
        self._events.append("stdin.close")


class _FakeProcess:
    """Minimal ``subprocess.Popen`` stand-in that never exits on its own.

    ``wait()`` always raises ``TimeoutExpired`` — the child is alive, so
    the shutdown has to escalate.  ``kill()`` is recorded rather than
    performed: reaching for the lead process instead of the group is
    exactly the defect under test.
    """

    def __init__(self, events, wait_error=None):
        self._events = events
        self._wait_error = (
            wait_error
            if wait_error is not None
            else subprocess.TimeoutExpired("claude", 120)
        )
        self.stdin = _FakeStdin(events)
        self.killed = False

    def wait(self, timeout=None):
        self._events.append("wait")
        raise self._wait_error

    def kill(self):
        self.killed = True
        self._events.append("process.kill")


def _recording_killer(sigs, result):
    """Build a ``kill_process_group`` stand-in recording the signals."""

    def fake_kill_process_group(proc, *, sig=signal.SIGKILL, wait_timeout=5.0):
        sigs.append(sig)
        return result

    return fake_kill_process_group


def test_sigkill_follows_sigterm_when_still_alive():
    """SIGTERM did not reap the process → SIGKILL follows, on the group."""
    events = []
    proc = _FakeProcess(events)
    tool = _make_tool()
    sigs = []

    with patch(
        "coding_tool.kill_process_group",
        side_effect=_recording_killer(sigs, None),
    ):
        tool._graceful_shutdown(proc)

    assert sigs == [signal.SIGTERM, signal.SIGKILL], (
        "a process that survived SIGTERM must be killed with SIGKILL, "
        f"and both signals go to the process group; got {sigs}"
    )
    assert not proc.killed, (
        "the escalation must go through the group helper, not process.kill() "
        "— the latter only signals the lead process and leaves its children "
        "running"
    )


def test_no_sigkill_when_sigterm_reaped():
    """SIGTERM reaped the process → no SIGKILL is sent."""
    events = []
    proc = _FakeProcess(events)
    tool = _make_tool()
    sigs = []

    with patch(
        "coding_tool.kill_process_group",
        side_effect=_recording_killer(sigs, 0),
    ):
        tool._graceful_shutdown(proc)

    assert sigs == [signal.SIGTERM], (
        "the process was already reaped by SIGTERM; escalating would signal "
        f"a process group that no longer exists; got {sigs}"
    )
    assert not proc.killed


def test_stdin_closed_first():
    """stdin is closed before any signal is sent."""
    events = []
    proc = _FakeProcess(events)
    tool = _make_tool()

    def fake_kill_process_group(proc_arg, *, sig=signal.SIGKILL, wait_timeout=5.0):
        events.append(f"signal:{sig}")
        return None

    with patch("coding_tool.kill_process_group", side_effect=fake_kill_process_group):
        tool._graceful_shutdown(proc)

    assert events[0] == "stdin.close", (
        f"stdin EOF is the cheapest shutdown and must come first; got {events}"
    )
    assert events.index("stdin.close") < events.index(f"signal:{signal.SIGTERM}")


def test_sigkill_attempted_when_process_group_is_gone():
    """A vanished process group still gets a SIGKILL attempt, and never raises.

    ``kill_process_group`` swallows ``ProcessLookupError`` internally and
    answers ``None`` — indistinguishable from "still alive".  The
    shutdown must therefore still try SIGKILL rather than give up.
    """
    events = []
    proc = _FakeProcess(events)
    tool = _make_tool()
    sigs = []

    with patch(
        "coding_tool.kill_process_group",
        side_effect=_recording_killer(sigs, None),
    ):
        tool._graceful_shutdown(proc)  # must not raise

    assert sigs == [signal.SIGTERM, signal.SIGKILL]


def test_wait_failure_other_than_timeout_is_swallowed():
    """A non-timeout ``wait()`` failure is swallowed and the shutdown escalates.

    ``_graceful_shutdown`` is a best-effort cleanup called from ``finally``
    blocks: letting an exception escape would replace the real error with
    a shutdown error and leave the child running.
    """
    events = []
    proc = _FakeProcess(events, wait_error=OSError("wait exploded"))
    tool = _make_tool()
    sigs = []

    with patch(
        "coding_tool.kill_process_group",
        side_effect=_recording_killer(sigs, None),
    ):
        tool._graceful_shutdown(proc)  # must not raise

    assert sigs == [signal.SIGTERM, signal.SIGKILL]


# ----------------------------------------------------------------------
# The verification side of the same shutdown
# ----------------------------------------------------------------------
#
# The execution side of "the server went down under this work" is pinned
# in ``backend/tests/unit/test_shutdown_recovery_is_auto_schedulable.py``:
# a run the server took down wears ONE shape -- ``stopped`` together
# with the reason ``server_shutdown`` -- and the startup reconciliation
# puts it back into the waiting set.
#
# The verification side answers the same three questions about the same
# event, in ``backend/verification_loop.py``:
#
#   * ``_verification_shutdown_interrupted`` -- is this round one the
#     server took down?
#   * ``_requeue_shutdown_interrupted_verification`` -- put the plan
#     back into the waiting set (and do it once).
#   * ``_refuse_shutdown_interrupted_terminal`` -- a verdict that a
#     writer racing the shutdown stamped over an interrupted round may
#     not land.
#
# The three cases below are that contract.


#: The reason a *person* stopping a run writes into the checkpoint.
#: The codebase has no constant for it -- the stop path writes the
#: literal -- so the test names it once here instead of scattering the
#: word around.
_USER_STOP_REASON = "user_requested"


def _naive_local(moment):
    """``moment`` (aware) spelled the way the verification row spells it.

    The verification state records ``started_at`` as a naive *local*
    stamp and the checkpoint carries an aware UTC one, so a test has to
    convert the way the writers do -- otherwise "one minute before"
    depends on the timezone of the machine running the test.
    """
    return moment.astimezone().replace(tzinfo=None).isoformat()


def _write_checkpoint(plan_dir, *, kind, reason, paused_at):
    """Write a checkpoint whose ``paused_at`` the test controls.

    ``write_pause_checkpoint`` stamps ``paused_at`` itself, and the
    freshness judgement is exactly about that field -- so the helper
    goes through the public writer (which owns the schema version) and
    then rewrites the one field the test needs to pin.
    """
    document = dict(
        write_pause_checkpoint(plan_dir, kind=kind, reason=reason)
    )
    document["paused_at"] = paused_at
    (plan_dir / PAUSE_CHECKPOINT_FILENAME).write_text(
        json.dumps(document), encoding="utf-8"
    )
    return document


def _verification_run(monkeypatch, sample_plan_factory, plan_id, *, started_at):
    """A plan with a round in flight, and the stamp that round started at.

    The stamp is what the freshness judgement compares the checkpoint
    against, and it lives in the in-memory entry while the round is
    alive -- which is where the production reader looks first.
    """
    plan_dir = sample_plan_factory(
        plan_id=plan_id, phase="verification_running"
    )
    monkeypatch.setitem(
        server._verification_state, plan_id, {"started_at": started_at}
    )
    return plan_dir


def _seed_routing_row(db_path, plan_id, phase):
    """The routing row the plan's phase lives in.

    Written explicitly: a plan that is not in ``plan_routing`` at all
    is trivially absent from every reader, which would make the
    negative controls vacuous.
    """
    conn = open_db(db_path)
    try:
        migrate(conn)
        RoutingRepository(conn).insert(plan_id, phase)
    finally:
        conn.close()


def _routing_row(db_path, plan_id):
    """The whole ``plan_routing`` row, as the tuple SQLite hands back."""
    conn = open_db(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM plan_routing WHERE plan_id = ?", (plan_id,)
        ).fetchone()
    finally:
        conn.close()
    return row


def _phase_of(db_path, plan_id):
    """The phase the scheduler reads for this plan."""
    conn = open_db(db_path)
    try:
        row = conn.execute(
            "SELECT current_phase FROM plan_routing WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
    finally:
        conn.close()
    return row[0] if row is not None else None


def test_verification_shutdown_interrupted_truth_table(
    tmp_path, monkeypatch, sample_plan_factory
):
    """The shutdown-interruption judgement, in both of its shapes.

    One question -- "did the server's own shutdown end this round?" --
    and two kinds of evidence:

    * the ROW's own verdict: the round is over and the reason names
      the server.  The execution side reads the same shape off its own
      row (``routes.execution._is_a_shutdown_parked_run``: ``stopped``
      together with ``server_shutdown``), so the two sides of one event
      cannot disagree about which runs the server took down.
    * the CHECKPOINT on disk: what the shutdown path wrote for every
      plan that was still in flight.

    The judgement is one-sided on purpose.  It may only say yes to a
    shutdown it can PROVE: a round somebody stopped on purpose, a
    round parked for the quota, a round that is still in flight and a
    round that carries a verdict of its own are all "no" -- and "no"
    is the direction that treats the work as crashed, which is the
    conservative answer, because the two verdicts lead to different
    recovery paths.

    A malformed row is "no" as well, never a crash: the judgement runs
    on the write path, where an exception would cost the plan its
    verdict.
    """
    # -- the row's own verdict -----------------------------------------
    assert vl._verification_shutdown_interrupted(
        {
            "verification_status": "loop_stopped",
            "stop_reason": SHUTDOWN_STOP_REASON,
            "round": 2,
        }
    ) is True, (
        "a round that stopped and says the server is what stopped it is "
        "one the server took down"
    )
    assert vl._verification_shutdown_interrupted(
        {
            "verification_status": "loop_stopped",
            "stop_reason": "waiting_for_quota",
            "round": 2,
        }
    ) is False, "a round parked for the quota was not taken down"
    assert vl._verification_shutdown_interrupted(
        {
            "verification_status": "loop_stopped",
            "stop_reason": _USER_STOP_REASON,
            "round": 2,
        }
    ) is False, "a round somebody stopped on purpose was not taken down"
    assert vl._verification_shutdown_interrupted(
        {
            "verification_status": "running",
            "stop_reason": SHUTDOWN_STOP_REASON,
            "round": 2,
        }
    ) is False, "a round that is still in flight is not an ended round"
    assert vl._verification_shutdown_interrupted(
        {
            "verification_status": "passed",
            "stop_reason": SHUTDOWN_STOP_REASON,
            "round": 2,
        }
    ) is False, "a round that carries a verdict of its own is not a park"
    assert vl._verification_shutdown_interrupted(
        {
            "verification_status": "failed",
            "stop_reason": SHUTDOWN_STOP_REASON,
            "round": 2,
        }
    ) is False, "a failed round carries a verdict, not a park"
    assert vl._verification_shutdown_interrupted(None) is False
    assert vl._verification_shutdown_interrupted({}) is False
    assert vl._verification_shutdown_interrupted(
        {"verification_status": None, "stop_reason": None}
    ) is False

    # The table spells the reason column ``verification_stop_reason``
    # while the runtime snapshot spells it ``stop_reason``.  The same
    # park in the table's own words is the same park.
    assert vl._verification_shutdown_interrupted(
        {
            "verification_status": "loop_stopped",
            "verification_stop_reason": SHUTDOWN_STOP_REASON,
            "round": 2,
        }
    ) is True, (
        "the row the plan_verification table hands back carries the reason "
        "under the column's own name, and it names the same park"
    )

    # -- the checkpoint on disk ----------------------------------------
    now = datetime.now(timezone.utc)
    started = _naive_local(now - timedelta(minutes=1))

    fresh_dir = _verification_run(
        monkeypatch, sample_plan_factory, "p-fresh", started_at=started
    )
    _write_checkpoint(
        fresh_dir,
        kind="verification",
        reason=SHUTDOWN_STOP_REASON,
        paused_at=now.isoformat(),
    )
    assert vl._verification_shutdown_interrupted("p-fresh", fresh_dir) is True, (
        "a fresh checkpoint of the verification kind that names the "
        "shutdown is the proof that the server went down under this round"
    )

    # Somebody pressed stop: the checkpoint says so, and that is a third
    # thing again.
    operator_dir = _verification_run(
        monkeypatch, sample_plan_factory, "p-operator", started_at=started
    )
    _write_checkpoint(
        operator_dir,
        kind="verification",
        reason=_USER_STOP_REASON,
        paused_at=now.isoformat(),
    )
    assert vl._verification_shutdown_interrupted(
        "p-operator", operator_dir
    ) is False, "a checkpoint that says somebody stopped the run is not a shutdown"

    # The checkpoint is about the execution, not about the round.
    other_kind_dir = _verification_run(
        monkeypatch, sample_plan_factory, "p-other-kind", started_at=started
    )
    _write_checkpoint(
        other_kind_dir,
        kind="execution",
        reason=SHUTDOWN_STOP_REASON,
        paused_at=now.isoformat(),
    )
    assert vl._verification_shutdown_interrupted(
        "p-other-kind", other_kind_dir
    ) is False, "an execution checkpoint must not wash a verification round clean"

    # A checkpoint left over from an earlier run of the same plan.
    stale_dir = _verification_run(
        monkeypatch,
        sample_plan_factory,
        "p-stale",
        started_at=_naive_local(now + timedelta(minutes=1)),
    )
    _write_checkpoint(
        stale_dir,
        kind="verification",
        reason=SHUTDOWN_STOP_REASON,
        paused_at=now.isoformat(),
    )
    assert vl._verification_shutdown_interrupted("p-stale", stale_dir) is False, (
        "a checkpoint older than the run says nothing about this run"
    )

    # No checkpoint at all: the work died, which is not the same thing.
    crashed_dir = _verification_run(
        monkeypatch, sample_plan_factory, "p-crashed", started_at=started
    )
    assert vl._verification_shutdown_interrupted(
        "p-crashed", crashed_dir
    ) is False, "without a checkpoint there is no evidence that the server went away"


def test_verification_requeue_is_idempotent(
    tmp_path, monkeypatch, sample_plan_factory
):
    """The requeue writes once.

    The requeue is the recovery's write: the plan goes back into the
    waiting set, because a round the server took down was interrupted
    rather than broken.  The startup reconciliation runs at EVERY boot,
    so the requeue has to be idempotent -- a plan that boots twice must
    not be written twice, because the second write appends the phase to
    the plan's completed history and re-stamps the row: the plan's own
    history would then say it was queued twice, and a reader that counts
    the phases would read a plan that never ran.

    The plan is in the phase of a live round, so the first requeue has
    something to do; the second one has nothing left to do, and that is
    the whole point of the case.
    """
    db_path = tmp_path / "state.db"
    plan_dir = sample_plan_factory(
        plan_id="p-verify", phase="verification_running"
    )
    _seed_routing_row(db_path, "p-verify", "verification_running")

    vl._requeue_shutdown_interrupted_verification("p-verify", plan_dir)

    assert _phase_of(db_path, "p-verify") == "queued", (
        "the plan the server took down waits in the only phase the "
        "scheduler reads"
    )
    row_after_first = _routing_row(db_path, "p-verify")

    vl._requeue_shutdown_interrupted_verification("p-verify", plan_dir)

    assert _routing_row(db_path, "p-verify") == row_after_first, (
        "the second requeue has nothing to repair, so it writes nothing: "
        "a plan that boots twice must not be written twice"
    )
    assert _phase_of(db_path, "p-verify") == "queued", (
        "the plan stays where the first requeue put it"
    )

    # A plan that is not there at all: the requeue must not raise.
    # One plan that cannot be requeued must not cost the sweep the
    # plans that can.
    vl._requeue_shutdown_interrupted_verification(
        "p-absent", tmp_path / "plans" / "p-absent"
    )


def test_verification_terminal_refusal_negative_control(
    tmp_path, monkeypatch, sample_plan_factory
):
    """A terminal verdict is refused only when the shutdown can be proven.

    The refusal exists for one case: the server went down under the
    round, and a writer that was still running stamped ``failed`` over
    it.  That failure is not the round's verdict -- the round was
    INTERRUPTED -- and one round has one verdict.

    The controls are what make the refusal a judgement rather than a
    reflex:

    * a round somebody stopped on purpose keeps its verdict;
    * a round with no checkpoint at all keeps its verdict -- the work
      died, which is a different recovery path;
    * a round that PASSED keeps its verdict even when the shutdown is
      proven: a pass that is thrown away is a real result lost.

    And the case the refusal exists for: the round the server really did
    interrupt loses the verdict that was stamped over it, and the plan
    goes back into the waiting set.
    """
    db_path = tmp_path / "state.db"
    now = datetime.now(timezone.utc)
    started = _naive_local(now - timedelta(minutes=1))

    # -- the control: the operator's own stop --------------------------
    operator_dir = _verification_run(
        monkeypatch, sample_plan_factory, "p-operator", started_at=started
    )
    _write_checkpoint(
        operator_dir,
        kind="verification",
        reason=_USER_STOP_REASON,
        paused_at=now.isoformat(),
    )
    _seed_routing_row(db_path, "p-operator", "verification_running")

    assert vl._refuse_shutdown_interrupted_terminal("p-operator", "failed") is False, (
        "a round somebody stopped on purpose keeps its verdict"
    )
    assert _phase_of(db_path, "p-operator") == "verification_running", (
        "a plan that was not taken down is not put back into the queue"
    )

    # -- the control: no checkpoint at all ------------------------------
    crashed_dir = _verification_run(
        monkeypatch, sample_plan_factory, "p-crashed", started_at=started
    )
    _seed_routing_row(db_path, "p-crashed", "verification_running")

    assert vl._refuse_shutdown_interrupted_terminal("p-crashed", "failed") is False, (
        "a round without a checkpoint was not taken down by the server"
    )
    assert _phase_of(db_path, "p-crashed") == "verification_running", (
        "a crashed round is not requeued by the shutdown path"
    )

    # -- the control: a verdict worth keeping --------------------------
    passed_dir = _verification_run(
        monkeypatch, sample_plan_factory, "p-passed", started_at=started
    )
    _write_checkpoint(
        passed_dir,
        kind="verification",
        reason=SHUTDOWN_STOP_REASON,
        paused_at=now.isoformat(),
    )
    _seed_routing_row(db_path, "p-passed", "verification_running")

    assert vl._refuse_shutdown_interrupted_terminal("p-passed", "passed") is False, (
        "a round that finished before the server went down keeps its pass"
    )
    assert _phase_of(db_path, "p-passed") == "verification_running", (
        "a passed round is not put back into the queue"
    )

    # -- the case the refusal exists for -------------------------------
    interrupted_dir = _verification_run(
        monkeypatch, sample_plan_factory, "p-interrupted", started_at=started
    )
    _write_checkpoint(
        interrupted_dir,
        kind="verification",
        reason=SHUTDOWN_STOP_REASON,
        paused_at=now.isoformat(),
    )
    _seed_routing_row(db_path, "p-interrupted", "verification_running")

    assert vl._refuse_shutdown_interrupted_terminal(
        "p-interrupted", "failed"
    ) is True, "the verdict that was stamped over an interrupted round may not land"
    assert _phase_of(db_path, "p-interrupted") == "queued", (
        "the plan goes back into the waiting set instead of being failed"
    )

    # A plan that names no round at all: the refusal must not raise and
    # must not invent a verdict.  It runs on the write path, where an
    # exception would cost the plan the verdict it was about to land.
    assert vl._refuse_shutdown_interrupted_terminal("p-absent", "failed") is False, (
        "a plan that names no round cannot be proven interrupted"
    )