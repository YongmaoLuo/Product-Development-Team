"""Test the verification progress bar appears in terminal cards (2026-09-11 plan v7).

The card carried no verification progress bar, so the reader could not
tell how many VPs there were, how many had completed, or how many were
still outstanding. That information belongs on the card.

Test pins that ``build_card`` renders the overall VP progress bar
("📊 验证进度：███████░ 97% (41/42) ✅41 ❌1") for BOTH running and
terminal verification plans — the bar is the operator's at-a-glance
view of how many VPs have completed vs how many remain.

Previously the bar was gated behind ``if not is_terminal`` so terminal
plans only rendered the "📈 总结：..." text line without the bar,
forcing operators to mentally parse "通过 41 失败 1 跳过 0 总计 42".

The counts on that bar (and on the task summary next to it) are
filtered by VALUE: a real zero is dropped, a count that merely ends in
a zero digit (70, 30, 20 …) is shown.  The filter used to look at the
rendered chip's last character, which dropped those counts as well — so
a round that had completed 70 VPs showed no completed count at all.

2026-12-27: the bar is renamed 「📊 验证进度」 (was 「📈 总进度」) and
it is the ONLY progress bar on a card.  The card shows ONE window —
the verification window carries this bar, the execution window carries
the task bar — so the tests below build their card in the verification
window (a verification phase), not in an execution phase.
"""

from __future__ import annotations

from typing import Any, Dict

import pytest

from notifications.cards import (
    _task_summary_section,
    _verification_sections,
    build_card,
    build_progress_sections,
)
from status_payload import status_from


def _summary() -> Dict[str, Any]:
    """Plan summary that matches a terminal plan
    (current_phase=completed, total>0)."""
    return {
        "plan_id": "test-plan",
        "state": {
            "current_phase": "completed",
            "stage": "completed",
            "verification": {
                "status": "passed",
                "round": 1,
                "max_rounds": 3,
                "stop_reason": None,
            },
        },
        "tasks": {
            "total": 79,
            "completed": 77,
            "failed": 2,
            "pending": 0,
            "in_progress": 0,
            "skipped": 0,
        },
        "execution": {"status": "completed"},
    }


def _summary_in_verification_window() -> Dict[str, Any]:
    """The same plan, but in the VERIFICATION window.

    2026-12-27: one card shows one window.  A card whose phase is
    ``completed`` is an EXECUTION card — it carries the task bar and no
    VP bar at all.  The verification bar belongs to a card whose phase
    is in the verification chain, so these tests build that one.
    """
    summary = _summary()
    summary["state"]["current_phase"] = "verification_passed"
    summary["state"]["stage"] = "verification"
    return summary


def _verification_progress_terminal() -> Dict[str, Any]:
    """Verification progress payload for a terminal plan (some VPs
    passed, one failed, the totals agree)."""
    return {
        "plan_id": "test-plan",
        "verification_status": "passed",
        "verification_round": 1,
        "max_rounds": 3,
        "stop_reason": None,
        "current_vp": None,
        "completed_vps": ["VP-041", "VP-042", "VP-040"],
        "failed_vps": ["VP-034"],
        "skipped_vps": [],
        "pending_vps": [],
        "vps": [],
        "current_layer": None,
        "layer_summaries": {},
        "counts": {
            "completed": 41, "failed": 1, "skipped": 0,
            "in_progress": 0, "pending": 0, "total": 42,
        },
        "last_updated_at": "2026-09-11T00:00:00Z",
    }


def _verification_progress_running() -> Dict[str, Any]:
    """Verification progress payload for a mid-run plan (some VPs
    in flight)."""
    return {
        "plan_id": "test-plan",
        "verification_status": "running",
        "verification_round": 2,
        "max_rounds": 5,
        "stop_reason": None,
        "current_vp": None,
        "completed_vps": ["VP-010", "VP-011"],
        "failed_vps": [],
        "skipped_vps": [],
        "pending_vps": ["VP-015", "VP-016", "VP-017"],
        "vps": [],
        "current_layer": None,
        "layer_summaries": {},
        "counts": {
            "completed": 5, "failed": 0, "skipped": 0,
            "in_progress": 3, "pending": 12, "total": 20,
        },
        "last_updated_at": "2026-09-11T00:00:00Z",
    }


