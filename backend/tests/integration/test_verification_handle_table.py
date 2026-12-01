"""验证执行器的句柄表：进程事实是唯一的生死判据。

这条 PRD 约束说的是三件事，缺一不可：

1. **执行器死亡以退出码或信号为准。** 父进程问的是 ``Popen.poll()``，
   拿到的是 ``0`` / ``7`` / ``143``（128 + SIGTERM）这样的事实，不是
   「日志不动了所以大概死了」。
2. **心跳过期与日志静默只作后备判定。** 它们是推断，不是事实；它们
   只在子进程还没有说话的时候才可以被拿来当结论。
3. **验证执行器必须是子进程。** 线程不可 kill、无退出码 —— 所以
   「这一轮还在跑吗」这件事必须由一个句柄回答，而句柄背后是一个
   真的进程。

这些用例全部用真的子进程：父进程用 :func:`executor_runtime.spawn`
拉起一个孩子，然后问它 ``poll()``。替身证明不了「线程不可 kill」
这件事 —— 替身的 ``terminate()`` 是空的。

四条不变量
----------
* **句柄表只放句柄字段。** 进程、token、代次、起始时刻。没有状态
  字符串，没有 round 事实 —— 那些是「这一轮在跑吗」的第二份答案，
  而第二份答案是会过期的。
* **在飞由进程说了算。** 状态字符串说 ``failed`` 而进程还活着，
  它就在飞；状态字符串说 ``running`` 而进程已经退出，它就不在飞。
* **退出码压过日志静默。** 孩子退出码是事实，日志静默是推断；事实
  先到，结论就是事实给出的那个。
* **停止 = 中断，不是失败。** 被停掉的轮次记 ``interrupted``，
  绝不记 ``failed``；而停掉这件事是真的把进程杀掉，不是「请它
  自己停下来」。
"""

from __future__ import annotations

import signal
import sys
import time
from pathlib import Path
from typing import Optional

import pytest

import executor_runtime
import server
import verification_loop
from executor_runtime import ExecutorSpec
from routes import debug as routes_debug
from routes import verification as routes_verification


pytestmark = pytest.mark.integration


#: 后端包根目录 —— ``backend/``。
BACKEND_DIR = Path(__file__).resolve().parents[2]

#: 等一个子进程退出的预算（秒）。
EXIT_BUDGET_SECONDS = 30.0


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


def _spawn_child(
    tmp_path: Path,
    plan_id: str,
    *,
    exit_code: Optional[int] = None,
    sleep_seconds: float = 30.0,
    register_child_process=None,
) -> executor_runtime.Handle:
    """拉起一个真的子进程。

    ``exit_code`` 给的是「自己退出」；不给就是「睡着」—— 一个活着
    但什么也不干的进程，正好是「日志静默但进程还在」那个场景。
    """
    plan_dir = tmp_path / "plans" / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)

    if exit_code is None:
        argv = [
            sys.executable,
            "-c",
            "import time; time.sleep(%r)" % (float(sleep_seconds),),
        ]
    else:
        argv = [
            sys.executable,
            "-c",
            "import sys; sys.exit(%d)" % (int(exit_code),),
        ]

    spec = ExecutorSpec(
        argv=argv,
        plan_dir=plan_dir,
        log_name="verification_worker.log",
        token="token-under-test",
        role=executor_runtime.ROLE_EXECUTOR,
        epoch=1,
        cwd=BACKEND_DIR,
        plan_id=plan_id,
    )
    handle = executor_runtime.spawn(spec)
    if register_child_process is not None:
        register_child_process(handle.process)
    return handle


def _wait_for_exit(handle: executor_runtime.Handle) -> int:
    """等子进程退出，把真实退出码读回来。"""
    deadline = time.time() + EXIT_BUDGET_SECONDS
    while time.time() < deadline:
        code = handle.process.poll()
        if code is not None:
            return code
        time.sleep(0.02)
    raise AssertionError("the child did not exit within %.1fs" % (
        EXIT_BUDGET_SECONDS,
    ))


