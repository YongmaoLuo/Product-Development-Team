"""One card, one status, one progress bar, a shorter card (2026-12-27).

The card used to say two different things at once.  A plan whose phase
was ``failed`` wore a 「🔄 验证中」 header — blue, live, round 1/4 —
above a body that said 「📍 当前状态：失败（failed）」.  The
verification columns decided the header for ANY phase, and a cached
``verification_status=running`` was enough to make a plan that had
already failed look like it was still being verified.

The same card also said the same thing several times over: the
「🔍 verification 状态」 heading, the 「🔄 当前轮次：round N/M（status
= …）」 line, the header, and TWO progress bars — the task bar and the
VP bar — with the execution lists and the verification lists side by
side.  The worst card (a plan with 196 tasks and a stale verification
round) was 63 lines long.

This file pins the new contract:

1. **The header is one truth** — it names the same state the body's
   「📍 当前状态」 line names.
2. **One window per card** — the verification window shows the
   verification lists, the execution window shows the task lists.
   2026-12-30: the card grew a SECOND window's CONTEXT.  The
   verification window also carries the execution side (the task bar,
   the recently finished tasks), and the execution window also
   carries the last verification round's verdict (「🔍 上一次验证」).
   The window still decides which half is the card's SUBJECT; the
   other half is context, and it is never dressed up as live.
3. **Each bar appears once** — a card may carry both bars now (one
   per half), but never a duplicate of either.
4. **The card is short** — the lists are capped, the reasons and the
   titles are cut.

Every test that can reach the card does it through the PRODUCTION
entry — ``FeishuNotifier._rebuild_card`` → ``build_card`` — so a test
here cannot pass while the shipped card still says the old thing.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional
from unittest.mock import patch as _mock_patch

import pytest

from notifications import cards
from notifications.feishu_notifier import FeishuNotifier
from status_payload import build_payload


PLAN_ID = "plan-unified-slim"

#: The card's caps — the CONTRACT this file pins.  They mirror
#: ``notifications.cards``' ``MAX_*`` constants, but they are stated
#: here as literals on purpose: a contract test must fail on an
#: assertion, not on an import that does not exist yet.
MAX_ROWS_RECENT_ACTIVITY = 3
MAX_ROWS_RECENT_VPS = 3
MAX_ROWS_FAILED_TASKS = 3
MAX_ROWS_FAILED_VPS = 3
MAX_ROWS_PARALLEL_VPS = 5
MAX_TITLE_CHARS = 60
MAX_REASON_CHARS = 120


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _summary(
    *,
    phase: str = "executing",
    verification_status: Optional[str] = "running",
    stop_reason: Optional[str] = None,
    tasks_total: int = 10,
    tasks_completed: int = 8,
    tasks_failed: int = 0,
    tasks_pending: int = 0,
    tasks_in_progress: int = 0,
    tasks_skipped: int = 0,
) -> Dict[str, Any]:
    return {
        "plan_id": PLAN_ID,
        "state": {
            "current_phase": phase,
            "stage": phase,
            "verification": {
                "status": verification_status,
                "round": 1,
                "max_rounds": 4,
                "stop_reason": stop_reason,
            },
        },
        "tasks": {
            "total": tasks_total,
            "completed": tasks_completed,
            "failed": tasks_failed,
            "pending": tasks_pending,
            "in_progress": tasks_in_progress,
            "skipped": tasks_skipped,
        },
        "execution": {"status": "running", "project_dir": None},
        "artifacts": [],
    }


def _verification_payload(
    *,
    status: str = "running",
    running_vps: int = 0,
    completed_vps: int = 0,
    failed_vps: int = 0,
    skipped_vps: int = 0,
    reuse: Optional[Dict[str, Any]] = None,
    reason: str = "",
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "plan_id": PLAN_ID,
        "verification_status": status,
        "verification_round": 1,
        "max_rounds": 4,
        "stop_reason": None,
        "current_vp": None,
        "vps": [
            {
                "id": f"VP-{i:03d}",
                "title": f"验证点 {i}",
                "status": "running",
                "method": "pytest",
                "layer": "L1",
            }
            for i in range(running_vps)
        ],
        "completed_vps": [
            {"id": f"VP-C{i:03d}", "title": f"已完成的验证点 {i}"}
            for i in range(completed_vps)
        ],
        "failed_vps": [
            {
                "id": f"VP-F{i:03d}",
                "title": f"失败的验证点 {i}",
                "actual_result": reason,
            }
            for i in range(failed_vps)
        ],
        "skipped_vps": [
            {"id": f"VP-S{i:03d}", "title": f"跳过的验证点 {i}"}
            for i in range(skipped_vps)
        ],
        "pending_vps": [],
        "layer_summaries": {},
        "counts": {
            "completed": completed_vps,
            "failed": failed_vps,
            "skipped": skipped_vps,
            "in_progress": running_vps,
            "pending": 0,
            "total": completed_vps + failed_vps + skipped_vps + running_vps,
        },
        "last_updated_at": "2026-12-27T00:00:00Z",
    }
    if reuse is not None:
        payload["reuse"] = reuse
    return payload


def _build(
    summary: Dict[str, Any],
    *,
    execution: Optional[Dict[str, Any]] = None,
    verification: Optional[Dict[str, Any]] = None,
    verification_in_flight: bool = False,
) -> Dict[str, Any]:
    """Render the card through the PRODUCTION entry point."""
    payload = build_payload(
        PLAN_ID,
        summary,
        execution if execution is not None else {"tasks": []},
        verification,
        status={"verification_in_flight": verification_in_flight},
    )
    notifier = FeishuNotifier()
    with _mock_patch(
        "notifications.feishu_notifier.fetch_plan_status",
        return_value=payload,
    ):
        card, _, _, _ = notifier._rebuild_card(PLAN_ID, set())
    assert card is not None, "the production path produced no card"
    return card


def _header(card: Dict[str, Any]) -> str:
    return card.get("header", {}).get("title", {}).get("content", "")


def _template(card: Dict[str, Any]) -> str:
    return card.get("header", {}).get("template", "")


def _text(card: Dict[str, Any]) -> str:
    """Every word the card carries — the folded sections included.

    2026-12-28: the card speaks Card JSON 2.0 (its body is under
    ``body.elements``) and its detail sections are FOLDED into
    ``collapsible_panel``.  A folded section is still ON the card, so
    the text a test reads must include it — that is what
    ``cards.card_text_runs`` walks.
    """
    return "\n".join(cards.card_text_runs(card))


def _status_line(card: Dict[str, Any]) -> str:
    for line in _text(card).splitlines():
        if "📍 当前状态" in line:
            return line
    return ""


def _plain(card: Dict[str, Any]) -> str:
    """The card's text with the markdown emphasis removed.

    2026-12-30: the 「🔍 上一次验证」 heading is markdown (``**``), so a
    test that looks for the phrase itself has to drop the emphasis
    first.  The heading's exact spelling is pinned separately — this
    helper is for the PHRASE, not for the wording.
    """
    return _text(card).replace("**", "")


# ---------------------------------------------------------------------------
# 1. The header is one truth
# ---------------------------------------------------------------------------


def test_failed_phase_wins_over_a_stale_running_verification():
    """A failed plan says 「❌ 失败」 — red — not 「🔄 验证中」.

    The incident (2026-12-27): the plan's ``verification_status`` column
    still read ``running`` from a round that had already ended, and the
    card wore a blue 「🔄 验证中 · … round 1/4」 header above a body
    that said 「失败（failed）」.  The phase is the plan's own verdict;
    nothing else may rename it.
    """
    card = _build(
        _summary(
            phase="failed",
            verification_status="running",
            tasks_total=10,
            tasks_completed=10,
            tasks_failed=2,
        ),
        verification=_verification_payload(status="running"),
    )

    assert "❌ 失败" in _header(card), _header(card)
    assert "验证中" not in _header(card), _header(card)
    assert _template(card) == "red", _template(card)
    # The body names the same state.
    assert "失败（failed）" in _status_line(card), _status_line(card)


def test_a_failed_phase_keeps_its_own_verdict():
    """A failed plan says 「❌ 失败」 — whatever the verification column says.

    2026-12-28: the terminal verification verdict may no longer rename a
    failed phase.  The live payloads (F4 merged) show why: a plan whose
    phase is ``failed`` and whose verification column says ``failed``
    wore 「❌ 验证失败」 — the operator read "the verification failed"
    where the plan had actually stopped executing.  The verdict's
    NUANCE rides along on the 「📍 当前状态」 line, so the card still
    says what the verification did — under the phase's own conclusion.
    """
    card = _build(
        _summary(
            phase="failed",
            verification_status="failed",
            tasks_total=10,
            tasks_completed=10,
            tasks_failed=2,
        ),
        verification=_verification_payload(status="failed", failed_vps=1),
    )

    assert "❌ 失败" in _header(card), _header(card)
    assert "❌ 验证失败" not in _header(card), _header(card)
    assert "验证失败" not in _header(card), _header(card)
    assert _template(card) == "red", _template(card)
    # The body says the phase AND carries the verdict as its nuance —
    # the card names one state, and both lines say the same one.
    assert "失败（failed）" in _status_line(card), _status_line(card)
    assert "❌ 验证失败" in _status_line(card), _status_line(card)


def test_failed_plan_with_all_tasks_done_is_not_a_green_completion():
    """A failed plan is never announced as a clean 「已完成」.

    The old card answered a failed plan whose tasks were all finished
    with 「⚠️ 已完成（N 个失败）」 in GREEN — a green card about a plan
    that failed.
    """
    card = _build(
        _summary(
            phase="failed",
            verification_status=None,
            tasks_total=10,
            tasks_completed=10,
            tasks_failed=2,
        ),
    )

    assert "❌ 失败" in _header(card), _header(card)
    assert "已完成" not in _header(card), _header(card)
    assert _template(card) == "red", _template(card)


def test_stopped_phase_is_not_green():
    """A stopped plan wears the phase's own wording, and it is not green."""
    card = _build(
        _summary(
            phase="stopped",
            verification_status=None,
            tasks_total=10,
            tasks_completed=4,
            tasks_failed=0,
            tasks_pending=6,
        ),
    )

    assert "已停止" in _header(card), _header(card)
    assert _template(card) != "green", _template(card)


