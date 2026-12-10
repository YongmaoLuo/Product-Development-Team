"""The protected-task restore freezes content and leaves dependencies alone.

2026-12-10. ``refiner_structure.plan_refiner_structure`` restored a
protected task by writing the whole pre-refinement dict over the
refiner's entry. That froze the content — which is what the protection
is *for* — but it froze ``depends_on`` as well, and the dependency
structure is not the refiner's to write.

``depends_on_fixup`` had already pointed a downstream task at the
children its parent was split into; the restore then put the old parent
id back. The protection mechanism had become a third writer of the
dependency graph, and the 2026-10-14 (``repair-r3-08-1``, 7 refusals)
and 2026-10-29 (``repair-r1-01-2``) incidents are what that cost.

So the restore is a **field-level** merge:

* the content fields — ``title``, ``description``, the judging command,
  ``files_to_modify`` — come from the pre-refinement dict, because a
  repair round already decided them;
* everything else stays as the refiner wrote it, because the protection
  exists to stop the refiner from rewriting the content, not to stop it
  from refining anything.

Both halves are pinned here. A test that only pinned the dependencies
would not notice the protection quietly losing its teeth; a test that
only pinned the content would let the incident shape recur.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from refiner_structure import plan_refiner_structure  # noqa: E402


pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# The two dicts the merge is decided on
# ---------------------------------------------------------------------------
#
# ``ORIGINAL`` is the pre-refinement task: the old title, the old
# description, the old dependency on the parent id, and a key the
# refiner never wrote. ``task_group`` is what makes it protected.
#
# ``REPLACEMENT`` is what the refiner returned: a rewritten title (which
# the protection has to undo) and the dependency ``depends_on_fixup``
# had already rewritten to the split children (which the protection has
# to leave alone).

ORIGINAL: Dict[str, Any] = {
    "id": "40-1",
    "title": "旧标题",
    "description": "d",
    "depends_on": ["40"],
    "new_key": 1,
    "task_group": "repair-round-1",
}

REPLACEMENT: Dict[str, Any] = {
    "id": "40-1",
    "title": "新",
    "depends_on": ["1", "7"],
}


def _restored(
    original: Dict[str, Any],
    replacement: Dict[str, Any],
) -> Dict[str, Any]:
    """The task as the restore left it."""
    plan = plan_refiner_structure([dict(original)], [dict(replacement)])
    assert len(plan.effective) == 1
    return plan.effective[0]


# ---------------------------------------------------------------------------
# The dependency structure is not the protection's to write
# ---------------------------------------------------------------------------


def test_protected_restore_keeps_new_depends_on():
    """The dependency the fixup rewrote must survive the restore."""
    restored = _restored(ORIGINAL, REPLACEMENT)

    assert restored["depends_on"] == ["1", "7"], (
        "the protection must not roll the dependency back to the parent id "
        "the fixup had already replaced — that is how the 2026-10-14 and "
        "2026-10-29 incidents happened"
    )


def test_protected_restore_keeps_the_whole_merged_task():
    """The merge is field-level: content from the old dict, the rest from
    the refiner's, and a key only one of them had survives either way."""
    restored = _restored(ORIGINAL, REPLACEMENT)

    assert restored == {
        "id": "40-1",
        "title": "旧标题",
        "description": "d",
        "depends_on": ["1", "7"],
        "new_key": 1,
        "task_group": "repair-round-1",
    }


# ---------------------------------------------------------------------------
# The content is still protected
# ---------------------------------------------------------------------------


