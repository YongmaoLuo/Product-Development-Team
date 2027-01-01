"""The one-shot backfill: retire the cards a plan left behind.

The problem (2027-01-01)
-----------------------
Every time a plan was started again, the notifier sent a NEW card and
left the OLD one in the chat, frozen on whatever frame it happened to
be on.  The live rotation path now retires the old card before it
sends the new one (``feishu_notifier``), but the cards that are
ALREADY in the chat are still there — 51 of them for one plan, 846
across the tree — and no future push will ever touch them again.

The backfill finds them and patches each into the retired form (grey
「🗄 旧卡片」).

What this file holds down
=========================

* the **collector**: every message id the plan's push history records,
  EXCEPT the one the card state says is live — the live card is still
  being edited, and retiring it would blank the plan's current card;
* the **classification**: a card that was patched (``ok``), a card
  that was already dead (``gone``), and a card whose fate is unknown
  (``transient``) are three different answers and the report says
  which is which;
* the **sweep**: a failure on one card does not stop the sweep and
  does not raise, and the limit is honoured;
* the **script**: dry run is the default, and a dry run calls no API
  at all.

No network call happens in this file — the client is a fake.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

from notifications.card_retirement import (
    OUTCOME_GONE,
    OUTCOME_OK,
    OUTCOME_TRANSIENT,
    build_retired_payload,
    classify_update,
    collect_orphan_cards,
    flatten,
    retire_cards,
)
from notifications.feishu_client import (
    UPDATE_GONE,
    UPDATE_OK,
    UPDATE_TRANSIENT,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _write_plan(
    root: Path,
    plan_id: str,
    message_ids: List[str],
    live: str = None,
) -> Path:
    """Write a plan's card state and push history."""
    notifications = root / plan_id / "notifications"
    notifications.mkdir(parents=True, exist_ok=True)
    history = notifications / "pushed_card_history.jsonl"
    lines = [
        json.dumps(
            {
                "plan_id": plan_id,
                "timestamp": "2026-12-29T00:00:00.000000Z",
                "phase": "executing",
                "message_id": message_id,
            },
            ensure_ascii=False,
        )
        for message_id in message_ids
    ]
    history.write_text("\n".join(lines) + "\n", encoding="utf-8")
    state = {"plan_id": plan_id}
    if live is not None:
        state["message_id"] = live
    (notifications / "feishu_card.json").write_text(
        json.dumps(state), encoding="utf-8",
    )
    return root / plan_id


class _FakeClient:
    """Records the patches the sweep asked for."""

    def __init__(self, outcomes: Dict[str, str] = None) -> None:
        self.outcomes = outcomes or {}
        self.patches: List[tuple] = []

    def update_message(self, message_id, content):
        self.patches.append((message_id, content))
        return self.outcomes.get(message_id, UPDATE_OK)


class _RaisingClient:
    """A client whose transport raises on every call."""

    def __init__(self) -> None:
        self.patches: List[str] = []

    def update_message(self, message_id, content):
        self.patches.append(message_id)
        raise RuntimeError("network is down")


# ---------------------------------------------------------------------------
# The collector
# ---------------------------------------------------------------------------


def test_the_collector_finds_the_cards_the_plan_left_behind(tmp_path):
    """Every card the plan ever pushed, except the live one.

    The push history is the record of what went into the chat; the card
    state names the one that is live now.  Everything else is an
    orphan: a card in the chat that nothing will ever update again.
    """
    _write_plan(
        tmp_path, "p1", ["om_a", "om_b", "om_c"], live="om_c",
    )

    orphans = collect_orphan_cards(tmp_path)

    assert orphans == {"p1": ["om_a", "om_b"]}, orphans


def test_the_collector_leaves_the_live_card_alone(tmp_path):
    """The live card is the notifier's business.

    It is still being edited — it is the plan's current card — and
    retiring it would blank the plan's current state.
    """
    _write_plan(tmp_path, "p1", ["om_a", "om_b"], live="om_b")

    orphans = collect_orphan_cards(tmp_path)

    assert "om_b" not in flatten(orphans), orphans


def test_a_plan_with_no_state_file_has_no_live_card(tmp_path):
    """A plan whose card state was never written: everything is an orphan.

    There is no live card to protect, so every card in the history is
    one the sweep may retire.
    """
    _write_plan(tmp_path, "p1", ["om_a", "om_b"], live=None)

    orphans = collect_orphan_cards(tmp_path)

    assert orphans == {"p1": ["om_a", "om_b"]}, orphans