def test_verification_header_needs_a_verification_phase_or_a_verdict():
    """「🔄 验证中」 is for a plan IN the verification chain.

    A cached ``verification_status=running`` alone may not put it there:
    the plan's own phase says what it is doing, and the card may not
    say something else.
    """
    card = _build(
        _summary(
            phase="executing",
            verification_status="running",
            tasks_total=10,
            tasks_completed=6,
            tasks_in_progress=1,
        ),
        verification=_verification_payload(status="running"),
    )

    assert "🔄 验证中" not in _header(card), _header(card)
    assert "执行中" in _header(card), _header(card)


def test_the_header_and_the_status_line_name_the_same_state():
    """The whole point: one card, one conclusion.

    Whatever the header says, the 「📍 当前状态」 line under it says
    the same thing — the operator reads the two together.
    """
    cases = [
        (_summary(phase="failed", verification_status="running"),
         "❌ 失败", "失败（failed）"),
        (_summary(phase="stopped", verification_status=None),
         "已停止", "已停止（stopped）"),
        (_summary(phase="verification_running", verification_status="running"),
         "🔄 验证中", "验证中（verification_running）"),
        (_summary(phase="executing", verification_status=None),
         "执行中", "执行中（executing）"),
    ]
    for summary, header_word, body_word in cases:
        card = _build(summary)
        assert header_word in _header(card), (summary, _header(card))
        assert body_word in _status_line(card), (summary, _status_line(card))


