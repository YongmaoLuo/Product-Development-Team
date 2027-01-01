"""The card must say what is happening NOW — not what happened last round.

The incident (2027-01-01, one live plan)
---------------------------------------
The plan's card went 「❌ 验证失败」 in RED at 19:15, while the
verification loop was in the middle of its round-start preflight and
the plan was about to get a repair task.

Why it happened
---------------
The loop's order is ``lease → preflight → (allowed) init_round →
dispatch`` (``verification_loop``).  The phase is moved to
``verification`` BEFORE the preflight runs, but the verdict column is
only rewritten by ``init_round`` — AFTER it.  So for the whole preflight
window the column still carried the PREVIOUS round's ``failed``, and
the card's header read that column as the plan's outcome: red, and
wrong.  The plan was not over; a few seconds later the preflight handed
it to a repair round and the card went blue again, so the operator
watched it go red → blue → red once per round.

The same shape, twice over
--------------------------
The waiting bucket had the opposite problem.  ``queued`` was drawn in
GREEN — the colour of a finished plan — and its alias ``ready`` fell
through to the default BLUE — the colour of a running one.  So a plan
that was waiting for its turn looked, on the card and in the page
alike, like a plan that was done or like a plan that was running, and
the operator could not tell the three apart.

What this file holds down
=========================

1. **The preflight window** — ``phase="verification"`` while the round
   is live — says 「🔎 预检中」 in the working colour, and the stale
   verdict may not paint the card;
2. **the degraded snapshot** — one rebuilt out of process, where the
   liveness record is not there to be read — keeps the safe answer;
3. **a real failure is still red**: the ``verification_failed`` phase,
   a ``failed`` phase with no live execution, and a stopped loop;
4. **the waiting bucket** has a colour of its own, and neither word of
   it (``queued`` / ``ready``) is preempted by a stale verdict;
5. **the body does not contradict the header** — the 「📍 当前状态」
   line says the same thing the header says.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

import pytest

from notifications.cards import (
    _resolve_header,
    _unified_phase_section,
    build_card,
    card_text_runs,
)
from plan_status import PlanStatus


#: The counts a card is rendered with.  They do not matter here — the
#: header's decision is about the phase and the liveness — but a card
#: with no counts would fall into the empty-plan branch.
_COUNTS = {"total": 10, "completed": 5, "failed": 0,
           "in_progress": 0, "pending": 5, "skipped": 0}


def _header(
    *,
    phase: str,
    verification_status: str = "",
    verification_round: int = 0,
    verification_max_rounds: int = 0,
    verification_stop_reason: Optional[str] = None,
    execution_in_flight: bool = False,
    verification_in_flight: bool = False,
    plan_id: str = "p1",
) -> Dict[str, str]:
    """The card header for one snapshot."""
    status = PlanStatus(
        plan_id=plan_id,
        phase=phase,
        verification_status=verification_status,
        verification_round=verification_round,
        verification_max_rounds=verification_max_rounds,
        verification_stop_reason=verification_stop_reason,
        execution_in_flight=execution_in_flight,
        verification_in_flight=verification_in_flight,
    )
    return _resolve_header(status, dict(_COUNTS))


def _status_line(
    *,
    phase: str,
    verification_status: str = "",
    verification_round: int = 0,
    verification_max_rounds: int = 0,
    verification_stop_reason: Optional[str] = None,
    verification_in_flight: bool = False,
) -> str:
    """The 「📍 当前状态」 line — the one under the header."""
    elements = _unified_phase_section(
        phase,
        verification_status=verification_status,
        verification_round=verification_round,
        verification_max_rounds=verification_max_rounds,
        verification_stop_reason=verification_stop_reason,
        verification_in_flight=verification_in_flight,
    )
    assert elements, phase
    return str(elements[0]["text"]["content"])


# ---------------------------------------------------------------------------
# 1. The preflight window
# ---------------------------------------------------------------------------


def test_the_preflight_window_is_blue_and_says_it_is_preflighting():
    """The stale verdict may not paint the card red while the round runs.

    This is the incident: ``phase="verification"``, the round live, and
    the verdict column still reading the PREVIOUS round's ``failed``.
    The card said 「❌ 验证失败」 in red — the colour of an outcome —
    while the loop was working out that the branch had drifted and the
    plan was about to be handed to a repair round.

    The card says what is happening (the preflight) in the working
    colour, which is the colour the scheduler page draws the very same
    plan in (``plan_visibility.scheduler_span`` puts a plan whose round
    is running in the RUNNING group).
    """
    header = _header(
        phase="verification",
        verification_status="failed",
        verification_round=2,
        verification_max_rounds=4,
        verification_in_flight=True,
    )

    assert header["color"] == "blue", header
    assert header["title"] == "🔎 预检中 · p1 round 2/4", header
    assert "验证失败" not in header["title"], header


def test_a_stale_passed_verdict_does_not_paint_the_preflight_green():
    """The same window, with the previous round's ``passed`` in the column.

    ``passed`` is the other stale verdict, and it was the more
    dangerous of the two: the card would have announced 「✅ 验证通过」
    while a round was starting.  A plan that is being verified has not
    passed anything yet.
    """
    header = _header(
        phase="verification",
        verification_status="passed",
        verification_round=2,
        verification_max_rounds=4,
        verification_in_flight=True,
    )

    assert header["color"] == "blue", header
    assert "验证通过" not in header["title"], header
    assert "预检中" in header["title"], header


def test_a_live_round_keeps_its_own_wording():
    """Once the round wrote ``running``, it is the round — not a preflight.

    ``init_round`` is what writes ``running``, and it runs AFTER the
    preflight.  So a live round that says ``running`` is a round that is
    actually verifying something, and the card says 「🔍 初次验证」 as it
    always did.
    """
    header = _header(
        phase="verification",
        verification_status="running",
        verification_round=2,
        verification_max_rounds=4,
        verification_in_flight=True,
    )

    assert header["title"] == "🔍 初次验证 · p1 round 2/4", header
    assert header["color"] == "blue", header


def test_the_body_does_not_contradict_the_preflight_header():
    """The line under the header must name the same state.

    One card, one conclusion: a header saying 「🔎 预检中」 above a body
    saying 「❌ 失败」 is the split state this change removes.  The body
    gets the same liveness fact the header got, and says the same
    thing.
    """
    line = _status_line(
        phase="verification",
        verification_status="failed",
        verification_round=2,
        verification_max_rounds=4,
        verification_in_flight=True,
    )

    assert "🔎 预检中" in line, line
    assert "❌ 失败" not in line, line


def test_the_body_does_not_read_a_stale_stop_reason_as_the_current_one():
    """The previous round's ``max_rounds_reached`` is not this round's.

    The stop reason is the PREVIOUS round's in the preflight window —
    the operator was waiting for ``/reset_rounds`` a moment ago, and
    the round that is starting now has not hit any cap.  Reading the
    stale reason as the current one is how a card says 「⏹ round 上限」
    about a round that is about to run.
    """
    line = _status_line(
        phase="verification",
        verification_status="failed",
        verification_round=2,
        verification_max_rounds=4,
        verification_stop_reason="max_rounds_reached",
        verification_in_flight=True,
    )

    assert "🔎 预检中" in line, line
    assert "round 上限" not in line, line


def test_the_card_says_the_preflight_end_to_end():
    """The whole card — header and body — names the preflight.

    The unit above reads the two halves; this one reads the card the
    operator actually sees, so a break in the plumbing (the header
    built from one snapshot and the body from another) fails here too.
    """
    status = PlanStatus(
        plan_id="p1",
        phase="verification",
        verification_status="failed",
        verification_round=2,
        verification_max_rounds=4,
        execution_in_flight=False,
        verification_in_flight=True,
    )
    card = build_card("p1", status, summary={"tasks": dict(_COUNTS)})

    title = card["header"]["title"]["content"]
    assert "🔎 预检中" in title, title
    assert card["header"]["template"] == "blue", card["header"]
    # The card's body folds into one panel, so the text is read the way
    # a consumer without folding reads it.
    body = " ".join(card_text_runs(card))
    assert "🔎 预检中" in body, body
    assert "❌ 验证失败" not in body, body


# ---------------------------------------------------------------------------
# 2. The degraded snapshot
# ---------------------------------------------------------------------------


def test_the_degraded_snapshot_keeps_the_verdict_red():
    """A snapshot rebuilt out of process cannot confirm a live round.

    ``verification_in_flight`` is a per-process record: the shims
    (``build_progress_card`` / ``build_verification_card``) rebuild a
    status from a summary and carry it as ``False``, always.  Such a
    snapshot cannot tell "the round is in its preflight" from "the
    round is over", so it keeps the safe reading — the verdict column
    speaks, and the card says 「❌ 验证失败」 in red.

    That is also what the page says about the same plan: a plan whose
    round is over is drawn in the attention group, in red.
    """
    header = _header(
        phase="verification",
        verification_status="failed",
        verification_round=2,
        verification_max_rounds=4,
        verification_in_flight=False,
    )

    assert header["title"] == "❌ 验证失败 · p1", header
    assert header["color"] == "red", header


def test_the_degraded_body_keeps_the_verdict_too():
    """The body follows the header into the degraded reading.

    One card, one conclusion: the body may not say 「🔎 预检中」 while
    the header says 「❌ 验证失败」, or the other way round.
    """
    line = _status_line(
        phase="verification",
        verification_status="failed",
        verification_round=2,
        verification_max_rounds=4,
        verification_in_flight=False,
    )

    assert "预检中" not in line, line
    assert "❌ 失败" in line, line


# ---------------------------------------------------------------------------
# 3. A real failure is still red
# ---------------------------------------------------------------------------


def test_a_failed_verification_phase_is_red():
    """The phase that records a failed verification is the outcome.

    ``verification_failed`` is the phase the plan is put in when its
    verification round failed for good.  It is the plan's own verdict,
    and it is red.
    """
    header = _header(
        phase="verification_failed",
        verification_status="failed",
        verification_round=2,
        verification_max_rounds=4,
        verification_in_flight=False,
    )

    assert header["title"] == "❌ 验证失败 · p1", header
    assert header["color"] == "red", header


def test_a_failed_phase_with_no_live_execution_is_red():
    """A failed execution, with nothing running, is red.

    The one exception is the repair round that is running RIGHT NOW:
    then the plan is working and the card says 「🔧 修复执行中」 in
    blue — the rule from 2026-09-23, untouched here.
    """
    header = _header(
        phase="failed",
        verification_status="failed",
        execution_in_flight=False,
    )
    assert header["color"] == "red", header
    assert header["title"] == "❌ 失败 · p1", header

    live = _header(
        phase="failed",
        verification_status="failed",
        execution_in_flight=True,
        verification_round=1,
        verification_max_rounds=4,
    )
    assert live["color"] == "blue", live
    assert "修复执行中" in live["title"], live


def test_a_stopped_loop_is_red():
    """A loop that was stopped will not carry on by itself.

    The operator is the one who has to say what happens next, and the
    card says so in red — the colour the page draws it in (the
    attention group).
    """
    header = _header(
        phase="verification",
        verification_status="loop_stopped",
        verification_round=4,
        verification_max_rounds=4,
        verification_in_flight=False,
    )

    assert header["color"] == "red", header
    assert "循环停止" in header["title"], header


def test_a_loop_stopped_at_the_round_cap_names_the_cap():
    """The max-rounds stop keeps its own label."""
    header = _header(
        phase="verification",
        verification_status="loop_stopped",
        verification_round=4,
        verification_max_rounds=4,
        verification_stop_reason="max_rounds_reached",
        verification_in_flight=False,
    )

    assert header["color"] == "red", header
    assert "循环停止" in header["title"], header
    assert "上限" in header["title"], header


# ---------------------------------------------------------------------------
# 4. The waiting bucket
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("phase", ["queued", "ready"])
def test_the_waiting_bucket_has_a_colour_of_its_own(phase):
    """A plan that is waiting is neither working nor finished.

    ``queued`` used to wear the colour of a FINISHED plan (green) and
    its alias ``ready`` the colour of a RUNNING one (blue), so the
    operator could not tell a plan waiting for its turn from a plan
    that was running or from one that was done.

    The colour is Feishu's ``yellow`` — a waiting colour that no other
    branch of the header uses.
    """
    header = _header(phase=phase)

    assert header["color"] == "yellow", header
    assert header["title"] == "排队中 · p1", header


def test_the_waiting_colour_is_neither_the_working_one_nor_the_finished_one():
    """The whole point of the colour: it is its own.

    ``blue`` is working (executing / verification) and ``green`` is
    finished (completed).  The waiting bucket must be neither, or the
    operator is back to guessing.
    """
    waiting = _header(phase="queued")["color"]
    working = _header(phase="executing")["color"]
    finished = _header(phase="completed")["color"]

    assert waiting != working, (waiting, working)
    assert waiting != finished, (waiting, finished)


@pytest.mark.parametrize("stale", ["failed", "passed", "loop_stopped", "partial"])
def test_the_waiting_bucket_is_not_preempted_by_a_stale_verdict(stale):
    """A verdict from an earlier round says nothing about a waiting plan.

    The verification column is the plan's last round's answer.  A plan
    that is waiting for its turn is not being verified, so the column
    may not name its state — that is the same rule the preflight
    branch follows, one bucket over.
    """
    header = _header(phase="queued", verification_status=stale)

    assert header["color"] == "yellow", header
    assert header["title"] == "排队中 · p1", header


def test_a_waiting_plan_with_something_live_is_not_waiting():
    """A plan with a live execution is working, whatever its phase says.

    The phase says it is queued; the liveness says something is
    running.  The liveness wins — the same rule the terminal phases
    follow — and the plan is drawn in the working colour, which is
    where the page draws it too (the running group).
    """
    header = _header(phase="queued", execution_in_flight=True)

    assert header["color"] == "blue", header


# ---------------------------------------------------------------------------
# 5. The waiting bucket and the page
# ---------------------------------------------------------------------------


def test_the_waiting_bucket_is_the_colour_the_page_draws_it_in():
    """The card and the page answer the same question in the same colour.

    The scheduler page draws its queued group in ``var(--warning)`` —
    the amber waiting colour.  The card's waiting bucket is Feishu's
    ``yellow``, which is the same colour family, and neither is the
    working colour (``blue`` / ``--info``).
    """
    from pathlib import Path
    import re

    css = (
        Path(__file__).resolve().parents[4] / "frontend" / "style.css"
    ).read_text(encoding="utf-8")
    match = re.search(
        r'\[data-span="queued"\]\s*\{(?P<body>[^}]*)\}', css,
    )
    assert match is not None, "the scheduler page has no queued group"
    assert "var(--warning)" in match.group("body"), match.group("body")

    waiting = _header(phase="queued")["color"]
    running = _header(phase="executing")["color"]
    assert waiting != running, (waiting, running)
