"""Unit tests for the JSONL fact channel — ``executor_facts``.

A child executor may not open the state database.  What it may do is
say what happened, and the way it says it is one line of JSON appended
to the plan's fact file.  The parent reads those lines in order and
turns them into state.

The properties pinned here are the ones the channel has to have before
anything can be built on it:

* **One fact is one line.**  A line is written whole, so a reader never
  meets half a fact, and a file of *N* facts has exactly *N* lines.
* **The sequence number is the fact's identity.**  It starts at one,
  grows by one, and never repeats — so the parent can tell a fact it
  has already applied from a fact it has not.
* **A restart continues, it does not restart.**  The parent keeps the
  sequence number of the last applied fact; the child that comes back
  is told where to continue, and the file's history is not rewritten.
* **The child does not import the state database.**  Not
  ``state_authority``, not ``sqlite3``, not anything under
  ``state_machine``: the channel is the only way a fact reaches the
  authority, and a child that could write the database directly would
  make that channel optional.

The tests run against real files in a real temporary directory, because
the properties under test are properties of a file — of its lines, its
ordering and its bytes — and not of a mock.
"""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Set

import pytest

from executor_facts import FACTS_FILENAME, FactEmitter, read_facts


#: The backend package's directory: this file lives in ``backend/tests/unit``.
BACKEND_DIR = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _read_lines(path: Path) -> List[str]:
    """The file's lines, without their line terminators."""
    return path.read_text(encoding="utf-8").splitlines()


def _module_file(name: str) -> Path | None:
    """The file of the first-party module ``name``, if it has one."""
    parts = name.split(".")
    candidate = BACKEND_DIR.joinpath(*parts).with_suffix(".py")
    if candidate.is_file():
        return candidate
    candidate = BACKEND_DIR.joinpath(*parts) / "__init__.py"
    if candidate.is_file():
        return candidate
    return None