# ---------------------------------------------------------------------------
# 2. One window per card — and the other half as context (2026-12-30)
#
# The window decides which half is the card's SUBJECT.  The other half
# is no longer hidden: the verification window carries the execution
# side, the execution window carries the last round's verdict.  The
# context half is never dressed up as live.
# ---------------------------------------------------------------------------


def test_the_execution_window_shows_the_last_verification_as_history():
    """A plan that is executing shows the LAST round — as history.

    The card used to render one half and hide the other, which is
    what let the two halves disagree about what the plan was doing.
    2026-12-30: the execution window carries the last round's verdict
    as CONTEXT — the requirement is symmetrical: while a round is
    verifying, the card must also say which tasks are done, which
    failed and which are running; while the executor works, the card
    must say what the last round concluded.

    The history is never dressed up as live: the round is not running,
    so nothing on the card may say that it is.
    """
    card = _build(
        _summary(
            phase="executing",
            verification_status="running",
            tasks_total=10,
            tasks_completed=6,
            tasks_in_progress=1,
        ),
        verification=_verification_payload(
            status="running", running_vps=3, completed_vps=4, failed_vps=2,
            skipped_vps=1,
            reuse={"counts": {"total": 10, "reused": 3, "rerun": 7,
                              "dispatched": 7}},
        ),
        verification_in_flight=True,
    )

    text = _text(card)
    # The history is there, and it says WHICH round it is.
    assert "🔍 **上一次验证：**" in text, text
    assert "🔍 上一次验证" in _plain(card), _plain(card)
    assert "📊 验证进度" in text, text
    assert "最近完成的 VP" in text, text
    assert "❌ 失败 VP" in text, text
    assert "⏭ 跳过 VP" in text, text
    # The round's own judgement rides along — it is part of "what the
    # last round concluded" too.
    assert "♻️ **复用判断：**" in text, text
    # And it is NEVER presented as live.
    assert "当前验证 VP" not in text, text
    assert "当前并行验证" not in text, text
    assert "正在验证" not in text, text
    assert "🔍 verification 状态" not in text, text
    # The execution half is there.
    assert "📋 任务执行状态" in text, text


