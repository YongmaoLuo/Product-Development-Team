"""The single write path — one door for every plan state change.

The PRD says it in one line: every phase / state change has to go
through ``state_authority.apply``, in one transaction, with the version
advancing in that same transaction and the audit trail written beside
it.  This module pins that contract from the two ends:

* **statically** — the modules that used to write ``plan_routing``
  themselves may no longer hold a raw ``INSERT`` / ``UPDATE`` /
  ``DELETE`` against the routing row, and they do reach the authority;
* **dynamically** — a write that goes through the authority moves the
  version, writes the audit row in the same transaction, leaves the row
  alone when it is refused, and drops the cached snapshot of the plan
  it changed.

Why the static half matters
----------------------------
A raw ``UPDATE plan_routing SET current_phase = ?`` is the failure
mode this whole design exists to prevent: it changes the phase
without moving the version, without a line in the audit trail, and
without anybody else's expectation noticing.  It looks correct — the
row ends up with the value it should have — and it is invisible
everywhere it matters.  A gate is the only thing that can keep such a
line out, because a test that only checks the *result* of a write
cannot tell the difference between "the authority wrote this" and
"somebody wrote this behind the authority's back".

The modules listed below are the ones the PRD named.  The one place a
raw routing write still exists on purpose is
``state_machine/db/schema.py`` — the v5 schema migration, which
rewrites the table once, at migration time, and is not a runtime write
path.
"""

from __future__ import annotations

import ast
import json
import re
import sqlite3
from pathlib import Path
from typing import Any, Optional
from unittest.mock import MagicMock

import pytest

import state_authority
from state_authority import (
    Actor,
    Expectation,
    ReasonCode,
    Transition,
    apply,
)


#: The repository root — this file lives at ``<root>/backend/tests/unit/``.
_REPO_ROOT = Path(__file__).resolve().parents[3]


#: The modules that used to write ``plan_routing`` themselves.  Every one
#: of them goes through the state authority now, so not one of them may
#: hold a raw write against the routing row any more.
WRITE_MODULES = (
    "backend/plan_state.py",
    "backend/phase_migration.py",
    "backend/routes/verification.py",
    "backend/state_machine/repositories/routing_repository.py",
    "backend/state_machine/repositories/verification_repository.py",
    "backend/verification_loop.py",
)


#: The modules that write the routing row *directly* (as opposed to
#: delegating to a repository that does).  Each of them has to reach the
#: authority by name.
#:
#: 2026-11-27: ``verification_repository.py`` left this list.  The
#: mirror machine it used to own (``_mirror_verification_to_routing``)
#: was removed on 2026-11-04 — the column's only writer is
#: ``RoutingRepository.write_verification_baseline`` now — so the file
#: holds no routing write at all.  It stays in :data:`WRITE_MODULES`,
#: where the *negative* assertion still covers it: "no module writes
#: ``plan_routing`` behind the authority's back" is a statement about
#: every one of those files, writers and non-writers alike.
DIRECT_WRITE_MODULES = (
    "backend/phase_migration.py",
    "backend/routes/verification.py",
    "backend/state_machine/repositories/routing_repository.py",
    "backend/verification_loop.py",
)


#: A statement that writes.  The verb has to be at the head of the
#: statement — ``SELECT replace(x, ...)`` is a read, not a write.
_WRITE_STATEMENT = re.compile(r"^\s*(INSERT|UPDATE|DELETE|REPLACE)\b", re.IGNORECASE)


def _flatten(node: ast.AST) -> Optional[str]:
    """The SQL text of a node, when it is a literal we can read.

    Returns ``None`` for anything that is not a plain string — a
    variable, a call, a ``%``-format — because a string we cannot read
    is a string we cannot judge.  The gate is a gate against *literal*
    writes; a write hidden behind a computed string is caught by
    review, not by this test.
    """
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
            elif isinstance(value, ast.FormattedValue):
                parts.append(" ")
            else:
                return None
        return "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _flatten(node.left)
        right = _flatten(node.right)
        if left is None or right is None:
            return None
        return left + right
    return None


def _module_constants(tree: ast.Module) -> dict[str, str]:
    """The module-level string constants, by name.

    A raw write does not have to be written out at the call site — it
    can live in a constant and be handed to ``execute`` by name, which
    is exactly how the phase migration used to carry its ``UPDATE``.
    The gate resolves those names, or it would only catch the writes
    that were spelled out inline.
    """
    constants: dict[str, str] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if not isinstance(node.value, ast.Constant):
            continue
        if not isinstance(node.value.value, str):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name):
                constants[target.id] = node.value.value
    return constants


