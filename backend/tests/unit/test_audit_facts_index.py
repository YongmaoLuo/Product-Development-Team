"""The terminal-state audit reads the plan's history **once**.

Why this file exists
--------------------
The audit runs at the start of every run, before the first task is
dispatched, and it asks the same question about every task the plan
claims is ``completed``: *did this task really produce what it claims
to have produced?*

The answer for most of those tasks comes out of the plan's fact file —
the plan's own record of what the executor did.  And the audit used to
read that file **once per task**.  On a plan that has run for weeks the
file is hundreds of megabytes, so a plan with two hundred completed
tasks walked two hundred times over the same bytes before it could
dispatch anything: minutes of every run, spent reading history, while
the card said "executing" and named nothing.

What is pinned here:

* the fact file is read **once** for the whole audit — the contract
  this change is about;
* the answers do not change: the indexed audit judges every task
  exactly as the per-task reader judged it;
* the crash records are read once too, and a crash overtaken by the
  task's own completion is stale in both readings;
* the repository is asked **once** for the whole plan, and the bulk
  answer agrees with the one-at-a-time answer;
* the audit says it has started, so the window in which it runs is
  visible instead of silent.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

import executor_facts
import retry_ledger
from agent import AutonomousAgent
from retry_ledger import (
    STATE_CRASHED,
    STATE_KILLED_UNEXPECTED,
    build_facts_index,
    classify_terminal_state,
    death_class_for_task,
    task_commit_exists,
    task_commits_present,
)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


class _FakeTask:
    """The subset of ``SubTask`` the audit reads."""

    def __init__(self, task_id, status="completed", **fields):
        self.id = task_id
        self.status = status
        self.project_dir = fields.get("project_dir")
        self.commit_sha = fields.get("commit_sha")
        self.deliverable = fields.get("deliverable", "code")
        self.report_path = fields.get("report_path")
        self.verification_only = fields.get("verification_only", False)
        self.files_to_modify = fields.get("files_to_modify")


class _FakeTaskManager:
    def __init__(self, tasks, tasks_file):
        self.tasks = tasks
        self.tasks_file = tasks_file
        self.status_writes: List[tuple] = []

    def update_task_status(self, task_id, status):
        self.status_writes.append((task_id, status))
        for task in self.tasks:
            if task.id == task_id:
                task.status = status


class _FakeLogger:
    """The plan logger the audit announces itself through."""

    def __init__(self):
        self.events: List[tuple] = []

    def info(self, event, message, **kwargs):
        self.events.append((event, message, kwargs))

    def warning(self, event, message, **kwargs):
        self.events.append((event, message, kwargs))

    def critical(self, event, message, **kwargs):
        self.events.append((event, message, kwargs))


def _agent(plan_dir: Path, tasks, logger=None) -> AutonomousAgent:
    """An agent built without ``__init__``, holding only what the audit uses."""
    agent = AutonomousAgent.__new__(AutonomousAgent)
    agent.task_manager = _FakeTaskManager(tasks, plan_dir / "tasks.json")
    agent.plan_id = "plan-under-test"
    agent.logger = logger
    agent._dispatcher_blocked = set()
    agent._session_task_completed_counts = {}
    agent._stalled_retry_timeouts = {}
    return agent


def _write_facts(plan_dir: Path, facts) -> None:
    lines = [json.dumps(f) for f in facts]
    (plan_dir / "executor_facts.jsonl").write_text(
        "\n".join(lines) + ("\n" if lines else ""), encoding="utf-8"
    )


def _write_crash(plan_dir: Path, stamp: str, **fields) -> None:
    logs = plan_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / f"executor_crash_{stamp}.json").write_text(
        json.dumps(fields), encoding="utf-8"
    )


@pytest.fixture()
def plan_dir(tmp_path: Path) -> Path:
    plan = tmp_path / "plan"
    plan.mkdir()
    (plan / "tasks.json").write_text("{}", encoding="utf-8")
    return plan


# ---------------------------------------------------------------------------
# the contract: the fact file is read once for the whole audit
# ---------------------------------------------------------------------------


def test_the_audit_reads_the_fact_file_once(plan_dir, monkeypatch):
    """One read for the whole audit — not one per task.

    This is the contract the change is about.  The counting wrapper is
    installed on the module attribute, so it counts every read no
    matter which module asks for it: the index build, the dispatch
    facts and the crash-staleness check all go through
    ``executor_facts.read_facts``.

    The plan below has three completed tasks, a crash record naming one
    of them and a completion that overtook the crash — so the
    ``_death_is_stale`` path, which reads the facts a second time when
    it is not given a pre-read answer, is exercised too.
    """
    _write_facts(plan_dir, [
        {"kind": "task_started", "task_id": "t1"},
        {"kind": "task_completed", "task_id": "t1", "ts": "2026-12-26T10:48:34Z"},
        {"kind": "task_started", "task_id": "t2"},
        {"kind": "task_completed", "task_id": "t2"},
    ])
    _write_crash(
        plan_dir, "20261226T103046234173Z",
        active_task_id="t1",
        crashed_at="2026-12-26T10:30:46.226842+00:00",
        death_class=STATE_KILLED_UNEXPECTED,
    )

    calls: List[Any] = []
    real_read_facts = executor_facts.read_facts

    def _counting_read_facts(path):
        calls.append(path)
        return real_read_facts(path)

    monkeypatch.setattr(executor_facts, "read_facts", _counting_read_facts)

    tasks = [_FakeTask("t1"), _FakeTask("t2"), _FakeTask("t3")]
    agent = _agent(plan_dir, tasks)
    summary = agent._audit_task_terminal_states()

    assert summary["audited"] == 3
    assert len(calls) == 1, (
        f"the fact file was read {len(calls)} times for three tasks: "
        f"{calls}"
    )


def test_the_audit_reads_the_crash_records_once(plan_dir, monkeypatch):
    """The crash reports are one directory listing for the whole audit."""
    for index in range(3):
        _write_crash(
            plan_dir, f"20261226T10304{index}234173Z",
            active_task_id=f"t{index}",
            crashed_at="2026-12-26T10:30:46.226842+00:00",
            death_class=STATE_CRASHED,
        )

    calls: List[Any] = []
    real_read = retry_ledger.read_crash_records

    def _counting_read(plan):
        calls.append(plan)
        return real_read(plan)

    monkeypatch.setattr(retry_ledger, "read_crash_records", _counting_read)

    tasks = [_FakeTask("t0"), _FakeTask("t1"), _FakeTask("t2")]
    agent = _agent(plan_dir, tasks)
    agent._audit_task_terminal_states()

    assert len(calls) == 1, (
        f"the crash records were read {len(calls)} times for three tasks"
    )


# ---------------------------------------------------------------------------
# the answers do not change
# ---------------------------------------------------------------------------


def _verdicts(agent, tasks, plan_dir, *, pre_read):
    """The state each task is judged in — with and without the pre-reads."""
    if pre_read:
        facts_index = build_facts_index(plan_dir)
        crash_records = retry_ledger.read_crash_records(plan_dir)
        task_commits = agent._task_commits_by_project(tasks)
    else:
        facts_index = None
        crash_records = None
        task_commits = None

    states = []
    for task in tasks:
        evidence = agent._task_terminal_evidence(
            task,
            plan_dir,
            facts_index=facts_index,
            crash_records=crash_records,
            task_commits=task_commits,
        )
        states.append(classify_terminal_state(evidence).state)
    return states


def test_the_indexed_audit_judges_every_task_as_the_per_task_reader_did(
    plan_dir, monkeypatch,
):
    """The same verdicts, task for task, for every shape of evidence."""
    _write_facts(plan_dir, [
        # t1: ran and produced a commit.
        {"kind": "task_started", "task_id": "t1"},
        {"kind": "task_completed", "task_id": "t1", "preflight_passed": True},
        # t2: the pre-flight skip — completed without ever starting.
        {"kind": "task_completed", "task_id": "t2"},
        # t3: named by nothing at all.
    ])
    _write_crash(
        plan_dir, "20261226T103046234173Z",
        active_task_id="t3",
        crashed_at="2026-12-26T10:30:46.226842+00:00",
        death_class=STATE_CRASHED,
    )

    tasks = [
        _FakeTask("t1", commit_sha="a" * 40),
        _FakeTask("t2"),
        _FakeTask("t3"),
    ]
    agent = _agent(plan_dir, tasks)

    per_task = _verdicts(agent, tasks, plan_dir, pre_read=False)
    indexed = _verdicts(agent, tasks, plan_dir, pre_read=True)

    assert indexed == per_task
    assert indexed == [
        retry_ledger.STATE_COMPLETED,
        retry_ledger.STATE_COMPLETED_EMPTY,
        retry_ledger.STATE_CRASHED,
    ]


def test_the_index_says_what_the_fact_file_says(plan_dir):
    """The index answers the dispatch questions the file answers."""
    index = build_facts_index(plan_dir)
    agent = _agent(plan_dir, [])

    # No fact file at all: "we cannot tell".
    assert index.records_available is False
    assert agent._task_dispatch_facts(plan_dir, "t1", facts_index=index) == (
        True, False, False, False,
    )

    # A file that holds no fact proves nothing either way.
    _write_facts(plan_dir, [])
    index = build_facts_index(plan_dir)
    assert index.records_available is False
    assert agent._task_dispatch_facts(plan_dir, "t1", facts_index=index) == (
        True, False, False, False,
    )

    # A file that records facts about other tasks: its silence about
    # this task is meaningful.
    _write_facts(plan_dir, [{"kind": "task_started", "task_id": "other"}])
    index = build_facts_index(plan_dir)
    assert index.records_available is True
    assert agent._task_dispatch_facts(plan_dir, "t1", facts_index=index) == (
        False, False, True, False,
    )

    # Started and completed: dispatched, not a pre-flight skip.
    _write_facts(plan_dir, [
        {"kind": "task_started", "task_id": "t1"},
        {"kind": "task_completed", "task_id": "t1"},
    ])
    index = build_facts_index(plan_dir)
    assert agent._task_dispatch_facts(plan_dir, "t1", facts_index=index) == (
        True, False, True, False,
    )

    # Completed without ever starting: the pre-flight skip.
    _write_facts(plan_dir, [{"kind": "task_completed", "task_id": "t1"}])
    index = build_facts_index(plan_dir)
    assert agent._task_dispatch_facts(plan_dir, "t1", facts_index=index) == (
        True, True, True, False,
    )

    # Completed through the pre-flight gate.
    _write_facts(plan_dir, [
        {"kind": "task_started", "task_id": "t1"},
        {"kind": "task_completed", "task_id": "t1", "preflight_passed": True},
    ])
    index = build_facts_index(plan_dir)
    assert agent._task_dispatch_facts(plan_dir, "t1", facts_index=index) == (
        True, False, True, True,
    )


def test_the_index_and_the_fact_file_agree_about_every_task(plan_dir):
    """The indexed dispatch facts are the per-task reader's answers."""
    _write_facts(plan_dir, [
        {"kind": "task_started", "task_id": "t1"},
        {"kind": "task_completed", "task_id": "t1"},
        {"kind": "task_completed", "task_id": "t2"},
        {"kind": "task_started", "task_id": "t3"},
        {"kind": "task_completed", "task_id": "t3", "preflight_passed": True},
    ])
    agent = _agent(plan_dir, [])
    index = build_facts_index(plan_dir)

    for task_id in ("t1", "t2", "t3", "t4"):
        assert agent._task_dispatch_facts(
            plan_dir, task_id, facts_index=index,
        ) == agent._task_dispatch_facts(plan_dir, task_id)