def test_the_execution_window_has_no_verification_block_without_a_record():
    """No verification record → no 「🔍 上一次验证」 block at all.

    The block answers "what did the last round conclude".  A plan
    that never ran verification has no last round, and a heading with
    nothing under it is noise.

    The CONTRAST is the contract: the same plan WITH a record shows
    the block.  (Without that half the test would hold on any card,
    including one that never learned to show a round at all.)
    """
    with_record = _build(
        _summary(
            phase="executing",
            verification_status="running",
            tasks_total=10,
            tasks_completed=6,
            tasks_in_progress=1,
        ),
        verification=_verification_payload(status="running", completed_vps=4),
    )
    assert "🔍 上一次验证" in _plain(with_record), _plain(with_record)

    without_record = _build(
        _summary(
            phase="executing",
            verification_status=None,
            tasks_total=10,
            tasks_completed=6,
            tasks_in_progress=1,
        ),
    )

    text = _text(without_record)
    assert "🔍 上一次验证" not in _plain(without_record), _plain(without_record)
    assert "📊 验证进度" not in text, text
    assert "📋 任务执行状态" in text, text


def test_the_verification_window_shows_the_execution_side():
    """A plan that is verifying ALSO shows what the execution did.

    2026-12-30: while the round runs, the card must still say which
    tasks are done, which failed, and which are running — the SAME
    builders, the SAME wording and the SAME caps are reused: the
    execution half is not re-spelled for this window.
    """
    card = _build(
        _summary(
            phase="verification_running",
            verification_status="running",
            tasks_total=10,
            tasks_completed=6,
            tasks_failed=1,
            tasks_in_progress=1,
        ),
        execution={
            "tasks": [
                {
                    "id": "T-0", "title": "已完成的任务",
                    "status": "completed", "end_ts": "2026-12-27T01:00:00",
                },
                {
                    "id": "T-1", "title": "已完成的任务 1",
                    "status": "completed", "end_ts": "2026-12-27T02:00:00",
                },
                {
                    "id": "T-2", "title": "失败的任务",
                    "status": "failed", "failure_reason": "boom",
                },
                {"id": "T-3", "title": "等待中的任务", "status": "pending"},
            ]
        },
        verification=_verification_payload(
            status="running", running_vps=1, completed_vps=4, failed_vps=1,
        ),
        verification_in_flight=True,
    )

    text = _text(card)
    # The execution side is there, in the card's own words.
    assert "📋 任务执行状态" in text, text
    assert "📜 最近完成活动" in _plain(card), _plain(card)
    assert "❌ 失败任务详情" in text, text
    # The recently finished tasks are named — that is the whole point.
    rows = [
        ln for ln in text.splitlines() if ln.startswith("- ✅ `[T-")
    ]
    assert rows, text
    assert "`[T-0]`" in rows[0], rows
    # The verification half is there too.
    assert "📊 验证进度" in text, text
    assert "当前验证 VP" in text, text


def test_the_verification_window_adds_no_execution_half_without_task_rows():
    """No task rows → no task bar.  Task rows → the bar is there.

    The task bar is a COUNT bar.  A card that says "0/0 完成" about
    work it knows nothing about is noise — and the legacy phase-less
    ``build_verification_card`` path passes ``{"tasks": []}``, so it
    keeps its verification-only shape.

    The CONTRAST is the contract: the same window WITH task rows
    carries the execution half.
    """
    with_rows = _build(
        _summary(
            phase="verification_running",
            verification_status="running",
            tasks_total=10,
            tasks_completed=6,
        ),
        execution={
            "tasks": [
                {
                    "id": "T-0", "title": "已完成的任务",
                    "status": "completed", "end_ts": "2026-12-27T01:00:00",
                },
            ]
        },
        verification=_verification_payload(
            status="running", running_vps=1, completed_vps=4, failed_vps=1,
        ),
        verification_in_flight=True,
    )
    assert "📋 任务执行状态" in _text(with_rows), _text(with_rows)

    card = _build(
        _summary(
            phase="verification_running",
            verification_status="running",
            tasks_total=10,
            tasks_completed=6,
        ),
        verification=_verification_payload(
            status="running", running_vps=1, completed_vps=4, failed_vps=1,
        ),
        verification_in_flight=True,
    )

    text = _text(card)
    assert "📋 任务执行状态" not in text, text
    assert "最近完成活动" not in text, text
    # The verification half is there.
    assert "📊 验证进度" in text, text
    assert "当前验证 VP" in text, text


