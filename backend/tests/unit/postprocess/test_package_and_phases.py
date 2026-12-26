"""The ``postprocess`` package skeleton and the two phases it registers.

What this file witnesses
------------------------
This is the entry task of the optional post-processing (收尾) stage.  It
does three things and nothing else:

1. it proves the ``postprocess`` package is importable as a **namespace
   package** — there is deliberately no ``__init__.py``;
2. it proves the two new phase names are constants the rest of the
   subsystem imports instead of re-spelling the strings;
3. it proves the phase vocabulary grew by exactly those two names and by
   nothing else — the pre-existing members keep their relative order.

Why the vocabulary check is a *snapshot*
----------------------------------------
"the new set contains the old set" is only checkable if the old set is
written down somewhere.  Deriving it from the live list would make the
assertion vacuous (a list trivially contains itself), so the
pre-existing vocabulary is spelled out member by member in
:data:`PHASES_BEFORE`.  A phase that disappears, a phase that moves, or a
third phase that sneaks in all fail here.

The plan-level stopping phase (``user_stopping``, introduced by the stop
contract) is inserted **between** two pre-existing phases, so "the old
vocabulary sits at the head of the live one" stopped being true.  What
is true — and what this file now pins — is that the old vocabulary is an
**ordered subsequence** of the live one, and that the live vocabulary is
the old one plus exactly the five names in :data:`PHASES_AFTER`.

The framework-fix lane's own phase (``blocked_on_framework_fix``,
2026-11-25) is the fourth one: a plan whose work is all blocked by a
framework defect stops and waits for the repair to land, and that wait
is a phase like any other — not a terminal one, and not a failure.

The transition case pins the **entry** into the new phase.  The approved
architecture extends the phase model with::

    verification_passed --(explicit override)--> post_processing → completed
                                                    ↘ postprocess_failed

so a plan whose verification round passed can enter the finishing stage.
That entry is an **explicit override**, not an edge.  The MAIN table
(``PHASE_TRANSITIONS``) must not give ``verification_passed`` any outgoing
edge (C3), and the verification sub-table's ``verification_passed`` row is
a frozen security boundary (a passing verdict may not be laundered
onwards by a stray retry).  A passing verdict is not a workflow step that
may legally be walked forward: the finishing stage is entered by
``force_set_phase`` — a deliberate, named override — which is exactly
what the production entry points do (try the legal move, and override
when there is none).

The unknown-phase case is the other half of the same contract: widening
the vocabulary must not widen what the state machine *accepts*.
"""

from __future__ import annotations

import pytest

from plan_state import VALID_PHASES, PlanState
from postprocess.state import (
    PHASE_ADDITIONS,
    POSTPROCESS_FAILED,
    POST_PROCESSING,
)


#: The phase vocabulary as it stood **before** this task registered the two
#: post-processing phases.  Written out member by member on purpose: a
#: snapshot computed from the live list cannot witness that the list did
#: not move.
PHASES_BEFORE = [
    "interview",
    "interview_complete",
    "prd_generation",
    "prd_review",
    "prd_refining",
    "prd_approved",
    "arch_generation",
    "arch_review",
    "arch_refining",
    "arch_approved",
    "test_generation",
    "test_review",
    "test_refining",
    "test_approved",
    "preflight_review",
    "tasks_generation",
    "ready",
    "queued",
    "executing",
    "waiting_for_quota",
    "verification_plan_review",
    "verification",
    "verification_running",
    "verify_first_pass",
    "verify_recheck",
    "verification_passed",
    "verification_failed",
    "verification_repairing",
    "verification_loop_stopped",
    "import_failed",
    "completed",
    "failed",
    "stopped",
    "archived",
]


def test_phase_constants_exist():
    """The two phase names are importable constants, spelled exactly."""
    assert POST_PROCESSING == "post_processing"
    assert POSTPROCESS_FAILED == "postprocess_failed"
    assert set(PHASE_ADDITIONS) == {POST_PROCESSING, POSTPROCESS_FAILED}


