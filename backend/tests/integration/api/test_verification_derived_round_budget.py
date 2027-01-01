"""验证轮预算按 VP 数推导 —— 路由级（2027-01-01）。

这条契约有两半，两半都在这里从**生产入口**走一遍：

1. **启动**：一个还没有预算的计划按它的验证点数量拿到预算
   （``max(4, ceil(0.75 × n_vps))``），而不是固定的 4。
2. **reset**：预算按「还没 PASSED 的验证点数量」重算，而不是沿用旧预算 ——
   33 个 VP 只剩 2 个没通过 → 预算 4，而不是再来 25 轮。

口径细节（哪些 VP 算「还没解决」、读不到数据时回落什么）由
``backend/tests/unit/test_verification_round_budget.py`` 钉住；这里钉的是
**端点真的用了那个推导** —— 断言都从 HTTP 入口进去，从 HTTP 出口读回来。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import server
from server import app
from state_machine.db.connection import open as open_db
from state_machine.db.schema import migrate
from state_machine.repositories.execution_repository import ExecutionRepository
from state_machine.repositories.routing_repository import RoutingRepository
from state_machine.repositories.verification_repository import (
    VerificationRepository,
)

PLAN_ID = "20270101-derived-budget"


class _DormantThread:
    """``threading.Thread`` stub that never actually starts a thread.

    Same stub as ``test_verification_reset.py`` uses: the round is
    dispatched on a thread, and a real one would spawn verification
    subprocesses (and a real ``_run_auto_verification_loop`` would crash
    inside it, which is noise this file has no reason to produce).
    """

    def __init__(self, *args, **kwargs):
        self._alive = False

    def start(self) -> None:
        return None

    def is_alive(self) -> bool:
        return self._alive


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Per-test PLANS_DIR + state.db isolation (same shape as
    ``test_verification_reset.py``).
    """
    plans_dir = tmp_path / "plans"
    plans_dir.mkdir()
    db_path = tmp_path / "state.db"
    conn = open_db(db_path)
    migrate(conn)

    monkeypatch.setattr(server, "PLANS_DIR", plans_dir)
    monkeypatch.setattr(server, "_state_db_path", lambda request=None: db_path)
    server._execution_state.clear()
    server._verification_legacy_state.clear()
    server._verification_state.clear()
    monkeypatch.setattr(server.threading, "Thread", _DormantThread)

    yield plans_dir, conn, db_path

    server._execution_state.clear()
    server._verification_legacy_state.clear()
    server._verification_state.clear()
    conn.close()


@pytest.fixture
def client():
    return TestClient(app)


def _seed_plan(
    plans_dir: Path,
    db_path: Path,
    *,
    vp_ids=(),
    results=None,
    max_rounds=None,
    phase: str = "verification",
):
    """Seed a plan with a VP list, a report and (optionally) a row.

    ``max_rounds=None`` means **no verification row at all** — that is the
    state of a plan that has never run, and it is the state in which the
    start path has to derive a budget.  (The column itself is
    ``NOT NULL DEFAULT 3``, so a plan that merely has a row always has a
    budget, and the row's budget wins.)
    """
    plan_dir = plans_dir / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)

    if vp_ids:
        (plan_dir / "verification_plan.json").write_text(
            json.dumps({
                "services": [{"name": "api", "port": 8652}],
                "verification_points": [
                    {"id": vp_id, "title": f"point {vp_id}"} for vp_id in vp_ids
                ],
            }),
            encoding="utf-8",
        )
    if results is not None:
        (plan_dir / "verification_report.json").write_text(
            json.dumps({"verification_results": results}),
            encoding="utf-8",
        )

    conn = open_db(db_path)
    try:
        migrate(conn)
        RoutingRepository(conn).insert(PLAN_ID, phase)
        ExecutionRepository(conn).insert(
            plan_id=PLAN_ID,
            project_dir=str(plan_dir / "project"),
        )
        if max_rounds is not None:
            verif = VerificationRepository(conn)
            verif.insert(
                PLAN_ID, verification_status="failed", max_rounds=max_rounds,
            )
            verif.init_round(PLAN_ID, round_n=1, max_rounds=max_rounds)
    finally:
        conn.close()
    return plan_dir


def _row(db_path: Path, table: str) -> dict:
    conn = open_db(db_path)
    try:
        conn.row_factory = sqlite3.Row
        cur = conn.execute(
            f"SELECT * FROM {table} WHERE plan_id = ?", (PLAN_ID,)
        )
        row = cur.fetchone()
        return dict(row) if row else {}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 启动：预算由 VP 总数推导
# ---------------------------------------------------------------------------