@pytest.fixture(autouse=True)
def clean_handles():
    """每个用例前后都把两张表清干净。

    两张表各管一半：句柄表只放**句柄字段**（进程、角色、代次、
    token、plan 目录），老的那张放进程内跑的那一轮的事实。
    句柄表里不该出现老记录 —— 出现了一条，这张表就不再是句柄表。
    """
    server._verification_handles.clear()
    server._verification_state.clear()
    server._verification_legacy_state.clear()
    yield
    server._verification_handles.clear()
    server._verification_state.clear()
    server._verification_legacy_state.clear()


# ---------------------------------------------------------------------------
# 用例
# ---------------------------------------------------------------------------


def test_the_handle_table_holds_only_handle_fields(
    tmp_path, register_child_process
):
    """句柄表里只有句柄字段。

    状态字符串和 round 事实**不许**进来：它们是「这一轮在跑吗」的
    第二份答案，而第二份答案是会过期的 —— 一个进程已经退出了，
    状态字符串还写着 ``running``，读表的人就只能猜。
    """
    plan_id = "handle-fields"
    handle = _spawn_child(
        tmp_path, plan_id, exit_code=0, register_child_process=register_child_process,
    )

    server._register_verification_handle(plan_id, handle)
    record = server._verification_handle(plan_id)

    assert record is not None, "the handle must be registered"
    # 2026-11-14 (task 18): the record's field set is the contract —
    # the process, the role, the generation, the token and the plan
    # directory.  Everything else about the round is somebody else's job
    # to answer.
    #
    # 2026-11-20 (VP-013): the process **group** is deliberately NOT one
    # of them.  The group is the kernel's own answer, it belongs to the
    # handle, and a caller that needs it asks for the handle
    # (``server._verification_worker_handle``) rather than reading a
    # copy of it out of the record.
    assert set(record) == {
        "process", "role", "epoch", "token", "plan_dir",
    }, (
        "the handle table holds handle fields and nothing else; got %r"
        % (sorted(record),)
    )
    for forbidden in ("verification_status", "verification_round", "thread"):
        assert forbidden not in record, (
            "%r is a readable fact, not a handle field — it is the second "
            "answer to 'is the round running?' and it goes stale"
            % (forbidden,)
        )


def test_in_flight_follows_the_process_not_the_status_string(
    tmp_path, register_child_process
):
    """进程活着就是在飞 —— 哪怕状态字符串说 ``failed``。"""
    plan_id = "in-flight-alive"
    handle = _spawn_child(
        tmp_path, plan_id, register_child_process=register_child_process,
    )
    server._register_verification_handle(plan_id, handle)

    # 2026-11-14 (task 18): the table's record IS the handle record —
    # the process is a field of the record, not a nested wrapper.  The
    # status string is put back on top of it on purpose: it must not
    # change the answer.
    state = {
        **server._verification_state[plan_id],
        "verification_status": "failed",
    }
    assert server._is_verification_in_flight(state) is True, (
        "the process is alive; a stale status string must not say otherwise"
    )
    assert server._plan_verification_in_flight(plan_id) is True


def test_in_flight_is_false_once_the_child_has_exited(
    tmp_path, register_child_process
):
    """进程退出了就不在飞 —— 哪怕状态字符串还写着 ``running``。"""
    plan_id = "in-flight-exited"
    handle = _spawn_child(
        tmp_path, plan_id, exit_code=0, register_child_process=register_child_process,
    )
    _wait_for_exit(handle)
    server._register_verification_handle(plan_id, handle)

    state = {
        **server._verification_state[plan_id],
        "verification_status": "running",
    }
    assert server._is_verification_in_flight(state) is False, (
        "the child is gone; the status string cannot keep the round alive"
    )
    assert server._plan_verification_in_flight(plan_id) is False


