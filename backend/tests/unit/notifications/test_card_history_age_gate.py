"""Age gates on the stale-card paths (2026-11-30).

The bug
-------
A plan that was completed on 10-29 popped a fresh 「❌ 验证失败」 card
into the chat on 11-30, minutes after a backend restart.  Two paths
combined to do it:

  * the startup sweep treats a terminal plan whose
    ``plan_routing.updated_at`` is newer than the card's
    ``last_push_ts`` as **stranded** — but a 2026-11-04 migration had
    pushed that plan's ``updated_at`` forward, so the sweep kept
    re-adopting a month-old plan; and
  * the adopted push tried to edit the old card, Feishu answered
    HTTP 400 "card is gone", and the self-heal branch **sent a new
    message** — a historical result card at the bottom of the chat.

The fix
-------
Both paths get the same age gate, driven by
``PDT_STRANDED_CARD_MAX_AGE_HOURS`` (default 24; ``0`` disables):

  * ``list_stranded_card_plan_ids`` only considers plans whose
    ``updated_at`` is inside the window — a plan the state machine
    has not touched in a day cannot be "interrupted by THIS restart";
  * the notifier's self-heal branch only sends a replacement card
    when the plan's ``last_push_ts`` is inside the window.  An older
    card belongs to a plan that ended long ago: the dead message id
    is cleared (so it is never retried) and no new card is sent.

What is pinned here
-------------------
  * a recent stranded plan is still swept;
  * a plan whose ``updated_at`` is 30 days old is NOT swept — the
    regression that produced the 11-30 card;
  * the window is overridable by env, ``0`` disables the sweep, and
    an invalid value falls back to the default;
  * a historical plan (``last_push_ts`` outside the window) is not
    given a new card by the self-heal path — the dead id is cleared
    and a WARNING says why;
  * an active plan (recent push) still self-heals;
  * a card state without ``last_push_ts`` falls back to the plan's
    ``plan_routing`` row: terminal + old → silent, running → heals.

No network call and no live state.db/plans tree is touched — the
sweep paths and the client are stubbed or redirected to ``tmp_path``.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional
from unittest.mock import MagicMock

import pytest

from notifications import feishu_notifier as fn
from notifications import plan_dir_resolver as pdr
from notifications.feishu_client import UPDATE_GONE
from notifications.feishu_notifier import FeishuNotifier, PlanCardState
from tests.fixtures.authority_harness import insert_plan_routing_row

PLAN_ID = "plan-history"

#: A card that is good enough to fingerprint and to send.
CARD: Dict[str, Any] = {
    "header": {"title": {"content": "plan x"}},
    "elements": [{"tag": "div", "text": {"content": "body"}}],
}


@pytest.fixture(autouse=True)
def _default_window(monkeypatch) -> None:
    """Pin the env var so the developer's shell cannot change the verdict."""
    monkeypatch.delenv("PDT_STRANDED_CARD_MAX_AGE_HOURS", raising=False)


# ---------------------------------------------------------------------------
# 1. The stranded sweep's time window
# ---------------------------------------------------------------------------


def _iso(epoch: float) -> str:
    """``plan_routing.updated_at`` 的落盘格式（UTC + Z）。"""
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat().replace(
        "+00:00", "Z"
    )


@pytest.fixture
def sweep_env(tmp_path: Path, monkeypatch):
    """Point the sweep at a throwaway plans tree + state.db."""
    plans_dir = tmp_path / "plans"
    plans_dir.mkdir()
    db_path = tmp_path / "state.db"
    monkeypatch.setattr(pdr, "_plans_dir", lambda: plans_dir)
    monkeypatch.setattr(pdr, "_state_db", lambda: db_path)

    def _seed(plan_id: str, phase: str, *, updated_epoch: float,
              last_push_epoch: float) -> None:
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS plan_routing "
                "(plan_id TEXT PRIMARY KEY, current_phase TEXT, "
                " updated_at TEXT)"
            )
            # 路由行由权威 harness 写 —— 测试树里只有它写权威行。
            insert_plan_routing_row(
                conn,
                plan_id,
                replace=True,
                current_phase=phase,
                updated_at=_iso(updated_epoch),
            )
        card_dir = plans_dir / plan_id / "notifications"
        card_dir.mkdir(parents=True)
        (card_dir / "feishu_card.json").write_text(
            json.dumps({
                "plan_id": plan_id,
                "message_id": "om_old",
                "last_push_ts": last_push_epoch,
            }),
            encoding="utf-8",
        )

    return plans_dir, _seed


def test_a_recent_stranded_plan_is_still_swept(sweep_env) -> None:
    """The interrupted-today case: the sweep must keep working."""
    now = time.time()
    _, seed = sweep_env
    seed("plan-interrupted", "failed",
         updated_epoch=now, last_push_epoch=now - 3600)

    assert pdr.list_stranded_card_plan_ids() == ["plan-interrupted"]


def test_a_historical_plan_outside_the_window_is_not_swept(sweep_env) -> None:
    """The 11-30 regression: a month-old plan must not be re-adopted.

    Without the window this row matches every condition the sweep has
    (terminal, card pushed before the state change), so it would be
    pushed again on every restart — the card the operator saw.
    """
    now = time.time()
    _, seed = sweep_env
    month_ago = now - 30 * 86400
    seed("plan-October", "completed",
         updated_epoch=month_ago, last_push_epoch=month_ago - 3600)

    assert pdr.list_stranded_card_plan_ids() == []


