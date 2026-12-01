"""``POST .../start`` refuses with a machine-decidable reason code.

The acceptance criterion
------------------------
A start request refused because the plan's **phase** does not allow
entering that stage must say so — and it must say so *even when an
executor is running*.  The old order asked the ledger first, so the
"the phase forbids it AND somebody is running" cell answered
``already_running`` and the caller could not tell a busy plan from a
forbidden one.  Two different facts, two different codes.

What is pinned here
-------------------
* the refusal carries a code from a **closed** enum, in ONE envelope
  shape — ``{"error": {"code", "current_phase", "version"}}`` — and the
  code matches ``^[A-Z_]+$`` so a caller can branch on it without
  parsing prose;
* ``STATE_NOT_ALLOWED`` wins over ``EXECUTOR_RUNNING``: the phase is
  the first question, the executor the second;
* a refusal moves neither the phase nor the version, and spawns
  nothing;
* the execution start and the verification start speak the same
  envelope.

The executor is real here: a real child process, recorded in the
plan's ledger while it is alive.  The ledger is what the start asks
"is somebody already running this plan?", so a double would have made
the question disappear instead of answering it.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi.testclient import TestClient

import process_identity
import process_ledger as ledger
import server
from pause_state import write_pause_checkpoint
from state_machine.db.connection import open as open_db
from state_machine.db.schema import migrate
from state_machine.repositories.execution_repository import ExecutionRepository
from state_machine.repositories.routing_repository import RoutingRepository
from verification_loop import _verification_round_lock_path


PLAN_ID = "20261113-start-rejection-semantics"

#: A reason code is machine-decidable: uppercase, underscores, nothing
#: else.  A code that could carry prose would be a sentence, and a
#: sentence is not a contract.
CODE_PATTERN = re.compile(r"^[A-Z_]+$")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _spawn_child():
    """A real, detached child process — one process of this plan."""
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(300)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _cleanup(*procs):
    """Kill and reap every child the test started."""
    for proc in procs:
        if proc is None:
            continue
        try:
            if proc.poll() is None:
                proc.kill()
        except Exception:  # noqa: BLE001 — cleanup must not fail the test
            pass
        try:
            proc.wait(timeout=10)
        except Exception:  # noqa: BLE001
            pass


def _stable_identity(pid, tries=40, delay=0.05):
    """Probe ``pid`` until two consecutive readings agree.

    On macOS the framework launcher rewrites ``argv[0]`` shortly after
    the exec, so a reading taken the instant a process is spawned can
    spell the command line differently from a reading taken a moment
    later.
    """
    previous = None
    for _ in range(tries):
        ident = process_identity.probe(pid)
        if ident is not None:
            if previous is not None and ident.cmdline == previous.cmdline:
                return ident
            previous = ident
        time.sleep(delay)
    return previous


def _record_in_ledger(plan_dir: Path, proc, *, role: str = "executor"):
    """Write a spawn record for ``proc`` into the plan's ledger."""
    ident = _stable_identity(proc.pid)
    assert ident is not None, "the test child has no readable identity"
    record = ledger.ProcessRecord(
        plan_id=PLAN_ID,
        role=role,
        pid=proc.pid,
        pgid=ident.pgid if ident.pgid else proc.pid,
        create_time=ident.create_time if ident.create_time is not None else 0.0,
        cmdline=list(ident.cmdline),
        cwd=ident.cwd or "",
        owner_pid=os.getpid(),
        owner_role="backend",
    )
    ledger.record_spawn(plan_dir, record)
    return record


def _seed_plan(plans_dir: Path, db_path: Path, *, phase: str = "queued"):
    """A plan with a routing row, a task list and a working directory."""
    plan_dir = plans_dir / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "logs").mkdir(exist_ok=True)
    project_dir = plan_dir / "project"
    project_dir.mkdir(exist_ok=True)

    (plan_dir / "tasks.json").write_text(
        json.dumps({"tasks": [{"id": "1", "title": "first task"}]}),
        encoding="utf-8",
    )
    (plan_dir / "plan_state.json").write_text(
        json.dumps({
            "plan_id": PLAN_ID,
            "current_phase": phase,
            "completed_phases": [],
            "review_rounds": {"prd": 0, "arch": 0, "test": 0},
            "flags": {"arch_enabled": False, "test_enabled": False},
        }),
        encoding="utf-8",
    )

    conn = open_db(db_path)
    try:
        migrate(conn)
        RoutingRepository(conn).insert(PLAN_ID, phase)
        ExecutionRepository(conn).insert(
            plan_id=PLAN_ID,
            project_dir=str(project_dir),
        )
    finally:
        conn.close()

    return plan_dir, project_dir