def _find_verif_section_text(card: Dict[str, Any]) -> str:
    """Return the text content of the verification section, joined
    across all div elements after the unified 「📍 当前状态」 line.
    Used to assert both bar + summary line appear together.

    2026-12-27: the card no longer carries the standalone
    「🔍 verification 状态」 heading — the header names the window and
    the body's second half IS the verification section.
    """
    body = card.get("elements", [])
    chunks: list[str] = []
    in_section = False
    for e in body:
        if not isinstance(e, dict):
            continue
        text = e.get("text", {}).get("content", "") if isinstance(e.get("text"), dict) else ""
        if "📍 当前状态" in text:
            in_section = True
            continue
        if in_section:
            if text.startswith("🕐"):
                break
            if text:
                chunks.append(text)
    return "\n".join(chunks)


# --- 1. terminal plan: bar at top + no redundant summary line ---


def test_terminal_verification_renders_progress_bar() -> None:
    """Terminal verification cards MUST show the overall VP progress
    bar (NOT just the "📈 总结" text line). This is the 2026-09-11
    v7 regression case — operators could not see at a glance how
    much verification had completed.

    2026-09-11 v8 update: the bar is rendered at the TOP of the
    verification section, and the redundant "📈 总结" line is dropped
    because the bar already shows counts in the non-zero suffix.

    2026-12-27: the bar is named 「📊 验证进度」 and the card that
    carries it is a VERIFICATION-window card.
    """
    _summary_payload = _summary_in_verification_window()
    _verification_payload = _verification_progress_terminal()
    card = build_card(
        "test-plan",
        status_from(_summary_payload, verification=_verification_payload,
                    plan_id="test-plan"),
        _summary_payload,
        execution_progress={"tasks": []},
        verification_progress=_verification_payload,
    )
    section_text = _find_verif_section_text(card)
    assert "📊 验证进度" in section_text, (
        f"terminal verification section must show '📊 验证进度' bar; "
        f"got section: {section_text!r}"
    )
    # Bar content for 41/42 = 97% — operator sees progress + counts
    assert "97%" in section_text, (
        f"bar must show 97% pct for 41/42 VPs completed; "
        f"got section: {section_text!r}"
    )
    assert "(41/42)" in section_text, (
        f"bar must show (41/42) ratio; got section: {section_text!r}"
    )
    # Non-zero counts visible
    assert "✅41" in section_text, (
        f"bar must show ✅41 count; got section: {section_text!r}"
    )
    assert "❌1" in section_text, (
        f"bar must show ❌1 count; got section: {section_text!r}"
    )
    # Trailing zero counts must be suppressed (no ⏭0, no 📋0)
    assert "⏭0" not in section_text, (
        f"bar must suppress trailing zero counts; got: {section_text!r}"
    )
    assert "📋0" not in section_text, (
        f"bar must suppress trailing zero counts; got: {section_text!r}"
    )
    # 2026-09-11 v8: redundant "📈 总结" line dropped — bar carries
    # the same info.
    assert "📈 总结" not in section_text, (
        f"terminal plan must NOT show '📈 总结' line (redundant with "
        f"bar counts); got section: {section_text!r}"
    )


