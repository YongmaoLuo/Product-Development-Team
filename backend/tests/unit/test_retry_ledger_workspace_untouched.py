"""A re-launch inherits the workspace; it never cleans it.

Why this file exists
--------------------
A re-launch is a **continuation**, not a redo.  The half-finished work of
the attempt that died is the most valuable thing on disk, and the next
attempt is meant to pick it up.  So the only git command the retry path
runs against the working tree is ``git status --porcelain``, and it runs
it to *count* what the re-launch inherited so the audit trail can say so.

The assertion is deliberately byte-for-byte on ``git status --porcelain``
before and after: a re-launch that stashed, checked out, reset or
cleaned would leave a different status, and a status comparison is the
one observation that catches every one of those at once.

The negative control is what makes that assertion mean something.  It
performs the forbidden operation — ``git stash`` — and requires the
same comparison to report a difference.  Without it, a workspace check
that compared the wrong thing would pass against a stashing
implementation.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from retry_ledger import (
    ACTION_RETRY_ONCE,
    STATE_KILLED_UNEXPECTED,
    count_uncommitted_changes,
    record_retry,
    read_retry_records,
)


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True, check=True,
    )
    return completed.stdout


def _porcelain(repo: Path) -> str:
    """The workspace's ``git status --porcelain``, verbatim."""
    completed = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(repo), capture_output=True, text=True, check=True,
    )
    return completed.stdout


@pytest.fixture()
def dirty_repo(tmp_path: Path) -> Path:
    """A repository with a commit and exactly two uncommitted changes."""
    repo = tmp_path / "project"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "test")
    (repo / "committed.txt").write_text("committed\n", encoding="utf-8")
    _git(repo, "add", "committed.txt")
    _git(repo, "commit", "-q", "-m", "initial")

    # One modified tracked file, one untracked file: two changes.
    (repo / "committed.txt").write_text("half finished\n", encoding="utf-8")
    (repo / "untracked.txt").write_text("also half finished\n", encoding="utf-8")
    return repo


def test_the_relaunch_record_counts_what_it_inherited(dirty_repo: Path, tmp_path: Path):
    record = record_retry(
        tmp_path,
        "t1",
        state=STATE_KILLED_UNEXPECTED,
        action=ACTION_RETRY_ONCE,
        project_dir=dirty_repo,
    )
    assert record["inherited_uncommitted_changes"] == 2
    assert "2" in record["note"]
    assert record["workspace_touched"] is False

    stored = read_retry_records(tmp_path)
    assert len(stored) == 1
    assert stored[0]["inherited_uncommitted_changes"] == 2
    assert stored[0]["task_id"] == "t1"


def test_the_relaunch_leaves_the_workspace_exactly_as_it_found_it(
    dirty_repo: Path, tmp_path: Path,
):
    before = _porcelain(dirty_repo)
    assert len([l for l in before.splitlines() if l.strip()]) == 2

    record_retry(
        tmp_path,
        "t1",
        state=STATE_KILLED_UNEXPECTED,
        action=ACTION_RETRY_ONCE,
        project_dir=dirty_repo,
    )

    after = _porcelain(dirty_repo)
    assert after == before, (
        "a re-launch must not touch the workspace; the porcelain status "
        "is byte-for-byte different after the re-launch was recorded"
    )
    # The half-finished content is still there, untouched.
    assert (dirty_repo / "committed.txt").read_text(encoding="utf-8") == "half finished\n"
    assert (dirty_repo / "untracked.txt").read_text(encoding="utf-8") == (
        "also half finished\n"
    )


def test_counting_never_writes(tmp_path: Path):
    """A directory that is not a repository counts zero and stays that way."""
    assert count_uncommitted_changes(tmp_path) == 0
    assert list(tmp_path.iterdir()) == []


def test_counting_a_missing_directory_is_zero(tmp_path: Path):
    assert count_uncommitted_changes(tmp_path / "nope") == 0


# ---------------------------------------------------------------------------
# negative control — the workspace check must be able to go red
# ---------------------------------------------------------------------------


def test_negative_control_a_stash_would_fail_the_workspace_check(dirty_repo: Path):
    """Do the forbidden thing and require the check to notice.

    This is the control for
    :func:`test_the_relaunch_leaves_the_workspace_exactly_as_it_found_it`.
    If the before/after comparison could not tell a stashed workspace from
    an untouched one, that test would be green over an implementation
    that threw away the half-finished work.
    """
    before = _porcelain(dirty_repo)

    # The forbidden operation, performed here on purpose.
    subprocess.run(
        ["git", "stash", "push", "-u", "-q"],
        cwd=str(dirty_repo), capture_output=True, text=True, check=True,
    )

    after = _porcelain(dirty_repo)
    assert after != before, (
        "the workspace comparison cannot see a stash, so the test above "
        "would pass against an implementation that stashes"
    )
    assert count_uncommitted_changes(dirty_repo) == 0
