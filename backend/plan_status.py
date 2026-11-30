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
returns findings. ``build_plan_status`` (in ``server.py``, which owns the
in-memory execution / verification records) does the I/O and calls it.
That split is what makes the invariants testable without a database.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, Mapping, NamedTuple, Optional, Tuple

#: The one phase-label table.  Every phase that is shown to a human is
#: translated here and nowhere else, so a card and a page cannot end up
#: calling the same phase two different names.
from plan_state import phase_label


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
#: (``agent._stop_reason_for_quota_wait``): which providers had no
#: capacity, whether a human has to top up, how long the run waited and
#: when it gave up.  A detail that parses into an object with none of
#: these is not a capacity fact.
_CAPACITY_MARKER_KEYS = frozenset({
    "providers", "needs_manual_topup", "waited_sec", "at",
})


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
    four fields of :data:`_CAPACITY_MARKER_KEYS`.

    False for every shape that is not a capacity fact: no file, no
    ``reason_detail``, a detail that is not JSON, a detail that is not
    an object, an empty object, or an object carrying something else
    entirely (the field is a free-form "why did this stop" slot).
    """
    if not isinstance(tasks_payload, Mapping):
        return False
    raw = tasks_payload.get("reason_detail")
    detail: Any = raw
    if isinstance(raw, str):
        if not raw.strip():
            return False
        try:
            detail = json.loads(raw)
        except (ValueError, TypeError):
            return False
    if not isinstance(detail, Mapping):
        return False
    return any(key in detail for key in _CAPACITY_MARKER_KEYS)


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
    return PlanStatus(
        plan_id=str(payload.get("plan_id") or ""),
        phase=str(payload.get("phase") or ""),
        phase_source=str(payload.get("phase_source") or ""),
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


def _as_int(value: Any) -> int:
    """``value`` as an int, or ``0`` when it does not read as one."""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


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


def _task_counts(status: Any, progress: Any) -> Dict[str, int]:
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
    2. the plan clock's origin (``started_at``), read against ``now``;
    3. a **positive** slot clock — the one case in which the slot clock
       is evidence of anything: the scheduler holding a slot for a plan
       means the plan has run.  A slot clock of ``0`` is ambiguous (a
       restart resets it), so it is not evidence and is not read.
    """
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
    counts = _task_counts(status, progress)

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
