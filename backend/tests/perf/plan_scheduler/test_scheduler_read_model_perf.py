"""The scheduler's read model: what a panel read costs does not grow with
the number of plans.

What this file holds down
-------------------------
The operator's panel draws a card per plan, and a card is made of facts:
the phase the plan is in, how many tasks it carries, whether it is
executing, whether it is verifying, when it started, and the directory it
works in.  Those facts are read by
:meth:`plan_scheduler.facts.PlanFactsReader.plan_facts`, and this file
pins the **shape** of that read:

1. **One read per panel request.**  A request for the read model
   (``GET /api/scheduler/state``) reads the facts exactly once — not
   twice, and not once per plan.
2. **No read without a panel request.**  The scheduler ticks whether or
   not anybody is looking at the panel, so a facts read in the tick's own
   read path would be paid for by a scheduler nobody is watching: five
   ticks read the facts zero times.
3. **The query count does not grow with the plan count.**  Ten plans and
   fifty plans cost the same number of SQL statements to read the card
   facts.  The facts' cost is a property of the panel, not of how many
   plans it happens to show.
4. **The tasks are counted by one aggregate.**  The task count comes out
   of a single ``GROUP BY`` aggregate — one statement for every plan,
   not one statement per plan.
5. **A folded card costs nothing.**  The panel polls every five seconds,
   and a folded card is not asked for its plan's status: three ticks of a
   panel holding several running plans issue no ``/api/plan/<id>/status``
   request at all.

What is measured here
---------------------
The claim is about the **card facts** — the read model this plan's work
introduced — and about the requests the page makes.  The panel's other
reads belong to the code that owns them: the queue's own per-plan
lookups are not part of the facts, and a claim about "all the SQL the
panel runs" would not be true of them.  So the statement counts below
are the counts of the facts read, and the panel's own read is measured
as well to show that the facts are counted by one statement there too.


Why the structure and not the clock
-----------------------------------
The decision this file follows is the test decision point 9 — a
**structural** assertion is the contract, and the wall clock is the
backstop.  A query count is a fact about the code; a duration is a fact
about the machine the code happened to run on.  So the wall-clock budget
below is written as a test constant, it is deliberately generous, and it
says what it is: 门禁目标，不是性能承诺 — *a gate target, not a performance
promise*.  It exists to catch a read that has become qualitatively slow;
it is not a claim about how fast this code is, and it is not the thing
that would catch a regression here.  The query counts would.

The one aggregate is the architecture's own decision (decision point 1):
the facts are read out of one grouped query rather than one query per
plan, so the panel's cost is a property of the panel.

How the counts are taken
------------------------
* **Requests** are counted at the HTTP boundary: a real
  ``GET /api/scheduler/state`` against the mounted application.
* **Facts reads** are counted by wrapping the reader's own
  :meth:`~plan_scheduler.facts.PlanFactsReader.plan_facts` — the facts
  that come back are the production ones.
* **SQL statements** are counted by SQLite's own trace callback, so the
  number is the number of statements the database was actually asked to
  run.
* **Browser requests** are counted by the real ``frontend/app.js``, driven
  under Node with a small DOM stand-in and a recording ``fetch``.  The
  frontend is the only place where a per-plan request could be issued,
  so it is the only place the claim can be checked.

Why the frontend is driven under Node
-------------------------------------
The repository has no JavaScript test harness, and the browser suites are
gated behind a real browser.  The claim this file makes about the
frontend — *a folded panel asks for no plan's status* — is a claim about
what the page **requests**, so it is checked against the page's own code
with its ``fetch`` recorded, rather than by reading the source and
counting the strings in it.  A source reading would pass just as well
when the request were issued under a different name.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

import pytest


#: This file is a **performance** gate, not a functional one.  The marker
#: is what keeps it out of the parallel lane: a case that measures the
#: clock must not share a runner with eight other workers, or it
#: measures the runner.  CI runs it in the serial lane instead
#: (``-m "time_sensitive or perf"``).
pytestmark = pytest.mark.perf


_BACKEND_DIR = Path(__file__).resolve().parents[3]
_REPO_ROOT = Path(__file__).resolve().parents[4]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from plan_scheduler.capacity import CapacityLedger  # noqa: E402
from plan_scheduler.commands import CommandExecutor  # noqa: E402
from plan_scheduler.config import SchedulerConfig  # noqa: E402
from plan_scheduler.engine import PlanSchedulerEngine  # noqa: E402
from plan_scheduler.facts import PlanFactsReader  # noqa: E402
from plan_scheduler.fleet import (  # noqa: E402
    ACTIVE_ENTRIES_LABEL,
    AGENT_LOAD_LABEL,
)
from plan_scheduler.snapshot import CAPACITY_SOURCE_CONFIG  # noqa: E402
from plan_scheduler.store import SqliteSchedulerStore  # noqa: E402
from plan_state import phase_label  # noqa: E402

# ``_format_duration`` is the server's own duration word, imported under
# its private name for the same reason ``plan_scheduler.snapshot``
# imports it that way: there is one formatter, and a second one here
# would be a second answer to "how long has this plan been at it".
from plan_status import (  # noqa: E402
    CAPACITY_FREE_LABEL,
    CAPACITY_OCCUPIED_LABEL,
    NEVER_RAN_LABEL,
    _format_duration,
)
from tests.fixtures.authority_harness import insert_plan_routing_row  # noqa: E402


#: The endpoint the operator's panel polls.  It is the **only** read the
#: panel needs: the cards, the queue, the running plans and the fleet
#: all come out of this one document.
PANEL_PATH = "/api/scheduler/state"

#: The wall-clock budget for one panel read of the larger world.
#:
#: 门禁目标，不是性能承诺 —— *a gate target, not a performance promise*.
#: The number below is deliberately far larger than the read it guards:
#: the read is a handful of grouped queries over a few dozen rows, and
#: the budget is here to catch a read that has become *qualitatively*
#: slow (a query per plan, a table scanned per card, a sleep on the
#: path).  It is not a claim about how fast this code runs — the machine
#: this runs on is not the machine it was written on, and a budget that
#: tight would be a statement about the runner rather than about the
#: code.  The query counts in the cases below are the contract; this is
#: the backstop behind them.
PANEL_READ_BUDGET_SECONDS = 5.0

#: The moment every case starts at.  It is written out rather than taken
#: from the wall clock: the clock is injected, and a case that read the
#: real time would be a case whose answer depends on when it ran.
BASE_EPOCH = 7000.0

#: The phase a plan is in while it waits for its turn to run.
QUEUED = "queued"

#: How many tasks each plan in the world carries.  More than one, so a
#: count that came out of a join fan-out would be visible as a wrong
#: number and not only as a wrong query count.
TASKS_PER_PLAN = 4

#: The number of plans in the smaller of the two worlds.
SMALL_WORLD = 10

#: The number of plans in the larger one.  Five times as many, so a cost
#: that grows with the plan count cannot hide behind the rounding.
LARGE_WORLD = 50

#: How many ticks the "nobody is looking" case runs.
TICKS_WITHOUT_PANEL = 5

#: How many ticks the folded-panel case runs.
COLLAPSED_TICKS = 3

#: How many running plans the folded panel is given.  More than one, so
#: that "the panel asks for no plan's status" is a statement about the
#: number of plans and not about the number one.
COLLAPSED_RUNNING_PLANS = 5

#: How many queued plans the folded panel is given, for the same reason.
COLLAPSED_QUEUED_PLANS = 3

#: The phase the working plans are in.  ``executing`` is one of the
#: phases the scheduler calls **active**, so a plan in it is drawn in
#: the working group — and the group is what the card's own attribute
#: says, so the phase and the group have to agree.
COLLAPSED_RUNNING_PHASE = "executing"

#: The phase the waiting plans are in.  It is neither terminal nor
#: active, so a plan in it is drawn in the waiting group.
COLLAPSED_QUEUED_PHASE = QUEUED

#: How long the working plans have been at it, in seconds.  The number
#: is made up on purpose — this case is about the **requests**, not
#: about the clock — and it is written down rather than read off the
#: wall clock, for the same reason every other moment in this file is.
COLLAPSED_RUNTIME_SECONDS = 12

#: The slots the panel is given.  It is larger than the number of
#: working plans, so the panel is not over capacity.
COLLAPSED_CAPACITY = 6

#: The reason the waiting plans are waiting, in the scheduler's own
#: closed vocabulary (see ``plan_scheduler.policy.REASONS``).
COLLAPSED_QUEUE_REASON = "waiting_for_slot"


# ---------------------------------------------------------------------------
# The doubles
# ---------------------------------------------------------------------------


class _StaticConfig:
    """A configuration loader that always answers the same snapshot."""

    def __init__(self, **overrides: Any) -> None:
        self.config = SchedulerConfig(**overrides)

    def current(self) -> SchedulerConfig:
        """Return the snapshot."""
        return self.config


class _NullLifecycle:
    """The lifecycle the operator's commands would go through.

    The tick decides; the sink carries the decisions out.  Nothing here
    starts or stops anything, so a case can drive the tick without
    spawning a process.
    """

    def start_plan(self, plan_id: str, spec: Any = None) -> Any:
        """Do nothing."""
        return None

    def stop_plan(self, plan_id: str, requeue: bool = False) -> Any:
        """Do nothing."""
        return None

    def pause_plan(self, plan_id: str) -> Any:
        """Do nothing."""
        return None

    def requeue_plan(self, plan_id: str) -> Any:
        """Do nothing."""
        return None


class _RecordingSink:
    """The sink the tick's decisions go to: written down, nothing else."""

    def __init__(self) -> None:
        self.batches: List[List[Dict[str, Any]]] = []

    def apply(self, decisions: Any) -> List[Dict[str, Any]]:
        """Remember the decisions and hand back what they produced."""
        batch = [dict(decision) for decision in decisions]
        self.batches.append(batch)
        return batch


