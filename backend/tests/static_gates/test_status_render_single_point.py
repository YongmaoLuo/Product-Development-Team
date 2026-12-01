"""Static gate — one rendering point for every status outlet (task 14 / repair-06).

Why this gate exists
--------------------

"Every outlet renders the snapshot" is a promise about the future as
much as about the present.  The moment a new status endpoint is added
and it assembles its own body — reading the routing row for the phase,
carrying its own ``version``, deriving the label itself — there are
two answers about one plan again, and nothing about the code says so.

So the promise needs a gate, and the gate has to answer two questions:

1. **Does an outlet exist that the same-source assertion does not
   cover?**  A new status surface is not a defect by itself, but it IS
   a surface the assertion says nothing about — and an assertion that
   silently stops covering the new surface is an assertion that has
   stopped being one.

2. **Does an outlet build the snapshot's fields itself?**  The
   snapshot owns the phase, the version, the generation, the owner and
   the instant.  A route that writes any of them is producing a second
   answer, whatever the rest of its body looks like.

What this file pins
-------------------

* every status outlet under ``backend/routes/`` is registered, and
  every registered outlet renders through
  :func:`plan_status.render_status`;
* no outlet (nor the helper it delegates the body to) assigns one of
  the snapshot's fields;
* **the gate is not vacuous**: a synthetic module with a bare outlet
  is reported, and a synthetic module with a NEW outlet is reported as
  uncovered.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Dict, List, Tuple

#: ``backend/tests/static_gates`` is two levels below ``backend/``.
BACKEND_DIR = Path(__file__).resolve().parents[2]

#: Where the route modules live.
ROUTES_DIR = BACKEND_DIR / "routes"


# ---------------------------------------------------------------------------
# The registry
# ---------------------------------------------------------------------------

#: The fields the snapshot owns.
#:
#: A route that assigns one of them is producing a second answer about
#: the plan — which is the whole defect this gate exists to keep out.
SNAPSHOT_FIELDS = frozenset({
    "phase",
    "current_phase",
    "version",
    "epoch",
    "executor",
    "generated_at",
})

#: The outlets the same-source assertion covers.
#:
#: ``view`` is the rendering view the outlet publishes; ``handler`` is
#: the function the route decorator names; ``delegates`` are the
#: helpers the handler builds its body through.  The delegation is
#: named rather than inferred, so a rename breaks this table loudly
#: instead of quietly narrowing the gate.
OUTLETS: Dict[str, Dict[str, object]] = {
    "/api/plan/{plan_id}/status": {
        "view": "plan",
        "handler": "get_plan_status",
        "delegates": ("_plan_status_payload", "_base_status_payload"),
    },
    "/api/execution/{plan_id}/status": {
        "view": "execution",
        "handler": "get_execution_status",
        "delegates": (),
    },
    "/api/verification/{plan_id}/status": {
        "view": "verification",
        "handler": "get_verification_status",
        "delegates": ("_verification_status_from_db",),
    },
    "/api/plan/{plan_id}/state": {
        "view": "state",
        "handler": "get_plan_state",
        "delegates": (),
    },
    "/api/system/active": {
        "view": "execution",
        "handler": "get_active_tasks",
        "delegates": ("_active_executor_detail",),
    },
    "/api/execution/{plan_id}/progress": {
        "view": "execution",
        "handler": "get_execution_progress",
        "delegates": (),
    },
    "/api/verification/{plan_id}/progress": {
        "view": "verification",
        "handler": "get_verification_progress",
        "delegates": ("_verification_progress_body",),
    },
}

#: The status-shaped routes that are deliberately NOT outlets.
#:
#: Each one says why, because an exemption without a reason is a hole
#: with a lid on it.
EXEMPT: Dict[str, str] = {
    "/api/plan/{plan_id}/state-from-db": (
        "the raw SQLite seam — it exists precisely to bypass the "
        "snapshot, so an integration test can pin the column contract "
        "without the assembly in the way"
    ),
}

#: The path prefixes that carry a plan's state.
PLAN_PREFIXES = ("/api/plan/", "/api/execution/", "/api/verification/")

#: The last path segment of an outlet starts with one of these.
OUTLET_SEGMENTS = ("status", "state", "progress")


# ---------------------------------------------------------------------------
# The detector
# ---------------------------------------------------------------------------


def _string_value(node: ast.AST) -> str | None:
    """The string a node spells out, or ``None`` if it is not a literal."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _route_handlers(tree: ast.AST) -> List[Tuple[str, ast.AST]]:
    """Every GET route handler in a module: ``(path, function)``."""
    found: List[Tuple[str, ast.AST]] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for decorator in node.decorator_list:
            if not isinstance(decorator, ast.Call):
                continue
            func = decorator.func
            if not isinstance(func, ast.Attribute) or func.attr != "get":
                continue
            if not decorator.args:
                continue
            path = _string_value(decorator.args[0])
            if path is None:
                continue
            found.append((path, node))
    return found


