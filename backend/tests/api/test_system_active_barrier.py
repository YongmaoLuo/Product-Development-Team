"""``/api/system/active`` 只回答工作流自己在跑什么（2026-11-13）。

背景
----
这个接口是 supervisor 每个 tick 都要问一遍的：「现在有什么在跑」。旧实现
遍历进程内的 ``_server._execution_state`` / ``_server._verification_state``
两个字典 —— 那是**进程内的缓存**，进程重启就没了，而且它记的是「后端进程
自己启动的子进程」，不是「这个工作流派出去的东西」。

PRD 的硬约束：「scheduler 与 nightly 等计划之外的执行器不在本计划范围内，
权威记录不得假装覆盖它们」。旧实现虽然没有去扫进程表，但它读的那两个字典
正是 scheduler / nightly 之类**计划之外**的执行器会写的地方，于是它们的存活
会让某个 plan 看起来「在执行中」。

新实现的答案只有一个来源：**权威记录**（``plan_routing`` 里声明过的执行器
身份）+ **计划自己的进程账本**（``process_ledger``）。

这里钉住这几条契约：

1. 名单只来自权威记录 —— 行里没声明执行器身份的计划**不在**名单上；
2. 进程内的两个字典**不再是**名单的来源 —— 往里塞一条记录不会让计划上名单；
3. 活着的执行器让计划上名单，活着的**服务 / 子进程**不会；
4. 非 dispatch 相位（生成阶段）里残留的执行器行不算「在执行中」；
5. 响应体的形状是**合并后**的形状：本分支的五个键，加上调度面板带来的三个
   （``plan_count`` / ``active_entries`` / ``active_entries_label``）——
   两个接口读的是同一支队伍，所以两种说法一起走。
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi.testclient import TestClient

import server
from server import app

client = TestClient(app)


def _declare_executor(
    state_db: Path,
    plan_id: str,
    *,
    role: str,
    pid: Optional[int],
    token: Optional[str] = "executor-token",
) -> None:
    """Write an executor identity into ``plan_routing`` the way a dispatch does."""
    conn = sqlite3.connect(str(state_db))
    try:
        conn.execute(
            "UPDATE plan_routing "
            "SET executor_role = ?, executor_pid = ?, executor_token = ? "
            "WHERE plan_id = ?",
            (role, pid, token, plan_id),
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


def _record_verification_row(
    state_db: Path,
    plan_id: str,
    *,
    status: str,
    round_n: int,
) -> None:
    """Write the verification row a running round has behind it."""
    conn = sqlite3.connect(str(state_db))
    try:
        conn.execute(
            "INSERT OR REPLACE INTO plan_verification "
            "(plan_id, verification_status, round, max_rounds, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (plan_id, status, round_n, 3, "2026-11-13T00:00:00Z"),
        )
        conn.commit()
    finally:
        conn.close()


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


# ---------------------------------------------------------------------------
# The roster comes from the authority's record
# ---------------------------------------------------------------------------


def test_a_plan_with_a_live_executor_is_reported(
    isolated_data_root, make_plan
) -> None:
    """A plan whose row names a running executor is running."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)
    _record_execution_row(isolated_data_root.state_db, plan_id)
    _declare_executor(
        isolated_data_root.state_db,
        plan_id,
        role="execution",
        pid=os.getpid(),
    )

    body = _active_body()

    detail = _detail_for(body, plan_id)
    assert detail is not None, "the running plan is missing from the answer"
    assert detail["type"] == "execution"
    assert detail["status"] == "executing"
    assert detail["pid"] == os.getpid()
    assert detail["role"] == "execution"
    assert body["execution_running"] == 1
    assert body["total_active"] == 1


def test_a_verification_round_is_reported_as_verification(
    isolated_data_root, make_plan
) -> None:
    """A verification round is verification work, not execution work."""
    plan_id = make_plan(phase="verification_running", version=3, epoch=1)
    _declare_executor(
        isolated_data_root.state_db,
        plan_id,
        role="verification",
        pid=os.getpid(),
    )

    body = _active_body()

    detail = _detail_for(body, plan_id)
    assert detail is not None
    assert detail["type"] == "verification"
    assert detail["status"] == "verification_running"
    assert body["verification_running"] == 1
    assert body["execution_running"] == 0