class _FixedClock:
    """A clock the case moves by hand — or, here, never moves at all."""

    def __init__(self, now: float = BASE_EPOCH) -> None:
        self._now = float(now)

    def __call__(self) -> float:
        """Return the current moment, in epoch seconds."""
        return self._now


class _World:
    """What a case drives: the engine and the collaborators around it.

    Attributes:
        engine: the engine under test.
        reader: the facts reader — the one whose ``plan_facts`` the
            cases count.
        conn: the case's own connection on the case's own database.
        plans_root: the plans tree the reader reads.
    """

    def __init__(
        self,
        engine: PlanSchedulerEngine,
        reader: PlanFactsReader,
        conn: sqlite3.Connection,
        plans_root: Path,
    ) -> None:
        self.engine = engine
        self.reader = reader
        self.conn = conn
        self.plans_root = plans_root

    def close(self) -> None:
        """Give back the case's connection."""
        try:
            self.conn.close()
        except sqlite3.Error:  # pragma: no cover - defensive
            pass


# ---------------------------------------------------------------------------
# The world
# ---------------------------------------------------------------------------


def _iso(epoch: float) -> str:
    """Return the moment the way the state database writes timestamps."""
    return (
        datetime.fromtimestamp(epoch, tz=timezone.utc)
        .replace(microsecond=0)
        .strftime("%Y-%m-%dT%H:%M:%SZ")
    )