def test_the_watchdog_prefers_the_exit_code_over_a_stale_log(
    tmp_path, register_child_process
):
    """退出码是事实，日志静默是推断 —— 事实先到。"""
    plan_id = "exit-code-wins"
    handle = _spawn_child(
        tmp_path, plan_id, exit_code=7, register_child_process=register_child_process,
    )
    _wait_for_exit(handle)
    server._register_verification_handle(plan_id, handle)

    fact = verification_loop._verification_process_fact(plan_id)
    assert fact is not None, (
        "a child that has exited has said something; the watchdog has to "
        "be able to hear it"
    )
    assert fact.exit_code == 7, (
        "the exit code is the fact; got %r" % (fact.exit_code,)
    )

    reason = verification_loop._verification_death_reason(
        fact, stale_reason="verification_log_stale",
    )
    assert reason == "verification_worker_failed", (
        "the exit code decides how the round ended; got %r" % (reason,)
    )
    assert reason != "verification_log_stale", (
        "a quiet log is an inference, and an inference must not overrule "
        "the child's own exit status"
    )


def test_staleness_is_only_an_inference_while_the_child_is_alive(
    tmp_path, register_child_process
):
    """孩子还没说话时，静默才可以被当作推断用。"""
    plan_id = "staleness-fallback"
    handle = _spawn_child(
        tmp_path, plan_id, register_child_process=register_child_process,
    )
    server._register_verification_handle(plan_id, handle)

    fact = verification_loop._verification_process_fact(plan_id)
    assert fact is None, (
        "a living child has said nothing yet, so there is no fact to read"
    )

    reason = verification_loop._verification_death_reason(
        fact, stale_reason="verification_log_stale",
    )
    assert reason == "verification_log_stale", (
        "while the child is alive the log's silence is the only evidence "
        "there is; got %r" % (reason,)
    )


def test_a_killed_worker_is_reported_as_the_signal(
    tmp_path, register_child_process
):
    """被信号杀的 worker，报的是信号 —— 不是「大概死了」。"""
    plan_id = "killed-worker"
    handle = _spawn_child(
        tmp_path, plan_id, register_child_process=register_child_process,
    )
    server._register_verification_handle(plan_id, handle)

    executor_runtime.kill_escalating(handle)

    fact = verification_loop._verification_process_fact(plan_id)
    assert fact is not None
    assert fact.signal == int(signal.SIGTERM), (
        "the signal is the fact; got %r" % (fact.signal,)
    )
    assert fact.exit_code == 128 + int(signal.SIGTERM), (
        "the shell's convention for a signalled child is 128 + signal; "
        "got %r" % (fact.exit_code,)
    )
    assert fact.stop_reason == "verification_worker_killed"


def test_stopping_the_round_kills_the_worker_process(
    tmp_path, register_child_process
):
    """停止是真的把进程杀掉 —— 线程做不到这件事。"""
    plan_id = "stop-kills"
    handle = _spawn_child(
        tmp_path, plan_id, register_child_process=register_child_process,
    )
    server._register_verification_handle(plan_id, handle)

    routes_verification._stop_verification_worker(plan_id)

    assert handle.process.poll() is not None, (
        "the worker must be gone after the stop; a thread could not be"
    )


def test_a_stopped_round_records_interrupted_tasks_and_never_failed():
    """被停掉的轮次记 ``interrupted``，绝不记 ``failed``。"""
    rows = routes_verification._interrupted_task_rows(
        ["VP-001", "VP-002"], reason="user_stopped",
    )
    assert [row.get("task_id") for row in rows] == ["VP-001", "VP-002"]
    for row in rows:
        assert row.get("status") == "interrupted", (
            "an interrupted task is not a failed one; got %r"
            % (row.get("status"),)
        )
        assert row.get("reason") == "user_stopped"
    assert not any(row.get("status") == "failed" for row in rows), (
        "a stop must not write the round's work off as failed — the round "
        "is paused, and a later start resumes it"
    )


