"""E2E E1 — the vendored ``refiner_15`` product, replayed through the real pipeline.

What this file proves
---------------------
The dependency-graph convergence change makes a dependency edge that
names a split parent resolve to that parent's children.  The product
that change is aimed at is vendored as a contract fixture:
``backend/tests/fixtures/refiner_15/refiner_15.json`` — 49 candidate
rows in which task ``15`` was split into ``15-1``..``15-4`` while
eleven downstream rows kept naming the removed parent ``15``.

E1 is the positive half of that decision: the product, replayed
through the **real** pipeline, must be **accepted** —

* the real refiner post-processing (the model boundary is the only
  thing stubbed: ``query_json`` answers with the recorded reply),
* the real ``TaskOutputValidator``, pointed at the declared write
  domain the fixture declares,
* the real ``TaskManager.set_tasks`` — the guarded writer, the one the
  executor uses,
* the real ``tasks.json``, on a real filesystem.

and it must land on disk with all 49 rows, with task ``18``'s
reference to the removed parent still spelled ``15`` and resolving to
the four children.

Isolation
---------
Everything is written under ``tmp_path``: the project tree the
validator reads, and the plan directory the tasks file lives in.  The
repository's ``plans/`` directory and the real ``state.db`` are never
touched — ``TaskManager`` writes the tasks file and nothing else.

The one projection, and why it is not a fudge
---------------------------------------------
The vendored product carries **one genuine two-task cycle**: row ``5``
depends on ``46`` and row ``46`` depends on ``5``.  That back-edge is
the refinement's own — the plan the product came from had ``46 -> [2]``
— and the executor's cycle guard rejects it by design: a cycle is a
cycle, and "let this one through" is exactly the change this work must
not make (the injected-cycle negative control has to keep failing, and
the production log shows the same verdict for a later round of the
very plan this product came from: ``CycleInTaskGraph: Cycle detected:
46, 5``).

So the acceptance is measured on the product with **that single edge**
removed, and the file pins both halves of that statement:

* the raw product is still refused, and the refusal names the cycle —
  the guard is not relaxed, and the eleven stale parent references are
  no longer what it refuses;
* the projection removes exactly one edge, and it is that back-edge;
  the 49 rows, the eleven stale ``-> 15`` references and the split
  subtree are the product verbatim.

Everything the incident was about is asserted on the projected list,
because that is the list the executor would have had if the refinement
had not introduced a back-edge of its own.

The readiness half
------------------
Accepting the list is only half of what the incident was about.  The
other half is what happens *after* the acceptance: the eleven rows that
still named the removed parent must become schedulable once the four
children that took its work over are done.  That question is asked of
the executor's own gate — ``agent.is_dependency_ready`` — because that
is the function that decides whether a row may be scheduled, and a
re-implementation of it in a test would prove nothing about the
executor.

E4 is the boundary control for the other direction: a dependency that
names an id that *is* there must never be read as missing, even when
that id has no breakdown children at all.

The readiness questions are asked on the product **as vendored**, not on
the projected list: readiness is a question about statuses, and the
product's one back-edge joins rows ``5`` and ``46`` — neither of which
is anywhere near the 15 chain.  The projection only matters to the
acceptance above, which asks whether the guarded writer takes the list.
"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from typing import Any, Dict, FrozenSet, Iterable, List, Sequence, Set, Tuple

import pytest

#: ``backend/`` — the directory the backend modules are imported from
#: and the root of the importable ``tests`` package.
BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from agent import is_dependency_ready  # noqa: E402
from framework.task_graph import (  # noqa: E402
    Dangling,
    find_cycle_groups,
    find_dangling_references,
    resolve,
)
from framework.task_output_validator import TaskOutputValidator  # noqa: E402
from task import SubTask  # noqa: E402
from task_manager import CycleInTaskGraph, TaskManager  # noqa: E402
from tests.fixtures.refiner_15.harness import (  # noqa: E402
    load_fixture,
    load_provenance,
    make_variant,
    precreate_declared_files,
    replay_refine,
)

pytestmark = pytest.mark.e2e

#: The number of rows the vendored product carries.
PRODUCT_ROWS = 49

#: The parent id the product's split removed.
PARENT_ID = "15"

#: The children that took the parent's work over.
CHILD_IDS = frozenset({"15-1", "15-2", "15-3", "15-4"})

#: The row the acceptance reads the parent reference from.
DOWNSTREAM_ID = "18"

#: The two rows of the product's one cycle, in the order the guard
#: reports them (lexicographic — ``"46"`` sorts before ``"5"``).
CYCLE_MEMBERS = ("46", "5")

#: The back-edge that closes it — the edge the refinement introduced.
BACK_EDGE = ("46", "5")

#: The plan directory the tasks file is written to, under ``tmp_path``.
PLAN_DIRNAME = "e2e-refiner-replay"


def _product() -> List[Dict[str, Any]]:
    """The vendored product, as an independent copy."""
    return load_fixture()


def _projected_product(product: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The product with its one back-edge removed.

    The edge that is dropped is :data:`BACK_EDGE` — the dependency the
    refinement added to the row that had already completed.  Everything
    else about the product is left alone.
    """
    return make_variant(
        product,
        [("drop_dep", BACK_EDGE[0], BACK_EDGE[1])],
    )