def _routing_row(db_path: Path) -> Dict[str, Any]:
    """The routing row as it is right now."""
    conn = open_db(db_path)
    try:
        migrate(conn)
        row = conn.execute(
            "SELECT current_phase, version FROM plan_routing WHERE plan_id = ?",
            (PLAN_ID,),
        ).fetchone()
    finally:
        conn.close()
    return {"current_phase": row[0], "version": int(row[1])}


def _assert_refusal_envelope(body: Dict[str, Any], code: str) -> None:
    """The refusal speaks the one envelope, and the code is machine-decidable."""
    assert set(body) == {"error"}, body
    error = body["error"]
    assert set(error) == {"code", "current_phase", "version"}, error
    assert error["code"] == code, error
    assert CODE_PATTERN.match(error["code"]), error
    assert isinstance(error["current_phase"], str), error
    assert isinstance(error["version"], int), error


# ---------------------------------------------------------------------------
# the round lease — a cross-process witness, not a second verdict
# ---------------------------------------------------------------------------


def _write_round_lease(plan_dir: Path, *, pid: int, heartbeat: str) -> Path:
    """The plan's round lease, written exactly as the holder writes it."""
    path = _verification_round_lock_path(plan_dir)
    path.write_text(
        json.dumps(
            {
                "plan_id": plan_dir.name,
                "pid": pid,
                "started_at": heartbeat,
                "heartbeat": heartbeat,
                "token": "test-token",
            }
        ),
        encoding="utf-8",
    )
    return path


def _dead_pid() -> int:
    """A pid the operating system has already handed back."""
    for candidate in range(999999, 999899, -1):
        try:
            os.kill(candidate, 0)
        except ProcessLookupError:
            return candidate
        except OSError:
            continue
    raise AssertionError("no free pid found")


