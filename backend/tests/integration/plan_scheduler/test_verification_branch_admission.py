"""纯验证分支的计划排进队列之后，调度器准入它时派的是**验证轮次**。

背景
----
纯验证分支的计划没有任务清单：它不做开发执行，验证轮次就是它唯一的
工作面。计划书审完之后它不再当场跑起来，而是**排队**等调度器给一个空
槽位 —— 跑起来的时机由调度器说了算（容量是全局的）。

准入那一刻，调度器把「准入了」这个决定交给**出口**（sink），出口决定这条
计划**怎么**开始。开发分支的答案是「执行开发任务」；纯验证分支的答案是
「跑一个验证轮次」—— 它压根没有任务清单可执行。

这条分派过去挂在**暂停检查点**的 ``kind`` 上（「这条被打断的是哪一侧」
就恢复哪一侧）。而一条刚从计划书审核走进队列的计划**从来没有被打断过**：
它没有检查点，于是会被派给执行侧 —— 然后失败，因为没有任务可跑。

所以这里钉的是两件事：

1. 队列里有一条纯验证计划、容量有空位时 → 准入发生，而且派的是**验证
   启动**（不是执行启动）；
2. 容量满了 → **不准入**（计划继续排队，什么都不发生）。

出口用的是**生产的那一个**（``server._scheduler_sink``）—— 派发逻辑住在
那里，替身只替掉「启动」这个动作本身（真的启动会拉起模型）。

为什么计划书在盘上就够了
------------------------
纯验证分支的判定来自产物（``plan_artifacts.detect``）：目录里有计划书、
**没有**任务清单 → 纯验证分支。计划书的内容在这一层不参与判定 —— 这一层
只问「这是哪条分支」，「审没审完」是验证侧自己的门禁。
"""

from __future__ import annotations

import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

import pytest

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import server  # noqa: E402
from plan_scheduler.capacity import CapacityLedger  # noqa: E402
from plan_scheduler.commands import CommandExecutor  # noqa: E402
from plan_scheduler.config import SchedulerConfig  # noqa: E402
from plan_scheduler.engine import PlanSchedulerEngine  # noqa: E402
from plan_scheduler.facts import PlanFactsReader  # noqa: E402
from plan_scheduler.store import SqliteSchedulerStore  # noqa: E402
from tests.fixtures.authority_harness import insert_plan_routing_row  # noqa: E402


#: 那一刻。每一条用例都从它开始 —— 时钟是注入的，读墙上时钟的用例，
#: 答案就取决于它什么时候跑。
BASE_EPOCH = datetime(2026, 12, 1, 9, 0, 0, tzinfo=timezone.utc).timestamp()

#: 一条纯验证分支的计划：目录里只有计划书，没有任务清单。
VERIFY_PLAN = "vp-queued-1"

#: 占着槽位的计划（容量满时用）。
HOLDER = "dev-holder-1"

#: 最小运行时：刚起的运行受保护，谁也不许打断它。
MIN_RUNTIME = 600.0


# ---------------------------------------------------------------------------
# 替身
# ---------------------------------------------------------------------------


class FakeClock:
    """用例自己动的时钟。"""

    def __init__(self, now: float = BASE_EPOCH) -> None:
        self._now = float(now)

    def __call__(self) -> float:
        """现在几点（epoch 秒）。"""
        return self._now


class StaticConfigLoader:
    """永远答同一份配置快照的加载器。"""

    def __init__(self, **overrides: Any) -> None:
        self.config = SchedulerConfig(**overrides)

    def current(self) -> SchedulerConfig:
        """这份快照。"""
        return self.config


def _result(plan_id: str, dispatched: str) -> Any:
    """一个够用的 ``LifecycleResult`` 替身。"""

    class _Result:
        plan_id = plan_id
        dispatched = dispatched
        berth_phase = "queued"
        final_phase = "queued"
        checkpoint = None
        detail = dispatched + "(fresh)"

        @property
        def phase(self) -> str:
            return self.final_phase

        @property
        def ok(self) -> bool:
            return True

    return _Result()