def _dropped_edges(
    before: Iterable[Dict[str, Any]],
    after: Iterable[Dict[str, Any]],
) -> List[Tuple[str, str]]:
    """The dependency edges ``after`` does not carry but ``before`` did."""
    after_deps = {
        str(row["id"]): [d for d in (row.get("depends_on") or []) if isinstance(d, str)]
        for row in after
    }
    dropped: List[Tuple[str, str]] = []
    for row in before:
        task_id = str(row["id"])
        for dep in row.get("depends_on") or []:
            if isinstance(dep, str) and dep not in after_deps.get(task_id, []):
                dropped.append((task_id, dep))
    return dropped


def _subtasks(rows: Iterable[Dict[str, Any]]) -> List[SubTask]:
    """The rows as the objects the graph helpers read."""
    return [SubTask(**row) for row in rows]


def _task_manager(root: Path, tmp_path: Path) -> TaskManager:
    """A task manager whose tasks file lives under ``tmp_path``.

    The file is written to ``<tmp_path>/plans/<plan>/tasks.json`` — a
    per-plan directory, because the manager derives the plan id from
    the directory name and refuses a generic one.  Nothing outside
    ``tmp_path`` is written.
    """
    plan_dir = tmp_path / "plans" / PLAN_DIRNAME
    plan_dir.mkdir(parents=True, exist_ok=True)
    return TaskManager(project_dir=root, tasks_file=plan_dir / "tasks.json")


def _replay(candidate: List[Dict[str, Any]], root: Path) -> List[Dict[str, Any]]:
    """Run one refiner round over ``candidate`` and return the result."""
    return replay_refine(candidate, project_dir=root)


def test_e1_replay_accepts_all_49(tmp_path):
    """The replayed product is accepted by the guarded writer.

    Two things are asserted about the guard, because the acceptance
    only means something if both hold: the product's own back-edge is
    still refused (the cycle guard is not relaxed), and the product
    without that one edge is accepted with all 49 rows.
    """
    product = _product()
    assert len(product) == PRODUCT_ROWS

    root = tmp_path / "proj"
    precreate_declared_files(root, product)

    # -- the product as vendored -------------------------------------
    raw = _replay(product, root)
    assert len(raw) == PRODUCT_ROWS

    # The eleven stale parent references are no longer dangling: they
    # resolve to the four children.  That was the incident.
    assert find_dangling_references(_subtasks(raw)) == []

    # What is left is the product's own cycle, and the guard still
    # refuses it — by name, so the refusal cannot be mistaken for the
    # dangling verdict the change removed.
    assert find_cycle_groups(_subtasks(raw)) == [list(CYCLE_MEMBERS)]
    with pytest.raises(CycleInTaskGraph) as refusal:
        _task_manager(root, tmp_path).set_tasks(raw)
    assert "5" in str(refusal.value) and "46" in str(refusal.value)

    # -- the product with that one edge projected away ----------------
    candidate = _projected_product(product)
    assert _dropped_edges(product, candidate) == [BACK_EDGE]
    assert find_cycle_groups(_subtasks(candidate)) == []
    assert find_dangling_references(_subtasks(candidate)) == []

    result = _replay(candidate, root)
    assert len(result) == PRODUCT_ROWS

    # The real validator, over the tree the product declares.
    validator = TaskOutputValidator(root)
    report = validator.validate(_subtasks(result))
    assert report.status == "passed", list(report.reasons)

    # The real writer accepts all 49 rows.
    manager = _task_manager(root, tmp_path)
    manager.set_tasks(result)
    assert len(manager.tasks) == PRODUCT_ROWS