def test_the_window_is_env_overridable(sweep_env, monkeypatch) -> None:
    """30 h old is outside the 24 h default, inside a 48 h override."""
    now = time.time()
    _, seed = sweep_env
    seed("plan-30h", "failed",
         updated_epoch=now - 30 * 3600, last_push_epoch=now - 31 * 3600)

    assert pdr.list_stranded_card_plan_ids() == []

    monkeypatch.setenv("PDT_STRANDED_CARD_MAX_AGE_HOURS", "48")
    assert pdr.list_stranded_card_plan_ids() == ["plan-30h"]


def test_zero_disables_the_sweep(sweep_env, monkeypatch) -> None:
    """``0`` is the documented off switch — even a fresh plan is skipped."""
    now = time.time()
    _, seed = sweep_env
    seed("plan-fresh", "failed",
         updated_epoch=now, last_push_epoch=now - 3600)

    monkeypatch.setenv("PDT_STRANDED_CARD_MAX_AGE_HOURS", "0")
    assert pdr.list_stranded_card_plan_ids() == []


def test_an_invalid_value_falls_back_to_the_default(sweep_env, monkeypatch) -> None:
    """A typo must degrade to 24 h, not to "sweep everything"."""
    now = time.time()
    _, seed = sweep_env
    seed("plan-recent", "failed",
         updated_epoch=now - 2 * 3600, last_push_epoch=now - 3 * 3600)
    seed("plan-old", "failed",
         updated_epoch=now - 30 * 3600, last_push_epoch=now - 31 * 3600)

    monkeypatch.setenv("PDT_STRANDED_CARD_MAX_AGE_HOURS", "not-a-number")

    assert pdr.list_stranded_card_plan_ids() == ["plan-recent"]


# ---------------------------------------------------------------------------
# 2. The self-heal age gate
# ---------------------------------------------------------------------------


@pytest.fixture
def notifier(tmp_path: Path, monkeypatch) -> FeishuNotifier:
    """A notifier whose card state lands under ``tmp_path``."""
    monkeypatch.setenv("PDT_PLANS_DIR", str(tmp_path))
    n = FeishuNotifier(coalesce_seconds=0.05, min_interval_seconds=0.0)
    client = MagicMock()
    client.update_message.return_value = UPDATE_GONE
    client.send_message.return_value = "om_new"
    n._client = client
    return n


def _state(
    notifier: FeishuNotifier,
    *,
    last_push_ts: Optional[float],
) -> PlanCardState:
    state = PlanCardState(
        plan_id=PLAN_ID,
        chat_id="oc_test",
        message_id="om_old",
        last_push_ts=last_push_ts,
    )
    notifier._states[PLAN_ID] = state
    return state


def _on_disk(tmp_path: Path) -> Dict[str, Any]:
    path = tmp_path / PLAN_ID / "notifications" / "feishu_card.json"
    return json.loads(path.read_text(encoding="utf-8"))


def test_a_historical_plan_is_not_given_a_new_card(
    notifier, tmp_path, caplog,
):
    """The 11-30 card: ``card is gone`` on a month-old plan stays silent."""
    state = _state(notifier, last_push_ts=time.time() - 25 * 3600)

    with caplog.at_level(logging.WARNING):
        ok = notifier._push_to_feishu("oc_test", state, CARD)

    client = notifier._client
    assert ok is False
    client.send_message.assert_not_called()
    assert client.update_message.call_count == 1, (
        "the dead message was attempted exactly once"
    )
    assert state.message_id is None, (
        "the dead id must be cleared so it is never patched again"
    )
    assert _on_disk(tmp_path)["message_id"] is None
    assert "not sending a new card" in caplog.text, (
        "the skip must be explained in the log, not silent"
    )


def test_an_active_plan_still_self_heals(notifier):
    """A plan that is still being kept current gets its replacement card."""
    state = _state(notifier, last_push_ts=time.time() - 60)

    ok = notifier._push_to_feishu("oc_test", state, CARD)

    assert ok is True
    notifier._client.send_message.assert_called_once()
    assert state.message_id == "om_new"


def test_a_never_pushed_historical_plan_is_not_given_a_new_card(
    notifier, monkeypatch,
):
    """No ``last_push_ts``: the routing row says terminal + old → silent."""
    state = _state(notifier, last_push_ts=None)
    monkeypatch.setattr(
        fn, "plan_routing_snapshot",
        lambda plan_id: ("completed", time.time() - 30 * 86400),
    )

    ok = notifier._push_to_feishu("oc_test", state, CARD)

    assert ok is False
    notifier._client.send_message.assert_not_called()
    assert state.message_id is None


def test_a_never_pushed_running_plan_still_self_heals(notifier, monkeypatch):
    """A running plan with a legacy card state is not history."""
    state = _state(notifier, last_push_ts=None)
    monkeypatch.setattr(
        fn, "plan_routing_snapshot",
        lambda plan_id: ("executing", time.time() - 30 * 86400),
    )

    ok = notifier._push_to_feishu("oc_test", state, CARD)

    assert ok is True
    notifier._client.send_message.assert_called_once()
    assert state.message_id == "om_new"


def test_zero_disables_the_self_heal_gate(notifier, monkeypatch):
    """``0`` turns the age gate off together with the sweep."""
    monkeypatch.setenv("PDT_STRANDED_CARD_MAX_AGE_HOURS", "0")
    state = _state(notifier, last_push_ts=time.time() - 25 * 3600)

    ok = notifier._push_to_feishu("oc_test", state, CARD)

    assert ok is True
    notifier._client.send_message.assert_called_once()