def test_the_collector_reads_the_plan_filter(tmp_path):
    """``--plan`` narrows the sweep to one plan."""
    _write_plan(tmp_path, "p1", ["om_a"], live="om_z")
    _write_plan(tmp_path, "p2", ["om_b"], live="om_y")

    orphans = collect_orphan_cards(tmp_path, plan_filter="p2")

    assert orphans == {"p2": ["om_b"]}, orphans


def test_the_collector_survives_a_torn_history_line(tmp_path):
    """A half-written last line must not stop the sweep.

    The notifier appends to the history, so a machine that died
    mid-append leaves a torn line.  The cards before it are still
    cards that need retiring.
    """
    plan = _write_plan(tmp_path, "p1", ["om_a"], live="om_z")
    history = plan / "notifications" / "pushed_card_history.jsonl"
    with history.open("a", encoding="utf-8") as handle:
        handle.write('{"plan_id": "p1", "message_id": "om_b"')

    orphans = collect_orphan_cards(tmp_path)

    assert orphans == {"p1": ["om_a"]}, orphans


def test_a_plan_with_no_orphans_is_not_reported(tmp_path):
    """A plan whose only card is the live one has nothing to retire."""
    _write_plan(tmp_path, "p1", ["om_a"], live="om_a")

    assert collect_orphan_cards(tmp_path) == {}


# ---------------------------------------------------------------------------
# The classification
# ---------------------------------------------------------------------------


def test_the_three_outcomes_are_told_apart():
    """A patched card, a dead card and an unknown card are three answers.

    They are told apart because they mean different things to the
    operator: ``ok`` is done, ``gone`` had nothing to retire, and
    ``transient`` says the card may still be in the chat — so the
    sweep may be run again.
    """
    assert classify_update(UPDATE_OK) == OUTCOME_OK
    assert classify_update(UPDATE_GONE) == OUTCOME_GONE
    assert classify_update(UPDATE_TRANSIENT) == OUTCOME_TRANSIENT
    # An exception is an unknown fate, not a death: the card may still
    # be there.
    assert classify_update(RuntimeError("boom")) == OUTCOME_TRANSIENT


# ---------------------------------------------------------------------------
# The sweep
# ---------------------------------------------------------------------------


def test_the_sweep_retires_every_orphan(tmp_path):
    """Each orphan card is patched into the retired form."""
    orphans = {"p1": ["om_a", "om_b"]}
    client = _FakeClient()

    report = retire_cards(client, orphans, delay=0)

    assert [message_id for message_id, _ in client.patches] == [
        "om_a", "om_b",
    ], client.patches
    assert report.counts[OUTCOME_OK] == 2, report.as_dict()
    assert report.total == 2, report.as_dict()


def test_the_sweep_patches_the_retired_card(tmp_path):
    """The body it sends is the retired card — the same one the live
    rotation path sends.

    A card retired by the sweep and a card retired by the rotation have
    to be indistinguishable, or the chat ends up with two kinds of old
    card.
    """
    client = _FakeClient()

    retire_cards(client, {"p1": ["om_a"]}, delay=0)

    content = client.patches[0][1]
    assert "旧卡片" in content, content
    assert '"template": "grey"' in content, content
    assert "p1" in content, content


def test_the_sweep_counts_the_cards_it_could_not_touch(tmp_path):
    """A dead card and an unknown card are counted apart."""
    client = _FakeClient(
        {"om_dead": UPDATE_GONE, "om_soft": UPDATE_TRANSIENT},
    )

    report = retire_cards(
        client, {"p1": ["om_ok", "om_dead", "om_soft"]}, delay=0,
    )

    assert report.counts[OUTCOME_OK] == 1, report.as_dict()
    assert report.counts[OUTCOME_GONE] == 1, report.as_dict()
    assert report.counts[OUTCOME_TRANSIENT] == 1, report.as_dict()
    assert report.total == 3, report.as_dict()


