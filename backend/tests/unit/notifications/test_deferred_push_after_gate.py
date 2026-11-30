"""被节流挡住的更新必须**延后**，不能丢掉。

事故
----
2026-11-29 23:25：一个计划的收尾失败了（相位 ``postprocess_failed``），
但聊天里没有「收尾失败」那一张卡。相位事件 7 秒后到达，被 min_interval
（60 s）节流跳过 —— 而跳过分支当时是一个**裸 return**：注释写着
「mark pending so the NEXT tick re-tries this plan」，但实际上**没有写
任何 pending 状态**，也没有后续事件再把那个计划标脏。于是那一版卡片
永远补不回来。

节流是**节流**，不是过滤：落在窗口里的更新属于窗口的末尾，不属于
哪儿都不是。

修法
----
跳过分支把这次更新的事件种类与相位记在计划的卡片状态上
（``pending_kinds`` / ``pending_phase``），worker 的每个 tick 都会调用
``_flush_deferred``：窗口一过，**不需要新事件**就把这一次补推出去。

这里钉住的是：

* 被挡住的更新被记下来了（不再凭空消失）；
* 窗口到期后自动补推一次，而且不需要任何新事件；
* 补推走的是生产的 worker 循环（``_worker_loop``），不是内部方法；
* pending 状态是**持久**的：重启之后还在；
* 对照组：窗口之内不会被推（节流依旧是节流）。

没有真实网络调用：飞书客户端、卡片重建都被替换掉。
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

from notifications import feishu_notifier as fn
from notifications.feishu_notifier import FeishuNotifier
from notifications.state_events import KIND_PLAN_PHASE_CHANGED, StateEvent

PLAN_ID = "plan-deferred"

#: 一张够指纹、够发送的卡。
CARD: Dict[str, Any] = {
    "header": {"title": {"content": "plan x"}},
    "elements": [{"tag": "div", "text": {"content": "body"}}],
}


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


class _FakeClient:
    """记录 notifier 让飞书传输层做了什么。"""

    def __init__(self) -> None:
        self.sent: List[Dict[str, Any]] = []
        self.updated: List[Any] = []

    def send_message(self, receive_id, content, msg_type="interactive"):
        self.sent.append({"receive_id": receive_id, "content": content,
                          "msg_type": msg_type})
        return "om_new"

    def update_message(self, message_id, content):
        self.updated.append(message_id)
        return "ok"


def _write_state(tmp_path: Path, **fields) -> Dict[str, Any]:
    """手写一份卡片状态 JSON 并返回它。"""
    data: Dict[str, Any] = {"plan_id": PLAN_ID}
    data.update(fields)
    path = tmp_path / PLAN_ID / "notifications" / "feishu_card.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return data


def _read_state(tmp_path: Path) -> Dict[str, Any]:
    path = tmp_path / PLAN_ID / "notifications" / "feishu_card.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _rebuild_for(monkeypatch, notifier: FeishuNotifier, phase: str) -> None:
    """让卡片重建对这个计划报出 ``phase``。"""
    monkeypatch.setattr(
        notifier,
        "_rebuild_card",
        lambda plan_id, kinds: (CARD, phase, None, {"state": {}}),
    )


def _pushed_card(tmp_path: Path) -> None:
    """一个刚推过卡片的计划（节流窗口刚刚打开）。"""
    _write_state(
        tmp_path,
        message_id="om_old",
        telegram_message_id="1402",
        last_fingerprint="sha256:old",
        chat_id="oc_test",
        last_observed_phase="executing",
        last_push_ts=time.time(),
    )


def _gated_event(notifier: FeishuNotifier) -> None:
    """送进一个落在节流窗口内的普通（非终态）事件。"""
    notifier._on_event(StateEvent(
        kind=KIND_PLAN_PHASE_CHANGED,
        plan_id=PLAN_ID,
        payload={"phase": "executing"},
    ))
    notifier._drain_and_push()


# ---------------------------------------------------------------------------
# 被挡住的更新被记下来
# ---------------------------------------------------------------------------


def test_a_gated_event_is_recorded_instead_of_dropped(
    tmp_path, monkeypatch,
) -> None:
    """窗口之内的更新必须被**记下来**。

    旧代码在这里是一个裸 return：更新凭空消失，既没有 pending 状态，
    也没有下一次机会。
    """
    monkeypatch.setenv("PDT_PLANS_DIR", str(tmp_path))
    notifier = FeishuNotifier(
        coalesce_seconds=0.05, min_interval_seconds=3600.0,
    )
    _pushed_card(tmp_path)
    _rebuild_for(monkeypatch, notifier, "executing")
    notifier._client = _FakeClient()

    _gated_event(notifier)

    # 窗口之内不推 —— 节流依旧是节流。
    assert notifier._client.sent == []
    assert notifier._client.updated == []

    state = notifier._states[PLAN_ID]
    assert state.pending_kinds == [KIND_PLAN_PHASE_CHANGED], (
        "the held update must be recorded, not dropped"
    )
    assert state.pending_phase == "executing"
    # 持久化：重启之后还在。
    on_disk = _read_state(tmp_path)
    assert on_disk["pending_kinds"] == [KIND_PLAN_PHASE_CHANGED]
    assert on_disk["pending_phase"] == "executing"


# ---------------------------------------------------------------------------
# 窗口到期后自动补推
# ---------------------------------------------------------------------------


def test_the_deferred_push_happens_once_the_window_expires(
    tmp_path, monkeypatch,
) -> None:
    """窗口一过，那一次补推就发生 —— 不需要任何新事件。

    补推的是**旧卡**（不是新卡）：这不是一次收尾，是一次被压住的
    进度更新，它该改那张已经在聊天里的卡。
    """
    monkeypatch.setenv("PDT_PLANS_DIR", str(tmp_path))
    notifier = FeishuNotifier(
        coalesce_seconds=0.05, min_interval_seconds=3600.0,
    )
    _pushed_card(tmp_path)
    _rebuild_for(monkeypatch, notifier, "executing")
    notifier._client = _FakeClient()

    _gated_event(notifier)
    assert notifier._client.updated == []

    # 窗口过去：把上次推送的时间挪到窗口之前。
    notifier._states[PLAN_ID].last_push_ts = time.time() - 3601.0

    # 没有任何新事件 —— 队列是空的，补推是 worker 自己做的。
    assert notifier._queue.qsize() == 0
    notifier._flush_deferred()

    assert notifier._client.updated == ["om_old"], (
        "the deferred push must patch the card that is already in the chat"
    )
    assert notifier._client.sent == []
    # 补推过了，pending 也就没了（否则会再推一次）。
    assert notifier._states[PLAN_ID].pending_kinds == []
    assert notifier._states[PLAN_ID].pending_phase is None


def test_the_worker_pushes_the_deferred_plan_without_a_new_event(
    tmp_path, monkeypatch,
):
    """生产路径：worker 的每个 tick 都会把延后的那一次推出去。

    这里跑的是真的 worker 线程（``_worker_loop``）—— 延后补推不是
    某个内部方法的手工调用，是 worker 自己的 tick 做的。
    """
    monkeypatch.setenv("PDT_PLANS_DIR", str(tmp_path))
    monkeypatch.setattr(fn, "list_active_plan_ids", lambda: [])
    monkeypatch.setattr(fn, "list_stranded_card_plan_ids", lambda: [])
    notifier = FeishuNotifier(
        coalesce_seconds=0.05, min_interval_seconds=0.3,
    )
    _pushed_card(tmp_path)
    _rebuild_for(monkeypatch, notifier, "executing")
    notifier._client = _FakeClient()

    worker = threading.Thread(
        target=notifier._worker_loop, name="test-notifier", daemon=True,
    )
    worker.start()
    try:
        _gated_event(notifier)
        # 等 worker 自己把延后的那一次推出去（不需要新事件）。
        deadline = time.time() + 10.0
        while time.time() < deadline and not notifier._client.updated:
            time.sleep(0.05)
    finally:
        notifier._stop_event.set()
        worker.join(timeout=10)

    assert notifier._client.updated == ["om_old"], (
        "the worker must push the deferred update on its own, "
        "with no new event"
    )
    assert notifier._client.sent == []
    assert notifier._states[PLAN_ID].pending_kinds == []


def test_the_deferred_push_survives_a_restart(
    tmp_path, monkeypatch,
) -> None:
    """pending 是持久状态：重启之后它还在，窗口一过照样补推。

    延后的那一次如果只活在内存里，服务器一重启它就没了 —— 而重启
    恰恰是最需要「把手上有的东西推出去」的时刻。
    """
    monkeypatch.setenv("PDT_PLANS_DIR", str(tmp_path))
    notifier = FeishuNotifier(
        coalesce_seconds=0.05, min_interval_seconds=3600.0,
    )
    _pushed_card(tmp_path)
    _rebuild_for(monkeypatch, notifier, "executing")
    notifier._client = _FakeClient()

    _gated_event(notifier)
    assert notifier._states[PLAN_ID].pending_kinds

    # 重启：新进程、新 notifier，同一份磁盘状态。
    restarted = FeishuNotifier(
        coalesce_seconds=0.05, min_interval_seconds=3600.0,
    )
    restarted._client = _FakeClient()
    _rebuild_for(monkeypatch, restarted, "executing")

    state = restarted._states.get(PLAN_ID)
    assert state is None, "the state is loaded lazily, on first use"
    restarted._flush_deferred()  # 窗口没过 —— 什么也不推
    assert restarted._client.updated == []

    # 把窗口挪过去，再补推。
    with restarted._states_lock:
        loaded = restarted._states[PLAN_ID]
        loaded.last_push_ts = time.time() - 3601.0
    restarted._flush_deferred()

    assert restarted._client.updated == ["om_old"], (
        "a deferred update must survive a restart"
    )
