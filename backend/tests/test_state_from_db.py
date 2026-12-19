"""Integration tests for GET /api/plan/{plan_id}/state-from-db.

This endpoint is dedicated to integration tests that need to read the
``state.db.plan_routing`` table directly — it bypasses the
``/state`` route's JSON-on-disk + migration logic and is independent
of any plan-directory file.  The endpoint contract is intentionally
narrow: only the three fields the brief pins
(``plan_id``, ``current_phase``, ``completed_phases``).

Schema used by the endpoint (per the task brief):

    CREATE TABLE plan_routing (
        plan_id          TEXT,
        current_phase    TEXT NULL,
        completed_phases TEXT JSON
    );

The endpoint is read-only against the SQLite file at
``server._state_db_path()``.  The integration tests below monkeypatch
that helper to a per-test ``tmp_path / state.db`` so the test is
fully isolated from the developer's real ``state.db``.

TDD spec (pinned by the task brief):

  1. ``test_returns_plan_state_for_existing_plan``
       Happy path: a row exists; the response carries the three
       fields, ``current_phase`` and ``completed_phases`` are
       correctly decoded (``completed_phases`` is a list, not the
       raw JSON string).

  2. ``test_returns_404_when_plan_not_in_routing``
       Empty routing table; response is HTTP 404 + error_code
       ``PLAN_NOT_FOUND``.

  3. ``test_returns_503_when_state_db_missing``
       ``state.db`` does not exist on disk; response is HTTP 503 +
       error_code ``STATE_DB_MISSING``.

  4. ``test_completed_phases_json_decode``
       ``completed_phases='["a","b"]'`` -> response carries the
       decoded Python list (NOT the raw string).

  5. ``test_missing_state_db_survives_a_background_writer``
       The permanent negative control for the "state db missing"
       contract: a background writer that runs the production write
       path against the endpoint's own state-database path, to
       completion, BEFORE the request — and the answer is still 503 /
       STATE_DB_MISSING.
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
from pathlib import Path
from typing import Iterator

import pytest
from fastapi.testclient import TestClient
from tests.fixtures.authority_harness import insert_plan_routing_row


# ---------------------------------------------------------------------------
# Schema bootstrap helpers
# ---------------------------------------------------------------------------


# The schema the brief pins.  We deliberately do NOT touch the
# production ``state.db`` schema (which uses ``stage`` / ``substage``
# / ``version`` / ``updated_at``); this endpoint is a *separate*
# contract that talks to plan_routing with the column names the
# brief specifies.
#
# 2026-09-14: the bootstrap DROPs first instead of relying on
# ``CREATE TABLE IF NOT EXISTS``.  A leaked background verification
# thread from an earlier test in the same process can still call
# ``_persist_verification_terminal`` (which ``open_db``s +
# ``migrate``s whichever ``PDT_STATE_DB_PATH`` is current) between this
# helper's unlink and its INSERT, recreating ``plan_routing`` with the
# PRODUCTION schema — the brief's reduced-column INSERT then dies with
# ``IntegrityError: NOT NULL constraint failed:
# plan_routing.current_phase`` (red in the 2026-09-14 full-lane run; the file
# passes in isolation).  Dropping and recreating makes the bootstrap
# deterministic regardless of what a concurrent writer did to the file.
#
# 2026-10-28: dropping first was only half the answer, because the window
# was never the schema — it was the *unlink*.  A concurrent writer that
# lands while the file is being rebuilt leaves a torn image behind and the
# reader gets ``database disk image is malformed`` (red in the PR #49
# root-5 shard, 1 in N runs, same 250 tests).  ``_create_state_db`` now
# builds the database at a staging path and ``os.replace``s it in, so no
# reader can ever observe a partially built file.
PLAN_ROUTING_SCHEMA_SQL = """
DROP TABLE IF EXISTS plan_routing;
CREATE TABLE plan_routing (
    plan_id          TEXT PRIMARY KEY,
    current_phase    TEXT,
    completed_phases TEXT
)
"""


def _create_state_db(db_path, rows=None):
    """Create a fresh ``state.db`` file with the brief's schema.

    Parameters
    ----------
    db_path:
        Path where the SQLite file will be created.  Any existing
        file at this location is overwritten.
    rows:
        Optional iterable of ``(plan_id, current_phase,
        completed_phases_json_str)`` tuples to insert after the
        schema is created.  ``completed_phases_json_str`` is the
        raw JSON string the helper will store verbatim (use
        ``None`` to insert SQL NULL).

    The file is built at a staging path and swapped in with
    ``os.replace`` — never assembled in place.  The application keeps
    resolving ``_state_db_path()`` on every call, so a background
    worker from an earlier test (or this test's own lifespan) can open
    *this* path at any moment; a writer that lands between an
    ``unlink`` and the first ``INSERT`` sees a half-built file, and the
    endpoint then reads ``database disk image is malformed`` (the
    variant that survived the 2026-09-14 DROP-first fix — see the
    flake notes at the bottom of this module).  An ``os.replace``
    gives every reader either the previous complete database or the
    new complete one, never a partial one.

    The ``-wal`` / ``-shm`` / ``-journal`` sidecars go with it: the
    previous database left them behind, and a fresh main file sitting
    next to another incarnation's WAL is the other way a reader ends
    up looking at an image it cannot parse.
    """
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)

    fd, staging_name = tempfile.mkstemp(
        prefix=db_path.name + ".", suffix=".building", dir=str(db_path.parent)
    )
    os.close(fd)
    staging = Path(staging_name)
    try:
        conn = sqlite3.connect(str(staging))
        try:
            conn.executescript(PLAN_ROUTING_SCHEMA_SQL)
            if rows:
                for plan_id, current_phase, completed_phases in rows:
                    insert_plan_routing_row(
                        conn,
                        plan_id,
                        current_phase=current_phase,
                        completed_phases=completed_phases,
                    )
            conn.commit()
        finally:
            conn.close()
        for suffix in ("-wal", "-shm", "-journal"):
            # ``missing_ok``: a live connection can drop these between the
            # check and the unlink, and that race is the whole subject here.
            Path(str(db_path) + suffix).unlink(missing_ok=True)
        os.replace(staging, db_path)
    finally:
        for leftover in [staging] + [
            Path(str(staging) + s) for s in ("-wal", "-shm", "-journal")
        ]:
            leftover.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def state_db_path(tmp_path):
    """Return the ``tmp_path / state.db`` the autouse conftest fixture points at.

    The autouse ``isolated_plans_dir`` fixture in ``tests/conftest.py``
    monkeypatches ``server._state_db_path`` to return
    ``tmp_path / state.db`` (no request arg).  We expose that path
    here so individual tests can pre-populate it with the brief's
    schema before exercising the endpoint.
    """
    return tmp_path / "state.db"


@pytest.fixture
def client(state_db_path, fake_cc_switch_home) -> Iterator[TestClient]:
    """Build a FastAPI TestClient and pre-create an empty state.db.

    Most tests that need a non-empty routing table call
    ``_create_state_db(state_db_path, rows=...)`` BEFORE issuing
    the HTTP request; the test that asserts "db missing" simply
    removes the file before the request.

    ``fake_cc_switch_home`` is not about this endpoint: entering the
    TestClient runs the app's lifespan, which resolves the provider
    fallback chain, which needs both the optimiser's
    ``provider-order.json`` (supplied session-wide by
    ``_provider_order_contract_file``) and ``~/.cc-switch/cc-switch.db``.
    Neither ships in a git checkout, so without it the app fails to
    start here for an environment reason and every assertion below
    would be reporting that instead of the endpoint's behaviour.
    """
    # Pre-create an empty state.db so the autouse fixture's path
    # actually exists on disk for tests that don't want to seed
    # rows but DO want the file present.
    _create_state_db(state_db_path)
    from server import app

    with TestClient(app) as c:
        yield c


# ---------------------------------------------------------------------------
# A state database that cannot be created (VP-027, CI run 49140252165)
# ---------------------------------------------------------------------------
#
# 2026-12-14: the "state.db is missing" contract was still a race.  The
# endpoint answers 503 only while the file is absent, and the file was
# absent *because the test had just unlinked it* — a statement about the
# past, not a guarantee about the moment of the request.  Between that
# unlink and the request the application starts (the lifespan resolves the
# provider chain), and any background writer that outlived an earlier test
# resolves ``server._state_db_path()`` AT CALL TIME and opens the database
# through the production connection factory — which CREATES the missing
# file.  The endpoint then sees an existing database, finds no routing row,
# and answers 404 / PLAN_NOT_FOUND instead of 503 / STATE_DB_MISSING.
#
# That is what CI run 49140252165 (shard "Unit tests (root-1)") recorded —
# ``assert 404 == 503`` — and main's nightly run 49075625640 recorded the
# same assertion.  It is not a regression of the refactor under review; it
# is this repository's known "a writer crossed the test boundary" defect
# (the ``clean_execution_state`` notes in ``tests/conftest.py`` list its
# earlier shapes) showing up in a third shape: the file is REBUILT, so the
# endpoint changes its ANSWER instead of failing to read.
#
# The repair is to stop making the 503 depend on "the file happens not to
# have been rebuilt": the test now points the endpoint at a state database
# that NO writer can create.  Two shapes were considered and rejected —
# both because the application's instance lock lives at
# ``<state.db>.instance.lock`` NEXT TO the database and mkdirs that same
# parent, so a parent that cannot be a directory stops the app itself:
#
#   * the database's parent is a regular file — the lock's
#     ``mkdir(parents=True, exist_ok=True)`` cannot replace a file and
#     raises ``FileExistsError``;
#   * the database's parent is not writable — ``open(lock, "a+")`` fails
#     with EACCES, which the lock reads as contention and answers with
#     ``InstanceLockHeld``; and a test process running as root would not
#     be stopped by the permission bits at all.
#
# The shape that works keeps the parent a real, writable directory (the
# instance lock and the boot-id sidecar both live there) and makes the
# DATABASE itself impossible to create: the path is a dangling symlink
# whose target lives in a directory that does not exist.
#
#   * ``Path(...).exists()`` is False — the link's target is missing, so
#     the endpoint takes the 503 branch;
#   * ``sqlite3.connect`` refuses it with "unable to open database file"
#     (the kernel cannot create the target: its parent directory does not
#     exist and SQLite never creates directories), and
#     ``state_machine.db.connection.open`` translates that into a
#     ``PermissionError``;
#   * the production write path creates the parent of the path it was
#     HANDED — the real directory — never the target's parent, so a
#     writer cannot turn the link into a database.
#
# The consequence, stated plainly because it is a behaviour change: a
# concurrent writer on this path now gets a loud ``PermissionError``
# instead of silently building its database inside another test's state
# database.  That is the point — the pollution becomes a failure instead
# of a wrong answer.


def _uncreatable_state_db(tmp_path, monkeypatch):
    """Point the endpoint at a state database that cannot be created.

    Returns the path the endpoint will resolve.  The path is a dangling
    symlink inside a real directory, so the application's instance lock
    (which lives beside the database) still works while no writer can
    produce the database itself.

    ``server._state_db_path`` is the resolver the endpoint uses
    (``backend/routes/phases.py``) AND the one the production writers
    use (``backend/routes/execution.py`` and its siblings call
    ``open_db(_server._state_db_path())``), so redirecting it puts the
    endpoint and every writer on the same, protected path.
    """
    import server

    blocked_dir = tmp_path / "uncreatable"
    blocked_dir.mkdir(parents=True, exist_ok=True)
    db_path = blocked_dir / "state.db"
    # The link exists; its target does not — and nothing in the
    # production write path can create it (SQLite does not create
    # directories, and ``open()`` only creates the parent of the path it
    # was handed, which is ``blocked_dir`` — a real directory).  The
    # target is relative, so the whole thing stays inside this test's
    # ``tmp_path``.
    db_path.symlink_to(Path("never-created") / "state.db")

    monkeypatch.setattr(
        server,
        "_state_db_path",
        lambda request=None: db_path,
    )
    return db_path


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_returns_plan_state_for_existing_plan(client, state_db_path):
    """Happy path: row exists -> 200 + three fields + decoded list."""
    _create_state_db(
        state_db_path,
        rows=[
            (
                "20260101-example-plan",
                "prd_review",
                json.dumps(["interview", "prd_generation"]),
            )
        ],
    )

    resp = client.get(
        "/api/plan/20260101-example-plan/state-from-db"
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body == {
        "plan_id": "20260101-example-plan",
        "current_phase": "prd_review",
        "completed_phases": ["interview", "prd_generation"],
    }


def test_returns_404_when_plan_not_in_routing(client):
    """Empty routing table -> 404 + error_code PLAN_NOT_FOUND."""
    resp = client.get(
        "/api/plan/20260814-no-such-plan/state-from-db"
    )

    assert resp.status_code == 404, resp.text
    body = resp.json()
    assert body == {
        "error": "plan not found in routing table",
        "error_code": "PLAN_NOT_FOUND",
    }


def test_returns_503_when_state_db_missing(tmp_path, monkeypatch, fake_cc_switch_home):
    """state.db file does not exist -> 503 + error_code STATE_DB_MISSING."""
    # The endpoint resolves the state database on every call, so this
    # test owns the path it answers for — and that path is one that
    # cannot be created, hence cannot be rebuilt by a writer that
    # outlived an earlier test while the request was on its way
    # (VP-027, CI run 49140252165).
    db_path = _uncreatable_state_db(tmp_path, monkeypatch)

    # The premise, stated before the contract is checked: the state
    # database is absent.  This is a STRUCTURAL fact about the path, not
    # a statement about the moment of the request — the path is one that
    # cannot be created, so no writer can make it exist afterwards
    # either.
    assert not db_path.exists(), (
        f"the state database {db_path} exists — the premise of this test "
        "is an absent database"
    )

    from server import app

    # ``fake_cc_switch_home`` for the same reason as in ``client``: the
    # lifespan needs the provider chain to resolve before this endpoint
    # is ever reached.
    with TestClient(app) as c:
        resp = c.get(
            "/api/plan/20260101-example-plan/state-from-db"
        )

    assert resp.status_code == 503, resp.text
    body = resp.json()
    assert body == {
        "error": "state db unavailable",
        "error_code": "STATE_DB_MISSING",
    }


def test_completed_phases_json_decode(client, state_db_path):
    """completed_phases='["a","b"]' -> decoded list, not raw string."""
    _create_state_db(
        state_db_path,
        rows=[
            ("20260814-json-decode", "prd_review", '["a","b"]'),
        ],
    )

    resp = client.get("/api/plan/20260814-json-decode/state-from-db")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["completed_phases"] == ["a", "b"]
    # Specifically guard against "decoded" meaning "wrapped in a
    # string" — the contract is a real Python list, JSON-serialised
    # as a JSON array on the wire.
    assert isinstance(body["completed_phases"], list)
    assert body["completed_phases"] != '["a","b"]'


# ---------------------------------------------------------------------------
# The isolation the 2026-09-14 flake needed
# ---------------------------------------------------------------------------
#
# ``database disk image is malformed`` on this file had one cause: a
# background worker that outlived the test that started it.  The
# production execution monitor (``backend/routes/execution.py``) resolves
# the state database path **on every call** — ``open_db(_state_db_path())``
# then ``migrate()`` — so a monitor that woke up inside a later test
# opened that test's database and wrote into it, while that test was
# building the very same file.  Two symptoms, one defect: the reduced
# ``plan_routing`` schema collided with the production one
# (``IntegrityError``), and a concurrent writer on a half-built file gave
# ``database disk image is malformed``.
#
# The rule the suite now enforces: **a test hands back every worker it
# starts, before it ends.**  The autouse ``clean_execution_state``
# fixture applies it at teardown; the test below applies it while it
# still owns the worker, which is the only moment the ordering is a
# guarantee rather than a hope.


class _ParkedExecutor:
    """A fake executor handle that parks the worker on purpose.

    Same shape as the reclaimable fake in
    ``tests/api/test_execution_state_persistence.py``: ``wait()`` blocks
    until ``release()`` / ``terminate()`` lets it through, so the worker
    can be held at the exact point where it would wake up.
    """

    def __init__(self) -> None:
        self._gate = threading.Event()

    def wait(self, timeout=None) -> int:
        self._gate.wait(timeout)
        return 0

    def poll(self):
        return None

    def release(self) -> None:
        self._gate.set()

    def terminate(self) -> None:
        self._gate.set()


def test_a_worker_that_outlives_its_test_cannot_write_into_the_next_db(
    state_db_path, tmp_path, monkeypatch, reclaim_workers
):
    """A reclaimed worker writes into its own database, never the next one.

    The worker below is the production monitor's shape: it parks on the
    executor handle, and when it wakes it resolves the state database
    path **at that moment** and writes to whatever file is current.

    The test then hands the runtime paths over to a "next test" — a
    different database file — and asserts that the next test's file is
    untouched.  That is the property the 2026-09-14 flake broke: without
    the release-then-join, the worker is still running when the next
    test starts, wakes up there, and writes into the next test's
    database.
    """
    import server

    # This test's own database, built the way this file builds it.
    _create_state_db(state_db_path)

    # The "next test"'s database: a different file, in the same tmp dir.
    next_db = tmp_path / "next-test" / "state.db"
    next_db.parent.mkdir(parents=True, exist_ok=True)
    _create_state_db(next_db)

    wrote_to = []

    def _worker() -> None:
        """The monitor's tail: the path is resolved HERE, at call time."""
        fake.wait()
        target = server._state_db_path()
        wrote_to.append(str(target))
        conn = sqlite3.connect(str(target))
        try:
            conn.execute("CREATE TABLE leaked_writer (x INTEGER)")
            conn.commit()
        finally:
            conn.close()

    fake = _ParkedExecutor()
    worker = threading.Thread(target=_worker, name="parked-monitor")
    worker.start()

    # Release, then join — while this test still owns the worker.  This
    # is the ordering guarantee: the worker's late write belongs to THIS
    # test, because the worker is finished before the paths move on.
    fake.release()
    stuck = reclaim_workers()
    assert not stuck, (
        f"worker(s) still running after the release-then-join: {stuck!r} — a "
        "worker that outlives its test writes into the next test's state.db"
    )

    # The worker did wake up and did write — into the database that was
    # current while it still belonged to this test.
    assert wrote_to == [str(state_db_path)], (
        f"the worker wrote to {wrote_to!r}, not to this test's own "
        f"state.db ({state_db_path})"
    )

    # Now the runtime paths move on, the way they do when the next test
    # starts: the state database becomes the next test's file.
    monkeypatch.setattr(server, "_state_db_path", lambda *a, **k: next_db)
    _create_state_db(next_db, rows=[("next-test-plan", "prd_review", "[]")])

    conn = sqlite3.connect(str(next_db))
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
    finally:
        conn.close()

    assert "leaked_writer" not in tables, (
        "a worker from the previous test wrote into the next test's state.db "
        f"(tables: {sorted(tables)}) — the next test's database is corrupt"
    )


# ---------------------------------------------------------------------------
# The isolation the 2026-12-14 flake needed
# ---------------------------------------------------------------------------
#
# ``assert 404 == 503`` on this file (CI run 49140252165, shard "Unit tests
# (root-1)"; the same assertion in main's nightly run 49075625640) had one
# cause, and it is the defect the section above describes: a writer that
# outlived the test that started it.  Only the symptom is new.  The earlier
# shape left a TORN database behind; this one leaves a COMPLETE database
# behind — and a complete database changes the endpoint's ANSWER: the file
# is there, so the endpoint stops saying "state db unavailable" (503 /
# STATE_DB_MISSING) and starts saying "plan not found in routing table"
# (404 / PLAN_NOT_FOUND).  The writer built the database at the very path
# the endpoint resolves, between the test's unlink and the request.
#
# The control below is that writer, made deterministic: it runs the
# production write path (``state_machine.db.connection.open``) against the
# endpoint's own path and finishes BEFORE the request goes out.  If the
# path under test can be created, the writer builds the database and the
# endpoint answers 404 — the control fails, with the CI failure's own
# assertion.  If the path cannot be created (the contract the missing-state
# test now relies on), the writer is refused with a ``PermissionError`` and
# the endpoint still answers 503.
#
# This control is the teeth of the repair: without it, "the 503 test
# passes" would only say "no writer happened to be awake" — which is
# precisely the condition the CI shard violated.


def test_missing_state_db_survives_a_background_writer(
    tmp_path, monkeypatch, fake_cc_switch_home
):
    """A background writer cannot turn the missing database into a 404.

    The premise comes first: the writer really ran, against the
    endpoint's own path, and it really finished before the request went
    out.  The answer is then checked — and only afterwards the writer's
    outcome, which is WHY that answer is the missing-database answer.
    A writer that silently built the database would have turned the 503
    into a 404.
    """
    import server
    from state_machine.db.connection import open as open_db

    db_path = _uncreatable_state_db(tmp_path, monkeypatch)

    outcome = {}

    def _writer() -> None:
        """The leaked writer's tail: the path is resolved HERE, at call time."""
        try:
            conn = open_db(str(server._state_db_path()))
        except Exception as exc:  # noqa: BLE001
            # The refusal is recorded, not raised: it IS the premise of
            # the assertions below.
            outcome["error"] = exc
        else:
            conn.close()
            outcome["error"] = None

    writer = threading.Thread(target=_writer, name="leaked-state-writer")
    writer.start()
    # Premise: the writer is finished before the request goes out.  This
    # is the ordering the CI flake needed and the one this control pins
    # — a writer that is still running when the request lands is a
    # coin flip, a writer that already ran is a fact.
    writer.join(timeout=30)
    assert not writer.is_alive(), "the background writer never finished"

    from server import app

    # ``fake_cc_switch_home`` for the same reason as in ``client``: the
    # lifespan needs the provider chain to resolve before this endpoint
    # is ever reached.
    with TestClient(app) as c:
        resp = c.get(
            "/api/plan/20260101-example-plan/state-from-db"
        )

    # The contract, asserted before the writer's outcome, so that this
    # control fails the way the CI shard failed — "assert 404 == 503",
    # with the endpoint answering "plan not found in routing table" —
    # rather than failing on a helper's complaint about the writer.
    assert resp.status_code == 503, resp.text
    body = resp.json()
    assert body == {
        "error": "state db unavailable",
        "error_code": "STATE_DB_MISSING",
    }

    # The writer's outcome, which is WHY the answer above is the
    # missing-database answer: the production write path was refused
    # loudly instead of quietly building a database in another test's
    # state database.  Before the repair the writer succeeded here, and
    # the assertion above went red with 404 / PLAN_NOT_FOUND.
    assert outcome.get("error") is not None, (
        "the background writer built the state database at "
        f"{db_path} — the path under test is not protected against "
        "writers, so the 503 above would be a coincidence"
    )
    assert isinstance(outcome["error"], PermissionError), (
        "the production write path must refuse this database loudly "
        f"(PermissionError), got {outcome['error']!r}"
    )
    assert not db_path.exists(), (
        f"the state database {db_path} exists after the writer ran — the "
        "endpoint would answer 404, not 503"
    )
