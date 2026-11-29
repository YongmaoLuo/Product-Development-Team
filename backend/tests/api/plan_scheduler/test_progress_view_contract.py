"""状态接口附加 ``progress_view``：旧键一个不少，领域对象只格式化一次（任务 15）。

背景
----
``plan_status.build_progress_view``（任务 14）把一条计划的进度**格式化一次**：
相位、验证轮次、任务计数、运行时长、容量占用，全部是服务端算好的字符串或
数字。它的两个消费者是飞书卡片与调度器页面 —— 两者渲染同一份快照，就不能
各自再拼一遍措辞。

这个契约钉住的是**暴露方式**：详情读路径已经存在
（``GET /api/plan/{id}/status``），所以**不新开端点**，只在既有响应上附加
一个字段：

1. 既有键一个不少 —— ``progress_view`` 是**附加**，不是替换；
2. ``progress_view.phase.code`` 与顶层 ``phase`` 相等，
   ``progress_view.phase.label`` 与顶层 ``label`` 相等 —— 一个相位、一张
   标签表，两个读者不可能对不上；
3. ``progress_view.tasks`` 的键集**精确**（不多不少）；
4. 路由**不二次加工** —— 响应里的 ``progress_view`` 与直接调用
   ``build_progress_view`` 逐字段相等。

边界
----
* 从未执行过的计划：``runtime.elapsed_sec`` 序列化为 ``null``，**不得**
  归一化成 ``0`` —— ``0`` 是合法的时长（刚开始不到一秒），拿它当哨兵就
  会让消费方猜。
* 跑着的计划：时长读**计划时钟**（``plan_execution.started_at``），不读
  槽位时钟 —— 调度器一重启，槽位时钟归零，页面就会告诉操作者「跑了
  半小时的计划刚开始」。
"""

from __future__ import annotations

import copy
import time
from typing import Any, Dict, List, Optional

import pytest
from fastapi.testclient import TestClient

from server import app, invalidate_plans_cache

client = TestClient(app)

#: 一个**已知**相位与它的标签（``plan_state.PHASE_LABELS``）。
KNOWN_PHASE = "verification_running"
KNOWN_LABEL = "验证中"

#: 状态接口的既有键（任务 13 之后）。``progress_view`` 是**附加**的。
LEGACY_STATUS_KEYS = (
    "plan_id",
    "phase",
    "label",
    "current_phase",
    "current_phase_label",
    "phase_source",
    "verification_status",
    "verification_round",
    "verification_max_rounds",
    "verification_stop_reason",
    "execution_in_flight",
    "verification_in_flight",
    "tasks",
    "current_task",
    "next_task",
    "current_activity",
    "divergences",
    "summary",
    "execution",
    "verification",
)

#: ``ProgressView`` 的七个段落 —— 键集是**精确**的。
PROGRESS_VIEW_KEYS = {
    "phase",
    "verification",
    "tasks",
    "in_progress_tasks",
    "recent_activity",
    "runtime",
    "capacity",
}

#: ``TasksView`` 的六个键。
TASKS_VIEW_KEYS = {
    "total",
    "completed",
    "running",
    "failed",
    "pending",
    "summary_label",
}

#: 计划开始的那一刻。本地时区的朴素 ISO 串 —— 写它的人用的就是这个时区，
#: 所以读它的人也必须按本地时区读。
STARTED_AT = "2026-11-14T22:30:00"

#: 钉住的「现在」：比开始时刻晚 1830 秒（30 分 30 秒）。
NOW = time.mktime(time.strptime(STARTED_AT, "%Y-%m-%dT%H:%M:%S")) + 1830


@pytest.fixture(autouse=True)
def _isolated_plans_dir(monkeypatch, tmp_path):
    """把 ``PLANS_DIR`` 指到 tmp 目录，并让列表缓存每次都是冷的。

    列表带缓存，而缓存键里没有 ``PLANS_DIR``：不主动失效就可能读到上一个
    用例的答案 —— 那种绿是假的。
    """
    monkeypatch.setattr("server.PLANS_DIR", tmp_path / "plans")
    (tmp_path / "plans").mkdir(parents=True, exist_ok=True)
    invalidate_plans_cache()
    yield
    invalidate_plans_cache()


