"""An explicit state machine for the PDT verification lifecycle, plus an
exhaustive model checker for it.

Why this file exists
--------------------
The verification lifecycle is spread over four writers and two readers
(``server``, ``verification_loop``, ``shutdown_checkpoint``, ``pause_state``),
and the facts that decide its outcome -- *is the round still running*, *was
the server going down*, *is the shutdown checkpoint fresh* -- live on
different sides of a process boundary.  The 2026-12-23 content-hub incident
(round 3) is what that spread costs: the shutdown checkpoint was written
(``kind=verification``, ``reason=server_shutdown``), the plan came back as
``failed / post_repair_verification_crashed``, and the checkpoint was never
read.

Two facts had to line up for that to happen, and neither of them is
visible from any single file:

* the startup scan reads the plan's row through
  ``verification_loop._load_verification_runtime_state``, which answers
  ``None`` when the row's ``runtime_state`` blob is NULL -- so a plan whose
  row carries no runtime blob is invisible to the scan, checkpoint or not;
* the terminal writer classifies a dead worker as a crash without asking
  whether the server was going down, so the shutdown's own kill was written
  out as ``failed``.

A model is the cheapest way to keep those two facts from drifting again:
it states the protocol once, exhaustively explores every interleaving of
its actions, and refuses to hold if any reachable state breaks one of the
protocol's invariants.  It is a **specification**, not a mock of the
production code: it describes what the protocol is supposed to do, and the
mutation tests in ``test_verification_protocol_model.py`` prove the model
has teeth by breaking it on purpose.

What the model is (and is not)
------------------------------
* It is a **model**: a small, explicit, hand-written state machine whose
  states are the facts the production code reads.  It never imports the
  production modules -- the vocabulary constants below are *copies*, and
  ``test_verification_protocol_model.py`` pins them against the real ones
  so a copy cannot drift unnoticed.
* It is **not** the conformance test.  The conformance side lives in
  ``test_verification_protocol_conformance.py``, where the model's own
  answer is computed next to the production code's, on the same facts.
  What this file holds is the protocol: the rules the code is held to,
  and the mutations that prove those rules still have teeth.
* It is pure standard library, and it is collected by nobody: the leading
  underscore keeps pytest from treating it as a test module.

The facts the model keeps
-------------------------
The whole point of the model is that it keeps the facts that cross a
process boundary:

``runtime_state_present``
    Whether the plan's ``plan_verification.runtime_state`` blob is
    non-NULL.  The reader in the incident went through a loader that
    answers ``None`` without it, so the whole plan -- checkpoint included
    -- was skipped.

``checkpoint``
    The shutdown checkpoint on disk: its ``kind``, its ``reason`` and the
    logical time it was written.  A checkpoint is only evidence when it is
    **fresh** (``paused_at >= run_started_at``), which is why the model
    carries a logical clock instead of wall time: the clock makes
    "written during this run" a decidable fact.

``verification_shutdown_mark``
    The per-plan proof that *this* plan's work was among the work the
    shutdown took down.  The process-level ``shutdown_flag`` alone is too
    coarse for a verdict (see ``server._shutdown_interrupted``'s own
    docstring): it would excuse every dead process in the process,
    including plans the shutdown never touched.

``durable_shutdown_evidence``
    The proof that OUTLIVES the process: the fresh verification shutdown
    checkpoint on disk.  It is a different fact from the mark, and the
    production code keeps them apart on purpose -- the worker-exit side
    reads either of them
    (``verification_loop._verification_shutdown_evidence``), while the
    TERMINAL writer reads only the durable one
    (``verification_loop._refuse_shutdown_interrupted_terminal``).

``stop_reason``
    Where a terminal state came from.  ``post_repair_verification_crashed``
    names the crash writer; ``server_shutdown`` names the shutdown;
    ``operator_cancel`` names the operator.  A terminal without its reason
    cannot be told apart from another terminal.

Time
----
Time is a **logical clock** (``now``), an integer that only moves when the
model says something happened.  Two events stamp it: a round starting
(``run_started_at``) and the shutdown writing its checkpoint
(``paused_at``).  Freshness is then the comparison production makes:
``paused_at >= run_started_at``.

The clock is unbounded, but the *state* is not: the checker identifies a
state by the **relative order** of its timestamps (see
:func:`canonical_key`), so two states that differ only in how far the clock
had run are the same state.  That is what keeps the exploration finite.

The state
---------
Persistent (a process crash does not lose it):

* ``phase`` -- the plan's phase, from ``plan_state.VALID_PHASES``;
* ``verification_status`` -- the round's status word;
* ``stop_reason`` -- where a terminal came from;
* ``runtime_state_present`` -- is the row's runtime blob there;
* ``checkpoint`` -- the shutdown checkpoint on disk, or ``None``;
* ``run_started_at`` -- when the current round started.

Volatile (a process crash loses it):

* ``boot_state`` -- ``up`` / ``down`` / ``scanned`` / ``reconciled``;
* ``memory_state_rebuilt`` -- did the startup scan restore the round's
  in-memory record;
* ``worker`` -- ``idle`` / ``running`` / ``exited_crash`` /
  ``exited_shutdown`` / ``exited_cancel``;
* ``shutdown_flag`` -- is this process on its way out;
* ``verification_shutdown_mark`` -- did the shutdown take *this* plan down;
* ``operator_cancel`` -- did the operator stop this round.
"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, replace
from typing import Callable, Dict, FrozenSet, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# The vocabulary.  These are COPIES of production constants; the alignment
# test in test_verification_protocol_model.py pins every one of them against
# the module that owns it, so a copy cannot drift unnoticed.
# ---------------------------------------------------------------------------

#: The phases the model speaks.  A core subset of ``plan_state.VALID_PHASES``
#: -- the ones the verification lifecycle and its recovery path can be in.
PHASES: FrozenSet[str] = frozenset({
    "executing",
    "verification",
    "verification_running",
    "verification_failed",
    "verification_repairing",
    "verification_passed",
    "verification_loop_stopped",
    "failed",
    "queued",
    "completed",
    "stopped",
})

#: The verification status words the model speaks.
#:
#: This is the CLOSED vocabulary the persisted column enforces
#: (``state_machine.repositories.verification_repository._VERIFICATION_STATUSES``),
#: copied word for word: ``pending`` is in here because the recovery path
#: writes it (a row whose erroneous terminal is cleared goes back to
#: ``pending`` -- ``verification_loop._clear_shutdown_interrupted_terminal``),
#: and ``waiting_for_quota`` because the quota wait parks a round there.
#:
#: The legacy in-flight words ``repairing`` / ``rerunning`` are NOT here:
#: they are not in the closed vocabulary, and nothing writes them into
#: ``verification_status`` any more -- the repair phase keeps the round's
#: own verdict and the next round says ``running``.
VERIFICATION_STATUSES: FrozenSet[str] = frozenset({
    "not_started",
    "pending",
    "running",
    "verifying",
    "passed",
    "failed",
    "loop_stopped",
    "waiting_for_quota",
})

#: The statuses that mean "the verification loop is still cycling".
#: Mirrors ``server._VERIFICATION_IN_FLIGHT_STATUSES``.
IN_FLIGHT_STATUSES: FrozenSet[str] = frozenset({"running"})

#: The statuses the startup scan requeues when a fresh shutdown checkpoint
#: proves the server went down under the round.  Mirrors
#: ``verification_loop._VERIFICATION_SHUTDOWN_REQUEUE_STATUSES``.
SHUTDOWN_REQUEUE_STATUSES: FrozenSet[str] = frozenset({
    "running",
    "failed",
})

#: ``shutdown_checkpoint.SHUTDOWN_STOP_REASON``.
SHUTDOWN_STOP_REASON = "server_shutdown"

#: The ``kind`` the verification side writes and reads.
VERIFICATION_CHECKPOINT_KIND = "verification"

#: The ``kind`` the execution side writes.  A verification plan whose
#: checkpoint says ``execution`` is not evidence about the verification.
EXECUTION_CHECKPOINT_KIND = "execution"

#: The ``reason`` a person-requested stop writes.
USER_REQUESTED_STOP_REASON = "user_requested"

#: The terminal the crash writer writes: the plan failed because its
#: verification worker died.  ``verification_loop.py`` writes this pair
#: (``_record_terminal("failed", "post_repair_verification_crashed")``).
CRASH_TERMINAL_PHASE = "failed"
CRASH_TERMINAL_STOP_REASON = "post_repair_verification_crashed"

#: The stop reasons the model's own actions write.
OPERATOR_CANCEL_STOP_REASON = "operator_cancel"
ROUND_FAILED_STOP_REASON = "verification_failed"
MAX_ROUNDS_STOP_REASON = "max_rounds_reached"

#: The phases a round can be started from.
_ROUND_START_PHASES: FrozenSet[str] = frozenset({
    "executing",
    "verification",
    "verification_failed",
    "verification_repairing",
    "verification_loop_stopped",
})

#: The model's boot states.
BOOT_UP = "up"
BOOT_DOWN = "down"
BOOT_SCANNED = "scanned"
BOOT_RECONCILED = "reconciled"

#: The model's worker states.
WORKER_IDLE = "idle"
WORKER_RUNNING = "running"
WORKER_EXITED_CRASH = "exited_crash"
WORKER_EXITED_SHUTDOWN = "exited_shutdown"
WORKER_EXITED_CANCEL = "exited_cancel"

#: The hard ceiling on the explored state space.  Exceeding it is a
#: FAILURE (the checker raises), never a hang: a model that cannot be
#: explored is a model that cannot be trusted.
MAX_STATES = 200_000


# ---------------------------------------------------------------------------
# The state
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Checkpoint:
    """The shutdown checkpoint left on disk (``pause_state.json``).

    ``paused_at`` is a logical-clock value; it is compared against the
    run's ``run_started_at`` to decide freshness, exactly the way
    ``shutdown_checkpoint.is_shutdown_interrupted`` compares the two
    stamps it reads.
    """

    kind: str
    reason: str
    paused_at: int


@dataclass(frozen=True)
class ModelState:
    """One reachable state of the verification protocol."""

    # -- persistent -------------------------------------------------------
    phase: str
    verification_status: str
    stop_reason: Optional[str]
    runtime_state_present: bool
    checkpoint: Optional[Checkpoint]
    run_started_at: Optional[int]
    # -- volatile ---------------------------------------------------------
    boot_state: str
    memory_state_rebuilt: bool
    worker: str
    shutdown_flag: bool
    verification_shutdown_mark: bool
    operator_cancel: bool
    # -- the logical clock ------------------------------------------------
    now: int

    # -- derived facts ----------------------------------------------------

    @property
    def has_crash_terminal(self) -> bool:
        """Is this the terminal the crash writer writes?"""
        return (
            self.phase == CRASH_TERMINAL_PHASE
            and self.stop_reason == CRASH_TERMINAL_STOP_REASON
        )

    @property
    def checkpoint_is_fresh(self) -> bool:
        """Is the checkpoint on disk evidence about the *current* run?

        Freshness is ``paused_at >= run_started_at`` -- the same comparison
        ``shutdown_checkpoint.is_shutdown_interrupted`` makes.  A run with
        no start stamp cannot prove freshness, so it is never fresh.
        """
        if self.checkpoint is None or self.run_started_at is None:
            return False
        return self.checkpoint.paused_at >= self.run_started_at

    @property
    def checkpoint_is_verification_shutdown(self) -> bool:
        """Is the checkpoint a *verification* checkpoint written by a shutdown?

        Both halves have to hold: the ``kind`` has to be the one being
        asked about, and the ``reason`` has to be the server's own.
        """
        if self.checkpoint is None:
            return False
        return (
            self.checkpoint.kind == VERIFICATION_CHECKPOINT_KIND
            and self.checkpoint.reason == SHUTDOWN_STOP_REASON
        )

    @property
    def shutdown_evidence(self) -> bool:
        """Can this process PROVE the shutdown took this plan down?

        The process-level flag says "the server is going down"; the
        per-plan mark says "and it took *this* plan with it".  Both are
        needed: the flag alone would excuse every dead process in the
        process, including plans the shutdown never touched.

        This is the evidence the WORKER-EXIT side reads
        (``verification_loop._verification_shutdown_evidence``): it is
        asked "did the server's own shutdown end this round?", and the
        in-process mark is one of the two answers it accepts.
        """
        return self.shutdown_flag and self.verification_shutdown_mark

    @property
    def durable_shutdown_evidence(self) -> bool:
        """Is there evidence ON DISK that the shutdown took this round down?

        The fresh verification shutdown checkpoint on disk.  It is the
        only evidence that outlives the process, and it is the only one
        the TERMINAL writer reads
        (``verification_loop._refuse_shutdown_interrupted_terminal`` ->
        ``_verification_shutdown_interrupted`` -> the checkpoint branch of
        ``is_shutdown_interrupted``): the in-process per-plan mark is NOT
        part of that refusal, because a mark dies with the process and
        the write it guards outlives it.
        """
        return self.checkpoint_is_verification_shutdown and self.checkpoint_is_fresh


# ---------------------------------------------------------------------------
# The configuration -- this is where the known defects are modelled
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ModelConfig:
    """The protocol's parameters.  Each field is a switch the mutation
    tests turn to reproduce a known defect.

    The defaults are the protocol the production code applies today.
    """

    #: The startup scan may only read a plan whose row carries a runtime
    #: blob.  ``False`` is correct: the scan has to be able to see a plan
    #: whose ``plan_verification.runtime_state`` is NULL, because that is
    #: what the normal flow leaves behind.  ``True`` reproduces the 2026-12-23
    #: incident: the checkpoint was on disk and the plan was invisible.
    recovery_reads_requiring_runtime_state: bool = False

    #: The statuses the startup scan requeues when a fresh shutdown
    #: checkpoint proves the server went down under the round.
    recovery_requeue_statuses: FrozenSet[str] = SHUTDOWN_REQUEUE_STATUSES

    #: The terminal writer asks whether the server was going down before
    #: it calls the round's death a crash.  ``False`` reproduces the
    #: incident's second defect.
    crash_writer_checks_shutdown: bool = True

    #: The terminal writer asks whether the operator stopped the round.
    crash_writer_checks_operator_cancel: bool = True

    #: The shutdown's checkpoint sweep covers the VERIFICATION side: it
    #: leaves the in-flight verification plan the checkpoint on disk
    #: (``backend/shutdown_checkpoint.py``), which is the durable evidence
    #: the terminal writer reads.  ``False`` leaves the writer without any
    #: proof that the shutdown took the round down, so the round the
    #: shutdown killed is written out as a crash.
    #:
    #: The per-plan MARK is a separate mechanism (it lives in
    #: ``server._begin_shutdown``), and the two are separate on purpose:
    #: the mark says the shutdown took this plan down, the checkpoint is
    #: the proof that outlives the process.
    shutdown_writes_verification_checkpoint: bool = True

    #: The terminal writer reads the run's start stamp through the loader
    #: that needs a runtime blob.  ``False`` is correct: the writer's
    #: evidence must not depend on a blob the normal flow never writes.
    writer_evidence_requires_runtime_state: bool = False

    #: The terminal writer refuses every terminal, including the crash
    #: verdict of a worker that really died.  ``False`` is correct: the
    #: shutdown handling must not swallow the genuine crashes -- that is
    #: the other half of P3, and the way a fix "goes too far" turns a
    #: broken plan into a plan that never says anything again.
    crash_writer_suppresses_genuine_crashes: bool = False


# ---------------------------------------------------------------------------
# The model
# ---------------------------------------------------------------------------


class Model:
    """The protocol's transition relation.

    Every action has a guard (when it applies) and an effect (what it
    changes).  The checker enumerates every action at every reachable
    state, so every interleaving the protocol allows is explored.
    """

    #: The action names, in the order the checker tries them.  The order is
    #: fixed so that "the shortest counterexample" is a stable answer and
    #: not an artefact of set iteration order.
    ACTIONS: Tuple[str, ...] = (
        "lifecycle_start",
        "start_round",
        "vp_done",
        "verdict_passed",
        "verdict_failed",
        "quota_park",
        "start_repair",
        "start_rerun",
        "loop_stop",
        "operator_stop",
        "worker_dies_nonzero",
        "worker_exit_after_shutdown",
        "worker_exit_after_cancel",
        "shutdown_begin",
        "crash_verdict_writer",
        "process_crash",
        "boot_recover_scan",
        "boot_reconcile",
    )

    def __init__(self, config: Optional[ModelConfig] = None) -> None:
        self.config = config or ModelConfig()

    # -- the starting point ------------------------------------------------

    def initial_state(self) -> ModelState:
        """A plan waiting in the queue, with nothing running."""
        return ModelState(
            phase="queued",
            verification_status="not_started",
            stop_reason=None,
            runtime_state_present=False,
            checkpoint=None,
            run_started_at=None,
            boot_state=BOOT_UP,
            memory_state_rebuilt=False,
            worker=WORKER_IDLE,
            shutdown_flag=False,
            verification_shutdown_mark=False,
            operator_cancel=False,
            now=0,
        )

    # -- the transition relation -------------------------------------------

    def successors(self, state: ModelState) -> List[Tuple[str, ModelState]]:
        """Every ``(action, next state)`` that applies to ``state``.

        The order is the model's fixed action order, so the checker's
        traces are reproducible.
        """
        out: List[Tuple[str, ModelState]] = []
        for action in self.ACTIONS:
            handler = getattr(self, "_do_" + action)
            nxt = handler(state)
            if nxt is not None and nxt != state:
                out.append((action, nxt))
        return out

    # -- the lifecycle -----------------------------------------------------

    def _do_lifecycle_start(self, s: ModelState) -> Optional[ModelState]:
        """The scheduler picks the plan up and it starts executing."""
        if s.boot_state != BOOT_UP or s.phase != "queued" or s.worker != WORKER_IDLE:
            return None
        return replace(s, phase="executing")

    def _do_start_round(self, s: ModelState) -> Optional[ModelState]:
        """A verification round starts: the run's start stamp is written."""
        if s.boot_state != BOOT_UP or s.worker != WORKER_IDLE:
            return None
        if s.shutdown_flag:
            # The server is on its way out: it starts no new round.
            return None
        if s.phase not in _ROUND_START_PHASES:
            return None
        now = s.now + 1
        return replace(
            s,
            phase="verification_running",
            verification_status="running",
            stop_reason=None,
            worker=WORKER_RUNNING,
            operator_cancel=False,
            run_started_at=now,
            now=now,
        )

    def _do_vp_done(self, s: ModelState) -> Optional[ModelState]:
        """A verification point finished.

        No protocol fact changes: the round is still running and the
        round's verdict has not been written yet.  The action exists
        because the real round has one, and because a checker that never
        models "the round is still going" cannot tell a live round from a
        dead one.
        """
        if s.worker != WORKER_RUNNING or s.verification_status != "running":
            return None
        return replace(s)

    def _do_verdict_passed(self, s: ModelState) -> Optional[ModelState]:
        """The round reached a passing verdict.

        A pass is never refused: a round that finished has a verdict worth
        keeping, even if the server went down a moment later.
        """
        if s.worker != WORKER_RUNNING or s.verification_status != "running":
            return None
        return replace(
            s,
            phase="verification_passed",
            verification_status="passed",
            stop_reason=None,
            worker=WORKER_IDLE,
        )

    def _do_verdict_failed(self, s: ModelState) -> Optional[ModelState]:
        """The round reached a failing verdict of its own.

        This is the ROUND's verdict, not the crash writer's terminal: the
        two are different writers and the protocol constrains them
        differently.  The round's own failure is not gated on the
        shutdown -- a round that produced a verdict was not interrupted by
        the shutdown.

        That is also what keeps the boot-time repair reachable: a row that
        says ``failed`` while a fresh shutdown checkpoint lies on disk is
        exactly the shape the startup scan has to recognise and undo.
        """
        if s.worker != WORKER_RUNNING or s.verification_status != "running":
            return None
        return replace(
            s,
            phase="verification_failed",
            verification_status="failed",
            stop_reason=ROUND_FAILED_STOP_REASON,
            worker=WORKER_IDLE,
        )

    def _do_quota_park(self, s: ModelState) -> Optional[ModelState]:
        """The round parks because every provider is out of capacity.

        The park is the one writer that fills the row's ``runtime_state``
        blob (the quota-park metadata lives there), so this is the one
        action after which ``runtime_state_present`` is true.
        """
        if s.worker != WORKER_RUNNING or s.verification_status != "running":
            return None
        return replace(
            s,
            phase="verification",
            verification_status="waiting_for_quota",
            stop_reason=None,
            runtime_state_present=True,
            worker=WORKER_IDLE,
        )

    def _do_start_repair(self, s: ModelState) -> Optional[ModelState]:
        """The auto-loop starts a repair execution for the failed round.

        The PHASE says what the plan is doing (``verification_repairing``);
        the STATUS says what the row carries.  The row still carries the
        round's own verdict while the repair runs -- the repair is the
        executor's work, and nothing rewrites the round's verdict until the
        next round starts (``VerificationRepository.init_round``).

        The words ``repairing`` / ``rerunning`` are in no vocabulary the
        persisted column accepts, so the model does not speak them: the
        repair phase is a ``failed`` row, and the next round is a
        ``running`` one.
        """
        if s.boot_state != BOOT_UP or s.worker != WORKER_IDLE:
            return None
        if s.shutdown_flag:
            # The server is on its way out: it starts no new cycle.
            return None
        if s.phase != "verification_failed" or s.verification_status != "failed":
            return None
        return replace(
            s,
            phase="verification_repairing",
            stop_reason=None,
            worker=WORKER_RUNNING,
        )

    def _do_start_rerun(self, s: ModelState) -> Optional[ModelState]:
        """The repair finished and the verification runs again.

        The next round starts the way every round starts: the row goes
        back to ``running`` and the run's start stamp is rewritten
        (``init_round``).
        """
        if s.boot_state != BOOT_UP or s.worker != WORKER_IDLE:
            return None
        if s.shutdown_flag:
            # The server is on its way out: it starts no new round.
            return None
        if s.phase != "verification_repairing" or s.verification_status != "failed":
            return None
        now = s.now + 1
        return replace(
            s,
            phase="verification_running",
            verification_status="running",
            stop_reason=None,
            worker=WORKER_RUNNING,
            run_started_at=now,
            now=now,
        )

    def _do_loop_stop(self, s: ModelState) -> Optional[ModelState]:
        """The round gives up (its round budget ran out)."""
        if s.boot_state != BOOT_UP or s.worker != WORKER_IDLE:
            return None
        if s.phase not in {
            "verification_running",
            "verification_failed",
            "verification_repairing",
        }:
            return None
        return replace(
            s,
            phase="verification_loop_stopped",
            verification_status="loop_stopped",
            stop_reason=MAX_ROUNDS_STOP_REASON,
        )

    def _do_operator_stop(self, s: ModelState) -> Optional[ModelState]:
        """The operator stops the round.

        The operator's stop is a fact the crash writer has to respect: a
        round somebody stopped on purpose did not crash.  The worker is
        still winding down, so the round's exit still has to be
        classified -- by the cancel branch, not the crash branch.

        The stop also leaves a checkpoint of its own, with the reason a
        person-requested stop writes (``pause_state``'s ``user_requested``).
        That is the checkpoint the startup scan must NOT treat as evidence
        of a server shutdown: the reason is not the server's.
        """
        if s.worker != WORKER_RUNNING:
            return None
        now = s.now + 1
        return replace(
            s,
            phase="stopped",
            verification_status="loop_stopped",
            stop_reason=OPERATOR_CANCEL_STOP_REASON,
            operator_cancel=True,
            checkpoint=Checkpoint(
                kind=VERIFICATION_CHECKPOINT_KIND,
                reason=USER_REQUESTED_STOP_REASON,
                paused_at=now,
            ),
            now=now,
        )

    # -- the exits ---------------------------------------------------------

    def _do_worker_dies_nonzero(self, s: ModelState) -> Optional[ModelState]:
        """The worker died on its own: neither the shutdown nor the
        operator caused it.  This is a real crash."""
        if s.worker != WORKER_RUNNING:
            return None
        if s.shutdown_flag or s.operator_cancel:
            return None
        return replace(s, worker=WORKER_EXITED_CRASH)

    def _do_worker_exit_after_shutdown(self, s: ModelState) -> Optional[ModelState]:
        """The server's own SIGTERM ended the worker.

        The operator's stop ends the round first when it came first: the
        operator's stop kills the worker itself, so the exit that follows
        belongs to the operator, not to the shutdown -- whichever signal
        the process happens to see last.
        """
        if s.worker != WORKER_RUNNING or not s.shutdown_flag:
            return None
        if s.operator_cancel:
            return None
        return replace(s, worker=WORKER_EXITED_SHUTDOWN)

    def _do_worker_exit_after_cancel(self, s: ModelState) -> Optional[ModelState]:
        """The worker's exit followed the operator's stop."""
        if s.worker != WORKER_RUNNING or not s.operator_cancel:
            return None
        return replace(s, worker=WORKER_EXITED_CANCEL)

    # -- the shutdown ------------------------------------------------------

    def _do_shutdown_begin(self, s: ModelState) -> Optional[ModelState]:
        """The server starts going down.

        Two things happen: the process-level flag goes up, and the
        checkpoint sweep writes a checkpoint for the plan if it was still
        in flight.  The sweep's rule is the status word it reads
        (``running`` for a verification, an execution in flight for the
        execution side), so a plan that was not running gets no
        checkpoint -- and the ``kind`` it gets is the one the plan was
        doing.

        The per-plan mark goes up with it: the shutdown took *this* plan
        down, and that is a fact about this plan, not about the process.
        The mark covers the plans that were in flight; the CHECKPOINT is
        the sweep's own half of that coverage, and the two live in
        different modules -- so one of them can be missing while the other
        is there.
        """
        if s.boot_state != BOOT_UP or s.shutdown_flag:
            return None
        in_flight = s.verification_status in IN_FLIGHT_STATUSES
        if in_flight and self.config.shutdown_writes_verification_checkpoint:
            kind = VERIFICATION_CHECKPOINT_KIND
        elif s.phase == "executing":
            kind = EXECUTION_CHECKPOINT_KIND
        else:
            kind = None
        now = s.now + 1
        # The sweep only writes for the plans it finds in flight; a plan
        # it does not cover keeps the checkpoint it already had (the
        # operator's own stop, say).  The sweep does not erase it.
        checkpoint = (
            Checkpoint(kind=kind, reason=SHUTDOWN_STOP_REASON, paused_at=now)
            if kind is not None
            else s.checkpoint
        )
        return replace(
            s,
            shutdown_flag=True,
            verification_shutdown_mark=in_flight,
            checkpoint=checkpoint,
            now=now,
        )

    # -- the terminal writer -----------------------------------------------

    def _do_crash_verdict_writer(self, s: ModelState) -> Optional[ModelState]:
        """The terminal writer classifies the worker's exit and writes the
        verdict.

        Three branches, in the order the production writer asks its
        questions:

        1. the server was going down and it took THIS plan down -> the
           round was interrupted, not failed.  The writer writes nothing:
           the round stays ``running`` and the checkpoint on disk is the
           evidence.  The startup scan requeues it from that checkpoint.
        2. the operator stopped the round -> it was interrupted, not
           failed.  The writer writes nothing; the operator's stop already
           wrote the interrupted outcome.
        3. anything else -> the worker really died.  The writer writes the
           crash terminal: ``failed`` + ``post_repair_verification_crashed``.

        The evidence branch reads the DURABLE evidence -- the fresh
        verification shutdown checkpoint on disk -- and not the in-process
        per-plan mark.  That is what the production terminal writer reads
        (``_refuse_shutdown_interrupted_terminal``), and the difference
        matters: the mark dies with the process, while the write it
        guards outlives it.

        The writer's evidence has to be readable to be believed.  When the
        protocol routes that evidence through the loader that needs a
        runtime blob, a plan without one cannot prove anything -- which is
        the second half of the 2026-12-23 incident.
        """
        if s.worker not in {
            WORKER_EXITED_CRASH,
            WORKER_EXITED_SHUTDOWN,
            WORKER_EXITED_CANCEL,
        }:
            return None

        evidence = s.durable_shutdown_evidence
        if self.config.writer_evidence_requires_runtime_state and not s.runtime_state_present:
            # The evidence cannot be read: the reader needed a runtime
            # blob the normal flow never writes.
            evidence = False

        if s.worker == WORKER_EXITED_SHUTDOWN:
            if self.config.crash_writer_checks_shutdown and evidence:
                # Interrupted, not failed: nothing is written.
                return replace(s, worker=WORKER_IDLE)
            return self._write_crash_terminal(s)
        if s.worker == WORKER_EXITED_CANCEL:
            if self.config.crash_writer_checks_operator_cancel:
                return replace(s, worker=WORKER_IDLE)
            return self._write_crash_terminal(s)
        if self.config.crash_writer_suppresses_genuine_crashes:
            # The writer refuses every terminal.  This is what a fix that
            # "goes too far" looks like: the plan stops saying anything.
            return replace(s, worker=WORKER_IDLE)
        return self._write_crash_terminal(s)

    @staticmethod
    def _write_crash_terminal(s: ModelState) -> ModelState:
        return replace(
            s,
            phase=CRASH_TERMINAL_PHASE,
            verification_status="failed",
            stop_reason=CRASH_TERMINAL_STOP_REASON,
            worker=WORKER_IDLE,
        )

    # -- the process boundary ----------------------------------------------

    def _do_process_crash(self, s: ModelState) -> Optional[ModelState]:
        """The process goes away.

        Everything volatile is lost; everything the plan's row and the
        checkpoint file carry survives.  A graceful shutdown exit is the
        same thing to this model: the next thing that happens is a boot.
        """
        if s.boot_state == BOOT_DOWN:
            return None
        return replace(
            s,
            boot_state=BOOT_DOWN,
            memory_state_rebuilt=False,
            worker=WORKER_IDLE,
            shutdown_flag=False,
            verification_shutdown_mark=False,
            operator_cancel=False,
        )

    def _do_boot_recover_scan(self, s: ModelState) -> Optional[ModelState]:
        """The startup scan walks the plans directory.

        For each plan it reads the row and the checkpoint, and asks the
        one question that decides the plan's fate: *did the server go down
        under this round?*

        * The row has to be READABLE.  The scan reads the plan's own
          runtime state first; when that answers nothing, the row is read
          again through the reader that does not depend on the optional
          column -- but only when the plan carries a shutdown checkpoint
          to look for.  A scan that may only read rows that carry a
          runtime blob makes a plan without one invisible, checkpoint
          included: that is the 2026-12-23 incident.
        * If the row says the round was in flight (or was left ``failed``
          by a second writer racing the shutdown) and the checkpoint is a
          FRESH verification checkpoint written by a shutdown, the plan
          goes back to the queue -- and the erroneous terminal is cleared
          with it, because a row that still says ``failed`` is what the
          next boot re-matches.
        * A ``running`` round is restored into memory (marked as
          recovered) when the scan has something to restore it FROM: the
          plan's runtime state, or the shutdown checkpoint that proves
          the round was interrupted.  A ``running`` row with neither is a
          STALE row -- a row that says ``running`` while the plan is
          doing something else -- and the scan leaves it alone on
          purpose.
        * Every other status is left alone.
        """
        if s.boot_state != BOOT_DOWN:
            return None

        rebuilt = False
        status = s.verification_status
        phase = s.phase
        stop_reason = s.stop_reason
        new_status = status

        readable = s.runtime_state_present or (
            s.checkpoint_is_verification_shutdown
            and not self.config.recovery_reads_requiring_runtime_state
        )
        if readable:
            shutdown_interrupted = (
                status in self.config.recovery_requeue_statuses
                and s.checkpoint_is_verification_shutdown
                and s.checkpoint_is_fresh
            )
            if shutdown_interrupted:
                phase = "queued"
                if status == "failed":
                    # The erroneous terminal goes with the requeue.
                    new_status = "pending"
                    stop_reason = None
                if status == "running":
                    # The interrupted round is restored into memory as
                    # well: the round that was in flight is still the
                    # plan's round, and the queue is where it waits.
                    rebuilt = True
            elif s.runtime_state_present and status == "running":
                # A running round with a runtime state to restore it
                # from is restored into memory, exactly as the startup
                # scan restores it.
                rebuilt = True

        return replace(
            s,
            phase=phase,
            verification_status=new_status,
            stop_reason=stop_reason,
            boot_state=BOOT_SCANNED,
            memory_state_rebuilt=rebuilt,
        )

    def _do_boot_reconcile(self, s: ModelState) -> Optional[ModelState]:
        """The second boot pass: the divergent-verdict reconciliation.

        A plan whose phase says a round is live while its row says the
        round is over is a plan whose phase is a lie; it goes back to the
        queue so the scheduler can see it.
        """
        if s.boot_state != BOOT_SCANNED:
            return None
        phase = s.phase
        if (
            s.phase == "verification_running"
            and s.verification_status not in IN_FLIGHT_STATUSES
            and not s.memory_state_rebuilt
        ):
            phase = "queued"
        return replace(s, phase=phase, boot_state=BOOT_RECONCILED)


