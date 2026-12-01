"""Integration tests: the panel's snapshot carries the cards and the fleet.

Background
----------
The panel draws two things the tick's own state does not carry: the
**card facts** — one row per plan, read out of one aggregate query —
and the **fleet reading** — how many plans are working, how much load
they carry and how many entries the backend is tracking.

Neither of them belongs in ``_read_state()``.  That method runs on
**every tick**, and a tick happens whether or not anybody is looking at
the panel: a scheduler left running overnight would aggregate the whole
plan table once a tick for a page nobody ever opened.  So the facts are
read in ``snapshot()`` — the path the panel's request goes through —
and they reach the read model through the state.

What this file holds down
--------------------------
1. **The snapshot's state carries the facts.**  One row per routing
   plan, and the fleet reading beside it — on the **state**, which is
   what the read model is given, so the cards and the fleet are
   described by the same moment.  The document's own key set belongs
   to the read model, not to the engine.
2. **The tick does not.**  ``_read_state()`` on its own reads no facts
   at all, and the panel's request reads them exactly once.
3. **A failure is not half an answer.**  When the facts cannot be read
   the snapshot raises, so the route answers with the idle document
   instead of a document whose cards are quietly missing.
4. **One aggregation, one moment.**  The fleet is built once per
   snapshot, its plan count is the very number the tick's state
   carries, and a plan whose load cannot be read is degraded to zero
   and named — the reading says which part is missing instead of
   saying the fleet carries nothing.

The cases drive the **production** engine — the store, the ledger, the
facts reader and the command executor are the real ones, on a real
SQLite file with the production schema.  Only three things are the
case's own: the clock, the lifecycle (the commands would go through it)
and the sink (it writes the decisions down and touches nothing else).

The clock is **injected**, never monkeypatched: ``time.time`` belongs
to the whole process, and a case that moved it would move it for every
other thread in it.
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import pytest

from plan_scheduler.capacity import CapacityLedger
from plan_scheduler.commands import CommandExecutor
from plan_scheduler.config import SchedulerConfig
from plan_scheduler.facts import PlanFactsReader
from plan_scheduler.store import SqliteSchedulerStore
from tests.fixtures.authority_harness import insert_plan_routing_row


#: The moment every case starts at.  It is written out rather than
#: taken from the wall clock: the clock is injected, and a case that
#: read the real time would be a case whose answer depends on when it
#: ran.
BASE_EPOCH = 7000.0

#: The protection a young run has — ``M``.  A plan inside its
#: protected window is never interrupted, whatever else is true.
MIN_RUNTIME = 600.0

#: The phase a plan is in while it waits for its turn to run.
QUEUED = "queued"

#: The phase a plan is in while its verification round is working.
VERIFYING = "verification_running"

#: The phase a plan is in while it executes.
EXECUTING = "executing"


# ---------------------------------------------------------------------------
# The doubles
# ---------------------------------------------------------------------------


class FakeClock:
    """A clock the case moves by hand.

    It is callable, because that is what the ledger, the facts reader
    and the engine ask for: ``clock()`` is "what time is it now".
    """

    def __init__(self, now: float = BASE_EPOCH) -> None:
        self._now = float(now)

    def __call__(self) -> float:
        """Return the current moment, in epoch seconds."""
        return self._now


class StaticConfigLoader:
    """A configuration loader that always answers the same snapshot."""

    def __init__(self, **overrides: Any) -> None:
        self.config = SchedulerConfig(**overrides)

    def current(self) -> SchedulerConfig:
        """Return the snapshot."""
        return self.config


class NullLifecycle:
    """The lifecycle the operator's commands would go through.

    The tick does not stop or start anything by itself — it decides,
    and the sink carries the decisions out — so the commands are the
    only thing that would ever reach the lifecycle, and no case here
    asks for one.
    """

    def start_plan(self, plan_id: str, spec: Any = None) -> Any:
        """Start the plan."""
        return None

    def stop_plan(self, plan_id: str, requeue: bool = False) -> Any:
        """Stop the plan."""
        return None

    def pause_plan(self, plan_id: str) -> Any:
        """Park the plan."""
        return None

    def requeue_plan(self, plan_id: str) -> Any:
        """Put the plan back into the waiting phase."""
        return None


class RecordingSink:
    """The exit that only says what it decided — the dry-run one.

    It writes the decisions down and touches nothing else, so a case
    can see what the tick decided without the world moving under it.
    """

    def __init__(self) -> None:
        self.batches: List[List[Dict[str, Any]]] = []

    def apply(self, decisions: Any) -> List[Dict[str, Any]]:
        """Write the decisions down and hand back what they were."""
        batch = [dict(decision) for decision in decisions]
        self.batches.append(batch)
        return batch


# ---------------------------------------------------------------------------
# The helpers
# ---------------------------------------------------------------------------


def _iso(epoch: float = BASE_EPOCH) -> str:
    """Return the moment the way the state database writes timestamps."""
    return (
        datetime.fromtimestamp(epoch, tz=timezone.utc)
        .replace(microsecond=0)
        .strftime("%Y-%m-%dT%H:%M:%SZ")
    )


def _plans_root() -> Path:
    """The plans tree the facts reader reads."""
    override = os.environ.get("PDT_PLANS_DIR")
    if override:
        return Path(override)
    import server

    return Path(server.PLANS_DIR)


def _open_db(path: Path) -> sqlite3.Connection:
    """Open a connection to the case's database with the production contract."""
    from state_machine.db.connection import open as open_db

    return open_db(path)


