"""``POST .../stop`` — the reason it refused, and the work it interrupted.

Two contracts are pinned here, and they are the two halves of a stop.

**The reason.**  A stop refused because the plan's phase does not
allow that stop must say so in the same envelope the start refusals
use — ``{"error": {"code", "current_phase", "version"}}`` — with a code
from the closed enum.  The old shape was a flat
``{"error": "conflict", "reason": "stage_mismatch"}``: a caller had to
know that ``reason`` was one of two prose words and that neither of
them was a code.

**The capacity.**  A stop is a *pause*, not a discard, and the work it
cut short has to be recorded as **interrupted** — by the pause
checkpoint, on the tasks that were in flight — and never as ``failed``.
A pause that wrote ``failed`` over the tasks would tell the next start
that the work died rather than that it was interrupted, and the resume
would not know the difference.

The order of the four steps is the contract, not an implementation
detail:

1. **Mark** — before anything is killed, so the executor's watcher
   cannot stamp the plan ``failed``;
2. **Terminate** — the plan's own tree, and no other plan's;
3. **Checkpoint** — after the termination, so it describes the
   interruption as it actually ended;
4. **Transition** — the plan state moves to ``stopped``.

And the C3 boundary: ``verification_passed`` has **no outgoing
workflow edge**.  A passed plan is not re-enterable by a workflow
transition, and nothing here may give it one.

The stop is a **process**, not an instant (2026-11-20): the request
closes the gate and answers ``{"status": "stopping"}`` in
milliseconds, and the background layer does the four steps above and
parks the plan once it is really quiet.  So the terminal state is
*waited for* here, and the capacity the stop interrupted is read from
the checkpoint the background layer wrote.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections import deque
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi.testclient import TestClient

import pause_state
import server
import stop_state
import stop_supervisor
import verification_cancel
from server import app
from state_machine.db.connection import open as open_db
from state_machine.db.schema import migrate
from state_machine.repositories.execution_repository import ExecutionRepository
from state_machine.repositories.plan_task_repository import PlanTaskRepository
from state_machine.repositories.routing_repository import RoutingRepository


PLAN_ID = "20261113-stop-reason-and-capacity"

#: A reason code is machine-decidable: uppercase, underscores, nothing else.
CODE_PATTERN = re.compile(r"^[A-Z_]+$")

#: The quiet window the background layer waits for before it may park the
#: plan.  Short here on purpose: the window is a policy of the
#: deployment, not a contract of this endpoint.
QUIET_SECONDS = "0.2"


def _a_pid_that_is_not_running() -> int:
    """A pid that names no live process.

    The stop's survivor scan asks the OS whether the executor is still
    alive, and the plan is only parked in ``stopped`` once it is quiet.
    A fake pid that happens to be running on this machine would
    therefore keep the plan busy forever — the phase would never come,
    and the case would wait for something that cannot arrive.  So the
    pid is probed rather than hard-coded.
    """
    for pid in range(4_194_303, 4_194_003, -1):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return pid
        except PermissionError:
            # It exists — it is just not ours to signal.
            continue
        except OSError:
            return pid
    raise RuntimeError("no pid on this machine is free to be the fake one")


#: The pid the fake executor carries.  See
#: :func:`_a_pid_that_is_not_running` for why it is probed rather than
#: hard-coded.
DEAD_PID = _a_pid_that_is_not_running()


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


class FakeProc:
    """A live process handle — the route only ever asks it ``poll()``.

    The pid it carries names no running process: the stop's survivor
    scan asks the OS about the executor, and a fake pid that happens to
    be alive on this machine would keep the plan busy forever.
    """

    def __init__(self, pid: int = DEAD_PID) -> None:
        self.pid = pid
        self.alive = True

    def poll(self) -> Optional[int]:
        return None if self.alive else 0


class KillRecorder:
    """Stands in for ``server._kill_process_tree`` and records what it saw."""

    def __init__(self) -> None:
        self.hard_killed = False
        self.calls: List[Dict[str, Any]] = []

    def __call__(self, proc: Any, grace_seconds: Any = None) -> bool:
        plan_id = self._plan_of(proc)
        self.calls.append({
            "plan_id": plan_id,
            "proc": proc,
            "state": dict(server._execution_state.get(plan_id) or {}),
            "exec_status": _read_exec_status(plan_id),
        })
        if hasattr(proc, "alive"):
            proc.alive = False
        return self.hard_killed

    @staticmethod
    def _plan_of(proc: Any) -> Optional[str]:
        for plan_id, state in server._execution_state.items():
            if (state or {}).get("process") is proc:
                return plan_id
        return None


def _read_exec_status(plan_id: str) -> Optional[str]:
    """The ``exec_status`` on disk right now (separate connection)."""
    conn = open_db(server._state_db_path())
    try:
        migrate(conn)
        row = ExecutionRepository(conn).summary(plan_id)
    finally:
        conn.close()
    return (row or {}).get("exec_status")


def _routing_row(db_path: Path, plan_id: str = PLAN_ID) -> Dict[str, Any]:
    """The routing row as it is right now."""
    conn = open_db(db_path)
    try:
        migrate(conn)
        row = conn.execute(
            "SELECT current_phase, version FROM plan_routing WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return {"current_phase": None, "version": -1}
    return {"current_phase": row[0], "version": int(row[1])}


def _seed_running_plan(
    plans_dir: Path,
    db_path: Path,
    *,
    plan_id: str = PLAN_ID,
    task_statuses: Optional[Dict[str, str]] = None,
):
    """A plan mid-execution, with tasks and a live executor handle."""
    plan_dir = plans_dir / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "logs").mkdir(exist_ok=True)
    project_dir = plan_dir / "project"
    project_dir.mkdir(exist_ok=True)

    tasks = [
        {"id": "1", "title": "first task"},
        {"id": "2", "title": "second task"},
        {"id": "3", "title": "third task"},
    ]
    (plan_dir / "tasks.json").write_text(
        json.dumps({"tasks": tasks}, ensure_ascii=False), encoding="utf-8",
    )
    (plan_dir / "plan_state.json").write_text(
        json.dumps({
            "plan_id": plan_id,
            "current_phase": "executing",
            "completed_phases": [],
            "review_rounds": {"prd": 0, "arch": 0, "test": 0},
            "flags": {"arch_enabled": False, "test_enabled": False},
        }),
        encoding="utf-8",
    )

    conn = open_db(db_path)
    try:
        migrate(conn)
        RoutingRepository(conn).insert(plan_id, "executing")
        ExecutionRepository(conn).insert(
            plan_id=plan_id,
            project_dir=str(project_dir),
            exec_status="running",
            exec_pid=DEAD_PID,
        )
        repo = PlanTaskRepository(conn)
        for task in tasks:
            repo.add_task(plan_id, dict(task))
        for task_id, status in (task_statuses or {}).items():
            repo.update_task(plan_id, task_id, {"status": status})
    finally:
        conn.close()

    server._execution_state[plan_id] = {
        "status": "running",
        "logs": deque(maxlen=100),
        "project_dir": str(project_dir),
        "process": FakeProc(),
        "started_at": "2026-11-13T11:00:00",
        "ended_at": None,
        "pid": DEAD_PID,
        "stop_reason": None,
    }
    return plan_dir, project_dir


def _seed_verification_plan(
    plans_dir: Path, db_path: Path, *, phase: str, plan_id: str = PLAN_ID
):
    """A plan with a routing row — the shape the verification stop reads."""
    plan_dir = plans_dir / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "tasks.json").write_text(
        json.dumps({"tasks": [{"id": "1", "title": "first task"}]}),
        encoding="utf-8",
    )
    conn = open_db(db_path)
    try:
        migrate(conn)
        RoutingRepository(conn).insert(plan_id, phase)
    finally:
        conn.close()
    return plan_dir


def _read_checkpoint(plan_dir: Path) -> Dict[str, Any]:
    return json.loads((plan_dir / "pause_state.json").read_text(encoding="utf-8"))


def _wait_for_the_stop(
    db_path: Path, plan_dir: Path, *, timeout: float = 30.0
) -> bool:
    """Wait for the stop's terminal state; True when the plan is stopped.

    The stop is a process (2026-11-20): the request answers
    ``stopping`` in milliseconds and the background layer does the four
    steps and parks the plan once it is really quiet.  The terminal
    state is therefore *waited for*, not read straight after the
    answer.

    Two things have to be there before the stop is over: the routing row
    parked at ``stopped`` (the phase the plan really reached) and the
    pause checkpoint on disk (the resume point the background worker
    wrote).  A checkpoint that cannot be parsed is not a checkpoint.
    """
    checkpoint = plan_dir / "pause_state.json"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _routing_row(db_path)["current_phase"] == "stopped":
            if checkpoint.exists():
                try:
                    json.loads(checkpoint.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    pass
                else:
                    return True
        time.sleep(0.05)
    return False


def _task_statuses(db_path: Path, plan_id: str = PLAN_ID) -> Dict[str, str]:
    """The runtime status of every task of the plan."""
    conn = open_db(db_path)
    try:
        migrate(conn)
        runtime = PlanTaskRepository(conn).load_all(plan_id) or {}
    finally:
        conn.close()
    return {str(k): str((v or {}).get("status") or "") for k, v in runtime.items()}


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clean_process_state():
    """The stop's process-local state is global — do not leak it.

    ``stop_state`` (the stop record), ``stop_supervisor`` (the
    supervisor threads) and ``verification_cancel`` (the cancel flag)
    are process-wide, so a test that leaves one behind decides the next
    test's outcome — and the cases of this file share their plan id.
    """
    stop_state._reset_for_tests()
    stop_supervisor._reset_for_tests()
    verification_cancel._reset_for_tests()
    yield
    stop_supervisor._reset_for_tests()
    stop_state._reset_for_tests()
    verification_cancel._reset_for_tests()


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Per-test PLANS_DIR + state.db isolation."""
    plans_dir = tmp_path / "plans"
    plans_dir.mkdir()
    db_path = tmp_path / "state.db"
    conn = open_db(db_path)
    migrate(conn)
    conn.close()

    monkeypatch.setattr(server, "PLANS_DIR", plans_dir)
    monkeypatch.setattr(server, "_state_db_path", lambda *a, **k: db_path)
    monkeypatch.setenv("PDT_PLANS_DIR", str(plans_dir))
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(db_path))
    # The quiet window is the deployment's to choose; the cases choose a
    # short one so they do not have to wait for it.
    monkeypatch.setenv("PDT_STOP_QUIET_SECONDS", QUIET_SECONDS)
    server._execution_state.clear()
    server._verification_state.clear()

    yield plans_dir, db_path

    server._execution_state.clear()
    server._verification_state.clear()


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def kill_recorder(monkeypatch):
    """Replace the process-group kill with a recorder."""
    recorder = KillRecorder()
    monkeypatch.setattr(server, "_kill_process_tree", recorder)
    return recorder


