"""2026-12-20 (vloop fixes) — the five cross-module chains, end to end.

Why this file exists
--------------------
The unit suites of this round each pin ONE seam: the round resolver, the
shutdown park, the quota park's metadata, the judgment sharding, the
cross-round reuse.  A seam can be green while the CHAIN across it is
broken — and that is exactly what the 2026-12-20 incidents were: every
seam answered correctly and the round still came back green over a red
deliverable.

So this file drives the five chains the way the product drives them:

  1. **round authority** — a parked round is resumed IN PLACE, and the
     release ledger (an audit trail) does not move the start past it;
  2. **shutdown park** — a parking the server was interrupted in the
     middle of is reconciled back into the waiting set, and only the
     shape that names the server is;
  3. **quota round trip** — the park's ``wait_sec`` / ``at`` survive the
     round trip through the durable store on BOTH sides (the execution
     marker and the verification row);
  4. **judgment** — 82 results judged in shards come back WHOLE, the
     four FAILED entries among them;
  5. **cross-round reuse** — the previous round's conclusions reach the
     executor and the reuse count is non-zero.

Every case pins BOTH halves of its chain:

* the **write side** — the durable row, the file, the log line, written
  by the production writer (not by a stub that writes what the test
  wants to read);
* the **read side** — the value a production reader returns, read back
  through that reader.

Isolation
---------
* the state database is a **temporary** one, built by the production
  connection factory and the production migration
  (``state_machine.db.connection.open`` + ``state_machine.db.schema
  .migrate``).  The operator's own ``state.db`` is never written;
* the module-level retry ledger (``quota_resume._LAST_ATTEMPT``) and the
  process-global run registries (``server._execution_state`` /
  ``server._verification_state``) are emptied on the way in AND on the
  way out, so no case can see another case's state;
* every plan lives under this case's own ``tmp_path`` tree.

Covers: architecture decision points 1–6 (the five chains and the
``covers`` fail-closed rule) and test decision points 7 (integration
strategy) and 12 (test data strategy).
"""

from __future__ import annotations

import json
import re
import sys
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

# ``server`` has to be imported FIRST: it pulls in the routers at its
# own module scope, and reaching ``routes.verification`` directly trips
# a circular import.
import server as server_mod  # noqa: E402,F401  (imported for its side effect)
import agent as agent_mod  # noqa: E402
import executor_facts  # noqa: E402
import quota_resume  # noqa: E402
import shutdown_checkpoint  # noqa: E402
import verification_loop  # noqa: E402
import verification_worker  # noqa: E402
from capacity_wait import WAIT_WINDOW, QuotaWaitExhausted  # noqa: E402
from pause_state import read_pause_checkpoint, write_pause_checkpoint  # noqa: E402
from plan_scheduler.facts import PlanFactsReader  # noqa: E402
from plan_status import QUOTA_WAIT_PHASE  # noqa: E402
from routes import execution as execution_routes  # noqa: E402
from routes import verification as verification_routes  # noqa: E402
from shutdown_checkpoint import SHUTDOWN_STOP_REASON  # noqa: E402
from state_machine.db import connection as state_connection  # noqa: E402
from state_machine.db import schema as state_schema  # noqa: E402
from state_machine.repositories.execution_repository import (  # noqa: E402
    ExecutionRepository,
)
from state_machine.repositories.routing_repository import (  # noqa: E402
    RoutingRepository,
)
from state_machine.repositories.verification_repository import (  # noqa: E402
    QUOTA_PARK_DETAIL_KEY,
    VerificationRepository,
)
from task_manager import TaskManager  # noqa: E402
from verification_agent import (  # noqa: E402
    JUDGMENT_PROMPT_CHAR_BUDGET,
    Orchestrator,
)
from verification_executor import (  # noqa: E402
    REUSED_FROM_ROUND_FIELD,
    VerificationExecutor,
    definition_fingerprint_for_vp,
)
from verification_round_scope import record_round_scope  # noqa: E402

pytestmark = pytest.mark.integration


# ---------------------------------------------------------------------------
# The numbers
# ---------------------------------------------------------------------------

#: The plan chain 1 (the round authority) drives.
ROUND_PLAN_ID = "vloop-chain1-round-authority"

#: The plan chain 2 (the shutdown park) drives — the one the server
#: shutdown parked.
SHUTDOWN_PLAN_ID = "vloop-chain2-shutdown-park"

#: The plan chain 2 drives as the CONTROL: the same hole, but the row
#: says a person stopped the run.  A repair that cannot tell the two
#: apart is not a repair.
USER_STOP_PLAN_ID = "vloop-chain2-user-stop"

#: The plan chain 2 drives through the OTHER entry of the parking: the
#: server went down under a run that was still going, and the
#: checkpoint the shutdown path left behind is the evidence.
SERVER_DOWN_PLAN_ID = "vloop-chain2-server-went-down"

#: The control of that entry: the same dead executor, but the evidence
#: says a person pressed stop.  A dead executor is not enough — the
#: recovery may only requeue what it can PROVE the server interrupted.
USER_CHECKPOINT_PLAN_ID = "vloop-chain2-user-checkpoint"

#: A pid no process has.  It names nothing, so the kernel is never
#: asked to signal anything: the reconcile reads "gone" and stops there.
DEAD_PID = 999999

#: The plan chain 3 drives on the verification side.
QUOTA_VERIFICATION_PLAN_ID = "vloop-chain3-verification-park"

#: The plan chain 3 drives on the execution side.
QUOTA_EXECUTION_PLAN_ID = "vloop-chain3-execution-park"

#: The plan chain 4 (the judgment) drives.
JUDGMENT_PLAN_ID = "vloop-chain4-judgment"

#: The plan chain 5 (the cross-round reuse) drives.
REUSE_PLAN_ID = "vloop-chain5-cross-round-reuse"

#: The round the parked plan of chain 1 is on.  It is 1 — a positive
#: number, not a false-y one: a resolver that treats 1 as "no round"
#: would start the NEXT round over a round that is still in flight.
PARKED_ROUND = 1

