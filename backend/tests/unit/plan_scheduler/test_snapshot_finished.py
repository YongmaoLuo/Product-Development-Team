"""The scheduler page keeps the plans that just finished — and only those.

What this file holds down
=========================

A plan that finished successfully used to leave the scheduler page the
moment it finished.  That is the right answer for a work queue and the
wrong answer for a page whose job is also to answer 「what just
worked?」 — an operator running several plans at once loses track of
the ones that already finished.

So the page draws the plans that **finished successfully and recently**
as well.  The rule is not decided here: it is decided by the one
control point (``plan_visibility.scheduler_span``), and this file asks
the read model what it does with the facts.

1. **A recently finished plan is drawn**, in a group of its own.
2. **The group is drawn last** — after the plans that need the
   operator, because work that is still going on comes first.
3. **The window is inclusive** — exactly thirty days is inside it, and
   thirty days and one second is outside it.
4. **A completion time nobody knows draws nothing** — the conservative
   direction, because a plan that finished long ago is the one the
   group must not dig out.
5. **A cleared plan is not drawn**, and the other groups are untouched.
6. **The counts do not move.**  The counts are the population the
   cards are a view of, and they are counted before the filter runs.

The window is measured against the **state's** own moment, not against
the wall clock, so two reads of the same state say the same thing.
"""

from __future__ import annotations

from datetime import datetime, timezone

from plan_scheduler.snapshot import build


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


#: The moment every state in this file is read at — 2026-11-01 10:00:30
#: in the zone the stamps below carry.
NOW = datetime.fromisoformat("2026-11-01T10:00:30+08:00").timestamp()

#: How long a finished plan stays on the page: thirty days.
WINDOW = 30 * 24 * 60 * 60


def _stamp(ago_seconds: float) -> str:
    """The completion stamp of a plan that finished ``ago_seconds`` ago.

    It is written the way the facts row carries it: the routing row's
    own stamp, as it was written.  The stamp carries its offset, so
    there is no zone to guess.
    """
    moment = NOW - ago_seconds
    return datetime.fromtimestamp(moment, tz=timezone.utc).isoformat()


def _fact(plan_id: str, phase: str = "completed", **extra) -> dict:
    """One row of the plan facts, shaped like the reader writes it.

    The row holds **no** side by default: a plan that holds an
    execution row is working, and a test that says "a plan that is
    waiting" has to mean it.
    """
    row = {
        "plan_id": plan_id,
        "phase": phase,
        "task_count": 2,
        "has_execution": False,
        "has_verification": False,
        "started_at": None,
        "workspace": "/ws",
        "completed_at": None,
        "cleared": False,
    }
    row.update(extra)
    return row


def _state(plan_facts=None, **overrides) -> dict:
    """The state of one tick, as the engine hands it to the snapshot."""
    state = {
        "capacity": 4,
        "used": 0,
        "now": NOW,
        "min_runtime_seconds": 600,
        "queue": [],
        "running": [],
        "plan_facts": plan_facts if plan_facts is not None else [],
    }
    state.update(overrides)
    return state


def _cards(plan_facts):
    """The card rows the snapshot produces for these facts."""
    return build(_state(plan_facts=plan_facts))["plans"]


def _spans(plan_facts):
    """The group of each card, in the order the cards come out."""
    return [card["span"] for card in _cards(plan_facts)]


# ---------------------------------------------------------------------------
# 1. A recently finished plan is drawn
# ---------------------------------------------------------------------------


def test_a_recently_finished_plan_is_drawn() -> None:
    """A plan that finished successfully and recently gets a card.

    It is drawn in a group of its own: it is not working, it is not
    waiting and it does not need a decision — it is over, and it is
    still recent enough to be worth remembering.
    """
    cards = _cards([_fact("done", completed_at=_stamp(5 * 24 * 60 * 60))])

    assert len(cards) == 1, cards
    assert cards[0]["span"] == "finished", cards
    assert cards[0]["phase"] == "completed", cards
    assert cards[0]["plan_id"] == "done", cards


def test_a_finished_plan_is_drawn_after_the_attention_group() -> None:
    """The finished group comes last.

    The operator reads the work that is going on first, and the work
    that needs a decision next; what just worked is read after both.
    """
    cards = _cards(
        [
            _fact("working", phase="executing"),
            _fact("waiting", phase="queued"),
            _fact("died", phase="stopped"),
            _fact("done", completed_at=_stamp(60)),
        ]
    )

    assert [card["span"] for card in cards] == [
        "running",
        "queued",
        "attention",
        "finished",
    ], cards
    assert [card["plan_id"] for card in cards] == [
        "working",
        "waiting",
        "died",
        "done",
    ], cards


