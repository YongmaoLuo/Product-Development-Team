"""``executor_runtime`` 的 spawn / wait / kill 链：真进程、真信号、真落盘。

为什么这些用例必须是真进程
--------------------------
``executor_runtime`` 要回答的是一个**进程事实**问题：子进程是怎么起来的、
它退出时到底发生了什么、它的 stdout 去了哪里。这三件事没有一件能靠替身
证明：

* 替身没有**退出码**。``Popen.returncode`` 在被信号杀死时是负数（``-15``
  是 SIGTERM），这个形状只有真进程给得出来；一个假的 ``wait()`` 返回
  ``0``，于是「死了」和「正常退出」在替身面前长得一模一样。
* 替身没有**文件描述符**。stdout 走管道还是走文件，是 fd 的性质；管道在
  父进程不读的时候会填满缓冲、把写端卡死 —— 这正是「大输出不死锁」这条
  要证明的东西。
* 替身没有**进程组**。``start_new_session=True`` 让子进程自成会话，kill
  升级链才有目标可打；没有进程组，SIGTERM → SIGKILL 这条链也无从验证。

所以这里全部用真 ``python -c`` 子进程：毫秒级、可归因、失败时能指到具体
的那一行。

四条不变量
----------
1. **退出码的四种形态都要落账**：正常退出 0 / 正常退出 1 / 被 SIGTERM 杀
   （143 = 128 + 15）/ 被 SIGKILL 杀（137 = 128 + 9）。ledger 里写的是
   shell 约定的那一套，同时把原始 ``returncode`` 与信号号一并写下，读的人
   不必猜数字是哪套约定算出来的。
2. **stdout 是文件，不是管道**：spawn 的实际 kwargs 里 ``stdout`` 不是
   ``subprocess.PIPE``，且 ``Popen.stdout`` 是 ``None``（只有 PIPE 才会被
   ``Popen`` 持有成一个可读对象）。
3. **32MB 的 stdout 不会死锁**：子进程正常退出，日志文件 ≥ 32MB。
4. **kill 升级链真的收得掉不听话的子进程**：一个明确忽略 SIGTERM 的子进程
   先被证明「确实不听话」（前提先被验掉），再被升级链收掉。

边界
----
* 每个子进程都登记给 suite 的 teardown 回收，测试自己也在 ``finally``
  里兜底 —— 谁起的谁负责收。
* 大输出那条用例自己带死线：死锁的表现是「永远不退出」，用例不能靠
  pytest 的全局超时才发现，要在预算内给出可读的失败信息。
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

import process_ledger
from executor_runtime import (
    ExecutorSpec,
    kill_escalating,
    spawn,
    wait_and_record,
)


pytestmark = pytest.mark.integration


#: 32MB —— 大输出那条用例写的字节数。
LARGE_STDOUT_BYTES = 32 * 1024 * 1024

#: 大输出那条用例愿意等多久（秒）。写文件不会堵，这条预算给的是被占满的
#: 机器，不是死锁本身 —— 死锁的表现是「超过预算还没退出」。
LARGE_STDOUT_BUDGET_SECONDS = 60.0

#: 等待子进程就位的预算（秒）。
READY_BUDGET_SECONDS = 30.0

#: 四种退出形态：名字、脚本、期望的 ledger 退出码。
#:
#: 信号形态的期望码是 ``128 + signal``（shell 的约定，和仓库里
#: ``cli._STOP_EXIT_CODE`` / ``service_manager.exit_signal_of`` 一致）：
#: SIGTERM(15) → 143，SIGKILL(9) → 137。
EXIT_SHAPES = (
    ("exit_zero", "raise SystemExit(0)", 0, None),
    ("exit_one", "raise SystemExit(1)", 1, None),
    ("sigterm", "import os, signal; os.kill(os.getpid(), signal.SIGTERM)", 143, 15),
    ("sigkill", "import os, signal; os.kill(os.getpid(), signal.SIGKILL)", 137, 9),
)


def _exit_events(plan_dir: Path):
    """The ledger's exit events for one plan, oldest first."""
    return [
        event
        for event in process_ledger.read_events(plan_dir)
        if event.get("event") == process_ledger.EVENT_EXIT
    ]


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


