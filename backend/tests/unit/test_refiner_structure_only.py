"""
Tests for the TaskRefiner structural-change contract.

Contract (arch decision point 1, 2026-12-10): **the dependency graph is
read, never written** by the refiner.  When a task is split into
children, a downstream task keeps the parent id in ``depends_on``; the
one prefix-aware resolver (:func:`framework.task_graph.resolve`) reads
that id as "decided by the children" on the dispatch side.
``TaskRefiner.mutate_structure`` is therefore the *identity* gateway:
it stays the single place where a structural change would have to flow
through, so that a second writer of the graph cannot appear beside it.

The refiner is still forbidden from writing ``tasks.json`` directly;
persistence is the caller's responsibility (``task_manager.set_tasks``
in the agent).

Behaviour change (PRD decision point 1).  The assertions below used to
demand the parent→child rewrite; they now demand the opposite — the
parent id survives verbatim, because that rewrite destroyed the record
of what the plan actually said and duplicated the resolver's job.  The
assertions were **flipped, not weakened**: each one still pins an
exact value.
"""

import os
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2] \
    if not os.environ.get("PDT_DEV_REPO") \
    else Path(os.environ["PDT_DEV_REPO"]) / "backend"
sys.path.insert(0, str(BACKEND_DIR))

import refiner as refiner_mod  # noqa: E402
from refiner import TaskRefiner  # noqa: E402


def _make_child_tasks(prefix: str, n: int) -> list:
    """Build N child tasks with hierarchical IDs like ``"2-1"``."""
    return [{"id": f"{prefix}-{i}", "title": f"child {i}"} for i in range(1, n + 1)]


def test_mutate_structure_keeps_split_parent_deps_unchanged():
    """A downstream task keeps the parent id after the parent is split.

    Behaviour change (arch decision point 1): ``3`` still waits for
    ``2``.  The resolver expands ``2`` to ``2-1``/``2-2`` on the
    dispatch side — the refiner does not rewrite the edge.
    """
    refiner = TaskRefiner(coding_tool=MagicMock())
    tasks = _make_child_tasks("2", 2) + [{"id": "3", "depends_on": ["2"]}]

    result = refiner.mutate_structure(tasks)

    t3 = next(t for t in result if t["id"] == "3")
    assert t3["depends_on"] == ["2"], (
        f"the parent id must survive verbatim — resolving it is the "
        f"dispatcher's job, not the refiner's. Got: {t3['depends_on']}"
    )


def test_refine_routes_structural_changes_through_mutate_structure():
    """
    When the LLM returns a task list that needs structural changes,
    ``refine`` must delegate them to ``mutate_structure`` rather
    than mutating the list directly.

    Behaviour change (arch decision point 1): the downstream task keeps
    the parent id it was authored with.
    """
    refiner = TaskRefiner(coding_tool=MagicMock())
    returned_tasks = _make_child_tasks("2", 2) + [{"id": "3", "depends_on": ["2"]}]
    refiner.coding_tool.query_json.return_value = {"tasks": returned_tasks}

    original_mutate_structure = refiner.mutate_structure
    calls = []

    def spy_mutate_structure(tasks, task_id=None):
        calls.append([dict(t) for t in tasks])
        return original_mutate_structure(tasks, task_id=task_id)

    refiner.mutate_structure = spy_mutate_structure

    result = refiner.refine(
        requirement="test requirement",
        tasks=[
            {
                "id": "2",
                "title": "parent",
                "status": "pending",
                # The row states what "done" looks like, so the
                # necessity audit judges its acceptance; a row that
                # states no acceptance is refused the split before the
                # model is asked (see
                # tests/integration/test_refiner_necessity_step0.py).
                "acceptance_criteria": "the parent task is split into children",
            },
            {
                "id": "3",
                "title": "downstream",
                "depends_on": ["2"],
                "status": "pending",
                "acceptance_criteria": "the downstream task waits for the children",
            },
        ],
        last_coder_response="response",
        last_result="result",
        exit_code=1,
        last_task_id="2",
    )

    assert len(calls) == 1, "mutate_structure should be called exactly once"
    t3 = next(t for t in result if t["id"] == "3")
    assert t3["depends_on"] == ["2"], (
        f"expected the parent id to be preserved, got {t3['depends_on']}"
    )


