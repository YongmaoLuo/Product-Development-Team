"""孤儿回收：按 argv 里的 token 找回残留的进程组，并把三字段记进 ledger。

为什么这些用例必须是真进程
--------------------------
``reap_orphans`` 回答的是一个**进程事实**问题：「带着这个 token 的进程组还在
不在？还在的话是不是该收掉？」替身证明不了：

* 替身没有**进程组**。``killpg`` 没有目标，``start_new_session`` 之后残留的
  组成员也无从谈起；
* 替身没有 **pid**。「pid 号相同不等于同一个进程」这条负控需要两个真进程
  才成立；
* 替身没有 **argv**。回收器**按 argv 里的 token** 定位进程组，这条契约本身
  就是用例要钉的东西 —— 替身的 argv 是写死的常量。

三条不变量
----------
1. **按 token 找，不按 pid 猜**：命令行里带这个 token 的进程组会被 SIGKILL
   并 waitpid 干净；回收数就是被收掉的进程数。
2. **无匹配 → 0，不抛异常**：回收器跑在恢复扫描里，一次没有命中必须是一次
   安静的成功，不是一次崩溃。
3. **账本要能回答「这是哪一代的谁」**：spawn 与 exit 两条事实都带上 role /
   epoch / token 三字段 —— 恢复扫描、屏障复核与孤儿回收全靠它们把一条事实
   认回它的代次。

边界
----
* 每个子进程都登记给 suite 的 teardown 回收，用例自己也在 ``finally`` 里兜底
  —— 谁起的谁负责收；残留成员不是本用例起的子进程，只能靠用例自己收。
* 残留成员的消失要走预算：被 SIGKILL 的进程先变成僵尸，再由 init 收走，
  「还在」和「已经没了」之间有一个窗口。
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

import executor_runtime
import process_ledger


pytestmark = pytest.mark.integration


#: 等待一个进程从进程表里消失的预算（秒）。被 SIGKILL 的进程先变成僵尸，
#: 再由 init 收走 —— 预算给的是这个窗口，不是死锁本身。
GONE_BUDGET_SECONDS = 15.0

#: 等待残留成员报出自己的 pid 的预算（秒）。
READY_BUDGET_SECONDS = 15.0

#: 组长的脚本：fork 一个同组的后台进程，自己一直睡。
#:
#: ``fork`` 出来的成员**继承 argv**，所以 token 也在它的命令行里 —— 这正是
#: 回收器要认的东西（``exec`` 会把 argv 换掉，token 就跟不上了）。
#:
#: 组长与成员同组：``start_new_session=True`` 让组长自成会话，组号就是它的
#: pid；fork 出来的成员默认留在父亲的组里。
LEADER_SCRIPT = """
import os, sys, time

pid = os.fork()
if pid == 0:
    # The child of a fork reports 0 as the fork's result; its own pid is
    # what the test needs to know.
    with open(sys.argv[2], "w") as handle:
        handle.write(str(os.getpid()))
    time.sleep(300)
    os._exit(0)
time.sleep(300)
"""


def _pid_alive(pid: int) -> bool:
    """Whether the pid still exists.  A zombie still does."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _wait_gone(pid: int, budget_seconds: float = GONE_BUDGET_SECONDS) -> bool:
    """Wait until the pid is gone from the process table."""
    deadline = time.monotonic() + budget_seconds
    while True:
        if not _pid_alive(pid):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.02)


def _wait_for(predicate, budget_seconds: float) -> bool:
    """Wait for ``predicate`` to become true, or give up after the budget.

    A wait that can only end in success is a wait that hangs; the budget
    is what turns "it never happens" into a readable failure.
    """
    deadline = time.monotonic() + budget_seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return bool(predicate())


