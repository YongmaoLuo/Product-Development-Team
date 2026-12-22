"""计划离开失败相位 → 它的失败复核**当场**退役（不靠面板轮询）。

What is pinned here
-------------------
调度准入读的是 ``plan_decisions.status='pending'``：一条还挂着的失败复核
让计划永远停在 ``hitl_pending``。旧的实现只在**被轮询的 GET** 里结算，
所以没有人打开面板时，那个计划就永远进不了执行。

退役因此搬到了**相位写入路径**上：计划从失败相位迁走（``failed`` →
``queued``）的那一刻，它关于那次失败的复核就退役了。面板的 GET 仍然保留
结算 —— 那是兜底，不是唯一的路。

这条用例走的是**生产入口**：HTTP 的 ``POST /api/plan/{id}/scheduler/start``
→ 引擎的命令 → 生命周期门面 → 状态机的相位写入。中间没有任何一步是测试
自己拼出来的。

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
import time
from datetime import datetime, timezone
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

#: The plan the operator starts again.
PLAN_ID = "20261212-retired-on-start"

#: A fixed moment, so that every case reads the same clock.
BASE_EPOCH = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc).timestamp()


class FakeClock:
    """A clock the case moves by hand."""

    def __init__(self, now: float = BASE_EPOCH) -> None:
        self._now = float(now)

    def __call__(self) -> float:
        """Return the current moment, in epoch seconds."""
        return self._now


class _StaticConfig:
    """A configuration loader that always answers the same snapshot."""

    def __init__(self, config: Any) -> None:
        self._config = config

    def current(self) -> Any:
        """Return the snapshot."""
        return self._config


def _plans_root() -> Path:
    """The plans tree the facade and the facts reader resolve plans in."""
    return Path(server.PLANS_DIR)


def _open_state_db() -> sqlite3.Connection:
    """Open the case's state database with the production PRAGMA contract."""
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate

    conn = open_db(server._state_db_path())
    migrate(conn)
    return conn


def _make_plan(plan_id: str, phase: str) -> Path:
    """Create a plan whose phase is ``phase``.

    The routing row is the authority for a plan's phase, and the
    scheduler reads the phase from there — a plan whose row was never
    written is a plan the scheduler does not know.
    """
    from plan_state import PlanState

    plan_dir = _plans_root() / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "plan_state.json").write_text(
        json.dumps({"plan_id": plan_id, "current_phase": phase}),
        encoding="utf-8",
    )
    PlanState(plan_dir).ensure_row()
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
    return plan_dir


