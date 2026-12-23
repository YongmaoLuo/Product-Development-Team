"""失败复核的退役：**每一个**相位写入路径都退役，写没落库就不退役。

What is pinned here
-------------------
失败复核问的是「这个失败怎么办」。计划离开失败相位之后，这个问题问的是一个
它已经不在的状态 —— 它必须退役，否则它把计划的调度一直挡在 ``hitl_pending``
后面（调度准入读的是 ``plan_decisions.status='pending'``）。

六件事被钉住：

1. **退役挂在每一个相位写入路径上**
   （``test_the_transition_path_retires_the_review``、
   ``test_the_forced_write_path_retires_the_review``、
   ``test_the_routing_cas_path_retires_the_review``）。
   相位有三个写入路径：状态机的迁移、它的强制写、路由仓储的 CAS。旧实现只
   挂在第一个上面，于是从另外两条路离开失败相位的计划，那条复核一直 pending，
   计划一直 ``hitl_pending``，直到有人碰巧打开面板。
2. **写没落库就不退役**
   （``test_a_phase_write_that_did_not_land_does_not_retire_the_review``）。
   写被吞掉时库里还停在 failed，读侧却把问题藏起来 —— 问题凭空消失，而且
   没有闸门挡着计划。
3. **退役结算成的状态不是 ``paused``**
   （``test_the_retired_review_is_settled_and_not_answerable``）。
   ``paused`` 是 **open** 的：它挡调度闸门，而且可以被回答 —— 回答它会把一个
   已经离开失败相位的计划重新排队。
4. **退役失败时那一行仍然看得见**
   （``test_a_failed_retirement_keeps_the_review_visible``）。
   结算失败时决策仍然 pending，而 pending 的问题**仍然是个问题** —— 藏起来
   藏掉的是操作员还得处理的那个问题。
5. **计划的身份是它的目录**
   （``test_a_legacy_plan_id_does_not_retire_another_plans_question``）。
   老的 ``plan_state.json`` 里的 plan_id 可能与目录名不同；按它退役，退役的
   是**别的计划**的问题。
6. **相位两侧都归一**
   （``test_a_phase_with_stray_whitespace_is_still_a_failure_phase``）。
   带空白的相位在读侧算失败，在退役侧不算 —— 退役就不触发。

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
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from config_paths import resolve_state_db_path  # noqa: E402
from failure_review import (  # noqa: E402
    FAILURE_REVIEW_FILENAME,
    FAILURE_REVIEW_SOURCE,
    announce_failure,
    is_failure_terminal_phase,
)
from hitl.store import HitlStore  # noqa: E402
from plan_state import PlanState  # noqa: E402

#: The plan the failures are announced for.
PLAN_ID = "20261212-retirement-paths"

#: A second plan — the one a legacy ``plan_state.json`` names wrongly.
OTHER_PLAN_ID = "20261212-not-this-plan"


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


def _current_phase(plan_id: str) -> Optional[str]:
    """The phase the routing row carries."""
    from state_machine.db.connection import open as open_db

    conn = open_db(resolve_state_db_path())
    try:
        row = conn.execute(
            "SELECT current_phase FROM plan_routing WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
        return row[0] if row is not None else None
    finally:
        conn.close()


def _announce(
    plan_id: str, plans_root: Path, *, round: int = 1, phase: str = "failed"
) -> str:
    """Announce the plan's failure, the way the workflow announces it.

    2026-12-22: the announcement is a **record**, not a decision — the
    return value is the record's id.
    """
    plan_dir = plans_root / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    _set_phase(plan_id, phase)
    record_id = announce_failure(plan_id, plan_dir=plan_dir, round=round)
    assert record_id, "the failure must be announced"
    return record_id


def _review_row(
    plan_id: str, plans_root: Path, *, round: int = 1, phase: str = "failed"
) -> str:
    """A pending failure-review **decision** for the plan.

    2026-12-22: the announcement no longer creates one.  The retirement
    machinery still has to settle the rows that exist — the ones written
    before that change — so the row is written here the way the
    announcement used to write it.
    """
    from hitl.models import DecisionRequest
    from hitl.service import create_decision

    plan_dir = plans_root / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    _set_phase(plan_id, phase)
    decision = create_decision(
        DecisionRequest(
            plan_id=plan_id,
            source=FAILURE_REVIEW_SOURCE,
            round=round,
            question="[failure_review] 验证失败：登录接口 500",
            options=["ack"],
            default_option="ack",
        ),
        plan_dir,
        settle_unrouted=False,
    )
    return decision.decision_id


def _decision(decision_id: str) -> Any:
    """The decision, as the store holds it."""
    with HitlStore(resolve_state_db_path()) as store:
        return store.get(decision_id)


def _has_pending_decision(plan_id: str) -> bool:
    """What the scheduler's admission reads."""
    from config_paths import resolve_plans_dir
    from plan_scheduler.facts import PlanFactsReader

    from state_machine.db.connection import open as open_db

    conn = open_db(resolve_state_db_path())
    try:
        reader = PlanFactsReader(conn, resolve_plans_dir())
        return reader.has_pending_decision(plan_id)
    finally:
        conn.close()