# ---------------------------------------------------------------------------
# State identity
# ---------------------------------------------------------------------------


def canonical_key(state: ModelState) -> Tuple:
    """The state's identity, with its timestamps ranked instead of counted.

    Two states that differ only in how far the logical clock had run are
    the same state: the protocol only ever compares timestamps with each
    other, so the *order* is the fact and the absolute values are not.
    Ranking them keeps the exploration finite without weakening any
    invariant.
    """
    stamps = [state.now]
    if state.run_started_at is not None:
        stamps.append(state.run_started_at)
    if state.checkpoint is not None:
        stamps.append(state.checkpoint.paused_at)
    rank = {value: index for index, value in enumerate(sorted(set(stamps)))}
    checkpoint = state.checkpoint
    return (
        state.phase,
        state.verification_status,
        state.stop_reason,
        state.runtime_state_present,
        None if checkpoint is None else (
            checkpoint.kind,
            checkpoint.reason,
            rank[checkpoint.paused_at],
        ),
        None if state.run_started_at is None else rank[state.run_started_at],
        state.boot_state,
        state.memory_state_rebuilt,
        state.worker,
        state.shutdown_flag,
        state.verification_shutdown_mark,
        state.operator_cancel,
    )


# ---------------------------------------------------------------------------
# The invariants
# ---------------------------------------------------------------------------