def test_terminal_verification_bar_is_above_vp_sections() -> None:
    """2026-09-11 v8: bar sits at the TOP of the verification section.
    Operator reads top-to-bottom: status line → progress bar → detail
    sections.

    2026-12-28: a round that CONCLUDED shows no VP evidence lists at
    all (see ``_verification_sections``), so the bar is what the
    terminal card has to offer — right under the status line.  The
    ordering against the VP lists is pinned by the live case below.
    """
    _summary_payload = _summary_in_verification_window()
    _verification_payload = _verification_progress_terminal()
    card = build_card(
        "test-plan",
        status_from(_summary_payload, verification=_verification_payload,
                    plan_id="test-plan"),
        _summary_payload,
        execution_progress={"tasks": []},
        verification_progress=_verification_payload,
    )
    body = card.get("elements", [])
    # Find the indexes of the unified line and the progress bar.
    unified_idx = bar_idx = None
    for i, e in enumerate(body):
        if not isinstance(e, dict):
            continue
        text = e.get("text", {}).get("content", "") if isinstance(e.get("text"), dict) else ""
        if "📍 当前状态" in text:
            unified_idx = i
        elif "📊 验证进度" in text and unified_idx is not None:
            bar_idx = i
            break
    assert unified_idx is not None and bar_idx is not None, (
        f"missing required elements; got unified={unified_idx}, "
        f"bar={bar_idx}"
    )
    assert unified_idx < bar_idx, (
        f"the bar must sit below the status line; got unified={unified_idx}, "
        f"bar={bar_idx}"
    )
    # A concluded round shows none of the round's evidence lists.
    section_text = _find_verif_section_text(card)
    assert "最近完成的 VP" not in section_text, (
        f"a concluded round must show no VP evidence list; "
        f"got section: {section_text!r}"
    )


def test_live_verification_bar_is_above_vp_sections() -> None:
    """A RUNNING round keeps the order: status line → bar → the VPs."""
    _summary_payload = _summary_in_verification_window()
    _verification_payload = _verification_progress_running()
    card = build_card(
        "test-plan",
        status_from(_summary_payload, verification=_verification_payload,
                    plan_id="test-plan"),
        _summary_payload,
        execution_progress={"tasks": []},
        verification_progress=_verification_payload,
        verification_in_flight=True,
    )
    body = card.get("elements", [])
    # Find indexes of the unified line, the progress bar and the recent VPs
    unified_idx = bar_idx = recent_vp_idx = None
    for i, e in enumerate(body):
        if not isinstance(e, dict):
            continue
        text = e.get("text", {}).get("content", "") if isinstance(e.get("text"), dict) else ""
        if "📍 当前状态" in text:
            unified_idx = i
        elif "📊 验证进度" in text and unified_idx is not None:
            bar_idx = i
        elif "最近完成的 VP" in text and unified_idx is not None:
            recent_vp_idx = i
            break
    assert unified_idx is not None and bar_idx is not None and recent_vp_idx is not None, (
        f"missing required elements; got unified={unified_idx}, "
        f"bar={bar_idx}, recent_vp={recent_vp_idx}"
    )
    assert unified_idx < bar_idx < recent_vp_idx, (
        f"bar must sit between the status line and the recent VPs; "
        f"got unified={unified_idx}, bar={bar_idx}, recent_vp={recent_vp_idx}"
    )


# --- 2. running plan: bar still appears (regression of original behavior) ---


def test_running_verification_renders_progress_bar() -> None:
    """Mid-run verification still shows the bar — same behavior as
    before v7, but pinned here so we don't break it.
    """
    _summary_payload = _summary_in_verification_window()
    _verification_payload = _verification_progress_running()
    card = build_card(
        "test-plan",
        status_from(_summary_payload, verification=_verification_payload,
                    plan_id="test-plan"),
        _summary_payload,
        execution_progress={"tasks": []},
        verification_progress=_verification_payload,
    )
    section_text = _find_verif_section_text(card)
    assert "📊 验证进度" in section_text, (
        f"running verification section must show '📊 验证进度' bar; "
        f"got section: {section_text!r}"
    )
    # 5 completed + 3 in_progress + 12 pending = 20 total
    # 5 done out of 20 = 25%
    assert "25%" in section_text, (
        f"bar must show 25% for 5/20 VPs done; "
        f"got section: {section_text!r}"
    )
    assert "✅5" in section_text and "⏳3" in section_text and "📋12" in section_text, (
        f"bar must show running counts (✅5 ⏳3 📋12); "
        f"got section: {section_text!r}"
    )
    # No terminal summary line during running
    assert "📈 总结" not in section_text, (
        f"running verification must NOT show '📈 总结' (terminal-only); "
        f"got section: {section_text!r}"
    )


