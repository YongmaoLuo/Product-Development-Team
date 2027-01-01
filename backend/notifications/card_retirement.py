"""Retiring the cards a plan left behind — the one-shot backfill.

The problem
-----------
2027-01-01: every time a plan was started again, the notifier sent a
NEW card and left the OLD one in the chat, frozen on whatever frame it
happened to be on.  The live rotation path now retires the old card
before it sends the new one (see
``feishu_notifier.FeishuNotifier._retire_replaced_card``), but the
cards that are ALREADY in the chat are still there — 51 of them for
one plan, 846 across the tree — and no future push will ever touch
them again.

This module is the backfill for those: it finds every card a plan has
ever pushed, except the one that is live now, and patches each of them
into the retired form (grey 「🗄 旧卡片」, the same card
``notifications.cards.build_retired_card`` builds).

What it reads
-------------
Two files per plan, both under ``<plans_dir>/<plan_id>/notifications/``:

* ``feishu_card.json`` — the card state; its ``message_id`` is the
  card that is LIVE now (the one the notifier still edits);
* ``pushed_card_history.jsonl`` — one JSON object per push, each
  carrying the ``message_id`` that push wrote to.

Every message id in the history that is NOT the live one is an
orphan: a card in the chat that nothing will ever update again.

Why it is separate from the notifier
------------------------------------
The notifier's job is to keep the LIVE card current.  This is a one
operator-run sweep over cards that are already history: it is a script
(``scripts/retire_orphan_cards.py``), it is dry-run by default, and it
never runs on a schedule.  Keeping it out of the notifier is what keeps
the notifier's promise — one card per plan, updated in place — from
growing a second duty it has no reason to have.

The pure parts (collecting the orphans, classifying the outcomes) are
here so they can be tested without a network: the tests hand the
functions a fake client and check what they would have called.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .cards import build_retired_card, card_payload
from .feishu_client import UPDATE_GONE, UPDATE_OK, UPDATE_TRANSIENT


logger = logging.getLogger(__name__)


#: The name of the file that records every push of a plan's card.
HISTORY_FILENAME = "pushed_card_history.jsonl"

#: The name of the file that holds the card state (the LIVE card's id).
CARD_STATE_FILENAME = "feishu_card.json"

#: The outcomes a retirement can have.  Three, and only three:
#:
#: * ``ok`` — the card was patched into the retired form;
#: * ``gone`` — the card is provably dead (expired, deleted): there
#:   was nothing to retire, and nothing to retry;
#: * ``transient`` — the patch did not happen and the card's fate is
#:   unknown (a rate limit, a 5xx, a transport failure).  The card may
#:   still be in the chat, so the sweep may be run again later.
OUTCOME_OK = "ok"
OUTCOME_GONE = "gone"
OUTCOME_TRANSIENT = "transient"


class RetirementReport:
    """What one sweep did, counted by outcome.

    The counts are the point: a sweep that touched 800 cards and
    retired 790 of them has told the operator what is left, which is
    more useful than a single "done" that hides the ten that failed.
    """

    def __init__(self) -> None:
        self.counts: Dict[str, int] = {
            OUTCOME_OK: 0,
            OUTCOME_GONE: 0,
            OUTCOME_TRANSIENT: 0,
        }
        #: ``(plan_id, message_id, outcome)`` per attempt, in order.
        self.attempts: List[Tuple[str, str, str]] = []

    def record(self, plan_id: str, message_id: str, outcome: str) -> None:
        """Count one attempt."""
        self.counts[outcome] = self.counts.get(outcome, 0) + 1
        self.attempts.append((plan_id, message_id, outcome))

    @property
    def total(self) -> int:
        """How many cards the sweep touched."""
        return sum(self.counts.values())

    def as_dict(self) -> Dict[str, int]:
        """The counts, for printing."""
        return dict(self.counts)


def _read_json(path: Path) -> Dict[str, Any]:
    """Read one JSON object, or ``{}`` when it cannot be read.

    A card-state file that is half-written (the notifier writes it
    atomically, but a machine that died mid-write leaves nothing) must
    not stop the sweep: the sweep's job is to retire what it can find.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _live_message_id(plan_dir: Path) -> Optional[str]:
    """The message id of the card that is live for this plan, if any."""
    state = _read_json(plan_dir / "notifications" / CARD_STATE_FILENAME)
    message_id = state.get("message_id")
    if not message_id:
        return None
    text = str(message_id).strip()
    return text or None


def _history_message_ids(plan_dir: Path) -> List[str]:
    """Every message id this plan's push history records, in order."""
    path = plan_dir / "notifications" / HISTORY_FILENAME
    found: List[str] = []
    seen = set()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return found
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            # A torn last line (the notifier appends) is not a reason to
            # stop reading the rest of the file.
            continue
        if not isinstance(record, dict):
            continue
        message_id = record.get("message_id")
        if not message_id:
            continue
        message_id = str(message_id).strip()
        if not message_id or message_id in seen:
            continue
        seen.add(message_id)
        found.append(message_id)
    return found


