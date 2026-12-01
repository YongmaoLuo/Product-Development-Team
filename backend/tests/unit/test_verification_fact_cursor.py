"""The verification fact cursor: read it, and never fold a failure into 0.

A verification round's facts are numbered, and the numbering is what
says which of them have already been applied.  The plan's own routing
row carries the cursor — ``last_applied_seq`` — and it is the answer to
"where did the facts get to?".

The cursor has to be readable from OUTSIDE the round that wrote it.
A delegated round's parent may lose the child's handle (a restart),
and then the parent's fact pump has no way of knowing which facts were
already applied: it would re-apply every verdict the plan has ever
received, and a verdict applied twice is a verdict written twice.

What this file pins:

* the cursor is read through ONE reader, and that reader answers
  ``None`` — "unknown" — for every way a read can fail: no row, no
  table, a NULL value, a value that is not a number, a database that
  is not there, a read that raises.  It never answers ``0``;
* ``0`` is a REAL cursor (the plan has not applied a fact yet), and
  the two must never be confused;
* the round's ending carries a sequence number only when that number
  is certainly NOT a replay of an applied fact.  The authority refuses
  a replay by returning ``ok`` without writing anything — so a
  replay sequence number would swallow the round's ending whole;
* the reaper resumes the pump from the persisted cursor when the
  handle is gone, and from the handle's own start when it is not;
* the route holds no SQL against the routing table: it asks the reader
  that owns the cursor's vocabulary.

Hermeticity
------------
Everything lives inside ``tmp_path``: the state database and the plan
directory.  No process is spawned — the reaper's child is a fake.
"""

from __future__ import annotations

import ast
import logging
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

# ``server`` first: ``verification_loop`` imports it and ``server`` imports
# back, so importing the inner one first trips the cycle.
import server as server_mod  # noqa: E402
import verification_loop as vl  # noqa: E402
from routes import verification as routes_verification  # noqa: E402
import executor_runtime  # noqa: E402
from tests.fixtures.authority_harness import (  # noqa: E402
    insert_plan_routing_row,
    seed_legacy_plan_routing,
)


#: The plan whose cursor this file reads.
PLAN_ID = "20261129-fact-cursor"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _symbol(module: Any, name: str) -> Any:
    """Fetch a symbol INSIDE the test, so a missing one is a FAILURE.

    A module-level ``from x import y`` would turn a missing symbol into
    a COLLECTION error: the whole file would fail to collect, and the
    red baseline would say nothing about which behaviour is missing.
    """
    assert hasattr(module, name), (
        f"{getattr(module, '__name__', module)} does not define {name}"
    )
    return getattr(module, name)


def _state_db(tmp_path: Path) -> Path:
    """The state database this test's plan lives in."""
    return tmp_path / "state.db"


def _migrated_db(path: Path) -> None:
    """Create the real schema (so the reader meets the real table)."""
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate

    conn = open_db(str(path))
    try:
        migrate(conn)
    finally:
        conn.close()


def _write_routing_row(path: Path, plan_id: str, **columns: Any) -> None:
    """Write a routing row — through the harness, the one writer.

    The authority harness owns every routing row the test tree writes:
    a hand-written statement can carry a column the schema does not
    have, and the static gate holds the tree to that rule.
    """
    from state_machine.db.connection import open as open_db

    conn = open_db(str(path))
    try:
        insert_plan_routing_row(conn, plan_id, **columns)
        conn.commit()
    finally:
        conn.close()


def _nullable_cursor_db(path: Path) -> None:
    """A routing table whose cursor column accepts NULL.

    The production column is ``NOT NULL DEFAULT 0``, so a NULL cursor
    cannot exist in a real row — it is the shape a hand-rolled or
    legacy database has, and the reader has to answer "unknown" for it
    too.  The TABLE is created here; the ROW is written by the
    harness's legacy-shape seeder, which is the one writer.
    """
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            "CREATE TABLE plan_routing ("
            "plan_id TEXT PRIMARY KEY, current_phase TEXT, "
            "version INTEGER, updated_at TEXT, last_applied_seq INTEGER)"
        )
        conn.commit()
    finally:
        conn.close()


