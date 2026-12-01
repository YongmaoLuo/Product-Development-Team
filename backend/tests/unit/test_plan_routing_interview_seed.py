"""Unit tests for task #3.9 — plan_routing tracks the interview phase.

Background
----------
Before task #3.9, ``PlanState._load_state`` fell through to
``_default_state`` → ``_infer_phase`` whenever no ``plan_routing``
row existed for the plan, and ``_infer_phase`` returned
``"interview_complete"`` based on the mere presence of
``interview.json`` on disk. The bug surfaced the moment
``interviewer.start()`` wrote that file — a plan with an in-flight
interview and a plan with a completed interview were
indistinguishable to anyone reading the routing table.

The fix: ``_seed_plan_routing_phase(plan_id, phase)`` creates a
``plan_routing`` row at plan creation (called from
``/api/interview/start``) so the routing table is the source of
truth for the interview phase from the very first request
onwards. The write is **create-only** — the row is written when it
is missing and not one column is written when it is already there —
so a re-run on a plan that has already advanced past ``phase`` does
not regress the row.

The write goes through the **state authority**'s create-only entry
(:func:`state_authority.ensure_routing_row`).  ``current_phase`` is
the single workflow-state column and the authority is its only writer:
the row's version, its generation and its epoch are decided together
there, so a helper that spelled the statement out for itself would be a
second writer of the phase.

This test file pins the contract:

  1. ``test_seed_inserts_row_when_absent`` — the helper writes a row
     with the requested phase when the table is empty.
  2. ``test_seed_is_idempotent_on_existing_row`` — calling the
     helper twice does not overwrite a row that has already
     advanced past ``phase``.
  3. ``test_seed_uses_canonical_db_path`` — the helper resolves the
     state DB through ``PDT_STATE_DB_PATH`` env override (same path
     as ``server._state_db_path``) so a hermetic test DB is
     honoured.
  4. ``test_seed_writes_through_the_state_authority`` — the helper
     reaches the phase through the authority, so it is not a second
     writer of the phase.

TDD spec:

  - test_seed_inserts_row_when_absent
  - test_seed_is_idempotent_on_existing_row
  - test_seed_writes_through_state_db_path
  - test_seed_writes_through_the_state_authority
"""

from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

import pytest
from tests.fixtures.authority_harness import insert_plan_routing_row

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))


def _open_db(db_path: Path) -> sqlite3.Connection:
    """Open a hermetic SQLite handle + apply the state-machine schema."""
    from state_machine.db.connection import open as _open_db
    from state_machine.db.schema import migrate as _migrate

    conn = _open_db(db_path)
    _migrate(conn)
    return conn


