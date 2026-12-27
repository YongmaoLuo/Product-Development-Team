"""The single write path for plan state.

Five places wrote ``plan_routing`` directly, each of them best-effort:
a write that failed did not stop the work, and two writers that
disagreed produced no signal at all — the disagreement only became
visible when a plan wedged.  This module is the door every state change
goes through, so that "the write did not land" is impossible to hide.

The contract
------------

``apply(plan_id, expect, transition, actor)`` is the only entry point.
It answers one question — *may this writer make this change right
now?* — and it answers it inside the transaction that performs the
change, so the answer and the change cannot disagree.

Three kinds of input, three kinds of answer:

``Expectation``
    What the caller believes to be true.  Each field is nullable and
    ``None`` means "this one is not checked": ``phase`` says *where* the
    plan is, ``version`` says *whether the caller's snapshot is still
    the current one*, ``epoch`` says *whether the caller still holds the
    right to write*, ``seq`` says *whether this fact has already been
    applied*.  A mismatch is reported, never repaired.

``Transition``
    What the caller wants to happen: the phase to move to (or ``None``
    for a write that does not move it), the other tables to write, the
    event to publish, and the reason — which lands in the audit trail.

``Actor``
    Who is writing.  The role goes into the audit row, so a row of the
    trail says *which* writer made a change, not just that one did.

Why the checks are per-field
----------------------------

A caller that read the phase and wants to write a task-level fact does
not need the version — the version moved when the sibling task landed,
and comparing it would turn two tasks finishing at the same time into a
spurious conflict.  The architecture separates the two questions on
purpose: **the version answers "is what I read still the latest", the
epoch answers "am I still allowed to write"**.  Collapsing them into
one number is what made the old best-effort writes conflict with each
other.

Two of them are refused outright rather than reported:

* an ``Expectation`` that checks **nothing** attached to a **phase
  change** is a ``ValueError`` — the phase is the one column every
  writer fights over, and "no precondition at all" is how two writers
  come to disagree;
* a table the authority does not know is a ``ValueError`` — the tables
  are a closed list, because a table that is written "just this once"
  is a table nobody reads.

What is written
---------------

The phase change, the version bump, the phase history and the audit row
land in **one transaction**.  That is the whole point of the audit
table living in the same database as the authority row: "the phase
moved" and "the move was recorded" are committed together or not at
all.  The audit trail records every attempt — including the refusals —
because a refusal that leaves no trace is a refusal nobody can learn
from.

The stage lifecycle
-------------------

``start_stage`` and ``finish_stage`` are the two narrow doors of one
executor's turn with a plan — the execution stage, the verification
stage, a repair stage.  ``start_stage`` mints a *generation*: the
counter in ``plan_routing.executor_epoch``, one more than the
generation before it, together with the opaque token the executor's
child process carries.  It hands back a ``StageHandle`` — the plan,
the role, the generation, the token — and ``finish_stage`` carries
that handle back.

The generation is checked against the row INSIDE the transaction that
performs the write.  A handle whose generation is not the current one
is discarded: nothing is written to the plan, the phase neither
advances nor retreats, and the attempt lands in the audit trail with
``STALE_EPOCH``.

A version cannot do this job.  The version answers "is what I read
still the latest"; the generation answers "am I still the one that is
running".  An executor that was superseded and wakes up afterwards
reads the latest version and would sail past a version check — and
the second ending inside one generation is not expressible as a
version at all, because the second ending can read the version the
first ending wrote.

Between those two ends the executor is a *process*, and the row has
to say so.  ``bind_pid`` writes the pid of that process — and the
moment it started — into the row of the generation the handle names.
It is a write *within* one generation: the generation counter does not
move, because the process being described is the process of the
generation that is already current.

``renew_lease`` extends the lease of that generation, but only while
the owner is still running.  A lease that keeps being renewed for a
process that has already exited is a plan that looks alive long after
nobody is working on it.  So the renewal is refused — the generation
may still be the current one, but the process behind it is gone, and
the two are different facts.  "The owner has exited" is not a *reason
code* of its own: a code is what a caller branches on, and the caller
here is asking "may I renew?".  The answer is no; the fact that made
it no travels in ``ApplyResult.detail``.

When the lease has run out AND the owner is gone, nobody is going to
write the ending any more: the executor died, and the recovery scan
that is asking about the lease is the only thing left that can answer.
So the authority infers the ending — the plan is moved to the terminal
phase its position allows, the generation is retired so that a late
executor holding the old handle cannot write anything, and the
inference goes into the audit trail with the facts it was made from.
That is the answer the recovery scan was missing: "is the owner still
there" is a question about the kernel, and the row now carries enough
to ask it.

Scope
-----

This module owns the *types* and the semantics of ``apply`` — single
threaded and concurrent alike — and the two stage doors that sit on
top of it.  The transaction boundary is here, and
so is the per-plan lock that serialises the writers of ONE plan while
leaving the writers of eight different plans to run at the same time.

Why the lock is per plan and not global
----------------------------------------

Eight plans are meant to run at once.  A single mutex around ``apply``
would make that goal fail quietly: the writes would still all land, and
the only symptom would be that the eight plans take as long as one.
So the lock is keyed by ``plan_id`` — two writers of the same plan
queue behind each other, two writers of different plans do not.

The database has its own opinion about this: SQLite allows one writer
per database, so the *transaction* of eight concurrent applies is
serialised whatever the authority does.  What the authority's lock
decides is whether the work AROUND the transaction — opening the
connection, the self-healing migration, the announcement that follows
the commit — happens one plan at a time or eight at a time.  It is the
latter, and a global lock would quietly undo it.

Two kinds of "somebody else is holding this plan"
--------------------------------------------------

* the *plan lock* is held by another writer of the same plan;
* the *database write lock* is held by anybody at all.

Both are the same refusal — ``PLAN_LOCK_TIMEOUT`` — because from the
caller's point of view they are the same fact: the write did not happen
because the plan was busy, and the caller is told so in the closed
vocabulary instead of being handed a raw ``sqlite3.OperationalError``.
The budget is the same for both: 5000 ms.

And the budget is the authority's own.  SQLite's busy handler is
entered more than once per attempt and every entry gets the full
timeout, so a five second budget handed to SQLite becomes a twelve
second wait — and a holder that keeps the lock for ten seconds would
be waited out rather than refused.  So the authority does not hand its
budget to SQLite: it looks again every few milliseconds and gives up
at its own deadline.  A plan that stays busy past the budget is
reported, not waited for.

Two rules of the existing codebase are deliberately NOT enforced here:

* the *execution gate* (a plan may not enter a verification phase
  before its dev tasks have run) lives in :meth:`plan_state.PlanState.
  transition_to` and needs the plan directory, not the database.  It
  stays where it is until it can be expressed declaratively;
* ``DEDICATED_PHASE_TRANSITIONS`` — the edges only a dedicated entry
  point may take — stay out of the generic door for the same reason
  they are out of ``POST /api/plan/{id}/phase``.

The dependency direction this module keeps: it imports the phase
vocabulary and the state-machine database layer, and nothing else.  It
imports no route module, no executor, no concurrency controller — a
write path that can be reached from anywhere is a write path that can
be bypassed from anywhere.
"""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

from config_paths import resolve_state_db_path
from phase_vocabulary import LEGACY_READY, QUEUED, normalize_waiting_phase
from plan_state import (
    LIVE_VERIFICATION_STATUSES,
    PHASE_TRANSITIONS,
    TERMINAL_PHASES,
    VALID_PHASES,
    VERIFICATION_PHASE_TRANSITIONS,
    terminal_verification_closure,
)
from state_machine.db.connection import open as open_state_db
from state_machine.db.schema import migrate as migrate_state_db

__all__ = [
    "Actor",
    "ApplyResult",
    "DISPATCH_PHASES",
    "EXECUTOR_IDENTITY_COLUMNS",
    "Expectation",
    "GENERATION_PHASES",
    "LEGACY_READY_TO_QUEUED_SQL",
    "ReasonCode",
    "STAGE_ROLES",
    "StageHandle",
    "StageRefused",
    "Transition",
    "admit_stage",
    "apply",
    "bind_pid",
    "bootstrap_plan",
    "check_generation",
    "db_path_of",
    "ensure_routing_row",
    "finish_stage",
    "is_dispatch_phase",
    "refusal_body",
    "renew_lease",
    "stage_epoch_for",
    "start_stage",
]


# ---------------------------------------------------------------------------
# The types
# ---------------------------------------------------------------------------


class ReasonCode(StrEnum):
    """The closed set of reasons the authority may refuse a write.

    It is closed on purpose: a caller that has to branch on the reason
    can enumerate every branch, and a new reason cannot appear under a
    caller that was not written for it.  ``str`` is mixed in so the code
    can go into a JSON envelope and out again unchanged.

    ``STATE_NOT_ALLOWED``
        The move is not legal from where the plan is — the phase is not
        the one the caller expected, or the target is not a phase, or
        the edge between them does not exist.
    ``EXECUTOR_RUNNING``
        Somebody else owns the plan right now.
    ``VERSION_CONFLICT``
        The caller's snapshot has fallen behind.
    ``STALE_EPOCH``
        The caller's generation is no longer the current one.
    ``PLAN_LOCK_TIMEOUT``
        Somebody else was holding the plan — another writer of the same
        plan, or the database's own write lock — for longer than the
        authority is willing to wait.

    There is no code for "the executor process has exited".  That is a
    fact about the *process*, not about the *plan*: a dead executor
    means the plan is not being worked on, and every refusal that
    depends on it is one of the codes above.  The fact itself is not
    lost — it travels in :attr:`ApplyResult.detail`, under the key
    ``reason`` — but it is not a code, because a code is what a caller
    branches on and "nobody is working on this plan any more" is not a
    decision anybody takes differently.
    """

    STATE_NOT_ALLOWED = "STATE_NOT_ALLOWED"
    EXECUTOR_RUNNING = "EXECUTOR_RUNNING"
    VERSION_CONFLICT = "VERSION_CONFLICT"
    STALE_EPOCH = "STALE_EPOCH"
    PLAN_LOCK_TIMEOUT = "PLAN_LOCK_TIMEOUT"


# ``EXECUTOR_EXITED`` used to be a code of its own, and it is not one
# any more: the executor process being gone is a fact about the
# *process*, not a reason to refuse, and it travels in
# :attr:`ApplyResult.detail` under the key ``reason`` instead.  What the
# refusal became is ``STATE_NOT_ALLOWED`` — the lease may not be
# extended for a process that is not there any more.
#
# The old name still resolves, and it resolves to the code that now
# covers its case, so a caller written against the six-value vocabulary
# keeps working instead of dying on an ``AttributeError``.  It is set
# after the class body on purpose: it is a name, not a member.
# ``ReasonCode`` iterates and ``ReasonCode.__members__`` both report
# the five codes above and nothing else — ``EXECUTOR_EXITED`` is not a
# sixth code, and no write ever produces it.
ReasonCode.EXECUTOR_EXITED = ReasonCode.STATE_NOT_ALLOWED


@dataclass(frozen=True)
class Expectation:
    """What the caller believes to be true, checked field by field.

    Every field is optional and ``None`` means "not checked":

    ``phase``
        The phase the caller read.  Checked against the row.
    ``version``
        The version the caller read.  Checked against the row — a
        caller whose snapshot has fallen behind gets
        ``VERSION_CONFLICT`` instead of overwriting somebody else's
        change.
    ``epoch``
        The generation the caller belongs to.  Checked against
        ``plan_routing.executor_epoch`` — a writer whose generation has
        been superseded gets ``STALE_EPOCH`` and its write is dropped.
    ``seq``
        The sequence number of the fact the caller is applying.  A
        sequence number that has already been applied is an idempotent
        replay: nothing is written, nothing is audited, the version does
        not move.
    """

    phase: Optional[str] = None
    version: Optional[int] = None
    epoch: Optional[int] = None
    seq: Optional[int] = None


@dataclass(frozen=True)
class Transition:
    """What the caller wants to happen.

    ``target_phase``
        The phase to move to, or ``None`` for a write that does not
        move the phase (a task-level fact, a metadata update).
    ``table_writes``
        The other tables to write, declared as
        ``{table: {column: value}}``.  The table names are a closed
        list; an unknown one is a ``ValueError``.
    ``event``
        The event to publish after the commit, or ``None``.  A mapping
        may carry a ``"kind"`` key to select the event kind; the rest
        is the payload.
    ``reason``
        Why this write happens.  It lands in the audit trail, which is
        the only place that says *why* a plan moved.
    ``completed_phases``
        The phase history the caller wants the row to carry, or
        ``None`` for "the history the authority derives from the move".
        The column belongs to the authority — nobody else writes it —
        but the caller states what it should say, because two callers
        mean different things by it: a phase move derives it from the
        edge, and a rewind truncates it.
    ``completed_phases_mode``
        How ``completed_phases`` combines with the history already on
        the row: ``"merge"`` (the default — the row keeps its entries
        and gains the incoming ones) or ``"replace"`` (the incoming
        list overwrites the column — the rewind).
    ``enforce_transition``
        Whether the move has to follow the frozen edge tables.  It
        does for a workflow transition.  It does **not** for a *mirror*
        write: a routing row that projects a decision somebody else
        already made (a crash recovery's ``force_set_phase``, the
        routing CAS, the verification sub-machine's own moves) has to
        be able to record that decision even when the workflow tables
        have no edge for it.  The edge tables are the workflow's
        vocabulary; the mirror writes the outcome of a decision that
        was taken elsewhere.
    """

    target_phase: Optional[str] = None
    table_writes: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    event: Optional[Mapping[str, Any]] = None
    reason: str = ""
    completed_phases: Optional[Sequence[str]] = None
    completed_phases_mode: str = "merge"
    enforce_transition: bool = True


@dataclass(frozen=True)
class Actor:
    """Who is writing.

    ``role`` names the kind of writer ("route", "execution",
    "verification", ...).  It is the column the audit trail carries, so
    a refusal can be traced to the writer that caused it — a divergence
    between two writers is only visible if both are named.

    ``pid`` and ``token`` identify the writing *process*; they are
    carried for the lifecycle calls (``start_stage`` / ``bind_pid``)
    that will mint and check the executor identity.
    """

    role: str
    pid: Optional[int] = None
    token: Optional[str] = None


@dataclass(frozen=True)
class ApplyResult:
    """What the authority decided.

    ``ok``
        Whether the write was applied.
    ``code``
        The reason the write was refused, or ``None`` when it was
        applied.  Always one of the :class:`ReasonCode` values.
    ``version``
        The version of the plan after the call — the committed version
        on success, the version that is actually there on a refusal.
    ``phase``
        The phase of the plan after the call, in the same sense.
    ``detail``
        The facts the refusal was made from.  It is the place where
        everything that is NOT a reason code lives: which phase was
        allowed, which pids were running, why a lease was not extended.
        The ``reason`` key of it is a short slug — ``executor_exited``,
        ``the plan has no routing row`` — that says what happened, so a
        refusal can be diagnosed without reading prose.
    """

    ok: bool
    code: Optional[ReasonCode] = None
    version: int = 0
    phase: Optional[str] = None
    detail: Optional[Mapping[str, Any]] = None

    def __repr__(self) -> str:
        """The shape the contract documents — with the detail only when
        there is one.

        ``detail`` is a MAP, and a map in a repr is a long unreadable
        blob in every traceback that mentions a result.  So the repr
        keeps the documented four-field shape when there is nothing to
        say, and grows a ``detail=`` only when the refusal actually
        carries facts.  The facts themselves are in the audit row as
        well, so nothing is lost by keeping them out of the repr.
        """
        head = (
            f"ApplyResult(ok={self.ok!r}, code={self.code!r}, "
            f"version={self.version!r}, phase={self.phase!r}"
        )
        if self.detail is None:
            return f"{head})"
        return f"{head}, detail={self.detail!r})"