def _other_live_pid() -> int:
    """A pid of ANOTHER process that is alive (never this test process).

    The lease of a round is held by the backend process itself, so a lease
    only speaks about a round this process cannot see — one that outlived
    a backend restart, or one another backend owns.
    """
    pid = os.getppid()
    assert pid > 0 and pid != os.getpid(), (
        f"the parent pid {pid} cannot stand in for another holder"
    )
    os.kill(pid, 0)  # raises ProcessLookupError when it is not alive
    return pid


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Per-test PLANS_DIR + state.db isolation."""
    plans_dir = tmp_path / "plans"
    plans_dir.mkdir()
    db_path = tmp_path / "state.db"
    conn = open_db(db_path)
    migrate(conn)
    conn.close()

    monkeypatch.setattr(server, "PLANS_DIR", plans_dir)
    monkeypatch.setattr(server, "_state_db_path", lambda *a, **k: db_path)
    monkeypatch.setenv("PDT_PLANS_DIR", str(plans_dir))
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(db_path))
    server._execution_state.clear()
    server._verification_state.clear()
    # 2026-11-28 (VP-047): the legacy container holds the ROUND's own
    # record — the one the liveness answer is read from.  It is cleared
    # here so one case's seeded round cannot answer another's question.
    server._verification_legacy_state.clear()
    # The claim registry is the third answer the liveness question can
    # be read from ("a start is being served right now"), so it is
    # cleared here too: one case's claim must not answer another's
    # question.
    server._verification_start_claims.clear()
    yield plans_dir, db_path
    server._execution_state.clear()
    server._verification_state.clear()
    server._verification_legacy_state.clear()
    server._verification_start_claims.clear()


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.fixture
def spawns(monkeypatch):
    """Record every executor spawn; never spawn a real one."""
    calls: List[Dict[str, Any]] = []

    def _spawn(**kwargs):
        calls.append(kwargs)
        return _FakeSpawnedProc(), Path(str(kwargs.get("log_path") or "/dev/null"))

    monkeypatch.setattr(server, "_spawn_executor_subprocess", _spawn)
    return calls


class _FakeSpawnedProc:
    """The executor subprocess the route spawns — a stub, never a process."""

    def __init__(self) -> None:
        self.pid = 5150
        self.returncode = 0

    def poll(self) -> Optional[int]:
        return self.returncode

    def wait(self, timeout=None) -> int:
        return self.returncode

    def terminate(self) -> None:
        return None


class _FakeThread:
    """A thread handle that is not a thread — the guard only asks."""

    def is_alive(self) -> bool:
        return True


def _noop_auto_loop(*args, **kwargs):
    """The auto-loop, stubbed: the round is not really run here.

    ``/start`` spawns the round's worker AFTER the admission, so a case
    that is about the admission must not drive the whole verification
    loop.  The stub returns immediately; the loop itself is another
    suite's business.
    """
    return None


# ---------------------------------------------------------------------------
# 1. the execution start
# ---------------------------------------------------------------------------


def test_execution_start_refuses_state_not_allowed_even_with_a_live_executor(
    env, client, spawns
):
    """相位不允许 + 执行器在跑 → STATE_NOT_ALLOWED。

    这是验收的那一格：执行器在跑**不能**盖住相位不允许。调用方拿到的
    必须是一个能机器判定的「状态不允许」，而不是一句「已经在跑了」。
    """
    plans_dir, db_path = env
    plan_dir, project_dir = _seed_plan(plans_dir, db_path, phase="prd_review")
    before = _routing_row(db_path)
    child = _spawn_child()
    try:
        _record_in_ledger(plan_dir, child, role="executor")

        resp = client.post(
            f"/api/execution/{PLAN_ID}/start",
            json={"project_dir": str(project_dir)},
        )

        assert resp.status_code == 409, resp.text
        body = resp.json()
        _assert_refusal_envelope(body, "STATE_NOT_ALLOWED")
        assert body["error"]["current_phase"] == "prd_review", body
        assert body["error"]["version"] == before["version"], body

        assert spawns == [], "the refused start spawned an executor anyway"
        assert child.poll() is None, (
            "the refusal killed the running executor; it is a refusal, "
            "not a stop"
        )
        assert _routing_row(db_path) == before, (
            "the refusal moved the phase or the version"
        )
    finally:
        _cleanup(child)


def test_execution_start_refuses_executor_running_when_the_phase_allows_it(
    env, client, spawns
):
    """相位允许 + 执行器在跑 → EXECUTOR_RUNNING。

    两种拒绝是两个不同的原因码，不能合并成一句自然语言。
    """
    plans_dir, db_path = env
    plan_dir, project_dir = _seed_plan(plans_dir, db_path, phase="queued")
    before = _routing_row(db_path)
    child = _spawn_child()
    try:
        _record_in_ledger(plan_dir, child, role="executor")

        resp = client.post(
            f"/api/execution/{PLAN_ID}/start",
            json={"project_dir": str(project_dir)},
        )

        assert resp.status_code == 409, resp.text
        body = resp.json()
        _assert_refusal_envelope(body, "EXECUTOR_RUNNING")
        assert body["error"]["current_phase"] == "queued", body
        assert body["error"]["version"] == before["version"], body

        assert spawns == [], "the refused start spawned an executor anyway"
        assert _routing_row(db_path) == before, (
            "the refusal moved the phase or the version"
        )
    finally:
        _cleanup(child)


def test_execution_start_refuses_state_not_allowed_without_any_executor(
    env, client, spawns
):
    """相位不允许 + 没有执行器 → 同样是 STATE_NOT_ALLOWED。"""
    plans_dir, db_path = env
    _plan_dir, project_dir = _seed_plan(plans_dir, db_path, phase="prd_review")
    before = _routing_row(db_path)

    resp = client.post(
        f"/api/execution/{PLAN_ID}/start",
        json={"project_dir": str(project_dir)},
    )

    assert resp.status_code == 409, resp.text
    body = resp.json()
    _assert_refusal_envelope(body, "STATE_NOT_ALLOWED")
    assert spawns == []
    assert _routing_row(db_path) == before


# ---------------------------------------------------------------------------
# 2. the verification start
# ---------------------------------------------------------------------------


def _seed_verification_plan(plans_dir: Path, db_path: Path, *, phase: str):
    """A plan with a routing row and a task list — no verification artifact.

    ``tasks.json`` alone keeps the artifact detector on the development
    branch; a plan carrying BOTH ``tasks.json`` and
    ``verification-plan.md`` is refused by the artifact gate before the
    phase is ever asked about.
    """
    plan_dir = plans_dir / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "tasks.json").write_text(
        json.dumps({"tasks": [{"id": "1", "title": "first task"}]}),
        encoding="utf-8",
    )

    conn = open_db(db_path)
    try:
        migrate(conn)
        RoutingRepository(conn).insert(PLAN_ID, phase)
    finally:
        conn.close()
    return plan_dir


def _seed_admissible_verification_plan(
    plans_dir: Path, db_path: Path, *, phase: str
):
    """A plan the start may really run: routing row **and** execution row.

    ``project_dir`` 是 ``/start`` 走到底要的第二个事实：没有它，端点在
    400 处停下，测试看到的就不是「放行」，而是「缺项目目录」。这一格
    要问的是准入门，所以计划得先是一个能跑起来的计划。
    """
    plan_dir = plans_dir / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "tasks.json").write_text(
        json.dumps({"tasks": [{"id": "1", "title": "first task"}]}),
        encoding="utf-8",
    )
    project_dir = plan_dir / "project"
    project_dir.mkdir(exist_ok=True)

    conn = open_db(db_path)
    try:
        migrate(conn)
        RoutingRepository(conn).insert(PLAN_ID, phase)
        ExecutionRepository(conn).insert(
            plan_id=PLAN_ID,
            project_dir=str(project_dir),
        )
    finally:
        conn.close()
    return plan_dir


def test_verification_start_refuses_state_not_allowed_even_with_a_live_round(
    env, client
):
    """验证 start 同构：相位不允许 + 轮次在跑 → STATE_NOT_ALLOWED。

    旧顺序先问「有没有轮次在跑」，于是这一格拿到的是「已经在跑了」，
    调用方分不出「忙」和「不允许」。
    """
    plans_dir, db_path = env
    _seed_verification_plan(plans_dir, db_path, phase="prd_review")
    before = _routing_row(db_path)
    server._verification_state[PLAN_ID] = {
        "verification_status": "running",
        "thread": _FakeThread(),
    }

    resp = client.post(f"/api/verification/{PLAN_ID}/start")

    assert resp.status_code == 409, resp.text
    body = resp.json()
    _assert_refusal_envelope(body, "STATE_NOT_ALLOWED")
    assert body["error"]["current_phase"] == "prd_review", body
    assert body["error"]["version"] == before["version"], body
    assert _routing_row(db_path) == before, (
        "the refusal moved the phase or the version"
    )


def test_verification_start_refuses_executor_running_when_the_phase_allows_it(
    env, client
):
    """相位允许 + 轮次在跑 → EXECUTOR_RUNNING。"""
    plans_dir, db_path = env
    _seed_verification_plan(plans_dir, db_path, phase="executing")
    before = _routing_row(db_path)
    server._verification_state[PLAN_ID] = {
        "verification_status": "running",
        "thread": _FakeThread(),
    }

    resp = client.post(f"/api/verification/{PLAN_ID}/start")

    assert resp.status_code == 409, resp.text
    body = resp.json()
    _assert_refusal_envelope(body, "EXECUTOR_RUNNING")
    assert body["error"]["current_phase"] == "executing", body
    assert body["error"]["version"] == before["version"], body
    assert _routing_row(db_path) == before, (
        "the refusal moved the phase or the version"
    )


def test_verification_start_admits_a_plan_whose_round_was_written_off(
    env, client, monkeypatch,
):
    """相位允许 + 轮次已被判死（写掉）+ 残留线程还活着 → 放行（200）。

    判死不是「写一个状态」：它把计划**交回来**了 —— 子进程被杀、工作流
    租约被放开、轮次被**写掉**（``zombie_rounds`` 的那张标记说这一轮不许
    再拿租约，也不许再写终态）。可是线程杀不掉：coding tool 把被杀掉的
    子进程读成「空回复」，两秒后重试，线程还在那儿。

    旧的门问「有没有线程活着」，于是残留线程把这个计划锁死在恢复之外：
    判死打开了恢复，残留线程又把它关上 —— 每一次 ``/start`` 都被
    ``EXECUTOR_RUNNING`` 挡掉。

    新的门问的是「**这一轮**还占着这个计划吗」，而那张标记说的正是这件
    事：被写掉的轮次不再拥有这个计划。
    """
    import zombie_rounds

    plans_dir, db_path = env
    plan_dir = _seed_admissible_verification_plan(
        plans_dir, db_path, phase="failed"
    )

    monkeypatch.setattr(server, "_run_auto_verification_loop", _noop_auto_loop)

    token = "verification_loop-1-written-off"
    zombie_rounds.invalidate(
        plan_dir, token,
        reason="verification_log_stale", actor="verification_watchdog",
    )
    try:
        server._verification_legacy_state[PLAN_ID] = {
            "verification_status": "failed",
            "thread": _FakeThread(),
            "round_token": token,
        }

        resp = client.post(f"/api/verification/{PLAN_ID}/start")

        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "started", resp.text
    finally:
        server._verification_legacy_state.pop(PLAN_ID, None)
        server._verification_state.pop(PLAN_ID, None)


def test_verification_start_admits_a_round_that_only_claims_to_be_running(
    env, client, monkeypatch,
):
    """相位允许 + 「仍在跑」只有一个字符串 → 放行（200）。

    旧的门读 ``verification_status``：一条写着 ``running`` 的记录就算
    「在跑」，于是这次 start 被 ``EXECUTOR_RUNNING`` 挡掉 —— 而没有任
    何进程或线程在跑。准入只问**句柄**：没有句柄就没有执行器，状态字
    串是旧时刻的副本，不是此刻的事实。

    这一格是 PRD 验收里点名的那一格：start 被拒的原因必须是「执行器
    仍在运行」，而不是「有个字符串说它在运行」。
    """
    plans_dir, db_path = env
    _seed_admissible_verification_plan(plans_dir, db_path, phase="executing")

    monkeypatch.setattr(server, "_run_auto_verification_loop", _noop_auto_loop)

    try:
        server._verification_legacy_state[PLAN_ID] = {
            "verification_status": "running",
        }

        resp = client.post(f"/api/verification/{PLAN_ID}/start")

        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "started", resp.text
    finally:
        server._verification_legacy_state.pop(PLAN_ID, None)
        server._verification_state.pop(PLAN_ID, None)


def test_verification_start_admits_a_plan_parked_at_verification_running(
    env, client, monkeypatch,
):
    """相位 ``verification_running`` + 没有任何句柄 → 放行（200）。

    崩溃把计划停在 ``verification_running`` 上：阶段没来得及动，轮次却
    已经没有人跑了。旧的门把这种计划判成「相位不允许」，于是它再也起
    不来。

    新的 ``_recovered`` 就是这一格：阶段是 ``verification_running``
    **且**没有句柄 —— 阶段说明它停在哪里，缺失的句柄说明没有人在跑。
    两个事实合起来才是「可以重入」。
    """
    plans_dir, db_path = env
    _seed_admissible_verification_plan(
        plans_dir, db_path, phase="verification_running"
    )

    monkeypatch.setattr(server, "_run_auto_verification_loop", _noop_auto_loop)

    try:
        resp = client.post(f"/api/verification/{PLAN_ID}/start")

        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "started", resp.text
    finally:
        server._verification_legacy_state.pop(PLAN_ID, None)
        server._verification_state.pop(PLAN_ID, None)


def test_verification_start_does_not_mistake_a_start_in_flight_for_a_dead_round(
    env, client, monkeypatch,
):
    """相位 ``verification_running`` + 另一个 start 正在服务 → 拒绝（409）。

    「相位是 ``verification_running`` 且没有句柄」这条推断，说的是
    「这个计划的轮次死了，所以可以重入」。可它只在**没有 start 正在服务
    这个计划**的时候成立。

    start 的两步不是原子的：第一步提交相位（CAS），第二步才发布轮次的
    句柄。这两步之间，并发的第二个 start 看到的就是「相位是
    ``verification_running``，却没有句柄」—— 和崩溃留下的形状一模一样，
    而两者的答案必须相反：一个是「有人在跑」，一个是「没人在跑」。

    这一格问的就是这个夹缝：正在服务这个计划的 start 手里有那张凭条
    （claim），所以第二个 start 拿到的是「状态不允许」，而不是第二个
    轮次。
    """
    plans_dir, db_path = env
    _seed_admissible_verification_plan(
        plans_dir, db_path, phase="verification_running"
    )

    monkeypatch.setattr(server, "_run_auto_verification_loop", _noop_auto_loop)

    # 另一个请求正在服务这个计划：相位已经提交，句柄还没发布。
    server._claim_verification_start(PLAN_ID)
    try:
        resp = client.post(f"/api/verification/{PLAN_ID}/start")

        assert resp.status_code == 409, resp.text
        body = resp.json()
        _assert_refusal_envelope(body, "STATE_NOT_ALLOWED")
        assert body["error"]["current_phase"] == "verification_running", body
    finally:
        server._release_verification_start_claim(PLAN_ID)
        server._verification_legacy_state.pop(PLAN_ID, None)
        server._verification_state.pop(PLAN_ID, None)


def test_verification_start_demotes_the_stale_status_after_a_shutdown(
    env, client, monkeypatch,
):
    """服务器在轮次中途倒下 → 恢复后的 start 必须让轮次真的跑起来。

    停机把计划放回队列（相位 ``queued``），而轮次自己的记录是启动时
    从磁盘重建的：它仍然写着 ``verification_status="running"``，可线程
    已经不在了。auto-loop 的重复启动保护读的正是这个字段 —— 不降级，
    auto-loop 就以为「已经在跑了」，整个轮次被跳过，计划卡在那里，
    什么也没有在跑它。

    相位证明不了这一格（它是 ``queued``，不是 ``verification_running``），
    所以降级问的是记录自己的 ``recovered`` 标记：那个进程已经没了。
    """
    plans_dir, db_path = env
    plan_dir = _seed_admissible_verification_plan(
        plans_dir, db_path, phase="queued"
    )
    # 停机检查点：恢复走的正是这条路（检查点的 kind 决定派发到验证侧），
    # 也是 ``queued`` 成为一个合法来源相位的条件。
    write_pause_checkpoint(
        plan_dir,
        kind="verification",
        project_dir=str(plan_dir / "project"),
    )

    entered = threading.Event()
    seen: Dict[str, Any] = {}

    def _record_status(*args, **kwargs):
        """The auto-loop's own first question — what does it read?"""
        record = server._legacy_round_record(PLAN_ID) or {}
        seen["status"] = record.get("verification_status")
        entered.set()
        return None

    monkeypatch.setattr(server, "_run_auto_verification_loop", _record_status)

    try:
        server._verification_legacy_state[PLAN_ID] = {
            "verification_status": "running",
            "verification_round": 2,
            "thread": None,
            "recovered": True,
            "resumed_from_shutdown": True,
        }

        resp = client.post(f"/api/verification/{PLAN_ID}/start")

        assert resp.status_code == 200, resp.text
        assert entered.wait(timeout=10), "the auto-loop never started"
        assert seen.get("status") == "pending", seen
    finally:
        server._verification_legacy_state.pop(PLAN_ID, None)
        server._verification_state.pop(PLAN_ID, None)