class World:
    """What a case drives: the engine and the collaborators around it.

    Attributes:
        engine: the engine under test.
        store: the scheduler store the case reads through.
        sink: the sink the tick's decisions go through.
        ledger: the capacity ledger — the authority on who holds compute.
        clock: the clock the case moves by hand.
        conn: the case's own connection — a **second** one on the same
            file as the engine's, so the case reads what the engine
            committed and never joins the engine's transaction.
    """

    def __init__(
        self,
        engine: Any,
        store: Any,
        sink: RecordingSink,
        ledger: Any,
        clock: FakeClock,
        conn: sqlite3.Connection,
    ) -> None:
        self.engine = engine
        self.store = store
        self.sink = sink
        self.ledger = ledger
        self.clock = clock
        self.conn = conn

    def close(self) -> None:
        """Give back the case's connection."""
        try:
            self.conn.close()
        except sqlite3.Error:  # pragma: no cover - defensive
            pass


def _world(
    db_factory: Any,
    plan_factory: Any,
    *,
    plan_ids: Tuple[str, ...] = (),
    capacity: int = 6,
    process_plan_ids: Optional[Callable[[], Iterable[str]]] = None,
    load_reader: Optional[Callable[[str], int]] = None,
) -> World:
    """Build the world a case drives.

    The plans are real plan directories; the facts about them — the
    phase, the verification round, the execution row — are written by
    the case itself, because a state that has to be reached by waiting
    is a state no case may depend on.

    ``process_plan_ids`` is the seam through which the case says which
    plans are working **in this process** — the ones that never went
    through the scheduler's admission.

    ``load_reader`` is the seam through which the case says what a
    plan carries: the number of tasks and verification points it has in
    progress.  The scheduler does not know where that number lives, so
    the case hands it in.
    """
    from plan_scheduler.engine import PlanSchedulerEngine

    database = db_factory()
    for plan_id in plan_ids:
        plan_factory(plan_id=plan_id)

    conn = _open_db(database.path)
    clock = FakeClock()
    store = SqliteSchedulerStore()
    facts = PlanFactsReader(conn, _plans_root(), clock=clock)
    ledger = CapacityLedger(store, facts, clock)
    config_loader = StaticConfigLoader(
        enabled=True,
        capacity=capacity,
        min_runtime_seconds=MIN_RUNTIME,
        tick_seconds=0.01,
        command_timeout_seconds=10.0,
    )
    commands = CommandExecutor(
        store,
        ledger,
        NullLifecycle(),
        facts=facts,
        conn=conn,
        capacity=capacity,
        min_runtime_seconds=MIN_RUNTIME,
        clock=clock,
        config_provider=config_loader,
    )
    sink = RecordingSink()

    engine = PlanSchedulerEngine(
        config_loader=config_loader,
        store=store,
        facts=facts,
        ledger=ledger,
        commands=commands,
        sink=sink,
        clock=clock,
        conn=conn,
        process_plan_ids=process_plan_ids,
        load_reader=load_reader,
    )
    return World(engine, store, sink, ledger, clock, conn)


def _routing(conn: sqlite3.Connection, plan_id: str, phase: str) -> None:
    """Write the plan's routing fact: the phase it is in."""
    # 路由行由权威 harness 写 —— 测试树里只有它写权威行。
    insert_plan_routing_row(
        conn,
        plan_id,
        replace=True,
        current_phase=phase,
        updated_at=_iso(),
    )


