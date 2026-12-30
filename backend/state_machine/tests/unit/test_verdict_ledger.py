"""The verdict ledger (``plan_verdict_ledger``) — one row per verdict.

2026-12-30: the verdict history used to live in ONE JSON array per plan
(``plan_verification.verdicts``).  Every append read that column,
decoded it, appended one dict and re-encoded the whole thing — 24.35 MB
of JSON for the busiest plan, with the write lock held for the
duration — and every read decoded it again.

These tests pin the ledger's contract:

  * an append adds **one row** and leaves the legacy column empty;
  * ``verdicts()`` gives the history in the order it was recorded, and
    ``latest_verdicts()`` gives every VP's **last** verdict;
  * the migration moves a legacy column into the ledger **once**, keeps
    every entry (including a legacy dict-shaped column), and is
    idempotent;
  * a reader that finds no ledger row still answers from the legacy
    column (a row written before the migration, or a test that wrote
    the column directly).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from state_machine.db.connection import open as open_db
from state_machine.db.schema import migrate
from state_machine.repositories.verification_repository import (
    VerificationRepository,
)


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "state.db"
    conn = open_db(path)
    migrate(conn)
    conn.close()
    return path


def _repo(db_path: Path):
    conn = open_db(db_path)
    return conn, VerificationRepository(conn)


def _ledger_rows(conn, plan_id: str = "p1") -> list[tuple[int, dict]]:
    """The ledger's rows for a plan — ``(seq, verdict)`` pairs, in order."""
    return [
        (row[0], json.loads(row[1]))
        for row in conn.execute(
            "SELECT seq, verdict_json FROM plan_verdict_ledger "
            "WHERE plan_id = ? ORDER BY seq",
            (plan_id,),
        ).fetchall()
    ]


def _legacy_column(conn, plan_id: str = "p1"):
    raw = conn.execute(
        "SELECT verdicts FROM plan_verification WHERE plan_id = ?",
        (plan_id,),
    ).fetchone()[0]
    return None if raw is None else json.loads(raw)


def _verdict(vp_id: str, status: str, **extra) -> dict:
    verdict = {"vp_id": vp_id, "status": status}
    verdict.update(extra)
    return verdict


# ---------------------------------------------------------------------------
# 1. An append adds one ledger row and leaves the legacy column empty
# ---------------------------------------------------------------------------


def test_append_verdict_adds_one_ledger_row_and_empties_the_column(
    db_path: Path,
) -> None:
    conn, repo = _repo(db_path)
    repo.insert("p1", "running", verdicts=[])

    repo.append_verdict("p1", _verdict("VP-001", "PASSED"))

    assert _ledger_rows(conn) == [(1, _verdict("VP-001", "PASSED"))]
    assert _legacy_column(conn) == []
    assert repo.current("p1")["verdicts"] == []
    conn.close()


def test_append_verdict_never_grows_the_legacy_column(db_path: Path) -> None:
    """Ten appends → ten ledger rows, and the column stays empty.

    This is the write-amplification fix itself: the old column grew by
    the whole history on every append.
    """
    conn, repo = _repo(db_path)
    repo.insert("p1", "running", verdicts=[])

    for index in range(10):
        repo.append_verdict("p1", _verdict(f"VP-{index:03d}", "PASSED"))

    assert len(_ledger_rows(conn)) == 10
    assert _legacy_column(conn) == []
    conn.close()


def test_append_verdict_for_an_unknown_plan_still_raises(db_path: Path) -> None:
    conn, repo = _repo(db_path)
    with pytest.raises(KeyError):
        repo.append_verdict("nope", _verdict("VP-001", "PASSED"))
    conn.close()


# ---------------------------------------------------------------------------
# 2. The two read shapes
# ---------------------------------------------------------------------------


