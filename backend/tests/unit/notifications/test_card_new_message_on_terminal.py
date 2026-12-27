"""A plan that reaches a TERMINAL phase must EDIT its card, not post a new one.

The rule (2026-12-27)
---------------------
The two cases are NOT symmetric:

  * **stopped / finished** → the card that is already in the chat is
    edited in place with the terminal state. It keeps the place it has,
    and NO new message appears in the chat.
  * **started again** → a NEW card, at the bottom of the chat, so the
    plan that is running right now is the one at the bottom. That case
    is ``_maybe_rotate_card_for_restart``'s job, and it is pinned in
    ``test_card_new_message_on_restart.py``.

Before this change a terminal phase ROTATED the card: the persisted
message ids were cleared, so the next push took the "no message id
yet" branch of the existing push path and sent a FRESH message at the
bottom of the chat. A plan that stopped therefore popped a second
card, which is what the rule above rules out.

What this file pins
-------------------
  * the terminal phase set is the SAME set the plans listing filters
    on (``routes.plans.TERMINAL_PHASES``) — one notion of "over";
  * a terminal phase does NOT touch the message ids: the card stays
    where it is and is edited in place;
  * the BOOKKEEPING survives, because the restart rotation depends on
    it: the first sighting of a plan that is ALREADY terminal records
    the baseline (a notifier that has just started must not read every
    finished plan in the tree as an ending that just happened), a
    non-terminal phase clears the recorded ending, the same ending seen
    again records nothing new, and a second ending is recorded as a
    new one;
  * the push that follows a terminal phase calls ``update_message``
    (Feishu) and edits the old message (Telegram) — never the
    ``send_message`` branch;
  * the terminal card is not swallowed by the min-interval gate: the
    gate DEFERS it (``pending_kinds`` / ``pending_phase``) and the
    deferred push edits the same card — a held card is a late card,
    not a lost one.

The file name is the historical one: the rule it pins changed on
2026-12-27, and the name is kept so the history of the file stays
readable next to ``test_card_new_message_on_restart.py``, whose rule
did NOT change.

No network call happens in this file — the Feishu client, the Telegram
transport and the backend reads are all stubbed.
"""

from __future__ import annotations

import json
import queue
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from notifications import feishu_notifier as fn
from notifications.feishu_notifier import TERMINAL_PHASES, FeishuNotifier
from notifications.state_events import KIND_PLAN_PHASE_CHANGED, StateEvent

PLAN_ID = "plan-terminal"

#: A card that is good enough to fingerprint and to send.
CARD: Dict[str, Any] = {
    "header": {"title": {"content": "plan x"}},
    "elements": [{"tag": "div", "text": {"content": "body"}}],
}


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def notifier(tmp_path, monkeypatch) -> FeishuNotifier:
    """A notifier whose plans root is ``tmp_path``.

    The card state lives at ``<plans_root>/<plan_id>/notifications/
    feishu_card.json`` and the plans root is resolved per call through
    ``config_paths.resolve_plans_dir()``, which gives
    ``PDT_PLANS_DIR`` precedence — pointing it at ``tmp_path`` is the
    supported redirect and keeps these tests off the operator's live
    ``plans/`` tree.

    ``min_interval_seconds=0.0`` turns the per-plan gate off so the
    tests exercise the card and not the throttle; the gate has its
    own case below.
    """
    monkeypatch.setenv("PDT_PLANS_DIR", str(tmp_path))
    return FeishuNotifier(coalesce_seconds=0.05, min_interval_seconds=0.0)


def _state_path(tmp_path: Path, plan_id: str = PLAN_ID) -> Path:
    return tmp_path / plan_id / "notifications" / "feishu_card.json"


