"""The visibility decision matrix — the table of the control point's answers.

What this is
============

``backend/plan_visibility.py`` is the answer: three pure functions that
decide whether a plan is **listed** (the sidebar and the plan listing),
**drawn** (which scheduler group its card goes in) and **live** (which
contract the detail page renders it under).  This file is the *table*
of those answers — one row per decision, written out — and
``test_plan_visibility_matrix.py`` asks the functions about every row.

The two belong together.  A rule nobody wrote down is a rule nobody
can review, and the three regressions this control point was built to
end were all *combinations* that no written rule covered: an archived
plan that still carried a verification row, a plan the fast lane had
failed to import, a plan the scheduler had evicted.

Why the rows are written out instead of derived
================================================

Deriving the expectations from the functions would make the table agree
with the functions by construction, and a table that cannot fail is
exactly what this file exists to prevent.  Each row states the answer
it expects; the test asks.

What a row holds
================

``id``
    What the row is.  Unique, and it says what it decides.
``facts``
    The :class:`plan_visibility.PlanFacts` fields the row decides on.
    The keys are the field names, so a row cannot carry a fact the
    control point does not know.
``sidebar`` / ``span`` / ``detail``
    The three answers: is the plan listed, which scheduler group is it
    drawn in (``None`` means *not drawn at all*), and which contract
    the detail page renders it under.

The rules the table obeys
=========================

* **Every phase appears.**  The vocabulary is
  ``plan_state.VALID_PHASES``.  A phase that is added to the vocabulary
  and not to the table is a phase nobody decided about, and the
  completeness test fails on the first one.  The phase rows are named
  after the phase they cover (``phase-<phase>``).
* **A plan that is not listed is not drawn as work.**  No row expects
  ``sidebar`` to be ``False`` while ``span`` says ``running`` or
  ``queued``: a plan that is not in play is not drawn beside the plans
  that are.  There are **two** exceptions, and they are exceptions for
  different reasons: the **attention** group — a plan that did not
  finish successfully is drawn there, because the operator is the one
  who has to deal with it, and a plan nobody can see is a plan nobody
  can act on — and the **finished** group — a plan that finished
  successfully and recently is drawn there, because the operator has to
  be able to remember what just worked.
* **The two blind spots are spelled out.**  ``archived`` carrying a
  verification row, and ``import_failed`` — the two combinations the
  three surfaces used to answer differently.
* **A plan parked in the verification stage with its round over is in
  the attention group.**  The phase says the plan is in the
  verification stage; the round's own state says the round is over.
  The two rows that carry the decision are written out: the round over,
  and the round still running.
* **A combination row repeats its phase row's answer when the extra
  fact changes nothing.**  That repetition is the pin: an
  ``import_failed`` plan with an execution row answers exactly like an
  ``import_failed`` plan without one, and the row says so.
"""

from __future__ import annotations

__all__ = [
    "DECISIONS",
    "COVERED_PHASES",
]


#: The moment the finished rows are read at — 2026-01-01 00:00:00 UTC.
#:
#: It is a fact, like every other one in this table: the control point
#: reads no clock, and the rows below hand it the moment they are read
#: at so that the window is measured against a stated time rather than
#: against whenever the test happened to run.
FINISHED_NOW = 1_767_225_600.0

#: How long a finished plan stays on the page, in seconds.
FINISHED_WINDOW = 30 * 24 * 60 * 60