def _write_legacy_routing_row(path: Path, **columns: Any) -> None:
    """Write a row into the legacy-shaped table, through the harness."""
    conn = sqlite3.connect(str(path))
    try:
        seed_legacy_plan_routing(conn, [columns])
        conn.commit()
    finally:
        conn.close()


def _point_reader_at(monkeypatch: Any, db_path: Path) -> None:
    """Point the reader's database at ``db_path``."""
    monkeypatch.setattr(
        vl._server, "_state_db_path", lambda *a, **k: db_path
    )


def _set_cursor(monkeypatch: Any, cursor: Any) -> None:
    """Make the route's cursor reader answer ``cursor``."""
    monkeypatch.setattr(
        routes_verification, "_routing_last_applied_seq",
        lambda plan_id: cursor, raising=False,
    )


# ---------------------------------------------------------------------------
# The reader — one entry point, and "unknown" is never 0
# ---------------------------------------------------------------------------


def test_cursor_reader_returns_the_persisted_cursor(tmp_path, monkeypatch):
    """A row that carries a cursor is read back as that cursor."""
    reader = _symbol(vl, "_read_plan_applied_cursor")
    db_path = _state_db(tmp_path)
    _migrated_db(db_path)
    _write_routing_row(
        db_path, PLAN_ID, version=3, executor_epoch=1, last_applied_seq=7,
    )
    _point_reader_at(monkeypatch, db_path)

    assert reader(PLAN_ID) == 7


def test_cursor_reader_answers_unknown_without_a_row(tmp_path, monkeypatch):
    """A plan with no routing row has no cursor — that is "unknown"."""
    reader = _symbol(vl, "_read_plan_applied_cursor")
    db_path = _state_db(tmp_path)
    _migrated_db(db_path)
    _write_routing_row(db_path, "some-other-plan", last_applied_seq=7)
    _point_reader_at(monkeypatch, db_path)

    assert reader(PLAN_ID) is None, (
        "a plan with no routing row must read as unknown, not as 0 — 0 is "
        "the cursor of a plan that has applied no fact yet, and the two "
        "must not be confused"
    )


def test_cursor_reader_answers_unknown_without_the_table(tmp_path, monkeypatch):
    """A database with no routing table has no cursor."""
    reader = _symbol(vl, "_read_plan_applied_cursor")
    db_path = _state_db(tmp_path)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE something_else (id INTEGER)")
        conn.commit()
    finally:
        conn.close()
    _point_reader_at(monkeypatch, db_path)

    assert reader(PLAN_ID) is None, (
        "a routing table that is not there must read as unknown, not as 0"
    )


def test_cursor_reader_answers_unknown_for_a_null_value(tmp_path, monkeypatch):
    """A NULL cursor is unknown — the row says nothing."""
    reader = _symbol(vl, "_read_plan_applied_cursor")
    db_path = _state_db(tmp_path)
    _nullable_cursor_db(db_path)
    _write_legacy_routing_row(
        db_path,
        plan_id=PLAN_ID,
        current_phase="interview",
        version=1,
        updated_at="2026-11-29T00:00:00Z",
        last_applied_seq=None,
    )
    _point_reader_at(monkeypatch, db_path)

    assert reader(PLAN_ID) is None, (
        "a NULL cursor must read as unknown, not as 0"
    )


def test_cursor_reader_answers_unknown_for_a_non_numeric_value(
    tmp_path, monkeypatch,
):
    """A cursor that is not a number cannot be compared with anything."""
    reader = _symbol(vl, "_read_plan_applied_cursor")
    db_path = _state_db(tmp_path)
    _migrated_db(db_path)
    # SQLite keeps a text value in an INTEGER-affinity column as text:
    # it cannot be converted, so it stays what it is.
    _write_routing_row(db_path, PLAN_ID, last_applied_seq="not-a-number")
    _point_reader_at(monkeypatch, db_path)

    assert reader(PLAN_ID) is None, (
        "a cursor that is not a number must read as unknown, not as 0"
    )


def test_cursor_reader_answers_unknown_without_a_database(tmp_path, monkeypatch):
    """A database that is not there has no cursor."""
    reader = _symbol(vl, "_read_plan_applied_cursor")
    _point_reader_at(monkeypatch, tmp_path / "absent" / "state.db")

    assert reader(PLAN_ID) is None, (
        "a missing database must read as unknown, not as 0"
    )