# ---------------------------------------------------------------------------
# 1. the reason a stop refused
# ---------------------------------------------------------------------------


def test_verification_stop_refuses_with_the_machine_decidable_envelope(env, client):
    """相位不允许停 → 与 start 同一个信封，同一个封闭码表。"""
    plans_dir, db_path = env
    _seed_verification_plan(plans_dir, db_path, phase="prd_review")
    before = _routing_row(db_path)

    resp = client.post(f"/api/verification/{PLAN_ID}/stop")

    assert resp.status_code == 409, resp.text
    body = resp.json()
    assert set(body) == {"error"}, body
    error = body["error"]
    assert set(error) == {"code", "current_phase", "version"}, error
    assert error["code"] == "STATE_NOT_ALLOWED", error
    assert CODE_PATTERN.match(error["code"]), error
    assert error["current_phase"] == "prd_review", error
    assert error["version"] == before["version"], error
    assert _routing_row(db_path) == before, "the refusal moved the phase"


# ---------------------------------------------------------------------------
# 2. the four steps, in order
# ---------------------------------------------------------------------------


def test_stop_keeps_the_four_step_order(env, client, kill_recorder, monkeypatch):
    """标记 → 终止 → 断点 → 迁移。

    标记在前：执行器的 watcher 与心跳看门狗都按 ``status == "running"``
    行事，先杀后标会让执行器醒来发现进程没了，把计划盖成 ``failed`` ——
    那正是暂停绝不能产出的结果。断点在后：它要描述的是**实际发生**的
    那种中断。
    """
    plans_dir, db_path = env
    plan_dir, _project_dir = _seed_running_plan(
        plans_dir, db_path, task_statuses={"2": "in_progress"},
    )

    order: List[str] = []
    real_write = pause_state.write_pause_checkpoint

    def _spy_write(*args, **kwargs):
        order.append("write_checkpoint")
        return real_write(*args, **kwargs)

    monkeypatch.setattr(pause_state, "write_pause_checkpoint", _spy_write)

    real_kill = kill_recorder.__call__

    def _spy_kill(proc, grace_seconds=None):
        order.append("kill")
        return real_kill(proc, grace_seconds=grace_seconds)

    monkeypatch.setattr(server, "_kill_process_tree", _spy_kill)

    resp = client.post(f"/api/execution/{PLAN_ID}/stop")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    # The stop is a process: the answer comes back while the shutdown is
    # still going on, and the phase is flipped by the background layer.
    assert body["status"] == "stopping", body
    assert body["paused"] is True, body

    assert _wait_for_the_stop(db_path, plan_dir), (
        f"the stop never reached its terminal state — the phase is "
        f"{_routing_row(db_path)['current_phase']!r}"
    )

    # 2 and 3: the kill comes before the checkpoint.
    assert order == ["kill", "write_checkpoint"], order

    # 1: at the moment of the kill the plan was already marked.
    at_kill = kill_recorder.calls[0]
    assert at_kill["state"]["status"] == "stopped"
    assert at_kill["state"]["stop_reason"] == "pausing"
    assert at_kill["exec_status"] == "stopped"

    # 4: the phase moved last.
    assert _routing_row(db_path)["current_phase"] == "stopped"


