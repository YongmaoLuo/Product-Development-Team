"""Unit tests: the admission decision — the count that decides, read from the plans.

What this file holds down
-------------------------
The scheduler promises the operator that **at most ``N`` plans are
working at the same time**, and the admission check is where that
promise is kept.  The check used to read the ledger's own slot count,
and the ledger cannot see the plans that never asked the scheduler for
a slot: ``start_all``, a verification round started directly, and a plan
adopted after a restart all hold compute without a ledger row.  So a
machine with six plans working and six slots said "four used" to the
ledger, the admission said "there is room", and a seventh plan was let
in silently.

The number that decides is therefore the number the panel draws —
``plan_count``, the count of the plans that are working — and the
decision is a **pure function** of that count, the total number of
slots, the plan that asks and the ids that are live.  No ledger, no
clock, no database: the same arguments give the same answer, and the
panel and the admission cannot disagree about how many plans are
working.

The contracts this file pins:

1. **The threshold is ``>=``.**  Six plans working with six slots means
   there is no room for a seventh, so six of six is a refusal — not an
   invitation.
2. **The count is the count.**  The decision reads ``plan_count`` and
   nothing else: the ledger's slot count never takes part, because it
   cannot see the plans that were started without the scheduler.
3. **The requester is counted once.**  A plan that is already working is
   inside the count already; it is taken out of the count for this
   decision, so it never counts itself twice and never crowds itself
   out.
4. **No slots is no admission.**  A capacity of zero (or less) admits
   nobody.
5. **The name is stable.**  The function is exported under one name, so
   a static gate can point at it.
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

import pytest

from plan_scheduler import capacity
from plan_scheduler.capacity import admit_plan

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# 1. The threshold is >=, not >
# ---------------------------------------------------------------------------


def test_rejects_when_plan_count_reaches_capacity() -> None:
    """Six working plans with six slots is a refusal, not a free slot.

    This is the state the ledger could not see: the count says six are
    working, so the sixth slot is the last one and there is no room for
    another plan.  The plan that asks is not one of the six — it is a
    newcomer — so the count is the whole count.
    """
    result = admit_plan(
        plan_count=6,
        capacity_total=6,
        requesting_plan_id="p7",
        live_ids=frozenset({"p1", "p2", "p3", "p4", "p5", "p6"}),
    )

    assert result is False


def test_admits_below_capacity() -> None:
    """Five working plans with six slots leaves room for one more."""
    result = admit_plan(
        plan_count=5,
        capacity_total=6,
        requesting_plan_id="p5",
        live_ids=frozenset({"p1", "p2", "p3", "p4", "p5"}),
    )

    assert result is True


def test_boundary_is_greater_or_equal() -> None:
    """The threshold is ``>=``: at the capacity it refuses, below it admits.

    A rule that used ``>`` would read "6 of 6 used" as "there is room"
    and let a seventh plan into a machine that already holds six.  Both
    calls ask for a slot for a plan that is not among the working ones,
    so the count is the count and the threshold is what decides.
    """
    at_capacity = admit_plan(
        plan_count=6,
        capacity_total=6,
        requesting_plan_id="p7",
        live_ids=frozenset({"p1", "p2", "p3", "p4", "p5", "p6"}),
    )
    below_capacity = admit_plan(
        plan_count=5,
        capacity_total=6,
        requesting_plan_id="p6",
        live_ids=frozenset({"p1", "p2", "p3", "p4", "p5"}),
    )

    assert at_capacity is False
    assert below_capacity is True


def test_over_capacity_is_refused() -> None:
    """More plans working than there are slots is over capacity, and refused.

    The three paths that never asked for a slot can push the count past
    the total; the admission then says no rather than pretend there is
    room.
    """
    result = admit_plan(
        plan_count=7,
        capacity_total=6,
        requesting_plan_id="p8",
        live_ids=frozenset({"p1", "p2", "p3", "p4", "p5", "p6", "p7"}),
    )

    assert result is False


# ---------------------------------------------------------------------------
# 2. The requester is counted once
# ---------------------------------------------------------------------------


def test_requesting_plan_not_double_counted() -> None:
    """A requester that is already working is inside the count already.

    Five plans are working and the requester is one of them, so it
    holds a slot already: the count says five, and the requester is
    taken out of the count for this decision, so four plans are working
    without it and there is room.  A newcomer is judged by the whole
    count — five of six still leaves room — so the answer is the same
    either way.
    """
    live = frozenset({"p1", "p2", "p3", "p4", "p5"})

    already_working = admit_plan(
        plan_count=5,
        capacity_total=6,
        requesting_plan_id="p5",
        live_ids=live,
    )
    not_working_yet = admit_plan(
        plan_count=5,
        capacity_total=6,
        requesting_plan_id="p5",
        live_ids=frozenset({"p1", "p2", "p3", "p4"}),
    )

    assert already_working is True
    assert already_working is not_working_yet


def test_requesting_plan_does_not_change_a_full_answer() -> None:
    """A full scheduler refuses the plan that asks for a slot.

    The refusal belongs to the count and the slots, not to who asks:
    six plans are working with six slots, so the machine is already
    working to the brim and the plan that asks — a newcomer, not one of
    the six — is refused.  The next newcomer is refused the same way:
    the answer does not change with the requester.
    """
    live = frozenset({"p1", "p2", "p3", "p4", "p5", "p6"})

    already_working = admit_plan(
        plan_count=6,
        capacity_total=6,
        requesting_plan_id="p8",
        live_ids=live,
    )
    not_working_yet = admit_plan(
        plan_count=6,
        capacity_total=6,
        requesting_plan_id="p7",
        live_ids=live,
    )

    assert already_working is False
    assert already_working is not_working_yet


def test_working_requester_is_not_crowded_out_by_itself() -> None:
    """A plan that is already working is not crowded out by its own slot.

    Six plans are working with six slots, and the plan that asks is one
    of them: it holds a slot already, so it is inside the count, and it
    is taken out of the count for this decision.  Five plans are working
    without it, so there is room for it — a plan never pushes itself out
    of the machine it is already running on.
    """
    live = frozenset({"p1", "p2", "p3", "p4", "p5", "p6"})

    result = admit_plan(
        plan_count=6,
        capacity_total=6,
        requesting_plan_id="p1",
        live_ids=live,
    )

    assert result is True


def test_excluding_the_requester_does_not_invent_room() -> None:
    """A machine that is full without the requester is still full.

    Seven plans are working with six slots, and the plan that asks is
    one of them: taking it out of the count leaves six plans working,
    which is still the whole machine.  The requester does not get in
    just because it is the one that was asked.
    """
    live = frozenset({"p1", "p2", "p3", "p4", "p5", "p6", "p7"})

    result = admit_plan(
        plan_count=7,
        capacity_total=6,
        requesting_plan_id="p1",
        live_ids=live,
    )

    assert result is False


# ---------------------------------------------------------------------------
# 3. The bounds of the capacity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("capacity_total", [0, -1])
def test_no_slots_admits_nobody(capacity_total: int) -> None:
    """A capacity of zero (or less) admits nobody — not even the first plan."""
    result = admit_plan(
        plan_count=0,
        capacity_total=capacity_total,
        requesting_plan_id="p1",
        live_ids=frozenset(),
    )

    assert result is False


def test_one_slot_and_one_working_plan_admits_nobody() -> None:
    """One plan working with one slot is a full scheduler.

    The plan that asks is not among the working ones, so the one slot
    is taken and there is no room for it.
    """
    result = admit_plan(
        plan_count=1,
        capacity_total=1,
        requesting_plan_id="p2",
        live_ids=frozenset({"p1"}),
    )

    assert result is False


# ---------------------------------------------------------------------------
# 4. The decision reads the count, not the ledger
# ---------------------------------------------------------------------------


def test_admission_body_reads_plan_count_and_not_the_ledger() -> None:
    """The body reads ``plan_count`` and never a ledger slot count.

    The ledger cannot see the plans that were started without the
    scheduler, so a ledger-only count says "there is room" while the
    machine is full.  The count that decides is the one the panel
    draws, and the body of the decision says so in its own names.
    """
    tree = ast.parse(Path(capacity.__file__).read_text(encoding="utf-8"))
    functions = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == "admit_plan"
    ]

    assert functions, "the admission decision has no stable name to find"

    body = functions[0]
    names = {
        node.id
        for node in ast.walk(body)
        if isinstance(node, ast.Name)
    }
    attributes = {
        node.attr
        for node in ast.walk(body)
        if isinstance(node, ast.Attribute)
    }

    assert "plan_count" in names
    assert "ledger_used" not in names
    assert "used" not in attributes
    assert "CapacityLedger" not in names


def test_admit_plan_is_exported_under_one_stable_name() -> None:
    """The name is stable and exported, so a static gate can point at it."""
    assert "admit_plan" in capacity.__all__
    assert capacity.admit_plan is admit_plan
    assert inspect.isfunction(admit_plan)
