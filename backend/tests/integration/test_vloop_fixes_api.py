"""API 契约、边界值与异常场景（vloop 修复计划 · 任务 19）。

背景（2026-12-20）
------------------
前三组接口（verification / execution / scheduler）此前只被「正常的一轮」
覆盖过。真正会撞上的三种形状没有钉住：

* **读不出来** —— 标记写坏了、配额的等待时间写成了负数；
* **写不进去** —— 计划被归档了、相位不许可这次启动；
* **拒绝时答什么** —— 错误体的形状是不是机器可判定的、里面有没有泄露。

本文档钉住的是**已经交付的行为**（前置任务 1、3、4、6、9、10、11、12、
16、17），不是新的行为：每个断言都能在对应的生产代码里指出它读的是哪
一条契约。

四个契约点
----------
``test_verification_start_round_contract``
    停放在配额上的那一轮被**就地续跑**（``round`` 不动、``resumed`` 为真），
    而不是被「已归还的轮次台账」（``released_rounds``）推到下一轮。台账是
    审计记录，不是续跑来源。

``test_wait_sec_boundary_matrix``
    ``wait_sec`` 的边界表：0 / 负 / 缺失 / 显式 null / 差一秒 / 恰好到 /
    大值 49530。三层都读同一个数：盘上的标记、硬窗口的判定、HTTP 面。

``test_scheduler_state_lists_queued_reconciled_plan``
    被关停中断的计划在对账之后回到 ``queued``，于是它在调度状态里看得见
    —— 它不是「停在 executing 的僵尸」，也不是「彻底停掉的计划」。

``test_api_error_matrix_contracts``
    错误矩阵：404 / 409 / 410 / 422 各自的形状；``covers_missing`` 的原因
    读得出来；损坏的任务 JSON 不把接口变成 500；错误体不泄露敏感信息。

另外三段边界表（同一批契约的另外三个量）：轮次 0 / 1 / 82、范围 0 / 1 / 82，
以及一条**钉死的已知缺口**（损坏的任务 JSON 仍把 ``progress`` 端点变成
500 —— 见 :func:`test_corrupt_tasks_json_progress_endpoint_is_pinned`）。

测试命令::

    cd backend && python3 -m pytest tests/integration/test_vloop_fixes_api.py -v
"""

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest
from fastapi.testclient import TestClient

# ``backend/`` 进 ``sys.path``，``import server`` 才成立 —— 与仓库里其它
# 测试文件同一套做法，从哪个目录起 pytest 都一样。
_BACKEND_DIR = Path(__file__).resolve().parents[2]
_REPO_ROOT = _BACKEND_DIR.parent
for _entry in (_BACKEND_DIR, _REPO_ROOT):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

import server  # noqa: E402
from plan_scheduler.capacity import CapacityLedger  # noqa: E402
from plan_scheduler.config import SchedulerConfig  # noqa: E402
from plan_scheduler.engine import PlanSchedulerEngine  # noqa: E402
from plan_scheduler.facts import PlanFactsReader  # noqa: E402
from plan_scheduler.store import SqliteSchedulerStore  # noqa: E402
from routes import execution as routes_execution  # noqa: E402
from routes import scheduler as routes_scheduler  # noqa: E402
from state_machine.db.connection import open as open_db  # noqa: E402
from state_machine.db.schema import migrate  # noqa: E402
from state_machine.repositories.execution_repository import (  # noqa: E402
    ExecutionRepository,
)
from state_machine.repositories.routing_repository import (  # noqa: E402
    RoutingRepository,
)
from state_machine.repositories.verification_repository import (  # noqa: E402
    VerificationRepository,
)

pytestmark = pytest.mark.integration


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


class _DormantThread:
    """一个永不真正启动的 ``threading.Thread`` 替身。

    启动接口会把这一轮交给后台线程；测试要的是**接口答了什么**，不是这一轮
    跑了什么。线程替身让那一轮留在原地，接口的答案才是可测的。
    """

    def __init__(self, *args, **kwargs):
        self._alive = False

    def start(self) -> None:
        return None

    def is_alive(self) -> bool:
        return self._alive


class _StubPopen:
    """一个假装启动成功的 ``subprocess.Popen`` 替身。"""

    def __init__(self, *args, **kwargs):
        self.pid = 99999
        self._stdout = iter([])
        self.returncode = 0

    def wait(self) -> int:
        return self.returncode

    def poll(self) -> int:
        return self.returncode


class _StaticConfigLoader:
    """一份永远不变的调度器配置快照。"""

    def __init__(self, **overrides: Any) -> None:
        self.config = SchedulerConfig(**overrides)

    def current(self) -> SchedulerConfig:
        return self.config


#: 标记里那个时刻。定死的，于是「恰好到」是可算的，不是「现在」。
MARKER_AT = "2026-12-20T10:00:00Z"

#: 那个时刻的秒数。
MARKER_EPOCH = datetime(2026, 12, 20, 10, 0, 0, tzinfo=timezone.utc).timestamp()

#: 一个显然不是秘密、但足以证明「错误体不泄露盘上的内容」的哨兵。
SECRET_SENTINEL = "sk-vloop-sentinel-do-not-leak"


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


