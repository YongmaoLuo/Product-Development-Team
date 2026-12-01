"""Integration tests: the tick counts the plans that are **working**.

Background
----------
The scheduler promises the operator that at most ``N`` plans work at
the same time, and the tick keeps that promise by asking one
question before every admission: *how many plans are working right
now?*

For a long time the answer came from the **ledger** — the scheduler's
own slot table.  The ledger records the plans that went through the
admission, and only those: ``POST /api/system/start_all``, a
verification round started directly and a plan adopted after a restart
never ask the scheduler for a slot.  Those plans are working all the
same, and a count taken from the ledger alone cannot see them.  The
consequence is the dangerous one: the ledger has a free slot, the
machine is full, and the scheduler lets one more plan in.

So the count the tick decides on is the **union** of the two sides
that can say who is working — the plan facts and the plans this
process is running itself — counted **by plan id**, so a plan that
verifies while it executes is one plan and not two.  The ledger's own
count is kept beside it as ``ledger_used``: it says how many of the
working plans went through the admission, which is a diagnostic, not
a second "used".

What this file holds down
--------------------------
1. The count is the union: the plans the ledger knows **and** the plans
   the process is running, each plan once.
2. The two numbers stay apart: ``used`` is the union, ``ledger_used``
   is the ledger's own count, and neither one is computed from the
   other.
3. The admission reads the union: with a free slot in the ledger and
   the machine full, the scheduler refuses to admit anybody.
4. The count is cheap and narrow: reading the state never touches the
   task table, which is the biggest table in the database and has
   nothing to say about who is working.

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
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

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

    def advance(self, seconds: float) -> float:
        """Move the clock forward and return the new moment."""
        self._now += float(seconds)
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

    def decisions(self) -> List[Dict[str, Any]]:
        """Every decision the sink was handed, in order."""
        return [decision for batch in self.batches for decision in batch]

    def admits(self) -> List[str]:
        """The plans the tick decided to admit, in order."""
        return [
            str(decision.get("plan_id"))
            for decision in self.decisions()
            if decision.get("action") == "admit"
        ]


# ---------------------------------------------------------------------------
# The helpers
# ---------------------------------------------------------------------------


def _iso(epoch: float) -> str:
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
) -> World:
    """Build the world a case drives.

    The plans are real plan directories; the facts about them — the
    phase, the verification round, the execution row — are written by
    the case itself, because a state that has to be reached by waiting
    is a state no case may depend on.

    ``process_plan_ids`` is the seam through which the case says which
    plans are working **in this process** — the ones that never went
    through the scheduler's admission.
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
        updated_at=_iso(BASE_EPOCH),
    )


def _verification(conn: sqlite3.Connection, plan_id: str) -> None:
    """Write the plan's verification fact: the round is running."""
    conn.execute(
        "INSERT OR REPLACE INTO plan_verification "
        "(plan_id, verification_status, round, updated_at) "
        "VALUES (?, 'running', 1, ?)",
        (plan_id, _iso(BASE_EPOCH)),
    )


def _execution(
    conn: sqlite3.Connection,
    plan_id: str,
    exec_pid: Optional[int] = None,
    exec_status: Optional[str] = None,
) -> None:
    """Write the plan's execution fact: the subprocess and its state."""
    conn.execute(
        "INSERT OR REPLACE INTO plan_execution "
        "(plan_id, project_dir, next_run_at, exec_pid, exec_status, updated_at) "
        "VALUES (?, NULL, NULL, ?, ?, ?)",
        (plan_id, exec_pid, exec_status, _iso(BASE_EPOCH)),
    )


def _working(conn: sqlite3.Connection, plan_id: str) -> None:
    """Make the plan one of the plans that are working.

    The verification side is the one that is written here: it needs no
    live process, only a running round with a fresh heartbeat — which
    is what the ledger counts.
    """
    _routing(conn, plan_id, VERIFYING)
    _verification(conn, plan_id)


def _slots(conn: sqlite3.Connection) -> List[str]:
    """The plans that hold a slot, in the order the table gives them."""
    return [
        str(row[0])
        for row in conn.execute(
            "SELECT plan_id FROM scheduler_slot ORDER BY plan_id"
        ).fetchall()
    ]


# ---------------------------------------------------------------------------
# The cases
# ---------------------------------------------------------------------------


def test_used_counts_process_only_plans(
    db_factory: Any, plan_factory: Any
) -> None:
    """The count is the union: the ledger's plans **and** the process's.

    Four plans hold compute as far as the ledger knows, and two more
    are running in this process without ever asking the scheduler for a
    slot.  The number the tick decides on is six — the ledger alone
    would have said four, and the machine is running six.
    """
    ledger_ids = ("p_l1", "p_l2", "p_l3", "p_l4")
    world = _world(
        db_factory,
        plan_factory,
        plan_ids=ledger_ids,
        capacity=6,
        process_plan_ids=lambda: ["p_proc1", "p_proc2"],
    )
    for plan_id in ledger_ids:
        _working(world.conn, plan_id)

    state = world.engine._read_state()

    assert state["used"] == 6, (
        "the count must be the union of the two sides — six plans are "
        "working: {0}".format(state["used"])
    )