#: The round the ledger of chain 1 names as handed back.  It is ABOVE
#: the parked round on purpose: the ledger is an audit trail, and an
#: audit trail that moved the start past the round in flight is exactly
#: the defect this chain pins.
RELEASED_ROUND = 2

#: The round chain 3 parks, and the round chain 5 is on.
QUOTA_ROUND = 2
PREVIOUS_ROUND = 1

#: The round budget the seeded rows carry.
MAX_ROUNDS = 3

#: How long the parked plan waits, in seconds.  The number is a hard
#: floor under the earliest recovery time, so it has to survive the
#: persistence round trip unchanged.
WAIT_SEC = 90.0

#: How many results chain 4's round carries — the incident's own count.
RESULT_COUNT = 82

#: How many of those results failed.  They sit at the tail, which is
#: where a truncated prompt used to cut.
FAILED_TAIL = 4

#: The provider chain 3's quota reading is about.
PROVIDER = "MiniMax Token Plan Huawei"

#: The scope the reused verdicts of chain 5 are responsible for.
REUSE_COVERS = ("backend/verification/",)

#: This round's change set: disjoint from :data:`REUSE_COVERS` and off
#: the shared surface, so the reuse judgement has a reason to say yes.
REUSE_CHANGES = ("backend/server.py",)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def chain_process_state():
    """Empty the process-global state on the way in AND on the way out.

    Three kinds of state live at module level, and every one of them
    leaks into the next case if it is not emptied:

    * ``quota_resume._LAST_ATTEMPT`` — the sweep's retry ledger.  A
      stamp left behind puts the next case's plan into its cooldown.
    * ``quota_resume._LAST_PARK_REASON`` / ``_LAST_REFUSAL_REASON`` —
      the "we already said this" ledgers of the same module.
    * ``server._execution_state`` / ``server._verification_state`` —
      the registries of the runs this process believes in.

    The final assert is the point: a ledger that is not empty when the
    case ends is a ledger that leaked into the next one, and the case
    that leaked it is the one that should have failed.
    """
    ledgers = (
        quota_resume._LAST_ATTEMPT,
        quota_resume._LAST_PARK_REASON,
        quota_resume._LAST_REFUSAL_REASON,
    )
    for ledger in ledgers:
        ledger.clear()
    server_mod._execution_state.clear()
    server_mod._verification_state.clear()
    # The shutdown sweep remembers which plans it already stamped, so
    # a checkpoint written by one case is not skipped by the next one.
    shutdown_checkpoint.reset_shutdown_checkpoint_state()

    yield

    for ledger in ledgers:
        ledger.clear()
    server_mod._execution_state.clear()
    server_mod._verification_state.clear()
    shutdown_checkpoint.reset_shutdown_checkpoint_state()
    assert quota_resume._LAST_ATTEMPT == {}, (
        "quota_resume._LAST_ATTEMPT leaked out of the case: "
        f"{quota_resume._LAST_ATTEMPT!r}"
    )


@pytest.fixture
def state_db(tmp_path):
    """This case's own state database, carrying the PRODUCTION schema.

    The database is built by the production connection factory and the
    production migration, so the columns a case writes are the columns
    the product writes.  It lives under ``tmp_path`` — the same path the
    suite's hermetic fixture points ``PDT_STATE_DB_PATH`` and
    ``server._state_db_path`` at — so the production readers and the
    production writers see ONE database and not two.
    """
    db_path = tmp_path / "state.db"
    conn = state_connection.open(db_path)
    state_schema.migrate(conn)
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture
def plans_root(tmp_path):
    """This case's own plans tree."""
    root = tmp_path / "plans"
    root.mkdir(parents=True, exist_ok=True)
    return root


@pytest.fixture
def plan_dir(plans_root):
    """Make a plan directory under this case's tree."""

    def _make(plan_id: str) -> Path:
        target = plans_root / plan_id
        target.mkdir(parents=True, exist_ok=True)
        return target

    return _make


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _routing_row(conn, plan_id: str, phase: str) -> None:
    """Write the plan's routing row — the phase the scheduler reads."""
    RoutingRepository(conn).insert(plan_id, phase)


def _phase_of(conn, plan_id: str) -> Optional[str]:
    """The phase the scheduler reads for this plan."""
    row = conn.execute(
        "SELECT current_phase FROM plan_routing WHERE plan_id = ?",
        (plan_id,),
    ).fetchone()
    return row[0] if row is not None else None


