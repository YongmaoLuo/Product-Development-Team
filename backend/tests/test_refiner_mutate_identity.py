"""``mutate_structure`` is the identity — the refiner does not write deps.

Why this file exists
--------------------
``TaskRefiner.mutate_structure`` used to be the refiner's own copy of the
parent→child dependency rewrite: when a task was split into children, every
surviving task that still waited for the parent had its ``depends_on``
rewritten to the children, and every description that named the parent had
the parent id replaced by the children too.

That rule has been wrong twice over:

* the parent reference is **legal** — the one prefix-aware resolver
  (:func:`framework.task_graph.resolve`) reads ``18 -> 15`` as "decided by
  ``15-1..15-4``", so nothing about such a plan is dangling;
* the rewrite **destroys** information — it replaces the parent id with the
  child ids, so a plan that recorded both loses the parent.

The rewrite also made the refiner a *second* writer of the dependency
graph: the loader had one (removed in the preceding task), the resolver
defines what the structure *means*, and the refiner had this one. A graph
that two writers disagree about is a graph nobody can audit.

So the refiner stops writing dependencies. ``mutate_structure`` stays —
it is still the gateway every structural change flows through — but it
returns the list it was given, untouched, and the two rewrite helpers are
gone from the class.

What is pinned here:

* ``mutate_structure`` returns the very list it was handed, with every
  dict in it the same object (no copy, no rewrite);
* the two retired helpers are not on the class any more;
* a split reply that leaves a downstream task waiting for the split
  parent keeps that dependency verbatim — through the whole ``refine``
  pipeline, not just through the helper in isolation;
* no split-rewrite event is emitted any more.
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


class _LogRecorder:
    """Captures the structured events the refiner would emit."""

    def __init__(self) -> None:
        self.events: List[Dict[str, Any]] = []

    def _record(self, level: str):
        def _fn(event: str, message: str, **kwargs: Any) -> None:
            self.events.append({
                "level": level.upper(),
                "event": event,
                "message": message,
                "data": kwargs.get("data"),
            })
        return _fn

    def __getattr__(self, name: str):
        if name in ("info", "warning", "error", "debug", "critical"):
            return self._record(name)
        raise AttributeError(name)

    def events_named(self, event: str) -> List[Dict[str, Any]]:
        return [e for e in self.events if e["event"] == event]


def _refiner(logger: Any = None) -> TaskRefiner:
    return TaskRefiner(coding_tool=MagicMock(), logger=logger)


#: The plan the rewrite used to touch: ``15`` was split into ``15-1`` and
#: ``18`` still waits for the parent.  Both edges are legal under the
#: prefix-aware resolver, so both must survive verbatim.
SPLIT_PLAN: List[Dict[str, Any]] = [
    {"id": "15-1", "depends_on": ["1"]},
    {"id": "18", "depends_on": ["15"]},
]


# ---------------------------------------------------------------------------
# The gateway is the identity
# ---------------------------------------------------------------------------


def test_mutate_structure_is_identity():
    """``mutate_structure`` returns the list it was given, untouched.

    The example is the production shape: ``15`` was split into ``15-1``,
    and ``18`` still waits for the parent.  The rewrite would have turned
    ``["15"]`` into ``["15-1"]``; the resolver reads the parent reference
    perfectly well, so the dependency must stay as it was written.
    """
    tasks = [dict(t) for t in SPLIT_PLAN]
    refiner = _refiner()

    result = refiner.mutate_structure(tasks, task_id="15")

    assert result == tasks, (
        "mutate_structure must not rewrite the dependency structure; "
        f"expected {tasks!r}, got {result!r}"
    )
    # The same list object comes back — no copy is made, and nothing in
    # it is rewritten in place either.
    assert result is tasks, (
        "mutate_structure must return the list it was given; a copy "
        "would hide the rewrite from the caller that owns the list"
    )
    assert result[1]["depends_on"] == ["15"], (
        "the downstream task must keep waiting for the split parent; "
        f"got {result[1]['depends_on']!r}"
    )


def test_mutate_structure_is_identity_without_task_id():
    """The identity does not depend on which task was being refined."""
    tasks = [dict(t) for t in SPLIT_PLAN]
    refiner = _refiner()

    result = refiner.mutate_structure(tasks)

    assert result is tasks
    assert result == SPLIT_PLAN


def test_mutate_structure_emits_no_split_rewrite_event():
    """The rewrite is gone, so the events that reported it are gone too.

    A log line that says "rewrote 1 stale depends_on reference" for a
    rewrite that no longer happens is a false record of the plan.
    """
    logger = _LogRecorder()
    refiner = _refiner(logger)
    tasks = [dict(t) for t in SPLIT_PLAN]

    refiner.mutate_structure(tasks, task_id="15")

    for event in ("depends_on_fixup", "description_fixup"):
        assert not logger.events_named(event), (
            f"mutate_structure still reports {event!r}; the rewrite it "
            f"describes must not happen any more"
        )


def test_split_rewrite_symbols_are_gone():
    """The two rewrite helpers are not on the class any more.

    They are the refiner's second writer of the dependency graph.  A
    helper that is merely unused is a helper that gets called again, so
    their absence is pinned rather than their silence.
    """
    assert not hasattr(TaskRefiner, "_rewrite_split_depends_on"), (
        "TaskRefiner._rewrite_split_depends_on still exists; the refiner "
        "must not write the dependency graph"
    )
    assert not hasattr(TaskRefiner, "_rewrite_split_descriptions"), (
        "TaskRefiner._rewrite_split_descriptions still exists; the refiner "
        "must not write the dependency graph"
    )


# ---------------------------------------------------------------------------
# The whole pipeline keeps the dependency
# ---------------------------------------------------------------------------


def test_refine_no_longer_rewrites_downstream():
    """A split reply leaves the downstream dependency alone.

    The rewrite used to live behind ``mutate_structure``, which
    ``refine`` calls on every round — so pinning the helper alone would
    not prove the pipeline is clean.  This drives ``refine`` end to end
    with a reply that splits ``15`` into ``15-1`` and leaves ``18``
    waiting for ``15``: the result must still say ``["15"]``.
    """
    logger = _LogRecorder()
    refiner = _refiner(logger)
    returned_tasks = [
        {
            "id": "15-1",
            "title": "child",
            "status": "pending",
            "depends_on": ["1"],
            "acceptance_criteria": "the parent task is split into children",
        },
        {
            "id": "18",
            "title": "downstream",
            "status": "pending",
            "depends_on": ["15"],
            "acceptance_criteria": "the downstream task waits for the children",
        },
    ]
    refiner.coding_tool.query_json.return_value = {"tasks": returned_tasks}

    result = refiner.refine(
        requirement="test requirement",
        tasks=[
            {
                "id": "15",
                "title": "parent",
                "status": "pending",
                "depends_on": ["1"],
                # The row states what "done" looks like, so the
                # necessity audit judges its acceptance; a row that
                # states no acceptance is refused the split before the
                # model is asked.
                "acceptance_criteria": "the parent task is split into children",
            },
            {
                "id": "18",
                "title": "downstream",
                "status": "pending",
                "depends_on": ["15"],
                "acceptance_criteria": "the downstream task waits for the children",
            },
        ],
        last_coder_response="response",
        last_result="result",
        exit_code=1,
        last_task_id="15",
    )

    downstream = next(t for t in result if t["id"] == "18")
    assert downstream["depends_on"] == ["15"], (
        "refine must not rewrite the downstream dependency; the parent "
        f"reference names the children and is legal as it stands. "
        f"Got: {downstream['depends_on']!r}"
    )
    for event in ("depends_on_fixup", "description_fixup"):
        assert not logger.events_named(event), (
            f"refine still reports {event!r}; the rewrite it describes "
            f"must not happen any more"
        )