def test_cursor_reader_answers_unknown_for_an_unreadable_path(
    tmp_path, monkeypatch,
):
    """A path that cannot even be resolved has no cursor."""
    reader = _symbol(vl, "_read_plan_applied_cursor")

    def _boom(*args: Any, **kwargs: Any) -> Path:
        raise RuntimeError("the database path could not be resolved")

    monkeypatch.setattr(vl._server, "_state_db_path", _boom)

    assert reader(PLAN_ID) is None, (
        "an unresolvable database path must read as unknown, not as 0"
    )


def test_cursor_reader_answers_unknown_when_the_read_raises(
    tmp_path, monkeypatch, caplog,
):
    """A read that raises is unknown — and it is logged, not swallowed."""
    reader = _symbol(vl, "_read_plan_applied_cursor")
    db_path = _state_db(tmp_path)
    _migrated_db(db_path)
    _write_routing_row(db_path, PLAN_ID, last_applied_seq=7)
    _point_reader_at(monkeypatch, db_path)

    import state_machine.db.connection as db_connection

    def _boom(*args: Any, **kwargs: Any):
        raise RuntimeError("the database could not be opened")

    monkeypatch.setattr(db_connection, "open", _boom)

    with caplog.at_level(logging.ERROR, logger="server"):
        assert reader(PLAN_ID) is None, (
            "a read that raises must read as unknown, not as 0"
        )

    messages = [
        record.getMessage() for record in caplog.records
        if record.name == "server"
    ]
    assert any(
        "[verification_cursor]" in message and PLAN_ID in message
        for message in messages
    ), (
        "a cursor read that fails must be logged with the plan id — "
        f"got {messages!r}"
    )


# ---------------------------------------------------------------------------
# The ending's sequence number — a replay would swallow the ending
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "applied, last_seq, cursor",
    [
        (0, 9, 5),      # nothing was applied — no cursor to move
        (-1, 9, 5),     # a negative count is not a count
        (1, 0, 5),      # no fact reached a sequence number
        (1, -3, 5),     # a negative sequence number is not one
        (1, "abc", 5),  # a sequence number that is not a number
        (1, None, 5),   # no sequence number at all
        (1, 5, 5),      # the ending repeats the cursor — a replay
        (1, 4, 5),      # the ending is behind the cursor — a replay
    ],
)
def test_round_end_seq_refuses_a_replay(
    monkeypatch, applied, last_seq, cursor,
):
    """Only a sequence number that is past the cursor may be offered."""
    round_end_seq = _symbol(routes_verification, "_round_end_seq")
    _set_cursor(monkeypatch, cursor)

    assert round_end_seq(PLAN_ID, last_seq, applied) is None, (
        "a sequence number that is not strictly past the cursor must not "
        "be offered to the authority: it would be refused as a replay, "
        "and a refused replay writes nothing at all — not even the "
        "round's ending"
    )


def test_round_end_seq_refuses_an_unknown_cursor(monkeypatch):
    """An unknown cursor means "cannot tell" — so nothing is offered."""
    round_end_seq = _symbol(routes_verification, "_round_end_seq")
    _set_cursor(monkeypatch, None)

    assert round_end_seq(PLAN_ID, 9, 1) is None, (
        "an unknown cursor must not be treated as 0: a sequence number "
        "offered on a guessed cursor may be a replay, and a replay is "
        "swallowed whole by the authority's guard"
    )


def test_round_end_seq_offers_a_sequence_number_past_the_cursor(monkeypatch):
    """A cursor of 0 and a fact at 1: the ending may carry the 1."""
    round_end_seq = _symbol(routes_verification, "_round_end_seq")
    _set_cursor(monkeypatch, 0)

    assert round_end_seq(PLAN_ID, 1, 1) == 1


def test_round_end_seq_offers_a_sequence_number_past_a_moved_cursor(
    monkeypatch,
):
    """A cursor of 5 and a fact at 6: the ending may carry the 6."""
    round_end_seq = _symbol(routes_verification, "_round_end_seq")
    _set_cursor(monkeypatch, 5)

    assert round_end_seq(PLAN_ID, 6, 1) == 6