def collect_orphan_cards(
    plans_dir: Path,
    plan_filter: Optional[str] = None,
) -> Dict[str, List[str]]:
    """The cards that are in the chat and will never be updated again.

    For every plan under ``plans_dir``: every message id its push
    history records, EXCEPT the one the card state says is live.  The
    live card is the notifier's business — it is still being edited,
    and retiring it would blank the plan's current card.

    Args:
        plans_dir: the plans root (``config_paths.resolve_plans_dir()``).
        plan_filter: when given, only this plan is looked at.

    Returns:
        ``{plan_id: [message_id, ...]}`` — the orphans, in the order
        the history recorded them.  A plan with no orphans is absent
        from the mapping.
    """
    orphans: Dict[str, List[str]] = {}
    try:
        plan_dirs = sorted(p for p in Path(plans_dir).iterdir() if p.is_dir())
    except OSError:
        return orphans

    for plan_dir in plan_dirs:
        plan_id = plan_dir.name
        if plan_filter and plan_id != plan_filter:
            continue
        live = _live_message_id(plan_dir)
        stale = [
            message_id
            for message_id in _history_message_ids(plan_dir)
            if message_id != live
        ]
        if stale:
            orphans[plan_id] = stale
    return orphans


def build_retired_payload(plan_id: str) -> str:
    """The card body that retires ``plan_id``'s card, as JSON text.

    The very same card the live rotation path sends — built by
    ``notifications.cards.build_retired_card``, so a card retired by
    the sweep and a card retired by the rotation are indistinguishable.
    """
    return json.dumps(
        card_payload(build_retired_card(plan_id)), ensure_ascii=False,
    )


def classify_update(result: Any) -> str:
    """The outcome of one ``update_message`` call.

    ``UPDATE_OK`` is a retirement.  ``UPDATE_GONE`` means there was
    nothing to retire (the card expired or was deleted).  Everything
    else — ``UPDATE_TRANSIENT`` and any exception — means the card's
    fate is unknown, so it is counted as transient: the sweep may be
    run again, and the card may still be in the chat.
    """
    if result == UPDATE_OK:
        return OUTCOME_OK
    if result == UPDATE_GONE:
        return OUTCOME_GONE
    return OUTCOME_TRANSIENT


def retire_cards(
    client: Any,
    orphans: Dict[str, List[str]],
    limit: Optional[int] = None,
    delay: float = 0.5,
) -> RetirementReport:
    """Retire every card in ``orphans`` through ``client``.

    Args:
        client: anything with ``update_message(message_id, content)``
            — the real :class:`~notifications.feishu_client.FeishuClient`,
            or a fake in the tests.
        orphans: ``{plan_id: [message_id, ...]}``, as
            :func:`collect_orphan_cards` returns it.
        limit: stop after this many cards (the whole sweep otherwise).
        delay: seconds between two cards — Feishu rate-limits, and a
            sweep of hundreds of cards is exactly the traffic that
            trips it.

    Returns:
        The :class:`RetirementReport` — the counts and the per-card
        outcomes.  A failure on one card never stops the sweep and
        never raises: the card is history either way, and the report
        says what was left.
    """
    report = RetirementReport()
    done = 0
    for plan_id, message_ids in orphans.items():
        payload = build_retired_payload(plan_id)
        for message_id in message_ids:
            if limit is not None and done >= limit:
                return report
            try:
                result = client.update_message(message_id, payload)
            except Exception:
                logger.exception(
                    "[card_retirement] retiring %s for plan=%s raised; "
                    "the sweep continues", message_id, plan_id,
                )
                result = None
            report.record(plan_id, message_id, classify_update(result))
            done += 1
            if delay and done < _total_cards(orphans):
                time.sleep(delay)
    return report


def _total_cards(orphans: Dict[str, List[str]]) -> int:
    """How many cards the sweep would touch."""
    return sum(len(ids) for ids in orphans.values())


def flatten(orphans: Dict[str, List[str]]) -> List[Tuple[str, str]]:
    """``{plan_id: [ids]}`` → ``[(plan_id, message_id), ...]``."""
    return [
        (plan_id, message_id)
        for plan_id, message_ids in orphans.items()
        for message_id in message_ids
    ]


__all__ = [
    "CARD_STATE_FILENAME",
    "HISTORY_FILENAME",
    "OUTCOME_GONE",
    "OUTCOME_OK",
    "OUTCOME_TRANSIENT",
    "RetirementReport",
    "build_retired_payload",
    "classify_update",
    "collect_orphan_cards",
    "flatten",
    "retire_cards",
]