def test_a_damaged_fact_line_is_skipped_not_fatal(plan_dir):
    """One broken byte must not stop the reader."""
    (plan_dir / "executor_facts.jsonl").write_text(
        "{not json\n" + json.dumps(
            {"kind": "task_started", "task_id": "t1"}
        ) + "\n",
        encoding="utf-8",
    )
    index = build_facts_index(plan_dir)
    assert index.records_available is True
    assert index.started("t1") is True
    assert index.completed("t1") is False


def test_a_crash_overtook_by_the_completion_is_stale_in_both_readings(plan_dir):
    """The pre-read answer is the same one the disk gives.

    The crash record says the executor was killed while the task was
    running; a later run finished the task anyway.  Reading the old
    record as the task's ending is what sends a finished task back to
    the queue, over and over, until the brake trips.
    """
    _write_crash(
        plan_dir, "20261226T103046234173Z",
        active_task_id="t1",
        crashed_at="2026-12-26T10:30:46.226842+00:00",
        death_class=STATE_KILLED_UNEXPECTED,
    )
    _write_facts(plan_dir, [
        {"kind": "task_completed", "task_id": "t1", "ts": "2026-12-26T10:48:34Z"},
    ])

    index = build_facts_index(plan_dir)
    assert index.latest_completed_ts("t1") is not None

    # Read from the disk, as the module always did.
    assert death_class_for_task(plan_dir, "t1") is None
    # Read from the pre-read answers.
    assert death_class_for_task(
        plan_dir,
        "t1",
        crash_records=retry_ledger.read_crash_records(plan_dir),
        latest_completed_ts=index.latest_completed_ts("t1"),
    ) is None