def test_e1_replay_is_persisted(tmp_path):
    """The accepted product lands on disk with all 49 rows.

    The parent reference is not translated: the row still says ``15``,
    and it is the resolver — not the writer — that says what ``15``
    means now.
    """
    product = _product()
    root = tmp_path / "proj"
    precreate_declared_files(root, product)

    candidate = _projected_product(product)
    result = _replay(candidate, root)
    assert len(result) == PRODUCT_ROWS

    manager = _task_manager(root, tmp_path)
    manager.set_tasks(result)

    # -- what the pipeline wrote --------------------------------------
    pipeline_rows = json.loads(
        (root / "tasks.json").read_text(encoding="utf-8")
    )
    assert len(pipeline_rows) == PRODUCT_ROWS

    # -- what the writer persisted ------------------------------------
    tasks_file = tmp_path / "plans" / PLAN_DIRNAME / "tasks.json"
    document = json.loads(tasks_file.read_text(encoding="utf-8"))
    persisted = document["tasks"]
    assert len(persisted) == PRODUCT_ROWS
    assert {str(row["id"]) for row in persisted} == {
        str(row["id"]) for row in result
    }

    by_id = {str(row["id"]): row for row in persisted}
    assert CHILD_IDS <= set(by_id)

    # The reference to the removed parent is kept, not rewritten.
    downstream = by_id[DOWNSTREAM_ID]
    assert PARENT_ID in list(downstream.get("depends_on") or [])

    # ... and it means the four children.
    resolved = resolve(PARENT_ID, frozenset(by_id), frozenset())
    assert resolved.existing_ids == CHILD_IDS
    assert resolved.outcome == "ok"

    # Every row that still names the removed parent means the same
    # thing: the eleven edges the accident recorded are all still
    # there, and all of them resolve.
    stale_pairs = [
        (str(task), str(dep))
        for task, dep in load_provenance()["dangling_edges"]
    ]
    assert len(stale_pairs) == 11
    for task_id, dep_id in stale_pairs:
        assert dep_id in list(by_id[task_id].get("depends_on") or [])
        assert resolve(dep_id, frozenset(by_id), frozenset()).existing_ids == CHILD_IDS


# ---------------------------------------------------------------------------
# The readiness half, and the E4 boundary control
# ---------------------------------------------------------------------------

#: The rows of the product that still name the removed parent.  This is
#: a *set*, never a count: the incident record counted the blocked
#: downstream rows as 22 and the snapshot's own graph says 23 — the two
#: numbers measure different things (the incident counted what its
#: scheduler saw, this counts what the graph says), and the difference
#: is one row the incident's scheduler could not see through.  Pinning
#: the set pins the graph; pinning a number would only pin a number.
EXPECTED_DIRECT_DEPENDENTS = frozenset({
    "18", "21", "22", "23", "24", "25", "27", "28", "29", "30", "39",
})

#: The rows that depend on the 15 subtree — directly or through other
#: rows.  This is the whole cone the removed parent used to hold up.
EXPECTED_CLOSURE = frozenset({
    "18", "20", "21", "22", "23", "24", "25", "27", "28", "29", "30",
    "31", "33", "34", "35", "36", "38", "39", "40", "41", "43", "44", "45",
})


def _depends_on(row: Dict[str, Any]) -> List[str]:
    """The dependency list of a task row, as a list of strings."""
    return [dep for dep in (row.get("depends_on") or []) if isinstance(dep, str)]


def _direct_dependents(rows: Iterable[Dict[str, Any]]) -> Set[str]:
    """The rows that still name the removed parent."""
    return {
        str(row["id"]) for row in rows
        if PARENT_ID in _depends_on(row)
    }


