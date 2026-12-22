"""Regression tests: the verification-progress watch keeps the card
fresh DURING a verification round.

2026-12-22: the Feishu card lagged the round by minutes.  The page
showed the VPs passing while the card still showed the count from
before the round warmed up.

Root cause: the only progress watch in the notifier watched the
EXECUTOR's state (``/api/execution/{id}/progress``).  While a
verification round runs the executor is idle — the round is judging
verdicts and running VPs — so that state does not move, the watch has
nothing to report, and the card keeps whatever the round last painted.
The stale watchdog was the only thing left that could repaint it, and
it waits five minutes.

The watch now polls the ROUND's own progress
(``/api/verification/{id}/progress`` — the same payload the card is
built from) and enqueues a synthetic event when its fingerprint moves.

Contract pinned here:

  * first sight records the baseline WITHOUT enqueuing (the startup
    sweep already pushed one fresh card per active plan);
  * a count change enqueues exactly one synthetic event carrying
    ``sub_kind="verif_progress_watch"`` — with NO file touched;
  * a single VP's status change is a change too, so the card's
    "current VP" line and the counts catch up;
  * an unchanged round enqueues nothing;
  * an unreadable / empty progress payload is skipped without
    crashing;
  * the worker loop actually calls the watch — a watch that is never
    wired into the tick would satisfy every test above.
"""

from __future__ import annotations

import queue
import threading
import time
from typing import Any, Optional

import pytest

from notifications.feishu_notifier import FeishuNotifier
from notifications.state_events import KIND_PLAN_PHASE_CHANGED

PLAN_ID = "plan-verif-watch"


@pytest.fixture
def notifier() -> FeishuNotifier:
    return FeishuNotifier(coalesce_seconds=0.05, min_interval_seconds=0.0)


def _drain(notifier: FeishuNotifier) -> list:
    events = []
    while True:
        try:
            events.append(notifier._queue.get_nowait())
        except queue.Empty:
            return events


def _progress(**overrides: Any) -> dict:
    """A payload shaped like ``/api/verification/{id}/progress``."""
    payload: dict = {
        "plan_id": PLAN_ID,
        "verification_status": "running",
        "verification_round": 2,
        "verification_max_rounds": 5,
        "current_vp": {"id": "VP-011", "title": "写门禁"},
        "activity": {
            "kind": "judging", "label": "判断中 `VP-011`", "vp_id": "VP-011",
        },
        "completed_vps": ["VP-010"],
        "failed_vps": [],
        "skipped_vps": [],
        "pending_vps": ["VP-012"],
        "vps": [
            {"id": "VP-010", "status": "completed"},
            {"id": "VP-011", "status": "running"},
            {"id": "VP-012", "status": "pending"},
        ],
        "layer_summaries": {},
        "counts": {
            "completed": 1, "failed": 0, "skipped": 0,
            "in_progress": 1, "pending": 1, "total": 3,
        },
        "reuse": None,
    }
    payload.update(overrides)
    return payload


def _setup(monkeypatch, payloads, plan_id: str = PLAN_ID) -> dict:
    """Point the watch at a scripted progress feed (no files involved)."""
    state = {"payload": payloads[0] if payloads else None}
    monkeypatch.setattr(
        "notifications.feishu_notifier.list_active_plan_ids",
        lambda: [plan_id],
    )

    def _fetch(pid, base_url=None):
        return state["payload"]

    monkeypatch.setattr(
        "notifications.feishu_notifier.fetch_verification_progress", _fetch,
    )
    # The exec watch shares the tick; keep it out of the way.
    monkeypatch.setattr(
        "notifications.feishu_notifier.fetch_execution_progress",
        lambda pid, base_url=None: None,
    )
    state["set"] = lambda p: state.__setitem__("payload", p)
    return state


def test_first_sight_baselines_without_enqueue(notifier, monkeypatch):
    _setup(monkeypatch, [_progress()])
    notifier._watch_verification_progress()
    assert _drain(notifier) == []
    assert notifier._verif_watch_refreshes == 0


def test_counts_change_enqueues_one_synthetic_event(notifier, monkeypatch):
    """The round moved — the card must be repainted.

    This is the regression: the counts are what the card's bar reads,
    and while the exec fingerprint stayed still the card sat on the
    counts the round had before it warmed up.
    """
    state = _setup(monkeypatch, [_progress()])
    notifier._watch_verification_progress()  # baseline
    _drain(notifier)

    state["set"](_progress(counts={
        "completed": 70, "failed": 0, "skipped": 0,
        "in_progress": 30, "pending": 0, "total": 100,
    }))
    notifier._watch_verification_progress()

    events = _drain(notifier)
    assert len(events) == 1
    assert events[0].kind == KIND_PLAN_PHASE_CHANGED
    assert events[0].plan_id == PLAN_ID
    assert events[0].payload.get("sub_kind") == "verif_progress_watch"
    assert notifier._verif_watch_refreshes == 1