def test_a_crash_after_the_completion_still_counts_in_both_readings(plan_dir):
    """The other direction: the crash is the task's ending."""
    _write_crash(
        plan_dir, "20261226T103046234173Z",
        active_task_id="t1",
        crashed_at="2026-12-26T10:30:46.226842+00:00",
        death_class=STATE_KILLED_UNEXPECTED,
    )
    _write_facts(plan_dir, [
        {"kind": "task_completed", "task_id": "t1", "ts": "2026-12-26T10:25:00Z"},
    ])

    index = build_facts_index(plan_dir)
    assert death_class_for_task(plan_dir, "t1") == STATE_KILLED_UNEXPECTED
    assert death_class_for_task(
        plan_dir,
        "t1",
        crash_records=retry_ledger.read_crash_records(plan_dir),
        latest_completed_ts=index.latest_completed_ts("t1"),
    ) == STATE_KILLED_UNEXPECTED


def test_the_pre_read_defaults_leave_the_module_alone(plan_dir):
    """A caller that pre-reads nothing gets the old behaviour.

    ``death_class_for_task`` is called by other modules and by other
    tests; the pre-read parameters are optional, and leaving them out
    must change nothing.
    """
    _write_crash(
        plan_dir, "20261226T103046234173Z",
        active_task_id="t1",
        crashed_at="2026-12-26T10:30:46.226842+00:00",
        death_class=STATE_CRASHED,
    )
    assert death_class_for_task(plan_dir, "t1") == STATE_CRASHED
    assert death_class_for_task(plan_dir, "t1", crash_records=None) == STATE_CRASHED


