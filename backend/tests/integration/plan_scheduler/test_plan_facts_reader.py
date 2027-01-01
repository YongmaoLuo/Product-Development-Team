"""The plan facts reader — one row per plan, out of one aggregate query.

Background
----------
The scheduler's panel shows one card per plan, and a card needs facts
about that plan: the phase it is in, how many tasks it has, whether it
is executing, whether it is verifying, when it started, and which
directory it works in.  Those facts already live in the state database —
``plan_routing`` (the phase), ``plan_tasks`` (the work), ``plan_execution``
(the subprocess and the directory), ``plan_verification`` (the round) —
and :meth:`plan_scheduler.facts.PlanFactsReader.plan_facts` reads them
all at once, so that every card on the panel is described by facts that
were read at the same moment.

The shape of the read is the point of this file:

* **The base is ``plan_routing``.**  A plan is known to the scheduler by
  its routing row; the other tables only *add* facts.  A plan with no
  tasks still gets a row, with ``task_count`` of zero — the left join
  must not swallow it.
* **One row per plan.**  The join fans out (a plan has many tasks), so
  the query aggregates.  A plan with an execution row, a verification row
  and a dozen tasks is still **one** plan, and it must come back as one
  row.
* **One query.**  The panel is read on every tick, so the facts are
  read by a single aggregate query whose cost does not grow with the
  number of plans.  A reader that asked the database once per plan would
  turn a page load into an N+1.

Why these cases run against a real SQLite file
----------------------------------------------
The claims being pinned are claims about a *query*: the base table, the
left joins, the grouping, the column the count comes from.  A stand-in
connection could hold the same tuples and still not pin the SQL — the
reader could fan out to a row per task and the case would not notice.
The database here is the production schema on a real file, opened the
way production opens it.
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, List, Optional
from tests.fixtures.authority_harness import insert_plan_routing_row


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _reader(
    conn: sqlite3.Connection, project_root: Path, **kwargs: Any
) -> Any:
    """A facts reader over ``conn``.

    The import happens inside the helper so that a missing module is
    reported as the failure of the case that needed it, rather than as
    a collection error that hides every other case in this file.
    """
    from plan_scheduler.facts import PlanFactsReader

    return PlanFactsReader(conn, project_root, **kwargs)


def _iso(offset_seconds: float = 0.0) -> str:
    """The current UTC time, ``offset_seconds`` away, as the DB writes it."""
    moment = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(
        seconds=offset_seconds
    )
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _routing(conn: sqlite3.Connection, plan_id: str, phase: str) -> None:
    """Write the plan's routing fact: the phase it is in."""
    # 路由行由权威 harness 写 —— 测试树里只有它写权威行。
    insert_plan_routing_row(
        conn,
        plan_id,
        current_phase=phase,
        updated_at=_iso(),
    )


def _execution(
    conn: sqlite3.Connection,
    plan_id: str,
    project_dir: Optional[str] = None,
    started_at: Optional[str] = None,
) -> None:
    """Write the plan's execution fact: the subprocess and the directory."""
    conn.execute(
        "INSERT INTO plan_execution "
        "(plan_id, project_dir, started_at, updated_at) "
        "VALUES (?, ?, ?, ?)",
        (plan_id, project_dir, started_at, _iso()),
    )


def _verification(
    conn: sqlite3.Connection,
    plan_id: str,
    status: str = "running",
    updated_at: Optional[str] = None,
) -> None:
    """Write the plan's verification fact: the round and its heartbeat.

    The heartbeat is written as it is — ``updated_at`` is when the round
    last beat, and a row that has not beaten for a quarter of an hour
    belongs to a thread that died.
    """
    conn.execute(
        "INSERT INTO plan_verification "
        "(plan_id, verification_status, round, max_rounds, updated_at) "
        "VALUES (?, ?, 0, 3, ?)",
        (plan_id, status, updated_at or _iso()),
    )


def _task(
    conn: sqlite3.Connection,
    plan_id: str,
    task_id: str,
    status: str = "pending",
) -> None:
    """Write one of the plan's tasks, in the state the task list gives it."""
    conn.execute(
        "INSERT INTO plan_tasks (plan_id, task_id, status, updated_at) "
        "VALUES (?, ?, ?, ?)",
        (plan_id, task_id, status, _iso()),
    )


