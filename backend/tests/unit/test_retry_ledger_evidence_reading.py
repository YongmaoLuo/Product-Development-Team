"""Reading the evidence off disk: crash records and task commits.

Why this file exists
--------------------
The eight states are decided from facts somebody else established, and
two of those facts live on disk: the ``death_class`` a crash record
carries, and whether a ``[task-<id>]`` commit exists.  Both readers have
to be exactly that — readers.

The ``death_class`` case matters most.  :mod:`stop_intent` already
classified the death; this module must **read** the field and never
re-derive it, or the two would drift and a death would be classified
twice, possibly differently.  The case below pins that by writing a
record whose facts would classify one way and whose ``death_class`` says
another, and requiring the field to win.

Both readers are read-only.  ``git log`` opens no index and writes
nothing, and a reader that wrote would be the reason the workspace check
in ``test_retry_ledger_workspace_untouched.py`` exists.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from retry_ledger import (
    STATE_CRASHED,
    STATE_KILLED_UNEXPECTED,
    STATE_STOPPED_EXPECTED,
    death_class_for_task,
    read_crash_records,
    task_commit_exists,
)


def _write_record(plan_dir: Path, stamp: str, **fields) -> Path:
    logs = plan_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    path = logs / f"executor_crash_{stamp}.json"
    path.write_text(json.dumps(fields), encoding="utf-8")
    return path


def test_the_death_class_field_is_read_not_rederived(tmp_path: Path):
    """The record's ``death_class`` wins over what its facts would say.

    The facts below describe a signal death with no declaration, which
    would classify as ``killed_unexpected`` if this module re-derived it.
    The field says ``stopped_expected`` and the field is the answer.
    """
    _write_record(
        tmp_path,
        "20261108T120000000000Z",
        active_task_id="t1",
        pid=4242,
        signal=15,
        signal_name="SIGTERM",
        killed_by="signal",
        death_class=STATE_STOPPED_EXPECTED,
    )
    assert death_class_for_task(tmp_path, "t1") == STATE_STOPPED_EXPECTED


def test_the_newest_record_for_a_task_wins(tmp_path: Path):
    _write_record(
        tmp_path, "20261108T120000000000Z",
        active_task_id="t1", death_class=STATE_CRASHED,
    )
    _write_record(
        tmp_path, "20261108T130000000000Z",
        active_task_id="t1", death_class=STATE_KILLED_UNEXPECTED,
    )
    assert death_class_for_task(tmp_path, "t1") == STATE_KILLED_UNEXPECTED


def test_a_record_naming_another_task_is_not_this_tasks_evidence(tmp_path: Path):
    _write_record(
        tmp_path, "20261108T120000000000Z",
        active_task_id="other", death_class=STATE_CRASHED,
    )
    assert death_class_for_task(tmp_path, "t1") is None


def test_a_record_without_a_death_class_answers_nothing(tmp_path: Path):
    _write_record(tmp_path, "20261108T120000000000Z", active_task_id="t1")
    assert death_class_for_task(tmp_path, "t1") is None


def test_an_unreadable_record_is_skipped_not_fatal(tmp_path: Path):
    logs = tmp_path / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "executor_crash_20261108T110000000000Z.json").write_text(
        "{not json", encoding="utf-8",
    )
    _write_record(
        tmp_path, "20261108T120000000000Z",
        active_task_id="t1", death_class=STATE_CRASHED,
    )
    assert death_class_for_task(tmp_path, "t1") == STATE_CRASHED
    assert len(read_crash_records(tmp_path)) == 1


def test_no_logs_directory_reads_as_no_records(tmp_path: Path):
    assert read_crash_records(tmp_path) == []
    assert death_class_for_task(tmp_path, "t1") is None


# ---------------------------------------------------------------------------
# a crash record that the task's own completion overtook
# ---------------------------------------------------------------------------


def _write_facts(plan_dir: Path, *facts: dict) -> Path:
    """Write the plan's fact file — one JSON object per line."""
    path = plan_dir / "executor_facts.jsonl"
    lines = [json.dumps(fact) for fact in facts]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_a_crash_record_older_than_the_completion_is_stale(tmp_path: Path):
    """The executor died, and a later run finished the task anyway.

    This is the 2026-12-26 shape: the shutdown SIGKILLed the executor
    while the task was running, the crash record says
    ``killed_unexpected``, and the task was then completed twice more.
    The record describes how that one executor died — it does not
    describe how the task ended, and reading it as the task's ending
    sends a finished task back to the queue.
    """
    _write_record(
        tmp_path, "20261226T103046234173Z",
        active_task_id="repair-108-3-6",
        crashed_at="2026-12-26T10:30:46.226842+00:00",
        death_class=STATE_KILLED_UNEXPECTED,
    )
    _write_facts(
        tmp_path,
        {"epoch": 51, "seq": 414, "kind": "task_completed",
         "task_id": "repair-108-3-6", "ts": "2026-12-26T10:48:34Z"},
    )

    assert death_class_for_task(tmp_path, "repair-108-3-6") is None


def test_a_completion_older_than_the_crash_still_counts(tmp_path: Path):
    """A crash that came **after** the completion is the task's ending."""
    _write_record(
        tmp_path, "20261226T103046234173Z",
        active_task_id="t1",
        crashed_at="2026-12-26T10:30:46.226842+00:00",
        death_class=STATE_KILLED_UNEXPECTED,
    )
    _write_facts(
        tmp_path,
        {"kind": "task_completed", "task_id": "t1",
         "ts": "2026-12-26T10:25:00Z"},
    )

    assert death_class_for_task(tmp_path, "t1") == STATE_KILLED_UNEXPECTED


