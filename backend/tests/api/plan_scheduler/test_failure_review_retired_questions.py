"""退役的失败复核：**不可回答**、不可见、不可列。

What is pinned here
-------------------
计划离开失败相位之后，它的失败复核被**结算**了（``unroutable``，不是
``paused``）。这一份文件钉住结算之后的那几扇门：

1. **回答退役的复核 → 4xx**（``test_answering_a_retired_review_is_refused``）。
   旧的行为是结算成 ``paused``，而 ``paused`` 是 **open** 的：
   ``answer_decision`` 接受对它的回答，回答之后 ``_after_answer`` 走
   ``_submit_resume``，引擎收到一次 ``resume``，计划被重新排队 —— 而那个
   计划早就不是失败时的那个了。
2. **退役的复核不再被列出来**（``test_the_retired_review_is_not_listed``）。
   ``GET /api/hitl/{plan}/decisions`` 是操作员能找到「还有哪些问题」的地方；
   一个已经结算的问题不是问题。
3. **退役的复核不再被渲染**（``test_the_retired_review_is_not_rendered``）。
   详情页与 ``GET /api/plan/{id}/failure-review`` 原来照样返回它，连同
   ``decision_id`` —— 于是通知里的旧按钮、旧 tab 还能把它重新排队。
4. **结算失败时它仍然看得见**（``test_a_failed_settlement_keeps_it_visible``）。
   结算失败 → 决策仍然 pending → 问题仍然是问题。两个面板都把它藏起来，
   藏掉的是操作员还得处理的那个问题，而计划也不再被任何闸门挡着。

Hermeticity
-----------
Both the plans root and the state database are redirected into the
test's own ``tmp_path``.  The real ``.pdt/state.db`` is never opened,
and the real ``plans/`` tree is never written to.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi.testclient import TestClient

_BACKEND_DIR = Path(__file__).resolve().parents[3]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import server  # noqa: E402
from config_paths import resolve_state_db_path  # noqa: E402
from failure_review import (  # noqa: E402
    FAILURE_REVIEW_FILENAME,
    FAILURE_REVIEW_SOURCE,
    announce_failure,
)
from hitl.store import HitlStore  # noqa: E402

client = TestClient(server.app)

#: The plan whose failure is announced.
PLAN_ID = "20261212-retired-questions"


# ---------------------------------------------------------------------------
# The fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def plans_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A plans root and a state database that belong to this test."""
    plans = tmp_path / "plans"
    plans.mkdir()
    monkeypatch.setenv("PDT_PLANS_DIR", str(plans))
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(tmp_path / "state.db"))
    return plans


class _RecordingEngine:
    """An engine that records what it is asked to do."""

    def __init__(self) -> None:
        self.commands: List[tuple] = []

    def submit_command(self, action: str, plan_id: str, **kwargs: Any) -> Any:
        """Record the command and answer it."""
        self.commands.append((action, plan_id))
        return None


@pytest.fixture()
def engine(monkeypatch: pytest.MonkeyPatch) -> _RecordingEngine:
    """A scheduler engine on the app that records every command."""
    recorder = _RecordingEngine()
    monkeypatch.setattr(
        server.app.state, "scheduler_engine", recorder, raising=False
    )
    return recorder


def _set_phase(plan_id: str, phase: str) -> None:
    """Move the plan to ``phase`` — the way the workflow moves it."""
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.routing_repository import RoutingRepository

    conn = open_db(resolve_state_db_path())
    try:
        migrate(conn)
        RoutingRepository(conn).write_plan_state(
            plan_id,
            phase=phase,
            completed_phases=[],
            review_rounds={},
            flags={},
            last_updated=None,
        )
    finally:
        conn.close()