def _phase_in_db(plan_id: str) -> Optional[str]:
    """The phase the plan carries **in the database**."""
    conn = _open_state_db()
    try:
        row = conn.execute(
            "SELECT current_phase FROM plan_routing WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
    finally:
        conn.close()
    return None if row is None else str(row[0])


def _wait_for_tick(engine: Any, timeout: float = 10.0) -> None:
    """Wait until the engine has run its first tick."""
    deadline = time.monotonic() + timeout
    while engine.ticks < 1:
        if time.monotonic() > deadline:
            raise AssertionError(
                "the scheduler engine did not run its first tick in time"
            )
        time.sleep(0.005)


def _has_pending_decision(plan_id: str) -> bool:
    """What the scheduler's admission gate sees.

    This is the **production** reader
    (:meth:`plan_scheduler.facts.PlanFactsReader.has_pending_decision`) —
    the same question the scheduler asks before it admits a plan.
    """
    from plan_scheduler.facts import PlanFactsReader

    conn = _open_state_db()
    try:
        return PlanFactsReader(conn, _plans_root(), clock=FakeClock()).has_pending_decision(
            plan_id
        )
    finally:
        conn.close()


@pytest.fixture()
def scheduler(monkeypatch):
    """A scheduler the HTTP layer can talk to — a real engine, really running."""
    from plan_lifecycle_service import PlanLifecycleService
    from plan_scheduler.capacity import CapacityLedger
    from plan_scheduler.commands import CommandExecutor
    from plan_scheduler.config import SchedulerConfig
    from plan_scheduler.dryrun import ExecuteSink
    from plan_scheduler.engine import PlanSchedulerEngine
    from plan_scheduler.facts import PlanFactsReader
    from plan_scheduler.store import SqliteSchedulerStore

    started: List[Any] = []

    def _make() -> Any:
        engine_conn = _open_state_db()
        store = SqliteSchedulerStore()
        clock = FakeClock()
        facts = PlanFactsReader(engine_conn, _plans_root(), clock=clock)
        ledger = CapacityLedger(store, facts, clock, conn=engine_conn)
        facade = PlanLifecycleService()
        commands = CommandExecutor(
            store,
            ledger,
            facade,
            facts=facts,
            conn=engine_conn,
            capacity=2,
            min_runtime_seconds=600.0,
            clock=clock,
        )
        engine = PlanSchedulerEngine(
            _StaticConfig(
                SchedulerConfig(
                    enabled=True,
                    dry_run=False,
                    capacity=2,
                    min_runtime_seconds=600.0,
                    # One tick, and then a very long wait: the case
                    # drives the scheduler through the **mailbox**, and a
                    # tick that kept running would decide things behind
                    # the case's back.
                    tick_seconds=3600.0,
                    command_timeout_seconds=10.0,
                )
            ),
            store=store,
            facts=facts,
            ledger=ledger,
            commands=commands,
            sink=ExecuteSink(lambda decision: decision),
            clock=clock,
            conn=engine_conn,
        )
        engine.start()
        _wait_for_tick(engine)
        monkeypatch.setattr(
            server.app.state, "scheduler_engine", engine, raising=False
        )
        started.append((engine, engine_conn))
        return engine

    yield _make

    for engine, engine_conn in started:
        engine.stop()
        try:
            engine_conn.close()
        except sqlite3.Error:  # pragma: no cover - defensive
            pass


def _decision(decision_id: str) -> Any:
    """The decision, as the store holds it."""
    with HitlStore(resolve_state_db_path()) as store:
        return store.get(decision_id)


# ---------------------------------------------------------------------------
# The case
# ---------------------------------------------------------------------------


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


def test_starting_the_plan_retires_its_failure_review(
    scheduler: Any,
) -> None:
    """只调 start（不轮询 GET）→ 复核被退役，计划能进执行。

    旧的行为：退役只发生在被轮询的 GET 里。没有���打开面板时，那条
    pending 的失败复核一直挂着，调度准入读到它，计划就永远停在
    ``hitl_pending`` —— 一次 ``start`` 之后计划还是进不去。
    """
    plan_dir = _make_plan(PLAN_ID, "failed")

    record_id = announce_failure(PLAN_ID, plan_dir=plan_dir, round=1)
    assert record_id, "the failure must be announced"
    decision_id = _legacy_review_row(PLAN_ID, plan_dir, round=1)
    assert _decision(decision_id).status == "pending"
    # The scheduler's admission gate sees the open question.
    assert _has_pending_decision(PLAN_ID) is True

    engine = scheduler()
    assert engine is not None

    response = client.post("/api/plan/{0}/scheduler/start".format(PLAN_ID))
    assert response.status_code == 200, response.text
    assert response.json().get("outcome") == "started", response.text

    # The plan has left the failure phase …
    assert _phase_in_db(PLAN_ID) == "queued", _phase_in_db(PLAN_ID)
    # … and its failure review is retired with it.
    assert _decision(decision_id).status == "unroutable", _decision(decision_id)
    # The admission gate no longer sees an open question.
    assert _has_pending_decision(PLAN_ID) is False


def test_the_review_is_retired_without_any_panel_poll(
    scheduler: Any,
) -> None:
    """整条路上一次 GET 都没有 —— 退役不依赖面板被打开。

    这条用例与上面那条是同一件事的两面：这里**连读模型的端点都不碰**，
    证明退役确实发生在相位写入路径上，而不是「面板恰好被打开过」。
    """
    plan_dir = _make_plan(PLAN_ID, "failed")
    record_id = announce_failure(PLAN_ID, plan_dir=plan_dir, round=1)
    assert record_id, "the failure must be announced"
    decision_id = _legacy_review_row(PLAN_ID, plan_dir, round=1)

    engine = scheduler()
    assert engine is not None

    response = client.post("/api/plan/{0}/scheduler/start".format(PLAN_ID))
    assert response.status_code == 200, response.text

    assert _decision(decision_id).status == "unroutable"
