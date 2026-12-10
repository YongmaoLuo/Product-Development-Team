"""The prefix resolver must not turn a real dangling edge into a pass.

What this pins
--------------
``framework.task_graph.resolve`` knows that a dependency naming a
removed *parent* may be answered by the parent's breakdown children:
``18 -> 15`` is satisfied by ``15-1..15-4``.  That rule is the fix the
2026-12-10 accident needed -- and it is also the rule that could have
relaxed the guard it now sits next to.  A resolver that answers
"resolved" too eagerly accepts a plan whose downstream row points at a
task that was deleted outright: the 2026-11-26 shape, where the
breakdown child ``34-2`` was removed and nothing took over its work.

So the two shapes are put side by side here, on the same vendored
product and against the same real guard
(``task_manager._ensure_acyclic`` -- the one ``TaskManager.set_tasks``
calls):

* **a child that was removed outright** -- the dependency names
  nothing at all, and the guard still rejects the list with a
  ``DanglingTaskDependency`` that names the offending edge;
* **a parent whose children are there** -- the dependency resolves to
  the children and the list is accepted;
* **a real cycle** -- the resolver does not launder it, and the guard
  still rejects the list with a ``CycleInTaskGraph``.

The vendored product
--------------------
``backend/tests/fixtures/refiner_15/refiner_15.json`` is the real
candidate list of the 2026-12-10 accident: 49 rows, task ``15`` split
into ``15-1..15-4``, and eleven downstream rows still naming the
removed parent ``15``.

It carries a **second** defect, which is not this file's subject: task
``5`` depends on task ``46`` and task ``46`` depends on task ``5`` -- a
genuine two-node cycle that is in the original product, not an
artefact of the vendoring.  The resolver is not what rejects it, and it
would mask the verdicts below, so every case in this file takes that
one back-edge out first (:func:`_without_unrelated_cycle`).  Each case
therefore differs from the fixture in exactly one documented way.

Every derivation goes through the vendored harness
(:func:`make_variant`), which copies before it mutates: the fixture a
case reads is never the fixture another case reads.
"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
for _import_root in (BACKEND_DIR, REPO_ROOT):
    if str(_import_root) not in sys.path:
        sys.path.insert(0, str(_import_root))

from framework.task_graph import DanglingTaskDependency  # noqa: E402
from task_manager import CycleInTaskGraph, TaskManager  # noqa: E402
from tests.fixtures.refiner_15.harness import load_fixture, make_variant  # noqa: E402

pytestmark = pytest.mark.integration

#: The two rows that form the vendored product's unrelated two-node
#: cycle.  It is a real cycle in the original product: task ``5`` names
#: task ``46`` and task ``46`` names task ``5``.
UNRELATED_CYCLE = ("5", "46")

#: The breakdown child the 2026-11-26 accident removed outright.  It
#: left no children behind, so nothing can stand in for it.
REMOVED_CHILD = "34-2"

#: The sibling that survived that removal.
SURVIVING_SIBLING = "34-1"

#: The row the fixture's own split parent came from.
SPLIT_PARENT = "34"

#: The parent the 2026-12-10 accident split, and the four children it
#: became.  The parent is not in the list; the children are.
SPLIT_PARENT_ID = "15"
SPLIT_CHILDREN = ("15-1", "15-2", "15-3", "15-4")


def _without_unrelated_cycle(base: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Return the candidate list with the product's unrelated cycle cut out.

    One back-edge -- ``5 -> 46`` -- is dropped.  It is the spurious
    half of the two-node cycle: task ``46`` was written to depend on
    task ``5``'s work, and the edge back the other way closes the loop.
    Dropping it leaves every row in place and every other edge intact;
    what it removes is a defect that has nothing to do with the
    parent/child question this file is about, and that would otherwise
    be the verdict a reader saw instead of the one under test.

    Args:
        base: The candidate list to derive from.

    Returns:
        A derived candidate list with the back-edge removed.
    """
    return make_variant(base, [("drop_dep", UNRELATED_CYCLE[0], UNRELATED_CYCLE[1])])