# ---------------------------------------------------------------------------
# The route's reader — it asks, it does not read
# ---------------------------------------------------------------------------


def test_route_reader_delegates_to_the_cursor_reader(monkeypatch):
    """The route asks the reader that owns the cursor's vocabulary."""
    routing_last_applied_seq = _symbol(
        routes_verification, "_routing_last_applied_seq",
    )
    assert hasattr(vl, "_read_plan_applied_cursor"), (
        "verification_loop does not define _read_plan_applied_cursor"
    )

    seen: List[str] = []

    def _reader(plan_id: str) -> int:
        seen.append(plan_id)
        return 11

    monkeypatch.setattr(vl, "_read_plan_applied_cursor", _reader)

    assert routing_last_applied_seq(PLAN_ID) == 11
    assert seen == [PLAN_ID], (
        "the route must read the cursor through the one reader that owns "
        f"it — got {seen!r}"
    )


def test_route_reader_answers_unknown_when_the_reader_says_unknown(
    monkeypatch,
):
    """A reader that says "unknown" is passed through as unknown."""
    routing_last_applied_seq = _symbol(
        routes_verification, "_routing_last_applied_seq",
    )
    monkeypatch.setattr(
        vl, "_read_plan_applied_cursor", lambda plan_id: None, raising=False,
    )

    assert routing_last_applied_seq(PLAN_ID) is None


def test_route_reader_answers_unknown_when_the_reader_raises(monkeypatch):
    """A reader that raises must not take the reaper down with it."""
    routing_last_applied_seq = _symbol(
        routes_verification, "_routing_last_applied_seq",
    )

    def _boom(plan_id: str) -> int:
        raise RuntimeError("the cursor could not be read")

    monkeypatch.setattr(vl, "_read_plan_applied_cursor", _boom, raising=False)

    assert routing_last_applied_seq(PLAN_ID) is None, (
        "a reader that raises must read as unknown, not as 0 and not as "
        "an exception the reaper cannot survive"
    )


#: The verbs that open a SQL statement.
_STATEMENT_VERB = re.compile(
    r"^(SELECT|INSERT|UPDATE|DELETE|REPLACE)\b", re.IGNORECASE
)


