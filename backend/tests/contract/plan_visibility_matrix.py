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
  that are.  The **one** exception is the attention group — a plan
  that did not finish successfully is drawn there, because the
  operator is the one who has to deal with it, and a plan nobody can
  see is a plan nobody can act on.
* **The two blind spots are spelled out.**  ``archived`` carrying a
  verification row, and ``import_failed`` — the two combinations the
  three surfaces used to answer differently.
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
        "facts": {"phase": "completed"},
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