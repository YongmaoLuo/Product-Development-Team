"""Static gate — the scheduler's read model may not open the state database.

Why this gate exists
--------------------
The scheduler's read model is a **projection**: it takes the state of
one tick and turns it into the document the panel renders.  It answers
every poll of the panel, and it is meant to be free of side effects —
no subprocess, no database, no clock of its own.

The framework-fix lane broke that boundary.  Its own tables — the
routing rows, the registry, the attach counts, the merge lease — were
read by the **read model** itself, through a connection it opened on
every single build.  Two things go wrong at once:

* the read model stops being a projection.  It becomes a second reader
  of the database, with a connection of its own, its own idea of when
  the database is worth opening, and its own failure handling;
* the violation is **silent**.  The only runtime guard patched
  ``sqlite3.connect`` — and the lane reached the database through
  ``state_machine.db.connection.open``, so the guard never fired.  A
  read model that opens a connection on every poll can block the tick
  it is supposed to describe, and nothing said so.

So the rule is a boundary, and this gate is the boundary written down:
``plan_scheduler/snapshot.py`` may not import ``sqlite3``, may not
build a facts reader of its own, and may not reach the state database
through any of its doors.  It **consumes** the facts — the plan facts
and the framework-fix facts are read by the layer that owns the
connection and handed over on the state.

The second half of the rule is the criterion itself.  The scope is
still decided by **four facts** — a task count, two flags and a phase
— and by nothing else.  A read model that grew a fifth input, or that
started reading a plan's name, would be deciding the scope by
something other than facts; the sibling gate
(``test_scheduler_scope_has_no_plan_name_hardcoding.py``) says why
that is wrong, and this one keeps the criterion's *inputs* pinned as
well.

What this file pins
-------------------
1. **No ``sqlite3``** — neither imported nor used.
2. **No facts reader** — the read model is given the facts; it does not
   open a reader of its own.
3. **No state-database door** — ``resolve_state_db_path``,
   ``open_state_db``, ``open_db``, ``sqlite3.connect`` and the
   ``"state.db"`` literal are all out.
4. **The criterion still reads the four facts** — and only those.
5. **The gate is not vacuous** — a synthetic source carrying each of
   the forbidden shapes is written to a temporary file, fed to the same
   scanner, and must be flagged.
"""

from __future__ import annotations

import ast
import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import List, Set, Tuple

#: ``backend/tests/static_gates`` is two levels below ``backend/``.
BACKEND_DIR = Path(__file__).resolve().parents[2]

#: The module under review — the read model.
SNAPSHOT_MODULE = "snapshot"

#: The criterion the scheduler's scope is decided by.
SCOPE_FUNCTION = "in_scheduler_scope"

#: The four facts the criterion reads.  A plan is in scope when it
#: carries a task, an execution or a verification, or when its phase is
#: not a creation phase — and those four words are the whole of it.
SCOPE_FACTS: frozenset[str] = frozenset({
    "phase",
    "task_count",
    "has_execution",
    "has_verification",
})

#: The names that open the state database.  Every one of them is a
#: door to the same file, and the read model must not walk through any
#: of them.
STATE_DB_READERS: frozenset[str] = frozenset({
    "resolve_state_db_path",
    "open_state_db",
    "open_db",
})

#: The reader class the read model may not build for itself.
FACTS_READER = "PlanFactsReader"

#: The name of the state database file.  It belongs to the resolver
#: alone; a module that spells it out is a copy of the path rule.
STATE_DB_FILENAME = "state.db"

#: Directory names that never hold the module the gate is looking for.
_EXCLUDED_DIR_NAMES: frozenset[str] = frozenset({
    ".git",
    ".venv",
    "__pycache__",
    "node_modules",
    "tests",
})

#: Call names whose arguments are **messages**, not decisions.  A
#: message is prose that happens to contain a word; the same exemption
#: the scope gate makes.
DIAGNOSTIC_CALL_NAMES: frozenset[str] = frozenset({
    "critical",
    "debug",
    "diagnostics",
    "dump",
    "emit",
    "error",
    "exception",
    "info",
    "log",
    "logger",
    "logging",
    "print",
    "warn",
    "warning",
})