def test_verification_start_refuses_state_not_allowed_when_the_phase_forbids_it(
    env, client
):
    """相位不允许 + 没有轮次在跑 → 同样是 STATE_NOT_ALLOWED。"""
    plans_dir, db_path = env
    _seed_verification_plan(plans_dir, db_path, phase="prd_review")
    before = _routing_row(db_path)

    resp = client.post(f"/api/verification/{PLAN_ID}/start")

    assert resp.status_code == 409, resp.text
    body = resp.json()
    _assert_refusal_envelope(body, "STATE_NOT_ALLOWED")
    assert _routing_row(db_path) == before


def test_verification_start_refuses_state_not_allowed_with_a_crash_residue_lease(
    env, client, monkeypatch,
):
    """相位不允许 + 崩溃残留的租约 → STATE_NOT_ALLOWED。

    租约是「别的进程正持有这个计划的执行器」的**跨进程见证**，它该被
    喂给唯一那扇准入门，而不是自己先拒。旧的门先问租约，于是这一格
    拿到的是一句散文 ``{"error": "Already running"}`` —— 机器判不了，
    调用方也分不出「忙」和「不允许」。

    这里是崩溃残留：持有者 pid 已死、心跳仍新。它连「有执行器在跑」
    都不是，所以它更没有抢答的资格。
    """
    plans_dir, db_path = env
    plan_dir = _seed_verification_plan(plans_dir, db_path, phase="prd_review")
    before = _routing_row(db_path)
    _write_round_lease(
        plan_dir,
        pid=_dead_pid(),
        heartbeat=datetime.now().isoformat(),
    )

    def _fake_loop(*args, **kwargs):
        raise AssertionError("the auto-loop must not run in this test")

    monkeypatch.setattr(server, "_run_auto_verification_loop", _fake_loop)
    monkeypatch.setattr(
        server, "_recover_verification_states", lambda *a, **k: None,
    )

    resp = client.post(f"/api/verification/{PLAN_ID}/start")

    assert resp.status_code == 409, resp.text
    body = resp.json()
    _assert_refusal_envelope(body, "STATE_NOT_ALLOWED")
    assert body == {
        "error": {
            "code": "STATE_NOT_ALLOWED",
            "current_phase": "prd_review",
            "version": 0,
        },
    }, body
    assert _routing_row(db_path) == before, (
        "the refusal moved the phase or the version"
    )