def _plan_ids(count: int) -> List[str]:
    """The names of *count* plans, in a stable order."""
    return ["p_%02d" % (index,) for index in range(count)]


def _open_database(path: Path) -> sqlite3.Connection:
    """Open the case's database with the production schema on it."""
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate

    conn = open_db(path)
    migrate(conn)
    return conn


def _world(
    root: Path,
    plan_ids: Sequence[str],
    *,
    tasks_per_plan: int = TASKS_PER_PLAN,
    capacity: int = 6,
) -> _World:
    """Build the world a case drives.

    The plans are real plan directories and real rows: a routing row
    that says the plan is waiting, an execution row that says it is not
    due yet, and the tasks it carries.  The plans are **not** due, so a
    tick leaves them alone and a case measures the read rather than the
    admission.

    The database is the production schema on a real file, and the
    reader, the store, the ledger and the engine are the production
    ones.  Only three things are the case's own: the clock, the
    lifecycle (the commands would go through it) and the sink (it writes
    the decisions down and touches nothing else).
    """
    root.mkdir(parents=True, exist_ok=True)
    plans_root = root / "plans"
    plans_root.mkdir(parents=True, exist_ok=True)

    conn = _open_database(root / "state.db")
    now = BASE_EPOCH
    later = _iso(now + 3600.0)

    for plan_id in plan_ids:
        plan_dir = plans_root / plan_id
        plan_dir.mkdir(parents=True, exist_ok=True)
        (plan_dir / "prd.json").write_text(
            json.dumps(
                {
                    "title": "Plan %s" % (plan_id,),
                    "overview": "A minimal plan written by the perf gate.",
                    "constraints": "",
                    "acceptance": "",
                    "decision_points": [],
                }
            ),
            encoding="utf-8",
        )
        # 路由行由权威 harness 写 —— 测试树里只有它写权威行。
        insert_plan_routing_row(
            conn,
            plan_id,
            replace=True,
            current_phase=QUEUED,
            updated_at=_iso(now),
        )
        conn.execute(
            "INSERT OR REPLACE INTO plan_execution "
            "(plan_id, next_run_at, project_dir, updated_at) "
            "VALUES (?, ?, ?, ?)",
            (plan_id, later, str(plan_dir), _iso(now)),
        )
        for index in range(tasks_per_plan):
            conn.execute(
                "INSERT INTO plan_tasks (plan_id, task_id, status, updated_at) "
                "VALUES (?, ?, ?, ?)",
                (
                    plan_id,
                    "%s_t%02d" % (plan_id, index),
                    "pending",
                    _iso(now),
                ),
            )

    clock = _FixedClock(now)
    store = SqliteSchedulerStore()
    reader = PlanFactsReader(conn, plans_root, clock=clock)
    ledger = CapacityLedger(store, reader, clock)
    config_loader = _StaticConfig(
        enabled=True,
        capacity=capacity,
        min_runtime_seconds=600.0,
        tick_seconds=0.01,
        command_timeout_seconds=10.0,
    )
    commands = CommandExecutor(
        store,
        ledger,
        _NullLifecycle(),
        facts=reader,
        conn=conn,
        capacity=capacity,
        min_runtime_seconds=600.0,
        clock=clock,
        config_provider=config_loader,
    )
    engine = PlanSchedulerEngine(
        config_loader=config_loader,
        store=store,
        facts=reader,
        ledger=ledger,
        commands=commands,
        sink=_RecordingSink(),
        clock=clock,
        conn=conn,
    )
    return _World(engine, reader, conn, plans_root)


# ---------------------------------------------------------------------------
# The counters
# ---------------------------------------------------------------------------


def _count_facts_reads(reader: PlanFactsReader) -> List[int]:
    """Count the reads of the card facts, without changing what they answer.

    The counter is a wrapper around the reader's own method, so the
    facts that come back are the production ones — a stand-in would
    answer a different question than the one the panel asks.
    """
    calls: List[int] = []
    original = reader.plan_facts

    def counted() -> List[Dict[str, Any]]:
        calls.append(1)
        return original()

    reader.plan_facts = counted  # type: ignore[method-assign]
    return calls


def _trace_sql(conn: sqlite3.Connection) -> List[str]:
    """Return the list the database's own trace callback writes into.

    SQLite reports every statement it is asked to run, so the length of
    this list is the number of statements the read cost — not the
    number of statements somebody believes were run.
    """
    statements: List[str] = []
    conn.set_trace_callback(statements.append)
    return statements