#: A state invariant returns ``None`` when it holds and a string describing
#: the violation when it does not.
StateInvariant = Callable[[ModelState, Model], Optional[str]]

#: A transition invariant returns ``None`` when it holds and a string
#: describing the violation when it does not.
TransitionInvariant = Callable[[ModelState, ModelState, str, Model], Optional[str]]


def p1_fresh_checkpoint_is_requeued(state: ModelState, model: Model) -> Optional[str]:
    """P1 -- a fresh shutdown checkpoint requeues the plan.

    After the startup scan has run, a plan whose row says the round was
    in flight (or was left ``failed`` by a second writer racing the
    shutdown) and whose checkpoint on disk is a fresh, verification-kind,
    server-shutdown checkpoint must be back in the queue -- and must not be
    sitting in a terminal phase.

    A checkpoint that is stale, or that says another kind, or that carries
    another reason, is not evidence about this round and requeues nothing.

    The set of statuses the protocol requeues is the CONSTANT
    :data:`SHUTDOWN_REQUEUE_STATUSES`, never the model's configuration:
    the invariant states what the protocol requires, and the configuration
    is the implementation under test.  Reading the configuration here
    would make the invariant vacuous under exactly the mutation that
    drops ``failed`` from the set.
    """
    if state.boot_state not in {BOOT_SCANNED, BOOT_RECONCILED}:
        return None
    if state.verification_status not in SHUTDOWN_REQUEUE_STATUSES:
        return None
    if not state.checkpoint_is_verification_shutdown:
        return None
    if not state.checkpoint_is_fresh:
        return None
    if state.phase != "queued":
        return (
            "P1: a fresh verification shutdown checkpoint left the plan at "
            "phase=%r (status=%r) instead of requeueing it to 'queued'"
            % (state.phase, state.verification_status)
        )
    return None