def test_verification_start_refuses_state_not_allowed_while_a_live_executor_holds_the_lease(
    env, client, monkeypatch,
):
    """相位不允许 + 真的有人在跑 → 仍然是 STATE_NOT_ALLOWED。

    这是判据本身最锋利的一格：两个事实同时成立（相位不允许 **且**
    执行器确实在跑），答案必须是「状态不允许」，不是「执行器在跑」。
    旧的门先问租约，于是这一格拿到的是散文 ``{"error": "Already
    running"}`` —— 两个原因码被合成了一句自然语言，机器既判不出
    「不允许」，也判不出「忙」。

    判定顺序归权威一处决定（相位在前、执行器在后），路由层不再自己
    写一套：租约是**见证**，见证不抢答。
    """
    plans_dir, db_path = env
    plan_dir = _seed_verification_plan(plans_dir, db_path, phase="prd_review")
    before = _routing_row(db_path)
    _write_round_lease(
        plan_dir,
        pid=_other_live_pid(),
        heartbeat=datetime.now().isoformat(),
    )

    def _fake_loop(*args, **kwargs):
        raise AssertionError("the auto-loop must not run in this test")

    monkeypatch.setattr(server, "_run_auto_verification_loop", _fake_loop)
    monkeypatch.setattr(
        server, "_recover_verification_states", lambda *a, **k: None,
    )

    resp = client.post(f"/api/verification/{PLAN_ID}/start")

    assert resp.status_code == 409, resp.text
    body = resp.json()
    _assert_refusal_envelope(body, "STATE_NOT_ALLOWED")
    assert body["error"]["code"] != "EXECUTOR_RUNNING", (
        "the two reasons must not be merged into one: the phase forbids "
        "this start, so the code says exactly that"
    )
    assert body["error"]["current_phase"] == "prd_review", body
    assert body["error"]["version"] == before["version"], body
    assert _routing_row(db_path) == before, (
        "the refusal moved the phase or the version"
    )