def _untrace_sql(conn: sqlite3.Connection) -> None:
    """Stop tracing."""
    conn.set_trace_callback(None)


def _task_statements_in_panel(world: "_World") -> List[str]:
    """The statements the panel's own read runs that read the tasks.

    The panel is the engine's snapshot, so this traces the whole read
    the page asks for and keeps the statements that mention the tasks.
    The count of those is the count the panel pays for the task counts
    it puts on the cards.
    """
    statements = _trace_sql(world.conn)
    try:
        world.engine.snapshot()
    finally:
        _untrace_sql(world.conn)
    return [sql for sql in statements if "plan_tasks" in sql]


def _enclosing_parenthesised(sql: str, index: int) -> str:
    """Return the parenthesised group of *sql* that contains *index*.

    The sub-select that counts the tasks is the group the word
    ``plan_tasks`` sits in, and the group's own ``GROUP BY`` clauses are
    the aggregates that count them.  The group is found by walking the
    parentheses out from the word, so a ``COUNT(*)`` inside it does not
    end the walk early.
    """
    depth = 0
    start = -1
    for position in range(index, -1, -1):
        char = sql[position]
        if char == ")":
            depth += 1
        elif char == "(":
            if depth == 0:
                start = position
                break
            depth -= 1
    if start < 0:
        return ""

    depth = 0
    for position in range(start, len(sql)):
        char = sql[position]
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return sql[start : position + 1]
    return sql[start:]


@contextlib.contextmanager
def _panel_client(engine: PlanSchedulerEngine) -> Iterator[Any]:
    """Answer ``GET /api/scheduler/state`` with *engine*'s read model.

    The request goes through the **mounted application** — a real
    request, not a direct call into the route — because the thing under
    test is what the operator's panel actually asks for.  The engine
    handle on the application state is put back the way it was found.

    The read model is **cached** for a few seconds (2026-12-18: the
    panel's polls were each rebuilding the whole document, and the
    pileup of those rebuilds is what took the backend down), so the
    cache is dropped on the way in: a case that measures a read wants
    to measure a read, not the answer to the request before it.
    """
    from fastapi.testclient import TestClient

    import server

    app = server.app
    missing = object()
    previous = getattr(app.state, "scheduler_engine", missing)
    app.state.scheduler_engine = engine
    server.invalidate_scheduler_state_cache()
    try:
        with TestClient(app) as client:
            yield client
    finally:
        if previous is missing:
            delattr(app.state, "scheduler_engine")
        else:
            app.state.scheduler_engine = previous


# ---------------------------------------------------------------------------
# 1. One read per panel request
# ---------------------------------------------------------------------------


def test_one_plan_facts_call_per_panel_request(tmp_path: Path) -> None:
    """A request for the read model reads the card facts exactly once.

    The panel draws one card per plan, and every card is made of the
    same facts.  A reader that asked the database once per plan would
    make the page's cost grow with the number of plans; a reader that
    asked twice would make every poll pay for two answers to the same
    question.  One request, one read.

    Two requests are made, and the count grows by exactly one per
    request: the read belongs to the request, and it is not paid once
    for the whole session.

    The read model is **cached** for a few seconds (2026-12-18), so the
    second request is answered out of the cache and reads no facts at
    all — that is the point of the cache, and it is what the panel
    actually gets.  The read still belongs to the **request** that
    computes it, so the second request here is made against a dropped
    cache: the count grows by exactly one, again.  A reader that read
    the facts twice for one request, or not at all for one that
    computed a fresh read model, would fail here.
    """
    world = _world(tmp_path / "world", _plan_ids(SMALL_WORLD))
    try:
        calls = _count_facts_reads(world.reader)

        with _panel_client(world.engine) as client:
            first = client.get(PANEL_PATH)
            assert first.status_code == 200, (
                "the panel's request was not answered: %d %s"
                % (first.status_code, first.text[:400])
            )
            assert len(calls) == 1, (
                "one panel request read the facts %d times, not once: %r"
                % (len(calls), calls)
            )

            # The cache is dropped before the second request, so the
            # second request is one that **computes** the read model: the
            # read belongs to the request that computes it, and it is not
            # paid once for the whole session.
            import server

            server.invalidate_scheduler_state_cache()

            second = client.get(PANEL_PATH)
            assert second.status_code == 200, (
                "the second panel request was not answered: %d %s"
                % (second.status_code, second.text[:400])
            )

        assert len(calls) == 2, (
            "two panel requests, each of which computed the read model, "
            "read the facts %d times, not once each: %r"
            % (len(calls), calls)
        )
    finally:
        world.close()


# ---------------------------------------------------------------------------
# 2. No read without a panel request
# ---------------------------------------------------------------------------