def _write_plan_state_file(
    plans_root: Path, plan_id: str, payload: Dict[str, Any]
) -> Path:
    """Write the legacy ``plan_state.json`` the way an old plan carries it."""
    plan_dir = plans_root / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    path = plan_dir / "plan_state.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return plan_dir


# ---------------------------------------------------------------------------
# 1 — every phase write path retires the review
# ---------------------------------------------------------------------------


def test_the_transition_path_retires_the_review(plans_root: Path) -> None:
    """状态机的迁移路径 → 复核退役，闸门松开。

    这是 ``failed → queued`` 的形状 —— 生命周期门面的 ``requeue_plan`` 走的就是
    它：一条失败的计划被重新排队，它关于那次失败的复核就在这一刻过期了。
    """
    decision_id = _review_row(PLAN_ID, plans_root, phase="failed")
    assert _decision(decision_id).status == "pending"

    plan_dir = plans_root / PLAN_ID
    PlanState(plan_dir).transition_to("queued")

    assert _decision(decision_id).status == "unroutable", _decision(decision_id)
    assert _has_pending_decision(PLAN_ID) is False


def test_the_forced_write_path_retires_the_review(plans_root: Path) -> None:
    """强制写路径 → 复核退役。

    ``force_set_phase`` 是崩溃恢复与修复分派用的：它们把一条计划从
    ``failed`` / ``verification_loop_stopped`` 里拉出来。旧实现不退役，于是
    那条复核一直 pending，计划一直 ``hitl_pending``。
    """
    decision_id = _review_row(
        PLAN_ID, plans_root, phase="verification_loop_stopped",
    )
    assert _decision(decision_id).status == "pending"

    plan_dir = plans_root / PLAN_ID
    PlanState(plan_dir).force_set_phase("verification_repairing")

    assert _decision(decision_id).status == "unroutable", _decision(decision_id)
    assert _has_pending_decision(PLAN_ID) is False


def test_the_routing_cas_path_retires_the_review(plans_root: Path) -> None:
    """路由仓储那条 CAS 的**调用点** → 复核退役。

    相位可以由三个写入路径改：状态机的迁移、它的强制写、路由仓储的 CAS
    （``POST /api/verification/{id}/start``、调度器的重新接管都用它）。
    旧实现只挂在第一个上面 —— 从另外两条路离开失败相位的计划，那条复核
    一直 pending，计划一直 ``hitl_pending``。

    这条用例走的是**生产入口**：HTTP 的 ``POST /api/verification/{id}/
    reset``（操作员把验证状态硬复位的那扇门），它把一条 ``stopped`` 的
    计划拨回 ``verification`` —— 于是那条 ``stopped`` 的失败复核过期了。
    """
    decision_id = _review_row(PLAN_ID, plans_root, phase="stopped")
    assert _decision(decision_id).status == "pending"

    from fastapi.testclient import TestClient

    import server

    client = TestClient(server.app)
    response = client.post(
        "/api/verification/{0}/reset".format(PLAN_ID), json={}
    )
    assert response.status_code == 200, response.text

    assert _decision(decision_id).status == "unroutable", _decision(decision_id)
    assert _has_pending_decision(PLAN_ID) is False