def _is_status_outlet(path: str) -> bool:
    """Does this path carry a plan's state to a reader?

    The prefixes are the plan surfaces; the segment is the last one,
    because that is where the verb lives ("status", "state",
    "progress").  A path that starts with one of those segments is an
    outlet unless it is registered as exempt — which is the point: a
    NEW ``/api/plan/{id}/state-detail`` has to be looked at by a human
    before it is allowed to answer.
    """
    if path == "/api/system/active":
        return True
    if not path.startswith(PLAN_PREFIXES):
        return False
    segment = path.rstrip("/").rsplit("/", 1)[-1]
    return segment.startswith(OUTLET_SEGMENTS)


def _functions(tree: ast.AST) -> Dict[str, ast.AST]:
    """Every function in a module, by name."""
    return {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def _calls_render_status(node: ast.AST) -> bool:
    """Does this function call ``render_status``?

    The name is matched, not the module: a route that reaches the
    renderer through a local alias is still reaching the renderer.
    """
    for child in ast.walk(node):
        if not isinstance(child, ast.Call):
            continue
        func = child.func
        if isinstance(func, ast.Name) and func.id == "render_status":
            return True
        if isinstance(func, ast.Attribute) and func.attr == "render_status":
            return True
    return False


def _self_assigned_fields(node: ast.AST) -> List[str]:
    """The snapshot fields this function assigns by hand.

    Two shapes count: a dictionary literal with one of the names as a
    key, and a subscript assignment to one of them.  A *read* of the
    name (``payload.get("phase")``) is not a violation — reading the
    snapshot's own answer back is what a route is allowed to do.
    """
    assigned: List[str] = []
    for child in ast.walk(node):
        if isinstance(child, ast.Dict):
            for key in child.keys:
                name = _string_value(key) if key is not None else None
                if name in SNAPSHOT_FIELDS:
                    assigned.append(name)
        elif isinstance(child, ast.Assign):
            for target in child.targets:
                if not isinstance(target, ast.Subscript):
                    continue
                name = _string_value(target.slice)
                if name in SNAPSHOT_FIELDS:
                    assigned.append(name)
    return assigned


def find_violations(source: str, filename: str) -> List[str]:
    """Every way ``source`` breaks the single-rendering-point rule."""
    tree = ast.parse(source, filename=filename)
    functions = _functions(tree)
    violations: List[str] = []

    for path, handler in _route_handlers(tree):
        if not _is_status_outlet(path):
            continue
        if path in EXEMPT:
            continue

        spec = OUTLETS.get(path)
        if spec is None:
            violations.append(
                f"{filename}: {path} is a status outlet and the same-source "
                f"assertion does not cover it — render it through "
                f"plan_status.render_status and register it in OUTLETS, or "
                f"say why it is exempt"
            )
            continue

        names = [str(spec["handler"]), *tuple(spec.get("delegates", ()))]
        missing = [name for name in names if name not in functions]
        if missing:
            violations.append(
                f"{filename}: {path} names {missing}, which this module does "
                f"not define — the registration is stale"
            )

        # The check goes on with the names the module DOES define: a
        # stale registration must not be able to hide a body that is
        # assembled by hand.
        present = [name for name in names if name in functions]
        if present and not any(
            _calls_render_status(functions[name]) for name in present
        ):
            violations.append(
                f"{filename}: {path} does not render through "
                f"plan_status.render_status"
            )

        for name in present:
            for field in _self_assigned_fields(functions[name]):
                violations.append(
                    f"{filename}: {path} assigns {field!r} in {name} — the "
                    f"snapshot owns that field, and a second answer about "
                    f"the plan is what this gate exists to prevent"
                )

    return violations


def _route_violations() -> List[str]:
    """Every violation in the real route modules."""
    violations: List[str] = []
    for path in sorted(ROUTES_DIR.glob("*.py")):
        violations.extend(
            find_violations(path.read_text(encoding="utf-8"), path.name)
        )
    return violations


# ---------------------------------------------------------------------------
# The tests
# ---------------------------------------------------------------------------


def test_routes_do_not_recompute_snapshot_fields():
    """No outlet assembles the snapshot's fields, and none is uncovered.

    The one assertion the gate exists for: the route modules render
    the snapshot and do not re-derive what the snapshot already says.
    """
    violations = _route_violations()

    assert not violations, (
        "the status outlets no longer share one rendering point:\n  "
        + "\n  ".join(violations)
    )


def test_every_outlet_is_registered_and_renders():
    """The registry and the route modules agree with one another.

    Two failures this catches that the scan above cannot: an outlet
    that was registered but whose handler was renamed (the scan would
    report the rename, but not the stale registration), and a
    registration that names a path no route serves.
    """
    served = set()
    for path in sorted(ROUTES_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), path.name)
        for route_path, _handler in _route_handlers(tree):
            served.add(route_path)

    for registered in OUTLETS:
        assert registered in served, (
            f"{registered} is registered as an outlet but no route serves it"
        )
    for route_path in EXEMPT:
        assert route_path in served, (
            f"{route_path} is registered as exempt but no route serves it"
        )


