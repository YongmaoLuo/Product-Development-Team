"""One plan, one status.

Why this module exists
======================

Every "the card says X but the plan is doing Y" bug in this codebase has
the same shape: *the same fact is stored in several places, and the
reader re-derives it from whichever subset it happened to fetch.*

On 2026-09-23 a production plan had six answers
to "where is it now", all live at the same instant:

===========================  ====================================
store                        answer
===========================  ====================================
``plan_routing.current_phase``          ``completed``
``plan_routing.verification.status``    ``failed``
``plan_verification.verification_status``  ``running``
``plan_tasks``                          a ``repair-r*`` row in progress
``/api/system/active``                  ``execution`` running
the Feishu card header                  "⏸ 暂停（上游阻塞）"
===========================  ====================================

The truth was the fifth one. Nothing was broken about any single store —
they had simply been written by different code paths at different
moments, and the card assembled its verdict by fetching three endpoints
at three instants and then re-deriving an answer from loose fields.

That table is the 2026-09-23 incident, not the map of today's stores.
``plan_routing.verification`` has since been retired as a source (arch
decision point 3): the four verification fields come from
``plan_verification`` alone, and the mirror column keeps only the frozen
baseline it was written for. A table of "store → answer" read as a map
of the current stores is how the mirror gets treated as a source again.

What this module changes
------------------------

``PlanStatus`` is the one object every reader renders from. It is built
once, from one read, by :func:`build_plan_status`. Consumers (the card
header, the operator API, the CLI) become pure functions of it, so
"the card disagrees with the API" stops being expressible.

It also carries :class:`Divergence` — the specific disagreements found
while assembling the snapshot. This matters because every state write in
this codebase is deliberately best-effort (``except Exception: pass``, so
that a failed state write never breaks the workflow). That design choice
is right, but it means a divergence produces *no signal at all*: the
0921 card lied for 80 minutes and the server log recorded nothing. The
compensating control is to check a few invariants where all the stores
are visible at once, and say so.

Purity
------

:func:`find_divergences` is pure — it takes a :class:`PlanStatus` and
returns findings. :func:`build_plan_status` does the I/O and calls it.
That split is what makes the invariants testable without a database.

Where the assembly lives
------------------------

:func:`build_plan_status` lives HERE, and not in a route module, because
it is the answer every reader renders from: the card header, the
operator API, the CLI, and — once the execution and verification
endpoints project the same snapshot — every other state outlet too.

A reader that assembles its own answer is a second answer, and two
answers about one plan is the defect this module exists to remove.  The
assembly used to be a private helper in ``routes/plans.py``: reachable
only from the one route that happened to own it, which is why the
execution and verification endpoints each read their own tables and the
card was rendered from a third answer.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import (
    Any,
    Dict,
    Iterable,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Tuple,
)

import process_identity

# ``plan_artifacts`` is a leaf module (pathlib / typing only), so it can
# be imported here without dragging anything in: it owns the one pure
# function that decides which branch a plan's directory belongs to, and
# the assembly needs that answer before it can answer anything else.
from plan_artifacts import (
    BRANCH_CONFLICT,
    PLAN_DOC_FILENAME,
    TASKS_FILENAME,
    ArtifactSet,
    detect,
)

#: The one phase-label table.  Every phase that is shown to a human is
#: translated here and nowhere else, so a card and a page cannot end up
#: calling the same phase two different names.
from plan_lifecycle import TERMINAL_PHASES as LIFECYCLE_TERMINAL_PHASES
from plan_state import normalized_verification_verdict, phase_label


# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------

#: Phases that assert "this workflow is finished and nothing will resume
#: it". ``failed`` is deliberately absent: a watchdog stamp can land while
#: a repair execution is still draining, and that transient is handled by
#: the verification sub-machine rather than being a divergence.
FINISHED_PHASES = (
    "completed",
    "verification_passed",
    "verification_loop_stopped",
    "stopped",
)

#: The one phase in ``plan_state.VALID_PHASES`` whose truth depends on a
#: LIVE EXECUTION rather than on the plan's artefacts on disk.
#:
#: Every other phase ("interview", "prd_review", "ready", "completed", …)
#: says what the plan IS; this one says what is HAPPENING.  That makes it
#: the only phase the execution store can refute, and the only one a reader
#: has to check against it before repeating it as an answer.
#:
#: ``verification_running`` is a near neighbour and is deliberately NOT
#: here: a verification round keeps its liveness in ``plan_verification`` /
#: ``_verification_state``, never in ``plan_execution``, so the absence of
#: an execution row says nothing about whether it is running.
RUNTIME_PHASE = "executing"


#: The task counts every reader of a plan status asks for: how much work
#: the plan is, how much of it is running, how much is still waiting and
#: how much failed.  A status payload that omits one of them answers
#: "where is this plan" with a question mark, so these four are the
#: counts that must never be missing.
REQUIRED_TASK_COUNTS = ("total", "in_progress", "pending", "failed")


def ensure_task_counts(counts: Any) -> Dict[str, int]:
    """``counts`` with the four required counts always present as ints.

    Pure, like the rest of this module.  Two things are guaranteed
    about the result:

    * every key in :data:`REQUIRED_TASK_COUNTS` is present, and is an
      ``int`` — a missing count is reported as ``0`` rather than as a
      key a consumer has to defend against;
    * every key that WAS present is still there, coerced to an ``int``
      when it can be.  A count that cannot be read as a number becomes
      ``0`` instead of raising: a status read must degrade, not fail.

    The point is the difference between "this plan has no pending work"
    and "this plan's pending count could not be read".  The first is a
    fact; the second is a gap, and a consumer that cannot tell them
    apart is exactly the consumer that guesses wrong.
    """
    source: Mapping[str, Any] = counts if isinstance(counts, Mapping) else {}
    result: Dict[str, int] = {}
    for key, value in source.items():
        try:
            result[str(key)] = int(value or 0)
        except (TypeError, ValueError):
            result[str(key)] = 0
    for key in REQUIRED_TASK_COUNTS:
        result.setdefault(key, 0)
    return result


def _norm(value: Optional[str]) -> str:
    return (value or "").strip().lower()


# ---------------------------------------------------------------------------
# Where the phase comes from
# ---------------------------------------------------------------------------
#
# The phase a reader is shown used to be whatever ``_build_plan_status``
# happened to be holding: the routing row's ``current_phase`` when the
# row could be read, and nothing else when it could not.  That is a
# default living in the implementation — nobody can point at it, and
# the one default that must never exist is the *parked* one, because it
# is global: every plan in the system would claim to be waiting for
# capacity, and the operator would be sent after a wall that only one
# plan ever hit.
#
# So the rule is a function, here, and it says which tier answered.

#: The resting phase: "tasks are generated, a human decides when to
#: start".  It is the answer for a plan whose phase cannot be read —
#: the one answer that is never a lie about capacity.
DEFAULT_PHASE = "ready"

#: The parked-for-capacity phase.
QUOTA_WAIT_PHASE = "waiting_for_quota"

#: The phase came from the routing row's own ``current_phase``.
PHASE_SOURCE_ROUTING = "routing"

#: The phase came from the durable execution row: the plan is parked
#: for capacity and the routing row could not be read.
PHASE_SOURCE_EXECUTION = "execution"

#: The phase was not read from a record — it is the resting fallback.
PHASE_SOURCE_DEFAULT = "default"

#: The fields the executor's capacity marker carries
#: (``agent._stop_reason_for_quota_wait``).  The vocabulary is the
#: **writer's**, and it has ONE home: :data:`capacity_wait.
#: CAPACITY_MARKER_KEYS`, the module that owns the marker and reads it
#: back.
#:
#: This module used to keep a copy of the list, and a copy is free to
#: drift.  The copy knew the wait side (``wait_sec``, ``wait_known``,
#: ``readings``) while the reader did not, so the same marker read as a
#: capacity fact here and as "no marker" there — two phases for one
#: plan, and one of them claiming the plan was waiting for capacity
#: when the reader could not tell.  The name is kept because callers
#: ask for it; the table behind it is borrowed, not copied (see
#: ``__getattr__`` below).


def __getattr__(name: str) -> Any:
    """This module's deferred attributes.

    ``_CAPACITY_MARKER_KEYS`` is the capacity vocabulary, and the
    vocabulary lives in ``capacity_wait`` — the module that owns the
    marker and reads it back.  It is exposed here as a deferred edge
    (an import inside the function), the same seam
    :func:`derive_phase_from_rows` uses, so this module keeps no copy
    of the list and no load-time edge to the module that owns it.
    """
    if name == "_CAPACITY_MARKER_KEYS":
        import capacity_wait

        return capacity_wait.CAPACITY_MARKER_KEYS
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class DerivedPhase(NamedTuple):
    """A phase and the tier that produced it.

    ``source`` is what makes a fallback visible: a reader that cannot
    tell a recorded phase from a resting default has to guess, and the
    guess is where "the card says X but the plan is doing Y" comes
    from.
    """

    phase: str
    source: str


def _capacity_marker(tasks_payload: Any) -> bool:
    """Does ``tasks.json`` carry a capacity marker that parses?

    The marker is written by the executor when a run parks because
    every provider had no capacity left.  It lives in the *top level*
    of ``tasks.json`` as ``reason_detail`` — a JSON string holding the
    fields of :data:`capacity_wait.CAPACITY_MARKER_KEYS`.

    The question is asked of the module that owns the vocabulary, so
    that "is this a capacity fact?" has ONE answer: this reader and the
    production reader recognise the same markers, and a marker the
    writer produced is a capacity fact on both sides.

    False for every shape that is not a capacity fact: no file, no
    ``reason_detail``, a detail that is not JSON, a detail that is not
    an object, an empty object, or an object carrying something else
    entirely (the field is a free-form "why did this stop" slot).
    """
    import capacity_wait

    return capacity_wait.parse_capacity_marker(tasks_payload) is not None


def _execution_row_is_parked(execution_row: Any) -> bool:
    """Does the durable execution row's ``stop_reason`` say "parked"?

    ``stop_reason`` is the field that carries *why* the run stopped,
    and it is the only place the parked verdict survives a restart.
    The status column alone does not promote a plan: a row whose own
    reason says something else is not a parked row, however its status
    column reads.
    """
    if not isinstance(execution_row, Mapping):
        return False
    stop_reason = str(execution_row.get("stop_reason") or "").strip()
    return stop_reason == QUOTA_WAIT_PHASE


def derive_phase(
    routing_phase: Optional[str],
    execution_row: Optional[Mapping[str, Any]] = None,
    tasks_payload: Any = None,
) -> DerivedPhase:
    """The plan's phase, and the tier that answered.

    Pure — no I/O, no clock, no environment.  The three inputs are the
    three things a reader can know about a plan's phase, and the
    priority between them is fixed here rather than in whichever route
    happened to read them first::

        routing row  >  durable execution row  >  "ready"

    **Tier 1 — the routing row.**  ``plan_routing.current_phase`` is
    the workflow-phase authority: it is what ``/execution/start`` CASes
    and what every card renders.  When it is there, it is the answer.

    **Tier 2 — the durable execution row.**  Only consulted when the
    routing row could not be read.  It may answer ``waiting_for_quota``
    when **both** halves of the conjunction hold: the row's
    ``stop_reason`` says the run stopped for capacity, *and* the plan's
    ``tasks.json`` carries a capacity marker that parses.  Either half
    alone is not enough — the row says the run stopped, the marker says
    it stopped for capacity.

    **Tier 3 — the resting default.**  Everything else is
    :data:`DEFAULT_PHASE`, the manual gate.  This is where *every*
    missing-information branch lands: a missing routing row, an
    unreadable marker, a malformed marker, a row that says something
    else.  Never on the parked phase.

    The one exception is a plan with **no records at all** — no routing
    row, no execution row, no ``tasks.json``.  There is no plan there
    to sit at the manual gate, so the answer is the empty phase, which
    is what the snapshot has always said for that case (and what the
    endpoint's ``404`` is about).  It is not the parked phase either: a
    plan that does not exist cannot be waiting for capacity.
    """
    routing = str(routing_phase or "").strip()
    if routing:
        return DerivedPhase(routing, PHASE_SOURCE_ROUTING)

    row = execution_row if isinstance(execution_row, Mapping) else None
    if (
        row is not None
        and _execution_row_is_parked(row)
        and _capacity_marker(tasks_payload)
    ):
        return DerivedPhase(QUOTA_WAIT_PHASE, PHASE_SOURCE_EXECUTION)

    if row is None and tasks_payload is None:
        # No plan at all — see the docstring.
        return DerivedPhase("", PHASE_SOURCE_DEFAULT)

    return DerivedPhase(DEFAULT_PHASE, PHASE_SOURCE_DEFAULT)


# ---------------------------------------------------------------------------
# Divergence
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Divergence:
    """One specific disagreement found while assembling a snapshot.

    ``code`` is stable and greppable; ``detail`` is for a human reading
    the log line. Neither is an exception — a divergence is a *report*.
    """

    code: str
    detail: str

    def __str__(self) -> str:  # pragma: no cover - cosmetic
        return f"{self.code}: {self.detail}"


# ---------------------------------------------------------------------------
# PlanStatus
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ExecutorView:
    """Who owns this plan, and whether that owner is still there.

    The routing row carries the ownership: which executor took the plan,
    which OS process that is, when it took it, and which generation the
    ownership belongs to.  The row outlives the process that wrote it —
    a plan whose executor was killed keeps saying who owned it — so
    *who owned it* and *is it still running* are two different questions,
    and this object answers both.

    ``alive`` is a probe, not a record: it asks the kernel whether the
    pid still names a running process.  A pid that has been recycled
    answers "yes" to the wrong question, which is why the probe is
    :func:`process_identity.alive` and not a bare ``kill(pid, 0)``.

    ``role`` is kept even when the executor is gone.  "The executor that
    owned this plan has exited" and "no executor ever owned this plan"
    are different statements, and only the first of them is what
    ``alive=False`` means.
    """

    role: str = ""
    pid: Optional[int] = None
    started_at: Optional[str] = None
    epoch: Optional[int] = None
    alive: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "role": self.role,
            "pid": self.pid,
            "started_at": self.started_at,
            "epoch": self.epoch,
            "alive": self.alive,
        }


@dataclass(frozen=True)
class PlanStatus:
    """The rendered-from-this view of one plan.

    Every reader — card header, operator API, CLI — renders from this and
    nothing else, so two readers cannot disagree: they are looking at the
    same object.

    ``execution_in_flight`` / ``verification_in_flight`` come from the
    liveness predicates (``server._is_execution_in_flight`` /
    ``_is_verification_in_flight``), **not** from task counts. Task counts
    are a proxy that cannot tell "a repair round is running" from "the
    server died with a task stuck at ``in_progress``" — that ambiguity is
    what made the 2026-09-23 fix have to be scoped down to one branch.

    .. warning::

       Both liveness fields are only meaningful **in the serving
       process**. They read ``_execution_state`` / ``_verification_state``,
       which are per-process dicts; a CLI, a sweep, or a unit test that
       rebuilds a snapshot locally will always see ``False``. That is not
       a divergence, it is a missing store. Anything that needs a true
       answer must go through ``GET /api/plan/{id}/status`` so the server
       computes it. (An out-of-process sweep
       reported exactly one "divergence" — itself.)
    """

    plan_id: str

    #: ``plan_routing.current_phase`` — the column ``/execution/start``
    #: CASes, and the only workflow-phase authority.
    phase: str = ""

    #: Which tier produced :attr:`phase`: ``"routing"`` (the routing
    #: row's own ``current_phase``), ``"execution"`` (the durable
    #: execution row says the plan is parked for capacity) or
    #: ``"default"`` (the phase was not read from a record — it is the
    #: resting fallback).  See :func:`derive_phase`.
    phase_source: str = ""

    #: The routing row's own ``version`` — the counter every state write
    #: moves.  It is the one number that says "this snapshot was
    #: assembled from the record as it stands now", and it is what a
    #: reader compares against to know whether a cached answer is still
    #: the current one.
    version: int = 0

    #: The generation the plan's current ownership belongs to.  Every
    #: takeover bumps it, so a fact written by an older generation is
    #: recognisable as stale.
    epoch: int = 0

    #: Who owns this plan, as the routing row records it.  ``None`` when
    #: the row names no owner — which is different from an owner whose
    #: process has exited (that one keeps its role and says
    #: ``alive=False``).
    executor: Optional[ExecutorView] = None

    #: When this snapshot was assembled.  Two readers that assembled
    #: their own snapshots could not otherwise say which answer is the
    #: newer one.
    generated_at: str = ""

    #: **When the plan ended** — the routing row's own last-write stamp,
    #: carried only while the plan sits in a terminal phase.
    #:
    #: It is what makes the plan's clock stop: a plan that has ended
    #: reports the duration it took, not the time since the operator
    #: last looked at it.  Without it the duration of a plan that died
    #: two days ago keeps growing for as long as anybody polls it, and
    #: the number stops meaning anything.
    #:
    #: Empty for a plan that is still in play: there is no end to
    #: measure against yet.
    terminal_at: str = ""

    #: ``plan_verification`` row.
    verification_status: str = ""
    verification_round: int = 0
    verification_max_rounds: int = 0
    verification_stop_reason: Optional[str] = None

    execution_in_flight: bool = False
    verification_in_flight: bool = False

    #: 2026-11-30: has this plan been through the optional finishing
    #: stage (收尾)?
    #:
    #: The phase ledger the routing row keeps (``completed_phases`` —
    #: every phase the plan has LEFT is in it) carries ``post_processing``
    #: once the finishing stage has run for the plan.  That is the fact
    #: a reader needs to tell 「✅ 收尾成功」 (the finishing stage closed
    #: this plan) from 「✅ 已完成」 (the plan went straight from
    #: verification to done) — and it is the fact that keeps a finished
    #: plan from being reported as 「✅ 验证通过」, which is the state
    #: BEFORE the finishing stage.
    #:
    #: It travels in the snapshot because the notifier builds the card
    #: of a finished plan without the plan's summary: a summary-only
    #: signal would be missing on exactly the cards that need it.
    post_processing_seen: bool = False

    tasks: Mapping[str, int] = field(default_factory=dict)
    current_task: Optional[Mapping[str, Any]] = None
    next_task: Optional[Mapping[str, Any]] = None

    #: What the executor is doing when no task row says — the refiner
    #: rewriting the task list, a layer boundary, the tail after the last
    #: task. ``current_task`` is authoritative whenever it is set; this
    #: covers the windows where it is ``None`` and the card would
    #: otherwise say "executing" without naming anything. Derived from
    #: ``plans/<id>/execution.log`` by
    #: :meth:`execution_logger.ExecutionLogger.current_activity`, so it
    #: is readable from any process — unlike the two liveness flags
    #: above, which are serving-process only.
    current_activity: Optional[Mapping[str, Any]] = None

    #: What did not line up while assembling this snapshot.
    divergences: Tuple[Divergence, ...] = ()

    # -- derived helpers ---------------------------------------------------

    @property
    def consistent(self) -> bool:
        return not self.divergences

    @property
    def finished(self) -> bool:
        """True iff the workflow has a resting phase and nothing is running."""
        return _norm(self.phase) in FINISHED_PHASES and not self.execution_in_flight

    def count(self, key: str) -> int:
        try:
            return int(self.tasks.get(key, 0) or 0)
        except (TypeError, ValueError):
            return 0

    @property
    def finished_tasks(self) -> int:
        return self.count("completed") + self.count("failed") + self.count("skipped")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "phase": self.phase,
            "phase_source": self.phase_source,
            "version": self.version,
            "epoch": self.epoch,
            "executor": self.executor.to_dict() if self.executor else None,
            "generated_at": self.generated_at,
            "terminal_at": self.terminal_at,
            "verification_status": self.verification_status,
            "verification_round": self.verification_round,
            "verification_max_rounds": self.verification_max_rounds,
            "verification_stop_reason": self.verification_stop_reason,
            "execution_in_flight": self.execution_in_flight,
            "verification_in_flight": self.verification_in_flight,
            "post_processing_seen": self.post_processing_seen,
            "tasks": dict(self.tasks),
            "current_task": dict(self.current_task) if self.current_task else None,
            "next_task": dict(self.next_task) if self.next_task else None,
            "current_activity": (
                dict(self.current_activity) if self.current_activity else None
            ),
            "divergences": [
                {"code": d.code, "detail": d.detail} for d in self.divergences
            ],
        }


def from_payload(payload: Mapping[str, Any]) -> PlanStatus:
    """Rehydrate a :class:`PlanStatus` from ``GET /api/plan/{id}/status``.

    The counterpart to :meth:`PlanStatus.to_dict`, for consumers in
    **another process**: the notifier renders from the server's
    authoritative snapshot instead of reassembling one from three
    endpoints. ``divergences`` is deliberately *not* rehydrated — it is
    the server's report about its own stores, and a consumer that could
    re-derive it would be re-deriving the very thing this module exists
    to stop.

    Tolerant by design: a missing or malformed field degrades to its
    empty value rather than raising, because a card that renders a
    slightly poorer header still beats a card that is not pushed at all.
    """
    def _int(value: Any) -> int:
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    tasks = payload.get("tasks")
    current = payload.get("current_task")
    nxt = payload.get("next_task")
    activity = payload.get("current_activity")
    executor = payload.get("executor")
    return PlanStatus(
        plan_id=str(payload.get("plan_id") or ""),
        phase=str(payload.get("phase") or ""),
        phase_source=str(payload.get("phase_source") or ""),
        version=_int(payload.get("version")),
        epoch=_int(payload.get("epoch")),
        executor=(
            ExecutorView(
                role=str(executor.get("role") or ""),
                pid=(
                    None if executor.get("pid") is None
                    else _int(executor.get("pid"))
                ),
                started_at=(
                    str(executor.get("started_at"))
                    if executor.get("started_at") else None
                ),
                epoch=(
                    None if executor.get("epoch") is None
                    else _int(executor.get("epoch"))
                ),
                alive=bool(executor.get("alive")),
            )
            if isinstance(executor, Mapping) else None
        ),
        generated_at=str(payload.get("generated_at") or ""),
        terminal_at=str(payload.get("terminal_at") or ""),
        verification_status=str(payload.get("verification_status") or ""),
        verification_round=_int(payload.get("verification_round")),
        verification_max_rounds=_int(payload.get("verification_max_rounds")),
        verification_stop_reason=payload.get("verification_stop_reason") or None,
        execution_in_flight=bool(payload.get("execution_in_flight")),
        verification_in_flight=bool(payload.get("verification_in_flight")),
        post_processing_seen=bool(payload.get("post_processing_seen")),
        tasks=dict(tasks) if isinstance(tasks, Mapping) else {},
        current_task=dict(current) if isinstance(current, Mapping) else None,
        next_task=dict(nxt) if isinstance(nxt, Mapping) else None,
        current_activity=(
            dict(activity) if isinstance(activity, Mapping) else None
        ),
    )


# ---------------------------------------------------------------------------
# Invariants
# ---------------------------------------------------------------------------


def is_runtime_phase(phase: Optional[str]) -> bool:
    """True iff *phase* is the one phase that asserts a live execution.

    See :data:`RUNTIME_PHASE`.
    """
    return _norm(phase) == RUNTIME_PHASE


def resolve_phase(
    phase: Optional[str],
    *,
    execution_recorded: bool,
    fallback: str = "",
) -> str:
    """The phase a reader may report for this plan.

    Pure — no I/O, no clock, no environment.

    ``phase`` is what the routing row says.  ``fallback`` is what the
    reader reports instead when the recorded phase is
    :data:`RUNTIME_PHASE` and nothing is running behind it.

    Why this lives here
    -------------------
    ``executing`` is the one phase in the vocabulary that does not
    describe a plan's ARTEFACTS — it describes a PROCESS: "the executor
    is running this plan right now".  A routing row can hold such a phase
    with nothing running behind it: a plan directory carrying a legacy
    ``plan_state.json`` is imported once by
    ``plan_state.PlanState._load_state``, which copies the JSON's
    ``current_phase`` into ``plan_routing`` verbatim; an executor killed
    before anyone reconciled the row leaves the same shape.

    Two readers report a plan's phase — the listing (``GET /api/plans``)
    and the single-plan snapshot (``GET /api/plan/{id}/status``) — and
    they used to answer that question independently.  One of them had the
    check and the other did not, so the same plan read ``ready`` in one
    answer and ``executing`` in the other: one plan, two answers.  This
    function is the one judgement both call, so there is one answer.

    Like :func:`find_divergences`, the judgement is pure and the I/O
    stays with the caller: reading the execution record needs a database
    and (in the serving process) the in-memory liveness dict, neither of
    which this module may touch.

    ``execution_recorded`` is "does an execution record exist for this
    plan at all": a ``plan_execution`` row OR an in-memory
    ``_execution_state`` entry.  The executor seeds the in-memory record
    before it stamps the phase and persists the row before it spawns the
    subprocess, so a plan that IS running always has one of the two.

    ``verification_running`` is deliberately NOT included: a
    verification round records its liveness in ``plan_verification`` /
    ``_verification_state``, not in ``plan_execution``, so "no execution
    row" says nothing about it.
    """
    if is_runtime_phase(phase) and not execution_recorded:
        return fallback
    return str(phase or "")


# ---------------------------------------------------------------------------
# The execution verdict a reader may show
# ---------------------------------------------------------------------------

#: The phase that says the workflow finished successfully.
COMPLETED_PHASE = "completed"

#: The workflow phases that ARE a verdict, and the verdict each one shows.
#:
#: A phase outside this table is not a verdict: it says where the
#: workflow IS, not how the run ended, so the execution row still speaks.
_TERMINAL_PHASE_VERDICTS = {
    COMPLETED_PHASE: COMPLETED_PHASE,
    "failed": "failed",
    "stopped": "stopped",
}


def normalize_exec_status(
    current_phase: Optional[str],
    exec_status: Optional[str],
) -> str:
    """The execution verdict a reader may show for this plan.

    Pure — no I/O, no clock, no environment.

    Two records, two questions.  ``plan_routing.current_phase`` is the
    WORKFLOW's answer ("where is this plan"); ``plan_execution.exec_status``
    is the LAST RUN's answer ("how did that run end").  A plan that
    finished — phase ``completed`` — carries the verdict of a run that
    was interrupted long before, because nothing rewrites the execution
    row when the workflow reaches its end.  The reader then says "failed"
    (or "stopped") about a plan that succeeded, and the operator goes
    looking for a failure that is not there.

    So the workflow's answer wins whenever it IS an answer: ``completed``
    / ``failed`` / ``stopped`` are terminal verdicts, and the verdict the
    phase carries is the verdict that is shown.  A phase that is not
    terminal says nothing about how the run ended, so the execution row
    still speaks.

    The rules, one line each:

    ==================  ==============  =======================
    phase               exec_status     shown
    ==================  ==============  =======================
    ``completed``       ``failed``      ``completed``
    ``completed``       ``stopped``     ``completed``
    ``completed``       ``running``     ``completed``
    ``failed``          ``failed``      ``failed``
    ``failed``          ``completed``   ``failed``
    ``stopped``         ``stopped``     ``stopped``
    ``queued``          ``failed``      ``failed``
    ``completed``       ``not_started`` ``not_started``
    ==================  ==============  =======================

    Note what this does NOT do: it never turns a real failure into a
    success.  A plan whose phase is ``failed`` shows ``failed`` whatever
    its execution row says, a plan whose phase is ``stopped`` shows
    ``stopped``, and a plan that is still running (a phase that is not
    terminal) shows what its run is doing.

    ``not_started`` is not a verdict — it says the plan never ran an
    execution — so it is left alone: a plan whose workflow finished
    without ever executing still says so about its execution.
    """
    phase = _norm(current_phase)
    verdict = _TERMINAL_PHASE_VERDICTS.get(phase)
    if verdict is None:
        return _norm(exec_status)
    status = _norm(exec_status)
    if not status or status == "not_started":
        return status
    return verdict


# ---------------------------------------------------------------------------
# 列表接口的 status 桶：由相位 / 验证行推出
# ---------------------------------------------------------------------------

#: 「操作者停的」那两个停止原因。
#:
#: 它们说的是「有人按了停止」，而不是「验证循环自己跑完了」—— 桶必须能把
#: 这两种停法分开：前者是 ``stopped``，后者只是修复没跑成。
_USER_STOP_REASONS = frozenset({"user_stopped", "user_force_terminal"})

#: 相位 → 列表桶。
#:
#: 键是**相位词表**里的值（``plan_routing.current_phase``），值是列表接口
#: ``status`` 字段的桶。``verification_repairing`` 不在这里 —— 它要问验证行
#: 才能定桶，见 :func:`listing_status_bucket`。
_PHASE_STATUS_BUCKETS = {
    # 「正在跑」的三个相位：执行中、验证轮跑着、等配额（等配额的计划是活的，
    # 窗口一开就继续 —— 说它是「排队中」是另一回事）。
    "executing": "running",
    "verification_running": "running",
    "waiting_for_quota": "running",
    # 终局相位：工作流的结论就是桶。
    "failed": "failed",
    "verification_failed": "failed",
    "stopped": "stopped",
    "verification_loop_stopped": "stopped",
    "user_stopping": "stopped",
    "completed": "completed",
    "verification_passed": "completed",
    # 等待相位（``ready`` 是它的历史别名，读路径自己归一化）。
    "queued": "queued",
    "ready": "queued",
    # 2026-11-25: ``blocked_on_framework_fix``（被框架缺陷阻塞）—— **等待**，
    # 不是终态：这条计划的全部剩余工作被框架缺陷挡着，它让出了执行/验证
    # 槽位，在等修复合入。挂起被释放之后它回队列再跑一遍。
    #
    # 它落在 ``queued`` 桶里而不是别的桶：桶回答的是「这条计划现在是什么」，
    # 而这条计划**没完** —— 把它算成终态（``completed`` / ``failed``）等于
    # 把一条还在等着的计划从人的视野里抹掉。
    "blocked_on_framework_fix": "queued",
}

#: 修复相位（含它的历史别名 ``verification_rerunning``）。
_REPAIRING_PHASES = frozenset({"verification_repairing", "verification_rerunning"})


def _repairing_status_bucket(
    verification_status: Optional[str],
    verification_stop_reason: Optional[str],
) -> str:
    """修复相位（``verification_repairing``）的桶。

    修复相位本身**不**说这条计划是死是活 —— 它只说「修复任务在等着跑」。
    真正的裁决在**验证行**上：

    * 停止原因是「操作者停的」→ 操作者停过这条计划 → ``stopped``；
    * 验证行自己写着 ``loop_stopped`` → 验证循环停下来了 → ``stopped``；
    * 验证行写着 ``failed`` / ``stopped`` → 修复没跑成 → ``failed``；
    * 其它 → 它正要去跑修复 → ``running``。
    """
    reason = _norm(verification_stop_reason)
    if reason in _USER_STOP_REASONS:
        return "stopped"
    status = _norm(verification_status)
    if status == "loop_stopped":
        return "stopped"
    if status in ("failed", "stopped"):
        return "failed"
    return "running"


def listing_status_bucket(
    current_phase: Optional[str],
    verification_status: Optional[str] = None,
    verification_stop_reason: Optional[str] = None,
) -> Optional[str]:
    """The listing's ``status`` bucket for a plan that HAS a routing phase.

    Pure — no I/O, no clock, no environment.  Same split as the rest of
    this module: the judgement is here, the reading stays with the caller.

    Why this exists
    ---------------
    2026-11-22 线上实测：一条**已经停下**的计划在 ``GET /api/plans`` 里显示
    成 ``status=queued``（前端把它翻成「排队中」），而同一份响应里另一条计划
    显示 ``status=running``。原因不是相位渲染错了 —— 是列表的桶**猜**出来的：
    ``_artifact_status`` 只看「目录里有没有 ``tasks.json``」，于是**任何**有
    ``tasks.json``、执行行又没说 running 的计划都被报成 ``queued``，包括失败
    的和停止的。

    桶必须由**相位 / 验证行**推出，因为那才是「这条计划现在是什么」的权威。
    猜出来的桶只会把「失败」「已停止」都染成「排队中」。

    The mapping
    -----------
    ==============================  ==========
    phase                           bucket
    ==============================  ==========
    ``executing``                   ``running``
    ``verification_running``        ``running``
    ``waiting_for_quota``           ``running``
    ``verification_repairing``      问验证行（见 :func:`_repairing_status_bucket`）
    ``failed`` / ``verification_failed``  ``failed``
    ``stopped`` / ``verification_loop_stopped`` / ``user_stopping``  ``stopped``
    ``completed`` / ``verification_passed``  ``completed``
    ``queued``（``ready`` 是旧词）   ``queued``
    ``blocked_on_framework_fix``    ``queued``（在等，不是在完）
    ==============================  ==========

    ``None`` means "this phase says nothing about the bucket" — an empty
    phase, or a phase outside the table.  The caller then falls back to
    the artifact heuristic; this function never guesses on its own.
    """
    phase = _norm(current_phase)
    if not phase:
        return None
    if phase in _REPAIRING_PHASES:
        return _repairing_status_bucket(
            verification_status, verification_stop_reason,
        )
    return _PHASE_STATUS_BUCKETS.get(phase)


def find_divergences(status: PlanStatus) -> Tuple[Divergence, ...]:
    """Report the ways ``status``'s stores disagree with one another.

    Deliberately conservative. A check that fires on a legitimate
    transient is worse than no check: operators learn to ignore the log
    line, and the signal is gone exactly when it matters. Each rule below
    is one that was observed to be *stably* wrong on real data, not a
    theoretical possibility.

    Pure — no I/O, no clock, no environment.

    .. note::

       These rules were derived by measuring a 169-plan sweep before any
       logging was wired up (2026-09-23). A first cut included
       "``plan_verification`` says ``running`` but nothing is registered
       in memory" — it fired on exactly one plan, and the plan was the
       *reader*: an out-of-process sweep cannot see ``_verification_state``
       at all, so the rule was really testing "am I the server". It was
       dropped rather than shipped, because a check whose only finding is
       its own blind spot is worse than no check.
    """
    found = []

    # Rule 1 — the 2026-09-23 incident, stated as an invariant.
    # "completed" asserts the workflow is finished; a live execution
    # contradicts it. a production plan carried this shape for
    # 80 minutes while a repair round was visibly running on the same
    # card. Only observable in the serving process (see the note on
    # ``PlanStatus``), which is where the endpoint runs.
    if _norm(status.phase) in FINISHED_PHASES and status.execution_in_flight:
        found.append(Divergence(
            "finished_phase_with_live_execution",
            f"phase={status.phase!r} says the workflow is finished, but an "
            f"execution is still in flight",
        ))

    # Rule 2 — a phase that names the verification sub-machine must agree
    # with its verdict. ``phase == verification_running`` is what the
    # verification status endpoint keys off to force ``status=running``
    # (``routes.verification._verification_status_from_db``), and what
    # the summary body's verification block keys off to
    # (``routes.plans._authoritative_verification_block``); when the
    # verdict has already landed, the phase is the stale half. This one
    # is DB-vs-DB, so it is meaningful from any process.
    #
    # The PLAN-STATUS snapshot is deliberately not one of those readers,
    # and must not become one: its four verification fields come from the
    # ``plan_verification`` row (Rule 3 below), and a phase that says
    # "running" over a terminal verdict is exactly the disagreement this
    # rule exists to report.  Forcing ``running`` in the snapshot would
    # silence the detector that says the phase is the stale half.
    v_status = _norm(status.verification_status)
    if (
        _norm(status.phase).startswith("verification")
        and v_status in ("passed", "failed", "loop_stopped")
        and status.phase != f"verification_{v_status}"
        and not status.execution_in_flight
    ):
        found.append(Divergence(
            "phase_and_verdict_disagree",
            f"phase={status.phase!r} but the verification verdict is "
            f"{status.verification_status!r}",
        ))

    # Rule 3 — the verification row, claiming a round is LIVE when none is.
    # ``plan_verification.verification_status`` is written by a
    # best-effort path. When the round-close write does not land, the
    # row keeps the ``running`` value stamped at round start, and since
    # ``/api/plan/{id}/status`` takes its top-level
    # ``verification_status`` from that row, the card header renders
    # "🔄 验证中" above a body naming the repair task that is actually
    # running, with ``verification_in_flight`` already False.
    #
    # There is only ONE verification store now: the ``plan_verification``
    # row — it is where the snapshot's four verification fields come
    # from.  The mirror column the state machine used to advance at
    # every round boundary carries no verdict of its own any more (its
    # one remaining writer freezes the reviewed baseline into it), so it
    # is not a second store to reconcile against — and the read-side
    # overlay that used to paper over this miss is gone.
    #
    # The write is best-effort by design (every state write in this
    # codebase swallows its exception so a failed write never breaks the
    # workflow), which is exactly why the drift is silent. This rule is
    # what makes the underlying miss visible instead.
    #
    # ``pending`` is deliberately NOT in the trigger set. ``reset`` writes
    # ``pending`` into this column while a plan can legitimately be
    # executing repair work, and a column that says "not started" is not
    # a stale *claim* about anything — alarming on it would fire on every
    # reset plan. The defect this rule exists for is a column still
    # claiming a round is LIVE when no round is.
    if (
        not status.verification_in_flight
        and v_status in ("running", "in_progress")
        and status.execution_in_flight
    ):
        found.append(Divergence(
            "stale_running_verification_during_execution",
            f"plan_verification still reads {status.verification_status!r} "
            f"while an execution is in flight and no verification round "
            f"is live — the round-close write did not land",
        ))

    return tuple(found)


# ---------------------------------------------------------------------------
# The refusal
# ---------------------------------------------------------------------------
#
# A reader asking "where is this plan" has to be able to tell three
# answers apart: the phase the plan is in, the phase it WOULD be in if
# nobody had recorded one, and "I cannot say — the store that holds the
# answer is not here".  The third one is what this refusal carries, and
# it names the store that could not answer so that two answers can be
# compared field by field.

#: The store the plan rows come from.  The plans listing names the same
#: store in its provenance, so a listing that says ``state_db`` and a
#: refusal that says ``state_db`` are talking about the same store.
LIST_DATA_SOURCE_STATE_DB = "state_db"

#: The plan-doc review phase — the verification branch's human review
#: gate.  A plan waiting there has not started a verification round, so
#: its verdict is "pending" rather than an empty string a display
#: surface has to guess at.
_PLAN_DOC_REVIEW_PHASE = "verification_plan_review"


class PlanDataMissing(RuntimeError):
    """The plan's durable state could not be read.

    Raised when the rows that decide a plan's phase are not there — no
    routing row, no execution row, or a state database that could not
    be read at all.  It is a REFUSAL, not a verdict: the instance says
    "I cannot answer this", and names the store that could not.

    The alternative — answering a phase nobody recorded — is how a
    default becomes global.  Every plan the instance cannot see would
    then read as the same phase, and the operator would be sent after a
    capacity wall that exactly one plan ever hit.
    """

    def __init__(
        self,
        data_source: str = LIST_DATA_SOURCE_STATE_DB,
        detail: str = "plan data missing",
    ) -> None:
        super().__init__(detail)
        self.data_source = data_source
        self.detail = detail


# ---------------------------------------------------------------------------
# The phase rule the read path uses
# ---------------------------------------------------------------------------
#
# Two shapes of the same priority live in this module, and the difference
# is the shape of the INPUT:
#
# * :func:`derive_phase` takes the routing row's phase as a string and
#   states the tier priority as a pure function — the specification.
# * :func:`derive_phase_from_rows` takes the rows the read path actually
#   has and answers from them, REFUSING when they are not there.
#
# The read path calls the second one: a reader that cannot see the rows
# has to say so rather than answer from a default.


def _routing_phase_of(routing_rows: Any) -> str:
    """The routing row's own ``current_phase`` — ``""`` when there is none.

    ``routing_rows`` is the row (or the rows) read from the state
    database.  The plural is the honest shape of the question: this
    function is handed what was read, and it does not go looking for
    more.
    """
    if isinstance(routing_rows, Mapping):
        rows: List[Any] = [routing_rows]
    elif isinstance(routing_rows, (list, tuple)):
        rows = list(routing_rows)
    else:
        rows = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        phase = str(row.get("current_phase") or "").strip()
        if phase:
            return phase
    return ""


def derive_phase_from_rows(
    routing_rows: Any,
    execution_row: Optional[Mapping[str, Any]] = None,
    marker: Any = None,
) -> DerivedPhase:
    """The plan's phase, read from the rows the read path has.

    Pure: the three arguments are the only facts it reads.  No clock,
    no environment, no module-level registry — a rule that could see
    the process would answer a question about the PROCESS, and the
    process changes (it restarts, it serves other plans) while the plan
    does not.

    The priority is fixed here rather than in whichever route happened
    to read the rows first::

        routing row  >  durable execution row  >  resting default

    * **The routing row** (``plan_routing.current_phase``) is the
      workflow-phase authority: it is what ``/execution/start`` CASes
      and what every card renders.  When it is there, it is the answer.

    * **The durable execution row** is consulted only when the routing
      row could not be read, and it may answer ``waiting_for_quota``
      when **both** halves hold: the row's ``stop_reason`` says the run
      stopped for capacity, *and* the plan's ``tasks.json`` carries a
      capacity marker that parses.  Either half alone is not enough —
      the row says the run stopped, the marker says it stopped for
      capacity.

    * **The resting default** (``ready`` — the manual gate) is where
      every other shape lands.  Never on the parked phase.

    ``marker`` is the plan's capacity marker *as it was found*: the
    ``tasks.json`` payload that carries it, or the marker itself.  It is
    read through :func:`capacity_wait.parse_capacity_marker`, the single
    entry point for marker parsing — one reader, so that "is this a
    capacity fact?" has one answer.

    Raises:
        PlanDataMissing: when the rows carry no phase at all — no
            routing row and no execution row.  The rule refuses rather
            than inventing one; the caller decides what to answer.
    """
    import capacity_wait

    routing_phase = _routing_phase_of(routing_rows)
    row = execution_row if isinstance(execution_row, Mapping) else None

    if not routing_phase and row is None:
        raise PlanDataMissing(
            LIST_DATA_SOURCE_STATE_DB,
            "the plan's routing row and its execution row could not be read",
        )

    if routing_phase:
        return DerivedPhase(routing_phase, PHASE_SOURCE_ROUTING)

    if (
        row is not None
        and str(row.get("stop_reason") or "").strip() == QUOTA_WAIT_PHASE
        and capacity_wait.parse_capacity_marker(marker)
    ):
        return DerivedPhase(QUOTA_WAIT_PHASE, PHASE_SOURCE_EXECUTION)

    return DerivedPhase(DEFAULT_PHASE, PHASE_SOURCE_DEFAULT)


# ---------------------------------------------------------------------------
# The artifact conflict
# ---------------------------------------------------------------------------
#
# A plan directory can hold the products of two mutually exclusive
# branches at once: ``tasks.json`` (the development branch) and
# ``verification-plan.md`` (the verification branch).  What the plan is
# FOR is a question only a human can answer, so the framework refuses
# rather than choosing — and it refuses with the same body everywhere it
# is asked, so every call point speaks the same language.
#
# The response body names the two products by RELATIVE name: the caller
# looks them up in its own plan directory, and no absolute path (this
# machine's layout) leaves the process.

#: The machine-readable error code the conflict answers with.
ARTIFACT_CONFLICT_ERROR = "artifact_conflict"

#: The two mutually exclusive products, by relative name.
CONFLICT_ARTIFACTS: Tuple[str, ...] = (TASKS_FILENAME, PLAN_DOC_FILENAME)


def _holds_both_artifacts(artifacts: "ArtifactSet") -> bool:
    """Do both branches' artefacts sit in this plan directory?

    The conflict, as the fact it is: the development branch's task list
    and the verification branch's plan document are both on disk.  The
    facts come from the one :func:`plan_artifacts.detect` reading — this
    does not look at the disk again, so the two artefacts cannot have
    changed between the judgement and the payload that carries it.
    """
    return (
        artifacts.tasks_path is not None
        and artifacts.plan_doc_path is not None
    )


def artifact_conflict_payload(
    plan_id: str,
    artifacts: "ArtifactSet",
) -> Dict[str, Any]:
    """从判定结果拼出 409 响应体（五个调用点逐字相同）。

    Args:
        plan_id: plan id。
        artifacts: :func:`plan_artifacts.detect` 的判定结果。

    Returns:
        响应体字典。``artifacts`` 是**两个**候选产物的相对名（冲突时两个都在），
        ``existing_artifacts`` 是盘上**实际存在**的那几个，``branch`` 是判定出的
        分支。三个字段都不含绝对路径。
    """
    existing = [
        name
        for name, path in (
            (TASKS_FILENAME, artifacts.tasks_path),
            (PLAN_DOC_FILENAME, artifacts.plan_doc_path),
        )
        if path is not None
    ]
    if artifacts.branch == BRANCH_CONFLICT:
        detail = (
            "这个 plan 目录里同时存在开发任务清单（tasks.json）与验证计划书"
            "（verification-plan.md）：两条分支互斥，而「这条 plan 到底想干什么」"
            "只有人能回答。框架不替你择一，也不删除任何文件 —— 由操作者裁决"
            "保留哪一个。"
        )
    else:
        detail = (
            "这个 plan 已经有 %s，它属于%s；另一条分支的产物与它互斥。"
            "框架不替你择一，也不删除任何文件 —— 由操作者裁决保留哪一个。"
            % (
                "、".join(existing),
                "开发分支" if TASKS_FILENAME in existing else "验证分支",
            )
        )
    return {
        "error": ARTIFACT_CONFLICT_ERROR,
        "detail": detail,
        "plan_id": plan_id,
        "artifacts": list(CONFLICT_ARTIFACTS),
        "existing_artifacts": existing,
        "branch": artifacts.branch,
    }


# ---------------------------------------------------------------------------
# The reads the assembly makes
# ---------------------------------------------------------------------------
#
# Each of these answers ONE question about ONE store, and each says
# "I could not read it" rather than guessing.  They are the reason the
# assembly can be trusted to be the answer: a reader that guesses is a
# reader that answers differently the second time it is asked.


def _read_tasks_payload(plan_id: str) -> Any:
    """The plan's parsed ``tasks.json``; ``None`` when it cannot be read.

    Only the *top level* of that file matters to the phase rule: the
    quota marker lives there (``stop_reason`` / ``reason_detail``),
    written by the executor when a run parks because every provider had
    no capacity left.

    ``None`` means "no readable file" — not "an empty plan".  The
    difference is the whole point: a plan with no ``tasks.json`` is a
    plan this rule knows nothing about, and a rule that cannot tell
    that apart from an empty plan is a rule that guesses.
    """
    import server as _server

    try:
        raw = (_server._plan_dir(plan_id) / "tasks.json").read_text()
        return json.loads(raw)
    except (OSError, ValueError):
        return None


def _read_task_rows(
    plan_id: str, conn: Any = None,
) -> Dict[str, Dict[str, Any]]:
    """``task_id -> row`` from ``plan_tasks``; ``{}`` when unreadable.

    ``conn`` is the caller's own handle.  A caller that already opened
    the state database for this request passes it here, so the snapshot
    is read from the handle the request already has: one open, one view
    of the file, and no second connection that could see a different
    moment.  A caller with no handle gets one of its own, and it is
    closed again.
    """
    import server as _server

    own_conn = conn is None
    try:
        from state_machine.repositories.plan_task_repository import (
            PlanTaskRepository,
        )
    except Exception:  # pragma: no cover - import guard
        return {}
    if own_conn:
        try:
            from state_machine.db.connection import open as open_db
        except Exception:  # pragma: no cover - import guard
            return {}
        try:
            conn = open_db(_server._state_db_path())
        except Exception:
            return {}
    try:
        rows = PlanTaskRepository(conn).load_all(plan_id)
    except Exception:
        return {}
    finally:
        if own_conn:
            try:
                conn.close()
            except Exception:
                pass
    return {
        str(tid): row for tid, row in (rows or {}).items()
        if isinstance(row, dict)
    }


def _read_disk_task_ids(plan_id: str) -> Optional[set]:
    """Task ids in ``plans/<id>/tasks.json``; ``None`` when unreadable.

    ``None`` and ``set()`` mean different things: ``None`` is "no static
    DAG to compare against, so do not judge orphans", ``set()`` is "the
    static DAG is empty, so every DB row is an orphan".
    """
    data = _read_tasks_payload(plan_id)
    tasks = data.get("tasks") if isinstance(data, dict) else data
    if not isinstance(tasks, list):
        return None
    return {
        str(t.get("id")) for t in tasks
        if isinstance(t, dict) and t.get("id")
    }


#: Task statuses that are **not work**.
#:
#: ``superseded`` — the dispatcher refuses to schedule the row and its
#: work now belongs to the children that took it over.
#: ``voided`` — the premise was revoked, so it will never run.
#:
#: Neither may reach ``total`` and neither gets a bucket: a task the
#: plan will never run is not a phase the plan spent.  The status
#: buckets are the five phases a plan passes through, and a voided task
#: is a decision, not a phase.
#:
#: 2026-12-24: the summary endpoint counted these rows in ``total``
#: while giving them no bucket, so a plan whose tasks were all
#: superseded or voided read as "149/150 done" — and the card's
#: terminal branch (``completed + failed + skipped >= total``) read
#: that as a FAILURE.  See :func:`count_task_statuses`.
NOT_WORK_TASK_STATUSES = frozenset({"superseded", "voided"})


def count_task_statuses(
    rows: Iterable[Tuple[str, str]],
) -> Dict[str, int]:
    """Count ``(task_id, status)`` rows the way the card counts them.

    One rule, two callers.  ``_task_counts`` (the status endpoint) and
    ``/api/plan/{id}/summary`` (the card's source) used to answer
    differently about the same plan, and the card reads the summary —
    so the two answers became two different verdicts about the same
    finished plan.

    The rules:

    * a status is normalised the same way everywhere — stripped, lower
      cased, and an empty status means ``pending``;
    * ``superseded`` / ``voided`` rows are not work (see
      :data:`NOT_WORK_TASK_STATUSES`): they enter no bucket and are
      **not** part of ``total``;
    * ``skipped`` is a bucket of its own — a task that was deliberately
      not run is a finished task, and a plan whose only unfinished
      business was skipped IS finished;
    * ``total`` counts the rows that were counted, not the rows that
      were read.

    The buckets come from ``server._STATUS_TASK_KEYS`` so the status
    object and the summary carry the same five keys.
    """
    import server as _server

    counts: Dict[str, int] = {key: 0 for key in _server._STATUS_TASK_KEYS}
    counts["total"] = 0
    for _task_id, status in rows:
        st = str(status or "").strip().lower() or "pending"
        if st in NOT_WORK_TASK_STATUSES:
            continue
        if st in counts:
            counts[st] += 1
        counts["total"] += 1
    return counts


def _task_counts(
    rows: Dict[str, Dict[str, Any]], disk_ids: Optional[set] = None,
) -> Dict[str, int]:
    """Counted the way the card counts, or the two will disagree.

    Three things are not work and must not reach ``total``:

    * ``superseded`` rows — the dispatcher refuses to schedule them, and
      their work now belongs to the children that took it over.
    * ``voided`` rows — the premise was revoked, so they will never run.
      Same reason as ``superseded``, and deliberately counted the same
      way rather than given a bucket: a voided task is a decision, not
      a phase, and the status buckets (the five phases a plan passes
      through) are the wrong home for it.
    * **terminal** rows that exist only in ``plan_tasks`` — "DB-only
      orphans". The card already drops these (``drop_terminal_db_orphans``);
      counting them here would put the status object's ``total`` out of
      step with the progress bar rendered right below the same header.

    The counting itself is :func:`count_task_statuses` — the same
    function the summary endpoint uses, so the two cannot drift apart
    again.
    """
    import server as _server

    counted: List[Tuple[str, str]] = []
    for task_id, row in rows.items():
        status = str(row.get("status") or "").strip().lower() or "pending"
        if status in NOT_WORK_TASK_STATUSES:
            continue
        if (
            disk_ids is not None
            and task_id not in disk_ids
            and status in _server._TERMINAL_TASK_STATUSES
        ):
            continue
        counted.append((task_id, status))
    return count_task_statuses(counted)


def _artifact_status(
    *,
    has_tasks: bool,
    has_review: bool,
    has_prd: bool,
    has_interview: bool,
) -> str:
    """The status this plan's ARTEFACTS put it in.

    The answer for a plan that is NOT running — the phase it is in once
    the execution store has refuted the routing row's claim that it is.

    Shared by the listing and the single-plan snapshot so the two
    readers cannot answer differently about the same plan: they used to
    (the listing fell back to this, the status endpoint repeated the
    routing row instead), and one plan with two answers is the whole
    problem this module exists to kill.

    Note the vocabulary is the listing's ``status`` vocabulary, not the
    phase vocabulary — ``reviewed`` / ``prd`` / ``interviewed`` / ``new``
    are not valid phases.  Only ``queued`` is in both: it is the single
    waiting phase, so the bucket for "tasks exist, nobody started them"
    is spelled the same way the phase is (``ready`` is only its legacy
    input alias and must not be emitted).
    """
    if has_tasks:
        return "queued"
    if has_review:
        return "reviewed"
    if has_prd:
        return "prd"
    if has_interview:
        return "interviewed"
    return "new"


def _artifact_status_for_plan(plan_id: str) -> str:
    """:func:`_artifact_status` for the plan's directory on disk."""
    import server as _server

    plan_dir = _server._plan_dir(plan_id)
    if not plan_dir.exists():
        return "new"
    return _artifact_status(
        has_tasks=(plan_dir / "tasks.json").exists(),
        has_review=(plan_dir / "review.json").exists(),
        has_prd=(
            (plan_dir / "prd.json").exists()
            or (plan_dir / "prd.md").exists()
        ),
        has_interview=(plan_dir / "interview.json").exists(),
    )


def _log_divergences(status: Any) -> None:
    """Say it out loud — once, per read, with everything needed to triage.

    Every state write in this backend is best-effort by design (a failed
    write must never break the workflow), so a divergence is otherwise
    silent: a plan that lied on the operator's card for a whole repair
    round left nothing in the log at all; this is the line that would
    have caught it in the first second.
    """
    import server as _server

    _server.logger.warning(
        "[plan_status] divergence plan=%s phase=%s verification=%s "
        "exec_in_flight=%s verif_in_flight=%s :: %s",
        status.plan_id, status.phase, status.verification_status,
        status.execution_in_flight, status.verification_in_flight,
        " | ".join(str(d) for d in status.divergences),
    )


def _execution_row_from_conn(conn: Any, plan_id: str) -> Optional[Dict[str, Any]]:
    """The durable ``plan_execution`` row, read on an open connection.

    The row is the plan's own record of how its last run ended, and it
    outlives the process that wrote it — which is why the phase rule
    reads it rather than the in-memory execution map.

    It is read on a connection the caller already holds: the status
    endpoint is polled several times a minute per plan, and a second
    connection to the same SQLite file buys nothing.

    ``None`` means "no row to read" — no row, or a row that could not
    be read.  It is not a failure of the plan, and it is not a failure
    of the read: the caller answers "the phase was not read from here".
    """
    import server as _server

    try:
        from state_machine.repositories.execution_repository import (
            ExecutionRepository,
        )

        row = ExecutionRepository(conn).summary(plan_id)
    except Exception:
        _server.logger.exception(
            "[plan_status] execution row read failed plan=%s", plan_id,
        )
        return None
    return row if isinstance(row, dict) else None


def _executor_ownership_from_conn(
    conn: Any, plan_id: str,
) -> Optional[Dict[str, Any]]:
    """The routing row's ownership columns, read on an open connection.

    The routing repository's own projection is the plan-state shape, and
    it does not carry the executor columns — so the assembly asks for
    them by name, on the connection it already holds.  A second
    connection to the same SQLite file would buy nothing.

    ``None`` means "no row to read" — no routing row at all, or a row
    that could not be read.
    """
    columns = (
        "version",
        "executor_role",
        "executor_pid",
        "executor_started_at",
        "executor_epoch",
    )
    try:
        cur = conn.execute(
            "SELECT version, executor_role, executor_pid, executor_started_at, "
            "executor_epoch FROM plan_routing WHERE plan_id = ?",
            (plan_id,),
        )
        row = cur.fetchone()
    except Exception:
        return None
    if row is None:
        return None
    if isinstance(row, sqlite3.Row):
        return {key: row[key] for key in columns}
    try:
        return dict(zip(columns, row))
    except TypeError:
        return None


def _executor_view(ownership: Optional[Mapping[str, Any]]) -> Optional[ExecutorView]:
    """The executor view the routing row describes, or ``None``.

    ``None`` means the row names no owner at all.  An owner whose
    process has exited is NOT ``None``: the row still says who took the
    plan, and only its liveness changed — the difference between "the
    executor that owned this plan has exited" and "no executor ever
    owned this plan".
    """
    if not isinstance(ownership, Mapping):
        return None
    role = str(ownership.get("executor_role") or "").strip()
    pid = ownership.get("executor_pid")
    epoch = ownership.get("executor_epoch")
    started_at = ownership.get("executor_started_at")
    if not role and pid is None and epoch is None:
        return None
    try:
        pid_value = None if pid is None else int(pid)
    except (TypeError, ValueError):
        pid_value = None
    try:
        epoch_value = None if epoch is None else int(epoch)
    except (TypeError, ValueError):
        epoch_value = None
    alive = False
    if pid_value is not None:
        try:
            alive = process_identity.alive(pid_value)
        except Exception:
            alive = False
    return ExecutorView(
        role=role,
        pid=pid_value,
        started_at=str(started_at) if started_at else None,
        epoch=epoch_value,
        alive=alive,
    )


def _now_iso() -> str:
    """The current UTC time, in the format the routing row carries.

    Second resolution, UTC, ``Z`` suffix — the same shape
    ``RoutingRepository._now_iso`` writes, so a timestamp this module
    produces is indistinguishable from one the repository wrote.
    """
    return (
        datetime.now(tz=timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _as_int(value: Any, default: int = 0) -> int:
    """``value`` as an int, or ``default`` when it is not one."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _snapshot_version(
    route: Optional[Mapping[str, Any]],
    ownership: Optional[Mapping[str, Any]],
) -> int:
    """The record's ``version`` — ``0`` when there is no record.

    The routing row's own projection carries the version, and the
    ownership read carries it too; either is the same number, and the
    first one that could be read is the answer.  A plan with no
    routing row has no version, and ``0`` is what a reader can compare
    against.
    """
    for source in (route, ownership):
        if isinstance(source, Mapping) and source.get("version") is not None:
            return _as_int(source.get("version"))
    return 0


def _snapshot_epoch(ownership: Optional[Mapping[str, Any]]) -> int:
    """The generation the plan's current ownership belongs to.

    ``0`` when the row names no generation — the same "no owner, no
    generation" answer the executor view gives.
    """
    if not isinstance(ownership, Mapping):
        return 0
    epoch = ownership.get("executor_epoch")
    if epoch is None:
        return 0
    return _as_int(epoch)


# ---------------------------------------------------------------------------
# The executor roster
# ---------------------------------------------------------------------------
#
# "What is running right now" has exactly one source: the authority's
# own record.  The routing row's executor columns (``executor_role`` /
# ``executor_pid`` / ``executor_token``) are what a plan's dispatch
# leaves behind, and they are the ONLY thing that puts a plan on the
# roster.
#
# Why not "ask the machine": a process table walk finds every process
# on the box — the scheduler's own worker, the nightly job, a
# developer's shell, the test runner.  None of those is an executor of
# a plan, and a report that counted them would answer "how busy is this
# machine" with a question about "what is this workflow doing".  The
# roster is therefore assembled from the record and from nowhere else,
# and the process liveness that goes with it is read from the plan's
# OWN ledger (``process_ledger``), which is plan-scoped by
# construction.
#
# The other half of the rule: a process the workflow did not dispatch
# must not make a plan look busy.  The ledger of a plan may also carry
# a service it started (``vp_service``), and that record's liveness is
# not the plan's executor running — so only the executor roles count.

#: The ledger roles that are an executor of the plan.  A record with
#: any other role is a service, a subagent or a tool the executor
#: used; its liveness says something about that process, not about
#: whether the plan is being executed.
EXECUTOR_LEDGER_ROLES = frozenset({"executor", "repair_executor"})

def declared_executor_plans() -> List[str]:
    """The plans whose routing row declares an executor identity.

    The roster of "who is working on what", read from the authority's
    record and from nowhere else.  A plan that names no executor is
    not on the roster — not because it is idle, but because nothing in
    the record says anybody was handed it.

    An unreadable database answers with an empty roster rather than an
    exception: this is a status read, and a status read that raises is
    a 500 on a page the operator is looking at.
    """
    import server as _server

    try:
        conn, _routing, _verification = _server._open_verification_state()
    except Exception:  # noqa: BLE001 — a status read degrades
        return []
    try:
        rows = conn.execute(
            "SELECT plan_id FROM plan_routing "
            "WHERE executor_role IS NOT NULL "
            "   OR executor_pid IS NOT NULL "
            "   OR executor_token IS NOT NULL "
            "ORDER BY plan_id"
        ).fetchall()
    except Exception:  # noqa: BLE001 — a status read degrades
        _server.logger.exception(
            "[plan_status] the executor roster could not be read"
        )
        return []
    finally:
        conn.close()
    return [str(row[0]) for row in rows if row and row[0]]


def executor_ledger_processes(live: Mapping[int, Any]) -> List[Dict[str, Any]]:
    """The live records of ``live`` that are an executor of the plan.

    ``live`` is what :func:`process_ledger.live_records` returns — the
    processes the plan's own ledger says are still running.  The
    filter is the one that keeps the answer honest: a service the plan
    started is a process, but it is not the plan's executor, and
    counting it would say the plan is being executed when what is
    actually alive is a service it happens to use.
    """
    processes: List[Dict[str, Any]] = []
    for record in live.values():
        role = str(getattr(record, "role", "") or "")
        if role not in EXECUTOR_LEDGER_ROLES:
            continue
        processes.append({
            "pid": getattr(record, "pid", None),
            "role": role,
            "epoch": getattr(record, "epoch", None),
        })
    processes.sort(key=lambda entry: (entry["pid"] is None, entry["pid"]))
    return processes


# ---------------------------------------------------------------------------
# The assembly
# ---------------------------------------------------------------------------


def build_plan_status(
    plan_id: str,
    conn: Any = None,
    *,
    resolve_artifact_conflict: bool = False,
) -> PlanStatus:
    """Assemble the one plan-status snapshot every reader renders from.

    One read, one answer.  The stores that used to answer separately —
    ``plan_routing.current_phase``, ``plan_verification``,
    ``plan_tasks``, the routing row's executor columns and the two
    in-memory liveness records — are read here, together.  See
    :mod:`plan_status` for why that matters.

    The four verification fields come from the ``plan_verification`` row
    and from nowhere else; the mirror column ``plan_routing.verification``
    is not read here at all.  Its one remaining writer freezes the
    reviewed baseline into it, so what it holds is a record of what was
    frozen — not a verdict to reconcile against.

    The phase is not decided here: it comes from
    :func:`derive_phase_from_rows`, which owns the priority between the
    three things a reader can know (the routing row, the durable
    execution row, the plan's own ``tasks.json``) and says which tier
    answered.  A phase that is decided *here* is a phase with a default
    nobody can point at — and the one default that must never exist is
    the parked one, because it is global.

    The snapshot also says who owns the plan: the routing row's
    ``version`` and ``executor_epoch`` and the executor view built from
    the row's ownership columns.  A reader that has to ask the process
    table "who is working on this plan?" is asking a question the
    record already answers.

    ``conn`` is the caller's own handle on the state database.  A
    caller that already opened the file for this request passes it
    here, and the whole snapshot — the record, the task rows, the cache
    probe — is read from that one handle: one open, one view of the
    file, one moment.  A caller with no handle gets one of its own,
    and it is closed again when the snapshot is assembled.

    ``resolve_artifact_conflict`` is for the caller that **has** the
    adjudication rule and says so: the plan-status route resolves a
    coexisting directory by the task-first rule (the primary branch is
    ``dev``; the plan document is an extra artefact), and it says so
    when it asks for the snapshot.  Every other caller gets the strict
    answer — the refusal — because the assembly does not adjudicate.

    Raises:
        HTTPException: 409 ``artifact_conflict`` —— 目录里两类产物同时存在。
            「这条 plan 到底想干什么」还没人裁决时，状态快照是不能给的：给出
            一个阶段就是替人择一。判定来自 :func:`plan_artifacts.detect`，
            五个调用点共用同一套错误语义。
        PlanDataMissing: the plan's rows are not there, and the phase
            rule refuses to invent one.  The caller decides what to
            answer.
    """
    import server as _server
    from fastapi import HTTPException

    artifacts = detect(_server._plan_dir(plan_id))
    # The conflict is judged **before** the rows are read.  A snapshot
    # that reads the rows first would answer ``PlanDataMissing`` for a
    # plan whose directory holds two branches' artefacts — and the
    # question that plan raises ("which branch is this?") is the one
    # the caller has to answer, not the one the phase rule answers.
    #
    # The judgement is on the **artefacts on disk**, not on the branch
    # value: ``detect``'s output domain is ``dev`` / ``verification`` /
    # ``empty`` (coexistence is a legal state, task-first), so the
    # branch value cannot carry the conflict any more.  The facts are
    # the same ones ``detect`` read — one reading, one disk state.
    if not resolve_artifact_conflict and _holds_both_artifacts(artifacts):
        raise HTTPException(
            409,
            artifact_conflict_payload(plan_id, artifacts),
        )

    # The cache answers "has anything about this plan moved since the
    # last read?" BEFORE the read happens.  A plan that has not moved
    # is answered from the entry the last read left behind, and the
    # answer is the SAME snapshot -- so two outlets that read it in the
    # same breath carry the same ``generated_at`` and describe one
    # moment, not two.
    #
    # The probe is taken before the read on purpose: if the plan moves
    # while the snapshot is being assembled, the entry describes a state
    # that no longer exists and the next read builds a fresh one.  The
    # other order would serve a snapshot older than the identity it was
    # filed under, which is the one way a cache can lie.
    _align_cache_with_database(_state_db_path())
    # The caller's handle, when it has one: the snapshot is read from the
    # connection the request already opened, and that connection is not
    # ours to close.  ``caller_conn`` keeps it — the local ``conn`` is
    # rebound to a connection of our own below, and that one is closed
    # when the read is done.
    caller_conn = conn
    own_conn = caller_conn is None
    probe = _cache_probe(plan_id, str(artifacts.branch or ""), conn=caller_conn)
    entry = _SNAPSHOT_CACHE.get(plan_id)
    if entry is not None and entry.probe == probe:
        return entry.snapshot

    v_status = ""
    v_round = 0
    v_max = 0
    v_stop: Optional[str] = None
    # Bound before the try: the read below uses ``route``, and the except
    # path leaves it unassigned. A status read must degrade, not raise
    # NameError on top of the failure it is already handling.
    route: Optional[Dict[str, Any]] = None
    execution_row: Optional[Dict[str, Any]] = None
    ownership: Optional[Dict[str, Any]] = None
    try:
        if own_conn:
            conn, routing, verification = _server._open_verification_state()
        else:
            from state_machine.repositories.routing_repository import (
                RoutingRepository,
            )
            from state_machine.repositories.verification_repository import (
                VerificationRepository,
            )

            routing = RoutingRepository(conn)
            verification = VerificationRepository(conn)
        try:
            route = routing.current(plan_id)
            record = verification.current(plan_id)
            # The execution row is read on this same connection — the
            # phase rule needs it, and a second connection to the same
            # SQLite file buys nothing.
            execution_row = _execution_row_from_conn(conn, plan_id)
            # The ownership columns are read on the same connection for
            # the same reason: the routing repository's projection does
            # not carry them.
            ownership = _executor_ownership_from_conn(conn, plan_id)
        finally:
            if own_conn:
                conn.close()
        if record:
            v_status = str(record.get("verification_status") or "")
            try:
                v_round = int(record.get("round") or 0)
            except (TypeError, ValueError):
                v_round = 0
            try:
                v_max = int(record.get("max_rounds") or 0)
            except (TypeError, ValueError):
                v_max = 0
            v_stop = record.get("verification_stop_reason") or None
    except Exception:
        # A status read must never raise — an operator asking "where is
        # this plan" is exactly the wrong moment to hand them a 500.
        _server.logger.exception("[plan_status] state.db read failed plan=%s", plan_id)

    # The phase, from the one rule that owns it.  The rule reads the
    # rows and nothing else, and it REFUSES when the rows are not
    # there: an unreadable row and an unreadable ``tasks.json`` are
    # missing information, and the answer to missing information is
    # "I cannot say" — never a phase nobody recorded, and never the
    # parked phase.
    tasks_payload = _read_tasks_payload(plan_id)
    try:
        derived = derive_phase_from_rows(
            [route] if route else [],
            execution_row,
            tasks_payload,
        )
    except PlanDataMissing:
        if tasks_payload is not None:
            # The plan's files are here and its rows are not: this
            # instance cannot see the plan's state.  The refusal travels
            # up to the route, which answers 503 with the data source
            # named.
            raise
        # Nothing at all: no rows and no plan file.  There is no plan
        # here to sit at the manual gate, so the answer is the empty
        # phase — which is what the snapshot has always said for that
        # case.  It is not the parked phase either: a plan that does
        # not exist cannot be waiting for capacity.
        derived = DerivedPhase("", PHASE_SOURCE_DEFAULT)
    phase = derived.phase
    phase_source = derived.source

    # The runtime-phase refutation comes AFTER the phase rule.
    #
    # ``executing`` is the one phase in the vocabulary that describes a
    # PROCESS rather than the plan's artefacts — "the executor is
    # running this plan right now".  So it is the only phase the
    # execution record can refute: a routing row can hold it with
    # nothing running behind it (a plan imported from a legacy state
    # file, an executor that was killed before anyone reconciled the
    # row), and a reader that repeats it without checking hands out one
    # plan with two answers.
    #
    # The judgement itself is in :func:`plan_status.resolve_phase`; this
    # is only its I/O half, and the listing calls the same function with
    # the same fallback, so the two readers cannot disagree.
    #
    # "There is an execution record" = a ``plan_execution`` row OR an
    # in-memory ``_execution_state`` entry: the executor writes the
    # in-memory record before it stamps the phase and persists the row
    # before it spawns the subprocess, so a plan that IS running always
    # has one of the two.
    exec_recorded = (
        execution_row is not None
        or _server._execution_state.get(plan_id) is not None
    )
    if is_runtime_phase(phase) and not exec_recorded:
        # The fallback is the status the plan's ARTEFACTS put it in —
        # the same answer the listing falls back to.  Computed only in
        # this rare case: a resting plan must not pay for it on a route
        # that is polled several times a minute per plan.
        phase = resolve_phase(
            phase,
            execution_recorded=exec_recorded,
            fallback=_artifact_status_for_plan(plan_id),
        )

    # The plan-doc review gate sits BEFORE the verification sub-machine:
    # a plan waiting for a human to accept / skip its plan-doc items has
    # not started a verification round, so its verdict is "pending" — not
    # an empty string the display surface has to guess at. A recorded
    # verdict always wins over this default.
    if phase == _PLAN_DOC_REVIEW_PHASE and not v_status:
        v_status = "pending"

    # ------------------------------------------------------------------
    # 验证字段的来源：唯一一处
    # ------------------------------------------------------------------
    #
    # 四个验证字段（``verification_status`` / ``verification_round`` /
    # ``verification_max_rounds`` / ``verification_stop_reason``）只有一个
    # 来源：``plan_verification`` 那一行。上面读出来的 ``record`` 就是它，
    # 除此之外没有第二个来源，也不再有和解层。
    #
    # ``plan_routing.verification`` 曾经是第二个来源 —— 一面由状态机在每
    # 个轮次边界 CAS 推进的镜像列；``_build_plan_status`` 过去会把两者
    # 和解：一个「终态」的镜像判决压过一个陈旧的 ``plan_verification``
    # 值，并为此发一条限流告警。
    #
    # 和解层没了，因为镜像列不再承载判决：轮次收尾的写都去
    # ``plan_verification``（权威表），而这一列剩下的唯一写者是
    # ``RoutingRepository.write_verification_baseline`` —— 它冻结的是被
    # 审过的基线，以及基线所冻结自的那份文档的哈希。一个只装冻结基线的
    # 列回答不了「这条计划的判决是什么」，所以读路径没有可和解的对象；
    # 让它压过权威行，恰恰是发布了一个没有任何写路径支持的判决（卡片头
    # 写着「failed」，正文却读着「正在跑 [repair-r1-01]」）。那个和解层
    # 本身也是一处读侧补丁，去补一个写侧的漏写 —— 它自己的注释就写着
    # 「the fix belongs in the round-close write, not in the read path」。
    #
    # 这一列**没有被删**，这句话也不能这么写：基线就住在那里，而且只住在
    # 那里。「再也没人写它了」是停读它的错误理由 —— 正确的理由是它装的
    # 东西不是验证状态。
    #
    # 和解层的限流表也跟着它一起没了：那张表存在的唯一目的就是给和解层
    # 产生的告警限流。
    #
    # 行内理由（上游 ``backend/routes/plans.py`` 的对应注释）：
    # ``verification_running`` 这个相位**不在这里**强制 ``running``，而
    # 这是刻意的 —— 快照报的是行，相位规则住在两个各自拥有判决的读点
    # 上：``routes.verification._verification_status_from_db``（验证状态
    # 端点）与 ``routes.plans._authoritative_verification_block``（摘要正
    # 文）；而 ``plan_status.find_divergences`` 的 Rule 2 把「相位与判决
    # 不一致」当作检测器来用。在快照里把 ``running`` 压过终态判决，会让
    # 那个检测器失灵，也会以另一种形状把刚被删掉的和解层装回来 —— 一个
    # 没有任何存储持有的值。
    #
    # delta 与核对依据（本次合并）：本分支的读侧和解覆盖
    # （``routing_verif`` / ``routing_v_status`` / ``v_status =
    # routing_v_status``，并连带覆盖 ``v_round`` / ``v_max`` /
    # ``v_stop``）已整段删除；上游的段注与行内理由以中文记录带回本处。
    # 核对依据：上游随合并带进来的
    # ``backend/tests/unit/test_plan_status_routing_override_removed.py``
    # 逐条钉住「镜像列不是来源」，本分支的
    # ``backend/tests/unit/test_plan_status_reconciliation.py`` 里要求覆盖
    # 层存在的断言已同步改写成存活契约（见该文件的模块说明）。

    rows = _read_task_rows(plan_id, conn=caller_conn)
    current_task: Optional[Dict[str, Any]] = None
    next_task: Optional[Dict[str, Any]] = None
    for task_id, row in rows.items():
        status = str(row.get("status") or "").strip().lower()
        entry = {"id": task_id, "title": str(row.get("title") or "")}
        if status == "in_progress" and current_task is None:
            current_task = entry
        elif status in ("", "pending") and next_task is None:
            next_task = entry

    # What the executor is doing when no task row is in_progress. Read
    # here, not from the ``execution`` sub-payload assembled below, so
    # the header and the body are answered by the SAME read — the body
    # sections are permitted to fail independently (each degrades to
    # None), and a header that read them would inherit that flakiness.
    try:
        from execution_logger import ExecutionLogger

        current_activity: Optional[Dict[str, Any]] = (
            ExecutionLogger.current_activity(plan_id)
        )
    except Exception:
        _server.logger.exception(
            "[plan_status] current_activity read failed plan=%s", plan_id,
        )
        current_activity = None

    # 2026-11-13 (process facts first): the verification round runs
    # in a child process, so "is a round outstanding?" is answered by
    # the process — the handle's ``poll()`` — and not by a status
    # string that was copied out of an earlier moment.  A plan whose
    # worker has exited is not in flight, whatever the string says.
    #
    # It is read ONCE here, because two readers of the same snapshot
    # must not see two different answers: the normalisation below asks
    # whether a round is still live, and the snapshot reports the same
    # answer.
    verification_in_flight = _server._plan_verification_in_flight(plan_id)

    # The read side of "an ended plan is not still verifying".
    #
    # A plan whose phase is terminal has ended; a verification row that
    # still says ``running`` is the half that is wrong, and every
    # reader that repeats it reports a round that is not there.  The
    # write side closes that row (see ``state_authority``); this is
    # the half that fixes the rows that are ALREADY stale on disk,
    # without anybody writing to the database.
    #
    # The rule is the same one the writer uses, so a read and a write
    # cannot answer differently about one plan.
    v_status, v_stop = normalized_verification_verdict(
        phase,
        v_status,
        v_stop,
        verification_in_flight=verification_in_flight,
    )

    # When the plan ended.  The routing row's own last-write stamp, and
    # only while the plan sits in a terminal phase: a plan that is still
    # in play has no end to measure its clock against.
    terminal_at = ""
    if phase in LIFECYCLE_TERMINAL_PHASES and route:
        terminal_at = str(route.get("updated_at") or "")

    status_snapshot = PlanStatus(
        plan_id=plan_id,
        phase=phase,
        phase_source=phase_source,
        version=_snapshot_version(route, ownership),
        epoch=_snapshot_epoch(ownership),
        executor=_executor_view(ownership),
        generated_at=_now_iso(),
        terminal_at=terminal_at,
        verification_status=v_status,
        verification_round=v_round,
        verification_max_rounds=v_max,
        verification_stop_reason=v_stop,
        execution_in_flight=_server._plan_execution_in_flight(plan_id),
        verification_in_flight=verification_in_flight,
        tasks=_task_counts(rows, _read_disk_task_ids(plan_id)),
        current_task=current_task,
        next_task=next_task,
        current_activity=current_activity,
    )

    divergences = find_divergences(status_snapshot)
    if divergences:
        status_snapshot = replace(status_snapshot, divergences=divergences)
        _log_divergences(status_snapshot)
    _SNAPSHOT_CACHE[plan_id] = _CacheEntry(
        triple=probe[0],
        branch=probe[1],
        signature=probe[2],
        snapshot=status_snapshot,
    )
    return status_snapshot


# ---------------------------------------------------------------------------
# The reader's door: the snapshot, with the coexistence rule
# ---------------------------------------------------------------------------
#
# The assembly refuses a directory that holds both branches' artefacts.
# It does not adjudicate: a reader without a rule has no answer to give,
# so the refusal says "I cannot say" instead of guessing.
#
# The readers that DO carry the rule know what coexistence means here:
# the task list owns the plan and the plan document is an additional
# artefact ("任务优先"), so the plan is a development plan that happens
# to carry a plan document.  They catch that one refusal and ask again
# under their rule.
#
# The rule lives HERE, in one function, so that no two outlets can
# answer differently about the same plan: every reader that describes a
# plan goes through this door.


def build_plan_status_for_reader(
    plan_id: str,
    conn: Any = None,
) -> PlanStatus:
    """The snapshot, with the coexistence rule applied.

    The assembly (:func:`build_plan_status`) refuses a directory that
    holds both branches' artefacts, and it refuses on purpose: it does
    not adjudicate, because a reader without a rule has no answer to
    give.  A reader that HAS the rule — coexistence is legal here, the
    task list owns the plan and the plan document is an additional
    artefact ("任务优先") — catches that one refusal and asks again
    under its rule.

    Only the assembly's artefact refusal is caught.  Every other
    refusal travels up unchanged: the phase rule's "I cannot say"
    (:class:`PlanDataMissing`) is a missing fact, and a reader without
    a fact is not a reader with a default.

    Args:
        plan_id: the plan the answer is about.
        conn: the caller's own handle on the state database, when it
            has one.  The assembly reads the whole snapshot from it, so
            one request sees one view of the file.

    Returns:
        The one snapshot every reader renders from.
    """
    from fastapi import HTTPException

    try:
        return _assemble_for_reader(plan_id, conn)
    except HTTPException as error:
        if not _is_artifact_conflict_refusal(error):
            raise
        return _assemble_for_reader(
            plan_id, conn, resolve_artifact_conflict=True,
        )


def _assemble_for_reader(
    plan_id: str,
    conn: Any,
    **kwargs: Any,
) -> PlanStatus:
    """The assembly, called the way the reader needs it.

    The call goes through the module attribute on purpose: that is what
    makes ``plan_status.build_plan_status`` patchable, so a test that
    wants to see what a reader would do with the snapshot can stand in
    for the snapshot itself.
    """
    if conn is None:
        return build_plan_status(plan_id, **kwargs)
    return build_plan_status(plan_id, conn=conn, **kwargs)


def _is_artifact_conflict_refusal(error: Exception) -> bool:
    """Is this the assembly's artefact-conflict refusal?

    The refusal is the one the assembly raises for a directory that
    holds both branches' artefacts: ``409`` with the machine-readable
    code ``artifact_conflict`` in the body.  Nothing else is caught by
    it — a refusal the reader cannot resolve travels up unchanged.
    """
    detail = getattr(error, "detail", None)
    if not isinstance(detail, dict):
        return False
    return detail.get("error") == ARTIFACT_CONFLICT_ERROR


# ---------------------------------------------------------------------------
# The per-plan snapshot cache
# ---------------------------------------------------------------------------
#
# One entry per plan: the record's own identity, the signature of
# everything else the snapshot was read from, and the snapshot itself.
#
# The entry may only be served while the state it describes still
# exists.  A cached answer that outlives its state is a reader being
# told about a plan that no longer looks like that, so every read
# compares the entry against the record AS IT STANDS NOW:
#
# * the **triple** the snapshot was assembled from: ``(version, phase,
#   executor_epoch)``.  The version is the counter every state write
#   moves; the phase catches a write that moved the phase without
#   moving the version; the generation catches a takeover, which
#   changes neither of the other two.
# * the **signature** of the facts the snapshot read OUTSIDE the
#   routing row: the task rows, the plan's own task list, the
#   execution log and the two liveness records.  Those move without
#   moving the version, and a cache that ignored them would freeze the
#   card's counters and its activity line.  The version is what makes the entry safe to
# reuse — a snapshot assembled from version 7 describes the plan as it
# was at version 7, and the moment a write moves the version to 8 the
# entry describes a state that no longer exists.
#
# Two rules, and they are the same rule seen from two sides:
#
# * a reader only ever gets an entry whose identity is the identity it
#   is asking about (``cached_snapshot_if_current`` compares them);
# * a write drops the entry of the plan it wrote, AFTER the commit
#   (``invalidate_plan_snapshot``, called by the state authority).
#
# The second rule is what the first one cannot do alone: a comparison
# only rejects an entry the reader *knows* is stale, and
# the reader that does not know — the one that never read the row, or
# the one that read it before the write — would still be served the
# old answer.  Dropping the entry makes the stale answer unreachable
# rather than merely unmatched.

#: The identity of a snapshot: the record's version, the raw phase its
#: routing row holds, and the generation its ownership belongs to.
Freshness = Tuple[int, str, int]

#: The identity of a plan that has no record at all.
EMPTY_FRESHNESS: Freshness = (0, "", 0)


@dataclass(frozen=True)
class _CacheEntry:
    """One plan's cached snapshot, and everything needed to check it.

    ``triple`` is the record's identity; ``signature`` is everything
    else the snapshot was read from.  The two together are the
    ``probe`` — the value a reader compares against the state as it
    stands now.
    """

    triple: Freshness
    branch: str
    signature: Tuple[Any, ...]
    snapshot: "PlanStatus"

    @property
    def probe(self) -> Tuple[Any, ...]:
        """The comparable form of the entry's identity."""
        return (self.triple, self.branch, self.signature)


#: The cache itself: ``plan_id -> entry``.
_SNAPSHOT_CACHE: Dict[str, _CacheEntry] = {}

#: The database the entries describe.  A process that starts pointing at
#: another file — a test sandbox, a second data root — is looking at a
#: different set of plans, and an entry left over from the previous file
#: would be served for a plan whose row this instance has never read.
_SNAPSHOT_CACHE_DB: Optional[str] = None


def _state_db_path() -> Any:
    """The state database's path, from the one resolver."""
    import server as _server

    return _server._state_db_path()


def _align_cache_with_database(db_path: Any) -> None:
    """Drop the entries when the process starts pointing at another file.

    The entries describe rows in ONE file, and a plan of the same name
    in another file is a different plan.  So the cache remembers which
    file it describes, and a change of file empties it.
    """
    global _SNAPSHOT_CACHE_DB

    key = str(db_path)
    if _SNAPSHOT_CACHE_DB is None:
        _SNAPSHOT_CACHE_DB = key
        return
    if _SNAPSHOT_CACHE_DB == key:
        return
    _SNAPSHOT_CACHE.clear()
    _SNAPSHOT_CACHE_DB = key


def _record_identity(
    plan_id: str, conn: Any = None,
) -> Tuple[Freshness, Tuple[Any, ...], Tuple[Any, ...]]:
    """The record's identity and the task rows' signature, in one read.

    Three queries on one connection: the routing row's own triple, the
    aggregate the task rows add up to, and the verification row's own
    verdict.  The task rows are read as an aggregate rather than row by
    row because the snapshot only needs to know whether they CHANGED,
    and an aggregate answers that in one number.  The verification row
    is in the list because the snapshot reads the verdict out of it, and
    a verdict that moved without the routing row moving would leave a
    cached snapshot claiming the old one.

    ``conn`` is the caller's handle when it has one; the identity is
    then read out of the same view of the file the rest of the answer
    was read from.
    """
    triple: Freshness = EMPTY_FRESHNESS
    tasks: Tuple[Any, ...] = ()
    verification: Tuple[Any, ...] = ()

    own_conn = conn is None
    if own_conn:
        try:
            from state_machine.db.connection import open as open_db

            conn = open_db(_state_db_path())
        except Exception:
            return triple, tasks, verification
    try:
        row = conn.execute(
            "SELECT version, current_phase, executor_epoch "
            "FROM plan_routing WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
        if row is not None:
            triple = (
                _as_int(row[0]),
                str(row[1] or ""),
                _as_int(row[2]),
            )
        aggregate = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(_repo_version), 0), "
            "COALESCE(MAX(updated_at), '') FROM plan_tasks WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
        if aggregate is not None:
            tasks = tuple(aggregate)
        verdict = conn.execute(
            "SELECT verification_status, round, max_rounds, "
            "COALESCE(updated_at, '') FROM plan_verification WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
        if verdict is not None:
            verification = tuple(verdict)
    except Exception:
        pass
    finally:
        if own_conn:
            try:
                conn.close()
            except Exception:
                pass
    return triple, tasks, verification


def snapshot_freshness_triple(plan_id: str) -> Freshness:
    """The record's identity, read out of the record.

    ``(version, phase, executor_epoch)`` — the three facts that say
    "this snapshot was assembled from the record as it stands now".  A
    plan with no routing row has none of them, and ``(0, "", 0)`` is
    what a reader can compare against.
    """
    return _record_identity(plan_id)[0]


def _file_stamp(path: Any) -> Optional[Tuple[int, int]]:
    """``(mtime, size)`` of ``path``; ``None`` when it cannot be read."""
    try:
        stat = os.stat(path)
    except (OSError, TypeError, ValueError):
        return None
    return (stat.st_mtime_ns, stat.st_size)


def _plan_file_stamp(plan_id: str, name: str) -> Optional[Tuple[int, int]]:
    """The stamp of one file in the plan's own directory."""
    import server as _server

    try:
        return _file_stamp(_server._plan_dir(plan_id) / name)
    except Exception:
        return None


def _execution_in_flight(plan_id: str) -> bool:
    """Whether an execution is outstanding for ``plan_id`` right now."""
    import server as _server

    try:
        return bool(_server._plan_execution_in_flight(plan_id))
    except Exception:
        return False


def _verification_in_flight(plan_id: str) -> bool:
    """Whether a verification round is outstanding for ``plan_id``."""
    import server as _server

    try:
        return bool(_server._plan_verification_in_flight(plan_id))
    except Exception:
        return False


def _cache_probe(
    plan_id: str, branch: str = "", conn: Any = None,
) -> Tuple[Any, ...]:
    """Everything the cache compares before it serves an entry.

    The triple says whether the RECORD moved; the signature says
    whether anything ELSE the snapshot was read from moved.  A change
    in either of them means the entry describes a state that no longer
    exists, and the snapshot has to be built again.

    ``conn`` is the caller's handle when it has one, so the comparison
    is made against the same view of the record the answer is read
    from.
    """
    triple, tasks, verification = _record_identity(plan_id, conn=conn)
    signature = (
        tasks,
        verification,
        _plan_file_stamp(plan_id, TASKS_FILENAME),
        _plan_file_stamp(plan_id, "execution.log"),
        _execution_in_flight(plan_id),
        _verification_in_flight(plan_id),
    )
    return (triple, str(branch or ""), signature)


def cache_plan_snapshot(plan_id: str, snapshot: "PlanStatus") -> None:
    """Remember the snapshot of ``plan_id``, with the identity it carries."""
    triple, branch, signature = _cache_probe(plan_id)
    _SNAPSHOT_CACHE[plan_id] = _CacheEntry(
        triple=triple,
        branch=branch,
        signature=signature,
        snapshot=snapshot,
    )


def cached_plan_snapshot(plan_id: str, version: int) -> Optional["PlanStatus"]:
    """The cached snapshot of ``plan_id`` — but only at ``version``.

    ``None`` when there is no entry, or when the entry was assembled
    from a different version of the plan.  A caller that gets ``None``
    assembles its own snapshot; a caller that gets a snapshot knows it
    describes the version it asked about.
    """
    entry = _SNAPSHOT_CACHE.get(plan_id)
    if entry is None:
        return None
    if int(entry.snapshot.version) != int(version):
        return None
    return entry.snapshot


def cached_snapshot_if_current(
    plan_id: str, triple: Freshness,
) -> Optional["PlanStatus"]:
    """The cached snapshot of ``plan_id`` — but only if it is still current.

    The entry is served only when it describes the record as it stands
    NOW: the triple it was assembled from has to be the triple the
    record holds, and everything else the snapshot was read from has to
    be unchanged.  ``None`` means "build it again".
    """
    _align_cache_with_database(_state_db_path())
    entry = _SNAPSHOT_CACHE.get(plan_id)
    if entry is None:
        return None
    if tuple(triple) != entry.triple:
        return None
    if _cache_probe(plan_id, entry.branch) != entry.probe:
        return None
    return entry.snapshot


def invalidate_plan_snapshot(plan_id: str) -> None:
    """Drop the cached snapshot of ``plan_id``.

    Called by the state authority after a write has been committed: the
    entry describes the plan as it was before the write, and the plan
    is not that any more.
    """
    _SNAPSHOT_CACHE.pop(plan_id, None)


# ---------------------------------------------------------------------------
# The rendering point
# ---------------------------------------------------------------------------
#
# One function renders the snapshot for every outlet.  The facts that
# describe a plan -- the phase, the version, the generation, the owner,
# the instant -- come from the snapshot and from nowhere else, so two
# outlets cannot disagree about them.
#
# The VIEW says which surface the rendering is for.  The envelope is in
# every view; the facts beyond it belong to the surface that has
# something to do with them.

#: The fields every outlet publishes.  The same set, in every answer.
ENVELOPE_FIELDS = (
    "plan_id",
    "phase",
    "current_phase",
    "phase_source",
    "version",
    "epoch",
    "executor",
    "generated_at",
    "divergences",
)

#: The views a rendering can be for.
RENDER_VIEWS = ("plan", "execution", "verification", "state")

#: The facts each view publishes beyond the envelope.
_VIEW_FACTS: Dict[str, Tuple[str, ...]] = {
    "plan": (
        # When the plan ended, for a plan that has ended.
        #
        # It is a **view fact** and not an envelope field, and the
        # difference is a contract.  The envelope is in EVERY answer,
        # and two of those answers publish a **closed** key set: the
        # verification status endpoint and the execution status
        # endpoint each pin their published shape, key for key.  A
        # field in the envelope grows those answers, and growing a
        # published shape is not this change's business — the end
        # stamp rides only in the view that carries the plan's clock.
        #
        # The plan view is that view, and its answer is the open one:
        # its legacy keys are pinned (a key that disappears breaks a
        # reader), its key set is not (a key that appears is additive).
        # So the plan's status endpoint publishes the moment the plan
        # ended, and the clock that is measured against it stops.
        "terminal_at",
        "verification_status",
        "verification_round",
        "verification_max_rounds",
        "verification_stop_reason",
        "execution_in_flight",
        "verification_in_flight",
        "tasks",
        "current_task",
        "next_task",
        "current_activity",
    ),
    "execution": (),
    "verification": (),
    "state": (),
}


def _phase_label(phase: Optional[str]) -> str:
    """The label to display for ``phase``.

    The stable label when the phase has one, the phase name otherwise:
    a label is a **supplement** to the phase name, never a replacement
    for it.  The labels live in ``plan_state.PHASE_LABELS`` -- one
    table, so the same phase cannot be labelled two ways.
    """
    from plan_state import PHASE_LABELS

    key = str(phase or "")
    if not key:
        return ""
    return PHASE_LABELS.get(key) or key


def render_status(status: "PlanStatus", view: str = "plan") -> Dict[str, Any]:
    """Render the snapshot for one outlet.

    THE rendering point.  Every outlet that publishes a plan's state
    renders through this function, so the facts that describe the plan
    come from one place and cannot differ between two outlets.

    The ``view`` says which surface the rendering is for.  The envelope
    -- the identity of the plan -- is in every view; the facts beyond
    it are the ones that surface has something to do with.
    """
    if view not in _VIEW_FACTS:
        raise ValueError(f"unknown render view: {view!r}")

    payload = status.to_dict()
    phase = str(payload.get("phase") or "")
    payload["current_phase"] = phase
    payload["current_phase_label"] = _phase_label(phase)

    keep = frozenset(ENVELOPE_FIELDS) | frozenset(_VIEW_FACTS[view])
    keep = keep | {"current_phase_label"}
    return {key: value for key, value in payload.items() if key in keep}


def degraded_status(plan_id: str) -> "PlanStatus":
    """The empty snapshot: the answer for a plan that could not be read.

    "I cannot say" is an answer, not a failure: the facts that describe
    the plan are empty, and the instant says when the empty answer was
    assembled.
    """
    return PlanStatus(
        plan_id=plan_id,
        phase="",
        phase_source=PHASE_SOURCE_DEFAULT,
        version=0,
        epoch=0,
        executor=None,
        generated_at=_now_iso(),
        tasks={},
    )

# ProgressView
# ---------------------------------------------------------------------------
#
# One snapshot in, one set of formatted strings out.
#
# ``PlanStatus`` made every reader render from the same *snapshot*; it
# did not make them render the same *words*.  The Feishu card formatted
# the counts, the scheduler page formatted the counts again, and a
# third answer waited in the browser's ``renderTaskCountsStrip``.  Two
# readers that share data but not wording is how "the card says X and
# the page says Y" keeps happening after the snapshot itself was
# unified — the snapshot fixed *where* the answer comes from, and this
# object fixes *what the answer says*.
#
# ``ProgressView`` is the second half of that cure: the formatting
# happens once, on the server, and the consumers render strings.
#
# Two properties make it usable as the single source:
#
# * it is **pure** — no file, no global, and no clock.  ``now`` is an
#   argument because two consumers that render the same snapshot a
#   millisecond apart must not report two different durations: if the
#   builder read the clock itself, "same snapshot, same answer" would
#   be a coincidence rather than a property;
# * it is **already formatted** — a consumer renders the strings, it
#   does not re-count the tasks, re-translate a phase or re-assemble a
#   duration.  A fourth translation point is exactly what this object
#   exists to remove.
#
# The clock that IS read is the plan clock, never the slot clock: see
# :func:`_plan_clock_seconds`.


#: How many recent-activity rows the view carries.  The card has always
#: shown the last five; the page gets those five from the same source
#: rather than counting its own.
RECENT_ACTIVITY_LIMIT = 5

#: What a runtime that does not exist yet renders as.  A dash, not a
#: zero and not an empty string: "never ran" is a fact, and it is shown
#: as one.
NEVER_RAN_LABEL = "—"

#: The two words a capacity slot is described with.
CAPACITY_OCCUPIED_LABEL = "占用"
CAPACITY_FREE_LABEL = "未占用"

#: The label of a plan that has not entered a verification round yet.
NO_VERIFICATION_LABEL = "未开始验证"

#: The keys that carry the plan clock's *duration* (as opposed to its
#: origin).  ``running_sec`` is the name the scheduler snapshot uses;
#: the others are spellings a caller may hand over.
_PLAN_DURATION_KEYS = ("running_sec", "plan_running_sec", "plan_elapsed_sec")

#: The keys that carry the plan clock's *origin* — ``plan_execution``'s
#: ``started_at``, which is what the plan clock counts from and what
#: survives a scheduler restart.
_PLAN_ORIGIN_KEYS = ("started_at", "plan_started_at")

#: The stamp formats the text parser reads when the ``datetime`` class
#: is not usable.  Naive stamps only — they are the ones this codebase
#: writes (``datetime.now().isoformat()``).
_TEXT_TIME_FORMATS = (
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M",
    "%Y-%m-%d %H:%M:%S",
)

#: The count keys the view reads, with the aliases each count answers
#: to.  ``running`` is the name the view publishes; ``in_progress`` is
#: the name the task store uses — both are read, so a payload written
#: by either side renders the same sentence.
_COUNT_ALIASES = {
    "total": ("total",),
    "completed": ("completed",),
    "running": ("running", "in_progress"),
    "failed": ("failed",),
    "pending": ("pending",),
}


@dataclass(frozen=True)
class PhaseView:
    """The phase, raw and labelled.

    ``code`` is the raw phase value — programmatic readers branch on
    it, so it is kept verbatim, including values that are not in the
    label table.  ``label`` comes from the one table
    (:func:`plan_state.phase_label`), so an unknown phase reads
    "未知阶段" while its code stays untouched.
    """

    code: str
    label: str

    def to_dict(self) -> Dict[str, Any]:
        return {"code": self.code, "label": self.label}


@dataclass(frozen=True)
class VerificationView:
    """Which verification round the plan is on."""

    round: int
    label: str

    def to_dict(self) -> Dict[str, Any]:
        return {"round": self.round, "label": self.label}


@dataclass(frozen=True)
class TasksView:
    """The task counts, and the sentence they render as."""

    total: int
    completed: int
    running: int
    failed: int
    pending: int
    summary_label: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "total": self.total,
            "completed": self.completed,
            "running": self.running,
            "failed": self.failed,
            "pending": self.pending,
            "summary_label": self.summary_label,
        }


@dataclass(frozen=True)
class InProgressTaskView:
    """One task that is running right now."""

    task_id: str
    title: str
    elapsed_label: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "title": self.title,
            "elapsed_label": self.elapsed_label,
        }


@dataclass(frozen=True)
class RecentActivityView:
    """One recent activity line."""

    at: str
    text: str

    def to_dict(self) -> Dict[str, Any]:
        return {"at": self.at, "text": self.text}


@dataclass(frozen=True)
class RuntimeView:
    """How long the plan has been running — the plan clock.

    Three real states, and the third one is why ``has_run`` exists:

    ================  ==========  ==============  =========
    state             has_run     elapsed_sec     label
    ================  ==========  ==============  =========
    never executed    ``False``   ``None``        ``"—"``
    executed, idle    ``True``    seconds >= 0    formatted
    executed, running ``True``    seconds >= 0    formatted
    ================  ==========  ==============  =========

    ``elapsed_sec`` is ``None`` — not ``0`` — when the plan never ran:
    ``0`` is the legal reading of "started less than a second ago",
    and a sentinel that collides with a real reading is a sentinel
    that makes consumers guess.
    """

    elapsed_sec: Optional[int]
    label: str
    has_run: bool

    def to_dict(self) -> Dict[str, Any]:
        return {
            "elapsed_sec": self.elapsed_sec,
            "label": self.label,
            "has_run": self.has_run,
        }


@dataclass(frozen=True)
class CapacityView:
    """Whether the plan holds a capacity slot."""

    occupied: bool
    label: str

    def to_dict(self) -> Dict[str, Any]:
        return {"occupied": self.occupied, "label": self.label}


@dataclass(frozen=True)
class ProgressView:
    """The whole progress picture of one plan, formatted once.

    Every field is either a number a programmatic reader may branch on
    or a string that is ready to render.  There is no third kind: a
    consumer that has to format something itself has found a field
    this object forgot.
    """

    phase: PhaseView
    verification: VerificationView
    tasks: TasksView
    in_progress_tasks: Tuple[InProgressTaskView, ...]
    recent_activity: Tuple[RecentActivityView, ...]
    runtime: RuntimeView
    capacity: CapacityView

    def to_dict(self) -> Dict[str, Any]:
        return {
            "phase": self.phase.to_dict(),
            "verification": self.verification.to_dict(),
            "tasks": self.tasks.to_dict(),
            "in_progress_tasks": [t.to_dict() for t in self.in_progress_tasks],
            "recent_activity": [a.to_dict() for a in self.recent_activity],
            "runtime": self.runtime.to_dict(),
            "capacity": self.capacity.to_dict(),
        }


# ---------------------------------------------------------------------------
# Reading the payload
# ---------------------------------------------------------------------------


# The branch's own ``_as_int(value, default=0)`` (defined above) is the
# one this section reads: it answers the same thing — a value that does
# not read as an int is ``0`` — and it is the function the branch's own
# callers already use.  A second, one-argument ``_as_int`` here would
# shadow it for the whole module.


def _as_number(value: Any) -> Optional[float]:
    """``value`` as a float, or ``None`` when it is not a number."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _lookup(holder: Any, key: str) -> Any:
    """Read ``key`` off a mapping or an object; ``None`` when absent."""
    if holder is None:
        return None
    if isinstance(holder, Mapping):
        return holder.get(key)
    return getattr(holder, key, None)


def _mapping(value: Any) -> Mapping[str, Any]:
    """``value`` when it is a mapping, an empty mapping otherwise."""
    return value if isinstance(value, Mapping) else {}


def _as_text(value: Any) -> str:
    """A value as text, without the ``.0`` an integral float would carry.

    A payload that hands over an epoch as a float would otherwise be
    rendered as "1699999940.0" — a timestamp with a decimal tail that
    no reader of a card has ever seen.
    """
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _first_number(holder: Any, keys: Tuple[str, ...]) -> Optional[float]:
    """The first of ``keys`` that reads as a number, or ``None``."""
    for key in keys:
        number = _as_number(_lookup(holder, key))
        if number is not None:
            return number
    return None


def _epoch(value: Any) -> Optional[float]:
    """Epoch seconds for ``value``, or ``None`` when it is not a time.

    A number is already epoch seconds.  An ISO-8601 stamp is parsed,
    and a **naive** stamp is read as local time — the machine's own
    zone — because that is the zone the writer used: the execution
    route stamps ``datetime.now().isoformat()``, and
    ``plan_scheduler.snapshot`` reads the very same stamp the very same
    way.  A reader that assumed UTC would move every plan's start by
    exactly the offset it guessed, always in the same direction.
    """
    number = _as_number(value)
    if number is not None:
        return number
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    epoch = _epoch_from_datetime(raw)
    if epoch is None:
        epoch = _epoch_from_text(raw)
    return epoch


def _epoch_from_datetime(raw: str) -> Optional[float]:
    """Epoch seconds of an ISO-8601 stamp, read with ``datetime``.

    A **naive** stamp is read as local time — the machine's own zone —
    because that is the zone the writer used: the execution route
    stamps ``datetime.now().isoformat()``, and
    ``plan_scheduler.snapshot`` reads the very same stamp the very same
    way.  A reader that assumed UTC would move every plan's start by
    exactly the offset it guessed, always in the same direction.

    Returns ``None`` when the stamp cannot be read — including when the
    ``datetime`` class itself is unusable, which is what
    :func:`_epoch_from_text` is there for.
    """
    parser = getattr(datetime, "fromisoformat", None)
    if parser is None:
        return None
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = parser(raw)
    except (AttributeError, TypeError, ValueError):
        return None
    if getattr(parsed, "tzinfo", None) is None:
        try:
            parsed = parsed.astimezone()
        except (AttributeError, OverflowError, OSError, ValueError):
            return None
    try:
        return parsed.timestamp()
    except (AttributeError, OverflowError, OSError, ValueError):
        return None


def _epoch_from_text(raw: str) -> Optional[float]:
    """Epoch seconds of a naive ISO-8601 stamp, parsed as text.

    The fallback for the rare case where the ``datetime`` class is not
    usable at all — a test that replaced it to prove this module reads
    no clock, for instance.  A parser that cannot read a timestamp
    without the class that also carries the clock is one dependency
    away from reading it.

    Naive stamps are local time, which is what ``time.mktime``
    assumes — the same rule :func:`_epoch_from_datetime` applies.  A
    stamp that carries its own offset is not guessed at here: the
    offset would have to be undone, and a wrong start time is worse
    than an unread one.
    """
    tail = raw[10:]
    if "+" in tail or "-" in tail or tail.endswith(("Z", "z")):
        return None
    head = raw.split(".")[0]
    for fmt in _TEXT_TIME_FORMATS:
        try:
            parsed = time.strptime(head, fmt)
        except ValueError:
            continue
        try:
            return time.mktime(parsed)
        except (OverflowError, OSError, ValueError):
            return None
    return None


def _first_epoch(holder: Any, keys: Tuple[str, ...]) -> Optional[float]:
    """The first of ``keys`` that reads as a time, or ``None``."""
    for key in keys:
        epoch = _epoch(_lookup(holder, key))
        if epoch is not None:
            return epoch
    return None


def _now_epoch(now: Any) -> Optional[float]:
    """``now`` as epoch seconds.

    A number is epoch seconds already; a datetime is asked for its own
    timestamp.  Nothing here reads the clock — the caller pinned the
    moment, and reading it a second time is the bug this builder must
    not have.
    """
    number = _as_number(now)
    if number is not None:
        return number
    timestamp = getattr(now, "timestamp", None)
    if callable(timestamp):
        try:
            return float(timestamp())
        except (TypeError, ValueError, OSError, OverflowError):
            return None
    return None


def _format_duration(seconds: Optional[int]) -> str:
    """A duration as Chinese words.

    ``1830`` → ``"30 分 30 秒"``, ``4320`` → ``"1 小时 12 分"``,
    ``5`` → ``"5 秒"``.  The smallest unit is dropped once a larger one
    is present: "1 小时 12 分 0 秒" is a number nobody reads, and the
    seconds are what make two renderings of the same duration look
    like two different durations.
    """
    if seconds is None:
        return NEVER_RAN_LABEL
    total = max(0, int(seconds))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours} 小时 {minutes} 分"
    if minutes:
        return f"{minutes} 分 {secs} 秒"
    return f"{secs} 秒"


def _summary_label(total: int, completed: int, running: int) -> str:
    """The task counts as one sentence: ``"3/8 完成，1 个进行中"``.

    Only the counts that say something are in it — a plan with nothing
    running does not need "0 个进行中" written next to it.
    """
    label = f"{completed}/{total} 完成"
    if running > 0:
        label += f"，{running} 个进行中"
    return label


def _progress_task_counts(status: Any, progress: Any) -> Dict[str, int]:
    """The five counts the task strip renders.

    Read from the progress payload when it carries them, and from the
    status snapshot otherwise.  A count that cannot be read is ``0``: a
    status read must degrade, not fail.
    """
    progress_map = _mapping(progress)
    source: Mapping[str, Any] = {}
    for candidate in (
        _mapping(progress_map.get("counts")),
        _mapping(progress_map.get("tasks")),
        _mapping(_lookup(status, "tasks")),
    ):
        if candidate:
            source = candidate
            break
    counts: Dict[str, int] = {}
    for name, aliases in _COUNT_ALIASES.items():
        for alias in aliases:
            if alias in source:
                counts[name] = _as_int(source.get(alias))
                break
        else:
            counts[name] = 0
    return counts


def _task_elapsed_label(row: Mapping[str, Any], now: Optional[float]) -> str:
    """How long one running task has been running, as words.

    A pre-formatted label is taken as-is; otherwise the duration is
    computed from the task's own start against ``now``.  A task whose
    start cannot be read renders as the dash — an unknown duration is
    not a duration of zero.
    """
    label = row.get("elapsed_label")
    if isinstance(label, str) and label.strip():
        return label
    seconds = _as_number(row.get("elapsed_sec"))
    if seconds is None:
        started = _epoch(row.get("started_at"))
        if started is None or now is None:
            return NEVER_RAN_LABEL
        seconds = max(0.0, now - started)
    return _format_duration(int(seconds))


def _in_progress_views(
    progress: Any,
    now: Optional[float],
) -> Tuple[InProgressTaskView, ...]:
    """The tasks that are running right now.

    In the order the payload gives them: the executor owns the order of
    its own running tasks, and re-sorting them here would be a second
    opinion about a fact the payload already states.
    """
    rows = _mapping(progress).get("in_progress_tasks")
    if not isinstance(rows, (list, tuple)):
        return ()
    views = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        views.append(InProgressTaskView(
            task_id=str(row.get("task_id") or row.get("id") or ""),
            title=str(row.get("title") or row.get("name") or ""),
            elapsed_label=_task_elapsed_label(row, now),
        ))
    return tuple(views)


def _activity_order(item: RecentActivityView) -> Tuple[int, float, str]:
    """Sort key for recent activity: real timestamps first, then text."""
    epoch = _epoch(item.at)
    if epoch is None:
        return (0, 0.0, item.at)
    return (1, epoch, item.at)


def _recent_activity_views(progress: Any) -> Tuple[RecentActivityView, ...]:
    """The recent activity lines, newest first, capped.

    Newest first because the newest line is the one that answers "what
    is this plan doing right now", and the cap is the one the card has
    always used: a card that grows without bound stops being a card.
    """
    rows = _mapping(progress).get("recent_activity")
    if not isinstance(rows, (list, tuple)):
        return ()
    items = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        at = _as_text(row.get("at") or row.get("end_ts") or row.get("ts") or "")
        text = _as_text(row.get("text") or row.get("title") or "")
        if not text:
            continue
        items.append(RecentActivityView(at=at, text=text))
    items.sort(key=_activity_order, reverse=True)
    return tuple(items[:RECENT_ACTIVITY_LIMIT])


#: The keys that carry the moment a plan ENDED.  The snapshot's own
#: ``terminal_at`` is the one that matters; the spellings below are
#: what a caller that assembled its own snapshot may hand over.
_TERMINAL_AT_KEYS = ("terminal_at", "ended_at")


def _frozen_now(
    status: Any,
    progress: Any,
    now: Optional[float],
) -> Optional[float]:
    """The moment the plan's clock is measured against.

    A plan that has ended has a clock that **stopped**.  The duration
    it reports is the duration it took — not the time since the
    operator last looked at it — so the clock is measured against the
    moment the plan ended (the routing row's own last-write stamp,
    carried by the snapshot as ``terminal_at``) instead of against
    ``now``.

    A plan that is still in play keeps today's behaviour: its clock is
    measured against ``now``, and it keeps counting.

    A terminal plan whose end cannot be read is measured against
    ``now`` — the clock keeps counting.  That is the old behaviour and
    the safe one: a frozen duration is a claim about when the plan
    ended, and a claim nobody can back is worse than a clock that
    ticks.
    """
    phase = _norm(
        _lookup(status, "phase") or _lookup(status, "current_phase")
    )
    if phase not in LIFECYCLE_TERMINAL_PHASES:
        return now
    stamp = _first_epoch(status, _TERMINAL_AT_KEYS)
    if stamp is None:
        stamp = _first_epoch(_mapping(progress), _TERMINAL_AT_KEYS)
    if stamp is None:
        return now
    return stamp


def _plan_clock_seconds(
    status: Any,
    progress: Any,
    now: Optional[float],
) -> Optional[int]:
    """The plan clock's elapsed seconds, or ``None`` when it has none.

    Two clocks measure a running plan.  The **slot clock**
    (``elapsed_sec``) measures how long the scheduler has held the
    slot, and it restarts from zero whenever the scheduler restarts.
    The **plan clock** measures how long the plan itself has been
    running, counted from ``plan_execution.started_at``, so it
    survives a restart.  A card that shows the slot clock tells the
    operator that a plan which has been running for half an hour just
    started — so the plan clock is the only clock read here.

    It is read from three places, in this order:

    1. an explicit plan-clock duration (``running_sec`` and its
       spellings);
    2. the plan clock's origin (``started_at``), read against the
       moment the clock is measured against;
    3. a **positive** slot clock — the one case in which the slot clock
       is evidence of anything: the scheduler holding a slot for a plan
       means the plan has run.  A slot clock of ``0`` is ambiguous (a
       restart resets it), so it is not evidence and is not read.

    The moment the clock is measured against is **not always ``now``**:
    a plan that has ended is measured against the moment it ended
    (:func:`_frozen_now`), so its duration stops growing instead of
    counting the days since the operator last looked at it.
    """
    now = _frozen_now(status, progress, now)
    progress_map = _mapping(progress)
    runtime_map = _mapping(progress_map.get("runtime"))
    holders = (
        progress_map,
        runtime_map,
        _mapping(progress_map.get("execution")),
        _mapping(progress_map.get("plan_execution")),
        status,
        _mapping(_lookup(status, "runtime")),
        _mapping(_lookup(status, "execution")),
    )

    for holder in holders:
        seconds = _first_number(holder, _PLAN_DURATION_KEYS)
        if seconds is not None:
            return int(max(0.0, seconds))

    # ``runtime`` is this view's own namespace: inside it ``elapsed_sec``
    # means the plan clock, while at the top level it means the slot
    # clock — so it is read here and not there.
    seconds = _first_number(runtime_map, ("elapsed_sec",))
    if seconds is not None:
        return int(max(0.0, seconds))

    for holder in holders:
        started = _first_epoch(holder, _PLAN_ORIGIN_KEYS)
        if started is not None:
            if now is None:
                return None
            return int(max(0.0, now - started))

    for holder in (progress_map, status):
        slot = _as_number(_lookup(holder, "elapsed_sec"))
        if slot is not None and slot > 0:
            return int(slot)
    return None


def _runtime_view(
    status: Any,
    progress: Any,
    now: Optional[float],
) -> RuntimeView:
    """The runtime, in the plan clock.

    ``has_run`` answers "did this plan ever execute", and it is
    answered by the *presence of the plan clock* — never by the value
    of a duration.  A slot clock of zero (a scheduler restart) and a
    duration of zero (a plan that started a moment ago) are two
    different facts, and neither one answers the question.
    """
    seconds = _plan_clock_seconds(status, progress, now)
    if seconds is None:
        return RuntimeView(
            elapsed_sec=None,
            label=NEVER_RAN_LABEL,
            has_run=False,
        )
    return RuntimeView(
        elapsed_sec=int(seconds),
        label=_format_duration(int(seconds)),
        has_run=True,
    )


def _capacity_view(status: Any, progress: Any) -> CapacityView:
    """Whether the plan holds a capacity slot.

    Read from the payload's capacity block, then from the payload
    itself, then from the status's own liveness flag — a plan that is
    executing holds a slot by definition.
    """
    progress_map = _mapping(progress)
    occupied = False
    for holder, key in (
        (_mapping(progress_map.get("capacity")), "occupied"),
        (progress_map, "occupied"),
        (progress_map, "execution_in_flight"),
        (status, "execution_in_flight"),
    ):
        value = _lookup(holder, key)
        if isinstance(value, bool):
            occupied = value
            break
        if isinstance(value, int):
            occupied = bool(value)
            break
    return CapacityView(
        occupied=occupied,
        label=CAPACITY_OCCUPIED_LABEL if occupied else CAPACITY_FREE_LABEL,
    )


def build_progress_view(
    status: PlanStatus,
    progress: Any = None,
    *,
    now: Any,
) -> ProgressView:
    """The progress view of one plan, from one snapshot.

    Pure: no file, no global, **no clock**.  ``now`` is an argument on
    purpose — two consumers that render the same snapshot a millisecond
    apart must report the same durations, and a builder that read the
    clock itself would make "same snapshot, same answer" a coincidence.

    ``progress`` is the progress sub-payload read in the same round as
    ``status``.  Every field of it is optional: a payload that carries
    none of them still produces a view, with empty lists and zero
    counts, because a status read must degrade rather than fail.

    ``now`` is epoch seconds (a datetime is accepted too) and is the
    only clock this function ever sees.
    """
    now_epoch = _now_epoch(now)
    phase_code = str(_lookup(status, "phase") or "")
    verification_round = _as_int(_lookup(status, "verification_round"))
    counts = _progress_task_counts(status, progress)

    return ProgressView(
        phase=PhaseView(
            code=phase_code,
            label=phase_label(phase_code),
        ),
        verification=VerificationView(
            round=verification_round,
            label=(
                f"第 {verification_round} 轮验证"
                if verification_round > 0
                else NO_VERIFICATION_LABEL
            ),
        ),
        tasks=TasksView(
            total=counts["total"],
            completed=counts["completed"],
            running=counts["running"],
            failed=counts["failed"],
            pending=counts["pending"],
            summary_label=_summary_label(
                counts["total"],
                counts["completed"],
                counts["running"],
            ),
        ),
        in_progress_tasks=_in_progress_views(progress, now_epoch),
        recent_activity=_recent_activity_views(progress),
        runtime=_runtime_view(status, progress, now_epoch),
        capacity=_capacity_view(status, progress),
    )