def test_no_plan_facts_without_panel_request(tmp_path: Path) -> None:
    """Five ticks with nobody watching read the card facts zero times.

    The tick runs whether or not anybody is looking at the panel.  A
    facts read in the tick's read path would be paid for by a
    scheduler nobody is watching — and a scheduler left running
    overnight would aggregate the whole plan table once a tick for a
    page that was never opened.  So the facts belong to the panel's
    request, and to that one.

    The ticks are counted as well as the reads: a case that ran no tick
    at all would answer "zero reads" for the wrong reason.
    """
    world = _world(tmp_path / "world", _plan_ids(SMALL_WORLD))
    try:
        calls = _count_facts_reads(world.reader)

        for _ in range(TICKS_WITHOUT_PANEL):
            world.engine._run_tick()

        assert world.engine.ticks == TICKS_WITHOUT_PANEL, (
            "the ticks did not run: %d of %d"
            % (world.engine.ticks, TICKS_WITHOUT_PANEL)
        )
        assert calls == [], (
            "the tick's read path touched the card facts: %r" % (calls,)
        )
    finally:
        world.close()


# ---------------------------------------------------------------------------
# 3. The query count does not grow with the plan count
# ---------------------------------------------------------------------------


def test_query_count_independent_of_plan_count(tmp_path: Path) -> None:
    """Ten plans and fifty plans cost the same number of SQL statements.

    The card facts are a property of the panel, not of the number of
    plans the panel shows.  If the statements that read them grew with
    the plan count, then the operator's page would get slower as the
    operator's work grows — and a scheduler with fifty plans would be a
    scheduler whose panel cannot be opened.

    Both worlds are read the same way, and the number of statements is
    counted by SQLite's own trace.  The two counts must be equal, and
    they must be equal *while the worlds differ*: a case where both
    worlds read nothing at all would agree with everything.

    The panel's own read is measured as well, because the facts are
    read as part of it.  Whatever else the panel asks the database,
    the tasks are counted by one statement there too, and that
    statement is the same one whether the world holds ten plans or
    fifty — that is the shape the arch decision pinned down: one
    aggregate, not one query per plan.
    """
    small = _world(tmp_path / "small", _plan_ids(SMALL_WORLD))
    large = _world(tmp_path / "large", _plan_ids(LARGE_WORLD))
    try:
        small_statements = _trace_sql(small.conn)
        small_started = time.monotonic()
        small_facts = small.reader.plan_facts()
        small_elapsed = time.monotonic() - small_started
        _untrace_sql(small.conn)

        large_statements = _trace_sql(large.conn)
        large_started = time.monotonic()
        large_facts = large.reader.plan_facts()
        large_elapsed = time.monotonic() - large_started
        _untrace_sql(large.conn)

        assert len(small_facts) == SMALL_WORLD, (
            "the small world did not read %d plans: %d"
            % (SMALL_WORLD, len(small_facts))
        )
        assert len(large_facts) == LARGE_WORLD, (
            "the large world did not read %d plans: %d"
            % (LARGE_WORLD, len(large_facts))
        )
        assert small_statements, (
            "the trace caught no statement at all, so the count below "
            "would agree with anything"
        )
        assert len(small_statements) == len(large_statements), (
            "the read cost grew with the plan count: %d statements for "
            "%d plans, %d for %d plans"
            % (
                len(small_statements),
                SMALL_WORLD,
                len(large_statements),
                LARGE_WORLD,
            )
        )

        # The same question asked of the panel's own read: the facts
        # are counted by one statement there, in either world.
        small_panel = _task_statements_in_panel(small)
        large_panel = _task_statements_in_panel(large)
        assert len(small_panel) == 1 and len(large_panel) == 1, (
            "the panel read the tasks with %d statements in the %d-plan "
            "world and %d in the %d-plan world, not one in each: %r"
            % (
                len(small_panel),
                SMALL_WORLD,
                len(large_panel),
                LARGE_WORLD,
                large_panel,
            )
        )

        # The wall clock is the backstop, not the contract: a read that
        # has become qualitatively slow is caught here, and the number
        # it is caught on is a gate target rather than a promise.
        assert large_elapsed <= PANEL_READ_BUDGET_SECONDS, (
            "reading %d plans took %.3f s, over the %.1f s budget "
            "(the small world took %.3f s)"
            % (
                LARGE_WORLD,
                large_elapsed,
                PANEL_READ_BUDGET_SECONDS,
                small_elapsed,
            )
        )
    finally:
        small.close()
        large.close()


# ---------------------------------------------------------------------------
# 4. The tasks are counted by one aggregate
# ---------------------------------------------------------------------------


def test_single_aggregate_for_tasks(tmp_path: Path) -> None:
    """The task count comes out of one grouped aggregate, not one query
    per plan.

    The panel shows how many tasks a plan carries.  A plan has many of
    them, so counting them after the joins would multiply the count by
    the number of execution and verification rows the plan also has —
    and counting them with one query per plan would make the panel's
    cost grow with the number of plans.

    So the count comes out of a single ``GROUP BY`` aggregate over
    ``plan_tasks``, and this case says so three ways: one statement is
    run, that statement's task aggregate holds exactly one ``GROUP BY``,
    and the count it produces is the true number of tasks.
    """
    world = _world(tmp_path / "world", _plan_ids(SMALL_WORLD))
    try:
        statements = _trace_sql(world.conn)
        facts = world.reader.plan_facts()
        _untrace_sql(world.conn)

        assert len(statements) == 1, (
            "the facts were read with %d statements, not one: %r"
            % (len(statements), statements)
        )

        sql = statements[0]
        assert "plan_tasks" in sql, (
            "the one statement does not read the tasks at all: %r" % (sql,)
        )

        group = _enclosing_parenthesised(sql, sql.index("plan_tasks"))
        assert group, (
            "the tasks are read outside any grouped sub-select: %r" % (sql,)
        )
        assert len(re.findall(r"group\s+by", group, re.IGNORECASE)) == 1, (
            "the task aggregate holds %d GROUP BY clauses, not one: %r"
            % (
                len(re.findall(r"group\s+by", group, re.IGNORECASE)),
                group,
            )
        )

        counts = {row["plan_id"]: row["task_count"] for row in facts}
        assert len(counts) == SMALL_WORLD, (
            "the facts did not carry one row per plan: %d" % (len(counts),)
        )
        wrong = {
            plan_id: count
            for plan_id, count in counts.items()
            if count != TASKS_PER_PLAN
        }
        assert not wrong, (
            "the aggregate counted %r tasks for the plans that carry %d "
            "each: %r" % (wrong, TASKS_PER_PLAN, counts)
        )
    finally:
        world.close()


