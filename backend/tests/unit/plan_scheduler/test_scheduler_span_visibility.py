"""The scheduler's cards draw the plans that are still in play — and only those.

Why this file exists
====================

The scheduler page used to hand the panel **every** plan the state
database knew about: 172 of them, measured on the live instance.  The
card read model decided who was shown by looking at two things — the
phase, and whether the plan held a side — and that pair of questions
gave the wrong answer for two whole shapes of plan:

* a plan the fast lane **failed to import** carries an execution row
  (the row the refused import left behind), so the side test said
  "working" and the card was drawn in the working group — a plan that
  will never run at all, showing up as work in progress;
* a plan that is **over** — completed, failed, archived — keeps its
  execution row too, so a finished plan was drawn beside the working
  ones and the operator had no way of telling which was which.

Both answers are now given by **one** control point —
:func:`plan_visibility.scheduler_span` — and this file pins what the
scheduler's read model does with that answer.

What this file holds down
=========================

1. **A plan that is over is not a card.**  It is not drawn in a third
   group either: the page has two groups, and a plan that is finished
   is in neither of them.
2. **A refused import is not a card.**  It is the same rule read from
   the other side — the plan is not in play — and the case is here
   because the execution row behind it used to be enough to keep it on
   the page.
3. **Every card says which side of the workflow it is on.**  The row
   carries ``lifecycle`` — ``active`` or ``terminal`` — so a consumer
   can tell without re-deriving the answer from the phase.
4. **A plan that holds no side is waiting.**  The group a card is
   drawn in comes from the same facts the control point reads, so the
   panel's two groups cannot disagree with it.
5. **The key set is closed.**  Exactly eight keys — one more than
   before, and a decision rather than an accident.
"""

from __future__ import annotations

from datetime import datetime

import pytest

from plan_scheduler.snapshot import build

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


#: The moment every state in this file is read at.
NOW = datetime.fromisoformat("2026-11-01T10:00:30+08:00").timestamp()


def _fact(
    plan_id: str,
    phase: str = "executing",
    task_count: int = 0,
    has_execution: bool = False,
    has_verification: bool = False,
    **extra,
) -> dict:
    """One row of the plan facts, shaped like the reader writes it."""
    row = {
        "plan_id": plan_id,
        "phase": phase,
        "task_count": task_count,
        "has_execution": has_execution,
        "has_verification": has_verification,
        "started_at": None,
        "workspace": "/ws",
    }
    row.update(extra)
    return row


def _state(plan_facts=None, running=None, **overrides) -> dict:
    """The state of one tick, as the engine hands it to the snapshot."""
    state = {
        "capacity": 4,
        "used": 0,
        "now": NOW,
        "min_runtime_seconds": 600,
        "queue": [],
        "running": running or [],
        "plan_facts": plan_facts if plan_facts is not None else [],
    }
    state.update(overrides)
    return state


def _cards(plan_facts, running=None):
    """The card rows the snapshot produces for these facts."""
    return build(_state(plan_facts=plan_facts, running=running))["plans"]


# ---------------------------------------------------------------------------
# 1. A plan that is over is not a card
# ---------------------------------------------------------------------------


def test_terminal_plans_are_not_cards() -> None:
    """A finished plan is not drawn — not in a working group, not in any.

    The execution row outlives the run, so a card read model that
    looked at the row alone drew a completed plan in the **working**
    group: the operator saw 172 cards, and the ones that were over
    looked exactly like the ones that were running.

    A plan that is over is not drawn at all.  The page has two groups —
    the plans that are working and the plans that are waiting — and a
    finished plan is in neither of them.
    """
    cards = _cards(
        [_fact("p-done", phase="completed", has_execution=True)]
    )

    assert cards == [], cards


def test_import_failed_is_not_a_running_card() -> None:
    """A plan the fast lane refused is not a card either.

    The refusal leaves an execution row behind, and that row is what
    used to keep the plan on the page: the side test said "working",
    so a plan that will never run at all was drawn beside the plans
    that were running.

    Nothing moves a refused import by itself, so it is not in play,
    and a plan that is not in play has no card.
    """
    cards = _cards(
        [_fact("p-refused", phase="import_failed", has_execution=True)]
    )

    assert cards == [], cards


# ---------------------------------------------------------------------------
# 2. Every card says which side of the workflow it is on
# ---------------------------------------------------------------------------


def test_active_rows_carry_lifecycle() -> None:
    """A card carries the plan's lifecycle — ``active`` here.

    The row says which side of the workflow the plan is on, so a
    consumer does not have to re-derive it from the phase — and a
    consumer that derives it cannot get a second answer to the
    question the control point already answered.

    A card on the page is a card for a plan that is in play, so the
    value it carries is ``active``.
    """
    cards = _cards([_fact("p-working", phase="executing", has_execution=True)])

    assert len(cards) == 1, cards
    assert cards[0]["lifecycle"] == "active", cards[0]


# ---------------------------------------------------------------------------
# 3. A plan that holds no side is waiting
# ---------------------------------------------------------------------------


def test_queued_plan_stays_queued() -> None:
    """A plan that holds nothing is drawn in the waiting group.

    ``ready`` is the historical spelling of ``queued``; both are the
    scheduler's inbox — a plan waiting for a start — and neither holds
    a side yet.  The group they are drawn in comes from the control
    point, so the panel's two groups cannot disagree with it about
    what a plan that holds nothing is.
    """
    cards = _cards(
        [
            _fact("p-ready", phase="ready"),
            _fact("p-queued", phase="queued"),
        ]
    )

    spans = {card["plan_id"]: card["span"] for card in cards}
    assert spans == {"p-ready": "queued", "p-queued": "queued"}, cards


# ---------------------------------------------------------------------------
# 4. The row's shape is closed
# ---------------------------------------------------------------------------


def test_card_row_keys_include_lifecycle() -> None:
    """A card row carries exactly the eight keys the contract declares.

    The lifecycle is the eighth key: the plan's name, its phase and the
    label beside it, the group it is drawn in, its runtime, its capacity
    occupancy, and the side of the workflow it is on.

    The assertion is exact equality — a row that grew a key the
    contract does not declare is a row the panel cannot rely on, and a
    subset assertion would let exactly that through.
    """
    cards = _cards([_fact("p-working", has_execution=True)])

    assert len(cards) == 1, cards
    assert set(cards[0]) == {
        "plan_id",
        "plan_name",
        "span",
        "phase",
        "label",
        "runtime",
        "capacity",
        "lifecycle",
    }, sorted(cards[0])