# ---------------------------------------------------------------------------
# The detector
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SnapshotScan:
    """What the scanner found in one source file.

    Attributes:
        sqlite_imports: ``(line number, offending name)`` pairs for every
            ``sqlite3`` import.
        sqlite_uses: ``(line number, offending name)`` pairs for every
            ``sqlite3.<something>`` attribute access.
        reader_refs: ``(line number, name)`` pairs for every reference to
            the facts reader class.
        state_db_reads: ``(line number, offending name)`` pairs for every
            state-database door.
        scope_facts: the fact names the criterion reads, sorted.
    """

    sqlite_imports: Tuple[Tuple[int, str], ...] = ()
    sqlite_uses: Tuple[Tuple[int, str], ...] = ()
    reader_refs: Tuple[Tuple[int, str], ...] = ()
    state_db_reads: Tuple[Tuple[int, str], ...] = ()
    scope_facts: Tuple[str, ...] = ()

    @property
    def violation(self) -> bool:
        """Whether this source reaches for the database from the read model."""
        return bool(
            self.sqlite_imports
            or self.sqlite_uses
            or self.reader_refs
            or self.state_db_reads
        )


def _call_name(func: ast.AST) -> str:
    """The last name of a call target — ``logger.info`` is ``info``."""
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


def _docstring_nodes(tree: ast.Module) -> Set[int]:
    """The ids of the nodes that are docstrings.

    A docstring is prose.  It may name a fact — the criterion's own
    docstring lists all four — and prose is not an input.
    """
    marked: Set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(
            node,
            (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef),
        ):
            continue
        body = node.body
        if not body:
            continue
        first = body[0]
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        ):
            marked.add(id(first.value))
    return marked


def _diagnostic_nodes(tree: ast.Module) -> Set[int]:
    """The ids of the nodes that sit inside a log or warning call."""
    marked: Set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if _call_name(node.func) not in DIAGNOSTIC_CALL_NAMES:
            continue
        for argument in node.args:
            for sub in ast.walk(argument):
                marked.add(id(sub))
        for keyword in node.keywords:
            for sub in ast.walk(keyword.value):
                marked.add(id(sub))
    return marked


def _scope_fact_names(tree: ast.Module) -> List[str]:
    """The fact names the criterion function reads.

    Every string constant in the function's body is a **candidate**
    input, except the ones that are prose (the docstring) or a message
    (a diagnostic call).  What is left is what the criterion reads, and
    the gate compares it with the four facts.
    """
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name != SCOPE_FUNCTION:
            continue
        prose = _docstring_nodes(tree) | _diagnostic_nodes(tree)
        names: List[str] = []
        for sub in ast.walk(node):
            if not isinstance(sub, ast.Constant):
                continue
            if not isinstance(sub.value, str):
                continue
            if id(sub) in prose:
                continue
            names.append(sub.value)
        return sorted(set(names))
    return []


def scan_source(source: str) -> SnapshotScan:
    """Scan *source* for a read model that reaches for the database.

    Args:
        source: the text of a Python module.

    Returns:
        A :class:`SnapshotScan` holding every hit.
    """
    tree = ast.parse(source)

    sqlite_imports: List[Tuple[int, str]] = []
    sqlite_uses: List[Tuple[int, str]] = []
    reader_refs: List[Tuple[int, str]] = []
    state_db_reads: List[Tuple[int, str]] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] == "sqlite3":
                    sqlite_imports.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom):
            if (node.module or "").split(".")[0] == "sqlite3":
                sqlite_imports.append((node.lineno, node.module or ""))
        elif isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id == "sqlite3":
                sqlite_uses.append((node.lineno, f"sqlite3.{node.attr}"))
            if node.attr == FACTS_READER:
                reader_refs.append((node.lineno, FACTS_READER))
        elif isinstance(node, ast.Name):
            if node.id == FACTS_READER:
                reader_refs.append((node.lineno, FACTS_READER))
        elif isinstance(node, ast.Call):
            target = _call_name(node.func)
            if target in STATE_DB_READERS:
                state_db_reads.append((node.lineno, target))
            if (
                target == "connect"
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "sqlite3"
            ):
                state_db_reads.append((node.lineno, "sqlite3.connect"))
        elif isinstance(node, ast.Constant):
            if isinstance(node.value, str) and node.value == STATE_DB_FILENAME:
                state_db_reads.append((node.lineno, f'"{STATE_DB_FILENAME}"'))

    return SnapshotScan(
        sqlite_imports=tuple(sorted(set(sqlite_imports))),
        sqlite_uses=tuple(sorted(set(sqlite_uses))),
        reader_refs=tuple(sorted(set(reader_refs))),
        state_db_reads=tuple(sorted(set(state_db_reads))),
        scope_facts=tuple(_scope_fact_names(tree)),
    )