@pytest.fixture
def seed_plan():
    """种一条计划，返回它的 id。

    ``started_at`` 给了就再写一行 ``plan_execution`` —— 那是**计划时钟**的
    起点（``plan_execution.started_at``），也就是进度视图读的那个时钟。
    """

    def _seed(
        plan_id: str,
        *,
        phase: str = KNOWN_PHASE,
        files: Optional[Dict[str, str]] = None,
        started_at: Optional[str] = None,
    ) -> str:
        from server import PLANS_DIR, _state_db_path
        from state_machine.db.connection import open as open_db
        from state_machine.db.schema import migrate
        from state_machine.repositories.execution_repository import (
            ExecutionRepository,
        )
        from state_machine.repositories.routing_repository import (
            RoutingRepository,
        )

        plan_dir = PLANS_DIR / plan_id
        plan_dir.mkdir(parents=True, exist_ok=True)
        for name, content in (files or {}).items():
            (plan_dir / name).write_text(content, encoding="utf-8")

        conn = open_db(_state_db_path(None))
        try:
            migrate(conn)
            routing = RoutingRepository(conn)
            if routing.find(plan_id) is None:
                routing.insert(plan_id, phase)
            if started_at is not None:
                ExecutionRepository(conn).insert(
                    plan_id,
                    exec_status="running",
                    exec_pid=4242,
                    started_at=started_at,
                )
        finally:
            conn.close()
        return plan_id

    return _seed


@pytest.fixture
def pinned_clock(monkeypatch):
    """把路由读时钟的那一处钉住。

    进度视图是纯函数：时刻由调用方给（``build_progress_view`` 自己不读
    时钟）。路由读一次时钟，测试就把那一次钉住 —— 时长因此是确定的
    1830 秒，而不是「差不多 1830 秒」。
    """
    import routes.plans as plans_route

    monkeypatch.setattr(plans_route, "_now_epoch", lambda: NOW)


def _status(plan_id: str) -> Dict[str, Any]:
    """``GET /api/plan/{id}/status`` 的返回。"""
    response = client.get(f"/api/plan/{plan_id}/status")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert isinstance(payload, dict), payload
    return payload


def test_status_keeps_legacy_keys_and_adds_progress_view(seed_plan):
    """既有键一个不少，多一个 ``progress_view``。

    新字段是**附加**的：详情读路径已经存在，卡片、页面、CLI 都已经在读
    它。少一个既有键，或者把 ``progress_view`` 做成替换而不是附加，读者
    就得改一遍 —— 这正是「只附加字段」要防的事。
    """
    plan_id = seed_plan(
        "progress-view-legacy-keys",
        files={"tasks.json": "[]"},
    )

    data = _status(plan_id)

    for key in LEGACY_STATUS_KEYS:
        assert key in data, (
            f"状态响应少了既有键 {key!r}：{sorted(data)}"
        )

    assert "progress_view" in data, sorted(data)
    view = data["progress_view"]
    assert isinstance(view, dict), view
    # 视图的七个段落一个不少（``ProgressView`` 的契约，任务 14）。这里只钉
    # 「都在」—— 键集**精确**的那一条是下面 ``tasks`` 的那条。
    assert PROGRESS_VIEW_KEYS <= set(view), sorted(view)
    for section in sorted(PROGRESS_VIEW_KEYS):
        assert isinstance(view[section], (dict, list)), (section, view[section])


def test_progress_view_phase_matches_top_level(seed_plan):
    """视图里的相位与顶层是**同一个**相位，同一个标签。

    顶层 ``phase`` 是机器值、``label`` 是它的中文标签（任务 13）；视图里
    的是 ``{code, label}`` 这一对。两处必须逐字相等 —— 顶层来自
    ``plan_state.phase_label``，视图来自同一个函数，同一张表，不可能
    对不上；对不上就说明有一处自己拼了标签。
    """
    plan_id = seed_plan(
        "progress-view-phase",
        files={"tasks.json": "[]"},
    )

    data = _status(plan_id)
    view = data["progress_view"]

    assert data["phase"] == KNOWN_PHASE, data
    assert data["label"] == KNOWN_LABEL, data
    assert view["phase"]["code"] == data["phase"], view
    assert view["phase"]["label"] == data["label"], view