def _imports_of(path: Path) -> Set[str]:
    """Every module name ``path`` imports."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: Set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            # A relative import is inside the package the file lives in;
            # the walk below only follows absolute first-party imports.
            if node.level == 0 and node.module:
                names.add(node.module)
    return names


def _reachable_modules(entry: Path) -> Set[str]:
    """Every module name reachable from ``entry`` by following imports."""
    seen: Set[str] = set()
    pending = [entry]
    while pending:
        current = pending.pop()
        for name in _imports_of(current):
            if name in seen:
                continue
            seen.add(name)
            target = _module_file(name)
            if target is not None:
                pending.append(target)
    return seen


# ---------------------------------------------------------------------------
# One emit is one line
# ---------------------------------------------------------------------------


def test_emit_appends_one_json_line(tmp_path: Path) -> None:
    """One emit writes exactly one line, and the line carries everything."""
    emitter = FactEmitter(plan_dir=tmp_path, epoch=2, seq_start=0)

    seq = emitter.emit({"kind": "task_completed", "task_id": "1"})

    assert seq == 1
    path = tmp_path / FACTS_FILENAME
    assert path.is_file()

    lines = _read_lines(path)
    assert len(lines) == 1

    row = json.loads(lines[0])
    assert row["epoch"] == 2
    assert row["seq"] == 1
    assert row["kind"] == "task_completed"
    assert row["task_id"] == "1"
    assert row["ts"]
    # The documented shape: the emitter's two fields first, the fact's
    # own fields next, the timestamp last.
    assert list(row.keys()) == ["epoch", "seq", "kind", "task_id", "ts"]


def test_emit_appends_to_the_file_that_is_already_there(tmp_path: Path) -> None:
    """A second emitter appends; it does not truncate what came before."""
    FactEmitter(plan_dir=tmp_path, epoch=2, seq_start=0).emit(
        {"kind": "task_started", "task_id": "1"}
    )

    FactEmitter(plan_dir=tmp_path, epoch=2, seq_start=1).emit(
        {"kind": "task_completed", "task_id": "1"}
    )

    rows = list(read_facts(tmp_path / FACTS_FILENAME))
    assert [row["kind"] for row in rows] == ["task_started", "task_completed"]
    assert [row["seq"] for row in rows] == [1, 2]


# ---------------------------------------------------------------------------
# The sequence number
# ---------------------------------------------------------------------------


def test_seq_is_monotonic(tmp_path: Path) -> None:
    """Three emits are numbered 1, 2, 3 — in the file as well."""
    emitter = FactEmitter(plan_dir=tmp_path, epoch=2, seq_start=0)

    seqs = [
        emitter.emit({"kind": "task_completed", "task_id": str(index)})
        for index in range(3)
    ]

    assert seqs == [1, 2, 3]
    rows = list(read_facts(tmp_path / FACTS_FILENAME))
    assert [row["seq"] for row in rows] == [1, 2, 3]
    assert [row["epoch"] for row in rows] == [2, 2, 2]


def test_restart_continues_after_the_last_applied_seq(tmp_path: Path) -> None:
    """A restart is given the last applied sequence number and continues."""
    first = FactEmitter(plan_dir=tmp_path, epoch=2, seq_start=0)
    first.emit({"kind": "task_started", "task_id": "1"})
    first.emit({"kind": "task_completed", "task_id": "1"})

    # The authority applied the first two facts; the worker restarts and
    # is told where the authority stopped.
    restarted = FactEmitter(plan_dir=tmp_path, epoch=2, seq_start=2)

    assert restarted.emit({"kind": "task_started", "task_id": "2"}) == 3

    rows = list(read_facts(tmp_path / FACTS_FILENAME))
    assert [row["seq"] for row in rows] == [1, 2, 3]


# ---------------------------------------------------------------------------
# A crash leaves no half line
# ---------------------------------------------------------------------------


def test_one_fact_is_written_with_a_single_write(tmp_path: Path, monkeypatch) -> None:
    """A fact reaches the file in one write, so it cannot land in halves."""
    real_write = os.write
    writes: List[bytes] = []

    def counting_write(fd: int, data: Any) -> int:
        writes.append(bytes(data))
        return real_write(fd, data)

    monkeypatch.setattr(os, "write", counting_write)

    FactEmitter(plan_dir=tmp_path, epoch=2, seq_start=0).emit(
        {"kind": "task_completed", "task_id": "1"}
    )

    # One write, not two: a fact split across two writes is a fact that
    # can land in halves.
    assert len(writes) == 1
    # The write carries the whole line, terminator included.
    assert writes[0].endswith(b"\n")
    assert json.loads(writes[0].decode("utf-8"))["seq"] == 1


def test_read_facts_skips_a_damaged_line(tmp_path: Path) -> None:
    """A damaged line is skipped, not raised: the pump must not stop."""
    path = tmp_path / FACTS_FILENAME
    path.write_text(
        json.dumps({"epoch": 1, "seq": 1, "kind": "task_started"}) + "\n"
        + "{not json at all\n"
        + '{"epoch": 1, "seq": 2, "kind": "task_completed"}\n',
        encoding="utf-8",
    )

    rows = list(read_facts(path))

    assert [row["seq"] for row in rows] == [1, 2]


# ---------------------------------------------------------------------------
# The child does not import the state database
# ---------------------------------------------------------------------------


def test_module_does_not_import_state_db() -> None:
    """The channel reaches the authority by file, and by no other route."""
    module = BACKEND_DIR / "executor_facts.py"
    assert module.is_file()

    own_imports = _imports_of(module)
    reachable = _reachable_modules(module)

    # The state authority itself.
    assert "state_authority" not in reachable
    # The repositories and schema it is built on.
    assert not [name for name in reachable if name.startswith("state_machine")]
    # The driver that would let a child open the database.
    assert "sqlite3" not in own_imports


def test_the_worker_module_does_not_import_the_state_db() -> None:
    """The module that writes through the channel has no state library either.

    The channel is the child's only route to the authority, and that is
    only true if the module that writes through it cannot reach the
    database by another way.  The worker's **own** import statements are
    checked here — every level of them, because a deferred import is
    still an import.

    The worker's *reach* is a separate question, and it is answered
    where the whole graph can be read: ``tests/static_gates/
    test_module_dependency_direction.py`` walks the load-time edges of
    every module the worker names and finds no state library there
    either.
    """
    module = BACKEND_DIR / "verification_worker.py"
    assert module.is_file()

    own_imports = _imports_of(module)

    # The state authority itself.
    assert "state_authority" not in own_imports
    # The plan state module, which opens the database when it writes.
    assert "plan_state" not in own_imports
    # The database layer and the repositories that write through it.
    assert not [name for name in own_imports if name.startswith("state_machine")]
    # The driver that would let a child open the database.
    assert "sqlite3" not in own_imports