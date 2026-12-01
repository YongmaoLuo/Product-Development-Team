"""The application keeps the recent state events — the counters cannot say which.

Why
---
The in-process state bus publishes every state change: a plan's phase
moved, a round started, a plan closed.  Its counters answer ONE
question — "how many events were published?" — and several questions are
not that one:

* "was the terminal published exactly once?" (a second ``plan_closed``
  pushes a second card for the same plan);
* "did the plan reach its terminal phase in one move, or in two?".

Both are questions about the events themselves, so something has to keep
them.  The bus is deliberately tiny, so the history lives in the
application, as a **subscriber** — the bus's own documented extension
point — and the debug endpoint reads it from there.

What is pinned here
-------------------
* a published event is remembered with its kind, its plan id and its
  payload;
* the list is ordered oldest first (the order they happened in);
* it can be narrowed to one plan;
* it is **bounded**: a server that has published ten thousand events must
  not remember ten thousand of them — the history lives in a
  long-running process, and its memory has to be bounded by
  construction.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import server as srv  # noqa: E402
from notifications.state_events import (  # noqa: E402
    KIND_PLAN_CLOSED,
    KIND_PLAN_PHASE_CHANGED,
    StateEvent,
    publish_safe,
)


@pytest.fixture(autouse=True)
def empty_history():
    """The history is empty before and after each case."""
    with srv._recent_state_events_lock:
        srv._recent_state_events.clear()
    yield
    with srv._recent_state_events_lock:
        srv._recent_state_events.clear()


def _publish(kind: str, plan_id: str, **payload: Any) -> None:
    publish_safe(kind, plan_id, **payload)


def test_a_published_event_is_remembered_with_its_kind_and_payload():
    """发布过的事件记得住：类型、计划、载荷都在。"""
    _publish(
        KIND_PLAN_PHASE_CHANGED, "p1",
        phase="completed", previous_phase="verification_running",
    )

    events = srv._recent_state_event_records()
    assert len(events) == 1, events
    event = events[0]
    assert event["kind"] == KIND_PLAN_PHASE_CHANGED, event
    assert event["plan_id"] == "p1", event
    assert event["payload"]["phase"] == "completed", event
    assert event["payload"]["previous_phase"] == "verification_running", event


def test_the_events_are_ordered_oldest_first():
    """顺序是发生过的顺序。"""
    _publish(KIND_PLAN_PHASE_CHANGED, "p1", phase="verification_running")
    _publish(KIND_PLAN_PHASE_CHANGED, "p1", phase="completed")
    _publish(KIND_PLAN_CLOSED, "p1", status="passed")

    kinds = [event["kind"] for event in srv._recent_state_event_records()]
    assert kinds == [
        KIND_PLAN_PHASE_CHANGED,
        KIND_PLAN_PHASE_CHANGED,
        KIND_PLAN_CLOSED,
    ], kinds
    phases = [
        event["payload"].get("phase")
        for event in srv._recent_state_event_records()
        if event["kind"] == KIND_PLAN_PHASE_CHANGED
    ]
    assert phases == ["verification_running", "completed"], phases


def test_the_events_can_be_narrowed_to_one_plan():
    """按计划收窄：别的计划的事件不是这个计划的。"""
    _publish(KIND_PLAN_CLOSED, "p1", status="passed")
    _publish(KIND_PLAN_CLOSED, "p2", status="failed")

    events = srv._recent_state_event_records(plan_id="p1")
    assert [event["plan_id"] for event in events] == ["p1"], events
    assert len(srv._recent_state_event_records()) == 2, (
        srv._recent_state_event_records()
    )


def test_the_remembered_events_are_bounded():
    """记的事件是**有界的** —— 长期运行的服务不能把每次写入都留下来。"""
    kept = srv._RECENT_STATE_EVENTS_KEPT

    for index in range(kept + 25):
        _publish(KIND_PLAN_PHASE_CHANGED, "p1", phase="completed")

    events = srv._recent_state_event_records()
    assert len(events) == kept, len(events)


def test_the_limit_keeps_the_newest_events():
    """``limit`` 留下最新的那几个。"""
    for index in range(5):
        _publish(KIND_PLAN_PHASE_CHANGED, "p1", phase="phase-%d" % index)

    events = srv._recent_state_event_records(limit=2)
    assert [event["payload"]["phase"] for event in events] == [
        "phase-3", "phase-4",
    ], events


def test_the_history_is_fed_by_the_bus():
    """历史是**总线喂的** —— 订阅者登记了，事件才会被记下来。

    负控：这一格问的是「订阅者真的挂上了」，而不是「记事件的函数能用」。
    """
    from notifications.state_events import STATE_EVENT_BUS

    assert srv._record_recent_state_event in STATE_EVENT_BUS._handlers, (
        "the application is not subscribed to the state bus, so the debug "
        "endpoint would report no events at all"
    )

    publish_safe(KIND_PLAN_CLOSED, "p-fed", status="passed")

    events: List[Dict[str, Any]] = srv._recent_state_event_records()
    assert [event["plan_id"] for event in events] == ["p-fed"], events
    assert events[0]["kind"] == KIND_PLAN_CLOSED, events


def test_a_malformed_event_is_not_remembered_and_does_not_raise():
    """坏事件不许把发布者带崩 —— 记不下就记不下。"""
    class _Broken:
        kind = "plan_closed"

    # ``payload`` raises when it is read.
    class _Exploding:
        kind = "plan_closed"
        plan_id = "p1"

        @property
        def payload(self):
            raise RuntimeError("boom")

    srv._record_recent_state_event(_Broken())  # no payload at all
    srv._record_recent_state_event(_Exploding())

    assert srv._recent_state_event_records() == [], (
        srv._recent_state_event_records()
    )


def test_the_event_object_itself_is_the_shape_the_history_expects():
    """历史记的是事件的三个字段，不多不少。"""
    event = StateEvent(
        kind=KIND_PLAN_CLOSED, plan_id="p1", payload={"status": "passed"},
    )
    srv._record_recent_state_event(event)

    recorded = srv._recent_state_event_records()
    assert len(recorded) == 1, recorded
    assert set(recorded[0]) == {"kind", "plan_id", "payload"}, recorded[0]