class _StaticConfigLoader:
    """A configuration loader that always answers the same snapshot."""

    def __init__(self, config: Any) -> None:
        self._config = config

    def current(self) -> Any:
        """The configuration snapshot, unchanged."""
        return self._config


def _record_this_process_as_the_executor(plan_dir: Path, plan_id: str) -> int:
    """Write this process into the plan's ledger, as its executor.

    The ledger is what the scheduler asks when the backend comes back and
    finds a plan whose run outlived it: "is the pid the ledger recorded
    still the process it was?"  The answer has to come from the kernel,
    so the record is written from the kernel's own reading of this
    process — the pid, its creation time and its command line.

    Returns:
        The pid that was recorded.
    """
    import os

    from process_identity import probe
    from process_ledger import ProcessRecord, record_spawn

    pid = os.getpid()
    identity = probe(pid)
    assert identity is not None, "the kernel must describe this process"
    assert identity.create_time is not None, "the kernel must date it"

    record_spawn(
        plan_dir,
        ProcessRecord(
            plan_id=plan_id,
            role="executor",
            pid=pid,
            pgid=os.getpgid(0),
            create_time=float(identity.create_time),
            cmdline=tuple(identity.cmdline),
            cwd=str(plan_dir),
            owner_pid=pid,
            owner_role="backend",
        ),
    )
    return pid


def test_the_scheduler_readoption_retires_the_review(plans_root: Path) -> None:
    """调度器把一条 ``stopped`` 的计划重新接管 → 复核退役。

    这是**第四条**相位写入路径，也是上一版漏掉的那条：后台被杀之后，
    调度器在启动恢复时把「上一次跑着」的计划重新接管
    （``stopped → executing``），用的正是路由仓储的那条 CAS。

    旧实现只挂在状态机的迁移上，于是从这条路径离开失败相位的计划，那条复核
    一直 pending —— 而 pending 正是调度准入读的东西，计划就一直
    ``hitl_pending``，直到有人碰巧打开面板。

    这条用例走的是**生产入口**：``PlanSchedulerEngine._recover()`` —— 调度器
    绑定时的启动恢复，它自己会调 ``_readopt_surviving_runs()``。
    """
    from plan_scheduler.config import SchedulerConfig
    from plan_scheduler.engine import PlanSchedulerEngine
    from plan_scheduler.facts import PlanFactsReader
    from plan_scheduler.store import SqliteSchedulerStore
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate

    decision_id = _review_row(PLAN_ID, plans_root, phase="stopped")
    assert _decision(decision_id).status == "pending"

    plan_dir = plans_root / PLAN_ID
    _record_this_process_as_the_executor(plan_dir, PLAN_ID)

    conn = open_db(resolve_state_db_path())
    try:
        migrate(conn)
        store = SqliteSchedulerStore()
        # The slot is what says the scheduler was running this plan when
        # the backend died.
        store.upsert_slot(conn, PLAN_ID, now="2026-12-12T00:00:00Z")
        engine = PlanSchedulerEngine(
            config_loader=_StaticConfigLoader(SchedulerConfig()),
            store=store,
            facts=PlanFactsReader(conn, plans_root),
            ledger=object(),
            commands=object(),
            sink=object(),
            conn=conn,
            plans_dir=plans_root,
        )
        engine._recover()
    finally:
        conn.close()

    # The plan is working again …
    assert _current_phase(PLAN_ID) == "executing"
    # … so the question about its failure is not a question any more.
    assert _decision(decision_id).status == "unroutable", _decision(decision_id)
    assert _has_pending_decision(PLAN_ID) is False


# ---------------------------------------------------------------------------
# 2 — a phase write that did not land does not retire the review
# ---------------------------------------------------------------------------