def test_a_fresh_plan_is_budgeted_by_its_verification_points(
    env, client, monkeypatch,
):
    """33 个验证点 → 预算 25（``ceil(0.75 × 33) = 25``），不是固定的 4。

    从 ``POST /start``（body 为空）进去，从状态 API 读回来。
    """
    plans_dir, _conn, db_path = env
    _seed_plan(
        plans_dir, db_path,
        vp_ids=[f"VP-{i:03d}" for i in range(33)],
    )

    def _fake_loop(plan_id, plan_dir, project_dir, **kwargs):
        raise AssertionError("the auto-loop must not run in this test")

    monkeypatch.setattr(server, "_run_auto_verification_loop", _fake_loop)
    monkeypatch.setattr(server, "_recover_verification_states", lambda *a, **k: None)

    resp = client.post(f"/api/verification/{PLAN_ID}/start", json={})
    assert resp.status_code == 200, resp.text

    status = client.get(f"/api/verification/{PLAN_ID}/status")
    assert status.status_code == 200, status.text
    assert status.json()["verification_max_rounds"] == 25, (
        "the budget must come from the verification-point count"
    )
    # The authoritative row carries it too — the status API is not the
    # only thing that has to know.
    assert _row(db_path, "plan_verification")["max_rounds"] == 25


def test_a_plan_whose_row_has_no_budget_yet_gets_one_derived(env, client, monkeypatch):
    """生产里真实的状态：计划进入验证相位时，行已经被建出来了，但预算还是 0。

    相位推进会写一行 ``plan_verification``（``max_rounds`` 落成 0），
    所以「没有行」不是生产常态 —— 「行在、预算还是 0」才是。这一条钉的
    是那一条：预算为 0 的行不算「计划自己已有的预算」，推导照样发生。
    """
    plans_dir, _conn, db_path = env
    _seed_plan(
        plans_dir, db_path,
        vp_ids=[f"VP-{i:03d}" for i in range(33)],
        max_rounds=0,
    )

    def _fake_loop(plan_id, plan_dir, project_dir, **kwargs):
        raise AssertionError("the auto-loop must not run in this test")

    monkeypatch.setattr(server, "_run_auto_verification_loop", _fake_loop)
    monkeypatch.setattr(server, "_recover_verification_states", lambda *a, **k: None)

    resp = client.post(f"/api/verification/{PLAN_ID}/start", json={})
    assert resp.status_code == 200, resp.text

    status = client.get(f"/api/verification/{PLAN_ID}/status")
    assert status.json()["verification_max_rounds"] == 25, (
        "a row whose budget is 0 has no budget to keep — the derivation "
        "has to happen"
    )


def test_an_explicit_max_rounds_still_wins(env, client, monkeypatch):
    """An explicit budget in the body is still the caller's own."""
    plans_dir, _conn, db_path = env
    _seed_plan(
        plans_dir, db_path,
        vp_ids=[f"VP-{i:03d}" for i in range(33)],
    )

    def _fake_loop(plan_id, plan_dir, project_dir, **kwargs):
        raise AssertionError("the auto-loop must not run in this test")

    monkeypatch.setattr(server, "_run_auto_verification_loop", _fake_loop)
    monkeypatch.setattr(server, "_recover_verification_states", lambda *a, **k: None)

    resp = client.post(
        f"/api/verification/{PLAN_ID}/start", json={"max_rounds": 7},
    )
    assert resp.status_code == 200, resp.text

    status = client.get(f"/api/verification/{PLAN_ID}/status")
    assert status.json()["verification_max_rounds"] == 7


def test_a_plan_without_a_vp_list_keeps_the_default_budget(env, client, monkeypatch):
    """读不到验证点 → 回落 ``DEFAULT_MAX_VERIFICATION_ROUNDS``。"""
    plans_dir, _conn, db_path = env
    _seed_plan(plans_dir, db_path)

    def _fake_loop(plan_id, plan_dir, project_dir, **kwargs):
        raise AssertionError("the auto-loop must not run in this test")

    monkeypatch.setattr(server, "_run_auto_verification_loop", _fake_loop)
    monkeypatch.setattr(server, "_recover_verification_states", lambda *a, **k: None)

    resp = client.post(f"/api/verification/{PLAN_ID}/start", json={})
    assert resp.status_code == 200, resp.text

    status = client.get(f"/api/verification/{PLAN_ID}/status")
    assert status.json()["verification_max_rounds"] == (
        server.DEFAULT_MAX_VERIFICATION_ROUNDS
    )


# ---------------------------------------------------------------------------
# reset_rounds：预算按「还没 PASSED 的 VP 数」重算
# ---------------------------------------------------------------------------


def test_reset_rounds_re_derives_the_budget_from_the_unresolved_points(
    env, client,
):
    """33 个 VP，31 个已通过 → reset 后的预算是 4。"""
    plans_dir, _conn, db_path = env
    vp_ids = [f"VP-{i:03d}" for i in range(33)]
    _seed_plan(
        plans_dir, db_path,
        vp_ids=vp_ids,
        results=(
            [{"id": vp_id, "status": "PASSED"} for vp_id in vp_ids[:31]]
            + [
                {"id": "VP-031", "status": "FAILED"},
                {"id": "VP-032", "status": "DEFERRED"},
            ]
        ),
        max_rounds=25,
    )

    resp = client.post(f"/api/verification/{PLAN_ID}/reset_rounds", json={})
    assert resp.status_code == 200, resp.text

    body = resp.json()
    assert body["max_rounds"] == 4, (
        f"the budget must follow the unresolved verification points: {body!r}"
    )
    assert body["rounds_remaining"] == 4
    assert _row(db_path, "plan_verification")["max_rounds"] == 4, (
        "the authoritative row must carry the re-derived budget"
    )


