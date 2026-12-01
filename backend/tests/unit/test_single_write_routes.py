"""The verification route resets the phase through the state authority.

``POST /api/verification/{plan_id}/reset_rounds`` puts a plan back at
the beginning of the verification sub-machine: the phase goes to
``verification``, the substage and the verification mirror are cleared,
and the version moves so the CAS readers that snapshot it stay
consistent.

That write used to be a raw ``UPDATE plan_routing SET current_phase =
?, substage = NULL, verification = NULL, version = version + 1``.
It is now a write through the state authority: the phase and the
version the route read are the expectation the write is checked
against, the version moves because the authority owns it, and the reset
is audited.

The legacy waiting-phase migration (``ready`` → ``queued``) is the
other half of the same door: it sweeps the rows that were written
before the vocabulary changed, and it sweeps them through the
authority too.  The statement that describes the rewrite lives in the
authority now and the migration re-exports it, so there is one
spelling of it rather than two that can drift apart.

What is pinned here:

* the reset really resets — phase, substage and mirror — and the
  version moves with it;
* the expectation the write carries is the one the route read, so a
  row that moved in between is a refusal and not a lost update;
* a reset that cannot be applied does not happen: the row is left
  exactly as it was;
* the route reaches the authority and holds no SQL of its own against
  the routing table;
* the legacy constant is re-exported, not copied, and the migration
  still moves a legacy row onto ``queued`` — idempotently.
"""

from __future__ import annotations

import ast
import inspect
import json
import logging
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

# ``backend/`` has to be on ``sys.path`` for ``server`` / ``routes`` to
# import at all — the same preamble the other route tests use.
_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

# ``server`` seeds ``sys.modules['server']`` before it imports
# ``routes.verification``; importing the other way round collides with
# a half-imported module.
import server as server_mod  # noqa: E402,F401
from routes import verification as routes_verification  # noqa: E402

import phase_migration  # noqa: E402
import state_authority  # noqa: E402
from phase_vocabulary import LEGACY_READY, QUEUED  # noqa: E402
from state_authority import ApplyResult, ReasonCode  # noqa: E402
from state_machine.repositories.routing_repository import (  # noqa: E402
    RoutingRepository,
)
from tests.fixtures.authority_harness import (  # noqa: E402
    insert_plan_routing_row,
)


def _routing_row(state_db: Path, plan_id: str) -> dict[str, Any]:
    """The ``plan_routing`` row of ``plan_id`` as a plain dict."""
    conn = sqlite3.connect(str(state_db))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM plan_routing WHERE plan_id = ?", (plan_id,)
        ).fetchone()
        return dict(row) if row is not None else {}
    finally:
        conn.close()


