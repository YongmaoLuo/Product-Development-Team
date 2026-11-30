"""Unit tests for the authority harness — the per-test data root and the
``make_plan`` factory.

The harness (``backend/tests/fixtures/authority_harness.py``) is the only
sanctioned way for a test to own a data root — its own ``plans/`` tree and
its own ``state.db`` — and to create authority rows without hand-writing
SQL.  Two properties matter, and both are pinned here:

* **Isolation.**  Two tests never share a database, and the live
  ``state.db`` the operator runs against is never opened, let alone
  written.  The production database is the one file in this repository
  whose contents nobody can undo by deleting a plan directory, so "the
  suite passed" must never be a statement about a database that only
  happens to be empty.

* **Fidelity.**  The row a factory call produces says exactly what the
  call asked for: the phase, the version and the epoch come back out of
  the row unchanged, and an illegal phase is refused before anything is
  written.
"""

from __future__ import annotations

import os
import signal
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from state_machine.db.connection import ALLOW_REAL_DB_ENV, REAL_STATE_DB
from tests.fixtures.authority_harness import (
    reap_children,
    real_state_db_fingerprint,
    real_state_db_fingerprint_at_session_start,
)


#: The state database every test in this module has been handed, in the
#: order the tests ran.  Module level on purpose: the point of the
#: isolation test is that two *different* tests ended up with two
#: different files, and that fact can only be observed across tests.
_SEEN_STATE_DBS: list[Path] = []


def _routing_row(state_db: Path, plan_id: str) -> dict | None:
    """The ``plan_routing`` row of ``plan_id``, or ``None``."""
    conn = sqlite3.connect(str(state_db))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM plan_routing WHERE plan_id = ?", (plan_id,)
        ).fetchone()
        return dict(row) if row is not None else None
    finally:
        conn.close()


