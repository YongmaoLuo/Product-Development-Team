"""Unit tests: the scheduler's scope — which plans the scheduler page shows.

What this file holds down
-------------------------
The scheduler page used to show every plan the state database knew about,
including the leftovers of finished work: a plan whose interview was
abandoned, a plan whose execution log was left behind, a plan that only
ever produced a notification file.  Six of them sat on the page at once,
and every one of them had the same shape — *a creation phase, no tasks, no
execution, no verification* — because nothing had ever happened to them.

The criterion is therefore **data facts**, and it is deliberately *not* a
name: a plan called ``p1`` may be a leftover, and a plan called
``20261001-real-project`` may be one too.  The facts are the three the
scheduler already reads:

* ``task_count`` — the plan has generated tasks (of any status);
* ``has_execution`` — the plan has an execution row;
* ``has_verification`` — the plan has a verification row.

Any **one** of them puts the plan in scope.  Only when all three are
absent *and* the plan is still in a creation phase does the plan drop out
of the page.

Why "one of them" is a load-bearing word
----------------------------------------
The failure mode of this criterion is not an ugly card — it is a **real
plan that silently disappeared**, and the operator has no way of telling
that from a plan that finished.  The worst way to break it is to drop the
``task_count`` clause: a plan whose tasks were generated but which has
not started yet carries no execution row and no verification row, so a
criterion without ``task_count`` hides exactly the plans that were about
to run.  The tests below pin that clause down on its own.

The other direction is cheaper to get wrong, and the tests pin it too: a
plan that has a task, an execution or a verification is in scope even in
a creation phase, and a plan outside the creation set is in scope even
with no facts at all.

The contracts this file pins:

1. **A creation phase with no facts at all is out of scope.**
2. **One fact is enough** — tasks, execution, verification, each on its
   own.
3. **A task is a task** — ``voided`` and ``failed`` tasks count, because
   the criterion asks "did this plan ever generate work", not "how much
   work is left".
4. **Outside the creation set, nothing is hidden** — ``queued``,
   ``ready`` (the historical alias), ``waiting_for_quota``,
   ``verification_plan_review`` and the terminal phases all stay visible
   with no facts at all.
5. **An unknown phase stays visible** — the conservative direction: an
   empty card is cheaper than a hidden plan the scheduler may be working
   on.
6. **A missing fact reads as zero/False** — a facts row that does not
   carry a field is not an error, and the answer is still an answer.
7. **The criterion reads the facts and nothing else** — the plan's name,
   its directory and the fields the projection does not consume cannot
   change the answer.
"""

from __future__ import annotations

from typing import Any, Dict

import pytest

from plan_scheduler import snapshot
from plan_state import CREATION_PHASES

pytestmark = pytest.mark.unit


#: The phases that are *not* creation phases but that the operator has to
#: see even when the plan carries no facts at all.  ``ready`` is the
#: historical alias of ``queued`` and is kept as its own case: it is
#: written by no path any more, but rows written before the rename still
#: carry it.
_VISIBLE_WITHOUT_FACTS = (
    "queued",
    "ready",
    "waiting_for_quota",
    "verification_plan_review",
    "completed",
    "failed",
    "stopped",
    "archived",
)


def _facts(**overrides: Any) -> Dict[str, Any]:
    """Return a facts row as the reader writes it.

    The row carries the four fields the criterion reads.  Everything the
    projection shows besides them is left out on purpose — the criterion
    must not need it.
    """
    facts: Dict[str, Any] = {
        "phase": "interview",
        "task_count": 0,
        "has_execution": False,
        "has_verification": False,
    }
    facts.update(overrides)
    return facts


# ---------------------------------------------------------------------------
# 1. A creation phase with no facts is out of scope
# ---------------------------------------------------------------------------


def test_creation_phase_zero_facts_hidden() -> None:
    """A creation phase with no task, no execution and no verification is hidden.

    This is the shape of the six leftovers: a plan that never got past
    its interview and never did anything.
    """
    assert snapshot.in_scheduler_scope(_facts()) is False


