"""收尾失败（``postprocess_failed``）必须出现在飞书卡片上。

事故
----
2026-11-29 23:25：两个计划的收尾都失败了（相位 ``postprocess_failed``），
但聊天里没有「收尾失败」那一张卡：

* 23:25:18 与 23:25:33 各推过一张 ``post_processing`` 的卡；
* 7 秒后 ``postprocess_failed`` 的相位事件到达，被 min_interval（60 s）
  的节流跳过；
* 该相位**不在** ``TERMINAL_PHASES`` 里，所以
  ``_maybe_rotate_card_for_terminal`` 不会为它开 bypass —— 跳过分支
  当时是一个裸 return，那一版卡片永远补不回来。

对照：2026-11-30 09:22 同一个计划再次进入 ``postprocess_failed`` 时
（距上次推送已经很久，节流窗口早过了），卡片就正常推出了 ——
所以问题只出在「节流窗口内的终态事件」。

修法
----
``postprocess_failed`` 进 ``TERMINAL_PHASES``（通知层一份、
``routes.plans`` 一份，两边相等由既有的 pin 测试钉住）。终态相位会
旋转卡片（清掉 message id，于是下一次推送走「还没有 message id」
那条路，发一张**新卡**），而旋转同时就是一次 bypass —— 失败卡立刻
出，不被 60 s 节流挡住。

这里钉住的是：

* ``postprocess_failed`` 在终态集合里；
* 落在节流窗口内的 ``postprocess_failed`` 事件**立刻**推出卡片，而且
  推的是一张**新卡**（不是改旧卡）；
* 对照组：非终态相位落在窗口内依旧被挡住 —— bypass 来自旋转，不是
  把闸门拆了。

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

    终态相位会旋转卡片（清掉 message id，发一张新卡），旋转同时
    就是一次 bypass（推送不等节流窗口）。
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
    """失败卡必须**立刻**出 —— 事故就出在这个窗口里。

    计划刚推过「收尾中」的卡片（``last_push_ts`` 是现在），收尾失败
    的相位事件落在 min_interval（这里设成 1 小时）窗口之内。旋转是
    bypass，所以这张「收尾失败」的新卡立刻推出，而不是等窗口过去
    —— 而且窗口过去也不会有第二个事件来救它。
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
    assert len(client.sent) == 1, (
        "the 收尾失败 card must not wait for the min-interval window"
    )
    assert client.updated == [], (
        "the card must be a NEW card at the bottom of the chat, "
        "not an edit of the 收尾中 one"
    )
    assert notifier._states[PLAN_ID].message_id == "om_new"
    # 终态相位被记下来了 —— 续跑（postprocess_failed → post_processing）
    # 之后再次收尾失败，仍然会旋转出自己的一张卡。
    assert notifier._states[PLAN_ID].last_terminal_phase == "postprocess_failed"
    assert _read_state(tmp_path)["last_terminal_phase"] == "postprocess_failed"


def test_a_non_terminal_phase_is_still_gated(
    tmp_path, monkeypatch,
) -> None:
    """对照组：bypass 来自**旋转**，不是把闸门拆了。

    没有终态相位就没有旋转，没有旋转就要受节流管 —— 窗口内的更新
    依旧被挡住（它会被**延后**，见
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