def test_plan_status_reads_the_in_flight_flag_from_the_handle():
    """``plan_status`` 的 ``verification_in_flight`` 由句柄推导。"""
    source = (BACKEND_DIR / "plan_status.py").read_text(encoding="utf-8")
    assert "_plan_verification_in_flight" in source, (
        "plan_status must derive verification_in_flight from the worker's "
        "handle, not from a status string"
    )


# ---------------------------------------------------------------------------
# 任务 18：句柄表就是句柄表，存活只看 poll()
# ---------------------------------------------------------------------------


def test_handle_table_has_no_readable_status(tmp_path, register_child_process):
    """句柄表的记录里没有可读状态，也没有 round 事实。

    这是「四份真相」里的第四份被降级：``_verification_state[plan_id]``
    只回答「这个计划的验证轮次由哪个进程跑着」；「这一轮现在是什么
    状态」由权威记录（库里的行）回答。两份答案里有一份会过期 ——
    进程已经退出了，状态字符串还写着 ``running``，读表的人就只能猜。
    """
    plan_id = "handle-table-no-readable-status"
    handle = _spawn_child(
        tmp_path, plan_id, exit_code=0, register_child_process=register_child_process,
    )

    server._register_verification_handle(plan_id, handle)

    record = server._verification_state.get(plan_id)
    assert record is not None, "the handle must be in the table"
    assert set(record) == {
        "process", "role", "epoch", "token", "plan_dir",
    }, (
        "the handle table holds handle fields and nothing else; got %r"
        % (sorted(record),)
    )
    for forbidden in (
        "verification_status", "verification_round", "status", "round",
        "results", "repair_tasks", "thread", "orchestrator", "stop_reason",
    ):
        assert forbidden not in record, (
            "%r is a readable fact, not a handle field — it is the second "
            "answer to 'is the round running?' and it goes stale"
            % (forbidden,)
        )


def test_in_flight_uses_poll_only(tmp_path, register_child_process):
    """存活只看 ``poll()``。

    进程活着就是在飞，进程退出了就不在飞。状态字符串不参与这个判定
    —— 它连出现在句柄表里的资格都没有。
    """
    alive_id = "poll-only-alive"
    alive = _spawn_child(
        tmp_path, alive_id, register_child_process=register_child_process,
    )
    server._register_verification_handle(alive_id, alive)
    alive_record = server._verification_state[alive_id]
    assert alive.process.poll() is None, (
        "the child is supposed to be alive; got %r" % (alive.process.poll(),)
    )
    assert server._is_verification_in_flight(alive_record) is True, (
        "poll() returned None, so the round is in flight — whatever else "
        "the record may say"
    )

    gone_id = "poll-only-gone"
    gone = _spawn_child(
        tmp_path, gone_id, exit_code=0, register_child_process=register_child_process,
    )
    _wait_for_exit(gone)
    server._register_verification_handle(gone_id, gone)
    gone_record = server._verification_state[gone_id]
    assert gone.process.poll() is not None, (
        "the child is supposed to be gone; got %r" % (gone.process.poll(),)
    )
    assert server._is_verification_in_flight(gone_record) is False, (
        "poll() returned a status, so the round is over — nothing else "
        "gets a vote"
    )


def test_the_watcher_keeps_the_rounds_human_deadlines(
    tmp_path, register_child_process, monkeypatch
):
    """事实优先说的是**生死** —— 不是「什么都不做」。

    这一轮等的那个人是有 deadline 的。那件事跟进程的死活无关：孩子
    活着，这一轮就还在等人；那个人的 deadline 到了，这一轮就得被
    暂停下来，而不是继续等一个不会来的答案。

    所以看门狗换成「问进程」之后，人的时钟不能被顺手丢掉 —— 它和
    日志静默不是一回事：日志静默是**推断**，人的 deadline 是**事实**
    （数据库里写着的到期时间）。
    """
    swept = []
    monkeypatch.setattr(verification_loop, "_expire_hitl_decisions", lambda now: 0)
    monkeypatch.setattr(
        verification_loop,
        "_handle_hitl_strict_timeout",
        lambda plan_id, now: swept.append(plan_id),
    )

    plan_id = "human-deadlines-survive"
    handle = _spawn_child(
        tmp_path, plan_id, register_child_process=register_child_process,
    )
    server._register_verification_handle(plan_id, handle)

    server._watcher_tick()

    assert plan_id in swept, (
        "the watcher may not drop the round's human deadlines — the fact "
        "comes first for liveness, not for the clock"
    )


