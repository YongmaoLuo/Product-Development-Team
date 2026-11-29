"""backend.plan_scheduler.commands — the four operator actions, as facts.

Background
----------
The operator has four things they can do to a plan from the scheduler
panel: **promote** it, **pause** it, **resume** it and **start** it.
The four mean four different things, and only one of them may ever
interrupt somebody else's work.

This module is the translation layer.  It takes the four actions and
turns them into **queue facts** — the queue row, the promotions — plus
**lifecycle calls** — stop, requeue.  It is deliberately not a second
policy: the rules it applies are the ones the rest of the scheduler
already speaks, and each of them is asked of the component that owns
it.

===================== ========================================= ==========
action                what it does                               may it
                                                                   interrupt
===================== ========================================= ==========
``promote``           moves the plan ahead in the queue           no
``pause``             parks the plan: it stops and gives its      no
                      slot back
``resume``            puts a stopped plan back at the head of     no
                      the queue
``start``             makes the plan the next one to run; frees   **yes**
                      a slot if the capacity is full
===================== ========================================= ==========

Who answers what
----------------
Every question this module asks has exactly one owner, and it asks the
owner rather than working the answer out a second time:

* **"is this plan running?"** — the facts reader.  Who holds compute
  is a plan fact, and the reader derives it from the plan tables.  The
  executor never keeps a copy of it, and never guesses it from the
  phase: a plan in ``executing`` whose process is gone is not running.
* **"how many plans hold compute?"** — the live-plan set: the facts'
  union of the execution side and the verification side, one plan once.
  It is the number the panel draws as "used" and the number the
  admission decides on, so the two cannot disagree about it.
* **"who may be interrupted?"** — the capacity ledger.  The candidate
  set is the ledger's: a plan that is working *and* has been running
  for at least ``M`` seconds.
* **"which of them do I interrupt?"** — the policy.  Among the
  candidates it is the one that stands **last in the line**: the plan
  with the largest priority number, and among the plans of that
  priority the one that has run the shortest.  The same rule the
  tick's convergence uses, so the two triggers that may interrupt
  somebody share one candidate set and one choice.
* **"may this plan move to another phase?"** — the lifecycle.  It owns
  the edge table; the executor asks it and takes the answer it gets.
  A second copy of the edges would be a second table that drifts.
* **"what is in the queue?"** — the store, which is the only writer of
  the queue table.
* **"how many plans may run, and how long is a young run protected?"**
  — the configuration.  Both numbers come out of **one** snapshot, and
  the snapshot is read at the moment the decision is made: it is the
  same reader the tick uses, so the two triggers that may interrupt
  somebody reach the same answer at the same moment instead of two
  answers from two snapshots.

The phase is never written here
-------------------------------
The phase is the state machine's to move, and the executor only ever
*asks* the lifecycle to move one.  A write of its own would be a second
writer of the plan's workflow state, and it would be a write that skips
the edge table — the very table that says which moves are legal.

The execution verdict
---------------------
There is one row the executor writes itself, and it writes it only when
a plan gives way: the **execution** row.  The verdict says the
execution is over — ``stopped``, with the pid cleared — and the reason
names the plan that took the place.  The row is the only place that says
"this plan is not working any more": the ledger reads it, the panel
reads it, and a row that still says ``running`` keeps a plan that gave
way counted as working, holding the room.

The write goes through the state machine's own repository — the owner of
the row, and of the rules that go with it (a terminal status clears the
pid; a missing row is not a row that was left behind) — so the executor
imports that repository at the top of the module rather than only to
recognise an exception.  The statement is the repository's; this module
runs no SQL of its own.

The outcomes
------------
The command answers with one of five words, and the set is closed:

``applied``
    The action was carried out.  The queue or the plan's state says so
    now.
``started``
    The start was carried out: the plan is at the head of the queue and
    the scheduler will run it — at once when a slot was free, and at
    the next tick once the interrupted plan's slot is really free.  A
    slot is released when the ledger *observes* that the plan is no
    longer working, never before, so the plan that asked to start waits
    for the slot to be really empty rather than for the stop request to
    be answered.
``blocked_by_capacity``
    The start could not be carried out: the capacity is full and there
    is nobody the rules allow to interrupt.  The plan stays at the head
    of the queue, waiting.
``conflict``
    The action does not apply to the plan as it is — it is running, or
    it is in a phase the action has no edge from.  Nothing happened.
``not_found``
    The scheduler does not know the plan.

A refusal says which one it is
------------------------------
The outcome is a word; the **detail** says what the word means here,
and a refusal that cannot be acted on is half an answer.  So the two
refusals a resume can give name the thing they are about:

* a plan whose **import failed** is a conflict that carries the reason
  the import refused it with, word for word — the plan is on disk with
  its material, and the reason is on its execution row;
* a plan whose **directory is on disk but which is not registered** is
  a not-found that says so — the material is there, and what is missing
  is the row behind it.

A plan that is not there at all is still ``no_such_plan``: that is the
answer every other caller relies on, and there is nothing in this
answer to change it.

A refusal is not one of the five
--------------------------------
The lifecycle answers 400, 404 and 409 in its own words, and those
words are the **caller's** answer — not a failure of the scheduler.  So
a refusal is not one of the five outcomes: it travels as
:class:`CommandRejected`, which carries the status, the detail and the
exception it came from, and the route turns it back into the status it
came with.  A fault that is not a refusal stays a fault: it is the
scheduler's own, and it is the scheduler's own word for it.

The transaction boundary
------------------------
The lifecycle calls open their own connection and write to the same
database, so the executor **never holds a write transaction across one**
— the facade's own write would block against it.  The queue writes and
the lifecycle calls are therefore separate transactions, in that order:
the facts are changed first, and the ledger is reconciled afterwards so
that "who holds compute" says what the plan facts say.

The eviction's own writes are **one** transaction: the verdict on the
execution row, the queue row and the spent promotion.  Either the plan
gave way and kept its place in the line, or none of it happened.

When the second transaction loses the race
-------------------------------------------
The queue write is a transaction of its own, and it can lose the race
for SQLite's write lock: the lock is held for the whole write
transaction, the second writer waits for it, and when the wait runs
out SQLite says ``database is locked`` and **the write did not happen**.

The phase was changed in the *first* transaction — the lifecycle's own,
committed before the queue write was attempted — so the plan is
already waiting, and only the queue row is missing.  A lock is the one
fault that can be waited out, and the reconciler is what waits it out:
so the answer is ``applied``, with a detail that names the queue row
that is still missing.  It is not a fault, because the fault says
nothing about the plan; and it is not a conflict, because the plan
really is waiting.  Any other fault of the write — a disk that is full,
a database that is corrupt — stays a fault: it is not a lock, and
nothing can be believed about the plan while the database cannot be
written.
"""

