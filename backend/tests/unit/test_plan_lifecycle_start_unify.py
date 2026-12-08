"""「启动一个计划」的归一化：派给谁由实时状态与当前相位决定。

被钉住的行为
------------

1. **派给谁不再由检查点的 ``kind`` 决定。** 派给谁由「此刻谁在飞」与
   「这条计划现在在哪个相位」决定 —— 与 ``stop_plan`` 同一套判据。检查点
   只决定**恢复了什么**。
2. **终止 ≠ 被打断。** 一份 ``reason='verification_terminal'`` 的检查点
   说的是「那一轮结束了」，不是「那一轮被打断了」；它不是恢复点，下一次
   启动是**新的一轮**。
3. **被打断之后仍然回到被打断的那一侧。** ``server_shutdown`` /
   ``user_pause`` 这类 reason 仍然是恢复点。
4. **在飞的那一侧赢。** 验证在飞就派验证，执行在飞就派执行 —— 与
   ``stop_plan`` 的实时分派一致。
5. **四条历史端点带弃用标记**（OpenAPI 的 ``deprecated`` + 响应头 +
   一条日志）。

测试从**生产入口**进去：``POST /api/plan/{plan_id}/lifecycle/start``。
被测的是**分派**，不是端点自己的语义：既有 start 端点在这里被换成记录
器，端点语义另有测试钉着。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

#: ``/api/*`` 强制要求的头（``backend/request_guard.py``）。少了它，
#: 请求在进路由之前就被挡掉。
GUARD_HEADERS = {"X-PDT-Request": "1"}


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _make_plan(plans_dir: Path, plan_id: str, phase: str) -> Path:
    """建一个计划目录，并写一份遗留相位快照（相位 = ``phase``）。"""
    plan_dir = plans_dir / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "plan_state.json").write_text(
        json.dumps({"plan_id": plan_id, "current_phase": phase}),
        encoding="utf-8",
    )
    return plan_dir


def _write_checkpoint(plan_dir: Path, kind: str, reason: str) -> dict:
    """在计划目录里写一份 pause 检查点（``kind`` 与 ``reason`` 都写死）。"""
    from pause_state import write_pause_checkpoint

    return write_pause_checkpoint(
        plan_dir,
        kind=kind,
        project_dir="/tmp/project",
        reason=reason,
    )


def _start(client: TestClient, plan_id: str, body: dict | None = None) -> dict:
    """从生产入口启动这个计划，返回门面的回答。"""
    response = client.post(
        f"/api/plan/{plan_id}/lifecycle/start",
        json=body if body is not None else {},
        headers=GUARD_HEADERS,
    )
    assert response.status_code == 200, (
        f"the lifecycle start was refused with {response.status_code}: "
        f"{response.text!r}"
    )
    return response.json()


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def plans_dir(tmp_path, monkeypatch):
    """把 ``server.PLANS_DIR`` 指到 tmp_path。"""
    import server

    target = tmp_path / "plans"
    target.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(server, "PLANS_DIR", target)
    return target


@pytest.fixture
def handler_calls(monkeypatch):
    """把既有 start / stop 端点换成记录器，返回调用记录列表。

    ``import server`` 必须排在 ``from routes import ...`` 前面：
    ``routes.execution`` / ``routes.verification`` 在模块层 import
    ``server``，而 ``server`` 在文件末尾 import 这两个 routes 模块 ——
    顺序反了就是一次半初始化的循环导入。
    """
    import server  # noqa: F401  (import 顺序是承重墙，见 docstring)

    from routes import execution as routes_execution
    from routes import verification as routes_verification

    calls = []

    def fake_start_execution(plan_id, req=None):
        calls.append(("start", "execution", plan_id))

    def fake_start_verification(plan_id, req=None):
        calls.append(("start", "verification", plan_id))

    def fake_stop_execution(plan_id, discard=False):
        calls.append(("stop", "execution", plan_id))
        return {"status": "stopped"}

    def fake_stop_verification(plan_id):
        calls.append(("stop", "verification", plan_id))

    monkeypatch.setattr(routes_execution, "start_execution", fake_start_execution)
    monkeypatch.setattr(
        routes_verification, "start_verification", fake_start_verification,
    )
    monkeypatch.setattr(routes_execution, "stop_execution", fake_stop_execution)
    monkeypatch.setattr(
        routes_verification, "stop_verification", fake_stop_verification,
    )
    return calls


@pytest.fixture
def client():
    """真后端的测试客户端。"""
    from server import app

    return TestClient(app)


@pytest.fixture
def live_state(monkeypatch):
    """把「谁在飞」的状态清干净，并给回两个开关。"""
    import server

    server._execution_state.clear()
    server._verification_state.clear()
    yield server
    server._execution_state.clear()
    server._verification_state.clear()


# ---------------------------------------------------------------------------
# ① 终止 ≠ 被打断
# ---------------------------------------------------------------------------


def test_terminal_checkpoint_is_not_a_resume_point(
    plans_dir, handler_calls, client,
):
    """验证终止（``reason='verification_terminal'``）→ 不是恢复点。

    这份检查点说的是「那一轮**结束**了」，不是「那一轮被打断了」。所以
    下一次启动是**新的一轮**（``fresh``），不是把已经结束的那一轮捡起来
    继续跑（``resume``）。
    """
    plan_id = "p1"
    plan_dir = _make_plan(plans_dir, plan_id, phase="verification")
    _write_checkpoint(plan_dir, "verification", "verification_terminal")

    body = _start(client, plan_id)

    assert [call[1] for call in handler_calls] == ["verification"]
    assert body["dispatched"] == "verification"
    assert body["detail"] == "start_verification(fresh)", (
        "a terminated checkpoint was read as a resume point — the next "
        "start would pick up a round that has already ended"
    )


def test_the_same_checkpoint_with_an_interruption_reason_resumes(
    plans_dir, handler_calls, client,
):
    """同样的 kind、同样的相位，reason 换成「被打断」→ 就是恢复点。

    这一格与上一格**只差 reason**。所以「终止 ≠ 被打断」这条区分不是
    「kind 决定一切」的另一种说法：它由 reason 单独决定。
    """
    plan_id = "p1"
    plan_dir = _make_plan(plans_dir, plan_id, phase="verification")
    _write_checkpoint(plan_dir, "verification", "server_shutdown")

    body = _start(client, plan_id)

    assert [call[1] for call in handler_calls] == ["verification"]
    assert body["dispatched"] == "verification"
    assert body["detail"] == "start_verification(resume)"


# ---------------------------------------------------------------------------
# ② 被打断之后仍然回到被打断的那一侧
# ---------------------------------------------------------------------------


def test_interrupted_verification_still_resumes_the_verification_side(
    plans_dir, handler_calls, client,
):
    """验证被打断（``server_shutdown``）→ 仍然回到验证那一侧。

    服务端挂掉的时候相位**不动**（它还在 ``verification_running``），所以
    相位说得清是谁被打断了。
    """
    plan_id = "p1"
    plan_dir = _make_plan(plans_dir, plan_id, phase="verification_running")
    _write_checkpoint(plan_dir, "verification", "server_shutdown")

    body = _start(client, plan_id)

    assert [call[1] for call in handler_calls] == ["verification"]
    assert body["dispatched"] == "verification"
    assert body["detail"] == "start_verification(resume)"


def test_interrupted_execution_still_resumes_the_execution_side(
    plans_dir, handler_calls, client,
):
    """执行被打断（``user_pause``）→ 仍然回到执行那一侧。"""
    plan_id = "p1"
    plan_dir = _make_plan(plans_dir, plan_id, phase="executing")
    _write_checkpoint(plan_dir, "execution", "user_pause")

    body = _start(client, plan_id, body={"project_dir": "/tmp/project"})

    assert [call[1] for call in handler_calls] == ["execution"]
    assert body["dispatched"] == "execution"
    assert body["detail"] == "start_execution(resume)"


# ---------------------------------------------------------------------------
# ③ 实时状态：在飞的那一侧赢
# ---------------------------------------------------------------------------


def test_the_verification_side_wins_while_it_is_in_flight(
    plans_dir, handler_calls, client, live_state,
):
    """验证在飞 → 派验证，哪怕检查点与相位都指向执行。

    这一格钉的是「派给谁由**实时状态**决定」：检查点的 kind 说
    ``execution``、相位说 ``queued``，两者都输给了在飞的那一侧。
    """
    plan_id = "p1"
    plan_dir = _make_plan(plans_dir, plan_id, phase="queued")
    _write_checkpoint(plan_dir, "execution", "user_requested")
    live_state._verification_state[plan_id] = {"verification_status": "running"}

    body = _start(client, plan_id, body={"project_dir": "/tmp/project"})

    assert [call[1] for call in handler_calls] == ["verification"]
    assert body["dispatched"] == "verification"


def test_the_execution_side_wins_while_it_is_in_flight(
    plans_dir, handler_calls, client, live_state,
):
    """执行在飞 → 派执行，哪怕检查点与相位都指向验证。"""
    plan_id = "p1"
    plan_dir = _make_plan(plans_dir, plan_id, phase="verification")
    _write_checkpoint(plan_dir, "verification", "user_stopped")
    live_state._execution_state[plan_id] = {
        "status": "running", "ended_at": None,
    }

    body = _start(client, plan_id, body={"project_dir": "/tmp/project"})

    assert [call[1] for call in handler_calls] == ["execution"]
    assert body["dispatched"] == "execution"


def test_start_picks_the_same_side_stop_would_pick(
    plans_dir, handler_calls, client, live_state,
):
    """start 派的那一侧，与 stop 会停的那一侧是**同一套**判据。

    门面存在的意义就是「外部只需要说『停 p1』或者『启动 p1』，不需要
    知道此刻跑的是执行还是验证」—— 两半必须一致。
    """
    plan_id = "p1"
    _make_plan(plans_dir, plan_id, phase="queued")
    live_state._verification_state[plan_id] = {"verification_status": "running"}

    started = _start(client, plan_id, body={"project_dir": "/tmp/project"})
    handler_calls.clear()

    stop_response = client.post(
        f"/api/plan/{plan_id}/lifecycle/stop", json={}, headers=GUARD_HEADERS,
    )
    assert stop_response.status_code == 200, stop_response.text
    stopped = stop_response.json()

    assert started["dispatched"] == "verification"
    assert stopped["dispatched"] == "verification"
    assert [call[1] for call in handler_calls] == ["verification"]


def test_the_checkpoint_kind_does_not_decide_where_the_start_goes(
    plans_dir, handler_calls, client,
):
    """检查点的 kind **不**决定派给谁 —— 当前相位决定。

    这一格是本次改动的核心：旧规则按 kind 分派，于是磁盘上一份旧检查点
    就能决定一次全新启动的去向。
    """
    plan_id = "p1"
    plan_dir = _make_plan(plans_dir, plan_id, phase="queued")
    _write_checkpoint(plan_dir, "verification", "user_stopped")

    body = _start(client, plan_id, body={"project_dir": "/tmp/project"})

    assert body["dispatched"] == "execution"
    assert [call[1] for call in handler_calls] == ["execution"]


# ---------------------------------------------------------------------------
# ④ 四条历史端点带弃用标记
# ---------------------------------------------------------------------------

LEGACY_ENDPOINTS = (
    "/api/execution/{plan_id}/start",
    "/api/execution/{plan_id}/stop",
    "/api/verification/{plan_id}/start",
    "/api/verification/{plan_id}/stop",
)


def test_the_four_legacy_endpoints_are_marked_deprecated(client):
    """四条历史端点在 OpenAPI 里都带 ``deprecated``。"""
    spec = client.get("/openapi.json").json()

    for path in LEGACY_ENDPOINTS:
        operation = spec["paths"][path]["post"]
        assert operation.get("deprecated") is True, (
            f"{path} carries no deprecation marker"
        )


def test_the_lifecycle_facade_is_not_marked_deprecated(client):
    """门面本身**不是**弃用的 —— 它是继任者。"""
    spec = client.get("/openapi.json").json()

    for path in (
        "/api/plan/{plan_id}/lifecycle/start",
        "/api/plan/{plan_id}/lifecycle/stop",
    ):
        operation = spec["paths"][path]["post"]
        assert operation.get("deprecated") is not True, (
            f"{path} must not be marked deprecated"
        )


def test_a_legacy_endpoint_answers_with_the_deprecation_header(
    plans_dir, client, caplog,
):
    """历史端点的回答带 ``Deprecation: true``，并留下一条日志。

    头在**回答上**（不论那个回答是成功还是拒绝）—— 拒绝也是一个回答，
    而一个被告知「这个端点在退场」的调用方必须被告知，哪怕它这次调用
    被拒了。
    """
    plan_id = "p1"
    _make_plan(plans_dir, plan_id, phase="queued")

    with caplog.at_level(logging.WARNING):
        response = client.post(
            f"/api/verification/{plan_id}/stop", headers=GUARD_HEADERS,
        )

    assert response.headers.get("Deprecation") == "true", (
        f"the answer carried no deprecation header: "
        f"{dict(response.headers)!r}"
    )
    deprecations = [
        record for record in caplog.records
        if "[deprecation]" in record.getMessage()
    ]
    assert deprecations, "the deprecated endpoint left no warning in the log"
    assert "/api/verification/{plan_id}/stop" in deprecations[0].getMessage()