def test_verification_start_refuses_executor_running_with_a_live_foreign_lease(
    env, client, monkeypatch,
):
    """相位允许 + 活着的外来租约 → EXECUTOR_RUNNING。

    租约是见证，判定归权威：相位允许、有人持有 → 执行器在跑。
    两种拒绝是两个不同的原因码，不能合并成一句自然语言。
    """
    plans_dir, db_path = env
    plan_dir = _seed_verification_plan(plans_dir, db_path, phase="executing")
    before = _routing_row(db_path)
    _write_round_lease(
        plan_dir,
        pid=_other_live_pid(),
        heartbeat=datetime.now().isoformat(),
    )

    def _fake_loop(*args, **kwargs):
        raise AssertionError("the auto-loop must not run in this test")

    monkeypatch.setattr(server, "_run_auto_verification_loop", _fake_loop)
    monkeypatch.setattr(
        server, "_recover_verification_states", lambda *a, **k: None,
    )

    resp = client.post(f"/api/verification/{PLAN_ID}/start")

    assert resp.status_code == 409, resp.text
    body = resp.json()
    _assert_refusal_envelope(body, "EXECUTOR_RUNNING")
    assert body["error"]["current_phase"] == "executing", body
    assert body["error"]["version"] == before["version"], body
    assert _routing_row(db_path) == before, (
        "the refusal moved the phase or the version"
    )