def _routing_statements_in_route_module() -> List[str]:
    """Every SQL statement the route module spells out against the routing row.

    The route may not hand the database a statement about the routing
    table: the row is read through the reader that owns it and written
    through the one door.  Prose is not a statement, so a docstring may
    talk about the routing table as much as it likes.
    """
    source = Path(routes_verification.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)

    docstrings: set = set()
    for node in ast.walk(tree):
        if not isinstance(
            node,
            (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef),
        ):
            continue
        body = getattr(node, "body", None)
        if not body:
            continue
        first = body[0]
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        ):
            docstrings.add(id(first.value))

    offenders: List[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        if id(node) in docstrings:
            continue
        text = node.value.strip()
        if not _STATEMENT_VERB.match(text):
            continue
        if "plan_routing" in text.lower():
            offenders.append(f"{node.lineno}: {text}")
    return offenders


def test_route_module_holds_no_sql_against_the_routing_table():
    """The route asks the reader; it does not read the row itself."""
    offenders = _routing_statements_in_route_module()
    assert offenders == [], (
        "the route module must hold no SQL against the routing table — "
        f"got {offenders!r}"
    )


# ---------------------------------------------------------------------------
# The reaper — where the pump resumes, and what the ending carries
# ---------------------------------------------------------------------------


class _FakeProcess:
    """A child that has already exited."""

    def poll(self) -> int:
        return 0


class _FakeHandle:
    """A live round's handle: it knows where its own facts started."""

    def __init__(self, fact_seq_start: int = 0) -> None:
        self.fact_seq_start = fact_seq_start


def _reap(
    tmp_path: Path,
    monkeypatch: Any,
    *,
    handle: Any,
    cursor: Any,
    pump_result: Tuple[int, int, Optional[Dict[str, Any]]],
) -> Dict[str, Any]:
    """Reap a round with everything but the cursor faked out."""
    calls: Dict[str, Any] = {"pump": [], "finish": []}

    def _fake_pump(plan_id, plan_dir, *, after_seq=0):
        calls["pump"].append(after_seq)
        return pump_result

    def _fake_finish(*args: Any, **kwargs: Any) -> None:
        calls["finish"].append(kwargs)

    monkeypatch.setattr(server_mod, "_process_of", lambda state: _FakeProcess())
    monkeypatch.setattr(
        server_mod, "_plan_dir", lambda plan_id: tmp_path / "plan",
    )
    monkeypatch.setattr(
        server_mod, "_verification_worker_handle", lambda plan_id: handle,
    )
    monkeypatch.setattr(
        server_mod, "_round_is_invalidated", lambda plan_id, token: False,
    )
    monkeypatch.setattr(
        server_mod, "_persist_verification_terminal", lambda *a, **k: None,
    )
    monkeypatch.setattr(
        server_mod, "_clear_verification_handle", lambda plan_id: None,
    )
    monkeypatch.setattr(
        server_mod, "_release_verification_connection", lambda plan_id: None,
    )
    monkeypatch.setattr(
        routes_verification, "pump_verification_facts", _fake_pump,
    )
    monkeypatch.setattr(
        routes_verification, "finish_verification_stage", _fake_finish,
    )
    monkeypatch.setattr(executor_runtime, "wait_and_record", lambda handle: None)
    _set_cursor(monkeypatch, cursor)

    outcome = routes_verification.reap_verification_round(
        PLAN_ID, {"epoch": 1, "token": "token-1"},
    )
    return {"outcome": outcome, "calls": calls}


def test_reap_resumes_the_pump_from_the_persisted_cursor(
    tmp_path, monkeypatch,
):
    """A handle that is gone: the persisted cursor says where to resume."""
    reaped = _reap(
        tmp_path, monkeypatch,
        handle=None,
        cursor=41,
        pump_result=(2, 42, {"report": None}),
    )

    assert reaped["calls"]["pump"] == [41], (
        "a round whose handle is gone must resume the pump at the "
        "plan's persisted cursor — otherwise every fact the plan has "
        "already applied is applied a second time"
    )


def test_reap_falls_back_to_zero_when_the_cursor_is_unknown(
    tmp_path, monkeypatch,
):
    """An unknown cursor leaves the old fallback: start from the beginning."""
    reaped = _reap(
        tmp_path, monkeypatch,
        handle=None,
        cursor=None,
        pump_result=(2, 42, {"report": None}),
    )

    assert reaped["calls"]["pump"] == [0], (
        "an unreadable cursor must fall back to 0 — re-applying facts is "
        "wasteful, skipping facts that were never applied loses them"
    )


def test_reap_prefers_a_live_handle_over_the_persisted_cursor(
    tmp_path, monkeypatch,
):
    """A live handle knows its own start, and that is the better answer."""
    reaped = _reap(
        tmp_path, monkeypatch,
        handle=_FakeHandle(fact_seq_start=7),
        cursor=41,
        pump_result=(2, 42, {"report": None}),
    )

    assert reaped["calls"]["pump"] == [7], (
        "a live handle's own start must win over the routing cursor — the "
        "handle knows exactly where this round's facts began"
    )


def test_reap_carries_the_pump_sequence_on_the_ending(tmp_path, monkeypatch):
    """The ending carries the sequence number the pump reached."""
    reaped = _reap(
        tmp_path, monkeypatch,
        handle=None,
        cursor=41,
        pump_result=(1, 42, {"report": None}),
    )

    endings = reaped["calls"]["finish"]
    assert endings, "the round's ending never reached the authority"
    assert endings[-1].get("seq") == 42, (
        "the ending must carry the sequence number the pump reached — it "
        "is the only thing that moves the plan's cursor forward"
    )


def test_reap_offers_no_sequence_number_for_a_replay(tmp_path, monkeypatch):
    """An ending that repeats the cursor must not offer it."""
    reaped = _reap(
        tmp_path, monkeypatch,
        handle=None,
        cursor=41,
        pump_result=(1, 41, {"report": None}),
    )

    endings = reaped["calls"]["finish"]
    assert endings, "the round's ending never reached the authority"
    assert endings[-1].get("seq") is None, (
        "an ending that repeats the cursor must carry no sequence number — "
        "the authority would take it as a replay and write nothing at all"
    )