def _key(path: Any) -> str:
    """The one name a directory is known by."""
    return os.path.normpath(os.path.realpath(str(path)))


# ---------------------------------------------------------------------------
# One row per plan
# ---------------------------------------------------------------------------


def test_returns_one_row_per_routing_plan(
    db_factory: Any, tmp_path: Path
) -> None:
    """Every routing row is one fact row — with or without tasks.

    The base is ``plan_routing``: a plan is known to the scheduler by
    its routing row, and the other tables only add facts to it.  A plan
    with no tasks is still a plan, and a plan that is executing is still
    one plan — so three routing rows come back as three rows, never as
    one row per task and never fewer than three.
    """
    db = db_factory()
    conn = db.connect()
    try:
        plans_root = tmp_path / "plans"
        _routing(conn, "p-no-tasks", "interview")
        _routing(conn, "p-two-tasks", "tasks_generation")
        _routing(conn, "p-executing", "executing")

        _task(conn, "p-two-tasks", "t1", "pending")
        _task(conn, "p-two-tasks", "t2", "in_progress")
        _execution(conn, "p-executing", project_dir=str(tmp_path / "ws"))

        facts = _reader(conn, plans_root).plan_facts()

        by_id = {row["plan_id"]: row for row in facts}
        assert sorted(by_id) == ["p-executing", "p-no-tasks", "p-two-tasks"]
        assert len(facts) == 3

        assert by_id["p-no-tasks"]["phase"] == "interview"
        assert by_id["p-no-tasks"]["task_count"] == 0
        assert by_id["p-no-tasks"]["has_execution"] is False
        assert by_id["p-no-tasks"]["has_verification"] is False
        assert by_id["p-no-tasks"]["started_at"] is None
        assert by_id["p-no-tasks"]["workspace"] is None

        assert by_id["p-two-tasks"]["phase"] == "tasks_generation"
        assert by_id["p-two-tasks"]["task_count"] == 2
        assert by_id["p-two-tasks"]["has_execution"] is False

        assert by_id["p-executing"]["phase"] == "executing"
        assert by_id["p-executing"]["task_count"] == 0
        assert by_id["p-executing"]["has_execution"] is True
        assert by_id["p-executing"]["has_verification"] is False
        assert by_id["p-executing"]["workspace"] == _key(tmp_path / "ws")
    finally:
        conn.close()


def test_task_count_includes_all_statuses(
    db_factory: Any, tmp_path: Path
) -> None:
    """A task counts whatever state it is in.

    A plan that has already finished its work, or whose work was voided,
    has still *had* that work — the count is how many tasks the plan
    carries, not how many of them are still waiting.  A count that left
    ``voided`` and ``failed`` out would make a finished plan look like a
    plan that never started, and the panel would lose it.
    """
    db = db_factory()
    conn = db.connect()
    try:
        plans_root = tmp_path / "plans"
        _routing(conn, "p1", "executing")
        for index, status in enumerate(
            ("voided", "failed", "completed", "in_progress", "pending")
        ):
            _task(conn, "p1", f"t{index}", status)

        facts = _reader(conn, plans_root).plan_facts()

        assert len(facts) == 1
        assert facts[0]["task_count"] == 5
    finally:
        conn.close()


def test_no_duplicate_rows_on_join(
    db_factory: Any, tmp_path: Path
) -> None:
    """An execution row, a verification row and many tasks are one row.

    The join fans out — a plan with three tasks produces three joined
    rows — so the query has to aggregate.  A reader that forgot to would
    report the same plan three times, and every count on the panel would
    be multiplied by the size of the task list.
    """
    db = db_factory()
    conn = db.connect()
    try:
        plans_root = tmp_path / "plans"
        _routing(conn, "p1", "verification_running")
        _execution(conn, "p1", project_dir=str(tmp_path / "ws"))
        _verification(conn, "p1")
        for index in range(4):
            _task(conn, "p1", f"t{index}", "pending")

        facts = _reader(conn, plans_root).plan_facts()

        assert len(facts) == 1
        assert facts[0]["plan_id"] == "p1"
        assert facts[0]["task_count"] == 4
        assert facts[0]["has_execution"] is True
        assert facts[0]["has_verification"] is True
    finally:
        conn.close()


