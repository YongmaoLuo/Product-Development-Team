"""The executor-identity columns on ``plan_routing`` and the ``state_audit`` table.

Background
----------
``plan_routing`` used to carry a phase and nothing else.  "Which phase is
this plan in" and "who is driving it" therefore lived in two places: the
row said ``executing`` and a process table said which pid was running --
two records that can disagree, and the disagreement is exactly the
question an operator asks when a plan wedges.

This migration puts the identity on the SAME row as the phase:
``executor_role`` / ``executor_pid`` / ``executor_started_at`` /
``executor_epoch`` / ``executor_token`` / ``lease_expires_at`` /
``last_applied_seq``.  One read answers "where is it" and "who owns it"
at the same time, out of the same record.

The audit table (``state_audit``) sits in the same database: an
append-only trail of what each writer tried to do and what the authority
decided.  It is a NEW table, so adding it to a live database rewrites no
plan row at all.

The migration is additive and online: ``ALTER TABLE ... ADD COLUMN``
for the new columns, ``CREATE TABLE IF NOT EXISTS`` for the new table.
An existing row keeps every value it had; the new columns start empty
(or at their default).

Contracts pinned here
----------------------
1. The seven identity columns exist after the migration, with the
   declared types, and a row written now carries the documented defaults
   (``version=0``, ``last_applied_seq=0``, everything else NULL).
2. ``migrate()`` is idempotent: running it again raises nothing and
   changes neither the column set nor the rows.
3. A row that existed before the migration survives it value by value,
   and the new columns on it take their defaults.
4. ``state_audit`` exists and carries exactly the documented columns.

The data root is the per-test one from the authority harness
(``isolated_data_root``), so every test here works on its own throwaway
database and never on the operator's.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from state_machine.db.schema import migrate
from tests.fixtures.authority_harness import (
    insert_plan_routing_row,
    seed_legacy_plan_routing,
)

#: The executor-identity columns this migration adds to ``plan_routing``,
#: with the declaration each one is created with.  The order is the
#: order they are appended in, which is the order ``ALTER TABLE`` puts
#: them in on an existing table.
NEW_COLUMNS: tuple[tuple[str, str], ...] = (
    ("executor_role", "TEXT"),
    ("executor_pid", "INTEGER"),
    ("executor_started_at", "TEXT"),
    ("executor_epoch", "INTEGER"),
    ("executor_token", "TEXT"),
    ("lease_expires_at", "TEXT"),
    ("last_applied_seq", "INTEGER"),
)

#: The new columns that must be NULL on a row nobody owns: there is no
#: executor behind it and no fact has been applied to it yet.
NULLABLE_NEW_COLUMNS: tuple[str, ...] = (
    "executor_role",
    "executor_pid",
    "executor_started_at",
    "executor_epoch",
    "executor_token",
    "lease_expires_at",
)

#: The columns ``plan_routing`` had before this migration.  Spelled out
#: rather than imported, because the point of the migration is that the
#: old shape no longer exists in the source tree.
LEGACY_ROUTING_DDL = """
CREATE TABLE plan_routing (
  plan_id TEXT PRIMARY KEY,
  current_phase TEXT NOT NULL DEFAULT 'interview',
  substage TEXT,
  version INTEGER NOT NULL DEFAULT 0,
  completed_phases TEXT,
  review_rounds TEXT,
  flags TEXT,
  verification TEXT,
  last_updated TEXT,
  updated_at TEXT NOT NULL
)
"""

#: The legacy column list, in order -- what a ``SELECT *`` returned
#: before the migration and what it must still return for the old
#: columns afterwards.
LEGACY_COLUMNS: tuple[str, ...] = (
    "plan_id",
    "current_phase",
    "substage",
    "version",
    "completed_phases",
    "review_rounds",
    "flags",
    "verification",
    "last_updated",
    "updated_at",
)

#: The rows the legacy database carries: the plain case, a row with
#: every optional column empty, a row with every optional column filled,
#: and the boundary values (version 0 and a high version).
LEGACY_ROWS: tuple[tuple, ...] = (
    (
        "plain-plan",
        "executing",
        None,
        3,
        None,
        None,
        None,
        None,
        None,
        "2026-11-12T00:00:00Z",
    ),
    (
        "empty-plan",
        "interview",
        "",
        0,
        "",
        "",
        "",
        "",
        "",
        "2026-11-12T00:00:00Z",
    ),
    (
        "full-plan",
        "verification_running",
        "sub-stage",
        99,
        '["interview"]',
        '{"prd": 2}',
        '{"arch_enabled": true}',
        '{"status": "pending"}',
        "2026-11-12T00:00:00Z",
        "2026-11-12T00:00:00Z",
    ),
)

#: The audit table's columns, in order.  The architecture names exactly
#: these eight -- the sequence number of a fact lives on the routing row
#: (``last_applied_seq``), never on the audit trail.
STATE_AUDIT_COLUMNS: tuple[str, ...] = (
    "plan_id",
    "ts",
    "actor_role",
    "epoch",
    "expect",
    "outcome",
    "reason_code",
    "detail",
)


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    """The column names of ``table``, in order."""
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]


def _column_info(conn: sqlite3.Connection, table: str) -> dict[str, tuple]:
    """``PRAGMA table_info`` rows of ``table``, keyed by column name."""
    return {
        row[1]: row
        for row in conn.execute(f"PRAGMA table_info({table})")
    }


def _build_legacy_db(path: Path) -> sqlite3.Connection:
    """A database shaped like the one the previous backend left behind.

    Built by running the production migration and then rewinding
    ``plan_routing`` to its pre-identity shape, so the fixture is a
    database the application really produced: the same tables, the same
    ``schema_version`` row, one table older.
    """
    conn = sqlite3.connect(path, isolation_level=None)
    migrate(conn)
    conn.execute("DROP TABLE plan_routing")
    conn.execute(LEGACY_ROUTING_DDL)
    # The rows are written through the authority harness, which owns the
    # one statement in the test tree that writes an authority row.  The
    # legacy seeder writes exactly the columns it is given, so a row
    # that carries a column the old table did not have cannot be
    # produced here by accident.
    seed_legacy_plan_routing(conn, LEGACY_ROWS, columns=LEGACY_COLUMNS)
    return conn


def test_new_columns_exist_with_defaults(isolated_data_root) -> None:
    """The identity columns are there, and a fresh row carries the defaults.

    The defaults are the contract an old writer depends on: a row
    written by code that knows nothing about the identity columns must
    still be accepted, and must read back as "no executor, no facts
    applied yet" rather than as garbage.
    """
    conn = isolated_data_root.connect()
    try:
        info = _column_info(conn, "plan_routing")

        for name, declared_type in NEW_COLUMNS:
            assert name in info, (
                f"plan_routing has no {name!r} column after the migration; "
                f"columns are {sorted(info)!r}"
            )
            assert info[name][2].upper() == declared_type, (
                f"plan_routing.{name} is declared {info[name][2]!r}, "
                f"expected {declared_type!r}"
            )

        # A row written by a writer that knows nothing about the identity
        # columns: the defaults must carry it.
        insert_plan_routing_row(
            conn,
            "fresh-plan",
            current_phase="executing",
            updated_at="2026-11-12T00:00:00Z",
        )
        row = conn.execute(
            "SELECT version, last_applied_seq, "
            + ", ".join(NULLABLE_NEW_COLUMNS)
            + " FROM plan_routing WHERE plan_id = 'fresh-plan'"
        ).fetchone()

        assert row[0] == 0, f"version defaulted to {row[0]!r}, expected 0"
        assert row[1] == 0, (
            f"last_applied_seq defaulted to {row[1]!r}, expected 0"
        )
        assert row[2:] == (None,) * len(NULLABLE_NEW_COLUMNS), (
            f"the identity columns are not NULL on a row nobody owns: {row[2:]!r}"
        )
    finally:
        conn.close()


def test_migrate_is_idempotent(isolated_data_root) -> None:
    """Running the migration again raises nothing and changes nothing.

    ``migrate()`` runs on every connection the request path opens, so
    the second run is not an edge case -- it is the normal case.
    """
    conn = isolated_data_root.connect()
    try:
        columns_before = _columns(conn, "plan_routing")
        rows_before = conn.execute(
            "SELECT * FROM plan_routing ORDER BY plan_id"
        ).fetchall()

        migrate(conn)
        migrate(conn)

        columns_after = _columns(conn, "plan_routing")
        rows_after = conn.execute(
            "SELECT * FROM plan_routing ORDER BY plan_id"
        ).fetchall()

        assert columns_after == columns_before, (
            f"the column set changed across a repeated migrate(): "
            f"{columns_before!r} -> {columns_after!r}"
        )
        assert len(columns_after) == len(set(columns_after)), (
            f"migrate duplicated a column: {columns_after!r}"
        )
        assert rows_after == rows_before, (
            "a repeated migrate() changed the rows"
        )
    finally:
        conn.close()


def test_existing_rows_keep_values(isolated_data_root) -> None:
    """A row that existed before the migration survives it value by value.

    ``ALTER TABLE ... ADD COLUMN`` is supposed to leave every existing
    row exactly as it was, and the new columns empty.  "Supposed to" is
    not evidence: this reads the rows before and after and compares them
    one value at a time.
    """
    legacy_db = isolated_data_root.root / "legacy_state.db"
    conn = _build_legacy_db(legacy_db)
    try:
        before = conn.execute(
            "SELECT " + ", ".join(LEGACY_COLUMNS) + " FROM plan_routing "
            "ORDER BY plan_id"
        ).fetchall()

        migrate(conn)

        after = conn.execute(
            "SELECT " + ", ".join(LEGACY_COLUMNS) + " FROM plan_routing "
            "ORDER BY plan_id"
        ).fetchall()

        assert before, "the legacy fixture produced no rows"
        assert after == before, (
            "the migration changed an existing row:\n"
            f"  before={before!r}\n  after ={after!r}"
        )

        # The new columns on those rows take their defaults: the sequence
        # counter starts at zero and there is no executor behind them.
        defaults = conn.execute(
            "SELECT last_applied_seq, " + ", ".join(NULLABLE_NEW_COLUMNS)
            + " FROM plan_routing ORDER BY plan_id"
        ).fetchall()
        for row in defaults:
            assert row[0] == 0, (
                f"last_applied_seq defaulted to {row[0]!r} on an existing "
                f"row, expected 0"
            )
            assert row[1:] == (None,) * len(NULLABLE_NEW_COLUMNS), (
                f"an existing row came back with an identity: {row[1:]!r}"
            )

        # The migration logbook is not touched either.
        version = conn.execute("SELECT version FROM schema_version").fetchone()[0]
        assert version == 7, version
    finally:
        conn.close()


def test_state_audit_table_is_created(isolated_data_root) -> None:
    """The audit table exists, with exactly the columns the architecture names.

    It is a NEW table in the SAME database as the authority row, so an
    audit row can be written in the same transaction as the state it
    describes -- an audit trail in another file cannot be that precise.
    """
    conn = isolated_data_root.connect()
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert "state_audit" in tables, (
            f"state_audit is missing after the migration; tables are "
            f"{sorted(tables)!r}"
        )

        assert _columns(conn, "state_audit") == list(STATE_AUDIT_COLUMNS), (
            "state_audit carries a different column set than the "
            "architecture names"
        )

        # It is a table a writer can actually use: an append of one row
        # leaves the row there and the schema alone.
        conn.execute(
            "INSERT INTO state_audit ("
            " plan_id, ts, actor_role, epoch, expect, outcome, reason_code,"
            " detail"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "audited-plan",
                "2026-11-12T00:00:00Z",
                "verification",
                4,
                '{"phase": "verification_running"}',
                "refused",
                "STALE_EPOCH",
                '{"epoch": 3}',
            ),
        )
        rows = conn.execute(
            "SELECT plan_id, actor_role, epoch, outcome, reason_code "
            "FROM state_audit ORDER BY plan_id"
        ).fetchall()
        assert rows == [
            ("audited-plan", "verification", 4, "refused", "STALE_EPOCH")
        ], rows
    finally:
        conn.close()
