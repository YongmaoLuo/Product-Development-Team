"""The verification round's liveness is answered by its **handle**.

Background
----------
The verification start used to decide "is a round already running?" by
reading the round's **status string**.  A status string is a copy of an
older moment: a round whose process died keeps saying ``"running"``
forever, and every later ``/start`` was refused with
``EXECUTOR_RUNNING`` for a round nobody was running.  The other side of
the same mistake is just as bad — a live round with no status string at
all was **not** seen as running, so the start admitted a second round
over the same plan.

What is pinned here
-------------------
``server._verification_process_is_alive`` answers the question from the
handle the round owns, and from nothing else:

* a **delegated** round is a child process — the handle registry
  (``_verification_state``) records it, and ``Popen.poll() is None`` is
  the kernel's own answer;
* the **legacy** in-process round is a thread — its handle lives in the
  round's own record, and ``is_alive()`` is the thread's answer;
* a record with **no handle at all** is not running — including a
  record that says ``verification_status == "running"``.

The last case is the regression this helper exists for: the status
string is not an answer, and the helper must not be able to reach it.
That is also why the helper does not go through
``_is_legacy_verification_in_flight`` — that function falls back to the
status string when there is no thread, and a fallback that reads a
string is exactly the answer this helper must not give.  The last two
cases below pin that structurally, on the helper's own source.
"""

from __future__ import annotations

import ast
import inspect
from typing import Any, Iterator, Optional

import pytest

import server


# ---------------------------------------------------------------------------
# doubles
# ---------------------------------------------------------------------------


class _FakeProc:
    """A process handle whose answer is scripted."""

    def __init__(self, returncode: Optional[int]) -> None:
        self.returncode = returncode
        self.pid = 4242

    def poll(self) -> Optional[int]:
        return self.returncode


class _ProcHandle:
    """The object shape a handle arrives in (``.process`` attribute)."""

    def __init__(self, process: Any) -> None:
        self.process = process
        self.pid = getattr(process, "pid", 0)


class _FakeThread:
    """A thread handle whose answer is scripted."""

    def __init__(self, alive: bool) -> None:
        self._alive = alive

    def is_alive(self) -> bool:
        return self._alive


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def clean_registries():
    """The two in-memory registries, empty before and after each case."""
    server._verification_state.pop("vp047-liveness-probe", None)
    server._verification_legacy_state.pop("vp047-liveness-probe", None)
    server._verification_handles.pop("vp047-liveness-probe", None)
    yield
    server._verification_state.pop("vp047-liveness-probe", None)
    server._verification_legacy_state.pop("vp047-liveness-probe", None)
    server._verification_handles.pop("vp047-liveness-probe", None)


PLAN = "vp047-liveness-probe"


def _register_process(process: Any) -> None:
    """File a process handle in the handle registry, the way production does."""
    server._verification_state[PLAN] = {
        "process": process,
        "role": "verification",
        "epoch": 1,
        "token": "probe-token",
        "plan_dir": "/tmp",
    }


# ---------------------------------------------------------------------------
# 1. the delegated round — a process handle
# ---------------------------------------------------------------------------


def test_a_live_process_handle_is_alive():
    """A child that has not exited is running.  The kernel says so."""
    _register_process(_FakeProc(None))

    assert server._verification_process_is_alive(PLAN) is True


def test_an_exited_process_handle_is_not_alive():
    """A child that has exited is not running — the exit code is the fact."""
    _register_process(_FakeProc(1))

    assert server._verification_process_is_alive(PLAN) is False


def test_a_reaped_process_handle_is_not_alive():
    """A child that was reaped (exit code 0) is not running either."""
    _register_process(_FakeProc(0))

    assert server._verification_process_is_alive(PLAN) is False


def test_a_process_handle_in_the_object_shape_is_asked_too():
    """A handle that arrives as an object is asked the same question.

    The registry holds records (dicts) but the machinery holds handles
    (objects with a ``.process``); both shapes carry the same process,
    so both are asked the same way.
    """
    server._verification_state[PLAN] = {
        "process": _ProcHandle(_FakeProc(None)),
        "role": "verification",
        "epoch": 1,
        "token": "probe-token",
        "plan_dir": "/tmp",
    }

    assert server._verification_process_is_alive(PLAN) is True


# ---------------------------------------------------------------------------
# 2. the legacy round — a thread handle
# ---------------------------------------------------------------------------


def test_a_live_legacy_thread_is_alive():
    """The in-process round is a thread, and a live thread is running."""
    server._verification_legacy_state[PLAN] = {
        "verification_status": "running",
        "thread": _FakeThread(True),
    }

    assert server._verification_process_is_alive(PLAN) is True


def test_a_finished_legacy_thread_is_not_alive():
    """A thread that has finished is not running — the thread is the fact."""
    server._verification_legacy_state[PLAN] = {
        "verification_status": "running",
        "thread": _FakeThread(False),
    }

    assert server._verification_process_is_alive(PLAN) is False


# ---------------------------------------------------------------------------
# 3. no handle at all
# ---------------------------------------------------------------------------


