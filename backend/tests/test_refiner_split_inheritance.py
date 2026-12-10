"""A split child inherits the dependencies of the task it was split out of.

Why this file exists
--------------------
The refiner splits a task into children (``15`` -> ``15-1``/``15-2``).  The
parent row is gone afterwards, and the children are new rows the model
wrote — so they arrive with whatever the model gave them, which is usually
nothing.  The parent's own dependencies (the work that has to happen first)
are then lost: the children start running before the work they were split
out of has been done, and the plan's ordering is quietly broken.

Downstream tasks are a different case and are **not** touched here: a task
that waits for the parent keeps naming the parent, because the one
prefix-aware resolver reads ``18 -> 15`` as "decided by ``15-1``/``15-2``".
That is the other half of the contract (arch decision 1: dependencies are
parsed, never rewritten) and it lives in
``backend/tests/test_refiner_mutate_identity.py``.

What is pinned here:

* the children of a split carry the union of the parent's dependencies and
  their own — the parent's first, the child's own after, without
  duplicates;
* a child that already existed before the refinement is not a child of the
  split, so it inherits nothing;
* an id whose suffix is not a number (``15-a``) is not a split child, so it
  inherits nothing;
* a parent that survived the refinement did not get split, so its
  dependencies are not handed to anything;
* the inheritance is written in place, on the candidate list the refiner
  is about to return.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import MagicMock

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from refiner import TaskRefiner  # noqa: E402


pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _refiner(logger: Any = None) -> TaskRefiner:
    return TaskRefiner(coding_tool=MagicMock(), logger=logger)


def _inherit(old: List[Dict[str, Any]], new: List[Dict[str, Any]]) -> None:
    """Run the inheritance the way ``_finalize_candidate`` runs it.

    Called on the class, so the contract is pinned as the interface
    contract states it: ``_inherit_split_dependencies(old, new)`` — two
    lists, no ``self``, nothing returned.
    """
    assert TaskRefiner._inherit_split_dependencies(old, new) is None


def _deps(tasks: List[Dict[str, Any]], task_id: str) -> List[str]:
    task = next(t for t in tasks if t["id"] == task_id)
    return list(task.get("depends_on") or [])


# ---------------------------------------------------------------------------
# The children inherit
# ---------------------------------------------------------------------------


def test_children_inherit_parent_deps():
    """The children of a split carry the parent's dependencies.

    ``15`` waited for ``9``, ``14`` and ``8``; it was split into ``15-1``
    and ``15-2``.  Both children now do that work, so both must wait for
    the same three tasks — and ``15-2``'s own dependency (``3``) is kept
    next to them.
    """
    old = [{"id": "15", "depends_on": ["9", "14", "8"]}]
    new = [
        {"id": "15-1", "depends_on": []},
        {"id": "15-2", "depends_on": ["3"]},
    ]

    _inherit(old, new)

    assert _deps(new, "15-1") == ["9", "14", "8"], (
        "the child must inherit the parent's dependencies; "
        f"got {_deps(new, '15-1')!r}"
    )
    assert _deps(new, "15-2") == ["9", "14", "8", "3"], (
        "the child's own dependency is kept after the inherited ones; "
        f"got {_deps(new, '15-2')!r}"
    )


def test_parent_dependencies_come_first_and_duplicates_are_dropped():
    """The inherited list is the parent's, then the child's own, deduplicated.

    A dependency both sides declare must appear once — the scheduler reads
    the list as a set of edges, and a repeated edge is a record of the plan
    that is not true.
    """
    old = [{"id": "15", "depends_on": ["9", "14", "8"]}]
    new = [{"id": "15-1", "depends_on": ["3", "9"]}]

    _inherit(old, new)

    assert _deps(new, "15-1") == ["9", "14", "8", "3"], (
        "the parent's dependencies come first, the child's own follow, and "
        f"a dependency declared twice appears once; got {_deps(new, '15-1')!r}"
    )


def test_child_without_a_dependencies_key_inherits_the_parents():
    """A child the model wrote without ``depends_on`` still inherits.

    The model usually omits the field on a fresh row, so the missing key
    is the common shape — not the empty list.
    """
    old = [{"id": "15", "depends_on": ["9", "14", "8"]}]
    new = [{"id": "15-1", "title": "child"}]

    _inherit(old, new)

    assert _deps(new, "15-1") == ["9", "14", "8"], (
        "the child must end up waiting for the parent's dependencies; "
        f"got {_deps(new, '15-1')!r}"
    )


def test_inheritance_is_written_in_place():
    """The candidate list is mutated in place, not copied.

    ``_finalize_candidate`` hands the same list on to the validator and
    back to the caller, so a copy here would write the inheritance into a
    list nobody returns.
    """
    old = [{"id": "15", "depends_on": ["9"]}]
    child = {"id": "15-1", "depends_on": []}
    new = [child]

    _inherit(old, new)

    assert new[0] is child, (
        "the inheritance must be written on the candidate list that is "
        "returned, not on a copy of it"
    )
    assert child["depends_on"] == ["9"]


# ---------------------------------------------------------------------------
# What is not a split
# ---------------------------------------------------------------------------


def test_existing_child_does_not_inherit():
    """A child that already existed is not born by this split.

    ``15-1`` was in the plan before the refinement, so the parent it was
    written against is not the one being replaced — its dependencies are
    its own business.
    """
    old = [
        {"id": "15", "depends_on": ["9"]},
        {"id": "15-1", "depends_on": ["3"]},
    ]
    new = [{"id": "15-1", "depends_on": ["3"]}]

    _inherit(old, new)

    assert _deps(new, "15-1") == ["3"], (
        "a child that already existed must not inherit; "
        f"got {_deps(new, '15-1')!r}"
    )


def test_non_numeric_suffix_is_not_a_split():
    """``15-a`` is not a child of ``15``.

    Only the numbered children of a split carry the parent's work, so an
    id whose suffix is not a number inherits nothing.
    """
    old = [{"id": "15", "depends_on": ["9"]}]
    new = [{"id": "15-a", "depends_on": ["3"]}]

    _inherit(old, new)

    assert _deps(new, "15-a") == ["3"], (
        "an id with a non-numeric suffix is not a split child; "
        f"got {_deps(new, '15-a')!r}"
    )


def test_surviving_parent_does_not_hand_over_its_dependencies():
    """A parent that survived the refinement was not split.

    ``15`` is still in the plan next to ``15-1``, so nothing replaced it
    and its dependencies are its own.
    """
    old = [{"id": "15", "depends_on": ["9"]}]
    new = [
        {"id": "15", "depends_on": ["9"]},
        {"id": "15-1", "depends_on": []},
    ]

    _inherit(old, new)

    assert _deps(new, "15-1") == [], (
        "a parent that survived did not get split, so there is nothing to "
        f"inherit; got {_deps(new, '15-1')!r}"
    )


def test_downstream_task_is_not_touched():
    """A task that waits for the split parent keeps naming the parent.

    The parent reference is legal — the one prefix-aware resolver reads it
    as "decided by the children" — so the inheritance must not touch it.
    """
    old = [
        {"id": "15", "depends_on": ["9"]},
        {"id": "18", "depends_on": ["15"]},
    ]
    new = [
        {"id": "15-1", "depends_on": []},
        {"id": "18", "depends_on": ["15"]},
    ]

    _inherit(old, new)

    assert _deps(new, "18") == ["15"], (
        "the downstream task keeps naming the parent; "
        f"got {_deps(new, '18')!r}"
    )


# ---------------------------------------------------------------------------
# The pipeline applies it
# ---------------------------------------------------------------------------


def test_refine_applies_the_inheritance_to_the_children():
    """The inheritance happens inside ``refine``, not only in isolation.

    The helper alone would prove nothing if the pipeline never called it,
    so this drives ``refine`` with a reply that splits ``15`` and reads
    the dependencies off the list it returns.
    """
    refiner = _refiner()
    refiner.coding_tool.query_json.return_value = {
        "tasks": [
            {
                "id": "15-1",
                "title": "child",
                "status": "pending",
                "depends_on": [],
                "acceptance_criteria": "the parent task is split into children",
            },
            {
                "id": "15-2",
                "title": "child",
                "status": "pending",
                "depends_on": ["3"],
                "acceptance_criteria": "the parent task is split into children",
            },
        ]
    }

    result = refiner.refine(
        requirement="test requirement",
        tasks=[
            {
                "id": "15",
                "title": "parent",
                "status": "pending",
                "depends_on": ["9", "14", "8"],
                # The row states what "done" looks like, so the
                # necessity audit judges its acceptance; a row that
                # states no acceptance is refused the split before the
                # model is asked.  The write domain and the command
                # differ from the other row's, so the audit does not
                # drop one of them as a duplicate.
                "files_to_modify": ["backend/refiner.py"],
                "test_command": "pytest tests/test_refiner.py",
                "acceptance_criteria": "the parent task is split into children",
            },
            {
                "id": "18",
                "title": "downstream",
                "status": "pending",
                "depends_on": ["15"],
                "files_to_modify": ["backend/agent.py"],
                "test_command": "pytest tests/test_agent.py",
                "acceptance_criteria": "the downstream task waits for the children",
            },
        ],
        last_coder_response="response",
        last_result="result",
        exit_code=1,
        last_task_id="15",
    )

    assert _deps(result, "15-1") == ["9", "14", "8"], (
        "the split children must inherit the parent's dependencies; "
        f"got {_deps(result, '15-1')!r}"
    )
    assert _deps(result, "15-2") == ["9", "14", "8", "3"], (
        "the split children must inherit the parent's dependencies; "
        f"got {_deps(result, '15-2')!r}"
    )
    assert _deps(result, "18") == ["15"], (
        "the downstream task keeps naming the parent; "
        f"got {_deps(result, '18')!r}"
    )
