"""The audit's serialization patch is folded once, onto this round's entries.

Why this file exists
--------------------
The refiner's step 0 finds two tasks that write the same bytes and
serializes them: the later one has to wait for the earlier one.  The
model never sees that decision — the reply it sends replaces the task
list, and the reply carries the dependencies the model was shown, which
are not necessarily the serialized ones.  So the edge has to be put
back, on the final list, once.

The repair that used to do it walked the whole table and spread a
parent's wait over its children ("a task that was split into children
has no id of its own any more; its children inherit the wait").  That
is a **second** copy of the dependency graph, written by the refiner:
the one prefix-aware resolver (:func:`framework.task_graph.resolve`)
already reads ``18 -> 15`` as "decided by ``15-1``/``15-2``", so
spreading the edge by hand made two writers of one graph, and a plan
nobody can audit.  The fold here writes only the edge the audit
decided, only on the rows this round produced, and never on a child.

What is pinned here:

* the fold writes the ids the round returned, and nothing else — a row
  the round did not touch keeps the dependencies the audit gave it
  before the model was asked;
* a parent's patch never lands on its children;
* an empty patch is the identity: the list comes back as it went in;
* a row that is written is deep-copied first: the caller's own dicts
  are never written to.

The other half of the contract — the children of a split inheriting the
dependencies of the task they were split out of — lives in
``backend/tests/test_refiner_split_inheritance.py``.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List, Set

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from refiner import TaskRefiner  # noqa: E402


pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _fold(
    tasks: List[Dict[str, Any]],
    necessity: Dict[str, Any],
    folded_ids: Set[str],
) -> List[Dict[str, Any]]:
    """Run the fold the way ``refine()`` runs it.

    Called on the class, so the contract is pinned as the interface
    contract states it: ``_fold_serialization(tasks, necessity,
    folded_ids)`` — three arguments, no ``self``, a list back.
    """
    return TaskRefiner._fold_serialization(tasks, necessity, folded_ids)


def _by_id(tasks: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    return {task["id"]: task for task in tasks}


# ---------------------------------------------------------------------------
# The fold touches this round's entries and nothing else
# ---------------------------------------------------------------------------


def test_fold_only_touches_returned_ids():
    """Only the ids the round returned are written.

    ``18`` came back this round, so the edge the audit decided is put
    back on it.  ``46`` did not, so it is not written at all — even
    though the audit has a patch for it too.
    """
    necessity = {"serialized": {"18": ["15"], "46": ["1"]}}
    tasks = [
        {"id": "18", "depends_on": ["15-1", "15-2", "15-3", "15-4", "15"]},
        {"id": "46", "depends_on": []},
    ]

    folded = _fold(tasks, necessity, {"18"})

    by_id = _by_id(folded)
    # 18 keeps 15 and the four children: the union, without duplicates.
    assert by_id["18"]["depends_on"] == ["15-1", "15-2", "15-3", "15-4", "15"]
    # 46 is not among the returned ids: it is not written at all.
    assert by_id["46"] == {"id": "46", "depends_on": []}

    # The caller's own rows are untouched.
    assert tasks[0]["depends_on"] == ["15-1", "15-2", "15-3", "15-4", "15"]
    assert tasks[1]["depends_on"] == []


def test_fold_restores_the_audit_edge_on_a_returned_row():
    """A returned row that lost the edge gets it back.

    The model wrote the row without the dependency the audit decided,
    and the collision is not resolved by the model's reply — the two
    tasks would write the same bytes at the same time.
    """
    necessity = {"serialized": {"2": ["1"]}}
    tasks = [
        {"id": "1", "depends_on": []},
        {"id": "2", "depends_on": []},
    ]

    folded = _fold(tasks, necessity, {"2"})

    by_id = _by_id(folded)
    assert by_id["2"]["depends_on"] == ["1"]
    # The row that was not returned keeps the dependencies it had.
    assert by_id["1"]["depends_on"] == []


def test_fold_writes_a_copy_and_not_the_callers_row():
    """A row that is written is deep-copied first."""
    necessity = {"serialized": {"2": ["1"]}}
    row = {"id": "2", "depends_on": []}
    tasks = [row]

    folded = _fold(tasks, necessity, {"2"})

    assert row["depends_on"] == []
    assert folded[0] is not row
    assert folded[0]["depends_on"] == ["1"]


# ---------------------------------------------------------------------------
# The fold never becomes a second graph
# ---------------------------------------------------------------------------


def test_fold_does_not_propagate_parent_patch():
    """A parent's patch never lands on its children.

    ``15`` was split, so the children carry the work and the wait that
    went with it — but that is the inheritance's business, read by the
    one prefix-aware resolver.  The fold writes the edge the audit
    decided for one id, and one id only.
    """
    necessity = {"serialized": {"15": ["9"]}}
    tasks = [
        {"id": "15-1", "depends_on": []},
        {"id": "15-2", "depends_on": []},
    ]

    folded = _fold(tasks, necessity, {"15-1", "15-2"})

    for task in folded:
        assert "9" not in (task.get("depends_on") or []), task


def test_fold_does_not_propagate_a_parent_patch_to_an_unreturned_child():
    """The parent is gone from the list; its patch goes nowhere."""
    necessity = {"serialized": {"15": ["9"]}}
    tasks = [{"id": "15-1", "depends_on": []}]

    folded = _fold(tasks, necessity, {"15"})

    assert folded == [{"id": "15-1", "depends_on": []}]


# ---------------------------------------------------------------------------
# Nothing to fold
# ---------------------------------------------------------------------------


def test_empty_patch_is_identity():
    """No patch at all: the list comes back as it went in."""
    tasks = [{"id": "18", "depends_on": ["15"]}]

    assert _fold(tasks, {"serialized": {}}, {"18"}) is tasks
    assert _fold(tasks, {}, {"18"}) is tasks


def test_a_patch_that_matches_nothing_is_the_identity():
    """A patch for rows that are not in the list writes nothing."""
    tasks = [{"id": "18", "depends_on": []}]

    assert _fold(tasks, {"serialized": {"46": ["1"]}}, {"46"}) is tasks