# ---------------------------------------------------------------------------
# 5. A folded card costs nothing
# ---------------------------------------------------------------------------


#: The harness that drives the real frontend under Node.
#:
#: It loads ``frontend/app.js`` into a fresh context with a small DOM
#: stand-in, records every request the page makes through ``fetch``,
#: and runs the panel's own poll a few times.  The DOM stand-in is
#: deliberately thin: the panel's poll draws its cards and asks for
#: nothing per card, and the question this file asks is about the
#: **requests**, not about the pixels.
#:
#: The read model it serves is the one the server sends: the cards come
#: out of ``plans`` — one row per plan, each row naming the group the
#: card is drawn in — and the words on the rows are the server's own
#: (see :func:`_collapsed_words`).  The panel draws **one list**,
#: ``#scheduler-plan-list``; the two card containers it used to have
#: are no longer in the markup, so a harness that looked for them would
#: be looking for a page that does not exist any more.
_COLLAPSED_HARNESS = r"""
"use strict";

const fs = require("fs");
const vm = require("vm");

const appPath = process.argv[2];
const ticks = Number(process.argv[3] || "3");
const runningPlans = Number(process.argv[4] || "1");
const queuedPlans = Number(process.argv[5] || "1");
/* The words the read model carries are the server's own: the phase
   labels, the capacity words, the fleet's units and the moments are
   read out of the server's tables and handed to the harness, so the
   fixture cannot drift from the vocabulary the page is really given. */
const words = JSON.parse(process.argv[6] || "{}");
const source = fs.readFileSync(appPath, "utf8");

const requests = [];

function makeClassList() {
    const classes = new Set();
    return {
        add(name) { classes.add(String(name)); },
        remove(name) { classes.delete(String(name)); },
        contains(name) { return classes.has(String(name)); },
        toggle(name, force) {
            const on = force === undefined ? !classes.has(String(name))
                : Boolean(force);
            if (on) { classes.add(String(name)); }
            else { classes.delete(String(name)); }
            return on;
        },
    };
}

function makeElement(tag) {
    return {
        tagName: String(tag || "div").toUpperCase(),
        textContent: "",
        innerHTML: "",
        value: "",
        dataset: {},
        style: {},
        classList: makeClassList(),
        children: [],
        addEventListener() {},
        removeEventListener() {},
        appendChild(child) { this.children.push(child); return child; },
        remove() {},
        setAttribute() {},
        getAttribute() { return null; },
        querySelector() { return null; },
        querySelectorAll() { return []; },
        closest() { return null; },
        focus() {},
        blur() {},
        getBoundingClientRect() {
            return {top: 0, left: 0, width: 0, height: 0};
        },
    };
}

const elements = new Map();
function elementFor(selector) {
    const key = String(selector);
    if (!elements.has(key)) { elements.set(key, makeElement("div")); }
    return elements.get(key);
}

const documentShim = {
    hidden: false,
    body: makeElement("body"),
    documentElement: makeElement("html"),
    querySelector(selector) { return elementFor(selector); },
    querySelectorAll() { return []; },
    /* The page asks for its elements by id as well as by selector —
       the review queue's three groups are found this way — so the
       stand-in answers that question too.  Without it the render path
       throws, the read is caught as a failure, and the panel ends the
       tick in its error state with nothing on screen: the case would
       then say something about the error state instead of about the
       requests. */
    getElementById(id) { return elementFor("#" + String(id)); },
    addEventListener() {},
    removeEventListener() {},
    createElement(tag) { return makeElement(tag); },
    createTextNode(text) { return {textContent: String(text)}; },
};

const windowShim = {
    document: documentShim,
    addEventListener() {},
    removeEventListener() {},
    location: {href: "http://localhost/", origin: "http://localhost"},
    localStorage: {
        getItem() { return null; },
        setItem() {},
        removeItem() {},
    },
    sessionStorage: {
        getItem() { return null; },
        setItem() {},
        removeItem() {},
    },
};

/* The read model the panel is given: a handful of working plans and a
   handful of waiting ones, so there are cards to fold and cards to
   fold them on.  The number of plans matters here: a panel that asked
   for one status per plan would spend one request per plan per tick,
   and the case below says it does not.

   The document is the one the server sends.  The cards are the rows of
   ``plans`` — one row per plan, each row carrying the group it is
   drawn in, the phase the **server** named and the two measurements
   the server measured — because that is where the panel reads them
   from: it draws one list, and the two card containers it used to
   have are gone from the markup.  The rows of the two older views are
   carried along, so the document does not contradict itself: the same
   plans, said in the two projections the server still publishes. */
function cardRow(planId, span, phase, label, runtime, capacity) {
    return {
        plan_id: planId,
        plan_name: planId,
        span: span,
        phase: phase,
        label: label,
        runtime: runtime,
        capacity: capacity,
    };
}

function snapshot() {
    const plans = [];
    const running = [];
    const queue = [];

    for (let index = 0; index < runningPlans; index += 1) {
        const planId = "fixture-running-" + index;
        plans.push(cardRow(
            planId,
            "running",
            words.running_phase,
            words.running_label,
            {
                elapsed_sec: words.runtime_seconds,
                label: words.runtime_label,
                has_run: true,
            },
            {occupied: true, label: words.capacity_occupied_label}
        ));
        running.push({
            plan_id: planId,
            acquired_at: words.acquired_at,
            elapsed_sec: 0,
            running_sec: words.runtime_seconds,
            started_at: words.started_at,
            evictable: false,
            workspace: null,
            priority: 0,
            phase: words.running_phase,
        });
    }

    for (let index = 0; index < queuedPlans; index += 1) {
        const planId = "fixture-queued-" + index;
        plans.push(cardRow(
            planId,
            "queued",
            words.queued_phase,
            words.queued_label,
            {
                elapsed_sec: null,
                label: words.never_ran_label,
                has_run: false,
            },
            {occupied: false, label: words.capacity_free_label}
        ));
        queue.push({
            position: index + 1,
            plan_id: planId,
            seq: index + 1,
            priority: 0,
            promote_order: null,
            due: true,
            reason: words.queue_reason,
            phase: words.queued_phase,
        });
    }

    return {
        capacity: {
            total: words.capacity_total,
            used: runningPlans,
            source: words.capacity_source,
            queue: queuedPlans,
        },
        queue_length: queue.length,
        over_capacity: runningPlans > words.capacity_total,
        queue: queue,
        running: running,
        plans: plans,
        fleet: {
            plan_count: runningPlans,
            ledger_used: runningPlans,
            capacity: words.capacity_total,
            queue: queuedPlans,
            over_capacity: runningPlans > words.capacity_total,
            high_load: false,
            agent_load: runningPlans,
            agent_load_label: words.agent_load_label,
            active_entries: runningPlans,
            active_entries_label: words.active_entries_label,
            stale_plans: [],
            computed_at: words.generated_at,
        },
        waiting: [],
        parked: [],
        stopping: [],
        review_queue: {pr_merge: [], hitl: [], approval: []},
        finishing_plans: [],
        generated_at: words.generated_at,
    };
}

async function fetchShim(url, options) {
    const path = String(url).split("?")[0];
    requests.push({
        url: String(url),
        path: path,
        method: (options && options.method) || "GET",
    });
    let body = {};
    if (path === "/api/scheduler/state") { body = snapshot(); }
    else if (path === "/api/system/active") { body = {total_active: 0}; }
    else if (path === "/api/plans") { body = []; }
    return {
        ok: true,
        status: 200,
        statusText: "OK",
        json: async () => body,
        text: async () => JSON.stringify(body),
    };
}

const context = vm.createContext({
    document: documentShim,
    window: windowShim,
    location: windowShim.location,
    fetch: fetchShim,
    console: console,
    setTimeout: setTimeout,
    clearTimeout: clearTimeout,
    setInterval: setInterval,
    clearInterval: clearInterval,
    navigator: {userAgent: "pdt-perf-harness"},
});

vm.runInContext(source, context, {filename: appPath});

(async () => {
    for (let tick = 0; tick < ticks; tick += 1) {
        await vm.runInContext("refreshScheduler()", context);
    }
    process.stdout.write(JSON.stringify({
        requests: requests,
        /* The panel's one list: the cards the tick drew. */
        plan_list: elementFor("#scheduler-plan-list").innerHTML,
    }));
})().catch((err) => {
    process.stderr.write(String((err && err.stack) || err));
    process.exit(1);
});
"""