def test_ledger_used_kept_separately(
    db_factory: Any, plan_factory: Any
) -> None:
    """The two numbers stay apart: the union, and the ledger's own count.

    ``used`` is what the machine is really doing; ``ledger_used`` is
    what the scheduler's slot table knows about.  Neither is computed
    from the other, and the difference between them is exactly what
    the old count could not see.
    """
    ledger_ids = ("p_l1", "p_l2", "p_l3", "p_l4")
    world = _world(
        db_factory,
        plan_factory,
        plan_ids=ledger_ids,
        capacity=6,
        process_plan_ids=lambda: ["p_proc1", "p_proc2"],
    )
    for plan_id in ledger_ids:
        _working(world.conn, plan_id)

    state = world.engine._read_state()

    assert state["ledger_used"] == 4, (
        "the ledger's own count must be kept as it is — four plans went "
        "through the admission: {0}".format(state["ledger_used"])
    )
    assert state["used"] == 6, (
        "the union must not be read off the ledger's count: {0}".format(
            state["used"]
        )
    )


def test_used_equals_ledger_used_without_process_plans(
    db_factory: Any, plan_factory: Any
) -> None:
    """With nothing running outside the scheduler, the two numbers agree.

    This is the case that has to keep working: the union of one side
    and the empty side is that side, so a scheduler that never sees a
    plan it did not start counts exactly what it always counted.
    """
    ledger_ids = ("p_l1", "p_l2", "p_l3", "p_l4")
    world = _world(
        db_factory,
        plan_factory,
        plan_ids=ledger_ids,
        capacity=6,
        process_plan_ids=lambda: [],
    )
    for plan_id in ledger_ids:
        _working(world.conn, plan_id)

    state = world.engine._read_state()

    assert state["used"] == 4
    assert state["ledger_used"] == 4
    assert state["used"] == state["ledger_used"]


def test_dual_side_plan_counts_once(
    db_factory: Any, plan_factory: Any
) -> None:
    """A plan that executes **and** verifies is one plan, not two.

    The two sides are unioned by plan id, so a plan that is working on
    both of them holds one slot and is counted once.  Counting it twice
    would say the machine is over capacity while it is not.
    """
    world = _world(
        db_factory,
        plan_factory,
        plan_ids=("p_dual",),
        capacity=6,
        process_plan_ids=lambda: ["p_proc1"],
    )
    # The plan executes (the pid is this very process, which is alive by
    # definition) and verifies at the same time.
    _routing(world.conn, "p_dual", EXECUTING)
    _execution(world.conn, "p_dual", exec_pid=os.getpid(), exec_status="running")
    _verification(world.conn, "p_dual")

    state = world.engine._read_state()

    assert state["used"] == 2, (
        "the plan on both sides is one plan, and the process's own plan "
        "is the other: {0}".format(state["used"])
    )


def test_admit_refuses_when_plan_count_full(
    db_factory: Any, plan_factory: Any
) -> None:
    """A free slot in the ledger does not make room on the machine.

    This is the case the whole change is about.  The ledger holds four
    of the six slots and two more plans are running in this process, so
    the machine is full: the union says six of six.  The seventh plan is
    waiting in the queue, and the scheduler must refuse to start it —
    the ledger's empty slot is a slot nobody may take.
    """
    ledger_ids = ("p_l1", "p_l2", "p_l3", "p_l4")
    world = _world(
        db_factory,
        plan_factory,
        plan_ids=ledger_ids + ("p_waiting",),
        capacity=6,
        process_plan_ids=lambda: ["p_proc1", "p_proc2"],
    )
    for plan_id in ledger_ids:
        _working(world.conn, plan_id)
    _routing(world.conn, "p_waiting", QUEUED)

    world.engine._run_tick()

    assert world.sink.admits() == [], (
        "the machine is full — six plans are working out of six slots — "
        "so nobody may be admitted: {0}".format(world.sink.admits())
    )
    assert "p_waiting" not in _slots(world.conn), (
        "the waiting plan must not have taken a slot"
    )


def test_admit_counts_the_new_plan(
    db_factory: Any, plan_factory: Any
) -> None:
    """An admitted plan is counted: the count goes up by one.

    The admission takes a slot and the count follows, so the tick's own
    next decision sees the plan it just let in.
    """
    world = _world(
        db_factory,
        plan_factory,
        plan_ids=("p_waiting",),
        capacity=2,
    )
    _routing(world.conn, "p_waiting", QUEUED)

    state = world.engine._read_state()
    assert state["used"] == 0

    world.engine._admit(state, "p_waiting")

    assert state["used"] == 1, (
        "the admitted plan is one more working plan: {0}".format(state["used"])
    )


def test_read_state_never_reads_plan_tasks(
    db_factory: Any, plan_factory: Any
) -> None:
    """Reading the state never touches the task table.

    The task table is the biggest one in the database and it says
    nothing about who is working: a plan with tasks is not a plan that
    holds compute.  The count is read from the facts and the process,
    and the tick runs whether or not anybody is watching — so a count
    that dragged the task table along would cost every tick.
    """
    world = _world(
        db_factory,
        plan_factory,
        plan_ids=("p_l1",),
        capacity=6,
        process_plan_ids=lambda: ["p_proc1"],
    )
    _working(world.conn, "p_l1")

    statements: List[str] = []
    world.conn.set_trace_callback(statements.append)
    try:
        world.engine._read_state()
    finally:
        world.conn.set_trace_callback(None)

    offending = [
        statement
        for statement in statements
        if "plan_tasks" in statement.lower()
    ]
    assert offending == [], (
        "the task table has nothing to say about who is working, and the "
        "tick must not pay for it: {0}".format(offending)
    )