def _read_plan_routing_phase(db_path: Path, plan_id: str):
    """Return ``(phase, version)`` for the row, or ``(None, None)``.

    The helper applies the state-machine schema before reading so
    a freshly-created DB that has not been migrated yet does not
    fail with ``no such table: plan_routing``.
    """
    from state_machine.db.schema import migrate as _migrate

    conn = sqlite3.connect(str(db_path))
    try:
        _migrate(conn)
        row = conn.execute(
            "SELECT current_phase, version FROM plan_routing WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
        if row is None:
            return (None, None)
        return (row[0], row[1])
    finally:
        conn.close()


def test_seed_inserts_row_when_absent(tmp_path) -> None:
    """A fresh plan gets a ``plan_routing`` row with ``current_phase='interview'``."""
    db_path = tmp_path / "state.db"
    os.environ["PDT_STATE_DB_PATH"] = str(db_path)
    try:
        from server import _seed_plan_routing_phase

        _seed_plan_routing_phase("plan-fresh", phase="interview")

        phase, version = _read_plan_routing_phase(db_path, "plan-fresh")
        assert phase == "interview", (
            f"_seed_plan_routing_phase must insert current_phase='interview'; "
            f"got current_phase={phase!r}"
        )
        assert version == 0, (
            f"newly-seeded row must have version=0; got version={version!r}"
        )
    finally:
        os.environ.pop("PDT_STATE_DB_PATH", None)


def test_seed_is_idempotent_on_existing_row(tmp_path) -> None:
    """A re-seed does NOT overwrite a row that has already advanced.

    Critical regression guard: if the helper blindly ``INSERT OR
    REPLACE``d, a restart on a plan whose row already carries
    ``current_phase='prd_review'`` would silently regress the phase back
    to ``'interview'`` and the routing layer would lose track of
    the plan's real position. ``INSERT OR IGNORE`` keeps the
    existing row intact.
    """
    db_path = tmp_path / "state.db"
    os.environ["PDT_STATE_DB_PATH"] = str(db_path)
    try:
        conn = _open_db(db_path)
        try:
            # Pre-seed a row that has advanced past interview.
            insert_plan_routing_row(
                conn,
                "plan-advanced",
                current_phase="prd_review",
                version=7,
                updated_at="2026-08-01T00:00:00",
            )
            conn.commit()
        finally:
            conn.close()

        from server import _seed_plan_routing_phase

        # Re-seed with phase='interview' — must NOT regress.
        _seed_plan_routing_phase("plan-advanced", phase="interview")

        phase, version = _read_plan_routing_phase(db_path, "plan-advanced")
        assert phase == "prd_review", (
            f"_seed_plan_routing_phase must NOT regress an advanced "
            f"row's phase; got {phase!r}, expected 'prd_review'"
        )
        assert version == 7, (
            f"existing row's version must be preserved; "
            f"got version={version!r}, expected 7"
        )
    finally:
        os.environ.pop("PDT_STATE_DB_PATH", None)


def test_seed_writes_through_state_db_path(tmp_path) -> None:
    """The helper routes through ``_state_db_path`` (not a hard-coded path).

    The production ``server._state_db_path`` is the seam that
    resolves the state DB (env override → canonical repo-root).
    The helper MUST use it, not open a fixed-path DB directly —
    otherwise a per-test ``PDT_STATE_DB_PATH`` override (or the
    production ``<repo-root>/state.db``) is silently bypassed and
    routing writes land in the wrong place.

    Pinned here via the ``isolated_plans_dir`` autouse fixture,
    which patches ``server._state_db_path`` to
    ``tmp_path/state.db``. The seed must write to that path.
    """
    db_path = tmp_path / "state.db"
    # ``isolated_plans_dir`` autouse fixture already patched
    # ``server._state_db_path`` to return this ``tmp_path/state.db``.
    # We re-derive it here only so the test reads from the same
    # source-of-truth.
    from server import _state_db_path
    assert _state_db_path() == db_path, (
        f"isolated_plans_dir fixture must route _state_db_path to "
        f"tmp_path/state.db; got {_state_db_path()!r}"
    )

    from server import _seed_plan_routing_phase

    _seed_plan_routing_phase("plan-through-fixture", phase="interview")

    phase, _ = _read_plan_routing_phase(db_path, "plan-through-fixture")
    assert phase == "interview", (
        f"helper must write through _state_db_path; "
        f"got current_phase={phase!r} at db_path={db_path!r}"
    )


def test_seed_writes_through_the_state_authority(monkeypatch) -> None:
    """The seed must reach the phase through the **authority**.

    ``plan_routing.current_phase`` is the single workflow-state column
    (the DDL comment in ``backend/state_machine/db/schema.py`` says so)
    and the **authority** is its only writer: the row's version, its
    generation and its epoch are decided together there, so a writer
    that spelled the statement out for itself would be a **second**
    writer of the phase — the same defect the framework-fix lane used
    to have, and the one the single-writer contract exists to prevent.

    So the helper must call the authority's **create-only** write:
    the row is created when it is missing, and not one column is
    written when it is already there.

    旧契约作废
    ----------
    这条用例以前 spy 的是 ``RoutingRepository.insert_if_missing`` ——
    「单写者 = routing repository」。本分支把单写者**上移**到
    ``state_authority``：版本、generation 与 epoch 在那里一起决定，仓储
    不再是那道门（``state_authority.ensure_routing_row`` 是
    ``bootstrap_plan`` 的一种读法，问的是「这条 plan 有没有 routing 行」）。
    所以 spy 目标换了，而**契约没变**：仍然是 create-only，仍然不回归一条
    已经推进过的行。
    """
    import state_authority

    calls = []
    original = state_authority.ensure_routing_row

    def _spy(plan_id, phase, actor, **kwargs):
        calls.append((plan_id, phase))
        return original(plan_id, phase, actor, **kwargs)

    monkeypatch.setattr(state_authority, "ensure_routing_row", _spy)

    from server import _seed_plan_routing_phase, _state_db_path

    _seed_plan_routing_phase("plan-via-repository", phase="interview")

    assert calls == [("plan-via-repository", "interview")], (
        "the seed must write the phase through the state authority; "
        "it called {0!r} instead".format(calls)
    )

    phase, _ = _read_plan_routing_phase(
        _state_db_path(), "plan-via-repository"
    )
    assert phase == "interview", (
        f"the authority call must have created the row; "
        f"got current_phase={phase!r}"
    )