"""A green pre-flight is a terminal state, not a reason to look for a commit.

Why this file exists
--------------------
The executor runs a task's own ``test_command`` against the current tree
before it spawns a sub-agent.  When that command exits 0 the work the
task was supposed to do is already on disk in a passing state, so the
task is completed **without** a sub-agent and **without** a commit —
there was nothing left to change.

The terminal-state audit read that shape the way it reads every other
completed task: "completed, no ``commit_sha``, no ``[task-<id>]``
commit, no deliverable" — which is exactly the shape of an attempt that
was cut off.  It therefore re-dispatched the task.  The task was
dispatched again, the pre-flight was green again, the task was completed
again with no commit again, and the audit re-dispatched it again.  The
loop never drained, and the plan ended in ``failed`` with the tasks
still pending.

So the pre-flight's own verdict has to reach the terminal evidence: a
green pre-flight **is** the output evidence for that task, because the
command that passed is the task's own acceptance gate, run against the
tree the task was going to work in.  What this file pins is that the
verdict travels all the way from the gate to the classification, and
that nothing else moved:

* the green pre-flight classifies as ``completed`` and is not
  re-dispatched — with a commit and without one;
* the ``completed_empty`` rule is untouched: a task that ran and left
  nothing behind is still re-dispatched;
* the ``completed_unverified`` rule is untouched: records that cannot be
  read are still not a verdict, and are still not a re-dispatch;
* the four pre-flight gates are still shut — a check that cannot be
  delivered, or cannot report failure, still answers "not applicable"
  and never "already done".
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import List, Optional
from unittest.mock import MagicMock

import pytest

import agent as agent_module
from agent import AutonomousAgent
from retry_ledger import (
    ACTION_CONTINUE,
    ACTION_REDISPATCH,
    STATE_COMPLETED,
    STATE_COMPLETED_EMPTY,
    STATE_COMPLETED_UNVERIFIED,
    TaskEvidence,
    classify_terminal_state,
    has_output_evidence,
)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


class _FakeTask:
    """The subset of ``SubTask`` the audit and the executor read."""

    def __init__(self, task_id, status="completed", **fields):
        self.id = task_id
        self.status = status
        self.project_dir = fields.get("project_dir")
        self.commit_sha = fields.get("commit_sha")
        self.deliverable = fields.get("deliverable", "code")
        self.report_path = fields.get("report_path")
        self.verification_only = fields.get("verification_only", False)
        self.test_command = fields.get("test_command", "")
        self.test_commands = fields.get("test_commands", [])
        self.title = fields.get("title", f"task {task_id}")
        self.description = fields.get("description", "")
        self.failure_reason = None
        self.updated_time = None
        self.model_type = fields.get("model_type", "medium")
        self.depends_on = fields.get("depends_on", [])
        self.files_to_modify = fields.get("files_to_modify", [])
        self.provider = fields.get("provider")
        self.task_group = fields.get("task_group")
        self.breakdown_count = 0


class _FakeTaskManager:
    """A task manager that records the status writes it is asked for."""

    def __init__(self, tasks, tasks_file):
        self.tasks = tasks
        self.tasks_file = tasks_file
        self.status_writes: List[tuple] = []
        self.failure_writes: List[tuple] = []

    def update_task_status(self, task_id, status):
        self.status_writes.append((task_id, status))
        for task in self.tasks:
            if task.id == task_id:
                task.status = status

    def record_task_failure(self, task_id, reason):
        self.failure_writes.append((task_id, reason))


def _agent(plan_dir: Path, tasks, project_dir: Optional[Path] = None) -> AutonomousAgent:
    """An agent built without ``__init__``, holding only what is used."""
    agent = AutonomousAgent.__new__(AutonomousAgent)
    agent.task_manager = _FakeTaskManager(tasks, plan_dir / "tasks.json")
    agent.plan_id = "plan-under-test"
    agent.logger = None
    agent.project_dir = project_dir
    agent._dispatcher_blocked = set()
    agent._session_task_completed_counts = {}
    agent._stalled_retry_timeouts = {}
    agent.coding_tool = MagicMock()
    agent.config = MagicMock()
    agent.config.executor_system_prompt = ""
    agent.retry_manager = MagicMock()
    agent.executor = MagicMock()
    agent.executor.had_previous_timeout = MagicMock(return_value=False)
    agent.subagent_cfg = None
    # The scheduler's view is the list the load produced: the tasks that
    # were not terminal *at load time*.  It is not refreshed inside the
    # layer loop, so a task that finishes keeps its place in the list
    # and is filtered out by its current status instead.
    agent._active_tasks = [
        task for task in tasks
        if task.status not in ("completed", "failed", "skipped")
    ]
    return agent


def _write_facts(plan_dir: Path, facts) -> None:
    lines = [json.dumps(f) for f in facts]
    (plan_dir / "executor_facts.jsonl").write_text(
        "\n".join(lines) + ("\n" if lines else ""), encoding="utf-8"
    )


def _read_facts(plan_dir: Path) -> List[dict]:
    path = plan_dir / "executor_facts.jsonl"
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


@pytest.fixture()
def plan_dir(tmp_path: Path) -> Path:
    plan = tmp_path / "plan"
    plan.mkdir()
    (plan / "tasks.json").write_text("{}", encoding="utf-8")
    return plan


# ---------------------------------------------------------------------------
# ①  a green pre-flight is a completion
# ---------------------------------------------------------------------------


def test_a_green_preflight_is_a_completion_not_a_re_dispatch():
    """The pre-flight's own verdict is output evidence.

    No commit, no deliverable, not audit-shaped — and still
    ``completed``.  Before this, the classifier could only see "no
    commit" here and answered ``completed_empty``, which re-dispatches.
    """
    verdict = classify_terminal_state(
        TaskEvidence(
            task_id="t1",
            commit_sha=None,
            has_task_commit=False,
            deliverable="code",
            verification_only=False,
            preflight_passed=True,
        )
    )
    assert verdict.state == STATE_COMPLETED
    assert verdict.action == ACTION_CONTINUE
    assert verdict.action != ACTION_REDISPATCH


def test_a_green_preflight_without_a_commit_is_still_not_re_dispatched():
    """The commit is not what makes the completion — the gate is.

    This is the shape the incident had: a task whose work was already
    on disk, completed by the pre-flight, with nothing to commit.
    """
    evidence = TaskEvidence(
        task_id="t2",
        commit_sha=None,
        has_task_commit=False,
        deliverable="code",
        verification_only=False,
        preflight_passed=True,
    )
    assert has_output_evidence(evidence) is True
    verdict = classify_terminal_state(evidence)
    assert verdict.state == STATE_COMPLETED
    assert verdict.action == ACTION_CONTINUE


def test_the_preflight_verdict_is_carried_in_the_verdict_evidence():
    """The verdict says *why* the task is completed.

    A reader that has only the verdict must be able to tell a
    pre-flight completion from a commit.
    """
    verdict = classify_terminal_state(
        TaskEvidence(task_id="t1", preflight_passed=True)
    )
    assert verdict.evidence["preflight_passed"] is True
    assert verdict.evidence["has_task_commit"] is False
    assert verdict.evidence["commit_sha"] is None


# ---------------------------------------------------------------------------
# the rules this change must NOT weaken
# ---------------------------------------------------------------------------


def test_a_task_that_ran_and_produced_nothing_is_still_re_dispatched():
    """``completed_empty`` is untouched.

    The pre-flight is one shape of output evidence, not a licence to
    call everything output evidence: a task that really ran, really
    committed nothing and left no deliverable is still re-dispatched.
    """
    verdict = classify_terminal_state(
        TaskEvidence(task_id="t1", ever_dispatched=True)
    )
    assert verdict.state == STATE_COMPLETED_EMPTY
    assert verdict.action == ACTION_REDISPATCH
    assert has_output_evidence(
        TaskEvidence(task_id="t1", ever_dispatched=True)
    ) is False


def test_records_that_cannot_be_read_stay_completed_unverified():
    """"We cannot tell" is still not "it produced nothing".

    The records could not be read at all, so there is no evidence of an
    attempt that produced nothing.  The recorded completion stands, it
    is marked for audit, and the task is **not** put back in the
    schedule.
    """
    verdict = classify_terminal_state(
        TaskEvidence(
            task_id="t1",
            ever_dispatched=True,
            dispatch_records_available=False,
        )
    )
    assert verdict.state == STATE_COMPLETED_UNVERIFIED
    assert verdict.action == ACTION_CONTINUE
    assert verdict.action != ACTION_REDISPATCH


def test_an_unreadable_record_never_becomes_a_preflight_pass():
    """The gate's verdict is read from the record, never assumed.

    A record that cannot be read cannot say "the pre-flight passed",
    so it cannot turn into output evidence — and the task is still
    ``completed_unverified``, not ``completed_empty``.
    """
    evidence = TaskEvidence(
        task_id="t1",
        ever_dispatched=True,
        dispatch_records_available=False,
        preflight_passed=False,
    )
    assert has_output_evidence(evidence) is False
    verdict = classify_terminal_state(evidence)
    assert verdict.state == STATE_COMPLETED_UNVERIFIED


# ---------------------------------------------------------------------------
# ②  the wiring: the audit reads the verdict the gate wrote
# ---------------------------------------------------------------------------


def test_the_audit_leaves_a_preflight_completion_alone(plan_dir):
    """The completed row of a pre-flight task is not re-dispatched.

    The fact file carries the flag the gate wrote with the completion;
    the audit reads it and leaves the task completed.
    """
    _write_facts(
        plan_dir,
        [
            {"kind": "task_completed", "task_id": "t1", "preflight_passed": True},
        ],
    )
    task = _FakeTask("t1", status="completed")
    agent = _agent(plan_dir, [task])

    summary = agent._audit_task_terminal_states()

    assert summary["audited"] == 1
    assert agent.task_manager.status_writes == []
    assert task.status == "completed"
    assert "t1" not in summary["actions"]


def test_the_audit_still_re_dispatches_a_task_that_produced_nothing(plan_dir):
    """The rule the incident broke is back in force.

    ``task_started`` + ``task_completed`` with **no** pre-flight flag:
    the attempt really ran and really left nothing behind, so it goes
    back into the schedule.
    """
    _write_facts(
        plan_dir,
        [
            {"kind": "task_started", "task_id": "t1"},
            {"kind": "task_completed", "task_id": "t1"},
        ],
    )
    task = _FakeTask("t1", status="completed")
    agent = _agent(plan_dir, [task])

    summary = agent._audit_task_terminal_states()

    assert summary["actions"]["t1"]["state"] == STATE_COMPLETED_EMPTY
    assert summary["actions"]["t1"]["action"] == ACTION_REDISPATCH
    assert agent.task_manager.status_writes == [("t1", "pending")]


def test_the_audit_does_not_re_dispatch_when_the_records_cannot_be_read(plan_dir):
    """No fact file at all → nothing can be concluded → not a re-dispatch."""
    task = _FakeTask("t1", status="completed")
    agent = _agent(plan_dir, [task])

    summary = agent._audit_task_terminal_states()

    assert summary["actions"]["t1"]["state"] == STATE_COMPLETED_UNVERIFIED
    assert summary["actions"]["t1"]["action"] == ACTION_CONTINUE
    assert agent.task_manager.status_writes == []


# ---------------------------------------------------------------------------
# ③  the emission: the gate writes its verdict with the completion
# ---------------------------------------------------------------------------


def _wire_the_boundary(monkeypatch, plan_dir: Path) -> None:
    """Let the boundary write a real fact row, without the state DB.

    The routing row is what tells the boundary which generation and
    which sequence number the fact belongs to; the state database is
    where the fact is *applied*.  Neither is under test here — the fact
    file is — so both are stubbed and the fact row is real.
    """
    monkeypatch.setattr(
        agent_module,
        "_plan_routing_position",
        lambda plan_id: {"phase": "executing", "epoch": 1, "seq_start": 0},
    )
    monkeypatch.setattr(
        agent_module,
        "apply_task_boundary_fact",
        lambda plan_id, **kwargs: MagicMock(ok=True),
    )


def test_the_preflight_skip_writes_its_verdict_with_the_completion(
    plan_dir, tmp_path, monkeypatch
):
    """The flag rides on the same fact row as the completion.

    One atomic append, so the decision and its reason can never be
    separated by a crash in between.
    """
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    (project_dir / "feature.txt").write_text("done\n", encoding="utf-8")

    task = _FakeTask(
        "t1",
        status="pending",
        test_command="test -f feature.txt",
        project_dir=str(project_dir),
    )
    agent = _agent(plan_dir, [task], project_dir=project_dir)
    _wire_the_boundary(monkeypatch, plan_dir)

    assert agent._execute_task_with_retry(task, max_retries=1) is True

    facts = _read_facts(plan_dir)
    completions = [f for f in facts if f.get("kind") == "task_completed"]
    assert len(completions) == 1, facts
    assert completions[0]["task_id"] == "t1"
    assert completions[0].get("preflight_passed") is True
    # The sub-agent was never spawned.
    agent.coding_tool.query.assert_not_called()


def test_a_red_preflight_runs_the_subagent_and_writes_no_flag(
    plan_dir, tmp_path, monkeypatch
):
    """A red gate is not a completion: the work still has to be done."""
    project_dir = tmp_path / "project"
    project_dir.mkdir()

    task = _FakeTask(
        "t1",
        status="pending",
        test_command="false",
        project_dir=str(project_dir),
    )
    agent = _agent(plan_dir, [task], project_dir=project_dir)
    _wire_the_boundary(monkeypatch, plan_dir)
    agent.coding_tool.query = MagicMock(return_value="no real test result")

    agent._execute_task_with_retry(task, max_retries=1)

    agent.coding_tool.query.assert_called_once()
    completions = [
        f for f in _read_facts(plan_dir) if f.get("kind") == "task_completed"
    ]
    for completion in completions:
        assert completion.get("preflight_passed") is not True


# ---------------------------------------------------------------------------
# ④  the four gates stay shut
# ---------------------------------------------------------------------------


def test_no_test_command_is_not_applicable(tmp_path):
    """No ``test_command`` → the check is undeliverable → ``None``."""
    agent = _agent(tmp_path, [], project_dir=tmp_path)
    task = _FakeTask("t1", test_command="")
    assert agent._preflight_test_command_skip(task) is None


def test_no_project_dir_is_not_applicable(tmp_path):
    """No ``project_dir`` → the check is undeliverable → ``None``."""
    agent = _agent(tmp_path, [], project_dir=Path("/nonexistent/does/not/exist"))
    task = _FakeTask("t1", test_command="true")
    assert agent._preflight_test_command_skip(task) is None


def test_an_audit_shaped_task_is_not_applicable(tmp_path):
    """An audit task's shell probes are a no-op on a clean tree."""
    agent = _agent(tmp_path, [], project_dir=tmp_path)
    task = _FakeTask("t1", test_command="true", verification_only=True)
    assert agent._preflight_test_command_skip(task) is None