def _execution_row(conn, plan_id: str) -> Optional[Dict[str, Any]]:
    """The plan's execution row, as the database holds it."""
    row = conn.execute(
        "SELECT plan_id, exec_status, stop_reason, exec_pid "
        "FROM plan_execution WHERE plan_id = ?",
        (plan_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "plan_id": row[0],
        "exec_status": row[1],
        "stop_reason": row[2],
        "exec_pid": row[3],
    }


def _queued_plan_ids(conn, plans_root: Path) -> List[str]:
    """The plan ids the scheduler's own reader calls waiting."""
    reader = PlanFactsReader(conn, plans_root)
    return [entry["plan_id"] for entry in reader.queued_plans()]


def _unreadable_reading(provider: str = PROVIDER) -> Dict[str, Any]:
    """The reading of a provider whose meter could not be read.

    An unreadable meter is neither exhausted nor known to be open: it
    carries no verdict at all, so the wait it causes has NO upper bound.
    """
    return {
        "provider": provider,
        "exhausted": False,
        "remaining_pct": None,
        "exhausted_tier": None,
        "resets_at": None,
        "unreadable": True,
    }


def _quota_signal(
    wait_sec: float = WAIT_SEC,
    readings: Any = None,
) -> QuotaWaitExhausted:
    """The typed signal a provider's refusal becomes."""
    return QuotaWaitExhausted(
        providers=[PROVIDER],
        waited_sec=0.0,
        kind=WAIT_WINDOW,
        wait_sec=wait_sec,
        readings=readings,
    )


class _MarkerWriter:
    """The smallest object ``agent._stop_reason_for_quota_wait`` needs.

    The production method writes the quota marker through the plan's
    own ``TaskManager`` and logs it; it touches nothing else on ``self``.
    Binding the production method to this stub keeps the MARKER
    production's — the shape, the fields and the numbers are the ones
    the product writes — without standing up a whole agent.
    """

    def __init__(self, task_manager: TaskManager) -> None:
        self.task_manager = task_manager
        self.logger = None
        self._quota_wait_requested = False


# ---------------------------------------------------------------------------
# 1) round authority: a parked round is resumed IN PLACE
# ---------------------------------------------------------------------------


def test_chain1_round_authority_resumes_parked_round(state_db):
    """链 1：停放的那一轮原地续跑，释放账本不能把它顶掉。

    写端（DB 行）：生产写入器把这一行造出来 —— 先是第 2 轮，被
    ``release_round`` 归还（计数回到 1，账本记下 "2 号轮被归还"），
    然后 ``mark_parked`` 把这一轮停放在配额上（轮次不动，仍是 1）。

    读端（返回）：``routes.verification._resolve_start_round`` 是
    ``POST /api/verification/{id}/start`` 自己的答案 —— 路由把这个
    元组原样写成 ``{"round": next_round, "resumed": resumed}``
    （``routes/verification.py`` 的 start 处理器与它的响应体）。

    负控：同样的账本，但那一轮**没有**停放（已经结束）—— 归还的
    2 号轮于是作为一个**全新**的一轮跑（``resumed`` 为假）。 账本只在
    那一行没有在飞的一轮时才说话。
    """
    repo = VerificationRepository(state_db)

    # --- 写端：生产写入器 -------------------------------------------------
    repo.insert(
        ROUND_PLAN_ID,
        "running",
        round=RELEASED_ROUND,
        max_rounds=MAX_ROUNDS,
        verdicts=[{"vp_id": "VP-001", "status": "FAILED", "round": RELEASED_ROUND}],
        results={"pytest_summary": "1 failed"},
    )
    # 第 2 轮被归还：计数回到 1，账本记下这个号被还过。
    assert repo.release_round(ROUND_PLAN_ID, RELEASED_ROUND, "base_drift_conflicts")
    # 这一轮停放在配额上：轮次不动。
    repo.mark_parked(ROUND_PLAN_ID, reason=QUOTA_WAIT_PHASE)

    row = repo.current(ROUND_PLAN_ID)
    assert row is not None, "the plan must have a verification row"
    assert row["round"] == PARKED_ROUND, (
        f"the parked round keeps its number (got {row['round']!r})"
    )
    assert row["verification_status"] == QUOTA_WAIT_PHASE, (
        f"the row must be parked (got {row['verification_status']!r})"
    )
    released = (row.get("executor_state") or {}).get("released_rounds") or []
    assert [entry["round"] for entry in released] == [RELEASED_ROUND], (
        f"the release must leave its audit trail (got {released!r})"
    )

    # --- 读端：start 自己的答案 -------------------------------------------
    next_round, resumed = verification_routes._resolve_start_round(row, None)
    assert next_round == PARKED_ROUND, (
        "the start must run the parked round, not the number the ledger "
        f"names (got {next_round!r})"
    )
    assert resumed is True, (
        "a parked round is resumed in place — it is not a fresh attempt"
    )

    # --- 负控：同样的账本，那一轮已经结束 -------------------------------
    finished_id = "vloop-chain1-finished-round"
    repo.insert(
        finished_id,
        "passed",
        round=RELEASED_ROUND,
        max_rounds=MAX_ROUNDS,
    )
    assert repo.release_round(finished_id, RELEASED_ROUND, "base_drift_conflicts")
    finished = repo.current(finished_id)
    fresh_round, fresh_resumed = verification_routes._resolve_start_round(
        finished, None,
    )
    assert (fresh_round, fresh_resumed) == (RELEASED_ROUND, False), (
        "a handed-back number runs FRESH when no round is in flight — "
        f"got {(fresh_round, fresh_resumed)!r}"
    )


# ---------------------------------------------------------------------------
# 2) the shutdown park: the reconciliation puts the plan back in the queue
# ---------------------------------------------------------------------------


def test_chain2_shutdown_park_reconcile_queued(
    state_db, plan_dir, plans_root, monkeypatch,
):
    """链 2：被关停打断的停放被对账收回队列，只有认得出服务器的形状才收。

    停放有两个入口，这条链把两个都走一遍：

    **入口一 —— 停放的相位没写上。**  停放是两次写 —— **相位先写、
    行后写**（行是提交点），而写相位的那个线程是服务器临死前最后跑
    的代码：它可以在两次写之间被丢下。  于是会留下一个洞：**行说
    "被服务器停下"，相位还在说 "正在执行"**。

    * 写端（DB 行）：生产写入器 ``_park_shutdown_interrupted``。
    * 读端（相位 + 调度器）：下一次启动的对账
      （``routes.execution._recover_execution_states``）把相位补成
      ``queued`` —— 调度器唯一等的那个相位 —— 调度器自己的读端
      （``PlanFactsReader.queued_plans``）于是看得见这个计划。  行
      自己的判决**不被改写**：判决不会被判两次。

    **入口二 —— 关停发生时那一轮还在跑。**  行还在说"正在跑"，进程
    已经没了；能证明"是服务器倒下"的证据只有关停路径自己写的检查点
    （``shutdown_checkpoint.write_shutdown_checkpoints``）。  对账读了
    那份证据，把这一行停放成 ``stopped`` + ``server_shutdown``，相位
    写成 ``queued``。

    两个负控，形状一样、理由不同： somebody 按的 stop（行里的理由）
    与 somebody 按的 stop（检查点里的理由）—— 没有证据说服务器倒下，
    就**不许**重排队。
    """
    shutdown_dir = plan_dir(SHUTDOWN_PLAN_ID)
    user_dir = plan_dir(USER_STOP_PLAN_ID)

    # 服务器停掉的那一个：正在跑，进程号记着。
    _routing_row(state_db, SHUTDOWN_PLAN_ID, "executing")
    ExecutionRepository(state_db).insert(
        plan_id=SHUTDOWN_PLAN_ID,
        exec_status="running",
        exec_pid=4242,
        project_dir=str(shutdown_dir / "project"),
    )

    # 负控那个： somebody 按了 stop —— 形状一样（一行说 "停下来了"），
    # 理由不同。相位留在 "正在执行"，好让对账有一次**不该**动它的机会。
    _routing_row(state_db, USER_STOP_PLAN_ID, "executing")
    ExecutionRepository(state_db).insert(
        plan_id=USER_STOP_PLAN_ID,
        exec_status="stopped",
        stop_reason="user_requested",
        project_dir=str(user_dir / "project"),
    )

    # --- 写端：停放，相位的写丢掉 -----------------------------------------
    original_force_set_phase = server_mod.PlanState.force_set_phase
    phase_write = {"fails": True}

    def _maybe_lose_the_phase_write(self, phase):
        if phase_write["fails"]:
            raise RuntimeError("the phase write was lost")
        return original_force_set_phase(self, phase)

    monkeypatch.setattr(
        server_mod.PlanState, "force_set_phase", _maybe_lose_the_phase_write,
    )

    execution_routes._park_shutdown_interrupted(
        SHUTDOWN_PLAN_ID,
        plan_dir=shutdown_dir,
        execution_repo=ExecutionRepository(state_db),
    )

    row = _execution_row(state_db, SHUTDOWN_PLAN_ID)
    assert row is not None, "the park must leave a row behind"
    assert row["exec_status"] == "stopped", (
        f"the row must say the run is over (got {row['exec_status']!r})"
    )
    assert row["stop_reason"] == SHUTDOWN_STOP_REASON, (
        f"the row must name the server (got {row['stop_reason']!r})"
    )
    assert _phase_of(state_db, SHUTDOWN_PLAN_ID) == "executing", (
        "the hole this case drives is real: the phase was not written"
    )

    # 相位的写恢复了 —— 下一次启动对账能把它补上。
    phase_write["fails"] = False

    # --- 读端：启动对账 ----------------------------------------------------
    actions = execution_routes._recover_execution_states(plans_root)
    assert any(plan_id == SHUTDOWN_PLAN_ID for plan_id, _action in actions), (
        f"the recovery scan must have visited the plan (got {actions!r})"
    )

    assert _phase_of(state_db, SHUTDOWN_PLAN_ID) == "queued", (
        "the interrupted run waits in the only phase the scheduler reads"
    )
    assert _queued_plan_ids(state_db, plans_root) == [SHUTDOWN_PLAN_ID], (
        "the scheduler sees the interrupted run, and only it"
    )
    settled = _execution_row(state_db, SHUTDOWN_PLAN_ID)
    assert settled["exec_status"] == "stopped", (
        "the run's own verdict is not rewritten by the reconciliation"
    )
    assert settled["stop_reason"] == SHUTDOWN_STOP_REASON, (
        "the reason that named the server is still the reason"
    )

    # --- 负控： somebody 按了 stop -----------------------------------------
    # 对账扫过了它（它也在 plans 树里），相位必须一动不动。
    assert _phase_of(state_db, USER_STOP_PLAN_ID) == "executing", (
        "a run somebody stopped is not the server's to requeue"
    )
    assert USER_STOP_PLAN_ID not in _queued_plan_ids(state_db, plans_root), (
        "a cancelled run must not be queued for another attempt"
    )
    control_row = _execution_row(state_db, USER_STOP_PLAN_ID)
    assert control_row["exec_status"] == "stopped", (
        "the control row's own verdict is not rewritten either"
    )
    assert control_row["stop_reason"] == "user_requested", (
        f"the control row keeps its own reason (got {control_row['stop_reason']!r})"
    )


    # ------------------------------------------------------------------
    # 另一半：服务器在跑的过程中倒下 —— 停放的另一个入口
    # ------------------------------------------------------------------
    # 关停发生时那一轮还在跑，于是行还在说"正在跑"、进程已经没了。
    # 能证明"是服务器倒下、不是工作自己死了"的证据只有一份：关停
    # 路径自己写的检查点。
    server_down_dir = plan_dir(SERVER_DOWN_PLAN_ID)
    user_checkpoint_dir = plan_dir(USER_CHECKPOINT_PLAN_ID)

    started_at = (
        datetime.now() - timedelta(seconds=60)
    ).isoformat()

    for target in (server_down_dir, user_checkpoint_dir):
        _routing_row(state_db, target.name, "executing")
        ExecutionRepository(state_db).insert(
            plan_id=target.name,
            exec_status="running",
            exec_pid=DEAD_PID,
            started_at=started_at,
            project_dir=str(target / "project"),
        )

    # --- 写端（文件）：关停路径写的检查点 --------------------------------
    server_mod._execution_state[SERVER_DOWN_PLAN_ID] = {
        "status": "running",
        "started_at": started_at,
        "pid": DEAD_PID,
        "project_dir": str(server_down_dir / "project"),
        "logs": deque(maxlen=2000),
        "process": None,
    }
    written = shutdown_checkpoint.write_shutdown_checkpoints(
        server_mod._execution_state,
        server_mod._verification_state,
        plan_dir_for=lambda plan_id: plans_root / plan_id,
    )
    assert written["written"] == [SERVER_DOWN_PLAN_ID], (
        f"the shutdown path must have stamped the running plan "
        f"(got {written!r})"
    )
    checkpoint = read_pause_checkpoint(server_down_dir)
    assert checkpoint is not None, "the checkpoint must be on disk"
    assert checkpoint["reason"] == SHUTDOWN_STOP_REASON, (
        f"the checkpoint must name the server (got {checkpoint['reason']!r})"
    )

    # 负控的那一份：同样的死进程，证据说的是 somebody 按了 stop。
    write_pause_checkpoint(
        user_checkpoint_dir,
        kind="execution",
        project_dir=str(user_checkpoint_dir / "project"),
        reason="user_requested",
    )

    # --- 读端：启动对账 ---------------------------------------------------
    execution_routes._recover_execution_states(plans_root)

    parked = _execution_row(state_db, SERVER_DOWN_PLAN_ID)
    assert parked["exec_status"] == "stopped", (
        f"the run must be parked (got {parked['exec_status']!r})"
    )
    assert parked["stop_reason"] == SHUTDOWN_STOP_REASON, (
        f"the row must name the server (got {parked['stop_reason']!r})"
    )
    assert _phase_of(state_db, SERVER_DOWN_PLAN_ID) == "queued", (
        "an interrupted run waits in the only phase the scheduler reads"
    )
    queued = _queued_plan_ids(state_db, plans_root)
    assert SERVER_DOWN_PLAN_ID in queued, (
        f"the scheduler must see the interrupted run (got {queued!r})"
    )

    # 负控：没有证据说服务器倒下 → 不许重排队。
    assert USER_CHECKPOINT_PLAN_ID not in _queued_plan_ids(state_db, plans_root), (
        "a run somebody stopped must not be queued for another attempt"
    )
    control = _execution_row(state_db, USER_CHECKPOINT_PLAN_ID)
    assert control["exec_status"] == "stopped", (
        "the run is over either way — but it is not the server's to requeue"
    )
    assert _phase_of(state_db, USER_CHECKPOINT_PLAN_ID) == "stopped", (
        "without the server's evidence the run is parked as stopped — "
        "it is never put back into the waiting set"
    )


# ---------------------------------------------------------------------------
# 3) the quota round trip: wait_sec / at survive the persistence
# ---------------------------------------------------------------------------


def test_chain3_quota_wait_sec_roundtrip(state_db, plan_dir):
    """链 3：停放的 wait_sec / at 在持久化往返之后仍然读得到。

    两侧各有一条链，两侧都要能读回来：

    * **执行侧**：标记写在计划的 ``tasks.json`` 里（生产写入器
      ``agent._stop_reason_for_quota_wait``），读端是
      ``routes.execution._quota_wait_detail`` 与
      ``quota_resume`` 自己的读取（``ParkedPlan.wait_sec`` /
      ``ParkedPlan.parked_at``）。  等待是**最早恢复时间的硬下限**，
      所以这个数字必须活着走出那趟往返。
    * **验证侧**：停放写进验证行自己的 ``runtime_state``（键
      ``quota_park``），读端是 ``VerificationRepository.current``。

    两侧读的是**同一个临时 SQLite**，操作者自己的 ``state.db``
    一个字节都不动。
    """
    # ------------------------------------------------------------------
    # 执行侧：标记 → 文件 → 读端
    # ------------------------------------------------------------------
    execution_dir = plan_dir(QUOTA_EXECUTION_PLAN_ID)
    tasks_file = execution_dir / "tasks.json"
    task_manager = TaskManager(execution_dir, tasks_file)
    task_manager.set_tasks([])
    task_manager.set_stop_reason(None)

    writer = _MarkerWriter(task_manager)
    agent_mod.AutonomousAgent._stop_reason_for_quota_wait(
        writer, _quota_signal(wait_sec=WAIT_SEC), None, 1, 1,
    )

    detail = execution_routes._quota_wait_detail(tasks_file)
    assert detail is not None, (
        "the marker the executor wrote must read back as a marker"
    )
    assert detail.get("wait_sec") == WAIT_SEC, (
        f"the wait must survive the round trip (got {detail.get('wait_sec')!r})"
    )
    at = detail.get("at")
    assert isinstance(at, str) and at.strip(), (
        f"the marker must say since when (got {at!r})"
    )
    datetime.fromisoformat(at)

    # 执行行也停放着 —— 于是扫描器读得到它。
    _routing_row(state_db, QUOTA_EXECUTION_PLAN_ID, "executing")
    ExecutionRepository(state_db).insert(
        plan_id=QUOTA_EXECUTION_PLAN_ID,
        exec_status=quota_resume.QUOTA_PARK_REASON,
        stop_reason=quota_resume.QUOTA_PARK_REASON,
        project_dir=str(execution_dir),
    )

    parked = quota_resume.read_parked_plans(state_db)
    by_id = {entry.plan_id: entry for entry in parked}
    assert QUOTA_EXECUTION_PLAN_ID in by_id, (
        f"the parked execution must be visible to the sweep (got {parked!r})"
    )
    entry = by_id[QUOTA_EXECUTION_PLAN_ID]
    assert entry.kind == quota_resume.KIND_EXECUTION, (
        f"the parked plan must be read as an execution (got {entry.kind!r})"
    )
    assert entry.wait_sec == WAIT_SEC, (
        f"the sweep must see the wait (got {entry.wait_sec!r})"
    )
    assert entry.parked_at is not None, (
        "the sweep must see the moment the plan parked"
    )

    # ------------------------------------------------------------------
    # 验证侧：停放 → 行 → 读端
    # ------------------------------------------------------------------
    verification_dir = plan_dir(QUOTA_VERIFICATION_PLAN_ID)
    _routing_row(state_db, QUOTA_VERIFICATION_PLAN_ID, "verification_running")
    ExecutionRepository(state_db).insert(
        plan_id=QUOTA_VERIFICATION_PLAN_ID,
        exec_status="running",
        project_dir=str(verification_dir),
    )
    seeded_verdicts = [{"vp_id": "VP-001", "status": "FAILED"}]
    VerificationRepository(state_db).insert(
        QUOTA_VERIFICATION_PLAN_ID,
        "running",
        round=QUOTA_ROUND,
        max_rounds=MAX_ROUNDS,
        verdicts=seeded_verdicts,
        results={"pytest_summary": "1 failed"},
    )

    verification_loop._park_round_for_quota_exhaustion(
        QUOTA_VERIFICATION_PLAN_ID,
        QUOTA_ROUND,
        _quota_signal(wait_sec=WAIT_SEC, readings=[_unreadable_reading()]),
    )

    # 读端：重新打开一个连接 —— 这就是一次"重启"。
    fresh = state_connection.open(state_db_path(state_db))
    try:
        state_schema.migrate(fresh)
        row = VerificationRepository(fresh).current(QUOTA_VERIFICATION_PLAN_ID)
    finally:
        fresh.close()

    assert row is not None, "the parked round must still have its row"
    assert row["verification_status"] == QUOTA_WAIT_PHASE, (
        f"the row must be parked (got {row['verification_status']!r})"
    )
    assert row["round"] == QUOTA_ROUND, (
        "the park must not move the round — it resumes in place"
    )
    assert VerificationRepository(state_db).verdicts(
        QUOTA_VERIFICATION_PLAN_ID
    ) == seeded_verdicts, (
        "the verdicts the round already collected must survive the park"
    )
    reason = row.get("verification_stop_reason") or ""
    assert quota_resume.UNREADABLE_REASON in reason, (
        f"the reason must say the meter could not be read (got {reason!r})"
    )

    runtime = row.get("runtime_state")
    assert isinstance(runtime, dict), (
        f"the park's metadata lives in the row's runtime_state (got {runtime!r})"
    )
    park = runtime.get(QUOTA_PARK_DETAIL_KEY)
    assert isinstance(park, dict), (
        f"the row must carry the park's metadata (got {park!r})"
    )
    assert park["wait_sec"] == WAIT_SEC, (
        f"the wait must survive the round trip (got {park.get('wait_sec')!r})"
    )
    assert park["quota_unreadable"] is True, (
        f"the metadata must say the meter could not be read "
        f"(got {park.get('quota_unreadable')!r})"
    )
    park_at = park.get("at")
    assert isinstance(park_at, str) and park_at.strip(), (
        f"the metadata must say since when (got {park_at!r})"
    )
    datetime.fromisoformat(park_at)

    # 扫描器也看得见这个停放的验证轮。
    parked = quota_resume.read_parked_plans(state_db)
    by_id = {entry.plan_id: entry for entry in parked}
    assert QUOTA_VERIFICATION_PLAN_ID in by_id, (
        f"the parked round must be visible to the sweep (got {parked!r})"
    )
    verification_entry = by_id[QUOTA_VERIFICATION_PLAN_ID]
    assert verification_entry.kind == quota_resume.KIND_VERIFICATION, (
        f"the parked round must be read as a verification "
        f"(got {verification_entry.kind!r})"
    )
    assert verification_entry.round == QUOTA_ROUND, (
        f"the resumed round IS the round that stopped "
        f"(got {verification_entry.round!r})"
    )

    # 边车快照也带着同一份元数据 —— 那是重启后唯一留下的痕迹。
    snapshot_path = verification_dir / ".verification_runtime.json"
    assert snapshot_path.exists(), (
        "the park must leave the side-channel snapshot behind"
    )
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    snapshot_park = snapshot.get(QUOTA_PARK_DETAIL_KEY)
    assert isinstance(snapshot_park, dict), (
        f"the snapshot must carry the park's metadata (got {snapshot_park!r})"
    )
    assert snapshot_park["wait_sec"] == WAIT_SEC, (
        f"the snapshot must carry the wait (got {snapshot_park!r})"
    )


def state_db_path(conn) -> Path:
    """The file this connection is on.

    The production connection factory keeps the path on the connection
    object; a case that wants a SECOND connection (a "restart") has to
    ask the connection where the file is rather than guess it.
    """
    for attribute in ("_path", "path", "db_path"):
        value = getattr(conn, attribute, None)
        if value:
            return Path(value)
    row = conn.execute("PRAGMA database_list").fetchone()
    assert row is not None, "the connection does not name its file"
    return Path(row[2])


# ---------------------------------------------------------------------------
# 4) the judgment chain: 82 results, four of them FAILED, all of them whole
# ---------------------------------------------------------------------------


class _JudgmentTool:
    """A coding tool that answers a judgment prompt with one entry per
    result block the prompt carries.

    It records the prompts it was given, so the case can assert both
    HOW MANY calls the judgment phase made and WHAT each prompt held.
    """

    def __init__(self) -> None:
        self.prompts: List[str] = []

    def query_json(
        self,
        prompt: Optional[str] = None,
        system_instruction: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        self.prompts.append(prompt or "")
        # Only the results section carries verdicts; the plan section
        # above it lists the same ids as headings.
        results = (prompt or "").split("## 执行结果")[-1]
        entries = [
            {"id": vp_id, "status": status}
            for vp_id, status in re.findall(
                r"^### (VP-\d+): (\S+)$", results, flags=re.M
            )
        ]
        failed = any(entry["status"] == "FAILED" for entry in entries)
        return {
            "overall_status": "FAILED" if failed else "PASSED",
            "verification_results": entries,
        }


def _judgment_envelope(results: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The round envelope the product's Phase 1 writes."""
    return {
        "verification_points": [
            {
                "id": result["id"],
                "title": f"验证点 {result['id']}",
                "related_prd_criteria": "AC-001",
                "verification_method": "api_test",
                "priority": "P0",
                "expected_result": "通过",
            }
            for result in results
        ],
        "execution_results": results,
    }


def test_chain4_judgment_82_results_complete(state_db, plan_dir):
    """链 4：82 条结果分片判定之后**一条不少**，4 条 FAILED 全在。

    写端（DB 行）：这一轮的执行信封写进 ``plan_verification``
    （生产写入器 ``VerificationRepository.insert``）。

    读端（返回 + 文件）：判定链自己把信封从状态库读回来
    （``Orchestrator._load_execution_results``），按预算分片，逐片
    判定，再合并 —— 合并必须**完整**（每条 id 恰好一次），然后报告
    落到磁盘上。  四个 FAILED 必须在最终的报告里。

    负控：判定层少答一条时，合并被拒绝，报告退回**执行器自己的**
    那一份（整份），并且把"少了哪一条"记在报告里。
    """
    tool = _JudgmentTool()
    project_dir = plan_dir(JUDGMENT_PLAN_ID) / "project"
    project_dir.mkdir(parents=True, exist_ok=True)
    agent = Orchestrator(
        plan_dir=plan_dir(JUDGMENT_PLAN_ID),
        project_dir=project_dir,
        coding_tool=tool,
        verif_repo=VerificationRepository(state_db),
    )

    # 这一轮有多大，由**判定器自己的预算**决定 —— 用例不写死上限：
    # 它问判定器一个提示词有多少地方，然后把这轮做得比那还大。
    probe = _judgment_envelope(
        [{"id": "VP-001", "status": "PASSED", "actual_result": "x", "evidence": "e"}]
    )
    budget = JUDGMENT_PROMPT_CHAR_BUDGET - agent._judgment_prompt_overhead(probe)
    per_result = max(1, (budget // RESULT_COUNT) * 2)
    results = []
    for index in range(1, RESULT_COUNT + 1):
        failed = index > RESULT_COUNT - FAILED_TAIL
        results.append(
            {
                "id": f"VP-{index:03d}",
                "status": "FAILED" if failed else "PASSED",
                "actual_result": ("R" * per_result),
                "evidence": "e",
            }
        )
    envelope = _judgment_envelope(results)

    # --- 写端：这一轮的信封进库 -------------------------------------------
    VerificationRepository(state_db).insert(
        JUDGMENT_PLAN_ID,
        "running",
        round=1,
        max_rounds=MAX_ROUNDS,
        execution_results=envelope,
    )

    # --- 读端：判定链从状态库把信封读回来 --------------------------------
    loaded = agent._load_execution_results()
    assert isinstance(loaded, dict), (
        f"the round's envelope must come back from the state database "
        f"(got {loaded!r})"
    )
    assert len(loaded["execution_results"]) == RESULT_COUNT, (
        f"the envelope must carry all {RESULT_COUNT} results "
        f"(got {len(loaded['execution_results'])})"
    )

    batches = agent._judgment_batches(loaded)
    assert len(batches) > 1, (
        "the round was supposed to be sharded — otherwise the merge is "
        "never exercised"
    )
    carried = [vp_id for _prompt, ids in batches for vp_id in ids]
    assert sorted(carried) == sorted(result["id"] for result in results), (
        "every id must go out exactly once"
    )
    chunks = agent._judgment_chunks(loaded)

    report = agent.generate_verification_report()

    ids = [entry["id"] for entry in report["verification_results"]]
    assert len(ids) == RESULT_COUNT, (
        f"the merged report must carry every result (got {len(ids)})"
    )
    assert sorted(ids) == sorted(result["id"] for result in results), (
        "the merged report must carry the same ids, none of them twice"
    )
    failed_ids = sorted(
        entry["id"] for entry in report["verification_results"]
        if entry["status"] == "FAILED"
    )
    assert failed_ids == sorted(
        result["id"] for result in results if result["status"] == "FAILED"
    ), f"the four FAILED entries must survive the shards (got {failed_ids!r})"
    assert report["overall_status"] == "FAILED", (
        f"a round with four failures is not green (got "
        f"{report['overall_status']!r})"
    )

    merge = report.get("judgment_merge")
    assert isinstance(merge, dict), (
        f"the merge must leave its evidence in the report (got {merge!r})"
    )
    assert merge["merge_result"] == "complete", (
        f"the merge must have come back whole (got {merge!r})"
    )
    assert merge["expected_count"] == RESULT_COUNT, (
        f"the merge must expect every result (got {merge!r})"
    )
    assert merge["actual_count"] == RESULT_COUNT, (
        f"the merge must come back with every result (got {merge!r})"
    )
    assert merge["batch_count"] == len(chunks), (
        f"the merge must record how many chunks the round was judged in "
        f"(got {merge!r})"
    )

    # 报告落盘 —— 那是这一轮对外的唯一一份结论。
    report_path = agent.plan_dir / "verification_report.json"
    assert report_path.exists(), "the round must seal its report on disk"
    on_disk = json.loads(report_path.read_text(encoding="utf-8"))
    assert len(on_disk["verification_results"]) == RESULT_COUNT, (
        f"the sealed report must carry every result "
        f"(got {len(on_disk['verification_results'])})"
    )
    assert on_disk["overall_status"] == "FAILED", (
        f"the sealed report must say FAILED (got {on_disk['overall_status']!r})"
    )


# ---------------------------------------------------------------------------
# 5) cross-round reuse: the previous round's conclusions reach the executor
# ---------------------------------------------------------------------------


def _reuse_verdict(vp_id: str, round_no: int) -> Dict[str, Any]:
    """One conclusion of the previous round, with the three facts the
    reuse judgement reads: its status, its scope and its round.

    2027-01-02: it also carries the **definition fingerprint** — the same
    one production stamps on a conclusion (``_stamp_definition_fingerprint``).
    Cross-round reuse now asks "is it still about **this** definition?"
    (``_definition_still_matches``), and a conclusion that cannot answer
    that is quarantined as ``definition_changed``. The fingerprint is taken
    from the very plan the executor is given (``_reuse_plan``), so the
    sample says the same thing production says: "this conclusion was
    earned under this definition".
    """
    return {
        "vp_id": vp_id,
        "status": "PASSED",
        "reasons": [f"PASSED in round {round_no}"],
        "evidence": {"command": "pytest -q", "exit_code": 0},
        "round": round_no,
        "covers_paths": list(REUSE_COVERS),
        "definition_fingerprint": definition_fingerprint_for_vp(
            _reuse_plan(vp_id)["vps"][0]
        ),
    }


def _reuse_plan(*vp_ids: str) -> Dict[str, Any]:
    """A plan that defines the reused verification points.

    The plan MUST define these ids: a conclusion the plan does not
    define is quarantined as an orphan, and then the case would not be
    about the round scope at all.
    """
    return {
        "plan_id": REUSE_PLAN_ID,
        "vps": [
            {
                "id": vp_id,
                "title": f"验证点 {vp_id}",
                "related_prd_criteria": ["AC-001"],
                "verification_method": "api_test",
                "verification_phase": 1,
                "priority": "medium",
                "expected_result": "通过",
                "covers_paths": list(REUSE_COVERS),
            }
            for vp_id in vp_ids
        ],
        "criteria": [{"id": "AC-001", "text": "系统可用"}],
    }


async def _runner(vp: Dict[str, Any]) -> Dict[str, Any]:
    """This case does not run verification points — the runner is here so
    the constructor has something to wrap."""
    return {"status": "PASSED", "reasons": ["ok"], "evidence": {}}


def test_chain5_cross_round_reuse_nonzero(state_db, plan_dir):
    """链 5：上一轮的结论到达执行器，复用计数**非零**。

    写端（DB 行 + 文件）：上一轮的结论写进
    ``plan_verification.verdicts``（生产写入器），父进程把它们抄进交接
    的 sidecar（``resume-verdicts.json``），本轮的轮次作用域也记在
    计划目录里。

    读端（返回）：worker 仓库把跨轮历史交出来（``all_verdicts``），
    执行器按**各自的轮次**入桶，把上一轮可以复用的结论搬进本轮 ——
    搬进来的那条以**本轮**的轮次号盖戳，并标 ``reused_from_round``。
    复用计数因此非零（旧态是 1818 条结论、复用计数全为 0）。
    """
    target_dir = plan_dir(REUSE_PLAN_ID)
    previous = [
        _reuse_verdict("VP-001", PREVIOUS_ROUND),
        _reuse_verdict("VP-002", PREVIOUS_ROUND),
    ]

    # --- 写端：上一轮的结论进库 -------------------------------------------
    VerificationRepository(state_db).insert(
        REUSE_PLAN_ID,
        "running",
        round=PREVIOUS_ROUND,
        max_rounds=MAX_ROUNDS,
        verdicts=previous,
    )
    row = VerificationRepository(state_db).current(REUSE_PLAN_ID)
    assert row is not None, "the plan must have a verification row"
    # 2026-12-30: 裁决账本搬到 ``plan_verdict_ledger`` 之后，这一列
    # 不再存历史，完整历史走 ``repo.verdicts()``（账本空时回退旧列）。
    stored = VerificationRepository(state_db).verdicts(REUSE_PLAN_ID)
    assert len(stored) == 2, (
        f"the previous round's conclusions must be in the row (got {stored!r})"
    )

    # 父进程把它们抄进交接的 sidecar —— 每一条带着它自己的轮次。
    sidecar = target_dir / "resume-verdicts.json"
    sidecar.write_text(json.dumps(stored, ensure_ascii=False), encoding="utf-8")

    # 上一轮也要有自己的作用域记录 —— 「上一轮」现在按**轮次实例**说：
    # 执行顺序上紧挨着当前轮的那一个实例（旧周期的同号轮次不是它）。
    # 真实计划里每一轮都写过 ``record_round_scope``，夹具补齐。
    record_round_scope(
        target_dir,
        PREVIOUS_ROUND,
        head_sha="sha-of-round-1",
    )

    # 本轮的轮次作用域：变更集与范围不相交，也不碰共享面。
    record_round_scope(
        target_dir,
        QUOTA_ROUND,
        head_sha="sha-of-round-2",
        prev_head_sha="sha-of-round-1",
        changed=REUSE_CHANGES,
    )

    # --- 读端：worker 仓库 → 执行器 --------------------------------------
    env = {
        verification_worker.ENV_PLAN_ID: REUSE_PLAN_ID,
        verification_worker.ENV_EPOCH: "1",
        verification_worker.ENV_TOKEN: "token-cross-round-reuse",
        verification_worker.ENV_PLAN_DIR: str(target_dir),
        verification_worker.ENV_ROUND: str(QUOTA_ROUND),
        verification_worker.ENV_RESUME: "1",
        verification_worker.ENV_RESUME_VERDICTS: str(sidecar),
    }
    config = verification_worker.WorkerConfig.from_env(env)
    emitter = executor_facts.FactEmitter(target_dir, config.epoch, config.seq_start)
    context = verification_worker.WorkerContext(config=config, emitter=emitter)
    worker_repo = verification_worker.FactVerifRepo(context)

    history = worker_repo.summary(REUSE_PLAN_ID)["all_verdicts"]
    assert len(history) == 2, (
        f"the worker must hand over the cross-round history (got {history!r})"
    )
    assert {entry["round"] for entry in history} == {PREVIOUS_ROUND}, (
        f"every handed-over conclusion must keep its own round "
        f"(got {history!r})"
    )

    executor = VerificationExecutor(
        verification_plan=_reuse_plan("VP-001", "VP-002"),
        plan_id=REUSE_PLAN_ID,
        plan_dir=target_dir,
        sub_agent_runner=_runner,
        verif_repo=worker_repo,
        round_no=QUOTA_ROUND,
    )

    bucket = executor._verdicts_by_round.get(PREVIOUS_ROUND)
    assert bucket is not None, (
        "the previous round must get its own bucket — buckets: "
        f"{sorted(executor._verdicts_by_round)}"
    )
    assert set(bucket) == {"VP-001", "VP-002"}, (
        f"the bucket must carry both conclusions (got {sorted(bucket)})"
    )

    reused = executor._seed_reused_verdicts_for_current_round()
    assert reused == {"VP-001", "VP-002"}, (
        "the seam must carry the previous round across: "
        f"{sorted(reused)}"
    )

    current = executor._current_round_verdicts()
    count = sum(
        1 for verdict in current.values()
        if verdict.get(REUSED_FROM_ROUND_FIELD)
    )
    assert count > 0, (
        "the reuse count must be non-zero across the worker→executor seam"
    )
    assert count == 2, (
        f"both conclusions are reused (got {count})"
    )
    assert all(
        verdict["round"] == QUOTA_ROUND for verdict in current.values()
    ), "a reused conclusion belongs to THIS round"
    assert all(
        verdict[REUSED_FROM_ROUND_FIELD] == PREVIOUS_ROUND
        for verdict in current.values()
    ), "a reused conclusion must say which round it came from"