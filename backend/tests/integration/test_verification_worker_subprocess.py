"""验证执行器的子进程契约：父进程这一半。

被测的是**父进程**：``/start`` 起子进程、句柄表只放句柄字段、退出码
决定这一轮怎么结束、日志静默只是后备推断。

为什么这些用例必须起真进程
--------------------------
「线程不可 kill、没有退出码」这句话，替身证明不了 —— 替身的 ``poll()``
永远返回写死的值，它没有信号、没有退出码、没有 ``waitpid``。所以这里
全部用真的子进程：父进程用 :func:`executor_runtime.spawn` 拉起它，
再用 ``Popen.poll()`` 问它。

五条不变量
----------
1. ``/start`` 起**一个** worker 子进程；日志落在 plan 目录里，进程账本
   上有一条 spawn 记录，pid 就是父进程手里那个。
2. 孩子退出后，父进程按退出码写权威终态（经 ``state_authority`` 的那道
   门），进程账本上留下一条 exit 事实。
3. ``_verification_state[plan_id]`` 只放句柄字段：进程、token、代次、
   起始时刻。没有状态字符串，没有 round 事实。
4. 孩子还活着时，日志静默**不**产生终态；孩子退出后，退出码说了算 ——
   哪怕日志刚写过。
5. worker 只写事实文件；状态库一个字节都不动。
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, Optional

import pytest
from fastapi.testclient import TestClient

import executor_facts
import executor_runtime
import pause_state
import server
import stop_state
import stop_supervisor
import verification_worker
from routes import verification as routes_verification


pytestmark = pytest.mark.integration


#: 后端包根目录 —— ``backend/``。
BACKEND_DIR = Path(__file__).resolve().parents[2]

#: 等一个子进程退出的预算（秒）。
EXIT_BUDGET_SECONDS = 30.0

#: 句柄字段 —— 句柄表里只许有这些。
#:
#: 2026-11-14 (task 18): the record is the handle record, and the
#: handle record is these five fields — the process, the role (what
#: this turn of the plan *is*), the generation, the token and the plan
#: directory.  The start time is not among them: it is a moment, not
#: an identity, and it is not what says whether the round is running.
HANDLE_FIELDS = {"process", "role", "epoch", "token", "plan_dir"}


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


def _write_runner_module(directory: Path) -> Path:
    """写一个"一轮验证"的替身，并把它放进子进程能 import 到的地方。

    替身报 ``passed``，并且把这一轮的结论作为**事实**发出来 —— 父进程
    判这一轮靠的就是这条事实。
    """
    directory.mkdir(parents=True, exist_ok=True)
    module = directory / "pdt_subprocess_round_runner.py"
    module.write_text(
        "\n".join(
            [
                "def run(context):",
                "    context.emit(",
                "        'verification_round_report',",
                "        plan_id=context.config.plan_id,",
                "        round=context.config.round,",
                "        report={",
                "            'report': {",
                "                'verification_results': [{'status': 'PASSED'}],",
                "                'summary': 'the stub round passed',",
                "            },",
                "            'judgment': {",
                "                'status': 'passed',",
                "                'stop_reason': None,",
                "                'repair_tasks': [],",
                "            },",
                "        },",
                "    )",
                "    return {",
                "        'status': 'passed',",
                "        'stop_reason': None,",
                "        'repair_tasks': [],",
                "    }",
                "",
            ]
        ),
        encoding="utf-8",
    )
    return module


def _write_slow_runner_module(directory: Path, sleep_seconds: int) -> Path:
    """写一个**先睡一会儿**的替身：睡够了才报结论、才退出。

    用来验证两件必须有时间窗的事情：

    * 「停」是真的把进程杀掉 —— 一个自己就跑完的替身测不出停的作用，
      它在停之前就自己没了；
    * 「日志静默只是推断」 —— 孩子还活着的时候，日志一个字没有也是
      正常的。
    """
    directory.mkdir(parents=True, exist_ok=True)
    module = directory / "pdt_subprocess_slow_runner.py"
    module.write_text(
        "\n".join(
            [
                "import time",
                "",
                "def run(context):",
                "    # 先睡：这段时间里这一轮还活着。",
                "    time.sleep(%d)" % (int(sleep_seconds),),
                "    context.emit(",
                "        'verification_round_report',",
                "        plan_id=context.config.plan_id,",
                "        round=context.config.round,",
                "        report={",
                "            'report': {",
                "                'verification_results': [{'status': 'PASSED'}],",
                "                'summary': 'the stub round passed',",
                "            },",
                "            'judgment': {",
                "                'status': 'passed',",
                "                'stop_reason': None,",
                "                'repair_tasks': [],",
                "            },",
                "        },",
                "    )",
                "    return {",
                "        'status': 'passed',",
                "        'stop_reason': None,",
                "        'repair_tasks': [],",
                "    }",
                "",
            ]
        ),
        encoding="utf-8",
    )
    return module


def _setup_plan(plan_id: str) -> Path:
    """一个最小的 plan 目录。"""
    plan_dir = server.PLANS_DIR / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "tasks.json").write_text(
        json.dumps({"tasks": []}), encoding="utf-8",
    )
    (plan_dir / "plan_state.json").write_text(
        json.dumps(
            {
                "plan_id": plan_id,
                "current_phase": "ready",
                "completed_phases": [],
                "review_rounds": {"prd": 0, "arch": 0, "test": 0},
                "flags": {"arch_enabled": False, "test_enabled": False},
            }
        ),
        encoding="utf-8",
    )
    return plan_dir


def _seed_plan_state(plan_id: str, project_dir: Path) -> None:
    """把 plan 摆到 ``/start`` 接得住的状态。

    ``/start`` 的 CAS 只接受这些来源相位；``verification_failed`` 是其中
    一个（上一轮失败、这一轮重来）。
    """
    conn, routing, verif = server._open_verification_state()
    try:
        routing.write_plan_state(
            plan_id,
            phase="verification_failed",
            completed_phases=[],
            review_rounds={},
            flags={},
            last_updated=None,
        )
        try:
            verif.insert(plan_id, "failed", max_rounds=3)
        except Exception:  # noqa: BLE001 — the row may already be there
            pass
        verif.complete_round(
            plan_id,
            {"status": "failed", "stop_reason": "test_setup"},
            status="failed",
        )
        verif._update(plan_id, round=1)
        conn.execute(
            "INSERT OR REPLACE INTO plan_execution (plan_id, attempt_count, "
            "project_dir, exec_status, updated_at) VALUES (?, ?, ?, ?, ?)",
            (plan_id, 0, str(project_dir), "completed", "2026-01-01T00:00:00"),
        )
        conn.commit()
    finally:
        conn.close()


def _arm_worker_environment(
    monkeypatch, tmp_path: Path, *, sleep_seconds: Optional[int] = None
) -> None:
    """让子进程跑那个几毫秒就完的替身。

    ``sleep_seconds`` 换成那个**先睡一会儿**的替身 —— 用来验证那些
    需要时间窗的事情（「停」杀进程、「静默只是推断」）。
    """
    runner_dir = tmp_path / "runners"
    if sleep_seconds is None:
        _write_runner_module(runner_dir)
        runner_name = "pdt_subprocess_round_runner:run"
    else:
        _write_slow_runner_module(runner_dir, sleep_seconds)
        runner_name = "pdt_subprocess_slow_runner:run"
    monkeypatch.setenv("PDT_VERIFICATION_EXECUTOR", "subprocess")
    monkeypatch.setenv("PDT_VERIFICATION_RUNNER", runner_name)
    monkeypatch.setenv(
        "PYTHONPATH",
        os.pathsep.join([str(runner_dir), str(BACKEND_DIR)]),
    )


def _wait_for_exit(process) -> int:
    """等子进程退出，把真实退出码读回来。"""
    deadline = time.time() + EXIT_BUDGET_SECONDS
    while time.time() < deadline:
        code = process.poll()
        if code is not None:
            return code
        time.sleep(0.02)
    raise AssertionError(
        "the worker did not exit within %.1fs" % (EXIT_BUDGET_SECONDS,)
    )


def _spawn_events(plan_dir: Path) -> list:
    return [
        event
        for event in executor_runtime.process_ledger.read_events(plan_dir)
        if event.get("event") == "spawn"
    ]


def _exit_events(plan_dir: Path) -> list:
    return [
        event
        for event in executor_runtime.process_ledger.read_events(plan_dir)
        if event.get("event") == "exit"
    ]


def _verification_row(plan_id: str) -> Optional[Dict[str, Any]]:
    conn = sqlite3.connect(str(tmp_db_path()))
    try:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT verification_status, verification_stop_reason "
            "FROM plan_verification WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
        return dict(row) if row is not None else None
    finally:
        conn.close()


def _routing_row(plan_id: str) -> Optional[Dict[str, Any]]:
    conn = sqlite3.connect(str(tmp_db_path()))
    try:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT current_phase, executor_role, executor_pid, executor_epoch, "
            "executor_token FROM plan_routing WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
        return dict(row) if row is not None else None
    finally:
        conn.close()


def tmp_db_path() -> Path:
    """这个测试用的状态库在哪儿。

    ``isolated_plans_dir`` 把 ``PDT_STATE_DB_PATH`` 指向 ``tmp_path``，
    所以库就在 plans 目录的隔壁。
    """
    return Path(os.environ["PDT_STATE_DB_PATH"])


@pytest.fixture(autouse=True)
def clean_verification_state():
    """每个用例前后都把父进程的���柄表清干净。"""
    server._verification_handles.clear()
    server._verification_state.clear()
    yield
    server._verification_handles.clear()
    server._verification_state.clear()


# ---------------------------------------------------------------------------
# 用例
# ---------------------------------------------------------------------------


def test_start_spawns_the_worker_exactly_once(
    tmp_path, monkeypatch, register_child_process
):
    """``/start`` 起一个子进程 —— 一个，而且只有一个。"""
    plan_id = "subprocess-spawn-once"
    plan_dir = _setup_plan(plan_id)
    project_dir = plan_dir / "project"
    project_dir.mkdir(parents=True, exist_ok=True)
    _seed_plan_state(plan_id, project_dir)
    _arm_worker_environment(monkeypatch, tmp_path)

    spawned = []
    real_spawn = executor_runtime.spawn

    def counting_spawn(spec):
        handle = real_spawn(spec)
        register_child_process(handle.process)
        spawned.append((spec, handle))
        return handle

    monkeypatch.setattr(executor_runtime, "spawn", counting_spawn)

    with TestClient(server.app) as client:
        resp = client.post(
            "/api/verification/%s/start" % plan_id,
            json={"auto_fix": False},
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "started"

    assert len(spawned) == 1, (
        "the start must spawn exactly one worker; got %d" % (len(spawned),)
    )
    spec, handle = spawned[0]
    assert "verification_worker" in spec.argv, (
        "the child must be the verification worker; got %r" % (spec.argv,)
    )

    # stdout 落在 plan 目录的日志文件里（不是 PIPE）。
    assert (plan_dir / "verification_worker.log").exists(), (
        "the worker's output must land in the plan's log file"
    )

    # 进程账本：这次 spawn 记下来了，pid 就是父进程手里那个。
    spawns = _spawn_events(plan_dir)
    assert spawns, "the spawn must leave a fact on the process ledger"
    assert int(spawns[-1]["pid"]) == int(body["executor_pid"])
    assert int(spawns[-1]["pid"]) == int(handle.pid)


def test_the_worker_exit_writes_the_authoritative_ending(
    tmp_path, monkeypatch, register_child_process
):
    """孩子退出了，父进程按退出码写终态，并留下 exit 事实。"""
    plan_id = "subprocess-exit-ending"
    plan_dir = _setup_plan(plan_id)
    project_dir = plan_dir / "project"
    project_dir.mkdir(parents=True, exist_ok=True)
    _seed_plan_state(plan_id, project_dir)
    _arm_worker_environment(monkeypatch, tmp_path)

    # 客户端整段测试都开着：服务端的收尾清扫（C3）会把**还在跑**的轮次
    # 停掉，客户端一关，孩子就被收尾停掉了（退出码 -15），这一轮也就
    # 永远到不了它自己的结论。
    with TestClient(server.app) as client:
        resp = client.post(
            "/api/verification/%s/start" % plan_id,
            json={"auto_fix": False},
        )
        assert resp.status_code == 200, resp.text

        state = server._verification_state[plan_id]
        process = state["process"]
        code = _wait_for_exit(process)
        assert code == 0, (
            "the stub round reaches a verdict, so the exit code must be 0; "
            "got %r" % (code,)
        )

        outcome = routes_verification.reap_verification_round(plan_id, state)
        assert outcome is not None, (
            "a child that has exited has said how the round ended; the "
            "parent must conclude it"
        )
        assert outcome["status"] == "passed", (
            "the verdict the round reached is the verdict the plan gets; "
            "got %r" % (outcome["status"],)
        )
        assert outcome["exit_code"] == 0

        # 权威终态：这一轮结束了，plan 不再停在 verification_running。
        row = _verification_row(plan_id)
        assert row is not None
        assert row["verification_status"] == "passed", (
            "the authoritative row must carry the round's verdict; got %r"
            % (row,)
        )
        routing = _routing_row(plan_id)
        assert routing is not None
        assert routing["current_phase"] != "verification_running", (
            "the round is over, so the plan must not stay in "
            "verification_running; got %r" % (routing["current_phase"],)
        )

        # exit 事实：这一代是怎么结束的，账本上有。
        exits = _exit_events(plan_dir)
        assert exits, "the parent's wait must leave an exit fact behind"
        assert int(exits[-1]["exit_code"]) == 0


def test_the_verification_state_holds_handles_and_nothing_else(
    tmp_path, monkeypatch, register_child_process
):
    """``_verification_state[plan_id]`` 只放句柄字段。"""
    plan_id = "subprocess-handle-only"
    plan_dir = _setup_plan(plan_id)
    project_dir = plan_dir / "project"
    project_dir.mkdir(parents=True, exist_ok=True)
    _seed_plan_state(plan_id, project_dir)
    _arm_worker_environment(monkeypatch, tmp_path)

    with TestClient(server.app) as client:
        resp = client.post(
            "/api/verification/%s/start" % plan_id,
            json={"auto_fix": False},
        )
    assert resp.status_code == 200, resp.text

    state = server._verification_state.get(plan_id)
    assert state is not None, "the delegated round must be in the state map"
    assert set(state) <= HANDLE_FIELDS, (
        "the record holds handle fields and nothing else; got %r"
        % (sorted(state),)
    )
    assert HANDLE_FIELDS <= set(state), (
        "the handle fields are the ones the brief names; got %r"
        % (sorted(state),)
    )
    for forbidden in ("verification_status", "verification_round", "thread"):
        assert forbidden not in state, (
            "%r is a readable fact, not a handle field — it is the second "
            "answer to 'is the round running?' and it goes stale"
            % (forbidden,)
        )
    assert state["process"] is not None, (
        "the record's process is the round's identity — without it there "
        "is nothing to ask"
    )
    assert hasattr(state["process"], "poll"), (
        "the process must be something the parent can ask for its status"
    )

    server._verification_handles.clear()


def test_silence_is_only_a_fallback_while_the_child_lives(
    tmp_path, monkeypatch, register_child_process
):
    """日志静默只是推断：孩子活着就没有终态，孩子退出后退出码说了算。"""
    plan_id = "subprocess-silence-fallback"
    plan_dir = _setup_plan(plan_id)
    project_dir = plan_dir / "project"
    project_dir.mkdir(parents=True, exist_ok=True)
    _seed_plan_state(plan_id, project_dir)
    _arm_worker_environment(monkeypatch, tmp_path, sleep_seconds=5)

    # 客户端整段测试都开着：这一条要看的正是「孩子还活着」的那一段，
    # 而服务端的收尾清扫（C3）会把还在跑的轮次停掉 —— 客户端一关，
    # 孩子就没了，「静默只是推断」也就没机会被看见。
    with TestClient(server.app) as client:
        resp = client.post(
            "/api/verification/%s/start" % plan_id,
            json={"auto_fix": False},
        )
        assert resp.status_code == 200, resp.text

        state = server._verification_state[plan_id]
        process = state["process"]

        # 孩子还活着：日志一个字没有，也**不许**有终态。
        assert process.poll() is None, (
            "the child must still be running here — the round is alive, "
            "and the silence is just silence"
        )
        log_path = plan_dir / "verification_worker.log"
        assert not log_path.exists() or log_path.stat().st_size == 0
        assert (
            routes_verification.reap_verification_round(plan_id, state) is None
        ), (
            "a living child has said nothing yet; a quiet log is an "
            "inference and an inference must not end the round"
        )
        row = _verification_row(plan_id)
        assert row is None or row["verification_status"] != "passed", (
            "no verdict may be written while the round is still running"
        )

        # 孩子退出：退出码是事实，哪怕日志刚刚才写过。
        code = _wait_for_exit(process)
        assert code == 0
        outcome = routes_verification.reap_verification_round(plan_id, state)
        assert outcome is not None
        assert outcome["status"] == "passed"
        row = _verification_row(plan_id)
        assert row is not None and row["verification_status"] == "passed"


def test_stopping_a_delegated_round_kills_it_and_never_fails_it(
    tmp_path, monkeypatch, register_child_process
):
    """停一轮 = 杀掉进程 + 记 interrupted；绝不记 failed。

    线程做不到「杀掉」——它只能被**请求**停下，一个卡在 syscall 里的
    线程会继续跑下去。所以这一条是「进程事实优先」的直接后果：停下的
    动作必须落在进程上，而且落下去之后，这一轮的记录必须消失，
    免得看门狗替它写一个「failed」的结局。
    """
    plan_id = "subprocess-stop-kills"
    plan_dir = _setup_plan(plan_id)
    project_dir = plan_dir / "project"
    project_dir.mkdir(parents=True, exist_ok=True)
    _seed_plan_state(plan_id, project_dir)
    _arm_worker_environment(monkeypatch, tmp_path, sleep_seconds=300)

    # 客户端整段测试都开着：停下来的动作必须落在**还在跑**的进程上，
    # 而服务端的收尾清扫（C3）会把还在跑的轮次停掉 —— 客户端一关，
    # 孩子先被收尾停掉，「停会杀掉进程」这条也就验不到停本身了。
    with TestClient(server.app) as client:
        resp = client.post(
            "/api/verification/%s/start" % plan_id,
            json={"auto_fix": False},
        )
        assert resp.status_code == 200, resp.text

        state = server._verification_state[plan_id]
        process = state["process"]
        register_child_process(process)
        assert process.poll() is None, (
            "the stub must still be running when the stop arrives — a stub "
            "that finished on its own cannot show that the stop kills it"
        )

        stop_resp = client.post("/api/verification/%s/stop" % plan_id)
        assert stop_resp.status_code == 200, stop_resp.text

    # 2026-11-20：停是**一个过程**，不是一个瞬间。端点不再在请求线程上
    # 把验证行写成 ``loop_stopped``（那时这一轮还在烧 token，答案和事实
    # 是两回事）；它快快答一句 ``stopping``，把「被中断」记进检查点，
    # 终态由后台层在这条计划真的安静下来之后再写。
    body = stop_resp.json()
    assert body.get("status") == "stopping", (
        "the stop answers fast and says the work is still winding down; "
        "got %r" % (body,)
    )
    assert body.get("paused") is True, (
        "a stop is a pause, not a discard; got %r" % (body,)
    )
    checkpoint = pause_state.read_pause_checkpoint(plan_dir)
    assert checkpoint is not None, (
        "the stop must leave the interruption on disk before it answers"
    )
    assert checkpoint.get("reason") == "user_stopped", (
        "the checkpoint names why the round was interrupted; got %r"
        % (checkpoint,)
    )

    # 进程真的没了。
    deadline = time.time() + EXIT_BUDGET_SECONDS
    while time.time() < deadline and process.poll() is None:
        time.sleep(0.02)
    assert process.poll() is not None, (
        "the stop must kill the round's worker process — a thread could "
        "only be asked to stop"
    )

    # 这一轮被**停下**了，不是失败了。
    row = _verification_row(plan_id)
    assert row is not None
    assert row["verification_status"] != "failed", (
        "a stopped round is a pause, not a failure; got %r" % (row,)
    )

    # 记录没了：看门狗没有东西可以收割，也就写不出「failed」。
    assert plan_id not in server._verification_state, (
        "a stopped round leaves no record behind for the watchdog to "
        "reap — otherwise the watchdog writes an ending for a round the "
        "operator paused"
    )
    assert plan_id not in server._verification_handles


def test_the_real_stop_endpoint_never_writes_a_status_into_a_live_delegated_record(
    tmp_path, monkeypatch, register_child_process
):
    """真实 ``/stop`` 入口：活着的委派轮次，句柄记录里不许出现状态。

    2026-11-29 (VP-034 判据 ④): 这一条是**从真实入口**观察的覆盖 ——
    ``POST /api/verification/<plan_id>/stop`` —— 而不是直接调用
    ``_record_verification_stopped`` 的 helper 级替身。helper 级用例
    证明的是「那个函数在被直接调用时怎么写」；这一条证明的是「真实
    入口走到那里时，句柄记录长什么样」。

    观察点是**句柄记录被收走的那一刻**：观察器包住
    ``server._clear_verification_handle``，在原函数把记录拿走之前先把
    记录拍一张快照。一个「先把 ``loop_stopped`` 写进镜像、再移除记录」
    的实现，在这张快照上就露馅了 —— 记录被收走时它已经带着状态字符串
    了，而状态字符串进句柄记录，等于给「这一轮还在跑吗？」塞了第二个
    答案（见 ``HANDLE_FIELDS`` 的说明）。

    同时钉住两件事，它们一起才是「被停止 ≠ 被判死」：

    * 上游持久写照常发生 —— ``plan_verification`` 行记下
      ``loop_stopped`` / ``user_stopped``。被停的一轮是**中断**，不是
      失败；这一行是「操作者停过这条计划」的唯一持久痕迹；
    * 停完之后句柄表里没有这条计划，内存镜像里也没有一份重建出来的
      ``loop_stopped`` —— 「移除之后再补写一个镜像」的实现也在这一条
      上露馅。
    """
    plan_id = "subprocess-stop-no-status-mirror"
    plan_dir = _setup_plan(plan_id)
    project_dir = plan_dir / "project"
    project_dir.mkdir(parents=True, exist_ok=True)
    _seed_plan_state(plan_id, project_dir)
    _arm_worker_environment(monkeypatch, tmp_path, sleep_seconds=300)

    # 静默窗是部署的策略；测试从路由用的同一个入口把它缩短，免得这一条
    # 白等五秒。
    real_start = stop_supervisor.start

    def _fast_start(started_plan_id, **kwargs):
        kwargs.setdefault("quiet_seconds", 0.2)
        return real_start(started_plan_id, **kwargs)

    monkeypatch.setattr(stop_supervisor, "start", _fast_start)

    # 观察器：只拍目标计划，只拍「被收走之前」的那一张。
    captured: list = []
    real_clear = server._clear_verification_handle

    def _observing_clear(cleared_plan_id):
        if str(cleared_plan_id) == plan_id:
            record = server._verification_state.get(plan_id)
            if record:
                captured.append(dict(record))
        return real_clear(cleared_plan_id)

    monkeypatch.setattr(server, "_clear_verification_handle", _observing_clear)

    # 客户端整段测试都开着：停下来的动作必须落在**还在跑**的进程上，
    # 而服务端的收尾清扫（C3）会把还在跑的轮次停掉 —— 客户端一关，
    # 孩子先被收尾停掉，这一轮也就验不到「停到达时它还活着」了。
    with TestClient(server.app) as client:
        resp = client.post(
            "/api/verification/%s/start" % plan_id,
            json={"auto_fix": False},
        )
        assert resp.status_code == 200, resp.text

        state = server._verification_state[plan_id]
        process = state["process"]
        register_child_process(process)
        assert process.poll() is None, (
            "the stub must still be running when the stop arrives — a stub "
            "that finished on its own cannot show that the stop reached a "
            "live delegated round"
        )

        stop_resp = client.post("/api/verification/%s/stop" % plan_id)
        assert stop_resp.status_code == 200, stop_resp.text
        body = stop_resp.json()
        assert body.get("status") == "stopping", (
            "the stop answers fast and says the work is still winding down; "
            "got %r" % (body,)
        )
        assert body.get("paused") is True, (
            "a stop is a pause, not a discard; got %r" % (body,)
        )

        # ---- 判据 ④ 的核心：句柄记录被收走的那一刻长什么样 ------------
        assert captured, (
            "the stop must take the round's handle record away — a stop "
            "that leaves the record behind leaves the watchdog something "
            "to reap"
        )
        snapshot = captured[0]
        assert snapshot.get("process") is process, (
            "the snapshot must be the record of the round that was stopped; "
            "got %r" % (sorted(snapshot),)
        )
        assert set(snapshot) <= HANDLE_FIELDS, (
            "the handle record carries handle fields and nothing else; got %r"
            % (sorted(snapshot),)
        )
        assert "verification_status" not in snapshot, (
            "the stop wrote a status string into a live delegated round's "
            "handle record: %r" % (snapshot,)
        )
        assert "stop_reason" not in snapshot, (
            "the stop wrote a stop reason into a live delegated round's "
            "handle record: %r" % (snapshot,)
        )

        # ---- 判据 ②：上游持久写照常落库 -------------------------------
        # ``mark_stopped(plan_id, 'user_stopped')`` 在本仓库只有
        # ``routes/verification.py`` 里的一个调用点，而它只在停机的
        # 收尾里被调用 —— 等到这一行落库，就证明真实入口上的持久写没
        # 掉。
        #
        # 停机自己的记录（``stop_state``）是**最后**被清掉的那一步 ——
        # 清掉它就说明收尾已经走完了（持久写、镜像写都在它前面），
        # 于是下面那条「镜像里没有 loop_stopped」的断言不再是一场和
        # 收尾线程的赛跑。
        deadline = time.time() + EXIT_BUDGET_SECONDS
        row = None
        while time.time() < deadline:
            row = _verification_row(plan_id)
            if (
                row is not None
                and row["verification_status"] == "loop_stopped"
                and row["verification_stop_reason"] == "user_stopped"
                and stop_state.get(plan_id) is None
            ):
                break
            time.sleep(0.05)
        assert (
            row is not None
            and row["verification_status"] == "loop_stopped"
            and row["verification_stop_reason"] == "user_stopped"
        ), (
            "the durable row must say the operator stopped this plan; got %r"
            % (row,)
        )

        # ---- 停机语义：进程没了，记录没了，镜像里也没有重建出来的状态 --
        deadline = time.time() + EXIT_BUDGET_SECONDS
        while time.time() < deadline and process.poll() is None:
            time.sleep(0.02)
        assert process.poll() is not None, (
            "the stop must kill the round's worker process — a thread could "
            "only be asked to stop"
        )

        assert plan_id not in server._verification_state, (
            "a stopped round leaves no handle record behind for the "
            "watchdog to reap — otherwise the watchdog writes an ending "
            "for a round the operator paused"
        )
        assert plan_id not in server._verification_handles

        legacy = server._verification_legacy_state.get(plan_id) or {}
        assert legacy.get("verification_status") != "loop_stopped", (
            "the stop must not rebuild a loop_stopped mirror for a "
            "delegated round; got %r" % (legacy,)
        )
        assert "stop_reason" not in legacy, (
            "the stop must not leave a stop reason in the in-memory "
            "mirror; got %r" % (legacy,)
        )


def test_the_worker_writes_only_the_fact_file(
    tmp_path, monkeypatch, register_child_process
):
    """worker 的唯一出口是事实文件；状态库一个字节都不动。"""
    plan_id = "subprocess-only-jsonl"
    plan_dir = _setup_plan(plan_id)
    project_dir = plan_dir / "project"
    project_dir.mkdir(parents=True, exist_ok=True)
    _seed_plan_state(plan_id, project_dir)
    _arm_worker_environment(monkeypatch, tmp_path)

    handle = routes_verification.spawn_verification_round(
        plan_id, plan_dir, project_dir,
        epoch=1,
        token="token-under-test",
        round_number=1,
        max_rounds=3,
    )
    register_child_process(handle.process)
    code = _wait_for_exit(handle.process)
    assert code == 0

    facts = list(executor_facts.read_facts(plan_dir))
    kinds = [row.get("kind") for row in facts]
    assert verification_worker.FACT_ROUND_STARTED in kinds, (
        "the round must announce itself as a fact; got %r" % (kinds,)
    )
    assert verification_worker.FACT_ROUND_REPORT in kinds, (
        "the round's conclusion must reach the parent as a fact; got %r"
        % (kinds,)
    )

    # 状态库：worker 没有连接过它，父进程也还没来得及应用事实。
    assert not (plan_dir / "state.db").exists(), (
        "the worker must not create a state database inside the plan"
    )
    row = _verification_row(plan_id)
    assert row is None or row["verification_status"] != "passed", (
        "the verdict is the parent's to write; the child's facts are not "
        "the child's to apply"
    )