# ---------------------------------------------------------------------------
# Regression suite for refiner split + description consistency
#
# Background
# ----------
# The refiner used to split ``task 1`` into ``1-1``/``1-2``/``1-3``/``1-4``
# and rewrite task 2-1's ``depends_on`` to the four children *and* rewrite
# its ``description`` from "前置条件：1 已完成" to name the children.
#
# Both rewrites are gone (arch decision point 1).  The description is now
# left exactly as it was written, which is what makes the
# desc/depends_on agreement a natural consequence instead of something
# two writers have to keep in step: both fields keep naming the parent,
# and the parent reference is legal because the one prefix-aware resolver
# reads it as "decided by the children".
#
# The old deadlock this suite was written for — a description naming the
# parent while ``depends_on`` named the children — cannot come back from
# this side, because the refiner no longer writes either field.
# ---------------------------------------------------------------------------


def test_mutate_structure_leaves_stale_parent_description_untouched():
    """A description naming the split parent is left exactly as written.

    Behaviour change (arch decision point 1): the description is not
    rewritten to name the children.  The desc/depends_on agreement now
    follows from keeping the parent id in both places — rewriting only
    one of the two is what used to deadlock the loader.
    """
    refiner = TaskRefiner(coding_tool=MagicMock())
    tasks = (
        _make_child_tasks("1", 4)
        + [
            {
                "id": "2-1",
                "title": "downstream of split parent",
                # Description pointing at the split parent id.
                "description": "## 背景\n前置条件：1 已完成。",
                "depends_on": ["1-1", "1-2", "1-3", "1-4"],
            }
        ]
    )

    result = refiner.mutate_structure(tasks)
    t21 = next(t for t in result if t["id"] == "2-1")
    assert t21["description"] == "## 背景\n前置条件：1 已完成。", (
        f"the description must survive verbatim — the refiner does not "
        f"rewrite descriptions, so it cannot disagree with "
        f"depends_on. Got: {t21['description']!r}"
    )
    # The dependency list is equally untouched: the parent id stays the
    # unit both fields agree on.
    assert t21["depends_on"] == ["1-1", "1-2", "1-3", "1-4"], (
        f"the dependency list must survive verbatim. "
        f"Got: {t21['depends_on']}"
    )


def test_mutate_structure_leaves_minimal_parent_description_untouched():
    """A minimal case: a single parent-id token in a description.

    Behaviour change (arch decision point 1): the token is neither
    replaced with the children nor removed — the description is not the
    refiner's to edit.
    """
    refiner = TaskRefiner(coding_tool=MagicMock())
    tasks = (
        _make_child_tasks("1", 2)
        + [
            {
                "id": "2-1",
                "description": "前置条件：1",
                "depends_on": ["1-1", "1-2"],
            }
        ]
    )
    result = refiner.mutate_structure(tasks)
    t21 = next(t for t in result if t["id"] == "2-1")
    assert t21["description"] == "前置条件：1", (
        f"the description must survive verbatim. Got: {t21['description']!r}"
    )
    assert t21["depends_on"] == ["1-1", "1-2"], (
        f"the dependency list must survive verbatim. "
        f"Got: {t21['depends_on']}"
    )


def test_mutate_structure_leaves_unrelated_description_alone():
    """A description that does NOT mention any split-parent id
    must be left untouched. Verifies the rewrite doesn't
    accidentally clobber unrelated text.
    """
    refiner = TaskRefiner(coding_tool=MagicMock())
    tasks = (
        _make_child_tasks("1", 2)
        + [
            {
                "id": "2-1",
                "description": "no parent ref here",
                "depends_on": ["1-1", "1-2"],
            }
        ]
    )
    result = refiner.mutate_structure(tasks)
    t21 = next(t for t in result if t["id"] == "2-1")
    assert t21["description"] == "no parent ref here"


def test_refine_does_not_call_json_dump():
    """The refiner must never call ``json.dump`` -- persistence is not its job."""
    refiner = TaskRefiner(coding_tool=MagicMock())
    returned_tasks = _make_child_tasks("2", 2) + [{"id": "3", "depends_on": ["2"]}]
    refiner.coding_tool.query_json.return_value = {"tasks": returned_tasks}

    original_dump = refiner_mod.json.dump

    def fake_dump(*args, **kwargs):
        raise AssertionError("refiner must not call json.dump directly")

    refiner_mod.json.dump = fake_dump
    try:
        refiner.refine(
            requirement="test requirement",
            tasks=[
                {"id": "2", "title": "parent", "status": "pending"},
                {"id": "3", "title": "downstream", "depends_on": ["2"], "status": "pending"},
            ],
            last_coder_response="response",
            last_result="result",
            exit_code=1,
            last_task_id="2",
        )
    finally:
        refiner_mod.json.dump = original_dump