def test_a_status_string_alone_is_not_alive():
    """只有状态字符串 → 不是「在跑」。

    这是旧契约的形状：一条 ``verification_status="running"`` 的记录，
    没有进程句柄也没有线程句柄。旧的门读字符串，于是它说「在跑」，
    每一次 ``/start`` 都被 ``EXECUTOR_RUNNING`` 挡掉 —— 而没有任何
    东西在跑。
    """
    server._verification_legacy_state[PLAN] = {
        "verification_status": "running",
    }

    assert server._verification_process_is_alive(PLAN) is False


def test_an_unregistered_plan_is_not_alive():
    """没有任何记录的计划不是「在跑」。"""
    assert server._verification_process_is_alive(PLAN) is False


# ---------------------------------------------------------------------------
# 4. the helper's own shape
# ---------------------------------------------------------------------------


def test_the_helper_does_not_read_a_status_string():
    """帮手自己不读 ``verification_status``。

    结构性地钉住：不是「今天没读」，而是「读不到」—— 帮手自己的源码
    里不出现这个字段名。
    """
    tree = ast.parse(inspect.getsource(server._verification_process_is_alive))
    read = [
        node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and node.attr == "verification_status"
    ]
    read += [
        node.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Name) and node.id == "verification_status"
    ]

    assert read == [], (
        "the helper must not read a status string: "
        f"{sorted(set(read))}"
    )


def test_the_helper_does_not_delegate_to_the_legacy_status_fallback():
    """帮手不经过 ``_is_legacy_verification_in_flight``。

    那个函数在没有线程时会回落到状态字符串 —— 回落本身就是这个帮手
    不该给的答案，所以它必须自己问句柄。
    """
    tree = ast.parse(inspect.getsource(server._verification_process_is_alive))
    called = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                called.append(func.id)
            elif isinstance(func, ast.Attribute):
                called.append(func.attr)

    assert "_is_legacy_verification_in_flight" not in called, called


# ---------------------------------------------------------------------------
# 5. the round that was WRITTEN OFF
# ---------------------------------------------------------------------------
#
# A thread cannot be killed.  When the watchdog declares a round dead, the
# coding tool reads the kill as an empty reply and starts a retry two
# seconds later — so the thread is still there long after the verdict.
#
# The death sequence handed the plan back all the same: the round's
# processes were killed, the plan's workflow lease was released, and the
# round was WRITTEN OFF (the durable mark of ``zombie_rounds`` says that
# this round may not take the plan back and may not write an ending for
# it).  A round that carries that mark does not own the plan any more,
# so the thread it leaves behind is a leftover winding down — not a round
# that is running.
#
# Without this the plan was locked out of its own recovery: the watchdog
# wrote it off, and then every later ``/start`` was refused with
# ``EXECUTOR_RUNNING`` — for a round that had already been handed back.


def test_a_written_off_round_is_not_running_for_the_plan_any_more(
    tmp_path, monkeypatch,
):
    """被写掉的轮次留下的线程，不再是「在跑」。

    这一格是 E2E ``test_e2e_second_start_is_accepted_after_death`` 的
    单元形状：判死把计划交回来了，残留线程不许再把它锁死。
    """
    import zombie_rounds

    monkeypatch.setattr(server, "PLANS_DIR", tmp_path)
    plan_dir = tmp_path / PLAN
    plan_dir.mkdir()

    token = "verification_loop-1-written-off"
    zombie_rounds.invalidate(
        plan_dir, token,
        reason="verification_log_stale", actor="verification_watchdog",
    )
    server._verification_legacy_state[PLAN] = {
        "verification_status": "failed",
        "thread": _FakeThread(True),
        "round_token": token,
    }

    assert server._verification_process_is_alive(PLAN) is False


def test_a_round_that_was_not_written_off_is_still_running(
    tmp_path, monkeypatch,
):
    """没有被写掉的轮次，线程活着就是活着。

    负控：那张标记是唯一的区别。没有它，门就必须照旧回答「在跑」。
    """
    monkeypatch.setattr(server, "PLANS_DIR", tmp_path)
    (tmp_path / PLAN).mkdir()

    server._verification_legacy_state[PLAN] = {
        "verification_status": "running",
        "thread": _FakeThread(True),
        "round_token": "verification_loop-2-still-running",
    }

    assert server._verification_process_is_alive(PLAN) is True


def test_a_round_of_another_plan_written_off_does_not_answer_for_this_one(
    tmp_path, monkeypatch,
):
    """标记是按轮次身份命名的：别人的死亡不是这一轮的死。

    负控：一张按轮次命名的标记不许变成「这个计划上没有轮次了」。
    """
    import zombie_rounds

    monkeypatch.setattr(server, "PLANS_DIR", tmp_path)
    plan_dir = tmp_path / PLAN
    plan_dir.mkdir()

    zombie_rounds.invalidate(
        plan_dir, "verification_loop-9-somebody-else",
        reason="verification_log_stale", actor="verification_watchdog",
    )
    server._verification_legacy_state[PLAN] = {
        "verification_status": "running",
        "thread": _FakeThread(True),
        "round_token": "verification_loop-3-mine",
    }

    assert server._verification_process_is_alive(PLAN) is True
