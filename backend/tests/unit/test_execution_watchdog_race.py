"""TDD tests for the 2026-09-11 plan v11 watchdog race condition fix.

Background (2026-09-11):
  ``_lazy_check_execution`` (server.py:4134) is a HeartbeatMonitor
  watchdog that ticks every ``HEARTBEAT_INTERVAL`` (30s). On each tick
  it probes the executor PID with ``os.kill(pid, 0)`` and, on
  ``ProcessLookupError``, calls ``_mark_failed_dead(plan_id)`` which
  writes ``status="failed"`` + ``stop_reason="process_died_unexpectedly"``
  + ExecutionRepository.update_status("failed").

  The executor's ``_run`` 协程 (server.py:5966+) calls
  ``process.wait()`` which returns the instant the executor exits. Then
  ~30ms later, the success path (line 6163+) writes
  ``state["status"]="completed"`` and persists. If a watchdog tick
  lands inside that ~30ms window — which IS realistic since the
  watchdog ticks every 30s — the watchdog's ``_mark_failed_dead``
  races the success path and overwrites in-memory state["status"],
  leaving the state machine stuck at ``failed`` even though
  the executor returned 0 and emitted ``execution_cleanup`` cleanly.

  The v11 contract: ``_run`` 协程 sets
  ``state["executor_finished_cleanly"]=True`` as soon as
  ``process.wait()`` returns (BEFORE any state mutation). The
  watchdog checks this flag on ``ProcessLookupError``; if True, the
  success path is already in flight, so the watchdog yields and does
  NOT fire ``_mark_failed_dead``.
"""

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

# ``server`` is imported BEFORE ``routes.execution`` on purpose: the
# server module wires the router at import time and ``routes.execution``
# reaches back into it (``import server as _server``) for the shared
# state.  A route imported first would be a module that never got wired.
import server
from server import (
    _execution_state,
    _lazy_check_execution,
    _mark_failed_dead,
    app,
)

import pause_state
from routes import execution as routes_execution  # noqa: E402

client = TestClient(app)


@pytest.fixture(autouse=True)
def clean_state(monkeypatch, tmp_path):
    """Clear global execution state + redirect PLANS_DIR."""
    _execution_state.clear()
    monkeypatch.setattr("server.PLANS_DIR", tmp_path / "plans")
    yield
    _execution_state.clear()


def _setup_state(plan_id: str, pid: int = 99999, **state_overrides):
    """Populate _execution_state[plan_id] with a 'running' plan state.

    Returns the state dict so the test can mutate it directly.
    """
    state = {
        "status": "running",
        "pid": pid,
        "started_at": "2026-09-11T06:00:00Z",
        "ended_at": None,
        "stop_reason": None,
        "project_dir": "/tmp/fake",
        "logs": [],
        "process": None,
    }
    state.update(state_overrides)
    _execution_state[plan_id] = state
    return state


# ---------------------------------------------------------------------------
# Fix contract — the watchdog must NOT race the success path
# ---------------------------------------------------------------------------


def test_lazy_check_yields_when_executor_finished_cleanly():
    """``executor_finished_cleanly=True`` + ProcessLookupError → no-op.

    Reproduces the race: ``process.wait()`` returned,
    the success path is about to write ``state["status"]="completed"``,
    but the watchdog tick fires ``os.kill(pid, 0)`` first.

    Expected: ``_lazy_check_execution`` sees the flag and returns
    without calling ``_mark_failed_dead``. ``state["status"]`` stays
    at "running" so the success path can complete its write.
    """
    plan_id = "test-plan-watchdog-yield"
    state = _setup_state(plan_id, pid=99999, executor_finished_cleanly=True)

    # Simulate PID gone (ProcessLookupError from os.kill)
    with patch("server.os.kill", side_effect=ProcessLookupError):
        with patch("server._mark_failed_dead") as mock_mark:
            _lazy_check_execution(plan_id)

    # Critical: _mark_failed_dead must NOT be called
    mock_mark.assert_not_called()
    # State must be unchanged (success path will write it)
    assert state["status"] == "running"


def test_lazy_check_fires_when_executor_truly_dead_no_flag():
    """No ``executor_finished_cleanly`` flag + ProcessLookupError → fires.

    Negative test: the same race window but ``_run`` 协程 has NOT yet
    marked ``executor_finished_cleanly=True`` (e.g. ``process.wait()``
    hasn't returned yet — perhaps the executor was SIGKILL'd before
    it could emit ``execution_cleanup``). In this case the watchdog
    should fire ``_mark_failed_dead`` as before.
    """
    plan_id = "test-plan-watchdog-fire"
    state = _setup_state(plan_id, pid=99999)
    # executor_finished_cleanly NOT set (default = missing)

    with patch("server.os.kill", side_effect=ProcessLookupError):
        with patch("server._mark_failed_dead") as mock_mark:
            _lazy_check_execution(plan_id)

    mock_mark.assert_called_once_with(plan_id)


