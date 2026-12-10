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
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Tuple

import pytest

#: ``backend/`` — the directory the backend modules are imported from
#: and the root of the importable ``tests`` package.
BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from framework.task_graph import (  # noqa: E402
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