from __future__ import annotations

import contextlib
import logging
import sqlite3
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterator, List, Optional, Tuple

from .capacity import CapacityLedger, admit_plan
from .config import DEFAULT_CAPACITY, DEFAULT_MIN_RUNTIME_SECONDS
from .facts import IMPORT_FAILED_PHASE, QUEUED_PHASE
from .live_plans import live_plan_ids
from .policy import select_victim
from .retry import is_db_locked, retry_on_busy
from .store import SqliteSchedulerStore
from state_machine.repositories.execution_repository import (
    ExecutionRepository,
    PlanNotFoundError,
)

# The pause intent — the durable record of *why* a plan is not running.
# It lives in the pause-state layer, not here: this layer asks for the
# intent to be written and reads back what was written; the layer owns
# the file and the vocabulary of reasons.
import pause_state

log = logging.getLogger(__name__)

__all__ = [
    "APPLIED",
    "BLOCKED_BY_CAPACITY",
    "CONFLICT",
    "DATABASE_LOCKED_DETAIL",
    "NOT_FOUND",
    "OUTCOMES",
    "STARTED",
    "CommandExecutor",
    "CommandRejected",
    "CommandResult",
]


#: The action was carried out.
APPLIED = "applied"

#: The start was carried out: the plan is the next one to run.
STARTED = "started"

#: The start could not be carried out: the capacity is full and there is
#: nobody the rules allow to interrupt.
BLOCKED_BY_CAPACITY = "blocked_by_capacity"

#: The action does not apply to the plan as it is.
CONFLICT = "conflict"

#: The scheduler does not know the plan.
NOT_FOUND = "not_found"

#: Every outcome a command may report.  The set is closed on purpose: a
#: new word is a new situation, and a new situation needs a decision
#: nobody has made yet.
OUTCOMES = frozenset(
    {APPLIED, STARTED, BLOCKED_BY_CAPACITY, CONFLICT, NOT_FOUND}
)

#: The lifecycle's verdict when the plan's process is **still alive**:
#: the stop did not complete, so the plan did not stop.  There is
#: nothing to record, nothing to re-queue and no promotion to spend —
#: the eviction did not happen.
_KILL_INCOMPLETE = "kill_incomplete"

#: The detail a command answers with when the **database stayed busy**.
#:
#: The lifecycle writes to the state database, and the state database
#: is shared with every other writer in the process.  A write that
#: arrives while somebody else holds the write lock comes back as
#: SQLite's ``database is locked`` — a transient condition, not a fault
#: of the plan.  So the call is waited out and tried again; when the
#: attempts are spent the command answers with this detail.
#:
#: It has its own name because it is **not** one of the other
#: conflicts: the plan is pausable, its phase allows the pause, and
#: nobody refused anything.  The operator is told the truth — "the
#: database was busy" — and can try again, instead of being told that
#: the plan may not be paused.
DATABASE_LOCKED_DETAIL = "database_locked"

#: The detail an action answers with when its queue write could not take
#: SQLite's write lock: the plan is **waiting** — the phase says so, and
#: the phase was changed before the queue write was attempted — and the
#: queue row is still missing, so the reconciler will put it there.
_QUEUED_PENDING_RECONCILE = "queued_pending_reconcile"


class CommandRejected(Exception):
    """A refusal the lifecycle gave, on its way to the caller.

    The lifecycle answers 400, 404 and 409 in its own words, and those
    words are the **caller's** answer — not a failure of the scheduler.
    So a refusal is not swallowed, and it is not rewritten into an
    ambiguous word of the command's own vocabulary: it travels as this
    small translated form, and the route turns it back into the status
    it came with.

    It is deliberately **not** one of the five outcomes: an outcome says
    what an *action* did, and a refusal says that the action was not
    carried out at all.  The status carries the difference between "you
    sent something wrong", "there is no such plan" and "not now" —
    a difference a 500 would take away.

    Attributes:
        status_code: the status the refusal is answered with.
        detail: the body the refusal carries, unchanged.
        cause: the exception the refusal came from — the lifecycle's own.
    """

    def __init__(
        self,
        status_code: int,
        detail: Any = None,
        cause: Optional[BaseException] = None,
    ) -> None:
        """Hold the refusal's three parts.

        Args:
            status_code: the status the refusal is answered with.
            detail: the body the refusal carries, unchanged.
            cause: the exception the refusal came from.
        """
        self.status_code = int(status_code)
        self.detail = detail
        self.cause = cause
        super().__init__(
            "the lifecycle refused the command: {0} {1!r}".format(
                self.status_code, detail
            )
        )


# ---------------------------------------------------------------------------
# The configuration the decisions run with
# ---------------------------------------------------------------------------


def _config_provider_of(provider: Any) -> Optional[Callable[[], Any]]:
    """Return the callable that hands out the current configuration.

    Two shapes are accepted: a callable that returns a snapshot, and a
    **loader** — anything with a ``current()`` method, which is what
    :class:`~plan_scheduler.config.SchedulerConfigLoader` is.  A loader
    is asked for its snapshot rather than called, because the loader is
    the thing that knows whether the file changed since last time.

    ``None`` means "there is no configuration to read": the numbers the
    executor was built with stand in for it.
    """
    if provider is None:
        return None
    current = getattr(provider, "current", None)
    if callable(current):
        return current
    if callable(provider):
        return provider
    raise ValueError(
        "the command executor's configuration provider must be a "
        "callable or a loader with a current() method"
    )


def _setting_of(snapshot: Any, name: str) -> Any:
    """Read one setting out of a configuration snapshot.

    A snapshot is read by attribute — that is how
    :class:`~plan_scheduler.config.SchedulerConfig` carries its
    settings — and by key when it happens to be a mapping.  A setting
    the snapshot does not carry reads as ``None``: "not set", which is
    not the same as "set to nothing".
    """
    if snapshot is None:
        return None
    value = getattr(snapshot, name, None)
    if value is None:
        getter = getattr(snapshot, "get", None)
        if callable(getter):
            value = getter(name)
    return value