# ---------------------------------------------------------------------------
# Finding the real module
# ---------------------------------------------------------------------------


def _first_party_modules(module_name: str) -> List[Path]:
    """Every first-party file whose name is *module_name*.

    The search is by file name over the whole backend, skipping the
    test tree: the gate follows the module wherever it lives, and a copy
    of the module inside ``tests/`` is not the module under review.
    """
    matches: List[Path] = []
    for root, directories, files in os.walk(BACKEND_DIR):
        directories[:] = [
            name for name in directories if name not in _EXCLUDED_DIR_NAMES
        ]
        candidate = f"{module_name}.py"
        if candidate in files:
            matches.append(Path(root) / candidate)
    return sorted(matches)


def _defines(source: str, function_name: str) -> bool:
    """Whether *source* defines a function called *function_name*."""
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == function_name
        ):
            return True
    return False


@lru_cache(maxsize=1)
def locate_snapshot_module() -> Tuple[Path, str]:
    """The ``(path, source)`` pair of the read model.

    Raises:
        AssertionError: when no module of that name defines the
            criterion — a gate that lost its target would pass on every
            version of the code, including the broken ones.
    """
    candidates = _first_party_modules(SNAPSHOT_MODULE)
    if not candidates:
        raise AssertionError(
            f"no first-party module named {SNAPSHOT_MODULE!r} was found "
            f"under {BACKEND_DIR} — the read-model gate has no target and "
            "would pass on everything"
        )
    sources = {
        path: path.read_text(encoding="utf-8") for path in candidates
    }
    defining = [
        path
        for path, source in sources.items()
        if _defines(source, SCOPE_FUNCTION)
    ]
    if not defining:
        raise AssertionError(
            f"no module named {SNAPSHOT_MODULE!r} defines "
            f"{SCOPE_FUNCTION!r}() — the scope rule was renamed or "
            "removed, and a gate that lost its target would pass on "
            "everything"
        )
    if len(defining) > 1:
        raise AssertionError(
            f"more than one module defines {SCOPE_FUNCTION!r}(): "
            + ", ".join(str(path) for path in defining)
            + " — the gate cannot tell which one is the read model"
        )
    path = defining[0]
    return path, sources[path]


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------


def test_the_read_model_does_not_import_sqlite3() -> None:
    """The read model may not import ``sqlite3``.

    It is a projection of the state; the state is read by the layer
    that owns the connection.  A read model that imports the driver
    has already decided to open one.
    """
    path, source = locate_snapshot_module()
    scan = scan_source(source)
    assert not scan.sqlite_imports, (
        f"{path} imports sqlite3. The read model is a projection of the "
        "state, and the facts are read by the layer that owns the "
        "connection — a read model that opens a connection of its own "
        "can block the tick it is supposed to describe.\n"
        + "\n".join(
            f"  line {lineno}: {name!r}"
            for lineno, name in scan.sqlite_imports
        )
    )
    assert not scan.sqlite_uses, (
        f"{path} uses the sqlite3 module. The read model consumes facts; "
        "it does not talk to the driver.\n"
        + "\n".join(
            f"  line {lineno}: {name!r}"
            for lineno, name in scan.sqlite_uses
        )
    )


