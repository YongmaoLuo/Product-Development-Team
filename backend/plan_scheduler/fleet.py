"""backend.plan_scheduler.fleet — the fleet's one read model.

Background
----------
The operator panel has to answer three questions about the same instant:
how many **plans** are working, how much **load** they carry, and how
many **entries** the backend is tracking.  Each of those used to have
its own number, and the numbers disagreed.  The ledger — the scheduler's
slot table — records only the plans that went through *admission*, so
``start_all``, a verification round started directly, and a plan adopted
after a restart are working and are not in it.  The panel therefore drew
"used 5" while six plans held compute, and the operator had no way of
telling which of the two numbers was the lie.

This module is where the numbers are made, **once**.  :class:`FleetMetrics`
is an immutable projection over facts the caller already has, and it is
the same object the panel, the fleet strip, the admission check and the
notification card read — so they cannot disagree.

Three dimensions, three names
-----------------------------
The three quantities are different *dimensions* and are never folded
into one another:

``plan_count``
    How many **plans** are working.  The size of the union of the
    working plans, computed by :func:`plan_scheduler.live_plans.plan_count`
    so there is exactly one implementation of "what counts as a working
    plan" in the codebase.  A plan that executes *and* verifies is one
    plan holding one slot, so it is counted once.  This is the only
    "used" in the system.

``agent_load``
    How much **work** those plans carry: the sum over live plans of
    (tasks in progress + verification points in progress + the round's
    own model step).  It is an approximation of the number of
    sub-agents and carries :data:`AGENT_LOAD_LABEL` so no consumer can
    call it "the number of agents" without the unit travelling with it.

``active_entries``
    How many **entries** the backend is tracking — execution entries and
    verification entries added up, so one plan doing both is two
    entries.  It carries :data:`ACTIVE_ENTRIES_LABEL` for the same
    reason.

The load is summed, and a failed read is degraded
-----------------------------------------------
:func:`collect_agent_load` makes the ``agent_load`` number: the sum over
the live plans of what each of them carries, read through a reader the
caller injects.  One plan that cannot be read does **not** take the
whole reading down — it counts zero, and its id comes back so the
operator can see whose contribution is missing.  A load that is short
and says whose part is missing is a reading; no reading at all is not.

The ledger's own count
----------------------
``ledger_used`` is the old number, kept **for diagnosis only**.  It
moves no displayed field: ``plan_count - ledger_used`` is how many
working plans the ledger could not see, which is the finding the
operator needs.  A panel that rendered ``ledger_used`` next to
``plan_count`` would be showing the old lie beside the new truth.

Nothing is clamped
------------------
Seven working plans against six slots is reported as **seven**, with
``over_capacity`` raised.  Clamping the count to the slot count would
hide exactly the fact the panel exists to show — and would leave the
admission check, which reads the same number, admitting one more plan
into a fleet that is already over.

The booleans are decided here
-----------------------------
``over_capacity`` is about *plans* against slots.
``high_load`` is about *load* against slots, and only while the fleet
fits: once the fleet is over capacity, that is the louder fact and the
two do not stack.  A capacity of zero or less means the scheduler has no
room to give anyone, so it counts as over capacity rather than as a
calm green bar reading "used 0 of 0".

A pure projection
-----------------
The projection reads no clock, no database and no ledger.  ``now``
arrives as an argument precisely so that one aggregation carries one
timestamp and the projection cannot read the wall clock behind the
caller's back.  Everything else arrives as a value too, which is what
makes the whole block safe to share between two endpoints and a
notification card.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from .live_plans import live_plan_ids, plan_count

__all__ = [
    "AGENT_LOAD_LABEL",
    "ACTIVE_ENTRIES_LABEL",
    "FleetMetrics",
    "build_fleet_metrics",
    "collect_agent_load",
]


#: The unit of :attr:`FleetMetrics.agent_load`.  It is an approximation
#: — concurrent tasks, verification points and the round's own model
#: step, roughly the number of sub-agents — and the label says so, so
#: no consumer can shorten it to "Agent 数" and drop the unit on the
#: floor.
AGENT_LOAD_LABEL = "并发任务/验证点数与轮内模型步骤（约等于子 agent 数）"

#: The unit of :attr:`FleetMetrics.active_entries`.  It counts entries,
#: not plans and not agents: one plan executing and verifying at the
#: same time is two entries.
ACTIVE_ENTRIES_LABEL = "活动条目数（执行与验证条目累加）"


def collect_agent_load(
    plan_ids: Iterable[str],
    load_reader: Callable[[str], int],
) -> Tuple[int, Tuple[str, ...]]:
    """Sum what the live plans carry, degrading one plan at a time.

    The load of a plan is the number of tasks and verification points it
    has in progress, and the fleet's load is the sum of those over the
    live plans.  The sum is made here, and the reading of each plan is
    **injected**: the caller hands in a reader and owns the question of
    where a plan's number comes from.  That keeps the aggregation
    answerable without a database and keeps the answer's owner next to
    the reader that produces it.

    A plan that cannot be read does not take the reading down with it.
    The failure is degraded rather than fatal: the plan counts **zero**,
    its id is handed back in the second half of the result, and the
    other plans still count.  The operator then sees a load that is
    short, and sees whose contribution is missing — instead of a panel
    that refuses to draw anything because one plan's directory was
    unreadable.

    The failure is not retried either: each plan is read exactly once.
    A reader that always fails would otherwise turn one bad plan into an
    endless run of failing reads.

    Args:
        plan_ids: The ids of the live plans.  Ids that name no plan are
            ignored, and a plan named twice is read once.
        load_reader: Reads one plan's load.  Whatever it returns is
            read as a whole number; a value that is not a number counts
            as a failed read, exactly like a raised error.

    Returns:
        The total load over the plans that could be read, and the ids of
        the plans that could not — each of which counted zero.  Both are
        empty and zero when there are no plans.
    """
    total = 0
    stale: List[str] = []
    for plan_id in sorted(live_plan_ids(plan_ids, ())):
        try:
            load = int(load_reader(plan_id))
        except Exception:
            # A plan that cannot be read counts zero and is named.  It
            # is not fatal, and it is not retried.
            stale.append(plan_id)
            continue
        total += load
    return total, tuple(stale)


@dataclass(frozen=True)
class FleetMetrics:
    """One immutable reading of the fleet.

    The field set is the response contract: every consumer of the fleet
    block — the panel, the fleet strip, the notification card — reads
    these names, and a field that quietly appears in one of them is a
    field the other two do not have.

    Attributes:
        plan_count: How many plans are working.  The one "used".
        ledger_used: The ledger's own count.  Diagnosis only; it moves
            no other field.
        capacity: The total number of slots.
        queue: How many plans are waiting for a slot.
        over_capacity: Whether the fleet is over its slots.
        high_load: Whether the load is above the slots, while the fleet
            is not already over capacity.
        agent_load: The load the working plans carry.
        agent_load_label: The unit of ``agent_load``.
        active_entries: The entries the backend is tracking.
        active_entries_label: The unit of ``active_entries``.
        stale_plans: The plans whose load could not be read and were
            counted as zero.
        computed_at: The instant of this reading, as an ISO-8601 string
            with a timezone.
    """

    plan_count: int
    ledger_used: int
    capacity: int
    queue: int
    over_capacity: bool
    high_load: bool
    agent_load: int
    agent_load_label: str
    active_entries: int
    active_entries_label: str
    stale_plans: Tuple[str, ...]
    computed_at: str

    def to_dict(self) -> Dict[str, Any]:
        """Return the reading as the dictionary the responses carry.

        The keys are exactly the fields above — no more, no fewer — and
        the values are ready for JSON: the stale ids leave as a list and
        the timestamp leaves as a string.
        """
        return {
            "plan_count": self.plan_count,
            "ledger_used": self.ledger_used,
            "capacity": self.capacity,
            "queue": self.queue,
            "over_capacity": self.over_capacity,
            "high_load": self.high_load,
            "agent_load": self.agent_load,
            "agent_load_label": self.agent_load_label,
            "active_entries": self.active_entries,
            "active_entries_label": self.active_entries_label,
            "stale_plans": list(self.stale_plans),
            "computed_at": self.computed_at,
        }


def build_fleet_metrics(
    *,
    live_ids: Iterable[str],
    ledger_used: int,
    capacity: int,
    queue: int,
    agent_load: int,
    now: datetime,
    active_entries: Optional[int] = None,
    stale_plans: Sequence[str] = (),
    count: Optional[int] = None,
) -> FleetMetrics:
    """Build the fleet's reading from facts the caller already has.

    Args:
        live_ids: The ids of the working plans — the union the caller
            computed over the facts side and the process side.
        ledger_used: The ledger's own slot count.  Diagnosis only.
        capacity: The total number of slots.
        queue: How many plans are waiting for a slot.
        agent_load: The load the working plans carry, summed by the
            caller.
        now: The instant of this reading.  Passed in so the projection
            reads no clock of its own and one aggregation carries one
            timestamp.
        active_entries: The entries the backend is tracking.  Defaults
            to the number of working plans, which is the lower bound:
            every working plan holds at least one entry, and a plan
            doing both execution and verification holds two.
        stale_plans: The plans whose load could not be read and were
            counted as zero.
        count: The number of working plans, for a caller that knows the
            **total** but cannot name the plans.  When it is given it
            is used as it is, and ``live_ids`` is not counted.  It
            exists so that a caller holding only a number never has to
            invent plan ids to make the projection answer: an invented
            id is a lie the panel cannot detect, and the count is the
            truth the caller actually has.  ``None`` — the ordinary
            path — counts ``live_ids`` as before.

    Returns:
        The immutable reading.  Its ``plan_count`` is never clamped, and
        ``over_capacity`` / ``high_load`` are decided here so no
        consumer has to compare numbers itself.
    """
    if count is None:
        working = plan_count(live_ids, ())
    else:
        working = int(count)
    over_capacity = capacity <= 0 or working > capacity
    high_load = not over_capacity and agent_load > capacity
    entries = working if active_entries is None else int(active_entries)

    return FleetMetrics(
        plan_count=working,
        ledger_used=int(ledger_used),
        capacity=int(capacity),
        queue=int(queue),
        over_capacity=over_capacity,
        high_load=high_load,
        agent_load=int(agent_load),
        agent_load_label=AGENT_LOAD_LABEL,
        active_entries=entries,
        active_entries_label=ACTIVE_ENTRIES_LABEL,
        stale_plans=tuple(sorted(live_plan_ids(stale_plans, ()))),
        computed_at=_iso_timestamp(now),
    )


def _iso_timestamp(now: datetime) -> str:
    """Return the instant as an ISO-8601 string that carries a timezone.

    A reading without a timezone cannot be compared with a fresh one by
    the frontend, so the offset always travels with it.  An instant
    given without a timezone is read as UTC rather than dropped: the
    alternative is a timestamp whose meaning depends on the reader.
    """
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.isoformat()