# --- 3. a count that ENDS in a zero digit is a count, not a zero ---
#
# The card used to drop every chip whose last character was "0", so a
# round that had completed 70 VPs rendered NO ✅ count at all: the
# operator was told nothing about how many had already passed — on the
# card and on the page, because the page reads the same builder.
#
# The filter now asks the COUNT.  A real zero is still hidden; a count
# that merely ends in a zero digit is shown.


def _counts_progress(**counts: int) -> Dict[str, Any]:
    """A running round's progress payload with the given counts."""
    payload: Dict[str, Any] = {
        "plan_id": "test-plan",
        "verification_status": "running",
        "verification_round": 2,
        "max_rounds": 5,
        "current_vp": None,
        "activity": {"kind": "planning", "label": "规划中", "vp_id": None},
        "completed_vps": [],
        "failed_vps": [],
        "skipped_vps": [],
        "pending_vps": [],
        "vps": [],
        "layer_summaries": {},
        "counts": {
            "completed": 0, "failed": 0, "skipped": 0,
            "in_progress": 0, "pending": 0, "total": 100,
        },
    }
    payload["counts"].update(counts)
    return payload


def _elements_text(elements: Any) -> str:
    """Every rendered line of a section, joined."""
    chunks: list[str] = []
    for e in elements or []:
        if not isinstance(e, dict):
            continue
        text = e.get("text")
        if isinstance(text, dict):
            chunks.append(str(text.get("content") or ""))
    return "\n".join(chunks)


def test_verification_bar_shows_a_count_that_ends_in_zero() -> None:
    """``✅70`` and ``⏳30`` are counts — they must survive.

    A count of 70 is not a zero; dropping it told the operator that
    nothing had passed yet.
    """
    progress = _counts_progress(completed=70, in_progress=30, total=100)

    text = _elements_text(_verification_sections(progress, False))

    assert "✅70" in text, (
        f"a completed count of 70 must be shown; got section: {text!r}"
    )
    assert "⏳30" in text, (
        f"an in-progress count of 30 must be shown; got section: {text!r}"
    )
    # A REAL zero is still hidden.
    assert "❌0" not in text, f"a zero count must stay hidden; got: {text!r}"
    assert "⏭0" not in text, f"a zero count must stay hidden; got: {text!r}"
    assert "📋0" not in text, f"a zero count must stay hidden; got: {text!r}"


def test_layer_progress_bar_is_gone() -> None:
    """2026-12-27: a card carries ONE progress bar.

    The 「📊 层级进度」 block was a SECOND set of bars — the same
    counts, split per layer — on top of the bar above it.  It is gone;
    the per-layer breakdown still lives in the payload the card is
    built from.
    """
    progress = _counts_progress(completed=20, in_progress=10, total=30)
    progress["layer_summaries"] = {
        "L1": {
            "total": 30, "completed": 20, "failed": 0,
            "skipped": 0, "in_progress": 10,
        },
    }

    text = _elements_text(_verification_sections(progress, False))

    assert "层级进度" not in text, (
        f"the per-layer progress bars must be gone; got: {text!r}"
    )
    # …and the ONE bar that remains still carries the counts.
    assert "📊 验证进度" in text, text
    assert "✅20" in text, (
        f"a completed count of 20 must be shown; got: {text!r}"
    )
    assert "⏳10" in text, (
        f"an in-progress count must be shown; got: {text!r}"
    )
    assert "❌0" not in text, f"a zero count must stay hidden; got: {text!r}"
    assert "⏭0" not in text, f"a zero count must stay hidden; got: {text!r}"


