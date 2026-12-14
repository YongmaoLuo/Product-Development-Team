"""任务生成成功后，相位应推进到 ``tasks_generation``。

回归（2026-12-14 现场）：``POST /api/tasks/{plan_id}/generate`` 把
tasks.json 写完之后原地返回，从头到尾没有 ``state.transition_to(...)``
—— 而同族的 ``generate_prd`` / ``generate_arch`` / ``generate_test_design``
三个生成端点都在产物落盘之后 ``transition_to("<x>_generation")``。
结果：一条 ``test_approved`` 的计划生成完任务，相位还停在「测试通过」，
既没有走到「任务生成」，也没有从 ``test_approved`` 直通 ``queued`` 的边
可走（``PHASE_TRANSITIONS["test_approved"]`` 只有
``test_refining / preflight_review / tasks_generation / executing``）。

本文件钉住两件事：

1. 生成成功 → ``plan_routing.current_phase == "tasks_generation"``；
2. 相位挪不动时（计划已经在 ``queued`` —— 那个相位没有回
   ``tasks_generation`` 的边）生成仍然返回 200：产物已经落盘，相位这一步
   失败不许把一次成功的生成变成 500。
"""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from typing import Any, Dict, Optional

import pytest
from fastapi.testclient import TestClient

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import server  # noqa: E402
from routes import phases as phases_routes  # noqa: E402
from server import app  # noqa: E402
from state_machine.db.connection import open as open_db  # noqa: E402
from state_machine.db.schema import migrate  # noqa: E402
from state_machine.repositories.routing_repository import (
    RoutingRepository,
)  # noqa: E402

client = TestClient(app)

PLAN_ID = "tasks-generate-advances-phase"


# ---------------------------------------------------------------------------
# 替身：不调模型，不真的校验 workspace（路由自己写 tasks.json）
# ---------------------------------------------------------------------------


class _FakeTasksGenerator:
    """``TasksGenerator`` 的最小替身 —— 三个方法各回一个固定答案。"""

    def __init__(self, coding_tool: Any, plan_dir: Path, **kwargs: Any) -> None:
        self.plan_dir = plan_dir

    def generate(self) -> Dict[str, Any]:
        return {"tasks": [{"id": "1", "title": "noop"}]}

    def validate_workspace(
        self,
        tasks_data: Dict[str, Any],
        search_dirs: Any = None,
        formal_repo_dir: Any = None,
    ) -> Dict[str, Any]:
        return tasks_data

    def harden_for_execution(self, tasks_data: Dict[str, Any]) -> Dict[str, Any]:
        return tasks_data


class _FakeCodingTool:
    """``create_coding_tool`` 的替身 —— 这个用例不碰模型。"""


@pytest.fixture(autouse=True)
def _stub_generator(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(phases_routes, "TasksGenerator", _FakeTasksGenerator)
    monkeypatch.setattr(
        server, "create_coding_tool", lambda *a, **k: _FakeCodingTool()
    )


# ---------------------------------------------------------------------------
# 种子：一个 plan 目录 + 一行 plan_routing
# ---------------------------------------------------------------------------


def _seed(phase: str) -> Path:
    """种出计划目录与 routing 行；返回计划目录。"""
    plans_dir = Path(server.PLANS_DIR)
    plan_dir = plans_dir / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)

    conn = open_db(server._state_db_path(None))
    try:
        migrate(conn)
        repo = RoutingRepository(conn)
        if repo.find(PLAN_ID) is None:
            repo.insert(PLAN_ID, phase)
    finally:
        conn.close()
    return plan_dir


def _routing_phase() -> Optional[str]:
    conn = open_db(server._state_db_path(None))
    try:
        migrate(conn)
        row = RoutingRepository(conn).current(PLAN_ID)
    finally:
        conn.close()
    return None if row is None else row.get("current_phase")


# ---------------------------------------------------------------------------
# 1) 生成成功 → 相位变成 tasks_generation
# ---------------------------------------------------------------------------


def test_generate_tasks_advances_phase_to_tasks_generation() -> None:
    """生成完任务，``current_phase`` 从 test_approved 变成 tasks_generation。"""
    plan_dir = _seed("test_approved")

    resp = client.post(f"/api/tasks/{PLAN_ID}/generate")

    assert resp.status_code == 200, resp.text
    assert (plan_dir / "tasks.json").exists()
    assert _routing_phase() == "tasks_generation"


# ---------------------------------------------------------------------------
# 2) 相位挪不动时，生成本身仍然成功
# ---------------------------------------------------------------------------


def test_generate_tasks_succeeds_when_phase_cannot_move() -> None:
    """已经在 ``queued`` 的计划生成成功，但相位不动、也不 500。

    ``queued`` 没有回 ``tasks_generation`` 的边 —— 相位这一步失败只记
    warning；tasks.json 已经落盘，这一次生成仍然是一次成功的生成。
    """
    plan_dir = _seed("queued")

    resp = client.post(f"/api/tasks/{PLAN_ID}/generate")

    assert resp.status_code == 200, resp.text
    assert (plan_dir / "tasks.json").exists()
    assert _routing_phase() == "queued"


# ---------------------------------------------------------------------------
# 3) 写入被吞掉时 —— transition_to 不抛，但路由要留下一句 warning
# ---------------------------------------------------------------------------


def test_generate_tasks_warns_when_the_phase_write_is_swallowed(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """写入被吞（_save_state_to_sqlite 返回 False）时 transition_to 不抛，
    但路由要重新读一次权威行并留下一句 warning。"""
    plan_dir = _seed("test_approved")
    real_plan_state = server.PlanState

    class _SwallowingPlanState(real_plan_state):
        def _save_state_to_sqlite(self, *args: Any, **kwargs: Any) -> bool:
            return False

    monkeypatch.setattr(server, "PlanState", _SwallowingPlanState)
    with caplog.at_level(logging.WARNING):
        resp = client.post(f"/api/tasks/{PLAN_ID}/generate")

    assert resp.status_code == 200, resp.text
    assert (plan_dir / "tasks.json").exists()
    assert _routing_phase() == "test_approved"
    assert any(
        "did not land" in rec.getMessage() and "tasks_generation" in rec.getMessage()
        for rec in caplog.records
    )