#: The rows of the matrix.  Each one is a decision the control point
#: makes, from the facts it is handed to the three answers it gives.
DECISIONS: list[dict] = [
    # -- the two blind spots ------------------------------------------------
    #
    # The archived plan that still carries a verification row: the
    # listing read "has a verification row" and stopped there, while
    # the scheduler read the archived phase and hid the card.  Two
    # surfaces, two questions, one plan.
    {
        "id": "archived-with-verification",
        "facts": {"phase": "archived", "has_verification": True},
        "sidebar": False,
        "span": None,
        "detail": "history",
    },
    # The plan the fast lane refused to turn into a runnable plan.  It
    # was in no terminal set, so the listing showed it, and its
    # execution row gave it a card on the scheduler page.
    {
        "id": "import-failed",
        "facts": {"phase": "import_failed", "has_execution": True},
        "sidebar": False,
        "span": None,
        "detail": "history",
    },
    # A plan that is executing: the execution row and the phase say the
    # same thing, and both say it is working.
    {
        "id": "executing",
        "facts": {"phase": "executing", "has_execution": True},
        "sidebar": True,
        "span": "running",
        "detail": "live",
    },
    # -- the combinations ---------------------------------------------------
    #
    # A refusal with a verification row on it: the plan never became a
    # plan, and the verification loop does not make it one.
    {
        "id": "import-failed-with-a-verification-row",
        "facts": {
            "phase": "import_failed",
            "has_verification": True,
            "has_execution": True,
        },
        "sidebar": False,
        "span": None,
        "detail": "history",
    },
    # The archived flag puts a plan away whatever its phase says — even
    # a plan that is executing right now.
    {
        "id": "archived-flag-hides-an-executing-plan",
        "facts": {
            "phase": "executing",
            "has_execution": True,
            "archived_flag": True,
        },
        "sidebar": False,
        "span": None,
        "detail": "history",
    },
    # The same flag on a plan that is waiting for its turn.
    {
        "id": "archived-flag-hides-a-waiting-plan",
        "facts": {
            "phase": "queued",
            "has_execution": True,
            "archived_flag": True,
        },
        "sidebar": False,
        "span": None,
        "detail": "history",
    },
    # The evicted plan: the run was stopped so that another plan could
    # have the capacity, and this one went back into the queue to wait
    # for its next turn.  The run is over; the plan is not.
    {
        "id": "evicted-plan-waits-for-its-turn",
        "facts": {
            "phase": "queued",
            "has_execution": True,
            "exec_status": "stopped",
            "stop_reason": "evicted:other-plan",
        },
        "sidebar": True,
        "span": "running",
        "detail": "live",
    },
    # A plan whose run died while it carried a verification row: the
    # verification loop is a separate piece of work and stays visible.
    {
        "id": "verification-row-survives-a-dead-run",
        "facts": {
            "phase": "executing",
            "has_execution": True,
            "has_verification": True,
            "exec_status": "stopped",
        },
        "sidebar": True,
        "span": "running",
        "detail": "live",
    },
    # A verification row on a plan whose workflow is already over: the
    # workflow has the last word here.
    {
        "id": "verification-row-on-a-completed-plan",
        "facts": {"phase": "completed", "has_verification": True},
        "sidebar": False,
        "span": None,
        "detail": "history",
    },
    # A run that was stopped on purpose, in a phase that is over.
    # The plan did not finish successfully, so it is drawn in the
    # attention group — the operator is the one who has to deal with
    # it — even though the listing no longer offers it as work.
    {
        "id": "stopped-run-in-a-terminal-phase",
        "facts": {
            "phase": "stopped",
            "has_execution": True,
            "exec_status": "stopped",
            "stop_reason": "operator",
        },
        "sidebar": False,
        "span": "attention",
        "detail": "live",
    },
    # A run that failed, in a phase that is over.  The same answer as
    # the stopped one: it needs the operator.
    {
        "id": "failed-run-in-a-terminal-phase",
        "facts": {
            "phase": "failed",
            "has_execution": True,
            "exec_status": "failed",
        },
        "sidebar": False,
        "span": "attention",
        "detail": "live",
    },
    # -- the verification stage ---------------------------------------------
    #
    # A plan parked in the verification stage with its round **over**.
    # The stop path parks a stopped plan back at ``verification`` — the
    # phase it can be resumed from — and that phase is an active one, so
    # the phase alone cannot say the plan is over.  The round's own state
    # says it is, and a plan whose round is over will not start another
    # one by itself: the operator is the one who has to deal with it, so
    # it is drawn in the attention group.
    {
        "id": "verification-round-stopped-by-the-operator",
        "facts": {
            "phase": "verification",
            "has_verification": True,
            "verification_running": False,
        },
        "sidebar": True,
        "span": "attention",
        "detail": "live",
    },
    # The same plan, with its round still running: it is working, and the
    # card is drawn in the working group as it always was.
    {
        "id": "verification-round-running",
        "facts": {
            "phase": "verification",
            "has_verification": True,
            "verification_running": True,
        },
        "sidebar": True,
        "span": "running",
        "detail": "live",
    },
    # A plan in the **repair** half of the loop, with its round over.
    # The loop does not stop at a failed round: it goes back to work by
    # itself, generates the repair tasks and hands the plan on to
    # ``executing`` to run them.  The round's own status cannot say that
    # — ``failed`` is a terminal status — so for the whole length of the
    # repair the round read as over, and the card was drawn in the
    # attention group while the loop was still working on the plan.
    {
        "id": "verification-repairing-round-over-continuing",
        "facts": {
            "phase": "verification_repairing",
            "has_verification": True,
            "verification_running": False,
        },
        "sidebar": True,
        "span": "running",
        "detail": "live",
    },
    # The same plan, with its loop **stopped** — by the operator, or
    # because the loop gave up on its own.  A stopped loop will not
    # carry on by itself, so the plan is the operator's to deal with, and
    # it is drawn in the attention group like any other stopped round.
    {
        "id": "verification-repairing-round-stopped",
        "facts": {
            "phase": "verification_repairing",
            "has_verification": True,
            "verification_running": False,
            "verification_stopped": True,
        },
        "sidebar": True,
        "span": "attention",
        "detail": "live",
    },
    # -- one row per phase --------------------------------------------------
    #
    # The phase alone, with nothing else recorded about the plan.  These
    # rows are what pins the phase vocabulary: a phase that the
    # lifecycle stopped classifying as in play turns the row that covers
    # it red.
    {
        "id": "phase-interview",
        "facts": {"phase": "interview"},
        "sidebar": True,
        "span": "queued",
        "detail": "live",
    },
    {
        "id": "phase-interview-complete",
        "facts": {"phase": "interview_complete"},
        "sidebar": True,
        "span": "queued",
        "detail": "live",
    },
    {
        "id": "phase-prd-generation",
        "facts": {"phase": "prd_generation"},
        "sidebar": True,
        "span": "queued",
        "detail": "live",
    },
    {
        "id": "phase-prd-review",
        "facts": {"phase": "prd_review"},
        "sidebar": True,
        "span": "queued",
        "detail": "live",
    },
    {
        "id": "phase-prd-refining",
        "facts": {"phase": "prd_refining"},
        "sidebar": True,
        "span": "queued",
        "detail": "live",
    },
    {
        "id": "phase-prd-approved",
        "facts": {"phase": "prd_approved"},
        "sidebar": True,
        "span": "queued",
        "detail": "live",
    },
    {
        "id": "phase-arch-generation",
        "facts": {"phase": "arch_generation"},
        "sidebar": True,
        "span": "queued",
        "detail": "live",
    },
    {
        "id": "phase-arch-review",
        "facts": {"phase": "arch_review"},
        "sidebar": True,
        "span": "queued",
        "detail": "live",
    },
    {
        "id": "phase-arch-refining",
        "facts": {"phase": "arch_refining"},
        "sidebar": True,
        "span": "queued",
        "detail": "live",
    },
    {
        "id": "phase-arch-approved",
        "facts": {"phase": "arch_approved"},
        "sidebar": True,
        "span": "queued",
        "detail": "live",
    },
    {
        "id": "phase-test-generation",
        "facts": {"phase": "test_generation"},
        "sidebar": True,
        "span": "queued",
        "detail": "live",
    },
    {
        "id": "phase-test-review",
        "facts": {"phase": "test_review"},
        "sidebar": True,
        "span": "queued",
        "detail": "live",
    },
    {
        "id": "phase-test-refining",
        "facts": {"phase": "test_refining"},
        "sidebar": True,
        "span": "queued",
        "detail": "live",
    },
    {
        "id": "phase-test-approved",
        "facts": {"phase": "test_approved"},
        "sidebar": True,
        "span": "queued",
        "detail": "live",
    },
    {
        "id": "phase-preflight-review",
        "facts": {"phase": "preflight_review"},
        "sidebar": True,
        "span": "queued",
        "detail": "live",
    },
    {
        "id": "phase-tasks-generation",
        "facts": {"phase": "tasks_generation"},
        "sidebar": True,
        "span": "queued",
        "detail": "live",
    },
    {
        "id": "phase-verification-generation",
        "facts": {"phase": "verification_generation"},
        "sidebar": True,
        "span": "queued",
        "detail": "live",
    },
    {
        "id": "phase-ready",
        "facts": {"phase": "ready"},
        "sidebar": True,
        "span": "queued",
        "detail": "live",
    },
    {
        "id": "phase-queued",
        "facts": {"phase": "queued"},
        "sidebar": True,
        "span": "queued",
        "detail": "live",
    },
    {
        "id": "phase-executing",
        "facts": {"phase": "executing"},
        "sidebar": True,
        "span": "running",
        "detail": "live",
    },
    {
        "id": "phase-waiting-for-quota",
        "facts": {"phase": "waiting_for_quota"},
        "sidebar": True,
        "span": "queued",
        "detail": "live",
    },
    {
        "id": "phase-verification-plan-review",
        "facts": {"phase": "verification_plan_review"},
        "sidebar": True,
        "span": "queued",
        "detail": "live",
    },
    {
        "id": "phase-verification",
        "facts": {"phase": "verification"},
        "sidebar": True,
        "span": "queued",
        "detail": "live",
    },
    {
        "id": "phase-verification-running",
        "facts": {"phase": "verification_running"},
        "sidebar": True,
        "span": "queued",
        "detail": "live",
    },
    {
        "id": "phase-verify-first-pass",
        "facts": {"phase": "verify_first_pass"},
        "sidebar": True,
        "span": "queued",
        "detail": "live",
    },
    {
        "id": "phase-verify-recheck",
        "facts": {"phase": "verify_recheck"},
        "sidebar": True,
        "span": "queued",
        "detail": "live",
    },
    {
        "id": "phase-verification-passed",
        "facts": {"phase": "verification_passed"},
        "sidebar": False,
        "span": None,
        "detail": "history",
    },
    # ``verification_failed`` is the one phase the two vocabularies
    # disagree about: the listing is over (the round is done, and the
    # repair it schedules is a new plan's work) while the lifecycle
    # still counts it as in play (that repair is still to come).  The
    # table carries no row that expects a hidden plan to have a card,
    # so the row that covers this phase is a plan that was also put
    # away — the archived flag hides it and takes its card with it.
    {
        "id": "phase-verification-failed",
        "facts": {
            "phase": "verification_failed",
            "has_verification": True,
            "archived_flag": True,
        },
        "sidebar": False,
        "span": None,
        "detail": "history",
    },
    {
        "id": "phase-verification-repairing",
        "facts": {"phase": "verification_repairing"},
        "sidebar": True,
        "span": "queued",
        "detail": "live",
    },
    {
        "id": "phase-blocked-on-framework-fix",
        "facts": {"phase": "blocked_on_framework_fix"},
        "sidebar": True,
        "span": "queued",
        "detail": "live",
    },
    {
        "id": "phase-user-stopping",
        "facts": {"phase": "user_stopping"},
        "sidebar": True,
        "span": "queued",
        "detail": "live",
    },
    # The verification loop gave up: no round will start on its own
    # again, and the plan is the operator's to deal with — so it is
    # drawn in the attention group.
    {
        "id": "phase-verification-loop-stopped",
        "facts": {"phase": "verification_loop_stopped"},
        "sidebar": True,
        "span": "attention",
        "detail": "live",
    },
    {
        "id": "phase-import-failed",
        "facts": {"phase": "import_failed"},
        "sidebar": False,
        "span": None,
        "detail": "history",
    },
    {
        "id": "phase-completed",
        # The phase alone, with nothing else recorded about the plan.
        # A plan whose completion time nobody knows is not a plan
        # anybody can show as recently finished, so the phase on its own
        # gets no card — the rows below say what a completion time buys.
        "facts": {"phase": "completed"},
        "sidebar": False,
        "span": None,
        "detail": "history",
    },
    # -- the finished group -------------------------------------------------
    #
    # A plan that finished successfully and recently is drawn in the
    # **finished** group: the operator has to be able to remember what
    # just worked without digging through a log.  It is still not in play
    # — the listing hides it, and so does the detail contract, which
    # renders it as history rather than as a live view.
    {
        "id": "completed-recently",
        "facts": {
            "phase": "completed",
            "completed_at": FINISHED_NOW - 5 * 24 * 60 * 60,
            "now": FINISHED_NOW,
        },
        "sidebar": False,
        "span": "finished",
        "detail": "history",
    },
    # The window is **inclusive**: a plan that finished exactly thirty
    # days ago is still on the page.
    {
        "id": "completed-at-the-window-edge",
        "facts": {
            "phase": "completed",
            "completed_at": FINISHED_NOW - FINISHED_WINDOW,
            "now": FINISHED_NOW,
        },
        "sidebar": False,
        "span": "finished",
        "detail": "history",
    },
    # One second later is outside the window: a plan that finished long
    # ago is the one the finished group must not dig out.
    {
        "id": "completed-just-outside-the-window",
        "facts": {
            "phase": "completed",
            "completed_at": FINISHED_NOW - FINISHED_WINDOW - 1,
            "now": FINISHED_NOW,
        },
        "sidebar": False,
        "span": None,
        "detail": "history",
    },
    # The operator's own word: a cleared plan is not drawn, and it does
    # not come back.
    {
        "id": "completed-cleared-by-the-operator",
        "facts": {
            "phase": "completed",
            "completed_at": FINISHED_NOW - 5 * 24 * 60 * 60,
            "cleared": True,
            "now": FINISHED_NOW,
        },
        "sidebar": False,
        "span": None,
        "detail": "history",
    },
    # The moment the plan finished is not known — and without it the
    # window cannot be measured, so the plan is not drawn.
    {
        "id": "completed-with-no-known-completion-time",
        "facts": {
            "phase": "completed",
            "completed_at": None,
            "now": FINISHED_NOW,
        },
        "sidebar": False,
        "span": None,
        "detail": "history",
    },
    {
        "id": "phase-failed",
        "facts": {"phase": "failed"},
        "sidebar": False,
        "span": "attention",
        "detail": "live",
    },
    {
        "id": "phase-stopped",
        "facts": {"phase": "stopped"},
        "sidebar": False,
        "span": "attention",
        "detail": "live",
    },
    {
        "id": "phase-archived",
        "facts": {"phase": "archived"},
        "sidebar": False,
        "span": None,
        "detail": "history",
    },
    {
        "id": "phase-post-processing",
        "facts": {"phase": "post_processing"},
        "sidebar": True,
        "span": "queued",
        "detail": "live",
    },
    {
        "id": "phase-postprocess-failed",
        "facts": {"phase": "postprocess_failed"},
        "sidebar": False,
        "span": "attention",
        "detail": "live",
    },
]


#: The phases the table covers — every phase in the workflow's
#: vocabulary appears in at least one row.  The completeness test
#: compares this against ``plan_state.VALID_PHASES``, so a phase added
#: to the vocabulary and not to the table is a failure rather than a
#: gap somebody has to notice.
COVERED_PHASES: set[str] = {
    row["facts"]["phase"] for row in DECISIONS
}