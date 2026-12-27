"""收尾失败（``postprocess_failed``）必须出现在飞书卡片上 —— 改旧卡，不弹新卡。

事故
----
2026-11-29 23:25：两个计划的收尾都失败了（相位 ``postprocess_failed``），
但聊天里没有「收尾失败」那一张卡：

* 23:25:18 与 23:25:33 各推过一张 ``post_processing`` 的卡；
* 7 秒后 ``postprocess_failed`` 的相位事件到达，被 min_interval（60 s）
  的节流跳过；
* 该相位**不在** ``TERMINAL_PHASES`` 里，所以当时没有任何东西为它开
  bypass —— 跳过分支当时是一个裸 return，那一版卡片永远补不回来。

修法（第一版，2026-11-30）
--------------------------
``postprocess_failed`` 进 ``TERMINAL_PHASES``（通知层一份、
``routes.plans`` 一份，两边相等由既有的 pin 测试钉住）。终态相位会
旋转卡片（清掉 message id，于是下一次推送走「还没有 message id」
那条路，发一张**新卡**），而旋转同时就是一次 bypass —— 失败卡立刻
出，不被 60 s 节流挡住。

规则变了（2026-12-27）
---------------------
操作员的要求：「某个plan停止了……我不太希望它弹个新卡片；但如果它
重新启动了，我倒希望它弹个新卡片。」

所以终态**不再旋转卡片**了：终态相位只**记下**这次结束
（``last_terminal_phase``），卡还是原来那张卡，终态写进那张卡里
（``update_message``），聊天里不再多出一张卡。只有**重新启动**才
发新卡 —— 见 ``_maybe_rotate_card_for_restart`` 与
``test_card_new_message_on_restart.py``。

于是在节流窗口里的终态事件，走的是**延后**那条路（2026-11-30 的
修法：跳过分支不再丢弃，而是把事件种类与相位记在计划的卡片状态上，
worker 每个 tick 在窗口到期后补推一次）：补推改的是**旧卡**，不是
新卡 —— 一张被压住的卡是晚到的卡，不是丢掉的卡，更不是第二张卡。

这里钉住的是：

* ``postprocess_failed`` 在终态集合里；
* 落在节流窗口内的 ``postprocess_failed`` 事件**不会丢**：它被记下来，
  窗口一过就补推，补推的是**改旧卡**（``update_message``），不是
  发新卡；
* 终态的结束被记下来了 —— 续跑（``postprocess_failed`` →
  ``post_processing``）之后再次收尾失败，仍然被记成一次新的结束，
  而重启旋转读的就是这份记录；
* 对照组：非终态相位落在窗口内依旧被挡住（bypass 只属于
  ``KIND_PLAN_CLOSED`` / ``plan_restarted`` / ``stale_refresh``）。

没有真实网络调用：飞书客户端、卡片重建都被替换掉。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

from notifications.feishu_notifier import TERMINAL_PHASES, FeishuNotifier
from notifications.state_events import KIND_PLAN_PHASE_CHANGED, StateEvent

PLAN_ID = "plan-postprocess-failed"

#: 一张够指纹、够发送的卡。
CARD: Dict[str, Any] = {
    "header": {"title": {"content": "plan x"}},
    "elements": [{"tag": "div", "text": {"content": "body"}}],
}


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def notifier(tmp_path, monkeypatch) -> FeishuNotifier:
    """一个 plans 根目录指向 ``tmp_path`` 的 notifier。

    卡片状态落在 ``<tmp_path>/<plan_id>/notifications/feishu_card.json``，
    ``PDT_PLANS_DIR`` 是受支持的指向方式，测试因此不会碰到操作员真实的
    ``plans/`` 目录树。
    """
    monkeypatch.setenv("PDT_PLANS_DIR", str(tmp_path))
    return FeishuNotifier(coalesce_seconds=0.05, min_interval_seconds=0.0)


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


def _finishing_card(tmp_path: Path) -> None:
    """一个刚刚推过「收尾中」卡片的计划。"""
    _write_state(
        tmp_path,
        message_id="om_old",
        telegram_message_id="1402",
        last_fingerprint="sha256:old",
        chat_id="oc_test",
        last_observed_phase="post_processing",
        last_push_ts=time.time(),
    )


# ---------------------------------------------------------------------------
# 终态相位集合
# ---------------------------------------------------------------------------


def test_postprocess_failed_is_a_terminal_phase() -> None:
    """收尾失败是收尾阶段的**结束**，它必须落在终态集合里。

    终态相位不再旋转卡片了，但它**记下**这次结束 —— 而重启旋转读的
    就是这份记录：没有它，一次「停掉之后再启动」会被当成内部重发，
    正在跑的计划就会顶着上一轮那张卡。
    """
    assert "postprocess_failed" in TERMINAL_PHASES, (
        f"postprocess_failed must be a terminal phase, got {TERMINAL_PHASES}"
    )


def test_the_two_terminal_phase_sets_still_agree() -> None:
    """通知层与 ``routes.plans`` 的终态集合必须仍然相等。

    一份集合说「结束了」、另一份说「还在跑」，卡片和列表就会对不上：
    聊天里已经收尾的计划，在列表里还挂着。
    """
    import server  # noqa: F401  — 先导入：routes.plans 会导入它
    from routes import plans

    assert TERMINAL_PHASES == set(plans.TERMINAL_PHASES), (
        "the notifier's terminal phase set has drifted from "
        "routes.plans.TERMINAL_PHASES"
    )


# ---------------------------------------------------------------------------
# 节流窗口内的终态事件
# ---------------------------------------------------------------------------


def test_the_postprocess_failed_card_is_not_swallowed_by_the_min_interval(
    tmp_path, monkeypatch,
) -> None:
    """失败卡不能丢 —— 晚到可以，丢掉不行。

    计划刚推过「收尾中」的卡片（``last_push_ts`` 是现在），收尾失败
    的相位事件落在 min_interval（这里设成 1 小时）窗口之内。终态相位
    不再是 bypass（2026-12-27），所以闸门把它**延后**：事件种类与相位
    被记在计划的卡片状态上，窗口一过 worker 就补推一次 —— 不需要任何
    新事件。

    补推改的是**旧卡**：收尾失败写进「收尾中」那张卡里，聊天里不再
    多出一张卡。
    """
    monkeypatch.setenv("PDT_PLANS_DIR", str(tmp_path))
    notifier = FeishuNotifier(
        coalesce_seconds=0.05, min_interval_seconds=3600.0,
    )
    _finishing_card(tmp_path)
    _rebuild_for(monkeypatch, notifier, "postprocess_failed")
    notifier._client = _FakeClient()

    # 路由 CAS 在相位变化时一起发出来的事件：新相位跟着事件走。
    # ``_on_event`` 就是总线入口，事件走的正是这条路。
    notifier._on_event(StateEvent(
        kind=KIND_PLAN_PHASE_CHANGED,
        plan_id=PLAN_ID,
        payload={"phase": "postprocess_failed"},
    ))
    notifier._drain_and_push()

    client = notifier._client
    # 窗口之内不推 —— 节流依旧是节流。
    assert client.sent == []
    assert client.updated == []
    # 但它被记下来了，不是凭空消失。
    state = notifier._states[PLAN_ID]
    assert state.pending_kinds == [KIND_PLAN_PHASE_CHANGED]
    assert state.pending_phase == "postprocess_failed"

    # 窗口过去 —— 补推一次，不需要新事件。
    state.last_push_ts = time.time() - 3601.0
    notifier._flush_deferred()

    assert client.updated == ["om_old"], (
        "the 收尾失败 card must patch the 收尾中 card that is already "
        "in the chat"
    )
    assert client.sent == [], (
        "a throttled terminal update must never cost a second card"
    )
    # 卡片还是原来那张。
    assert notifier._states[PLAN_ID].message_id == "om_old"
    # 终态相位被记下来了 —— 续跑（postprocess_failed → post_processing）
    # 之后再次收尾失败，仍然会被记成一次新的结束。
    assert notifier._states[PLAN_ID].last_terminal_phase == "postprocess_failed"
    assert _read_state(tmp_path)["last_terminal_phase"] == "postprocess_failed"


def test_a_non_terminal_phase_is_still_gated(
    tmp_path, monkeypatch,
) -> None:
    """对照组：闸门依旧是闸门。

    非终态相位落在窗口内依旧被挡住（它会被**延后**，见
    ``test_deferred_push_after_gate.py``，但不会立刻推）。
    """
    monkeypatch.setenv("PDT_PLANS_DIR", str(tmp_path))
    notifier = FeishuNotifier(
        coalesce_seconds=0.05, min_interval_seconds=3600.0,
    )
    _finishing_card(tmp_path)
    _rebuild_for(monkeypatch, notifier, "post_processing")
    notifier._client = _FakeClient()

    notifier._on_event(StateEvent(
        kind=KIND_PLAN_PHASE_CHANGED,
        plan_id=PLAN_ID,
        payload={"phase": "post_processing"},
    ))
    notifier._drain_and_push()

    assert notifier._client.sent == []
    assert notifier._client.updated == []
