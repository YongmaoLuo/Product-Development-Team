"""What the executor-identity migration does to the data that was already there.

Background
----------
The migration that gave ``plan_routing`` its executor-identity columns
is additive: ``ALTER TABLE ... ADD COLUMN`` for the new columns --
the seven identity columns and the two framework-fix columns -- and
``CREATE TABLE IF NOT EXISTS`` for the ``state_audit`` table.
"Additive" is a claim about the DDL, not about the data -- and the
data is the part an operator actually owns.  A routing row that said
``executing`` before the upgrade has to say ``executing`` after it, and
the code that reads it -- the OLD engine, the one that was running
before the upgrade -- has to keep reading it.

Two things have to hold for that, and neither of them is visible from
the DDL alone:

1. **Every old column keeps its value, row by row.**  A migration that
   rewrites a value while it is "only adding a column" is a silent
   data change, and the only way to know it did not is to read the rows
   before and after and compare them one value at a time.
2. **A reader that names the columns it wants still works.**  The old
   reader does not say ``SELECT *`` -- it says ``SELECT plan_id,
   current_phase, ... FROM plan_routing`` -- so it never learns that
   seven columns arrived.  That discipline is the whole reason the
   upgrade can be rolled out without coordinating with every reader.

Contracts pinned here
---------------------
1. ``test_old_columns_unchanged``: the old columns carry the same
   values before and after the migration, on the same rows, and they
   keep their positions -- so even a reader that mapped columns by
   position is unaffected.  Migrating a second time changes nothing.
2. ``test_legacy_reader_still_reads``: the legacy reader -- explicit
   column names, unaware of the new columns -- reads the migrated
   database correctly, and a row it writes is accepted.
3. ``test_new_columns_default_for_old_rows``: the rows that existed
   before the migration come back with the new columns at their
   defaults (``version`` and ``last_applied_seq`` zero, everything else
   NULL), and a second migration does not change that.

The fixture is a database the previous backend could really have left
behind: the same tables, the same ``schema_version`` row, and a
``plan_routing`` table with the ten columns it had before the identity
columns were appended to it.  It lives in this test's own throwaway
data root (``isolated_data_root``), so the operator's database is
never involved.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from state_machine.db.schema import migrate
from tests.fixtures.authority_harness import (
    insert_plan_routing_row,
    seed_legacy_plan_routing,
)

#: The columns ``plan_routing`` had before the executor-identity columns
#: were appended to it.  Spelled out here rather than imported: the
#: point of this file is to describe the OLD shape, and the old shape
#: no longer exists anywhere in the source tree.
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

#: The old table's DDL, as it was before the identity columns existed.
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

#: The columns the migration appends, in the order it appends them.
#:
#: Two groups arrive, and the order is the order the migration appends
#: them in — which is the order ``_DDL_PLAN_ROUTING`` declares them in:
#: the executor-identity columns first (2026-11-12), then the two
#: framework-fix columns (2026-11-23).  ``ALTER TABLE ... ADD COLUMN``
#: appends, so an upgraded table and a table created by the DDL carry
#: the same shape — a reader that compares ``PRAGMA table_info`` of the
#: two sees one shape, not two.
NEW_COLUMNS: tuple[str, ...] = (
    "executor_role",
    "executor_pid",
    "executor_started_at",
    "executor_epoch",
    "executor_token",
    "lease_expires_at",
    "last_applied_seq",
    "plan_kind",
    "framework_fix",
)

#: The new columns that stay empty on a row nobody owns.
NULLABLE_NEW_COLUMNS: tuple[str, ...] = (
    "executor_role",
    "executor_pid",
    "executor_started_at",
    "executor_epoch",
    "executor_token",
    "lease_expires_at",
)

#: The timestamp every fixture row carries.  ``updated_at`` is NOT NULL
#: in the old table too, so even the minimal old-style write had to
#: name it.
FIXTURE_UPDATED_AT = "2026-11-12T00:00:00Z"

#: The rows the legacy database carries.  Each one names only columns
#: the old table had, so the fixture is writable by the old engine.
LEGACY_FIXTURE_ROWS: tuple[dict, ...] = (
    {
        "plan_id": "p1",
        "current_phase": "executing",
        "version": 7,
    },
    {
        # The boundary row: version zero, and an empty -- not NULL --
        # completed_phases, so the comparison can tell "" from NULL.
        "plan_id": "p2",
        "current_phase": "interview",
        "version": 0,
        "completed_phases": "",
    },
    {
        "plan_id": "p3",
        "current_phase": "verification_running",
        "substage": "sub-stage",
        "version": 99,
        "completed_phases": '["interview"]',
        "review_rounds": '{"prd": 2}',
        "flags": '{"arch_enabled": true}',
        "verification": '{"status": "pending"}',
        "last_updated": FIXTURE_UPDATED_AT,
    },
    {
        # The minimal old-style write: it names three columns and lets
        # the rest take the table's defaults.  ``version`` reads back 0.
        "plan_id": "p4",
        "current_phase": "executing",
    },
)

#: What each fixture row reads back as on the OLD columns.  Written out
#: rather than derived from the fixture, so a change in the old table's
#: defaults cannot quietly redefine the expectation.
EXPECTED_LEGACY_VALUES: dict[str, dict[str, Any]] = {
    "p1": {
        "plan_id": "p1",
        "current_phase": "executing",
        "substage": None,
        "version": 7,
        "completed_phases": None,
        "review_rounds": None,
        "flags": None,
        "verification": None,
        "last_updated": None,
        "updated_at": FIXTURE_UPDATED_AT,
    },
    "p2": {
        "plan_id": "p2",
        "current_phase": "interview",
        "substage": None,
        "version": 0,
        "completed_phases": "",
        "review_rounds": None,
        "flags": None,
        "verification": None,
        "last_updated": None,
        "updated_at": FIXTURE_UPDATED_AT,
    },
    "p3": {
        "plan_id": "p3",
        "current_phase": "verification_running",
        "substage": "sub-stage",
        "version": 99,
        "completed_phases": '["interview"]',
        "review_rounds": '{"prd": 2}',
        "flags": '{"arch_enabled": true}',
        "verification": '{"status": "pending"}',
        "last_updated": FIXTURE_UPDATED_AT,
        "updated_at": FIXTURE_UPDATED_AT,
    },
    "p4": {
        "plan_id": "p4",
        "current_phase": "executing",
        "substage": None,
        "version": 0,
        "completed_phases": None,
        "review_rounds": None,
        "flags": None,
        "verification": None,
        "last_updated": None,
        "updated_at": FIXTURE_UPDATED_AT,
    },
}


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    """The column names of ``table``, in order."""
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]


def rows_by_plan_id(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """Every ``plan_routing`` row, keyed by plan id.

    The map holds every column the table has -- the old ones and, once
    the migration ran, the new ones -- so a caller can ask for either.
    """
    columns = _columns(conn, "plan_routing")
    rows: dict[str, dict[str, Any]] = {}
    for record in conn.execute("SELECT * FROM plan_routing"):
        values = dict(zip(columns, record))
        rows[values["plan_id"]] = values
    return rows


def legacy_reader(conn: sqlite3.Connection, plan_id: str) -> dict[str, Any]:
    """The reader the old engine used.

    It names the columns it wants, one by one, and knows nothing about
    the columns the migration added.  That is the whole compatibility
    claim: a reader that names its columns keeps working when the table
    grows underneath it.
    """
    record = conn.execute(
        "SELECT " + ", ".join(LEGACY_COLUMNS)
        + " FROM plan_routing WHERE plan_id = ?",
        (plan_id,),
    ).fetchone()
    if record is None:
        raise KeyError(f"no plan_routing row for {plan_id!r}")
    return dict(zip(LEGACY_COLUMNS, record))


def _legacy_snapshot(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """Every row read with ``SELECT *``, projected onto the old columns.

    Both sides of the comparison are read the same way, and the
    projection is what makes them comparable: the row gains seven
    columns, and the old ten must not move.
    """
    columns = _columns(conn, "plan_routing")
    snapshot: dict[str, dict[str, Any]] = {}
    for record in conn.execute("SELECT * FROM plan_routing"):
        values = dict(zip(columns, record))
        snapshot[values["plan_id"]] = {
            column: values[column] for column in LEGACY_COLUMNS
        }
    return snapshot


def _build_legacy_db(path: Path) -> sqlite3.Connection:
    """A database shaped like the one the previous backend left behind.

    Built by running the production migration and then rewinding
    ``plan_routing`` to its pre-identity shape, so the fixture is a
    database the application really produced: the same tables, the same
    ``schema_version`` row -- ``7`` -- and a routing table that predates
    the identity columns.  That is the exact situation the presence-
    guarded upgrade step exists for: the recorded version says
    "current" while the table itself says otherwise.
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
    seed_legacy_plan_routing(
        conn,
        [
            {**row, "updated_at": row.get("updated_at", FIXTURE_UPDATED_AT)}
            for row in LEGACY_FIXTURE_ROWS
        ],
    )
    return conn