def test_lazy_check_ignores_permission_error():
    """``PermissionError`` from ``os.kill`` → no-op (preserved behaviour)."""
    plan_id = "test-plan-permission"
    state = _setup_state(plan_id, pid=99999)

    with patch("server.os.kill", side_effect=PermissionError):
        with patch("server._mark_failed_dead") as mock_mark:
            _lazy_check_execution(plan_id)

    mock_mark.assert_not_called()
    assert state["status"] == "running"


def test_lazy_check_no_op_when_status_not_running():
    """``status != "running"`` → no-op at entry (preserved behaviour)."""
    plan_id = "test-plan-completed"
    _setup_state(plan_id, pid=99999, status="completed",
                 executor_finished_cleanly=False)

    with patch("server.os.kill") as mock_kill:
        with patch("server._mark_failed_dead") as mock_mark:
            _lazy_check_execution(plan_id)

    mock_kill.assert_not_called()  # exited before probing PID
    mock_mark.assert_not_called()


def test_lazy_check_yields_even_after_mark_completed_by_success_path():
    """``state["status"]="completed"`` (set by success path first) → no-op.

    Race scenario: success path writes ``status="completed"`` BEFORE
    the watchdog tick. The watchdog's existing
    ``state.get("status") != "running"`` guard already handles this
    case (no-op at entry). This test pins that preserved behaviour
    so the v11 fix doesn't accidentally regress it.
    """
    plan_id = "test-plan-already-completed"
    _setup_state(plan_id, pid=99999, status="completed",
                 executor_finished_cleanly=True)

    with patch("server.os.kill") as mock_kill:
        with patch("server._mark_failed_dead") as mock_mark:
            _lazy_check_execution(plan_id)

    mock_kill.assert_not_called()
    mock_mark.assert_not_called()


# ---------------------------------------------------------------------------
# The stop resume point — ``_write_stop_resume_point``'s four branches
# ---------------------------------------------------------------------------
#
# A stop writes its own resume point when its own sweep confirms the
# executor's tree is dead (``_stop_running_execution``).  When the sweep
# could NOT confirm it, that path writes nothing on purpose — a resume
# point next to a live executor is an entry point for a second one.
#
# The background layer is what finally parks the plan in the ``stopped``
# phase (``_finalize_execution_stop``), and that verdict is the plan's
# real stop: the work is over and it is not coming back.  A plan parked
# at ``stopped`` that cannot say what it interrupted says it was
# interrupted and gives the reader nothing to resume — so the resume
# point is written at the parking, by ``_write_stop_resume_point``.
#
# Four branches, and each one is a different answer to "what did this
# stop interrupt?":
#
#   1. nothing was interrupted  -> no resume point (there is nothing
#      to resume);
#   2. the work was thrown away (``?discard=true``) -> no resume point
#      (the work is gone on purpose);
#   3. a resume point already exists -> it is NOT overwritten (the
#      stop's own point describes the interruption as it ended, and it
#      is the one that counts);
#   4. a normal interruption -> a resume point IS written, and it says
#      what was interrupted.
#
# The assertions read behaviour and content only.  They never pin a
# timestamp: the checkpoint's ``paused_at`` is a wall-clock stamp and
# moves on every write, so a test that pinned it would be pinning a
# value that is different on every run.

STOP_RESUME_PLAN_ID = "20261217-stop-resume-point"


def _stop_plan_dir(tmp_path) -> Path:
    """The plan directory the helper is handed."""
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir(parents=True, exist_ok=True)
    return plan_dir


def _write_plan_tasks(plan_dir: Path, tasks) -> None:
    """Write the plan's on-disk task list.

    ``_stop_interruption`` reads the task statuses from here (and from
    the runtime overlay, which is empty for a plan id the suite has
    never run).
    """
    (plan_dir / "tasks.json").write_text(
        json.dumps({"tasks": list(tasks)}), encoding="utf-8",
    )


def _preset_execution_state(plan_id: str, tmp_path, **overrides) -> dict:
    """Preset ``server._execution_state[plan_id]`` and return it.

    ``routes.execution`` reaches the shared state through the module
    object (``_server._execution_state``), so the state has to be
    preset on ``server`` itself — a copy would not be seen.
    """
    state = {
        "status": "running",
        "pid": 4242,
        "project_dir": str(tmp_path / "project"),
        "started_at": "2026-12-17T00:00:00+00:00",
        "ended_at": None,
        "stop_reason": None,
        "logs": [],
        "process": None,
    }
    state.update(overrides)
    server._execution_state[plan_id] = state
    return state


def _intercept_resume_point_writes(monkeypatch) -> list:
    """Intercept the resume-point write and record what was asked for.

    The interception is the seam the tests assert on: the helper calls
    ``pause_state.write_pause_checkpoint`` through the module object,
    so patching the module attribute catches the call.  The spy writes
    THROUGH to the real writer, so the stored document can also be read
    back with ``pause_state.read_pause_checkpoint`` — the reader a
    resume actually uses, and the only place the written content is
    visible as a resume would see it.
    """
    calls = []
    real_write = pause_state.write_pause_checkpoint

    def _spy(plan_dir, **kwargs):
        calls.append((Path(plan_dir), kwargs))
        return real_write(plan_dir, **kwargs)

    monkeypatch.setattr(pause_state, "write_pause_checkpoint", _spy)
    return calls


