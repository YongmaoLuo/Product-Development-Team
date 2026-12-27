"""The dispatcher acts on what actually happened to a task.

Why this file exists
--------------------
The eight states and the brake live in :mod:`retry_ledger` and are
pinned there.  What is pinned here is the **wiring**: that the dispatcher
asks the question at all, and that each answer reaches the schedule the
way it is supposed to.

Two of the answers change nothing on disk and everything about what runs
next, so they are the ones worth a test:

* a task whose ``completed`` row has no output evidence behind it goes
  back to ``pending`` — it is re-dispatched, not reported complete;
* a task the executor was stopped from on purpose is held out of the
  schedule **silently**: no re-launch, no alert, no question.  A
  declared stop is not an incident.

And one thing is pinned because it is easy to get wrong by accident: a
re-launch must not touch the workspace.  The audit's only git command is
the one that counts what the re-launch inherited.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, List, Optional

import pytest

import retry_ledger
from agent import (
    STALLED_RETRY_TIMEOUT_SECONDS,
    TERMINAL_STATE_DECISION_SOURCE,
    AutonomousAgent,
)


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


def _agent(plan_dir: Path, tasks, monkeypatch) -> AutonomousAgent:
    """An agent built without ``__init__``, holding only what the audit uses."""
    agent = AutonomousAgent.__new__(AutonomousAgent)
    agent.task_manager = _FakeTaskManager(tasks, plan_dir / "tasks.json")
    agent.plan_id = "plan-under-test"
    agent.logger = None
    agent._dispatcher_blocked = set()
    agent._session_task_completed_counts = {}
    agent._stalled_retry_timeouts = {}
    return agent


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
# a completed row with no output evidence is not a completion
# ---------------------------------------------------------------------------


def test_a_completed_row_with_no_output_is_redispatched(plan_dir, monkeypatch):
    """The records show it ran and it produced nothing: re-dispatch.

    This is the case the audit exists for — an executor cut off half way
    through a task has already written ``completed`` with ``commit_sha``
    NULL and no ``[task-<id>]`` commit anywhere.  The plan's fact file
    records the attempt, so there is a real attempt to judge and the
    verdict is ``completed_empty``.
    """
    _write_facts(plan_dir, [
        {"kind": "task_started", "task_id": "t1"},
        {"kind": "task_completed", "task_id": "t1"},
    ])
    task = _FakeTask("t1", status="completed")
    agent = _agent(plan_dir, [task], monkeypatch)
    summary = agent._audit_task_terminal_states()

    assert summary["audited"] == 1
    assert agent.task_manager.status_writes == [("t1", "pending")]
    assert task.status == "pending"
    assert summary["actions"]["t1"]["state"] == retry_ledger.STATE_COMPLETED_EMPTY
    assert summary["actions"]["t1"]["action"] == retry_ledger.ACTION_REDISPATCH


def test_a_completed_row_with_output_evidence_is_left_alone(plan_dir, monkeypatch):
    task = _FakeTask("t1", status="completed", commit_sha="a" * 40)
    agent = _agent(plan_dir, [task], monkeypatch)
    summary = agent._audit_task_terminal_states()

    assert summary["audited"] == 1
    assert agent.task_manager.status_writes == []
    assert task.status == "completed"
    assert "t1" not in summary["actions"]


def test_a_task_that_is_not_claimed_complete_is_not_audited(plan_dir, monkeypatch):
    task = _FakeTask("t1", status="failed")
    agent = _agent(plan_dir, [task], monkeypatch)
    summary = agent._audit_task_terminal_states()

    assert summary["audited"] == 0
    assert agent.task_manager.status_writes == []


# ---------------------------------------------------------------------------
# a declared stop is silent
# ---------------------------------------------------------------------------


def test_a_declared_stop_is_held_without_an_alert(plan_dir, monkeypatch):
    _write_crash(
        plan_dir, "20261108T120000000000Z",
        active_task_id="t1",
        death_class=retry_ledger.STATE_STOPPED_EXPECTED,
    )
    task = _FakeTask("t1", status="completed")
    agent = _agent(plan_dir, [task], monkeypatch)
    agent._request_terminal_state_decision = lambda *a, **k: pytest.fail(
        "a declared stop must not ask a human"
    )

    summary = agent._audit_task_terminal_states()

    assert summary["actions"]["t1"]["state"] == retry_ledger.STATE_STOPPED_EXPECTED
    assert summary["actions"]["t1"]["action"] == retry_ledger.ACTION_HOLD_FOR_RESUME
    assert agent.task_manager.status_writes == []
    assert "t1" in agent._dispatcher_blocked


# ---------------------------------------------------------------------------
# an unexpected kill re-launches once, then the brake stops it
# ---------------------------------------------------------------------------


def test_an_unexpected_kill_is_relaunched_once(plan_dir, monkeypatch):
    _write_crash(
        plan_dir, "20261108T120000000000Z",
        active_task_id="t1",
        death_class=retry_ledger.STATE_KILLED_UNEXPECTED,
    )
    task = _FakeTask("t1", status="completed")
    agent = _agent(plan_dir, [task], monkeypatch)

    summary = agent._audit_task_terminal_states()

    assert summary["actions"]["t1"]["state"] == retry_ledger.STATE_KILLED_UNEXPECTED
    assert summary["actions"]["t1"]["action"] == retry_ledger.ACTION_RETRY_ONCE
    assert agent.task_manager.status_writes == [("t1", "pending")]


def test_a_stall_is_relaunched_with_a_shorter_timeout(plan_dir, monkeypatch):
    _write_crash(
        plan_dir, "20261108T120000000000Z",
        active_task_id="t1",
        death_class=retry_ledger.STATE_STALLED,
    )
    task = _FakeTask("t1", status="completed")
    agent = _agent(plan_dir, [task], monkeypatch)

    summary = agent._audit_task_terminal_states()

    assert summary["actions"]["t1"]["action"] == (
        retry_ledger.ACTION_RETRY_ONCE_SHORTER_TIMEOUT
    )
    assert agent._stalled_retry_timeouts["t1"] == STALLED_RETRY_TIMEOUT_SECONDS
    assert agent._dispatch_timeout_for(task, 3600) == STALLED_RETRY_TIMEOUT_SECONDS


def test_the_dispatch_timeout_is_untouched_without_an_override(plan_dir, monkeypatch):
    task = _FakeTask("t1")
    agent = _agent(plan_dir, [task], monkeypatch)
    assert agent._dispatch_timeout_for(task, 3600) == 3600
    assert agent._dispatch_timeout_for(task, None) is None


def test_a_second_kill_inside_the_window_asks_a_human(plan_dir, monkeypatch):
    _write_crash(
        plan_dir, "20261108T120000000000Z",
        active_task_id="t1",
        death_class=retry_ledger.STATE_KILLED_UNEXPECTED,
    )
    # One kill already on the ledger; the audit's kill is the second, a
    # minute after the first — inside the window.
    retry_ledger.record_executor_kill(plan_dir, "t1", killed_at=1000.0)
    monkeypatch.setattr(retry_ledger.time, "time", lambda: 1060.0)

    task = _FakeTask("t1", status="completed")
    agent = _agent(plan_dir, [task], monkeypatch)
    asked: List[Any] = []
    agent._request_terminal_state_decision = (
        lambda t, v, d: asked.append((t.id, v.state, d.brake)) or "dec-1"
    )

    summary = agent._audit_task_terminal_states()

    assert summary["actions"]["t1"]["action"] == retry_ledger.ACTION_ALERT_AND_HITL
    assert asked == [("t1", retry_ledger.STATE_KILLED_UNEXPECTED,
                      retry_ledger.BRAKE_WINDOW)]
    assert agent.task_manager.status_writes == []
    assert "t1" in agent._dispatcher_blocked


def test_a_second_kill_outside_the_window_still_relaunches(plan_dir, monkeypatch):
    _write_crash(
        plan_dir, "20261108T120000000000Z",
        active_task_id="t1",
        death_class=retry_ledger.STATE_KILLED_UNEXPECTED,
    )
    retry_ledger.record_executor_kill(plan_dir, "t1", killed_at=1000.0)
    monkeypatch.setattr(
        retry_ledger.time, "time",
        lambda: 1000.0 + retry_ledger.RETRY_WINDOW_SECONDS + 1,
    )

    task = _FakeTask("t1", status="completed")
    agent = _agent(plan_dir, [task], monkeypatch)
    agent._request_terminal_state_decision = lambda *a, **k: pytest.fail(
        "outside the window the brake must not trip"
    )

    summary = agent._audit_task_terminal_states()

    assert summary["actions"]["t1"]["action"] == retry_ledger.ACTION_RETRY_ONCE
    assert agent.task_manager.status_writes == [("t1", "pending")]


def test_a_crash_asks_a_human_and_is_not_relaunched(plan_dir, monkeypatch):
    _write_crash(
        plan_dir, "20261108T120000000000Z",
        active_task_id="t1",
        death_class=retry_ledger.STATE_CRASHED,
    )
    task = _FakeTask("t1", status="completed")
    agent = _agent(plan_dir, [task], monkeypatch)
    asked: List[Any] = []
    agent._request_terminal_state_decision = (
        lambda t, v, d: asked.append(v.state) or "dec-1"
    )

    summary = agent._audit_task_terminal_states()

    assert summary["actions"]["t1"]["action"] == retry_ledger.ACTION_HITL
    assert asked == [retry_ledger.STATE_CRASHED]
    assert agent.task_manager.status_writes == []
    assert "t1" in agent._dispatcher_blocked


# ---------------------------------------------------------------------------
# the audit records what a re-launch inherited, and touches nothing
# ---------------------------------------------------------------------------


def test_a_relaunch_records_the_changes_it_inherited(plan_dir, monkeypatch, tmp_path):
    _write_crash(
        plan_dir, "20261108T120000000000Z",
        active_task_id="t1",
        death_class=retry_ledger.STATE_KILLED_UNEXPECTED,
    )
    task = _FakeTask("t1", status="completed", project_dir=str(tmp_path))
    agent = _agent(plan_dir, [task], monkeypatch)
    monkeypatch.setattr(
        retry_ledger, "count_uncommitted_changes", lambda _d: 2, raising=True,
    )

    agent._audit_task_terminal_states()

    records = retry_ledger.read_retry_records(plan_dir)
    assert len(records) == 1
    assert records[0]["task_id"] == "t1"
    assert records[0]["inherited_uncommitted_changes"] == 2
    assert records[0]["workspace_touched"] is False


def test_the_audit_never_runs_a_workspace_command(plan_dir, monkeypatch):
    """The audit's only git call against the tree is ``git status``.

    Anything that writes — ``stash``, ``checkout``, ``reset``, ``clean``
    — would throw away the half-finished work the re-launch exists to
    inherit.
    """
    _write_crash(
        plan_dir, "20261108T120000000000Z",
        active_task_id="t1",
        death_class=retry_ledger.STATE_KILLED_UNEXPECTED,
    )
    task = _FakeTask("t1", status="completed", project_dir=str(plan_dir))
    agent = _agent(plan_dir, [task], monkeypatch)

    import subprocess as _subprocess

    real_run = _subprocess.run
    seen: List[Any] = []

    def _spy(args, *a, **k):
        seen.append(list(args) if isinstance(args, (list, tuple)) else [args])
        return real_run(args, *a, **k)

    monkeypatch.setattr(_subprocess, "run", _spy)
    agent._audit_task_terminal_states()

    forbidden = {"stash", "checkout", "reset", "clean", "restore", "apply"}
    for argv in seen:
        if not argv or argv[0] != "git":
            continue
        assert not (set(argv[1:]) & forbidden), (
            f"the audit ran a workspace-writing git command: {argv}"
        )


# ---------------------------------------------------------------------------
# an answered question clears the count
# ---------------------------------------------------------------------------


def test_an_answered_question_clears_the_kill_count(plan_dir, monkeypatch):
    retry_ledger.record_executor_kill(plan_dir, "t1", killed_at=1000.0)
    retry_ledger.record_executor_kill(plan_dir, "t1", killed_at=1060.0)
    assert retry_ledger.read_task_entry(plan_dir, "t1")["consecutive_kills"] == 2

    class _Decision:
        source = TERMINAL_STATE_DECISION_SOURCE
        status = "answered"
        task_id = "t1"
        decision_id = "dec-1"

    import agent as agent_module

    monkeypatch.setattr(
        agent_module.hitl_service, "list_decisions", lambda plan_id: [_Decision()],
    )

    agent = _agent(plan_dir, [], monkeypatch)
    assert agent._consume_answered_terminal_state_decisions(plan_dir) == 1
    assert retry_ledger.read_task_entry(plan_dir, "t1")["consecutive_kills"] == 0


def test_a_pending_question_clears_nothing(plan_dir, monkeypatch):
    retry_ledger.record_executor_kill(plan_dir, "t1", killed_at=1000.0)

    class _Decision:
        source = TERMINAL_STATE_DECISION_SOURCE
        status = "pending"
        task_id = "t1"
        decision_id = "dec-1"

    import agent as agent_module

    monkeypatch.setattr(
        agent_module.hitl_service, "list_decisions", lambda plan_id: [_Decision()],
    )

    agent = _agent(plan_dir, [], monkeypatch)
    assert agent._consume_answered_terminal_state_decisions(plan_dir) == 0
    assert retry_ledger.read_task_entry(plan_dir, "t1")["consecutive_kills"] == 1


def test_a_question_from_another_source_clears_nothing(plan_dir, monkeypatch):
    retry_ledger.record_executor_kill(plan_dir, "t1", killed_at=1000.0)

    class _Decision:
        source = "executor_refiner"
        status = "answered"
        task_id = "t1"
        decision_id = "dec-1"

    import agent as agent_module

    monkeypatch.setattr(
        agent_module.hitl_service, "list_decisions", lambda plan_id: [_Decision()],
    )

    agent = _agent(plan_dir, [], monkeypatch)
    assert agent._consume_answered_terminal_state_decisions(plan_dir) == 0
    assert retry_ledger.read_task_entry(plan_dir, "t1")["consecutive_kills"] == 1


# ---------------------------------------------------------------------------
# an audit that cannot run must not crash the run
# ---------------------------------------------------------------------------


def test_an_audit_with_no_plan_directory_does_nothing(tmp_path, monkeypatch):
    agent = AutonomousAgent.__new__(AutonomousAgent)
    agent.task_manager = _FakeTaskManager([], None)
    agent.plan_id = "plan-under-test"
    agent.logger = None
    assert agent._audit_task_terminal_states() == {"audited": 0, "actions": {}}


# ---------------------------------------------------------------------------
# the fact file: dispatched, never dispatched, pre-flight skipped
# ---------------------------------------------------------------------------


def _write_facts(plan_dir: Path, facts) -> None:
    lines = [json.dumps(f) for f in facts]
    (plan_dir / "executor_facts.jsonl").write_text(
        "\n".join(lines) + ("\n" if lines else ""), encoding="utf-8"
    )


def test_a_task_with_no_facts_at_all_is_never_started(plan_dir, monkeypatch):
    """The fact file is there and names nothing: it was never dispatched."""
    _write_facts(plan_dir, [{"kind": "task_started", "task_id": "other"}])
    task = _FakeTask("t1", status="completed")
    agent = _agent(plan_dir, [task], monkeypatch)

    summary = agent._audit_task_terminal_states()

    assert summary["actions"]["t1"]["state"] == retry_ledger.STATE_NEVER_STARTED
    assert summary["actions"]["t1"]["action"] == retry_ledger.ACTION_REDISPATCH
    assert agent.task_manager.status_writes == [("t1", "pending")]


def test_a_preflight_skip_is_not_never_started(plan_dir, monkeypatch):
    """A ``task_completed`` with no ``task_started`` is the pre-flight skip.

    The skip is legitimate, so the task must not be re-classified as
    never dispatched.  It is still judged on output evidence alone, and
    with none it is ``completed_empty`` — a re-dispatch, which the
    pre-flight check will answer the same way again.
    """
    _write_facts(plan_dir, [{"kind": "task_completed", "task_id": "t1"}])
    task = _FakeTask("t1", status="completed")
    agent = _agent(plan_dir, [task], monkeypatch)

    summary = agent._audit_task_terminal_states()

    assert summary["actions"]["t1"]["state"] == retry_ledger.STATE_COMPLETED_EMPTY
    assert summary["actions"]["t1"]["state"] != retry_ledger.STATE_NEVER_STARTED


def test_a_preflight_skip_with_a_report_is_left_alone(plan_dir, monkeypatch, tmp_path):
    """The skip's deliverable is output evidence, so the row stands."""
    _write_facts(plan_dir, [{"kind": "task_completed", "task_id": "t1"}])
    report = tmp_path / "report.md"
    report.write_text("the audit\n", encoding="utf-8")
    task = _FakeTask(
        "t1", status="completed",
        deliverable="report", report_path=str(report), project_dir=str(tmp_path),
    )
    agent = _agent(plan_dir, [task], monkeypatch)

    summary = agent._audit_task_terminal_states()

    assert agent.task_manager.status_writes == []
    assert "t1" not in summary["actions"]