def _collapsed_words() -> Dict[str, Any]:
    """Return the words the read model carries, taken from the server.

    The panel is given the server's **own** words: the label of a
    phase, the word that says whether a plan occupies a slot, the unit
    the fleet's two numbers are counted in, and the moments the rows
    are measured against.  They are read out of the tables the server
    reads them out of and handed to the harness, so the fixture cannot
    drift from the vocabulary the page is really given — and the test
    writes no label of its own: a label the test made up would be a
    second answer to a question the server already answers.
    """
    return {
        "running_phase": COLLAPSED_RUNNING_PHASE,
        "running_label": phase_label(COLLAPSED_RUNNING_PHASE),
        "queued_phase": COLLAPSED_QUEUED_PHASE,
        "queued_label": phase_label(COLLAPSED_QUEUED_PHASE),
        "runtime_seconds": COLLAPSED_RUNTIME_SECONDS,
        "runtime_label": _format_duration(COLLAPSED_RUNTIME_SECONDS),
        "never_ran_label": NEVER_RAN_LABEL,
        "capacity_occupied_label": CAPACITY_OCCUPIED_LABEL,
        "capacity_free_label": CAPACITY_FREE_LABEL,
        "capacity_total": COLLAPSED_CAPACITY,
        "capacity_source": CAPACITY_SOURCE_CONFIG,
        "agent_load_label": AGENT_LOAD_LABEL,
        "active_entries_label": ACTIVE_ENTRIES_LABEL,
        "queue_reason": COLLAPSED_QUEUE_REASON,
        "acquired_at": BASE_EPOCH,
        "started_at": _iso(BASE_EPOCH - COLLAPSED_RUNTIME_SECONDS),
        "generated_at": _iso(BASE_EPOCH),
    }