@dataclass(frozen=True)
class StageHandle:
    """The identity of one stage run.

    A *stage* is one executor's turn with a plan: the execution stage,
    the verification stage, a repair stage.  The handle is what that
    turn is given, and what it has to hand back when it ends.

    ``epoch``
        The generation the stage belongs to.  :func:`start_stage` mints
        it as *the previous generation plus one* and it is the number
        the guard compares: a handle whose epoch is not the row's
        current one belongs to a generation that has been superseded,
        and whatever that handle says is discarded.
    ``token``
        The opaque token the executor's child process carries.  It is
        minted together with the epoch and written to
        ``plan_routing.executor_token``, so the row and the handle can
        be checked against each other — a handle that did not come from
        this generation does not pass the guard either.
    """

    plan_id: str
    role: str
    epoch: int
    token: str


class StageRefused(RuntimeError):
    """A stage could not be started, and the refusal says why.

    :func:`start_stage` answers with a :class:`StageHandle`, and a
    handle is not a place to put a refusal — a caller that got one
    would have to guess what it meant.  So a start that is refused
    raises this, and the refusal itself is in ``result``: the same
    :class:`ApplyResult` the other door hands back, with the same
    closed set of reason codes.
    """

    def __init__(self, result: ApplyResult) -> None:
        code = result.code.value if result.code is not None else "unknown"
        super().__init__(f"the stage was refused: {code}")
        self.result = result


# ---------------------------------------------------------------------------
# The closed lists
# ---------------------------------------------------------------------------

#: The tables the authority is allowed to write.  A closed list, because
#: a table that is written "just this once" is a table nobody reads.
WRITABLE_TABLES = ("plan_routing", "plan_verification", "plan_execution", "plan_tasks")

#: The kinds of executor a plan can be handed to.
#:
#: A stage is one executor's turn with a plan, and there are three
#: kinds of executor: the one that runs the plan's tasks, the one that
#: runs the repairs a failed round asked for, and the one that judges
#: the result.  Each of them mints its own generation and each of them
#: can be overtaken by the next, so each of them writes its ending
#: through the same door and is refused by the same rule.
#:
#: The list is closed so that "every kind of executor is guarded" is a
#: statement about the system rather than about one call site: a new
#: kind of executor has to be added here, and adding it here is what
#: makes the guard apply to it.
STAGE_ROLES = ("execution", "repair", "verification")

#: The phases in which a plan is actually handed to an executor.
#:
#: A plan passes through many phases and most of them are *not* a
#: dispatch: the PRD is generated, the architecture is designed, the
#: test plan is written — in each of those the work happens in this
#: process and no executor child is spawned.  The phases in this list
#: are the ones where a child process IS spawned and the plan's
#: ownership columns have something to name.
#:
#: The list is closed for the same reason the transition tables are:
#: "which phases dispatch an executor" has to be one answer, not one
#: answer per call site.  A new phase that spawns an executor has to
#: be added here, and adding it here is what makes the guard below
#: apply to it.
#:
#: It is also the boundary of this plan's scope: the scheduler and the
#: nightly job dispatch plans of their own, but they are not
#: *executors of a plan* in this sense — they are the machinery that
#: hands a plan to an executor.  A record that claims an executor for
#: a phase outside this list is claiming something that never
#: happened.
DISPATCH_PHASES = frozenset({
    "executing",
    "verification_running",
    "verification_repairing",
})

#: The columns of ``plan_routing`` that name the executor that owns a
#: plan.  Together they are the answer to "who is working on this plan
#: right now", and they only have an answer while the plan is being
#: dispatched to somebody.
EXECUTOR_IDENTITY_COLUMNS = ("executor_role", "executor_pid", "executor_token")

#: The phases in which the plan is being PRODUCED — the PRD, the
#: architecture, the test plan, the task list — and the revisions of
#: them.
#:
#: The work in these phases happens in this process: nothing is
#: dispatched, no executor child is spawned, and the only thing that
#: lands is the authority's own record.  The PRD says so in one line:
#: "the PRD / architecture / test generation phases do not enter the
#: task queue; they only write the authoritative record".
#:
#: A plan in one of these phases has no executor, so no executor
#: identity may be minted for it — the record would name an executor
#: for a plan that has none, and it would go on saying so after the
#: plan moved on.
GENERATION_PHASES = frozenset({
    "prd_generation",
    "prd_refining",
    "arch_generation",
    "arch_refining",
    "test_generation",
    "test_refining",
    "tasks_generation",
    "verification_generation",
})

#: The columns of ``plan_routing`` the authority owns.  A caller that
#: writes one of them is fighting the authority for the same cell, so
#: it is refused rather than silently overwritten.
_AUTHORITY_OWNED_COLUMNS = frozenset(
    {"current_phase", "version", "completed_phases", "last_applied_seq", "updated_at"}
)

#: The key of each writable table.  ``plan_id`` is always the plan the
#: write is for; ``plan_tasks`` is keyed by the task as well, so the
#: caller has to name the task it is writing.
_TABLE_KEYS: dict[str, tuple[str, ...]] = {
    "plan_routing": ("plan_id",),
    "plan_verification": ("plan_id",),
    "plan_execution": ("plan_id",),
    "plan_tasks": ("plan_id", "task_id"),
}

# ---------------------------------------------------------------------------
# The legacy waiting-phase rewrite
# ---------------------------------------------------------------------------

#: The one spelling of the legacy waiting-phase rewrite: the row's phase
#: moves from the old word ``ready`` to the current one ``queued``.
#:
#: The startup migration (:func:`phase_migration.migrate_ready_to_queued`)
#: sweeps the rows that still hold the old word.  It does the sweep
#: **through this module** — the phase column is the authority's column,
#: so a bare UPDATE would change it without moving the version and
#: without a line in the audit trail.  What is left of the old statement
#: is this description of the rewrite; the migration re-exports it under
#: its own name, because the vocabulary gate reads that name.
#:
#: It describes the rewrite, it does not perform it: both values come
#: from :mod:`phase_vocabulary`, so the spelling cannot drift away from
#: the vocabulary it belongs to.
LEGACY_READY_TO_QUEUED_SQL = (
    f"current_phase='{LEGACY_READY}' -> current_phase='{QUEUED}'"
)

# ---------------------------------------------------------------------------
# The budget
# ---------------------------------------------------------------------------

#: How long a writer waits for a busy plan before it gives up, in
#: milliseconds.  The same number the connection factory pins as
#: ``busy_timeout``: the plan lock and the database's write lock are
#: two ways of being busy, and a caller waits the same for both.
BUSY_TIMEOUT_MS = 5000

#: The same budget in seconds, for the two APIs that want one.
BUSY_TIMEOUT_SECONDS = BUSY_TIMEOUT_MS / 1000

#: How often the writer looks again while it waits for the database's
#: write lock.  The first attempts only yield — they cost nothing and
#: let the holder finish — and the later ones sleep a little longer,
#: so a brief contention is resolved at once and a long hold does not
#: turn into a spin.
BUSY_POLL_DELAYS = (0.0, 0.0, 0.001, 0.002, 0.005, 0.01)


#: The phases a stage is inferred to have ended in when its owner died
#: without saying how it ended.  The first one that is legal from where
#: the plan is wins: the execution branch says ``failed``, the
#: verification sub-machine says ``verification_failed``, and
#: ``stopped`` is the last resort — a plan nobody is working on any
#: more is parked rather than left looking like one that is.
#:
#: It is a frozen list on purpose.  "What does a plan look like after
#: its executor died" has exactly one answer, and an answer that
#: depended on the caller's mood would be a second vocabulary.
INFERRED_TERMINAL_PHASES = ("failed", "verification_failed", "stopped")


# ---------------------------------------------------------------------------
# The per-plan locks
# ---------------------------------------------------------------------------


class _PlanLock:
    """One plan's mutual exclusion, and the number of writers using it.

    The count is what lets the pool forget a plan: the last writer to
    leave takes the entry with it, so a server that has seen ten
    thousand plans does not hold ten thousand locks.
    """

    __slots__ = ("lock", "users")

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.users = 0


#: The per-plan locks, keyed by plan id.  One lock per plan — never one
#: lock for the whole authority: eight plans writing at once must not
#: queue behind each other.
_PLAN_LOCKS: dict[str, _PlanLock] = {}

#: The guard for the pool itself.  It is held for a moment — a dict
#: lookup and a counter bump — never across a write.
_PLAN_LOCKS_GUARD = threading.Lock()


def _plan_lock(plan_id: str) -> _PlanLock:
    """The lock for ``plan_id``, and a claim on it.

    The caller must give the claim back with :func:`_release_plan_lock`
    when it is done.  The claim is what keeps the entry alive while a
    writer waits for it: the entry may only be forgotten once nobody
    holds it and nobody is waiting for it.
    """
    with _PLAN_LOCKS_GUARD:
        entry = _PLAN_LOCKS.get(plan_id)
        if entry is None:
            entry = _PlanLock()
            _PLAN_LOCKS[plan_id] = entry
        entry.users += 1
        return entry