@pytest.mark.parametrize(
    "shape,script,expected_code,expected_signal",
    EXIT_SHAPES,
    ids=[shape[0] for shape in EXIT_SHAPES],
)
def test_exit_shapes_are_recorded(
    tmp_path,
    register_child_process,
    shape,
    script,
    expected_code,
    expected_signal,
):
    """四种退出形态 → ledger 里的 role / epoch / token / 退出码都对得上。

    这是本模块存在的理由：退出事实必须由**父进程**从 ``waitpid`` 读出来
    写进 ledger —— 子进程自己写不了（它被杀的时候已经写不了了），而线程
    根本没有退出码可写。
    """
    plan_dir = tmp_path / "plan"
    token = "token-{}".format(shape)
    handle = spawn(
        ExecutorSpec(
            argv=[sys.executable, "-c", script],
            plan_dir=plan_dir,
            log_name="executor.log",
            token=token,
            role="executor",
            epoch=7,
        )
    )
    register_child_process(handle.process)

    code = wait_and_record(handle)

    assert code == expected_code, (
        "the exit code of shape {} is {}; expected {}".format(
            shape, code, expected_code
        )
    )

    exits = _exit_events(plan_dir)
    assert len(exits) == 1, (
        "expected exactly one exit event for shape {}, got {}".format(
            shape, len(exits)
        )
    )
    event = exits[0]
    assert event.get("role") == "executor", event
    assert event.get("epoch") == 7, event
    assert event.get("token") == token, event
    assert event.get("exit_code") == expected_code, event
    # The raw status and the signal travel next to the code, so a reader
    # never has to guess which convention produced the number.
    assert event.get("signal") == expected_signal, event
    assert event.get("pid") == handle.pid, event
    assert event.get("terminal") is True, event


def test_stdout_is_a_file_not_pipe(tmp_path, monkeypatch, register_child_process):
    """spawn 的 stdout 是日志文件，不是管道。

    管道要有人在另一头读；没人读的时候，写端在缓冲区填满的那一刻就卡
    死 —— 一个话多的子进程会把父进程一起拖住。这里读的是 spawn 的**实际
    kwargs**，不是实现的自述：替身只证明「代码里写了什么」，真 kwargs 才
    证明「进程真的这么起来了」。
    """
    calls = []
    real_popen = subprocess.Popen

    def spy(*args, **kwargs):
        calls.append(kwargs)
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", spy)

    handle = spawn(
        ExecutorSpec(
            argv=[sys.executable, "-c", "print('hello from the child')"],
            plan_dir=tmp_path,
            log_name="child.log",
            token="tok",
        )
    )
    register_child_process(handle.process)

    assert calls, "the spawn did not go through subprocess.Popen"
    kwargs = calls[-1]
    assert kwargs.get("stdout") is not subprocess.PIPE, kwargs
    assert kwargs.get("stderr") == subprocess.STDOUT, kwargs
    assert kwargs.get("start_new_session") is True, kwargs
    stdout = kwargs.get("stdout")
    assert hasattr(stdout, "name"), (
        "stdout must be an open file, got {!r}".format(stdout)
    )
    assert str(stdout.name).endswith("child.log"), kwargs

    # ``Popen`` only keeps a readable handle when the stream is a pipe.
    assert handle.process.stdout is None, (
        "Popen holds a stdout handle, so the child's stdout was a pipe"
    )

    wait_and_record(handle)
    assert "hello from the child" in (tmp_path / "child.log").read_text(
        encoding="utf-8"
    )