def test_progress_view_tasks_keys_exact(seed_plan):
    """``progress_view.tasks`` 的键集是**精确**的。

    键集精确，契约才是契约：多一个键，消费方就得防御它；少一个键，它就
    读不到。这六个键是任务计数（五个数字）加上那句已经排好的话。
    """
    plan_id = seed_plan(
        "progress-view-tasks",
        files={"tasks.json": "[]"},
    )

    data = _status(plan_id)
    tasks = data["progress_view"]["tasks"]

    assert set(tasks) == TASKS_VIEW_KEYS, sorted(tasks)
    assert isinstance(tasks["summary_label"], str), tasks
    assert tasks["summary_label"], tasks


def test_progress_view_not_reprocessed_by_route(monkeypatch, seed_plan):
    """路由**不二次加工**：视图就是构建器算出来的那一份。

    视图是纯函数，同样的输入 + 同样的时刻 → 同样的输出。所以路由把
    构建器的结果原样交出去之后，响应里的 ``progress_view`` 必须与
    「直接调用 ``build_progress_view``」逐字段相等。路由要是自己再改一
    改（补一个键、换一种措辞、把 ``None`` 变成 ``0``），这里就会红。
    """
    import plan_status

    real_builder = plan_status.build_progress_view
    calls: List[Any] = []

    def _recording_builder(*args, **kwargs):
        # 深拷贝：路由随后会把 ``progress_view`` 挂回那个 payload 上，
        # 存活的引用看到的就是**改过**的 payload 了。
        calls.append((copy.deepcopy(args), copy.deepcopy(kwargs)))
        return real_builder(*args, **kwargs)

    monkeypatch.setattr(plan_status, "build_progress_view", _recording_builder)

    plan_id = seed_plan(
        "progress-view-not-reprocessed",
        files={"tasks.json": "[]"},
    )

    data = _status(plan_id)

    assert calls, "路由没有调用 build_progress_view"
    args, kwargs = calls[-1]
    expected = real_builder(*args, **kwargs).to_dict()

    assert set(data["progress_view"]) == set(expected), (
        sorted(data["progress_view"]), sorted(expected)
    )
    for key in expected:
        assert data["progress_view"][key] == expected[key], (
            f"progress_view.{key} 被路由改过了："
            f"{data['progress_view'][key]!r} != {expected[key]!r}"
        )


def test_never_executed_plan_reports_null_elapsed(seed_plan):
    """从未执行过的计划：``elapsed_sec`` 是 ``null``，不是 ``0``。

    ``0`` 是合法的时长（刚开始不到一秒），拿它当「没跑过」的哨兵，就
    分不出「没跑过」与「刚开始」。所以是 ``None`` 序列化成 ``null``，
    外加一个 ``has_run`` 布尔。
    """
    plan_id = seed_plan(
        "progress-view-never-ran",
        files={"tasks.json": "[]"},
    )

    data = _status(plan_id)
    runtime = data["progress_view"]["runtime"]

    assert runtime["has_run"] is False, runtime
    assert runtime["elapsed_sec"] is None, runtime
    assert runtime["label"] == "—", runtime


def test_running_plan_reports_the_plan_clock(seed_plan, pinned_clock):
    """跑着的计划：时长读**计划时钟**，不是槽位时钟。

    预置的计划时钟是 1830 秒（30 分 30 秒）。槽位时钟是另一个时钟 ——
    调度器一重启它就归零；拿它当运行时长，页面会告诉操作者「跑了半小时
    的计划刚开始」。
    """
    plan_id = seed_plan(
        "progress-view-running",
        files={"tasks.json": "[]"},
        started_at=STARTED_AT,
    )

    data = _status(plan_id)
    runtime = data["progress_view"]["runtime"]

    assert runtime["has_run"] is True, runtime
    assert runtime["elapsed_sec"] == 1830, runtime
    assert runtime["label"] == "30 分 30 秒", runtime