def _count_plan_facts(world: World, monkeypatch: Any) -> List[int]:
    """Count the reads of the card facts, without changing what they answer.

    The counter is a wrapper around the reader's own method, so the
    facts that come back are the production ones — a stand-in would
    answer a different question than the one the panel asks.
    """
    calls: List[int] = []
    original = world.engine._facts.plan_facts

    def counted() -> List[Dict[str, Any]]:
        calls.append(1)
        return original()

    monkeypatch.setattr(world.engine._facts, "plan_facts", counted)
    return calls


def _capture_state(world: World, monkeypatch: Any) -> List[Dict[str, Any]]:
    """Capture the state the read model is built from.

    The facts and the fleet travel on the **state**, and the state is
    what the read model is given — so the state is where a case looks
    for them.  The capture is a wrapper around the production builder,
    so the document that comes back is the production one.
    """
    import plan_scheduler.engine as engine_module

    states: List[Dict[str, Any]] = []
    original = engine_module.build

    def capturing(state: Any) -> Dict[str, Any]:
        states.append(state)
        return original(state)

    monkeypatch.setattr(engine_module, "build", capturing)
    return states


# ---------------------------------------------------------------------------
# 1. The snapshot carries the facts
# ---------------------------------------------------------------------------


def test_snapshot_carries_plan_facts(
    db_factory: Any, plan_factory: Any, monkeypatch: Any
) -> None:
    """The snapshot's state carries one fact row per plan, and the fleet.

    Three plans are known to the scheduler and one of them is working,
    so the state carries three fact rows and a fleet that counts one
    working plan.  The two numbers answer two different questions —
    "what plans are there" and "how many are working" — and neither is
    computed from the other.
    """
    world = _world(
        db_factory,
        plan_factory,
        plan_ids=("p_a", "p_b", "p_c"),
        capacity=6,
        process_plan_ids=lambda: ["p_proc"],
    )
    _routing(world.conn, "p_a", QUEUED)
    _routing(world.conn, "p_b", EXECUTING)
    _routing(world.conn, "p_c", VERIFYING)
    states = _capture_state(world, monkeypatch)

    world.engine.snapshot()

    assert len(states) == 1, (
        "the read model is built once per snapshot: {0}".format(len(states))
    )
    state = states[0]
    assert len(state["plan_facts"]) == 3, (
        "every routing plan is one fact row: {0}".format(
            len(state["plan_facts"])
        )
    )
    assert [row["plan_id"] for row in state["plan_facts"]] == [
        "p_a",
        "p_b",
        "p_c",
    ]
    assert state["fleet"]["plan_count"] == 1, (
        "only the plan that is working is counted — the other two are "
        "known, not running: {0}".format(state["fleet"]["plan_count"])
    )


# ---------------------------------------------------------------------------
# 2. The tick does not read the facts
# ---------------------------------------------------------------------------


def test_read_state_alone_does_not_query_plan_facts(
    db_factory: Any, plan_factory: Any, monkeypatch: Any
) -> None:
    """The tick reads no facts; the panel's request reads them once.

    The tick runs whether or not anybody is watching, so an aggregate
    query in the tick's read path would be paid for every tick by a
    scheduler nobody is looking at.  The facts belong to the panel's
    request — and to exactly one of them.
    """
    world = _world(
        db_factory,
        plan_factory,
        plan_ids=("p_a", "p_b", "p_c"),
        capacity=6,
        process_plan_ids=lambda: ["p_proc"],
    )
    calls = _count_plan_facts(world, monkeypatch)

    world.engine._read_state()

    assert calls == [], (
        "the tick's read path must not touch the card facts: {0}".format(
            calls
        )
    )

    world.engine.snapshot()

    assert len(calls) == 1, (
        "the panel's request reads the facts exactly once: {0}".format(
            len(calls)
        )
    )


# ---------------------------------------------------------------------------
# 3. A failure is not half an answer
# ---------------------------------------------------------------------------


def test_plan_facts_error_propagates(
    db_factory: Any, plan_factory: Any, monkeypatch: Any
) -> None:
    """When the facts cannot be read, the snapshot raises.

    Half a set of facts would hide the plans it did not read, and a
    hidden plan is the one failure the cards must not have.  So the
    failure travels up: the route catches it and answers with the idle
    document, and the operator sees "nothing is running" rather than a
    panel that quietly dropped somebody's plan.
    """
    world = _world(
        db_factory,
        plan_factory,
        plan_ids=("p_a",),
        capacity=6,
    )

    def boom() -> List[Dict[str, Any]]:
        raise RuntimeError("the card facts could not be read")

    monkeypatch.setattr(world.engine._facts, "plan_facts", boom)

    with pytest.raises(RuntimeError):
        world.engine.snapshot()


