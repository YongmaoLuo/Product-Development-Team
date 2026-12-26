"""The scheduler page's memory of finished work — the operator's clear.

What this file holds down
=========================

The clear is the one durable fact the finished group needs beyond the
plan's own state: the operator's word that a finished plan is no longer
worth remembering on the page.  It is a **file** in the plan's own
directory, and this file holds down what that file says and what it
does when it cannot be read.

1. **A clear is a record, and the record is readable.**  The plan is
   cleared; the record says which plan and when.
2. **A clear is idempotent.**  Clearing a plan that is already cleared
   is the same answer, and it leaves one record.
3. **The record lives in the plan's own directory** — not beside it,
   not in some other tree.
4. **A record that cannot be believed reads as "not cleared".**  A torn
   file, a file that is not a JSON object, and a file written by a
   newer schema version all read the same way, and the way they read
   is the **recoverable** one: the card comes back and the operator
   can press the button again.  The opposite mistake — hiding a plan
   for good because a file is unreadable — cannot be undone, because
   the clear is one way.
5. **A plan id that names a path is refused**, and nothing is written.
6. **The write is atomic** — a temporary file next to the target, then
   a rename — and it leaves no temporary file behind.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import scheduler_finished
from scheduler_finished import (
    SCHEDULER_CLEARED_FILENAME,
    clear_plan,
    cleared_path,
    is_cleared,
)


PLAN_ID = "20261201-a-plan-that-finished"


@pytest.fixture
def plans_root(tmp_path: Path) -> Path:
    """A plans tree with one plan in it."""
    root = tmp_path / "plans"
    (root / PLAN_ID).mkdir(parents=True)
    return root


# ---------------------------------------------------------------------------
# 1. The record
# ---------------------------------------------------------------------------


def test_a_plan_nobody_cleared_is_not_cleared(plans_root: Path) -> None:
    """No record means the plan is still on the page."""
    assert is_cleared(PLAN_ID, root=plans_root) is False


def test_a_clear_is_written_and_read_back(plans_root: Path) -> None:
    """The clear lands, and the reader sees it."""
    written = clear_plan(PLAN_ID, root=plans_root)

    assert written == {"plan_id": PLAN_ID, "cleared": True}, written
    assert is_cleared(PLAN_ID, root=plans_root) is True


def test_the_record_says_which_plan_and_when(plans_root: Path) -> None:
    """The record names the plan and the moment it was cleared.

    A record that does not say who it is about is a record nobody can
    account for, and a record with no time on it is a record that says
    "sometime".
    """
    clear_plan(PLAN_ID, root=plans_root, clock=lambda: 1_767_225_600.0)

    document = json.loads(
        (plans_root / PLAN_ID / SCHEDULER_CLEARED_FILENAME).read_text(
            encoding="utf-8"
        )
    )

    assert document["version"] == 1, document
    assert document["plan_id"] == PLAN_ID, document
    assert document["cleared_at"].startswith("2026-01-01T00:00:00"), document


def test_the_record_lives_in_the_plans_own_directory(plans_root: Path) -> None:
    """The record is in the plan's directory — and nowhere else."""
    clear_plan(PLAN_ID, root=plans_root)

    assert cleared_path(PLAN_ID, root=plans_root) == (
        plans_root / PLAN_ID / SCHEDULER_CLEARED_FILENAME
    )
    assert (plans_root / PLAN_ID / SCHEDULER_CLEARED_FILENAME).is_file()


# ---------------------------------------------------------------------------
# 2. Idempotence
# ---------------------------------------------------------------------------


def test_clearing_twice_is_the_same_answer(plans_root: Path) -> None:
    """There is no undo, so there is nothing for a second press to undo.

    The clear is one way: a plan that is already cleared reads as
    cleared, and the second write says the same thing the first one
    said.
    """
    first = clear_plan(PLAN_ID, root=plans_root)
    second = clear_plan(PLAN_ID, root=plans_root)

    assert first == second, (first, second)
    assert is_cleared(PLAN_ID, root=plans_root) is True
    assert len(list((plans_root / PLAN_ID).iterdir())) == 1


