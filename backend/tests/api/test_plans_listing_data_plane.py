"""The plans listing's data-plane guard: when it refuses, and when it answers.

``GET /api/plans`` answers with an ARRAY of plans, and an array says
nothing about WHERE it came from: an empty array from an instance
pointed at another tree's plans root is indistinguishable, on the wire,
from "this instance has no plans".  So the listing refuses (``503``)
when the state database it reads belongs to ANOTHER tree — it names the
data plane that could not answer instead of answering a coincidence of
shape.

"Knows NONE of the plans in the tree" has TWO meanings, and only one of
them is a mismatch:

* the database holds plan rows and NONE of them is in this tree —
  somebody else's database.  The listing must refuse.
* the database holds NO plan row at all — a fresh instance's database,
  meeting a plans root that still carries an old directory.  The
  database describes NOBODY's plans, so there is nothing to be confused
  with: the listing must answer.

The two cases used to be one, so a fresh instance whose plans root
carries a leftover directory had its whole sidebar turned into a
``503``.  These tests pin BOTH cases, so the guard cannot be fixed by
weakening it: the foreign database must still be refused, and only the
database with no plan row of its own may answer.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from server import app, invalidate_plans_cache


#: The headers a real client sends: the guard header every ``/api/*``
#: request must carry, and the ``Accept`` that says what the caller
#: expects back.
GUARD_HEADERS = {"Accept": "application/json", "X-PDT-Request": "1"}

#: The reason the refusal carries — the contract with whoever reads the
#: 503: "the state database does not describe this plans directory".
MISMATCH_REASON = "state_db_does_not_describe_plans_dir"

#: The bookkeeping directory the product writes under the plans root
#: (``orphan_reaper`` keeps its kill log there).  It is NOT a plan: it
#: is the product's own hidden bookkeeping, and a directory that is not
#: a plan must not turn the listing into a mismatch.
REAPER_DIRNAME = ".orphan_reaper"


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
def state_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """This test's own state database — migrated, and holding no plan row.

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


def _listing_client() -> TestClient:
    """A client that talks to the guarded API the way a real one does."""
    return TestClient(app, base_url="http://127.0.0.1")


def test_fresh_state_db_answers_the_listing(plans_root: Path, state_db: Path):
    """A state database with no plan row of its own must ANSWER, not refuse.

    This is the shape a just-started instance has: its database is new
    (no plan was ever routed through it) and its plans root still
    carries a leftover directory.  The database describes nobody's
    plans, so there is no other instance's state to be confused with —
    the listing answers 200, with the provenance that says where the
    rows came from.
    """
    reaper_dir = plans_root / REAPER_DIRNAME
    reaper_dir.mkdir()
    (reaper_dir / "kill_events.jsonl").write_text("", encoding="utf-8")

    resp = _listing_client().get("/api/plans", headers=GUARD_HEADERS)

    assert resp.status_code == 200, resp.text
    assert "application/json" in (resp.headers.get("content-type") or "")
    body = resp.json()
    assert isinstance(body, list)
    # The bookkeeping directory is not a plan: it must not show up as
    # one, whatever else the listing decides to answer.
    assert REAPER_DIRNAME not in {
        row.get("id") for row in body if isinstance(row, dict)
    }
    # The answer still says which tree it read and which data plane it
    # read it through — an empty array without them is exactly the
    # answer this guard exists to make unambiguous.
    assert resp.headers.get("X-PDT-Plans-Data-Source") == "state_db"
    assert resp.headers.get("X-PDT-Plans-Dir") == str(plans_root)


def test_fresh_state_db_answers_whatever_the_tree_holds(
    plans_root: Path, state_db: Path
):
    """The rule is about the DATABASE, not about the tree.

    A database that holds no plan row describes nobody's plans, so the
    answer it produces is a fact about this instance — even when the
    tree holds a plan directory this instance's database cannot
    describe.  Refusing there would refuse a fact about THIS instance
    on the grounds that it might be a fact about another one, which is
    the guess the guard must not make.
    """
    plan_dir = plans_root / "plan-alpha"
    plan_dir.mkdir()
    (plan_dir / "tasks.json").write_text('{"tasks": []}', encoding="utf-8")

    resp = _listing_client().get("/api/plans", headers=GUARD_HEADERS)

    assert resp.status_code == 200, resp.text
    assert "application/json" in (resp.headers.get("content-type") or "")
    assert isinstance(resp.json(), list)
    # The answer still names the tree it read and the data plane it
    # read it through.
    assert resp.headers.get("X-PDT-Plans-Data-Source") == "state_db"
    assert resp.headers.get("X-PDT-Plans-Dir") == str(plans_root)


