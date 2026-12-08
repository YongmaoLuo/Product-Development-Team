"""The zero-progress gate must still stop a run that really changed nothing.

Why this file exists
--------------------
The zero-progress gate is the thing that stops a run which keeps
dispatching the same work and never gets anywhere.  Fixing the
detector's blindness (a task that was re-launched after the plan
loaded was invisible to it) is only safe if the gate still fires when
nothing changed — a detector that can no longer see a quiet layer is
not a fixed detector, it is a removed one.

These cases are the guard against that.  They are built on the SAME
setup the blindness fix touches — a task that was recorded
``completed`` when the plan loaded, re-launched by the terminal-state
audit — and they make the executor change NOTHING.  The audit
re-launches the task, the task is dispatched, and the task's state does
not move.  That is the spin the gate exists for, and the gate must
still stop the run with the named reason.

The dispatcher is driven through the real ``_run_async``, so the
assertions are about the loop and not about a re-implementation of it.

The contracts pinned here
-------------------------
  1. ``test_a_relaunched_task_that_changes_nothing_still_stops_the_run``
     The blind-spot scenario.  The re-launched task is dispatched and
     changes nothing; three quiet layers end the run with
     ``zero_progress``.
  2. ``test_a_task_that_never_changes_still_stops_the_run``
     The plain spin: a task that was pending when the plan loaded and
     whose executor changes nothing.  The gate stops the run.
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
    task ``completed_empty`` and re-launches it.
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
    ``plan_execution.task_progress``, so this is what makes the task
    TERMINAL when the plan is loaded.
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
# 1. The blind-spot scenario: a re-launched task that changes nothing
# ---------------------------------------------------------------------------


def test_a_relaunched_task_that_changes_nothing_still_stops_the_run(tmp_path):
    """A re-launched task that changes nothing must still stop the run.

    This is the scenario the detector's blindness fix touches, and it
    is where a careless fix would take the gate down with it.

    Task ``1`` is recorded ``completed`` in the persisted runtime state,
    so the load filters it out of the schedulable view; the
    terminal-state audit re-launches it, which puts it back to
    ``pending``.  The executor below then changes NOTHING — no status,
    no commit — so every layer ends with the task list exactly as it
    started.

    That is the spin the gate exists for.  The gate must count the
    quiet layers and stop the run with the named reason, whether or
    not the task it is watching was re-launched.
    """
    _git_init(tmp_path)
    logger = _LogRecorder()
    agent, plan_dir = _make_agent(
        tmp_path, logger, [_task("1"), _task("2", depends_on=["1"])],
    )
    agent._provider_controller = _RecordingController()

    _seed_persisted_status(agent, "1", "completed")
    _record_completed_fact(plan_dir, "1")

    executor_calls = []

    def _executor_changes_nothing(task, max_retries=5, timeout=None):
        executor_calls.append(task.id)
        return False

    agent._execute_task_with_retry = _executor_changes_nothing

    asyncio.run(agent._run_async(max_tasks=10))

    assert agent.task_manager.stop_reason == "zero_progress", (
        "a run whose layers changed nothing must stop with the named "
        f"reason zero_progress, got: {agent.task_manager.stop_reason!r}"
    )
    assert agent.task_manager.reason_detail, (
        "the named stop reason must carry a detail explaining it"
    )
    assert logger.count("layer_zero_progress") == 3, (
        "one event per quiet layer — three quiet layers, three events. "
        f"Got: {logger.count('layer_zero_progress')}"
    )
    assert executor_calls == ["1", "1", "1"], (
        "the run must dispatch the re-launched task once per quiet layer "
        f"and then stop. Got {executor_calls!r}"
    )


# ---------------------------------------------------------------------------
# 2. The plain spin: a task that was pending when the plan loaded
# ---------------------------------------------------------------------------


def test_a_task_that_never_changes_still_stops_the_run(tmp_path):
    """A task that never changes must still stop the run.

    The plain form of the spin, with no re-launch involved: the task
    is pending when the plan loads, the executor changes nothing, and
    the gate ends the run.
    """
    _git_init(tmp_path)
    logger = _LogRecorder()
    agent, plan_dir = _make_agent(tmp_path, logger, [_task("1")])
    agent._provider_controller = _RecordingController()

    executor_calls = []

    def _executor_changes_nothing(task, max_retries=5, timeout=None):
        executor_calls.append(task.id)
        return False

    agent._execute_task_with_retry = _executor_changes_nothing

    asyncio.run(agent._run_async(max_tasks=10))

    assert agent.task_manager.stop_reason == "zero_progress", (
        "a run whose layers changed nothing must stop with the named "
        f"reason zero_progress, got: {agent.task_manager.stop_reason!r}"
    )
    assert logger.count("layer_zero_progress") == 3, (
        "one event per quiet layer — three quiet layers, three events. "
        f"Got: {logger.count('layer_zero_progress')}"
    )
    assert executor_calls == ["1", "1", "1"], (
        "the run must dispatch one layer per quiet layer and stop at the "
        f"limit. Got {executor_calls!r}"
    )