@pytest.fixture()
def api_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[Dict[str, Any]]:
    """每个用例一份自己的计划树 + 状态库。

    隔离是硬要求：状态库是**跨进程**共享的东西（权威层自己按环境变量去
    开它），所以这里把 ``PDT_STATE_DB_PATH`` 一起指到用例自己的库上 ——
    只改 ``server._state_db_path`` 是不够的，那只是仓库层的一条缝。
    """
    plans_dir = tmp_path / "plans"
    plans_dir.mkdir()
    db_path = tmp_path / "state.db"
    conn = open_db(db_path)
    migrate(conn)

    monkeypatch.setenv("PDT_STATE_DB_PATH", str(db_path))
    monkeypatch.setattr(server, "PLANS_DIR", plans_dir)
    monkeypatch.setattr(server, "_state_db_path", lambda request=None: db_path)

    server._execution_state.clear()
    server._verification_legacy_state.clear()
    server._verification_state.clear()
    if hasattr(server, "_execution_locks"):
        server._execution_locks.clear()

    monkeypatch.setattr(server.threading, "Thread", _DormantThread)
    monkeypatch.setattr(server.subprocess, "Popen", _StubPopen)
    monkeypatch.setattr(
        "server._run_auto_verification_loop", lambda *args, **kwargs: None,
    )
    monkeypatch.setattr("server._lazy_check_execution", lambda plan_id: None)

    # 调度读模型有五秒的缓存；用例之间换引擎，缓存必须被丢掉。
    routes_scheduler.reset_scheduler_state_cache()

    yield {
        "plans_dir": plans_dir,
        "db_path": db_path,
        "conn": conn,
        "tmp_path": tmp_path,
    }

    routes_scheduler.reset_scheduler_state_cache()
    server._execution_state.clear()
    server._verification_legacy_state.clear()
    server._verification_state.clear()
    conn.close()


@pytest.fixture()
def client() -> Iterator[TestClient]:
    """一台对着真实应用说话的测试客户端。

    不进 ``with``：上下文管理器会起一个门户线程，而本文件的线程替身正是
    为了让后台轮次留在原地 —— 门户线程也被换成替身之后，这个上下文管理器
    退不出。请求本身不需要门户（ASGI 调用是就地跑的）。
    """
    yield TestClient(server.app)


# ---------------------------------------------------------------------------
# 造数据的助手
# ---------------------------------------------------------------------------


def _seed_plan_dir(
    plans_dir: Path,
    plan_id: str,
    *,
    phase: str = "executing",
    tasks: Optional[Dict[str, Any]] = None,
) -> Tuple[Path, Path]:
    """造一个最小的计划目录，返回（计划目录，项目目录）。

    ``tasks.json`` 在场 ⇒ 计划走**开发分支**（``plan_artifacts.detect``），
    于是启动接口不会去物化 worktree、也不会去调模型。
    """
    plan_dir = plans_dir / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    project_dir = plan_dir / "project"
    project_dir.mkdir(parents=True, exist_ok=True)

    (plan_dir / "tasks.json").write_text(
        json.dumps({"tasks": []} if tasks is None else tasks),
        encoding="utf-8",
    )
    (plan_dir / "interview.json").write_text(
        json.dumps({"requirement": "test", "dimensions": {"goals": "test"}}),
        encoding="utf-8",
    )
    (plan_dir / "prd.json").write_text(
        json.dumps({"prd": "test"}), encoding="utf-8",
    )
    (plan_dir / "plan_state.json").write_text(
        json.dumps({
            "plan_id": plan_id,
            "current_phase": phase,
            "completed_phases": [],
            "review_rounds": {"prd": 0, "arch": 0, "test": 0},
            "flags": {"arch_enabled": False, "test_enabled": False},
            "verification": {
                "status": "not_started",
                "round": 0,
                "max_rounds": 3,
                "stop_reason": None,
            },
        }),
        encoding="utf-8",
    )
    (plan_dir / "execution.json").write_text(
        json.dumps({"project_dir": str(project_dir)}), encoding="utf-8",
    )
    return plan_dir, project_dir


def _seed_routing(conn: sqlite3.Connection, plan_id: str, phase: str) -> None:
    """写一条路由行：相位写什么就是什么。"""
    RoutingRepository(conn).insert(plan_id, phase)


def _seed_execution(
    conn: sqlite3.Connection,
    plan_id: str,
    *,
    project_dir: Optional[str] = None,
    exec_status: str = "not_started",
    exec_pid: Optional[int] = None,
    started_at: Optional[str] = None,
    stop_reason: Optional[str] = None,
) -> None:
    """写一条执行行。"""
    fields: Dict[str, Any] = {}
    if project_dir is not None:
        fields["project_dir"] = project_dir
    if exec_pid is not None:
        fields["exec_pid"] = exec_pid
    if started_at is not None:
        fields["started_at"] = started_at
    if stop_reason is not None:
        fields["stop_reason"] = stop_reason
    ExecutionRepository(conn).insert(
        plan_id=plan_id, exec_status=exec_status, **fields
    )