def test_large_stdout_does_not_deadlock(tmp_path, register_child_process):
    """32MB 的 stdout：子进程正常退出，日志文件 ≥ 32MB。

    这条是「stdout 必须是文件」那条不变量的**后果**：走文件时写端永远
    不会被填满，32MB 只是慢一点；走管道时同一份输出会把父子一起卡死，
    而卡死的表现是「永远不结束」，所以这里自带死线。
    """
    plan_dir = tmp_path / "plan"
    script = (
        "import sys\n"
        "chunk = b'x' * (1024 * 1024)\n"
        "for _ in range(32):\n"
        "    sys.stdout.buffer.write(chunk)\n"
        "sys.stdout.buffer.flush()\n"
    )
    handle = spawn(
        ExecutorSpec(
            argv=[sys.executable, "-c", script],
            plan_dir=plan_dir,
            log_name="big.log",
            token="tok",
        )
    )
    register_child_process(handle.process)

    exited = _wait_for(
        lambda: handle.process.poll() is not None,
        LARGE_STDOUT_BUDGET_SECONDS,
    )
    assert exited, (
        "the child was still running after {}s: 32MB of stdout deadlocked "
        "it (a pipe would block here; a file cannot)".format(
            LARGE_STDOUT_BUDGET_SECONDS
        )
    )

    code = wait_and_record(handle)
    assert code == 0, "the child exited with {}".format(code)

    size = (plan_dir / "big.log").stat().st_size
    assert size >= LARGE_STDOUT_BYTES, (
        "the log holds {} bytes; expected at least {}".format(
            size, LARGE_STDOUT_BYTES
        )
    )


def test_kill_escalating_stops_a_child_that_ignores_sigterm(
    tmp_path, register_child_process
):
    """忽略 SIGTERM 的子进程，升级链要用 SIGKILL 收掉它。

    前提先被验掉：子进程必须真的还站着，而且真的无视 SIGTERM —— 一个
    还没起来（没装上 handler）的子进程会让「SIGTERM 无效」这条断言变成
    空转：SIGTERM 之所以没停下来，正是因为 handler 装好了。
    """
    plan_dir = tmp_path / "plan"
    ready = tmp_path / "ready.marker"
    script = (
        "import signal, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "open({!r}, 'w').write('ready')\n"
        "time.sleep(300)\n"
    ).format(str(ready))

    handle = spawn(
        ExecutorSpec(
            argv=[sys.executable, "-c", script],
            plan_dir=plan_dir,
            log_name="stubborn.log",
            token="tok",
        )
    )
    register_child_process(handle.process)

    assert _wait_for(
        ready.exists, READY_BUDGET_SECONDS
    ), "the child never installed its SIGTERM handler"

    # The premise: a SIGTERM this child ignores leaves it running.
    os.kill(handle.pid, signal.SIGTERM)
    time.sleep(0.5)
    assert handle.process.poll() is None, (
        "the premise failed: the child died on SIGTERM, so the escalation "
        "chain would never be exercised"
    )

    kill_escalating(handle, grace_seconds=1.0)

    assert handle.process.poll() is not None, (
        "the kill chain left the child running"
    )

    code = wait_and_record(handle)
    assert code == 137, (
        "a child that needed SIGKILL reports 137 (128 + 9), got {}".format(code)
    )

    kills = [
        event
        for event in process_ledger.read_events(plan_dir)
        if event.get("event") == "kill"
    ]
    assert len(kills) == 1, (
        "the kill chain must leave one record of itself, got {}".format(len(kills))
    )
    assert kills[0].get("token") == "tok", kills[0]
    assert kills[0].get("pid") == handle.pid, kills[0]


