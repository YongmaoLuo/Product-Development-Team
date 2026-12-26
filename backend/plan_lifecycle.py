"""Plan lifecycle — the single truth for "is this plan still in play?".

Why this module exists
======================

"Is this plan still active?" used to be answered in several places at
once, each with its own list of phase words, and the lists had drifted
apart:

* the scheduler's card read model called a plan *running* when its
  phase was in a set holding ``executing`` and the verification phases,
  and let every other phase fall through to *waiting* — so a plan whose
  verification failed (repair work still expected) was drawn in the
  same group as a plan that had completed (work over);
* the card renderer and the operator API each kept their own list of
  "finished" phases, and the two lists did not agree with each other
  about ``failed`` and ``verification_failed``;
* the frontend kept a third table and decided for itself which phases
  were worth showing.

The two lists disagreed in ways that were each defensible alone and
wrong together: one counted a plan as finished while a repair round was
still draining, the other counted a plan as unfinished after its
verification had passed. A reader that asked two of them got two
answers, and there was no way to tell which one was right.

This module is the answer, and it is one answer: a phase is either
**active** (something may still happen to the plan without an operator
starting it) or **terminal** (the plan is over). Every reader —
scheduler read model, card renderer, operator API — asks here.

The conservative direction
--------------------------

An unknown phase is classified **terminal**, and the classification
logs a warning. The direction is chosen by what a mistake costs: a
plan wrongly called active shows up in the scheduler's working group
and in every review queue filtered on this class, and it asks an
operator to look at a plan that ended a week ago. A plan wrongly
called terminal merely disappears from that list. So a word nobody
recognised is treated as "over" until someone says otherwise — and the
warning is the reminder to say otherwise.

The vocabulary
--------------

The phase vocabulary is :data:`plan_state.VALID_PHASES` — the state
machine owns the words, this module owns what they mean. Every phase in
that list is named in exactly one of the two sets below, and both sets
are written out literally rather than derived: deriving the active set
by subtracting the terminal set from the valid set would hand every
newly added phase a class for free, which is exactly the silence this
module exists to end. A phase added to the workflow without a mapping
here fails ``test_phase_vocabulary_exhaustive`` instead of quietly
inheriting a class.

Terminal means "over on its own"
-------------------------------

A terminal phase is one that will not move again **unless a person
moves it**. ``failed`` and ``stopped`` plans can still be re-queued by
an operator; that does not make them active. What "terminal" rules out
is the plan progressing by itself — which is exactly what a reader of
a phase needs to know.

Two phases in this set are worth naming, because the reused
implementation this module replaces did not classify them at all:

``archived``
    "We put this away, do not run it again" — the opposite of active.

``import_failed``
    The fast lane refused the material, so the plan will never become
    runnable by itself. It stays visible to the operator (which is why
    it has a phase of its own), but nothing moves it.

Its sibling ``verification_failed`` is deliberately **not** terminal:
a failed verification round schedules repair work, which is work still
to come. ``post_processing`` is active for the same reason — the
optional tail is still running — while ``postprocess_failed`` is
terminal because that tail is over.

Relation to ``plan_state.TERMINAL_PHASES``
------------------------------------------

``plan_state`` has a table of the same name and it answers a different
question: it marks the phases after which the phase history may record
an ``execution`` entry. This module answers "is the plan still in
play?". The two tables are not required to agree, and where they differ
it is because they were asked different things.
"""

from __future__ import annotations

import logging
from enum import Enum
from typing import Optional

from plan_state import VALID_PHASES

logger = logging.getLogger(__name__)

__all__ = [
    "LifecycleClass",
    "ACTIVE_PHASES",
    "TERMINAL_PHASES",
    "classify",
    "is_active",
]


class LifecycleClass(str, Enum):
    """Which side of the workflow a plan is on.

    ``str``-valued so the class can travel in JSON unchanged: the
    scheduler's read model hands it to the frontend, and a separate
    serialisation step for one enum is a place for the two to disagree.
    """

    #: The plan is still in play — work may happen to it without an
    #: operator starting it.
    ACTIVE = "active"

    #: The plan is over — nothing will move it on its own.
    TERMINAL = "terminal"


#: Phases whose plans are over.
#:
#: ``completed`` and ``verification_passed`` are the two endings a
#: workflow reaches by succeeding. ``failed`` and ``stopped`` are the
#: endings it reaches by not continuing — a plan in either of them is
#: not running anything, whatever a person may re-enter it into later.
#: ``archived`` is the deliberate shelving of a plan ("keep it, never
#: run it again"), ``import_failed`` the refusal of the fast lane to
#: turn the material into a runnable plan, and ``postprocess_failed``
#: the end of the optional tail — in each case nothing moves the plan
#: without an operator.
#:
#: ``verification_loop_stopped`` is the verification's own ending: the
#: loop gave up (rounds exhausted), so no round will start on its own
#: again. Its sibling ``verification_failed`` is deliberately **not**
#: here: a failed round schedules repair work, which is work still to
#: come.
TERMINAL_PHASES: frozenset[str] = frozenset({
    "completed",
    "failed",
    "stopped",
    "archived",
    "import_failed",
    "verification_passed",
    "verification_loop_stopped",
    "postprocess_failed",
})