def test_old_columns_unchanged(isolated_data_root) -> None:
    """Every old column keeps its value, on every row, across the migration.

    ``ALTER TABLE ... ADD COLUMN`` is supposed to leave the rows it
    finds alone.  "Supposed to" is not evidence, so this reads the
    table before the migration and after it and compares the old
    columns value by value, row by row.

    Both sides are read with ``SELECT *`` and then projected onto the
    old columns, so the comparison cannot accidentally compare two
    different column sets.
    """
    conn = _build_legacy_db(isolated_data_root.root / "legacy_state.db")
    try:
        before = _legacy_snapshot(conn)
        assert before, "the legacy fixture produced no rows"

        migrate(conn)
        after = _legacy_snapshot(conn)

        assert set(after) == set(before), (
            "the migration changed which plans the routing table holds: "
            f"{sorted(before)} -> {sorted(after)}"
        )
        for plan_id in sorted(before):
            assert after[plan_id] == before[plan_id], (
                f"the migration changed the old columns of {plan_id!r}:\n"
                f"  before={before[plan_id]!r}\n"
                f"  after ={after[plan_id]!r}"
            )

        # The old columns keep their positions: ``ALTER TABLE`` appends,
        # so a reader that mapped columns by position is unaffected too.
        columns = _columns(conn, "plan_routing")
        assert columns[: len(LEGACY_COLUMNS)] == list(LEGACY_COLUMNS), (
            f"the old columns moved or were dropped: {columns!r}"
        )
        assert columns[len(LEGACY_COLUMNS):] == list(NEW_COLUMNS), (
            "the migration appended columns other than the declared ones: "
            f"{columns!r}"
        )

        # Migrating a second time changes nothing at all.
        migrate(conn)
        assert _legacy_snapshot(conn) == before, (
            "a second migrate() changed the old columns"
        )
    finally:
        conn.close()