def p2_no_crash_terminal_after_shutdown(
    before: ModelState, after: ModelState, action: str, model: Model
) -> Optional[str]:
    """P2 -- a shutdown never writes the crash terminal.

    Once the server's own shutdown ended the round, no later action may
    write ``failed`` + ``post_repair_verification_crashed``: the round was
    interrupted, not broken, and writing the crash terminal says the
    opposite.

    The premise is the shutdown's own per-plan proof: the worker's exit
    was the shutdown's kill, and the plan carries the mark that says the
    shutdown took **this** plan down.  The writer proves the interruption
    with the DURABLE evidence instead (the fresh verification shutdown
    checkpoint on disk), and the two coincide in a correct protocol: the
    shutdown covers exactly the plans it marks, and it covers them with a
    checkpoint.  A plan the shutdown did not take down -- a repair cycle
    the sweep never covered -- is not this invariant's business, exactly
    as it is not the writer's.

    A crash that happened BEFORE the shutdown is not this invariant's
    business either -- that round really did die (P3 covers it), and its
    worker did not exit as the shutdown's kill.
    """
    if not after.has_crash_terminal:
        return None
    if before.has_crash_terminal:
        return None
    if before.worker == WORKER_EXITED_SHUTDOWN and before.shutdown_evidence:
        return (
            "P2: the crash terminal %r was written after the shutdown "
            "ended the round (worker=%r)"
            % (CRASH_TERMINAL_STOP_REASON, before.worker)
        )
    return None


