"""The protected repair family: the content is frozen, the dependency is not.

What this pins
--------------
2026-10-14 (``repair-r3-08-1``, seven refusals) and 2026-10-29
(``repair-r1-01-2``).  A repair task was split into breakdown
children, and the downstream repair task that waited for it was
**protected**: the refiner may not rewrite the content of a row the
orchestrator stamped as a repair task.

The protection used to be a whole-dict overwrite -- the
pre-refinement dict written over the refiner's entry.  That froze the
content, which is what the protection is *for*, but it froze
``depends_on`` as well, and the dependency structure is not the
refiner's to write.  The rewrite that had pointed the downstream row
at the children its parent was split into was rolled back to the
removed parent id, and the plan waited for a task that no longer
existed.

So the protection is a **field-level** merge (arch decision 3): the
content fields -- title, description, the judging command, the files
the row touches -- come from the pre-refinement row, and everything
else is what the refiner wrote.

Two tests, two halves:

* :func:`test_i7_protected_downstream_points_at_children` -- the
  dependency structure of the family: the split parent's row is gone,
  the children are there, and the protected downstream row waits for
  the children rather than for the parent that was removed.
* :func:`test_i8_protected_content_kept_depends_on_not_reverted` --
  the protection's boundary: the content is the pre-refinement one and
  the dependency is the refiner's -- it was not rolled back.

The pipeline under test is the production one
----------------------------------------------
One round goes through ``TaskRefiner.refine`` -- the harness
(:func:`replay_refine`) stubs the model boundary and nothing else, so
the real merge, the real split inheritance and the real fold run --
and the resulting list is handed to the production
``plan_refiner_structure``, the same two calls the dispatcher's
``_apply_refinement`` makes.  The list that comes out is then put to
``TaskManager.set_tasks``, the guarded persistence authority, and to
``framework.task_graph.resolve``, the one resolver the validator and
the scheduler share.

The modelled family
-------------------
The shape is the vendored product's (16-1): row ``18`` of
``refiner_15.json`` is a real downstream row that names the removed
split parent ``15`` next to the children the parent became.  The
rows modelled here carry the ids the 2026-10-14 accident used --
``repair-r3-08`` split into ``repair-r3-08-1``/``-2``, downstream
``repair-r3-09`` -- and the protected row keeps the vendored product's
own content, because that content is precisely what the protection
has to freeze.
"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, NamedTuple

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2]
REPO_ROOT = BACKEND_DIR.parent
for _import_root in (BACKEND_DIR, REPO_ROOT):
    if str(_import_root) not in sys.path:
        sys.path.insert(0, str(_import_root))

from framework.task_graph import find_dangling_references, resolve  # noqa: E402
from refiner_structure import plan_refiner_structure  # noqa: E402
from task_manager import TaskManager  # noqa: E402
from tests.fixtures.refiner_15.harness import load_fixture, replay_refine  # noqa: E402

pytestmark = pytest.mark.integration


# ---------------------------------------------------------------------------
# The family
# ---------------------------------------------------------------------------

#: The row that waits for the family to be done.  It is the row the
#: protection froze and the row whose dependency the protection must
#: not touch.
DOWNSTREAM_ID = "repair-r3-09"

#: The repair task that was split into the two children below.
PARENT_ID = "repair-r3-08"

#: The children the parent became.
CHILD_IDS = ("repair-r3-08-1", "repair-r3-08-2")

#: The task the parent waited for.  It is there so the split has
#: something to hand over: the children carry the parent's
#: dependencies (task 7).
UPSTREAM_ID = "repair-r3-07"

#: The task group that makes a row protected.  The orchestrator stamps
#: it on a repair task, and ``is_protected`` matches it by prefix.
REPAIR_GROUP = "repair-round-3"

#: The vendored product's split parent and its downstream row -- the
#: shape this file models.
VENDORED_PARENT_ID = "15"
VENDORED_DOWNSTREAM_ID = "18"


class _Family(NamedTuple):
    """The family, before the round and after it."""

    #: The plan before the refinement -- the rows the dispatcher knew.
    current: List[Dict[str, Any]]

    #: What the model answered: the parent split into two children, and
    #: the protected downstream row rewritten.
    reply: List[Dict[str, Any]]

    #: The protected downstream row as it was before the round.
    old_downstream: Dict[str, Any]


def _vendored_downstream() -> Dict[str, Any]:
    """The vendored product's downstream row, as an independent copy.

    Row ``18`` of ``refiner_15.json`` names the removed split parent
    ``15`` next to the children the parent became -- the shape the
    2026-10-14 repair family had.  Only the fields that belong to the
    contract are kept: the machine-specific ``project_dir`` is not part
    of it, and the runtime ``status`` of the vendored row says nothing
    about a row that is still waiting.
    """
    product = {row["id"]: row for row in load_fixture()}
    row = copy.deepcopy(product[VENDORED_DOWNSTREAM_ID])
    row.pop("project_dir", None)
    row["status"] = "pending"
    return row


def _old_dependencies(vendored: Dict[str, Any]) -> List[str]:
    """The dependency of the modelled row that names the removed parent.

    The vendored downstream row names the parent it waited for
    (``15``) next to the children the parent became.  The modelled
    family holds three rows, so the only entry of that list the
    modelled row can keep is the one naming the task in the family --
    the parent.  That entry is the one the protection has to leave
    alone: it is the one that names a task the refiner is about to
    remove.
    """
    return [
        PARENT_ID
        for dep in vendored.get("depends_on") or []
        if dep == VENDORED_PARENT_ID
    ]


def _repair_family() -> _Family:
    """The repair family, before the round and after it.

    The pre-refinement plan holds three rows: the upstream task, the
    repair task that was split, and the protected downstream repair
    task that waits for it.  The model's answer splits the parent into
    two children and rewrites the downstream row -- its content (which
    the protection has to undo) and its dependency (which the
    protection has to leave alone).
    """
    vendored = _vendored_downstream()

    downstream = dict(vendored)
    downstream["id"] = DOWNSTREAM_ID
    downstream["depends_on"] = _old_dependencies(vendored)
    downstream["task_group"] = REPAIR_GROUP

    parent = {
        "id": PARENT_ID,
        "title": "修复父任务",
        "description": "父任务旧描述",
        "depends_on": [UPSTREAM_ID],
        "files_to_modify": ["backend/parent.py"],
        "test_command": "pytest tests/parent.py",
        "test_commands": ["pytest tests/parent.py"],
        "status": "pending",
        "task_group": REPAIR_GROUP,
        # The row states what "done" looks like, so the necessity audit
        # judges its acceptance; a row that states no acceptance is
        # refused the split before the model is asked.
        "acceptance_criteria": "父任务被拆分为两个子任务",
    }

    upstream = {
        "id": UPSTREAM_ID,
        "title": "上游任务",
        "description": "上游描述",
        "depends_on": [],
        "files_to_modify": ["backend/upstream.py"],
        "test_command": "pytest tests/upstream.py",
        "test_commands": ["pytest tests/upstream.py"],
        "status": "pending",
        "acceptance_criteria": "上游任务先完成",
    }

    reply_downstream = dict(downstream)
    reply_downstream["title"] = "修复下游新标题"
    reply_downstream["description"] = "下游新描述"
    reply_downstream["test_command"] = "pytest tests/downstream_v2.py"
    reply_downstream["test_commands"] = ["pytest tests/downstream_v2.py"]
    reply_downstream["files_to_modify"] = ["backend/downstream_v2.py"]
    reply_downstream["depends_on"] = list(CHILD_IDS)

    children = [
        {
            "id": child_id,
            "title": f"子任务 {index}",
            "description": f"子任务描述 {index}",
            "depends_on": [],
            "files_to_modify": [f"backend/child{index}.py"],
            "test_command": f"pytest tests/child{index}.py",
            "test_commands": [f"pytest tests/child{index}.py"],
            "status": "pending",
            "task_group": REPAIR_GROUP,
        }
        for index, child_id in enumerate(CHILD_IDS, start=1)
    ]

    reply = [copy.deepcopy(upstream)] + children + [reply_downstream]

    return _Family(
        current=[upstream, parent, downstream],
        reply=reply,
        old_downstream=downstream,
    )


def _run_family(family: _Family, tmp_path: Path):
    """One production round over the family, then the production plan.

    The round is ``TaskRefiner.refine`` with the model boundary
    stubbed (the harness stubs nothing else), and the plan is
    ``plan_refiner_structure`` -- the same two calls the dispatcher
    makes when it applies a refinement.

    Args:
        family: The family to run over.
        tmp_path: The directory the round writes into.

    Returns:
        The structure plan the round produced.
    """
    refined = replay_refine(
        family.current,
        tmp_path / "replay",
        reply_tasks=family.reply,
        last_task_id=PARENT_ID,
    )
    return plan_refiner_structure(family.current, refined, "repair", None)


def _by_id(rows: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """The rows of a list, keyed by id."""
    return {row["id"]: row for row in rows}


# ---------------------------------------------------------------------------
# I7 -- the dependency structure of the family
# ---------------------------------------------------------------------------


def test_i7_protected_downstream_points_at_children(tmp_path: Path) -> None:
    """The protected downstream row waits for the children, not the parent.

    The parent was split, so its row is gone and the children are
    there.  The downstream row that waited for the parent must wait for
    the children instead: the parent id names a task that no longer
    exists, and a plan that waits for it never runs.

    The shape is checked before the verdict is asked for: the parent's
    row is gone, both children are there, and the downstream row's
    dependency names the children and not the parent.  Without those
    facts the verdict could have been caused by anything.

    The one resolver then answers the parent id the way the validator
    and the scheduler answer it: with the children that took the
    parent's work over.  And the guarded persistence authority accepts
    the whole list -- whose every dependency resolves -- and persists
    the dependency as it stands.
    """
    family = _repair_family()
    plan = _run_family(family, tmp_path)

    by_id = _by_id(plan.effective)

    assert PARENT_ID not in by_id, (
        "the split parent must be gone from the plan -- it was replaced by "
        "its children"
    )
    for child_id in CHILD_IDS:
        assert child_id in by_id, f"the split child {child_id} must have survived"

    dependencies = list(by_id[DOWNSTREAM_ID]["depends_on"])
    assert PARENT_ID not in dependencies, (
        "the removed parent must not be named: the dependency belongs to "
        "the children the parent was split into"
    )
    assert dependencies == list(CHILD_IDS), (
        f"the downstream row must wait for the children; got {dependencies!r}"
    )

    # The one resolver: the parent id, wherever it is still named, is
    # decided by the children.
    resolved = resolve(PARENT_ID, set(by_id), ())
    assert resolved.outcome == "ok"
    assert resolved.existing_ids == frozenset(CHILD_IDS), (
        "the removed parent must resolve to the children that took its work "
        f"over; got {sorted(resolved.existing_ids)!r}"
    )
    assert PARENT_ID not in resolved.existing_ids, (
        "the parent id decides nothing once it is gone"
    )

    # The guarded persistence authority accepts the whole list.
    plan_dir = tmp_path / "plan"
    manager = TaskManager(project_dir=plan_dir)
    manager.set_tasks(copy.deepcopy(plan.effective))

    # The validator's own verdict on the accepted plan: every dependency
    # resolves.
    dangling = find_dangling_references(manager.tasks)
    assert dangling == [], (
        "the accepted plan must hold no dependency that does not resolve; "
        f"got {dangling!r}"
    )

    persisted = json.loads((plan_dir / "tasks.json").read_text(encoding="utf-8"))
    rows = {row["id"]: row for row in persisted["tasks"]}
    assert rows[DOWNSTREAM_ID]["depends_on"] == dependencies, (
        "the persisted row must carry the dependency the plan holds"
    )


# ---------------------------------------------------------------------------
# I8 -- the protection's boundary
# ---------------------------------------------------------------------------


def test_i8_protected_content_kept_depends_on_not_reverted(tmp_path: Path) -> None:
    """The content is the pre-refinement one; the dependency is not rolled back.

    The protection froze the content of a repair row, and that is still
    what it does: the refiner's rewritten title, description, judging
    command and write domain are undone, field by field.

    What it must not do is write the dependency.  The refiner had
    pointed the downstream row at the children its parent was split
    into; the old whole-dict overwrite put the removed parent id back,
    and the plan waited for a task that was not there any more
    (2026-10-14, seven refusals; 2026-10-29).

    The two values have to differ for this to mean anything, so the
    assertion says so: the old dependency names the parent, the new one
    names the children.

    The rest of the family's dependency structure is asserted here as
    well, because the protection is not allowed to disturb that either:
    the split children carry the dependencies of the task they were
    split out of.
    """
    family = _repair_family()
    plan = _run_family(family, tmp_path)

    old = family.old_downstream
    restored = _by_id(plan.effective)[DOWNSTREAM_ID]

    assert restored["title"] == old["title"], (
        "the title the repair round decided must survive the refiner"
    )
    assert restored["description"] == old["description"], (
        "the description the repair round decided must survive the refiner"
    )
    assert restored["test_command"] == old["test_command"], (
        "the judging command the repair round decided must survive"
    )
    assert restored["test_commands"] == old["test_commands"], (
        "the judging commands the repair round decided must survive"
    )
    assert restored["files_to_modify"] == old["files_to_modify"], (
        "the write domain the repair round decided must survive the refiner"
    )

    assert old["depends_on"] == [PARENT_ID], (
        "the modelled row waits for the parent before the round"
    )
    assert restored["depends_on"] != old["depends_on"], (
        "the two dependency values have to differ, or the assertion below "
        "proves nothing"
    )
    assert restored["depends_on"] == list(CHILD_IDS), (
        "the dependency the refiner wrote must survive the protection: "
        "rolling it back to the removed parent id is what the 2026-10-14 "
        "and 2026-10-29 incidents were"
    )

    assert DOWNSTREAM_ID in plan.reverted_ids, (
        "the plan must report that the refiner tried to edit the protected row"
    )

    by_id = _by_id(plan.effective)
    for child_id in CHILD_IDS:
        assert by_id[child_id]["depends_on"] == [UPSTREAM_ID], (
            f"the split child {child_id} must carry the dependencies of the "
            "task it was split out of"
        )
