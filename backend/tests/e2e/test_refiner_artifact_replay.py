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

The negative controls
---------------------
Accepting the product is only half of the contract; the other half is
that the change did not relax the executor's last correctness gate.
Two permanent negative controls sit at the end of this file, and both
go through the **real** pipeline before the gate is asked — the defect
has to survive the refiner's own post-processing for the refusal to
mean anything:

* **E2** — a breakdown child that was deleted outright (the
  2026-11-26 ``34-2`` shape) is still a dangling edge.  The resolver
  answers a dependency that names a missing *parent* by that parent's
  breakdown children; an id that left no children behind has nothing to
  answer with, and the guard has to name the edge instead.
* **E3** — a cycle injected into the product is still a cycle.  The
  resolver reads every dependency edge, so it could launder the loop
  the way it launders a parent reference.  It does not.

The recorded patch, replayed
---------------------------
The product is the *aftermath* of a round: the candidate list a plan
carried once task ``15`` had been split into ``15-1``..``15-4`` while
eleven downstream rows went on naming the removed parent.  The patch
that round decided on is recorded beside the product — ``provenance.json``'s
``serialized_patch`` — so the round can be replayed.

E6 replays it.  The recorded edges are taken back out of the product,
the archived patch is folded onto what is left by the **real** pipeline,
and the list that comes out has to be the product's again — task for
task, dependency for dependency.  The patch is injected through the
necessity audit (``_audit_necessity`` is wrapped, its real verdict is
kept, and only its ``serialized`` plan is replaced by the archived one),
so the round is still the real round: the audit still runs, still
returns its own findings, and the archived plan is the only plan that
is folded.
"""

from __future__ import annotations

import copy
import json
import sys
from collections.abc import Mapping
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
    DanglingTaskDependency,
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


# ---------------------------------------------------------------------------
# The negative controls: E2 (真悬空) and E3 (环)
# ---------------------------------------------------------------------------

#: The breakdown child the 2026-11-26 accident removed outright: the
#: row was deleted and nothing took over its work, so it left no child
#: behind and nothing can stand in for it.
INCIDENT_REMOVED_CHILD = "34-2"

#: The sibling that survived that removal.
INCIDENT_SURVIVING_SIBLING = "34-1"

#: The row the incident's child was split out of.
INCIDENT_SPLIT_PARENT = "34"

#: The child the vendored product carries itself: ``15-4``, one of the
#: four children task ``15`` was split into.
PRODUCT_REMOVED_CHILD = "15-4"


def _split_parent_into(
    rows: Iterable[Dict[str, Any]],
    parent_id: str,
    children: Sequence[str],
) -> List[Dict[str, Any]]:
    """The row ``parent_id`` becomes breakdown children.

    The rows that used to name the parent go on naming the parent
    *and* the children -- the shape the vendored product itself
    carries for task ``15``, where eleven downstream rows name the
    removed parent and its four children alike.
    """
    split: List[Dict[str, Any]] = []
    for row in rows:
        row = copy.deepcopy(dict(row))
        if row.get("id") == parent_id:
            for child in children:
                child_row = copy.deepcopy(row)
                child_row["id"] = child
                child_row["title"] = f"{row.get('title', '')} ({child})"
                split.append(child_row)
            continue
        deps = list(row.get("depends_on") or [])
        if parent_id in deps:
            row["depends_on"] = deps + list(children)
        split.append(row)
    return split


def _assert_removed_child_dangles(
    base: List[Dict[str, Any]],
    removed_id: str,
    case_dir: Path,
) -> None:
    """The removed id is refused -- by name -- after the real replay.

    ``base`` is the candidate list the removal is derived from; the
    removal is the case, so it is applied here.

    Everything written stays under ``case_dir``: the project tree the
    replay writes into, and the plan directory the guarded writer would
    have written.
    """
    snapshot = copy.deepcopy(base)
    variant = make_variant(base, [("remove", removed_id)])

    # The harness copies before it mutates: the fixture is untouched.
    assert base == snapshot, "deriving a variant must not edit the fixture"

    ids = {str(row["id"]) for row in variant}
    assert removed_id not in ids, "the removed id must be gone"
    assert not any(
        task_id.startswith(removed_id + "-") for task_id in ids
    ), "the removed id must have left no child behind"

    dependents = [
        str(row["id"]) for row in variant
        if removed_id in _depends_on(row)
    ]
    assert dependents, "the derived list must still name the removed id"

    root = case_dir / "proj"

    # The control: the very same list, with the id still in it, is
    # accepted.  Without it the rejection could have been caused by
    # anything else in the list.
    control = _task_manager(root, case_dir / "control")
    control.set_tasks([dict(row) for row in base])
    assert len(control.tasks) == len(base)

    # The real pipeline does not launder the defect: the replayed list
    # still names the removed id.
    replayed = _replay(variant, root)
    assert len(replayed) == len(variant)
    assert {
        str(row["id"]) for row in replayed if removed_id in _depends_on(row)
    } == set(dependents), "the replay must not have dropped the dangling edge"

    manager = _task_manager(root, case_dir)
    with pytest.raises(DanglingTaskDependency) as excinfo:
        manager.set_tasks([dict(row) for row in replayed])

    message = str(excinfo.value)
    first = dependents[0]
    assert f"{first} -> {removed_id}" in message, (
        "the rejection must name the offending (task, dep) pair"
    )
    pairs = excinfo.value.pairs
    assert (first, removed_id) in pairs
    assert {pair[1] for pair in pairs} == {removed_id}, (
        "every dangling edge must blame the removed id -- and nothing else"
    )
    assert {pair[0] for pair in pairs} == set(dependents)

    # A rejected list is not persisted.
    assert not (case_dir / "plans" / PLAN_DIRNAME / "tasks.json").exists()


def test_e2_removed_id_without_children_is_rejected(tmp_path):
    """A removed id that left no child behind is still a dangling edge.

    The prefix resolver answers a dependency that names a missing
    *parent* by the parent's breakdown children -- that is the fix the
    2026-12-10 accident needed, and it is also the rule that could
    have relaxed the guard it now sits next to.  An id that was
    deleted outright and left no children behind has nothing to answer
    with, so the guard has to say so, naming the edge.

    The 2026-11-26 shape is the reference: the breakdown child
    ``34-2`` was removed, its sibling ``34-1`` stayed, and the rows
    that used to name ``34`` went on naming the parent and both
    children.  The vendored product has no ``34-2`` row -- its own
    split parent is ``15`` -- so the shape is modelled on the
    fixture's ``34``, exactly the way the integration negative control
    models it.

    The product carries the same shape on its own: ``15-4`` is one of
    the four children ``15`` was split into, twelve downstream rows
    name it, its three siblings survive, and the parent reference
    (``-> 15``) still resolves to them.  Only the reference to the
    child that is gone is wrong -- so both instances are asked here.

    Everything else about the list is the product's, and the list is
    replayed through the **real** pipeline before the guard is asked:
    the defect has to survive the refiner's own post-processing for
    the refusal to mean anything.
    """
    incident_base = _split_parent_into(
        _projected_product(_product()),
        INCIDENT_SPLIT_PARENT,
        (INCIDENT_SURVIVING_SIBLING, INCIDENT_REMOVED_CHILD),
    )
    _assert_removed_child_dangles(
        incident_base,
        INCIDENT_REMOVED_CHILD,
        tmp_path / "incident",
    )

    product_base = _projected_product(_product())
    _assert_removed_child_dangles(
        product_base,
        PRODUCT_REMOVED_CHILD,
        tmp_path / "product",
    )


def test_e3_injected_cycle_is_rejected(tmp_path):
    """A cycle injected into the product is still a cycle.

    The resolver reads every dependency edge, so it could launder a
    cycle the way it launders a parent reference.  It does not: the
    guard still finds the injected cycle and rejects the list.

    The product's own two-node cycle is cut out first -- that is the
    projection ``_projected_product`` performs -- so the members the
    guard reports belong to the injected cycle alone.  Otherwise this
    case would pass on a cycle that was already there and would prove
    nothing about the edge it injected.
    """
    base = _projected_product(_product())
    snapshot = copy.deepcopy(base)

    # The projection did its job: what is left of the product is a
    # clean list, so the cycle below can only be the injected one.
    assert find_cycle_groups(_subtasks(base)) == []
    assert find_dangling_references(_subtasks(base)) == []

    variant = make_variant(base, [("inject_cycle", "18", "23")])

    # The harness copies before it mutates: the fixture is untouched.
    assert base == snapshot, "deriving a variant must not edit the fixture"

    by_id = {str(row["id"]): row for row in variant}
    assert "23" in _depends_on(by_id["18"]), "the injected edge must be there"
    assert "18" in _depends_on(by_id["23"]), "the injected edge must be there"

    root = tmp_path / "proj"

    # The control: the very same list without the injected edge is
    # accepted, so the refusal below can only be about the injection.
    control = _task_manager(root, tmp_path / "control")
    control.set_tasks([dict(row) for row in base])
    assert len(control.tasks) == len(base)

    # The real pipeline does not launder the cycle.
    replayed = _replay(variant, root)
    assert len(replayed) == len(variant)
    assert find_dangling_references(_subtasks(replayed)) == []
    assert find_cycle_groups(_subtasks(replayed)), (
        "the injected cycle must survive the replay"
    )

    manager = _task_manager(root, tmp_path)
    with pytest.raises(CycleInTaskGraph) as excinfo:
        manager.set_tasks([dict(row) for row in replayed])

    members = set(excinfo.value.members)
    assert {"18", "23"} <= members, "the injected cycle must be reported"
    assert not members & set(CYCLE_MEMBERS), (
        "the only cycle in the picture must be the injected one"
    )
    message = str(excinfo.value)
    assert "18" in message and "23" in message

    # A rejected list is not persisted.
    assert not (tmp_path / "plans" / PLAN_DIRNAME / "tasks.json").exists()


# ---------------------------------------------------------------------------
# E6 — the recorded patch, replayed on the pre-fold list
# ---------------------------------------------------------------------------


def _recorded_patch() -> Dict[str, Any]:
    """The serialization plan the incident's round recorded.

    It travels with the product: ``provenance.json`` keeps the plan the
    audit decided on that round, so the round can be replayed instead of
    being re-derived from a directory that no longer exists.

    A provenance that carries no plan at all yields an empty patch
    instead of a ``KeyError``: the guard that reads the patch is the
    thing that has to say the incident was not reproduced, so the path
    into it must not fail first.
    """
    recorded = load_provenance().get("serialized_patch")
    if not isinstance(recorded, Mapping):
        return {}
    return dict(recorded)


#: What a guard failure says.  The words are the specification's: a
#: patch that no longer carries the incident's edges is not a broken
#: replay, it is a replay of something that never happened, and the
#: failure has to say which of the two it is.
INCIDENT_NOT_REPRODUCED = "折叠现场未被复现"


def _assert_archived_patch_carries_the_incident_edges(patch: Any) -> None:
    """The archived patch must still carry the incident's own edges.

    The fold is the incident's replay only if the archived patch still
    names the eleven edges the incident recorded.  A patch that lost
    one of them -- or that carries an extra edge to the removed parent
    -- is a different round's plan, and folding it would say nothing
    about the 2026-12-10 product while looking as though it said
    something.

    So the guard reads the patch's **own** edges -- never the
    provenance's derived views of the round -- and requires that the
    edges naming the removed parent are exactly the eleven the
    incident recorded: none missing, none extra.  The expected set is
    the one this module already pins
    (:data:`EXPECTED_DIRECT_DEPENDENTS`), so nothing new is written
    into the test.

    The guard only reads: it never writes the patch, never touches the
    task list, and never folds anything.  A patch that is missing,
    empty, or not shaped like a patch at all fails the same way --
    never with a ``KeyError``, and never by skipping the check.
    """
    expected = {(task_id, PARENT_ID) for task_id in EXPECTED_DIRECT_DEPENDENTS}

    if not isinstance(patch, Mapping) or not patch:
        raise AssertionError(
            f"{INCIDENT_NOT_REPRODUCED}: the archived patch is missing, "
            f"empty, or not a patch at all ({patch!r}); there is no "
            "incident here to replay"
        )

    edges: Set[Tuple[str, str]] = set()
    for task_id, deps in patch.items():
        if not isinstance(deps, (list, tuple)):
            raise AssertionError(
                f"{INCIDENT_NOT_REPRODUCED}: the archived patch's entry "
                f"for {task_id!r} is not a dependency list ({deps!r}); "
                "the archived patch is not the shape the incident recorded"
            )
        for dep in deps:
            if dep == PARENT_ID:
                edges.add((str(task_id), PARENT_ID))

    missing = sorted(expected - edges)
    extra = sorted(edges - expected)
    assert not missing and not extra, (
        f"{INCIDENT_NOT_REPRODUCED}: the archived patch does not carry the "
        f"incident's edges -- missing {missing}, unexpected {extra}; the "
        f"edges naming {PARENT_ID} have to be exactly {sorted(expected)}"
    )


def _recorded_stale_edges() -> List[Tuple[str, str]]:
    """The edges the incident recorded, as ``(task, dependency)`` pairs."""
    return [
        (str(task_id), str(dep_id))
        for task_id, dep_id in load_provenance()["dangling_edges"]
    ]


def _pre_fold_list(product: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The product with the recorded edges taken back out.

    The archived patch is folded onto *this* list: it names the edge
    ``18 -> 15``, so the list the fold runs on must not carry that edge
    yet, or the fold would have nothing to restore.  Which rows are
    touched is read off the provenance, not written into the test: the
    plan that produced the product is gone, and the provenance is what
    it left behind.
    """
    direct = [str(task_id) for task_id in load_provenance()["direct_dependents"]]
    return make_variant(
        product,
        [("drop_dep", task_id, PARENT_ID) for task_id in direct],
    )