def p3_a_real_crash_still_writes_the_terminal(
    before: ModelState, after: ModelState, action: str, model: Model
) -> Optional[str]:
    """P3 -- a real crash is still a crash.

    The protocol's shutdown handling must not swallow the crashes: a
    worker that died on its own -- not the shutdown's kill, not the
    operator's stop -- still has to reach the crash terminal.  Without
    this, "never write the crash terminal" would be a trivially satisfied
    way to lose every genuine failure.
    """
    if action != "crash_verdict_writer":
        return None
    if before.worker != WORKER_EXITED_CRASH:
        return None
    if not after.has_crash_terminal:
        return (
            "P3: a genuine crash (worker=%r) did not reach the crash "
            "terminal" % (before.worker,)
        )
    return None


def p4_no_zombie_in_flight(state: ModelState, model: Model) -> Optional[str]:
    """P4 -- the boot leaves no zombie in-flight plan.

    A plan whose phase says ``verification_running`` while its row says
    ``running`` must, after the startup scan, either have its in-memory
    record rebuilt or have been requeued.  A plan that is neither is a
    plan the scheduler believes is live and that nothing is running: the
    verification_running-for-ever plan the recovery scan was written for.

    The premise is the scan's own: the scan rebuilds a round it has
    something to rebuild it FROM -- the plan's runtime state, or the
    shutdown checkpoint that proves the round was interrupted.  A
    ``running`` row with neither is a STALE row, and the production scan
    leaves it alone on purpose: a row that says ``running`` while the
    plan is doing something else is not a live round.  Such a row is not
    a zombie; it is a row nobody touched.
    """
    if state.boot_state not in {BOOT_SCANNED, BOOT_RECONCILED}:
        return None
    if state.phase != "verification_running":
        return None
    if state.verification_status != "running":
        return None
    if state.memory_state_rebuilt:
        return None
    if not (
        state.runtime_state_present
        or (state.checkpoint_is_verification_shutdown and state.checkpoint_is_fresh)
    ):
        # Nothing to rebuild the round from: the scan leaves the stale
        # row alone, and that is not a zombie.
        return None
    return (
        "P4: a zombie in-flight plan survived the boot (phase=%r, "
        "status=%r, rebuilt=%r)"
        % (state.phase, state.verification_status, state.memory_state_rebuilt)
    )