def test_reset_rounds_budget_scales_with_the_unresolved_count(env, client):
    """20 个未解决 → 预算 15（``ceil(0.75 × 20) = 15``）。"""
    plans_dir, _conn, db_path = env
    vp_ids = [f"VP-{i:03d}" for i in range(40)]
    _seed_plan(
        plans_dir, db_path,
        vp_ids=vp_ids,
        results=[
            {"id": vp_id, "status": "PASSED"} for vp_id in vp_ids[:20]
        ] + [
            {"id": vp_id, "status": "FAILED"} for vp_id in vp_ids[20:]
        ],
        max_rounds=30,
    )

    resp = client.post(f"/api/verification/{PLAN_ID}/reset_rounds", json={})
    assert resp.status_code == 200, resp.text
    assert resp.json()["max_rounds"] == 15


def test_reset_rounds_refuses_a_restart_past_the_re_derived_budget(env, client):
    """越界检查是对**新预算**做的 —— 不是对旧预算。"""
    plans_dir, _conn, db_path = env
    vp_ids = [f"VP-{i:03d}" for i in range(33)]
    _seed_plan(
        plans_dir, db_path,
        vp_ids=vp_ids,
        results=(
            [{"id": vp_id, "status": "PASSED"} for vp_id in vp_ids[:31]]
            + [
                {"id": "VP-031", "status": "FAILED"},
                {"id": "VP-032", "status": "DEFERRED"},
            ]
        ),
        max_rounds=25,
    )

    # Round 5 is inside the old budget (25) but outside the re-derived
    # one (4).
    resp = client.post(
        f"/api/verification/{PLAN_ID}/reset_rounds", json={"reset_round_to": 5},
    )
    assert resp.status_code == 400, resp.text
    body = resp.json()
    assert body["error"] == "reset_round_to_exceeds_cap"
    assert body["max_rounds"] == 4


def test_reset_rounds_keeps_the_budget_when_there_is_nothing_to_read(env, client):
    """没有 VP 清单也没有报告 → 沿用计划原有的预算。"""
    plans_dir, _conn, db_path = env
    _seed_plan(plans_dir, db_path, max_rounds=7)

    resp = client.post(f"/api/verification/{PLAN_ID}/reset_rounds", json={})
    assert resp.status_code == 200, resp.text
    assert resp.json()["max_rounds"] == 7


def test_reset_rounds_still_refuses_a_budget_the_caller_made_up(env, client):
    """The deprecated ``new_max_rounds`` field stays immutable.

    The budget moves on its own (from the verification points); a caller
    still cannot hand the plan a budget of its own.
    """
    plans_dir, _conn, db_path = env
    vp_ids = [f"VP-{i:03d}" for i in range(33)]
    _seed_plan(
        plans_dir, db_path,
        vp_ids=vp_ids,
        results=[{"id": vp_id, "status": "FAILED"} for vp_id in vp_ids],
        max_rounds=25,
    )

    resp = client.post(
        f"/api/verification/{PLAN_ID}/reset_rounds", json={"new_max_rounds": 30},
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["error"] == "max_rounds_immutable"


# ---------------------------------------------------------------------------
# reset（硬重置）：同一条推导，另一个入口
# ---------------------------------------------------------------------------


def test_reset_re_derives_the_budget_too(env, client):
    """硬重置走的是另一条路由，但预算的算法是同一条。"""
    plans_dir, _conn, db_path = env
    vp_ids = [f"VP-{i:03d}" for i in range(33)]
    _seed_plan(
        plans_dir, db_path,
        vp_ids=vp_ids,
        results=(
            [{"id": vp_id, "status": "PASSED"} for vp_id in vp_ids[:31]]
            + [
                {"id": "VP-031", "status": "FAILED"},
                {"id": "VP-032", "status": "DEFERRED"},
            ]
        ),
        max_rounds=25,
    )

    resp = client.post(f"/api/verification/{PLAN_ID}/reset", json={})
    assert resp.status_code == 200, resp.text
    assert resp.json()["max_rounds"] == 4, (
        "the hard reset re-derives the budget the same way"
    )
    assert _row(db_path, "plan_verification")["max_rounds"] == 4


def test_reset_refuses_a_restart_past_the_re_derived_budget(env, client):
    plans_dir, _conn, db_path = env
    vp_ids = [f"VP-{i:03d}" for i in range(33)]
    _seed_plan(
        plans_dir, db_path,
        vp_ids=vp_ids,
        results=(
            [{"id": vp_id, "status": "PASSED"} for vp_id in vp_ids[:31]]
            + [
                {"id": "VP-031", "status": "FAILED"},
                {"id": "VP-032", "status": "DEFERRED"},
            ]
        ),
        max_rounds=25,
    )

    resp = client.post(
        f"/api/verification/{PLAN_ID}/reset", json={"restart_at_round": 5},
    )
    assert resp.status_code == 400, resp.text
    body = resp.json()
    assert body["error"] == "restart_round_above_cap"
    assert body["max_rounds"] == 4
