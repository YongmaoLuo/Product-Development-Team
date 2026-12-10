"""The dangling verdict is a *resolution*, not a string comparison.

Why this file exists
--------------------
On 2026-12-10 task ``15`` was split into ``15-1..15-4`` and the
downstream reference to ``15`` was reported as dangling, because
``framework/task_graph.py`` compared ids literally (``dep not in ids``).
The refiner had already removed the parent row, so the literal check
found nothing for ``15`` and called the edge missing — a healthy plan
declared corrupt.

But not every stale reference is the same thing:

* ``18 -> 15`` where ``15-1..15-4`` are in the table — the parent was
  *split*, the children took over its work, so the edge resolves and is
  **not** dangling;
* ``x -> 34-2`` where ``34-2`` exists nowhere and left no children —
  ``34-2`` was *removed*, nothing can stand in for it, so the edge
  **is** dangling;
* ``x -> 34-2`` where a ``34-2`` row exists and is ``superseded`` but
  left no children — an inert pointer: it blocks nothing, so it is
  **not** dangling either (the same rule as R6 in
  ``test_task_graph_resolve.py``).

The three cases are one rule read three ways, and the rule lives in one
place: :func:`framework.task_graph.resolve`.  This file pins the
validator side to that rule — the verdict comes from the resolver, not
from a second, literal copy of it.

The three shapes below are the 2026-12-10 shape (``15`` split into
``15-1..15-4``) and the 2026-11-26 shape (``34-2`` removed outright).
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from framework.task_graph import (  # noqa: E402
    DanglingTaskDependency,
    find_dangling_references,
)

pytestmark = pytest.mark.unit


def _task(task_id: str, depends_on=(), status: str = "pending"):
    """A minimal task row.

    The dangling verdict only ever reads ``id``, ``depends_on`` and
    ``status`` off a task, so the rows carry nothing else.
    """
    from task import SubTask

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
# The three shapes
# ---------------------------------------------------------------------------


def test_parent_ref_resolves_to_children():
    """A parent that was split is not dangling — its children took over.

    This is the 2026-12-10 shape: ``15`` was split into ``15-1..15-4``
    and ``18`` still names the old parent alongside the children.  The
    literal check called ``18 -> 15`` missing, because the parent row is
    gone from the table; the resolver calls it resolved, because
    ``15-1..15-4`` decide it.
    """
    tasks = [
        _task("9"),
        _task("15-1"),
        _task("15-2"),
        _task("15-3"),
        _task("15-4"),
        _task(
            "18",
            depends_on=["9", "15-1", "15-2", "15-3", "15-4", "15"],
        ),
    ]
    assert find_dangling_references(tasks) == []


def test_truly_missing_is_still_reported():
    """An id that exists nowhere and left no children is still dangling.

    This is the 2026-11-26 shape: ``34-2`` was removed outright.  The
    prefix rule must not turn every stale reference into a resolved one
    — that would turn the guard off.
    """
    tasks = [_task("x", depends_on=["34-2"])]
    assert find_dangling_references(tasks) == [("x", "34-2")]


def test_superseded_without_children_is_not_reported():
    """A superseded row with no children is inert, not dangling.

    ``superseded`` says the work was handed to breakdown children.  When
    there are none, the row blocks nothing — reporting it as a dangling
    reference would call a healthy plan corrupt.  Same rule as R6.
    """
    tasks = [
        _task("34-2", status="superseded"),
        _task("x", depends_on=["34-2"]),
    ]
    assert find_dangling_references(tasks) == []


def test_self_loop_is_not_a_dangling_reference():
    """A self-loop is not this function's verdict — ``find_self_loops`` owns it.

    ``x`` names itself, so the id *does* exist: the resolver resolves it
    to itself and the reference is not missing.  The self-dependency is
    a cycle, and the cycle side of the module answers for it.
    """
    from framework.task_graph import find_self_loops

    tasks = [_task("x", depends_on=["x"])]
    assert find_dangling_references(tasks) == []
    assert find_self_loops(tasks) == ["x"]


# ---------------------------------------------------------------------------
# The preview truncation is not this function's to change
# ---------------------------------------------------------------------------


def test_dangling_exception_preview_still_stops_at_five_pairs():
    """The error message still names five pairs and then counts the rest.

    The resolver changed *which* pairs are reported, not how many the
    message shows: an operator reading the error must still see the
    first five and a count of the remainder.
    """
    pairs = [(f"t{i}", "gone") for i in range(7)]
    message = str(DanglingTaskDependency(pairs))

    for i in range(5):
        assert f"t{i} -> gone" in message
    assert "t5 -> gone" not in message
    assert "+2 more" in message