def test_the_leftover_plan_directory_is_listed_when_the_database_holds_no_row(
    plans_root: Path, state_db: Path
):
    """A fresh database must not HIDE the plans the tree still holds.

    The database holds no plan row, so it describes nobody's plans and
    the listing answers — but the answer it builds from that database
    alone is EMPTY, and the tree still holds a plan directory.  An
    empty array is the answer "this instance has no plans", which is a
    lie about a tree that holds one.

    So the listing falls back to the tree for the rows the database
    cannot describe: the leftover plan IS listed.  And every row still
    says where it came from — the data plane it was read through and
    the root it was read from — because a row that cannot name its
    source cannot be told apart from another instance's row.
    """
    plan_dir = plans_root / "plan-alpha"
    plan_dir.mkdir()
    (plan_dir / "tasks.json").write_text('{"tasks": []}', encoding="utf-8")

    resp = _listing_client().get("/api/plans", headers=GUARD_HEADERS)

    assert resp.status_code == 200, resp.text
    assert "application/json" in (resp.headers.get("content-type") or "")
    body = resp.json()
    # The answer is an ARRAY of plans — never an object wrapping one.
    assert isinstance(body, list), (
        f"the plans list must be a JSON array; got {type(body).__name__}"
    )
    ids = {row.get("id") for row in body if isinstance(row, dict)}
    assert "plan-alpha" in ids, (
        f"the leftover plan directory must be listed; got {sorted(ids)!r}"
    )

    row = next(
        row for row in body
        if isinstance(row, dict) and row.get("id") == "plan-alpha"
    )
    source = row.get("data_source")
    assert isinstance(source, dict), (
        f"a row must carry the data source of the listing it came from; "
        f"got {source!r}"
    )
    assert source.get("kind") == "state_db", (
        f"the database WAS read — it simply holds no plan row; got {source!r}"
    )
    assert source.get("row_count") == 0, (
        f"the block must say how many rows the DATABASE held; got {source!r}"
    )
    assert row.get("plans_dir") == str(plans_root), (
        f"a row must carry the plans root of the listing it came from; "
        f"got {row.get('plans_dir')!r}"
    )


def test_state_db_of_another_tree_is_still_refused(
    plans_root: Path, state_db: Path
):
    """A database holding ANOTHER tree's plan rows must still be refused.

    The fix for the fresh-database case must not weaken the guard: a
    database that knows plans, and knows none of them here, is somebody
    else's database — and an empty array built from it would read as
    "this instance has no plans".
    """
    plan_dir = plans_root / "plan-alpha"
    plan_dir.mkdir()
    (plan_dir / "tasks.json").write_text('{"tasks": []}', encoding="utf-8")
    # The database knows a plan that is NOT in this tree.
    _remember_plan(state_db, "other-tree-plan")

    resp = _listing_client().get("/api/plans", headers=GUARD_HEADERS)

    assert resp.status_code == 503, resp.text
    body = resp.json()
    assert body.get("reason") == MISMATCH_REASON
    assert body.get("plans_dir") == str(plans_root)
    assert body.get("data_source", {}).get("kind") == "state_db"
    assert body.get("directory_plan_count") == 1


def test_foreign_database_is_refused_even_when_the_tree_holds_no_plan(
    plans_root: Path, state_db: Path
):
    """The refusal does not depend on what the leftover directory is.

    The leftover directory under the plans root is bookkeeping, not a
    plan — but a database that holds another tree's rows is still a
    mismatch, and the answer must still be the refusal.  This is the
    negative control for the fix: the fresh database answers because it
    holds NO plan row, not because the tree looked empty.
    """
    reaper_dir = plans_root / REAPER_DIRNAME
    reaper_dir.mkdir()
    _remember_plan(state_db, "other-tree-plan")

    resp = _listing_client().get("/api/plans", headers=GUARD_HEADERS)

    assert resp.status_code == 503, resp.text
    body = resp.json()
    assert body.get("reason") == MISMATCH_REASON
    assert body.get("plans_dir") == str(plans_root)