def test_protected_restore_keeps_content():
    """Every content field keeps the value the repair round decided."""
    original = dict(
        ORIGINAL,
        test_command="pytest tests/a.py",
        test_commands=["pytest tests/a.py"],
        files_to_modify=["a.py"],
    )
    replacement = dict(
        REPLACEMENT,
        description="新描述",
        test_command="pytest tests/b.py",
        test_commands=["pytest tests/b.py"],
        files_to_modify=["b.py"],
    )

    restored = _restored(original, replacement)

    assert restored["title"] == "旧标题"
    assert restored["description"] == "d"
    assert restored["test_command"] == "pytest tests/a.py"
    assert restored["test_commands"] == ["pytest tests/a.py"]
    assert restored["files_to_modify"] == ["a.py"]


def test_protected_restore_drops_a_content_key_the_old_dict_never_had():
    """A content field the old dict does not have must not appear.

    The restore copies the old content over the refiner's version field
    by field; a field the old dict never carried has no old value to
    copy, and the refiner's value must not sneak in through the gap.
    """
    original = {
        "id": "40-1",
        "title": "旧标题",
        "description": "d",
        "depends_on": ["40"],
        "task_group": "repair-round-1",
    }
    replacement = dict(
        REPLACEMENT,
        test_command="pytest tests/b.py",
        test_commands=["pytest tests/b.py"],
    )

    restored = _restored(original, replacement)

    assert "test_command" not in restored
    assert "test_commands" not in restored


# ---------------------------------------------------------------------------
# Keys the two dicts do not share
# ---------------------------------------------------------------------------


def test_protected_restore_keeps_unknown_new_keys():
    """A key the refiner added survives; so does one the old dict had."""
    restored = _restored(ORIGINAL, dict(REPLACEMENT, refiner_key="added"))

    assert restored["new_key"] == 1, (
        "a key only the old dict had must not be dropped by the restore"
    )
    assert restored["refiner_key"] == "added", (
        "a key only the refiner's dict had must not be dropped either — the "
        "protection is a field-level overlay, not a whole-dict replacement"
    )


# ---------------------------------------------------------------------------
# What the protection is not
# ---------------------------------------------------------------------------


def test_a_dependency_only_change_is_not_reported_as_an_edit():
    """``depends_on`` is not a protected field, so changing it is not an
    edit the protection has to undo — and the operator must not be told
    it was."""
    replacement = dict(ORIGINAL, depends_on=["1", "7"])

    plan = plan_refiner_structure([dict(ORIGINAL)], [replacement])

    assert plan.reverted_ids == ()
    assert plan.effective[0]["depends_on"] == ["1", "7"]


def test_protected_split_parent_is_still_dropped():
    """The split exemption is untouched by the field-level restore: a
    protected parent that was split into children still goes away."""
    parent = {
        "id": "repair-r2-03",
        "title": "父任务",
        "description": "d",
        "depends_on": [],
        "task_group": "repair-round-2",
    }
    children = [
        {
            "id": "repair-r2-03-1",
            "title": "子任务 1",
            "description": "d",
            "depends_on": [],
            "task_group": "repair-round-2",
        },
        {
            "id": "repair-r2-03-2",
            "title": "子任务 2",
            "description": "d",
            "depends_on": [],
            "task_group": "repair-round-2",
        },
    ]

    plan = plan_refiner_structure([parent], children)

    assert plan.removed_ids == ("repair-r2-03",)
    assert plan.added_ids == ("repair-r2-03-1", "repair-r2-03-2")
    assert "repair-r2-03" not in [t["id"] for t in plan.effective]


def test_protected_children_inherit_the_split_parents_failed_vp():
    """The inheritance still happens, and it happens on the children the
    refiner authored."""
    parent = {
        "id": "repair-r2-03",
        "title": "父任务",
        "description": "d",
        "depends_on": [],
        "task_group": "repair-round-2",
    }
    child = {
        "id": "repair-r2-03-1",
        "title": "子任务 1",
        "description": "d",
        "depends_on": [],
        "task_group": "repair-round-2",
    }

    plan = plan_refiner_structure(
        [parent], [child], "repair", {"repair-r2-03": "vp-7"},
    )

    assert plan.effective[0].get("failed_vp_id") == "vp-7"