def test_a_phase_write_that_did_not_land_does_not_retire_the_review(
    plans_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """写没落库 → **不**退役，决策仍然 pending，仍然看得见。

    ``write_plan_state`` 的异常是被吞掉的（历史上的契约：数据库短暂不可用
    不该让计划不可用）。吞掉之后库里还停在 ``failed``，而复核被退役了 ——
    读侧于是把问题藏起来，问题凭空消失，而且没有闸门挡着计划。
    """
    from state_machine.repositories.routing_repository import (
        ConflictError,
        RoutingRepository,
    )

    decision_id = _review_row(PLAN_ID, plans_root, phase="failed")

    def _refused(self, *args, **kwargs):
        raise ConflictError(
            plan_id=PLAN_ID,
            reason="the write was refused",
            current_phase="failed",
            current_version=1,
        )

    plan_dir = plans_root / PLAN_ID
    with monkeypatch.context() as patch:
        patch.setattr(RoutingRepository, "write_plan_state", _refused)
        PlanState(plan_dir).transition_to("queued")

    # The row still says the plan failed …
    assert _current_phase(PLAN_ID) == "failed"
    # … so the question about that failure is still a question.
    assert _decision(decision_id).status == "pending", _decision(decision_id)
    assert _has_pending_decision(PLAN_ID) is True


# ---------------------------------------------------------------------------
# 3 — the retirement settles the question; it does not pause it
# ---------------------------------------------------------------------------


def test_the_retired_review_is_settled_and_not_answerable(
    plans_root: Path,
) -> None:
    """退役的问题**不可回答**，也不挡调度。

    ``paused`` 是 open 的：``hitl.service.BLOCKING_STATUSES`` 里有它，
    ``answer_decision`` 也接受对它的回答 —— 回答之后计划被重新排队，而那个
    计划早就不是失败时的那个了。所以退役必须结算成 ``unroutable``。
    """
    from hitl import service as hitl_service

    decision_id = _review_row(PLAN_ID, plans_root, phase="failed")
    plan_dir = plans_root / PLAN_ID
    PlanState(plan_dir).force_set_phase("queued")

    decision = _decision(decision_id)
    assert decision.status == "unroutable", decision.status
    # It is not open …
    assert decision.status not in hitl_service.OPEN_STATUSES
    # … it does not hold the scheduling gate shut …
    assert decision.status not in hitl_service.BLOCKING_STATUSES
    # … and answering it is a conflict, not an answer.
    status, code = hitl_service.answer_decision(
        decision_id, "ack", plan_id=PLAN_ID,
    )
    assert code == 409, (status, code)


# ---------------------------------------------------------------------------
# 4 — a failed retirement keeps the review visible
# ---------------------------------------------------------------------------


def test_a_failed_retirement_keeps_the_review_visible(
    plans_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """结算失败 → 那一行仍然在两个面板上，决策仍然 pending。

    ``mark_unroutable`` 走 ``BEGIN IMMEDIATE``：数据库忙、磁盘满的时候它会
    抛。抛了就抛了 —— 但决策**仍然 pending**，而 pending 的问题**仍然是��个
    问题**。藏起来藏掉的是操作员还得处理的那个问题，而计划也不再被任何闸门
    挡着了。
    """
    from hitl import store as store_module
    from routes import scheduler

    decision_id = _review_row(PLAN_ID, plans_root, phase="failed")
    _set_phase(PLAN_ID, "completed")

    def _refused(self, decision_id, note=""):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store_module.HitlStore, "mark_unroutable", _refused)

    rows = scheduler._failure_review_waiting_rows()
    queue = scheduler._drop_stale_failure_reviews(
        scheduler._read_open_decisions(),
    )

    assert len(rows) == 1, rows
    assert len(queue) == 1, queue
    assert _decision(decision_id).status == "pending"


# ---------------------------------------------------------------------------
# 5 — the plan's identity is its directory
# ---------------------------------------------------------------------------


def test_a_legacy_plan_id_does_not_retire_another_plans_question(
    plans_root: Path,
) -> None:
    """legacy 文件里的 plan_id 不是这个计划 → 别的计划的问题不动。

    老的 ``plan_state.json`` 可能记着另一个 plan_id（目录被搬过、或文件是
    手抄的）。按它退役，退役的是**别的计划**的问题 —— 别人的问题被替操作员
    回答了。

    这条计划是**只有 legacy 文件**的那种：没有 routing 行，所以它读到的
    状态就是文件里的那个 —— 也就是说，文件里那个 plan_id 正是会被用的那个。
    """
    # A question about the **other** plan, announced properly.
    other_decision = _review_row(OTHER_PLAN_ID, plans_root, phase="failed")
    assert _decision(other_decision).status == "pending"

    # This plan is a legacy plan: its state lives in the file, and the
    # file names **another** plan.  There is no routing row for it, so
    # the file is what it is read from.
    plan_dir = _write_plan_state_file(
        plans_root,
        PLAN_ID,
        {"plan_id": OTHER_PLAN_ID, "current_phase": "failed"},
    )
    assert _current_phase(PLAN_ID) is None, "the plan must have no routing row"

    PlanState(plan_dir).force_set_phase("queued")

    # The other plan's question is untouched: the plan that moved is the
    # one in the directory, not the one the file names.
    assert _decision(other_decision).status == "pending", _decision(other_decision)


# ---------------------------------------------------------------------------
# 6 — both sides of the comparison are normalised
# ---------------------------------------------------------------------------


def test_a_phase_with_stray_whitespace_is_still_a_failure_phase(
    plans_root: Path,
) -> None:
    """带空白的相位 → 仍然是失败相位，退役仍然触发。

    读侧与通告侧都 ``strip``，退役侧原来用裸集合成员判断 —— ``' failed '``
    在读侧算失败、在退役侧不算，于是退役不触发。
    """
    decision_id = _review_row(PLAN_ID, plans_root, phase=" failed ")
    assert is_failure_terminal_phase(" failed ") is True

    from fastapi.testclient import TestClient

    import server

    client = TestClient(server.app)
    response = client.post(
        "/api/verification/{0}/reset".format(PLAN_ID), json={}
    )
    assert response.status_code == 200, response.text

    assert _decision(decision_id).status == "unroutable", _decision(decision_id)


# ---------------------------------------------------------------------------
# 7 — there is one note
# ---------------------------------------------------------------------------


def test_the_retirement_note_is_defined_in_one_place() -> None:
    """退役的 note 只有**一份**。

    ``routes/scheduler.py`` 原来自己抄了一份。同一句话的两份副本就是「为什么
    被退役」的两个答案，而只有一份是写结算的那条路用的。
    """
    from routes import scheduler

    assert not hasattr(scheduler, "_STALE_FAILURE_REVIEW_NOTE"), (
        "the note must not be copied into the scheduler route"
    )
    source = Path(scheduler.__file__).read_text(encoding="utf-8")
    assert "RETIRED_FAILURE_REVIEW_NOTE" in source, (
        "the scheduler must use the one note the failure-review module owns"
    )


# ---------------------------------------------------------------------------
# 8 — the execution start path retires the review
# ---------------------------------------------------------------------------


class _NeverEndingExecutor:
    """An executor process that never comes up.

    The case is about the **phase write** and the retirement that rides
    on it, not about the executor.  ``wait()`` blocks forever, so the
    route's background thread parks where it is and the plan's phase
    stays what the start wrote.
    """

    #: A pid that cannot exist: the process is never registered in the
    #: plan's ledger, and a pid that is out of range can never be probed
    #: by anything that walks the process table.
    pid = 999999

    def __init__(self) -> None:
        self._done = threading.Event()

    def poll(self) -> Optional[int]:
        """The process is alive, as far as anybody can tell."""
        return None

    def wait(self, timeout: Optional[float] = None) -> int:
        """Never returns — the case ends before the executor does."""
        self._done.wait(timeout)
        return 0

    def kill(self) -> None:
        """Let the wait go, if anything is waiting on it."""
        self._done.set()

    def terminate(self) -> None:
        """Let the wait go, if anything is waiting on it."""
        self._done.set()


def test_the_execution_start_path_retires_the_review(
    plans_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """操作员直接启动一条失败的计划 → 复核当场退役。

    这是**权威写**那条相位写入路径：``POST /api/execution/{id}/start``
    （以及生命周期门面的 ``lifecycle/start`` 的执行侧）先由
    ``state_authority.start_stage`` 把相位写成 ``executing``，随后
    ``_mirror_executing_phase`` 新建的 ``PlanState`` 读回来的当前相位**已经
    是** ``executing`` —— ``_transition_to`` 在 ``current == phase`` 处提前
    返回，挂在迁移上的退役钩子根本不跑。

    结果：那条复核一直 pending（仍可回答），计划下一次排队还是
    ``hitl_pending``。
    """
    from fastapi.testclient import TestClient

    import server

    monkeypatch.setattr(server, "PLANS_DIR", plans_root)

    plan_dir = plans_root / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "tasks.json").write_text(
        json.dumps({"tasks": []}), encoding="utf-8"
    )

    project_dir = tmp_path / "project"
    project_dir.mkdir()

    decision_id = _review_row(PLAN_ID, plans_root, phase="failed")
    assert _decision(decision_id).status == "pending"
    assert _has_pending_decision(PLAN_ID) is True

    def _no_spawn(*args: Any, **kwargs: Any):
        """No executor: the case is about the phase write, not the run."""
        return _NeverEndingExecutor(), tmp_path / "executor.log"

    monkeypatch.setattr(server, "_spawn_executor_subprocess", _no_spawn)

    client = TestClient(server.app)
    try:
        response = client.post(
            "/api/execution/{0}/start".format(PLAN_ID),
            json={"project_dir": str(project_dir)},
        )
        assert response.status_code == 200, response.text
    finally:
        server._execution_state.pop(PLAN_ID, None)

    # The authority moved the phase …
    assert _current_phase(PLAN_ID) == "executing", _current_phase(PLAN_ID)
    # … and the review about the failure the plan just left is retired.
    assert _decision(decision_id).status == "unroutable", _decision(decision_id)
    assert _has_pending_decision(PLAN_ID) is False


# ---------------------------------------------------------------------------
# 9 — the rewind path retires the review
# ---------------------------------------------------------------------------


def test_the_rewind_path_retires_the_review(plans_root: Path) -> None:
    """回退（regenerate）→ 复核退役。

    ``POST /api/prd/{id}/regenerate``（arch / test 的变体同理）把一条失败的
    计划回退到 ``prd_generation``：``PlanState.reset_to`` 是一次相位写，旧
    实现不退役 —— 那条复核一直 pending，计划一直 ``hitl_pending``。
    """
    decision_id = _review_row(PLAN_ID, plans_root, phase="failed")
    assert _decision(decision_id).status == "pending"

    plan_dir = plans_root / PLAN_ID
    PlanState(plan_dir).reset_to("prd_generation")

    assert _decision(decision_id).status == "unroutable", _decision(decision_id)
    assert _has_pending_decision(PLAN_ID) is False


def test_a_rewind_that_did_not_land_does_not_retire_the_review(
    plans_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """回退的相位写**没落库** → 不退役。

    写没落库时库里还停在 ``failed``，读侧却把问题藏起来 —— 问题凭空消失，
    而且没有闸门挡着计划。退役只发生在写**确实落库**之后。
    """
    decision_id = _review_row(PLAN_ID, plans_root, phase="failed")

    plan_dir = plans_root / PLAN_ID
    state = PlanState(plan_dir)

    def _refused(*args: Any, **kwargs: Any) -> bool:
        """The write does not land."""
        return False

    monkeypatch.setattr(state, "_save_state", _refused)

    state.reset_to("prd_generation")

    assert _decision(decision_id).status == "pending", _decision(decision_id)
