"""The plans listing on a state database that holds no plan row.

A fresh instance's database is empty — no plan was ever routed through
it — and the plans root it serves may still hold a plan directory left
over from an earlier run.  The listing must answer THAT tree: an empty
array is the answer "this instance has no plans", which is a lie about
a tree that holds one.

The answer must also SAY where it came from, because the rows of a
directory scan and the rows of a database are told apart by their
provenance and by nothing else.  Every row names the data plane it was
read through (``data_source``) and the plans root it was read from
(``plans_dir``), and the data plane block says how many rows the
DATABASE held — zero here, because the rows came from the tree.

This is the unit-lane pin of that contract: it exercises
:func:`routes.plans._list_plans_impl` directly, so a regression in the
computation is caught even when the route still answers 200.  The API
lane pins the same contract on the wire
(``backend/tests/api/test_plans_listing_data_plane.py``).

The negative control is here too: a database that holds ANOTHER tree's
rows must still be REFUSED.  The empty-database fallback must not turn
the guard off.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

# ``server`` is imported FIRST: it imports ``routes.plans`` itself, so
# importing the route module first would make the two import each other
# half-initialized (the route module needs the server, the server needs
# the route module).
from server import app, invalidate_plans_cache
from routes import plans as routes_plans


#: The plan directory a leftover run leaves behind.  It carries
#: ``tasks.json``, which is what makes the directory a PLAN (see
#: ``routes.plans._carries_plan_artifact``).
PLAN_ID = "plan-alpha"

#: The keys of a row that describe the PLAN, not the data plane it was
#: read through.  The empty-database listing must produce the same plan
#: content as the no-database listing — only the provenance block
#: differs (the database was read, and it held no row).
CONTENT_KEYS = (
    "id",
    "status",
    "phase",
    "label",
    "current_phase",
    "current_phase_label",
    "steps",
    "flags",
    "branch",
    "artifacts",
)


def _write_plan(plans_root: Path, plan_id: str = PLAN_ID) -> Path:
    """Leave a plan directory behind in ``plans_root``."""
    plan_dir = plans_root / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "tasks.json").write_text('{"tasks": []}', encoding="utf-8")
    return plan_dir


def _fake_request() -> Request:
    """A request the listing can be handed.

    The listing reads the state database through the server's own
    resolver, which takes the request but does not read it; this keeps
    the call honest about its signature anyway.
    """
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/plans",
            "query_string": b"",
            "headers": [],
        }
    )


def _listing(include_terminal: bool = False) -> List[Dict[str, Any]]:
    """The rows :func:`routes.plans._list_plans_impl` computes."""
    rows, _provenance = routes_plans._list_plans_impl(
        _fake_request(), include_terminal
    )
    return rows


def _remember_plan(state_db_path: Path, plan_id: str) -> None:
    """Give the state database a routing row for ``plan_id``."""
    from state_machine.db.connection import open as open_db
    from state_machine.repositories.routing_repository import (
        RoutingRepository,
    )

    conn = open_db(state_db_path)
    try:
        RoutingRepository(conn).insert(plan_id, "ready")
    finally:
        conn.close()


@pytest.fixture
def plans_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """This test's own plans root, with the listing cache emptied."""
    root = tmp_path / "plans"
    root.mkdir()
    monkeypatch.setattr("server.PLANS_DIR", root)
    invalidate_plans_cache()
    yield root
    invalidate_plans_cache()