def _task_rows(state_db: Path, plan_id: str) -> list[dict]:
    """Every ``plan_tasks`` row of ``plan_id``, ordered by task id."""
    conn = sqlite3.connect(str(state_db))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT * FROM plan_tasks WHERE plan_id = ? ORDER BY task_id",
            (plan_id,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def _table_names(state_db: Path) -> set[str]:
    """The tables the database carries."""
    conn = sqlite3.connect(str(state_db))
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
        return {row[0] for row in rows}
    finally:
        conn.close()


# --- AC-1: every test gets its own database ---------------------------------
def test_each_test_gets_its_own_db(isolated_data_root) -> None:
    """The database of this test is one no other test has been given.

    The check is "not one of the databases seen so far" rather than
    "different from the previous one", so it holds whatever order the
    tests run in.
    """
    current = isolated_data_root.state_db
    assert current not in _SEEN_STATE_DBS, (
        f"{current} was already handed to another test — the data root is "
        f"shared, so one test's rows would be another test's fixture"
    )
    _SEEN_STATE_DBS.append(current)


def test_the_second_test_does_not_share_the_first_tests_db(
    isolated_data_root,
) -> None:
    """The sibling case: two tests, two databases."""
    current = isolated_data_root.state_db
    assert current not in _SEEN_STATE_DBS, (
        f"{current} was already handed to another test — the data root is "
        f"shared, so one test's rows would be another test's fixture"
    )
    _SEEN_STATE_DBS.append(current)


def test_the_data_root_is_inside_this_tests_tmp_path(
    isolated_data_root, tmp_path
) -> None:
    """The root is derived from this test's ``tmp_path``, not from a
    session-wide directory — that is what makes the isolation work at
    all, and what lets the suite run in parallel."""
    root = isolated_data_root.root
    assert root == tmp_path
    assert isolated_data_root.state_db == tmp_path / "state.db"
    assert isolated_data_root.plans_dir == tmp_path / "plans"


# --- AC-2: the data root arrives with its schema ----------------------------
def test_the_state_database_carries_the_schema(isolated_data_root) -> None:
    """The factory writes into a table, so the table has to be there."""
    tables = _table_names(isolated_data_root.state_db)
    assert "plan_routing" in tables
    assert "plan_tasks" in tables


def test_the_plans_directory_exists(isolated_data_root) -> None:
    assert isolated_data_root.plans_dir.is_dir()


# --- AC-3: the factory writes what it was asked to write --------------------
def test_make_plan_writes_routing_row(isolated_data_root, make_plan) -> None:
    """Phase, version and epoch come back out of the row unchanged."""
    plan_id = make_plan(phase="executing", version=3, epoch=7)

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row is not None, f"no plan_routing row was written for {plan_id}"
    assert row["current_phase"] == "executing"
    assert row["version"] == 3
    assert row["executor_epoch"] == 7


def test_make_plan_writes_the_lease(isolated_data_root, make_plan) -> None:
    """The lease is part of the executor identity, so it lands on the row
    too — a plan with a lease nobody can read is a plan with no lease."""
    plan_id = make_plan(
        phase="executing", version=1, epoch=2, lease="2026-11-12T10:00:00Z"
    )

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row is not None
    assert row["lease_expires_at"] == "2026-11-12T10:00:00Z"


def test_make_plan_writes_task_rows(isolated_data_root, make_plan) -> None:
    """Tasks are part of the declared state, so the factory writes them."""
    plan_id = make_plan(
        phase="executing",
        version=1,
        epoch=1,
        tasks=["task-a", {"task_id": "task-b", "status": "completed"}],
    )

    rows = _task_rows(isolated_data_root.state_db, plan_id)
    assert [row["task_id"] for row in rows] == ["task-a", "task-b"]
    assert rows[0]["status"] == "pending"
    assert rows[1]["status"] == "completed"


def test_make_plan_creates_the_plan_directory(
    isolated_data_root, make_plan
) -> None:
    """A plan id that names no directory is a plan id nothing can read."""
    plan_id = make_plan(phase="interview", version=0, epoch=0)

    assert (isolated_data_root.plans_dir / plan_id).is_dir()


# --- AC-4: an illegal phase is refused before anything is written -----------
def test_an_illegal_phase_is_refused(isolated_data_root, make_plan) -> None:
    """``ValueError``, not a row nobody will ever read."""
    with pytest.raises(ValueError) as excinfo:
        make_plan(phase="not-a-phase")

    assert "not-a-phase" in str(excinfo.value)


def test_an_illegal_phase_writes_nothing(isolated_data_root, make_plan) -> None:
    """The refusal happens *before* the write, so the database is clean."""
    with pytest.raises(ValueError):
        make_plan(phase="still-not-a-phase")

    conn = sqlite3.connect(str(isolated_data_root.state_db))
    try:
        count = conn.execute("SELECT COUNT(*) FROM plan_routing").fetchone()[0]
    finally:
        conn.close()
    assert count == 0, (
        "a refused plan still wrote a row — the validation happens after "
        "the write, so an illegal phase still pollutes the authority table"
    )


# --- AC-5: the live database is never touched --------------------------------
def test_real_state_db_untouched(_real_state_db_is_never_written) -> None:
    """The production database's mtime and row count are what they were
    when the session started.

    The "before" side is the fingerprint taken when the harness module
    was imported — the start of the session — and the "after" side is
    taken now.  Requesting the session-scoped guard makes the same
    comparison happen once more when the session ends, so the window
    between this test and the end of the run is covered too.
    """
    assert real_state_db_fingerprint() == real_state_db_fingerprint_at_session_start(), (
        "the live state.db changed during this session — something in the "
        "suite wrote to the operator's database"
    )


def test_the_fingerprint_notices_a_write(tmp_path, monkeypatch) -> None:
    """The guard above is not vacuous.

    A guard that cannot fail is decoration, so the fingerprint is pointed
    at a scratch file, one row is added to it, and the fingerprint is
    shown to change.  The live database is never involved.
    """
    from state_machine.db import connection as connection_module

    decoy = tmp_path / "state.db"
    conn = sqlite3.connect(str(decoy))
    try:
        conn.execute("CREATE TABLE plan_routing (plan_id TEXT)")
        conn.execute("INSERT INTO plan_routing VALUES ('before')")
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setattr(connection_module, "REAL_STATE_DB", decoy)
    before = real_state_db_fingerprint()

    conn = sqlite3.connect(str(decoy))
    try:
        conn.execute("INSERT INTO plan_routing VALUES ('after')")
        conn.commit()
    finally:
        conn.close()
    after = real_state_db_fingerprint()

    assert before != after, (
        "the fingerprint did not change although the database did — the "
        "live-database guard would never notice a write"
    )
    assert before["rows"] == 1
    assert after["rows"] == 2


def test_the_escape_hatch_is_not_set() -> None:
    """``PDT_ALLOW_REAL_STATE_DB`` disables the guard that refuses to open
    the live database from a test.  It is not set during a test run, so
    the refusal is armed."""
    assert ALLOW_REAL_DB_ENV not in os.environ, (
        f"{ALLOW_REAL_DB_ENV} is set — the guard that refuses to open the "
        f"live state.db from a test is disabled"
    )


def test_the_harness_database_is_not_the_live_database(
    isolated_data_root,
) -> None:
    """The data root is a throwaway file, and it is provably not the
    operator's database."""
    assert isolated_data_root.state_db.resolve() != REAL_STATE_DB.resolve()


# --- AC-6: no orphan and no zombie is left behind ---------------------------
def test_reap_children_kills_and_reaps() -> None:
    """A child that outlives its test is killed *and* reaped: killed so
    it stops, reaped so it does not stay behind as a zombie."""
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"]
    )
    try:
        reaped = reap_children([child.pid])
    finally:
        child.poll()

    assert len(reaped) == 1
    pid, status = reaped[0]
    assert pid == child.pid
    assert os.WIFSIGNALED(status), (
        "the child was not killed — it exited on its own, so the finalizer "
        "does not actually stop the processes it is meant to stop"
    )
    assert os.WTERMSIG(status) == signal.SIGKILL

    with pytest.raises(ChildProcessError):
        # Already reaped: a second wait would say "no such child", which
        # is what "not a zombie" looks like from the outside.
        os.waitpid(child.pid, os.WNOHANG)


def test_the_data_root_reaps_the_children_it_registered(
    isolated_data_root,
) -> None:
    """The fixture's finalizer calls exactly this, so a child that a test
    started through the harness is stopped and collected."""
    child = isolated_data_root.spawn(
        [sys.executable, "-c", "import time; time.sleep(30)"]
    )
    assert child.pid in isolated_data_root.children

    reaped = isolated_data_root.reap()

    assert [pid for pid, _ in reaped] == [child.pid]
    with pytest.raises(ChildProcessError):
        os.waitpid(child.pid, os.WNOHANG)


def test_reap_children_leaves_foreign_pids_alone() -> None:
    """A pid that is not a child of this process is never signalled.

    The finalizer runs over pids a test registered; if one of them was
    never a child (a recycled pid, say), killing it would take down an
    unrelated process.
    """
    assert reap_children([999_999_999]) == []
