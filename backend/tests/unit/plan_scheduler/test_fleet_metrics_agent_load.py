"""Unit tests: the fleet's load aggregation — one sum, one failure contract.

What this file holds down
-------------------------
:func:`plan_scheduler.fleet.collect_agent_load` turns "how much work is the
fleet carrying" into a single number, and it does so over a **reader the
caller injects**.  The injection is the point: the aggregation reads each
live plan once through a reader it was handed, so the question "where does
the number come from?" has exactly one answer per caller and the sum can
be exercised without a database.

The contract this file pins is the one the architecture named *failure
degrades, it does not abort*:

1. **The sum is the sum.**  Two plans carrying 5 and 3 make a fleet load of
   8 — the two numbers are added, not averaged, not capped, and not
   rounded.
2. **A plan that cannot be read counts zero and is named.**  The reader
   raising for one plan must not take the whole reading down with it: the
   other plans still count, the failed one counts zero, and its id is
   handed back so the operator can see *whose* contribution is missing.
   The reader is called **once** per plan — a failure is degraded, not
   retried.
3. **The units travel with the numbers.**  The two labels are fixed
   wording, carried on the reading itself, so no consumer can shorten
   "concurrent tasks / verification points" to "Agent 数" and drop the
   unit on the floor.
4. **One aggregation carries one timestamp.**  The reading's
   ``computed_at`` is ISO-8601 *with* a timezone, and every part built
   from the same aggregation carries the same instant — a panel cannot
   draw "8 agents" beside a timestamp from a different second.

An empty fleet is not an error: no plans, no load, no stale ids.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from plan_scheduler.fleet import (
    ACTIVE_ENTRIES_LABEL,
    AGENT_LOAD_LABEL,
    build_fleet_metrics,
    collect_agent_load,
)

pytestmark = pytest.mark.unit


#: A fixed instant, so the timestamp in the reading is a constant and the
#: test never reads the wall clock.
NOW = datetime(2026, 11, 1, 10, 0, 0, tzinfo=timezone.utc)


def _boom(_plan_id: str) -> int:
    """A reader that fails on every plan it is asked about."""
    raise RuntimeError("plan read failed")


# ---------------------------------------------------------------------------
# 1. The sum is the sum
# ---------------------------------------------------------------------------


def test_sums_per_plan_load() -> None:
    """Two plans carrying 5 and 3 make a fleet load of 8.

    The fleet's load is the **sum** over the live plans of what each of
    them carries, so the arithmetic is plain addition.  Each plan is read
    exactly once through the injected reader — the aggregation does not
    look at a database, a ledger or a clock, it asks the reader it was
    handed, which is what makes the number testable and what keeps the
    reader's owner in charge of where the number comes from.

    Nothing is capped: a load larger than the fleet's slot count is
    reported as it is, because the overflow is the finding.
    """
    loads = {"a": 5, "b": 3}
    read: list[str] = []

    def reader(plan_id: str) -> int:
        read.append(plan_id)
        return loads[plan_id]

    total, stale = collect_agent_load(["a", "b"], load_reader=reader)

    assert total == 8
    assert stale == ()
    assert sorted(read) == ["a", "b"]

    # A fleet with no plans carries no load and has nobody stale.
    empty_total, empty_stale = collect_agent_load([], load_reader=reader)

    assert empty_total == 0
    assert empty_stale == ()


# ---------------------------------------------------------------------------
# 2. A failed plan counts zero and is named
# ---------------------------------------------------------------------------


def test_failed_plan_counts_zero_and_marks_stale() -> None:
    """A plan whose load cannot be read counts zero, and is named.

    One unreadable plan must not make the whole reading unavailable: the
    fleet still reports a load, the other plans still count, and the
    failed plan contributes zero.  Its id comes back in the second half
    of the result, so the operator can see *whose* contribution is
    missing instead of reading a number that is quietly short.

    The failure is **degraded, not retried** — the reader is asked once
    per plan.  A reader that always raises would otherwise turn one bad
    plan into an endless loop of failing reads.
    """
    read: list[str] = []

    def reader(plan_id: str) -> int:
        read.append(plan_id)
        if plan_id == "b":
            raise RuntimeError("plan read failed")
        return 3

    total, stale = collect_agent_load(["a", "b"], load_reader=reader)

    assert total == 3
    assert stale == ("b",)
    assert read.count("b") == 1

    # A reader that fails on every plan still yields a reading.
    all_bad_total, all_bad_stale = collect_agent_load(["a", "b"], load_reader=_boom)

    assert all_bad_total == 0
    assert all_bad_stale == ("a", "b")


# ---------------------------------------------------------------------------
# 3. The units travel with the numbers
# ---------------------------------------------------------------------------


def test_labels_are_fixed_and_non_empty() -> None:
    """Both labels are fixed wording, and they travel on the reading.

    ``agent_load`` is an approximation — concurrent tasks and
    verification points, roughly the number of sub-agents — and the
    label says so, so no consumer can call it "the number of agents"
    without the unit travelling with it.  ``active_entries`` counts
    *entries*, not plans and not agents: a plan executing and verifying
    at the same time is two entries.

    The wording is written out here verbatim, because a label that
    drifts is a label the operator stops recognising.
    """
    assert AGENT_LOAD_LABEL == "并发任务/验证点数与轮内模型步骤（约等于子 agent 数）"
    assert ACTIVE_ENTRIES_LABEL == "活动条目数（执行与验证条目累加）"
    assert AGENT_LOAD_LABEL.strip()
    assert ACTIVE_ENTRIES_LABEL.strip()

    total, stale = collect_agent_load(["a"], load_reader=lambda plan_id: 2)

    metrics = build_fleet_metrics(
        live_ids=["a"],
        ledger_used=1,
        capacity=2,
        queue=0,
        agent_load=total,
        now=NOW,
        stale_plans=stale,
    )

    assert metrics.agent_load_label == AGENT_LOAD_LABEL
    assert metrics.active_entries_label == ACTIVE_ENTRIES_LABEL
    assert metrics.to_dict()["agent_load_label"] == AGENT_LOAD_LABEL
    assert metrics.to_dict()["active_entries_label"] == ACTIVE_ENTRIES_LABEL


# ---------------------------------------------------------------------------
# 4. One aggregation carries one timestamp
# ---------------------------------------------------------------------------


def test_computed_at_is_iso_with_timezone() -> None:
    """The reading's timestamp is ISO-8601 and carries a timezone.

    A timestamp without an offset cannot be compared with a fresh
    reading by the frontend, and a reading whose parts disagree about
    when it was taken cannot be trusted as "the same instant".  So the
    timestamp is ISO-8601 with its offset, and one aggregation — one
    instant handed in — puts the same timestamp on every reading built
    from it.
    """
    total, stale = collect_agent_load(["a", "b"], load_reader=lambda plan_id: 2)

    metrics = build_fleet_metrics(
        live_ids=["a", "b"],
        ledger_used=1,
        capacity=2,
        queue=0,
        agent_load=total,
        now=NOW,
        stale_plans=stale,
    )

    parsed = datetime.fromisoformat(metrics.computed_at)

    assert parsed.utcoffset() is not None
    assert metrics.computed_at == NOW.isoformat()
    assert metrics.to_dict()["computed_at"] == metrics.computed_at

    # The same aggregation instant gives every reading the same stamp.
    second = build_fleet_metrics(
        live_ids=["a", "b"],
        ledger_used=1,
        capacity=2,
        queue=0,
        agent_load=total,
        now=NOW,
        stale_plans=stale,
    )

    assert second.computed_at == metrics.computed_at