def test_missing_facts_are_zero(
    db_factory: Any, tmp_path: Path
) -> None:
    """A routing row and nothing else is a plan with no facts.

    The row is still returned: the plan exists, and a reader that dropped
    it would make the panel's idea of the world smaller than the
    database's.  Every fact it has is empty, and every empty fact says
    so plainly — zero, ``False``, ``None`` — rather than going missing.
    """
    db = db_factory()
    conn = db.connect()
    try:
        plans_root = tmp_path / "plans"
        _routing(conn, "p1", "interview")

        facts = _reader(conn, plans_root).plan_facts()

        assert len(facts) == 1
        assert facts[0] == {
            "plan_id": "p1",
            "phase": "interview",
            "task_count": 0,
            "has_execution": False,
            "has_verification": False,
            "started_at": None,
            "workspace": None,
            "completed_at": None,
            "cleared": False,
            # No verification row: nobody knows whether a round is
            # running, and "nobody knows" is an answer of its own.
            "verification_running": None,
            # No verification row: nobody knows that the loop was
            # stopped either, and that is read as "it was not stopped".
            "verification_stopped": False,
        }
    finally:
        conn.close()


def test_single_aggregate_query(
    db_factory: Any, tmp_path: Path
) -> None:
    """The facts are read by one query, and its cost is the plan count.

    The panel is read on every tick, so the facts have to be read by a
    single aggregate query.  A reader that asked the database once per
    plan would make the page's cost grow with the number of plans, and
    the plans are exactly the thing that grows.  The count of queries is
    pinned here with SQLite's own trace, and it is pinned *twice*: with
    two plans and with twelve, because a reader that grew its query
    count with the plans would only show it in the second world.
    """
    db = db_factory()
    conn = db.connect()
    try:
        plans_root = tmp_path / "plans"
        for index in range(2):
            _routing(conn, f"p{index}", "interview")
            _task(conn, f"p{index}", "t0", "pending")

        reader = _reader(conn, plans_root)

        statements: List[str] = []
        conn.set_trace_callback(statements.append)
        try:
            facts = reader.plan_facts()
        finally:
            conn.set_trace_callback(None)

        assert len(facts) == 2
        grouped = [s for s in statements if "GROUP BY" in s.upper()]
        assert len(grouped) == 1, (
            "the facts must be read by one aggregate query, got: "
            f"{statements!r}"
        )
        assert "GROUP BY PLAN_ID" in grouped[0].upper(), (
            f"the aggregate query must group by plan_id, got: {grouped[0]!r}"
        )

        # The same world with more plans must cost the same number of
        # queries: one aggregate, whatever the plan count is.
        for index in range(2, 12):
            _routing(conn, f"p{index}", "interview")
            _task(conn, f"p{index}", "t0", "pending")

        statements = []
        conn.set_trace_callback(statements.append)
        try:
            facts = reader.plan_facts()
        finally:
            conn.set_trace_callback(None)

        assert len(facts) == 12
        grouped = [s for s in statements if "GROUP BY" in s.upper()]
        assert len(grouped) == 1, (
            "the number of aggregate queries must not grow with the "
            f"number of plans, got: {statements!r}"
        )
    finally:
        conn.close()