class RecordingLifecycle:
    """生命周期替身：只记下「谁被派去启动」。

    它**不**启动任何东西 —— 真的启动会拉起模型、跑工作区、动相位。这里
    要回答的问题是「准入那一刻派的是哪一侧」，所以替身只回答这一件。
    """

    def __init__(self) -> None:
        self.calls: List[Any] = []

    def start_verification(self, plan_id: str, spec: Any = None) -> Any:
        """派给验证侧。"""
        self.calls.append(("start_verification", plan_id))
        return _result(plan_id, "verification")

    def start_plan(self, plan_id: str, spec: Any = None) -> Any:
        """派给执行侧。"""
        self.calls.append(("start_plan", plan_id))
        return _result(plan_id, "execution")

    def stop_plan(self, plan_id: str, requeue: bool = False) -> Any:
        """停。"""
        self.calls.append(("stop_plan", plan_id))
        return _result(plan_id, "stopped")

    def requeue_plan(self, plan_id: str) -> Any:
        """回到队列。"""
        self.calls.append(("requeue_plan", plan_id))
        return _result(plan_id, "requeued")

    def pause_plan(self, plan_id: str) -> Any:
        """挂起。"""
        self.calls.append(("pause_plan", plan_id))
        return _result(plan_id, "paused")


class _Engine(PlanSchedulerEngine):
    """生产引擎，只是把 tick 摆在一个用例能叫的名字下面。"""

    def tick(self) -> None:
        """跑一个 tick，生产顺序。"""
        self._run_tick()


# ---------------------------------------------------------------------------
# 场景
# ---------------------------------------------------------------------------


def _iso(epoch: float) -> str:
    """状态库写时间戳的样子。"""
    return (
        datetime.fromtimestamp(epoch, tz=timezone.utc)
        .replace(microsecond=0)
        .strftime("%Y-%m-%dT%H:%M:%SZ")
    )


def _write_verification_plan(plan_dir: Path) -> None:
    """落一份计划书（内容在这一层不参与分支判定）。"""
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "verification-plan.md").write_text(
        "# 验证计划书\n\n## 1. 概述\n\n一条纯验证分支的计划。\n",
        encoding="utf-8",
    )


def _routing(conn: sqlite3.Connection, plan_id: str, phase: str) -> None:
    """写计划的 routing 事实：它在哪个相位上。

    走权威 harness 的唯一写入器：测试模块不再手写 ``plan_routing`` 的
    INSERT（单一写路径门禁）。
    """
    insert_plan_routing_row(
        conn,
        plan_id,
        replace=True,
        current_phase=phase,
        updated_at=_iso(BASE_EPOCH),
    )


def _execution(
    conn: sqlite3.Connection, plan_id: str, project_dir: str, *, running: bool
) -> None:
    """写计划的执行事实。"""
    conn.execute(
        "INSERT OR REPLACE INTO plan_execution "
        "(plan_id, attempt_count, project_dir, next_run_at, exec_pid, "
        " exec_status, started_at, updated_at) "
        "VALUES (?, 1, ?, NULL, ?, ?, ?, ?)",
        (
            plan_id,
            project_dir,
            os.getpid() if running else None,
            "running" if running else "stopped",
            _iso(BASE_EPOCH),
            _iso(BASE_EPOCH),
        ),
    )


def _slot(conn: sqlite3.Connection, plan_id: str, *, age: float) -> None:
    """给计划一个槽位（``age`` 秒之前拿到的）。"""
    conn.execute(
        "INSERT OR REPLACE INTO scheduler_slot "
        "(plan_id, acquired_at, updated_at) VALUES (?, ?, ?)",
        (plan_id, _iso(BASE_EPOCH - age), _iso(BASE_EPOCH)),
    )


class Scene:
    """用例驱动的世界。"""

    def __init__(
        self,
        engine: Any,
        lifecycle: RecordingLifecycle,
        conn: sqlite3.Connection,
        clock: FakeClock,
    ) -> None:
        self.engine = engine
        self.lifecycle = lifecycle
        self.conn = conn
        self.clock = clock

    def close(self) -> None:
        """把连接还回去。"""
        try:
            self.conn.close()
        except sqlite3.Error:  # pragma: no cover - defensive
            pass