#: Phases whose plans are still in play.
#:
#: Everything the workflow can still move: the creation phases
#: (interview through tasks_generation), the waiting phases (``ready``
#: and ``queued`` — a plan waiting for a start is waiting, not over),
#: the running phases (``executing`` and the verification phases), and
#: the ones that park without finishing (``waiting_for_quota``,
#: ``blocked_on_framework_fix``, ``user_stopping`` — the plan is
#: mid-flight, just not moving on its own right now).
ACTIVE_PHASES: frozenset[str] = frozenset({
    # -- creation --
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
    "verification_generation",
    # -- waiting for a start --
    "ready",
    "queued",
    # -- running --
    "executing",
    "waiting_for_quota",
    "verification_plan_review",
    "verification",
    "verification_running",
    "verify_first_pass",
    "verify_recheck",
    "verification_failed",
    "verification_repairing",
    "blocked_on_framework_fix",
    "user_stopping",
    "post_processing",
})


#: Historical spellings a row may still carry, mapped onto the phase
#: that replaced them.
#:
#: These are the pre-v5 routing-stage words (see the v5 backfill in
#: ``state_machine/db/schema.py``). The routing column carries phases
#: now, but a row written before that migration can still hold one of
#: these, and it should be classified as the phase it stood for rather
#: than as an unknown word. The two terminal words are lossy by
#: construction — ``terminal_failed`` covered ``failed`` / ``stopped`` /
#: ``verification_failed`` / ``verification_loop_stopped`` — and are
#: mapped onto ``failed``, which is the conservative reading of a word
#: that did not distinguish them.
_PHASE_ALIASES: dict[str, str] = {
    "tasks_ready": "ready",
    "tasks_queued": "queued",
    "verification_idle": "verification",
    "terminal_done": "completed",
    "terminal_failed": "failed",
}


def _normalize(phase: Optional[str]) -> str:
    """Return the phase as the vocabulary spells it.

    The phase reaches this module from a database column, a query
    string and a card renderer, and those three do not agree on
    capitalisation or on surrounding whitespace. Non-strings are not
    phases; they normalise to the empty word, which is unknown.
    """
    if not isinstance(phase, str):
        return ""
    return phase.strip().lower()


def classify(phase: Optional[str]) -> LifecycleClass:
    """Classify ``phase`` as :attr:`LifecycleClass.ACTIVE` or ``TERMINAL`.

    The word is stripped and lower-cased first, then a historical
    spelling is resolved to the phase that replaced it, then the two
    sets are consulted.

    Anything that is left over — ``None``, the empty string, a blank
    string, a word nobody knows — is **terminal**, and the decision is
    logged. See the module docstring for why that direction was chosen.
    """
    normalized = _normalize(phase)
    resolved = _PHASE_ALIASES.get(normalized, normalized)

    if resolved in TERMINAL_PHASES:
        return LifecycleClass.TERMINAL
    if resolved in ACTIVE_PHASES:
        return LifecycleClass.ACTIVE

    logger.warning(
        "[plan_lifecycle] unknown plan phase %r (normalised to %r) — "
        "classified as terminal; add it to ACTIVE_PHASES or "
        "TERMINAL_PHASES if the workflow knows it",
        phase,
        normalized,
    )
    return LifecycleClass.TERMINAL


def is_active(phase: Optional[str]) -> bool:
    """True iff the plan in ``phase`` is still in play."""
    return classify(phase) is LifecycleClass.ACTIVE


def _warn_on_unmapped_vocabulary() -> None:
    """Say so when the workflow grew a phase nobody classified.

    The state machine owns the words; this module owns their meaning.
    When the two disagree, the phase falls through to "unknown" — which
    is terminal by default, so a new phase would silently take a plan
    out of the active list. The warning is the reminder to classify it.
    The exhaustive test is where that reminder becomes a failure; this
    is only the early warning, so that an unclassified phase never
    reaches a running system unnoticed.
    """
    classified = ACTIVE_PHASES | TERMINAL_PHASES
    unmapped = [phase for phase in VALID_PHASES if phase not in classified]
    if unmapped:
        logger.warning(
            "[plan_lifecycle] the plan phase vocabulary carries phases with "
            "no lifecycle class: %s — classify() treats them as terminal "
            "until they are mapped",
            ", ".join(unmapped),
        )


_warn_on_unmapped_vocabulary()
