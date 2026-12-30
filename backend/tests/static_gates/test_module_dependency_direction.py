"""The three dependency directions the single write path depends on.

Why this gate exists
--------------------
The state authority was built so that **one** door writes a plan's
state: ``state_authority.apply``.  A door is only a door if the other
doors are shut, and a door is shut by *structure* — by the shape of
the import graph — not by discipline.  A module that can reach the
state database can write to it, no matter what its docstring says.

So the property this gate pins is not "somebody wrote a careful module".
It is the shape of the graph itself, read out of the source:

1. **The authority does not reach outwards.**  ``state_authority`` is
   imported by the routes, so a route may use it — but the authority
   imports no route, no agent and no concurrency controller.  If the
   authority imported a route, a write could be *started* from the
   outer layer and land inside the authority, and the one-door
   property would be a convention instead of a fact.
2. **The read side does not reach inwards.**  ``plan_status`` reads a
   plan's state; it must not import the authority.  A reader that can
   import the writer is a reader that can be *turned into* a writer by
   one line, and the write path becomes bypassable from the read path.
3. **The child has no state stack at all.**  The verification worker
   runs in its own process and says what happened by appending facts to
   ``plans/<id>/executor_facts.jsonl``; the parent applies them.  If the
   worker could import the state database, the fact channel would be
   optional — the child could simply write the row itself, from a
   process the parent cannot supervise.

How the graph is read
---------------------
Two kinds of import statement exist in a module:

* a **load-time edge** — an import that runs when the module is
  imported.  Its edge is in force for the whole life of the process.
* a **deferred edge** — an import inside a function body.  It is a
  *seam*: it is bound at call time, and the code that owns it owns
  what it costs.

The *declared dependency set* of a module is the transitive closure of
its **load-time** edges.  Deferred edges are checked on the module's
own file — they are not followed, because a deferred edge into the
verification engine is a deliberate seam, not a dependency of the
shell.  The seam is pinned explicitly (the
``test_the_worker_defers_only_the_documented_engine_seam`` case), so a
new deferred edge has to be a decision rather than an accident.

A **relative** import (``from . import x``) binds a *submodule*, not a
symbol, so it is read as two edges: the package it lives in, and the
submodule it names.  Without the second edge the submodule's name
appears nowhere — and the relative form is exactly the one a
name-based matcher forgets.

A **dynamic** import (``importlib.import_module("plan_state")``) is an
edge that no ``import`` statement shows, so a literal name is read out
of the source as well — across the whole load-time closure, because a
module the entry imports is a module the entry reaches.  A name held
in a *variable* is a runtime decision, and the gate cannot see what a
variable will hold: the worker's own runner resolution is one.

The negative controls
---------------------
A gate that cannot fail is not a gate.  The cases below inject a
forbidden import into a **copy** of the worker — at module level,
inside a function, and in every other shape the forbidden list can
take — and require the detector to catch it.  If the detector ever
stops noticing, those cases go red before the real modules do.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Iterable, List, NamedTuple, Set, Tuple

import pytest


#: The backend package's directory.  This file lives at
#: ``backend/tests/static_gates/``.
_BACKEND_DIR = Path(__file__).resolve().parents[2]


#: The module that owns the plan's state — the one door.
AUTHORITY = _BACKEND_DIR / "state_authority.py"

#: The module that reads a plan's state for the routes.
PLAN_STATUS = _BACKEND_DIR / "plan_status.py"

#: The child process that runs one verification round.
WORKER = _BACKEND_DIR / "verification_worker.py"

#: The channel the child writes its facts through.
FACTS = _BACKEND_DIR / "executor_facts.py"


#: The outer layers the authority must not depend on.
#:
#: ``routes`` is the layer that imports the authority; ``agent`` and the
#: concurrency controllers are the layers that decide *when* something
#: runs.  An authority that imports any of them can be reached from
#: the outside, and a write path that can be reached from anywhere can
#: be bypassed from anywhere.
OUTER_LAYERS: Tuple[str, ...] = (
    "routes",
    "agent",
    "provider_concurrency",
    "dynamic_provider_concurrency",
)


#: The import whitelist of the authority.
#:
#: It is the list the module's own docstring states: "it imports the
#: phase vocabulary and the state-machine database layer, and nothing
#: else".  Widening it is a decision somebody has to make on purpose,
#: which is why the whitelist is written down here rather than inferred
#: from whatever the file happens to import today.
AUTHORITY_ALLOWED_IMPORTS: frozenset = frozenset(
    {
        "config_paths",
        "phase_vocabulary",
        "plan_state",
        "state_machine.db.connection",
        "state_machine.db.schema",
    }
)


#: The state library — the modules that own, or can open, the state
#: database.
#:
#: ``state_machine`` is on the list as a whole package because the
#: database layer is the door: ``connection`` opens it, ``schema``
#: migrates it, and the repositories write through it.  The named
#: modules are the ones the design names individually; the package rule
#: is the repository's existing convention (``tests/unit/
#: test_executor_facts.py`` asserts the same thing for the channel).
STATE_LIBRARY: Tuple[str, ...] = (
    "state_machine",
    "plan_state",
    "state_authority",
    "routing_repository",
    "verification_repository",
)


#: The *names* the state library is imported under.
#:
#: ``open_state_db`` is ``state_machine.db.connection.open`` under the
#: alias the backend uses; an alias is not a disguise, so the symbol is
#: forbidden by name too.
STATE_LIBRARY_SYMBOLS: frozenset = frozenset({"open_state_db"})


#: The deferred edges the worker is allowed to have.
#:
#: The worker shell binds the verification engine **inside** the
#: runner, so the shell can be imported, inspected and tested without
#: the engine — and the exit code means "the round ended" rather than
#: "a module loaded".  ``coding_tool`` is the tool the engine drives.
#: Any other deferred edge has to be a decision, so it is written down
#: here first.
#:
#: ``zombie_rounds`` and ``process_reaper`` (2026-12-30) are the same
#: kind of edge, and for the same reason: they are needed only on the
#: round's **exit** paths — asking whether the round has been written
#: off, and collecting the round's own processes on the way out.  A
#: shell that could not read the mark or sweep the tree would still be
#: a shell that runs the round; importing either of them at module
#: level would instead make a broken bookkeeping module a broken
#: worker, and the exit code would say "a module loaded" rather than
#: "the round ended".
#:
#: Concretely: the mark is read at the worker's entry and again before
#: it dispatches its first verification point, and the tree is
#: collected on every exit path — an ordinary end, and a signal.  None
#: of that is needed to RUN a round, so none of it belongs in the
#: shell's import.
WORKER_ALLOWED_DEFERRED_IMPORTS: frozenset = frozenset(
    {
        "verification.orchestrator",
        "coding_tool",
        "zombie_rounds",
        "process_reaper",
    }
)


# ---------------------------------------------------------------------------
# Reading the import graph
# ---------------------------------------------------------------------------


class Edge(NamedTuple):
    """One import statement.

    Attributes:
        lineno: The line the statement is on.
        module: The module the statement names.
        names: The symbols the statement binds.
    """

    lineno: int
    module: str
    names: Tuple[str, ...]


def _module_name_for(path: Path) -> str:
    """The dotted name of the module ``path`` is.

    A file outside the backend package has no dotted name of its own —
    the negative controls copy the worker into a temporary directory —
    and gets an empty one, which keeps a relative import in such a copy
    from raising instead of being read.
    """
    try:
        parts = list(path.resolve().relative_to(_BACKEND_DIR).parts)
    except ValueError:
        return ""
    if parts[-1] == "__init__.py":
        parts = parts[:-1]
    else:
        parts[-1] = parts[-1][: -len(".py")]
    return ".".join(parts)


def _package_parts_for(path: Path) -> List[str]:
    """The dotted package the module ``path`` lives in."""
    parts = _module_name_for(path).split(".")
    if path.name == "__init__.py":
        return parts
    return parts[:-1]


def _resolve_relative(path: Path, level: int, module: str) -> str:
    """The dotted name a relative import names.

    ``level`` is the number of leading dots: ``1`` is the module's own
    package, ``2`` its parent, and so on.
    """
    package = _package_parts_for(path)
    keep = len(package) - (level - 1)
    if keep < 0:
        keep = 0
    base = package[:keep]
    if module:
        base = base + module.split(".")
    return ".".join(base)


def _join_module(package: str, name: str) -> str:
    """The dotted name of ``name`` inside ``package``."""
    if not package:
        return name
    return package + "." + name


def _edge_of(node: ast.AST, path: Path) -> List[Edge]:
    """The edges one import statement declares."""
    if isinstance(node, ast.Import):
        return [
            Edge(
                node.lineno,
                alias.name,
                (alias.asname or alias.name.split(".")[0],),
            )
            for alias in node.names
        ]
    if isinstance(node, ast.ImportFrom):
        if node.level:
            module = _resolve_relative(path, node.level, node.module or "")
        else:
            module = node.module or ""
        names = tuple(
            alias.asname or alias.name
            for alias in node.names
            if alias.name != "*"
        )
        edges = [Edge(node.lineno, module, names)]
        if node.level and not node.module:
            # ``from . import a, b`` binds **submodules** of the package,
            # not symbols.  The package edge above does not name them, so
            # without these extra edges a submodule import of a forbidden
            # module would leave no trace at all — the relative form is
            # the one shape a name-based matcher forgets.
            edges.extend(
                Edge(node.lineno, _join_module(module, alias.name), ())
                for alias in node.names
                if alias.name != "*"
            )
        return edges
    return []


def _collect(
    path: Path,
    nodes: object,
    in_function: bool,
    load_time: List[Edge],
    deferred: List[Edge],
) -> None:
    """Sort a module's import statements into load-time and deferred."""
    if isinstance(nodes, ast.AST):
        nodes = [nodes]
    assert isinstance(nodes, list)
    for node in nodes:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            # Decorators, defaults and annotations are evaluated when the
            # module is imported; the body is not.  ``iter_child_nodes``
            # yields the body's statements one by one, so they are
            # recognised by identity and skipped here.
            body_ids = {id(statement) for statement in node.body}
            for child in ast.iter_child_nodes(node):
                if id(child) in body_ids:
                    continue
                _collect(
                    path, [child], in_function, load_time, deferred
                )
            _collect(path, node.body, True, load_time, deferred)
        elif isinstance(node, ast.Lambda):
            _collect(path, node.body, True, load_time, deferred)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            edges = _edge_of(node, path)
            (deferred if in_function else load_time).extend(edges)
        else:
            _collect(
                path,
                list(ast.iter_child_nodes(node)),
                in_function,
                load_time,
                deferred,
            )


