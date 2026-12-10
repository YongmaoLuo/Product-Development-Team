"""Cycle detection runs on the *resolved* edge set.

Why this file exists
--------------------
The dangling verdict was handed over to the resolver (task 2), but the
cycle side still built its graph from the *literal* ids: ``find_self_loops``
asked "is my own id in my own ``depends_on``?" and ``find_cycle_groups``
asked "is my dependency id in the table?".  Both read an edge that the
resolver had already re-interpreted, and both came out wrong when a
parent id was involved.

The 2026-12-10 shape is the parent reference.  Task ``15`` was split into
``15-1..15-4`` and the parent row was removed, so ``18 -> 15`` now names
the children.  Two consequences the literal graph could not see:

* a child that names its own parent is a **self-loop** once the parent
  resolves to that child (``15-1 -> 15`` resolves to ``15-1 -> 15-1``);
* ``15-1 -> 18`` and ``18 -> 15`` (which resolves to ``15-1`` and
  ``15-2``) form a **two-node cycle** that the literal edges ``15-1 ->
  18`` and ``18 -> 15`` did not show, because ``15`` was in neither table.

So the graph is built from the resolved edges — the ids that actually
decide a dependency — and the literal self-dependency is still reported:
a task that names itself is a cycle whatever else the resolver says.

Two rules keep the gate honest while the edges are re-read:

* a **dangling** dependency contributes no edge.  It is
  :func:`find_dangling_references`' verdict, reported first; letting it
  into the graph would re-create the 2026-09-21 bug, where one missing id
  turned a whole downstream cone into a "cycle".
* a **superseded, inert** row decides nothing, so it blocks nothing and
  contributes no edge either.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from framework.task_graph import (  # noqa: E402
    find_cycle_groups,
    find_dangling_references,
    find_self_loops,
)
from task import SubTask  # noqa: E402

pytestmark = pytest.mark.unit


def _task(task_id: str, depends_on=(), status: str = "pending") -> SubTask:
    """A minimal task row.

    The cycle side only ever reads ``id``, ``depends_on`` and ``status``
    off a task, so the rows carry nothing else.
    """
    return SubTask(
        id=task_id,
        title=task_id,
        description="",
        test_command="echo noop",
        files_to_modify=["__NO_FILE_CHANGES__"],
        status=status,
        depends_on=list(depends_on),
    )


# ---------------------------------------------------------------------------
# The parent reference
# ---------------------------------------------------------------------------


def test_parent_ref_creates_detectable_self_loop():
    """A child that names its own parent is a self-loop once resolved.

    ``15`` was split into a single child ``15-1``, and ``15-1`` still
    names the parent.  The parent resolves to its only child, so the
    resolved edge is ``15-1 -> 15-1`` — the task waits for itself.

    The literal edge (``15-1`` naming ``15``) is not a self-loop: the
    literal question "is my id in my own ``depends_on``?" answers no,
    because the id in ``depends_on`` is ``15`` and the id of the task is
    ``15-1``.
    """
    tasks = [_task("15-1", depends_on=["15"])]

    assert find_self_loops(tasks) == ["15-1"]
    assert find_cycle_groups(tasks) == [["15-1"]]


def test_two_node_cycle_through_parent_ref():
    """``15-1 -> 18 -> 15`` is a cycle once ``15`` resolves to its children.

    ``18`` names the removed parent ``15``, which resolves to ``15-1`` and
    ``15-2``; so ``18`` waits for ``15-1``, and ``15-1`` waits for ``18``.

    ``15-2`` is *downstream* of that cycle — it waits for ``18`` and
    nothing waits for it — so it is blocked, not cyclic, and must not be
    named.  Conflating the two is the 2026-09-21 bug this module exists to
    prevent.
    """
    tasks = [
        _task("15-1", depends_on=["18"]),
        _task("15-2", depends_on=[]),
        _task("18", depends_on=["15"]),
    ]

    groups = find_cycle_groups(tasks)

    assert groups == [["15-1", "18"]]
    # The same fact, read as sets: the group holds exactly these two ids.
    assert {frozenset(group) for group in groups} == {frozenset({"15-1", "18"})}
    # The downstream task is blocked, not cyclic.
    assert "15-2" not in {tid for group in groups for tid in group}


def test_literal_self_loop_still_reported():
    """A task that names itself is a cycle, resolver or not.

    ``7`` depends on ``7``.  The resolver resolves ``7`` to ``7`` — the id
    exists and was not superseded — so the resolved edge is ``7 -> 7`` and
    the literal and the resolved reading agree.
    """
    tasks = [_task("7", depends_on=["7"])]

    assert find_self_loops(tasks) == ["7"]
    assert find_cycle_groups(tasks) == [["7"]]


# ---------------------------------------------------------------------------
# The edges that must NOT enter the graph
# ---------------------------------------------------------------------------


def test_dangling_dependency_contributes_no_edge():
    """A missing id is a dangling reference, never a cycle.

    ``x -> 34-2`` where ``34-2`` exists nowhere and left no children: the
    resolver calls it dangling, the edge is skipped, and the cycle scan
    finds nothing.  ``find_dangling_references`` reports it — the two
    questions stay separate.
    """
    tasks = [_task("x", depends_on=["34-2"])]

    assert find_dangling_references(tasks) == [("x", "34-2")]
    assert find_cycle_groups(tasks) == []
    assert find_self_loops(tasks) == []


def test_inert_superseded_row_contributes_no_edge():
    """A superseded row with no children blocks nothing, so it edges nothing.

    The row was split and nothing took over its work: it is inert.  An
    inert row must not close a cycle either — it decides nobody.
    """
    tasks = [
        _task("34-2", status="superseded"),
        _task("x", depends_on=["34-2"]),
    ]

    assert find_dangling_references(tasks) == []
    assert find_cycle_groups(tasks) == []
    assert find_self_loops(tasks) == []


def test_existing_parent_is_not_expanded_to_its_children():
    """A parent row that still exists decides itself — no self-loop.

    ``15`` is present *and* has a child, so ``15-1 -> 15`` resolves to
    ``15-1 -> 15``: the parent decides, not its child.  Expanding here
    would invent a self-loop that does not exist (rule R1 of the resolver's
    truth table).
    """
    tasks = [
        _task("15"),
        _task("15-1", depends_on=["15"]),
    ]

    assert find_self_loops(tasks) == []
    assert find_cycle_groups(tasks) == []


def test_cycle_groups_name_only_ids_that_still_exist():
    """Every named id is a row in the table.

    A group is a set of task ids; an id that is not in the table cannot
    be named, so the group can never mention a removed parent.
    """
    tasks = [
        _task("15-1", depends_on=["18"]),
        _task("15-2", depends_on=[]),
        _task("18", depends_on=["15"]),
    ]

    present = {task.id for task in tasks}
    for group in find_cycle_groups(tasks):
        assert set(group) <= present