def test_wait_and_record_is_idempotent(tmp_path, register_child_process):
    """重复调用 ``wait_and_record`` 不会写第二条退出事实。

    退出事实是**一次**事实：重复写账会让「这个进程退出了几次」变成一个
    没有答案的问题，读的人还得自己去猜哪条是真的。
    """
    plan_dir = tmp_path / "plan"
    handle = spawn(
        ExecutorSpec(
            argv=[sys.executable, "-c", "raise SystemExit(3)"],
            plan_dir=plan_dir,
            log_name="x.log",
            token="tok",
        )
    )
    register_child_process(handle.process)

    first = wait_and_record(handle)
    second = wait_and_record(handle)

    assert first == second == 3
    exits = _exit_events(plan_dir)
    assert len(exits) == 1, (
        "the exit fact was written {} times; it is one fact".format(len(exits))
    )


def test_spawn_refuses_an_unknown_role(tmp_path):
    """角色必须落在 ledger 的封闭词表里。

    ledger 的 ``role`` 决定回收器怎么对待一个进程；一个没登记过的角色会
    让回收器去猜 —— 猜测要在门口被拒绝，而不是在半夜发生。
    """
    with pytest.raises(ValueError) as caught:
        spawn(
            ExecutorSpec(
                argv=[sys.executable, "-c", "pass"],
                plan_dir=tmp_path,
                log_name="x.log",
                token="tok",
                role="not_a_role",
            )
        )
    assert "not_a_role" in str(caught.value)


def test_spec_refuses_an_empty_command(tmp_path):
    """没有命令就没有可执行器 —— 在门口报错，而不是起一个空进程。"""
    with pytest.raises(ValueError):
        ExecutorSpec(
            argv=[],
            plan_dir=tmp_path,
            log_name="x.log",
            token="tok",
        )


def test_spec_refuses_a_log_name_that_is_a_path(tmp_path):
    """日志名是**名字**，不是路径。

    一个能写出计划目录之外的名字，会把计划的输出放到计划自己的读者永远
    看不到的地方 —— 出了事没人查得到的那地方。
    """
    with pytest.raises(ValueError):
        ExecutorSpec(
            argv=[sys.executable, "-c", "pass"],
            plan_dir=tmp_path,
            log_name="../escape.log",
            token="tok",
        )


def test_spawn_records_the_cwd_and_the_plan_id_it_was_given(
    tmp_path, register_child_process
):
    """spec 说的目录与 plan id 就是记账用的目录与 plan id。

    计划目录的名字只是**默认**的 plan id：目录可以被重命名，而 plan id 是
    权威记录里的身份。spec 显式给出时，它说了算。
    """
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    plan_dir = tmp_path / "renamed-plan-dir"
    handle = spawn(
        ExecutorSpec(
            argv=[sys.executable, "-c", "import os; print(os.getcwd())"],
            plan_dir=plan_dir,
            log_name="x.log",
            token="tok",
            cwd=workdir,
            plan_id="plan-42",
        )
    )
    register_child_process(handle.process)
    wait_and_record(handle)

    assert handle.record.plan_id == "plan-42"
    assert handle.record.cwd == str(workdir)
    assert str(workdir) in (plan_dir / "x.log").read_text(encoding="utf-8")


def test_spawn_records_a_child_the_kernel_cannot_probe(
    tmp_path, monkeypatch, register_child_process
):
    """探不到身份的孩子照样要记账 —— 只是记不下开始时间。

    探针失败不是「不记」的理由：不记等于这个进程没人拥有，而没有开始
    时间只是让后来的回收器**拒绝**动它 —— 那是安全的方向，不是丢人的
    方向。
    """
    monkeypatch.setattr(
        "executor_runtime.process_identity.probe", lambda pid: None
    )
    handle = spawn(
        ExecutorSpec(
            argv=[sys.executable, "-c", "raise SystemExit(0)"],
            plan_dir=tmp_path,
            log_name="x.log",
            token="tok",
        )
    )
    register_child_process(handle.process)
    wait_and_record(handle)

    assert handle.record.create_time == 0.0
    assert handle.record.cmdline == handle.spec.argv
    assert handle.record.pgid == handle.pid
    spawns = [
        event
        for event in process_ledger.read_events(tmp_path)
        if event.get("event") == process_ledger.EVENT_SPAWN
    ]
    assert len(spawns) == 1, spawns