def test_stop_resume_point_not_written_when_nothing_was_interrupted(
    monkeypatch, tmp_path,
):
    """Branch 1 — a stop that interrupted no task writes no resume point.

    The plan's only task is finished, so the stop interrupted nothing
    and there is no interruption to record.  A resume point here would
    be a promise to resume work that was never interrupted.
    """
    plan_id = STOP_RESUME_PLAN_ID + "-no-interruption"
    plan_dir = _stop_plan_dir(tmp_path)
    _write_plan_tasks(plan_dir, [{"id": "task-done", "status": "completed"}])
    _preset_execution_state(plan_id, tmp_path)
    writes = _intercept_resume_point_writes(monkeypatch)

    routes_execution._write_stop_resume_point(plan_id, plan_dir)

    assert writes == []
    assert pause_state.read_pause_checkpoint(plan_dir) is None


def test_stop_resume_point_not_written_when_the_work_was_discarded(
    monkeypatch, tmp_path,
):
    """Branch 2 — ``?discard=true`` throws the work away: no resume point.

    The plan HAS a running task here, so the only reason nothing is
    written is the discard itself.  A resume point for discarded work
    would offer to resume work that was thrown away on purpose.
    """
    plan_id = STOP_RESUME_PLAN_ID + "-discarded"
    plan_dir = _stop_plan_dir(tmp_path)
    _write_plan_tasks(plan_dir, [{"id": "task-busy", "status": "in_progress"}])
    _preset_execution_state(plan_id, tmp_path, stop_discard=True)
    writes = _intercept_resume_point_writes(monkeypatch)

    routes_execution._write_stop_resume_point(plan_id, plan_dir)

    assert writes == []
    assert pause_state.read_pause_checkpoint(plan_dir) is None


def test_stop_resume_point_does_not_overwrite_an_existing_one(
    monkeypatch, tmp_path,
):
    """Branch 3 — a resume point that already exists is left alone.

    The stop wrote its own resume point when its sweep confirmed the
    tree was dead.  That point describes the interruption as it ended,
    and it is the one that counts — the deferred writer must not
    replace it with a second, later account of the same stop.
    """
    plan_id = STOP_RESUME_PLAN_ID + "-already-written"
    plan_dir = _stop_plan_dir(tmp_path)
    _write_plan_tasks(plan_dir, [{"id": "task-busy", "status": "in_progress"}])
    _preset_execution_state(plan_id, tmp_path)
    pause_state.write_pause_checkpoint(
        plan_dir,
        kind="execution",
        reason="preexisting_stop_marker",
        interrupted_tasks=[{"task_id": "task-busy", "status": "in_progress"}],
    )
    checkpoint_file = pause_state.checkpoint_path(plan_dir)
    before = checkpoint_file.read_bytes()
    writes = _intercept_resume_point_writes(monkeypatch)

    routes_execution._write_stop_resume_point(plan_id, plan_dir)

    assert writes == []
    stored = pause_state.read_pause_checkpoint(plan_dir)
    assert stored is not None
    assert stored["reason"] == "preexisting_stop_marker"
    assert [row["task_id"] for row in stored["interrupted_tasks"]] == [
        "task-busy",
    ]
    # The stored document is byte-for-byte the one the stop wrote: the
    # deferred writer did not touch the file at all.
    assert checkpoint_file.read_bytes() == before


def test_stop_resume_point_is_written_for_a_normal_interruption(
    monkeypatch, tmp_path,
):
    """Branch 4 — a normal interruption gets a resume point.

    The plan is parked at ``stopped`` and it says it was interrupted,
    so it has to be able to say WHAT was interrupted: the resume point
    is the answer, and it names the kind, the reason and the tasks.
    """
    plan_id = STOP_RESUME_PLAN_ID + "-interrupted"
    plan_dir = _stop_plan_dir(tmp_path)
    _write_plan_tasks(plan_dir, [{"id": "task-busy", "status": "in_progress"}])
    _preset_execution_state(plan_id, tmp_path)
    writes = _intercept_resume_point_writes(monkeypatch)

    routes_execution._write_stop_resume_point(plan_id, plan_dir)

    assert len(writes) == 1
    written_dir, kwargs = writes[0]
    assert written_dir == plan_dir
    assert kwargs["kind"] == "execution"
    assert kwargs["reason"] == "user_requested"
    assert [row["task_id"] for row in kwargs["interrupted_tasks"]] == [
        "task-busy",
    ]

    # And the document a resume would read back says the same thing.
    stored = pause_state.read_pause_checkpoint(plan_dir)
    assert stored is not None
    assert stored["kind"] == "execution"
    assert stored["reason"] == "user_requested"
    assert [row["task_id"] for row in stored["interrupted_tasks"]] == [
        "task-busy",
    ]