def test_a_failing_card_does_not_stop_the_sweep(tmp_path):
    """One card that raises must not end the sweep.

    The card is history either way, and the cards after it are still
    cards that need retiring.  The sweep must not raise either: a
    script that dies halfway leaves the rest of the tree unretired and
    says nothing about what it did.
    """
    class _HalfBroken:
        def __init__(self) -> None:
            self.patches: List[str] = []

        def update_message(self, message_id, content):
            self.patches.append(message_id)
            if message_id == "om_boom":
                raise RuntimeError("network is down")
            return UPDATE_OK

    client = _HalfBroken()

    report = retire_cards(
        client, {"p1": ["om_a", "om_boom", "om_c"]}, delay=0,
    )

    assert client.patches == ["om_a", "om_boom", "om_c"], client.patches
    assert report.counts[OUTCOME_OK] == 2, report.as_dict()
    assert report.counts[OUTCOME_TRANSIENT] == 1, report.as_dict()


def test_the_limit_is_honoured(tmp_path):
    """``--limit`` stops the sweep after so many cards."""
    client = _FakeClient()

    report = retire_cards(
        client, {"p1": ["om_a", "om_b", "om_c"]}, limit=2, delay=0,
    )

    assert [message_id for message_id, _ in client.patches] == [
        "om_a", "om_b",
    ], client.patches
    assert report.total == 2, report.as_dict()


def test_the_sweep_of_nothing_touches_nothing(tmp_path):
    """An empty sweep is an empty sweep — no API call at all."""
    client = _FakeClient()

    report = retire_cards(client, {}, delay=0)

    assert client.patches == [], client.patches
    assert report.total == 0, report.as_dict()


# ---------------------------------------------------------------------------
# The script
# ---------------------------------------------------------------------------


def _script() -> Path:
    """The script's own path — the repo's ``scripts/`` directory."""
    return Path(__file__).resolve().parents[4] / "scripts" / (
        "retire_orphan_cards.py"
    )


def _load_script():
    """Import the script as a module (it is not a package)."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "retire_orphan_cards", _script(),
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_script_is_a_dry_run_by_default(tmp_path, capsys):
    """The default run touches nothing.

    The sweep writes to a chat the operator reads, so the default has
    to be the one that only says what it WOULD do.
    """
    _write_plan(tmp_path, "p1", ["om_a", "om_b"], live="om_b")
    module = _load_script()

    code = module.main([
        "--plans-dir", str(tmp_path),
    ])

    assert code == 0, code
    out = capsys.readouterr().out
    assert "dry run" in out, out
    assert "om_a" in out, out
    # The live card is not in the list.
    assert "om_b" not in out, out


def test_the_script_filters_by_plan(tmp_path, capsys):
    """``--plan`` narrows the sweep to one plan."""
    _write_plan(tmp_path, "p1", ["om_a"], live="om_z")
    _write_plan(tmp_path, "p2", ["om_b"], live="om_y")
    module = _load_script()

    module.main(["--plans-dir", str(tmp_path), "--plan", "p2"])

    out = capsys.readouterr().out
    assert "om_b" in out, out
    assert "om_a" not in out, out


def test_the_script_honours_the_limit(tmp_path, capsys):
    """``--limit`` caps the dry run too — so the operator can look at
    a handful of cards before the sweep touches anything."""
    _write_plan(tmp_path, "p1", ["om_a", "om_b", "om_c"], live="om_z")
    module = _load_script()

    module.main(["--plans-dir", str(tmp_path), "--limit", "2"])

    out = capsys.readouterr().out
    assert "om_a" in out and "om_b" in out, out
    assert "om_c" not in out, out


def test_the_script_says_when_there_is_nothing_to_do(tmp_path, capsys):
    """A tree with no orphans is reported, not silently skipped."""
    _write_plan(tmp_path, "p1", ["om_a"], live="om_a")
    module = _load_script()

    code = module.main(["--plans-dir", str(tmp_path)])

    assert code == 0, code
    assert "nothing to retire" in capsys.readouterr().out


def test_the_retired_payload_is_the_same_card_the_rotation_sends():
    """One card, two callers.

    The backfill and the live rotation must retire a card into the
    same thing — otherwise the chat ends up with two kinds of old card,
    and the operator has to learn both.
    """
    from notifications.cards import build_retired_card, card_payload

    payload = build_retired_payload("p1")
    expected = json.dumps(
        card_payload(build_retired_card("p1")), ensure_ascii=False,
    )
    assert payload == expected, (payload, expected)