#: The phases that joined the vocabulary **after** this task's two
#: post-processing phases were registered.  ``user_stopping`` is the
#: plan-level stopping phase the stop contract introduced: a stop is a
#: process with an order, and the phase that says "a stop is in progress"
#: is part of the vocabulary like any other.
#:
#: ``blocked_on_framework_fix`` is the framework-fix lane's own phase
#: (2026-11-25): a plan whose every remaining item is blocked by a
#: framework defect gives up its execution / verification slot and waits
#: for the repair to land.  It is a phase and not a failure — being
#: blocked is not having done the work badly — so it neither writes a
#: failure verdict nor spends a retry, and it is not terminal: the plan
#: goes back to ``queued`` once the repair is released.
#:
#: ``verification_generation`` is the dev branch's own phase (2026-12-26):
#: once the machine verification plan (``verification_plan.json``) is
#: written, a dev-branch plan that was still sitting in
#: ``tasks_generation`` moves to it.  It is a **creation** phase — the
#: task list and the machine verification plan both exist by then, but
#: nothing has been executed yet.
#:
#: The five names are the phases that joined the vocabulary after this
#: task's two post-processing phases were registered; every one of them
#: is a member of the live ``VALID_PHASES``.
PHASES_AFTER = (
    "post_processing",
    "postprocess_failed",
    "blocked_on_framework_fix",
    "user_stopping",
    "verification_generation",
)


def test_new_phases_are_additive():
    """The vocabulary grew by exactly five names and kept the old order.

    The old invariant — "the pre-existing phases sit at the head of the
    vocabulary, in order" — died with the plan-level stopping phase:
    ``user_stopping`` was inserted **between** two pre-existing phases
    (before ``verification_loop_stopped``), so the head-of-the-vocabulary
    assertion is no longer true and is not the guarantee any more.

    The guarantee that survives is the stronger one: the pre-existing
    vocabulary is an **ordered subsequence** of the live one — every old
    phase survives, and the old phases keep their relative order, no
    matter what was inserted between them.
    """
    assert set(PHASES_BEFORE) <= set(VALID_PHASES), (
        f"the pre-existing phases must survive; missing: "
        f"{sorted(set(PHASES_BEFORE) - set(VALID_PHASES))}"
    )
    kept_in_order = [p for p in VALID_PHASES if p in set(PHASES_BEFORE)]
    assert kept_in_order == PHASES_BEFORE, (
        "the pre-existing phases must keep their relative order; got "
        f"{kept_in_order}"
    )
    assert len(VALID_PHASES) == len(PHASES_BEFORE) + len(PHASES_AFTER), (
        f"expected exactly {len(PHASES_AFTER)} new phases; got "
        f"{sorted(set(VALID_PHASES) - set(PHASES_BEFORE))}"
    )
    assert set(VALID_PHASES) == set(PHASES_BEFORE) | set(PHASES_AFTER), (
        f"unexpected vocabulary: {sorted(set(VALID_PHASES) - set(PHASES_BEFORE))}"
    )
    # The post-processing phases are still exactly this task's two.
    assert set(PHASE_ADDITIONS) <= set(PHASES_AFTER)


def test_entering_the_finishing_stage_is_an_explicit_override(
    sample_plan_factory,
):
    """Entering the finishing stage is an override — there is no edge for it.

    ``verification_passed`` has no outgoing edge in either transition
    table: the MAIN table must not give it one (C3), and the verification
    sub-table's row is the frozen security boundary.  So the declared
    move is refused and the plan does not move; the finishing stage is
    entered by ``force_set_phase``, which is what the production entry
    points fall back to.
    """
    plan_dir = sample_plan_factory(
        plan_id="postprocess-entry", phase="verification_passed"
    )
    ps = PlanState(plan_dir)

    with pytest.raises(ValueError, match="Illegal transition"):
        ps.transition_to(POST_PROCESSING)

    assert ps.get_current_phase() == "verification_passed", (
        "a refused transition must not move the plan"
    )

    ps.force_set_phase(POST_PROCESSING)

    assert ps.get_current_phase() == POST_PROCESSING, (
        f"expected the plan to sit in {POST_PROCESSING!r}, got "
        f"{ps.get_current_phase()!r}"
    )


def test_unknown_phase_still_rejected(sample_plan_factory):
    """Widening the vocabulary must not widen what the machine accepts."""
    plan_dir = sample_plan_factory(
        plan_id="postprocess-unknown", phase="verification_passed"
    )
    ps = PlanState(plan_dir)

    with pytest.raises(ValueError, match="Invalid phase"):
        ps.transition_to("bogus")

    assert ps.get_current_phase() == "verification_passed", (
        "a rejected transition must not move the plan"
    )