# ---------------------------------------------------------------------------
# 4. One aggregation, one moment
# ---------------------------------------------------------------------------


def test_fleet_is_built_once_per_snapshot(
    db_factory: Any, plan_factory: Any, monkeypatch: Any
) -> None:
    """The fleet is built once per snapshot, not once per consumer.

    Two readings of the same fleet would be two answers to "how many
    plans are working", and the two could drift apart between them.
    The projection is built once, out of the state the snapshot read.
    """
    import plan_scheduler.engine as engine_module

    world = _world(
        db_factory,
        plan_factory,
        plan_ids=("p_a",),
        capacity=6,
        process_plan_ids=lambda: ["p_proc"],
    )
    calls: List[Dict[str, Any]] = []
    original = engine_module.build_fleet_metrics

    def counted(**kwargs: Any) -> Any:
        calls.append(kwargs)
        return original(**kwargs)

    monkeypatch.setattr(engine_module, "build_fleet_metrics", counted)

    world.engine.snapshot()

    assert len(calls) == 1, (
        "the fleet is built once per snapshot: {0}".format(len(calls))
    )


def test_fleet_plan_count_is_the_states_used(
    db_factory: Any, plan_factory: Any, monkeypatch: Any
) -> None:
    """The fleet's plan count is the number the tick's state carries.

    The two are the same number read once: the panel's "used" and the
    fleet's "plan count" must not be two counts that happen to agree.
    """
    world = _world(
        db_factory,
        plan_factory,
        plan_ids=("p_a", "p_b"),
        capacity=6,
        process_plan_ids=lambda: ["p_proc1", "p_proc2"],
    )
    states = _capture_state(world, monkeypatch)

    snap = world.engine.snapshot()

    state = states[0]
    assert state["fleet"]["plan_count"] == state["used"], (
        "the fleet's plan count is the tick's own count: {0} against "
        "{1}".format(state["fleet"]["plan_count"], state["used"])
    )
    assert snap["capacity"]["used"] == state["fleet"]["plan_count"]


# ---------------------------------------------------------------------------
# 5. The load is summed, and a failure degrades
# ---------------------------------------------------------------------------


def test_agent_load_is_summed_over_the_live_plans(
    db_factory: Any, plan_factory: Any, monkeypatch: Any
) -> None:
    """The load is the sum of what the working plans carry.

    Two plans carrying five and three make a fleet load of eight: the
    numbers are added, not averaged and not capped.
    """
    loads = {"p_a": 5, "p_b": 3}
    world = _world(
        db_factory,
        plan_factory,
        plan_ids=("p_a", "p_b"),
        capacity=6,
        process_plan_ids=lambda: ["p_a", "p_b"],
        load_reader=lambda plan_id: loads[plan_id],
    )
    states = _capture_state(world, monkeypatch)

    world.engine.snapshot()

    fleet = states[0]["fleet"]
    assert fleet["agent_load"] == 8, (
        "the load is the sum over the live plans: {0}".format(
            fleet["agent_load"]
        )
    )
    assert fleet["stale_plans"] == []


def test_agent_load_degrades_a_plan_it_cannot_read(
    db_factory: Any, plan_factory: Any, monkeypatch: Any
) -> None:
    """A plan whose load cannot be read counts zero, and is named.

    One unreadable plan must not take the whole reading down: the
    other plan still counts, the failed one counts zero, and its id
    comes back so the operator can see whose contribution is missing.
    """
    def reader(plan_id: str) -> int:
        if plan_id == "p_bad":
            raise OSError("the plan's directory is unreadable")
        return 2

    world = _world(
        db_factory,
        plan_factory,
        plan_ids=("p_good", "p_bad"),
        capacity=6,
        process_plan_ids=lambda: ["p_good", "p_bad"],
        load_reader=reader,
    )
    states = _capture_state(world, monkeypatch)

    world.engine.snapshot()

    fleet = states[0]["fleet"]
    assert fleet["agent_load"] == 2, (
        "the plan that could not be read counts zero: {0}".format(
            fleet["agent_load"]
        )
    )
    assert fleet["stale_plans"] == ["p_bad"]
