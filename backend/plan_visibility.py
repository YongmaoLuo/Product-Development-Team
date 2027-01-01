"""Plan visibility — the single control point for "does this plan appear?".

Why this module exists
======================

Three surfaces answer the same question — *is this plan still in play?*
— and they used to answer it in three places:

* the plan listing asked ``routes/plans.py``'s ``_plan_is_terminal``;
* the scheduler's card read model asked ``plan_scheduler/snapshot.py``'s
  ``_card_span``;
* the frontend kept a table of its own and decided for itself which
  plans were worth showing.

Each answer was defensible on its own. Together they were wrong in ways
that a reader could not see, because the disagreement was not between
two rules but between two *questions*:

* a plan that had been **archived** but still carried a verification row
  was hidden by the scheduler and shown by the sidebar — the
  verification row was read as "still interesting", the archived phase
  was read as "put away", and each surface picked one of the two;
* a plan the fast lane had **failed to import** was given a card,
  because the card read model saw an execution row and drew the plan;
* a plan the scheduler had **evicted** — stopped, and put back in the
  queue to wait for its next turn — was hidden from the sidebar, because
  the listing read the run's verdict (``stopped``) without reading why
  the run ended.

This module is the answer, and it is one answer. The three surfaces ask
here, and the rules that used to be spread across three files live in
one place, in one order, with the reason for each step written next to
it.

What this module is
===================

A **value** and four **pure functions**.

The value is :class:`PlanFacts` — the facts a surface has about a plan,
gathered once and passed in. The functions are
:func:`sidebar_visible`, :func:`workflow_phase_is_terminal`,
:func:`scheduler_span` and :func:`detail_contract`. None of them reads
a database, a clock or the environment, so the three surfaces cannot
answer differently because they asked at different moments: they differ
only if the *facts* differ.

Two vocabularies, and they must not be mixed
=============================================

* the **phase** — the workflow's own answer, a word out of a closed
  vocabulary.  The phase classification (active / terminal) is
  ``plan_lifecycle``'s answer, and this module asks it rather than
  keeping a third table of its own;
* the **execution verdict** — the run's own answer: ``failed`` or
  ``stopped``, written on the execution row by whoever ran the plan.

A run that died leaves the phase behind wherever the workflow had
reached, so the two can contradict each other.  Which of them wins is
a decision, and each decision below says which one it is making.

Normalising the facts
=====================

The facts arrive from a database column, a query string and a card
renderer, and those three do not agree on capitalisation or on what is
there at all.  So:

* the **phase** is stripped, lower-cased and resolved through the
  historical spellings ``plan_lifecycle`` knows — the same treatment
  that module gives it, so the two halves of this module cannot classify
  the same word differently;
* the **execution verdict** and the **stop reason** are stripped, and a
  non-string is the empty word.  A verdict that is not a verdict is not
  a verdict: it says nothing, and it must not be compared as if it did.

The rules
=========

``sidebar_visible``
    Is this plan listed at all?

    1. A plan that was **put away** — ``archived`` or ``import_failed``
       — or that carries the archived flag, is hidden.  Unconditionally,
       and **before** the verification row is looked at: a verification
       loop does not resurrect a plan that is not in play.
    2. A plan that **carries a verification row** is judged by the
       workflow alone (:data:`WORKFLOW_TERMINAL_PHASES`).  Its run may
       well have died — that is exactly what the recovery scan writes —
       but the verification loop is a separate piece of work, and the
       panel has to be able to show it.
    3. Otherwise the phase decides: a phase that ends the plan for the
       listing (:data:`LISTING_TERMINAL_PHASES`) hides it.
    4. Otherwise the run's verdict decides: a run that failed or was
       stopped ends the plan — *unless* the run was **evicted**, in
       which case the plan gave way to another plan and is waiting for
       its next turn, so it stays.  The exception is narrow on purpose:
       it needs the phase to be ``queued``, the run to have been
       stopped rather than failed, and the reason to say ``evicted:``.

``scheduler_span``
    Which group of the scheduler page is this card drawn in?  ``None``
    means *no card at all* — a plan that is over and done, and is not
    one of the recently finished ones, is not drawn.  (The card read
    model used to have a group for every plan that was over, and a row
    that outlived its run could put a finished plan back into the
    working one.)

    A plan that **finished successfully and recently** is drawn in the
    **finished** group.  The operator has to be able to remember what
    just worked without digging through a log — that is the whole
    reason the scheduler page exists beside the plan list — and the
    operator is also the one who says when that memory is no longer
    needed: the page offers a button that clears the card, and a
    cleared plan does not come back.

    **A plan that did not finish successfully is drawn.**  A plan whose
    phase says it failed, was stopped, gave up its verification round
    or could not finish its post-processing is drawn in the **attention**
    group.  Such a plan is not in play any more — it will not run
    again by itself — but the operator is the one who has to deal with
    it, and a plan that vanishes the moment it dies is a plan nobody
    can act on.  The listing (the sidebar) still hides these plans:
    the scheduler page is where the operator looks for the work that
    needs a decision, and the sidebar is the list of work to do.

    **A plan whose verification round is over is drawn there too.**  A
    plan parked in the verification stage — the phase the stop path
    leaves behind, so that the round can be picked up again — is not
    working: its round is over, and nothing will start another one by
    itself.  The phase alone does not say so: ``verification`` is an
    **active** phase, because the round can be resumed.  So the round's
    own state is asked as well (the ``verification_running`` fact), and a
    plan in a verification phase whose round is **not** running is drawn
    in the attention group — beside the plans that failed, because that
    is what it is: work that stopped and that the operator has to
    decide about.

    **The repair half of the loop is the exception.**  A round that
    failed there is not the end of the plan: the loop goes back to work
    by itself, generates the repair tasks and hands the plan on to
    ``executing`` to run them — so the plan is working, and is drawn in
    the working group, even though its round is over.  The round's own
    status cannot tell the two apart (``failed`` and ``loop_stopped``
    are both terminal), so the **stopped** fact is asked as well: a loop
    that was stopped — by the operator, or because it gave up — will not
    carry on by itself, and that plan is drawn in the attention group
    like any other stopped round.

    A fact that is **not known** — no verification row, or a status
    nobody can read — changes nothing: the plan is grouped the way it
    was before the fact existed.

``workflow_phase_is_terminal``
    Does the **phase alone** end this plan?  This is the half of the
    listing's verdict that does not look at the run, and it is asked
    twice by the listing: once for the plan as it is, and once for the
    phase that is left after the runtime claim was refuted.  Both
    questions have to be answered with the same vocabulary, or the
    listing filters a plan out and then renders it.

``detail_contract``
    Which contract the detail page renders under: ``live`` while the
    plan is in play, ``history`` once it is not, and ``none`` when
    there is no plan to speak of.

    A plan that finished recently is drawn on the scheduler page and is
    still **not** in play, so it is rendered under the history
    contract — the card remembers work that is over, it does not watch
    it.  The detail endpoint answers the same way, because it does not
    know when the plan finished and must not answer differently from
    the panel.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

try:  # pragma: no cover - the two paths are the same module
    from plan_lifecycle import (
        ACTIVE_PHASES,
        TERMINAL_PHASES,
        LifecycleClass,
        is_active,
    )
    # The historical spellings live in a private table of
    # ``plan_lifecycle``.  They are read here rather than copied: a
    # second table of the same spellings is exactly the drift this
    # module exists to remove, and the table is the one place that
    # knows which words the workflow used to write.
    from plan_lifecycle import _PHASE_ALIASES as _LIFECYCLE_PHASE_ALIASES
except ImportError:  # pragma: no cover
    from backend.plan_lifecycle import (  # type: ignore
        ACTIVE_PHASES,
        TERMINAL_PHASES,
        LifecycleClass,
        is_active,
    )
    from backend.plan_lifecycle import (  # type: ignore
        _PHASE_ALIASES as _LIFECYCLE_PHASE_ALIASES,
    )


__all__ = [
    "ACTIVE_PHASES",
    "TERMINAL_PHASES",
    "LifecycleClass",
    "PlanFacts",
    "LISTING_TERMINAL_PHASES",
    "WORKFLOW_TERMINAL_PHASES",
    "TERMINAL_EXEC_STATUSES",
    "HIDDEN_PHASES",
    "EVICTED_STOP_REASON_PREFIX",
    "STOPPED_EXEC_STATUS",
    "SPAN_RUNNING",
    "SPAN_QUEUED",
    "SPAN_ATTENTION",
    "SPAN_FINISHED",
    "ATTENTION_PHASES",
    "VERIFICATION_STAGE_PHASES",
    "AUTO_REPAIR_PHASES",
    "FINISHED_PHASE",
    "FINISHED_WINDOW_SECONDS",
    "DETAIL_LIVE",
    "DETAIL_HISTORY",
    "DETAIL_NONE",
    "sidebar_visible",
    "workflow_phase_is_terminal",
    "scheduler_span",
    "detail_contract",
]


# ---------------------------------------------------------------------------
# The vocabularies
# ---------------------------------------------------------------------------

#: The phases that end a plan for the **listing**.
#:
#: This is the listing's own table, and it is deliberately *not* the
#: same set as :data:`plan_lifecycle.TERMINAL_PHASES`: a plan whose
#: verification failed is over for the listing (the round is done, and
#: the repair it schedules is a new plan's work) while the lifecycle
#: still counts it as active (repair work is still to come).  The two
#: answer two different questions, and a reader that asked one of them
#: and then acted on the other would be wrong.
#:
#: ``import_failed`` is **not** in this set: it is in
#: :data:`HIDDEN_PHASES`, which is stronger — it hides a plan that
#: carries a verification row too, and this set does not reach that far.
LISTING_TERMINAL_PHASES = frozenset({
    "completed",
    "failed",
    "stopped",
    "verification_passed",
    "verification_failed",
    "postprocess_failed",
    "archived",
})

#: The phases that end a plan's **workflow** — the plan's own answer, as
#: opposed to the run's answer (:data:`TERMINAL_EXEC_STATUSES`).
#:
#: A plan that carries a verification row is judged by this set alone.
#: ``failed`` / ``stopped`` are the words the *run* uses, and a run that
#: died says nothing about a verification loop that is still going.
WORKFLOW_TERMINAL_PHASES = frozenset({
    "completed",
    "verification_passed",
    "verification_failed",
})

#: The execution verdicts that end a plan even when the phase does not
#: say so.  A run that failed or was stopped is over, whatever the
#: phase says — and the phase is exactly what stays behind when a
#: process dies: the crash path persists the verdict on the execution
#: row and the routing row never catches up.
TERMINAL_EXEC_STATUSES = frozenset({"failed", "stopped"})

#: The phases that put a plan away.
#:
#: ``archived`` is the deliberate shelving of a plan ("keep it, never
#: run it again").  ``import_failed`` is the fast lane's refusal to
#: turn the material into a runnable plan at all.
#:
#: Both hide the plan **before** anything else is looked at, because a
#: plan that is not in play is not in play whatever else is recorded
#: about it.
HIDDEN_PHASES = frozenset({"archived", "import_failed"})

#: The prefix of the stop reason an eviction writes: ``evicted:<who>``
#: — the run was stopped because another plan needed the capacity, and
#: the victim was put back in the queue to wait for its next turn.
EVICTED_STOP_REASON_PREFIX = "evicted:"

#: The execution verdict an eviction writes: the run is over, the
#: executor process is gone, the plan itself is not.
STOPPED_EXEC_STATUS = "stopped"

#: The phase an evicted plan is put back into.
QUEUED_PHASE = "queued"

#: The phase that says the plan is doing the work right now.
EXECUTING_PHASE = "executing"

#: The scheduler groups a plan can be drawn in.  A plan that is over but
#: **not done** gets the attention group (:data:`SPAN_ATTENTION`), and a
#: plan that **finished successfully and recently** gets the finished
#: group (:data:`SPAN_FINISHED`).  A plan that is over, done and older
#: than the window gets no card at all (see :func:`scheduler_span`).
SPAN_RUNNING = "running"
SPAN_QUEUED = "queued"
SPAN_ATTENTION = "attention"
SPAN_FINISHED = "finished"

#: The phase that says the plan **finished successfully**.  It is the
#: one phase the finished group is about, and it is named here so that
#: the group and the phase cannot drift apart.
FINISHED_PHASE = "completed"

#: How long a finished plan stays on the scheduler page: thirty days.
#:
#: The window is counted from the plan's own completion time, and it is
#: **inclusive**: a plan that finished exactly thirty days ago is still
#: on the page, and one that finished a second later is not.
#:
#: The window is a property of the **contract**, not of the caller: the
#: control point is handed the moment it is asked at as a fact, and the
#: same facts answer the same question on every surface.
FINISHED_WINDOW_SECONDS = 30 * 24 * 60 * 60

#: The phases of a plan that **did not finish successfully** and that
#: the operator therefore has to deal with.
#:
#: ``failed`` and ``stopped`` are the run's own words: the run died or
#: was stopped.  ``verification_loop_stopped`` is the verification
#: round giving up, and ``postprocess_failed`` is the finishing stage
#: failing to finish — both are the workflow's own words for "this
#: plan is not done and will not finish itself".
#:
#: These are the phases the scheduler page draws in the **attention**
#: group.  The listing (the sidebar) still hides them — see
#: :func:`sidebar_visible` — because the sidebar is the list of work to
#: do, and the scheduler page is where the operator looks for the work
#: that needs a decision.
#:
#: ``completed`` is **not** in this set, and neither is
#: ``verification_passed``: those plans are over and done.  A
#: ``completed`` plan that finished recently is drawn in the **finished**
#: group instead (:data:`SPAN_FINISHED`) — it is not work that needs a
#: decision, it is work that just worked.  A ``verification_passed``
#: plan gets no card at all.
ATTENTION_PHASES = frozenset({
    "failed",
    "stopped",
    "verification_loop_stopped",
    "postprocess_failed",
})

#: The phases in which the plan's work **is** a verification round.
#:
#: These are the phases of the verification sub-machine: the round is
#: running, or it is over and the plan is waiting for the operator to
#: say what happens next.  ``verification`` is the phase the stop path
#: parks a plan in so that the round can be picked up again, and
#: ``verification_failed`` is the phase a failed round leaves behind.
#:
#: A plan in one of these phases is **not** working just because it is
#: in one of them — the round has to be running for that, and the round
#: says so itself (``verification_running``).  So the phase here is only
#: the *narrowing*: it says which plans the round's own state is asked
#: about.  A plan outside this set is grouped by its phase alone, and a
#: plan in it whose round is over is drawn in the attention group —
#: unless the plan is in the **repair** half of the loop, where the
#: loop carries on by itself (see :data:`AUTO_REPAIR_PHASES`).
#:
#: This set is deliberately **not** the same as the set of phases that
#: hold compute (:data:`plan_scheduler.facts.VERIFICATION_PHASES`): that
#: one answers "does this plan hold a slot", and it asks the phase
#: before the round's own state.  This one answers "is this plan in
#: the verification stage", which is a question about the workflow, and
#: it is asked of the phases of the workflow's own vocabulary.
VERIFICATION_STAGE_PHASES = frozenset({
    "verification",
    "verification_running",
    "verify_first_pass",
    "verify_recheck",
    "verification_failed",
    "verification_repairing",
})

#: The phases in which the verification loop **repairs on its own**.
#:
#: ``verification_repairing`` is the repair half of the verification
#: loop: once a round has been judged failed, the loop does not stop —
#: it goes back to work by itself, generating the repair tasks and
#: handing the plan on to ``executing`` to run them.  A plan in this
#: phase is therefore **in the middle of its next attempt**, not
#: waiting for the operator.
#:
#: The round's own status cannot say that: ``failed`` is a terminal
#: status, so for the whole length of the repair the round read as
#: over — and a plan the loop was still working on was drawn in the
#: attention group, red, for as long as the repair took.  The phase is
#: what says the loop is carrying on.
#:
#: ``verification_failed`` is deliberately **not** in this set.  It is
#: the phase a failed round leaves behind, it is listing-terminal (the
#: sidebar hides it), and it lives for the tick the verdict lands in —
#: so there is nothing in it that keeps running.
AUTO_REPAIR_PHASES = frozenset({
    "verification_repairing",
})

#: The contracts the detail page renders under.
DETAIL_LIVE = "live"
DETAIL_HISTORY = "history"
DETAIL_NONE = "none"


# ---------------------------------------------------------------------------
# The facts
# ---------------------------------------------------------------------------


def _text(value: Any) -> str:
    """Return ``value`` as a stripped word; a non-string is the empty word.

    The facts arrive from a database column that may hold anything.  A
    value that is not a string is not a word — comparing it as one
    would either raise or, worse, compare ``None`` against a set of
    words and answer a question nobody asked.
    """
    if not isinstance(value, str):
        return ""
    return value.strip()


def _canonical_phase(phase: Any) -> str:
    """Return the phase as the workflow spells it.

    Stripped and lower-cased first, then the historical spellings are
    resolved to the phase that replaced them — the same treatment
    ``plan_lifecycle`` gives the word, so a phase written before the
    v5 backfill is classified the same way by both halves of this
    module.
    """
    normalized = _text(phase).lower()
    if not normalized:
        return ""
    return _LIFECYCLE_PHASE_ALIASES.get(normalized, normalized)


@dataclass(frozen=True)
class PlanFacts:
    """What is known about one plan, for the visibility decisions.

    The facts are gathered once and passed in, so the answer does not
    depend on when it was asked.  Every field has a default: a plan
    nobody knows anything about is a plan nobody has a reason to show.

    ``phase``
        The routing phase — the workflow's own answer.
    ``has_verification``
        The plan carries a ``plan_verification`` row: it is in, or has
        been in, a verification loop.
    ``exec_status``
        The last execution's verdict (``failed`` / ``stopped`` / ...).
    ``stop_reason``
        Why that execution ended — the word that tells an *evicted* run
        (the plan is waiting) from a *stopped* one (the plan is over).
    ``archived_flag``
        The plan is filed away, whatever its phase says.
    ``has_execution``
        The plan holds an execution row — a side, whether or not the
        side is running.
    ``verification_running``
        Whether the plan's verification round is running **right now**:
        ``True`` when the round is in flight — the round's own status
        says so, and that status is the authority; ``False`` when the
        round is **over** (it reached a verdict); and ``None`` when
        nobody knows — no verification row, or a status that is neither
        of the two.  The three answers are three answers, and ``None``
        is the third one: a plan whose round nobody can read is grouped
        the way it was before this fact existed.

        The round's **age** is not an input.  The row's stamp is written
        when a verdict lands, not on every tick of a working round, so a
        long round leaves an old stamp behind while it is very much
        alive; judging the card by that stamp turned a working plan red
        in the middle of its round.  The stamp's freshness is still
        asked — by the capacity ledger, which has to be able to give a
        slot back — but that question is asked somewhere else, and a
        card is a picture of the work rather than of the resources.
    ``verification_stopped``
        Whether the plan's verification loop was **stopped** — the loop
        gave up on its own (``max_rounds_reached`` /
        ``same_failure_repeated`` / ``base_drift_conflicts`` …) or the
        operator stopped it by hand.  ``True`` says the loop will not
        carry on by itself: the work is over, and the operator is the
        one who has to say what happens next.  ``False`` says the round
        is not stopped — it is running, it reached a verdict that the
        loop is going to act on, or there is no verification row at
        all.  The default is ``False``: *nobody knows it was stopped* is
        read as *it was not stopped*, which is the answer that leaves
        the plan grouped the way it was before this fact existed.

        This is the fact that tells a **stopped** loop from a **failed**
        one.  Both are terminal statuses on the row, and both leave the
        phase behind them — but a failed round in the repair half of
        the loop is followed by the loop's own next attempt, while a
        stopped loop is not.
    ``completed_at``
        When the plan finished, in epoch seconds.  ``None`` means
        nobody knows: a plan whose completion time cannot be read is
        not a plan anybody can show as recently finished.
    ``cleared``
        The operator cleared this plan from the scheduler page.  A
        cleared plan is not drawn, and it does not come back.
    ``now``
        The moment the question is asked, in epoch seconds.  It is a
        fact like the others — this module reads no clock — so the
        surfaces still answer alike when they are handed alike facts.
    """

    phase: str = ""
    has_verification: bool = False
    exec_status: str = ""
    stop_reason: str = ""
    archived_flag: bool = False
    has_execution: bool = False
    verification_running: Optional[bool] = None
    verification_stopped: bool = False
    completed_at: Optional[float] = None
    cleared: bool = False
    now: Optional[float] = None

    def __post_init__(self) -> None:
        """Normalise the facts, once, so no reader has to.

        The dataclass is frozen — the facts of a plan do not change
        while a decision is being made — so the normalisation writes
        through ``object.__setattr__``.
        """
        object.__setattr__(self, "phase", _canonical_phase(self.phase))
        object.__setattr__(self, "exec_status", _text(self.exec_status))
        object.__setattr__(self, "stop_reason", _text(self.stop_reason))


# ---------------------------------------------------------------------------
# The decisions
# ---------------------------------------------------------------------------


def sidebar_visible(facts: PlanFacts) -> bool:
    """Is this plan listed in the sidebar and in the plan listing?

    The order of the rules is the answer, so it is spelled out here
    rather than left to the reader of the code:

    1. a plan that is **put away** — ``archived`` or ``import_failed``,
       or carrying the archived flag — is hidden.  This comes first,
       before the verification row is looked at, because a verification
       loop does not bring a plan that is not in play back into play;
    2. a plan that **carries a verification row** is judged by the
       workflow alone: it is listed unless its phase is one of
       :data:`WORKFLOW_TERMINAL_PHASES`.  Its run may well have died —
       that is what the recovery scan writes — but the verification loop
       is a separate piece of work and has to stay visible;
    3. otherwise the **phase** decides: a listing-terminal phase hides
       the plan;
    4. otherwise the **run's verdict** decides: a run that failed or was
       stopped ends the plan — unless the run was *evicted*, which
       means the plan gave way to another plan and is waiting for its
       next turn.
    """
    phase = facts.phase

    if phase in HIDDEN_PHASES or facts.archived_flag:
        return False

    if facts.has_verification:
        return phase not in WORKFLOW_TERMINAL_PHASES

    if phase in LISTING_TERMINAL_PHASES:
        return False

    if facts.exec_status not in TERMINAL_EXEC_STATUSES:
        return True

    # The one exception to the run's verdict, and it is deliberately
    # narrow: it needs the phase to be ``queued`` (a plan whose phase
    # is ``stopped`` — the requeue that failed — is over whatever the
    # reason says), the run to have been *stopped* rather than failed
    # (the crash path writes ``failed``, and a crashed run leaves no
    # plan to wait), and the reason to say ``evicted:`` (a run that was
    # stopped on purpose is over).
    if (
        phase == QUEUED_PHASE
        and facts.exec_status == STOPPED_EXEC_STATUS
        and facts.stop_reason.startswith(EVICTED_STOP_REASON_PREFIX)
    ):
        return True

    return False


def workflow_phase_is_terminal(
    phase: Optional[str],
    has_verification: bool = False,
) -> bool:
    """Does the **phase alone** end this plan?

    The listing asks two questions of a plan's phase, and both of them
    have to be answered with one vocabulary:

    * is the plan over, all told?  — that is :func:`sidebar_visible`, and
      it also reads the run's verdict;
    * is the **phase** over?  — that is this function, and it reads
      nothing else.  The listing asks it a second time after the runtime
      claim was refuted, because a plan that was claimed to be running
      and cannot be is a different plan than one that was never running.

    The answer follows :func:`sidebar_visible` for a plan whose only
    fact is its phase:

    1. a phase that puts the plan away — ``archived`` or
       ``import_failed`` — ends it, **before** the verification row is
       looked at.  A verification loop does not resurrect a plan that is
       not in play;
    2. a plan that carries a verification row is judged by the
       workflow alone (:data:`WORKFLOW_TERMINAL_PHASES`);
    3. otherwise the phase decides: a listing-terminal phase
       (:data:`LISTING_TERMINAL_PHASES`) ends the plan.

    ``phase`` is normalised the way every fact is: stripped, lower-cased
    and resolved through the historical spellings.  A phase that is not
    a string is the empty word, and the empty word ends nothing.
    """
    facts = PlanFacts(phase=phase, has_verification=bool(has_verification))
    return not sidebar_visible(facts)


def scheduler_span(facts: PlanFacts) -> Optional[str]:
    """Which group of the scheduler page is this card drawn in?

    ``None`` means **no card at all**.  The card read model used to
    have a third group for the plans that were over, and that group was
    a hole: a finished plan keeps its execution row, and a row that
    outlives its run put the card back into the working group.  A plan
    that is over and done — and old, and not cleared — now has no
    group: it is simply not drawn.  A plan that finished **recently**
    is drawn in the finished group instead; see
    :func:`_finished_span`.

    A plan that is in play is drawn in the working group when it holds
    a side (an execution row, a verification row) or when its phase
    says it is executing, and in the waiting group otherwise — a plan
    in ``ready`` is waiting for a start, and a plan that holds no side
    is waiting too.

    **A plan that did not finish successfully is drawn in the
    attention group.**  The order of the rules is the answer:

    1. a plan that is **put away** — carrying the archived flag — is
       not drawn at all: it is not in play whatever else is recorded
       about it;
    2. a plan whose phase says it **failed, was stopped, gave up its
       verification round or could not finish its post-processing**
       (:data:`ATTENTION_PHASES`) is drawn in the attention group.  It
       will not run again by itself, but the operator is the one who
       has to deal with it — and a plan that vanishes the moment it
       dies is a plan nobody can act on;
    3. a plan that **finished successfully** is drawn in the finished
       group — but only while it is recent enough and the operator has
       not cleared it (see :func:`_finished_span`);
    4. a plan **in the verification stage whose round is over** is
       drawn in the attention group as well.  The phase says the plan
       is in the verification stage; the round says whether it is still
       working, and a round that is over will not start another one by
       itself — the operator is the one who has to say what happens
       next.  A plan whose round nobody can read (``None``) is not
       moved by this rule;

       The one exception is the **repair** half of the loop
       (:data:`AUTO_REPAIR_PHASES`): a round that failed there is
       followed by the loop's own next attempt, so the plan is working
       even though its round is over.  A loop that was **stopped**
       (the ``verification_stopped`` fact) is not working, and is drawn
       in the attention group like any other stopped round;
    5. otherwise a plan that is not in play is not drawn;
    6. otherwise the working and the waiting groups answer as before.
    """
    if facts.archived_flag:
        return None

    if facts.phase in ATTENTION_PHASES:
        return SPAN_ATTENTION

    if facts.phase == FINISHED_PHASE:
        return _finished_span(facts)

    if (
        facts.phase in VERIFICATION_STAGE_PHASES
        and facts.verification_running is False
        and not (
            facts.phase in AUTO_REPAIR_PHASES
            and not facts.verification_stopped
        )
    ):
        return SPAN_ATTENTION

    if not is_active(facts.phase):
        return None

    if facts.has_execution or facts.has_verification or facts.phase == EXECUTING_PHASE:
        return SPAN_RUNNING

    return SPAN_QUEUED


def _finished_span(facts: PlanFacts) -> Optional[str]:
    """Return the group a recently finished plan is drawn in, or ``None``.

    The order of the rules is the answer:

    1. a plan the operator **cleared** is not drawn: the clear is the
       operator's own word, it is one way, and it does not come back;
    2. a plan whose **completion time nobody knows** is not drawn — a
       plan that finished long ago is the one this group must not dig
       out, and a time nobody knows cannot be shown to be recent;
    3. a plan that finished **longer ago** than the window is not
       drawn.

    The window is measured against the moment the caller handed in, so
    the answer is the same on every surface and the same facts always
    answer the same question.
    """
    if facts.cleared:
        return None

    if facts.completed_at is None or facts.now is None:
        return None

    if facts.now - facts.completed_at > FINISHED_WINDOW_SECONDS:
        return None

    return SPAN_FINISHED


def detail_contract(facts: PlanFacts) -> str:
    """Which contract the detail page renders this plan under.

    ``live`` while the plan is in play, ``history`` once it is not, and
    ``none`` when there is no plan to speak of — an empty phase means
    there was nothing to read, not that there is a plan to remember.

    The contract follows the span, rather than being decided again
    here: the detail page and the scheduler page must not disagree
    about whether a plan is still in play.  A plan in the attention
    group is drawn on the scheduler page, so it is drawn under the
    live contract too — a card the operator can open has to open onto
    something.

    The **finished** group is the one that is drawn and is still not
    in play: the plan is over, and a card that remembers finished work
    is not a live view of it.  So it is rendered under the history
    contract — which is what the detail endpoint already answers for a
    completed plan, because that endpoint cannot know when the plan
    finished and must not answer differently from the panel.
    """
    if not facts.phase:
        return DETAIL_NONE

    span = scheduler_span(facts)
    if span in (SPAN_RUNNING, SPAN_QUEUED, SPAN_ATTENTION):
        return DETAIL_LIVE

    return DETAIL_HISTORY