def test_a_missing_fact_file_never_reads_as_never_dispatched(plan_dir, monkeypatch):
    """A plan with no readable records must not have a task re-dispatched.

    Two answers must both be refused, and they are refused for the same
    reason — there is no record of an attempt to judge:

    * ``never_started``: "we cannot tell" must never become "it was never
      dispatched", which would re-dispatch every task of the plan.
    * ``completed_empty``: "we cannot find output evidence" must never
      become "we have evidence it produced nothing", which would
      re-execute a finished task and double-write its git checkpoint.

    A fact file that exists but holds no fact at all records nothing to
    judge either, and is treated the same way.  The recorded completion
    stands and carries ``completed_unverified`` for audit.
    """
    for facts in (None, []):
        if facts is None:
            # No fact file at all.
            facts_file = plan_dir / "executor_facts.jsonl"
            if facts_file.exists():
                facts_file.unlink()
        else:
            _write_facts(plan_dir, facts)

        task = _FakeTask("t1", status="completed")
        agent = _agent(plan_dir, [task], monkeypatch)

        summary = agent._audit_task_terminal_states()

        assert summary["audited"] == 1
        assert summary["actions"]["t1"]["state"] != retry_ledger.STATE_NEVER_STARTED
        assert (
            summary["actions"]["t1"]["state"]
            != retry_ledger.STATE_COMPLETED_EMPTY
        )
        assert (
            summary["actions"]["t1"]["state"]
            == retry_ledger.STATE_COMPLETED_UNVERIFIED
        )
        assert summary["actions"]["t1"]["action"] == retry_ledger.ACTION_CONTINUE
        # The whole point: a finished task is not put back in the schedule.
        assert agent.task_manager.status_writes == []
        assert task.status == "completed"


