"""进程的活由计划自己的账本回答（2026-11-13）。

背景
----
执行器身份写在 ``plan_routing`` 上，但那行记的是「谁**曾经**拿着这个
计划」—— 进程退出之后它还留着。真正回答「现在还有没有东西在跑」的，是两
处：一处是权威记录里的 pid（拿去做内核探针），另一处是**计划自己的进程
账本**（``process_ledger``）—— 计划启动过的子进程都记在那里，账本比内存
活得更久，后端重启之后还在。

账本里记的不全是执行器：计划也会起服务（``vp_service``）、子 agent
（``subagent``）、工具（``tool``）。这些进程活着，只说明**那些进程**活着，
不说明「这个计划正在被执行」。所以账本只有两种角色算数：``executor`` 与
``repair_executor``。

这里钉住两条：

1. 账本里一条活着的**执行器**记录足以让计划出现在名单上；
2. 账本里一条活着的**服务**记录**不足以** —— 它不会把计划变成「在执行中」。
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi.testclient import TestClient

import process_ledger
from server import app

client = TestClient(app)


def _declare_executor(
    state_db: Path,
    plan_id: str,
    *,
    role: str,
    pid: Optional[int],
) -> None:
    """Write an executor identity into ``plan_routing`` the way a dispatch does."""
    conn = sqlite3.connect(str(state_db))
    try:
        conn.execute(
            "UPDATE plan_routing "
            "SET executor_role = ?, executor_pid = ?, executor_token = ? "
            "WHERE plan_id = ?",
            (role, pid, "executor-token", plan_id),
        )
        conn.commit()
    finally:
        conn.close()


def _record_execution_row(state_db: Path, plan_id: str) -> None:
    """Write the durable execution row an executing plan has behind it."""
    conn = sqlite3.connect(str(state_db))
    try:
        conn.execute(
            "INSERT INTO plan_execution (plan_id, updated_at, exec_status) "
            "VALUES (?, ?, ?)",
            (plan_id, "2026-11-13T00:00:00Z", "running"),
        )
        conn.commit()
    finally:
        conn.close()


def _record_process(plan_dir: Path, *, role: str, pid: int) -> None:
    """Write a live spawn record into the plan's own ledger."""
    process_ledger.record_spawn(plan_dir, {
        "plan_id": plan_dir.name,
        "role": role,
        "pid": pid,
        "pgid": pid,
        "create_time": 0.0,
        "cmdline": ("pdt-test",),
        "cwd": str(plan_dir),
        "owner_pid": os.getpid(),
        "owner_role": "executor",
        "epoch": 4,
        "token": "ledger-token",
    })


def _dead_pid() -> int:
    """A pid that names no running process."""
    finished = subprocess.Popen([sys.executable, "-c", "pass"])
    finished.wait()
    return finished.pid


def _active_body() -> Dict[str, Any]:
    """The endpoint's answer, as a dict."""
    response = client.get("/api/system/active")
    assert response.status_code == 200, response.text
    return response.json()


def _detail_for(body: Dict[str, Any], plan_id: str) -> Optional[Dict[str, Any]]:
    """The detail of ``plan_id`` in the answer, or ``None``."""
    for detail in body.get("details", []):
        if detail.get("plan_id") == plan_id:
            return detail
    return None


def test_a_live_executor_record_puts_the_plan_on_the_list(
    isolated_data_root, make_plan
) -> None:
    """The plan's own ledger says an executor of it is running."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)
    plan_dir = isolated_data_root.plan_dir(plan_id)
    _record_execution_row(isolated_data_root.state_db, plan_id)
    # The pid in the row names a process that is gone; the ledger is the
    # other witness, and it is still speaking.
    _declare_executor(
        isolated_data_root.state_db, plan_id, role="execution", pid=_dead_pid()
    )
    _record_process(plan_dir, role="executor", pid=os.getpid())

    body = _active_body()

    detail = _detail_for(body, plan_id)
    assert detail is not None, "the plan's own ledger says an executor is running"
    assert detail["type"] == "execution"
    assert body["execution_running"] == 1


def test_the_reported_processes_carry_their_role(
    isolated_data_root, make_plan
) -> None:
    """The answer names the processes it counted, and what each of them is."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)
    plan_dir = isolated_data_root.plan_dir(plan_id)
    _record_execution_row(isolated_data_root.state_db, plan_id)
    _declare_executor(
        isolated_data_root.state_db, plan_id, role="execution", pid=_dead_pid()
    )
    _record_process(plan_dir, role="executor", pid=os.getpid())
    _record_process(plan_dir, role="vp_service", pid=os.getpid() + 1)

    body = _active_body()

    detail = _detail_for(body, plan_id)
    assert detail is not None
    processes: List[Dict[str, Any]] = detail["processes"]
    assert [entry["role"] for entry in processes] == ["executor"]
    assert processes[0]["pid"] == os.getpid()


def test_a_live_service_record_does_not_put_the_plan_on_the_list(
    isolated_data_root, make_plan
) -> None:
    """A service the plan uses is alive; the plan is not being executed."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)
    plan_dir = isolated_data_root.plan_dir(plan_id)
    _record_execution_row(isolated_data_root.state_db, plan_id)
    _declare_executor(
        isolated_data_root.state_db, plan_id, role="execution", pid=_dead_pid()
    )
    _record_process(plan_dir, role="vp_service", pid=os.getpid())

    body = _active_body()

    assert _detail_for(body, plan_id) is None, (
        "a live service made the plan look like it was being executed"
    )
    assert body["total_active"] == 0


def test_an_ended_process_leaves_the_ledger(
    isolated_data_root, make_plan
) -> None:
    """A process the ledger says has ended is not a live one."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)
    plan_dir = isolated_data_root.plan_dir(plan_id)
    _record_execution_row(isolated_data_root.state_db, plan_id)
    _declare_executor(
        isolated_data_root.state_db, plan_id, role="execution", pid=_dead_pid()
    )
    _record_process(plan_dir, role="executor", pid=os.getpid())
    process_ledger.record_exit(plan_dir, os.getpid())

    body = _active_body()

    assert _detail_for(body, plan_id) is None
    assert body["total_active"] == 0
