"""Unit tests: the fleet read model — one "used", one set of booleans.

What this file holds down
-------------------------
The panel asks one question in three dimensions: how many **plans** are
working, how much **load** they carry, how many **entries** the backend
tracks.  Each of those used to have its own number and the numbers
disagreed — the ledger said "5 used" while six plans held compute,
because three of the paths that start a plan never ask the scheduler for
a slot.

:class:`plan_scheduler.fleet.FleetMetrics` is where those numbers are
made, once.  This file pins the contracts that make the projection
trustworthy:

1. **"Used" is the union, and only the union.**  ``plan_count`` is the
   size of the union of the working plans, computed by the one function
   that knows how to count them — a plan working on both sides is one
   plan, not two.
2. **Nothing is clamped.**  Seven working plans against six slots is
   reported as seven, with ``over_capacity`` raised.  A display that
   rounds the overflow away is a display that hides the overflow.
3. **The two booleans are decided here.**  ``over_capacity`` is about
   *plans* against slots; ``high_load`` is about *load* against slots,
   and only while the fleet is not already over capacity.  The frontend
   never compares numbers itself.
4. **The ledger's own count is a diagnosis, not a display number.**
   ``ledger_used`` moves nothing: the same fleet with a ledger of 0, 4
   or 6 renders the same.
5. **The shape is fixed.**  The dictionary has exactly the contracted
   keys, so a consumer cannot find a field that is not there — or miss
   one that is.

The module is a pure function of what the caller hands it: no clock, no
database, no ledger.  ``now`` arrives as an argument precisely so the
projection cannot read the wall clock behind the caller's back.

One note on the shape of this file
----------------------------------
Each test item costs a full cycle of the suite's per-test fixtures —
the scratch directory, the hermetic state database, the provider
isolation — and that cycle is the part of a run that a busy machine can
make fail.  The contracts above are therefore pinned in six cases
rather than twenty: the same assertions, grouped by the contract they
belong to, so one pass over the file says the same thing about the
projection that twenty cases would.
"""

from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from plan_scheduler import fleet
from plan_scheduler.fleet import (
    ACTIVE_ENTRIES_LABEL,
    AGENT_LOAD_LABEL,
    FleetMetrics,
    build_fleet_metrics,
)
from plan_scheduler.live_plans import live_plan_ids

pytestmark = pytest.mark.unit


#: A fixed instant, so the timestamp in the projection is a constant and
#: the tests never read the wall clock.
NOW = datetime(2026, 11, 1, 10, 0, 0, tzinfo=timezone.utc)

#: The exact key set the response contract names.  Written out once, so
#: the shape is stated in one place and read by every consumer of it.
CONTRACT_KEYS = frozenset(
    {
        "plan_count",
        "ledger_used",
        "capacity",
        "queue",
        "over_capacity",
        "high_load",
        "agent_load",
        "agent_load_label",
        "active_entries",
        "active_entries_label",
        "stale_plans",
        "computed_at",
    }
)

#: The modules the projection may not reach for.  ``sqlite3`` is the
#: database and ``time`` is the clock — the two ways a "pure"
#: projection grows a dependency on the world.  ``plan_scheduler.capacity``
#: is the ledger, and importing it here would close a cycle: the ledger
#: needs the union, so the union's reader cannot need the ledger.
_FORBIDDEN_IMPORTS = {"sqlite3", "time", "plan_scheduler.capacity"}


def _metrics(**overrides):
    """Build a projection with sane defaults, overridable per test."""
    kwargs = {
        "live_ids": frozenset({"a", "b"}),
        "ledger_used": 1,
        "capacity": 2,
        "queue": 0,
        "agent_load": 3,
        "now": NOW,
    }
    kwargs.update(overrides)
    return build_fleet_metrics(**kwargs)


# ---------------------------------------------------------------------------
# 1. "Used" is the union
# ---------------------------------------------------------------------------


def test_plan_count_is_union_size() -> None:
    """The count is the size of the union, so a plan on both sides counts once.

    ``b`` is working on the facts side and on the process side.  It is
    one plan holding one slot, so the count is two — not three, which is
    what adding the two sides up would say.

    The same rule decides what is *not* a plan: ``None`` and the empty
    string name nothing, so they are ignored rather than counted.  And
    the count is not a second opinion kept here — it comes from
    :func:`plan_scheduler.live_plans.plan_count`, the one function that
    knows what a working plan is, so the panel, the fleet strip and the
    admission check cannot drift apart.
    """
    live = live_plan_ids(facts_ids=["a", "b"], process_ids=["b"])

    metrics = _metrics(live_ids=live)

    assert metrics.plan_count == 2

    three_way = live_plan_ids(facts_ids=["a", "b", "c"], process_ids=["b"])

    assert _metrics(live_ids=three_way, capacity=6).plan_count == len(three_way) == 3

    blank = _metrics(live_ids=frozenset({"a", "", None, "b"}), capacity=6)

    assert blank.plan_count == 2


# ---------------------------------------------------------------------------
# 2. Nothing is clamped
# ---------------------------------------------------------------------------