def _build_scene(db: Any, *, capacity_full: bool) -> Scene:
    """搭出场景：一条排队中的纯验证计划（可选：外加一个占着槽位的计划）。"""
    conn = db.connect()
    clock = FakeClock()
    store = SqliteSchedulerStore()
    facts = PlanFactsReader(conn, server.PLANS_DIR, clock=clock)
    ledger = CapacityLedger(store, facts, clock)
    lifecycle = RecordingLifecycle()
    config = SchedulerConfig(
        enabled=True,
        dry_run=False,
        capacity=1,
        min_runtime_seconds=MIN_RUNTIME,
        tick_seconds=0.01,
        command_timeout_seconds=10.0,
    )
    loader = StaticConfigLoader(
        enabled=True,
        dry_run=False,
        capacity=1,
        min_runtime_seconds=MIN_RUNTIME,
        tick_seconds=0.01,
        command_timeout_seconds=10.0,
    )
    commands = CommandExecutor(
        store,
        ledger,
        lifecycle,
        facts=facts,
        conn=conn,
        capacity=1,
        min_runtime_seconds=MIN_RUNTIME,
        clock=clock,
        config_provider=loader,
    )

    # **生产的那一个出口**：派发逻辑住在它里面。
    sink = server._scheduler_sink(config, lifecycle, facts, store, conn)

    engine = _Engine(
        config_loader=loader,
        store=store,
        facts=facts,
        ledger=ledger,
        commands=commands,
        sink=sink,
        clock=clock,
    )

    # 场景本身：一条排着队的纯验证计划（目录里只有计划书）。
    _write_verification_plan(server.PLANS_DIR / VERIFY_PLAN)
    _routing(conn, VERIFY_PLAN, "queued")

    if capacity_full:
        holder_dir = server.PLANS_DIR / HOLDER
        holder_dir.mkdir(parents=True, exist_ok=True)
        (holder_dir / "tasks.json").write_text(
            '{"requirement": "占着槽位的开发分支计划", "tasks": []}',
            encoding="utf-8",
        )
        _routing(conn, HOLDER, "executing")
        _execution(conn, HOLDER, str(holder_dir), running=True)
        # 刚拿到的槽位：受保护，谁也不许打断它。
        _slot(conn, HOLDER, age=0.0)

    return Scene(engine, lifecycle, conn, clock)


@pytest.fixture
def scene(db_factory: Any) -> Any:
    """容量有空的场景。"""
    world = _build_scene(db_factory(), capacity_full=False)
    try:
        yield world
    finally:
        world.close()


@pytest.fixture
def full_scene(db_factory: Any) -> Any:
    """容量满了的场景。"""
    world = _build_scene(db_factory(), capacity_full=True)
    try:
        yield world
    finally:
        world.close()


# ---------------------------------------------------------------------------
# 1. 容量有空位 → 准入，而且派的是验证启动
# ---------------------------------------------------------------------------


def test_queued_verification_plan_is_admitted_as_a_verification_round(
    scene: Scene,
) -> None:
    """排队中的纯验证计划被准入时，派的是**验证启动**。

    如果派的是执行启动，这条计划就会去找任务清单 —— 而它没有：纯验证
    分支的计划书就是它全部的工作面。
    """
    scene.engine.tick()

    assert scene.lifecycle.calls == [
        ("start_verification", VERIFY_PLAN),
    ], (
        "准入一条排队中的纯验证计划，派发的必须是验证启动；"
        f"实际派的是 {scene.lifecycle.calls!r}"
    )


def test_a_development_plan_is_still_admitted_as_an_execution(
    db_factory: Any,
) -> None:
    """开发分支**一个字没变**：准入仍然派执行启动。

    这条用例是纯验证分支那条的对照：同一条链路、同一套出口，只有分支
    不同 —— 派发必须不同。
    """
    world = _build_scene(db_factory(), capacity_full=False)
    try:
        plan_dir = server.PLANS_DIR / "dev-queued-1"
        plan_dir.mkdir(parents=True, exist_ok=True)
        (plan_dir / "tasks.json").write_text(
            '{"requirement": "开发分支的计划", "tasks": []}', encoding="utf-8"
        )
        _routing(world.conn, "dev-queued-1", "queued")

        world.engine.tick()

        assert world.lifecycle.calls == [
            ("start_plan", "dev-queued-1"),
        ], (
            "开发分支的准入必须仍然派执行启动；"
            f"实际派的是 {world.lifecycle.calls!r}"
        )
    finally:
        world.close()


# ---------------------------------------------------------------------------
# 2. 容量满了 → 不准入
# ---------------------------------------------------------------------------


def test_queued_verification_plan_is_not_admitted_when_the_capacity_is_full(
    full_scene: Scene,
) -> None:
    """容量满了 → 不准入：计划继续排队，什么都不发生。

    容量是全局的，验证轮次占的也是同一个池子 —— 满的时候它必须等，
    而不是插队。
    """
    full_scene.engine.tick()

    assert full_scene.lifecycle.calls == [], (
        "容量满的时候不准入任何计划；"
        f"实际发生了 {full_scene.lifecycle.calls!r}"
    )

    row = full_scene.conn.execute(
        "SELECT current_phase FROM plan_routing WHERE plan_id = ?",
        (VERIFY_PLAN,),
    ).fetchone()
    assert row is not None and str(row[0]) == "queued", (
        "没被准入的计划必须还在队列里"
    )