def test_task_summary_shows_a_count_that_ends_in_zero() -> None:
    """The execution task summary filters its counts the same way."""
    elements = _task_summary_section({
        "total": 40, "completed": 20, "in_progress": 0,
        "pending": 20, "failed": 0, "skipped": 0,
    })

    text = _elements_text(elements)

    assert "✅20" in text, (
        f"a completed count of 20 must be shown; got: {text!r}"
    )
    assert "📋20" in text, (
        f"a pending count of 20 must be shown; got: {text!r}"
    )
    assert "⏳0" not in text, f"a zero count must stay hidden; got: {text!r}"
    assert "❌0" not in text, f"a zero count must stay hidden; got: {text!r}"
    assert "⏭0" not in text, f"a zero count must stay hidden; got: {text!r}"


def test_card_shows_the_counts_that_end_in_zero() -> None:
    """The card is a production entry: the counts must survive there.

    2026-12-27: a card shows ONE window.  The execution-window card
    carries the task bar (and its counts); the verification-window card
    carries the VP bar (and its counts).  The two used to sit on the
    same card, which is what made the worst card 63 lines long.
    """
    summary = _summary()
    summary["tasks"] = {
        "total": 40, "completed": 20, "failed": 0, "pending": 20,
        "in_progress": 0, "skipped": 0,
    }
    verification = _verification_progress_running()
    verification["counts"] = {
        "completed": 70, "failed": 0, "skipped": 0,
        "in_progress": 30, "pending": 0, "total": 100,
    }

    # The execution window: the task bar and its counts.
    card = build_card(
        "test-plan",
        status_from(summary, verification=verification, plan_id="test-plan"),
        summary,
        execution_progress={"tasks": []},
        verification_progress=verification,
    )

    text = "\n".join(
        str(e.get("text", {}).get("content", ""))
        for e in card.get("elements", [])
        if isinstance(e, dict) and isinstance(e.get("text"), dict)
    )
    assert "✅20" in text, f"the card must show the task count; got: {text!r}"
    assert "⏭0" not in text, f"a zero count must stay hidden; got: {text!r}"
    assert "📋0" not in text, f"a zero count must stay hidden; got: {text!r}"

    # The verification window: the VP bar and its counts.
    verif_summary = _summary_in_verification_window()
    verif_summary["tasks"] = dict(summary["tasks"])
    verif_card = build_card(
        "test-plan",
        status_from(verif_summary, verification=verification, plan_id="test-plan"),
        verif_summary,
        execution_progress={"tasks": []},
        verification_progress=verification,
    )
    verif_text = "\n".join(
        str(e.get("text", {}).get("content", ""))
        for e in verif_card.get("elements", [])
        if isinstance(e, dict) and isinstance(e.get("text"), dict)
    )
    assert "✅70" in verif_text, (
        f"the card must show the completed count; got: {verif_text!r}"
    )
    assert "⏳30" in verif_text, (
        f"the card must show the in-progress count; got: {verif_text!r}"
    )


def test_progress_panel_shows_the_counts_that_end_in_zero() -> None:
    """The scheduler page is the other production entry — it reads the
    SAME builders, so it must show the same counts."""
    payload: Dict[str, Any] = {
        "plan_id": "test-plan",
        "current_phase": "verification_running",
        "summary": {
            "state": {"current_phase": "verification_running"},
            "tasks": {
                "total": 40, "completed": 20, "failed": 0, "pending": 20,
                "in_progress": 0, "skipped": 0,
            },
        },
        "execution": {"tasks": []},
        "verification": _counts_progress(
            completed=70, in_progress=30, total=100,
        ),
    }

    sections = build_progress_sections(payload)

    task_progress = next(
        s for s in sections if s.get("kind") == "task_progress"
    )
    assert "✅20" in task_progress["text"], (
        f"the panel must show the completed task count; got: "
        f"{task_progress['text']!r}"
    )

    verification = next(
        s for s in sections if s.get("kind") == "verification"
    )
    text = verification["text"]
    assert "✅70" in text, (
        f"the panel must show the completed VP count; got: {text!r}"
    )
    assert "⏳30" in text, (
        f"the panel must show the in-progress VP count; got: {text!r}"
    )
    assert "⏭0" not in text, f"a zero count must stay hidden; got: {text!r}"
    assert "📋0" not in text, f"a zero count must stay hidden; got: {text!r}"
