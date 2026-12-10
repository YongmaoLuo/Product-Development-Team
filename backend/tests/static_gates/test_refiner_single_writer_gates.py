"""Static gates for the refiner's single-writer structure.

Why this file exists
--------------------
The refiner used to own three ways of writing a dependency edge, and
each of them was a way of **rewriting** an edge that already existed:

* ``_rewrite_split_depends_on`` -- when a task was split, every
  surviving task that still waited for the parent had its
  ``depends_on`` rewritten to the children;
* ``_rewrite_split_descriptions`` -- the same rewrite, applied to the
  prose;
* ``_reapply_serialization`` -- the audit's serialization patch,
  applied a *second* time, on top of a list the model had already
  answered for.

All three are gone.  What is left is a structure with exactly two
**graph** write points and one place where a dependency is *read*:

* ``_fold_serialization`` -- the unique fold.  The audit's patch is
  folded onto the final list, once, on the rows this round returned;
* ``_inherit_split_dependencies`` -- the construction point.  A child
  produced by a split inherits its parent's dependencies, for the
  first time, on a row that is brand new;
* ``_apply_necessity`` -- the **pre-model view write**.  Before the
  model is asked, the audit's serialization edge is written into the
  view the model is shown.  It is not a graph write: the architecture
  (decision point 5, "the data flows one way") lists it as
  "模型前视图写入 (非图写入)" -- a write into the view, not into the
  plan.  It is listed here so that it cannot grow into one.

A structure nobody checks is a structure that decays.  Each gate below
states one clause of it, and each clause is checked against the **AST**
of the production tree -- not against a line regex, which would be
satisfied by a write spelled across three lines and would not see a
write hidden inside a helper call.

The four gates
--------------
``G1``  The retired rewrite symbols are gone from ``refiner.py``:
        no definition, no call.
``G2``  ``task_graph.resolve`` is the only expander: the validator
        side (``find_dangling_references``) and the scheduler side
        (``_resolve_upstream_candidates``) both ask it.
``G3``  ``refine()`` validates once, and the list it validated is the
        list it returns.
``G4``  The dependency graph has exactly two write points, and both
        merge the edge list rather than replacing it.

Why these are static gates and not just tests
---------------------------------------------
A behavioural test proves what the code does *today*.  These gates
prove what the code is *allowed to be* tomorrow: a re-introduced
``_reapply_serialization`` would keep every behavioural test green
while putting the 2026-12-10 incident back (the parent id written
into the graph after the rewrite had removed it).  The gates are a
backstop, not the authority -- the authoritative proof that an
unreturned task is written exactly once is the stage-by-stage snapshot
diff in the integration suite.  What the gates add is that a *new*
write point cannot appear without somebody editing this file on
purpose.

Two rules this file follows
---------------------------
* **A file that does not parse is red, never skipped.**  A scanner
  that gives up quietly on a syntax error is indistinguishable from a
  scanner that found nothing to complain about.
* **The scan surface is three files**: ``backend/refiner.py``,
  ``backend/framework/task_graph.py`` and ``backend/agent.py``.  The
  gate does not wander over the repository: a rule that reads the
  whole tree is a rule whose cost grows with the tree.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional, Sequence, Set, Tuple

# ---------------------------------------------------------------------------
# The files these gates read
# ---------------------------------------------------------------------------

#: ``backend/`` -- the directory that holds ``refiner.py``, ``agent.py``
#: and the ``framework`` package.  Derived from this file's own
#: location, so the gate works from any checkout on any machine.
_BACKEND_DIR = Path(__file__).resolve().parents[2]

_REFINER_PATH = _BACKEND_DIR / "refiner.py"
_TASK_GRAPH_PATH = _BACKEND_DIR / "framework" / "task_graph.py"
_AGENT_PATH = _BACKEND_DIR / "agent.py"

#: The three files the gates are allowed to look at.
_SCANNED_FILES = (_REFINER_PATH, _TASK_GRAPH_PATH, _AGENT_PATH)


# ---------------------------------------------------------------------------
# AST helpers
# ---------------------------------------------------------------------------


def _parse(path: Path) -> ast.Module:
    """Parse ``path`` into an AST.

    A file that does not parse is a **red** gate, never a skipped one:
    a scanner that gives up quietly on a syntax error looks exactly
    like a scanner that found nothing to complain about.
    """
    assert path.is_file(), (
        f"{path.name} is missing from {_BACKEND_DIR}; the gate cannot read it"
    )
    source = path.read_text(encoding="utf-8")
    try:
        return ast.parse(source, filename=str(path))
    except SyntaxError as exc:  # pragma: no cover - the gate must go red
        raise AssertionError(
            f"{path.name} does not parse, so the gate cannot judge it: {exc}"
        ) from exc


def _parent_map(tree: ast.AST) -> Dict[ast.AST, ast.AST]:
    """Map every node to its parent."""
    parents: Dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    return parents


def _enclosing_function(
    node: ast.AST, parents: Dict[ast.AST, ast.AST]
) -> Optional[ast.FunctionDef]:
    """The function definition ``node`` sits in, or ``None`` at module level."""
    current = parents.get(node)
    while current is not None:
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return current
        current = parents.get(current)
    return None


def _functions_named(tree: ast.AST, name: str) -> List[ast.FunctionDef]:
    """Every function definition called ``name`` in ``tree``."""
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == name
    ]


def _one_function(tree: ast.AST, name: str, path: Path) -> ast.FunctionDef:
    """The one function called ``name``; the gate goes red otherwise."""
    found = _functions_named(tree, name)
    assert len(found) == 1, (
        f"{path.name} must define exactly one {name!r} function; found {len(found)}"
    )
    return found[0]


def _tail_name(node: ast.AST) -> Optional[str]:
    """The last name of an attribute chain: ``a.b.c`` -> ``"c"``."""
    while isinstance(node, ast.Attribute):
        node = node.value
    if isinstance(node, ast.Name):
        return node.id
    return None


def _called_names(fn: ast.FunctionDef) -> Set[str]:
    """The plain names called inside ``fn`` (``resolve(...)``)."""
    names: Set[str] = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            names.add(node.func.id)
    return names


def _called_attributes(fn: ast.FunctionDef) -> Set[Tuple[str, str]]:
    """The qualified names called inside ``fn`` (``task_graph.resolve(...)``)."""
    pairs: Set[Tuple[str, str]] = set()
    for node in ast.walk(fn):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute):
            continue
        owner = _tail_name(func.value)
        if owner is not None:
            pairs.add((owner, func.attr))
    return pairs


def _local_definitions(fn: ast.FunctionDef) -> Set[str]:
    """The names ``fn`` defines for itself (nested functions and classes)."""
    names: Set[str] = set()
    for node in ast.walk(fn):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
    return names


def _binds_task_graph(tree: ast.Module) -> bool:
    """Whether ``tree`` binds the name ``task_graph`` to ``framework.task_graph``."""
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.module == "framework" and any(
                alias.name == "task_graph" for alias in node.names
            ):
                return True
            if node.module == "framework.task_graph":
                return True
    return False


# ---------------------------------------------------------------------------
# G1 -- the retired rewrite symbols are gone
# ---------------------------------------------------------------------------

#: The three symbols that used to rewrite the dependency graph.  They
#: were retired by the "write once, read through one resolver" change:
#: the parent reference is legal (``18 -> 15`` means "decided by
#: ``15-1..15-4``"), and rewriting it destroys the record of what the
#: plan said.
_RETIRED_REWRITE_SYMBOLS = (
    "_rewrite_split_depends_on",
    "_rewrite_split_descriptions",
    "_reapply_serialization",
)


def _retired_symbol_hits(tree: ast.Module) -> List[str]:
    """Every definition or use of a retired symbol, as ``kind: name@line``.

    Prose is not code: a comment that explains *why* the rewrite was
    removed (there is one in ``agent.py``) is not a call, and the AST
    does not see comments at all.  What is reported is a definition
    (a function, a class, a name bound by an assignment), a use (a
    name read, an attribute, a keyword argument) and a string handed
    to ``getattr``/``hasattr`` -- the last one because it is a call
    written in a way that hides from the name.
    """
    hits: List[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name in _RETIRED_REWRITE_SYMBOLS:
                hits.append(f"definition of {node.name!r} at line {node.lineno}")
        elif isinstance(node, ast.Name):
            if node.id in _RETIRED_REWRITE_SYMBOLS:
                kind = "definition of" if isinstance(node.ctx, ast.Store) else "use of"
                hits.append(f"{kind} {node.id!r} at line {node.lineno}")
        elif isinstance(node, ast.Attribute):
            if node.attr in _RETIRED_REWRITE_SYMBOLS:
                hits.append(f"use of {node.attr!r} at line {node.lineno}")
        elif isinstance(node, ast.keyword):
            if node.arg in _RETIRED_REWRITE_SYMBOLS:
                hits.append(f"use of {node.arg!r} at line {node.lineno}")
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in ("getattr", "hasattr")
        ):
            for arg in node.args:
                if (
                    isinstance(arg, ast.Constant)
                    and isinstance(arg.value, str)
                    and arg.value in _RETIRED_REWRITE_SYMBOLS
                ):
                    hits.append(f"use of {arg.value!r} at line {node.lineno}")
    return hits


def test_g1_retired_rewrite_symbols_are_gone() -> None:
    """No retired rewrite symbol is defined or called any more.

    The rewrite is not merely unused -- it is wrong.  A dependency on
    a split parent is legal, and rewriting it into the children
    destroys the parent's record in the plan.  The 2026-12-10 incident
    was this rule being applied a second time, after the fold.
    """
    offenders: List[str] = []
    for path in _SCANNED_FILES:
        for hit in _retired_symbol_hits(_parse(path)):
            offenders.append(f"{path.name}: {hit}")

    assert not offenders, (
        "the retired parent->child rewrite is back in the production tree:\n  "
        + "\n  ".join(offenders)
    )


# ---------------------------------------------------------------------------
# G2 -- ``task_graph.resolve`` is the only expander
# ---------------------------------------------------------------------------


def test_g2_resolve_is_the_only_expander() -> None:
    """Both sides of the dependency graph ask the one resolver.

    The rule "a dependency on a split parent is decided by the
    parent's children" has to be written down exactly once.  Two
    copies of it are two opinions about the same edge, and the
    validator and the dispatcher have already disagreed about it once
    (the 2026-11-26 deadlock, where the dispatcher treated a
    ``superseded`` upstream as satisfied and the validator did not).
    """
    graph = _parse(_TASK_GRAPH_PATH)
    agent = _parse(_AGENT_PATH)

    # The resolver exists, once, at module level.  Two definitions
    # would be two opinions already.
    resolvers = [
        node
        for node in graph.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == "resolve"
    ]
    assert len(resolvers) == 1, (
        "framework/task_graph.py must define exactly one module-level "
        f"resolve(); found {len(resolvers)}"
    )

    # The validator side: ``find_dangling_references`` asks the
    # module's own ``resolve`` -- a bare call, because it lives in the
    # same module -- and does not shadow it.
    dangling = _one_function(graph, "find_dangling_references", _TASK_GRAPH_PATH)
    assert "resolve" in _called_names(dangling), (
        "find_dangling_references must call task_graph.resolve(); it is the "
        "one place that knows the parent/child id equivalence, so a "
        "dangling verdict computed any other way disagrees with the "
        "dispatcher"
    )
    assert "resolve" not in _local_definitions(dangling), (
        "find_dangling_references must not define its own resolve(); the "
        "resolver is the module's, not the function's"
    )

    # The scheduler side: ``_resolve_upstream_candidates`` asks the
    # same resolver, through the module.
    upstream = _one_function(agent, "_resolve_upstream_candidates", _AGENT_PATH)
    assert ("task_graph", "resolve") in _called_attributes(upstream), (
        "_resolve_upstream_candidates must call task_graph.resolve(); it "
        "turns the resolver's answer back into task objects and must not "
        "expand a dependency id itself"
    )
    assert "startswith" not in {
        node.func.attr
        for node in ast.walk(upstream)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }, (
        "_resolve_upstream_candidates must not expand dependency ids "
        "itself; the expansion belongs to task_graph.resolve alone"
    )

    # And the name it calls is the canonical module, not a local copy.
    assert _binds_task_graph(agent), (
        "agent.py must bind task_graph to framework.task_graph, so that "
        "task_graph.resolve is the one resolver"
    )


# ---------------------------------------------------------------------------
# G3 -- ``refine()`` validates once, and returns what it validated
# ---------------------------------------------------------------------------


def test_g3_validate_runs_once_before_return() -> None:
    """``refine()`` validates exactly once, and hands back that list.

    Two validations are two chances to disagree with yourself: the
    second one grades a list the first one already changed, and the
    caller is handed a third list.  One validation, on the list that
    is returned, is the whole point of the pipeline order.
    """
    tree = _parse(_REFINER_PATH)
    refine = _one_function(tree, "refine", _REFINER_PATH)

    validate_calls = [
        node
        for node in ast.walk(refine)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "validate"
        and _tail_name(node.func.value) == "validator"
    ]
    assert len(validate_calls) == 1, (
        "refine() must call validator.validate exactly once; found "
        f"{len(validate_calls)}"
    )
    call = validate_calls[0]

    # The list the validator graded is the list that goes back out.
    graded = {arg.id for arg in call.args if isinstance(arg, ast.Name)}
    assert graded, (
        "validator.validate must be handed the list it graded, by name, so "
        "that the returned list can be tied to the validated one"
    )

    returns = [
        node
        for node in ast.walk(refine)
        if isinstance(node, ast.Return) and node.value is not None
    ]
    handing_back = [
        node
        for node in returns
        if graded
        & {inner.id for inner in ast.walk(node.value) if isinstance(inner, ast.Name)}
    ]
    assert len(handing_back) == 1, (
        "exactly one return in refine() may hand back the validated list; "
        f"found {len(handing_back)}"
    )
    assert handing_back[0].lineno > call.lineno, (
        "the validated list must be returned after it was validated: "
        f"validate at line {call.lineno}, return at line {handing_back[0].lineno}"
    )


# ---------------------------------------------------------------------------
# G4 -- the dependency graph has exactly two write points
# ---------------------------------------------------------------------------

#: The two **graph** write points, and what each one is.
#:
#: ``_fold_serialization``
#:     The unique fold -- the audit's serialization patch, folded onto
#:     the final list, once, on the rows this round returned.
#: ``_inherit_split_dependencies``
#:     The construction point -- a child produced by a split inherits
#:     its parent's dependencies, for the first time, on a brand new
#:     row.
_GRAPH_WRITE_POINTS = ("_fold_serialization", "_inherit_split_dependencies")

#: The one write that is **not** a graph write: the pre-model view.
#: Architecture decision point 5 lists it as "模型前视图写入 (非图写入)"
#: -- the serialization edge is written into the view the model is
#: shown, before the model is asked, and the fold is what puts it on
#: the plan.  It is named here so that it cannot quietly grow into a
#: second fold.
_VIEW_WRITE_POINT = "_apply_necessity"


class _Write(NamedTuple):
    """One assignment to a ``depends_on`` key."""

    function: str
    lineno: int
    container: str
    indirect: bool


def _is_depends_on_subscript(target: ast.AST) -> bool:
    """Whether ``target`` is a subscript on the constant key ``depends_on``."""
    return (
        isinstance(target, ast.Subscript)
        and isinstance(target.slice, ast.Constant)
        and target.slice.value == "depends_on"
    )


def _overlay_containers(fn: ast.FunctionDef) -> Set[str]:
    """The names ``fn`` uses as staging overlays.

    A staging overlay is a dict literal the function builds and then
    applies to another object with ``.update()``.  Writing into it is
    not writing onto a task row -- the row is written when the overlay
    is applied -- so the two are told apart here.
    """
    literals: Set[str] = set()
    applied: Set[str] = set()

    for node in ast.walk(fn):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and isinstance(node.value, ast.Dict):
                    literals.add(target.id)
        elif isinstance(node, ast.AnnAssign):
            target = node.target
            if isinstance(target, ast.Name) and isinstance(node.value, ast.Dict):
                literals.add(target.id)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "update"
        ):
            for arg in node.args:
                if isinstance(arg, ast.Name):
                    applied.add(arg.id)

    return literals & applied


def _depends_on_writes(tree: ast.Module) -> List[_Write]:
    """Every assignment to a ``depends_on`` key in ``tree``.

    The location is found through the AST -- an ``ast.Assign``,
    ``ast.AnnAssign`` or ``ast.AugAssign`` whose target is a
    ``Subscript`` on the constant key ``"depends_on"`` -- so a write
    that is spelled across several lines is still a write.
    """
    parents = _parent_map(tree)
    writes: List[_Write] = []

    for node in ast.walk(tree):
        targets: List[ast.AST] = []
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        elif isinstance(node, ast.AugAssign):
            targets = [node.target]

        for target in targets:
            if not _is_depends_on_subscript(target):
                continue
            container = (
                target.value.id
                if isinstance(target.value, ast.Name)
                else ast.unparse(target.value)
            )
            fn = _enclosing_function(node, parents)
            indirect = bool(fn) and container in _overlay_containers(fn)
            writes.append(
                _Write(
                    function=fn.name if fn is not None else "<module level>",
                    lineno=node.lineno,
                    container=container,
                    indirect=indirect,
                )
            )
    return writes


def test_g4_depends_on_writes_only_at_two_points() -> None:
    """The dependency graph is written in exactly two places.

    Every other place a ``depends_on`` used to be written was a place
    where an **existing** edge was replaced.  The 2026-12-10 incident
    was one of those places running a second time, after the fold,
    which put the parent id back into the graph and made the whole
    plan unloadable.

    The two write points that remain are the ones the architecture
    allows: the unique fold, and the construction point where a split
    child inherits its parent's dependencies for the first time.  The
    third write in the module -- the pre-model view -- is named
    separately, because it is a write into the view the model is
    shown, not into the plan.
    """
    tree = _parse(_REFINER_PATH)
    writes = _depends_on_writes(tree)

    direct = [write for write in writes if not write.indirect]
    indirect = [write for write in writes if write.indirect]

    assert direct, (
        "refiner.py writes no dependency edge at all; the fold and the "
        "split inheritance are both missing"
    )

    offenders = [
        f"{write.function} (line {write.lineno})"
        for write in direct
        if write.function not in _GRAPH_WRITE_POINTS
    ]
    assert not offenders, (
        "a dependency edge is written outside the two allowed write points "
        f"({', '.join(_GRAPH_WRITE_POINTS)}):\n  " + "\n  ".join(offenders)
    )

    for name in _GRAPH_WRITE_POINTS:
        count = len([write for write in direct if write.function == name])
        assert count == 1, (
            f"{name} must write the dependency edge exactly once; found {count}"
        )

    assert len(indirect) == 1 and indirect[0].function == _VIEW_WRITE_POINT, (
        "the only write that is not a graph write is the pre-model view "
        f"write in {_VIEW_WRITE_POINT}; found "
        + ", ".join(
            f"{write.function} (line {write.lineno})" for write in indirect
        )
    )

    # The ``update()`` form of a write is a write too: a dict literal
    # carrying a ``depends_on`` key would land on a row without ever
    # appearing as a subscript assignment.
    literal_updates = [
        f"line {node.lineno}"
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "update"
        for arg in node.args
        if isinstance(arg, ast.Dict)
        and any(
            isinstance(key, ast.Constant) and key.value == "depends_on"
            for key in arg.keys
        )
    ]
    assert not literal_updates, (
        "a dict literal carrying a depends_on key is applied with update() "
        "at:\n  " + "\n  ".join(literal_updates)
    )