def test_a_crash_residue_lease_is_not_a_running_executor(env):
    """崩溃残留不是「执行器在跑」。

    租约的存活必须是**进程事实**，不是心跳猜测。旧算法只问心跳新鲜不
    新，于是「持有者 pid 已死、心跳仍新」的一份崩溃残留会一直挡住
    start —— 最多 30 秒（心跳 10 秒 × 3）。

    持有者活着，或者还有活的验证子进程，才算有人真的在跑。
    """
    plans_dir, db_path = env
    plan_dir = _seed_verification_plan(plans_dir, db_path, phase="executing")
    _write_round_lease(
        plan_dir,
        pid=_dead_pid(),
        heartbeat=datetime.now().isoformat(),
    )

    from routes.verification import _round_lease_state

    lease = _round_lease_state(plan_dir)
    assert lease["present"] is True, lease
    assert lease["live"] is False, lease
    assert lease["blocking"] is False, (
        "a lease whose holder is dead is not a running executor, whatever "
        "its heartbeat says"
    )


def test_a_live_vp_child_keeps_a_dead_holder_lease_blocking(env):
    """持有者死了，但还有活的验证子进程 → 租约仍然算「有人在跑」。

    进程事实这条规则的另一半：租约的持有者是**派发者**，真正干活的
    是它自己起的 VP 子进程。持有者先死、VP 还在跑，计划里就还留着
    活儿 —— 这不是崩溃残留，租约不能被当成过期，start 必须继续被
    挡住。把「活着的验证子进程」这一半漏掉，计划就会在自己还有 VP
    在跑的时候被放行。
    """
    plans_dir, db_path = env
    plan_dir = _seed_verification_plan(plans_dir, db_path, phase="executing")
    _write_round_lease(
        plan_dir,
        pid=_dead_pid(),
        heartbeat=datetime.now().isoformat(),
    )
    child = _spawn_child()
    try:
        _record_in_ledger(plan_dir, child, role="vp_service")

        from routes.verification import _round_lease_state

        lease = _round_lease_state(plan_dir)
        assert lease["present"] is True, lease
        assert lease["live"] is True, lease
        assert lease["blocking"] is True, (
            "a plan with a live verification child is still running, even "
            "though the lease's holder is dead"
        )
    finally:
        _cleanup(child)