def test_over_capacity_not_clamped() -> None:
    """Seven working plans against six slots are reported as seven.

    The old count came from the ledger, which could not see the plans
    that never asked for a slot, so the panel drew a number that fit
    under the line while the machine was over it.  The overflow is the
    finding — clamping it away would hide the very thing the panel
    exists to show.

    The boundary is exact (six against six fits, seven does not), and a
    capacity of zero or less is over capacity whatever the count says:
    no slots at all is not a healthy fleet, and it must not render as a
    calm green "used 0 of 0".
    """
    live = frozenset(f"p{i}" for i in range(7))

    metrics = _metrics(live_ids=live, ledger_used=5, capacity=6, agent_load=11)

    assert metrics.plan_count == 7
    assert metrics.over_capacity is True
    assert metrics.to_dict()["plan_count"] == 7
    assert metrics.to_dict()["capacity"] == 6

    fits = _metrics(live_ids=frozenset(f"p{i}" for i in range(6)), capacity=6)

    assert fits.over_capacity is False

    zero = _metrics(live_ids=frozenset(), capacity=0, agent_load=0)
    negative = _metrics(live_ids=frozenset(), capacity=-1, agent_load=0)

    assert zero.over_capacity is True
    assert negative.over_capacity is True
    assert zero.high_load is False
    assert negative.high_load is False


# ---------------------------------------------------------------------------
# 3. The booleans are decided here
# ---------------------------------------------------------------------------


def test_high_load_only_when_not_over() -> None:
    """High load is load above the slots, and only while the fleet fits.

    Six working plans against six slots is exactly full but not over,
    and twelve points of load on top of that is a heavy fleet — so
    ``high_load`` is raised.  One more plan and the fleet is over
    capacity: that is the louder of the two facts, and the two do not
    stack.  Load that fits the slots is ordinary work.
    """
    heavy = _metrics(
        live_ids=frozenset(f"p{i}" for i in range(6)),
        capacity=6,
        agent_load=12,
    )

    assert heavy.over_capacity is False
    assert heavy.high_load is True

    over = _metrics(
        live_ids=frozenset(f"p{i}" for i in range(7)),
        capacity=6,
        agent_load=12,
    )

    assert over.over_capacity is True
    assert over.high_load is False

    comfortable = _metrics(live_ids=frozenset({"a"}), capacity=6, agent_load=6)

    assert comfortable.high_load is False


# ---------------------------------------------------------------------------
# 4. The ledger's count is a diagnosis, not a display number
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("ledger_used", [0, 4, 6])
def test_ledger_used_does_not_move_display(ledger_used: int) -> None:
    """The same fleet reads the same, whatever the ledger says.

    ``ledger_used`` is the old count, kept so an operator can see how
    many working plans the ledger could not see.  It is not a display
    number: if it moved one, the panel would be showing the old lie
    next to the new truth.
    """
    baseline = _metrics(ledger_used=0)

    metrics = _metrics(ledger_used=ledger_used)

    assert metrics.ledger_used == ledger_used
    for field in (
        "plan_count",
        "capacity",
        "queue",
        "over_capacity",
        "high_load",
        "agent_load",
        "agent_load_label",
        "active_entries",
        "active_entries_label",
    ):
        assert getattr(metrics, field) == getattr(baseline, field), field


# ---------------------------------------------------------------------------
# 5. The shape is fixed
# ---------------------------------------------------------------------------


def test_to_dict_keys_exact() -> None:
    """The dictionary has exactly the contracted keys.

    A consumer must be able to rely on every key being there and on no
    key being invented later: the fleet block travels through two
    endpoints and one notification card, and a field that quietly
    appears in one of them is a field the other two do not have.

    What comes out is also ready for JSON — the stale ids leave as a
    list, the timestamp as a string — and each number carries the name
    of its own unit, so no consumer can call ``agent_load`` "the number
    of agents" without the unit travelling with it.
    """
    metrics = _metrics(stale_plans=("b",))

    payload = metrics.to_dict()

    assert set(payload) == CONTRACT_KEYS

    assert payload["stale_plans"] == ["b"]
    assert isinstance(payload["plan_count"], int)
    assert isinstance(payload["over_capacity"], bool)
    assert isinstance(payload["computed_at"], str)

    assert AGENT_LOAD_LABEL == "并发任务/验证点数与轮内模型步骤（约等于子 agent 数）"
    assert ACTIVE_ENTRIES_LABEL == "活动条目数（执行与验证条目累加）"
    assert metrics.agent_load_label == AGENT_LOAD_LABEL
    assert metrics.active_entries_label == ACTIVE_ENTRIES_LABEL


# ---------------------------------------------------------------------------
# The projection is a value, not a handle
# ---------------------------------------------------------------------------


def test_the_projection_is_a_value() -> None:
    """A reading that cannot be edited cannot drift after the fact.

    The dataclass is frozen, the stale set is a tuple inside and a list
    on the wire, and the timestamp is the caller's instant with a
    timezone on it — one aggregation carries one timestamp, and the
    frontend can tell a fresh reading from a stale one.  An instant
    given without a timezone is read as UTC rather than dropped.

    And the module behind it reads no clock, no database and no ledger:
    the projection is a function of its arguments and of nothing else.
    """
    metrics = _metrics()

    assert isinstance(metrics, FleetMetrics)
    assert metrics.plan_count == 2

    with pytest.raises(AttributeError):
        metrics.plan_count = 99  # type: ignore[misc]

    stale = _metrics(stale_plans=["b", "c"])

    assert stale.stale_plans == ("b", "c")
    assert stale.to_dict()["stale_plans"] == ["b", "c"]

    parsed = datetime.fromisoformat(metrics.computed_at)

    assert parsed == NOW
    assert parsed.utcoffset() is not None
    assert metrics.to_dict()["computed_at"] == NOW.isoformat()
    assert metrics.computed_at == metrics.to_dict()["computed_at"]

    naive = datetime.fromisoformat(_metrics(now=NOW.replace(tzinfo=None)).computed_at)

    assert naive.utcoffset() == timedelta(0)

    source = Path(fleet.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)

    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            imported.add(module)
            for alias in node.names:
                imported.add(f"{module}.{alias.name}")

    assert not imported & _FORBIDDEN_IMPORTS
    assert "datetime.now" not in source
    assert "utcnow" not in source