def _audit_rows(state_db: Path, plan_id: str) -> list[dict[str, Any]]:
    """Every ``state_audit`` row of ``plan_id``, oldest first."""
    conn = sqlite3.connect(str(state_db))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT * FROM state_audit WHERE plan_id = ? ORDER BY rowid",
            (plan_id,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def _reasons(audit_rows: list[dict[str, Any]]) -> list[str]:
    """The ``reason`` each audit row carries."""
    return [json.loads(row["detail"]).get("reason") for row in audit_rows]


@pytest.fixture
def spy_apply(monkeypatch):
    """Record every call to the authority, and let it do the write."""
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    real_apply = state_authority.apply

    def _spy(*args: Any, **kwargs: Any) -> ApplyResult:
        calls.append((args, kwargs))
        return real_apply(*args, **kwargs)

    monkeypatch.setattr(state_authority, "apply", _spy)
    return calls


def _plan_in_repair(isolated_data_root, make_plan) -> str:
    """A plan that is repairing, with a substage.

    The mirror column is **not** written here: the write path converged,
    so ``write_plan_state`` does not own ``plan_routing.verification``
    any more (arch decision point 3) — the column holds the frozen
    baseline, and its only writer is
    ``RoutingRepository.write_verification_baseline``.
    """
    plan_id = make_plan(phase="verification_repairing", version=4)
    conn = isolated_data_root.connect()
    try:
        repo = RoutingRepository(conn)
        repo.try_mark_phase(
            plan_id,
            ("verification_repairing",),
            "verification_repairing",
            substage="repair",
        )
        repo.write_plan_state(
            plan_id,
            phase=None,
            completed_phases=[],
            review_rounds={},
            flags={},
            last_updated=None,
        )
    finally:
        conn.close()
    return plan_id


def test_the_reset_goes_through_the_authority(
    isolated_data_root, make_plan, spy_apply
) -> None:
    """The reset resets, the version moves, and the reset is audited."""
    plan_id = _plan_in_repair(isolated_data_root, make_plan)
    conn = isolated_data_root.connect()
    try:
        assert routes_verification._reset_routing_phase_to_verification(
            conn, plan_id
        ) is True
    finally:
        conn.close()

    assert spy_apply, "the reset did not go through the authority"

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "verification"
    assert row["substage"] is None
    # The reset does not touch the mirror column: it carries the frozen
    # baseline, and a phase reset does not invalidate a baseline.
    assert row["verification"] is None
    # Two writes happened before the reset (the substage, the metadata);
    # the reset is the third, so the version is 4 -> 7.
    assert row["version"] == 7

    audit = _audit_rows(isolated_data_root.state_db, plan_id)
    assert "routes.verification.reset_rounds" in _reasons(audit)


def test_the_reset_carries_the_phase_and_version_it_read(
    isolated_data_root, make_plan, spy_apply
) -> None:
    """The expectation is the row as it was read — not a guess."""
    plan_id = _plan_in_repair(isolated_data_root, make_plan)
    conn = isolated_data_root.connect()
    try:
        routes_verification._reset_routing_phase_to_verification(conn, plan_id)
    finally:
        conn.close()

    resets = [
        call
        for call in spy_apply
        if call[0][2].reason == "routes.verification.reset_rounds"
    ]
    assert resets, "the reset did not reach the authority"

    expectation = resets[0][0][1]
    assert expectation.phase == "verification_repairing"
    assert expectation.version == 6


def test_a_reset_of_a_plan_without_a_routing_row_is_a_no_op(
    isolated_data_root, spy_apply
) -> None:
    """There is no row to reset — and that is not an error."""
    conn = isolated_data_root.connect()
    try:
        assert routes_verification._reset_routing_phase_to_verification(
            conn, "no-such-plan"
        ) is False
    finally:
        conn.close()

    assert spy_apply == []


def test_a_reset_that_cannot_be_applied_does_not_happen(
    monkeypatch, isolated_data_root, make_plan
) -> None:
    """A refused reset leaves the row exactly as it was."""
    plan_id = _plan_in_repair(isolated_data_root, make_plan)
    monkeypatch.setattr(
        state_authority,
        "apply",
        lambda *args, **kwargs: ApplyResult(
            ok=False,
            code=ReasonCode.VERSION_CONFLICT,
            version=99,
            phase="verification_repairing",
        ),
    )

    conn = isolated_data_root.connect()
    try:
        assert routes_verification._reset_routing_phase_to_verification(
            conn, plan_id
        ) is False
    finally:
        conn.close()

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "verification_repairing"
    assert row["substage"] == "repair"
    assert row["version"] == 6


# ---------------------------------------------------------------------------
# The route's phase roll
# ---------------------------------------------------------------------------


#: The verbs that open a SQL statement.  A string that starts with one of
#: them is a statement the module hands to the database.
_STATEMENT_VERB = re.compile(
    r"^(SELECT|INSERT|UPDATE|DELETE|REPLACE)\b", re.IGNORECASE
)


def _routing_statements_in_route_module() -> list[str]:
    """Every SQL statement the route module spells out against the routing row.

    The route may *name* the routing table — the authority's table-write
    vocabulary uses it as a key, and an error message may mention it — but
    it may not spell out SQL against it.  Reading the row is the
    repository's job; writing it is the authority's.  A route that reads
    the table itself decides the phase from a value it fetched on its own,
    which is exactly the judgement the authority is there to make.
    """
    source = Path(routes_verification.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)

    # Prose is not a statement: a docstring may talk about the routing
    # table as much as it likes.
    docstrings: set[int] = set()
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

    offenders: list[str] = []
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


def test_route_roll_uses_apply(monkeypatch, isolated_data_root, make_plan) -> None:
    """The route's phase roll goes through the authority.

    The route asks the authority to move the phase.  It does not fetch the
    routing row and decide the phase itself, and it holds no SQL against
    the routing table: the row is read through the repository and written
    through the one door.
    """
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    real_apply = state_authority.apply

    def _spy(*args: Any, **kwargs: Any) -> ApplyResult:
        calls.append((args, kwargs))
        return real_apply(*args, **kwargs)

    monkeypatch.setattr(state_authority, "apply", _spy)

    plan_id = _plan_in_repair(isolated_data_root, make_plan)
    conn = isolated_data_root.connect()
    try:
        assert routes_verification._reset_routing_phase_to_verification(
            conn, plan_id
        ) is True
    finally:
        conn.close()

    assert calls, "the phase roll did not go through the authority"
    rolls = [
        call
        for call in calls
        if call[0][2].reason == "routes.verification.reset_rounds"
    ]
    assert rolls, "the phase roll did not reach the authority"
    transition = rolls[0][0][2]
    assert transition.target_phase == "verification"

    assert _routing_statements_in_route_module() == [], (
        "the route spells out SQL against the routing row; it reads through "
        "the repository and writes through the authority"
    )


# ---------------------------------------------------------------------------
# The legacy waiting-phase migration
# ---------------------------------------------------------------------------


def test_phase_migration_constant_reexported() -> None:
    """The legacy migration's constant is the authority's, re-exported.

    One spelling of the legacy rewrite, in the module that owns the
    vocabulary.  A second copy is a second thing to forget to update — and
    the vocabulary gate reads this name, so the constant has to stay
    exported from here.
    """
    assert (
        phase_migration._UPDATE_ROUTING_SQL
        is state_authority.LEGACY_READY_TO_QUEUED_SQL
    )
    assert f"current_phase='{QUEUED}'" in phase_migration._UPDATE_ROUTING_SQL
    assert f"current_phase='{LEGACY_READY}'" in phase_migration._UPDATE_ROUTING_SQL


def test_phase_migration_still_migrates(isolated_data_root) -> None:
    """A legacy row still lands on ``queued`` — and the sweep is idempotent.

    The migration is a data sweep over rows that were written before the
    vocabulary changed.  It goes through the authority now, so the row it
    moves is versioned and audited; what it moves is unchanged.
    """
    conn = isolated_data_root.connect()
    try:
        insert_plan_routing_row(
            conn,
            "plan-legacy",
            current_phase=LEGACY_READY,
        )
        conn.commit()
    finally:
        conn.close()

    counts = phase_migration.migrate_ready_to_queued(
        isolated_data_root.state_db, isolated_data_root.plans_dir
    )

    assert counts["rows_migrated"] == 1
    row = _routing_row(isolated_data_root.state_db, "plan-legacy")
    assert row["current_phase"] == QUEUED

    # The second run has nothing left to do: the sweep is idempotent.
    assert phase_migration.migrate_ready_to_queued(
        isolated_data_root.state_db, isolated_data_root.plans_dir
    ) == {"rows_migrated": 0, "state_files_migrated": 0}


# ---------------------------------------------------------------------------
# The legacy waiting-phase migration's read
# ---------------------------------------------------------------------------


#: The clauses that name the routing ROWS as the target of a statement.
#: A schema probe is not one of them: ``name = 'plan_routing'`` asks
#: whether the table exists, it does not touch a row behind it.
_ROUTING_ROW_TARGET = re.compile(
    r"\b(FROM|INTO|UPDATE|JOIN)\s+plan_routing\b", re.IGNORECASE
)


def _routing_row_statements_in_module(module: Any) -> list[str]:
    """Every SQL statement the module spells out against the routing rows.

    A module may *name* the routing table — the authority's table-write
    vocabulary uses it as a key, and a schema probe names it to ask
    whether the table exists at all.  What it may not do is read or
    write the rows behind it: those rows are the authority's business,
    and a module that fetches them itself keeps a second copy of the
    truth about them.
    """
    source = Path(module.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)

    # Prose is not a statement: a docstring may talk about the routing
    # table as much as it likes.
    docstrings: set[int] = set()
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

    offenders: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        if id(node) in docstrings:
            continue
        text = node.value.strip()
        if not _STATEMENT_VERB.match(text):
            continue
        if _ROUTING_ROW_TARGET.search(text):
            offenders.append(f"{node.lineno}: {text}")
    return offenders


def test_the_legacy_migration_reads_through_the_repository() -> None:
    """The legacy sweep reads the routing rows through the repository.

    The migration *writes* through the authority; its read used to be a
    hand-written ``SELECT ... FROM plan_routing`` living in the
    migration module — the last piece of routing-row SQL outside the
    repository and the authority.  Now the repository reads the rows and
    the authority writes them, so the module that owns the sweep owns no
    routing SQL at all.
    """
    assert _routing_row_statements_in_module(phase_migration) == [], (
        "the legacy migration reads the routing rows itself; the "
        "repository reads them and the authority writes them"
    )
    assert "RoutingRepository" in inspect.getsource(
        phase_migration._migrate_routing_rows
    )


# ---------------------------------------------------------------------------
# A refused phase roll leaves a trace
# ---------------------------------------------------------------------------


def test_a_refused_phase_roll_is_logged(
    monkeypatch, isolated_data_root, make_plan, caplog
) -> None:
    """A roll the authority refused is reported, not swallowed.

    The route resets the phase by asking the authority to move it.  When
    the authority refuses — somebody else wrote the row in between — the
    plan stays where it was, and a caller that hears nothing believes a
    plan is back at ``verification`` while it is still stuck in
    ``verification_repairing``.  The refusal has to leave a trace that
    names the plan it is about.
    """
    plan_id = _plan_in_repair(isolated_data_root, make_plan)
    monkeypatch.setattr(
        state_authority,
        "apply",
        lambda *args, **kwargs: ApplyResult(
            ok=False,
            code=ReasonCode.VERSION_CONFLICT,
            version=99,
            phase="verification_repairing",
        ),
    )

    with caplog.at_level(logging.WARNING):
        conn = isolated_data_root.connect()
        try:
            assert routes_verification._reset_routing_phase_to_verification(
                conn, plan_id
            ) is False
        finally:
            conn.close()

    messages = [record.getMessage() for record in caplog.records]
    assert any(
        plan_id in message and ReasonCode.VERSION_CONFLICT.value in message
        for message in messages
    ), f"the refusal left no trace: {messages}"