def test_the_read_model_builds_no_facts_reader() -> None:
    """The read model may not open a reader of its own.

    It is handed the facts — ``state["plan_facts"]`` — and a reader it
    opened for itself would be a second source of the same answer.
    """
    path, source = locate_snapshot_module()
    scan = scan_source(source)
    assert not scan.reader_refs, (
        f"{path} refers to {FACTS_READER}. The read model is given the "
        "facts; a reader of its own would be a second answer to the "
        "same question.\n"
        + "\n".join(
            f"  line {lineno}: {name!r}"
            for lineno, name in scan.reader_refs
        )
    )


def test_the_read_model_opens_no_state_database() -> None:
    """The read model may not reach the state database through any door.

    The lane that broke this reached the file through
    ``state_machine.db.connection.open``, while the only runtime guard
    patched ``sqlite3.connect`` — so the violation was invisible.  Every
    door is named here, because a door that is not named is a door
    somebody walks through.
    """
    path, source = locate_snapshot_module()
    scan = scan_source(source)
    assert not scan.state_db_reads, (
        f"{path} reaches for the state database. The facts are read by "
        "the layer that owns the connection and are handed over on the "
        "state; the read model consumes them and opens nothing.\n"
        + "\n".join(
            f"  line {lineno}: {name!r}"
            for lineno, name in scan.state_db_reads
        )
    )


def test_the_scope_criterion_still_reads_only_the_four_facts() -> None:
    """The criterion's inputs are still the four facts.

    The scope is decided by facts — a task, an execution, a
    verification, a phase.  A fifth input would be a second criterion,
    and the sibling gate says why a name is not allowed to be one.
    """
    path, source = locate_snapshot_module()
    scan = scan_source(source)
    assert scan.scope_facts, (
        f"{path} defines {SCOPE_FUNCTION}() but the scanner found no "
        "fact in it — the gate would pass on a criterion that reads "
        "nothing"
    )
    assert set(scan.scope_facts) == set(SCOPE_FACTS), (
        f"{path} reads facts other than the four: "
        f"{sorted(set(scan.scope_facts) - set(SCOPE_FACTS))}. The scope "
        "is decided by a task count, an execution, a verification and a "
        "phase — and by nothing else."
    )


def test_the_gate_reads_a_real_module() -> None:
    """A gate pointed at nothing passes on everything."""
    path, source = locate_snapshot_module()
    assert path.is_file(), f"{path} is not a file"
    assert source.strip(), f"{path} is empty"
    assert path.name == f"{SNAPSHOT_MODULE}.py", (
        f"{path} is not the {SNAPSHOT_MODULE!r} module"
    )
    assert f"def {SCOPE_FUNCTION}" in source, (
        f"{path} does not define {SCOPE_FUNCTION}()"
    )


# ---------------------------------------------------------------------------
# Sensitivity — the scanner must flag the shapes it exists to catch.
# ---------------------------------------------------------------------------


def test_detector_flags_a_sqlite3_import(tmp_path: Path) -> None:
    """The scanner must flag the import.

    Without this, a scanner that matches nothing is indistinguishable
    from a clean tree: the gate would be a no-op that reports success.
    """
    probe = tmp_path / "probe_import.py"
    probe.write_text("import sqlite3\n\nx = 1\n", encoding="utf-8")
    scan = scan_source(probe.read_text(encoding="utf-8"))
    assert scan.sqlite_imports, (
        "the scanner accepted a sqlite3 import — the gate cannot be trusted"
    )
    assert scan.violation is True


def test_detector_flags_a_sqlite3_use(tmp_path: Path) -> None:
    """The import is not the only door: ``sqlite3.Row`` is one too."""
    probe = tmp_path / "probe_use.py"
    probe.write_text(
        "import sqlite3\n\nrow = sqlite3.Row\n", encoding="utf-8"
    )
    scan = scan_source(probe.read_text(encoding="utf-8"))
    assert scan.sqlite_uses, (
        "the scanner accepted a sqlite3 attribute access — the gate "
        "cannot be trusted"
    )
    assert scan.violation is True