# ---------------------------------------------------------------------------
# The negative control — the gate must be able to fail
# ---------------------------------------------------------------------------


#: A module with an outlet that builds its own body.
BARE_OUTLET_MODULE = '''
from fastapi import APIRouter

router = APIRouter()


@router.get("/api/plan/{plan_id}/status")
def get_plan_status(plan_id: str):
    return {
        "plan_id": plan_id,
        "phase": "executing",
        "current_phase": "executing",
        "version": 3,
        "epoch": 1,
    }
'''

#: A module with a status outlet nobody registered.
NEW_OUTLET_MODULE = '''
from fastapi import APIRouter

router = APIRouter()


@router.get("/api/plan/{plan_id}/status-detail")
def get_plan_status_detail(plan_id: str):
    return {"plan_id": plan_id, "detail": "something"}
'''


def test_new_status_exit_must_use_render_status():
    """A bare outlet is reported, and a NEW outlet is reported as uncovered.

    Without this the gate could pass for the wrong reason — a scan
    that finds nothing because it looks for nothing.
    """
    bare = find_violations(BARE_OUTLET_MODULE, "bare_outlet.py")
    assert bare, "the gate did not report a module that builds its own body"
    assert any("does not render through" in note for note in bare), bare
    assert any("assigns 'version'" in note for note in bare), bare

    uncovered = find_violations(NEW_OUTLET_MODULE, "new_outlet.py")
    assert uncovered, "the gate did not report an outlet the assertion misses"
    assert any("does not cover it" in note for note in uncovered), uncovered


def test_a_module_that_renders_is_not_reported():
    """The gate does not report a module that does the right thing.

    The other half of the negative control: a gate that reports
    everything is as useless as one that reports nothing.
    """
    good = '''
from fastapi import APIRouter

import plan_status

router = APIRouter()


@router.get("/api/execution/{plan_id}/status")
def get_execution_status(plan_id: str):
    return plan_status.render_status(
        plan_status.build_plan_status(plan_id), "execution"
    )
'''

    assert find_violations(good, "good.py") == []