def test_a_record_without_a_process_still_goes_to_the_legacy_ladder(
    monkeypatch,
):
    """没有进程的记录不是句柄记录 —— 它走老的那套梯子。

    线程没有退出码，问不出来「它还在吗」；那种记录只能交给老的那
    套推断，而老的那套推断必须还在。

    而它住在**自己的那张表**里：句柄表只放句柄字段，一条没有进程
    的记录放进去，这张表就不再回答「这个计划的轮次由哪个进程跑着」
    了。
    """
    checked = []
    monkeypatch.setattr(
        server, "_lazy_check_verification", lambda plan_id: checked.append(plan_id),
    )

    plan_id = "legacy-round"
    server._verification_legacy_state[plan_id] = {
        "verification_status": "running",
    }

    server._watcher_tick()

    assert plan_id in checked, (
        "a record with no process has no exit status to read; the legacy "
        "ladder is the only thing that can say anything about it"
    )
    assert plan_id not in server._verification_state, (
        "the handle table holds handle fields; a record without a process "
        "is not one of them"
    )


def test_the_quota_park_leaves_the_handle_record_untouched(
    tmp_path, register_child_process, monkeypatch
):
    """停放不碰句柄记录 —— 表里仍然只有那五个句柄字段。

    停放（``waiting_for_quota``）是**这一轮**的事实，而这一轮的事实
    住在事实容器里。句柄表回答的是另一个问题 ——「这个计划的轮次由哪个
    进程跑着」—— 而那个答案是停止流程要用来杀掉那个进程的东西。把可读
    状态塞进这张表，这张表就不再是句柄表了。

    所以这条契约是：注册一个真的子进程句柄 → 停放 → 句柄记录的键集
    必须还是那五个字段，一个可读字段都不许多出来；同时这一轮停放的
    事实要能在事实容器里读到 —— 停放不是「什么都没发生」。
    """
    plans_root = tmp_path / "plans"
    plans_root.mkdir()
    monkeypatch.setattr(server, "PLANS_DIR", plans_root)
    monkeypatch.setattr(
        server, "_state_db_path", lambda *a, **k: str(tmp_path / "state.db"),
    )

    plan_id = "quota-park-leaves-the-handle-record"
    handle = _spawn_child(
        tmp_path, plan_id, exit_code=0,
        register_child_process=register_child_process,
    )
    server._register_verification_handle(plan_id, handle, role="verification")

    verification_loop._park_verification_round_for_quota(plan_id, 3)

    record = server._verification_state.get(plan_id)
    assert isinstance(record, dict), "the handle record must still be there"
    assert set(record) == {
        "process", "role", "epoch", "token", "plan_dir",
    }, (
        "the park wrote readable facts into the handle table; got %r"
        % (sorted(record),)
    )
    for forbidden in (
        "verification_status", "verification_round", "stop_reason",
        "ended_at", "updated_at", "status", "thread",
    ):
        assert forbidden not in record, (
            "%r is a readable fact, not a handle field — the park belongs "
            "to the fact container" % (forbidden,)
        )

    legacy = server._legacy_round_record(plan_id)
    assert isinstance(legacy, dict), (
        "the parked round's facts live in the fact container"
    )
    assert legacy.get("verification_status") == "waiting_for_quota", (
        "the legacy half of the park has to actually happen; got %r"
        % (legacy.get("verification_status"),)
    )
    assert legacy.get("stop_reason") == "waiting_for_quota", (
        "the parked round has to say why it stopped; got %r"
        % (legacy.get("stop_reason"),)
    )
    assert legacy.get("ended_at") is None, (
        "a parked round is not over — it must not carry an end time"
    )
    assert legacy.get("verification_round") == 3, (
        "the parked round has to name the round it stopped at; got %r"
        % (legacy.get("verification_round"),)
    )