@pytest.fixture
def empty_state_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A state database that exists, is migrated, and holds no plan row.

    The path is redirected through the documented seam
    (``PDT_STATE_DB_PATH``), so the test never touches the operator's
    database.
    """
    db_path = tmp_path / "state.db"
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(db_path))
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate

    conn = open_db(db_path)
    try:
        migrate(conn)
    finally:
        conn.close()
    return db_path


def test_the_leftover_plan_is_listed_although_the_database_holds_no_row(
    plans_root: Path, empty_state_db: Path
):
    """An empty database must not HIDE the plans the tree still holds.

    The database holds no plan row, so it describes nobody's plans and
    the listing answers — but the answer it builds from that database
    alone is EMPTY, and the tree still holds a plan directory.  An empty
    array is the answer "this instance has no plans", which is a lie
    about a tree that holds one.

    So the rows fall back to the tree, the way the no-database path
    does, and the leftover plan IS listed.
    """
    _write_plan(plans_root)

    rows = _listing()

    ids = {row.get("id") for row in rows}
    assert PLAN_ID in ids, (
        f"a tree that holds a plan must not answer with an empty array; "
        f"got {sorted(i for i in ids if i)!r}"
    )


def test_every_row_says_the_database_held_no_row(
    plans_root: Path, empty_state_db: Path
):
    """The row count says how many rows the DATABASE held — zero here.

    The rows came from the tree, so the block must not claim the
    database produced them: it says the database was read (``state_db``)
    and that it held no row of its own (``row_count`` 0).  A row count
    that followed the tree instead would say "this instance's database
    holds these plans", which is exactly the claim that is false.
    """
    _write_plan(plans_root)

    rows = _listing()

    assert rows, "the listing must not be empty — the tree holds a plan"
    for row in rows:
        source = row.get(routes_plans.LIST_DATA_SOURCE_KEY)
        assert isinstance(source, dict), (
            f"a row must carry the data source of the listing it came "
            f"from; got {source!r}"
        )
        assert source.get("kind") == routes_plans.LIST_DATA_SOURCE_STATE_DB, (
            f"the database WAS read — it simply holds no plan row; "
            f"got {source!r}"
        )
        assert source.get("row_count") == 0, (
            f"the block must say how many rows the DATABASE held; "
            f"got {source!r}"
        )


def test_every_row_names_the_plans_root_it_was_read_from(
    plans_root: Path, empty_state_db: Path
):
    """A row that cannot name its source cannot be told apart.

    The rows are read out of the tree, and the tree is what a reader has
    to be able to check: the row says which root it was read from, so an
    answer about one tree can never be read as an answer about another.
    """
    _write_plan(plans_root)

    rows = _listing()

    assert rows, "the listing must not be empty — the tree holds a plan"
    for row in rows:
        assert row.get(routes_plans.LIST_PLANS_DIR_KEY) == str(plans_root), (
            f"a row must carry the plans root of the listing it came "
            f"from; got {row.get(routes_plans.LIST_PLANS_DIR_KEY)!r}"
        )


def test_the_merged_rows_carry_the_routing_row_fields(
    plans_root: Path,
    empty_state_db: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """The rows merged in are the rows the no-database path builds.

    The listing falls back to the tree when the database holds no row
    of its own, and the rows it merges in must be the routing rows the
    no-database path builds: a plan id, and phase fields that are
    empty — a directory scan reads no phase, so a row built from it can
    only carry what the tree itself says.
    """
    _write_plan(plans_root)

    scanned: List[List[Dict[str, Any]]] = []
    original = routes_plans._directory_plan_rows

    def _recording() -> List[Dict[str, Any]]:
        rows = original()
        scanned.append(rows)
        return rows

    monkeypatch.setattr(routes_plans, "_directory_plan_rows", _recording)

    _listing()

    assert scanned, "the listing must fall back to the directory scan"
    merged = [row for batch in scanned for row in batch]
    assert merged, "the directory scan must have produced a row"
    for row in merged:
        assert set(row) == {
            "plan_id",
            "current_phase",
            "substage",
            "version",
            "updated_at",
            "archived",
        }, (
            f"the merged row must have the routing row's shape — the same "
            f"fields the no-database path builds; got {row!r}"
        )
        assert row["plan_id"] == PLAN_ID
        assert row["current_phase"] is None
        assert row["substage"] is None
        assert row["version"] is None
        assert row["updated_at"] is None


def test_the_rows_have_the_shape_of_the_no_database_rows(
    plans_root: Path,
    empty_state_db: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """The fallback rows are the rows the no-database path produces.

    The empty-database listing falls back to the tree, and the shape of
    the rows it falls back to is the shape the listing produces when
    there is no database at all — the same plan content, field for
    field.  Only the provenance differs: the no-database path degraded
    to a scan, while this one read a database that held no row.
    """
    _write_plan(plans_root)
    from_database = _listing()

    # The same tree, read with NO state database at all: the listing
    # degrades to a directory scan, and the rows it builds are the rows
    # the empty-database path must fall back to.
    monkeypatch.setenv(
        "PDT_STATE_DB_PATH", str(plans_root.parent / "absent-state.db")
    )
    without_database = _listing()

    assert [row.get("id") for row in without_database] == [
        row.get("id") for row in from_database
    ], "the two listings must describe the same plans"
    for scanned_row, database_row in zip(without_database, from_database):
        for key in CONTENT_KEYS:
            assert database_row.get(key) == scanned_row.get(key), (
                f"the row must carry the same {key!r} whichever data plane "
                f"produced it; got {database_row.get(key)!r} and "
                f"{scanned_row.get(key)!r}"
            )


def test_the_response_body_is_a_json_array(
    plans_root: Path, empty_state_db: Path
):
    """The wire shape: an ARRAY of plans, never an object wrapping one.

    The empty-database fallback changes where the rows come from; it
    does not change what the response body is.
    """
    _write_plan(plans_root)

    resp = TestClient(app, base_url="http://127.0.0.1").get(
        "/api/plans", headers={"Accept": "application/json"}
    )

    assert resp.status_code == 200, resp.text
    assert "application/json" in (resp.headers.get("content-type") or "")
    body = resp.json()
    assert isinstance(body, list), (
        f"the plans list must be a JSON array; got {type(body).__name__}"
    )
    assert PLAN_ID in {row.get("id") for row in body if isinstance(row, dict)}


def test_a_database_holding_another_trees_rows_is_still_refused(
    plans_root: Path, empty_state_db: Path
):
    """The fallback must not turn the guard off.

    A database that knows a plan and knows none of the plans in this
    tree is somebody else's database: the empty answer built from it
    would read as "this instance has no plans", which is a fact about
    the wrong instance.  The empty-database fallback is for a database
    that holds NO row of its own, and only for that one.
    """
    _write_plan(plans_root)
    _remember_plan(empty_state_db, "other-tree-plan")

    with pytest.raises(routes_plans.PlansDataPlaneMismatch):
        _listing()


def test_the_refusal_still_answers_503_over_the_wire(
    plans_root: Path, empty_state_db: Path
):
    """The refusal reaches the wire with the reason that names it."""
    _write_plan(plans_root)
    _remember_plan(empty_state_db, "other-tree-plan")

    resp = TestClient(app, base_url="http://127.0.0.1").get(
        "/api/plans", headers={"Accept": "application/json"}
    )

    assert resp.status_code == 503, resp.text
    body = resp.json()
    assert body.get("reason") == routes_plans.LIST_DATA_PLANE_MISMATCH_REASON
    assert body.get(routes_plans.LIST_PLANS_DIR_KEY) == str(plans_root)