def test_verdicts_keeps_the_append_order_and_latest_takes_the_last(
    db_path: Path,
) -> None:
    conn, repo = _repo(db_path)
    repo.insert("p1", "running", verdicts=[])
    repo.append_verdict("p1", _verdict("VP-001", "PASSED", round=1))
    repo.append_verdict("p1", _verdict("VP-002", "FAILED", round=1))
    repo.append_verdict("p1", _verdict("VP-001", "FAILED", round=2))

    # The history keeps every verdict, in the order it was recorded.
    assert repo.verdicts("p1") == [
        _verdict("VP-001", "PASSED", round=1),
        _verdict("VP-002", "FAILED", round=1),
        _verdict("VP-001", "FAILED", round=2),
    ]
    # The map holds each VP's LAST verdict — the rule the write side
    # has always followed (a later verdict overwrites the earlier one).
    assert repo.latest_verdicts("p1") == {
        "VP-001": _verdict("VP-001", "FAILED", round=2),
        "VP-002": _verdict("VP-002", "FAILED", round=1),
    }
    # The map keeps the order the VPs were first judged in — the order
    # the buckets and the card are built in.
    assert list(repo.latest_verdicts("p1")) == ["VP-001", "VP-002"]
    conn.close()


def test_latest_verdicts_drops_a_verdict_without_a_vp(db_path: Path) -> None:
    """A verdict that cannot be attributed to a VP says nothing about
    any VP — it is dropped, exactly as the legacy reader dropped it."""
    conn, repo = _repo(db_path)
    repo.insert("p1", "running", verdicts=[])
    repo.append_verdict("p1", {"status": "PASSED"})
    repo.append_verdict("p1", _verdict("VP-001", "PASSED"))

    assert list(repo.latest_verdicts("p1")) == ["VP-001"]
    conn.close()


# ---------------------------------------------------------------------------
# 3. The legacy column as a fallback (a row written before the migration)
# ---------------------------------------------------------------------------


def test_a_row_without_ledger_rows_is_read_from_the_legacy_column(
    db_path: Path,
) -> None:
    """A plan whose verdicts are still in the column (written before the
    migration, or written directly) is still answered."""
    conn, repo = _repo(db_path)
    repo.insert(
        "p1", "running",
        verdicts=[_verdict("VP-001", "PASSED"), _verdict("VP-001", "FAILED")],
    )

    assert repo.verdicts("p1") == [
        _verdict("VP-001", "PASSED"), _verdict("VP-001", "FAILED"),
    ]
    assert repo.latest_verdicts("p1") == {
        "VP-001": _verdict("VP-001", "FAILED"),
    }
    conn.close()


def test_append_verdict_drains_the_legacy_column_into_the_ledger(
    db_path: Path,
) -> None:
    """The first append moves a legacy column into the ledger.

    Otherwise the history would be split in two — the column would hold
    the old verdicts and the ledger the new ones — and a reader of one
    would miss the other.
    """
    conn, repo = _repo(db_path)
    repo.insert("p1", "running", verdicts=[_verdict("VP-001", "PASSED")])

    repo.append_verdict("p1", _verdict("VP-002", "FAILED"))

    assert _ledger_rows(conn) == [
        (1, _verdict("VP-001", "PASSED")),
        (2, _verdict("VP-002", "FAILED")),
    ]
    assert _legacy_column(conn) == []
    conn.close()


# ---------------------------------------------------------------------------
# 4. The migration's backfill
# ---------------------------------------------------------------------------


