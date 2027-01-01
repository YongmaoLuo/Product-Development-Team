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

1. **A plan that is over and done is not a card** — unless it finished
   **recently**, in which case it is drawn in the finished group.  It
   is not drawn in a group of its own otherwise: the page names the
   groups the server sends, and a finished plan nobody can place is in
   none of them.  The case pinned below is the one whose completion
   time nobody knows, so the finished window cannot be measured.
2. **A plan that did not finish successfully is a card.**  The failed,
   stopped, verification-gave-up and post-process-failed phases are
   drawn in the attention group — the operator has to be able to see
   the plan that died, because the operator is the one who has to deal
   with it.
3. **A refused import is not a card.**  It is the same rule read from
   the other side — the plan is not in play — and the case is here
   because the execution row behind it used to be enough to keep it on
   the page.
4. **Every card says which side of the workflow it is on.**  The row
   carries ``lifecycle`` — ``active`` or ``terminal`` — so a consumer
   can tell without re-deriving the answer from the phase.
5. **A plan that holds no side is waiting.**  The group a card is
   drawn in comes from the same facts the control point reads, so the
   panel's groups cannot disagree with it.
6. **The key set is closed.**  Exactly eight keys — one more than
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
# 1. A plan that is over and done is not a card — unless it is recent
# ---------------------------------------------------------------------------


def test_terminal_plans_are_not_cards() -> None:
    """A finished plan is not drawn — not in a working group, not in any.

    The execution row outlives the run, so a card read model that
    looked at the row alone drew a completed plan in the **working**
    group: the operator saw 172 cards, and the ones that were over
    looked exactly like the ones that were running.

    A plan that is over **and done** is not drawn at all — unless it
    finished recently, which is the finished group's business (and is
    pinned in ``test_snapshot_finished.py``).  The plan below is one
    whose completion time nobody knows, so the window cannot be
    measured: it is in none of the groups the server sends.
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


def test_archived_plans_are_not_cards() -> None:
    """A plan that was put away on purpose is not a card.

    ``archived`` is the deliberate shelving of a plan — "keep it, never
    run it again".  It is over and done, so it is drawn nowhere, not
    even in the attention group: the operator has already dealt with
    it, by putting it there.
    """
    cards = _cards(
        [_fact("p-archived", phase="archived", has_execution=True)]
    )

    assert cards == [], cards


# ---------------------------------------------------------------------------
# 2. A plan that did not finish successfully is a card
# ---------------------------------------------------------------------------


def test_plans_that_did_not_finish_get_the_attention_span() -> None:
    """The plans that died are drawn — in the attention group.

    A plan that failed, that was stopped, that gave up its
    verification round or that could not finish its post-processing is
    not in play any more: it will not run again by itself.  But the
    operator is the one who has to deal with it — and a plan that
    vanishes the moment it dies is a plan nobody can act on.

    So it is drawn, in the group that says what the group is for.
    """
    cards = _cards(
        [
            _fact("p-failed", phase="failed", has_execution=True),
            _fact("p-stopped", phase="stopped", has_execution=True),
            _fact(
                "p-verification-gave-up",
                phase="verification_loop_stopped",
                has_verification=True,
            ),
            _fact("p-postprocess-failed", phase="postprocess_failed"),
        ]
    )

    spans = {card["plan_id"]: card["span"] for card in cards}

    assert spans == {
        "p-failed": "attention",
        "p-stopped": "attention",
        "p-verification-gave-up": "attention",
        "p-postprocess-failed": "attention",
    }, cards


def test_an_attention_card_is_not_drawn_as_work() -> None:
    """The attention group is not the working group in another name.

    A plan that died holds an execution row, and the row alone used to
    be enough to draw it as work in progress.  It is drawn — but in the
    group that says it needs the operator, and not in the one that
    says it is running.
    """
    cards = _cards(
        [_fact("p-stopped", phase="stopped", has_execution=True)]
    )

    assert [card["span"] for card in cards] == ["attention"], cards
    assert "running" not in [card["span"] for card in cards], cards


def test_a_paused_verification_is_not_drawn_as_work() -> None:
    """A plan whose verification round was stopped is not work in progress.

    The stop path parks the plan back at ``verification`` — the phase it
    can be resumed from — and that phase is an **active** one, so the
    phase alone said "working": a plan nobody is working on, holding no
    slot, was drawn in the working group.

    The round's own state says the round is over, and the card is drawn
    from that.  A round that is still running is drawn in the working
    group, as it always was.
    """
    cards = _cards(
        [
            _fact(
                "p-paused",
                phase="verification",
                has_verification=True,
                verification_running=False,
            ),
            _fact(
                "p-verifying",
                phase="verification_running",
                has_verification=True,
                verification_running=True,
            ),
        ]
    )

    spans = {card["plan_id"]: card["span"] for card in cards}

    assert spans["p-paused"] == "attention", cards
    assert spans["p-verifying"] == "running", cards


def test_a_repair_the_loop_is_running_is_drawn_as_work() -> None:
    """A plan the loop is repairing is working, even with its round over.

    The repair half of the loop does not stop at a failed round: it
    generates the repair tasks and hands the plan on to ``executing`` to
    run them.  The round's own status cannot say that — ``failed`` is a
    terminal status — so for the whole length of the repair the round
    read as over, and the card was drawn in the attention group, red,
    while the loop was still working on the plan.

    A loop that was **stopped** is the contrast: it will not carry on by
    itself, so that plan is drawn in the attention group, beside the
    plans that need the operator — and the paused round beside them is
    the same shape of thing.
    """
    cards = _cards(
        [
            _fact(
                "p-repairing",
                phase="verification_repairing",
                has_verification=True,
                verification_running=False,
            ),
            _fact(
                "p-repair-stopped",
                phase="verification_repairing",
                has_verification=True,
                verification_running=False,
                verification_stopped=True,
            ),
            _fact(
                "p-paused",
                phase="verification",
                has_verification=True,
                verification_running=False,
            ),
        ]
    )

    spans = {card["plan_id"]: card["span"] for card in cards}

    assert spans["p-repairing"] == "running", cards
    assert spans["p-repair-stopped"] == "attention", cards
    # The contrast: the round is over and the loop was not stopped, so
    # the plan is the operator's to deal with.
    assert spans["p-paused"] == "attention", cards


def test_a_row_that_says_nothing_about_the_round_is_left_alone() -> None:
    """A card written before the round's state was known draws as before.

    A facts row that carries no ``verification_running`` says nothing
    about the round, so the plan is grouped the way it was before the
    fact existed — and one plan nobody can read about does not move the
    others out of their groups.

    The stopped round beside it is the contrast: the two plans differ in
    one fact, and the one that is known to be over is the one that
    moves.
    """
    cards = _cards(
        [
            _fact(
                "p-unknown",
                phase="verification",
                has_verification=True,
            ),
            _fact(
                "p-stopped",
                phase="verification",
                has_verification=True,
                verification_running=False,
            ),
        ]
    )

    spans = {card["plan_id"]: card["span"] for card in cards}

    assert spans["p-unknown"] == "running", cards
    assert spans["p-stopped"] == "attention", cards


# ---------------------------------------------------------------------------
# 3. Every card says which side of the workflow it is on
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
# 5. A plan that holds no side is waiting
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
# 6. The row's shape is closed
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