def _member_pid(pid_file: Path) -> int:
    """The pid the residual member reported, or ``0`` while it has not."""
    try:
        return int(pid_file.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 0


def _spawn_leader(token: str, pid_file: Path) -> subprocess.Popen:
    """Start a session leader whose group keeps a residual member."""
    return subprocess.Popen(
        [sys.executable, "-c", LEADER_SCRIPT, token, str(pid_file)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def test_reap_orphans_by_token(tmp_path, register_child_process):
    """带 token 的残留进程组被 SIGKILL 并 waitpid 干净。

    场景就是测试设计里写的那一个：``start_new_session`` 的子进程被 SIGKILL
    之后，它的进程组里**还留着成员** —— 组长死了，组还在，成员还在跑，而且
    只有 argv 里的 token 还能认出它。

    回收之后有两件事要成立：回收数是 1（收掉的正是那个残留成员，不是别的
    什么），成员确实从进程表里消失了。
    """
    token = "tok-reap-{}".format(os.getpid())
    pid_file = tmp_path / "member.pid"
    leader = _spawn_leader(token, pid_file)
    register_child_process(leader)

    try:
        assert _wait_for(
            lambda: _member_pid(pid_file) > 0, READY_BUDGET_SECONDS
        ), "the residual member never reported its pid"
        member_pid = _member_pid(pid_file)
        assert _pid_alive(member_pid), "the member is not running yet"

        # 组长被 SIGKILL：组还在，成员还在 —— 这就是「残留」。
        os.kill(leader.pid, signal.SIGKILL)
        leader.wait(timeout=10)
        assert _pid_alive(member_pid), "the member must outlive its leader"

        reaped = executor_runtime.reap_orphans(token)

        assert reaped == 1, "exactly the residual member should be reaped"
        assert _wait_gone(member_pid), "the residual member is still there"
    finally:
        # 兜底：组还在就把整个组收掉，别给后面的用例留一个野进程。
        try:
            os.killpg(leader.pid, signal.SIGKILL)
        except OSError:
            pass


def test_unrelated_group_is_not_killed(tmp_path, register_child_process):
    """pid 号相同、但 argv 里没有 token 的进程组不受影响。

    pid 是可以复用的：账本上记着一个 pid 号，等回收器跑到的时候，那个号
    可能已经被一个毫不相干的进程占住了。只按 pid 发信号，就会把无辜的进程
    一起带走 —— 所以回收器只认 argv 里的 token。

    这里让无关进程带着**另一个** token（另一代的执行器），再把它的 pid 号
    写进账本，然后按本代的 token 回收：它必须毫发无损。
    """
    token = "tok-mine-{}".format(os.getpid())
    other_token = "tok-other-{}".format(os.getpid())

    unrelated = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(300)", other_token],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    register_child_process(unrelated)

    try:
        # 账本上有一条 pid 号相同、连 token 都对得上的记录 —— 回收器不能拿
        # 这条记录当杀人的理由：记录说的是「那**一代**的进程」，而眼前这个
        # 号上跑的是另一个 token 的进程，两件事不能混为一谈。
        process_ledger.record_spawn(
            tmp_path,
            process_ledger.ProcessRecord(
                plan_id="p1",
                role="executor",
                pid=unrelated.pid,
                pgid=unrelated.pid,
                create_time=0.0,
                cmdline=("python", "-c", "import time; time.sleep(300)", other_token),
                cwd=str(tmp_path),
                owner_pid=os.getpid(),
                owner_role="backend",
                epoch=3,
                token=token,
            ),
        )

        reaped = executor_runtime.reap_orphans(token)

        assert reaped == 0, "nothing carries this token"
        assert unrelated.poll() is None, (
            "an unrelated process group was killed: %r" % (unrelated.poll(),)
        )
    finally:
        if unrelated.poll() is None:
            try:
                os.killpg(unrelated.pid, signal.SIGKILL)
            except OSError:
                pass


def test_reap_orphans_without_match_returns_zero():
    """没有匹配 → 返回 0，不抛异常。

    回收器跑在恢复扫描里：一次没有命中必须是一次安静的成功。抛异常会让
    一次「本来没事」变成一次恢复失败。
    """
    assert executor_runtime.reap_orphans("tok-nothing-here") == 0
    assert executor_runtime.reap_orphans("") == 0


def test_ledger_records_role_epoch_token(tmp_path, register_child_process):
    """spawn 与 exit 两条事实都带 role / epoch / token 三字段。

    这三字段是「这是哪一代的谁」的唯一凭据：没有它们，一条进程事实就只剩
    一个会被复用的 pid，恢复扫描与屏障复核都无从把事实认回它的代次。
    """
    plan_dir = tmp_path / "plan"
    handle = executor_runtime.spawn(
        executor_runtime.ExecutorSpec(
            argv=[sys.executable, "-c", "raise SystemExit(0)"],
            plan_dir=plan_dir,
            log_name="executor.log",
            token="tok-epoch-7",
            role="executor",
            epoch=7,
        )
    )
    register_child_process(handle.process)
    executor_runtime.wait_and_record(handle)

    events = process_ledger.read_events(plan_dir)
    spawns = [
        event
        for event in events
        if event.get("event") == process_ledger.EVENT_SPAWN
    ]
    assert len(spawns) == 1, spawns
    expected = (
        ("role", "executor"),
        ("epoch", 7),
        ("token", "tok-epoch-7"),
    )
    for field, value in expected:
        assert spawns[0].get(field) == value, (
            "the spawn fact has no %s: %r" % (field, spawns[0])
        )
        assert spawns[0]["record"].get(field) == value, (
            "the spawn record has no %s: %r" % (field, spawns[0]["record"])
        )

    exits = [
        event
        for event in events
        if event.get("event") == process_ledger.EVENT_EXIT
    ]
    assert len(exits) == 1, exits
    for field, value in expected:
        assert exits[0].get(field) == value, (
            "the exit fact has no %s: %r" % (field, exits[0])
        )


def test_record_exit_carries_role_epoch_token(tmp_path, register_child_process):
    """``record_exit`` 这条路径也要把三字段写进退出事实。

    ``wait_and_record`` 走的是 ``record_event``，那条路早就带着三字段了；
    ``record_exit`` 是另一条路 —— 它从**活着的记录**里补事实，补的时候必须
    一并把 role / epoch / token 补上，否则同一次执行的两条事实会缺同一半
    身份。
    """
    plan_dir = tmp_path / "plan"
    handle = executor_runtime.spawn(
        executor_runtime.ExecutorSpec(
            argv=[sys.executable, "-c", "import time; time.sleep(300)"],
            plan_dir=plan_dir,
            log_name="executor.log",
            token="tok-exit-9",
            role="executor",
            epoch=9,
        )
    )
    register_child_process(handle.process)

    assert process_ledger.record_exit(plan_dir, handle.pid, exit_code=0) is True

    exits = [
        event
        for event in process_ledger.read_events(plan_dir)
        if event.get("event") == process_ledger.EVENT_EXIT
    ]
    assert len(exits) == 1, exits
    assert exits[0].get("role") == "executor", exits[0]
    assert exits[0].get("epoch") == 9, exits[0]
    assert exits[0].get("token") == "tok-exit-9", exits[0]