def _legacy_db(tmp_path: Path, name: str, verdicts_json: str) -> Path:
    """A v7-shaped database: the tables, and a row with a legacy column."""
    path = tmp_path / name
    conn = open_db(path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS plan_verification ("
        " plan_id TEXT PRIMARY KEY,"
        " verification_status TEXT NOT NULL,"
        " round INTEGER NOT NULL DEFAULT 0,"
        " max_rounds INTEGER NOT NULL DEFAULT 3,"
        " verification_stop_reason TEXT,"
        " runtime_state TEXT, executor_state TEXT, progress_state TEXT,"
        " results TEXT, verdicts TEXT, execution_results TEXT,"
        " started_at TEXT, updated_at TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY)"
    )
    conn.execute("INSERT INTO schema_version (version) VALUES (7)")
    conn.execute(
        "INSERT INTO plan_verification (plan_id, verification_status, verdicts,"
        " updated_at) VALUES ('p1', 'running', ?, '2026-12-30T00:00:00Z')",
        (verdicts_json,),
    )
    conn.close()
    return path


def test_migrate_backfills_the_ledger_from_the_legacy_column(
    tmp_path: Path,
) -> None:
    """Every entry of the legacy column becomes a ledger row, in order.

    The list shape is the one the executor has written since the column
    was introduced, and it can hold the **same VP twice** (a VP judged
    again in a later round).  Both entries are kept — the ledger is the
    history, and the history is what the cross-round reuse judgement
    reads.
    """
    path = _legacy_db(
        tmp_path,
        "state.db",
        json.dumps([
            _verdict("VP-001", "PASSED", round=1),
            _verdict("VP-002", "FAILED", round=1),
            _verdict("VP-001", "FAILED", round=2),
        ]),
    )

    conn = open_db(path)
    migrate(conn)

    assert _ledger_rows(conn) == [
        (1, _verdict("VP-001", "PASSED", round=1)),
        (2, _verdict("VP-002", "FAILED", round=1)),
        (3, _verdict("VP-001", "FAILED", round=2)),
    ]
    # The column is emptied — the ledger is the only place the history
    # lives from here on.
    assert _legacy_column(conn) == []
    # And the reader answers from the ledger now.
    repo = VerificationRepository(conn)
    assert repo.verdicts("p1") == [
        _verdict("VP-001", "PASSED", round=1),
        _verdict("VP-002", "FAILED", round=1),
        _verdict("VP-001", "FAILED", round=2),
    ]
    assert repo.latest_verdicts("p1") == {
        "VP-001": _verdict("VP-001", "FAILED", round=2),
        "VP-002": _verdict("VP-002", "FAILED", round=1),
    }
    conn.close()


def test_migrate_backfills_the_legacy_dict_shape(tmp_path: Path) -> None:
    """The legacy ``{vp_id: verdict}`` shape is backfilled too.

    Nothing may be dropped: the map's key is the VP id, and the verdict
    it holds is stored whole.  The verdict is given the ``vp_id`` it was
    filed under, so the two legacy shapes read the same way afterwards.
    """
    path = _legacy_db(
        tmp_path,
        "state.db",
        json.dumps({
            "VP-001": {"status": "PASSED", "round": 1},
            "VP-002": {"status": "FAILED", "round": 1},
        }),
    )

    conn = open_db(path)
    migrate(conn)

    rows = _ledger_rows(conn)
    assert [seq for seq, _verdict_dict in rows] == [1, 2]
    assert [entry["vp_id"] for _seq, entry in rows] == ["VP-001", "VP-002"]
    assert [entry["status"] for _seq, entry in rows] == ["PASSED", "FAILED"]
    assert _legacy_column(conn) == []
    repo = VerificationRepository(conn)
    assert repo.latest_verdicts("p1") == {
        "VP-001": {"status": "PASSED", "round": 1, "vp_id": "VP-001"},
        "VP-002": {"status": "FAILED", "round": 1, "vp_id": "VP-002"},
    }
    conn.close()


def test_migrate_backfill_is_idempotent(tmp_path: Path) -> None:
    """Migrating twice does not double the ledger.

    The backfill runs once (the version moves), but a second
    ``migrate()`` call must not insert the same verdicts again.
    """
    path = _legacy_db(
        tmp_path,
        "state.db",
        json.dumps([_verdict("VP-001", "PASSED"), _verdict("VP-002", "FAILED")]),
    )

    conn = open_db(path)
    migrate(conn)
    first = _ledger_rows(conn)
    migrate(conn)
    second = _ledger_rows(conn)

    assert first == second
    assert len(second) == 2
    conn.close()


def test_migrate_leaves_a_current_database_read_only(tmp_path: Path) -> None:
    """The fast path still issues no DDL and takes no write lock.

    ``migrate()`` runs on every connection open (the per-request
    connections serving ``/api/plans`` poll every few seconds), so the
    ledger's presence guard has to be a **read**.
    """
    path = tmp_path / "state.db"
    conn = open_db(path)
    migrate(conn)
    conn.close()

    statements: list[str] = []

    class _Recording:
        def __init__(self, inner):
            object.__setattr__(self, "_inner", inner)

        def execute(self, sql, *args, **kwargs):
            statements.append(sql)
            return self._inner.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(object.__getattribute__(self, "_inner"), name)

    conn = open_db(path)
    try:
        migrate(_Recording(conn))
    finally:
        conn.close()

    writes = [
        sql for sql in statements
        if sql.strip().upper().startswith(("CREATE", "ALTER", "DROP", "BEGIN"))
    ]
    assert writes == [], writes
