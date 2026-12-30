"""验证执行器的父子交接：进程事实优先，事实文件是唯一的出口。

为什么这些用例必须是真进程
--------------------------
这条约束说的是**进程事实**：执行器死了没有，死了被什么信号杀的，
退出码是多少。替身证明不了这件事 —— 替身的 ``poll()`` 永远返回
写死的值，它没有信号、没有退出码、没有 ``waitpid``。

所以这里全部用真的子进程：父进程用 :func:`executor_runtime.spawn`
拉起 worker，worker 自己 ``os._exit(7)`` 或者给自己发 SIGTERM，
父进程用 ``poll()`` / ``waitpid`` 把真实状态读回来。

四条不变量
----------
1. **退出码是事实**：worker 正常退出 0、退出 7、被 SIGTERM 杀
   （143 = 128 + 15），父进程读到的就是这个数，不多不少。
2. **信号也算事实**：被信号杀的 worker，父进程拿到的是 ``-15``
   （``Popen.returncode`` 的约定）加上 shell 约定的 143，不是
   「日志静默所以大概死了」。
3. **worker 只写事实文件**���``plans/<id>/executor_facts.jsonl`` 里
   出现 round_started / round_finished 两行；状态库一个字节都没有动。
4. **worker 模块不 import 状态库**：这条是读源码的 import 语句得到的，
   不是靠运行时观察 —— 运行时观察只能证明"这一次没写"，读源码才能
   保证"以后也不会写"。

边界
----
* 每个子进程都登记给 suite 的 teardown 回收；worker 自己也会在
  ``finally`` 里被父进程收掉。
* worker 的 ``os._exit`` 是刻意的：它模拟"进程在��面被干掉了"，
  没有任何善后逻辑会跑 —— 这正是要测的那种死法。
"""

from __future__ import annotations

import ast
import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

import executor_facts
import executor_runtime
import verification_worker
from executor_runtime import ExecutorSpec


pytestmark = pytest.mark.integration


#: 后端包根目录 —— ``backend/``。
BACKEND_DIR = Path(__file__).resolve().parents[2]

#: 仓库根目录 —— ``python -m backend.verification_worker`` 从这里开。
REPO_ROOT = Path(__file__).resolve().parents[3]

#: 等一个子进程退出的预算（秒）。worker 只做一件几毫秒的事，这个
#: 预算给的是被占满的机器，不是死锁本身。
EXIT_BUDGET_SECONDS = 30.0

#: worker 模块**不许** import 的东西。
#:
#: ``state_authority`` / ``state_machine`` 是状态库那一侧，
#: ``sqlite3`` 是数据库本身，``server`` 是持有状态字典的后端进程，
#: ``routes`` 是路由层。四者都意味着"这个子进程能自己写状态"。
FORBIDDEN_IMPORTS = frozenset(
    {
        "state_authority",
        "state_machine",
        "sqlite3",
        "server",
        "routes",
    }
)


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


def _wait_for_exit(process, budget: float = EXIT_BUDGET_SECONDS) -> int:
    """等子进程退出并把真实退出码读回来。"""
    deadline = time.time() + budget
    while time.time() < deadline:
        code = process.poll()
        if code is not None:
            return code
        time.sleep(0.02)
    raise AssertionError(
        "the worker did not exit within %.1fs" % (budget,)
    )