def test_a_command_that_cannot_report_failure_is_not_applicable(tmp_path):
    """A pipeline's exit code is its **last** stage's.

    ``… | tee log`` can only ever exit 0, so it can never say "the
    work is missing".  The answer is "not applicable", never "already
    done".
    """
    agent = _agent(tmp_path, [], project_dir=tmp_path)
    task = _FakeTask(
        "t1",
        test_command="pytest -q | tee /tmp/pdt-preflight-gate.log",
    )
    assert agent._preflight_test_command_skip(task) is None


def test_a_vacuous_pass_is_not_applicable(tmp_path):
    """Exit 0 without running a test is not evidence of anything.

    A runner filter that names a test that does not exist collects
    nothing and still exits 0, so the exit code says only that nothing
    was executed.  The answer is "not applicable", never "already
    done".
    """
    agent = _agent(tmp_path, [], project_dir=tmp_path)
    task = _FakeTask(
        "t1",
        test_command='echo "collected 0 items" && exit 0',
    )
    assert agent._preflight_test_command_skip(task) is None


def test_a_red_gate_says_no_not_not_applicable(tmp_path):
    """The gate still reports "the work is missing" when it can."""
    agent = _agent(tmp_path, [], project_dir=tmp_path)
    task = _FakeTask("t1", test_command="false")
    assert agent._preflight_test_command_skip(task) is False


