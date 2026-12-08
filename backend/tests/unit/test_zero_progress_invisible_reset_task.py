"""A task that was terminal when the plan loaded must still be visible to
the zero-progress detector.

The contradiction this pins down
-------------------------------
A mock perpetual plan (2026-12-08 02:19-02:21 UTC) re-dispatched the same
three tasks three times and stopped with ``zero_progress`` each time.  The
executor log shows the tasks genuinely completed::

    [repair-27] task_preflight_test_command: pre-flight test_command PASSED
    Pre-flight test_command passed for task [repair-27]; skipping subagent invocation.
    layer_completed: Completed layer with 1 task(s)
    layer_zero_progress: Layer with task(s) ['repair-27'] changed no task state

and ``executor_facts.jsonl`` carries a ``task_completed`` fact for each one.
The detector still called every one of those layers quiet.

Why the two can disagree
------------------------
The detector compares two snapshots of the *schedulable* view
(:meth:`AutonomousAgent._get_active_tasks_for_scheduling` +
:func:`progress_guard.task_progress_snapshot`).  That view is
``self._active_tasks`` — a list **frozen at load time**
(``agent.py:4729``) that holds only the tasks which were NON-TERMINAL
when ``tasks.json`` was read.

A task that was recorded ``completed`` in the persisted runtime state is
filtered out of that list (``agent.py:4723``).  The terminal-state audit
(:meth:`AutonomousAgent._audit_task_terminal_states`) later re-launches
such a task — ``agent.py:8031`` resets it to ``pending`` — and because
``self._all_tasks`` holds the *same* ``SubTask`` objects, the task becomes
schedulable again and really runs to ``completed``.

But ``self._active_tasks`` is never re-derived.  The task is therefore
absent from **both** snapshots: its ``pending -> completed`` transition is
invisible, the two snapshots compare equal, and a layer that did real work
is counted as a quiet layer.

The gate only falls back to ``task_manager.tasks`` when ``_active_tasks``
is *empty* — one non-terminal task elsewhere in the plan is enough to
keep the stale list in charge.

The contracts pinned here
-------------------------
  1. ``test_snapshots_differ_after_a_real_pending_to_completed_transition``
     The literal claim: after a real ``pending -> completed`` transition
     the two snapshots must differ.
  2. ``test_real_completion_is_visible_to_the_progress_detector``
     Through the real dispatch loop: a layer that really completes a
     task must not be reported as a zero-progress layer.
  3. ``test_run_does_not_stop_with_zero_progress_after_real_completions``
     The production shape: three invisible tasks in a row must not stop
     the run with ``zero_progress``.
  4. ``test_completion_of_a_task_pending_at_load_is_visible``
     The negative control — the same scenario without the persisted
     ``completed`` status is green today, so the tests above fail on the
     defect and not on the setup.

Tests 1-3 drive the real ``_load_tasks`` / ``_audit_task_terminal_states``
/ ``update_task_status`` / ``_run_async`` code paths, so the assertions
are about the production machinery, not about a re-implementation of it.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


#: The directory the plan's ``tasks.json`` lives in.  A real plan id
#: (not a pytest tmp dir name) keeps the plan-id derivation on its
#: normal path.
_PLAN_DIR_NAME = "plan-under-test"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _LogRecorder:
    """Collects the structured events the agent writes."""

    def __init__(self) -> None:
        self.events = []

    def _record(self, level):
        def _fn(event, message, **kwargs):
            self.events.append({
                "level": level.upper(),
                "event": event,
                "message": message,
                "data": kwargs.get("data"),
            })
        return _fn

    def __getattr__(self, name):
        if name in ("info", "warning", "error", "debug", "critical"):
            return self._record(name)
        raise AttributeError(name)

    def names(self):
        return [e["event"] for e in self.events]

    def messages(self):
        return [e["message"] for e in self.events]

    def data_for(self, event):
        for entry in self.events:
            if entry["event"] == event:
                return entry["data"]
        return None

    def count(self, event):
        return self.names().count(event)

    def messages_for(self, event):
        return [e["message"] for e in self.events if e["event"] == event]


class _RecordingController:
    """Provider-slot stub — no provider is contacted in these tests."""

    def __init__(self) -> None:
        self.acquired = []
        self.released = []

    async def acquire(self, provider: str) -> None:
        self.acquired.append(provider)

    def release(self, provider: str) -> None:
        self.released.append(provider)


def _git_init(project_dir: Path) -> None:
    """Init a real git repo so ``GitManager`` can bind to it.

    ``AutonomousAgent.__init__`` constructs a ``GitManager``, which
    refuses to bind to a directory that is not inside a git repository.
    """
    project_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "--initial-branch=main"],
        cwd=str(project_dir), capture_output=True, text=True, check=False,
    )
    if not (project_dir / ".git").exists():
        subprocess.run(
            ["git", "init"],
            cwd=str(project_dir), capture_output=True, text=True, check=True,
        )
    for key, value in (
        ("user.email", "test@example.com"),
        ("user.name", "Test User"),
    ):
        subprocess.run(
            ["git", "config", key, value],
            cwd=str(project_dir), capture_output=True, text=True, check=False,
        )


def _task(task_id: str, depends_on=None) -> dict:
    """A read-only task — it takes no file lock, so the dispatcher
    test never touches the OS lock machinery.

    ``test_command`` is ``true``, which is what makes the production
    pre-flight path (``agent.py:8312``) take the "the work is already
    there" branch: the task is marked completed by
    ``agent.py:8331`` without a sub-agent ever running.
    """
    return {
        "id": task_id,
        "title": f"task {task_id}",
        "description": "implements the declared behaviour",
        "test_command": "true",
        "depends_on": list(depends_on or []),
        "files_to_modify": [],
    }


def _make_agent(tmp_path, logger, tasks):
    """Build an agent bound to a plan directory under ``tmp_path``."""
    from agent import AutonomousAgent
    from config import AgentConfig

    plan_dir = tmp_path / _PLAN_DIR_NAME
    plan_dir.mkdir(parents=True, exist_ok=True)

    tasks_file = plan_dir / "tasks.json"
    tasks_file.write_text(
        json.dumps({"requirement": "zero progress spec", "tasks": tasks}, indent=2),
        encoding="utf-8",
    )

    agent = AutonomousAgent(
        requirement="zero progress spec",
        project_dir=tmp_path,
        coding_tool=None,
        config=AgentConfig(planner_system_prompt="spec", max_retries=1),
        logger=logger,
        tasks_file=tasks_file,
    )
    return agent, plan_dir


def _record_completed_fact(plan_dir: Path, task_id: str) -> None:
    """Write the ``task_completed`` fact a previous run left behind.

    The terminal-state audit reads this file to decide whether a task
    that claims to be ``completed`` ever ran at all.  With the fact
    present and no output evidence on disk, the audit classifies the
    task ``completed_empty`` and re-launches it — which is exactly what
    the production run did to ``repair-27``/``28``/``29``.
    """
    (plan_dir / "executor_facts.jsonl").write_text(
        json.dumps({
            "ts": "2026-12-08T02:19:54Z",
            "kind": "task_completed",
            "task_id": task_id,
        }) + "\n",
        encoding="utf-8",
    )


def _seed_persisted_status(agent, task_id: str, status: str) -> None:
    """Persist ``status`` for ``task_id`` the way a previous run did.

    ``_load_tasks`` hydrates each task's status from
    ``plan_execution.task_progress`` (``agent.py:4268``), so this is what
    makes the task TERMINAL when the plan is loaded — and therefore
    absent from ``self._active_tasks``.
    """
    repo = agent._get_task_progress_repository()
    repo.update_task(agent.plan_id, task_id, {"status": status})


@pytest.fixture(autouse=True)
def _hermetic_state_db(tmp_path, monkeypatch):
    """Point ``state.db`` at a per-test file.

    ``plan_id`` is the SQLite key for the runtime-status rows, and the
    default database is shared by every test in the process.  A row
    leaked from another test would hydrate into this one and change
    what the dispatcher sees.
    """
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(tmp_path / "state.db"))


@pytest.fixture(autouse=True)
def _guard_knobs(monkeypatch):
    """The production limit, and no wait between layers.

    The limit and the backoff are the guard's documented knobs
    (``PDT_ZERO_PROGRESS_MAX_LAYERS`` / ``PDT_ZERO_PROGRESS_BACKOFF_SECONDS``).
    Setting them through the environment is what a deployment does, and
    it keeps the test honest: the loop reads the same knobs a
    production run reads.
    """
    monkeypatch.setenv("PDT_ZERO_PROGRESS_MAX_LAYERS", "3")
    monkeypatch.setenv("PDT_ZERO_PROGRESS_BACKOFF_SECONDS", "0")


# ---------------------------------------------------------------------------
# 1. The literal claim: the two snapshots must differ
# ---------------------------------------------------------------------------


def test_snapshots_differ_after_a_real_pending_to_completed_transition(tmp_path):
    """A real ``pending -> completed`` transition must change the snapshot.

    The two snapshots are taken exactly the way the dispatcher takes
    them: through :meth:`_get_active_tasks_for_scheduling` and
    :func:`progress_guard.task_progress_snapshot`.  The transition is
    written by the production write-back — the same
    ``task_manager.update_task_status(task.id, "completed")`` call that
    ``agent.py:8331`` makes after a passing pre-flight.

    If the two snapshots still compare equal, the guard will count this
    layer as quiet even though the plan's state moved.
    """
    from progress_guard import task_progress_snapshot

    _git_init(tmp_path)
    logger = _LogRecorder()
    agent, plan_dir = _make_agent(
        tmp_path, logger, [_task("1"), _task("2", depends_on=["1"])],
    )
    agent._provider_controller = _RecordingController()

    # The state a crashed executor leaves behind: the task is recorded
    # completed and it left a ``task_completed`` fact, but no output.
    _seed_persisted_status(agent, "1", "completed")
    _record_completed_fact(plan_dir, "1")

    # The real load: task 1 is terminal, so it is filtered out of
    # ``self._active_tasks`` (agent.py:4723) and only task 2 is left.
    agent._load_tasks()

    # The real audit re-launches it (agent.py:8031).
    audit = agent._audit_task_terminal_states()
    assert audit.get("actions", {}).get("1", {}).get("action") == "redispatch", (
        "the audit must re-launch the task — this is what the production "
        f"run did to repair-27. Got: {audit!r}"
    )
    assert agent.task_manager.tasks[0].status == "pending", (
        "the re-launched task must be pending again. Got: "
        f"{agent.task_manager.tasks[0].status!r}"
    )

    before = task_progress_snapshot(agent._get_active_tasks_for_scheduling())

    # The production write-back (agent.py:8331).
    agent.task_manager.update_task_status("1", "completed")

    after = task_progress_snapshot(agent._get_active_tasks_for_scheduling())

    assert before != after, (
        "a task that really went pending -> completed must change the "
        "progress snapshot. The task is absent from the compared view "
        f"(self._active_tasks), so the transition is invisible. "
        f"before={before!r} after={after!r}"
    )


# ---------------------------------------------------------------------------
# 2. Through the real dispatch loop
# ---------------------------------------------------------------------------


def test_real_completion_is_visible_to_the_progress_detector(tmp_path):
    """The task the layer really completed must show up in the snapshot.

    Task ``1`` is recorded ``completed`` in the persisted runtime state,
    so the load filters it out of ``self._active_tasks``.  The
    terminal-state audit re-launches it (``agent.py:8031``) and the
    pre-flight path completes it for real (``agent.py:8331``).  Task
    ``2`` is the non-terminal task that keeps the stale
    ``self._active_tasks`` list in charge of the comparison.

    A completion is durable work: the detector must see it.  If the two
    snapshots compare equal, the guard will count this layer as quiet
    and the run will stop with ``zero_progress`` while it is in fact
    making progress.
    """
    _git_init(tmp_path)
    logger = _LogRecorder()
    agent, plan_dir = _make_agent(
        tmp_path, logger, [_task("1"), _task("2", depends_on=["1"])],
    )
    agent._provider_controller = _RecordingController()

    _seed_persisted_status(agent, "1", "completed")
    _record_completed_fact(plan_dir, "1")

    asyncio.run(agent._run_async(max_tasks=10))

    # The task really ran and really completed.
    assert agent.task_manager.tasks[0].status == "completed", (
        "task 1 must really be completed — the pre-flight path marks it "
        f"completed. Got: {agent.task_manager.tasks[0].status!r}"
    )
    assert logger.count("task_preflight_test_command") == 2, (
        "both tasks must have run through the production pre-flight "
        f"path. Got: {logger.count('task_preflight_test_command')}"
    )

    # And the detector must have seen it.
    assert logger.count("layer_zero_progress") == 0, (
        "a layer that completed a task is progress — the zero-progress "
        "guard must stay quiet. Got: "
        f"{logger.messages_for('layer_zero_progress')!r}"
    )


# ---------------------------------------------------------------------------
# 3. The production shape: three invisible tasks must not stop the run
# ---------------------------------------------------------------------------


def test_run_does_not_stop_with_zero_progress_after_real_completions(tmp_path):
    """Three completed-then-relaunched tasks must not stop the run.

    This is the shape of the production incident: ``repair-27``,
    ``repair-28`` and ``repair-29`` were each recorded ``completed``,
    each was re-launched by the audit, each really completed again, and
    each layer was counted as quiet — until the third one stopped the
    run with ``zero_progress``.

    Task ``4`` is the non-terminal task that keeps the stale
    ``self._active_tasks`` list in charge of the comparison.
    """
    _git_init(tmp_path)
    logger = _LogRecorder()
    agent, plan_dir = _make_agent(
        tmp_path,
        logger,
        [
            _task("1"),
            _task("2", depends_on=["1"]),
            _task("3", depends_on=["2"]),
            _task("4", depends_on=["3"]),
        ],
    )
    agent._provider_controller = _RecordingController()

    for task_id in ("1", "2", "3"):
        _seed_persisted_status(agent, task_id, "completed")
        _record_completed_fact(plan_dir, task_id)

    asyncio.run(agent._run_async(max_tasks=10))

    assert agent.task_manager.stop_reason != "zero_progress", (
        "the run made progress on every layer — it must not stop with "
        f"the zero_progress reason. Got: {agent.task_manager.stop_reason!r}"
    )
    assert logger.count("task_preflight_test_command") == 4, (
        "every task must have run through the production pre-flight "
        f"path. Got: {logger.count('task_preflight_test_command')}"
    )


# ---------------------------------------------------------------------------
# 4. Negative control: the same scenario WITHOUT the persisted status
# ---------------------------------------------------------------------------


def test_completion_of_a_task_pending_at_load_is_visible(tmp_path):
    """The control: a task that was pending when the plan loaded is seen.

    This is the same scenario as the tests above with exactly one
    difference — task ``1`` is not recorded ``completed`` in the
    persisted runtime state, so the load keeps it in
    ``self._active_tasks``.  The detector sees the completion and the
    run finishes normally.

    It is the control for the whole file: it proves the tests above go
    red because of the stale ``self._active_tasks`` view and not because
    of the setup they share.
    """
    _git_init(tmp_path)
    logger = _LogRecorder()
    agent, plan_dir = _make_agent(
        tmp_path, logger, [_task("1"), _task("2", depends_on=["1"])],
    )
    agent._provider_controller = _RecordingController()

    # Same fact file as the failing tests — the ONLY difference is that
    # task 1 was not persisted as completed.
    _record_completed_fact(plan_dir, "1")

    asyncio.run(agent._run_async(max_tasks=10))

    assert logger.count("layer_zero_progress") == 0, (
        "a task that was pending when the plan loaded is in the compared "
        "view, so its completion is visible. Got: "
        f"{logger.messages_for('layer_zero_progress')!r}"
    )
    assert agent.task_manager.stop_reason == "success", (
        "the run must finish normally. Got: "
        f"{agent.task_manager.stop_reason!r}"
    )
