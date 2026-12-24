"""执行器交棒不判死：执行器把计划交给验证轮，交棒的那一段没有人被判死。

这一份补的是三条真实流程里的第三条
------------------------------------

* 首启全链 —— ``test_full_plan_lifecycle_on_8001.py``；
* backend 重启重放 —— ``test_execution_status_restart_e2e.py``；
* **执行器交棒不判死** —— 就是这一份。

交棒是什么
------------

执行器把计划做完之后，计划交给验证轮。这中间有两个身份：

* **交棒之前**：``plan_routing.executor_role = 'execution'``，那个执行器的
  进程**已经退出了**（它把活干完了，它当然要退出）；
* **交棒之后**：``plan_routing.executor_role = 'verification'``，验证轮是
  此刻真正拥有这个计划的执行器。

危险的地方在于中间那一段：执行器**已经不在了**，而计划此刻正被交给别人。
一个只看见「执行器没了」的父亲进程，会把这个计划判死 —— 写一个推断出来的
终态，把一个正在被验证的计划说成失败了。这��份要钉住的就是：**交棒的那一段
里，没有任何人被判死**。

现场是真的
----------

* **真后端** —— ``backend.server`` 的真进程（不是 ``TestClient``），监听内核
  选的空闲端口，状态库与计划树都在临时目录里；
* **真 HTTP** —— ``POST /api/verification/{id}/start``；
* **真 CLI** —— ``python -m backend.cli verification verify <id>``，它自己
  通过 ``PDT_API_BASE_URL`` 找到上面那个后端并发请求；
* **真子进程** —— 验证轮跑在**真的子进程**里（``verification_worker``），轮跑
  的是仓库自己的**测量那一半**（``verification_worker.round_runner``）：它真的
  去看这个计划的任务清单，真的把结果**写进事实行**
  （``executor_facts.jsonl``），然后真的退出。事实行是子进程唯一能对计划说
  话的方式。计划的任务清单是空的，于是这一轮量到的是「没有任务可量」——这是
  仓库自己的行为，不是这里替身出来的。

这里没有替身：轮的身份、事实的通道、父亲的判决，全都是真的。

被钉住的东西
------------

1. **相位与主人一起换。** 交棒的窗口里（轮还在跑），``plan_routing`` 上
   ``current_phase`` 已经是 ``verification_running``，而 ``executor_role``
   已经是 ``'verification'``、``executor_pid`` 已经是**验证轮那个活着的子
   进程**。相位说「在验证」、主人说「验证轮」，两句话不打架；交棒之前那个已
   经退出的执行器，不再是计划的主人。
2. **没有人被判死。** ``state_audit`` 里没有任何一行写着「推断出一个终态」
   （``"inferred": "terminal"``）或者「执行器退出了」（``executor_exited``）。
   计划也没有因为那个死掉的执行器而落到失败相位上。
3. **事实通道是真的。** 轮写下的事实行在 ``executor_facts.jsonl`` 里，``seq``
   严格递增，每一行都带着轮自己的代次（``epoch``）。
4. **重启不重放。** 后端真的重启一遍之后，事实行**没有多出**一行（重启没有
   把这一轮再跑一遍），已经落库的判决**没有被写第二遍**，
   ``plan_routing.last_applied_seq`` 没有往回走。

复跑
----

::

    cd backend && .venv/bin/python3 -m pytest \\
        tests/e2e/test_executor_handoff_to_verification_e2e.py -q --timeout=900
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from tests.fixtures.authority_harness import insert_plan_routing_row


# ``e2e`` 只说明它是「真进程」的那一类；``time_sensitive`` **不能**加 ——
# 两个 pytest.ini 的 addopts 都写着 ``-m "not time_sensitive"``，带上它这份
# 文件在默认门禁下会被静默地不收集。
pytestmark = [pytest.mark.e2e]


BACKEND_DIR = Path(__file__).resolve().parents[2]
PROJECT_ROOT = BACKEND_DIR.parent

#: 后端子进程必须跑在装了这套依赖的解释器上。没有 ``backend/.venv`` 的检出
#: （新工作树、容器）不能变成「起不来服务器的红」—— 退回当前解释器。
_VENV_PYTHON = BACKEND_DIR / ".venv" / "bin" / "python3"
VENV_PYTHON = _VENV_PYTHON if _VENV_PYTHON.exists() else Path(sys.executable)

#: 每个 ``/api/*`` 请求都要带这个头（``backend/request_guard.py``）。
REQUEST_HEADERS = {
    "X-PDT-Request": "1",
    "Content-Type": "application/json",
}

#: 后端最多用多久回答就绪探针。
READY_TIMEOUT_SECONDS = 90.0

#: 交棒的窗口最多等多久（秒）。窗口是「轮在跑」的那一段时间，轮跑完窗口
#: 就关了。
HANDOFF_WINDOW_SECONDS = 60.0


# ---------------------------------------------------------------------------
# 端口、HTTP、进程
# ---------------------------------------------------------------------------


def _free_port() -> int:
    """绑一个空闲的回环端口，把号交回来。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _utcnow_iso() -> str:
    return (
        datetime.now(tz=timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _http_json(
    method: str,
    url: str,
    body: Optional[Dict[str, Any]] = None,
) -> Tuple[int, Any]:
    """一次 HTTP 请求；``(status, 解出来的 body)``。"""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    for key, value in REQUEST_HEADERS.items():
        request.add_header(key, value)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            status = response.status
            raw = response.read()
    except urllib.error.HTTPError as exc:
        status = exc.code
        raw = exc.read()
    try:
        return status, json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return status, raw.decode("utf-8", "replace")


def _wait_for_server(base_url: str, timeout: float = READY_TIMEOUT_SECONDS) -> None:
    """等 ``GET /health`` 回答 2xx。"""
    deadline = time.time() + timeout
    last_exc: Optional[Exception] = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/health", timeout=2) as resp:
                if 200 <= resp.status < 300:
                    return
        except (urllib.error.URLError, ConnectionResetError, OSError) as exc:
            last_exc = exc
        time.sleep(0.2)
    raise RuntimeError(
        f"the backend at {base_url} did not come up in {timeout}s; last={last_exc!r}"
    )


def _spawn_executor_process() -> subprocess.Popen:
    """起一个**真的**进程当「刚干完活的执行器」。

    这个进程存在的意义是：它的 pid 会被写进 ``plan_routing.executor_pid``，
    然后它会被杀掉。所以交棒的时候，计划的旧主人**真的已经不在了** ——
    不是「据说不在了」。
    """
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(300)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _kill_and_reap(proc: subprocess.Popen) -> None:
    """把这个执行器杀掉，并且确认它真的没了。"""
    if proc.poll() is not None:
        return
    proc.send_signal(signal.SIGKILL)
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:  # pragma: no cover — 杀不掉是不该发生的
        proc.kill()
        proc.wait(timeout=15)


def _pid_is_gone(pid: int) -> bool:
    """这个 pid 是不是真的没有进程了。"""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:  # pragma: no cover — 别人的进程，不算「没了」
        return False
    return False


# ---------------------------------------------------------------------------
# 计划的目录与状态
# ---------------------------------------------------------------------------


def _write_plan_dir(plans_dir: Path, plan_id: str) -> Path:
    """写出计划在磁盘上的最小形状。"""
    plan_dir = plans_dir / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "tasks.json").write_text(
        json.dumps({"tasks": []}), encoding="utf-8"
    )
    (plan_dir / "interview.json").write_text(
        json.dumps({"requirement": "the handoff e2e fixture"}),
        encoding="utf-8",
    )
    (plan_dir / "plan_state.json").write_text(
        json.dumps({
            "plan_id": plan_id,
            "current_phase": "executing",
            "completed_phases": [],
            "review_rounds": {"prd": 0, "arch": 0, "test": 0},
            "flags": {},
            "verification": {"status": "pending", "round": 0, "max_rounds": 3},
        }),
        encoding="utf-8",
    )
    return plan_dir


def _seed_state(
    state_db: Path,
    plan_id: str,
    *,
    executor_pid: int,
    executor_epoch: int = 7,
) -> None:
    """把计划摆到「执行器刚干完活、准备交棒」的那一秒。

    摆的是**权威表自己的形状**：``executor_role='execution'``、一个**真的已经
    退出**的执行器 pid、还有一个代次。验证轮的启动只接受有限几个来源相位，
    ``executing`` 是其中之一。

    ``plan_routing`` 这一行由权威测试夹具写（``insert_plan_routing_row``）——
    仓库里有一条静态门禁：除了那一个夹具，谁都不许自己手写权威行。
    """
    if str(BACKEND_DIR) not in sys.path:
        sys.path.insert(0, str(BACKEND_DIR))
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate

    state_db.parent.mkdir(parents=True, exist_ok=True)
    now = _utcnow_iso()
    conn = open_db(state_db)
    try:
        migrate(conn)
        insert_plan_routing_row(
            conn,
            plan_id,
            replace=True,
            current_phase="executing",
            version=3,
            completed_phases="[]",
            executor_role="execution",
            executor_pid=int(executor_pid),
            executor_epoch=int(executor_epoch),
            executor_token="token-of-the-executor-that-finished",
            executor_started_at=now,
            lease_expires_at="2099-01-01T00:00:00Z",
        )
        conn.execute(
            "INSERT OR REPLACE INTO plan_verification "
            "(plan_id, verification_status, round, max_rounds, updated_at) "
            "VALUES (?, ?, 0, 3, ?)",
            (plan_id, "pending", now),
        )
        conn.commit()
    finally:
        conn.close()


def _set_project_dir(state_db: Path, plan_id: str, project_dir: Path) -> None:
    """给计划一个工作目录 —— 没有它，验证轮没有地方可跑。"""
    if str(BACKEND_DIR) not in sys.path:
        sys.path.insert(0, str(BACKEND_DIR))
    from state_machine.db.connection import open as open_db

    conn = open_db(state_db)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO plan_execution "
            "(plan_id, attempt_count, project_dir, updated_at) "
            "VALUES (?, 0, ?, ?)",
            (plan_id, str(project_dir), _utcnow_iso()),
        )
        conn.commit()
    finally:
        conn.close()