def test_a_crash_without_any_completion_still_counts(tmp_path: Path):
    """No completion fact at all: the crash is the only ending there is."""
    _write_record(
        tmp_path, "20261226T103046234173Z",
        active_task_id="t1",
        crashed_at="2026-12-26T10:30:46.226842+00:00",
        death_class=STATE_KILLED_UNEXPECTED,
    )

    assert death_class_for_task(tmp_path, "t1") == STATE_KILLED_UNEXPECTED


def test_another_tasks_completion_does_not_excuse_this_crash(tmp_path: Path):
    """Only **this** task's completion makes the record stale."""
    _write_record(
        tmp_path, "20261226T103046234173Z",
        active_task_id="t1",
        crashed_at="2026-12-26T10:30:46.226842+00:00",
        death_class=STATE_KILLED_UNEXPECTED,
    )
    _write_facts(
        tmp_path,
        {"kind": "task_completed", "task_id": "other",
         "ts": "2026-12-26T10:48:34Z"},
    )

    assert death_class_for_task(tmp_path, "t1") == STATE_KILLED_UNEXPECTED


def test_a_crash_record_without_a_timestamp_is_never_stale(tmp_path: Path):
    """A record that cannot be placed on the timeline keeps the old verdict."""
    _write_record(
        tmp_path, "20261226T103046234173Z",
        active_task_id="t1",
        death_class=STATE_KILLED_UNEXPECTED,
    )
    _write_facts(
        tmp_path,
        {"kind": "task_completed", "task_id": "t1",
         "ts": "2026-12-26T10:48:34Z"},
    )

    assert death_class_for_task(tmp_path, "t1") == STATE_KILLED_UNEXPECTED


def test_an_unreadable_completion_timestamp_keeps_the_old_verdict(tmp_path: Path):
    """A stamp that cannot be read is not evidence of anything."""
    _write_record(
        tmp_path, "20261226T103046234173Z",
        active_task_id="t1",
        crashed_at="2026-12-26T10:30:46.226842+00:00",
        death_class=STATE_KILLED_UNEXPECTED,
    )
    _write_facts(
        tmp_path,
        {"kind": "task_completed", "task_id": "t1", "ts": "not a timestamp"},
    )

    assert death_class_for_task(tmp_path, "t1") == STATE_KILLED_UNEXPECTED


def test_an_unreadable_fact_file_keeps_the_old_verdict(tmp_path: Path):
    """A damaged fact file is skipped, not fatal."""
    _write_record(
        tmp_path, "20261226T103046234173Z",
        active_task_id="t1",
        crashed_at="2026-12-26T10:30:46.226842+00:00",
        death_class=STATE_KILLED_UNEXPECTED,
    )
    (tmp_path / "executor_facts.jsonl").write_text(
        "{not json\n", encoding="utf-8",
    )

    assert death_class_for_task(tmp_path, "t1") == STATE_KILLED_UNEXPECTED


def test_a_task_started_fact_is_not_a_completion(tmp_path: Path):
    """Only ``task_completed`` completes a task."""
    _write_record(
        tmp_path, "20261226T103046234173Z",
        active_task_id="t1",
        crashed_at="2026-12-26T10:30:46.226842+00:00",
        death_class=STATE_KILLED_UNEXPECTED,
    )
    _write_facts(
        tmp_path,
        {"kind": "task_started", "task_id": "t1",
         "ts": "2026-12-26T10:48:34Z"},
    )

    assert death_class_for_task(tmp_path, "t1") == STATE_KILLED_UNEXPECTED


# ---------------------------------------------------------------------------
# the task commit
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True, check=True,
    )
    return completed.stdout


@pytest.fixture()
def repo_with_one_task_commit(tmp_path: Path) -> Path:
    repo = tmp_path / "project"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "test")
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "[task-repair-02] the work")
    return repo


def test_a_task_commit_is_found_by_its_marker(repo_with_one_task_commit: Path):
    assert task_commit_exists(repo_with_one_task_commit, "repair-02") is True


def test_another_tasks_marker_is_not_this_tasks_commit(
    repo_with_one_task_commit: Path,
):
    assert task_commit_exists(repo_with_one_task_commit, "repair-03") is False


def test_the_marker_is_a_fixed_string_not_a_character_class(
    repo_with_one_task_commit: Path,
):
    """``[task-x]`` is a character class to a regex and would match all.

    Without ``--fixed-strings`` a commit whose message happens to contain
    any of the letters in ``task-repair-02`` would read as this task's
    commit — and "this task committed" is the whole of ``completed``.
    """
    repo = repo_with_one_task_commit
    (repo / "b.txt").write_text("b\n", encoding="utf-8")
    _git(repo, "add", "b.txt")
    _git(repo, "commit", "-q", "-m", "unrelated work about a2 tasker")

    assert task_commit_exists(repo, "repair-02") is True
    assert task_commit_exists(repo, "zzzzzz") is False


def test_reading_commits_never_touches_the_workspace(
    repo_with_one_task_commit: Path,
):
    before = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(repo_with_one_task_commit), capture_output=True, text=True, check=True,
    ).stdout

    task_commit_exists(repo_with_one_task_commit, "repair-02")
    task_commit_exists(repo_with_one_task_commit, "nope")

    after = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(repo_with_one_task_commit), capture_output=True, text=True, check=True,
    ).stdout
    assert after == before


def test_a_missing_directory_is_not_a_commit(tmp_path: Path):
    assert task_commit_exists(tmp_path / "nope", "t1") is False
    assert task_commit_exists(tmp_path, "") is False