# ---------------------------------------------------------------------------
# The result
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CommandResult:
    """What one command did.

    Attributes:
        outcome: one of :data:`OUTCOMES` — the closed vocabulary above.
        command_id: the id of the row in ``scheduler_command`` that
            records this command.  The id space is never reused, so the
            command the operator issued at 14:03 stays unambiguous.
        detail: what the command did, in a short and stable wording —
            which plan was interrupted, which edge the plan took.  It
            explains the outcome; it does not replace it.
        plan_id: the plan the command was about.
        action: the action that was carried out — ``promote``, ``pause``,
            ``resume`` or ``start``.
    """

    outcome: str
    command_id: Optional[int] = None
    detail: Optional[str] = None
    plan_id: Optional[str] = None
    action: Optional[str] = None

    def __post_init__(self) -> None:
        """Refuse an outcome that is not one of the five words."""
        if self.outcome not in OUTCOMES:
            raise ValueError(
                "unknown command outcome: {0!r} (the vocabulary is {1!r})".format(
                    self.outcome, sorted(OUTCOMES),
                )
            )


# ---------------------------------------------------------------------------
# Reading the collaborators
# ---------------------------------------------------------------------------


def _connection_of(source: Any) -> Optional[sqlite3.Connection]:
    """Return the connection the collaborator reads on.

    The ledger, the facts reader and the executor have to see the same
    database: a ledger that reconciled another file would be
    reconciling a world of its own, and a command that wrote its queue
    row into another file would be commanding a queue nobody reads.
    """
    for name in ("conn", "_conn"):
        conn = getattr(source, name, None)
        if isinstance(conn, sqlite3.Connection):
            return conn
    return None


# ---------------------------------------------------------------------------
# Recognising the write lock
# ---------------------------------------------------------------------------


def _is_locked_error(exc: BaseException) -> bool:
    """Return whether the exception says the database was locked.

    SQLite takes its write lock for the whole write transaction, so a
    second writer waits for it — but the wait has a limit, and when the
    limit is reached SQLite says ``database is locked`` and **the write
    did not happen**.

    That is the one fault of a queue write that says nothing about the
    plan: the phase was changed in the lifecycle's own transaction,
    before the queue write was attempted, and the phase is the plan's
    state.  A lock is a thing that can be waited out, and the
    reconciler is what waits it out.

    Only SQLite's own lock message counts.  Another
    ``OperationalError`` — a disk that is full, a database that is
    corrupt — is a fault of the database itself, and it stays a fault:
    it is not a lock, and nothing about the plan can be believed while
    the database cannot be written.

    Args:
        exc: the exception the queue write raised.

    Returns:
        ``True`` when the write lost the race for the write lock.
    """
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    return "locked" in str(exc).lower()


# ---------------------------------------------------------------------------
# Joining the transaction that is already open
# ---------------------------------------------------------------------------


class _JoiningExecutionRepository(ExecutionRepository):
    """The execution repository, writing inside the transaction that is open.

    The repository opens a transaction of its own for every write
    (``BEGIN IMMEDIATE`` … ``COMMIT``), and SQLite refuses to nest
    transactions — the second ``BEGIN`` is an error, not a no-op.  The
    eviction writes its verdict **inside** the scheduler's own
    transaction, because the verdict, the queue row and the promotion
    are one fact: either the plan gave way and its place in the line
    was kept, or none of it happened.

    So the write joins the transaction that is already open.  Everything
    the repository knows how to do is kept — the whitelist of columns
    that may be written, the rule that a terminal status clears the
    pid, the ``updated_at``, the state-change hook — and only the
    transaction boundary is taken away: the boundary belongs to the
    store, which is the one that opens it, and the store's boundary
    rolls the work back when the body raises.

    The statement is still the repository's, too: it is assembled
    there, from the repository's own whitelist.  This module runs no
    SQL of its own, so no statement in it has a shape that depends on
    anything it was handed.
    """

    @contextlib.contextmanager
    def _txn(self) -> Iterator[sqlite3.Connection]:
        """Yield the connection without opening a transaction of its own.

        The transaction is already open — the store opened it — so
        there is nothing to begin, nothing to commit and nothing to
        roll back here.  The store's boundary does all three.
        """
        yield self._conn


# ---------------------------------------------------------------------------
# The executor
# ---------------------------------------------------------------------------