def test_the_quota_park_migrates_a_stray_into_the_fact_container(
    tmp_path, monkeypatch
):
    """句柄表里那条没有进程的记录 —— 停放把它迁到事实容器。

    一条**没有进程**的记录放在句柄表里，它就不是句柄记录：它是那一
    轮（进程内跑的那一轮）自己的记录，只是放错了表（见
    ``server._legacy_round_record`` —— 那条梯子第一个读的就是它）。
    停放的时候它必须被一起停放：同一轮的两个半边不许一个说
    ``running`` 一个说 ``waiting_for_quota``。而它被迁走之后，句柄表
    才真的只剩句柄记录。
    """
    plans_root = tmp_path / "plans"
    plans_root.mkdir()
    monkeypatch.setattr(server, "PLANS_DIR", plans_root)
    monkeypatch.setattr(
        server, "_state_db_path", lambda *a, **k: str(tmp_path / "state.db"),
    )

    plan_id = "quota-park-migrates-the-stray"
    server._verification_state[plan_id] = {
        "verification_status": "running",
        "verification_round": 4,
        "thread": None,
    }

    verification_loop._park_verification_round_for_quota(plan_id, 4)

    assert plan_id not in server._verification_state, (
        "the handle table holds handle records — a record without a "
        "process belongs to the fact container"
    )
    legacy = server._legacy_round_record(plan_id)
    assert isinstance(legacy, dict), (
        "the stray's record has to be in the fact container"
    )
    assert legacy.get("verification_status") == "waiting_for_quota", (
        "the stray's half of the round has to be parked too; got %r"
        % (legacy.get("verification_status"),)
    )
    assert legacy.get("stop_reason") == "waiting_for_quota", (
        "the parked round has to say why it stopped; got %r"
        % (legacy.get("stop_reason"),)
    )
    assert legacy.get("ended_at") is None, (
        "a parked round is not over — it must not carry an end time"
    )
    assert legacy.get("verification_round") == 4, (
        "the parked round has to name the round it stopped at; got %r"
        % (legacy.get("verification_round"),)
    )


def test_the_debug_injection_lands_in_the_fact_container():
    """DEBUG 注入写事实容器 —— 句柄表一个字段都不许多。

    这是句柄表之外的**第二个**同类写者。DEBUG 端点把一整份可读事实
    记录（状态、round、结果、修复任务……）塞进 ``_verification_state``：
    端点是给人看的，可它写的那张表回答的是另一个问题 ——「这个计划的
    轮次由哪个进程跑着」。事实进了那张表，句柄表就不再是句柄表，两份
    答案迟早互相矛盾（句柄说 ``running``，事实说 ``failed``）。

    所以契约是：注入之后，事实容器里读得到这份记录，句柄表里读不到
    —— 一次可读事实的写入不许碰句柄表。HTTP 契约不变：仍然是
    ``{"injected": True, "state_keys": [...]}``。
    """
    plan_id = "20261126-vp013-debug-injection"
    payload = {
        "verification_status": "failed",
        "verification_round": 2,
        "stop_reason": "the injected stop reason",
    }

    result = routes_debug.debug_inject_verification_state(plan_id, payload)

    # HTTP 契约不变。
    assert result["injected"] is True
    assert "verification_status" in result["state_keys"]
    assert "verification_round" in result["state_keys"]

    # 事实进了事实容器。
    fact = server._verification_legacy_state.get(plan_id)
    assert isinstance(fact, dict), (
        "the injected facts belong to the fact container — the handle "
        "table is not a place to keep them"
    )
    assert fact["verification_status"] == "failed"
    assert fact["verification_round"] == 2
    assert fact["stop_reason"] == "the injected stop reason"
    assert set(result["state_keys"]) == set(fact.keys()), (
        "the response must report the keys of the record that was written; "
        "got %r" % (result["state_keys"],)
    )

    # 句柄表一个字段都不许多，也没有替这条计划登记过句柄。
    assert plan_id not in server._verification_state, (
        "the debug injection wrote readable facts into the handle table; "
        "got %r" % (server._verification_state.get(plan_id),)
    )
    assert plan_id not in server._verification_handles, (
        "the debug injection registered a handle for a plan that has no "
        "worker process"
    )


