"""相位标签的接口契约：``phase`` 是字符串，``label`` 与它**同级**（任务 13）。

背景
----
标签的唯一真源是 ``plan_state.PHASE_LABELS``，读取入口是
``plan_state.phase_label()``（任务 1）：命中返回中文标签，未命中返回
「未知阶段」。在这之前，两个接口各自拼标签
（``routes/plans.py`` 的 ``_phase_label``），标签没命中时**回退英文原值**
—— 操作者看到的还是 ``verification_running``，而标签表里明明有它。

这里钉住四条性质：

1. ``GET /api/plans`` 每一项：``phase`` 是字符串（英文机器值，**值域不变**），
   ``label`` 是它**同级**的非空字符串；
2. ``GET /api/plan/{id}/status`` 顶层：``phase`` 是字符串，``label`` 非空，
   既有键一个不少；
3. 未知相位：``label`` 是「未知阶段」，``phase`` **保留原始值** ——
   标签是补充，不是相位值的替身，也不把原始值提前拼进标签里
   （「未知阶段（<原始值>）」是展示层 ``formatPhase`` 的活）；
4. 同一计划在两个接口里的 ``phase`` 与 ``label`` **逐字相等** ——
   标签只有一张表，两个读者不可能对不上。

为什么 ``phase`` 不能变成对象
----------------------------
``{"code": ..., "label": ...}`` 会改掉既有读模型的下游契约：以 ``phase``
做程序判断的调用方（列表过滤、状态机分支、前端 CSS class）全部要跟着改。
所以接口形态是**平铺**的：``phase`` 保持字符串，另加一个同级的 ``label``。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest
from fastapi.testclient import TestClient

from server import app, invalidate_plans_cache

client = TestClient(app)

#: 一个**已知**相位与它的标签（``plan_state.PHASE_LABELS``）。
KNOWN_PHASE = "verification_running"
KNOWN_LABEL = "验证中"

#: 一个**没有**登记在标签表里的相位字面量。
UNKNOWN_PHASE = "no_such_phase"

#: 未命中时的中文兜底标签（``plan_state.UNKNOWN_PHASE_LABEL``）。
UNKNOWN_LABEL = "未知阶段"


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
    """种一条带 routing 行的计划，返回它的 id。

    routing 行住在每个用例自己的 ``state.db`` 里（hermetic 环境把它指向
    ``tmp_path``），所以这里写的行不会活过这个用例。
    """

    def _seed(
        plan_id: str,
        *,
        phase: str,
        files: Optional[Dict[str, str]] = None,
    ) -> str:
        from server import PLANS_DIR, _state_db_path
        from state_machine.db.connection import open as open_db
        from state_machine.db.schema import migrate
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
            repo = RoutingRepository(conn)
            if repo.find(plan_id) is None:
                repo.insert(plan_id, phase)
        finally:
            conn.close()
        return plan_id

    return _seed


def _listing() -> List[Dict[str, Any]]:
    """``GET /api/plans`` 的返回（缓存每次都是冷的）。"""
    invalidate_plans_cache()
    response = client.get("/api/plans")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert isinstance(payload, list), payload
    return payload


def _entry(payload: List[Dict[str, Any]], plan_id: str) -> Dict[str, Any]:
    """从列表返回里挑出某个计划那一行。"""
    for item in payload:
        if isinstance(item, dict) and item.get("id") == plan_id:
            return item
    raise AssertionError(f"{plan_id} 不在 /api/plans 的返回里：{payload!r}")


def _status(plan_id: str) -> Dict[str, Any]:
    """``GET /api/plan/{id}/status`` 的返回。"""
    response = client.get(f"/api/plan/{plan_id}/status")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert isinstance(payload, dict), payload
    return payload


def test_plans_items_carry_string_phase_and_label(seed_plan):
    """列表每一项：``phase`` 是字符串，``label`` 是它同级且非空。

    ``phase`` 的**值域不变**（英文机器值）—— 那是所有程序判断的依据；
    ``label`` 是它的补充。两个键是**平铺**的，不是 ``{code, label}``。
    """
    plan_id = seed_plan(
        "phase-contract-listing",
        phase=KNOWN_PHASE,
        files={"tasks.json": "[]"},
    )

    items = _listing()

    for item in items:
        assert isinstance(item.get("phase"), str), (
            f"列表项的 phase 必须是字符串：{item!r}"
        )
        assert isinstance(item.get("label"), str), (
            f"列表项的 label 必须是字符串：{item!r}"
        )
        assert item["label"].strip(), (
            f"列表项的 label 不得为空：{item!r}"
        )
        assert not isinstance(item["phase"], dict), (
            f"phase 不得改成 {{code, label}} 对象：{item!r}"
        )

    entry = _entry(items, plan_id)
    assert entry["phase"] == KNOWN_PHASE, entry
    assert entry["label"] == KNOWN_LABEL, entry
    # 既有键一个不少 —— 新字段是**附加**的，不是替换。
    assert entry["current_phase"] == KNOWN_PHASE, entry
    assert entry["current_phase_label"] == KNOWN_LABEL, entry


def test_status_carries_top_level_label(seed_plan):
    """状态接口顶层：``phase`` 是字符串，``label`` 非空，既有键一个不少。"""
    plan_id = seed_plan(
        "phase-contract-status",
        phase=KNOWN_PHASE,
        files={"tasks.json": "[]"},
    )

    data = _status(plan_id)

    assert isinstance(data.get("phase"), str), data
    assert isinstance(data.get("label"), str), data
    assert data["label"].strip(), data
    assert not isinstance(data["phase"], dict), data
    assert data["label"] == KNOWN_LABEL, data

    for key in (
        "plan_id",
        "phase",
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
    ):
        assert key in data, (
            f"状态响应少了既有键 {key!r}：{sorted(data)}"
        )


def test_unknown_phase_keeps_raw_value(seed_plan):
    """未知相位：``label`` 是「未知阶段」，``phase`` 保留原始值。

    标签没命中时**回退英文原值**是这次要消灭的失败形态：页面照样显示
    ``no_such_phase``。但原始值本身不能丢 —— 操作者要靠它现场判断、并原样
    转述给开发排查，所以它继续待在 ``phase`` 里。
    """
    plan_id = seed_plan(
        "phase-contract-unknown",
        phase=UNKNOWN_PHASE,
        files={"tasks.json": "[]"},
    )

    entry = _entry(_listing(), plan_id)
    assert entry["phase"] == UNKNOWN_PHASE, entry
    assert entry["label"] == UNKNOWN_LABEL, entry
    # 标签里不得把原始值拼进去 —— 那是展示层 formatPhase 的活。
    assert UNKNOWN_PHASE not in entry["label"], entry

    data = _status(plan_id)
    assert data["phase"] == UNKNOWN_PHASE, data
    assert data["label"] == UNKNOWN_LABEL, data
    assert UNKNOWN_PHASE not in data["label"], data


def test_label_matches_across_endpoints(seed_plan):
    """同一计划在两个接口里：``phase`` 与 ``label`` 逐字相等。

    标签只有一张表（``plan_state.PHASE_LABELS``），两个读者从它读出的答案
    必须一样 —— 不一样就说明有一处自己拼了标签。
    """
    plan_id = seed_plan(
        "phase-contract-cross-endpoints",
        phase=KNOWN_PHASE,
        files={"tasks.json": "[]"},
    )

    entry = _entry(_listing(), plan_id)
    data = _status(plan_id)

    assert entry["phase"] == data["phase"], (entry, data)
    assert entry["label"] == data["label"], (entry, data)
    assert entry["label"] == KNOWN_LABEL, (entry, data)


def test_archived_rows_carry_the_display_pair(seed_plan):
    """归档行也带 ``phase`` / ``label`` 这一对。

    归档计划**在默认列表里**（它不是被过滤掉的终态行），所以「每一项都
    有这一对」这条契约也得算上它：缺了键，消费方就得自己猜标签 —— 那正
    是这次要消灭的失败形态。归档计划的相位是它自己的答案：``archived``。

    归档行的**状态机**字段（``current_phase`` 等）仍然不出现：归档计划
    从未进入状态机，报告一个状态机相位就是撒谎。
    """
    from server import PLANS_DIR

    # 一个在归档边界之前的目录 —— 目录名带日期是归档判定的正面证据。
    archived_id = "20260101-archived-demo"
    (PLANS_DIR / archived_id).mkdir(parents=True, exist_ok=True)
    # 另一条正常的计划：让列表走「读得到状态库」的那条路（读不到时它
    # 降级成目录扫描，归档判定也就无从谈起）。
    seed_plan("phase-contract-archived-sibling", phase=KNOWN_PHASE)

    entry = _entry(_listing(), archived_id)

    assert entry["phase"] == "archived", entry
    assert entry["label"] == "已归档", entry
    assert entry["status"] == "archived", entry
    assert "current_phase" not in entry, (
        "归档行不得携带状态机字段：{0!r}".format(entry)
    )