class CommandExecutor:
    """The four operator actions, translated into facts.

    Attributes:
        store: the scheduler's own store — the only writer of the queue,
            the slots and the command log.
        ledger: the capacity ledger — the authority on who holds
            compute and on who may be interrupted.
        lifecycle: the lifecycle facade — the only thing that stops a
            plan or moves it back to the waiting phase.
        facts: the reader that derives the plan facts.  It is the
            ledger's own reader unless another one is given: one truth,
            not two that can drift apart.
    """

    def __init__(
        self,
        store: SqliteSchedulerStore,
        ledger: CapacityLedger,
        lifecycle: Any,
        *,
        facts: Any = None,
        conn: Optional[sqlite3.Connection] = None,
        capacity: int = DEFAULT_CAPACITY,
        min_runtime_seconds: float = DEFAULT_MIN_RUNTIME_SECONDS,
        clock: Optional[Callable[[], float]] = None,
        config_provider: Any = None,
    ) -> None:
        """Bind the executor to its collaborators.

        Args:
            store: the scheduler's own store.
            ledger: the capacity ledger.
            lifecycle: the lifecycle facade.
            facts: the reader that derives the plan facts.
            conn: the connection to write on.
            capacity: how many plans may run at the same time.  It is
                the **fallback**: with a configuration provider it is
                read from the configuration instead, and this number
                only stands in when there is no provider.
            min_runtime_seconds: how long a young run is protected for
                — ``M``.  The fallback, in the same sense.
            clock: the source of "now", in epoch seconds.
            config_provider: the reader of the current configuration —
                a callable that returns a snapshot, or a loader with a
                ``current()`` method.  It is the **same** reader the
                tick uses, so the two triggers that may interrupt
                somebody read the same snapshot at the same moment and
                pick their victim from the same candidate set.
        """
        self._store = store
        self._ledger = ledger
        self._lifecycle = lifecycle
        self._facts = facts if facts is not None else getattr(
            ledger, "_facts", None
        )
        if self._facts is None:
            raise ValueError(
                "the command executor needs the facts reader: it is the "
                "only thing that knows which plans exist and which of "
                "them are working"
            )
        self._conn = conn if conn is not None else _connection_of(ledger)
        if self._conn is None:
            raise ValueError(
                "the command executor needs a connection: it writes the "
                "queue and the command log"
            )
        self._config_provider = _config_provider_of(config_provider)
        self._capacity = max(0, int(capacity))
        self._min_runtime = float(min_runtime_seconds)
        self._clock = clock if clock is not None else time.time

    # ------------------------------------------------------------------
    # The four actions
    # ------------------------------------------------------------------

    def promote(
        self, plan_id: str, *, command_id: Optional[int] = None
    ) -> CommandResult:
        """Move a plan ahead in the queue — and nothing else.

        A promotion is a **change of order**: it evicts nobody, it takes
        no slot, and it does not move the plan's phase.  That is what
        makes it safe to offer on a plan that is working — but a plan
        that *is* working cannot be promoted either, because it is not
        waiting in the queue and there is no order to move it in.  That
        is a conflict.

        Args:
            plan_id: the plan to promote.
            command_id: the command row to finish; a new one is written
                when it is omitted.

        Returns:
            The :class:`CommandResult`.
        """
        return self._command("promote", plan_id, command_id, self._do_promote)

    def pause(
        self,
        plan_id: str,
        *,
        reason: Optional[str] = None,
        source: Optional[str] = None,
        command_id: Optional[int] = None,
    ) -> CommandResult:
        """Park a plan: stop it, and let it give its slot back.

        A running plan is stopped through the lifecycle's existing stop
        path, and a plan that is waiting is taken out of the queue and
        parked — in both cases the plan ends up in ``stopped`` and it
        stops holding compute.  The phase is the lifecycle's to move; the
        executor only asks.

        The pause is **written down** as well as carried out: the reason
        goes into the pause-state layer, so a plan the framework-fix lane
        pushed aside is still parked after a restart instead of coming
        back running.  A reason outside the scheduler's closed vocabulary
        is refused before anything happens — a pause nobody can read back
        is a pause a restart would undo.

        Args:
            plan_id: the plan to pause.
            reason: why the plan is parked — one of the scheduler's own
                words.  The operator's own pause is the default.
            source: where the pause came from — the operator or the
                framework-fix lane.  Derived from the reason when it is
                not given.
            command_id: the command row to finish; a new one is written
                when it is omitted.

        Returns:
            The :class:`CommandResult`.
        """
        return self._command(
            "pause",
            plan_id,
            command_id,
            lambda pid: self._do_pause(pid, reason, source),
        )

    def resume(
        self, plan_id: str, *, command_id: Optional[int] = None
    ) -> CommandResult:
        """Put a stopped plan back at the head of the queue.

        A resume is a **wait**, not a take: the plan comes back first,
        and it comes back waiting for a slot.  It interrupts nobody and
        it takes no slot, so the only things it changes are the plan's
        phase — through the lifecycle — and its place in the queue.

        The answer is the **fact**, not the request: the resume is
        applied when the plan really came back — it is waiting in the
        queue, or the engine has already pulled it up.  A resume that
        did not bring the plan back is a conflict, and it names the
        phase the plan is really in.

        Args:
            plan_id: the plan to resume.
            command_id: the command row to finish; a new one is written
                when it is omitted.

        Returns:
            The :class:`CommandResult`.
        """
        return self._command("resume", plan_id, command_id, self._do_resume)

    def start(
        self, plan_id: str, *, command_id: Optional[int] = None
    ) -> CommandResult:
        """Make a plan the next one to run.

        A start is the **only** action that may interrupt somebody, and
        it does so only when the capacity is full and there is a victim
        the rules allow: a plan that has been running for at least ``M``
        seconds, and among those the one that stands last in the line:
        the largest priority number, and among those the shortest run.
        With no such victim the start does not happen — the plan stays
        at the head of the queue and the command answers
        ``blocked_by_capacity``.

        A plan that is parked is put back into the queue first, through
        the lifecycle's own edge.  The lifecycle accepts ``stopped``;
        the other parked phases the panel offers have no edge the
        lifecycle knows yet, and a plan in one of them is a conflict
        rather than a start that pretends to have happened.

        Args:
            plan_id: the plan to start.
            command_id: the command row to finish; a new one is written
                when it is omitted.

        Returns:
            The :class:`CommandResult`.
        """
        return self._command("start", plan_id, command_id, self._do_start)

    # ------------------------------------------------------------------
    # The actions themselves
    # ------------------------------------------------------------------

    def _do_promote(self, plan_id: str) -> Tuple[str, Optional[str]]:
        """Carry out a promotion; return the outcome and the detail."""
        phase = self._phase_of(plan_id)
        if phase is None:
            return NOT_FOUND, "no_such_plan"
        if self._is_running(plan_id):
            # A plan that is working is not waiting in the queue, so
            # there is no order to move it in.
            return CONFLICT, "running"
        if phase != QUEUED_PHASE:
            return CONFLICT, "phase:{0}".format(phase)

        with self._store.transaction(self._conn):
            self._ensure_queued(plan_id)
            order = self._store.promote(self._conn, plan_id)
        if order is None:
            return CONFLICT, "not_queued"
        return APPLIED, "promote_order:{0}".format(order)

    def _do_pause(
        self,
        plan_id: str,
        reason: Optional[str] = None,
        source: Optional[str] = None,
    ) -> Tuple[str, Optional[str]]:
        """Carry out a pause; return the outcome and the detail.

        The reason is checked **before** anything happens.  A pause whose
        reason cannot be written down is a pause a restart would undo:
        the plan would come back running while the answer said it was
        parked.  So a word outside the closed vocabulary is a conflict,
        and the plan is left alone.

        The lifecycle call is run through :func:`retry_on_busy`: the
        lifecycle writes to the shared state database, and a write that
        arrives while somebody else holds the write lock comes back as
        SQLite's ``database is locked``.  That is a transient condition,
        not a fault of the plan, so it is waited out and the pause is
        tried again.  When the attempts are spent the command is a
        conflict with the detail ``database_locked`` — its own name,
        because the plan may well be pausable and the database was busy.

        A lifecycle that answers "not ok" is **not** retried: the disk
        did not cooperate, and waiting does not make it cooperate.  Its
        own reason is the answer.

        The pause intent stays on disk when the pause may still be
        honoured: it is written before the plan is stopped, precisely
        because the process that does the stopping may be killed a moment
        later — and a database that stayed busy is exactly that kind of
        moment.  It is taken away when the plan is definitely not parked
        and is not going to be: a refusal (the phase does not allow the
        pause) and a plan that does not exist.  An intent that says "this
        plan is not supposed to be running" beside a plan that is running
        keeps a plan parked that nobody parked.
        """
        if self._phase_of(plan_id) is None:
            return NOT_FOUND, "no_such_plan"

        try:
            checked_reason = pause_state.checked_reason(reason)
            checked_source = pause_state.checked_source(checked_reason, source)
        except pause_state.PauseReasonError as exc:
            return CONFLICT, "unknown_reason:{0}".format(exc.value)

        # The intent is written **first**: it is the decision, and the
        # plan stopping is the decision being carried out.  A write that
        # fails does not stop the pause — the park still happens, and the
        # detail says the intent did not land, so the answer is honest
        # about what a restart will remember.
        intent = pause_state.write_pause(
            plan_id,
            checked_reason,
            source=checked_source,
            clock=self._clock,
        )

        try:
            result = retry_on_busy(lambda: self._lifecycle.pause_plan(plan_id))
        except Exception as exc:  # noqa: BLE001 — the type decides
            if is_db_locked(exc):
                # The database stayed busy: the pause did not happen — but
                # the intent **stays**.  The process that does the stopping
                # may be dead already, and the repair round still needs the
                # intent to tell a pause from a crash.  The answer says the
                # pause did not happen, in its own words.
                return CONFLICT, DATABASE_LOCKED_DETAIL
            # The plan was not parked, and it is not going to be: it must
            # not keep a pause intent that says it is.
            self._forget_pause_intent(plan_id)
            if self._is_not_found(exc):
                return NOT_FOUND, "no_such_plan"
            rejection = self._as_rejection(exc)
            if rejection is not None:
                # The lifecycle refused: the refusal is the caller's
                # answer, and it travels on as it came.
                raise rejection from exc
            raise
        if not getattr(result, "ok", True):
            # The plan was not parked, so it is not paused — and a plan
            # that is not paused must not carry an intent that says it
            # is.
            self._forget_pause_intent(plan_id)
            return CONFLICT, getattr(result, "detail", None) or "conflict"

        # The plan gave its slot back.  The ledger is the authority on
        # who holds compute, and it reads the plan facts — which the stop
        # has just changed.  Reconciling here is what makes the ledger
        # say what the facts say, instead of the next tick having to.
        self._ledger.reconcile()
        detail = getattr(result, "detail", None) or "paused"
        if not intent.get("persisted", False):
            # The park happened; the reason did not land on disk.  The
            # detail says so — a restart would not honour this pause.
            detail = "{0}:intent_not_persisted".format(detail)
        return APPLIED, detail

    def _forget_pause_intent(self, plan_id: str) -> None:
        """Take away a pause intent that does not describe the plan.

        The intent says the plan is not supposed to be running.  When the
        pause did not happen, that sentence is false, and a restart that
        read it would keep a plan parked that nobody parked.
        """
        pause_state.clear_pause(plan_id)

    def _do_resume(self, plan_id: str) -> Tuple[str, Optional[str]]:
        """Carry out a resume; return the outcome and the detail.

A resume takes the pause **away**: the plan is not parked any
        more, so the pause intent — the record that said it was — goes
        with it.  An intent left behind would keep the plan parked after
        a restart, long after the plan came back.

        The lifecycle call is run through :func:`retry_on_busy`, for
        the same reason the pause is: the lifecycle writes to the shared
        state database, and a locked database is a transient condition
        rather than a fault of the plan.  A lock that does not go away
        is a conflict with the detail ``database_locked``.

        A lifecycle that answers "not ok" is **not** retried — it has
        already said why, and that reason is the answer.
        """
        phase = self._phase_of(plan_id)
        if phase is None:
            return self._refuse_unknown_plan(plan_id)
        if phase == IMPORT_FAILED_PHASE:
            # The plan could not be imported: its directory is on disk
            # with the material that was imported, and it carries the
            # reason the import was refused with.  It is not a plan that
            # can be run, so it is not resumed — and the answer says
            # why, in the import's own words, because "this plan
            # cannot be resumed" is not something an operator can act
            # on.
            return CONFLICT, "plan is in import_failed: {0}".format(
                self._import_failed_reason(plan_id)
            )
        if self._is_running(plan_id):
            # A plan that is working has no "put it back to wait" to do.
            # It is also not parked, so any pause intent it still
            # carries is stale — and a stale intent would park it again
            # after a restart.
            self._forget_pause_intent(plan_id)
            return CONFLICT, "running"

        try:
            result = retry_on_busy(lambda: self._lifecycle.requeue_plan(plan_id))
        except Exception as exc:  # noqa: BLE001 — the type decides
            if self._is_not_found(exc):
                return NOT_FOUND, "no_such_plan"
            rejection = self._as_rejection(exc)
            if rejection is not None:
                # The lifecycle refused: the refusal is the caller's
                # answer, and it travels on as it came.
                raise rejection from exc
            if is_db_locked(exc):
                # The database stayed busy: the plan did not come back.
                return CONFLICT, DATABASE_LOCKED_DETAIL
            raise
        if not getattr(result, "ok", True):
            return CONFLICT, getattr(result, "detail", None) or "conflict"

        # Back to the head of the queue: the plan is waiting again, and
        # it is the next one to run.
        try:
            with self._store.transaction(self._conn):
                self._ensure_queued(plan_id)
                self._store.promote(self._conn, plan_id)
        except sqlite3.OperationalError as exc:
            if not _is_locked_error(exc):
                raise
            degraded = self._degrade_locked_write(plan_id)
            if degraded is None:
                # The phase does not say the plan is waiting, so the
                # lock is not the only thing that went wrong.  The
                # fault stays a fault.
                raise
            return degraded

        # The postcondition.  The facade's answer is a **request**, not a
        # fact: what counts is where the plan really is now.  A resume
        # that did not bring the plan back has to say so — an ``applied``
        # answer that is not backed by a fact loses the plan and tells
        # the operator it was fine.
        phase = self._phase_of(plan_id)
        if phase is None:
            # The plan is not there any more.
            return NOT_FOUND, "no_such_plan"
        if self._is_running(plan_id):
            # The engine pulled the plan up in the meantime: it is
            # working, so it was not lost.  The resume did what it came
            # to do — one moment later than it said.
            self._forget_pause_intent(plan_id)
            return APPLIED, "resumed"
        if phase != QUEUED_PHASE:
            # The phase did not move: the plan is not waiting, and
            # nothing is going to start it.  The detail names the phase
            # the plan is really in.
            return CONFLICT, "resume_not_queued:{0}".format(phase)
        if not self._is_queued(plan_id):
            # The phase says the plan is waiting, but the queue does not
            # hold it: the row is gone, so the plan waits nowhere.
            return CONFLICT, "resume_not_queued:queued"
        self._forget_pause_intent(plan_id)
        return APPLIED, "resumed"

    def _do_start(self, plan_id: str) -> Tuple[str, Optional[str]]:
        """Carry out a start; return the outcome and the detail."""
        phase = self._phase_of(plan_id)
        if phase is None:
            return NOT_FOUND, "no_such_plan"
        if self._is_running(plan_id):
            return CONFLICT, "running"

        if phase != QUEUED_PHASE:
            # The plan is parked.  The only way back into the queue is
            # the lifecycle's own edge, and the lifecycle owns the edge
            # table — so ask it and take the answer it gives.
            try:
                result = self._lifecycle.requeue_plan(plan_id)
            except Exception as exc:  # noqa: BLE001 — the type decides
                if self._is_not_found(exc):
                    return NOT_FOUND, "no_such_plan"
                rejection = self._as_rejection(exc)
                if rejection is not None:
                    # The lifecycle refused: the refusal is the caller's
                    # answer, and it travels on as it came.
                    raise rejection from exc
                raise
            if not getattr(result, "ok", True):
                return CONFLICT, getattr(result, "detail", None) or "conflict"

        # The plan is waiting, and it is the next one to run.
        try:
            with self._store.transaction(self._conn):
                self._ensure_queued(plan_id)
                self._store.promote(self._conn, plan_id)
        except sqlite3.OperationalError as exc:
            if not _is_locked_error(exc):
                raise
            degraded = self._degrade_locked_write(plan_id)
            if degraded is None:
                # The phase does not say the plan is waiting, so the
                # lock is not the only thing that went wrong.  The
                # fault stays a fault.
                raise
            return degraded

        # The capacity.  The start is the only action that may interrupt
        # somebody, and it does so only when the capacity is full and
        # there is a victim the rules allow to interrupt.  The capacity and ``M``
        # are read from the configuration **as it is now**: the tick
        # reads the same snapshot, and the two triggers that may
        # interrupt somebody have to pick their victim out of the same
        # candidate set at the same moment.
        capacity, min_runtime = self._current_settings()
        #
        # The capacity is compared against ``live_ids`` — the plans that
        # are working right now, which is the set the tick admits against
        # and the panel draws as "used" — and never against the ledger's
        # own count.  The ledger records the plans that went through the
        # scheduler's admission, so a plan that was started any other way
        # is working and is not in it: a ledger count says "there is
        # room" while the machine is full, and one more plan walks in
        # silently.  The ledger still names the candidates that may be
        # interrupted (``_select_victim``); it does not say how many
        # plans are working, and it must not decide that again.
        live_ids = self._live_plan_ids()
        admitted = admit_plan(
            plan_count=len(live_ids), capacity_total=capacity,
            requesting_plan_id=plan_id, live_ids=live_ids,
        )
        if admitted:
            return STARTED, "slot_free"

        victim = self._select_victim(min_runtime)
        if victim is None:
            # Everybody is inside the protected window.  The plan waits
            # at the head of the queue rather than interrupting work that
            # has not had its turn yet.
            return BLOCKED_BY_CAPACITY, "no_eligible_victim"

        if not self._evict(victim, plan_id):
            # The eviction did not happen: the victim is still working —
            # the process did not go away — so the room is not free and
            # the plan that asked keeps waiting.  The detail names the
            # plan that is still holding the room, because "the
            # capacity is full" on its own is not something the
            # operator can act on.
            return BLOCKED_BY_CAPACITY, "eviction_incomplete:{0}".format(victim)
        return STARTED, "evicted:{0}".format(victim)

    # ------------------------------------------------------------------
    # The eviction
    # ------------------------------------------------------------------

    def _select_victim(self, min_runtime: float) -> Optional[str]:
        """Return the plan that may be interrupted, or ``None``.

        The candidate set is the ledger's — a plan that is working and
        has been running for at least ``M`` seconds — and the choice
        among them is the policy's: the one that stands **last in the
        line** — the largest priority number, and among those the
        shortest run.  The tick's convergence asks the same two
        questions, so the two triggers that may interrupt somebody
        share one candidate set and one choice.

        The candidates are handed to the policy as the ledger gives
        them.  The executor does not rebuild the running set out of the
        slot rows: those rows say when the slot was taken, not how long
        the plan has been running — the runtime is measured from the
        plan's own start — and the runtime is what tells the plans of
        one priority apart.  A rebuilt set would pick the victim by
        when a slot was stamped rather than by how long the plan has
        been at it.  The slots are read once, by the ledger, and the
        whole answer comes off that one read.

        Args:
            min_runtime: ``M`` — the runtime a plan is protected for.
                It is handed in rather than read here, so that the
                threshold and the capacity the caller decided with come
                out of the **same** snapshot.
        """
        now = self._now()
        candidates = self._ledger.evictable(now, min_runtime)
        return select_victim({"running": candidates}, min_runtime)

    def _evict(self, victim: str, requester: str) -> bool:
        """Interrupt a running plan so that the plan that asked may run.

        The victim is stopped through the lifecycle's own stop path with
        ``requeue=True``: it is stopped **and** put back into the queue,
        so it keeps a place in the line instead of losing it.  Its queue
        row is kept — the number it holds is its place — and its
        promotion is spent, so an interrupted plan does not keep jumping
        the queue after it was interrupted.

        The stop is not a fact: the lifecycle answers with a **verdict of
        its own**, and the two verdicts mean two different things.

        * ``kill_incomplete`` — the process is still alive, so the plan
          did **not** stop.  Nothing is recorded, nothing is re-queued
          and no promotion is spent: the eviction did not happen, and
          the caller has to say so.  The plan that asked keeps waiting.
        * ``idle`` — there was nothing running here to stop, and the
          stop did not move the phase either.  The plan is not working,
          but it is not waiting either, and a plan that waits nowhere is
          a plan the panel cannot show.  So the plan goes back to
          waiting, through the lifecycle's own edge.

        The **verdict** is written on the victim's execution row: the
        execution is over (``stopped``, with the pid cleared) and the
        reason names the plan that took the place.  The row is the only
        place that says "this plan is not working any more" — the
        ledger reads it, the panel reads it — so a row that still says
        ``running`` keeps the plan counted as working and keeps its
        slot, and a plan that gave way is still holding the room.

        The victim's slot is **not** freed here.  A slot is released
        when the ledger observes that the plan is no longer working, and
        the ledger is the only thing that says who is working — the
        observation is the last thing the eviction does.

        Args:
            victim: the plan that gives way.
            requester: the plan that asked for the room.  It is named
                in the reason the victim's row carries.

        Returns:
            ``True`` — the eviction happened.  ``False`` — it did not:
            the victim is still working, and the caller has to answer
            the plan that asked accordingly.
        """
        try:
            result = self._lifecycle.stop_plan(victim, requeue=True)
        except Exception as exc:  # noqa: BLE001 — the type decides
            rejection = self._as_rejection(exc)
            if rejection is not None:
                # The lifecycle refused to stop the victim: that is the
                # lifecycle's answer, and it travels on as it came.
                raise rejection from exc
            raise

        detail = str(getattr(result, "detail", "") or "")
        if detail == _KILL_INCOMPLETE:
            # The process is still alive: the plan did not stop.  There
            # is no verdict to write, no place in the line to keep and
            # no promotion to spend — the eviction did not happen.
            return False

        if self._phase_of(victim) != QUEUED_PHASE:
            # The stop did not put the plan back into the waiting phase
            # — the ``idle`` branch leaves the phase where it was,
            # because there was nothing running here to stop.  The
            # lifecycle owns that edge, so ask it: a plan that is not
            # working and not waiting waits nowhere.
            try:
                requeued = self._lifecycle.requeue_plan(victim)
            except Exception as exc:  # noqa: BLE001 — the type decides
                rejection = self._as_rejection(exc)
                if rejection is not None:
                    raise rejection from exc
                raise
            if not getattr(requeued, "ok", True):
                # The lifecycle refused the edge: the plan is where it
                # was, and the eviction did not happen.
                return False

        with self._store.transaction(self._conn):
            # The verdict, the place in the line and the spent
            # promotion are one fact: either the plan gave way and its
            # place was kept, or none of it happened.
            self._write_eviction_verdict(victim, requester)
            self._ensure_queued(victim)
            self._store.consume_promotion(self._conn, victim)
        self._ledger.reconcile()
        return True

    def _write_eviction_verdict(self, victim: str, requester: str) -> None:
        """Write the eviction's verdict on the victim's execution row.

        The row says that the execution is over and why: ``stopped``,
        with the pid cleared — a terminal status means there is no
        executor process any more — and the reason naming the plan that
        took the place.

        A plan that has **no** execution row is not working either, and
        there is nothing to record the verdict on: the row is simply not
        there, and that is not a failure.  The write does not create
        one — a row that was never there is not a row that was left
        behind by a plan that gave way.
        """
        repository = _JoiningExecutionRepository(self._conn)
        try:
            repository.update_fields(
                victim,
                create_if_missing=False,
                exec_status="stopped",
                stop_reason="evicted:{0}".format(requester),
            )
        except PlanNotFoundError:
            # No row: there is nothing to write the verdict on, and a
            # plan without a row is not holding compute.
            return

    # ------------------------------------------------------------------
    # The settings the decision runs with
    # ------------------------------------------------------------------

    def _current_settings(self) -> Tuple[int, float]:
        """Return the capacity and ``M`` this decision runs with.

        Both numbers come out of **one** snapshot.  A reader that saw a
        new capacity next to an old minimum runtime would be deciding
        with two truths at once, and the tick — which reads the same
        snapshot — would be deciding with a third.  The two triggers
        that may interrupt somebody have to reach the same answer at
        the same moment, so they read the same snapshot.

        The numbers the executor was built with stand in when there is
        no provider: they are the settings as they were when it was
        built, and a caller with no configuration file has nothing
        better.  They also stand in for a setting the snapshot does not
        carry — a snapshot that says nothing about ``M`` leaves the
        previous ``M`` in place rather than guessing one.

        Returns:
            The capacity and the minimum runtime, in that order.
        """
        provider = self._config_provider
        if provider is None:
            return self._capacity, self._min_runtime

        try:
            snapshot = provider()
        except Exception as exc:  # noqa: BLE001 — the old settings stay
            log.warning(
                "the scheduler's configuration could not be read (%s); "
                "the previous settings are kept",
                exc,
            )
            return self._capacity, self._min_runtime

        capacity = _setting_of(snapshot, "capacity")
        if capacity is not None:
            try:
                self._capacity = max(0, int(capacity))
            except (TypeError, ValueError):
                log.warning(
                    "the scheduler's capacity (%r) is not a number; the "
                    "previous capacity is kept",
                    capacity,
                )
        min_runtime = _setting_of(snapshot, "min_runtime_seconds")
        if min_runtime is not None:
            try:
                self._min_runtime = float(min_runtime)
            except (TypeError, ValueError):
                log.warning(
                    "the scheduler's minimum runtime (%r) is not a number; "
                    "the previous minimum runtime is kept",
                    min_runtime,
                )
        return self._capacity, self._min_runtime

    # ------------------------------------------------------------------
    # The facts the executor reads
    # ------------------------------------------------------------------

    def _phase_of(self, plan_id: str) -> Optional[str]:
        """Return the phase the plan is in, or ``None`` when it has none.

        The phase is read from the plan facts and never written: it
        belongs to the state machine, and the only thing that moves one
        is the lifecycle.  ``None`` means the scheduler does not know
        this plan.
        """
        spec = self._facts.start_spec(plan_id)
        phase = spec.get("phase") if isinstance(spec, dict) else None
        return None if phase is None else str(phase)

    def _live_plan_ids(self) -> List[str]:
        """Return the ids of the plans that are working, each of them once.

        The live-plan set is the union of the execution side and the
        verification side, and a plan on both sides is **one** plan: it
        holds one slot, not two.  It is the set the tick admits against
        and the set the panel draws as "used", and it is put together by
        :func:`plan_scheduler.live_plans.live_plan_ids` — the one place
        that knows how a plan is counted — so the admission and the
        panel cannot disagree about how many plans are working.

        The ids come from the plan facts, and the facts reader carries
        the plans that are alive right now: a plan that was started
        outside the scheduler holds compute and is in this set even
        though the scheduler never gave it a slot.

        Returns:
            The ids of the working plans, sorted.  Empty when nothing is
            working.
        """
        facts_ids = [
            str(row.get("plan_id") or "")
            for row in self._facts.active_plans()
        ]
        return sorted(live_plan_ids(facts_ids, ()))

    def _refuse_unknown_plan(self, plan_id: str) -> Tuple[str, Optional[str]]:
        """Refuse a plan the scheduler does not know.

        Two situations, two answers.  A plan that has neither a
        registration nor a directory is not there at all.  A plan whose
        directory is on disk but whose row is not registered is an
        **orphan**: something is there and the scheduler cannot see it,
        and answering "no such plan" would send the operator looking
        for a plan that is right there on the disk — with the material
        that explains what happened sitting in the same directory.
        """
        if self._facts.plan_directory_exists(plan_id):
            return NOT_FOUND, "plan directory exists but is not registered"
        return NOT_FOUND, "no_such_plan"

    def _import_failed_reason(self, plan_id: str) -> str:
        """Return why the plan's import failed, in the import's own words.

        A plan that is registered as ``import_failed`` but carries no
        reason has still failed — the reason was simply not recorded.
        The answer says so rather than trailing a colon into nothing.
        """
        reason = self._facts.import_failed_reason(plan_id)
        if not reason:
            return "no reason recorded"
        return str(reason)

    def _is_running(self, plan_id: str) -> bool:
        """Return whether the plan is holding compute right now."""
        for row in self._facts.active_plans():
            if str(row.get("plan_id")) == plan_id:
                return True
        return False

    def _is_queued(self, plan_id: str) -> bool:
        """Return whether the plan has a row in the scheduler queue."""
        for row in self._store.list_queue(self._conn):
            if str(row["plan_id"]) == plan_id:
                return True
        return False

    def _ensure_queued(self, plan_id: str) -> None:
        """Give the plan a place in the queue if it has none.

        A plan that is already queued keeps its number **and its
        priority**: the queue row is the plan's place in the line, and
        re-queuing it must neither push it back nor demote it.
        """
        if self._is_queued(plan_id):
            return
        self._store.enqueue(self._conn, plan_id)

    # ------------------------------------------------------------------
    # The degraded answer
    # ------------------------------------------------------------------

    def _degrade_locked_write(
        self, plan_id: str
    ) -> Optional[Tuple[str, Optional[str]]]:
        """Return the answer for a queue write that lost the write lock.

        The phase is the plan's state, and it was moved in the
        lifecycle's **own** transaction — committed before the queue
        write was even attempted.  So a phase of ``queued`` says the
        plan is waiting, whatever the queue table says about it: the
        queue row is a fact the reconciler puts right, and the action
        has already done what it was asked to do.

        The answer says exactly that: ``applied``, with a detail that
        names the row that is still missing.

        Args:
            plan_id: the plan whose queue write was refused.

        Returns:
            The answer to give the caller, or ``None`` when the phase
            does not say the plan is waiting — in which case the caller
            raises the lock and the fault stays a fault.
        """
        if self._phase_of(plan_id) != QUEUED_PHASE:
            return None
        return APPLIED, _QUEUED_PENDING_RECONCILE

    # ------------------------------------------------------------------
    # The command log
    # ------------------------------------------------------------------

    def _command(
        self,
        action: str,
        plan_id: str,
        command_id: Optional[int],
        body: Callable[[str], Tuple[str, Optional[str]]],
    ) -> CommandResult:
        """Carry out an action and write the command down.

        The command is written with the outcome it got: the executor
        runs the command synchronously, so there is no window in which
        the command was accepted but not yet carried out.  A caller
        that recorded the request itself — the mailbox, which has to
        answer with a command id before the command has run — passes
        that id in, and the row is finished instead of written twice.
        """
        outcome, detail = body(plan_id)
        if command_id is None:
            command_id = self._store.record_command(
                self._conn, plan_id, action, outcome, detail,
            )
        else:
            self._store.finish_command(self._conn, command_id, outcome, detail)
        return CommandResult(
            outcome=outcome,
            command_id=command_id,
            detail=detail,
            plan_id=plan_id,
            action=action,
        )

    # ------------------------------------------------------------------
    # The small helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _is_not_found(exc: BaseException) -> bool:
        """Return whether the lifecycle said the plan is not there.

        The exception is the state machine's own, and it is imported
        here rather than at the top of the module: the command layer
        only needs the one class, and importing the whole repository
        layer to catch it would tie the scheduler package to the state
        machine for the sake of a single ``except``.
        """
        from state_machine.repositories.routing_repository import (
            PlanNotFoundError,
        )

        return isinstance(exc, PlanNotFoundError)

    @staticmethod
    def _as_rejection(exc: BaseException) -> Optional[CommandRejected]:
        """Return the refusal an exception carries, or ``None``.

        Two refusals are recognised, and they are the two the lifecycle
        speaks with a status of its own:

        * the ``HTTPException`` its handlers raise — the 400 and the 409
          they refused with, in their own words; and
        * the state machine's ``ConflictError`` — a CAS conflict, which
          is a 409.

        The third one — ``PlanNotFoundError`` — is **not** here: the
        executor answers it with its own word, ``not_found``, which the
        route already turns into a 404.

        Anything else is not a refusal: it is a fault, and a fault is
        not an answer.  The fault stays a fault.

        The two classes are imported here rather than at the top of the
        module, for the same reason :meth:`_is_not_found` imports its
        one: the command layer needs the classes to *recognise* a
        refusal, and nothing more.

        Args:
            exc: the exception the lifecycle raised.

        Returns:
            The :class:`CommandRejected` the exception carries, or
            ``None`` when it carries no refusal.
        """
        from fastapi import HTTPException
        from state_machine.repositories.routing_repository import ConflictError

        if isinstance(exc, HTTPException):
            return CommandRejected(exc.status_code, exc.detail, exc)
        if isinstance(exc, ConflictError):
            reason = getattr(exc, "reason", None) or str(exc)
            return CommandRejected(409, reason, exc)
        return None

    def _now(self) -> float:
        """The current moment, in epoch seconds."""
        value = self._clock() if callable(self._clock) else self._clock
        try:
            return float(value)
        except (TypeError, ValueError):
            return time.time()