def test_the_phase_less_verification_card_is_a_verification_card():
    """A caller with no phase still gets ONE window — the verification one.

    ``build_verification_card`` predates the unified snapshot: it can be
    called with a verification payload and nothing else.  Such a caller
    has no phase to decide the window, and the shim itself knows which
    card it was asked for.  The card it gets is the verification card —
    the verification bar and the verification lists.
    """
    from notifications.cards import build_verification_card

    card = build_verification_card(
        PLAN_ID,
        _verification_payload(status="running", running_vps=2, completed_vps=3),
    )

    text = _text(card)
    assert "📊 验证进度" in text, text
    assert "当前并行验证" in text, text
    # The execution half is not on this card: the shim carries no task
    # rows, and a bar with nothing behind it is noise.
    assert "📋 任务执行状态" not in text, text
    assert "最近完成活动" not in text, text


def test_the_reuse_line_stays_in_the_verification_window():
    """「♻️ 复用判断」 is the one line the brief keeps."""
    card = _build(
        _summary(phase="verification_running", verification_status="running"),
        verification=_verification_payload(
            status="running",
            reuse={"counts": {"total": 10, "reused": 3, "rerun": 7,
                              "dispatched": 7}},
        ),
        verification_in_flight=True,
    )

    assert "♻️ **复用判断：**" in _text(card), _text(card)


def test_each_progress_bar_appears_once():
    """Each bar appears ONCE — the window's own bar and the other half's.

    The card used to carry the task bar AND the VP bar at the same
    time, and each of them twice over in the worst shapes.  2026-12-30:
    a card may carry BOTH bars — one per half, because the operator
    asked to see the other half's result — but a DUPLICATE of either
    is still a bug: the operator reads the same bar twice and counts
    it twice.
    """
    verification_card = _build(
        _summary(phase="verification_running", verification_status="running"),
        execution={"tasks": [{"id": "T-0", "title": "任务", "status": "completed"}]},
        verification=_verification_payload(status="running", completed_vps=4),
        verification_in_flight=True,
    )
    v_text = _text(verification_card)
    assert v_text.count("📊 验证进度") == 1, v_text
    assert v_text.count("📋 任务执行状态") == 1, v_text

    execution_card = _build(
        _summary(phase="executing", verification_status="running"),
        verification=_verification_payload(status="running", completed_vps=4),
    )
    e_text = _text(execution_card)
    assert e_text.count("📋 任务执行状态") == 1, e_text
    assert e_text.count("📊 验证进度") == 1, e_text


def test_the_failed_vp_list_is_live_only_in_the_verification_window():
    """The two windows never contradict each other.

    In the VERIFICATION window the failed-VP list is the live round's
    evidence, and it shows only while the round is running.  In the
    EXECUTION window the same list is the LAST round's verdict, and it
    is never dressed up as live.  The operator reading both windows
    must not find one saying 「验证中」 about a round that is over.
    """
    live = _build(
        _summary(phase="verification_running", verification_status="running"),
        verification=_verification_payload(
            status="running", running_vps=1, completed_vps=2, failed_vps=2,
        ),
        verification_in_flight=True,
    )
    live_text = _text(live)
    assert "❌ 失败 VP" in live_text, live_text
    assert "当前验证 VP" in live_text, live_text

    not_live = _build(
        _summary(phase="verification_running", verification_status="running"),
        verification=_verification_payload(
            status="running", running_vps=1, completed_vps=2, failed_vps=2,
        ),
        verification_in_flight=False,
    )
    not_live_text = _text(not_live)
    assert "❌ 失败 VP" not in not_live_text, not_live_text

    history = _build(
        _summary(phase="executing", verification_status="running"),
        verification=_verification_payload(
            status="running", running_vps=1, completed_vps=2, failed_vps=2,
        ),
        verification_in_flight=True,
    )
    history_text = _text(history)
    # The verdict is there …
    assert "❌ 失败 VP" in history_text, history_text
    # … and nothing on the card calls it live.
    assert "当前验证 VP" not in history_text, history_text
    assert "当前并行验证" not in history_text, history_text
    assert "正在验证" not in history_text, history_text