def _seed_verification(
    conn: sqlite3.Connection,
    plan_id: str,
    *,
    status: str = "not_started",
    round_no: int = 0,
    max_rounds: int = 3,
    executor_state: Optional[Dict[str, Any]] = None,
    execution_results: Optional[List[Any]] = None,
    verdicts: Optional[List[Any]] = None,
) -> None:
    """写一条验证行。"""
    fields: Dict[str, Any] = {
        "round": round_no,
        "max_rounds": max_rounds,
    }
    if executor_state is not None:
        fields["executor_state"] = executor_state
    if execution_results is not None:
        fields["execution_results"] = execution_results
    if verdicts is not None:
        fields["verdicts"] = verdicts
    VerificationRepository(conn).insert(plan_id, status, **fields)


def _verification_row(db_path: Path, plan_id: str) -> Dict[str, Any]:
    """库里那条验证行 —— 判决写在哪一行，答案就在哪一行。"""
    conn = open_db(db_path)
    try:
        return VerificationRepository(conn).current(plan_id) or {}
    finally:
        conn.close()


def _routing_phase(db_path: Path, plan_id: str) -> str:
    """库里那条路由行的相位。"""
    conn = open_db(db_path)
    try:
        row = RoutingRepository(conn).current(plan_id) or {}
        return str(row.get("current_phase") or "")
    finally:
        conn.close()