# ---------------------------------------------------------------------------
# the repository is asked once for the whole plan
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True, check=True,
    )
    return completed.stdout


@pytest.fixture()
def repo_with_task_commits(tmp_path: Path) -> Path:
    repo = tmp_path / "project"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "test")
    for name, message in (
        ("a.txt", "[task-repair-02] the work"),
        ("b.txt", "[task-repair-03] more work"),
        ("c.txt", "unrelated work about a2 tasker"),
    ):
        (repo / name).write_text(f"{name}\n", encoding="utf-8")
        _git(repo, "add", name)
        _git(repo, "commit", "-q", "-m", message)
    return repo


def test_the_bulk_git_answer_matches_the_one_at_a_time_answer(
    repo_with_task_commits: Path,
):
    """The same question, asked of a whole plan at once."""
    task_ids = ["repair-02", "repair-03", "repair-04", "nope", ""]

    one_at_a_time = {
        task_id for task_id in task_ids
        if task_commit_exists(repo_with_task_commits, task_id)
    }
    in_bulk = task_commits_present(repo_with_task_commits, task_ids)

    assert in_bulk == one_at_a_time
    assert in_bulk == {"repair-02", "repair-03"}


def test_the_bulk_git_answer_finds_a_marker_in_the_commit_body(
    repo_with_task_commits: Path,
):
    """``git log --grep`` searches the whole message, and so must this.

    A commit whose body carries the marker is a task commit; if the
    bulk reader only looked at the subject it would answer "no" where
    the single-task reader answers "yes".
    """
    (repo_with_task_commits / "d.txt").write_text("d\n", encoding="utf-8")
    _git(repo_with_task_commits, "add", "d.txt")
    _git(
        repo_with_task_commits, "commit", "-q", "-m",
        "a subject without the marker\n\nthe body mentions [task-repair-09] inline",
    )

    assert task_commit_exists(repo_with_task_commits, "repair-09") is True
    assert task_commits_present(
        repo_with_task_commits, ["repair-09"],
    ) == {"repair-09"}