def test_a_green_gate_says_yes(tmp_path):
    """The gate still reports "already done" when it can."""
    agent = _agent(tmp_path, [], project_dir=tmp_path)
    task = _FakeTask("t1", test_command="true")
    assert agent._preflight_test_command_skip(task) is True


# ---------------------------------------------------------------------------
# ⑤  the real shape: A committed X, B wants the same X
# ---------------------------------------------------------------------------


def _git(project_dir: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=str(project_dir),
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def test_the_real_shape_no_longer_loops(plan_dir, tmp_path, monkeypatch):
    """Task A committed X; task B's gate is green because X is there.

    This is the shape that closed the loop: B wants to make X, A has
    already made X, B's own ``test_command`` is therefore green before
    B is ever dispatched, B is completed with nothing to commit — and
    the audit used to send B straight back into the schedule, forever.

    Here the whole path runs for real: the gate runs B's command in the
    project, the completion is written to the plan's fact file, and the
    audit reads it back.  B ends up completed and **stays** completed.
    """
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    _git(project_dir, "init", "-q")
    _git(project_dir, "config", "user.email", "pdt@example.invalid")
    _git(project_dir, "config", "user.name", "PDT")
    (project_dir / "feature.txt").write_text("X\n", encoding="utf-8")
    _git(project_dir, "add", "feature.txt")
    _git(project_dir, "commit", "-q", "-m", "[task-A] add feature.txt")

    task_a = _FakeTask(
        "A",
        status="completed",
        project_dir=str(project_dir),
    )
    task_b = _FakeTask(
        "B",
        status="pending",
        test_command="grep -q X feature.txt",
        project_dir=str(project_dir),
    )
    agent = _agent(plan_dir, [task_a, task_b], project_dir=project_dir)
    _wire_the_boundary(monkeypatch, plan_dir)

    # B is dispatched: the gate runs B's own command and it is green.
    assert agent._execute_task_with_retry(task_b, max_retries=1) is True
    assert task_b.status == "completed"

    # A committed X, so A is a completion for the ordinary reason.
    # B completed through the gate, with nothing to commit.
    completions = {
        f["task_id"]: f
        for f in _read_facts(plan_dir)
        if f.get("kind") == "task_completed"
    }
    assert completions["B"].get("preflight_passed") is True

    # The audit runs, and neither task goes back into the schedule.
    agent.task_manager.status_writes.clear()
    summary = agent._audit_task_terminal_states()

    assert agent.task_manager.status_writes == []
    assert task_a.status == "completed"
    assert task_b.status == "completed"
    assert "B" not in summary["actions"]

    # B really left the "to be dispatched" set: the scheduler's own
    # view excludes a terminal task, and the audit did not put it back.
    scheduled = {t.id for t in agent._get_active_tasks_for_scheduling()}
    assert "B" not in scheduled

    # And the second round of the same loop changes nothing: B is still
    # completed, still not re-dispatched.  The loop is closed.
    agent.task_manager.status_writes.clear()
    agent._audit_task_terminal_states()
    assert agent.task_manager.status_writes == []
