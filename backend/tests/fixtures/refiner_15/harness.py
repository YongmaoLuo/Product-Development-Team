"""Harness for the vendored ``refiner_15`` product.

What this module is for
-----------------------
``refiner_15.json`` is one real product: the candidate list a real plan
carried after task ``15`` was split into ``15-1``..``15-4`` and the
downstream rows still named the removed parent.  ``provenance.json``
records where it came from and which bytes were vendored.

``backend/tests/test_refiner_fixture_validity.py`` pins the artifact.
This module is the part a *test* drives it with: it loads the
candidate list, derives variants of it, builds the project tree those
variants declare, and replays a refiner round over them with the model
boundary stubbed out.

The four entry points
---------------------

:func:`load_fixture`
    The candidate list, as an independent copy.  Every call parses the
    file again, so a test that mutates a row cannot decide what another
    test sees.

:func:`make_variant`
    A copy of the candidate list with the requested mutations applied.
    Five operations, one per situation a dependency-graph test has to
    build: ``remove``, ``remove_subtree``, ``inject_self_loop``,
    ``inject_cycle`` and ``drop_dep``.

:func:`precreate_declared_files`
    The tree the declared write domain points at: a parent directory
    and an empty file for every declared path, under the root it was
    given and nowhere else.

:func:`replay_refine`
    One refiner round over a candidate list, with the model boundary
    stubbed: ``query_json`` answers ``{"tasks": reply}``.  The real
    merge and the real structure rewrite run; the result is written
    under the ``project_dir`` it was given, and returned.

Why the replay does not run the output validator
-------------------------------------------------
``TaskRefiner.refine`` validates its candidate against the project
directory when one is configured, and a failed validation sends the
refiner back to the model -- where the stub answers the same thing
again, until the correction budget runs out and the round raises.  A
replay has to be deterministic and has to answer "what does the merge
produce", not "does this plan pass its own acceptance check", so the
validator is left off (the same choice the refiner's own unit tests
make).  The tree the replay writes into is still built by
:func:`precreate_declared_files`, so a test that wants the validator's
verdict can point a real ``TaskOutputValidator`` at it.

Import path
-----------
This directory has no ``__init__.py``: it is imported as the namespace
subpackage ``tests.fixtures.refiner_15.harness``.
"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

#: The backend package directory.  ``refiner`` and its siblings are
#: imported as top-level modules, which is how the backend runs.
BACKEND_DIR = Path(__file__).resolve().parents[3]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

#: The directory this module lives in.
FIXTURE_DIR = Path(__file__).resolve().parent

#: The vendored candidate list.
FIXTURE_PATH = FIXTURE_DIR / "refiner_15.json"

#: The provenance metadata that travels with it.
PROVENANCE_PATH = FIXTURE_DIR / "provenance.json"

#: The name of the task list the replay persists.
REPLAYED_TASKS_NAME = "tasks.json"

#: The two sentinels a task may declare instead of a file list.  They
#: stand for "no files" and "files unknown", and neither names a path.
_PATH_SENTINELS = frozenset({"__NO_FILE_CHANGES__", "__UNKNOWN_MODIFICATIONS__"})

#: The operations :func:`make_variant` understands.
VARIANT_OPERATIONS = (
    "remove",
    "remove_subtree",
    "inject_self_loop",
    "inject_cycle",
    "drop_dep",
)


def load_fixture(path: Optional[Any] = None) -> List[Dict[str, Any]]:
    """Return the vendored candidate list as an independent copy.

    The file is parsed on every call and the rows are deep-copied, so
    two loads share no object: a test that mutates a row of one load
    cannot change what another load returns.

    Args:
        path: The fixture to read.  Defaults to the vendored copy.

    Returns:
        The candidate list -- one dict per task, in file order.
    """
    source = Path(path) if path is not None else FIXTURE_PATH
    document = json.loads(source.read_text(encoding="utf-8"))
    return copy.deepcopy(document["updated_tasks"])


def load_provenance(path: Optional[Any] = None) -> Dict[str, Any]:
    """Return the provenance metadata that travels with the fixture.

    Args:
        path: The provenance file to read.  Defaults to the vendored
            copy.

    Returns:
        The provenance document.
    """
    source = Path(path) if path is not None else PROVENANCE_PATH
    return json.loads(source.read_text(encoding="utf-8"))


def _depends_on(task: Dict[str, Any]) -> List[str]:
    """The dependency list of a task row, as a list of strings."""
    declared = task.get("depends_on")
    if not isinstance(declared, (list, tuple)):
        return []
    return [dep for dep in declared if isinstance(dep, str)]


def _add_dependency(task: Dict[str, Any], dep: str) -> None:
    """Add one dependency to a task row, keeping the order."""
    deps = _depends_on(task)
    if dep not in deps:
        deps.append(dep)
    task["depends_on"] = deps


def _remove_dependency(task: Dict[str, Any], dep: str) -> None:
    """Drop one dependency from a task row, keeping the order."""
    task["depends_on"] = [existing for existing in _depends_on(task) if existing != dep]


def make_variant(
    base: Iterable[Mapping[str, Any]],
    ops: Iterable[Sequence[Any]],
) -> List[Dict[str, Any]]:
    """Return a copy of ``base`` with ``ops`` applied in order.

    The base is deep-copied first, so the variant never edits the rows
    it was given -- a test that derives two variants from one fixture
    gets two independent readings of it.

    The operations:

    ``remove``
        Drop the row with that id.  An id that is not there is a no-op:
        a variant that names a task the fixture does not have is a
        question about a different fixture, and raising would hide the
        answer in a traceback.
    ``remove_subtree``
        Drop the row with that id and every row whose id starts with
        ``<id>-`` -- the breakdown children the row was split into.
    ``inject_self_loop``
        Make a task wait for itself.
    ``inject_cycle``
        Make two tasks wait for each other.
    ``drop_dep``
        Drop one dependency edge, leaving the other edges alone.

    Args:
        base: The candidate list to derive from.
        ops: The operations, each a tuple whose first element names
            the operation.

    Returns:
        The derived candidate list.

    Raises:
        ValueError: An operation name that is not one of the five.
    """
    variant: List[Dict[str, Any]] = [copy.deepcopy(dict(task)) for task in base]

    for op in ops:
        if not isinstance(op, (list, tuple)) or not op:
            raise ValueError(f"fixture operation must be a non-empty tuple: {op!r}")
        name = str(op[0])
        args = list(op[1:])

        if name == "remove":
            _apply_remove(variant, args)
        elif name == "remove_subtree":
            _apply_remove_subtree(variant, args)
        elif name == "inject_self_loop":
            _apply_inject_self_loop(variant, args)
        elif name == "inject_cycle":
            _apply_inject_cycle(variant, args)
        elif name == "drop_dep":
            _apply_drop_dep(variant, args)
        else:
            raise ValueError(
                f"unknown fixture operation {name!r}; "
                f"known operations: {', '.join(VARIANT_OPERATIONS)}"
            )

    return variant


def _by_id(tasks: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """The task rows of a list, keyed by id."""
    return {task["id"]: task for task in tasks if isinstance(task, dict) and "id" in task}


def _require_id(args: List[Any], operation: str) -> str:
    """The one task id an operation needs."""
    if len(args) != 1 or not isinstance(args[0], str):
        raise ValueError(f"operation {operation!r} needs exactly one task id: {args!r}")
    return args[0]


def _apply_remove(tasks: List[Dict[str, Any]], args: List[Any]) -> None:
    """Drop the row with that id."""
    task_id = _require_id(args, "remove")
    tasks[:] = [task for task in tasks if task.get("id") != task_id]


def _apply_remove_subtree(tasks: List[Dict[str, Any]], args: List[Any]) -> None:
    """Drop the row with that id and its breakdown children."""
    task_id = _require_id(args, "remove_subtree")
    prefix = f"{task_id}-"
    tasks[:] = [
        task
        for task in tasks
        if task.get("id") != task_id
        and not (isinstance(task.get("id"), str) and task["id"].startswith(prefix))
    ]


def _apply_inject_self_loop(tasks: List[Dict[str, Any]], args: List[Any]) -> None:
    """Make a task wait for itself."""
    task_id = _require_id(args, "inject_self_loop")
    task = _by_id(tasks).get(task_id)
    if task is not None:
        _add_dependency(task, task_id)


def _apply_inject_cycle(tasks: List[Dict[str, Any]], args: List[Any]) -> None:
    """Make two tasks wait for each other."""
    if len(args) != 2 or not all(isinstance(arg, str) for arg in args):
        raise ValueError(f"operation 'inject_cycle' needs two task ids: {args!r}")
    left, right = args
    rows = _by_id(tasks)
    if left in rows:
        _add_dependency(rows[left], right)
    if right in rows:
        _add_dependency(rows[right], left)


def _apply_drop_dep(tasks: List[Dict[str, Any]], args: List[Any]) -> None:
    """Drop one dependency edge."""
    if len(args) != 2 or not all(isinstance(arg, str) for arg in args):
        raise ValueError(f"operation 'drop_dep' needs a task id and a dependency id: {args!r}")
    task_id, dep_id = args
    task = _by_id(tasks).get(task_id)
    if task is not None:
        _remove_dependency(task, dep_id)


def precreate_declared_files(
    root: Any,
    tasks: Iterable[Mapping[str, Any]],
) -> None:
    """Create the tree the declared write domain points at.

    For every path a task declares, the parent directory is created
    and an empty file is written -- nothing else.  A path that already
    exists is left alone: the helper *pre-creates*, it does not
    truncate work that is already there.

    Two kinds of declaration are skipped, because neither names a
    path: the ``__NO_FILE_CHANGES__`` and ``__UNKNOWN_MODIFICATIONS__``
    sentinels, and an absolute path -- an absolute declaration would
    point outside the root, and this helper's contract is that it
    writes only under the root it was given.

    Args:
        root: The directory the tree is built under.
        tasks: The task rows whose ``files_to_modify`` is read.
    """
    base = Path(root)
    for task in tasks or []:
        declared = task.get("files_to_modify") or []
        for raw in declared:
            if not isinstance(raw, str) or raw in _PATH_SENTINELS:
                continue
            relative = Path(raw)
            if relative.is_absolute():
                continue
            target = base / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                target.touch()


def _replay_config() -> SimpleNamespace:
    """The agent configuration a replay needs.

    Only the two attributes ``TaskRefiner.refine`` reads are here; the
    real configuration carries prompts for a live provider, and a
    replay never reaches one.
    """
    return SimpleNamespace(
        refiner_system_prompt="Replay of a vendored refiner product.",
        domain_knowledge="",
    )


def _patched_audit(refiner: Any, patch: Mapping[str, Any]) -> Any:
    """Wrap the necessity audit so a replay can overrule its verdict.

    The audit is the gate in front of the model: it can drop a
    duplicate, refuse a split or hold a task for an environment the
    project does not have.  A replay that has to reach the model needs
    the gate to agree, and a replay that wants to *test* the gate needs
    to say so -- so the decision envelope the audit produced is merged
    with the caller's patch before the refiner reads it.
    """
    original = refiner._audit_necessity

    def audit(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        decision = original(*args, **kwargs)
        decision.update(copy.deepcopy(dict(patch)))
        return decision

    return audit


def replay_refine(
    tasks: Iterable[Mapping[str, Any]],
    project_dir: Any,
    reply_tasks: Optional[Iterable[Mapping[str, Any]]] = None,
    last_task_id: str = "15",
    necessity_patch: Optional[Mapping[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Replay one refiner round over a candidate list.

    The model boundary is stubbed: ``query_json`` answers
    ``{"tasks": reply}``, so the real merge and the real structure
    rewrite run without a provider.  The result is written under
    ``project_dir`` -- and only under it -- and returned.

    Args:
        tasks: The candidate list the round runs over.
        project_dir: The directory the round writes into.  It is
            created when it does not exist.
        reply_tasks: What the stubbed model answers.  Defaults to the
            candidate list itself, which is the "the model changed
            nothing" reply.
        last_task_id: The id of the task being refined.
        necessity_patch: A patch merged into the necessity audit's
            decision envelope -- ``dropped_duplicates``,
            ``reject_split``, ``infra``, ``blocked``, ``serialized``,
            ``resolved_files``, ``env_blocked``, ``findings``,
            ``error``.

    Returns:
        The refined task list.
    """
    from unittest.mock import MagicMock

    from refiner import TaskRefiner

    candidates = [copy.deepcopy(dict(task)) for task in tasks]
    reply = (
        [copy.deepcopy(dict(task)) for task in reply_tasks]
        if reply_tasks is not None
        else copy.deepcopy(candidates)
    )

    tool = MagicMock()
    tool.query_json.return_value = {"tasks": reply}

    refiner = TaskRefiner.__new__(TaskRefiner)  # bypass the AgentConfig wiring
    refiner.coding_tool = tool
    refiner.logger = None
    refiner.config = _replay_config()
    # No output validator: a replay answers "what does the merge
    # produce", and a failed validation would send the round back to a
    # stub that answers the same thing again.
    refiner.project_dir = None
    if necessity_patch:
        refiner._audit_necessity = _patched_audit(refiner, necessity_patch)

    refined = refiner.refine(
        requirement="Replay of the vendored refiner_15 product.",
        tasks=candidates,
        last_coder_response="",
        last_result="replay",
        exit_code=1,
        last_task_id=last_task_id,
    )

    result = [dict(task) for task in refined]

    target_dir = Path(project_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / REPLAYED_TASKS_NAME).write_text(
        json.dumps(result, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    return result