def test_exit_fact_wins_over_heartbeat(
    tmp_path, register_child_process, monkeypatch
):
    """退出码到达之后，心跳的推断就让位。

    心跳过期、日志静默都是**推断**；孩子自己的退出码是**事实**。
    事实先到，结论就是事实给出的那个 —— 推断不再参与判定。

    另一半也是契约：孩子还没说话（``waitpid`` 没返回）的时候，推断
    是仅剩的证据，只能作后备。
    """
    # 收割那一半要写库；这个用例只关心判定的顺序，所以把它换成记录器。
    reaped = []
    monkeypatch.setattr(
        verification_loop,
        "_reap_delegated_round",
        lambda plan_id, state: reaped.append(plan_id),
    )

    gone_id = "exit-fact-wins"
    gone = _spawn_child(
        tmp_path, gone_id, exit_code=7, register_child_process=register_child_process,
    )
    _wait_for_exit(gone)
    server._register_verification_handle(gone_id, gone)

    events = server._watcher_tick(stale_reason="verification_log_stale")
    event = next(e for e in events if e["plan_id"] == gone_id)
    assert event["exit_code"] == 7, (
        "the exit code is the fact; got %r" % (event["exit_code"],)
    )
    assert event["reason"] == "verification_worker_failed", (
        "the exit code decides how the round ended; got %r" % (event["reason"],)
    )
    assert event["fallback"] is None, (
        "a heartbeat inference must not survive the fact that overruled it"
    )
    assert gone_id in reaped, (
        "the parent has to write the exit fact back — nobody else can"
    )

    alive_id = "heartbeat-is-only-a-fallback"
    alive = _spawn_child(
        tmp_path, alive_id, register_child_process=register_child_process,
    )
    server._register_verification_handle(alive_id, alive)

    events = server._watcher_tick(stale_reason="verification_log_stale")
    event = next(e for e in events if e["plan_id"] == alive_id)
    assert event["exit_code"] is None, (
        "the child has said nothing yet, so there is no fact to read"
    )
    assert event["reason"] is None, (
        "nothing may be concluded about a round that is still running"
    )
    assert event["fallback"] == "verification_log_stale", (
        "while the child has said nothing the heartbeat's inference is "
        "all the evidence there is; got %r" % (event["fallback"],)
    )


# ---------------------------------------------------------------------------
# 任务 19（VP-013）：按 token 找到进程组，再把组杀掉
# ---------------------------------------------------------------------------