def _quota_marker(
    *,
    wait_sec: Any = None,
    present: bool = True,
    providers: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """一份配额停放标记。

    ``present=False`` 就是「标记里没有 ``wait_sec`` 这个键」—— 与「键在、
    值是 null」是两种形状，读侧必须分开认。
    """
    detail: Dict[str, Any] = {
        "providers": list(providers or ["deepseek"]),
        "needs_manual_topup": False,
        "waited_sec": 30.0,
        "at": MARKER_AT,
    }
    if present:
        detail["wait_sec"] = wait_sec
    return {"tasks": [], "stop_reason": "waiting_for_quota",
            "reason_detail": detail}


# ---------------------------------------------------------------------------
# 1. 启动轮次的契约
# ---------------------------------------------------------------------------


def test_verification_start_round_contract(
    api_env: Dict[str, Any], client: TestClient
) -> None:
    """停放在配额上的那一轮被就地续跑 —— 台账不推进轮次。

    形状（缺陷 1 的现场）：验证行停在 ``waiting_for_quota`` 的**第 1 轮**，
    而 ``executor_state["released_rounds"]`` 里留着一条**第 2 轮**的归还
    记录。归还记录是审计（「这个号被还回去了」），不是续跑来源。

    读数取自接口的应答体：``round`` 与 ``resumed``。``max_rounds=1`` 是
    这条断言的**判别器** —— 停在第 1 轮时 1 不越界（接口答 200），
    被台账推到第 2 轮时 2 越界（接口答 409 ``max_rounds_exceeded``）。

    ``execution_results`` 的 0 / 1 / 82 三档一起跑：那一轮已经收下的执行
    结果有多少，不许改变「这一轮是第几轮」。
    """
    plans_dir = api_env["plans_dir"]
    conn = api_env["conn"]
    db_path = api_env["db_path"]

    for count in (0, 1, 82):
        plan_id = f"20261220-vloop-round-{count}"
        plan_dir, project_dir = _seed_plan_dir(
            plans_dir, plan_id, phase="waiting_for_quota",
        )
        _seed_routing(conn, plan_id, "waiting_for_quota")
        _seed_execution(conn, plan_id, project_dir=str(project_dir))
        _seed_verification(
            conn,
            plan_id,
            status="waiting_for_quota",
            round_no=1,
            max_rounds=3,
            executor_state={
                "released_rounds": [
                    {
                        "round": 2,
                        "reason": "preflight_refused",
                        "released_at": "2026-12-20T09:00:00Z",
                    },
                ],
            },
            execution_results=[{"vp_id": f"VP-{i}"} for i in range(count)],
        )

        response = client.post(
            f"/api/verification/{plan_id}/start", json={"max_rounds": 1},
        )

        assert response.status_code == 200, (
            f"停在第 1 轮的停放计划必须被就地续跑（execution_results="
            f"{count} 时答了 {response.status_code}：{response.text}）"
        )
        body = response.json()
        assert body["round"] == 1, (
            "轮次必须停在原地 —— 归还台账是审计记录，不是续跑来源"
            f"（execution_results={count} 时答了 round={body.get('round')!r}）"
        )
        assert body["resumed"] is True, (
            "续跑必须被应答体说成续跑"
            f"（execution_results={count} 时答了 resumed="
            f"{body.get('resumed')!r}）"
        )

        row = _verification_row(db_path, plan_id)
        assert int(row.get("round") or 0) == 1, (
            "判决写在哪一行，轮次就在哪一行 —— 库里那一行必须还是第 1 轮"
            f"（读到了 round={row.get('round')!r}）"
        )
        assert row.get("execution_results") is not None, (
            "已经收下的执行结果不许被这一轮清空"
        )
        assert len(row.get("execution_results") or []) == count, (
            f"执行结果的数量必须原样保留（读到了 "
            f"{len(row.get('execution_results') or [])} 条）"
        )


# ---------------------------------------------------------------------------
# 2. wait_sec 的边界表
# ---------------------------------------------------------------------------


#: 边界表。每一行是（用例名，盘上的 ``wait_sec``，键在不在，归一后的等待）。
#:
#: ``None`` 有两种意思，所以分成两行：``missing``（键不在）与
#: ``explicit_null``（键在、值是 null）。读侧必须把这两者分开认 ——
#: 「键不在」是「没人记过等待」，「值是 null」是「记了，但是记了个空的」。
#: 归一之后两者都是「零秒的等待」，但**键在不在**是两回事：读侧不许凭空
#: 造一个 ``wait_sec`` 出来。
_WAIT_SEC_CASES: List[Tuple[str, Any, bool, float]] = [
    ("zero", 0, True, 0.0),
    ("negative", -1, True, 0.0),
    ("missing", None, False, 0.0),
    ("explicit_null", None, True, 0.0),
    ("one_second", 1.0, True, 1.0),
    ("incident", 49530.0, True, 49530.0),
]


@pytest.mark.parametrize(
    "case_name,raw_wait,key_present,expected_wait",
    _WAIT_SEC_CASES,
    ids=[case[0] for case in _WAIT_SEC_CASES],
)
def test_wait_sec_boundary_matrix(
    api_env: Dict[str, Any],
    client: TestClient,
    case_name: str,
    raw_wait: Any,
    key_present: bool,
    expected_wait: float,
) -> None:
    """``wait_sec`` 的边界表：三层读的是同一个数。

    三层：

    1. **盘上的标记** —— ``_quota_wait_detail`` 把它归一成「一个数」；
       键不在时**键就不在**（读侧不许凭空造一个 ``wait_sec=0``）。
    2. **硬窗口** —— ``quota_resume`` 拿这个数当**地板**：窗口没到不许复活。
       边界属于截止时刻：恰好到的那一刻窗口就算走完。
    3. **HTTP 面** —— 读这两个端点不许 5xx。

    「差一秒 / 恰好到」是这一行最要紧的两格：它们区分「按秒取整」与
    「按秒比较」。一个把 1.0 秒的等待读成 0 秒的读侧，会在这一格露馅。
    """
    import quota_resume
    from routes.execution import _quota_wait_detail

    plans_dir = api_env["plans_dir"]
    conn = api_env["conn"]

    plan_id = f"20261220-vloop-wait-{case_name}"
    plan_dir, project_dir = _seed_plan_dir(plans_dir, plan_id)
    (plan_dir / "tasks.json").write_text(
        json.dumps(_quota_marker(wait_sec=raw_wait, present=key_present)),
        encoding="utf-8",
    )
    _seed_routing(conn, plan_id, "executing")
    _seed_execution(
        conn,
        plan_id,
        project_dir=str(project_dir),
        exec_status="waiting_for_quota",
        stop_reason="waiting_for_quota",
    )

    # --- 1. 盘上的标记 -------------------------------------------------
    detail = _quota_wait_detail(plan_dir / "tasks.json")
    assert detail is not None, "一份可读的标记必须被读出来"
    assert detail["providers"] == ["deepseek"], detail
    assert detail["needs_manual_topup"] is False, detail
    assert detail["waited_sec"] == 30.0, detail
    assert detail["at"] == MARKER_AT, detail
    assert ("wait_sec" in detail) is key_present, (
        "键在不在必须原样读出来 —— 没人记过等待与记了个空的等待是两种形状"
        f"（读到了 {detail!r}）"
    )
    if key_present:
        assert detail["wait_sec"] == float(expected_wait), (
            f"等待必须被归一成非负的秒数（读到了 {detail['wait_sec']!r}）"
        )

    # --- 2. 硬窗口 -----------------------------------------------------
    wait_sec, parked_at = quota_resume._park_metadata(plan_id)
    assert wait_sec == float(expected_wait), (
        f"从盘上读回来的等待必须与归一后的数一致（读到了 {wait_sec!r}）"
    )
    assert parked_at == MARKER_EPOCH, (
        f"标记自己记下的时刻必须被读回来（读到了 {parked_at!r}）"
    )

    parked = quota_resume.ParkedPlan(
        plan_id=plan_id,
        kind="execution",
        round=1,
        reason=quota_resume.UNREADABLE_REASON,
        wait_sec=wait_sec,
        parked_at=parked_at,
    )
    window = quota_resume._wait_window_elapsed
    if expected_wait <= 0.0:
        # 没有窗口：计划随时可以复活。
        assert window(parked, MARKER_EPOCH) is True, (
            "没有等待的计划不携带窗口 —— 随时可以复活"
        )
    else:
        assert window(parked, MARKER_EPOCH + expected_wait - 0.001) is False, (
            "差一秒时窗口还没走完 —— 等待是硬地板，不是提示"
        )
        assert window(parked, MARKER_EPOCH + expected_wait) is True, (
            "恰好到的那一刻窗口走完 —— 边界属于截止时刻"
        )
        assert window(parked, MARKER_EPOCH) is False, (
            "刚停下的那一刻窗口当然没走完"
        )

    # --- 3. HTTP 面 ----------------------------------------------------
    status = client.get(f"/api/execution/{plan_id}/status")
    assert status.status_code < 500, (
        f"读端点不许 5xx（答了 {status.status_code}：{status.text}）"
    )
    assert status.json().get("stop_reason") == "waiting_for_quota", (
        "停放的理由必须读得出来 —— 操作者要能分清「在等配额」与「跑完了」"
        f"（读到了 {status.json().get('stop_reason')!r}）"
    )
    progress = client.get(f"/api/execution/{plan_id}/progress")
    assert progress.status_code < 500, (
        f"读端点不许 5xx（答了 {progress.status_code}：{progress.text}）"
    )


# ---------------------------------------------------------------------------
# 3. 调度状态里看得见被对账的计划
# ---------------------------------------------------------------------------


def test_scheduler_state_lists_queued_reconciled_plan(
    api_env: Dict[str, Any], client: TestClient
) -> None:
    """关停中断的计划被对账成 ``queued`` 之后，调度状态里看得见它。

    现场：一条执行行还写着 ``running``，但那个 pid 早没了；同时盘上留着
    一份 ``server_shutdown`` 的停放检查点 —— 证据说明**服务器**在这轮底下
    走了，工作是**被打断**的，不是做砸了。

    对账的答案有两个，两个都要对：

    * 相位回到 ``queued``（调度器收件箱的相位）；
    * 行说 ``stopped`` / ``server_shutdown``（这一轮没有失败）。

    然后这条计划必须出现在 ``GET /api/scheduler/state`` 的队列里，且**不在**
    ``running`` 里 —— 「看不见」和「还在跑」是两种不同的错。

    读模型是由**真的**调度引擎算出来的（真的库、真的事实读取器、真的容量
    台账），不是手喂的字典：手喂的字典只能证明这份测试自己写对了。
    """
    import pause_state

    plans_dir = api_env["plans_dir"]
    conn = api_env["conn"]
    db_path = api_env["db_path"]

    plan_id = "20261220-vloop-shutdown-parked"
    plan_dir, project_dir = _seed_plan_dir(plans_dir, plan_id, phase="executing")
    _seed_routing(conn, plan_id, "executing")
    _seed_execution(
        conn,
        plan_id,
        project_dir=str(project_dir),
        exec_status="running",
        exec_pid=999999,  # 早没了的那个 pid
        started_at="2026-12-20T09:00:00Z",
    )
    pause_state.write_pause_checkpoint(
        plan_dir,
        kind="execution",
        reason="server_shutdown",
        project_dir=str(project_dir),
    )

    # --- 对账 -----------------------------------------------------------
    routes_execution._recover_execution_states(plans_dir)

    assert _routing_phase(db_path, plan_id) == "queued", (
        "被关停中断的计划必须回到调度器的收件箱相位"
        f"（读到了 {_routing_phase(db_path, plan_id)!r}）"
    )
    exec_row = ExecutionRepository(conn).summary(plan_id) or {}
    assert exec_row.get("exec_status") == "stopped", exec_row
    assert exec_row.get("stop_reason") == "server_shutdown", exec_row

    # --- 真的引擎 + 真的读模型 -------------------------------------------
    store = SqliteSchedulerStore()
    facts = PlanFactsReader(conn, plans_dir)
    ledger = CapacityLedger(store, facts, conn=conn)
    engine = PlanSchedulerEngine(
        config_loader=_StaticConfigLoader(),
        store=store,
        facts=facts,
        ledger=ledger,
        commands=object(),
        sink=object(),
        conn=conn,
        plans_dir=plans_dir,
    )
    server.app.state.scheduler_engine = engine
    routes_scheduler.reset_scheduler_state_cache()
    try:
        response = client.get("/api/scheduler/state")
    finally:
        server.app.state.scheduler_engine = None
        routes_scheduler.reset_scheduler_state_cache()

    assert response.status_code == 200, (
        f"调度状态必须答 200（答了 {response.status_code}：{response.text}）"
    )
    document = response.json()

    queued_ids = [
        str(row.get("plan_id") or "") for row in document.get("queue", [])
    ]
    assert plan_id in queued_ids, (
        "被对账成 queued 的计划必须在队列里看得见"
        f"（队列是 {queued_ids!r}）"
    )

    running_ids = [
        str(row.get("plan_id") or "") for row in document.get("running", [])
    ]
    assert plan_id not in running_ids, (
        "被对账的计划不在跑 —— 它在队列里，不在 running 里"
        f"（running 是 {running_ids!r}）"
    )

    # 事实读取器也要看得见它 —— 读模型是从事实推出来的。
    fact_ids = [
        str(row.get("plan_id") or "")
        for row in (facts.queued_plans() or [])
    ]
    assert plan_id in fact_ids, (
        f"事实读取器必须把这条计划算成在等（事实是 {fact_ids!r}）"
    )


# ---------------------------------------------------------------------------
# 4. 错误矩阵
# ---------------------------------------------------------------------------


@pytest.mark.api_error_matrix
def test_api_error_matrix_contracts(
    api_env: Dict[str, Any], client: TestClient
) -> None:
    """错误矩阵：每一格的形状、每一格的理由、每一格都不泄露。

    格子：

    * **404** —— 不存在的计划；
    * **409** —— 相位不许可这次启动（``STATE_NOT_ALLOWED`` 信封）；
    * **410** —— 归档计划的写；
    * **422** —— 词表之外的参数。

    另外三件事：

    * ``covers_missing`` 这个原因**读得出来**（缺范围与「范围不相交」是
      两件事，读侧不许把它们合成一件）；
    * 损坏的任务 JSON 让配额标记读不出来，但**不许**把接口变成 500；
    * 错误体里**不许**出现盘上的敏感内容。
    """
    from routes.execution import _quota_wait_detail

    plans_dir = api_env["plans_dir"]
    conn = api_env["conn"]

    error_bodies: List[str] = []

    # --- 404：计划不存在 ------------------------------------------------
    missing = "vloop-no-such-plan"
    status = client.get(f"/api/verification/{missing}/status")
    assert status.status_code == 404, (
        f"不存在的计划必须答 404（答了 {status.status_code}）"
    )
    body = status.json()
    assert body.get("error") == "Plan not found", body
    error_bodies.append(status.text)

    start_missing = client.post(f"/api/verification/{missing}/start", json={})
    assert start_missing.status_code == 404, (
        f"对不存在的计划启动必须答 404（答了 {start_missing.status_code}）"
    )
    error_bodies.append(start_missing.text)

    # --- 409：相位不许可 ------------------------------------------------
    refused_id = "vloop-refused-plan"
    refused_dir, refused_project = _seed_plan_dir(plans_dir, refused_id)
    _seed_routing(conn, refused_id, "interview")
    _seed_execution(conn, refused_id, project_dir=str(refused_project))
    _seed_verification(conn, refused_id, status="not_started")

    refused = client.post(f"/api/verification/{refused_id}/start", json={})
    assert refused.status_code == 409, (
        f"相位不许可的启动必须答 409（答了 {refused.status_code}："
        f"{refused.text}）"
    )
    envelope = refused.json()
    assert set(envelope) == {"error"}, envelope
    error = envelope["error"]
    assert set(error) == {"code", "current_phase", "version"}, error
    assert error["code"] == "STATE_NOT_ALLOWED", error
    assert error["current_phase"] == "interview", error
    error_bodies.append(refused.text)

    # --- 410：归档计划的写 ----------------------------------------------
    archived_id = "20260701-vloop-archived-plan"
    archived_dir, archived_project = _seed_plan_dir(plans_dir, archived_id)
    _seed_routing(conn, archived_id, "executing")
    _seed_execution(conn, archived_id, project_dir=str(archived_project))

    archived = client.post(f"/api/verification/{archived_id}/start", json={})
    assert archived.status_code == 410, (
        f"归档计划的写必须答 410（答了 {archived.status_code}：{archived.text}）"
    )
    assert archived.json() == {"error": "archived"}, archived.json()
    error_bodies.append(archived.text)

    # --- 422：词表之外 --------------------------------------------------
    bad_kind = client.get("/api/scheduler/state?kind=bogus")
    assert bad_kind.status_code == 422, (
        f"词表之外的 kind 必须答 422（答了 {bad_kind.status_code}）"
    )
    error_bodies.append(bad_kind.text)

    bad_body = client.post(
        f"/api/verification/{refused_id}/start", json={"max_rounds": "abc"},
    )
    assert bad_body.status_code == 422, (
        f"类型不对的请求体必须答 422（答了 {bad_body.status_code}："
        f"{bad_body.text}）"
    )
    error_bodies.append(bad_body.text)

    # --- covers_missing 的原因读得出来 ----------------------------------
    covers_reason = _covers_missing_reason(api_env)
    assert covers_reason == "covers_missing", (
        "缺范围这件事必须有一个读得出来的原因"
        f"（读到了 {covers_reason!r}）"
    )

    # --- 损坏的任务 JSON：读不出来，但不许 500 --------------------------
    corrupt_id = "20261220-vloop-corrupt-tasks"
    corrupt_dir, corrupt_project = _seed_plan_dir(plans_dir, corrupt_id)
    (corrupt_dir / "tasks.json").write_text(
        "{not json at all", encoding="utf-8",
    )
    _seed_routing(conn, corrupt_id, "executing")
    _seed_execution(conn, corrupt_id, project_dir=str(corrupt_project))
    _seed_verification(conn, corrupt_id, status="not_started")

    assert _quota_wait_detail(corrupt_dir / "tasks.json") is None, (
        "读不出来的任务 JSON 不是一个配额标记"
    )
    corrupt_status = client.get(f"/api/execution/{corrupt_id}/status")
    assert corrupt_status.status_code < 500, (
        f"损坏的任务 JSON 不许把读端点变成 500（答了 "
        f"{corrupt_status.status_code}：{corrupt_status.text}）"
    )
    corrupt_verification = client.get(f"/api/verification/{corrupt_id}/status")
    assert corrupt_verification.status_code < 500, (
        f"损坏的任务 JSON 不许把读端点变成 500（答了 "
        f"{corrupt_verification.status_code}：{corrupt_verification.text}）"
    )

    # --- 错误体不许泄露盘上的内容 --------------------------------------
    sentinel_plan_id = "20261220-vloop-sentinel-plan"
    sentinel_dir, sentinel_project = _seed_plan_dir(plans_dir, sentinel_plan_id)
    (sentinel_dir / "tasks.json").write_text(
        json.dumps({
            "tasks": [],
            "stop_reason": "waiting_for_quota",
            "reason_detail": {
                "providers": ["deepseek"],
                "waited_sec": 1.0,
                "at": MARKER_AT,
                "api_key": SECRET_SENTINEL,
            },
        }),
        encoding="utf-8",
    )
    _seed_routing(conn, sentinel_plan_id, "executing")
    _seed_execution(conn, sentinel_plan_id, project_dir=str(sentinel_project))
    sentinel_detail = _quota_wait_detail(sentinel_dir / "tasks.json")
    assert sentinel_detail is not None
    assert SECRET_SENTINEL not in json.dumps(sentinel_detail), (
        "归一后的标记只带白名单字段 —— 盘上的敏感内容不许被读出来"
    )
    sentinel_status = client.get(f"/api/execution/{sentinel_plan_id}/status")
    assert SECRET_SENTINEL not in sentinel_status.text, (
        "错误体不许泄露盘上的敏感内容"
    )
    error_bodies.append(sentinel_status.text)

    for body_text in error_bodies:
        assert SECRET_SENTINEL not in body_text, body_text
        assert "sk-" not in body_text.replace(SECRET_SENTINEL, ""), body_text


def _covers_missing_reason(api_env: Dict[str, Any]) -> Optional[str]:
    """一份缺范围的计划，它「为什么没复用」的理由。

    读的是**生产模块**的读侧：``covers_missing_reason`` 答「为什么」，
    ``may_reuse`` 答「能不能」。两者必须能分开 —— 缺范围与「范围与变更集
    不相交」在布尔读侧长得一模一样，于是「计划缺范围」这件**计划缺陷**
    被降级成了「每轮重跑」。
    """
    from verification_round_scope import covers_missing_reason, may_reuse

    changed = ("backend/verification/worker.py",)
    assert may_reuse("PASSED", [], changed, False) is False
    return covers_missing_reason("PASSED", [], changed, False)


# ---------------------------------------------------------------------------
# 5. 轮次的边界：0 / 1 / 82
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "round_no,expected_code,expected_round,expected_resumed",
    [
        (0, 200, 1, False),
        (1, 200, 1, True),
        (82, 409, None, None),
    ],
)
def test_verification_round_boundary_matrix(
    api_env: Dict[str, Any],
    client: TestClient,
    round_no: int,
    expected_code: int,
    expected_round: Optional[int],
    expected_resumed: Optional[bool],
) -> None:
    """轮次 0 / 1 / 82 各自答什么。

    三个格子是三种**不同**的形状，不是同一个数的大小变化：

    * **0** —— 还没跑过。启动开的是**第 1 轮**，``resumed`` 为假；
    * **1** —— 停在配额上的那一轮。**就地续跑**（轮次不动、``resumed``
      为真），不是推到第 2 轮；
    * **82** —— 轮次已经远超计划的预算（``max_rounds=3``）。这时启动必须
      答 409 ``max_rounds_exceeded``，而不是悄悄再开一轮。

    82 这个数是现场规模：一次真实事故里轮次计数器走到了两位数，接口必须
    在那个量级上给出**结构化**的拒绝，而不是 500 或一个空应答。
    """
    plans_dir = api_env["plans_dir"]
    conn = api_env["conn"]
    db_path = api_env["db_path"]

    plan_id = f"20261220-vloop-round-boundary-{round_no}"
    plan_dir, project_dir = _seed_plan_dir(plans_dir, plan_id)
    _seed_routing(conn, plan_id, "waiting_for_quota")
    _seed_execution(conn, plan_id, project_dir=str(project_dir))
    _seed_verification(
        conn,
        plan_id,
        status="waiting_for_quota",
        round_no=round_no,
        max_rounds=3,
    )

    response = client.post(f"/api/verification/{plan_id}/start", json={})
    assert response.status_code == expected_code, (
        f"轮次 {round_no} 必须答 {expected_code}（答了 "
        f"{response.status_code}：{response.text}）"
    )

    if expected_code == 409:
        assert response.json().get("error") == "max_rounds_exceeded", (
            f"越界必须是机器可判定的拒绝（读到了 {response.json()}）"
        )
        # 拒绝**不许**动轮次。
        assert _verification_row(db_path, plan_id).get("round") == round_no, (
            "被拒绝的启动不许推进轮次"
        )
        return

    body = response.json()
    assert body.get("round") == expected_round, body
    assert body.get("resumed") is expected_resumed, body