def _routing_row(state_db: Path, plan_id: str) -> Dict[str, Any]:
    """读回计划在权威表上的那一行。"""
    if str(BACKEND_DIR) not in sys.path:
        sys.path.insert(0, str(BACKEND_DIR))
    from state_machine.db.connection import open as open_db

    conn = open_db(state_db)
    try:
        cur = conn.execute(
            "SELECT current_phase, version, executor_role, executor_pid, "
            "executor_epoch, executor_token, lease_expires_at, "
            "last_applied_seq FROM plan_routing WHERE plan_id = ?",
            (plan_id,),
        )
        names = [d[0] for d in cur.description]
        row = cur.fetchone()
        return {} if row is None else dict(zip(names, row))
    finally:
        conn.close()


def _audit_rows(state_db: Path, plan_id: str) -> List[Dict[str, Any]]:
    """读回这个计划的审计行 —— 谁在什么时候写了什么。"""
    if str(BACKEND_DIR) not in sys.path:
        sys.path.insert(0, str(BACKEND_DIR))
    from state_machine.db.connection import open as open_db

    conn = open_db(state_db)
    try:
        cur = conn.execute(
            "SELECT ts, actor_role, epoch, outcome, reason_code, detail "
            "FROM state_audit WHERE plan_id = ? ORDER BY rowid",
            (plan_id,),
        )
        names = [d[0] for d in cur.description]
        return [dict(zip(names, row)) for row in cur.fetchall()]
    finally:
        conn.close()