def _process_is_alive(pid: int) -> bool:
    """一个 pid 还活着吗。

    僵尸不算活着：它已经停下来了，只是还没有被收走。把它算成活着，
    "组被杀掉了" 这句话就永远说不出口。
    """
    import subprocess as _subprocess

    try:
        completed = _subprocess.run(
            ["ps", "-o", "stat=", "-p", str(int(pid))],
            stdin=_subprocess.DEVNULL,
            stdout=_subprocess.PIPE,
            stderr=_subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
    except (OSError, _subprocess.SubprocessError):
        return False
    stat = completed.stdout.decode("utf-8", "replace").strip()
    if not stat:
        return False
    return not stat.startswith("Z")


def test_the_handle_carries_the_process_group(
    tmp_path, register_child_process
):
    """句柄带着**进程组**。

    停止要杀的是组：孩子自己起的那些进程（它的查询子进程、它起的
    服务）都在组里，按 pid 杀只杀得到孩子自己。而组是内核给的 ——
    孩子 ``start_new_session``，自己当组长，所以组号就是它的 pid。

    组属于**句柄**，不属于记录：记录是给人读的五个字段，组号是内核
    的答案，要问就去问句柄。
    """
    plan_id = "handle-pgid"
    handle = _spawn_child(
        tmp_path, plan_id, exit_code=0,
        register_child_process=register_child_process,
    )

    server._register_verification_handle(plan_id, handle)
    record = server._verification_handle(plan_id)

    assert record is not None, "the handle must be registered"
    assert int(getattr(handle, "pgid", 0) or 0) > 0, (
        "the handle must carry the group the kernel gave the child; got %r"
        % (getattr(handle, "pgid", 0),)
    )
    assert int(handle.pgid) == int(handle.process.pid), (
        "the child leads its own session, so its group is its own pid; "
        "got %r" % (handle.pgid,)
    )
    assert server._verification_worker_handle(plan_id) is handle, (
        "the caller that has to signal the group asks for the handle; "
        "the record does not carry the group"
    )


def test_the_stop_kills_the_group_the_token_names(
    tmp_path, register_child_process
):
    """停止按 **argv 里的 token** 找到组，然后把整个组杀掉。

    pid 不是身份：pid 会被回收，一个记下来的 pid 到用的时候可能已经
    属于别人了。token 是身份 —— 它写在命令行上，从进程表里读得回来。

    所以这一条要证明两件事：组是**按 token 找到**的（不是靠记 pid），
    以及组真的没了（孩子自己起的孙子也一起没了）。
    """
    plan_id = "stop-kills-by-token"
    plan_dir = tmp_path / "plans" / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)

    token = "vp013-token-on-the-command-line"
    script = (
        "import subprocess, sys, time\n"
        "grandchild = subprocess.Popen([sys.executable, '-c', "
        "'import time; time.sleep(30)'])\n"
        "print(grandchild.pid, flush=True)\n"
        "time.sleep(30)\n"
    )
    spec = ExecutorSpec(
        # 2026-11-20 (VP-013): the token rides on the command line, so
        # the kill chain and the orphan reaper can find this process
        # group by it.
        argv=[sys.executable, "-c", script, token],
        plan_dir=plan_dir,
        log_name="verification_worker.log",
        token=token,
        role=executor_runtime.ROLE_EXECUTOR,
        epoch=1,
        cwd=BACKEND_DIR,
        plan_id=plan_id,
    )
    handle = executor_runtime.spawn(spec)
    register_child_process(handle.process)
    server._register_verification_handle(plan_id, handle)

    grandchild = _read_grandchild_pid(plan_dir / "verification_worker.log")
    assert grandchild > 0, "the child must have started a grandchild"

    assert routes_verification._stop_verification_worker(plan_id) is True, (
        "the stop must have signalled the worker"
    )

    deadline = time.time() + 15.0
    while time.time() < deadline and _process_is_alive(grandchild):
        time.sleep(0.05)
    assert not _process_is_alive(grandchild), (
        "the whole group must be gone: a stop that only kills the child "
        "leaves everything the child started running"
    )


def _read_grandchild_pid(log_path: Path) -> int:
    """孩子把它自己起的那个进程的 pid 写进日志了。"""
    deadline = time.time() + 15.0
    while time.time() < deadline:
        try:
            text = log_path.read_text(encoding="utf-8")
        except OSError:
            text = ""
        for line in text.splitlines():
            line = line.strip()
            if line.isdigit():
                return int(line)
        time.sleep(0.05)
    return 0