def p5_operator_cancel_is_not_a_crash(
    before: ModelState, after: ModelState, action: str, model: Model
) -> Optional[str]:
    """P5 -- an operator stop is not a crash.

    A round somebody stopped on purpose was interrupted, not broken: the
    writer must not write the crash terminal over it.
    """
    if not after.has_crash_terminal or before.has_crash_terminal:
        return None
    if before.worker == WORKER_EXITED_CANCEL:
        return (
            "P5: the crash terminal %r was written over a round the "
            "operator stopped" % (CRASH_TERMINAL_STOP_REASON,)
        )
    return None


#: The invariants of the protocol, as the correct model has to satisfy them.
STATE_INVARIANTS: Tuple[Tuple[str, StateInvariant], ...] = (
    ("P1", p1_fresh_checkpoint_is_requeued),
    ("P4", p4_no_zombie_in_flight),
)

TRANSITION_INVARIANTS: Tuple[Tuple[str, TransitionInvariant], ...] = (
    ("P2", p2_no_crash_terminal_after_shutdown),
    ("P3", p3_a_real_crash_still_writes_the_terminal),
    ("P5", p5_operator_cancel_is_not_a_crash),
)


# ---------------------------------------------------------------------------
# The checker
# ---------------------------------------------------------------------------


class StateSpaceExplosion(RuntimeError):
    """The exploration ran past its ceiling.

    Raised instead of hanging: a model that cannot be explored is a model
    whose invariants have not been proven anything.
    """