def _write_state(tmp_path: Path, plan_id: str = PLAN_ID, **fields) -> Dict[str, Any]:
    """Write a card-state JSON by hand and return what was written."""
    data: Dict[str, Any] = {"plan_id": plan_id}
    data.update(fields)
    path = _state_path(tmp_path, plan_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return data


def _read_state(tmp_path: Path, plan_id: str = PLAN_ID) -> Dict[str, Any]:
    return json.loads(_state_path(tmp_path, plan_id).read_text(encoding="utf-8"))


def _progress(started_at: Optional[str]) -> Dict[str, Any]:
    """A progress payload shaped like ``/api/execution/{id}/progress``."""
    payload: Dict[str, Any] = {
        "plan_id": PLAN_ID,
        "tasks": [{"id": "1", "status": "completed"}],
        "current": None,
        "counts": {"total": 1, "completed": 1},
    }
    if started_at is not None:
        payload["started_at"] = started_at
    return payload


def _setup_watch(monkeypatch, payload) -> None:
    """Point the exec watch at a scripted progress feed."""
    monkeypatch.setattr(
        "notifications.feishu_notifier.list_active_plan_ids",
        lambda: [PLAN_ID],
    )
    monkeypatch.setattr(
        "notifications.feishu_notifier.fetch_execution_progress",
        lambda pid, base_url=None: payload,
    )


def _drain(notifier: FeishuNotifier) -> list:
    events = []
    while True:
        try:
            events.append(notifier._queue.get_nowait())
        except queue.Empty:
            return events


class _FakeClient:
    """Records what the notifier asked the Feishu transport to do."""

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


def _live_card(tmp_path: Path, **extra) -> None:
    """A plan with a card that is live in the chat right now."""
    _write_state(
        tmp_path,
        message_id="om_old",
        telegram_message_id="1402",
        last_fingerprint="sha256:old",
        chat_id="oc_test",
        **extra,
    )


def _rebuild_for(monkeypatch, notifier: FeishuNotifier, phase: str) -> None:
    """Make the card rebuild report ``phase`` for this plan."""
    monkeypatch.setattr(
        notifier,
        "_rebuild_card",
        lambda plan_id, kinds: (CARD, phase, None, {"state": {}}),
    )


def _phase_event(notifier: FeishuNotifier, phase: str) -> None:
    """Feed the notifier the event a routing CAS publishes on a phase change.

    ``_on_event`` is the bus handler, so this is the path the event
    really takes: the bus → the queue → ``_drain_and_push``.
    """
    notifier._on_event(StateEvent(
        kind=KIND_PLAN_PHASE_CHANGED,
        plan_id=PLAN_ID,
        payload={"phase": phase},
    ))
    notifier._drain_and_push()


# ---------------------------------------------------------------------------
# The terminal phase set
# ---------------------------------------------------------------------------


def test_the_terminal_phase_set_is_the_one_the_listing_filters_on():
    """One notion of "over" — the card and the listing must agree.

    ``routes.plans.TERMINAL_PHASES`` is the set the plans listing
    drops terminal plans by.  The notifier cannot import it (the
    ``routes`` package imports ``server``, which imports the notifier
    back), so it keeps its own copy — and a copy that drifts is a plan
    that is "over" to the chat and "alive" to the listing.
    """
    import server  # noqa: F401  — imported first: routes.plans imports it
    from routes import plans

    assert TERMINAL_PHASES == set(plans.TERMINAL_PHASES), (
        "the notifier's terminal phase set has drifted from "
        "routes.plans.TERMINAL_PHASES"
    )


# ---------------------------------------------------------------------------
# The bookkeeping — what is left of the old rotation
# ---------------------------------------------------------------------------


def test_first_sighting_of_an_already_terminal_plan_records_the_baseline_only(
    notifier, tmp_path,
):
    """A plan that was ALREADY over when the notifier first looked.

    The card in the chat is the one for that finished run, and the
    notifier has just started: it must not post a fresh card for every
    finished plan in the tree, and it must not touch the live card.

    The baseline IS recorded — it is what tells a later restart that
    the run really ended.
    """
    _live_card(tmp_path)

    recorded = notifier._note_terminal_phase(PLAN_ID, "completed")

    assert recorded is False
    state = notifier._states[PLAN_ID]
    assert state.message_id == "om_old"
    assert state.telegram_message_id == "1402"
    assert state.last_fingerprint == "sha256:old"
    # The baseline IS recorded — otherwise the next ending of this
    # plan would be treated as a first sighting too, and a restart
    # would not know that the run had ended.
    assert state.last_terminal_phase == "completed"
    assert state.last_observed_phase == "completed"

    on_disk = _read_state(tmp_path)
    assert on_disk["last_terminal_phase"] == "completed"
    assert on_disk["message_id"] == "om_old"


def test_a_terminal_phase_after_a_non_terminal_one_keeps_the_card(
    notifier, tmp_path,
):
    """Running → completed: the card in the chat is the card that stays."""
    _live_card(tmp_path)

    assert notifier._note_terminal_phase(PLAN_ID, "executing") is False
    # Still the same card — nothing has ended yet.
    assert notifier._states[PLAN_ID].message_id == "om_old"

    assert notifier._note_terminal_phase(PLAN_ID, "completed") is True

    state = notifier._states[PLAN_ID]
    # 2026-12-27: the ids are NOT cleared any more. The card is the
    # card for this run, and the terminal state goes into it.
    assert state.message_id == "om_old"
    assert state.telegram_message_id == "1402"
    assert state.last_fingerprint == "sha256:old"
    # The ending IS recorded — the restart rotation reads it.
    assert state.last_terminal_phase == "completed"
    assert state.last_observed_phase == "completed"

    # ... and it is persisted, so a backend restart does not lose it.
    on_disk = _read_state(tmp_path)
    assert on_disk["message_id"] == "om_old"
    assert on_disk["telegram_message_id"] == "1402"
    assert on_disk["last_fingerprint"] == "sha256:old"
    assert on_disk["last_terminal_phase"] == "completed"


def test_the_same_terminal_phase_seen_again_records_nothing_new(
    notifier, tmp_path,
):
    """The record is idempotent — a second tick records nothing."""
    _live_card(tmp_path)

    notifier._note_terminal_phase(PLAN_ID, "executing")
    assert notifier._note_terminal_phase(PLAN_ID, "completed") is True

    # The watch and the push path both look at the same plan over and
    # over; a second look at the same ending must not change anything.
    assert notifier._note_terminal_phase(PLAN_ID, "completed") is False
    assert notifier._note_terminal_phase(PLAN_ID, "completed") is False

    state = notifier._states[PLAN_ID]
    assert state.message_id == "om_old"
    assert state.last_terminal_phase == "completed"


def test_a_second_ending_is_recorded_and_the_card_is_still_kept(
    notifier, tmp_path,
):
    """running → completed → running → completed: two endings, one card.

    The plan was started again after it finished, so the second ending
    is a different ending and is recorded as a new one.  A non-terminal
    phase clears the recorded ending — that is what lets the second
    ending through.

    Neither ending costs a card: the card in the chat is edited in
    place both times.
    """
    _live_card(tmp_path)

    notifier._note_terminal_phase(PLAN_ID, "executing")
    assert notifier._note_terminal_phase(PLAN_ID, "completed") is True
    assert notifier._states[PLAN_ID].last_terminal_phase == "completed"

    # Started again — the plan is alive, so the old ending is history.
    assert notifier._note_terminal_phase(PLAN_ID, "executing") is False
    assert notifier._states[PLAN_ID].last_terminal_phase is None

    # ... and finished again: a second ending, recorded as a new one.
    assert notifier._note_terminal_phase(PLAN_ID, "completed") is True
    state = notifier._states[PLAN_ID]
    assert state.last_terminal_phase == "completed"
    assert state.message_id == "om_old"


def test_a_non_terminal_phase_clears_the_recorded_terminal_phase(
    notifier, tmp_path,
):
    """The recorded ending is history once the plan is alive again."""
    _live_card(tmp_path)

    notifier._note_terminal_phase(PLAN_ID, "executing")
    notifier._note_terminal_phase(PLAN_ID, "completed")
    assert notifier._states[PLAN_ID].last_terminal_phase == "completed"

    notifier._note_terminal_phase(PLAN_ID, "verification_running")

    assert notifier._states[PLAN_ID].last_terminal_phase is None
    assert _read_state(tmp_path)["last_terminal_phase"] is None


def test_the_restart_rotation_still_works_and_clears_the_terminal_phase(
    notifier, tmp_path, monkeypatch,
):
    """The two sides coexist.

    A plan that was started again is running a NEW run, so the ending
    recorded for the old run must not be read as the ending of the new
    one.  The restart rotation clears it — and it still clears the
    message ids, which is what it is for: the NEW run gets a NEW card.
    """
    _live_card(tmp_path,
               last_execution_started_at="2026-11-14T00:00:00Z",
               last_observed_phase="executing")
    notifier._note_terminal_phase(PLAN_ID, "completed")
    assert notifier._states[PLAN_ID].last_terminal_phase == "completed"

    _setup_watch(monkeypatch, _progress("2026-11-14T01:00:00Z"))
    notifier._watch_execution_progress()

    state = notifier._states[PLAN_ID]
    # The restart still rotates the card ...
    assert state.message_id is None
    assert state.telegram_message_id is None
    assert state.last_fingerprint is None
    assert state.last_execution_started_at == "2026-11-14T01:00:00Z"
    # ... and the old run's ending no longer stands for the new one.
    assert state.last_terminal_phase is None
    assert _read_state(tmp_path)["last_terminal_phase"] is None


# ---------------------------------------------------------------------------
# One ending, one card: verification_passed → completed
# ---------------------------------------------------------------------------
#
# 2026-12-24: plan ``20261202-perpetual-mock-1`` passed its third
# verification round at 21:50:51 and completed at 21:50:52.  Both phases
# are terminal, so the card rotated TWICE and the operator got two fresh
# cards for one ending.
#
# 2026-12-27: a terminal phase does not rotate any more, so the special
# case is gone — there is nothing left for it to protect against.  The
# two sightings are just two sightings of one run's end, and the card
# that is in the chat is edited in place.


def test_verification_passed_then_completed_costs_one_card(
    notifier, tmp_path,
):
    """The plan finishes; the card that is in the chat is edited.

    ``verification_passed`` and ``completed`` are two sightings of the
    same run's end, so the message ids stay and the next push edits the
    card that is already there.
    """
    _live_card(tmp_path)

    # The plan is verifying: nothing has ended yet.
    assert notifier._note_terminal_phase(
        PLAN_ID, "verification_running") is False

    # The verification passed — the run's ending is recorded.
    assert notifier._note_terminal_phase(
        PLAN_ID, "verification_passed") is True
    assert notifier._states[PLAN_ID].message_id == "om_old"

    # The push that follows records the card and edits it.
    notifier._states[PLAN_ID].message_id = "om_verified"
    notifier._states[PLAN_ID].telegram_message_id = "1500"
    notifier._states[PLAN_ID].last_fingerprint = "sha256:verified"

    # The plan completes.  Same run's end, written in two stages: the
    # card stays where it is, and the recorded ending advances to the
    # run's final phase.
    assert notifier._note_terminal_phase(PLAN_ID, "completed") is True

    state = notifier._states[PLAN_ID]
    assert state.message_id == "om_verified"
    assert state.telegram_message_id == "1500"
    assert state.last_fingerprint == "sha256:verified"
    # The run HAS ended now, so the recorded ending says so — a later
    # restart has to be able to see that the run was over.
    assert state.last_terminal_phase == "completed"
    assert state.last_observed_phase == "completed"

    # ... and it is persisted.
    on_disk = _read_state(tmp_path)
    assert on_disk["message_id"] == "om_verified"
    assert on_disk["last_terminal_phase"] == "completed"


def test_a_plan_with_a_finishing_stage_records_its_own_ending(
    notifier, tmp_path,
):
    """``verification_passed → post_processing → completed`` is two endings.

    The finishing stage is not a terminal phase, so it CLEARS the
    recorded ending — and the ``completed`` that follows it is recorded
    as a NEW ending.
    """
    _live_card(tmp_path)

    notifier._note_terminal_phase(PLAN_ID, "verification_running")
    assert notifier._note_terminal_phase(
        PLAN_ID, "verification_passed") is True

    # The finishing stage runs — a non-terminal phase, so the recorded
    # ending is history.
    assert notifier._note_terminal_phase(
        PLAN_ID, "post_processing") is False
    assert notifier._states[PLAN_ID].last_terminal_phase is None

    # The plan is done: a NEW ending.
    assert notifier._note_terminal_phase(PLAN_ID, "completed") is True

    state = notifier._states[PLAN_ID]
    assert state.message_id == "om_old"
    assert state.last_terminal_phase == "completed"


def test_a_new_run_after_a_verification_passed_records_a_new_ending(
    notifier, tmp_path,
):
    """The one-ending rule must not eat the NEXT ending.

    A plan that passes its verification and is then started again runs a
    new round: the new run's ending is a different ending and is
    recorded as a new one.
    """
    _live_card(tmp_path)

    notifier._note_terminal_phase(PLAN_ID, "verification_running")
    assert notifier._note_terminal_phase(
        PLAN_ID, "verification_passed") is True
    notifier._states[PLAN_ID].message_id = "om_verified"

    # The plan is alive again — the recorded ending is history.
    assert notifier._note_terminal_phase(PLAN_ID, "executing") is False
    assert notifier._states[PLAN_ID].last_terminal_phase is None

    # The new run finishes: a new ending.
    assert notifier._note_terminal_phase(PLAN_ID, "completed") is True
    assert notifier._states[PLAN_ID].last_terminal_phase == "completed"


# ---------------------------------------------------------------------------
# The push that follows the ending
# ---------------------------------------------------------------------------


def test_a_stopped_plan_edits_its_card_in_place(
    notifier, tmp_path, monkeypatch,
):
    """「停止」 → the card in the chat is edited, no new card goes out.

    This is the whole point of the change, exercised through the
    production path: the bus handler → the queue → the push.
    """
    _live_card(tmp_path, last_observed_phase="executing")
    _rebuild_for(monkeypatch, notifier, "stopped")
    notifier._client = _FakeClient()

    _phase_event(notifier, "stopped")

    client = notifier._client
    assert client.sent == [], "a stopped plan must not post a new card"
    assert client.updated == ["om_old"], (
        "the card that is already in the chat must be edited in place"
    )
    # The card is still the same card — it did not move.
    assert notifier._states[PLAN_ID].message_id == "om_old"
    # The ending is recorded, so a later restart knows the run ended.
    assert notifier._states[PLAN_ID].last_terminal_phase == "stopped"


def test_a_completed_plan_edits_its_card_in_place(
    notifier, tmp_path, monkeypatch,
):
    """「完成」 → the same: the card is edited, no new card goes out."""
    _live_card(tmp_path, last_observed_phase="executing")
    _rebuild_for(monkeypatch, notifier, "completed")
    notifier._client = _FakeClient()

    _phase_event(notifier, "completed")

    client = notifier._client
    assert client.sent == [], "a finished plan must not post a new card"
    assert client.updated == ["om_old"], (
        "the card that is already in the chat must be edited in place"
    )
    assert notifier._states[PLAN_ID].message_id == "om_old"
    assert notifier._states[PLAN_ID].last_terminal_phase == "completed"


def test_the_telegram_mirror_edits_the_old_message_too(
    notifier, tmp_path, monkeypatch,
):
    """Same for the mirror: the old message is edited, not replaced."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:test-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-1001234567890")
    calls: List[tuple] = []

    def _fake_send(text, config, last_message_id=None):
        calls.append((text, config, last_message_id))
        return 9999

    monkeypatch.setattr(fn, "send_or_edit_telegram", _fake_send)
    _live_card(tmp_path, last_observed_phase="executing")
    _rebuild_for(monkeypatch, notifier, "completed")
    notifier._client = _FakeClient()

    _phase_event(notifier, "completed")

    assert len(calls) == 1
    assert calls[0][2] == "1402", (
        "the mirror must edit the message that is already on the channel"
    )
    assert notifier._states[PLAN_ID].telegram_message_id == "9999"


def test_the_terminal_card_is_not_swallowed_by_the_min_interval(
    tmp_path, monkeypatch,
):
    """The card for the ending must reach the chat — late, but never lost.

    The plan was pushed seconds ago (the last progress card), so the
    min-interval gate holds the terminal card back.  A terminal phase
    is no longer a bypass, so the gate DEFERS the update: the kinds
    and the phase go into ``pending_kinds`` / ``pending_phase`` and
    ``_flush_deferred`` delivers it on a later tick.  What is delivered
    is the EDIT of the card that is already in the chat — a held card
    is a late card, not a lost one, and never a second card.
    """
    monkeypatch.setenv("PDT_PLANS_DIR", str(tmp_path))
    notifier = FeishuNotifier(
        coalesce_seconds=0.05, min_interval_seconds=3600.0,
    )
    _live_card(tmp_path, last_observed_phase="executing",
               last_push_ts=time.time())
    _rebuild_for(monkeypatch, notifier, "completed")
    notifier._client = _FakeClient()

    # The event the routing CAS publishes when the plan ends: the new
    # phase travels with it.  ``_on_event`` is the bus handler, so this
    # is the path the event really takes.
    _phase_event(notifier, "completed")

    # Inside the window: nothing goes out yet ...
    assert notifier._client.sent == []
    assert notifier._client.updated == []
    # ... but the update is recorded, not dropped.
    state = notifier._states[PLAN_ID]
    assert state.pending_kinds == [KIND_PLAN_PHASE_CHANGED]
    assert state.pending_phase == "completed"

    # The window closes.
    state.last_push_ts = time.time() - 3601.0
    notifier._flush_deferred()

    assert notifier._client.updated == ["om_old"], (
        "the deferred push must patch the card that is already in the chat"
    )
    assert notifier._client.sent == [], (
        "a deferred terminal update must never cost a second card"
    )
    assert notifier._states[PLAN_ID].pending_kinds == []
    assert notifier._states[PLAN_ID].pending_phase is None


def test_a_plan_that_is_gated_and_has_no_phase_hint_is_not_pushed(
    tmp_path, monkeypatch,
):
    """The negative control for the case above.

    Without a phase hint there is no ending to record, so the gate
    holds the push back — exactly as it did before this change.  The
    gate is a throttle; it is not a hole for terminal phases.
    """
    monkeypatch.setenv("PDT_PLANS_DIR", str(tmp_path))
    notifier = FeishuNotifier(
        coalesce_seconds=0.05, min_interval_seconds=3600.0,
    )
    _live_card(tmp_path, last_observed_phase="executing",
               last_push_ts=time.time())
    _rebuild_for(monkeypatch, notifier, "completed")
    notifier._client = _FakeClient()

    # No ``phase`` in the payload — the gate applies.
    notifier._on_event(StateEvent(
        kind=KIND_PLAN_PHASE_CHANGED,
        plan_id=PLAN_ID,
        payload={"sub_kind": "exec_progress_watch"},
    ))
    notifier._drain_and_push()

    assert notifier._client.sent == []
    assert notifier._client.updated == []
