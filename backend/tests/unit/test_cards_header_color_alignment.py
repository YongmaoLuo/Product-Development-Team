"""The card's header colour and the scheduler page's group are one answer.

What this file holds down
=========================

The Feishu progress card and the scheduler page answer the SAME
question about the same plan — "is this plan working, waiting, or does
it need the operator?" — and they answer it in colour:

* the **card** puts the colour in its header (``header.template``: blue
  / orange / red / green);
* the **page** puts it in the group's border (``data-span="running"`` →
  ``var(--info)``, ``"attention"`` → ``var(--danger)``, …).

The two used to disagree, and the disagreement showed up as a card
that flickered once per verification round.  The repair half of the
verification loop (``verification_repairing``) does not stop at a
failed round: the loop goes back to work by itself, generates the
repair tasks and hands the plan on to ``executing``.  A failed
verification in that phase is therefore NOT the plan's outcome — it is
the round the loop is acting on.  The page learned that first
(:func:`plan_visibility.scheduler_span` draws a repairing plan in the
running group while the loop is working on it); the card did not, so
the very same plan was blue on the page and red on the card, and the
card went red → blue → red as the rounds went by.

The tests here pin:

1. the colours this change moves — the repairing half is **blue**
   while the loop is working on it, the round-start **preflight** is
   blue too (it is the loop working, not an outcome), the **waiting**
   bucket has an amber of its own, a **stopped** loop stays red, and
   the two phases that need the operator (``stopped`` /
   ``postprocess_failed``) are red rather than orange;
2. the **alignment** itself: the card's colour is the colour the page
   draws the plan's group in, read from the page's own control point
   (:func:`plan_visibility.scheduler_span`) and the page's own stylesheet
   — so the two surfaces cannot drift apart again;
3. the colours this change does NOT move — everything else the header
   decides keeps the answer it had.

The stylesheet is read rather than copied: the table of colours below
is checked against ``frontend/style.css`` itself, so a palette that
moves on the page moves the card with it.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Dict, Optional

import pytest

from notifications.cards import _resolve_header
from plan_status import PlanStatus
from plan_visibility import (
    SPAN_ATTENTION,
    SPAN_FINISHED,
    SPAN_QUEUED,
    SPAN_RUNNING,
    PlanFacts,
    scheduler_span,
)


#: The repository root — the stylesheet lives beside the backend.
_REPO_ROOT = Path(__file__).resolve().parents[3]
_STYLE_CSS = _REPO_ROOT / "frontend" / "style.css"


#: The colour the scheduler page draws each group in.  The card's
#: colour names are the backend's; the page draws them in the CSS
#: variables of ``frontend/style.css``:
#:
#:   [data-span="running"]   → var(--info)     → blue
#:   [data-span="queued"]    → var(--warning)  → yellow
#:   [data-span="attention"] → var(--danger)   → red
#:   [data-span="finished"]  → var(--success)  → green
SPAN_COLORS = {
    SPAN_RUNNING: "blue",
    SPAN_QUEUED: "yellow",
    SPAN_ATTENTION: "red",
    SPAN_FINISHED: "green",
}

#: The CSS variable each card colour is drawn in.  ``blue`` is the
#: page's ``--info`` and not a colour of its own: the two surfaces have
#: to mean the same thing by the same name.
#:
#: 2027-01-01: the waiting bucket is ``yellow`` — the amber the page
#: draws its queued group in.  ``orange`` stays on the amber too: the
#: card uses it for a PARTIAL or PAUSED plan, and the page uses the
#: amber for those pills as well (``--warning``), so the two names
#: describe one colour with two jobs.  That is why the table below is
#: read as a VARIABLE and not as a name: two card colours share one
#: variable, and a lookup that had to pick one of them would pick
#: arbitrarily.
CARD_COLOR_VARS = {
    "blue": "--info",
    "yellow": "--warning",
    "orange": "--warning",
    "red": "--danger",
    "green": "--success",
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _header(
    *,
    phase: str,
    verification_status: str = "",
    verification_round: int = 0,
    verification_max_rounds: int = 0,
    verification_stop_reason: Optional[str] = None,
    execution_in_flight: bool = False,
    verification_in_flight: bool = False,
    post_processing_seen: bool = False,
    tasks: Optional[Dict[str, int]] = None,
    plan_id: str = "p1",
) -> Dict[str, str]:
    """The card header for one snapshot."""
    counts = tasks if tasks is not None else {"total": 4, "completed": 4}
    status = PlanStatus(
        plan_id=plan_id,
        phase=phase,
        verification_status=verification_status,
        verification_round=verification_round,
        verification_max_rounds=verification_max_rounds,
        verification_stop_reason=verification_stop_reason,
        execution_in_flight=execution_in_flight,
        verification_in_flight=verification_in_flight,
        post_processing_seen=post_processing_seen,
    )
    return _resolve_header(status, dict(counts))


def _span_var(span: str) -> str:
    """The CSS variable the page draws a group in — read off the sheet.

    Read as a VARIABLE and not as a card-colour name: two card colours
    share the amber (``--warning``) — the waiting bucket and the
    partial/paused one — so a lookup from the variable back to a single
    name would have to pick one of them arbitrarily, and the answer
    would depend on the order of a dict.
    """
    css = _STYLE_CSS.read_text(encoding="utf-8")
    for match in re.finditer(
        r'\[data-span="(?P<span>[a-z]+)"\]\s*\{(?P<body>[^}]*)\}', css
    ):
        if match.group("span") != span:
            continue
        variable = re.search(r"var\((--[a-z-]+)\)", match.group("body"))
        assert variable, (
            f"the {span!r} group is not drawn in a CSS variable: "
            f"{match.group('body')!r}"
        )
        return variable.group(1)
    raise AssertionError(f"the stylesheet has no [data-span={span!r}] rule")


# ---------------------------------------------------------------------------
# 1. The repairing half of the loop is working — blue
# ---------------------------------------------------------------------------


def test_a_repairing_plan_is_blue_and_says_it_is_generating_the_tasks():
    """The repair half of the loop is WORKING, and the card says so.

    A failed verification in ``verification_repairing`` is not the
    plan's outcome — it is the round the loop is acting on.  The card
    used to wear 「❌ 验证失败」 (red) here, which is what made it
    flicker once per round: red on the repairing half, blue on the
    executing half, red again on the next round.
    """
    header = _header(
        phase="verification_repairing",
        verification_status="failed",
        verification_round=3,
        verification_max_rounds=4,
        execution_in_flight=False,
    )

    assert header["title"] == "🔧 正在生成修复任务 · p1 round 3/4", header
    assert header["color"] == "blue", header


def test_a_repairing_plan_with_no_verification_column_is_blue():
    """A repairing plan whose round says nothing is still working."""
    header = _header(phase="verification_repairing")

    assert header["title"] == "🔧 正在生成修复任务 · p1", header
    assert header["color"] == "blue", header


# ---------------------------------------------------------------------------
# 2. A stopped loop stays red
# ---------------------------------------------------------------------------


def test_a_stopped_repair_loop_stays_red():
    """A loop that was stopped is not working — and it is not blue.

    The loop gave up (or the operator stopped it): it will not carry
    on by itself, so the plan is the operator's to deal with.  The
    card keeps the loop-stop wording — the max-rounds label when the
    reason says so, the plain one otherwise.
    """
    header = _header(
        phase="verification_repairing",
        verification_status="loop_stopped",
        verification_round=4,
        verification_max_rounds=4,
    )

    assert header["color"] == "red", header
    assert "循环停止" in header["title"], header
    assert "上限" not in header["title"], header


def test_a_repair_loop_stopped_at_the_round_cap_names_the_cap():
    """A loop that ran out of rounds says so — and it is red too."""
    header = _header(
        phase="verification_repairing",
        verification_status="loop_stopped",
        verification_round=4,
        verification_max_rounds=4,
        verification_stop_reason="max_rounds_reached",
    )

    assert header["color"] == "red", header
    assert "循环停止" in header["title"], header
    assert "上限" in header["title"], header


# ---------------------------------------------------------------------------
# 3 + 4. The phases that need the operator are red
# ---------------------------------------------------------------------------


def test_a_stopped_plan_is_red():
    """A stopped plan waits for the operator — that is what red is for.

    The page draws a stopped plan in the attention group
    (``var(--danger)``); the card said orange, so the two surfaces
    disagreed about a plan that is not working any more.
    """
    header = _header(
        phase="stopped",
        tasks={"total": 4, "completed": 2, "pending": 2},
    )

    assert header["title"] == "⏸ 已停止 · p1", header
    assert header["color"] == "red", header


def test_a_plan_whose_finishing_failed_is_red():
    """收尾失败 is parked, not running — the operator has to decide.

    The finishing stage failed a required item: the plan is parked, and
    the page draws it in the attention group.  Orange said "waiting",
    which is not what an operator is being asked to do.
    """
    header = _header(
        phase="postprocess_failed",
        verification_status="passed",
    )

    assert header["title"] == "⚠️ 收尾失败（待决定是否续跑）· p1", header
    assert header["color"] == "red", header


# ---------------------------------------------------------------------------
# The alignment itself — the card and the page answer together
# ---------------------------------------------------------------------------


def test_the_group_colours_are_the_ones_the_stylesheet_draws():
    """The table above is the page's own stylesheet, not a copy of it.

    A palette that moves on the page has to move the card with it, so
    the colours are read out of ``frontend/style.css`` rather than
    trusted to be written down correctly here.
    """
    for span, color in SPAN_COLORS.items():
        expected = CARD_COLOR_VARS[color]
        assert _span_var(span) == expected, (
            f"the {span!r} group is not drawn in the card's {color!r} "
            f"({expected!r}): {_span_var(span)!r}"
        )


def test_a_repairing_card_is_the_colour_the_running_group_is_drawn_in():
    """A plan the loop is repairing is drawn in the running group.

    This is the alignment the whole change is about: the page says
    "running" (blue) and the card has to say the same thing, or the
    operator watches a blue plan on the page and a red one on the card.
    """
    facts = PlanFacts(
        phase="verification_repairing",
        has_verification=True,
        verification_running=False,
        verification_stopped=False,
    )

    span = scheduler_span(facts)
    assert span == SPAN_RUNNING, facts

    header = _header(
        phase=facts.phase,
        verification_status="failed",
        verification_round=3,
        verification_max_rounds=4,
    )
    assert header["color"] == SPAN_COLORS[span], header
    assert header["color"] == "blue", header


def test_a_repairing_card_with_a_stopped_loop_is_the_attention_colour():
    """A stopped loop is drawn in the attention group — and is red.

    The same plan, one fact apart: the loop stopped, so it is not
    working any more and the operator is the one who has to deal with
    it.  The card has to change colour with it.
    """
    facts = PlanFacts(
        phase="verification_repairing",
        has_verification=True,
        verification_running=False,
        verification_stopped=True,
    )

    span = scheduler_span(facts)
    assert span == SPAN_ATTENTION, facts

    header = _header(
        phase=facts.phase,
        verification_status="loop_stopped",
        verification_round=3,
        verification_max_rounds=4,
    )
    assert header["color"] == SPAN_COLORS[span], header
    assert header["color"] == "red", header


def test_a_preflighting_card_is_the_colour_the_running_group_is_drawn_in():
    """A plan in its round-start preflight is drawn in the running group.

    The same alignment, one window further on.  The plan's phase is
    ``verification`` and its round is LIVE, so the page draws it in the
    running group (blue).  The card said 「❌ 验证失败」 in RED in that
    window — the previous round's verdict read as the plan's outcome —
    so the page and the card disagreed about a plan that was working.

    The card now says 「🔎 预检中」 in the working colour, and the two
    surfaces answer the same question the same way.
    """
    facts = PlanFacts(
        phase="verification",
        has_verification=True,
        verification_running=True,
    )

    span = scheduler_span(facts)
    assert span == SPAN_RUNNING, facts

    header = _header(
        phase=facts.phase,
        verification_status="failed",
        verification_round=2,
        verification_max_rounds=4,
        verification_in_flight=True,
    )
    assert header["color"] == SPAN_COLORS[span], header
    assert header["color"] == "blue", header
    assert "🔎 预检中" in header["title"], header


def test_a_waiting_card_is_the_colour_the_queued_group_is_drawn_in():
    """A plan waiting for its turn is drawn in the queued group.

    The waiting bucket is the one group the card used to get wrong in
    both directions: ``queued`` wore the colour of a FINISHED plan and
    ``ready`` the colour of a RUNNING one, so the operator could not
    tell the three apart.  The card's waiting colour is the amber the
    page draws its queued group in.
    """
    facts = PlanFacts(phase="queued")

    span = scheduler_span(facts)
    assert span == SPAN_QUEUED, facts

    for phase in ("queued", "ready"):
        header = _header(phase=phase)
        assert header["color"] == SPAN_COLORS[span], header
        assert header["color"] == "yellow", header


# ---------------------------------------------------------------------------
# What this change does NOT move
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs,expect_color",
    [
        # A waiting plan is not working and not done — it has the
        # waiting colour of its own (2027-01-01: it used to wear the
        # colour of a finished plan).
        ({"phase": "queued"}, "yellow"),
        ({"phase": "ready"}, "yellow"),
        # The verification chain and the execution are working — blue.
        (
            {"phase": "verification_running", "verification_status": "running"},
            "blue",
        ),
        ({"phase": "verify_first_pass"}, "blue"),
        ({"phase": "verify_recheck"}, "blue"),
        ({"phase": "executing"}, "blue"),
        # A failed plan is red; a live repair round outranks the phase.
        ({"phase": "failed"}, "red"),
        (
            {
                "phase": "failed",
                "verification_status": "failed",
                "execution_in_flight": True,
                "verification_round": 1,
                "verification_max_rounds": 4,
            },
            "blue",
        ),
        # A finished plan is green; the finishing stage is blue.
        ({"phase": "completed"}, "green"),
        ({"phase": "post_processing"}, "blue"),
        (
            {"phase": "completed", "post_processing_seen": True},
            "green",
        ),
        # The verification window's own verdicts.
        ({"phase": "verification_passed"}, "green"),
        ({"phase": "verification_failed"}, "red"),
        ({"phase": "verification_loop_stopped"}, "red"),
    ],
)
def test_the_other_header_colours_are_unchanged(kwargs, expect_color):
    """Everything this change does not name keeps the colour it had."""
    header = _header(**kwargs)

    assert header["color"] == expect_color, header


def test_a_stopped_plan_that_is_still_running_is_still_blue():
    """A live repair round outranks a stopped phase — as it always did.

    The plan was stamped ``stopped`` the moment its repair round was
    dispatched, and the operator is watching that round now.
    """
    header = _header(
        phase="stopped",
        execution_in_flight=True,
        verification_round=2,
        verification_max_rounds=4,
    )

    assert header["title"] == "🔧 修复执行中 · p1 round 2/4", header
    assert header["color"] == "blue", header