def _closure(rows: Iterable[Dict[str, Any]]) -> Set[str]:
    """The rows that depend on the 15 subtree, directly or through others.

    The cone is computed from the product's own edges: it starts at the
    four children and walks the reverse edges.  Nothing about the cone
    is written into the test — the test compares the computed cone with
    the expected set, so a product whose shape changed is noticed.
    """
    reverse: Dict[str, List[str]] = {}
    for row in rows:
        for dep in _depends_on(row):
            reverse.setdefault(dep, []).append(str(row["id"]))

    closure: Set[str] = set()
    frontier = list(CHILD_IDS)
    while frontier:
        current = frontier.pop()
        for downstream in reverse.get(current, []):
            if downstream not in closure:
                closure.add(downstream)
                frontier.append(downstream)
    return closure


def _superseded_ids(subtasks: Iterable[SubTask]) -> FrozenSet[str]:
    """The rows that were split — the resolver's ``superseded`` input."""
    return frozenset(
        str(task.id) for task in subtasks
        if getattr(task, "status", None) == "superseded"
    )


def _resolved_upstreams(task: SubTask, subtasks: Sequence[SubTask]) -> Set[str]:
    """The ids that decide ``task`` — the resolver's answer, per edge.

    The ids are read through :func:`framework.task_graph.resolve`, the
    one function that owns the parent/child equivalence, so this helper
    cannot drift away from the runtime gate it is meant to model.
    """
    ids = [str(row.id) for row in subtasks]
    superseded = _superseded_ids(subtasks)
    decided: Set[str] = set()
    for dep in task.depends_on:
        resolved = resolve(dep, ids, superseded)
        assert not isinstance(resolved, Dangling), (task.id, dep)
        decided |= set(resolved.existing_ids)
    return decided


def _with_completed(
    subtasks: Iterable[SubTask],
    completed: Iterable[str],
) -> List[SubTask]:
    """The plan with the named rows in a success terminal state."""
    done = {str(task_id) for task_id in completed}
    return [
        task.model_copy(update={"status": "completed"})
        if str(task.id) in done else task
        for task in subtasks
    ]