def test_the_redundant_sections_are_gone():
    """The 「🔍 verification 状态」 heading and the round line are gone.

    Both said what the header already says — the card stated the same
    fact three times and the operator read the three copies instead of
    the one that mattered.
    """
    card = _build(
        _summary(phase="verification_running", verification_status="running"),
        verification=_verification_payload(status="running", completed_vps=2),
        verification_in_flight=True,
    )

    text = _text(card)
    assert "🔍 verification 状态" not in text, text
    # The REMOVED line is 「🔄 当前轮次：round N/M（status = …）」.  (The
    # stuck-state guidance block still NAMES the round — it says the
    # round ENDED — and that sentence is a different one.)
    assert "当前轮次：round" not in text, text
    assert "历史轮次：round" not in text, text


# ---------------------------------------------------------------------------
# 3. No active-verification sections when nothing is verifying
# ---------------------------------------------------------------------------


def test_a_verification_that_is_not_in_flight_shows_no_live_sections():
    """A leftover payload must not be shown as if a round were live.

    The plan whose phase is ``executing`` carried 21 VPs still marked
    ``running`` from an earlier round, and the card said 「🔄 当前并行
    验证 (21)」 about a plan that was executing tasks.

    2026-12-30: this rule still holds in the VERIFICATION window — a
    round that is not running shows none of its evidence there.  (The
    EXECUTION window is a different question: there the evidence is
    the previous round's VERDICT, and it is shown on purpose.)
    """
    card = _build(
        _summary(
            phase="verification_running",
            verification_status="running",
        ),
        verification=_verification_payload(
            status="running", running_vps=3, completed_vps=4, failed_vps=2,
        ),
        verification_in_flight=False,
    )

    text = _text(card)
    assert "当前验证 VP" not in text, text
    assert "最近完成的 VP" not in text, text
    assert "失败 VP" not in text, text


# ---------------------------------------------------------------------------
# 4. The card is short
# ---------------------------------------------------------------------------


def test_the_parallel_vp_list_is_capped_with_a_count_of_the_rest():
    """At most five rows, then 「… 另有 N 个」."""
    card = _build(
        _summary(phase="verification_running", verification_status="running"),
        verification=_verification_payload(status="running", running_vps=12),
        verification_in_flight=True,
    )

    text = _text(card)
    rows = [ln for ln in text.splitlines() if ln.startswith("- `[VP-")]
    assert len(rows) == MAX_ROWS_PARALLEL_VPS, rows
    assert f"- … 另有 {12 - MAX_ROWS_PARALLEL_VPS} 个" in text, text


@pytest.mark.parametrize(
    "key,payload_kwargs,expected_rows",
    [
        ("failed_vps", {"failed_vps": 6}, MAX_ROWS_FAILED_VPS),
        ("completed_vps", {"completed_vps": 9}, MAX_ROWS_RECENT_VPS),
    ],
)
def test_the_verification_lists_are_capped(
    key, payload_kwargs, expected_rows,
):
    card = _build(
        _summary(phase="verification_running", verification_status="running"),
        verification=_verification_payload(status="running", **payload_kwargs),
        verification_in_flight=True,
    )

    text = _text(card)
    if key == "failed_vps":
        rows = [ln for ln in text.splitlines() if ln.startswith("🔴 **")]
    else:
        rows = [
            ln for ln in text.splitlines()
            if ln.startswith("- `[VP-C")
        ]
    assert len(rows) == expected_rows, rows


def test_the_recent_activity_list_is_capped():
    tasks = [
        {
            "id": f"T-{i}",
            "title": f"任务 {i}",
            "status": "completed",
            "end_ts": f"2026-12-27T{i:02d}:00:00",
        }
        for i in range(7)
    ]
    card = _build(
        _summary(
            phase="executing",
            verification_status=None,
            tasks_total=7,
            tasks_completed=7,
        ),
        execution={"tasks": tasks},
    )

    rows = [
        ln for ln in _text(card).splitlines()
        if ln.startswith("- ✅ `[T-")
    ]
    assert len(rows) == MAX_ROWS_RECENT_ACTIVITY, rows


def test_the_failed_task_list_is_capped():
    tasks = [
        {
            "id": f"F-{i}",
            "title": f"失败的任务 {i}",
            "status": "failed",
            "failure_reason": "boom",
        }
        for i in range(6)
    ]
    card = _build(
        _summary(
            phase="executing",
            verification_status=None,
            tasks_total=6,
            tasks_completed=0,
            tasks_failed=6,
        ),
        execution={"tasks": tasks},
    )

    rows = [
        ln for ln in _text(card).splitlines() if ln.startswith("• `[F-")
    ]
    assert len(rows) == MAX_ROWS_FAILED_TASKS, rows