# ---------------------------------------------------------------------------
# Regression suite for transitive descendant references
#
# Background (2026-09-04 plan)
# -----------------------------------------------------------------
# The split chain ``4 -> 4-2 -> 4-2-1/4-2-2/4-2-3`` produced a
# tasks.json where task ``4-2-2`` declared ``depends_on: ["4-2-1",
# "4"]``. The intermediate parent ``4-2`` itself was removed during
# the split. The refiner used to expand the stale ``"4"`` into the
# transitive descendant set, so the dispatcher's strict
# ``_validate_dependencies`` did not report ``4-2-2`` as depending on a
# missing task.
#
# That expansion is gone too (arch decision point 1). The grandchild
# scenario is the resolver's job now: ``"4"`` is read as "decided by
# the breakdown children of 4". These tests pin that the refiner keeps
# its hands off the edge.
# ---------------------------------------------------------------------------


def test_mutate_structure_keeps_transitive_grandparent_dep_unchanged():
    """A stale grandparent dep stays exactly as it was written.

    Behaviour change (arch decision point 1): the grandchild scenario
    is resolved by the prefix-aware resolver, not by rewriting the
    edge into its transitive descendant set.
    """
    refiner = TaskRefiner(coding_tool=MagicMock())
    # Simulate a two-level split: parent 4 -> 4-2 -> 4-2-1/4-2-2/4-2-3.
    # Note: ``4-2`` itself is NOT in the task list (it was split further).
    grand_children = (
        {"id": "4-2-1", "title": "leaf 1"},
        {"id": "4-2-2", "title": "leaf 2", "depends_on": ["4-2-1", "4"]},
        {"id": "4-2-3", "title": "leaf 3"},
    )
    tasks = list(grand_children)

    result = refiner.mutate_structure(tasks)
    t = next(t for t in result if t["id"] == "4-2-2")
    assert t["depends_on"] == ["4-2-1", "4"], (
        f"the stale grandparent dep must survive verbatim — the resolver "
        f"expands '4' into the leaves that decide it. "
        f"Got: {t['depends_on']}"
    )


def test_mutate_structure_keeps_parent_dep_when_children_exist():
    """A dep that names a split parent stays the parent id.

    Behaviour change (arch decision point 1): the refiner used to pick
    between the direct children and the transitive descendants and
    write the winner into the edge. It now writes neither — the
    resolver decides what ``"2"`` means, and the plan keeps saying
    ``"2"``.
    """
    refiner = TaskRefiner(coding_tool=MagicMock())
    tasks = (
        _make_child_tasks("2", 2)  # 2-1, 2-2
        + _make_child_tasks("2-1", 2)  # 2-1-1, 2-1-2 (further split)
        + [{"id": "3", "depends_on": ["2"]}]
    )

    result = refiner.mutate_structure(tasks)
    t3 = next(t for t in result if t["id"] == "3")
    assert t3["depends_on"] == ["2"], (
        f"the parent id must survive verbatim — neither the direct "
        f"children nor the transitive descendants are written into the "
        f"edge. Got: {t3['depends_on']}"
    )


def test_mutate_structure_leaves_unknown_dep_alone():
    """A dep that does NOT match ``children_by_parent`` or
    ``descendants_by_id`` (e.g. a typo, or a parent that was
    removed without producing children) must be left untouched
    so the validator can surface it as a real error.
    """
    refiner = TaskRefiner(coding_tool=MagicMock())
    tasks = (
        _make_child_tasks("2", 2)
        + [{"id": "3", "depends_on": ["9"]}]  # 9 was never in the plan
    )

    result = refiner.mutate_structure(tasks)
    t3 = next(t for t in result if t["id"] == "3")
    assert t3["depends_on"] == ["9"], (
        f"unknown dep must be left untouched so the validator can "
        f"surface it. Got: {t3['depends_on']}"
    )


def test_mutate_structure_keeps_ancestor_dep_unchanged():
    """A dep that names the task's own ancestor stays as it was written.

    Behaviour change (arch decision point 1): the refiner used to expand
    the ancestor id into a descendant set that included the task
    itself, then strip the self-reference from it. It does neither
    now — whether an ancestor reference is legal, and what it resolves
    to, is the resolver's and the validator's call, not the refiner's.
    """
    refiner = TaskRefiner(coding_tool=MagicMock())
    grand_children = (
        {"id": "4-2-1", "title": "leaf 1"},
        {"id": "4-2-2", "title": "leaf 2", "depends_on": ["4"]},
        {"id": "4-2-3", "title": "leaf 3"},
    )
    tasks = list(grand_children)
    result = refiner.mutate_structure(tasks)
    t = next(t for t in result if t["id"] == "4-2-2")
    assert t["depends_on"] == ["4"], (
        f"the ancestor dep must survive verbatim — the refiner neither "
        f"expands it nor strips a self-reference out of it. "
        f"Got: {t['depends_on']}"
    )