def _edges_of(path: Path) -> Tuple[List[Edge], List[Edge]]:
    """The file's load-time edges and its deferred edges."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    load_time: List[Edge] = []
    deferred: List[Edge] = []
    _collect(path, tree.body, False, load_time, deferred)
    return load_time, deferred


def _module_file(name: str) -> Path | None:
    """The file of the first-party module ``name``, if it has one."""
    if not name:
        return None
    parts = name.split(".")
    candidate = _BACKEND_DIR.joinpath(*parts).with_suffix(".py")
    if candidate.is_file():
        return candidate
    candidate = _BACKEND_DIR.joinpath(*parts) / "__init__.py"
    if candidate.is_file():
        return candidate
    return None


def _matches(name: str, forbidden: Iterable[str]) -> bool:
    """Whether ``name`` is one of ``forbidden`` (or lives under it)."""
    if not name:
        return False
    tail = name.rsplit(".", 1)[-1]
    for entry in forbidden:
        if name == entry or tail == entry:
            return True
        if name.startswith(entry + "."):
            return True
    return False


def _dynamic_imports(path: Path) -> List[Tuple[int, str]]:
    """The module names a file imports **by name at runtime**.

    ``importlib.import_module("plan_state")`` is an import like any
    other: the name is right there in the source, and a gate that only
    reads ``import`` statements would call a module that reaches the
    state library clean.

    Only a **literal** name is read.  A name held in a variable is a
    runtime decision — the worker's own runner resolution does it — and
    the gate cannot see what a variable will hold.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: List[Tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        func = node.func
        if isinstance(func, ast.Name):
            called = func.id
        elif isinstance(func, ast.Attribute):
            called = func.attr
        else:
            continue
        if called not in ("import_module", "__import__"):
            continue
        first = node.args[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            found.append((node.lineno, first.value))
    return found


def _declared_dependencies(entry: Path) -> Tuple[Set[str], List[Path]]:
    """What ``entry`` reaches by load-time edges: the names and the files."""
    names: Set[str] = set()
    files: List[Path] = []
    pending: List[Path] = [entry]
    while pending:
        current = pending.pop()
        for edge in _load_time_edges(current):
            if edge.module in names:
                continue
            names.add(edge.module)
            target = _module_file(edge.module)
            if target is not None:
                files.append(target)
                pending.append(target)
    return names, files


def _declared_dependency_set(entry: Path) -> Set[str]:
    """Every module name reachable from ``entry`` by load-time edges."""
    return _declared_dependencies(entry)[0]


def _load_time_edges(path: Path) -> List[Edge]:
    """The file's load-time edges."""
    return _edges_of(path)[0]


def _deferred_edges(path: Path) -> List[Edge]:
    """The file's deferred edges."""
    return _edges_of(path)[1]


def _violations(
    path: Path,
    forbidden: Iterable[str],
    forbidden_symbols: Iterable[str] = (),
) -> List[str]:
    """Every way ``path`` reaches a forbidden module or symbol.

    The result is a list of sentences, so a failure says which edge
    broke the rule rather than only that something did.
    """
    forbidden = tuple(forbidden)
    forbidden_symbols = tuple(forbidden_symbols)
    found: List[str] = []

    for scope, edges in (
        ("load-time", _load_time_edges(path)),
        ("deferred", _deferred_edges(path)),
    ):
        for edge in edges:
            if _matches(edge.module, forbidden):
                found.append(
                    "%s:%d imports %s (%s edge)"
                    % (path.name, edge.lineno, edge.module, scope)
                )
            for name in edge.names:
                if name in forbidden_symbols:
                    found.append(
                        "%s:%d imports the symbol %s (%s edge)"
                        % (path.name, edge.lineno, name, scope)
                    )

    for name in sorted(_declared_dependency_set(path)):
        if _matches(name, forbidden):
            found.append(
                "%s reaches %s through a load-time edge" % (path.name, name)
            )

    # A name imported at runtime is an edge too, and it is invisible to
    # the statements above.  The reach is checked across the whole
    # load-time closure: a module the entry imports is a module the
    # entry reaches, so a dynamic import inside it is a way in.
    _, reachable_files = _declared_dependencies(path)
    for reachable in [path] + reachable_files:
        for lineno, module in _dynamic_imports(reachable):
            if _matches(module, forbidden):
                found.append(
                    "%s:%d imports %s by name at runtime (dynamic import)"
                    % (reachable.name, lineno, module)
                )
            if module in forbidden_symbols:
                found.append(
                    "%s:%d imports the symbol %s by name at runtime"
                    % (reachable.name, lineno, module)
                )
    return found


# ---------------------------------------------------------------------------
# Direction 1 — the authority does not reach outwards
# ---------------------------------------------------------------------------


def test_the_authority_does_not_import_the_outer_layers() -> None:
    """The one door must not be reachable from the outside."""
    violations = _violations(AUTHORITY, OUTER_LAYERS)

    assert not violations, (
        "state_authority reaches the outer layers, so a write can be "
        "started from outside and land inside the authority:\n  "
        + "\n  ".join(violations)
    )


def test_the_authority_imports_only_what_its_whitelist_allows() -> None:
    """The authority's own imports stay inside the written-down list."""
    imported = {
        edge.module
        for edge in _load_time_edges(AUTHORITY)
        if _module_file(edge.module) is not None
    }

    unexpected = sorted(imported - AUTHORITY_ALLOWED_IMPORTS)
    assert not unexpected, (
        "state_authority imports first-party modules that its whitelist "
        "does not allow: %s. The whitelist is the module's promise that "
        "it imports the phase vocabulary and the state-machine database "
        "layer and nothing else — widening it is a decision, not a "
        "side effect." % (", ".join(unexpected),)
    )


# ---------------------------------------------------------------------------
# Direction 2 — the read side does not reach inwards
# ---------------------------------------------------------------------------


def test_the_read_side_does_not_import_the_authority() -> None:
    """A reader that can import the writer is a write path in waiting."""
    violations = _violations(PLAN_STATUS, ("state_authority",))

    assert not violations, (
        "plan_status reaches state_authority, so the read side can be "
        "turned into a write side by one line:\n  "
        + "\n  ".join(violations)
    )


# ---------------------------------------------------------------------------
# Direction 3 — the child has no state stack
# ---------------------------------------------------------------------------


def test_the_fact_channel_does_not_import_the_state_library() -> None:
    """The channel is the child's only route to the authority."""
    violations = _violations(FACTS, STATE_LIBRARY, STATE_LIBRARY_SYMBOLS)

    assert not violations, (
        "executor_facts reaches the state library, so a child could write "
        "the database directly and make the fact channel optional:\n  "
        + "\n  ".join(violations)
    )


def test_the_worker_does_not_import_the_state_library() -> None:
    """The child process has no state stack of its own."""
    violations = _violations(WORKER, STATE_LIBRARY, STATE_LIBRARY_SYMBOLS)

    assert not violations, (
        "verification_worker reaches the state library, so the child "
        "process can write the plan's state behind the parent's back:\n  "
        + "\n  ".join(violations)
    )


def test_the_worker_defers_only_the_documented_engine_seam() -> None:
    """A deferred edge is a seam — so the seams are written down."""
    deferred = {
        edge.module
        for edge in _deferred_edges(WORKER)
        if _module_file(edge.module) is not None
    }

    assert deferred == set(WORKER_ALLOWED_DEFERRED_IMPORTS), (
        "the worker's deferred imports are %s, and the documented seam is "
        "%s. A deferred edge is bound at call time, so a new one has to "
        "be a decision — write it down here first."
        % (
            sorted(deferred),
            sorted(WORKER_ALLOWED_DEFERRED_IMPORTS),
        )
    )


# ---------------------------------------------------------------------------
# The negative controls
# ---------------------------------------------------------------------------


def _injected_copy(tmp_path: Path, needle: str, replacement: str) -> Path:
    """A copy of the worker with ``needle`` replaced by ``replacement``."""
    source = WORKER.read_text(encoding="utf-8")
    assert needle in source, "the worker's source no longer holds %r" % (needle,)
    target = tmp_path / "verification_worker.py"
    target.write_text(
        source.replace(needle, replacement, 1), encoding="utf-8"
    )
    return target


def test_the_gate_catches_a_state_import_injected_into_the_worker(
    tmp_path: Path,
) -> None:
    """A module-level ``import plan_state`` in the worker is caught."""
    injected = _injected_copy(
        tmp_path,
        "import importlib\n",
        "import importlib\nimport plan_state\n",
    )

    violations = _violations(injected, STATE_LIBRARY, STATE_LIBRARY_SYMBOLS)

    assert violations, (
        "the gate did not notice a module-level ``import plan_state`` in "
        "the worker — the detector is not looking, so the three "
        "directions above are not being enforced at all"
    )
    assert any("plan_state" in violation for violation in violations), (
        "the gate noticed the injected import but did not name it: %s"
        % (violations,)
    )


def test_the_gate_catches_a_deferred_state_import_injected_into_the_worker(
    tmp_path: Path,
) -> None:
    """A ``import plan_state`` inside a function in the worker is caught."""
    injected = _injected_copy(
        tmp_path,
        "    from verification.orchestrator import VerificationOrchestrator\n",
        "    import plan_state\n"
        "    from verification.orchestrator import VerificationOrchestrator\n",
    )

    violations = _violations(injected, STATE_LIBRARY, STATE_LIBRARY_SYMBOLS)

    assert violations, (
        "the gate did not notice a deferred ``import plan_state`` in the "
        "worker — a deferred edge is still an edge"
    )
    assert any("plan_state" in violation for violation in violations), (
        "the gate noticed the injected import but did not name it: %s"
        % (violations,)
    )


#: The other forbidden shapes, one negative control each.
#:
#: The brief asks for one negative control — an injected ``import
#: plan_state`` has to be caught.  The rest are here for the same
#: reason: a detector that only knows one shape is a detector a rewrite
#: can walk around.  ``from . import plan_state`` is the shape a
#: name-based matcher is most likely to miss, because the relative
#: form binds a **submodule**, not a symbol — the package edge does
#: not name it, so without a dedicated edge the submodule is invisible.
FORBIDDEN_IMPORT_SHAPES = (
    "import state_authority\n",
    "import routing_repository\n",
    "import verification_repository\n",
    "import state_machine.db.connection\n",
    "from state_machine.db.connection import open_state_db\n",
    "from . import plan_state\n",
    'importlib.import_module("plan_state")\n',
)


@pytest.mark.parametrize("injected", FORBIDDEN_IMPORT_SHAPES)
def test_the_gate_catches_every_forbidden_shape_injected_into_the_worker(
    tmp_path: Path,
    injected: str,
) -> None:
    """Every forbidden shape is caught — not only the one that was asked for."""
    injected_copy = _injected_copy(
        tmp_path,
        "import importlib\n",
        "import importlib\n" + injected,
    )

    violations = _violations(
        injected_copy, STATE_LIBRARY, STATE_LIBRARY_SYMBOLS
    )

    assert violations, (
        "the gate did not notice %r in the worker — the detector only "
        "knows the shapes it was written for, so the third direction is "
        "not being enforced at all" % (injected,)
    )


def test_the_real_worker_is_clean_under_the_negative_control() -> None:
    """The control is only meaningful if the real module is clean."""
    assert not _violations(WORKER, STATE_LIBRARY, STATE_LIBRARY_SYMBOLS)
    assert not _violations(FACTS, STATE_LIBRARY, STATE_LIBRARY_SYMBOLS)