def test_a_reason_is_cut_to_the_cap():
    """A 500-character reason does not become 500 characters of card."""
    long_reason = "x" * 500
    card = _build(
        _summary(
            phase="executing",
            verification_status=None,
            tasks_total=1,
            tasks_completed=0,
            tasks_failed=1,
        ),
        execution={
            "tasks": [{
                "id": "F-1",
                "title": "失败的任务",
                "status": "failed",
                "failure_reason": long_reason,
            }],
        },
    )

    text = _text(card)
    assert long_reason not in text
    reason_line = next(ln for ln in text.splitlines() if "└─" in ln)
    assert len(reason_line.strip().lstrip("└─ ")) <= MAX_REASON_CHARS + 2, (
        reason_line
    )


def test_a_title_is_cut_to_the_cap():
    """A 200-character title does not become 200 characters of card."""
    long_title = "标" * 200
    card = _build(
        _summary(
            phase="executing",
            verification_status=None,
            tasks_total=1,
            tasks_completed=1,
        ),
        execution={
            "tasks": [{
                "id": "T-1",
                "title": long_title,
                "status": "completed",
                "end_ts": "2026-12-27T01:00:00",
            }],
        },
    )

    text = _text(card)
    assert long_title not in text
    title_line = next(
        ln for ln in text.splitlines() if "`[T-1]`" in ln
    )
    # The line is 「- ✅ `[T-1]` <title> · <clock>」 — the title is what
    # the cap is about.
    rendered = title_line.split("`[T-1]`", 1)[1].strip().split(" · ")[0]
    assert len(rendered) <= MAX_TITLE_CHARS, title_line


def test_the_card_carries_its_footer_and_note():
    """The refresh stamp is the card's last word — it is not a casualty.

    2026-12-28: the ``note`` component is GONE in Card JSON 2.0 — the
    docs' own replacement is a plain-text component with notation font
    size and a grey font colour.  The words are unchanged; only the
    component is new.

    2026-12-29: the whole card folds, so the footer now lives inside
    the fold.  It is still ON the card, and it is still the last word.
    """
    card = _build(
        _summary(phase="executing", verification_status=None),
    )

    def walk(elements):
        for element in elements or []:
            if not isinstance(element, dict):
                continue
            yield element
            if element.get("tag") == "collapsible_panel":
                yield from walk(element.get("elements"))

    found = list(walk(card["body"]["elements"]))
    footers = [
        el for el in found
        if el.get("tag") == "div"
        and "刷新于" in ((el.get("text") or {}).get("content") or "")
    ]
    assert footers, found
    footer_text = (footers[0].get("text") or {})
    assert footer_text.get("tag") == "plain_text", footer_text
    assert footer_text.get("text_size") == "notation", footer_text
    assert footer_text.get("text_color") == "grey", footer_text
    # The 1.0 component is gone — 2.0 does not know it.
    assert not [
        el for el in found
        if el.get("tag") == "note"
    ], "the note component does not exist in Card JSON 2.0"


# ---------------------------------------------------------------------------
# 4. The live shapes (2026-12-28)
#
# After the state layer's terminal-verdict normalisation landed, the
# live plans changed shape: a plan whose phase is ``failed`` carries a
# terminal ``verification_status``, and a stopped plan carries a
# ``loop_stopped`` verdict with no round running.  The card was wrong
# for those shapes — it renamed the phase, presented a round that was
# not running as if it were, and grew past its budget.
#
# The shapes below are the live ones, rebuilt as fixtures: a test must
# not depend on a server being up.
# ---------------------------------------------------------------------------


def test_a_stopped_plan_shows_no_round_evidence():
    """A loop that stopped shows none of the round's evidence lists.

    The live shape: phase ``verification``, verdict ``loop_stopped``,
    ``verification_in_flight`` false.  The card used to show 「📜 最近
    完成的 VP」 and 「❌ 失败 VP (3)」 — about a round nobody was
    running.
    """
    card = _build(
        _summary(phase="verification", verification_status="loop_stopped"),
        verification=_verification_payload(
            status="loop_stopped",
            completed_vps=3,
            failed_vps=3,
        ),
        verification_in_flight=False,
    )

    text = _text(card)
    assert "最近完成的 VP" not in text, text
    assert "失败 VP" not in text, text
    assert "跳过 VP" not in text, text
    assert "当前并行验证" not in text, text
    # The round's verdict is still on the card — in the header, and as
    # the status line's nuance.
    assert "循环停止" in _header(card), _header(card)
    assert "⏹ 循环停止" in _status_line(card), _status_line(card)
    # And the bar is there: it is the round's counts, not its evidence.
    assert "📊 验证进度" in text, text