@pytest.mark.parametrize("phase", sorted(CREATION_PHASES))
def test_every_creation_phase_hides_a_plan_without_facts(phase: str) -> None:
    """Every member of the creation set hides a plan that has no facts.

    The set is read from :data:`plan_state.CREATION_PHASES` rather than
    copied here: the phase vocabulary is the one place that decides what
    "still creating" means, and a test that copied the list would keep
    passing after the set changed.
    """
    assert snapshot.in_scheduler_scope(_facts(phase=phase)) is False


# ---------------------------------------------------------------------------
# 2. One fact is enough
# ---------------------------------------------------------------------------


def test_creation_phase_with_tasks_visible() -> None:
    """A creation phase with a task is visible.

    The plan has generated work and has not started it yet.  This is the
    case that must not be lost: it is the plan the scheduler is about to
    pick up, and a criterion that only knew about executions and
    verifications would hide it.
    """
    assert snapshot.in_scheduler_scope(_facts(task_count=1)) is True


def test_voided_task_still_counts() -> None:
    """A voided task still counts as a task.

    The criterion asks "did this plan ever generate work", not "how much
    work is left".  A plan whose only task was voided has generated
    work, so it stays on the page — and the status of the task is not
    part of the criterion at all.
    """
    voided = _facts(task_count=1, task_statuses=["voided"])

    assert snapshot.in_scheduler_scope(voided) is True
    # The same count, whatever the status of the task behind it.
    assert snapshot.in_scheduler_scope(_facts(task_count=1)) is True


def test_execution_or_verification_visible() -> None:
    """An execution row or a verification row alone puts a plan in scope.

    Each of the two is enough on its own: a plan that is executing or a
    plan that is verifying is a plan the scheduler is working on.
    """
    assert snapshot.in_scheduler_scope(_facts(has_execution=True)) is True
    assert snapshot.in_scheduler_scope(_facts(has_verification=True)) is True


# ---------------------------------------------------------------------------
# 3. Outside the creation set, nothing is hidden
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("phase", _VISIBLE_WITHOUT_FACTS)
def test_non_creation_phase_zero_facts_visible(phase: str) -> None:
    """A phase outside the creation set stays visible with no facts at all.

    ``queued`` is the scheduler's inbox, ``waiting_for_quota`` and the
    execution/verification phases are what the scheduler is working on,
    ``verification_plan_review`` is a decision the operator owes, and the
    terminal phases are the operator's history.  None of them may be
    hidden by a filter about leftovers.
    """
    assert snapshot.in_scheduler_scope(_facts(phase=phase)) is True


def test_unknown_phase_zero_facts_visible() -> None:
    """A phase nobody knows stays visible — the conservative direction.

    A phase outside the creation set is not a creation phase, and a plan
    the scheduler might be working on must not disappear because the
    vocabulary grew a word the filter has not heard of.
    """
    assert snapshot.in_scheduler_scope(_facts(phase="a_phase_nobody_knows")) is True


# ---------------------------------------------------------------------------
# 4. A missing fact reads as zero
# ---------------------------------------------------------------------------


def test_missing_fields_are_read_as_zero() -> None:
    """A facts row that leaves a field out is not an error.

    A missing task count is zero tasks, a missing execution flag is no
    execution, and a missing phase is a phase nobody knows — which the
    conservative rule keeps visible.
    """
    assert snapshot.in_scheduler_scope({"phase": "interview"}) is False
    assert snapshot.in_scheduler_scope({}) is True


def test_fields_the_criterion_does_not_read_cannot_change_the_answer() -> None:
    """Only the four facts decide; the rest of the row is not consulted.

    The plan's id, its directory, its start stamp — none of them may
    move the answer, or the filter would be reading something other than
    the facts.
    """
    bare = _facts()
    decorated = dict(bare)
    decorated.update(
        {
            "plan_id": "20261001-real-project",
            "workspace": "/tmp/workspace",
            "started_at": "2026-10-01T09:00:00",
        }
    )

    assert snapshot.in_scheduler_scope(bare) is snapshot.in_scheduler_scope(decorated)