def _verification_row(state_db: Path, plan_id: str) -> Dict[str, Any]:
    """读回验证轮落库的那一行（判决就在这里）。"""
    if str(BACKEND_DIR) not in sys.path:
        sys.path.insert(0, str(BACKEND_DIR))
    from state_machine.db.connection import open as open_db

    conn = open_db(state_db)
    try:
        row = conn.execute(
            "SELECT verification_status, round, max_rounds, results "
            "FROM plan_verification WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
        return {} if row is None else {
            "verification_status": row[0],
            "round": row[1],
            "max_rounds": row[2],
            "results": row[3],
        }
    finally:
        conn.close()


def _ledger_spawn_pid(plan_dir: Path) -> Optional[int]:
    """读回进程台账里记着的那一次「拉起」——验证轮那个子进程的 pid。

    台账是计划自己的记录：谁起了它、起了几个、后来怎样。读它是因为
    「验证轮跑在一个真的子进程里」这句话必须有一个可核对的东西，而不是
    一句说法。
    """
    ledger = plan_dir / "process_ledger.jsonl"
    if not ledger.exists():
        return None
    for line in ledger.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        if str(record.get("event") or "") != "spawn":
            continue
        try:
            return int(record.get("pid"))
        except (TypeError, ValueError):
            continue
    return None


def _facts(plan_dir: Path) -> List[Dict[str, Any]]:
    """读回子进程写下的事实行。"""
    if str(BACKEND_DIR) not in sys.path:
        sys.path.insert(0, str(BACKEND_DIR))
    import executor_facts

    path = plan_dir / executor_facts.FACTS_FILENAME
    if not path.exists():
        return []
    rows: List[Dict[str, Any]] = []
    for row in executor_facts.read_facts(plan_dir):
        if isinstance(row, dict):
            rows.append(row)
    return rows


# ---------------------------------------------------------------------------
# 后端进程
# ---------------------------------------------------------------------------


def _boot(workdir: Path) -> Tuple[str, subprocess.Popen, Any]:
    """起一个真的 ``backend.server`` 子进程，返回 ``(base_url, proc, 日志句柄)``。

    环境变量就是种子与后端之间的全部约定：

    * ``PDT_STATE_DB_PATH`` / ``PDT_PLANS_DIR`` —— 状态库与计划树都在
      ``workdir`` 里，不是仓库里的那一份；
    * ``PDT_VERIFICATION_EXECUTOR=subprocess`` —— 这一轮跑在**子进程**里；
    * ``PDT_PROVIDER_MODE=inherit`` —— 后端启动时要去问 CC Switch，拿不到就
      直接拒绝启动；这个后端只回答状态问题，不该需要一支 provider 队伍；
    * ``PDT_ORPHAN_REAPER=0`` —— 开机扫描全机器的孤儿进程，在 busy 的机器上
      要一分钟，而请求守卫的自检 60 秒就会把开机杀掉；
    * ``PYTEST_CURRENT_TEST`` —— 产品自己问「这个进程可以动这台机器吗」，
      测试进程不可以。
    """
    state_db = workdir / "state.db"
    plans_dir = workdir / "plans"
    for directory in (plans_dir, workdir / "backups", workdir / "logs"):
        directory.mkdir(parents=True, exist_ok=True)

    port = _free_port()
    env = dict(os.environ)
    env.update({
        "PDT_STATE_DB_PATH": str(state_db),
        "PDT_PLANS_DIR": str(plans_dir),
        "PDT_HOST": "127.0.0.1",
        "PDT_PORT": str(port),
        "PDT_DEBUG_ROUTES": "1",
        "PDT_ALLOWED_HOSTS": "127.0.0.1,localhost,testserver",
        "PDT_PROVIDER_MODE": "inherit",
        "PDT_PROVIDER_CAPACITY_FILE": str(workdir / "absent-capacity.yaml"),
        "PDT_ORPHAN_REAPER": "0",
        "PYTEST_CURRENT_TEST": "e2e-handoff",
        "PDT_VERIFICATION_EXECUTOR": "subprocess",
        "PYTHONPATH": os.pathsep.join([
            str(BACKEND_DIR), str(PROJECT_ROOT),
            env.get("PYTHONPATH", ""),
        ]),
    })
    env.pop("ANTHROPIC_BASE_URL", None)

    log_handle = (workdir / "logs" / f"server-{port}.log").open("wb")
    proc = subprocess.Popen(
        [str(VENV_PYTHON), "-m", "backend.server"],
        cwd=str(PROJECT_ROOT),
        env=env,
        stdout=log_handle,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    base_url = f"http://127.0.0.1:{port}"
    try:
        _wait_for_server(base_url)
    except Exception:
        proc.kill()
        proc.wait(timeout=10)
        log_handle.close()
        raise
    return base_url, proc, log_handle


def _teardown(proc: subprocess.Popen, log_handle: Any) -> None:
    """把后端停掉：先 SIGTERM（让 lifespan 走完关机那条路），再 SIGKILL。"""
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)
    finally:
        try:
            log_handle.close()
        except Exception:  # noqa: BLE001 — 关一个日志句柄不会失败
            pass


def _run_cli(
    base_url: str, plan_id: str, workdir: Path,
    *, reopen_completed: bool = False,
) -> subprocess.CompletedProcess:
    """走**真的 CLI 入口**启动这一轮验证。

    ``python -m backend.cli verification verify <plan_id>`` 自己通过
    ``PDT_API_BASE_URL`` 找到后端，自己发 ``POST
    /api/verification/{id}/start``。CLI 与 HTTP 之间没有替身。

    ``reopen_completed`` 把 ``--reopen-completed`` 传给 CLI：已经收尾的
    计划默认被 409 ``plan_completed`` 拒绝，只有显式 opt-in 才重新打开。
    """
    env = dict(os.environ)
    env.update({
        "PDT_API_BASE_URL": base_url,
        "PDT_PORT": base_url.rsplit(":", 1)[-1],
        "PYTHONPATH": os.pathsep.join([
            str(BACKEND_DIR), str(PROJECT_ROOT), env.get("PYTHONPATH", ""),
        ]),
    })
    command = [
        str(VENV_PYTHON), "-m", "backend.cli", "verification", "verify", plan_id,
    ]
    if reopen_completed:
        command.append("--reopen-completed")
    return subprocess.run(
        command,
        cwd=str(PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def handoff_workdir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """这一份文件自己的数据根：状态库、计划树、替身轮都在里面。"""
    root = tmp_path_factory.mktemp("executor_handoff_e2e_")
    return root


@pytest.fixture
def server(handoff_workdir: Path):
    """起一个后端，用完把它停掉。"""
    base_url, proc, log_handle = _boot(handoff_workdir)
    try:
        yield base_url, proc, handoff_workdir
    finally:
        _teardown(proc, log_handle)


# ---------------------------------------------------------------------------
# 用例
# ---------------------------------------------------------------------------


def test_the_handoff_switches_the_phase_and_the_owner_together(
    server,
) -> None:
    """交棒的窗口里：相位说「在验证」，主人说「验证轮」。

    交棒之前，那个执行器**已经退出了**（它把活干完了）。所以窗口里必须看
    到的是新主人 —— 验证轮那个**活着**的子进程 —— 而不是那个已经不在的执行
    器。相位与主人不打架，是这一段唯一的合同。
    """
    base_url, _proc, workdir = server
    plan_id = "e2e-handoff-window"
    state_db = workdir / "state.db"
    plans_dir = workdir / "plans"

    executor = _spawn_executor_process()
    try:
        _write_plan_dir(plans_dir, plan_id)
        _seed_state(state_db, plan_id, executor_pid=executor.pid)
        project_dir = workdir / "project"
        project_dir.mkdir(parents=True, exist_ok=True)
        _set_project_dir(state_db, plan_id, project_dir)

        # 执行器干完活了 —— 它退出，计划才交棒。
        _kill_and_reap(executor)
        assert _pid_is_gone(executor.pid), (
            "the executor that hands the plan over must really be gone; "
            "the handoff would mean nothing while it is still running"
        )

        cli = _run_cli(base_url, plan_id, workdir)
        assert cli.returncode == 0, (
            f"the CLI entry refused the handoff: rc={cli.returncode}\n"
            f"stdout={cli.stdout}\nstderr={cli.stderr}"
        )

        # 交棒的窗口：轮还在跑。窗口里读到的那一行，就是交棒的那一秒。
        deadline = time.time() + HANDOFF_WINDOW_SECONDS
        row: Dict[str, Any] = {}
        worker_pid: Optional[int] = None
        while time.time() < deadline:
            row = _routing_row(state_db, plan_id)
            worker_pid = _ledger_spawn_pid(plans_dir / plan_id)
            if (
                row.get("current_phase") == "verification_running"
                and row.get("executor_role") == "verification"
                and worker_pid is not None
            ):
                break
            time.sleep(0.2)
        else:
            raise AssertionError(
                "the handoff window was never observed; the routing row is "
                f"{row!r} and the audit trail is {_audit_rows(state_db, plan_id)!r}"
            )

        assert row["current_phase"] == "verification_running", (
            f"the phase must say the plan is being verified; got {row!r}"
        )
        assert row["executor_role"] == "verification", (
            "the owner of the plan must be the verification round, not the "
            f"executor that handed the plan over; got {row!r}"
        )
        assert row["executor_pid"] != executor.pid, (
            "the executor that handed the plan over is not the owner any "
            f"more; got {row!r} (its pid was {executor.pid})"
        )
        assert int(row["executor_epoch"]) > 7, (
            "the handoff must be a new generation — the round that took over "
            f"is not the executor that gave the plan away; got {row!r}"
        )

        # 新主人是真的活着：验证轮跑在**真的子进程**里，进程台账记着它。
        assert worker_pid is not None, (
            "the round must run in a child process the ledger knows about"
        )
        assert not _pid_is_gone(worker_pid), (
            f"the verification round's own process must be alive; pid "
            f"{worker_pid} is gone"
        )
    finally:
        _kill_and_reap(executor)


def test_the_handoff_does_not_judge_the_dead_executor_dead(
    server,
) -> None:
    """交棒的那一段里，审计行里没有一行写着「推断出一个终态」。

    死掉的是**执行器**，不是计划。一个只看见「执行器没了」的父亲进程会把
    计划判死；这一份要证明的是：它没有。
    """
    base_url, _proc, workdir = server
    plan_id = "e2e-handoff-not-dead"
    state_db = workdir / "state.db"
    plans_dir = workdir / "plans"

    executor = _spawn_executor_process()
    try:
        _write_plan_dir(plans_dir, plan_id)
        _seed_state(state_db, plan_id, executor_pid=executor.pid)
        project_dir = workdir / "project"
        project_dir.mkdir(parents=True, exist_ok=True)
        _set_project_dir(state_db, plan_id, project_dir)
        _kill_and_reap(executor)

        cli = _run_cli(base_url, plan_id, workdir)
        assert cli.returncode == 0, (
            f"the CLI entry refused the handoff: rc={cli.returncode}\n"
            f"stdout={cli.stdout}\nstderr={cli.stderr}"
        )

        # 等这一轮真的结束（替身轮 sleep 完就返回）。一路上把相位都记下来：
        # 一个被判死的计划会路过失败相位。
        deadline = time.time() + HANDOFF_WINDOW_SECONDS
        row: Dict[str, Any] = {}
        phases: List[str] = []
        while time.time() < deadline:
            row = _routing_row(state_db, plan_id)
            phase = str(row.get("current_phase") or "")
            if phase and (not phases or phases[-1] != phase):
                phases.append(phase)
            if phase in ("completed", "failed"):
                break
            time.sleep(0.2)
        assert "failed" not in phases, (
            "the plan was failed on the way — the executor that handed it "
            f"over was judged dead; the phases it went through: {phases!r}"
        )

        audit = _audit_rows(state_db, plan_id)
        assert audit, "the handoff must leave an audit trail"
        for entry in audit:
            detail = str(entry.get("detail") or "")
            assert '"inferred": "terminal"' not in detail, (
                "the parent backfilled an inferred terminal state for an "
                f"executor that handed the plan over: {entry!r}"
            )
            assert "executor_exited" not in detail, (
                "the parent judged the executor that handed the plan over "
                f"dead: {entry!r}"
            )

        assert row.get("current_phase") == "completed", (
            "the round passed, so the plan ends completed — a plan that is "
            "being verified must not be failed because the executor that "
            f"handed it over exited; got {row!r}"
        )
        verification = _verification_row(state_db, plan_id)
        assert verification.get("verification_status") == "passed", (
            f"the round's verdict must have landed: {verification!r}"
        )
    finally:
        _kill_and_reap(executor)


def test_the_facts_reach_the_parent_and_a_restart_does_not_replay_them(
    server,
) -> None:
    """事实是真的，重启之后**没有**重放。

    * 子进程写下的事实行在 ``executor_facts.jsonl`` 里，``seq`` 严格递增；
    * 后端**真的**重启一遍之后，事实行没有多出来（重启没有把这一轮再跑一
      遍），判决没有被写第二遍，``last_applied_seq`` 没有往回走；
    * 重启之后**接着往下派**的那一轮（还是走 CLI 入口）**接着**编号：事实的
      序号没有从头再来，所以上一轮的事实没有被再落一遍。
    """
    base_url, proc, log_handle = server
    plan_id = "e2e-handoff-restart"
    workdir = server[2]
    state_db = workdir / "state.db"
    plans_dir = workdir / "plans"

    executor = _spawn_executor_process()
    try:
        _write_plan_dir(plans_dir, plan_id)
        _seed_state(state_db, plan_id, executor_pid=executor.pid)
        project_dir = workdir / "project"
        project_dir.mkdir(parents=True, exist_ok=True)
        _set_project_dir(state_db, plan_id, project_dir)
        _kill_and_reap(executor)

        cli = _run_cli(base_url, plan_id, workdir)
        assert cli.returncode == 0, (
            f"the CLI entry refused the handoff: rc={cli.returncode}\n"
            f"stdout={cli.stdout}\nstderr={cli.stderr}"
        )

        plan_dir = plans_dir / plan_id
        deadline = time.time() + HANDOFF_WINDOW_SECONDS
        facts: List[Dict[str, Any]] = []
        while time.time() < deadline:
            facts = _facts(plan_dir)
            if len(facts) >= 2:
                break
            time.sleep(0.2)
        assert len(facts) >= 2, (
            f"the round's child process must have written its facts: {facts!r}"
        )
        seqs = [int(row.get("seq") or 0) for row in facts]
        assert seqs == sorted(set(seqs)), (
            f"the fact sequence number only ever grows: {seqs!r}"
        )
        assert all(int(row.get("epoch") or 0) > 0 for row in facts), (
            f"every fact belongs to the round's own generation: {facts!r}"
        )

        # 等这一轮落库。
        deadline = time.time() + HANDOFF_WINDOW_SECONDS
        while time.time() < deadline:
            row = _routing_row(state_db, plan_id)
            if row.get("current_phase") in ("completed", "failed"):
                break
            time.sleep(0.2)
        before_row = _routing_row(state_db, plan_id)
        before_verification = _verification_row(state_db, plan_id)
        before_facts = _facts(plan_dir)
        assert before_verification.get("verification_status") == "passed", (
            f"the round's verdict must have landed before the restart: "
            f"{before_verification!r}"
        )

        # 后端真的重启一遍。
        _teardown(proc, log_handle)
        base_url, proc2, log_handle2 = _boot(workdir)
        try:
            time.sleep(2.0)
            after_facts = _facts(plan_dir)
            after_row = _routing_row(state_db, plan_id)
            after_verification = _verification_row(state_db, plan_id)

            assert len(after_facts) == len(before_facts), (
                "a restart must not run the round again — the fact file grew "
                f"from {len(before_facts)} to {len(after_facts)} lines: "
                f"{after_facts!r}"
            )
            assert after_verification.get("results") == before_verification.get(
                "results"
            ), (
                "a restart must not apply the round's verdict a second time: "
                f"{before_verification!r} -> {after_verification!r}"
            )
            assert int(after_row.get("last_applied_seq") or 0) >= int(
                before_row.get("last_applied_seq") or 0
            ), (
                "the applied sequence number only ever grows: "
                f"{before_row!r} -> {after_row!r}"
            )

            # 重启之后**接着往下派**的那一轮：还是走 CLI 入口。
            # 计划此刻已经收尾（phase=completed），所以这一轮要显式 opt-in
            # 重新打开 —— 默认路径对已收尾计划是 409 plan_completed。
            cli2 = _run_cli(
                base_url, plan_id, workdir, reopen_completed=True,
            )
            assert cli2.returncode == 0, (
                "the CLI entry refused the continued dispatch: "
                f"rc={cli2.returncode}\nstdout={cli2.stdout}\nstderr={cli2.stderr}"
            )
            deadline = time.time() + HANDOFF_WINDOW_SECONDS
            resumed: Dict[str, Any] = {}
            while time.time() < deadline:
                resumed = _verification_row(state_db, plan_id)
                if int(resumed.get("round") or 0) >= 2 and resumed.get(
                    "verification_status"
                ) == "passed":
                    break
                time.sleep(0.2)
            assert int(resumed.get("round") or 0) >= 2, (
                f"the continued dispatch must be a second round: {resumed!r}"
            )

            # 事实的身份是它的 ``seq``：接着往下派的那一轮**接着**编号，
            # 没有把上一轮的事实再发一遍号（再发一遍号 = 重放）。
            resumed_facts = _facts(plan_dir)
            resumed_seqs = [int(row.get("seq") or 0) for row in resumed_facts]
            assert resumed_seqs == sorted(set(resumed_seqs)), (
                "the fact sequence number is the fact's identity - it only "
                f"ever grows and it is never handed out twice: {resumed_seqs!r}"
            )
            assert len(resumed_facts) > len(before_facts), (
                "the continued dispatch must have written its own facts: "
                f"{resumed_facts!r}"
            )
            resumed_epochs = [int(row.get("epoch") or 0) for row in resumed_facts]
            assert max(resumed_epochs) > min(resumed_epochs), (
                "the continued dispatch runs in its own generation: "
                f"{resumed_epochs!r}"
            )
        finally:
            _teardown(proc2, log_handle2)
    finally:
        _kill_and_reap(executor)