def test_detector_flags_a_facts_reader(tmp_path: Path) -> None:
    """A reader built by the read model is the violation."""
    probe = tmp_path / "probe_reader.py"
    probe.write_text(
        "from plan_scheduler.facts import PlanFactsReader\n\n"
        "reader = PlanFactsReader()\n",
        encoding="utf-8",
    )
    scan = scan_source(probe.read_text(encoding="utf-8"))
    assert scan.reader_refs, (
        "the scanner accepted a facts reader — the gate cannot be trusted"
    )
    assert scan.violation is True


def test_detector_flags_a_state_db_door(tmp_path: Path) -> None:
    """Every door to the state database must be flagged.

    The connection opener is the one the lane actually walked through,
    and the one the runtime guard did not cover.
    """
    probe = tmp_path / "probe_db.py"
    probe.write_text(
        "from state_machine.db.connection import open as open_state_db\n\n"
        "conn = open_state_db(path)\n",
        encoding="utf-8",
    )
    scan = scan_source(probe.read_text(encoding="utf-8"))
    assert scan.state_db_reads, (
        "the scanner accepted a state-database opener — the gate cannot "
        "be trusted"
    )
    assert scan.violation is True


def test_detector_flags_a_state_db_path_resolver(tmp_path: Path) -> None:
    """The resolver is a door too."""
    probe = tmp_path / "probe_resolver.py"
    probe.write_text(
        "from config_paths import resolve_state_db_path\n\n"
        "path = resolve_state_db_path()\n",
        encoding="utf-8",
    )
    scan = scan_source(probe.read_text(encoding="utf-8"))
    assert scan.state_db_reads, (
        "the scanner accepted the state-db resolver — the gate cannot be "
        "trusted"
    )
    assert scan.violation is True


def test_detector_flags_the_state_db_file_name(tmp_path: Path) -> None:
    """A module that spells the file name out is a copy of the path rule."""
    probe = tmp_path / "probe_literal.py"
    probe.write_text(
        'from pathlib import Path\n\nDB = Path("/somewhere") / "state.db"\n',
        encoding="utf-8",
    )
    scan = scan_source(probe.read_text(encoding="utf-8"))
    assert scan.state_db_reads, (
        "the scanner accepted the state-db file name — the gate cannot "
        "be trusted"
    )
    assert scan.violation is True


def test_detector_flags_a_fifth_fact(tmp_path: Path) -> None:
    """A criterion that reads a fifth fact is a second criterion."""
    probe = tmp_path / "probe_facts.py"
    probe.write_text(
        "def in_scheduler_scope(facts):\n"
        "    phase = facts.get('phase')\n"
        "    task_count = facts.get('task_count')\n"
        "    has_execution = facts.get('has_execution')\n"
        "    has_verification = facts.get('has_verification')\n"
        "    return bool(task_count or has_execution or has_verification "
        "or facts.get('plan_name'))\n",
        encoding="utf-8",
    )
    scan = scan_source(probe.read_text(encoding="utf-8"))
    assert "plan_name" in scan.scope_facts, (
        "the scanner missed a fifth fact — the gate cannot be trusted"
    )
    assert set(scan.scope_facts) != set(SCOPE_FACTS)


def test_detector_ignores_the_facts_in_the_docstring(tmp_path: Path) -> None:
    """The criterion's own docstring lists all four — prose is not an input."""
    probe = tmp_path / "probe_docstring.py"
    probe.write_text(
        'def in_scheduler_scope(facts):\n'
        '    """Decide by phase, task_count, has_execution, '
        'has_verification."""\n'
        "    return True\n",
        encoding="utf-8",
    )
    scan = scan_source(probe.read_text(encoding="utf-8"))
    assert not scan.scope_facts, (
        "the scanner counted a docstring as an input — the gate cannot "
        "be trusted"
    )