def _authority_bindings(tree: ast.Module) -> set[str]:
    """The names that refer to the ``state_authority`` module itself.

    ``import state_authority`` binds the module to its own name, and
    ``import state_authority as _state_authority`` binds it to a name
    of the caller's choosing.  Both spellings are the same call:
    ``_state_authority.apply(...)`` *is* ``state_authority.apply(...)``.

    A gate that only recognises the literal spelling reports "never
    calls the authority" for a module that calls it on every write —
    and a gate that is wrong in that direction stops being a gate.
    """
    names: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Import):
            continue
        for alias in node.names:
            if alias.name == "state_authority":
                names.add(alias.asname or alias.name)
    return names


def _reaches_the_authority(tree: ast.Module) -> list[ast.Attribute]:
    """The calls in ``tree`` that go through the authority's door."""
    bindings = _authority_bindings(tree)
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and node.attr in {"apply", "bootstrap_plan"}
        and isinstance(node.value, ast.Name)
        and node.value.id in bindings
    ]


def _executed_sql(path: Path) -> list[str]:
    """Every SQL string the module hands to ``execute`` / ``executemany``."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    constants = _module_constants(tree)
    statements: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute):
            continue
        if func.attr not in {"execute", "executemany", "executescript"}:
            continue
        if not node.args:
            continue
        first = node.args[0]
        if isinstance(first, ast.Name) and first.id in constants:
            statements.append(constants[first.id])
            continue
        text = _flatten(first)
        if text is not None:
            statements.append(text)
    return statements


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


# ---------------------------------------------------------------------------
# The static gate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("relative_path", WRITE_MODULES)
def test_no_module_writes_the_routing_row_behind_the_authority(
    relative_path: str,
) -> None:
    """Not one of them may hold a raw write against ``plan_routing``."""
    path = _REPO_ROOT / relative_path
    assert path.exists(), f"{relative_path} is gone — the gate has to be updated"

    offenders = [
        statement
        for statement in _executed_sql(path)
        if "plan_routing" in statement.lower()
        and _WRITE_STATEMENT.match(statement)
    ]
    assert offenders == [], (
        f"{relative_path} writes plan_routing directly; every state change "
        f"goes through state_authority.apply:\n"
        + "\n".join(offenders)
    )


@pytest.mark.parametrize("relative_path", DIRECT_WRITE_MODULES)
def test_every_direct_writer_reaches_the_authority(relative_path: str) -> None:
    """The module that writes the row has to name the door it writes it through.

    The door is the ``state_authority`` module, whatever name the
    importing module bound it to: ``import state_authority as
    _state_authority`` is the same door, and a gate that cannot see it
    would report a module that writes through the authority on every
    single write as a module that never reaches it.
    """
    path = _REPO_ROOT / relative_path
    tree = ast.parse(path.read_text(encoding="utf-8"))

    calls = _reaches_the_authority(tree)
    assert calls, (
        f"{relative_path} never calls state_authority.apply / "
        f"state_authority.bootstrap_plan"
    )


def test_the_authority_gate_sees_an_aliased_import_and_still_says_no(
    tmp_path,
) -> None:
    """The negative control for the alias resolution.

    Two synthetic modules, one that reaches the authority under a name
    of its own choosing and one that never reaches it at all.  The gate
    has to say "yes" about the first and "no" about the second — a
    resolution that accepted *every* name would turn the gate into a
    tautology, and a resolution that accepted none of them would be the
    bug this change fixes.
    """
    aliased = tmp_path / "aliased.py"
    aliased.write_text(
        "import state_authority as _state_authority\n"
        "\n"
        "def write(plan_id):\n"
        "    return _state_authority.apply(plan_id)\n",
        encoding="utf-8",
    )
    never = tmp_path / "never.py"
    never.write_text(
        "import state_authority as _state_authority\n"
        "\n"
        "def write(plan_id):\n"
        "    return some_other_module.apply(plan_id)\n",
        encoding="utf-8",
    )

    assert _reaches_the_authority(ast.parse(aliased.read_text(encoding="utf-8")))
    assert not _reaches_the_authority(ast.parse(never.read_text(encoding="utf-8")))


# ---------------------------------------------------------------------------
# The write itself
# ---------------------------------------------------------------------------


def test_a_committed_write_moves_the_version_and_leaves_a_trail(
    isolated_data_root, make_plan
) -> None:
    """The phase moved, the version moved with it, and the audit says so."""
    plan_id = make_plan(phase="executing", version=3)

    result = apply(
        plan_id,
        Expectation(phase="executing", version=3),
        Transition(target_phase="verification", reason="start_verification"),
        Actor(role="route"),
    )

    assert result.ok is True
    # The version the result reports is the version the row now carries —
    # the number was produced by the write, not computed next to it.
    assert result.version == 4

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "verification"
    assert row["version"] == 4

    audit = _audit_rows(isolated_data_root.state_db, plan_id)
    assert len(audit) == 1
    assert audit[0]["outcome"] == "applied"
    assert audit[0]["actor_role"] == "route"
    detail = json.loads(audit[0]["detail"])
    assert detail["reason"] == "start_verification"
    assert detail["version"] == 4


def test_the_expectation_the_caller_read_is_the_one_that_is_checked(
    isolated_data_root, make_plan
) -> None:
    """The audit row carries the expectation the write was made against."""
    plan_id = make_plan(phase="executing", version=3)

    apply(
        plan_id,
        Expectation(phase="executing", version=3),
        Transition(target_phase="verification", reason="start_verification"),
        Actor(role="route"),
    )

    audit = _audit_rows(isolated_data_root.state_db, plan_id)
    expect = json.loads(audit[0]["expect"])
    assert expect["phase"] == "executing"
    assert expect["version"] == 3


def test_a_refused_write_leaves_the_row_exactly_as_it_was(
    isolated_data_root, make_plan
) -> None:
    """A write that is refused writes nothing — and says that it was refused."""
    plan_id = make_plan(phase="executing", version=3)

    result = apply(
        plan_id,
        Expectation(phase="executing", version=2),
        Transition(target_phase="verification", reason="start_verification"),
        Actor(role="route"),
    )

    assert result.ok is False
    assert result.code == ReasonCode.VERSION_CONFLICT

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "executing"
    assert row["version"] == 3

    # The refusal is audited too: a refusal nobody can learn from is a
    # refusal that will happen again.
    audit = _audit_rows(isolated_data_root.state_db, plan_id)
    assert len(audit) == 1
    assert audit[0]["outcome"] == "rejected"
    assert audit[0]["reason_code"] == ReasonCode.VERSION_CONFLICT.value


# ---------------------------------------------------------------------------
# The snapshot cache
# ---------------------------------------------------------------------------


def test_a_committed_write_drops_the_cached_snapshot(
    isolated_data_root, make_plan
) -> None:
    """The cache holds one entry per plan; a write makes that entry stale."""
    from plan_status import PlanStatus, cache_plan_snapshot, cached_plan_snapshot

    plan_id = make_plan(phase="executing", version=3)
    cache_plan_snapshot(plan_id, PlanStatus(plan_id=plan_id, version=3))
    assert cached_plan_snapshot(plan_id, 3) is not None

    apply(
        plan_id,
        Expectation(phase="executing", version=3),
        Transition(target_phase="verification", reason="start_verification"),
        Actor(role="route"),
    )

    # The entry described the plan as it was at version 3.  The plan is
    # at version 4 now, so the entry has to be unreachable — not merely
    # unmatched, because a reader that never read the row would still be
    # served it.
    assert cached_plan_snapshot(plan_id, 3) is None
    assert cached_plan_snapshot(plan_id, 4) is None


def test_a_refused_write_keeps_the_cached_snapshot(
    isolated_data_root, make_plan
) -> None:
    """Nothing was written, so the cached answer is still the answer."""
    from plan_status import PlanStatus, cache_plan_snapshot, cached_plan_snapshot

    plan_id = make_plan(phase="executing", version=3)
    cache_plan_snapshot(plan_id, PlanStatus(plan_id=plan_id, version=3))

    result = apply(
        plan_id,
        Expectation(phase="executing", version=2),
        Transition(target_phase="verification", reason="start_verification"),
        Actor(role="route"),
    )

    assert result.ok is False
    assert cached_plan_snapshot(plan_id, 3) is not None


# ---------------------------------------------------------------------------
# The database the write lands in
# ---------------------------------------------------------------------------


def test_a_connection_that_cannot_name_its_file_names_no_file() -> None:
    """A stand-in connection names no file — so no file is created.

    The authority opens its own connection (it owns the transaction and
    the lock), so it has to be told which file to open.  A connection
    that answers ``PRAGMA database_list`` with something that is not a
    path — a mock, a stub — names no file at all, and the authority must
    not turn that answer into a file name: the file would be created in
    the working directory, named after the stand-in that answered.
    """
    conn = MagicMock()

    assert state_authority.db_path_of(conn) is None


def test_the_authority_refuses_a_database_path_that_is_not_a_path() -> None:
    """A path that is not a path is refused, not opened.

    The authority opens the file the caller named.  A caller that hands
    it something that is not a file name — an object, a stand-in — would
    otherwise have a database created out of it, in the working
    directory, with the object's own description as the name.
    """
    with pytest.raises(ValueError):
        apply(
            "plan-that-names-no-file",
            Expectation(phase="executing", version=0),
            Transition(target_phase="verification", reason="probe"),
            Actor(role="route"),
            db_path=object(),
        )