# ---------------------------------------------------------------------------
# 3. the capacity: what was in flight is recorded as interrupted
# ---------------------------------------------------------------------------


def test_stop_records_the_in_flight_tasks_as_interrupted_not_failed(
    env, client, kill_recorder
):
    """在飞任务按断点记为**中断**，不写 failed。

    暂停写 ``failed`` 会告诉下一次启动「这些活死了」，而它真正发生过的
    事实是「这些活被打断了」——resume 要能分得清这两件事。
    """
    plans_dir, db_path = env
    plan_dir, _project_dir = _seed_running_plan(
        plans_dir,
        db_path,
        task_statuses={"2": "in_progress", "3": "in_progress"},
    )

    resp = client.post(f"/api/execution/{PLAN_ID}/stop")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    # The stop is a process: the answer comes back while the shutdown is
    # still going on.
    assert body["status"] == "stopping", body
    assert body["paused"] is True, body

    assert _wait_for_the_stop(db_path, plan_dir), (
        f"the stop never reached its terminal state — the phase is "
        f"{_routing_row(db_path)['current_phase']!r}"
    )

    checkpoint = _read_checkpoint(plan_dir)
    interrupted = {t["task_id"]: t for t in checkpoint["interrupted_tasks"]}
    assert set(interrupted) == {"2", "3"}, checkpoint["interrupted_tasks"]
    for task_id, entry in interrupted.items():
        assert entry["status"] == "in_progress", entry
        assert entry["phase"] == "execution", entry
        assert entry["strategy"], entry
        assert entry["reason"], entry

    # The tasks on disk keep their state — nothing was written "failed".
    statuses = _task_statuses(db_path)
    assert statuses.get("2") == "in_progress", statuses
    assert statuses.get("3") == "in_progress", statuses
    assert "failed" not in set(statuses.values()), statuses

    # The capacity the stop interrupted is the checkpoint's own count —
    # the answer comes back before the checkpoint is written.
    assert len(checkpoint["interrupted_tasks"]) == 2, checkpoint