def _by_id(rows: Iterable[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """The rows of a list, keyed by id."""
    return {str(row["id"]): row for row in rows}


def _added_edges(
    before: Iterable[Dict[str, Any]],
    after: Iterable[Dict[str, Any]],
) -> Set[Tuple[str, str]]:
    """The dependency edges ``after`` carries but ``before`` did not."""
    before_deps = {str(row["id"]): set(_depends_on(row)) for row in before}
    added: Set[Tuple[str, str]] = set()
    for row in after:
        task_id = str(row["id"])
        for dep in _depends_on(row):
            if dep not in before_deps.get(task_id, set()):
                added.add((task_id, dep))
    return added


def _dependency_map(rows: Iterable[Dict[str, Any]]) -> Dict[str, List[str]]:
    """The dependency list of every row, keyed by id."""
    return {str(row["id"]): _depends_on(row) for row in rows}


def test_e6_recorded_serialized_patch_is_folded_once(tmp_path):
    """The recorded patch is folded once, and it restores what it names.

    Five statements, each of them about the **real** pipeline:

    * **the archived patch is the incident's** — before anything is
      folded onto anything, the patch's own edges have to name the
      removed parent exactly eleven times.  A patch that lost one of
      them, or that carries an extra one, is refused with the
      mandated prompt: the fold would then replay a round that never
      happened, and would look all the same like a replay;
    * **before** — the eleven edges the incident recorded are missing
      from the list the round starts from, and a round *without* the
      archived patch leaves them missing: the patch is what puts them
      back, not something else in the pipeline;
    * **after** — every one of them is in the list the round returns,
      and each exactly once;
    * **once** — the edges the fold added are exactly the recorded
      ones.  The round's own plan (the one the control round folds) is
      not folded alongside the archived one, so the archived plan never
      becomes a second graph; and folding the patch a second time
      changes nothing, so the fold is one write and not an accumulating
      one;
    * **the rest is untouched** — the override moved the dependency
      lists and nothing else: every other field of every row is the
      one the real audit's round produced.
    """
    patch = _recorded_patch()

    # -- before the fold: the archived patch is the incident's ---------
    # The patch's OWN edges have to name the removed parent exactly
    # eleven times, for the eleven rows the incident recorded.  Without
    # this the fold below would prove nothing: a patch that lost
    # ``18 -> 15`` would still be folded, and the round would still
    # fail -- but it would fail as "the edge is missing", not as "the
    # incident was not reproduced".
    _assert_archived_patch_carries_the_incident_edges(patch)

    recorded = _recorded_stale_edges()
    direct = [str(task_id) for task_id in load_provenance()["direct_dependents"]]

    product = _product()
    pre = _pre_fold_list(product)
    pre_by_id = _by_id(pre)

    # The provenance's two views of the same round agree: the edges it
    # recorded as stale are the ones the eleven downstream rows carry.
    assert {task_id for task_id, _ in recorded} == set(EXPECTED_DIRECT_DEPENDENTS)
    assert {task_id for task_id, _ in recorded} <= set(direct)
    for _, dep_id in recorded:
        assert dep_id == PARENT_ID

    # -- before: the recorded edges are missing -------------------------
    for task_id, dep_id in recorded:
        assert dep_id not in _depends_on(pre_by_id[task_id]), (
            f"{task_id} must not name {dep_id} before the fold"
        )

    root = tmp_path / "proj"
    precreate_declared_files(root, product)

    # The control: the same list, the same round, without the archived
    # patch.  Without it, the edges below could have been restored by
    # anything else in the pipeline.
    control = _replay(pre, root)
    control_by_id = _by_id(control)
    for task_id, dep_id in recorded:
        assert dep_id not in _depends_on(control_by_id[task_id]), (
            f"the round's own plan must not restore {task_id} -> {dep_id}"
        )

    # -- after: the recorded edges are back -----------------------------
    result = replay_refine(
        pre,
        project_dir=root,
        necessity_patch={"serialized": patch},
    )
    result_by_id = _by_id(result)
    for task_id, dep_id in recorded:
        assert _depends_on(result_by_id[task_id]).count(dep_id) == 1, (
            f"{task_id} -> {dep_id} must be in the list exactly once"
        )

    # -- once: the fold added exactly the recorded edges ----------------
    added = _added_edges(pre, result)
    assert added == set(recorded)

    # The round's own plan is not empty -- otherwise the assertion
    # below would hold for the wrong reason -- and none of it is folded
    # alongside the archived plan.
    control_added = _added_edges(pre, control)
    assert control_added
    assert not (control_added & added)

    # Folding the patch again changes nothing: the fold is a single
    # write, not one that accumulates.
    folded_again = replay_refine(
        result,
        project_dir=root,
        necessity_patch={"serialized": patch},
    )
    assert _dependency_map(folded_again) == _dependency_map(result)

    # -- the rest is untouched -------------------------------------------
    for task_id, row in result_by_id.items():
        assert {k: v for k, v in row.items() if k != "depends_on"} == {
            k: v for k, v in control_by_id[task_id].items() if k != "depends_on"
        }, task_id


def test_e6_every_task_matches_the_fixture(tmp_path):
    """After the fold, every task's dependencies are the fixture's.

    The fixture is the acceptance baseline: the candidate list the plan
    ended up with.  The replay starts from the product with the recorded
    edges removed and folds the archived patch back onto it, so the list
    that comes out has to be the product's -- task for task, dependency
    for dependency, and the same graph.
    """
    patch = _recorded_patch()

    # The archived patch has to be the incident's before it is folded
    # onto anything: the fold below restores what the patch names, so a
    # patch that no longer names the incident's edges restores nothing
    # and proves nothing.
    _assert_archived_patch_carries_the_incident_edges(patch)

    product = _product()
    pre = _pre_fold_list(product)

    root = tmp_path / "proj"
    precreate_declared_files(root, product)

    result = replay_refine(
        pre,
        project_dir=root,
        necessity_patch={"serialized": patch},
    )

    product_by_id = _by_id(product)
    result_by_id = _by_id(result)

    assert len(result) == len(product) == PRODUCT_ROWS
    assert set(result_by_id) == set(product_by_id)

    for task_id, row in product_by_id.items():
        assert set(_depends_on(result_by_id[task_id])) == set(_depends_on(row)), (
            f"{task_id}'s dependencies must be the fixture's"
        )
        assert _depends_on(result_by_id[task_id]) == _depends_on(row), (
            f"{task_id}'s dependencies must be the fixture's, one by one"
        )

    # The graph is the fixture's graph -- the same cycles, so the same
    # rows wait for each other.
    assert find_cycle_groups(_subtasks(result)) == find_cycle_groups(
        _subtasks(product)
    )


def test_e6_the_guard_refuses_a_patch_without_the_incident_edges(monkeypatch):
    """The pre-fold guard has teeth.

    The guard is what makes the fold mean anything: it requires the
    archived patch to carry the incident's own eleven edges.  A patch
    that lost one of them -- or that carries an extra edge to the
    removed parent -- is not the incident's patch, and folding it would
    replay a different round while looking like a replay.

    The refusal has to say so in the mandated words, because that is
    the difference between "the replay broke" and "the incident was
    not reproduced".
    """
    # The archived patch itself passes the guard.
    _assert_archived_patch_carries_the_incident_edges(_recorded_patch())

    # A patch that lost the incident's ``18 -> 15`` edge is refused.
    without = copy.deepcopy(_recorded_patch())
    without[DOWNSTREAM_ID] = [
        dep for dep in without[DOWNSTREAM_ID] if dep != PARENT_ID
    ]
    with pytest.raises(AssertionError, match=INCIDENT_NOT_REPRODUCED):
        _assert_archived_patch_carries_the_incident_edges(without)

    # A patch that carries an extra edge to the removed parent is
    # refused too: the eleven edges are the incident's, and an
    # eleventh-and-a-half is somebody else's round.
    extra = copy.deepcopy(_recorded_patch())
    extra["19"] = list(extra["19"]) + [PARENT_ID]
    with pytest.raises(AssertionError, match=INCIDENT_NOT_REPRODUCED):
        _assert_archived_patch_carries_the_incident_edges(extra)

    # A patch that is not a patch at all is refused the same way --
    # never with a KeyError, and never by skipping the guard.
    with pytest.raises(AssertionError, match=INCIDENT_NOT_REPRODUCED):
        _assert_archived_patch_carries_the_incident_edges({})
    with pytest.raises(AssertionError, match=INCIDENT_NOT_REPRODUCED):
        _assert_archived_patch_carries_the_incident_edges(None)

    # A provenance that carries no plan at all is refused the same way
    # too: the way into the guard must not fail first with a
    # ``KeyError``, or the mandated prompt would never be reached.
    original = load_provenance

    def _without_a_plan(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        return {
            key: value
            for key, value in original(*args, **kwargs).items()
            if key != "serialized_patch"
        }

    monkeypatch.setattr(sys.modules[__name__], "load_provenance", _without_a_plan)
    assert _recorded_patch() == {}
    with pytest.raises(AssertionError, match=INCIDENT_NOT_REPRODUCED):
        _assert_archived_patch_carries_the_incident_edges(_recorded_patch())
