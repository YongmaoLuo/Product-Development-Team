"""backend.plan_scheduler.live_plans — the set of plans that are really working.

Background
----------
The scheduler promises the operator that at most ``N`` plans are working
at the same time, and the panel draws that promise as a fraction:
*used 5 of 6*.  "Used" has to be a count of **plans**, and there are
two sides that can say which plans those are.

The **facts side** is the plan's own record: an execution subprocess
that is still there, or a verification round that is still running —
:meth:`plan_scheduler.facts.PlanFactsReader.active_plans`.  The
**process side** is what the backend can see running, whether or not
the plan ever asked the scheduler for a slot.

The two sides disagree because the ledger — the scheduler's slot table,
:mod:`plan_scheduler.capacity` — records only the plans that went
through *admission*.  Three paths never do: ``start_all``, a
verification round started directly, and a plan adopted after the
scheduler restarted.  Those plans are working and are not in the
ledger, so a count taken from the ledger alone says "5 used" while six
plans hold compute — and the operator has no way of telling which of
the two numbers is the lie.

The union is the answer
-----------------------
One plan working on both sides is **one** plan holding **one** slot, so
the two sides are unioned by plan id, not added up.  A plan that
verifies while it executes is still one plan, and counting it twice
would say the scheduler is over capacity while it is not.

This module is where that union is computed, and it is computed in one
place so the panel and the admission check cannot disagree about how
many plans are working.

Why it is a pure function
-------------------------
The union is a function of two id lists and of nothing else: no
database, no clock, no environment.  That is what makes it safe to
share — the panel, the fleet view and the admission check all call it
with the ids they already have, and all three get the same answer.

It is also what keeps the import graph acyclic.  The ledger needs this
union, so this module must not need the ledger: it does not import
:mod:`plan_scheduler.capacity`, and it does not import ``routes.*``
either.  A module that reached for the ledger to find out who is
running would be a cycle, and the two answers would drift.

The ids are cleaned, not trusted
--------------------------------
An id that names no plan is not a plan.  ``None`` and the empty string
are ignored rather than counted, so a caller that hands over a row
with a missing id gets a count of the plans that are really there.
"""

from __future__ import annotations

from typing import Iterable, Optional

__all__ = ["live_plan_ids", "plan_count"]


def live_plan_ids(
    facts_ids: Iterable[str],
    process_ids: Iterable[str],
) -> frozenset[str]:
    """Return the ids of every plan that is working, each of them once.

    The two sides are the facts' answer ("this plan holds compute") and
    the processes' answer ("this plan is running").  A plan on both
    sides is one plan and appears once: it holds one slot, not two.

    Args:
        facts_ids: the plan ids the facts derive as working.
        process_ids: the plan ids the running processes name.

    Returns:
        The union of the two sides, by plan id.  Empty when nothing is
        working.
    """
    live: set[str] = set()
    for side in (facts_ids, process_ids):
        if side is None:
            continue
        for plan_id in side:
            cleaned = _clean_plan_id(plan_id)
            if cleaned is not None:
                live.add(cleaned)
    return frozenset(live)


def plan_count(
    facts_ids: Iterable[str],
    process_ids: Iterable[str],
) -> int:
    """Return how many plans are working.

    The count of the union, so a plan working on both sides is counted
    once — the same number the panel draws as "used".

    Args:
        facts_ids: the plan ids the facts derive as working.
        process_ids: the plan ids the running processes name.

    Returns:
        The number of distinct working plans.  Zero when nothing is
        working.
    """
    return len(live_plan_ids(facts_ids, process_ids))


def _clean_plan_id(plan_id: object) -> Optional[str]:
    """Return the plan id, or ``None`` when it names no plan.

    ``None`` and the blank string name no plan, so they are dropped
    rather than counted: a caller that hands over a row with a missing
    id gets the count of the plans that are really there.  The id is
    trimmed, so the same plan written two ways is one plan.
    """
    if plan_id is None:
        return None
    cleaned = str(plan_id).strip()
    return cleaned or None