def _e4_variant(rows: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The product with the parent kept and its breakdown children gone.

    The kept parent is the first child's own content re-keyed: the
    product carries no row for ``15`` at all — the split removed it —
    and a row invented from scratch would test an invented row rather
    than the resolver.  Every edge that named a child is dropped, so the
    variant says "there is a task 15, and it has no children".
    """
    source = list(rows)
    kept_parent = copy.deepcopy(
        next(row for row in source if row["id"] == min(CHILD_IDS))
    )
    kept_parent["id"] = PARENT_ID

    without_children = make_variant(source, [("remove_subtree", PARENT_ID)])
    child_edges = [
        ("drop_dep", str(row["id"]), dep)
        for row in without_children
        for dep in _depends_on(row)
        if dep in CHILD_IDS
    ]
    variant = make_variant(without_children, child_edges)
    variant.append(kept_parent)
    return variant


def test_e1_downstream_direct_dependents_become_ready():
    """Every row that names the removed parent waits for its children.

    The question is asked of the executor's own gate,
    ``agent.is_dependency_ready`` — the function that decides whether a
    row may be scheduled.  A re-implementation of it inside the test
    would prove nothing about the executor.

    Three states are checked for each of the rows that still name the
    removed parent:

    * the product's own snapshot — the children are pending, so the row
      is not schedulable;
    * everything *except* the children completed — the row is still not
      schedulable, and the block it reports is one of the children, so
      the block is pinned to the 15 chain and to nothing else;
    * the children completed as well — the row is schedulable.
    """
    rows = _product()
    subtasks = _subtasks(rows)
    by_id = {str(task.id): task for task in subtasks}

    direct = _direct_dependents(rows)
    assert direct == EXPECTED_DIRECT_DEPENDENTS

    everything_but_the_children = {str(task.id) for task in subtasks} - CHILD_IDS
    child_reasons = {f"upstream_pending:{child}" for child in CHILD_IDS}

    for task_id in sorted(direct):
        task = by_id[task_id]

        # The edge to the removed parent is decided by the four children
        # that took its work over.
        assert CHILD_IDS <= _resolved_upstreams(task, subtasks)

        # The snapshot blocks the row: the children are still pending.
        ready, reason = is_dependency_ready(task, subtasks)
        assert ready is False

        # Isolate the chain — everything else is done, the children are
        # not — and the block is the chain itself.
        chain_pending = _with_completed(subtasks, everything_but_the_children)
        ready, reason = is_dependency_ready(task, chain_pending)
        assert ready is False
        assert reason in child_reasons, reason

        # The children finishing releases the row: with its own resolved
        # upstreams done, and with the whole plan done.
        per_task = _with_completed(subtasks, _resolved_upstreams(task, subtasks))
        whole_plan = _with_completed(
            subtasks, everything_but_the_children | CHILD_IDS
        )
        for scenario in (per_task, whole_plan):
            ready, reason = is_dependency_ready(task, scenario)
            assert ready is True, reason


def test_e1_transitive_closure_is_not_stranded():
    """The whole cone the removed parent held up is resolvable and ready.

    The eleven rows that name the removed parent are the first ring of
    the cone; the rows behind them — ``20``, ``31``, ``33`` … ``45`` —
    are held up by those, and were never written down anywhere.  Each of
    them is checked twice: no edge of the cone is dangling, and the row
    becomes schedulable once its own resolved upstreams have succeeded.
    """
    rows = _product()
    subtasks = _subtasks(rows)
    by_id = {str(task.id): task for task in subtasks}

    closure = _closure(rows)
    assert closure == EXPECTED_CLOSURE

    # The snapshot's own statuses partition the cone.  The buckets are
    # read off the fixture and asserted as sets: a count would say how
    # many rows moved without saying which ones.
    statuses = {str(task.id): task.status for task in subtasks}
    finished = {i for i in closure if statuses[i] in ("completed", "skipped")}
    running = {i for i in closure if statuses[i] == "in_progress"}
    still_pending = {i for i in closure if statuses[i] == "pending"}
    assert finished | running | still_pending == closure
    assert finished == {"18", "23"}
    assert running == {"27"}

    ids = [str(task.id) for task in subtasks]
    superseded = _superseded_ids(subtasks)
    for task_id in sorted(closure):
        task = by_id[task_id]

        # No edge of the cone is dangling: the reference to the removed
        # parent resolves to the children that took its work over.
        for dep in task.depends_on:
            resolved = resolve(dep, ids, superseded)
            assert not isinstance(resolved, Dangling), (task_id, dep)

        # And the row becomes schedulable once its resolved upstreams
        # are in a success terminal state.
        released = _with_completed(subtasks, _resolved_upstreams(task, subtasks))
        ready, reason = is_dependency_ready(task, released)
        assert ready is True, (task_id, reason)


def test_e4_kept_parent_without_children_still_resolves(tmp_path):
    """A parent that is still there and has no children decides itself.

    The boundary the resolver must not cross: a dependency that names
    an id that *exists* is never missing, even when that id has no
    breakdown children at all.  A resolver that expanded every id to its
    children and, finding none, called the dependency missing would
    refuse a perfectly legal plan — and the refusal would look exactly
    like the bug this work fixed.
    """
    variant = _e4_variant(_projected_product(_product()))

    ids = frozenset(str(row["id"]) for row in variant)
    assert PARENT_ID in ids
    assert not (CHILD_IDS & ids)

    resolved = resolve(PARENT_ID, ids, frozenset())
    assert resolved.outcome == "ok"
    assert resolved.existing_ids == frozenset({PARENT_ID})
    assert resolved.reason == ""

    # The row that waits for the parent is decided by the parent itself,
    # not by children that are not there.
    subtasks = _subtasks(variant)
    by_id = {str(task.id): task for task in subtasks}
    upstreams = _resolved_upstreams(by_id[DOWNSTREAM_ID], subtasks)
    assert PARENT_ID in upstreams
    assert not (CHILD_IDS & upstreams)

    # And the candidate is still accepted by the guarded writer.
    root = tmp_path / "proj"
    manager = _task_manager(root, tmp_path)
    manager.set_tasks([dict(row) for row in variant])
    assert len(manager.tasks) == len(variant)
    assert PARENT_ID in {str(task.id) for task in manager.tasks}