# ---------------------------------------------------------------------------
# the read-only sentinel
# ---------------------------------------------------------------------------


def test_a_read_only_task_is_left_alone(plan_dir, monkeypatch):
    """A task that declares it changes no file is not re-dispatched.

    This is the 2026-12-26 shape end to end: the shutdown SIGKILLed
    the executor while the task was running, and the task is
    ``["__NO_FILE_CHANGES__"]`` — it hands back an answer, not a diff.
    It has no commit and no report file, so the terminal-state audit
    used to read "no output evidence", call it ``killed_unexpected``
    and put it back in the queue, once per audit, until the brake
    tripped and a human was asked about a task the server had taken
    down on its way out.
    """
    _write_facts(plan_dir, [
        {"kind": "task_started", "task_id": "t1"},
        {"kind": "task_completed", "task_id": "t1"},
    ])
    task = _FakeTask(
        "t1", status="completed", files_to_modify=["__NO_FILE_CHANGES__"],
    )
    agent = _agent(plan_dir, [task], monkeypatch)
    agent._request_terminal_state_decision = lambda *a, **k: pytest.fail(
        "a read-only task must not ask a human"
    )

    summary = agent._audit_task_terminal_states()

    assert summary["audited"] == 1
    assert agent.task_manager.status_writes == []
    assert task.status == "completed"
    assert "t1" not in summary["actions"]


def test_a_task_that_is_not_read_only_keeps_the_old_verdict(plan_dir, monkeypatch):
    """The control: only the exact sentinel counts.

    A task that names real files has the old verdict, and so does a
    task that declares the *unknown* sentinel — that one says "I do not
    know what I touch", which is the opposite of "I touch nothing".
    """
    for files_to_modify in (None, ["src/app.py"], ["__UNKNOWN_MODIFICATIONS__"]):
        _write_facts(plan_dir, [
            {"kind": "task_started", "task_id": "t1"},
            {"kind": "task_completed", "task_id": "t1"},
        ])
        task = _FakeTask(
            "t1", status="completed", files_to_modify=files_to_modify,
        )
        agent = _agent(plan_dir, [task], monkeypatch)

        summary = agent._audit_task_terminal_states()

        assert summary["actions"]["t1"]["state"] == (
            retry_ledger.STATE_COMPLETED_EMPTY
        ), files_to_modify
        assert agent.task_manager.status_writes == [("t1", "pending")]