def test_the_stuck_guidance_carries_only_the_way_out():
    """The guidance block says why it stopped and how to unstick it.

    The live shape: phase ``failed``, the verification thread died, a
    long list of failed VPs and 150 queued repair ids behind it.  The
    block used to narrate all of it — the round line, the failed-VP
    titles and every queued repair id — and that is what pushed the
    card past its budget.
    """
    card = _build(
        _summary(
            phase="failed",
            verification_status="failed",
            stop_reason="verification_thread_died_unexpectedly",
            tasks_total=175,
            tasks_completed=173,
            tasks_failed=1,
            tasks_pending=1,
        ),
        verification={
            **_verification_payload(status="failed", failed_vps=6),
            "repair_tasks": [
                {"id": f"repair-{i:03d}", "title": "补 x"} for i in range(150)
            ],
        },
        verification_in_flight=False,
    )

    text = _text(card)
    # The way out is there.
    assert "📎 停止原因" in text, text
    assert "verification_thread_died_unexpectedly" in text, text
    assert "🔧 解锁指令" in text, text
    assert "/api/verification/{plan_id}/reset_rounds" in text, text
    assert "/api/plan/{plan_id}/accept_failure" in text, text
    # The narration is not.
    assert "当前轮次" not in text, text
    assert "已结束" not in text, text
    assert "本轮失败 VP" not in text, text
    assert "已生成的修复任务" not in text, text
    assert "repair-149" not in text, text


def test_a_failed_plan_card_stays_within_its_budget():
    """A failed plan with a big task list stays under 1000 characters.

    2026-12-30: the card grew the 「🔍 上一次验证」 block, and the
    budget still holds — 902 characters for this shape (the old
    limit was 1000 and the block fits inside it).  What makes that
    possible is the caps: three failed VPs, three recently finished
    tasks, one pending task — not the whole list.
    """
    card = _build(
        _summary(
            phase="failed",
            verification_status="failed",
            stop_reason="verification_thread_died_unexpectedly",
            tasks_total=175,
            tasks_completed=173,
            tasks_failed=1,
            tasks_pending=1,
        ),
        execution={
            "tasks": [
                {
                    "id": f"repair-{i:03d}",
                    "title": "合并结果审计未通过 origin/main@5a00856d：修正 6 个文件的合并结果",
                    "status": "completed",
                    "end_ts": "2026-12-27T20:19:00",
                }
                for i in range(173)
            ]
            + [{"id": "repair-155", "title": "等待中的任务",
                "status": "pending"}],
        },
        verification={
            **_verification_payload(status="failed", failed_vps=6),
            "repair_tasks": [
                {"id": f"repair-{i:03d}", "title": "补 x"} for i in range(150)
            ],
        },
        verification_in_flight=False,
    )

    body = _text(card)
    assert len(body) <= 1000, (len(body), body[:400])
    # The caps still hold on the half the card grew.
    assert body.count("🔴 **") == MAX_ROWS_FAILED_VPS, body
    assert len(
        [ln for ln in body.splitlines() if ln.startswith("- ✅ `[repair-")]
    ) == MAX_ROWS_RECENT_ACTIVITY, body


def test_the_busiest_live_shape_stays_within_its_budget():
    """The busiest live shape: 196 tasks and 21 running VPs.

    2026-12-30: the verification window now carries the execution side
    as well, and the card is still a glance — at most 1500 characters
    and 20 lines.  This shape measures 624 characters over 15 lines:
    the added half is three recently finished tasks and one bar, and
    the parallel-VP list is still capped.
    """
    card = _build(
        _summary(
            phase="verification_running",
            verification_status="running",
            tasks_total=196,
            tasks_completed=190,
            tasks_in_progress=6,
        ),
        execution={
            "tasks": [
                {
                    "id": f"repair-{i:03d}",
                    "title": "合并结果审计未通过 origin/main@5a00856d：修正 6 个文件的合并结果",
                    "status": "completed",
                    "end_ts": "2026-12-27T20:19:00",
                }
                for i in range(190)
            ]
        },
        verification=_verification_payload(status="running", running_vps=21),
        verification_in_flight=True,
    )

    body = _text(card)
    assert len(body) <= 1500, (len(body), body[:400])
    assert len(body.splitlines()) <= 20, body[:400]
    # One bar per half, and the parallel list is capped.
    assert body.count("📊 验证进度") == 1, body
    assert body.count("📋 任务执行状态") == 1, body
    assert "… 另有" in body, body
    assert len(
        [ln for ln in body.splitlines() if ln.startswith("- ✅ `[repair-")]
    ) == MAX_ROWS_RECENT_ACTIVITY, body