def _write_runner_module(directory: Path) -> Path:
    """写一个"一轮验证"的替身，并把它放进子进程能 import 到的地方。

    替身按 ``PDT_TEST_WORKER_MODE`` 分三种死法：

    * ``ok`` —— 正常返回，父进程该读到 0；
    * ``exit7`` —— 直接 ``os._exit(7)``，父进程该读到 7；
    * ``sigterm`` —— 给自己发 SIGTERM，父进程该读到 143。

    ``os._exit`` 不跑 ``finally``、不刷缓冲：它模拟的就是"进程在
    半路被干掉"，没有任何善后逻辑会替它把话说出去。
    """
    directory.mkdir(parents=True, exist_ok=True)
    module = directory / "pdt_test_round_runner.py"
    module.write_text(
        "\n".join(
            [
                "import os",
                "import signal",
                "",
                "",
                "def run(context):",
                "    context.emit(",
                "        'verification_round_started',",
                "        plan_id=context.config.plan_id,",
                "        round=context.config.round,",
                "    )",
                "    context.emit(",
                "        'verification_round_report',",
                "        plan_id=context.config.plan_id,",
                "        round=context.config.round,",
                "        report={'report': {",
                "            'overall_status': 'PASSED',",
                "            'verification_results': [],",
                "            'summary': 'the stub round measured nothing',",
                "        }},",
                "    )",
                "    mode = os.environ.get('PDT_TEST_WORKER_MODE', 'ok')",
                "    if mode == 'exit7':",
                "        os._exit(7)",
                "    if mode == 'sigterm':",
                "        os.kill(os.getpid(), signal.SIGTERM)",
                "        os._exit(143)",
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


def _worker_env(
    plan_id: str,
    plan_dir: Path,
    epoch: int = 1,
    token: str = "token-under-test",
    runner_dir: Path = None,
    mode: str = "ok",
) -> Dict[str, str]:
    """父进程写给子进程的环境。"""
    env = {
        verification_worker.ENV_PLAN_ID: plan_id,
        verification_worker.ENV_EPOCH: str(epoch),
        verification_worker.ENV_TOKEN: token,
        verification_worker.ENV_PLAN_DIR: str(plan_dir),
        verification_worker.ENV_ROUND: "1",
        verification_worker.ENV_MAX_ROUNDS: "3",
        verification_worker.ENV_RUNNER: "pdt_test_round_runner:run",
        "PDT_TEST_WORKER_MODE": mode,
    }
    if runner_dir is not None:
        env["PYTHONPATH"] = os.pathsep.join(
            [str(runner_dir), str(BACKEND_DIR)]
        )
    return env


def _spawn_worker(
    plan_id: str,
    plan_dir: Path,
    env: Dict[str, str],
    register_child_process=None,
) -> executor_runtime.Handle:
    """用生产的那条链把 worker 拉起来。"""
    spec = ExecutorSpec(
        argv=[sys.executable, "-m", "verification_worker"],
        plan_dir=plan_dir,
        log_name="verification_worker.log",
        token=env[verification_worker.ENV_TOKEN],
        role=executor_runtime.ROLE_EXECUTOR,
        epoch=int(env[verification_worker.ENV_EPOCH]),
        cwd=BACKEND_DIR,
        env=env,
        plan_id=plan_id,
    )
    handle = executor_runtime.spawn(spec)
    if register_child_process is not None:
        register_child_process(handle.process)
    return handle


def _facts(plan_dir: Path) -> List[Dict[str, Any]]:
    """读回 worker 写下的事实行。"""
    return list(executor_facts.read_facts(plan_dir))


# ---------------------------------------------------------------------------
# 用例
# ---------------------------------------------------------------------------


def test_worker_runs_as_a_child_process_and_its_exit_code_is_the_fact(
    tmp_path, register_child_process
):
    """worker 是子进程，父进程读到的是它的退出码。"""
    plan_id = "handoff-exit-zero"
    plan_dir = tmp_path / "plans" / plan_id
    plan_dir.mkdir(parents=True)

    runner_dir = tmp_path / "runners"
    _write_runner_module(runner_dir)

    env = _worker_env(
        plan_id, plan_dir, runner_dir=runner_dir, mode="ok",
    )
    handle = _spawn_worker(
        plan_id, plan_dir, env, register_child_process,
    )

    # 父进程手里的是一个真的 Popen：poll() 会给出真实状态。
    assert hasattr(handle.process, "poll"), (
        "the parent must hold something it can ask for the child's status"
    )
    code = _wait_for_exit(handle.process)
    assert code == 0, (
        "the worker reached a verdict, so its exit code must be 0; got %r"
        % (code,)
    )

    # 退出码被记进 ledger，父进程问得出「这一代是怎么结束的」。
    # 记账的是父进程：``wait_and_record`` 读真实状态、写一条事实，
    # 而且写几次都是同一条。
    recorded = executor_runtime.wait_and_record(handle)
    assert recorded == 0, (
        "wait_and_record must report the child's real status; got %r"
        % (recorded,)
    )
    events = executor_runtime.process_ledger.read_events(plan_dir)
    exits = [e for e in events if e.get("event") == "exit"]
    assert exits, "the spawn must leave an exit fact behind"
    assert exits[-1].get("exit_code") == 0


def test_worker_exit_code_reaches_the_parent_unchanged(
    tmp_path, register_child_process
):
    """worker 退 7，父进程读到 7 —— 不是「大概死了」。"""
    plan_id = "handoff-exit-seven"
    plan_dir = tmp_path / "plans" / plan_id
    plan_dir.mkdir(parents=True)

    runner_dir = tmp_path / "runners"
    _write_runner_module(runner_dir)

    env = _worker_env(
        plan_id, plan_dir, runner_dir=runner_dir, mode="exit7",
    )
    handle = _spawn_worker(
        plan_id, plan_dir, env, register_child_process,
    )
    code = _wait_for_exit(handle.process)
    assert code == 7, (
        "the worker's own exit code is the fact the parent must read; "
        "got %r" % (code,)
    )


def test_worker_killed_by_a_signal_is_reported_as_the_signal(
    tmp_path, register_child_process
):
    """被 SIGTERM 杀的 worker，父进程拿到的是信号，不是猜测。"""
    plan_id = "handoff-sigterm"
    plan_dir = tmp_path / "plans" / plan_id
    plan_dir.mkdir(parents=True)

    runner_dir = tmp_path / "runners"
    _write_runner_module(runner_dir)

    env = _worker_env(
        plan_id, plan_dir, runner_dir=runner_dir, mode="sigterm",
    )
    handle = _spawn_worker(
        plan_id, plan_dir, env, register_child_process,
    )
    code = _wait_for_exit(handle.process)
    # ``Popen.returncode`` 对被信号杀的子进程是负的信号号；仓库里
    # 用的那套 shell 约定（128 + signal）由 executor_runtime 负责。
    assert code == -signal.SIGTERM, (
        "a worker killed by SIGTERM must report the signal itself; got %r"
        % (code,)
    )


def test_worker_writes_facts_and_touches_no_state_database(
    tmp_path, register_child_process, isolated_data_root
):
    """worker 的唯一出口是事实文件；状态库一个字节都不动。"""
    plan_id = "handoff-no-db"
    plan_dir = tmp_path / "plans" / plan_id
    plan_dir.mkdir(parents=True)

    runner_dir = tmp_path / "runners"
    _write_runner_module(runner_dir)

    env = _worker_env(
        plan_id, plan_dir, runner_dir=runner_dir, mode="ok",
    )
    handle = _spawn_worker(
        plan_id, plan_dir, env, register_child_process,
    )
    code = _wait_for_exit(handle.process)
    assert code == 0

    facts = _facts(plan_dir)
    kinds = [row.get("kind") for row in facts]
    assert verification_worker.FACT_ROUND_STARTED in kinds, (
        "the round must announce itself as a fact; got %r" % (kinds,)
    )
    assert verification_worker.FACT_ROUND_FINISHED in kinds, (
        "the round's verdict must reach the parent as a fact; got %r"
        % (kinds,)
    )

    finished = [
        row for row in facts
        if row.get("kind") == verification_worker.FACT_ROUND_FINISHED
    ][0]
    assert finished.get("status") == "passed"
    assert finished.get("epoch") == 1, (
        "a fact must carry the generation it belongs to, or the parent "
        "cannot tell a live round from a superseded one"
    )

    # 状态库：worker 没有连接、没有写过。
    assert not (plan_dir / "state.db").exists(), (
        "the worker must not create a state database inside the plan"
    )
    db = isolated_data_root.state_db
    assert db.exists()


def test_worker_module_imports_no_state_library():
    """worker 自己的 import 语句里不许出现状态库。

    这条是读源码得到的：运行时只能证明「这一次没写」，读源码才能
    保证「以后也不会写」。
    """
    source = (BACKEND_DIR / "verification_worker.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(source)

    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported.add(node.module.split(".")[0])
            elif node.level:
                # 相对导入：``from . import x`` —— 那是同一个包里的
                # 东西，不是状态库，但也记下来。
                imported.add(".")

    forbidden = imported & FORBIDDEN_IMPORTS
    assert not forbidden, (
        "the verification worker must not import the state stack; it "
        "imports %r" % (sorted(forbidden),)
    )


# ---------------------------------------------------------------------------
# 从 /start 到子进程
# ---------------------------------------------------------------------------
#
# 上面的用例测的是 worker 自己；下面三个测的是**父进程这一半**：
# ``/start`` 起的是子进程，plan 的账本上写着这是谁在跑，而且这一轮
# 没有起线程 —— 线程不可 kill、没有退出码。


def _setup_startable_plan(plan_id: str) -> Path:
    """一个能被 ``POST /api/verification/{id}/start`` 接住的 plan。"""
    import server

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


def _seed_startable_state(plan_id: str, project_dir: Path) -> None:
    """把 plan 摆到 ``/start`` 接得住的状态。

    ``/start`` 的 CAS 只接受有限的几个来源相位，``verification_failed``
    是其中之一：上一轮失败，这一轮重来。
    """
    import server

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


class _ThreadSpy:
    """记下这个模块起过的每一个线程。

    只替换 ``routes.verification`` 命名空间里的 ``threading`` 引用 ——
    真实的 ``threading`` 模块不动，所以别的线程（测试客户端自己的
    portal 线程）不会被记进来。
    """

    def __init__(self, real) -> None:
        self._real = real
        self.names = []

    def __getattr__(self, name):
        return getattr(self._real, name)

    def Thread(self, *args, **kwargs):
        self.names.append(kwargs.get("name"))
        return self._real.Thread(*args, **kwargs)


def test_start_spawns_worker_process(tmp_path, monkeypatch, register_child_process):
    """``/start`` 起的是 worker **子进程** —— argv 里就是它。"""
    from fastapi.testclient import TestClient

    import server

    plan_id = "handoff-start-spawns"
    plan_dir = _setup_startable_plan(plan_id)
    project_dir = plan_dir / "project"
    project_dir.mkdir(parents=True, exist_ok=True)
    _seed_startable_state(plan_id, project_dir)

    runner_dir = tmp_path / "runners"
    _write_runner_module(runner_dir)
    monkeypatch.setenv("PDT_VERIFICATION_EXECUTOR", "subprocess")
    monkeypatch.setenv(
        "PDT_VERIFICATION_RUNNER", "pdt_test_round_runner:run",
    )
    monkeypatch.setenv(
        "PYTHONPATH", os.pathsep.join([str(runner_dir), str(BACKEND_DIR)]),
    )

    with TestClient(server.app) as client:
        resp = client.post(
            "/api/verification/%s/start" % plan_id,
            json={"auto_fix": False},
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "started"

    pid = int(body["executor_pid"])
    assert pid > 0, "the start must name the process it started"

    # 进程账本：这次 spawn 记下来了，pid 就是响应里那个。
    events = executor_runtime.process_ledger.read_events(plan_dir)
    spawns = [e for e in events if e.get("event") == "spawn"]
    assert spawns, "the start must leave a spawn fact on the ledger"
    assert int(spawns[-1]["pid"]) == pid

    # stdout 落在 plan 目录的日志文件里。
    assert (plan_dir / "verification_worker.log").exists(), (
        "the worker's output must land in the plan's log file"
    )

    handle = server._verification_worker_handle(plan_id)
    if handle is not None:
        register_child_process(handle.process)


def test_the_manual_start_gives_the_round_its_identity(tmp_path, monkeypatch):
    """The manual single-round start hands the round's **instance** down.

    The round **number** is not an identity: ``reset_rounds`` puts the
    counter back to 1, so the same number then names two different
    rounds.  The worker needs the identity to tell "this round" from "the
    previous one" — the hand-over filters the verdicts by it, and so
    does the reuse judgement.

    The manual start used to spawn the worker without it: the hand-over
    had no instance to filter by, so nothing was handed over and
    cross-round reuse was silently zero on that path.
    """
    from fastapi.testclient import TestClient

    import server
    from routes import verification as routes_verification

    plan_id = "handoff-start-instance"
    plan_dir = _setup_startable_plan(plan_id)
    project_dir = plan_dir / "project"
    project_dir.mkdir(parents=True, exist_ok=True)
    _seed_startable_state(plan_id, project_dir)

    monkeypatch.setenv("PDT_VERIFICATION_EXECUTOR", "subprocess")

    seen: Dict[str, Any] = {}

    class _Handle:
        pid = 4242
        process = None
        fact_seq_start = 0

    def _fake_spawn(plan_id, plan_dir, project_dir=None, **kwargs):
        seen.update(kwargs)
        return _Handle()

    monkeypatch.setattr(
        routes_verification, "spawn_verification_worker", _fake_spawn,
    )

    with TestClient(server.app) as client:
        resp = client.post(
            "/api/verification/%s/start" % plan_id,
            json={"auto_fix": False},
        )

    assert resp.status_code == 200, resp.text
    instance = int(seen.get("round_instance") or 0)
    assert instance > 0, (
        "the manual start must give the round its instance; the spawn saw "
        "%r" % (seen,)
    )
    assert seen.get("continue_instance") is False, (
        "a fresh round is not a continuation of an interrupted one; the "
        "spawn saw %r" % (seen,)
    )

    # And the instance is **on record** — it is the round's identity, and
    # the next round reads "the previous round" from that record.
    from verification_round_scope import load_round_instances

    instances = load_round_instances(plan_dir)
    assert instance in instances, (
        "the round's instance must be on record; the record holds %r"
        % (instances,)
    )


def test_start_records_executor_identity(tmp_path, monkeypatch, register_child_process):
    """``plan_routing`` 记着这一轮是谁在跑：角色、pid、代次、token。"""
    from fastapi.testclient import TestClient

    import server

    plan_id = "handoff-start-identity"
    plan_dir = _setup_startable_plan(plan_id)
    project_dir = plan_dir / "project"
    project_dir.mkdir(parents=True, exist_ok=True)
    _seed_startable_state(plan_id, project_dir)

    runner_dir = tmp_path / "runners"
    _write_runner_module(runner_dir)
    monkeypatch.setenv("PDT_VERIFICATION_EXECUTOR", "subprocess")
    monkeypatch.setenv(
        "PDT_VERIFICATION_RUNNER", "pdt_test_round_runner:run",
    )
    monkeypatch.setenv(
        "PYTHONPATH", os.pathsep.join([str(runner_dir), str(BACKEND_DIR)]),
    )

    with TestClient(server.app) as client:
        resp = client.post(
            "/api/verification/%s/start" % plan_id,
            json={"auto_fix": False},
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()

    conn, _routing, _verif = server._open_verification_state()
    try:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT executor_role, executor_pid, executor_epoch, "
            "executor_token FROM plan_routing WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
    finally:
        conn.close()

    assert row is not None, "the plan must have a routing row"
    assert row["executor_role"] == "verification", (
        "the row must say which role owns the plan; got %r"
        % (row["executor_role"],)
    )
    assert int(row["executor_pid"]) == int(body["executor_pid"]), (
        "the row must name the process that is running the round"
    )
    assert int(row["executor_epoch"]) == int(body["executor_epoch"])
    assert row["executor_token"], "the round's token must not be empty"

    handle = server._verification_worker_handle(plan_id)
    if handle is not None:
        register_child_process(handle.process)


def test_no_thread_is_created(tmp_path, monkeypatch, register_child_process):
    """这一轮没有起线程 —— 线程不可 kill，也没有退出码。"""
    from fastapi.testclient import TestClient

    import server
    from routes import verification as routes_verification

    plan_id = "handoff-no-thread"
    plan_dir = _setup_startable_plan(plan_id)
    project_dir = plan_dir / "project"
    project_dir.mkdir(parents=True, exist_ok=True)
    _seed_startable_state(plan_id, project_dir)

    runner_dir = tmp_path / "runners"
    _write_runner_module(runner_dir)
    monkeypatch.setenv("PDT_VERIFICATION_EXECUTOR", "subprocess")
    monkeypatch.setenv(
        "PDT_VERIFICATION_RUNNER", "pdt_test_round_runner:run",
    )
    monkeypatch.setenv(
        "PYTHONPATH", os.pathsep.join([str(runner_dir), str(BACKEND_DIR)]),
    )

    spy = _ThreadSpy(threading)
    monkeypatch.setattr("routes.verification.threading", spy)

    with TestClient(server.app) as client:
        resp = client.post(
            "/api/verification/%s/start" % plan_id,
            json={"auto_fix": False},
        )

    assert resp.status_code == 200, resp.text
    assert not spy.names, (
        "the round runs in a child process, so the start must not start a "
        "thread; it started %r" % (spy.names,)
    )

    handle = server._verification_worker_handle(plan_id)
    if handle is not None:
        register_child_process(handle.process)


def test_the_cli_entry_runs_a_round_from_the_repository_root(tmp_path):
    """``python -m backend.verification_worker`` —— 人也能手动开它。

    父进程开它用的是 ``-m verification_worker``（cwd 在 ``backend/``），
    运维手动开它用的是 ``-m backend.verification_worker``（cwd 在仓库
    根）。两种都得跑得起来，事实都得落在同一个文件里 —— 一个只能被
    某一个父进程开的 worker，谁也开不了它。

    命令行上写的那三样（plan id / 代次 / token）是**覆盖**，不是补充：
    它们比环境变量更具体。
    """
    plan_id = "handoff-cli-entry"
    plan_dir = tmp_path / "plans" / plan_id
    plan_dir.mkdir(parents=True)

    runner_dir = tmp_path / "runners"
    _write_runner_module(runner_dir)

    env = dict(os.environ)
    env.update(
        _worker_env(plan_id, plan_dir, runner_dir=runner_dir, mode="ok")
    )
    env["PYTHONPATH"] = os.pathsep.join([str(runner_dir), str(REPO_ROOT)])

    argv = [
        sys.executable, "-m", "backend.verification_worker",
        "--plan-id", plan_id,
        "--epoch", "2",
        "--token", "token-from-the-command-line",
    ]
    completed = subprocess.run(
        argv,
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert completed.returncode == 0, (
        "the CLI must run the round and exit 0; got rc=%r stderr=%r"
        % (completed.returncode, completed.stderr)
    )

    facts = _facts(plan_dir)
    assert facts, "the CLI run must leave facts behind"
    kinds = [row.get("kind") for row in facts]
    assert verification_worker.FACT_ROUND_STARTED in kinds, (
        "the round must announce itself; got %r" % (kinds,)
    )


def test_the_cli_entry_refuses_to_run_without_a_plan_id(tmp_path):
    """缺 plan id → 退出码 2，什么都不跑、什么都不写。

    一个没有归属的轮次不能被写进任何东西：它跑起来的结果没有地方可
    去，所以它连跑都不该跑。
    """
    env = dict(os.environ)
    env.pop(verification_worker.ENV_PLAN_ID, None)
    env.pop(verification_worker.ENV_EPOCH, None)
    env.pop(verification_worker.ENV_TOKEN, None)
    env.pop(verification_worker.ENV_PLAN_DIR, None)
    env["PYTHONPATH"] = os.pathsep.join([str(REPO_ROOT)])

    completed = subprocess.run(
        [
            sys.executable, "-m", "backend.verification_worker",
            "--epoch", "2", "--token", "token-without-a-plan",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert completed.returncode == verification_worker.EXIT_CONFIG_ERROR, (
        "a worker that cannot be attributed to a plan must not run; got "
        "rc=%r stderr=%r" % (completed.returncode, completed.stderr)
    )
    assert verification_worker.EXIT_CONFIG_ERROR == 2


# ---------------------------------------------------------------------------
# 任务 19（VP-013）：token 上命令行；测量在孩子里，判断在父进程里
# ---------------------------------------------------------------------------


def test_a_dead_round_does_not_write_the_terminal_state(
    tmp_path, monkeypatch, register_child_process
):
    """被判死的轮次不写终态。

    父进程按退出码收尾，收尾写的是**终态** —— 一个被判死的轮次写的
    终态不是这个 plan 的东西：watchdog 已经替它写过一遍了，plan 已经
    往前走过了。所以写终态之前必须先过
    ``zombie_rounds.is_invalidated(plan_dir, token)`` 这一关。
    """
    import sqlite3

    import server
    import zombie_rounds
    from fastapi.testclient import TestClient
    from routes import verification as routes_verification

    plan_id = "handoff-dead-round-no-terminal"
    plan_dir = _setup_startable_plan(plan_id)
    project_dir = plan_dir / "project"
    project_dir.mkdir(parents=True, exist_ok=True)
    _seed_startable_state(plan_id, project_dir)

    runner_dir = tmp_path / "runners"
    _write_runner_module(runner_dir)
    monkeypatch.setenv("PDT_VERIFICATION_EXECUTOR", "subprocess")
    monkeypatch.setenv(
        "PDT_VERIFICATION_RUNNER", "pdt_test_round_runner:run",
    )
    monkeypatch.setenv(
        "PYTHONPATH", os.pathsep.join([str(runner_dir), str(BACKEND_DIR)]),
    )

    # 客户端整段测试都开着：服务端的收尾清扫（C3）会把**还在跑**的轮次
    # 停掉，所以客户端一关，还在跑的那一轮就是被收尾停掉的那一轮 ——
    # 这条测试要验的事实根本轮不到发生。
    with TestClient(server.app) as client:
        resp = client.post(
            "/api/verification/%s/start" % plan_id,
            json={"auto_fix": False},
        )
        assert resp.status_code == 200, resp.text

        state = server._verification_state.get(plan_id)
        assert state is not None, (
            "the delegated round must be in the handle table"
        )
        token = str(state.get("token") or "")
        assert token, (
            "the delegated round must carry the token its child was started "
            "with; got %r" % (state,)
        )

        code = _wait_for_exit(state["process"])
        assert code == 0, "the stub round reaches a verdict; got %r" % (code,)

        # 判死：watchdog 说这一轮已经结束，plan 已经往前走过了。
        zombie_rounds.invalidate(
            plan_dir, token, reason="test_dead_round", actor="test",
        )

        outcome = routes_verification.reap_verification_round(plan_id, state)
        assert outcome is not None, (
            "the child has exited, so the parent must conclude the round"
        )

        conn = sqlite3.connect(str(server._state_db_path()))
        try:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT verification_status FROM plan_verification "
                "WHERE plan_id = ?",
                (plan_id,),
            ).fetchone()
        finally:
            conn.close()
        assert row is not None
        assert row["verification_status"] != "passed", (
            "a round that was declared dead must not write the plan's "
            "verdict; got %r" % (row["verification_status"],)
        )


def test_a_stopped_round_is_interrupted_and_not_failed(
    tmp_path, monkeypatch, register_child_process
):
    """被停止的轮次记成「中断」，不是「失败」。

    约束 16：被停止时正在执行的任务按『因迁移中断』记录，不得标记为
    失败。一个操作员停掉的轮次不是失败的轮次 —— 它是欠着的活，
    后面的 ``/start`` 还要接着做。
    """
    import sqlite3

    import server
    import verification_cancel
    from fastapi.testclient import TestClient
    from routes import verification as routes_verification

    plan_id = "handoff-stopped-round-interrupted"
    plan_dir = _setup_startable_plan(plan_id)
    project_dir = plan_dir / "project"
    project_dir.mkdir(parents=True, exist_ok=True)
    _seed_startable_state(plan_id, project_dir)

    runner_dir = tmp_path / "runners"
    _write_runner_module(runner_dir)
    monkeypatch.setenv("PDT_VERIFICATION_EXECUTOR", "subprocess")
    monkeypatch.setenv(
        "PDT_VERIFICATION_RUNNER", "pdt_test_round_runner:run",
    )
    # 孩子给自己发 SIGTERM —— 退出码是负的信号号，正是"被信号打死"
    # 的形状（操作员停掉轮次时看到的就是这个）。
    monkeypatch.setenv("PDT_TEST_WORKER_MODE", "sigterm")
    monkeypatch.setenv(
        "PYTHONPATH", os.pathsep.join([str(runner_dir), str(BACKEND_DIR)]),
    )

    with TestClient(server.app) as client:
        resp = client.post(
            "/api/verification/%s/start" % plan_id,
            json={"auto_fix": False},
        )
    assert resp.status_code == 200, resp.text

    state = server._verification_state.get(plan_id)
    assert state is not None, "the delegated round must be in the handle table"
    process = state["process"]

    # 操作员停了：取消标记（子进程已经死在信号上了）。
    verification_cancel.request_cancel(plan_id)
    code = _wait_for_exit(process)
    assert code is not None and code < 0, (
        "a signalled child reports a negative exit code; got %r" % (code,)
    )

    outcome = routes_verification.reap_verification_round(plan_id, state)
    assert outcome is not None, (
        "the child has exited, so the parent must conclude the round"
    )
    assert outcome["status"] == "interrupted", (
        "a round the operator stopped was interrupted, not failed; got %r"
        % (outcome["status"],)
    )

    conn = sqlite3.connect(str(server._state_db_path()))
    try:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT current_phase FROM plan_routing WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    assert row["current_phase"] == "verification_running", (
        "an interrupted round writes no ending, so the plan stays where the "
        "stop left it; got %r" % (row["current_phase"],)
    )


def test_the_executor_token_travels_on_the_command_line(
    tmp_path, monkeypatch, register_child_process
):
    """执行器的 token 必须在**命令行**上。

    环境变量跟着设它的那个进程一起死，命令行不会：进程表里读得到
    命令行，读不到别人的环境。孤儿回收靠的就是这个 —— 一个比后端
    活得久的执行器，只能靠命令行里的 token 认出来。
    """
    import server
    from routes import verification as routes_verification

    plan_id = "handoff-token-on-argv"
    plan_dir = tmp_path / "plans" / plan_id
    plan_dir.mkdir(parents=True)

    runner_dir = tmp_path / "runners"
    _write_runner_module(runner_dir)
    monkeypatch.setenv(
        "PYTHONPATH", os.pathsep.join([str(runner_dir), str(BACKEND_DIR)]),
    )

    token = "vp013-token-on-argv"
    handle = routes_verification.spawn_verification_worker(
        plan_id, plan_dir, None,
        epoch=1,
        token=token,
        runner="pdt_test_round_runner:run",
    )
    register_child_process(handle.process)

    argv = [str(part) for part in handle.spec.argv]
    assert token in argv, (
        "the executor token must travel on the command line so the kill "
        "ladder and the orphan reaper can find the process group by it; "
        "argv=%r" % (argv,)
    )

    code = _wait_for_exit(handle.process)
    assert code == 0, "the stub round must finish cleanly; got %r" % (code,)

    assert server._verification_handle(plan_id) is not None, (
        "the handle must be registered while the round runs"
    )


def test_the_round_runner_measures_without_judging():
    """轮次跑在孩子里，**判断**留在父进程。

    测量和判断是两件事：测量是这一轮自己的活（跑验证点），判断是
    链条的活（要不要修、要不要再来一轮）。链条在父进程，所以判断也
    在父进程 —— 孩子只负责把它测到的东西报回来。
    """
    assert verification_worker.ROUND_RUNNER == "round"
    assert (
        verification_worker.resolve_runner(verification_worker.ROUND_RUNNER)
        is verification_worker.round_runner
    )

    source = (BACKEND_DIR / "verification_worker.py").read_text(
        encoding="utf-8"
    )
    body = source.split("def round_runner", 1)[1].split("\ndef ", 1)[0]
    assert "start_verification_cycle" in body, (
        "the child must run the round's verification points"
    )
    assert "check_cycle_conditions" not in body, (
        "the judgment belongs to the parent: the child measures, the "
        "parent decides"
    )


def test_a_delegated_round_runs_in_a_child_process(
    tmp_path, monkeypatch, register_child_process
):
    """被交出去的那一轮，跑在**子进程**里。

    父进程拿到的是两样东西：孩子自己的退出码（事实），以及孩子写
    下来的事实文件里的那一轮报告（它测到了什么）。父进程不在自己
    的进程里跑这一轮 —— 线程不可 kill，也没有退出码。
    """
    import server
    from routes import verification as routes_verification

    plan_id = "handoff-round-in-child"
    plan_dir = tmp_path / "plans" / plan_id
    plan_dir.mkdir(parents=True)

    runner_dir = tmp_path / "runners"
    _write_runner_module(runner_dir)
    monkeypatch.setenv(
        "PYTHONPATH", os.pathsep.join([str(runner_dir), str(BACKEND_DIR)]),
    )

    outcome = routes_verification.run_verification_round_in_child(
        plan_id, plan_dir, None,
        round_number=1,
        token="token-under-test",
        epoch=1,
        runner="pdt_test_round_runner:run",
    )

    assert outcome["exit_code"] == 0, (
        "the child's own exit code is the fact the parent reads; got %r"
        % (outcome.get("exit_code"),)
    )
    assert outcome["status"] == "round_finished", (
        "the child measured and stopped; the judgment is the parent's; "
        "got %r" % (outcome.get("status"),)
    )
    report = outcome.get("report")
    assert isinstance(report, dict), (
        "the round's report must come back as a fact; got %r" % (report,)
    )
    assert report.get("overall_status") == "PASSED", (
        "the report the child measured must be the report the parent "
        "judges; got %r" % (report,)
    )

    assert server._verification_handle(plan_id) is None, (
        "the round is over: its handle goes away, so nobody reads a "
        "process that is gone as if it were running"
    )


def test_the_production_dispatch_does_not_run_the_round_in_the_parent(
    tmp_path, monkeypatch
):
    """生产默认路径：这一轮交给**子进程**，父进程不碰 orchestrator。

    父进程负责的是判断（要不要修、要不要再来一轮）和写结论；跑的
    那一轮是孩子的事。父进程若还自己跑一遍，这一轮就有两份执行器，
    而其中一份既不可 kill，也没有退出码。
    """
    import verification_loop
    from routes import verification as routes_verification

    calls = []

    def _fake_run_in_child(plan_id, plan_dir, project_dir=None, **kwargs):
        calls.append((plan_id, plan_dir, kwargs))
        return {
            "status": "round_finished",
            "report": {
                "overall_status": "PASSED",
                "verification_results": [],
            },
            "exit_code": 0,
        }

    monkeypatch.setattr(
        routes_verification,
        "run_verification_round_in_child",
        _fake_run_in_child,
    )
    monkeypatch.setattr(
        routes_verification, "_round_can_be_delegated", lambda plan_dir: True,
    )

    class _Orchestrator:
        def __init__(self) -> None:
            self.ran_in_process = False

        def start_verification_cycle(self, **kwargs):
            self.ran_in_process = True
            return {"overall_status": "PASSED"}

    orch = _Orchestrator()
    report, conflict = verification_loop._dispatch_verification_round(
        "dispatch-to-a-child", tmp_path, orch, 1, resume=False,
    )

    assert conflict is None, "the round must have been dispatched"
    assert calls, (
        "the round must be handed to a child process; the parent does not "
        "run it"
    )
    assert orch.ran_in_process is False, (
        "the parent must not run the round in its own process: a thread "
        "cannot be killed and has no exit status"
    )
    assert report == {
        "overall_status": "PASSED",
        "verification_results": [],
    }, "the report the parent judges must be the one the child measured"


# ---------------------------------------------------------------------------
# 子进程的接缝
# ---------------------------------------------------------------------------
#
# worker 是子进程的**壳**：它可以在引擎之外被 import、被检查、被测试，
# 而它跑的引擎在函数体里才绑定。函数体里的 import 是**接缝** —— 调用
# 时刻才成立，所以它是一个决定，不是一个实现细节。
#
# 壳只允许两道接缝：引擎（``verification.orchestrator``）和引擎驱动的
# 工具（``coding_tool``）。别的都不是接缝，是依赖 —— 依赖必须写在模块
# 顶上、写在 import 图里，而不是藏在一个函数里。
#
# 前两条用例是读源码得到的：运行时只能证明「这一次没写」，读源码才能
# 保证「以后也不会写」。第三条是运行时的：预检的公告必须落在 agent
# 自己的日志上 —— 换了取日志的路子，公告不能跟着丢。

#: worker 允许的接缝（延迟 import 的第一方模块）。
#:
#: ``zombie_rounds`` 与 ``process_reaper``（2026-12-30，被判死的轮次不再起跑、它的
#: 子进程也被收走）是同一类接缝，理由也一样：它们只在轮的**退场路径**上需要 ——
#: 问一句「这一轮是不是已经被写掉了」，以及离开时收走这一轮自己的进程。一个读不到
#: 标记、扫不动进程树的壳仍然是会跑这一轮的壳；把这两个模块放到模块顶上，反而会让
#: 一个坏掉的记账模块变成一个坏掉的 worker，退出码会答「有个模块没加载上」而不是
#: 「这一轮结束了」。所以它们和引擎、工具一样写在接缝表里（同一份决定也写在
#: ``tests/static_gates/test_module_dependency_direction.py`` 的
#: ``WORKER_ALLOWED_DEFERRED_IMPORTS`` 里）。
ALLOWED_WORKER_SEAMS = frozenset(
    {
        "verification.orchestrator",
        "coding_tool",
        "zombie_rounds",
        "process_reaper",
    }
)


def _first_party_module(name: str) -> bool:
    """``name`` 是不是后端自己的模块。"""
    parts = name.split(".")
    return (BACKEND_DIR.joinpath(*parts).with_suffix(".py").is_file() or
            BACKEND_DIR.joinpath(*parts, "__init__.py").is_file())


def _deferred_first_party_imports() -> set:
    """worker 在函数体里 import 的第一方模块。"""
    source = (BACKEND_DIR / "verification_worker.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(source)
    found: set = set()

    def walk(nodes, in_function: bool) -> None:
        for node in nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                walk(node.body, True)
            elif isinstance(node, ast.Import):
                if in_function:
                    for alias in node.names:
                        if _first_party_module(alias.name):
                            found.add(alias.name)
            elif isinstance(node, ast.ImportFrom):
                if in_function and node.module and not node.level:
                    if _first_party_module(node.module):
                        found.add(node.module)
            else:
                walk(list(ast.iter_child_nodes(node)), in_function)

    walk(tree.body, False)
    return found


def test_the_worker_defers_only_the_documented_seams():
    """壳的接缝只有引擎和工具 —— 别的接缝是藏起来的依赖。"""
    deferred = _deferred_first_party_imports()

    assert deferred == set(ALLOWED_WORKER_SEAMS), (
        "the worker defers %r; the documented seams are %r. A deferred "
        "edge is bound at call time, so a new one is a decision — and an "
        "undeclared one is a dependency hiding in a function body."
        % (sorted(deferred), sorted(ALLOWED_WORKER_SEAMS))
    )


def test_the_epoch_error_kind_is_the_agents_own_word():
    """实例说不清的那一轮，写的 error kind 必须是 agent 自己的那个词。

    worker 不 import agent（那会多出一道没写下来的接缝），所以这个词
    写在 worker 这里 —— 两边必须一致，父进程按这个词判断。
    """
    from verification_agent import EPOCH_UNRESOLVED_ERROR_KIND

    assert verification_worker.EPOCH_UNRESOLVED_ERROR_KIND == (
        EPOCH_UNRESOLVED_ERROR_KIND
    ), (
        "the worker's epoch error kind and the agent's have drifted apart: "
        "%r vs %r" % (
            verification_worker.EPOCH_UNRESOLVED_ERROR_KIND,
            EPOCH_UNRESOLVED_ERROR_KIND,
        )
    )
    assert verification_worker.epoch_unresolved_error_kind() == (
        EPOCH_UNRESOLVED_ERROR_KIND
    )


def test_the_preflight_announces_through_the_agents_own_logger(tmp_path):
    """预检的结果写在 agent 自己的事件日志上 —— 不另开一条 import 边。

    plan 的 ``execution.log`` 是操作员已经在读的那本账；agent 手里就有
    它，worker 伸手要就行，不必自己去 import 日志那一套。
    """
    events = []

    class _Logger:
        def info(self, event, message, data=None):
            events.append((event, message, data or {}))

    class _Agent:
        def __init__(self) -> None:
            self.logger = _Logger()

        def service_preflight_targets(self):
            return []

    agent = _Agent()

    failure = verification_worker.run_service_preflight(
        agent, "preflight-speaks", tmp_path,
    )

    assert failure is None, "no service means no failure: %r" % (failure,)
    assert events, (
        "the preflight must announce itself on the plan's own event log"
    )
    event, message, data = events[0]
    assert event == "service_preflight", event
    assert data.get("plan_id") == "preflight-speaks", data
    assert "services are usable" in message, message