@dataclass(frozen=True)
class Violation:
    """One invariant broken by one reachable state or transition."""

    invariant: str
    detail: str
    trace: Tuple[str, ...]

    def __str__(self) -> str:
        return "%s: %s\n    trace: %s" % (
            self.invariant,
            self.detail,
            " -> ".join(self.trace) if self.trace else "(initial state)",
        )


@dataclass
class CheckResult:
    """What the checker found."""

    states: int
    transitions: int
    elapsed: float
    violations: Dict[str, Violation]
    reachable: Dict[Tuple, ModelState]

    def violated(self) -> List[str]:
        """The names of the invariants that were broken."""
        return sorted(self.violations)

    def trace_for(self, invariant: str) -> Tuple[str, ...]:
        """The shortest counterexample trace for one invariant."""
        violation = self.violations.get(invariant)
        return violation.trace if violation is not None else ()


def check_model(
    model: Model,
    state_invariants: Sequence[Tuple[str, StateInvariant]] = STATE_INVARIANTS,
    transition_invariants: Sequence[Tuple[str, TransitionInvariant]] = TRANSITION_INVARIANTS,
    max_states: int = MAX_STATES,
) -> CheckResult:
    """Explore every reachable state and check every invariant.

    Breadth-first, so the first counterexample found for an invariant is
    a shortest one.  States are identified by their canonical key, so the
    clock's absolute value never makes the search unbounded.

    Raises :class:`StateSpaceExplosion` when the state space runs past
    ``max_states`` -- a loud failure, never a hang.
    """
    started = time.monotonic()
    initial = model.initial_state()
    initial_key = canonical_key(initial)

    parents: Dict[Tuple, Optional[Tuple[Tuple, str]]] = {initial_key: None}
    reachable: Dict[Tuple, ModelState] = {initial_key: initial}
    violations: Dict[str, Violation] = {}
    transitions = 0

    def trace_for(key: Tuple) -> Tuple[str, ...]:
        actions: List[str] = []
        cursor: Optional[Tuple] = key
        while cursor is not None:
            step = parents.get(cursor)
            if step is None:
                break
            previous, action = step
            actions.append(action)
            cursor = previous
        actions.reverse()
        return tuple(actions)

    def record(name: str, detail: str, trace: Tuple[str, ...]) -> None:
        if name not in violations:
            violations[name] = Violation(
                invariant=name,
                detail=detail,
                trace=trace,
            )

    queue = deque([initial_key])
    while queue:
        key = queue.popleft()
        state = reachable[key]
        for name, invariant in state_invariants:
            detail = invariant(state, model)
            if detail is not None:
                record(name, detail, trace_for(key))
        for action, successor in model.successors(state):
            transitions += 1
            successor_key = canonical_key(successor)
            for name, invariant in transition_invariants:
                detail = invariant(state, successor, action, model)
                if detail is not None:
                    record(name, detail, trace_for(key) + (action,))
            if successor_key in parents:
                continue
            if len(parents) >= max_states:
                raise StateSpaceExplosion(
                    "the model's state space exceeded %d states; the "
                    "invariants have not been proven" % (max_states,)
                )
            parents[successor_key] = (key, action)
            reachable[successor_key] = successor
            queue.append(successor_key)

    return CheckResult(
        states=len(reachable),
        transitions=transitions,
        elapsed=time.monotonic() - started,
        violations=violations,
        reachable=reachable,
    )