# ---------------------------------------------------------------------------
# 6. 范围的条数：0 / 1 / 82
# ---------------------------------------------------------------------------


#: 机器计划里的验证点总数。82 = 现场规模。
_TOTAL_VPS = 82

#: 变更集 —— 与下面那条范围**不相交**（这样「缺范围」与「范围够不着」是
#: 两件能分开的事）。
_CHANGED = ("backend/verification/worker.py",)

#: 一条**够得着**的范围：它不与变更集相交。
_COVERS = ["backend/api/"]


@pytest.mark.parametrize("covers_count", [0, 1, 82])
def test_covers_paths_count_matrix(
    api_env: Dict[str, Any], client: TestClient, covers_count: int
) -> None:
    """机器计划里带范围的验证点有 0 / 1 / 82 条时，接口读得出来。

    范围（``covers_paths``）是复用判据的输入：一条验证点没有范围，它每轮
    都要重跑。所以两件事必须**看得见**：

    1. **HTTP 面** —— ``GET /api/verification/{id}/status`` 的
       ``verification_points`` 与盘上的一致：带范围的带着，没带的**不带
       这个键**（不补默认值 —— 读侧要能分开「声明了空范围」与「没声明」）；
    2. **判据面** —— 带范围的验证点「不缺范围」，而且**可复用**；没带的
       一律不可复用，且理由是 ``covers_missing``。

    判别器在第 2 条上：如果范围与变更集**相交**，那它不可复用的理由就
    不是「缺范围」——所以这里让范围与变更集不相交，于是「可复用 / 不可
    复用」这一位的差别只可能来自「有没有声明范围」。
    """
    from verification_round_scope import covers_missing_reason, may_reuse

    plans_dir = api_env["plans_dir"]
    conn = api_env["conn"]

    plan_id = f"20261220-vloop-covers-{covers_count}"
    plan_dir, project_dir = _seed_plan_dir(plans_dir, plan_id)

    points: List[Dict[str, Any]] = []
    for index in range(_TOTAL_VPS):
        point: Dict[str, Any] = {
            "id": f"VP-{index:03d}",
            "title": f"验证点 {index}",
            "verification_method": "api_test",
            "expected_result": "通过",
            "related_prd_criteria": ["AC-001"],
        }
        if index < covers_count:
            point["covers_paths"] = list(_COVERS)
        points.append(point)

    (plan_dir / "verification_plan.json").write_text(
        json.dumps({"verification_points": points}, ensure_ascii=False),
        encoding="utf-8",
    )
    _seed_routing(conn, plan_id, "executing")
    _seed_execution(conn, plan_id, project_dir=str(project_dir))
    _seed_verification(conn, plan_id, status="not_started")

    response = client.get(f"/api/verification/{plan_id}/status")
    assert response.status_code == 200, (
        f"读状态必须答 200（答了 {response.status_code}：{response.text}）"
    )
    published = response.json().get("verification_points")
    assert isinstance(published, list), published
    assert len(published) == _TOTAL_VPS, (
        f"接口必须把 { _TOTAL_VPS } 条验证点都读出来（读到了 {len(published)}）"
    )

    with_covers = 0
    for point in published:
        assert point.get("id", "").startswith("VP-"), point
        declared = point.get("covers_paths")
        if declared is None:
            # 没声明范围的验证点：键**不在**（不是空列表）。
            assert "covers_paths" not in point, point
            assert covers_missing_reason("PASSED", [], _CHANGED, False) == (
                "covers_missing"
            ), "缺范围的理由必须读得出来"
            assert may_reuse("PASSED", [], _CHANGED, False) is False
            continue
        with_covers += 1
        assert declared == list(_COVERS), point
        assert covers_missing_reason("PASSED", declared, _CHANGED, False) is None, (
            "声明了范围的验证点不该被说成缺范围"
        )
        assert may_reuse("PASSED", declared, _CHANGED, False) is True, (
            "范围与变更集不相交时，这条验证点必须可复用"
        )

    assert with_covers == covers_count, (
        f"接口必须让「有几条带着范围」看得见（读到了 {with_covers}，"
        f"盘上是 {covers_count}）"
    )