def _run_collapsed_panel(tmp_path: Path) -> Dict[str, Any]:
    """Drive the real frontend's poll *COLLAPSED_TICKS* times.

    The page's own code is loaded and run; every request it makes is
    recorded.  The answer carries the requests, the markup the panel
    drew, and the number of ticks that were run.
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip(
            "node is not on the PATH, so the frontend's own poll cannot "
            "be driven; the collapsed-panel claim is about the requests "
            "the page makes, and there is nothing here to make them."
        )

    harness = tmp_path / "collapsed_panel_harness.js"
    harness.write_text(_COLLAPSED_HARNESS, encoding="utf-8")
    app_js = _REPO_ROOT / "frontend" / "app.js"
    if not app_js.is_file():
        pytest.skip("the frontend is not there: %s" % (app_js,))

    result = subprocess.run(
        [
            node,
            str(harness),
            str(app_js),
            str(COLLAPSED_TICKS),
            str(COLLAPSED_RUNNING_PLANS),
            str(COLLAPSED_QUEUED_PLANS),
            json.dumps(_collapsed_words()),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, (
        "the frontend harness failed (exit %d):\n%s"
        % (result.returncode, result.stderr[-4000:])
    )
    try:
        payload = json.loads(result.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError) as exc:
        raise AssertionError(
            "the frontend harness printed nothing that could be read: "
            "%r\n%s" % (result.stdout[-2000:], result.stderr[-2000:])
        ) from exc
    payload["ticks"] = COLLAPSED_TICKS
    return payload


def test_collapsed_state_issues_no_status_requests(tmp_path: Path) -> None:
    """A folded panel asks for no plan's status, on any tick.

    The panel polls every five seconds, and every poll redraws the
    cards.  A card that was written folded is worth exactly what the
    panel already knows: the plan's progress is asked for when the
    operator opens the card, and only then.  A panel that asked for
    every plan's status on every poll would spend one request per plan
    every five seconds — the N+1 the panel's single read model exists
    to avoid.

    So: three ticks of a panel whose cards are all folded, and not one
    ``/api/plan/<id>/status`` request among them.  The panel's own read
    is still made — three times, one per tick — because a panel that
    asked for nothing at all would pass this case for the wrong reason,
    and the recorder has to have seen the requests to say that it saw
    none of the other kind.

    The panel is given several working plans and several waiting ones,
    so that the case says something about the number of plans: the
    request count must not grow with it.

    The panel draws **one list**, and the cards in it are the rows of
    the read model's own ``plans``.  So the case says which cards were
    drawn as well: one folded card per plan the panel was given, the
    working ones in the working group, and not one of them open.  A
    panel that drew fewer cards than it was given would be dropping
    plans, and a panel that drew them open would be measuring the
    wrong state.
    """
    payload = _run_collapsed_panel(tmp_path)
    requests = payload["requests"]
    assert requests, (
        "the frontend harness recorded no request at all, so the count "
        "below would agree with anything"
    )

    state_reads = [r for r in requests if r["path"] == PANEL_PATH]
    assert len(state_reads) == COLLAPSED_TICKS, (
        "the panel read the read model %d times in %d ticks: %r"
        % (len(state_reads), COLLAPSED_TICKS, [r["url"] for r in requests])
    )

    cards = payload["plan_list"]
    assert cards, (
        "the panel drew no card at all, so there was nothing folded to "
        "ask about"
    )
    folded = cards.count('data-expanded="false"')
    assert folded == COLLAPSED_RUNNING_PLANS + COLLAPSED_QUEUED_PLANS, (
        "the panel drew %d folded cards, not the %d it was given (%d "
        "working and %d waiting): %r"
        % (
            folded,
            COLLAPSED_RUNNING_PLANS + COLLAPSED_QUEUED_PLANS,
            COLLAPSED_RUNNING_PLANS,
            COLLAPSED_QUEUED_PLANS,
            cards[:400],
        )
    )
    working_cards = cards.count('data-span="running"')
    assert working_cards == COLLAPSED_RUNNING_PLANS, (
        "the panel drew %d cards in the working group, not the %d it was "
        "given: %r" % (working_cards, COLLAPSED_RUNNING_PLANS, cards[:400])
    )
    assert 'data-expanded="true"' not in cards, (
        "the panel drew a card open, so this case did not measure the "
        "folded state: %r" % (cards[:400],)
    )

    status_requests = [
        r
        for r in requests
        if re.match(r"^/api/plan/[^/]+/status$", r["path"])
    ]
    assert status_requests == [], (
        "the folded panel asked for a plan's status: %r"
        % ([r["url"] for r in status_requests],)
    )