def test_multiple_execution_and_verification_rows_do_not_inflate(
    tmp_path: Path
) -> None:
    """Extra execution and verification rows do not make extra rows.

    The production schema keys ``plan_execution`` and
    ``plan_verification`` by plan id, so a plan has at most one row in
    each — but the *aggregation* must not depend on that.  The rows are
    written into a table without the key here, so the join really does
    fan out, and the answer still has to be one row with one count.

    The table carries the columns the facts query reads, and no more:
    ``last_updated`` is the routing row's own last-save stamp, which the
    query reads as the plan's completion time.  It is nullable, exactly
    as it is in the production schema, and this case writes no plan
    state — so the stamp stays ``None``.
    """
    conn = sqlite3.connect(tmp_path / "loose.db")
    try:
        conn.executescript(
            """
            CREATE TABLE plan_routing (
              plan_id TEXT PRIMARY KEY,
              current_phase TEXT NOT NULL DEFAULT 'interview',
              last_updated TEXT,
              updated_at TEXT NOT NULL
            );
            CREATE TABLE plan_execution (
              plan_id TEXT,
              project_dir TEXT,
              started_at TEXT,
              updated_at TEXT NOT NULL
            );
            CREATE TABLE plan_verification (
              plan_id TEXT,
              verification_status TEXT NOT NULL,
              round INTEGER NOT NULL DEFAULT 0,
              max_rounds INTEGER NOT NULL DEFAULT 3,
              updated_at TEXT NOT NULL
            );
            CREATE TABLE plan_tasks (
              plan_id TEXT NOT NULL,
              task_id TEXT NOT NULL,
              status TEXT,
              updated_at TEXT NOT NULL,
              PRIMARY KEY (plan_id, task_id)
            );
            """
        )
        _routing(conn, "p1", "verification_running")
        _execution(conn, "p1", started_at="2026-11-01T09:30:00+08:00")
        _execution(conn, "p1", started_at="2026-11-01T09:31:00+08:00")
        _verification(conn, "p1")
        _verification(conn, "p1")
        for index in range(3):
            _task(conn, "p1", f"t{index}", "pending")

        facts = _reader(conn, tmp_path / "plans").plan_facts()

        assert len(facts) == 1
        assert facts[0]["plan_id"] == "p1"
        assert facts[0]["task_count"] == 3
        assert facts[0]["has_execution"] is True
        assert facts[0]["has_verification"] is True
        assert facts[0]["started_at"] == "2026-11-01T09:31:00+08:00"
    finally:
        conn.close()


def test_started_at_is_passed_through(
    db_factory: Any, tmp_path: Path
) -> None:
    """The start time is the execution row's own stamp.

    The stamp is passed through as it was written — a naive local-time
    ISO string — and is not parsed here: parsing it is the caller's
    business, and a reader that guessed a time zone would report an
    elapsed time wrong by exactly the offset it guessed.  A plan with no
    execution row has no start time and says ``None``.
    """
    db = db_factory()
    conn = db.connect()
    try:
        plans_root = tmp_path / "plans"
        _routing(conn, "p1", "executing")
        _routing(conn, "p2", "interview")
        _execution(conn, "p1", started_at="2026-11-01T09:30:00+08:00")

        facts = _reader(conn, plans_root).plan_facts()

        by_id = {row["plan_id"]: row for row in facts}
        assert by_id["p1"]["started_at"] == "2026-11-01T09:30:00+08:00"
        assert by_id["p2"]["started_at"] is None
    finally:
        conn.close()


def test_row_keys_are_exactly_the_contract(
    db_factory: Any, tmp_path: Path
) -> None:
    """A fact row carries the nine fields the panel reads, and no more.

    The row is a contract between the reader and everything that shows a
    card.  A field that is not in the contract is a field nobody reads,
    and a field that is missing is a field a reader has to guess the
    meaning of.  The finished-plan fields are part of that contract too:
    ``completed_at`` says when a plan finished, and ``cleared`` says the
    operator has dismissed it.
    """
    db = db_factory()
    conn = db.connect()
    try:
        plans_root = tmp_path / "plans"
        _routing(conn, "p1", "executing")

        facts = _reader(conn, plans_root).plan_facts()

        assert len(facts) == 1
        assert set(facts[0]) == {
            "plan_id",
            "phase",
            "task_count",
            "has_execution",
            "has_verification",
            "started_at",
            "workspace",
            "completed_at",
            "cleared",
            "verification_running",
            "verification_stopped",
        }
    finally:
        conn.close()