def _with_split_34(base: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Return the candidate list with task ``34`` split into two children.

    The 2026-11-26 accident removed a breakdown child outright --
    ``34-2`` -- while its sibling ``34-1`` stayed.  The vendored
    product has no ``34-2`` row (its own split parent is ``15``), so
    the shape is modelled on the fixture's ``34``: the row becomes two
    breakdown children, and the rows that used to name ``34`` go on
    naming the parent *and* both children.  That is the shape the
    fixture itself carries for ``15``, where eleven downstream rows
    name the removed parent and its four children alike.

    Args:
        base: The candidate list to derive from.

    Returns:
        A derived candidate list in which ``34`` was split.
    """
    split: List[Dict[str, Any]] = []
    for row in base:
        row = copy.deepcopy(dict(row))
        if row.get("id") == SPLIT_PARENT:
            for child in (SURVIVING_SIBLING, REMOVED_CHILD):
                child_row = copy.deepcopy(row)
                child_row["id"] = child
                child_row["title"] = f"{row.get('title', '')} ({child})"
                split.append(child_row)
            continue
        deps = list(row.get("depends_on") or [])
        if SPLIT_PARENT in deps:
            row["depends_on"] = deps + [SURVIVING_SIBLING, REMOVED_CHILD]
        split.append(row)
    return split


def _depends_on(row: Dict[str, Any]) -> List[str]:
    """The dependency list of a candidate row."""
    declared = row.get("depends_on")
    if not isinstance(declared, (list, tuple)):
        return []
    return [dep for dep in declared if isinstance(dep, str)]


def test_i4_removed_leaf_still_dangles(tmp_path: Path) -> None:
    """A child that was deleted outright is still a dangling edge.

    The resolver answers a dependency by looking for the breakdown
    children of the id it names.  ``34-2`` was deleted outright and
    left no children behind, so there is nothing to answer with -- and
    the guard has to say so, naming the edge, instead of waving the
    list through.

    The shape is checked before the verdict is asked for: the removed
    child is gone, its sibling is still there, the split parent is
    gone too, and the downstream rows still name the removed child.
    Without those four facts the rejection could have been caused by
    anything, and the control would be worth nothing.
    """
    base = load_fixture()
    snapshot = copy.deepcopy(base)

    variant = make_variant(
        _with_split_34(_without_unrelated_cycle(base)),
        [("remove", REMOVED_CHILD)],
    )

    # The harness copies before it mutates: the fixture is untouched.
    assert base == snapshot, "deriving a variant must not edit the fixture"

    ids = {row["id"] for row in variant}
    assert REMOVED_CHILD not in ids, "the removed child must be gone"
    assert SURVIVING_SIBLING in ids, "the sibling must have survived"
    assert SPLIT_PARENT not in ids, "the split parent must be gone too"

    dependents = [
        row["id"] for row in variant if REMOVED_CHILD in _depends_on(row)
    ]
    assert dependents, "the derived list must still name the removed child"

    manager = TaskManager(project_dir=tmp_path)
    with pytest.raises(DanglingTaskDependency) as excinfo:
        manager.set_tasks(copy.deepcopy(variant))

    message = str(excinfo.value)
    first = dependents[0]
    assert f"{first} -> {REMOVED_CHILD}" in message, (
        "the rejection must name the offending (task, dep) pair"
    )
    pairs = excinfo.value.pairs
    assert (first, REMOVED_CHILD) in pairs
    assert {pair[0] for pair in pairs} == set(dependents), (
        "every dangling edge must be one of the rows that named the "
        "removed child -- and no other row may be blamed"
    )
    assert {pair[1] for pair in pairs} == {REMOVED_CHILD}

    # A rejected list is not persisted.
    assert not (tmp_path / "tasks.json").exists()


def test_i5_removed_parent_with_children_is_accepted(tmp_path: Path) -> None:
    """A removed parent whose children are there is answered by the children.

    This is the other half of the pair :func:`test_i4_removed_leaf_still_dangles`
    belongs to.  Task ``15`` was split into ``15-1..15-4``; the parent
    is gone from the list and eleven downstream rows still name it.
    The rule says those edges resolve to the children -- so the list is
    accepted, and the edges are persisted unchanged.  Acceptance came
    from *resolving* the parent reference, not from rewriting it: the
    stale ``15`` is still on disk after the list is written.
    """
    base = load_fixture()
    snapshot = copy.deepcopy(base)

    # The vendored product's second defect, stated before it is cut out.
    base_by_id = {row["id"]: row for row in base}
    assert UNRELATED_CYCLE[1] in _depends_on(base_by_id[UNRELATED_CYCLE[0]])
    assert UNRELATED_CYCLE[0] in _depends_on(base_by_id[UNRELATED_CYCLE[1]])

    variant = make_variant(
        _without_unrelated_cycle(base),
        [("remove", SPLIT_PARENT_ID)],
    )

    assert base == snapshot, "deriving a variant must not edit the fixture"

    ids = {row["id"] for row in variant}
    assert SPLIT_PARENT_ID not in ids, "the split parent must be gone"
    for child in SPLIT_CHILDREN:
        assert child in ids, f"split child {child} must have survived"

    naming = [
        row["id"] for row in variant if SPLIT_PARENT_ID in _depends_on(row)
    ]
    assert len(naming) == 11, "eleven rows still name the removed parent"
    assert "18" in naming

    manager = TaskManager(project_dir=tmp_path)
    manager.set_tasks(copy.deepcopy(variant))  # must not raise

    persisted = json.loads((tmp_path / "tasks.json").read_text(encoding="utf-8"))
    rows = {row["id"]: row for row in persisted["tasks"]}
    assert len(persisted["tasks"]) == 49
    assert SPLIT_PARENT_ID in rows["18"]["depends_on"], (
        "the stale parent reference must be persisted as it was -- the "
        "list was accepted by resolving it, not by rewriting it"
    )
    for child in SPLIT_CHILDREN:
        assert child in rows["18"]["depends_on"]


def test_i6_cycle_is_still_rejected(tmp_path: Path) -> None:
    """A real cycle is still a cycle now that the resolver knows prefixes.

    The resolver reads every dependency edge, so it could launder a
    cycle the way it launders a parent reference.  It does not: the
    guard still finds the injected cycle and rejects the list.

    The fixture's own two-node cycle is cut out first, so the members
    the guard reports belong to the injected cycle alone -- otherwise
    this case would pass on a cycle that was already there and would
    prove nothing about the edge it injected.
    """
    base = load_fixture()
    snapshot = copy.deepcopy(base)

    variant = make_variant(
        _without_unrelated_cycle(base),
        [("inject_cycle", "18", "23")],
    )

    assert base == snapshot, "deriving a variant must not edit the fixture"

    by_id = {row["id"]: row for row in variant}
    assert "23" in _depends_on(by_id["18"]), "the injected edge must be there"
    assert "18" in _depends_on(by_id["23"]), "the injected edge must be there"

    manager = TaskManager(project_dir=tmp_path)
    with pytest.raises(CycleInTaskGraph) as excinfo:
        manager.set_tasks(copy.deepcopy(variant))

    members = set(excinfo.value.members)
    assert {"18", "23"} <= members, "the injected cycle must be reported"
    assert not members & set(UNRELATED_CYCLE), (
        "the only cycle in the picture must be the injected one"
    )
    message = str(excinfo.value)
    assert "18" in message and "23" in message

    # A rejected list is not persisted.
    assert not (tmp_path / "tasks.json").exists()