def _phase_in_db(plan_id: str) -> Optional[str]:
    """The phase the plan carries **in the database**."""
    from state_machine.db.connection import open as open_db

    conn = open_db(resolve_state_db_path())
    try:
        row = conn.execute(
            "SELECT current_phase FROM plan_routing WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
    finally:
        conn.close()
    return None if row is None else str(row[0])


def _legacy_review_row(plan_id: str, plan_dir: Path, *, round: int = 1) -> str:
    """A pending failure-review **decision**, the way the announcement used to write it.

    2026-12-22: the announcement is a **record**, not a decision — it no
    longer creates a pending HITL row.  The retirement machinery still
    has to settle the rows that exist (the ones written before that
    change), so the row is planted here and the sidecar is pointed at it.

    The sidecar is rewritten with the row's own ``created_at``, because
    the row is what the panel shows and the two must say the same thing.
    """
    from hitl.models import DecisionRequest
    from hitl.service import create_decision

    sidecar = plan_dir / FAILURE_REVIEW_FILENAME
    record = json.loads(sidecar.read_text(encoding="utf-8"))
    decision = create_decision(
        DecisionRequest(
            plan_id=plan_id,
            source=FAILURE_REVIEW_SOURCE,
            round=round,
            question=str(record.get("question") or ""),
            options=["ack"],
            default_option="ack",
        ),
        plan_dir,
        settle_unrouted=False,
    )
    record["decision_id"] = decision.decision_id
    record["created_at"] = decision.created_at
    sidecar.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    return decision.decision_id


def _announce(plans_root: Path, *, phase: str = "failed") -> str:
    """Announce the plan's failure, the way the workflow announces it.

    2026-12-22: the announcement no longer creates the decision — the
    failure review is a **record**.  The row this file's tests retire is
    planted the way the announcement used to write it, because that is
    what the rows that already exist look like.
    """
    plan_dir = plans_root / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    _set_phase(PLAN_ID, phase)
    record_id = announce_failure(PLAN_ID, plan_dir=plan_dir, round=1)
    assert record_id, "the failure must be announced"
    return _legacy_review_row(PLAN_ID, plan_dir, round=1)


def _retire(plans_root: Path) -> str:
    """Announce a failure and let the plan leave the failure phases."""
    decision_id = _announce(plans_root)
    _set_phase(PLAN_ID, "completed")
    # The read side settles the stale review — that is the fallback, and
    # it is what a panel poll does.
    client.get("/api/scheduler/state")
    return decision_id


def _decision(decision_id: str) -> Any:
    """The decision, as the store holds it."""
    with HitlStore(resolve_state_db_path()) as store:
        return store.get(decision_id)


# ---------------------------------------------------------------------------
# 1 — a retired review cannot be answered
# ---------------------------------------------------------------------------


def test_answering_a_retired_review_is_refused(
    plans_root: Path, engine: _RecordingEngine
) -> None:
    """回答退役的复核 → 4xx；计划不进 queued；引擎收不到 resume。

    三件事一起断言，因为它们是同一件事的三个后果：退役的问题不再是一个
    问题，所以回答它不是一次「回答」，而是���个 409；它不再把计划拖回队列，
    引擎也一次 ``resume`` 都收不到。
    """
    decision_id = _retire(plans_root)
    assert _decision(decision_id).status == "unroutable"

    response = client.post(
        "/api/hitl/{0}/decisions/{1}/answer".format(PLAN_ID, decision_id),
        json={"option": "ack"},
    )

    assert 400 <= response.status_code < 500, response.text
    assert response.status_code == 409, response.text

    # The plan did not go back into the queue …
    assert _phase_in_db(PLAN_ID) != "queued", _phase_in_db(PLAN_ID)
    # … and the engine was never asked to resume it.
    assert engine.commands == [], engine.commands
    # The retired question was not answered either.
    assert _decision(decision_id).status == "unroutable"


# ---------------------------------------------------------------------------
# 2 — a retired review is not listed
# ---------------------------------------------------------------------------


def test_the_retired_review_is_not_listed(plans_root: Path) -> None:
    """退役的复核不在 ``GET /api/hitl/{plan}/decisions`` 里。

    那个端点是操作员找「还有哪些问题」的地方。一个已经结算的问题不是
    问题 —— 而它带着 ``decision_id``，按一下就是一个回答。
    """
    decision_id = _retire(plans_root)

    response = client.get("/api/hitl/{0}/decisions".format(PLAN_ID))
    assert response.status_code == 200, response.text
    listed = [body["decision_id"] for body in response.json()]
    assert decision_id not in listed, listed


# ---------------------------------------------------------------------------
# 3 — a retired review is not rendered
# ---------------------------------------------------------------------------


def test_the_retired_review_is_not_rendered(plans_root: Path) -> None:
    """退役的复核不再出现在详情页与只读端点里。

    两处原来照样返回它，连同 ``decision_id`` —— 通知里的旧按钮、旧 tab 拿着
    那个 id 就能把一个已经离开失败相位的计划重新排队。
    """
    decision_id = _retire(plans_root)

    detail = client.get("/api/scheduler/plan/{0}/detail".format(PLAN_ID))
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body.get("failure_review") is None, body.get("failure_review")
    kinds = [
        section.get("kind")
        for section in body.get("sections") or []
        if isinstance(section, dict)
    ]
    assert "failure_review" not in kinds, kinds

    review = client.get("/api/plan/{0}/failure-review".format(PLAN_ID))
    assert review.status_code == 404, review.text


# ---------------------------------------------------------------------------
# 4 — a settlement that failed keeps the review visible
# ---------------------------------------------------------------------------


def test_a_failed_settlement_keeps_it_visible(
    plans_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """结算失败 → 两个面板都还显示它，决策仍然 pending。

    ``mark_unroutable`` 走 ``BEGIN IMMEDIATE``：数据库忙、磁盘满的时候它会
    抛。结算失败时决策**仍然 pending**，而 pending 的问题**仍然是个问题** ——
    藏起来藏掉的是操作员还得处理的那个问题，而计划也不再被任何闸门挡着。
    """
    from hitl import store as store_module

    decision_id = _announce(plans_root)
    _set_phase(PLAN_ID, "completed")

    def _refused(self, decision_id, note=""):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store_module.HitlStore, "mark_unroutable", _refused)

    body = client.get("/api/scheduler/state").json()
    waiting = [
        row
        for row in body.get("waiting") or []
        if isinstance(row, dict)
        and row.get("wait_type") == "failure_review"
    ]
    queue = [
        row
        for row in (body.get("review_queue") or {}).get("hitl") or []
        if row.get("plan_id") == PLAN_ID
    ]

    assert len(waiting) == 1, body.get("waiting")
    assert len(queue) == 1, body.get("review_queue")
    assert _decision(decision_id).status == "pending"


# ---------------------------------------------------------------------------
# 5 — a sidecar without a decision is not shown anywhere
# ---------------------------------------------------------------------------


def test_a_sidecar_without_a_decision_is_not_shown_anywhere(
    plans_root: Path,
) -> None:
    """旁路记录指向一条**不存在的**决策 → 四个读侧说的是同一句话。

    旧的行为：两个面板把它藏起来（``missing`` —— 没有问题就没有行），而详情页
    与只读端点照样返回它，连同那个 ``decision_id``：操作员手里拿着一个按下去
    是 404 的按钮，而两个面板都说这里没有问题。
    """
    plan_dir = plans_root / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    _set_phase(PLAN_ID, "failed")
    (plan_dir / FAILURE_REVIEW_FILENAME).write_text(
        json.dumps(
            {
                "decision_id": "no-such-decision",
                "problem": "计划进入终态失败，未见验证报告",
                "suggestion": "建议重跑验证或人工排查（详见 verification_report.json）",
                "created_at": "2026-12-12T04:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )

    body = client.get("/api/scheduler/state").json()
    waiting = [
        row
        for row in body.get("waiting") or []
        if isinstance(row, dict) and row.get("wait_type") == "failure_review"
    ]
    queue = [
        row
        for row in (body.get("review_queue") or {}).get("hitl") or []
        if row.get("plan_id") == PLAN_ID
    ]
    assert waiting == [], waiting
    assert queue == [], queue

    detail = client.get("/api/scheduler/plan/{0}/detail".format(PLAN_ID))
    assert detail.status_code == 200, detail.text
    assert detail.json().get("failure_review") is None, detail.json().get(
        "failure_review"
    )

    review = client.get("/api/plan/{0}/failure-review".format(PLAN_ID))
    assert review.status_code == 404, review.text