def test_single_vp_status_change_enqueues(notifier, monkeypatch):
    """One VP moving is a change — the card names the VP in flight."""
    state = _setup(monkeypatch, [_progress()])
    notifier._watch_verification_progress()  # baseline
    _drain(notifier)

    moved = _progress()
    moved["vps"] = [
        {"id": "VP-010", "status": "completed"},
        {"id": "VP-011", "status": "completed"},
        {"id": "VP-012", "status": "running"},
    ]
    state["set"](moved)
    notifier._watch_verification_progress()

    events = _drain(notifier)
    assert len(events) == 1
    assert events[0].payload.get("sub_kind") == "verif_progress_watch"
    assert notifier._verif_watch_refreshes == 1


def test_verdict_list_order_is_not_a_change(notifier, monkeypatch):
    """The endpoint may hand the lists back in another order.

    An order change is not progress: reacting to it would repaint the
    card for nothing.
    """
    state = _setup(monkeypatch, [_progress()])
    notifier._watch_verification_progress()  # baseline
    _drain(notifier)

    reordered = _progress()
    reordered["completed_vps"] = ["VP-010"]
    reordered["vps"] = list(reversed(reordered["vps"]))
    state["set"](reordered)
    notifier._watch_verification_progress()

    assert _drain(notifier) == []
    assert notifier._verif_watch_refreshes == 0


def test_unchanged_round_enqueues_nothing(notifier, monkeypatch):
    _setup(monkeypatch, [_progress()])
    notifier._watch_verification_progress()  # baseline
    _drain(notifier)
    notifier._watch_verification_progress()
    assert _drain(notifier) == []
    assert notifier._verif_watch_refreshes == 0


@pytest.mark.parametrize("payload", [None, {}])
def test_unreadable_progress_is_skipped_silently(notifier, monkeypatch, payload):
    _setup(monkeypatch, [payload])
    notifier._watch_verification_progress()
    assert _drain(notifier) == []
    assert notifier._verif_watch_refreshes == 0


def test_fetch_failure_is_skipped_silently(notifier, monkeypatch):
    monkeypatch.setattr(
        "notifications.feishu_notifier.list_active_plan_ids",
        lambda: [PLAN_ID],
    )

    def _boom(pid, base_url=None):
        raise RuntimeError("backend down")

    monkeypatch.setattr(
        "notifications.feishu_notifier.fetch_verification_progress", _boom,
    )
    notifier._watch_verification_progress()  # must not raise
    assert _drain(notifier) == []
    assert notifier._verif_watch_refreshes == 0


def test_stats_expose_the_verif_watch_counter(notifier, monkeypatch):
    """The counter is an operator's window into the watch."""
    state = _setup(monkeypatch, [_progress()])
    notifier._watch_verification_progress()  # baseline
    _drain(notifier)

    state["set"](_progress(verification_status="passed"))
    notifier._watch_verification_progress()

    assert notifier.stats()["verif_watch_refreshes"] == 1


# ---------------------------------------------------------------------------
# The fingerprint helper itself
# ---------------------------------------------------------------------------


def test_fingerprint_none_for_contentless_payloads():
    for payload in (None, {}, []):
        assert FeishuNotifier._verification_state_fingerprint(payload) is None


def test_fingerprint_ignores_vp_order():
    a = FeishuNotifier._verification_state_fingerprint(_progress())
    reordered = _progress()
    reordered["vps"] = list(reversed(reordered["vps"]))
    b = FeishuNotifier._verification_state_fingerprint(reordered)
    assert a == b


def test_fingerprint_moves_with_the_counts():
    a = FeishuNotifier._verification_state_fingerprint(_progress())
    b = FeishuNotifier._verification_state_fingerprint(_progress(counts={
        "completed": 2, "failed": 0, "skipped": 0,
        "in_progress": 1, "pending": 0, "total": 3,
    }))
    assert a != b


# ---------------------------------------------------------------------------
# The wiring: the worker loop must run the watch
# ---------------------------------------------------------------------------


def test_worker_loop_runs_the_verification_watch(notifier, monkeypatch):
    """Every test above calls the watch directly.

    This one goes through the loop that runs in production, so a watch
    that is never wired into the tick cannot pass the suite.
    """
    state = _setup(monkeypatch, [_progress()])
    # The rest of the tick is not what this test is about.
    monkeypatch.setattr(notifier, "_watch_stale_cards", lambda: None)
    monkeypatch.setattr(
        notifier, "_drain_and_push", lambda final_flush=False: None,
    )
    monkeypatch.setattr(
        notifier, "_flush_deferred", lambda force=False: None,
    )

    worker = threading.Thread(target=notifier._worker_loop, daemon=True)
    worker.start()
    try:
        deadline = time.time() + 5.0
        while time.time() < deadline and not notifier._verif_watch:
            time.sleep(0.02)
        assert notifier._verif_watch, (
            "the worker loop did not run the verification watch"
        )

        state["set"](_progress(counts={
            "completed": 70, "failed": 0, "skipped": 0,
            "in_progress": 30, "pending": 0, "total": 100,
        }))

        events: list = []
        deadline = time.time() + 5.0
        while time.time() < deadline:
            events = _drain(notifier)
            if events:
                break
            time.sleep(0.02)
        assert len(events) == 1, (
            f"the worker loop did not enqueue a refresh; got {events!r}"
        )
        assert events[0].payload.get("sub_kind") == "verif_progress_watch"
    finally:
        notifier._stop_event.set()
        worker.join(timeout=5.0)