def test_a_git_that_fails_answers_none(tmp_path: Path):
    """A repository that cannot be read answers "no commit"."""
    assert task_commits_present(tmp_path / "nope", ["t1"]) == set()
    assert task_commits_present(tmp_path, ["t1"]) == set()
    assert task_commits_present(tmp_path, []) == set()


def test_the_audit_asks_the_repository_once_for_the_whole_plan(plan_dir, monkeypatch):
    """One ``git log`` for every task of the plan."""
    repo = plan_dir / "project"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "test")
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "[task-t1] the work")

    calls: List[Any] = []
    real_run = subprocess.run

    def _spy(args, *a, **k):
        if isinstance(args, (list, tuple)) and args and args[0] == "git":
            calls.append(list(args))
        return real_run(args, *a, **k)

    monkeypatch.setattr(subprocess, "run", _spy)

    tasks = [
        _FakeTask("t1", project_dir=str(repo)),
        _FakeTask("t2", project_dir=str(repo)),
        _FakeTask("t3", project_dir=str(repo)),
    ]
    agent = _agent(plan_dir, tasks)
    agent._audit_task_terminal_states()

    git_logs = [argv for argv in calls if "log" in argv]
    assert len(git_logs) == 1, f"the repository was asked {len(git_logs)} times"


# ---------------------------------------------------------------------------
# the audit says it has started
# ---------------------------------------------------------------------------


def test_the_audit_announces_itself(plan_dir):
    """The window in which the audit runs must not be silent.

    The audit runs before the first task is dispatched, and on a plan
    with a long history it takes long enough to look like a stall.  The
    plan's log is where the executor says what it is doing, so the audit
    says so there — and says how many tasks it is checking.
    """
    _write_facts(plan_dir, [
        {"kind": "task_started", "task_id": "t1"},
        {"kind": "task_completed", "task_id": "t1"},
    ])
    logger = _FakeLogger()
    tasks = [_FakeTask("t1"), _FakeTask("t2", status="failed")]
    agent = _agent(plan_dir, tasks, logger=logger)

    agent._audit_task_terminal_states()

    started = [e for e in logger.events if e[0] == "task_terminal_state_audit_started"]
    assert len(started) == 1
    event, _message, kwargs = started[0]
    assert kwargs.get("data") == {"audited": 1}


def test_the_audit_says_nothing_when_there_is_nothing_to_audit(plan_dir):
    """A plan with no completed task has no audit to announce."""
    logger = _FakeLogger()
    agent = _agent(plan_dir, [_FakeTask("t1", status="failed")], logger=logger)

    agent._audit_task_terminal_states()

    assert [e for e in logger.events if e[0] == "task_terminal_state_audit_started"] == []


# ---------------------------------------------------------------------------
# the index is a reader, not a writer
# ---------------------------------------------------------------------------


def test_the_index_reads_the_plan_it_is_asked_about(plan_dir, tmp_path):
    """The index is built from one plan's directory, and only that one."""
    other = tmp_path / "other-plan"
    other.mkdir()
    _write_facts(other, [
        {"kind": "task_started", "task_id": "t1"},
        {"kind": "task_completed", "task_id": "t1"},
    ])
    _write_facts(plan_dir, [
        {"kind": "task_started", "task_id": "t1"},
    ])

    index = build_facts_index(plan_dir)
    assert index.started("t1") is True
    assert index.completed("t1") is False