def test_the_verification_fact_is_read_off_the_row(
    db_factory: Any, tmp_path: Path
) -> None:
    """The card's grouping fact is read off the verification row.

    Three answers, and the third one is the one that matters: a round
    that is running is ``True``, a round that is over is ``False``, and a
    round nobody can read about is ``None`` — and a plan nobody can read
    about is grouped the way it was before the fact existed.

    The round's **status** is the whole of the answer.  The row's stamp
    is not part of it: the stamp is written when a verdict lands and when
    the round's progress state changes, and it is not refreshed by the
    tick of a round that is still working — so a long round leaves an
    old stamp behind while it is very much alive, and judging the card
    by that stamp turned a working plan red in the middle of its round.

    The stamp's freshness is still asked — by the capacity ledger, which
    has to be able to give a slot back — and that question is asked by
    ``_verification_is_running``, not by this fact.
    """
    db = db_factory()
    conn = db.connect()
    try:
        plans_root = tmp_path / "plans"
        _routing(conn, "p-running", "verification_running")
        _routing(conn, "p-stopped", "verification")
        _routing(conn, "p-failed", "verification_failed")
        _routing(conn, "p-pending", "verification")
        _routing(conn, "p-parked", "verification")
        _routing(conn, "p-old-row", "verification_running")
        _routing(conn, "p-no-row", "verification")

        _verification(conn, "p-running", "running")
        _verification(conn, "p-stopped", "loop_stopped")
        _verification(conn, "p-failed", "failed")
        _verification(conn, "p-pending", "pending")
        _verification(conn, "p-parked", "waiting_for_quota")
        _verification(
            conn,
            "p-old-row",
            "running",
            updated_at=_iso(-3600.0),
        )

        facts = _reader(conn, plans_root).plan_facts()
        by_id = {row["plan_id"]: row for row in facts}

        assert by_id["p-running"]["verification_running"] is True
        assert by_id["p-stopped"]["verification_running"] is False
        assert by_id["p-failed"]["verification_running"] is False
        # A round that has not started, and a round parked for quota, are
        # not over: they move by themselves.
        assert by_id["p-pending"]["verification_running"] is None
        assert by_id["p-parked"]["verification_running"] is None
        # A row that says it is running IS running, however old it is: the
        # status is the authority, and the stamp is written when a verdict
        # lands rather than on every tick of a working round.
        assert by_id["p-old-row"]["verification_running"] is True
        # No verification row at all: nothing is known.
        assert by_id["p-no-row"]["verification_running"] is None
    finally:
        conn.close()


def test_the_stopped_fact_is_read_off_the_row(
    db_factory: Any, tmp_path: Path
) -> None:
    """The loop's stop is read off the verification row.

    One answer, and it is about the **loop** rather than about the
    round: the row says the loop was stopped — by the operator, or
    because it gave up — and a stopped loop will not carry on by itself,
    so the plan is the operator's to deal with.

    The row's **status** is the whole of the answer.  A failed round is
    not a stopped loop: the repair half of the loop carries on by
    itself after a failure, so the plan is working, and the card is
    drawn in the working group rather than the attention one.

    A plan with no verification row at all says nothing about the loop:
    *nobody knows it was stopped* is read as *it was not stopped*, which
    is the answer that leaves the plan grouped the way it was before the
    fact existed.
    """
    db = db_factory()
    conn = db.connect()
    try:
        plans_root = tmp_path / "plans"
        _routing(conn, "p-running", "verification_running")
        _routing(conn, "p-passed", "verification_repairing")
        _routing(conn, "p-failed", "verification_repairing")
        _routing(conn, "p-stopped", "verification_repairing")
        _routing(conn, "p-no-row", "verification_repairing")

        _verification(conn, "p-running", "running")
        _verification(conn, "p-passed", "passed")
        _verification(conn, "p-failed", "failed")
        _verification(conn, "p-stopped", "loop_stopped")

        facts = _reader(conn, plans_root).plan_facts()
        by_id = {row["plan_id"]: row for row in facts}

        assert by_id["p-running"]["verification_stopped"] is False
        assert by_id["p-passed"]["verification_stopped"] is False
        # A failed round is not a stopped loop: the loop goes on to
        # repair by itself.
        assert by_id["p-failed"]["verification_stopped"] is False
        assert by_id["p-stopped"]["verification_stopped"] is True
        # No verification row at all: nobody knows.
        assert by_id["p-no-row"]["verification_stopped"] is False
    finally:
        conn.close()