def test_stop_of_a_plan_with_nothing_in_flight_interrupts_nothing(
    env, client, kill_recorder
):
    """没有在飞任务 → 断点是空的，容量是 0。"""
    plans_dir, db_path = env
    plan_dir, _project_dir = _seed_running_plan(
        plans_dir, db_path, task_statuses={"1": "completed", "2": "completed"},
    )

    resp = client.post(f"/api/execution/{PLAN_ID}/stop")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "stopping", body
    assert body["paused"] is True, body

    assert _wait_for_the_stop(db_path, plan_dir), (
        f"the stop never reached its terminal state — the phase is "
        f"{_routing_row(db_path)['current_phase']!r}"
    )

    checkpoint = _read_checkpoint(plan_dir)
    assert len(checkpoint["interrupted_tasks"]) == 0, checkpoint


# ---------------------------------------------------------------------------
# 4. C3 — ``verification_passed`` has no outgoing workflow edge
# ---------------------------------------------------------------------------


def test_verification_passed_has_no_outgoing_workflow_edge():
    """C3：``verification_passed`` 没有出边。

    通过的计划不是工作流里可再进入的相位。这次改动没有、也不得给它
    加一条边 —— 加了它，这条边界就再也测不出来了。
    """
    from plan_state import PHASE_TRANSITIONS, VERIFICATION_PHASE_TRANSITIONS

    assert VERIFICATION_PHASE_TRANSITIONS.get("verification_passed", []) == []
    assert "verification_passed" not in PHASE_TRANSITIONS


def test_the_authority_refuses_a_move_out_of_verification_passed():
    """权威层同样拒绝：相位表没有的边，不是可以「顺手补一条」的边。"""
    from state_authority import _resolve_phase_move

    new_phase, refusal = _resolve_phase_move(
        "verification_passed", "executing", [], enforce=True,
    )
    assert refusal is not None, "the authority allowed a move C3 forbids"
    assert refusal["reason"] == "the transition edge does not exist", refusal
    assert new_phase == "verification_passed", new_phase