def test_legacy_reader_still_reads(isolated_data_root) -> None:
    """The old reader still reads the migrated database correctly.

    The old reader names its columns.  It never says ``SELECT *``, so
    the seven columns the migration added are invisible to it -- and it
    keeps working anyway, because naming columns is exactly the
    discipline that makes a schema change safe to roll out.
    """
    conn = _build_legacy_db(isolated_data_root.root / "legacy_state.db")
    try:
        migrate(conn)

        for plan_id, expected in EXPECTED_LEGACY_VALUES.items():
            record = legacy_reader(conn, plan_id)
            assert record == expected, (
                f"the legacy reader read {plan_id!r} wrong:\n"
                f"  expected={expected!r}\n"
                f"  actual  ={record!r}"
            )
            # The reader asked for ten columns and got ten: the new
            # columns do not leak into it.
            assert set(record) == set(LEGACY_COLUMNS), (
                f"the legacy reader returned {sorted(record)!r}, expected "
                f"the old columns {sorted(LEGACY_COLUMNS)!r}"
            )

        # The old engine could also WRITE: a row named with the old
        # columns alone is accepted, and reads back through the old
        # reader.
        insert_plan_routing_row(
            conn,
            "written-by-the-old-engine",
            current_phase="executing",
            updated_at=FIXTURE_UPDATED_AT,
        )
        record = legacy_reader(conn, "written-by-the-old-engine")
        assert record["current_phase"] == "executing", record
        assert record["version"] == 0, record

        # A second migration leaves the reader's answers alone.
        migrate(conn)
        for plan_id, expected in EXPECTED_LEGACY_VALUES.items():
            assert legacy_reader(conn, plan_id) == expected, (
                "a second migrate() changed what the legacy reader sees "
                f"for {plan_id!r}"
            )
    finally:
        conn.close()


def test_new_columns_default_for_old_rows(isolated_data_root) -> None:
    """The rows that existed before the migration come back with the new columns empty.

    A row nobody owns must not come back owned: the identity columns
    are NULL on it and the sequence counter starts at zero.  A row
    that claims an executor it never had is worse than a missing
    column -- it is a lie the authority reads back.
    """
    conn = _build_legacy_db(isolated_data_root.root / "legacy_state.db")
    try:
        migrate(conn)

        rows = rows_by_plan_id(conn)
        assert set(rows) == set(EXPECTED_LEGACY_VALUES), (
            f"the migrated table holds {sorted(rows)!r}, expected "
            f"{sorted(EXPECTED_LEGACY_VALUES)!r}"
        )

        for plan_id, record in rows.items():
            assert record["last_applied_seq"] == 0, (
                f"{plan_id!r} came back with last_applied_seq="
                f"{record['last_applied_seq']!r}, expected 0"
            )
            for column in NULLABLE_NEW_COLUMNS:
                assert record[column] is None, (
                    f"{plan_id!r} came back with {column}="
                    f"{record[column]!r}, expected NULL"
                )
            # ``version`` is an OLD column: the migration does not touch
            # it.  The row the old writer wrote without one carries the
            # table's default of 0; the row that carried 7 still does.
            expected_version = EXPECTED_LEGACY_VALUES[plan_id]["version"]
            assert record["version"] == expected_version, (
                f"{plan_id!r} came back with version={record['version']!r}, "
                f"expected {expected_version!r}"
            )

        # The boundary rows read exactly zero.
        assert rows["p2"]["version"] == 0, rows["p2"]
        assert rows["p4"]["version"] == 0, rows["p4"]

        # A second migration does not fill the new columns in either.
        migrate(conn)
        again = rows_by_plan_id(conn)
        assert again == rows, (
            "a second migrate() changed the migrated rows:\n"
            f"  before={rows!r}\n"
            f"  after ={again!r}"
        )
    finally:
        conn.close()