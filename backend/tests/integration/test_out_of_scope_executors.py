"""名单只来自权威记录 —— 计划外的执行器不许让计划看起来在跑（2026-11-13）。

背景
----
「现在有什么在跑」这个问题，只有一个诚实的答案来源：**权威记录**。计划的
``plan_routing`` 行在被派发时留下 ``executor_role`` / ``executor_pid`` /
``executor_token``，那是「谁拿着这个计划」的唯一记录。

另一条看起来更快的路是「问机器」：扫一遍进程表。但进程表里有**根本不属于
本计划流程**的东西 —— scheduler 自己的工作进程、nightly 任务、开发者自己的
shell、测试进程。把它们算进去，回答的就不是「这个工作流在干什么」，而是
「这台机器有多忙」。

PRD 的硬约束把这条写死了：「scheduler 与 nightly 等计划之外的执行器不在本
计划范围内，权威记录不得假装覆盖它们」。所以名单必须**只**来自
``plan_routing`` 里声明过的执行器身份。

还有另一半，方向相反但同样要紧：一个**计划自己起的**进程也不等于「这个
计划正在被执行」。计划会起服务（``vp_service``）、起子 agent
（``subagent``）、起工具（``tool``）；这些记录活着，只说明那些进程活着，
不说明这个计划正被谁执行。只有 ledger 里的执行器角色
（``executor`` / ``repair_executor``）才算。

这里钉住这几条契约：

1. 名单 = ``plan_routing`` 里声明了执行器身份的计划，仅此而已；
2. 没有声明执行器身份的计划**不在**名单上；
3. ledger 里的非执行器角色（服务 / 子 agent / 工具）**不是**执行器；
4. ledger 里的执行器角色**是**执行器。
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any, Dict, Optional

import plan_status
import process_ledger


def _declare_executor(
    state_db: Path,
    plan_id: str,
    *,
    role: Optional[str] = None,
    pid: Optional[int] = None,
    token: Optional[str] = None,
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
        "epoch": 1,
        "token": "ledger-token",
    })


# ---------------------------------------------------------------------------
# The roster comes from the record, and from nowhere else
# ---------------------------------------------------------------------------


def test_the_roster_holds_the_plans_that_declare_an_executor(
    isolated_data_root, make_plan
) -> None:
    """A plan is on the roster when its own row says somebody holds it."""
    dispatched = make_plan(phase="executing", version=3, epoch=1)
    untouched = make_plan(phase="queued", version=1, epoch=None)

    _declare_executor(
        isolated_data_root.state_db,
        dispatched,
        role="execution",
        pid=os.getpid(),
        token="token-1",
    )

    roster = plan_status.declared_executor_plans()

    assert dispatched in roster
    assert untouched not in roster


def test_a_plan_without_a_declared_executor_is_not_on_the_roster(
    isolated_data_root, make_plan
) -> None:
    """A plan nobody was handed is not being executed — it is not on the roster."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)

    roster = plan_status.declared_executor_plans()

    assert plan_id not in roster


def test_a_pid_alone_is_enough_to_put_a_plan_on_the_roster(
    isolated_data_root, make_plan
) -> None:
    """The roster asks the row, not the process table: any identity counts."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)

    _declare_executor(isolated_data_root.state_db, plan_id, pid=os.getpid())

    assert plan_id in plan_status.declared_executor_plans()


def test_the_roster_of_an_empty_database_is_empty(isolated_data_root) -> None:
    """Nothing declared, nothing listed."""
    assert plan_status.declared_executor_plans() == []


# ---------------------------------------------------------------------------
# The ledger: only an executor role counts
# ---------------------------------------------------------------------------


def test_a_service_process_is_not_the_plan_executor(
    isolated_data_root, make_plan
) -> None:
    """A service the plan started is a process — it is not the plan being executed."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)
    plan_dir = isolated_data_root.plan_dir(plan_id)

    _record_process(plan_dir, role="vp_service", pid=os.getpid())

    live = process_ledger.live_records(plan_dir)
    assert live, "the ledger should hold the record that was written"

    assert plan_status.executor_ledger_processes(live) == []


def test_a_subagent_process_is_not_the_plan_executor(
    isolated_data_root, make_plan
) -> None:
    """A subagent is the executor's helper, not the executor."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)
    plan_dir = isolated_data_root.plan_dir(plan_id)

    _record_process(plan_dir, role="subagent", pid=os.getpid())

    live = process_ledger.live_records(plan_dir)
    assert plan_status.executor_ledger_processes(live) == []


def test_a_tool_process_is_not_the_plan_executor(
    isolated_data_root, make_plan
) -> None:
    """A tool the executor ran is not the executor either."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)
    plan_dir = isolated_data_root.plan_dir(plan_id)

    _record_process(plan_dir, role="tool", pid=os.getpid())

    live = process_ledger.live_records(plan_dir)
    assert plan_status.executor_ledger_processes(live) == []


def test_the_executor_of_the_plan_is_an_executor(
    isolated_data_root, make_plan
) -> None:
    """The ledger's executor role is the one that counts."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)
    plan_dir = isolated_data_root.plan_dir(plan_id)

    _record_process(plan_dir, role="executor", pid=os.getpid())
    _record_process(plan_dir, role="vp_service", pid=os.getpid() + 1)

    live = process_ledger.live_records(plan_dir)
    processes = plan_status.executor_ledger_processes(live)

    assert [entry["role"] for entry in processes] == ["executor"]
    assert processes[0]["pid"] == os.getpid()


def test_the_repair_executor_is_an_executor_too(
    isolated_data_root, make_plan
) -> None:
    """A repair round dispatches an executor of its own."""
    plan_id = make_plan(phase="verification_repairing", version=3, epoch=1)
    plan_dir = isolated_data_root.plan_dir(plan_id)

    _record_process(plan_dir, role="repair_executor", pid=os.getpid())

    live = process_ledger.live_records(plan_dir)
    processes = plan_status.executor_ledger_processes(live)

    assert [entry["role"] for entry in processes] == ["repair_executor"]


def test_the_executor_roles_are_the_documented_pair() -> None:
    """The set of ledger roles that mean "an executor of this plan" is written down."""
    assert plan_status.EXECUTOR_LEDGER_ROLES == frozenset({
        "executor",
        "repair_executor",
    })