# ---------------------------------------------------------------------------
# 2. The window
# ---------------------------------------------------------------------------


def test_exactly_thirty_days_is_inside_the_window() -> None:
    """The window is inclusive: thirty days exactly is still inside.

    The rule is ``now - completed_at <= 30 days``, so a plan that
    finished exactly thirty days ago is on the page.  A rule that read
    ``<`` would drop it, and the boundary would depend on which way the
    comparison was written.
    """
    cards = _cards([_fact("edge", completed_at=_stamp(WINDOW))])

    assert len(cards) == 1, cards
    assert cards[0]["span"] == "finished", cards


def test_thirty_days_and_one_second_is_outside_the_window() -> None:
    """One second past the window is outside it.

    A plan that finished long ago is the one the finished group must
    not dig out, and the rule has to say so at the second, not at the
    day.
    """
    cards = _cards([_fact("old", completed_at=_stamp(WINDOW + 1))])

    assert cards == [], cards


def test_a_finished_plan_with_no_completion_time_is_not_drawn() -> None:
    """A plan whose completion time nobody knows gets no card.

    Without a completion time the window cannot be measured, and the
    conservative direction is the one that hides it: a plan that
    finished long ago is the one this group must not dig out.
    """
    cards = _cards([_fact("unknown", completed_at=None)])

    assert cards == [], cards


def test_a_finished_plan_with_an_unreadable_completion_time_is_not_drawn() -> None:
    """A stamp that cannot be read is not a completion time.

    The reader answers ``None`` for a stamp it cannot parse, and the
    control point then draws nothing — the same answer as "not known".
    """
    cards = _cards([_fact("broken", completed_at="not a timestamp")])

    assert cards == [], cards


# ---------------------------------------------------------------------------
# 3. The clear
# ---------------------------------------------------------------------------


def test_a_cleared_finished_plan_is_not_drawn() -> None:
    """A plan the operator cleared is not on the page.

    The clear is the operator's own word and it does not come back, so
    a cleared plan has no card even though it finished five minutes ago.
    """
    cards = _cards(
        [_fact("gone", completed_at=_stamp(60), cleared=True)]
    )

    assert cards == [], cards


def test_the_clear_does_not_touch_the_other_groups() -> None:
    """Only the cleared plan goes; the other cards stay where they were.

    The clear is a dismissal of **one** plan's card.  A clear that
    took a group with it would be a change of scope, and the scope of
    this feature is one card.
    """
    cards = _cards(
        [
            _fact("working", phase="executing"),
            _fact("done", completed_at=_stamp(60)),
            _fact("gone", completed_at=_stamp(60), cleared=True),
        ]
    )

    assert [card["plan_id"] for card in cards] == ["working", "done"], cards
    assert [card["span"] for card in cards] == ["running", "finished"], cards


# ---------------------------------------------------------------------------
# 4. Nothing else moves
# ---------------------------------------------------------------------------


def test_the_other_groups_are_untouched() -> None:
    """The plans that need the operator stay where they were.

    A plan that did not finish successfully is still drawn in the
    attention group, and a plan that is put away is still hidden.
    """
    spans = _spans(
        [
            _fact("working", phase="executing"),
            _fact("waiting", phase="queued"),
            _fact("failed", phase="failed"),
            _fact("stopped", phase="stopped"),
            _fact("gave-up", phase="verification_loop_stopped"),
            _fact("postprocess", phase="postprocess_failed"),
            _fact("archived", phase="archived"),
            _fact("refused", phase="import_failed"),
        ]
    )

    assert spans == [
        "running",
        "queued",
        "attention",
        "attention",
        "attention",
        "attention",
    ], spans


def test_the_counts_do_not_move() -> None:
    """The counts are the population, and the population did not change.

    The counts are counted off the whole facts, before the view that
    draws the cards filters anything out — so a finished plan was
    already counted before this feature existed, and drawing its card
    does not make it a second plan.
    """
    facts = [
        _fact("working", phase="executing"),
        _fact("done", completed_at=_stamp(60)),
        _fact("old", completed_at=_stamp(WINDOW + 1)),
    ]

    counts = build(_state(plan_facts=facts))["counts"]

    assert counts["total"] == 3, counts
    assert counts["by_phase"].get("completed") == 2, counts
    assert counts["active"] == 1, counts