# ---------------------------------------------------------------------------
# 7. 已知缺口：损坏的任务 JSON 仍把 progress 端点变成 500
# ---------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason=(
        "已知缺口（2026-12-21）：GET /api/execution/{id}/progress 读坏掉的 "
        "tasks.json 时仍答 500 —— routes/execution.py 抛 "
        "HTTPException(500, 'Failed to read tasks.json: ...')。本任务只许写 "
        "测试文件，所以这里把它钉成一条**严格**期望失败：生产侧修好之后，"
        "这一格会变成 XPASS(strict) → 失败，提醒把断言升级成「不许 5xx」。"
    ),
)
def test_corrupt_tasks_json_progress_endpoint_is_pinned(
    api_env: Dict[str, Any], client: TestClient
) -> None:
    """钉住这条缺口：损坏的任务 JSON 不许把 ``progress`` 端点变成 500。

    与 :func:`test_api_error_matrix_contracts` 里的那一格是同一件事的
    两半：那里断言 ``status`` 端点不 5xx（它确实不），这里断言
    ``progress`` 端点也**不许** 5xx —— 而它现在会。
    """
    plans_dir = api_env["plans_dir"]
    conn = api_env["conn"]

    plan_id = "20261220-vloop-corrupt-progress"
    plan_dir, project_dir = _seed_plan_dir(plans_dir, plan_id)
    (plan_dir / "tasks.json").write_text("{not json at all", encoding="utf-8")
    _seed_routing(conn, plan_id, "executing")
    _seed_execution(conn, plan_id, project_dir=str(project_dir))
    _seed_verification(conn, plan_id, status="not_started")

    progress = client.get(f"/api/execution/{plan_id}/progress")
    assert progress.status_code < 500, (
        f"损坏的任务 JSON 不许把 progress 端点变成 500（答了 "
        f"{progress.status_code}：{progress.text}）"
    )