def test_kill_escalating_leaves_an_already_dead_child_alone(
    tmp_path, register_child_process
):
    """已经走了的子进程不再发信号。

    已经被回收的 pid 是**可以**被系统再分配的；对着它发信号，收到信号的
    是另一个毫不相干的进程。
    """
    handle = spawn(
        ExecutorSpec(
            argv=[sys.executable, "-c", "raise SystemExit(0)"],
            plan_dir=tmp_path,
            log_name="x.log",
            token="tok",
        )
    )
    register_child_process(handle.process)
    wait_and_record(handle)
    assert handle.exited is True

    kill_escalating(handle)

    kills = [
        event
        for event in process_ledger.read_events(tmp_path)
        if event.get("event") == "kill"
    ]
    assert kills == [], "a dead child must not be signalled again"


def test_kill_escalating_stops_a_child_that_honours_sigterm(
    tmp_path, register_child_process
):
    """听话的子进程在 SIGTERM 后就走 —— 升级链不该多用一颗 SIGKILL。

    升级链的意义是「先礼后兵」：礼被收下的时候，兵就不该出鞘。
    """
    plan_dir = tmp_path / "plan"
    handle = spawn(
        ExecutorSpec(
            argv=[sys.executable, "-c", "import time; time.sleep(300)"],
            plan_dir=plan_dir,
            log_name="polite.log",
            token="tok",
        )
    )
    register_child_process(handle.process)

    kill_escalating(handle, grace_seconds=5.0)

    assert handle.process.poll() is not None, "the child survived the term"
    code = wait_and_record(handle)
    assert code == 143, (
        "a child that honoured SIGTERM reports 143 (128 + 15), got {}".format(
            code
        )
    )


def test_kill_escalating_falls_back_to_the_child_when_the_group_is_gone(
    tmp_path, monkeypatch, register_child_process
):
    """进程组打不到的时候，退回打子进程本身。

    组可能已经没了（子进程刚退出、组被系统回收）。这时候还有子进程这个
    更窄的目标 —— 「打不到组就什么都不做」是把还活着的进程留在那儿。
    """
    def refuse(*args, **kwargs):
        raise OSError("no such process group")

    monkeypatch.setattr("os.killpg", refuse)

    handle = spawn(
        ExecutorSpec(
            argv=[sys.executable, "-c", "import time; time.sleep(300)"],
            plan_dir=tmp_path,
            log_name="x.log",
            token="tok",
        )
    )
    register_child_process(handle.process)

    kill_escalating(handle, grace_seconds=5.0)

    assert handle.process.poll() is not None, (
        "the child survived: the chain did not fall back to the child"
    )
    assert wait_and_record(handle) == 143


def test_kill_escalating_never_signals_the_callers_own_group(
    tmp_path, monkeypatch, register_child_process
):
    """子进程和调用方同组时，只打子进程 —— 绝不打整个组。

    打自己的组 = 打后端；在 pytest 里，那等于打整个测试会话。组信号是
    「一网打尽」的手段，所以「这个组是不是我们的」必须先问一句。
    """
    handle = spawn(
        ExecutorSpec(
            argv=[sys.executable, "-c", "import time; time.sleep(300)"],
            plan_dir=tmp_path,
            log_name="x.log",
            token="tok",
        )
    )
    register_child_process(handle.process)

    # Pretend the child shares the caller's group.
    handle.record.pgid = os.getpgrp()

    signalled = []
    monkeypatch.setattr(
        "os.killpg", lambda pgid, signum: signalled.append((pgid, signum))
    )

    kill_escalating(handle, grace_seconds=5.0)

    assert signalled == [], (
        "the caller's own group must never be signalled, got {}".format(
            signalled
        )
    )
    assert handle.process.poll() is not None, "the child survived"
    assert wait_and_record(handle) == 143