def test_verification_start_refuses_executor_running_when_a_vp_child_is_alive(
    env, client, monkeypatch,
):
    """相位允许 + 持有者已死但 VP 还活着 → EXECUTOR_RUNNING。

    端到端的那一格：租约挡住了 start，拒绝必须带机器可判定的码，
    而且这个码是「执行器在跑」而不是「状态不允许」—— 状态是允许的，
    挡住它的是还有活儿在跑。
    """
    plans_dir, db_path = env
    plan_dir = _seed_verification_plan(plans_dir, db_path, phase="executing")
    before = _routing_row(db_path)
    _write_round_lease(
        plan_dir,
        pid=_dead_pid(),
        heartbeat=datetime.now().isoformat(),
    )
    child = _spawn_child()

    def _fake_loop(*args, **kwargs):
        raise AssertionError("the auto-loop must not run in this test")

    monkeypatch.setattr(server, "_run_auto_verification_loop", _fake_loop)
    monkeypatch.setattr(
        server, "_recover_verification_states", lambda *a, **k: None,
    )
    try:
        _record_in_ledger(plan_dir, child, role="vp_service")

        resp = client.post(f"/api/verification/{PLAN_ID}/start")

        assert resp.status_code == 409, resp.text
        body = resp.json()
        _assert_refusal_envelope(body, "EXECUTOR_RUNNING")
        assert body["error"]["current_phase"] == "executing", body
        assert body["error"]["version"] == before["version"], body
        assert _routing_row(db_path) == before, (
            "the refusal moved the phase or the version"
        )
    finally:
        _cleanup(child)


# ---------------------------------------------------------------------------
# 3. the closed vocabulary
# ---------------------------------------------------------------------------


def test_reason_code_is_a_closed_enum_of_five_values():
    """原因码是封闭枚举：五个值，没有第六个。

    ``EXECUTOR_EXITED`` 被移进了 ``ApplyResult.detail`` 的 ``reason``
    —— 诊断信息还在，但它不再是一个**码**：码是调用方用来分支的，
    「执行器已经退出」不是一次拒绝，是一次拒绝的原因。
    """
    from state_authority import ReasonCode

    assert {code.value for code in ReasonCode} == {
        "STATE_NOT_ALLOWED",
        "EXECUTOR_RUNNING",
        "VERSION_CONFLICT",
        "STALE_EPOCH",
        "PLAN_LOCK_TIMEOUT",
    }
