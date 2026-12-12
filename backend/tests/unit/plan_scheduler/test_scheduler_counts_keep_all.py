"""Unit tests: the read model's counts keep every plan.

The cards were narrowed to the plans that are in play — a plan that is
over is no longer drawn.  That was right for the page and wrong for the
reader: a panel that only saw the cards would say the system has as
many plans as it has cards, and it would be wrong every time a plan
finished.  The number would fall without anything having happened, and
the operator would have no way of telling a quiet system from a quiet
system that had just lost its work.

So the read model carries a ``counts`` block beside the cards: the
whole population, counted **before** the view filters anything out.
The cards say *what is in play*; the counts say *how many plans are
there*.

These tests pin the three things that make that number worth having:

1. it covers **every** plan — the finished ones and the refused ones
   included, so the number does not fall when a plan ends;
2. it does **not** move when the view moves — the same plans are
   counted the same way whether the page draws one card or four;
3. it says how many plans sit in each phase, and it says nothing about
   a plan whose phase says nothing.
"""

from __future__ import annotations

from plan_scheduler.snapshot import build


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _state(**overrides) -> dict:
    """The state of one tick, as the engine hands it to the snapshot."""
    state = {
        "capacity": 4,
        "used": 5,
        "now": 1000.0,
        "min_runtime_seconds": 600,
        "queue": [],
        "running": [],
    }
    state.update(overrides)
    return state


def _plan_fact(
    plan_id: str,
    phase: str = "executing",
    task_count: int = 0,
    has_execution: bool = False,
    has_verification: bool = False,
) -> dict:
    """One row of the plan facts, shaped like the reader writes it."""
    return {
        "plan_id": plan_id,
        "phase": phase,
        "task_count": task_count,
        "has_execution": has_execution,
        "has_verification": has_verification,
        "started_at": None,
        "workspace": "/ws",
    }


# ---------------------------------------------------------------------------
# 1. The counts cover every plan — the ones that are over included
# ---------------------------------------------------------------------------


def test_counts_cover_every_plan() -> None:
    """Every plan is counted, whether it is in play or over.

    Three plans: one is executing, one has completed, one was refused
    by the fast lane.  The cards draw the first and drop the other two,
    because a plan that is over is not in play.  The counts know all
    three — that is the whole point of the block, and a count that
    fell when a plan finished would be the number the page already
    had.

    ``terminal`` is what is left over: the total minus the active ones.
    """
    state = _state(
        plan_facts=[
            _plan_fact("p-active", "executing"),
            _plan_fact("p-done", "completed"),
            _plan_fact("p-failed", "import_failed"),
        ]
    )

    result = build(state)

    assert result["counts"]["total"] == 3
    assert result["counts"]["active"] == 1
    assert result["counts"]["terminal"] == 2
    # The cards agree with the counts about which plan is in play.
    assert [row["plan_id"] for row in result["plans"]] == ["p-active"]


# ---------------------------------------------------------------------------
# 2. The counts do not move with the view
# ---------------------------------------------------------------------------


def test_counts_do_not_change_with_the_view() -> None:
    """The counts are the population; the cards are a view of it.

    The same four plans, twice.  In the first state three of them are
    out of the view — two are over and one never did anything — so the
    page draws a single card.  In the second state all four are in
    play, so it draws four.

    The counts do not move with it: four plans are counted as four
    either way, because they are read off the facts before the filter
    runs.  A count that followed the cards would be the number the
    page already had.
    """
    hidden = build(
        _state(
            plan_facts=[
                _plan_fact("p-active", "executing"),
                _plan_fact("p-done", "completed"),
                _plan_fact("p-failed", "import_failed"),
                _plan_fact("p-leftover", "interview"),
            ]
        )
    )
    shown = build(
        _state(
            plan_facts=[
                _plan_fact("p-active", "executing"),
                _plan_fact("p-done", "executing"),
                _plan_fact("p-failed", "executing"),
                _plan_fact("p-leftover", "executing"),
            ]
        )
    )

    assert len(hidden["plans"]) == 1, hidden["plans"]
    assert len(shown["plans"]) == 4, shown["plans"]

    assert hidden["counts"]["total"] == 4, hidden["counts"]
    assert shown["counts"]["total"] == 4, shown["counts"]
    # And the counts are the facts themselves, not the cards.
    assert hidden["counts"]["total"] == len(hidden["plans"]) + 3


# ---------------------------------------------------------------------------
# 3. The counts say how many plans sit in each phase
# ---------------------------------------------------------------------------


def test_by_phase_counts_every_named_phase() -> None:
    """Every phase the plans name is counted, once per plan.

    Two plans are executing, one has completed and one was refused, so
    the four plans are spread over three phases.  A plan whose phase
    says nothing — no phase at all, or a phase that is not a word —
    is still a plan and is still counted in the total, but there is no
    phase to file it under, so it is not in ``by_phase``.
    """
    state = _state(
        plan_facts=[
            _plan_fact("p-a", "executing"),
            _plan_fact("p-b", "executing"),
            _plan_fact("p-c", "completed"),
            _plan_fact("p-d", "import_failed"),
            {"plan_id": "p-no-phase"},
            {"plan_id": "p-not-a-phase", "phase": 7},
        ]
    )

    result = build(state)

    assert result["counts"]["by_phase"] == {
        "executing": 2,
        "completed": 1,
        "import_failed": 1,
    }
    # The two plans that name no phase are plans all the same.
    assert result["counts"]["total"] == 6
    assert result["counts"]["active"] == 2
    assert result["counts"]["terminal"] == 4


# ---------------------------------------------------------------------------
# 4. An idle scheduler counts nothing
# ---------------------------------------------------------------------------


def test_empty_state_has_zero_counts() -> None:
    """A state that carries no plans counts zero — not a missing key.

    An idle scheduler is a normal thing to look at, and the block is
    there for it too: a caller that asks "how many plans" must not
    have to ask "is there a count" first.
    """
    result = build({})

    assert result["counts"] == {
        "total": 0,
        "active": 0,
        "terminal": 0,
        "by_phase": {},
    }