# ---------------------------------------------------------------------------
# 3. A record that cannot be believed
# ---------------------------------------------------------------------------


def test_a_corrupt_record_reads_as_not_cleared(plans_root: Path) -> None:
    """A torn record is not a clear.

    The recoverable direction: the card comes back, and the operator can
    clear it again.  The opposite mistake would hide the plan for good,
    and the clear has no restore button.
    """
    (plans_root / PLAN_ID / SCHEDULER_CLEARED_FILENAME).write_text(
        "{not json", encoding="utf-8"
    )

    assert is_cleared(PLAN_ID, root=plans_root) is False


def test_a_record_that_is_not_an_object_reads_as_not_cleared(
    plans_root: Path,
) -> None:
    """A file that is not a JSON object is not a clear."""
    (plans_root / PLAN_ID / SCHEDULER_CLEARED_FILENAME).write_text(
        "[1, 2, 3]", encoding="utf-8"
    )

    assert is_cleared(PLAN_ID, root=plans_root) is False


def test_a_record_from_a_newer_schema_reads_as_not_cleared(
    plans_root: Path,
) -> None:
    """A record this code does not understand is not a clear.

    A newer PDT may have written a document whose shape means something
    else.  The safe direction there is to show the plan again, not to
    hide it on the strength of a document nobody read.
    """
    (plans_root / PLAN_ID / SCHEDULER_CLEARED_FILENAME).write_text(
        json.dumps({"version": 99, "plan_id": PLAN_ID}), encoding="utf-8"
    )

    assert is_cleared(PLAN_ID, root=plans_root) is False


def test_a_record_of_a_plan_with_no_directory_is_not_cleared(
    tmp_path: Path,
) -> None:
    """A plan with no directory has no record, and that is not a clear.

    The read must not raise: the panel is polled every few seconds
    whether or not anything is happening, and a plan whose directory is
    gone is a plan the page shows.
    """
    root = tmp_path / "plans"
    root.mkdir()

    assert is_cleared("a-plan-with-no-directory", root=root) is False


# ---------------------------------------------------------------------------
# 4. The plan id
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("plan_id", ["", "  ", "..", "a/b", "a\\b"])
def test_a_plan_id_that_names_a_path_is_refused(
    plans_root: Path, plan_id: str
) -> None:
    """A plan id names a plan; it does not name a place.

    A word carrying a separator would let the caller write outside the
    plans tree, so it is refused before it becomes a path — and nothing
    is written.
    """
    with pytest.raises(ValueError):
        clear_plan(plan_id, root=plans_root)

    assert list(plans_root.iterdir()) == [plans_root / PLAN_ID]


def test_a_plan_id_that_names_a_path_is_not_cleared(plans_root: Path) -> None:
    """The reader answers ``False`` rather than raising.

    A malformed id is a caller's mistake; the page must keep answering.
    """
    assert is_cleared("a/b", root=plans_root) is False


# ---------------------------------------------------------------------------
# 5. The write is atomic
# ---------------------------------------------------------------------------


def test_the_write_leaves_no_temporary_file_behind(plans_root: Path) -> None:
    """The write is a temporary file and a rename — and nothing else.

    A reader must see either no record or the whole record, never half
    of one, and a temporary file left behind would be a file the next
    reader has to make sense of.
    """
    clear_plan(PLAN_ID, root=plans_root)

    leftovers = [
        path.name
        for path in (plans_root / PLAN_ID).iterdir()
        if path.name != SCHEDULER_CLEARED_FILENAME
    ]

    assert leftovers == [], leftovers


def test_the_module_owns_the_record_name() -> None:
    """The name is written down in one place.

    The writer and the reader both go through this module, so the name
    they use cannot drift apart — and it is a new name, not one of the
    retired state files the state-machine migration closed.
    """
    assert SCHEDULER_CLEARED_FILENAME == "scheduler_cleared.json"
    assert scheduler_finished.SCHEDULER_CLEARED_FILENAME == (
        SCHEDULER_CLEARED_FILENAME
    )