def _release_plan_lock(plan_id: str, entry: _PlanLock) -> None:
    """Give the claim on ``plan_id``'s lock back.

    The last claim out removes the entry, so the pool holds one entry
    per plan that is *in use* rather than one per plan that ever was.
    """
    with _PLAN_LOCKS_GUARD:
        entry.users -= 1
        if entry.users <= 0:
            _PLAN_LOCKS.pop(plan_id, None)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    """The current UTC time, in the format the routing row carries.

    Same shape as ``RoutingRepository._now_iso`` — second resolution,
    UTC, ``Z`` suffix — so a row this module writes is indistinguishable
    from a row the repository wrote.
    """
    return (
        datetime.now(tz=timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def db_path_of(conn: sqlite3.Connection) -> Optional[str]:
    """The file a connection is attached to.

    The authority opens its own connection — it owns the transaction
    and the lock — so a caller that was handed a connection of its own
    has to say which file that is.  Otherwise the write would land in
    a *different* database than the one the caller is holding, which is
    the one mistake a write path cannot make.

    ``None`` means "the operator's own state database" — the one
    :func:`config_paths.resolve_state_db_path` names.  An in-memory
    database has no file to name, so it falls back to that.

    A connection that is not a database at all — a stand-in, a mock —
    answers the pragma with something that is not a path.  That answer
    names no file, and it is **not** turned into one: the authority
    would open a database file named after the stand-in, in the working
    directory, and the write would land there instead of anywhere the
    caller could look.
    """
    try:
        row = conn.execute("PRAGMA database_list").fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    try:
        path = row[2]
    except (IndexError, KeyError, TypeError):
        return None
    if not isinstance(path, str) or not path:
        return None
    return path


def _normalize_phase(value: Optional[str]) -> Optional[str]:
    """Map the legacy waiting phase onto the current one.

    ``ready`` is the historical name of ``queued``.  The write path
    does not produce it any more, so a target of ``ready`` is written
    as ``queued`` and a comparison against a row that still says
    ``ready`` compares the two as the same phase.  The normalization
    lives in :mod:`phase_vocabulary` so the read path and the write
    path cannot disagree about what a phase is.

    Both kinds of write normalize: the workflow write and the mirror
    write alike.  The vocabulary is one question, and a mirror write
    that could put ``ready`` back on the row would put back the one
    spelling the write path is not allowed to produce.  The only path
    that stores a phase verbatim is :func:`bootstrap_plan`, which
    *creates* the row rather than moving it — a row that already exists
    is only ever moved through :func:`apply`.
    """
    normalized, _aliased = normalize_waiting_phase(value)
    return normalized


def is_dispatch_phase(phase: Optional[str]) -> bool:
    """Is this phase one in which a plan is handed to an executor?

    The one question the guard needs: a write that names an executor
    for a plan is only true while the plan is being dispatched, and
    :data:`DISPATCH_PHASES` is the closed list of the phases where
    that is the case.

    The comparison goes through the same normalization the write path
    uses, so a historical phase name is read as the phase it stood
    for and the answer cannot depend on which spelling the caller
    happened to use.
    """
    return _normalize_phase(phase) in DISPATCH_PHASES


def _executor_identity_columns(carried: Mapping[str, Any]) -> list[str]:
    """The executor identity columns among the columns a write carries."""
    return [
        column
        for column in EXECUTOR_IDENTITY_COLUMNS
        if column in carried
    ]


def _phase_can_host_a_stage(phase: Optional[str]) -> bool:
    """Can an executor's turn be minted for a plan that is in ``phase``?

    A stage is an executor's turn with a plan, so the plan has to be
    one that has work for an executor to do.  The phases that have
    none are the generation phases: there the plan's documents are
    being *produced*, the work happens in this process, and the PRD
    says in one line that these phases "do not enter the task queue;
    they only write the authoritative record".

    Everywhere else a stage may be minted:

    * the phase dispatches an executor right now
      (:data:`DISPATCH_PHASES`);
    * the phase is one the plan is *waiting* in, from which a dispatch
      may begin — the waiting phase is the one the scheduler picks
      plans up from, and minting the generation there is the dispatch
      beginning;
    * the phase is one whose executor may still be winding down (a
      plan that completed while its executor was still running), which
      is what the lease inference has to be able to describe.

    This door answers a different question from :func:`apply`'s, and
    that is why the two rules differ.  ``apply`` carries a CLAIM: the
    caller says "this plan has an executor", and only a dispatch phase
    has one, so the claim is checked against the closed list.  A stage
    is not a claim but a MINT: the caller asks for an executor's turn
    to begin, and what has to be true is only that the plan is not one
    whose documents are still being written.
    """
    normalized = _normalize_phase(phase)
    if normalized is None:
        return False
    return normalized not in GENERATION_PHASES


def _decode_completed_phases(raw: Any) -> list[str]:
    """Decode the ``completed_phases`` column into a list of phases."""
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(value, list):
        return []
    return [str(item) for item in value]


def _next_completed_phases(
    current_phase: Optional[str],
    new_phase: str,
    completed: list[str],
) -> list[str]:
    """Return the phase history after a transition.

    The rules are the ones :meth:`plan_state.PlanState.transition_to`
    and :meth:`RoutingRepository.try_mark_phase` apply, copied
    verbatim so the three layers cannot disagree about the history:

      1. the phase we are leaving is completed;
      2. leaving ``executing`` for a ``verification*`` phase completes
         ``execution``;
      3. entering a terminal phase completes ``execution`` — except
         ``archived``, which is precisely the plan that never ran.
    """
    result = list(completed)
    if current_phase and current_phase not in result:
        result.append(current_phase)
    if (
        current_phase == "executing"
        and new_phase.startswith("verification")
        and "execution" not in result
    ):
        result.append("execution")
    if (
        new_phase in TERMINAL_PHASES
        and new_phase != "archived"
        and "execution" not in result
    ):
        result.append("execution")
    return result


def _ledger_after(
    current_phase: Optional[str],
    new_phase: Optional[str],
    completed: list[str],
    phase_moved: bool,
    incoming: Optional[Sequence[str]],
    mode: str,
) -> list[str]:
    """The phase history the row carries after this write.

    The column belongs to the authority, so the authority decides what
    it says — but two callers mean different things by it, and the
    authority has to be able to serve both:

    * a **phase move** derives the history from the edge (the phase
      we are leaving is completed; leaving ``executing`` for a
      verification phase completes ``execution``);
    * a **rewind** truncates it — that is the whole point of a rewind,
      so the history after the target phase has to be forgotten.

    ``incoming`` is the caller's own list, or ``None`` when the caller
    has none and the derived history is the answer.  ``"merge"`` keeps
    what the row already carries and adds the incoming entries;
    ``"replace"`` lets the incoming list overwrite the column.

    A caller that brings its own list is telling the authority what
    the history should say, and the authority writes exactly that: the
    edge-derived history is the answer only when the caller has none.
    The two callers mean different things by the column — the routing
    CAS derives it from the move it makes, the plan-state layer
    computes it itself and hands it over — and the authority serves
    both instead of making one of them wrong.
    """
    if incoming is None:
        if phase_moved and new_phase is not None:
            return _next_completed_phases(current_phase, new_phase, completed)
        return list(completed)

    wanted = [str(item) for item in incoming]
    if mode == "replace":
        return wanted
    ledger = list(completed)
    for item in wanted:
        if item not in ledger:
            ledger.append(item)
    return ledger


def _legal_targets(current_phase: Optional[str]) -> set[str]:
    """The phases the plan may move to from ``current_phase``.

    The union of the two transition tables, because those are the two
    tables the production transition path consults: the main workflow
    edges and the verification sub-machine's edges.  Consulting only
    one of them would refuse moves the application makes every day
    (``executing -> verification`` and ``verification ->
    verification_running`` are both verification-sub-machine edges).

    ``archived`` is the universal target the production path allows
    from every phase except ``completed`` — it is an operator's action
    ("shelve this plan for good"), not a step of the workflow, so it
    is not spelled out as thirty-odd edges.
    """
    allowed: set[str] = set()
    if current_phase is None:
        return allowed
    allowed.update(PHASE_TRANSITIONS.get(current_phase, []))
    allowed.update(VERIFICATION_PHASE_TRANSITIONS.get(current_phase, []))
    if current_phase != "completed":
        allowed.add("archived")
    return allowed


def _resolve_phase_move(
    current_phase: Optional[str],
    target_phase: str,
    completed: list[str],
    *,
    enforce: bool = True,
) -> tuple[str, Optional[dict[str, Any]]]:
    """The phase a move lands on, and why the move is not allowed.

    ``enforce=True`` applies the rules
    :meth:`plan_state.PlanState.transition_to` applies: the target has
    to be a phase the system knows, and the edge from where the plan
    is to where it wants to go has to be one of the frozen tables'.  A
    move that is not allowed is refused, never repaired.

    ``enforce=False`` is for the *mirror* writes — a row that records
    a decision somebody else already took.  The workflow's *edges* are
    not consulted for it: the edge tables describe the workflow taking
    a step, and a mirror write is not the workflow taking a step, it
    is the row being told what somebody else decided.  The
    *vocabulary*, though, is consulted either way — the target is
    normalized before either branch is reached, so a mirror write that
    names the historical waiting phase ``ready`` lands as ``queued``
    exactly like the workflow write does, and no write puts ``ready``
    back on a row.  What the mirror still may not write is *nothing*:
    an empty or missing target is refused.

    One place decides this, so ``apply`` and the stage doors cannot
    disagree about which edges exist.
    """
    normalized_target = _normalize_phase(target_phase)
    if not isinstance(normalized_target, str) or not normalized_target:
        return current_phase, {
            "reason": "the target is not a phase",
            "target_phase": target_phase,
        }
    if enforce:
        if normalized_target not in VALID_PHASES:
            return current_phase, {
                "reason": "the target is not a phase",
                "target_phase": target_phase,
            }
        if normalized_target != _normalize_phase(current_phase):
            legal = _legal_targets(current_phase)
            if normalized_target not in legal:
                return current_phase, {
                    "reason": "the transition edge does not exist",
                    "target_phase": normalized_target,
                    "current_phase": current_phase,
                    "allowed": sorted(legal),
                }
    return normalized_target, None


# ---------------------------------------------------------------------------
# The request check (before anything is touched)
# ---------------------------------------------------------------------------


def _validate_request(expect: Expectation, transition: Transition) -> None:
    """Refuse a request that cannot mean anything.

    These are programmer errors, not conflicts: they are raised before
    the database is opened, so nothing is written and nothing is
    audited.
    """
    unknown_tables = sorted(
        table for table in transition.table_writes if table not in WRITABLE_TABLES
    )
    if unknown_tables:
        raise ValueError(
            f"unknown table(s) in table_writes: {unknown_tables}; the "
            f"authority writes only {list(WRITABLE_TABLES)}"
        )

    for table, columns in transition.table_writes.items():
        if not isinstance(columns, Mapping):
            raise ValueError(
                f"table_writes[{table!r}] must be a mapping of column to "
                f"value, not {type(columns).__name__}"
            )
        for column in columns:
            if column == "plan_id":
                raise ValueError(
                    f"table_writes[{table!r}] may not carry 'plan_id': the "
                    f"row belongs to the plan the write is for"
                )
            if table == "plan_routing" and column in _AUTHORITY_OWNED_COLUMNS:
                raise ValueError(
                    f"table_writes['plan_routing'] may not carry {column!r}: "
                    f"the authority owns that column — the phase comes from "
                    f"transition.target_phase, the version from the commit "
                    f"itself"
                )

    if (
        expect.phase is None
        and expect.version is None
        and expect.epoch is None
        and expect.seq is None
        and transition.target_phase is not None
    ):
        raise ValueError(
            "a phase change needs an expectation: Expectation() checks "
            "nothing, and a phase change with no precondition is how two "
            "writers come to disagree about where the plan is"
        )

    if transition.completed_phases_mode not in ("merge", "replace"):
        raise ValueError(
            "completed_phases_mode must be 'merge' or 'replace'; got "
            f"{transition.completed_phases_mode!r}"
        )

    # An executor identity on a phase that never dispatches an executor
    # is a claim about something that did not happen.  The check is
    # here — before the database is opened — so a request like that is
    # a programmer error and not a conflict: nothing is written, and
    # nothing is audited either.
    carried = _executor_identity_columns(
        transition.table_writes.get("plan_routing") or {}
    )
    if carried and transition.target_phase is not None:
        if not is_dispatch_phase(transition.target_phase):
            raise ValueError(
                f"table_writes['plan_routing'] may not carry {carried!r} "
                f"for the phase {transition.target_phase!r}: only a "
                f"dispatch phase ({sorted(DISPATCH_PHASES)}) names an "
                f"executor"
            )

    if transition.completed_phases is not None:
        if isinstance(transition.completed_phases, (str, bytes)):
            raise ValueError(
                "completed_phases must be a sequence of phase names, not a "
                f"{type(transition.completed_phases).__name__}"
            )
        try:
            list(transition.completed_phases)
        except TypeError as exc:
            raise ValueError(
                "completed_phases must be a sequence of phase names, not a "
                f"{type(transition.completed_phases).__name__}"
            ) from exc


# ---------------------------------------------------------------------------
# The write
# ---------------------------------------------------------------------------


def _expectation_json(expect: Expectation) -> str:
    """The expectation as it goes into the audit row."""
    return json.dumps(
        {
            "phase": expect.phase,
            "version": expect.version,
            "epoch": expect.epoch,
            "seq": expect.seq,
        },
        default=str,
    )


def _write_audit(
    conn: sqlite3.Connection,
    plan_id: str,
    expect: Expectation,
    transition: Transition,
    actor: Actor,
    *,
    outcome: str,
    reason_code: Optional[ReasonCode],
    epoch: Optional[int],
    detail: Mapping[str, Any],
) -> None:
    """Append one row to the audit trail.

    Every attempt is recorded — the ones that were applied and the ones
    that were refused.  A refusal that leaves no trace is a refusal
    nobody can learn from, and the divergence between two writers is
    exactly what this trail exists to make visible.
    """
    conn.execute(
        "INSERT INTO state_audit ("
        "plan_id, ts, actor_role, epoch, expect, outcome, reason_code, detail"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            plan_id,
            _now_iso(),
            actor.role,
            epoch,
            _expectation_json(expect),
            outcome,
            None if reason_code is None else reason_code.value,
            json.dumps(detail, default=str),
        ),
    )


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    """The column names of ``table``."""
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {row[1] for row in rows}


def _is_lock_error(exc: sqlite3.OperationalError) -> bool:
    """Is this the write lock being held by somebody else?

    SQLite reports contention as ``SQLITE_BUSY`` ("database is locked")
    or ``SQLITE_LOCKED`` ("database table is locked").  Both mean the
    same thing here: the write could not be started in time.
    """
    message = str(exc).lower()
    return "locked" in message or "busy" in message


def _upsert_row(
    conn: sqlite3.Connection,
    table: str,
    plan_id: str,
    columns: Mapping[str, Any],
    now: str,
) -> None:
    """Write one row of one of the non-authority tables.

    The row is keyed by the plan (``plan_tasks`` by the plan and the
    task).  A row that is not there yet is created — with the caller's
    columns plus the timestamp the table requires; a row that is there
    is updated.  A column the table does not have is refused with a
    ``ValueError`` rather than a low-level SQLite error, because a
    typo in a column name is a bug in the caller and has to read like
    one.
    """
    known = _table_columns(conn, table)
    unknown = sorted(column for column in columns if column not in known)
    if unknown:
        raise ValueError(
            f"unknown column(s) for table {table!r}: {unknown}; the table "
            f"has {sorted(known)}"
        )

    values = {column: value for column, value in columns.items()}
    values.setdefault("updated_at", now)

    key_columns = _TABLE_KEYS[table]
    caller_keys = key_columns[1:]
    for key in caller_keys:
        if key not in values:
            raise ValueError(
                f"table_writes[{table!r}] must carry {key!r}: the row is "
                f"keyed by {list(key_columns)}"
            )

    where = " AND ".join(f"{column} = ?" for column in key_columns)
    key_values = [plan_id] + [values[column] for column in caller_keys]
    existing = conn.execute(
        f"SELECT 1 FROM {table} WHERE {where}", tuple(key_values)
    ).fetchone()

    if existing is None:
        insert_columns = list(key_columns) + [
            column for column in values if column not in key_columns
        ]
        placeholders = ", ".join("?" for _ in insert_columns)
        try:
            conn.execute(
                f"INSERT INTO {table} ({', '.join(insert_columns)}) "
                f"VALUES ({placeholders})",
                tuple(
                    plan_id
                    if column == "plan_id"
                    else values[column]
                    for column in insert_columns
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError(
                f"cannot create the {table!r} row for plan {plan_id!r}: {exc}"
            ) from exc
        return

    assignments = ", ".join(f"{column} = ?" for column in values)
    conn.execute(
        f"UPDATE {table} SET {assignments} WHERE {where}",
        tuple(values.values()) + tuple(key_values),
    )


def _connect(db_path: Optional[str | Path] = None) -> sqlite3.Connection:
    """Open the state database with the authority's connection contract.

    The connection factory pins WAL, ``synchronous = NORMAL`` and
    autocommit mode.

    ``db_path`` names the database to open.  ``None`` means the
    operator's own state database — the one
    :func:`config_paths.resolve_state_db_path` names — which is what
    the production callers want.  A caller that was handed a
    connection of its own (a repository) passes the path of *that*
    connection, so the authority writes to the database the caller is
    holding rather than to a different one.

    The busy timeout is set to ZERO here, on purpose.  SQLite's own
    busy handler is entered more than once per attempt and every entry
    gets the full timeout, so a five second budget turns into a
    twelve second wait — and a hold that outlasts the budget would be
    absorbed instead of refused.  The authority therefore waits for
    itself, in short slices, and gives up at its own deadline; see
    :func:`_prepare`.

    Raises
    ------
    ValueError
        If ``db_path`` is given and does not name a file — see
        :func:`_resolve_db_target`.
    """
    target = _resolve_db_target(db_path)
    conn = open_state_db(target)
    conn.execute("PRAGMA busy_timeout = 0")
    return conn


def _resolve_db_target(db_path: Optional[str | Path]) -> Path:
    """The file the authority is going to open.

    ``None`` means "the operator's own state database" — the one
    :func:`config_paths.resolve_state_db_path` names.  Anything else
    has to *name a file*: a string or a :class:`~pathlib.Path`.

    A path that is not a path is a mistake, and it is refused rather
    than opened.  Opening it would create a database file out of it —
    in the working directory, under the description of whatever it
    happened to be — which is the one outcome that is worse than a
    failed write, because the failure is invisible.
    """
    if db_path is None:
        return resolve_state_db_path()
    if isinstance(db_path, Path):
        return db_path
    if isinstance(db_path, str):
        if not db_path:
            raise ValueError(
                "db_path must name the database file; an empty path is "
                "not the operator's database by another name"
            )
        return Path(db_path)
    raise ValueError(
        "db_path must be a str or a Path naming the database file; "
        f"got {type(db_path).__name__}"
    )


def _prepare(conn: sqlite3.Connection, deadline: float) -> bool:
    """Make the database ready to write: migrate it, then take the lock.

    Returns ``True`` when the caller may write — the migration has run
    and the write lock is held — and ``False`` when the deadline passed
    first.  A ``False`` is the refusal the caller reports as
    ``PLAN_LOCK_TIMEOUT``.

    The wait is the authority's own, which is the whole point of it:
    SQLite's busy handler is entered more than once per attempt and
    every entry gets the full timeout, so a five second budget becomes
    a twelve second wait, and a holder that keeps the lock for ten
    seconds would be waited out rather than refused.  Here the
    authority looks again on the schedule in
    :data:`BUSY_POLL_DELAYS` and gives up at the deadline it set for
    itself, so a plan that stays busy past the budget is reported, not
    waited for.
    """
    migrated = False
    attempt = 0
    while True:
        try:
            if not migrated:
                # The self-healing migration wants the write lock too
                # when the schema is behind, so it is inside the wait.
                # It is idempotent, so a retry after a failed attempt
                # is safe.
                migrate_state_db(conn)
                migrated = True
            conn.execute("BEGIN IMMEDIATE")
            # The lock is held now, so the rest of the transaction
            # cannot be blocked by another writer; the timeout is
            # restored for the sake of the COMMIT, which can meet a
            # running checkpoint.
            conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
            return True
        except sqlite3.OperationalError as exc:
            if not _is_lock_error(exc):
                raise
            if conn.in_transaction:
                # A failed attempt can leave a transaction open (the
                # migration opens one of its own); it has to go before
                # the next attempt.
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.OperationalError:
                    pass
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            delay = BUSY_POLL_DELAYS[min(attempt, len(BUSY_POLL_DELAYS) - 1)]
            attempt += 1
            time.sleep(min(delay, remaining))


def _lock_timeout() -> ApplyResult:
    """The refusal a writer gets when the plan is held by somebody else.

    It carries no version and no phase: the writer never got far enough
    to read the row, and reporting a version it did not read would be a
    lie.  It is also the one refusal that leaves no audit row — the
    authority never reached the table it would have written.
    """
    return ApplyResult(
        ok=False,
        code=ReasonCode.PLAN_LOCK_TIMEOUT,
        version=0,
        phase=None,
    )


def apply(
    plan_id: str,
    expect: Expectation,
    transition: Transition,
    actor: Actor,
    *,
    db_path: Optional[str | Path] = None,
) -> ApplyResult:
    """Apply one state change, if the caller is allowed to make it.

    The whole decision happens inside the transaction that performs the
    change: the expectation is checked against the row as it is at that
    moment, the transition is checked against the frozen transition
    tables, and the phase change, the version bump, the phase history
    and the audit row are committed together.

    The write is made under the *plan's* lock — the lock of this
    ``plan_id`` and of no other.  Two writers of the same plan queue
    behind each other, two writers of different plans do not, which is
    what lets eight plans write at once.  A writer that waits longer
    than the budget for a busy plan is refused with
    ``PLAN_LOCK_TIMEOUT`` — the same refusal it gets when the
    database's own write lock is the busy one — and the wait ends at
    the budget rather than whenever the holder happens to let go.

    ``db_path`` says which database the write belongs to.  It is
    ``None`` for the operator's own state database — the one
    :func:`config_paths.resolve_state_db_path` names — and a path for
    the callers that were handed a connection of their own (the
    repositories, whose contract is "the database I was constructed
    with").  Without it the authority would write to a *different*
    database than the one the caller is holding, which is the one
    mistake a write path cannot make.

    A refusal writes nothing to the plan — the row keeps the phase and
    the version it had — and is reported as one of the five
    :class:`ReasonCode` values.  The refusal is still audited: the
    point of the trail is to make a disagreement visible.

    Raises
    ------
    ValueError
        If the request itself is wrong rather than unwelcome: an
        unknown table, a column the authority owns, or a phase change
        with no expectation at all.  These are raised before anything
        is written.
    """
    _validate_request(expect, transition)

    result, _event = _locked(
        plan_id,
        lambda conn: _apply_in_transaction(
            conn, plan_id, expect, transition, actor
        ),
        db_path=db_path,
    )
    return result


def bootstrap_plan(
    plan_id: str,
    phase: Optional[str],
    actor: Actor,
    *,
    table_writes: Optional[Mapping[str, Mapping[str, Any]]] = None,
    completed_phases: Optional[Sequence[str]] = None,
    db_path: Optional[str | Path] = None,
    reason: str = "bootstrap_plan",
) -> ApplyResult:
    """Create the routing row of a plan that has none.

    A plan's birth is a write like any other, so it goes through the
    authority too: the row is created inside the transaction that
    audits it, under the same per-plan lock, and the version it starts
    at is ``0`` — the version of a plan that has not changed yet.

    ``phase`` is stored **verbatim**.  The waiting phase's historical
    spelling (``ready``) is an input alias, and a row that is born
    with it has to keep it: the alias is a *read* rule, and the plan
    that is being created is whatever its creator said it is.  ``None``
    leaves the column to the schema's default.

    A plan that already has a routing row is **not** bootstrapped: the
    caller has to say what it wants changed, and that is
    :func:`apply`'s job.  Bootstrapping over an existing row would
    reset the version and take the phase history with it.

    The refusals are the same vocabulary the other doors use, because
    they are the same questions: ``PLAN_LOCK_TIMEOUT`` when the plan
    is busy, ``STATE_NOT_ALLOWED`` when the row is already there.
    """
    _validate_request(
        Expectation(),
        Transition(
            reason=reason,
            completed_phases=completed_phases,
        ),
    )
    writes = dict(table_writes or {})
    unknown_tables = sorted(
        table for table in writes if table not in WRITABLE_TABLES
    )
    if unknown_tables:
        raise ValueError(
            f"unknown table(s) in table_writes: {unknown_tables}; the "
            f"authority writes only {list(WRITABLE_TABLES)}"
        )

    def _body(
        conn: sqlite3.Connection,
    ) -> tuple[ApplyResult, Optional[dict[str, Any]]]:
        now = _now_iso()
        row = conn.execute(
            "SELECT current_phase FROM plan_routing WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
        if row is not None:
            return (
                ApplyResult(
                    ok=False,
                    code=ReasonCode.STATE_NOT_ALLOWED,
                    version=0,
                    phase=row[0],
                ),
                None,
            )

        columns: dict[str, Any] = {}
        if phase is not None:
            columns["current_phase"] = phase
        routing_writes = dict(writes.get("plan_routing", {}))
        for column in routing_writes:
            if column in _AUTHORITY_OWNED_COLUMNS:
                raise ValueError(
                    f"table_writes['plan_routing'] may not carry {column!r}: "
                    f"the authority owns that column"
                )
        # The same guard the update path has: a row that is born
        # naming an executor may only be born in a phase that
        # dispatches an executor.  A row born in ``prd_generation``
        # with an executor on it is a record of something that never
        # happened, and it is refused rather than written.
        carried = _executor_identity_columns(routing_writes)
        if carried and not is_dispatch_phase(phase):
            raise ValueError(
                f"table_writes['plan_routing'] may not carry {carried!r} "
                f"for the phase {phase!r}: only a dispatch phase "
                f"({sorted(DISPATCH_PHASES)}) names an executor"
            )
        columns.update(routing_writes)
        if completed_phases is not None:
            columns["completed_phases"] = json.dumps(
                [str(item) for item in completed_phases]
            )

        column_names = ["plan_id", *columns.keys(), "version", "updated_at"]
        placeholders = ", ".join("?" for _ in column_names)
        conn.execute(
            f"INSERT INTO plan_routing ({', '.join(column_names)}) "
            f"VALUES ({placeholders})",
            (
                plan_id,
                *(columns[column] for column in columns),
                0,
                now,
            ),
        )

        for table, table_columns in writes.items():
            if table == "plan_routing":
                continue
            _upsert_row(conn, table, plan_id, table_columns, now)

        _write_audit(
            conn,
            plan_id,
            Expectation(),
            Transition(reason=reason, completed_phases=completed_phases),
            actor,
            outcome="applied",
            reason_code=None,
            epoch=None,
            detail={
                "reason": reason,
                "phase": phase,
                "version": 0,
                "tables": sorted(writes),
            },
        )
        return (
            ApplyResult(ok=True, code=None, version=0, phase=phase),
            None,
        )

    result, _event = _locked(plan_id, _body, db_path=db_path)
    if result.ok:
        _invalidate_snapshot_cache(plan_id)
    return result


def ensure_routing_row(
    plan_id: str,
    phase: Optional[str],
    actor: Actor,
    *,
    db_path: Optional[str | Path] = None,
    reason: str = "ensure_routing_row",
) -> bool:
    """Create the routing row of a plan that has none, and touch no row that has one.

    Some callers want a plan to *have* a routing row without saying
    what the row should say: the plan was just created, or a restart
    re-runs the step that creates it.  For those the question is "does
    a row exist?", not "what should it say?" — and the answer must not
    become a second opinion about a row that is already there.  A plan
    whose row says ``prd_review`` must not be dragged back to
    ``interview`` because a start-up path decided to be helpful.

    So this is :func:`bootstrap_plan` with the refusal read the way
    the caller wants it:

      * the row was created → ``True``;
      * the row was already there → ``False``, and **nothing** was
        written — the existing row keeps its phase, its version and its
        generation;
      * the plan was busy for the whole budget → :class:`StageRefused`,
        because the row was *not* created and the caller has to be
        able to tell that apart from "it was already there".

    The refusal that says "the row is already there" is not an error
    here: the caller's intent — a row exists — is satisfied.
    """
    result = bootstrap_plan(
        plan_id,
        phase,
        actor,
        db_path=db_path,
        reason=reason,
    )
    if result.ok:
        return True
    if result.code == ReasonCode.STATE_NOT_ALLOWED:
        # The row is already there.  That is the answer the caller
        # asked for, not a failure of the call.
        return False
    raise StageRefused(result)


def delete_routing_row(
    plan_id: str,
    actor: Actor,
    *,
    db_path: Optional[str | Path] = None,
    reason: str = "delete_routing_row",
) -> bool:
    """Delete the plan's routing row -- the whole row goes.

    The row carries the phase, so removing it is a write **of the
    phase**: the plan's workflow state leaves the world in one stroke.
    That is why this door exists here and not in the module that
    happens to hold a connection -- the authority is the one place that
    writes the authority table, and a row that is deleted behind its
    back is a row whose version, generation and epoch nobody decided
    together.

    So the delete is what every other write is:

      * it runs under the **plan's** lock, so a delete cannot race a
        write of the same plan;
      * it runs in **one transaction** with the audit row that records
        it, so "the row is gone" and "the trail says why" cannot
        disagree;
      * it **audits** the removal, because a trail that forgets the
        deletions is a trail that cannot answer "what was there".

    The audit row survives the row it describes: the trail is
    append-only, and it is the only place left that says what the
    plan's phase was when the row was taken away.

    Returns:
        ``True`` when a row was deleted; ``False`` when the plan had
        no routing row (nothing was written).

    Raises:
        StageRefused: the plan was busy for the whole budget and the
            row was **not** deleted.
    """
    deleted = False

    def _body(
        conn: sqlite3.Connection,
    ) -> tuple[ApplyResult, Optional[dict[str, Any]]]:
        nonlocal deleted
        row = conn.execute(
            "SELECT current_phase, version FROM plan_routing "
            "WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
        if row is None:
            # Nothing to delete: the answer the caller asked for.
            return (
                ApplyResult(ok=True, code=None, version=0, phase=None),
                None,
            )

        cur = conn.execute(
            "DELETE FROM plan_routing WHERE plan_id = ?", (plan_id,)
        )
        deleted = cur.rowcount > 0
        _write_audit(
            conn,
            plan_id,
            Expectation(),
            Transition(reason=reason),
            actor,
            outcome="applied",
            reason_code=None,
            epoch=None,
            detail={
                "reason": reason,
                "phase": row[0],
                "version": int(row[1] or 0),
                "tables": ["plan_routing"],
                "deleted": deleted,
            },
        )
        return (
            ApplyResult(
                ok=True,
                code=None,
                version=int(row[1] or 0),
                phase=None,
            ),
            None,
        )

    result, _event = _locked(plan_id, _body, db_path=db_path)
    if not result.ok:
        raise StageRefused(result)
    return deleted


def _locked(
    plan_id: str,
    body: Callable[
        [sqlite3.Connection], tuple[ApplyResult, Optional[dict[str, Any]]]
    ],
    *,
    db_path: Optional[str | Path] = None,
) -> tuple[ApplyResult, Optional[dict[str, Any]]]:
    """Run ``body`` under the plan's lock, in one transaction.

    The lock is the lock of ``plan_id`` and of no other: two writers
    of the same plan queue behind each other, two writers of different
    plans do not — which is what lets eight plans write at once.

    The body gets a connection with the write lock already held and
    returns ``(result, event)``.  The commit, the rollback and the
    refusal a busy plan gets are the same for every caller, so the
    stage doors below cannot drift away from the door they were
    carved out of.
    """
    entry = _plan_lock(plan_id)
    if not entry.lock.acquire(timeout=BUSY_TIMEOUT_SECONDS):
        # Another writer of THIS plan has held it for the whole budget.
        _release_plan_lock(plan_id, entry)
        return _lock_timeout(), None
    try:
        result, event = _in_transaction(body, db_path=db_path)
        # The commit has happened.  The cached snapshots of this plan
        # were assembled from the row as it was BEFORE this write, so
        # they are stale now — and the version they carry is the old
        # one.  They are dropped here, after the commit, because a
        # cache entry that outlives its version is a reader being told
        # about a state that no longer exists.
        if result.ok:
            _invalidate_snapshot_cache(plan_id)
        # The event is published AFTER the commit — a subscriber that
        # reads the row when it is called has to see the committed
        # state, and a publish that fails must not undo a change that
        # is already durable — and BEFORE the lock is given up, so two
        # writers of the same plan cannot announce their writes out of
        # order.
        if event is not None:
            _publish_event(plan_id, event, result.phase)
        return result, event
    finally:
        entry.lock.release()
        _release_plan_lock(plan_id, entry)


def _in_transaction(
    body: Callable[
        [sqlite3.Connection], tuple[ApplyResult, Optional[dict[str, Any]]]
    ],
    *,
    db_path: Optional[str | Path] = None,
) -> tuple[ApplyResult, Optional[dict[str, Any]]]:
    """The body, inside the database's transaction.

    The transaction is opened with ``BEGIN IMMEDIATE``, so the write
    lock is taken before the body reads the row: the body decides on
    the row as it is, and nothing can change it underneath.  That is
    what makes the generation guard mean anything — the comparison and
    the write it guards are the same transaction.
    """
    try:
        conn = _connect(db_path)
    except sqlite3.OperationalError as exc:
        # Even opening the connection can lose the race for the write
        # lock (the journal-mode pragma wants it).  That is the same
        # refusal as losing it later, and it is reported the same way.
        if _is_lock_error(exc):
            return _lock_timeout(), None
        raise
    try:
        try:
            if not _prepare(conn, time.monotonic() + BUSY_TIMEOUT_SECONDS):
                # Somebody else held the plan — or the database's
                # write lock — for the whole budget.  That is a
                # refusal, not a crash, and it is the one refusal that
                # leaves no audit row: the authority never got far
                # enough to read the row it would have audited.
                return _lock_timeout(), None
            try:
                result, event = body(conn)
                conn.execute("COMMIT")
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.OperationalError:
                    pass
                raise
        except sqlite3.OperationalError as exc:
            # The write lock was lost or never granted.  That is a
            # refusal, not a crash: it is reported as the closed enum
            # says it should be, and it is the one refusal that leaves
            # no audit row — the authority never got far enough to read
            # the row it would have audited.
            if _is_lock_error(exc):
                return _lock_timeout(), None
            raise
    finally:
        conn.close()

    return result, event


def _phase_the_write_lands_on(
    target_phase: Optional[str],
    current_phase: str,
    new_phase: str,
) -> Optional[str]:
    """The phase this write **sets**, or ``None`` when it sets no phase.

    A write that names no target (``target_phase=None``) writes
    metadata; it does not set the phase.  A write that names the phase
    the plan is already in does not move it either.  Neither of them is
    "the plan's phase was set to something", so neither of them closes
    anything.

    The distinction matters for one case in particular: a plan whose
    phase is ALREADY terminal and whose verification row is still live
    is a row that the NEXT terminal write heals — not one that every
    metadata write has to reach for.
    """
    if target_phase is None:
        return None
    if new_phase == current_phase:
        return None
    return new_phase


def _close_live_verification_row(
    conn: sqlite3.Connection,
    plan_id: str,
    phase: Optional[str],
    now: str,
    *,
    executor_role: Optional[str] = None,
) -> bool:
    """Close a verification row that still claims a live round.

    **The one place that does this.**  Every write that moves a plan's
    phase into a terminal-non-verification phase calls it, so the rule
    is a property of the system and not of one call site: a plan whose
    phase says ``failed`` does not have a verification round running,
    and the row that says otherwise is the half that is wrong.

    Why the authority owns it
    -------------------------
    The verdict and the phase are two halves of one fact ("this plan
    ended, and this is how its verification ended"), and
    :func:`finish_stage`'s own contract says they must land together
    or not at all.  A helper that ran somewhere else would have to open
    a second transaction and race the phase write it is supposed to
    describe — so it lives here, inside the transaction that writes the
    phase.

    The three guards, each one load-bearing
    ---------------------------------------
    **The phase.**  Only a terminal-non-verification phase closes a row
    (:func:`plan_state.terminal_verification_closure` owns the set and
    the reason).  A resume, a re-queue, a move into the verification
    sub-machine — none of them is an ending, and none of them closes
    anything.

    **The row.**  Only a row that still says ``running`` / ``in_progress``
    is closed.  A row that already carries a verdict is left alone: the
    verification's own writers own that verdict, and a second opinion
    about it is exactly the split-brain this helper exists to end.  The
    write-once rule the repository keeps (``mark_stopped``) is the same
    rule seen from the other side — the first ending wins.

    **The worker.**  A row whose plan is still owned by a verification
    executor (``executor_role == "verification"``) is a round that is
    in flight: that round writes its own verdict when it ends, and a
    second writer taking the verdict away from it would lose the reason
    it really ended for.

    Never raises.  A missing table, a missing row, a row that cannot be
    read — all of them mean "there is nothing to close", and a helper
    that could cost the plan its phase must not be the thing that
    raises.
    """
    closure = terminal_verification_closure(phase)
    if closure is None:
        return False
    if executor_role == "verification":
        # A verification round owns this plan: it is in flight, and its
        # own ending is the only thing allowed to write its verdict.
        return False
    try:
        row = conn.execute(
            "SELECT verification_status FROM plan_verification "
            "WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
    except sqlite3.OperationalError:
        # The table is not there (a database that predates it): there is
        # no row to close, and saying so is not a failure.
        return False
    if row is None:
        return False
    status = str(row[0] or "").strip().lower()
    if status not in LIVE_VERIFICATION_STATUSES:
        return False
    conn.execute(
        "UPDATE plan_verification SET verification_status = ?, "
        "verification_stop_reason = ?, updated_at = ? WHERE plan_id = ?",
        (closure[0], closure[1], now, plan_id),
    )
    return True


def _apply_in_transaction(
    conn: sqlite3.Connection,
    plan_id: str,
    expect: Expectation,
    transition: Transition,
    actor: Actor,
) -> tuple[ApplyResult, Optional[dict[str, Any]]]:
    """The decision and the write, inside the caller's transaction."""
    now = _now_iso()

    row = conn.execute(
        "SELECT current_phase, version, executor_epoch, last_applied_seq, "
        "completed_phases, executor_role "
        "FROM plan_routing WHERE plan_id = ?",
        (plan_id,),
    ).fetchone()

    if row is None:
        return (
            _refuse(
                conn,
                plan_id,
                expect,
                transition,
                actor,
                ReasonCode.STATE_NOT_ALLOWED,
                current_phase=None,
                current_version=0,
                epoch=None,
                detail={"reason": "the plan has no routing row"},
            ),
            None,
        )

    current_phase: str = row[0]
    current_version: int = int(row[1])
    current_epoch: Optional[int] = None if row[2] is None else int(row[2])
    last_applied_seq: int = 0 if row[3] is None else int(row[3])
    completed = _decode_completed_phases(row[4])
    executor_role: Optional[str] = None if row[5] is None else str(row[5])

    # 1. The phase the caller saw.
    if expect.phase is not None and _normalize_phase(
        expect.phase
    ) != _normalize_phase(current_phase):
        return (
            _refuse(
                conn,
                plan_id,
                expect,
                transition,
                actor,
                ReasonCode.STATE_NOT_ALLOWED,
                current_phase=current_phase,
                current_version=current_version,
                epoch=current_epoch,
                detail={
                    "reason": "the phase is not the one the caller expected",
                    "expected_phase": expect.phase,
                    "current_phase": current_phase,
                },
            ),
            None,
        )

    # 2. The snapshot the caller read.
    if expect.version is not None and int(expect.version) != current_version:
        return (
            _refuse(
                conn,
                plan_id,
                expect,
                transition,
                actor,
                ReasonCode.VERSION_CONFLICT,
                current_phase=current_phase,
                current_version=current_version,
                epoch=current_epoch,
                detail={
                    "reason": "the caller's snapshot has fallen behind",
                    "expected_version": expect.version,
                    "current_version": current_version,
                },
            ),
            None,
        )

    # 3. The generation the caller belongs to.
    if expect.epoch is not None and (
        current_epoch is None or int(expect.epoch) != current_epoch
    ):
        return (
            _refuse(
                conn,
                plan_id,
                expect,
                transition,
                actor,
                ReasonCode.STALE_EPOCH,
                current_phase=current_phase,
                current_version=current_version,
                epoch=current_epoch,
                detail={
                    "reason": "the caller's generation is no longer the current one",
                    "expected_epoch": expect.epoch,
                    "current_epoch": current_epoch,
                },
            ),
            None,
        )

    # 4. A fact that has already been applied.  Replaying it changes
    #    nothing: no write, no audit row, no version bump.
    if expect.seq is not None and int(expect.seq) <= last_applied_seq:
        return (
            ApplyResult(
                ok=True,
                code=None,
                version=current_version,
                phase=current_phase,
            ),
            None,
        )

    # 5. The move itself.
    target_phase = transition.target_phase
    new_phase = current_phase
    if target_phase is not None:
        new_phase, refusal = _resolve_phase_move(
            current_phase,
            target_phase,
            completed,
            enforce=transition.enforce_transition,
        )
        if refusal is not None:
            return (
                _refuse(
                    conn,
                    plan_id,
                    expect,
                    transition,
                    actor,
                    ReasonCode.STATE_NOT_ALLOWED,
                    current_phase=current_phase,
                    current_version=current_version,
                    epoch=current_epoch,
                    detail=refusal,
                ),
                None,
            )

    # 6. The write.
    caller_routing = transition.table_writes.get("plan_routing", {})

    # The executor identity is checked against the phase the write
    # LANDS on, not against the phase the caller named: a metadata
    # write (``target_phase=None``) lands on the phase the plan is
    # already in, and that is the phase the claim has to be true of.
    #
    # The check is inside the transaction, so a request that fails it
    # writes nothing at all — not the executor columns, not the
    # version, not the audit row.  It is raised rather than refused
    # because it is a programmer error, the same kind of error
    # :func:`_validate_request` raises: the write is asking the
    # authority to record something that never happened.
    carried = _executor_identity_columns(caller_routing)
    if carried and not is_dispatch_phase(new_phase):
        raise ValueError(
            f"table_writes['plan_routing'] may not carry {carried!r} "
            f"for the phase {new_phase!r}: only a dispatch phase "
            f"({sorted(DISPATCH_PHASES)}) names an executor"
        )

    new_version = current_version + 1
    routing_columns: dict[str, Any] = {
        "version": new_version,
        "updated_at": now,
    }
    if target_phase is not None:
        routing_columns["current_phase"] = new_phase
    routing_columns["completed_phases"] = json.dumps(
        _ledger_after(
            current_phase,
            new_phase,
            completed,
            target_phase is not None,
            transition.completed_phases,
            transition.completed_phases_mode,
        )
    )
    if expect.seq is not None:
        routing_columns["last_applied_seq"] = int(expect.seq)

    routing_columns.update(caller_routing)

    assignments = ", ".join(f"{column} = ?" for column in routing_columns)
    conn.execute(
        f"UPDATE plan_routing SET {assignments} WHERE plan_id = ?",
        tuple(routing_columns.values()) + (plan_id,),
    )

    for table, columns in transition.table_writes.items():
        if table == "plan_routing":
            continue
        _upsert_row(conn, table, plan_id, columns, now)

    # The plan ended, so a verification round that still claims to be
    # live has to be closed — in the SAME transaction as the phase, so
    # the two halves of the fact cannot disagree.  It runs after the
    # caller's own writes, so a caller that wrote the verdict itself
    # (the verification's own ending) is the one that wins.
    _close_live_verification_row(
        conn,
        plan_id,
        _phase_the_write_lands_on(target_phase, current_phase, new_phase),
        now,
        executor_role=executor_role,
    )

    _write_audit(
        conn,
        plan_id,
        expect,
        transition,
        actor,
        outcome="applied",
        reason_code=None,
        epoch=expect.epoch if expect.epoch is not None else current_epoch,
        detail={
            "reason": transition.reason,
            "previous_phase": current_phase,
            "phase": new_phase,
            "version": new_version,
            "tables": sorted(transition.table_writes),
        },
    )

    event: Optional[dict[str, Any]] = None
    if transition.event is not None:
        event = dict(transition.event)
    elif new_phase != current_phase:
        event = {"phase": new_phase, "previous_phase": current_phase}

    return (
        ApplyResult(ok=True, code=None, version=new_version, phase=new_phase),
        event,
    )


def _refuse(
    conn: sqlite3.Connection,
    plan_id: str,
    expect: Expectation,
    transition: Transition,
    actor: Actor,
    code: ReasonCode,
    *,
    current_phase: Optional[str],
    current_version: int,
    epoch: Optional[int],
    detail: Mapping[str, Any],
) -> ApplyResult:
    """Record the refusal and report it.

    The plan's own row is left exactly as it was — that is what "the
    write did not happen" means.  The audit row is the one thing that
    is written: it is how a disagreement between two writers becomes
    visible at all.
    """
    _write_audit(
        conn,
        plan_id,
        expect,
        transition,
        actor,
        outcome="rejected",
        reason_code=code,
        epoch=expect.epoch if expect.epoch is not None else epoch,
        detail=detail,
    )
    return ApplyResult(
        ok=False,
        code=code,
        version=current_version,
        phase=current_phase,
        detail=dict(detail),
    )


def _publish_event(
    plan_id: str, event: Mapping[str, Any], phase: Optional[str]
) -> None:
    """Publish the transition's event, after the commit.

    Imported lazily: the event bus is a notification layer, and the
    authority must not depend on it at import time (a subscriber that
    cannot be reached must not keep the state from being written).
    """
    from notifications.state_events import (
        KIND_PLAN_PHASE_CHANGED,
        publish_safe,
    )

    payload = dict(event)
    kind = payload.pop("kind", KIND_PLAN_PHASE_CHANGED)
    payload.pop("plan_id", None)
    if phase is not None:
        payload.setdefault("phase", phase)
    publish_safe(kind, plan_id, **payload)


def _invalidate_snapshot_cache(plan_id: str) -> None:
    """Drop the cached snapshot of ``plan_id`` — the write has landed.

    The cache holds one entry per plan: the version the snapshot was
    assembled from and the snapshot itself.  A write moves the
    version, so the entry describes a state that no longer exists.

    It is dropped AFTER the commit, never before: an entry that
    disappears while the write is still uncommitted would let a reader
    rebuild a snapshot from a row that is about to change again — and
    the version the entry carries is the version of the *committed*
    row, which is the only one a reader may be told about.

    Imported lazily, for the same reason the event bus is: the
    snapshot builder is a reader, and a reader must not be a
    dependency of the write path.
    """
    try:
        from plan_status import invalidate_plan_snapshot
    except ImportError:  # pragma: no cover - the reader is optional
        return
    invalidate_plan_snapshot(plan_id)


# ---------------------------------------------------------------------------
# The stage lifecycle: mint a generation, finish it
# ---------------------------------------------------------------------------
#
# A *stage* is one executor's turn with a plan: the execution stage,
# the verification stage, a repair stage.  Two things have to be true
# of every stage, and neither of them is about the phase:
#
# 1. only the stage that is running may end it — an executor that was
#    superseded, and that wakes up afterwards, must not be able to
#    write the plan's terminal state;
# 2. only one ending may land — two endings inside one generation is
#    the case a version cannot express, because the second ending can
#    read the latest version and still be wrong.
#
# The *generation* is what answers both.  ``start_stage`` mints it as
# *the previous generation plus one* and hands back the
# ``StageHandle`` that owns it; ``finish_stage`` carries that handle
# back and the authority compares it with the row INSIDE the
# transaction that performs the write.  A handle that does not match
# is discarded: nothing is written to the plan, the phase neither
# advances nor retreats, and the attempt is audited.
#
# The version cannot do this job, and the reason is worth keeping in
# view: the version answers "is what I read still the latest", the
# generation answers "am I still the one that is running".  A late
# executor reads the latest version and would pass a version check.


#: The generation each stage token belongs to.
#:
#: A writer that keeps its identity but not its handle — the
#: verification round, the repair round, both of which already carry
#: a round token — needs to know *which* generation that identity
#: belongs to.  The row cannot answer it: the row carries the
#: **current** generation, which is the whole point of the guard.  So
#: the authority remembers, in the same transaction that minted the
#: generation, which generation each identity was minted with.
#:
#: This is a map from identity to generation, never the other way
#: round.  Looking the generation up in the row would make the guard
#: vacuous: the row would always answer "the current one".
_STAGE_EPOCHS: dict[tuple[str, str], int] = {}
_STAGE_EPOCHS_LOCK = threading.Lock()


def _remember_stage_epoch(plan_id: str, token: str, epoch: int) -> None:
    """Record which generation the identity ``token`` was minted with."""
    key = (str(plan_id or ""), str(token or ""))
    if not key[1]:
        return
    with _STAGE_EPOCHS_LOCK:
        _STAGE_EPOCHS[key] = int(epoch)


def stage_epoch_for(
    plan_id: str,
    token: str,
    *,
    db_path: Optional[str | Path] = None,
) -> Optional[int]:
    """The generation the stage named by ``token`` belongs to.

    ``None`` when this authority cannot say — which means the caller
    has no generation to carry, and therefore cannot make a guarded
    write at all.

    The answer is looked up, not read from the row: the row carries
    the generation that is current *now*, and a writer that asks the
    row "which generation am I?" gets the wrong answer every time.

    Two sources, in this order:

    * the registry — the generation this identity was minted with, in
      the transaction that minted it.  This is the answer for an
      identity that has since been overtaken, which is exactly the
      answer a late writer needs;
    * the row — for the identity the row still names.  A backend that
      restarted forgot its registry, but the row still says which
      generation the identity it names holds.  An identity the row does
      not name any more is not answered from there: the row cannot say
      which generation it used to hold.
    """
    key = (str(plan_id or ""), str(token or ""))
    if not key[1]:
        return None
    with _STAGE_EPOCHS_LOCK:
        epoch = _STAGE_EPOCHS.get(key)
    if epoch is not None:
        return epoch
    return _row_epoch_for_token(plan_id, token, db_path)


def _row_epoch_for_token(
    plan_id: str,
    token: str,
    db_path: Optional[str | Path] = None,
) -> Optional[int]:
    """The generation the row says this identity holds — if it says.

    Read-only, and deliberately narrow: it answers for the identity
    the row NAMES, and for nothing else.  A row that names a different
    identity has nothing to say about this one.
    """
    try:
        conn = _connect(db_path)
    except Exception:  # noqa: BLE001 — an unreadable row is no answer
        return None
    try:
        row = conn.execute(
            "SELECT executor_epoch FROM plan_routing "
            "WHERE plan_id = ? AND executor_token = ?",
            (plan_id, token),
        ).fetchone()
    except Exception:  # noqa: BLE001 — an unreadable row is no answer
        return None
    finally:
        conn.close()
    if row is None or row[0] is None:
        return None
    return int(row[0])


def check_generation(
    plan_id: str,
    epoch: int,
    *,
    role: str = "",
    token: Optional[str] = None,
    db_path: Optional[str | Path] = None,
) -> ApplyResult:
    """Is this generation still the current one?

    A question, not a decision.  A confirmation writes nothing at all:
    no version bump, no audit row, no phase move — the caller asked,
    and the answer was yes.

    A refusal writes exactly one thing, the audit row.  A late fact
    that left no trace would be a late fact nobody could learn from,
    and the two epochs it carried and met are the whole of what an
    operator needs to see: which generation wrote, and which generation
    is in charge.

    The check happens inside a transaction, against the row as it is at
    that moment, so the answer and the write that follows it cannot
    disagree by more than the time between them.

    This is the door a caller uses when the write it is about to make
    is not ONE write but a sequence of them — the verification
    terminal write is four.  Such a caller cannot afford to have the
    first of them land and the second be refused, so it asks first.
    """
    if epoch is None:
        raise ValueError(
            "a generation check needs a generation: there is nothing to "
            "check without one"
        )

    resolved_epoch = int(epoch)
    resolved_token = token

    def _body(
        conn: sqlite3.Connection,
    ) -> tuple[ApplyResult, Optional[dict[str, Any]]]:
        actor = Actor(role=role or "generation_check")
        expect = Expectation(epoch=resolved_epoch)
        transition = Transition(reason="check_generation")

        row = conn.execute(
            "SELECT current_phase, version, executor_epoch, executor_token "
            "FROM plan_routing WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
        if row is None:
            return (
                _refuse(
                    conn,
                    plan_id,
                    expect,
                    transition,
                    actor,
                    ReasonCode.STATE_NOT_ALLOWED,
                    current_phase=None,
                    current_version=0,
                    epoch=None,
                    detail={"reason": "the plan has no routing row"},
                ),
                None,
            )

        current_phase: str = row[0]
        current_version: int = int(row[1])
        current_epoch: Optional[int] = None if row[2] is None else int(row[2])
        current_token: Optional[str] = row[3]

        stale = _generation_mismatch(
            resolved_epoch,
            resolved_token,
            current_epoch,
            current_token,
            check_token=resolved_token is not None,
        )
        if stale is not None:
            return (
                _refuse(
                    conn,
                    plan_id,
                    expect,
                    transition,
                    actor,
                    ReasonCode.STALE_EPOCH,
                    current_phase=current_phase,
                    current_version=current_version,
                    epoch=current_epoch,
                    detail=stale,
                ),
                None,
            )

        return (
            ApplyResult(
                ok=True,
                code=None,
                version=current_version,
                phase=current_phase,
            ),
            None,
        )

    # ``_in_transaction`` and not ``_locked``: a question must not drop
    # the plan's cached snapshot.  Nothing was written, so nothing has
    # gone stale, and a reader that is told to rebuild the snapshot it
    # already has is being charged for a question it did not ask.
    result, _event = _in_transaction(_body, db_path=db_path)
    return result


def check_generation_in_transaction(
    conn: sqlite3.Connection,
    plan_id: str,
    epoch: Optional[int],
    *,
    role: str = "",
    reason: str = "",
) -> Optional[ApplyResult]:
    """Is this writer's generation still the current one?  Decided HERE.

    The question and the write it guards have to be the SAME
    transaction, so this door cannot open a connection of its own: it
    reads the row through the connection the caller is holding and it
    writes the refusal through that same connection.  A check that ran
    in a transaction of its own would answer a question about a row
    that may already have moved on by the time the caller's write
    lands.

    :func:`check_generation` is the same question asked from the
    outside: it opens its own transaction, and it is the right door
    for the caller whose write is a SEQUENCE of writes and therefore
    has to know in advance.  This one is for the caller that writes
    ONE row inside a transaction it already owns — the repository that
    writes ``plan_verification``.

    ``None`` when the writer belongs to the current generation, and
    ``None`` when it names no generation at all: a writer that names
    none is not a guarded write, and refusing it for that would refuse
    every writer that predates the generation.

    An :class:`ApplyResult` carrying ``STALE_EPOCH`` when it does not
    belong: the refusal is audited — through the one writer that
    writes audit rows — with the stale generation the writer carried
    and the generation that is current now.  Nothing else is written:
    the caller's row keeps the value it had.
    """
    if epoch is None:
        # The writer names no generation: there is nothing to compare,
        # and the write is not a guarded one.
        return None
    row = conn.execute(
        "SELECT current_phase, version, executor_epoch FROM plan_routing "
        "WHERE plan_id = ?",
        (plan_id,),
    ).fetchone()
    if row is None:
        # No routing row: no generation to compare against, and no plan
        # to write a refusal about.
        return None
    current_phase: str = row[0]
    current_version: int = int(row[1])
    current_epoch: Optional[int] = None if row[2] is None else int(row[2])
    stale = _generation_mismatch(
        int(epoch),
        None,
        current_epoch,
        None,
        check_token=False,
    )
    if stale is None:
        return None
    return _refuse(
        conn,
        plan_id,
        Expectation(epoch=int(epoch)),
        Transition(
            reason=reason or "the caller's generation is no longer the current one"
        ),
        Actor(role=role or "generation_check"),
        ReasonCode.STALE_EPOCH,
        current_phase=current_phase,
        current_version=current_version,
        epoch=current_epoch,
        detail=stale,
    )


def start_stage(
    plan_id: str,
    role: str,
    *,
    pid: Optional[int] = None,
    target_phase: Optional[str] = None,
    token: Optional[str] = None,
    allowed_source_phases: Optional[Sequence[str]] = None,
    enforce_transition: bool = True,
    executor_running: bool = False,
    executor_detail: Optional[Mapping[str, Any]] = None,
) -> StageHandle:
    """Mint a generation for ``plan_id`` and hand back the handle that owns it.

    The minting happens in the transaction that writes the executor's
    identity, so "which generation is current" and "who owns the
    plan" cannot disagree: there is no window in which the row says
    one thing and the handle says another.

    The new generation is *the previous one plus one*.  The counter in
    ``plan_routing.executor_epoch`` only ever goes up and a generation
    is never reused — that is what makes a stale handle recognisable:
    the executor that wakes up holding the old handle carries a number
    the row has moved past.

    ``target_phase`` is the phase the plan should be in once the stage
    has started, if it should move at all.  The frozen tables decide
    whether the move is legal; an illegal one is refused with
    ``STATE_NOT_ALLOWED`` rather than performed.  The default is no
    move — a stage that starts without a phase change is a normal
    thing, and the phase is the caller's business.

    ``token`` names the stage's own identity.  It is ``None`` for a
    stage that has no identity of its own — the authority mints one —
    and it is the round's own token for a stage that already has one
    (the verification round, the repair round).  Passing the round's
    token keeps ONE identity in the system instead of two: the token
    the round already carries is the token the row carries, and
    :func:`stage_epoch_for` can answer "which generation does this
    token belong to?" for the writer that kept the token but not the
    handle.

    **The admission.**  ``allowed_source_phases`` names the phases the
    plan may be in for this stage to begin at all, and
    ``executor_running`` says whether somebody is already working on
    the plan.  Both are answered INSIDE the transaction that mints the
    generation, and the order is the contract: **the phase first, the
    executor second.**  A plan whose phase does not allow this stage
    is refused with ``STATE_NOT_ALLOWED`` whether or not somebody is
    running it — "the executor is running" is not an answer a caller
    can act on when the truth is "this plan may not start here".  A
    plan whose phase allows the stage and whose executor is already
    running is refused with ``EXECUTOR_RUNNING``.

    Either refusal writes nothing: no phase, no version, no
    generation, no executor columns.  The only thing it writes is the
    audit row that makes the disagreement visible.

    ``enforce_transition`` says whether the phase tables decide
    whether the move to ``target_phase`` is legal.  It is ``True`` for
    a stage that IS the workflow's next step and ``False`` for a
    mirror write — a row that records a decision somebody else already
    took (the routing CAS has always been exactly that).

    Raises
    ------
    StageRefused
        If the start was refused: the plan has no routing row, the
        phase it asks for is not one it may go to, the phase does not
        allow this stage, an executor is already running, or the plan
        was busy for longer than the budget.  The refusal is in
        ``.result``, and :func:`refusal_body` turns it into the one
        envelope every refusal travels in.
    ValueError
        If the request itself is wrong: an empty ``role``.
    """
    if not role:
        raise ValueError(
            "a stage needs a role: it names the executor that owns the plan"
        )

    minted: list[StageHandle] = []

    def _body(
        conn: sqlite3.Connection,
    ) -> tuple[ApplyResult, Optional[dict[str, Any]]]:
        handle, result, event = _start_stage_in_transaction(
            conn,
            plan_id,
            role,
            pid=pid,
            target_phase=target_phase,
            token=token,
            allowed_source_phases=allowed_source_phases,
            enforce_transition=enforce_transition,
            executor_running=executor_running,
            executor_detail=executor_detail,
        )
        if handle is not None:
            minted.append(handle)
        return result, event

    result, _event = _locked(plan_id, _body)
    if not minted:
        # The start was refused: either the transaction said no, or the
        # plan was busy for the whole budget and the body never ran.
        # Both are the same shape to the caller — a refusal.
        raise StageRefused(result)
    return minted[0]


def admit_stage(
    plan_id: str,
    role: str,
    *,
    allowed_source_phases: Optional[Sequence[str]] = None,
    target_phase: Optional[str] = None,
    enforce_transition: bool = True,
    executor_running: bool = False,
    executor_detail: Optional[Mapping[str, Any]] = None,
) -> ApplyResult:
    """Ask whether a stage may start — without starting one.

    The check-only door.  It runs the SAME admission as
    :func:`start_stage`, in the SAME order (the phase first, the
    executor second), and it produces the SAME refusal codes.  What it
    does NOT do is mint a generation: the row is not touched, no phase
    moves, no version moves.

    A caller that only wants to know "may this plan start?" — the
    verification start, whose round mints its generation further down —
    asks here instead of reading the row itself.  A route that reads
    the row itself has to be told what the row means, and two such
    routes answer the same question two different ways.

    The one write a refusal leaves behind is the audit row: a
    disagreement between two writers is only visible if somebody wrote
    it down.
    """
    if not role:
        raise ValueError(
            "a stage needs a role: it names the executor that owns the plan"
        )

    def _body(
        conn: sqlite3.Connection,
    ) -> tuple[ApplyResult, Optional[dict[str, Any]]]:
        admission, refusal = _admit_in_transaction(
            conn,
            plan_id,
            role,
            allowed_source_phases=allowed_source_phases,
            target_phase=target_phase,
            enforce_transition=enforce_transition,
            executor_running=executor_running,
            executor_detail=executor_detail,
        )
        if admission is None:
            return refusal, None
        return (
            ApplyResult(
                ok=True,
                code=None,
                version=int(admission["current_version"]),
                phase=admission["current_phase"],
            ),
            None,
        )

    result, _event = _in_transaction(_body)
    return result


def refusal_body(result: ApplyResult) -> dict[str, Any]:
    """The one envelope every refusal travels in.

    ``{"error": {"code", "current_phase", "version"}}`` — ``code`` is
    the machine-decidable reason, a member of :class:`ReasonCode`, and
    the phase and the version say WHICH state refused, so a caller can
    decide whether to re-read the plan and try again.

    The shape is the same for every refusal, on every door.  A caller
    that has to know which endpoint it called to understand the refusal
    is a caller that cannot branch on the code.
    """
    if result.ok:
        raise ValueError(
            "a refusal body is for a refusal: this result was applied"
        )
    code = (
        result.code if result.code is not None else ReasonCode.STATE_NOT_ALLOWED
    )
    return {
        "error": {
            "code": str(code),
            "current_phase": result.phase,
            "version": int(result.version),
        }
    }


def _admit_in_transaction(
    conn: sqlite3.Connection,
    plan_id: str,
    role: str,
    *,
    allowed_source_phases: Optional[Sequence[str]] = None,
    target_phase: Optional[str] = None,
    enforce_transition: bool = True,
    executor_running: bool = False,
    executor_detail: Optional[Mapping[str, Any]] = None,
) -> tuple[Optional[dict[str, Any]], Optional[ApplyResult]]:
    """The admission decision, inside the caller's transaction.

    The ORDER is the contract, and it is the whole point of this
    function:

    1. **the phase first** — is the plan in a phase from which this
       stage may begin at all?  A plan that is not is refused with
       ``STATE_NOT_ALLOWED``;
    2. **the executor second** — is somebody already working on the
       plan?  A plan that is, is refused with ``EXECUTOR_RUNNING``.

    The two are different facts and they get different codes.  Asking
    the executor first answers "somebody is running" for a plan that is
    not allowed to start at all — and the caller cannot act on that
    answer: the plan is not busy, it is forbidden.

    Returns ``(admission, refusal)`` — exactly one of the two is
    ``None``.  ``admission`` carries the facts a writer needs; the
    ``refusal`` is an :class:`ApplyResult` that has already been
    audited.
    """
    actor = Actor(role=role)

    row = conn.execute(
        "SELECT current_phase, version, executor_epoch, completed_phases "
        "FROM plan_routing WHERE plan_id = ?",
        (plan_id,),
    ).fetchone()

    if row is None:
        return (
            None,
            _refuse(
                conn,
                plan_id,
                Expectation(),
                Transition(reason=f"admit_stage: {role}"),
                actor,
                ReasonCode.STATE_NOT_ALLOWED,
                current_phase=None,
                current_version=0,
                epoch=None,
                detail={"reason": "the plan has no routing row"},
            ),
        )

    current_phase: str = row[0]
    current_version: int = int(row[1])
    current_epoch: Optional[int] = None if row[2] is None else int(row[2])
    completed = _decode_completed_phases(row[3])

    # 1. The phase.  A plan that is not in one of the phases this
    #    stage may begin from is refused as such — before anybody asks
    #    whether an executor is running.
    if allowed_source_phases is not None:
        allowed = tuple(str(phase) for phase in allowed_source_phases)
        if current_phase not in allowed:
            return (
                None,
                _refuse(
                    conn,
                    plan_id,
                    Expectation(),
                    Transition(reason=f"admit_stage: {role}"),
                    actor,
                    ReasonCode.STATE_NOT_ALLOWED,
                    current_phase=current_phase,
                    current_version=current_version,
                    epoch=current_epoch,
                    detail={
                        "reason": "the phase does not allow this stage",
                        "current_phase": current_phase,
                        "allowed_phases": list(allowed),
                    },
                ),
            )

    # 2. The target phase.  A mirror write unless the caller says the
    #    workflow's own rules decide.
    new_phase = current_phase
    if target_phase is not None:
        new_phase, refusal = _resolve_phase_move(
            current_phase,
            target_phase,
            completed,
            enforce=enforce_transition,
        )
        if refusal is not None:
            return (
                None,
                _refuse(
                    conn,
                    plan_id,
                    Expectation(),
                    Transition(
                        target_phase=target_phase,
                        reason=f"admit_stage: {role}",
                    ),
                    actor,
                    ReasonCode.STATE_NOT_ALLOWED,
                    current_phase=current_phase,
                    current_version=current_version,
                    epoch=current_epoch,
                    detail=refusal,
                ),
            )

    # 3. The executor.  The plan may start here, and somebody is
    #    already working on it: that is a different refusal, with a
    #    different code.
    if executor_running:
        detail: dict[str, Any] = {
            "reason": "an executor is already running for this plan",
        }
        for key, value in dict(executor_detail or {}).items():
            # The slug above is the authority's; the caller's facts
            # (which pids, which round) fill in around it.
            detail.setdefault(key, value)
        return (
            None,
            _refuse(
                conn,
                plan_id,
                Expectation(),
                Transition(reason=f"admit_stage: {role}"),
                actor,
                ReasonCode.EXECUTOR_RUNNING,
                current_phase=current_phase,
                current_version=current_version,
                epoch=current_epoch,
                detail=detail,
            ),
        )

    return (
        {
            "current_phase": current_phase,
            "current_version": current_version,
            "current_epoch": current_epoch,
            "completed": completed,
            "new_phase": new_phase,
        },
        None,
    )


def _start_stage_in_transaction(
    conn: sqlite3.Connection,
    plan_id: str,
    role: str,
    *,
    pid: Optional[int],
    target_phase: Optional[str],
    token: Optional[str] = None,
    allowed_source_phases: Optional[Sequence[str]] = None,
    enforce_transition: bool = True,
    executor_running: bool = False,
    executor_detail: Optional[Mapping[str, Any]] = None,
) -> tuple[Optional[StageHandle], ApplyResult, Optional[dict[str, Any]]]:
    """Mint the generation, in the caller's transaction.

    The row is read and the new generation is computed from it HERE,
    inside the transaction, and not by the caller: a generation minted
    outside the transaction is a generation two concurrent starts could
    mint twice, and then two executors would believe they own the
    plan.
    """
    now = _now_iso()
    actor = Actor(role=role)

    admission, refusal = _admit_in_transaction(
        conn,
        plan_id,
        role,
        allowed_source_phases=allowed_source_phases,
        target_phase=target_phase,
        enforce_transition=enforce_transition,
        executor_running=executor_running,
        executor_detail=executor_detail,
    )
    if admission is None:
        return (None, refusal, None)

    current_phase: str = admission["current_phase"]
    current_version: int = int(admission["current_version"])
    current_epoch: Optional[int] = admission["current_epoch"]
    completed: list[str] = admission["completed"]
    new_phase: str = admission["new_phase"]

    # The stage is an executor's turn with the plan, so the plan has
    # to be one that is being executed — or one that is about to be.
    # A stage minted for a plan that is being *produced* would name an
    # executor for a plan that has none, and the row would say so
    # forever after the plan moved on.
    #
    # The check is inside the transaction, so a refused mint writes
    # nothing at all: no executor columns, no generation, no audit
    # row.  It is raised rather than refused because it is a
    # programmer error, the same kind of error the other doors raise.
    if not _phase_can_host_a_stage(new_phase):
        raise ValueError(
            f"a stage may not be minted for the phase {new_phase!r}: "
            f"only a dispatch phase ({sorted(DISPATCH_PHASES)}) or a "
            f"phase a dispatch may begin from can host an executor"
        )

    new_epoch = (current_epoch or 0) + 1
    if token is None:
        token = secrets.token_hex(16)
    else:
        token = str(token).strip()
        if not token:
            raise ValueError(
                "a stage that names its own identity has to name a "
                "non-empty one: an empty token names no stage"
            )
    new_version = current_version + 1

    columns: dict[str, Any] = {
        "version": new_version,
        "updated_at": now,
        "executor_role": role,
        "executor_epoch": new_epoch,
        "executor_token": token,
        "executor_started_at": now,
        # The owner of THIS generation is not known yet.  The pid of the
        # generation before it says nothing about this one, and leaving
        # it behind would let a renewal of this generation check the
        # liveness of a process that belongs to somebody else — a dead
        # process is what an expired lease turns into an inferred
        # terminal state.
        "executor_pid": None,
    }
    if pid is not None:
        columns["executor_pid"] = int(pid)
    if new_phase != current_phase:
        columns["current_phase"] = new_phase
        columns["completed_phases"] = json.dumps(
            _next_completed_phases(current_phase, new_phase, completed)
        )

    assignments = ", ".join(f"{column} = ?" for column in columns)
    conn.execute(
        f"UPDATE plan_routing SET {assignments} WHERE plan_id = ?",
        tuple(columns.values()) + (plan_id,),
    )

    expect = Expectation(epoch=new_epoch)
    transition = Transition(
        target_phase=target_phase, reason=f"start_stage: {role}"
    )
    _write_audit(
        conn,
        plan_id,
        expect,
        transition,
        actor,
        outcome="applied",
        reason_code=None,
        epoch=new_epoch,
        detail={
            "reason": transition.reason,
            "role": role,
            "epoch": new_epoch,
            "previous_phase": current_phase,
            "phase": new_phase,
            "version": new_version,
        },
    )

    event: Optional[dict[str, Any]] = None
    if new_phase != current_phase:
        event = {"phase": new_phase, "previous_phase": current_phase}

    handle = StageHandle(
        plan_id=plan_id, role=role, epoch=new_epoch, token=token
    )
    _remember_stage_epoch(plan_id, token, new_epoch)
    return (
        handle,
        ApplyResult(ok=True, code=None, version=new_version, phase=new_phase),
        event,
    )


def finish_stage(
    handle: Optional[StageHandle] = None,
    outcome: str = "",
    *,
    plan_id: Optional[str] = None,
    role: str = "",
    epoch: Optional[int] = None,
    token: Optional[str] = None,
    seq: Optional[int] = None,
    target_phase: Optional[str] = None,
    table_writes: Optional[Mapping[str, Mapping[str, Any]]] = None,
    enforce_transition: bool = True,
    completed_phases: Optional[Sequence[str]] = None,
    completed_phases_mode: str = "merge",
) -> ApplyResult:
    """End the stage, if the stage is still the current one.

    **This is the one door the three kinds of terminal write go
    through** — the execution stage's ending, the repair round's
    ending and the verification round's ending all land here, so all
    three are refused by the same rule and audited the same way.

    Two ways to name the stage, one door:

    * a :class:`StageHandle` — the identity :func:`start_stage` handed
      back.  The handle carries the generation AND the token, so both
      are compared;
    * an ``epoch`` (with the ``token`` that belongs to it, when the
      caller has one) — for the writer that kept the generation but
      not the handle.  :func:`stage_epoch_for` answers "which
      generation does this token belong to?" for exactly that case.

    The check happens inside the transaction that performs the write.
    That is the whole point: a late executor that wakes up after its
    generation was superseded must not be able to write the plan's
    terminal state, and the only place that can tell is the row as it
    is at the moment of the write.

    Two guards, in this order:

    ``seq``
        A fact that has already been applied is a replay.  Nothing is
        written, nothing is audited, the version does not move, and the
        caller is told the fact is applied — the same answer it got
        the first time.  The sequence number is asked first because it
        is the more specific statement: "this exact fact is already
        in" leaves no room for the second ending inside one generation.

    ``epoch``
        The generation.  A handle from a superseded generation is
        discarded: ``STALE_EPOCH``, nothing written to the plan, the
        phase neither advances nor retreats, and the attempt audited
        with the stale epoch it carried and the epoch that is current.

    A finish that is allowed *retires* the generation: the counter
    moves on, so a SECOND finish inside the same generation is stale
    by definition.  That is the case the version cannot express — the
    second ending can read the latest version and still be wrong.

    ``target_phase`` is the phase the plan should be in once the stage
    has ended.  The frozen tables decide whether the move is legal; an
    illegal one is refused with ``STATE_NOT_ALLOWED`` rather than
    performed.  ``enforce_transition=False`` relaxes that for a
    *mirror* write — a row that records a decision somebody else
    already took.

    ``table_writes`` are the other columns the ending writes, in the
    SAME transaction as the phase: the verdict on ``plan_verification``
    and the phase on ``plan_routing`` land together or not at all.

    Raises
    ------
    ValueError
        If the request itself is wrong: no outcome, no plan, a column
        the authority owns, or a table the authority does not write.
    """
    if not outcome:
        raise ValueError(
            "a stage that ends has to say how it ended: the outcome is "
            "what lands in the audit trail"
        )

    if handle is not None:
        resolved_plan_id = handle.plan_id
        resolved_role = handle.role
        resolved_epoch: Optional[int] = int(handle.epoch)
        resolved_token: Optional[str] = handle.token
    else:
        resolved_plan_id = str(plan_id or "")
        resolved_role = str(role or "")
        resolved_epoch = None if epoch is None else int(epoch)
        resolved_token = token

    if not resolved_plan_id:
        raise ValueError(
            "a stage that ends has to name its plan: the ending is "
            "written to a plan, not to a handle"
        )

    writes = {
        table: dict(columns)
        for table, columns in (table_writes or {}).items()
    }
    unknown_tables = sorted(
        table for table in writes if table not in WRITABLE_TABLES
    )
    if unknown_tables:
        raise ValueError(
            f"unknown table(s) in table_writes: {unknown_tables}; the "
            f"authority writes only {list(WRITABLE_TABLES)}"
        )
    for table, columns in writes.items():
        if table == "plan_routing":
            owned = sorted(
                column for column in columns
                if column in _AUTHORITY_OWNED_COLUMNS
            )
            if owned:
                raise ValueError(
                    f"table_writes['plan_routing'] may not carry {owned}: "
                    "the authority owns those columns — the phase comes "
                    "from target_phase, the version from the commit "
                    "itself"
                )
    if completed_phases_mode not in ("merge", "replace"):
        raise ValueError(
            "completed_phases_mode must be 'merge' or 'replace'; got "
            f"{completed_phases_mode!r}"
        )

    result, _event = _locked(
        resolved_plan_id,
        lambda conn: _finish_in_transaction(
            conn,
            resolved_plan_id,
            resolved_role,
            outcome,
            epoch=resolved_epoch,
            token=resolved_token,
            seq=seq,
            target_phase=target_phase,
            table_writes=writes,
            enforce_transition=enforce_transition,
            completed_phases=completed_phases,
            completed_phases_mode=completed_phases_mode,
        ),
    )
    return result


def _finish_in_transaction(
    conn: sqlite3.Connection,
    plan_id: str,
    role: str,
    outcome: str,
    *,
    epoch: Optional[int],
    token: Optional[str],
    seq: Optional[int],
    target_phase: Optional[str],
    table_writes: Mapping[str, Mapping[str, Any]],
    enforce_transition: bool,
    completed_phases: Optional[Sequence[str]],
    completed_phases_mode: str,
) -> tuple[ApplyResult, Optional[dict[str, Any]]]:
    """End the stage, in the caller's transaction.

    Every comparison below is made against the row as it is right now,
    inside the transaction that performs the write — so the answer and
    the write cannot disagree, and a handle that was current a moment
    ago and is not any more is refused.

    The token is compared only when the caller named one.  A caller
    that carries nothing but the generation is compared on the
    generation alone: the token is the identity of a handle, and a
    caller that never held the handle never had the token to compare.
    """
    now = _now_iso()
    actor = Actor(role=role)
    expect = Expectation(epoch=epoch, seq=seq)
    transition = Transition(
        target_phase=target_phase,
        table_writes=table_writes,
        reason=f"finish_stage: {outcome}",
        completed_phases=completed_phases,
        completed_phases_mode=completed_phases_mode,
        enforce_transition=enforce_transition,
    )

    # The columns the caller wants written have to be columns that
    # exist — a typo in a column name is a bug in the caller and has to
    # read like one, not like a low-level SQLite error three layers
    # down.  Checked before anything is written, so a refused request
    # leaves nothing behind.
    for table, table_columns in table_writes.items():
        known = _table_columns(conn, table)
        unknown = sorted(column for column in table_columns if column not in known)
        if unknown:
            raise ValueError(
                f"unknown column(s) for table {table!r}: {unknown}; the "
                f"table has {sorted(known)}"
            )

    row = conn.execute(
        "SELECT current_phase, version, executor_epoch, executor_token, "
        "last_applied_seq, completed_phases, executor_role "
        "FROM plan_routing WHERE plan_id = ?",
        (plan_id,),
    ).fetchone()

    if row is None:
        return (
            _refuse(
                conn,
                plan_id,
                expect,
                transition,
                actor,
                ReasonCode.STATE_NOT_ALLOWED,
                current_phase=None,
                current_version=0,
                epoch=None,
                detail={"reason": "the plan has no routing row"},
            ),
            None,
        )

    current_phase: str = row[0]
    current_version: int = int(row[1])
    current_epoch: Optional[int] = None if row[2] is None else int(row[2])
    current_token: Optional[str] = row[3]
    last_applied_seq: int = 0 if row[4] is None else int(row[4])
    completed = _decode_completed_phases(row[5])
    executor_role: Optional[str] = None if row[6] is None else str(row[6])

    # 1. The fact has already been applied: a replay.  Nothing is
    #    written, nothing is audited, the version does not move.
    if seq is not None and int(seq) <= last_applied_seq:
        return (
            ApplyResult(
                ok=True,
                code=None,
                version=current_version,
                phase=current_phase,
            ),
            None,
        )

    # 2. The generation.  A writer that does not belong to the current
    #    generation is discarded: the phase neither advances nor
    #    retreats, the version does not move, and the attempt is
    #    audited with the stale epoch it carried.
    stale = _generation_mismatch(
        epoch,
        token,
        current_epoch,
        current_token,
        check_token=token is not None,
    )
    if stale is not None:
        return (
            _refuse(
                conn,
                plan_id,
                expect,
                transition,
                actor,
                ReasonCode.STALE_EPOCH,
                current_phase=current_phase,
                current_version=current_version,
                epoch=current_epoch,
                detail=stale,
            ),
            None,
        )

    # 3. The phase the caller wants the plan to be in.
    new_phase = current_phase
    if target_phase is not None:
        new_phase, refusal = _resolve_phase_move(
            current_phase,
            target_phase,
            completed,
            enforce=enforce_transition,
        )
        if refusal is not None:
            return (
                _refuse(
                    conn,
                    plan_id,
                    expect,
                    transition,
                    actor,
                    ReasonCode.STATE_NOT_ALLOWED,
                    current_phase=current_phase,
                    current_version=current_version,
                    epoch=current_epoch,
                    detail=refusal,
                ),
                None,
            )

    # 4. The write.  The generation is retired as part of it, so the
    #    second ending inside this very generation is stale by
    #    definition — and nobody owns the plan any more, which is what
    #    the executor columns say when there is no executor.
    new_version = current_version + 1
    columns: dict[str, Any] = {
        "version": new_version,
        "updated_at": now,
    }
    if epoch is not None:
        columns["executor_epoch"] = int(epoch) + 1
        columns["executor_role"] = None
        columns["executor_pid"] = None
        columns["executor_token"] = None
        columns["executor_started_at"] = None
        columns["lease_expires_at"] = None
    if seq is not None:
        columns["last_applied_seq"] = int(seq)
    if new_phase != current_phase:
        columns["current_phase"] = new_phase
        columns["completed_phases"] = json.dumps(
            _ledger_after(
                current_phase,
                new_phase,
                completed,
                True,
                completed_phases,
                completed_phases_mode,
            )
        )
    elif completed_phases is not None:
        columns["completed_phases"] = json.dumps(
            _ledger_after(
                current_phase,
                new_phase,
                completed,
                False,
                completed_phases,
                completed_phases_mode,
            )
        )

    # The caller's own columns for the routing row — the plan-state
    # metadata the ending carries — land in the same UPDATE, so the
    # verdict and the phase cannot disagree.
    caller_routing = dict(table_writes.get("plan_routing") or {})
    columns.update(caller_routing)

    assignments = ", ".join(f"{column} = ?" for column in columns)
    conn.execute(
        f"UPDATE plan_routing SET {assignments} WHERE plan_id = ?",
        tuple(columns.values()) + (plan_id,),
    )

    for table, table_columns in table_writes.items():
        if table == "plan_routing":
            continue
        _upsert_row(conn, table, plan_id, table_columns, now)

    # The ending set the plan's phase: a verification round that still
    # claims to be live is closed here, in the same transaction as the
    # phase — the two halves of one fact.
    _close_live_verification_row(
        conn,
        plan_id,
        _phase_the_write_lands_on(target_phase, current_phase, new_phase),
        now,
        executor_role=executor_role,
    )

    _write_audit(
        conn,
        plan_id,
        expect,
        transition,
        actor,
        outcome="applied",
        reason_code=None,
        epoch=epoch,
        detail={
            "reason": transition.reason,
            "outcome": outcome,
            "role": role,
            "previous_phase": current_phase,
            "phase": new_phase,
            "version": new_version,
            "tables": sorted(table_writes),
        },
    )

    event: Optional[dict[str, Any]] = None
    if new_phase != current_phase:
        event = {"phase": new_phase, "previous_phase": current_phase}

    return (
        ApplyResult(ok=True, code=None, version=new_version, phase=new_phase),
        event,
    )


def _generation_mismatch(
    epoch: Optional[int],
    token: Optional[str],
    current_epoch: Optional[int],
    current_token: Optional[str],
    *,
    check_token: bool,
) -> Optional[Mapping[str, Any]]:
    """Why this writer is not the current generation — ``None`` when it is.

    The comparison is made inside the transaction that performs the
    write, so the answer and the write cannot disagree.

    Two things can be compared.  The *epoch* is the generation counter
    — the number that says which run of the stage this is.  The *token*
    is the identity the executor's child process carries; a writer
    with the right epoch and the wrong token was not minted by the
    authority, so it is refused the same way.

    The token is compared **only when the caller named one**.  A
    writer that carries nothing but a generation never held the
    identity, and asking it to match an identity it does not have
    would refuse every such writer for the wrong reason.  The
    generation alone is enough to tell a late fact from a current
    one, and that is what the guard is for.

    The reason code is ``STALE_EPOCH`` for both: the vocabulary is
    closed, and "this writer does not belong to the generation that
    owns the plan" is one fact, not two.  Which of the two compared
    fields said so is still recorded — under ``mismatch`` — so that a
    reader of the audit trail does not have to guess which one it was.
    """
    if epoch is None:
        # The caller named no generation: there is nothing to compare,
        # and the write is not a guarded write at all.
        return None
    if current_epoch is None or int(epoch) != int(current_epoch):
        return {
            "mismatch": "epoch",
            "reason": "the caller's generation is no longer the current one",
            "expected_epoch": int(epoch),
            "current_epoch": current_epoch,
        }
    if check_token and token != current_token:
        return {
            "mismatch": "token",
            "reason": "the handle is not the one this generation was given",
            "expected_epoch": int(epoch),
            "current_epoch": current_epoch,
        }
    return None


def _check_epoch(
    handle: StageHandle,
    current_epoch: Optional[int],
    current_token: Optional[str],
) -> Optional[Mapping[str, Any]]:
    """Why this handle is not the current generation — ``None`` when it is.

    The comparison is made inside the transaction that performs the
    write, so the answer and the write cannot disagree.

    A handle names both the generation and the identity, so both are
    compared — see :func:`_generation_mismatch`, which is the one
    place the rule lives.
    """
    return _generation_mismatch(
        int(handle.epoch),
        handle.token,
        current_epoch,
        current_token,
        check_token=True,
    )


# ---------------------------------------------------------------------------
# The process of a generation
# ---------------------------------------------------------------------------


def _process_alive(pid: Optional[int]) -> bool:
    """True when ``pid`` still names a running process.

    The question is asked of the kernel and not of a record: signal 0
    asks "is this process there?" without delivering anything, and the
    kernel's answer is the only one that cannot go stale between the
    question and the write that depends on it.

    A process this process may not signal still exists, so a
    ``PermissionError`` means "alive".  A pid that names nothing means
    "gone".  A child that has exited but has not been reaped is still a
    row in the process table — which is exactly why the parent that
    spawned it has to reap it before its pid is evidence of anything.

    The probe is local to this module on purpose.  The dependency
    direction this module keeps — the phase vocabulary and the
    state-machine database layer, and nothing else — is what makes the
    write path impossible to reach from anywhere but here, and a second
    liveness implementation in another module would be a second answer
    to the same question.
    """
    if pid is None:
        return False
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        # The pid names nothing: the process is gone.
        return False
    except PermissionError:
        # The process is there; we are simply not allowed to signal it.
        return True
    except OSError:
        return False
    return True


def _parse_timestamp(value: Optional[str]) -> Optional[datetime]:
    """The moment ``value`` names, or ``None`` when it names none.

    A timestamp that cannot be read is not a moment: it is a value that
    happened to look like one, and treating it as a moment would put a
    plan into a phase because of a typo.
    """
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        # A timestamp without a zone is read as UTC — the zone every
        # timestamp this module writes carries.
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _lease_has_expired(lease_expires_at: Optional[str], now: str) -> bool:
    """Has the lease in the row run out by ``now``?

    A lease that was never taken is not an expired lease.  There is
    nothing to have expired, and a row that says "no lease" must not be
    read as "the executor died and nobody noticed" — that is the
    difference between a plan whose owner vanished and a plan that
    never had an owner.
    """
    expiry = _parse_timestamp(lease_expires_at)
    if expiry is None:
        return False
    moment = _parse_timestamp(now)
    if moment is None:
        return False
    return expiry <= moment


def _validated_pid(pid: Any) -> int:
    """The pid the caller gave, or a ``ValueError``."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise ValueError(f"a pid is a positive integer, not {pid!r}")
    return int(pid)


def _validated_timestamp(value: Any, name: str) -> str:
    """The timestamp the caller gave, or a ``ValueError``."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} is a timestamp string, not {value!r}")
    if _parse_timestamp(value) is None:
        raise ValueError(f"{name} is not a readable timestamp: {value!r}")
    return value


# ---------------------------------------------------------------------------
# Binding the pid
# ---------------------------------------------------------------------------


def bind_pid(handle: StageHandle, pid: int, started_at: str) -> ApplyResult:
    """Bind the executor's process to the generation ``handle`` names.

    The pid is the fact a recovery scan needs.  A row that says "the
    executor of this generation was pid 1234, and it started at ten
    o'clock" can be checked by anybody; a row that says nothing can
    only be guessed at, and a guess about whether the owner is still
    alive is the guess this module exists to remove.

    The binding stays INSIDE the generation: the generation counter does
    not move, because the process being described is the process of the
    generation that is already current.  A binding that bumped the
    counter would retire the very generation it is describing.

    A handle from a superseded generation is discarded the way
    ``finish_stage`` discards one: ``STALE_EPOCH``, nothing written to
    the plan, the phase neither advancing nor retreating, and the
    attempt audited.

    ``started_at`` is the caller's timestamp and is stored verbatim —
    the authority records what the executor says about itself; it does
    not second-guess it.

    Raises
    ------
    ValueError
        If the request itself is wrong: the pid is not a positive
        integer, or the timestamp is empty or unreadable.
    """
    pid = _validated_pid(pid)
    started_at = _validated_timestamp(started_at, "started_at")

    result, _event = _locked(
        handle.plan_id,
        lambda conn: _bind_pid_in_transaction(conn, handle, pid, started_at),
    )
    return result


def _bind_pid_in_transaction(
    conn: sqlite3.Connection,
    handle: StageHandle,
    pid: int,
    started_at: str,
) -> tuple[ApplyResult, Optional[dict[str, Any]]]:
    """Bind the pid, in the caller's transaction.

    The row is read and the generation is compared HERE, inside the
    transaction, and not by the caller: a comparison made outside the
    transaction is a comparison that can go stale between the question
    and the write that depends on it.
    """
    now = _now_iso()
    actor = Actor(role=handle.role)
    expect = Expectation(epoch=handle.epoch)
    transition = Transition(reason=f"bind_pid: {handle.role}")

    row = conn.execute(
        "SELECT current_phase, version, executor_epoch, executor_token, "
        "executor_pid FROM plan_routing WHERE plan_id = ?",
        (handle.plan_id,),
    ).fetchone()

    if row is None:
        return (
            _refuse(
                conn,
                handle.plan_id,
                expect,
                transition,
                actor,
                ReasonCode.STATE_NOT_ALLOWED,
                current_phase=None,
                current_version=0,
                epoch=None,
                detail={"reason": "the plan has no routing row"},
            ),
            None,
        )

    current_phase: str = row[0]
    current_version: int = int(row[1])
    current_epoch: Optional[int] = None if row[2] is None else int(row[2])
    current_token: Optional[str] = row[3]
    previous_pid: Optional[int] = None if row[4] is None else int(row[4])

    # The generation.  A handle that does not belong to the current
    # generation is discarded: the pid of a superseded generation is
    # not the pid of the plan.
    stale = _check_epoch(handle, current_epoch, current_token)
    if stale is not None:
        return (
            _refuse(
                conn,
                handle.plan_id,
                expect,
                transition,
                actor,
                ReasonCode.STALE_EPOCH,
                current_phase=current_phase,
                current_version=current_version,
                epoch=current_epoch,
                detail=stale,
            ),
            None,
        )

    # The write.  The generation counter is NOT among the columns: a
    # binding describes the generation that is already current, and
    # moving the counter would retire it.
    new_version = current_version + 1
    conn.execute(
        "UPDATE plan_routing SET version = ?, updated_at = ?, executor_pid = ?, "
        "executor_started_at = ? WHERE plan_id = ?",
        (new_version, now, int(pid), started_at, handle.plan_id),
    )

    _write_audit(
        conn,
        handle.plan_id,
        expect,
        transition,
        actor,
        outcome="applied",
        reason_code=None,
        epoch=int(handle.epoch),
        detail={
            "reason": transition.reason,
            "role": handle.role,
            "pid": int(pid),
            "started_at": started_at,
            "previous_pid": previous_pid,
            "previous_phase": current_phase,
            "phase": current_phase,
            "version": new_version,
        },
    )

    return (
        ApplyResult(ok=True, code=None, version=new_version, phase=current_phase),
        None,
    )


# ---------------------------------------------------------------------------
# Renewing the lease
# ---------------------------------------------------------------------------


def renew_lease(handle: StageHandle, expires_at: str) -> ApplyResult:
    """Extend the lease of the generation ``handle`` names — if its owner is still there.

    The lease says how long the plan may sit with nobody watching it.
    Extending it is a statement that the executor of that generation is
    still working on the plan, so the authority checks that statement
    against the one thing that can refute it: the process.

    A lease is not extended for a process that has exited.  The lease
    keeps the value it had — which is what lets it run out — and the
    attempt is refused with ``STATE_NOT_ALLOWED``; the fact that the
    owner is gone travels in ``ApplyResult.detail`` under the key
    ``reason``, whose value is ``executor_exited``.

    When the lease has ALREADY run out and the owner is gone, nobody is
    going to write the ending any more: the executor died, and the
    recovery scan asking about the lease is the only thing left that
    can answer.  So the authority infers the ending — the plan is moved
    to the terminal phase its position allows, the generation is retired
    so that a late executor holding the old handle cannot write
    anything, and the inference is recorded in the audit trail with the
    facts it was made from.

    The answer is ``ok=False`` with ``STATE_NOT_ALLOWED`` in both
    cases: the *requested* write — a longer lease — did not happen.
    ``ApplyResult.detail`` says which fact caused the refusal
    (``reason`` is ``executor_exited``).  The version and the phase in
    the result describe the row after the call, so a caller that wants
    to know what the authority did in place of the lease reads them
    there.

    Raises
    ------
    ValueError
        If the request itself is wrong: the timestamp is empty or
        unreadable.
    """
    expires_at = _validated_timestamp(expires_at, "expires_at")

    result, _event = _locked(
        handle.plan_id,
        lambda conn: _renew_lease_in_transaction(conn, handle, expires_at),
    )
    return result


def _renew_lease_in_transaction(
    conn: sqlite3.Connection,
    handle: StageHandle,
    expires_at: str,
) -> tuple[ApplyResult, Optional[dict[str, Any]]]:
    """Renew the lease, in the caller's transaction.

    Every comparison below is made against the row as it is right now,
    inside the transaction that performs the write — so the answer and
    the write cannot disagree, and a handle that was current a moment
    ago and is not any more is refused.
    """
    now = _now_iso()
    actor = Actor(role=handle.role)
    expect = Expectation(epoch=handle.epoch)
    transition = Transition(reason=f"renew_lease: {handle.role}")

    row = conn.execute(
        "SELECT current_phase, version, executor_epoch, executor_token, "
        "executor_pid, lease_expires_at, completed_phases "
        "FROM plan_routing WHERE plan_id = ?",
        (handle.plan_id,),
    ).fetchone()

    if row is None:
        return (
            _refuse(
                conn,
                handle.plan_id,
                expect,
                transition,
                actor,
                ReasonCode.STATE_NOT_ALLOWED,
                current_phase=None,
                current_version=0,
                epoch=None,
                detail={"reason": "the plan has no routing row"},
            ),
            None,
        )

    current_phase: str = row[0]
    current_version: int = int(row[1])
    current_epoch: Optional[int] = None if row[2] is None else int(row[2])
    current_token: Optional[str] = row[3]
    bound_pid: Optional[int] = None if row[4] is None else int(row[4])
    lease_expires_at: Optional[str] = row[5]
    completed = _decode_completed_phases(row[6])

    # The generation, first: a handle that does not belong to the
    # current generation is refused before anything else is asked.
    stale = _check_epoch(handle, current_epoch, current_token)
    if stale is not None:
        return (
            _refuse(
                conn,
                handle.plan_id,
                expect,
                transition,
                actor,
                ReasonCode.STALE_EPOCH,
                current_phase=current_phase,
                current_version=current_version,
                epoch=current_epoch,
                detail=stale,
            ),
            None,
        )

    # The owner.  A plan with no pid bound has no owner to be gone:
    # there is nothing to check, and refusing on the strength of an
    # absence would refuse every stage that has not bound its pid yet.
    if bound_pid is not None and not _process_alive(bound_pid):
        detail = {
            # The slug says WHAT happened; the sentence says it in words.
            # Neither of them is a reason code: the refusal itself is
            # ``STATE_NOT_ALLOWED`` — the lease may not be extended for a
            # process that is not there any more.
            "reason": "executor_exited",
            "detail": (
                "the executor process has exited; the lease was not extended"
            ),
            "pid": bound_pid,
            "lease_expires_at": lease_expires_at,
            "role": handle.role,
        }
        if not _lease_has_expired(lease_expires_at, now):
            # The lease has not run out yet.  The owner is gone, but the
            # plan is not overdue: whoever held the process still has
            # the exit to report, and the ending is theirs to write.
            return (
                _refuse(
                    conn,
                    handle.plan_id,
                    expect,
                    transition,
                    actor,
                    ReasonCode.STATE_NOT_ALLOWED,
                    current_phase=current_phase,
                    current_version=current_version,
                    epoch=current_epoch,
                    detail=detail,
                ),
                None,
            )

        # The lease has run out AND the owner is gone.  The refusal of
        # the renewal is recorded first — it is the reason the
        # authority is about to write something the caller did not ask
        # for — and then the ending is written.
        _refuse(
            conn,
            handle.plan_id,
            expect,
            transition,
            actor,
            ReasonCode.STATE_NOT_ALLOWED,
            current_phase=current_phase,
            current_version=current_version,
            epoch=current_epoch,
            detail=detail,
        )
        return _infer_terminal_state(
            conn,
            handle,
            actor=actor,
            expect=expect,
            current_phase=current_phase,
            current_version=current_version,
            completed=completed,
            bound_pid=bound_pid,
            lease_expires_at=lease_expires_at,
            now=now,
        )

    # The renewal.  The generation counter is not among the columns:
    # a renewal describes the generation that is already current.
    new_version = current_version + 1
    conn.execute(
        "UPDATE plan_routing SET version = ?, updated_at = ?, lease_expires_at = ? "
        "WHERE plan_id = ?",
        (new_version, now, expires_at, handle.plan_id),
    )

    _write_audit(
        conn,
        handle.plan_id,
        expect,
        transition,
        actor,
        outcome="applied",
        reason_code=None,
        epoch=int(handle.epoch),
        detail={
            "reason": transition.reason,
            "role": handle.role,
            "expires_at": expires_at,
            "previous_expires_at": lease_expires_at,
            "pid": bound_pid,
            "previous_phase": current_phase,
            "phase": current_phase,
            "version": new_version,
        },
    )

    return (
        ApplyResult(ok=True, code=None, version=new_version, phase=current_phase),
        None,
    )


def _infer_terminal_state(
    conn: sqlite3.Connection,
    handle: StageHandle,
    *,
    actor: Actor,
    expect: Expectation,
    current_phase: str,
    current_version: int,
    completed: list[str],
    bound_pid: int,
    lease_expires_at: Optional[str],
    now: str,
) -> tuple[ApplyResult, Optional[dict[str, Any]]]:
    """Write the ending nobody is going to write, and record the inference.

    The plan is moved to the terminal phase its position allows, the
    generation is retired — so that a late executor holding the old
    handle cannot write anything — and the inference goes into the
    audit trail with the facts it was made from: the pid that was gone
    and the lease that had run out.

    A plan that has ALREADY ended does not end again: the phase stays
    where it is and only the generation is retired.  A plan that
    completed while its executor was gone is not a failed plan — it is
    a completed plan whose executor never came back to say so.
    """
    inferred_phase = current_phase
    if current_phase not in TERMINAL_PHASES:
        for candidate in INFERRED_TERMINAL_PHASES:
            resolved, refusal = _resolve_phase_move(
                current_phase, candidate, completed
            )
            if refusal is None:
                inferred_phase = resolved
                break

    # Who owned the plan a moment ago — read BEFORE the write below
    # clears the executor columns, because it is the answer to "was a
    # verification round in flight when this plan was inferred to have
    # ended", and after the write the row says nobody owns it.
    owner_row = conn.execute(
        "SELECT executor_role FROM plan_routing WHERE plan_id = ?",
        (handle.plan_id,),
    ).fetchone()
    executor_role: Optional[str] = (
        None if owner_row is None or owner_row[0] is None
        else str(owner_row[0])
    )

    new_version = current_version + 1
    columns: dict[str, Any] = {
        "version": new_version,
        "updated_at": now,
        # The generation is retired: nobody owns the plan any more, and
        # a second ending inside this generation is stale by definition.
        "executor_epoch": int(handle.epoch) + 1,
        "executor_role": None,
        "executor_pid": None,
        "executor_token": None,
        "executor_started_at": None,
        # The lease is over with it.
        "lease_expires_at": None,
    }
    if inferred_phase != current_phase:
        columns["current_phase"] = inferred_phase
        columns["completed_phases"] = json.dumps(
            _next_completed_phases(current_phase, inferred_phase, completed)
        )

    assignments = ", ".join(f"{column} = ?" for column in columns)
    conn.execute(
        f"UPDATE plan_routing SET {assignments} WHERE plan_id = ?",
        tuple(columns.values()) + (handle.plan_id,),
    )

    # The plan was inferred to have ended, so a verification round that
    # still claims to be live is closed here — same transaction as the
    # phase, same rule as every other terminal write.
    _close_live_verification_row(
        conn,
        handle.plan_id,
        inferred_phase if inferred_phase != current_phase else None,
        now,
        executor_role=executor_role,
    )

    transition = Transition(
        reason=(
            "renew_lease: the lease expired and the executor is gone — "
            "the terminal state was inferred"
        )
    )
    _write_audit(
        conn,
        handle.plan_id,
        expect,
        transition,
        actor,
        outcome="applied",
        reason_code=None,
        epoch=int(handle.epoch),
        detail={
            "reason": transition.reason,
            "inferred": "terminal",
            "inferred_phase": inferred_phase,
            "previous_phase": current_phase,
            "pid": bound_pid,
            "lease_expires_at": lease_expires_at,
            "role": handle.role,
            "version": new_version,
        },
    )

    event: Optional[dict[str, Any]] = None
    if inferred_phase != current_phase:
        event = {"phase": inferred_phase, "previous_phase": current_phase}

    return (
        ApplyResult(
            ok=False,
            code=ReasonCode.STATE_NOT_ALLOWED,
            version=new_version,
            phase=inferred_phase,
            detail={
                "reason": "executor_exited",
                "detail": (
                    "the executor process has exited; the lease had run "
                    "out, so the ending was inferred"
                ),
                "pid": bound_pid,
                "lease_expires_at": lease_expires_at,
                "role": handle.role,
                "inferred": "terminal",
                "inferred_phase": inferred_phase,
            },
        ),
        event,
    )
