"""One answer to "will this row ever run again?" (2026-12-12).

Why this file exists
--------------------

The executor's rule — *a task in one of these statuses is finished, so
it must not be scheduled again* — lived in :mod:`agent`.  Three more
modules had to answer the same question, and each of them wrote the
answer down again:

* ``server._TERMINAL_TASK_STATUSES`` — which DB-only orphan rows the
  card drops;
* ``routes/execution._EXECUTION_TERMINAL_TASK_STATUSES`` — which rows
  the stop/resume accounting calls finished;
* two local ``_TERMINAL`` sets, one in ``routes/execution`` and one in
  ``routes/plans`` — which orphans the summary may hydrate.

Two copies of a vocabulary are two answers, and one of them was already
wrong: the copy in ``routes/execution`` carried an extra status,
``obsolete``, which is not a task status at all.  It is the name of the
operator's *delta action* and of a VP's *retirement reason*; the action
lands on the row as ``voided``, which is in the set already.  So the
extra name could never match a row — it was a third answer that nobody
could act on.

So the set lives in one leaf module (:mod:`task_status`) and everyone
who asks imports it.  This file pins that:

1. the dispatcher's set and the readers' sets are **the same object**,
   not two sets that happen to look alike;
2. no module spells the vocabulary out again — a superset copy is the
   drift this file exists to stop;
3. ``obsolete`` is not a status, and nothing writes it as one.

The negative controls
---------------------

A gate that cannot fail is not a gate, so the scanner below is run
against a copy of a module that DOES spell the vocabulary out: it has
to catch that, or the scan proves nothing.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path
from typing import List, Set

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

# ``server`` first: it imports ``verification_loop``, which imports it
# back, so importing the inner one first trips the cycle.
import server  # noqa: E402
from task_status import EXECUTOR_TERMINAL_TASK_STATUSES  # noqa: E402


#: The module that OWNS the vocabulary.  It is the only module allowed
#: to spell it out.
_OWNER = "task_status"

#: The modules that ask the question, and the name each of them answers
#: it by.
_READERS = {
    "server.py": "_TERMINAL_TASK_STATUSES",
    "routes/execution.py": "_EXECUTION_TERMINAL_TASK_STATUSES",
    "routes/plans.py": None,          # a local set inside a function
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _source_files() -> List[Path]:
    """Every first-party backend module — the ones that may answer."""
    files: List[Path] = []
    for path in sorted(_BACKEND_DIR.rglob("*.py")):
        relative = path.relative_to(_BACKEND_DIR)
        parts = relative.parts
        if parts[0] in {"tests", ".venv", "node_modules", "__pycache__"}:
            continue
        if parts[0] == "backend" and len(parts) > 1 and parts[1] in {
            "tests", ".venv",
        }:
            continue
        files.append(path)
    return files


def _literal_statuses(node: ast.AST) -> Set[str]:
    """The status names a set/list/tuple literal spells out."""
    if not isinstance(node, (ast.Set, ast.List, ast.Tuple)):
        return set()
    names: Set[str] = set()
    for element in node.elts:
        if isinstance(element, ast.Constant) and isinstance(
            element.value, str
        ):
            names.add(element.value)
    return names


def _copies_of_the_vocabulary(source: str) -> List[int]:
    """The lines where a module spells the terminal vocabulary out.

    A copy is a set literal that contains EVERY status the executor's
    own set names.  A subset is not a copy: it answers a different
    question ("a task that finished normally", "a row that is already
    finished"), and reading one as the terminal set would be a change of
    meaning, not a change of spelling.
    """
    tree = ast.parse(source)
    wanted = set(EXECUTOR_TERMINAL_TASK_STATUSES)
    offenders: List[int] = []
    for node in ast.walk(tree):
        names = _literal_statuses(node)
        if wanted and wanted.issubset(names):
            offenders.append(getattr(node, "lineno", 0))
    return offenders


# ---------------------------------------------------------------------------
# 1. One object, not two answers
# ---------------------------------------------------------------------------


def test_the_dispatcher_and_the_readers_agree():
    """The readers import the dispatcher's set; they do not rebuild it."""
    from agent import _TERMINAL_TASK_STATUSES as dispatcher_set
    from routes import execution as execution_routes

    assert dispatcher_set is EXECUTOR_TERMINAL_TASK_STATUSES, (
        "the dispatcher rebuilt the terminal set instead of importing it"
    )
    assert server._TERMINAL_TASK_STATUSES is EXECUTOR_TERMINAL_TASK_STATUSES, (
        "server rebuilt the terminal set instead of importing it"
    )
    assert (
        execution_routes._EXECUTION_TERMINAL_TASK_STATUSES
        is EXECUTOR_TERMINAL_TASK_STATUSES
    ), "routes/execution rebuilt the terminal set instead of importing it"


def test_the_terminal_set_is_the_executors_own():
    """The set says what the executor says — no more, no less."""
    assert EXECUTOR_TERMINAL_TASK_STATUSES == frozenset({
        "completed", "failed", "skipped", "superseded", "voided",
    })


def test_every_reader_imports_the_shared_name():
    """The readers import it; they do not spell it out.

    Checked on the source, because two of the four readers answer the
    question inside a function body — there is no module-level name to
    compare at runtime.
    """
    offenders: List[str] = []
    for relative in ("server.py", "routes/execution.py", "routes/plans.py"):
        path = _BACKEND_DIR / relative
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imported = any(
            isinstance(node, ast.ImportFrom)
            and node.module == _OWNER
            and "EXECUTOR_TERMINAL_TASK_STATUSES" in {
                alias.name for alias in node.names
            }
            for node in ast.walk(tree)
        )
        if not imported:
            offenders.append(relative)
        for line in _copies_of_the_vocabulary(
            path.read_text(encoding="utf-8")
        ):
            offenders.append(f"{relative}:{line}")

    assert offenders == [], (
        "a module answers 'will this row ever run again?' on its own: "
        + ", ".join(offenders)
    )


# ---------------------------------------------------------------------------
# 2. The vocabulary is spelled out once
# ---------------------------------------------------------------------------


def test_no_module_spellings_its_own_terminal_set():
    """No module writes the vocabulary down again.

    The owner is the leaf module; every other module imports it.  A
    second copy is a second answer, and the one that was already there
    had a status in it that no row can ever carry.
    """
    offenders: List[str] = []
    for path in _source_files():
        if path.stem == _OWNER:
            continue
        source = path.read_text(encoding="utf-8")
        for line in _copies_of_the_vocabulary(source):
            relative = path.relative_to(_BACKEND_DIR)
            offenders.append(f"{relative}:{line}")

    assert offenders == [], (
        "a module spells the terminal vocabulary out again: "
        + ", ".join(offenders)
    )


def test_the_scanner_catches_a_copy():
    """The negative control: the scanner sees a copy when there is one."""
    copy = (
        "_TERMINAL = {'completed', 'failed', 'skipped', "
        "'superseded', 'voided'}\n"
    )

    assert _copies_of_the_vocabulary(copy) == [1], (
        "the scanner does not see a spelled-out copy — the gate above "
        "would pass on a tree that has one"
    )


def test_the_scanner_ignores_a_subset():
    """The negative control: a subset answers a different question."""
    subset = "_DONE = {'completed', 'failed', 'skipped'}\n"

    assert _copies_of_the_vocabulary(subset) == []


# ---------------------------------------------------------------------------
# 3. ``obsolete`` is an action, not a status
# ---------------------------------------------------------------------------


def test_obsolete_is_not_a_task_status():
    """The extra name could never match a row — so it is not one."""
    assert "obsolete" not in EXECUTOR_TERMINAL_TASK_STATUSES


def test_nothing_writes_obsolete_as_a_status():
    """No writer puts that name in a status column.

    ``obsolete`` is the operator's delta action and a VP's retirement
    reason; the action lands on the row as ``voided``.
    """
    offenders: List[str] = []
    for path in _source_files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Dict):
                continue
            for key, value in zip(node.keys, node.values):
                if not (
                    isinstance(key, ast.Constant)
                    and key.value == "status"
                ):
                    continue
                if (
                    isinstance(value, ast.Constant)
                    and value.value == "obsolete"
                ):
                    relative = path.relative_to(_BACKEND_DIR)
                    offenders.append(f"{relative}:{node.lineno}")

    assert offenders == [], (
        "something writes 'obsolete' into a status column: "
        + ", ".join(offenders)
    )


@pytest.mark.parametrize("status", ["voided", "superseded"])
def test_the_status_the_delta_lands_on_is_terminal(status):
    """A retired task is terminal, whichever word the retirement uses."""
    assert status in EXECUTOR_TERMINAL_TASK_STATUSES