def test_a_plan_without_a_declared_executor_is_not_reported(
    isolated_data_root, make_plan
) -> None:
    """Nobody was handed the plan, so nobody is executing it."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)
    _record_execution_row(isolated_data_root.state_db, plan_id)

    body = _active_body()

    assert _detail_for(body, plan_id) is None
    assert body["total_active"] == 0


def test_the_reported_round_comes_from_the_authority(
    isolated_data_root, make_plan
) -> None:
    """The round is the authority's number, not a number held in memory.

    The old answer carried the round the in-process registry happened to
    hold.  The new one carries the round the authority recorded, which
    is the same number and survives a restart.
    """
    plan_id = make_plan(phase="verification_running", version=3, epoch=1)
    _record_verification_row(
        isolated_data_root.state_db,
        plan_id,
        status="running",
        round_n=4,
    )
    _declare_executor(
        isolated_data_root.state_db,
        plan_id,
        role="verification",
        pid=os.getpid(),
    )

    body = _active_body()

    detail = _detail_for(body, plan_id)
    assert detail is not None
    assert detail["round"] == 4
    assert detail["verification_status"] == "running"


# ---------------------------------------------------------------------------
# The in-memory registries are not the source any more
# ---------------------------------------------------------------------------


def test_the_in_memory_execution_state_is_not_the_source(
    isolated_data_root, make_plan
) -> None:
    """The old implementation read this dict; it must not decide the answer now."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)

    # Exactly the shape the old implementation reported on: a live
    # record with no handle and no ending.
    server._execution_state[plan_id] = {
        "status": "running",
        "ended_at": None,
        "started_at": "2026-11-13T00:00:00Z",
        "project_dir": "/tmp/does-not-matter",
    }
    try:
        body = _active_body()
    finally:
        server._execution_state.pop(plan_id, None)

    assert _detail_for(body, plan_id) is None, (
        "the endpoint answered from the in-memory registry again"
    )
    assert body["total_active"] == 0


def test_the_in_memory_verification_state_is_not_the_source(
    isolated_data_root, make_plan
) -> None:
    """The verification registry is not the source either."""
    plan_id = make_plan(phase="verification", version=3, epoch=1)

    server._verification_state[plan_id] = {
        "verification_status": "running",
        "verification_round": 1,
        "started_at": "2026-11-13T00:00:00Z",
        "updated_at": "2026-11-13T00:00:00Z",
    }
    try:
        body = _active_body()
    finally:
        server._verification_state.pop(plan_id, None)

    assert _detail_for(body, plan_id) is None
    assert body["total_active"] == 0


# ---------------------------------------------------------------------------
# Liveness
# ---------------------------------------------------------------------------


def test_a_dead_executor_with_nothing_running_is_not_reported(
    isolated_data_root, make_plan
) -> None:
    """A row that names a process which is gone describes nothing running."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)
    _record_execution_row(isolated_data_root.state_db, plan_id)
    _declare_executor(
        isolated_data_root.state_db,
        plan_id,
        role="execution",
        pid=_dead_pid(),
    )

    body = _active_body()

    assert _detail_for(body, plan_id) is None
    assert body["total_active"] == 0


def test_a_generation_phase_with_a_stale_executor_row_is_not_reported(
    isolated_data_root, make_plan
) -> None:
    """A generation phase dispatches nothing, so a leftover row means nothing."""
    plan_id = make_plan(phase="prd_generation", version=6, epoch=1)
    _declare_executor(
        isolated_data_root.state_db,
        plan_id,
        role="execution",
        pid=os.getpid(),
    )

    body = _active_body()

    assert _detail_for(body, plan_id) is None
    assert body["total_active"] == 0


# ---------------------------------------------------------------------------
# The shape of the answer
# ---------------------------------------------------------------------------


def test_the_answer_keeps_its_shape() -> None:
    """The keys the supervisor reads are still there.

    The shape is the **merged** one: the five keys this branch's
    contract names, plus the three the scheduler's panel added
    (``plan_count`` / ``active_entries`` / ``active_entries_label`` —
    the plan count and the entry count, each with its unit, so a
    reader cannot tell a plan count from an entry count).  Both
    endpoints read the same fleet, so both spellings travel together.

    The set is compared exactly: a key that quietly appears is a shape
    change, and a key that quietly disappears is a supervisor that
    stops being answered.
    """
    body = _active_body()

    assert set(body) == {
        "execution_running",
        "verification_running",
        "plan_count",
        "active_entries",
        "active_entries_label",
        "total_active",
        "details",
        "paused_executions",
    }
    assert isinstance(body["details"], list)
    assert isinstance(body["paused_executions"], list)


def test_the_counts_agree_with_the_details(
    isolated_data_root, make_plan
) -> None:
    """The counters are the details, counted — not a second answer."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)
    _record_execution_row(isolated_data_root.state_db, plan_id)
    _declare_executor(
        isolated_data_root.state_db,
        plan_id,
        role="execution",
        pid=os.getpid(),
    )

    body = _active_body()

    details: List[Dict[str, Any]] = body["details"]
    assert body["execution_running"] == sum(
        1 for detail in details if detail["type"] == "execution"
    )
    assert body["verification_running"] == sum(
        1 for detail in details if detail["type"] == "verification"
    )
    assert body["total_active"] == len(details)
