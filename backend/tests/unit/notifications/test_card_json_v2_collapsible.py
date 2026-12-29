"""The card speaks Card JSON 2.0, and its long sections fold away.

Why this file exists
--------------------
The progress card was one long unfoldable block, so scrolling back
through the chat's history was work.  Two things had to change for that to be fixed:

1. **The card speaks Card JSON 2.0.**  Feishu's ``collapsible_panel``
   component exists ONLY in 2.0 — and 2.0 also moved the body under
   ``body.elements``, dropped the ``note`` component, and made an
   unknown property an ERROR (1.0 ignored it).  So folding the card
   and speaking 2.0 are one change, not two.
2. **The long sections are FOLDED.**  The task lists, the failure
   details, the VP lists and the unlock instructions go into collapsed
   panels.
3. **The WHOLE card folds.**  The body is ONE panel whose header is
   the status line, so a folded card shows the card's coloured header
   plus the one line that answers "where am I".
4. **Every panel shows its arrow.**  A fold nobody can see is not a
   fold: each panel's header carries the icon, its position and its
   expanded angle.

What this file pins
-------------------
* every card the builders produce is Card JSON 2.0 — ``schema``,
  ``body.elements``, no 1.0 ``elements``, no ``note``;
* ``body.elements`` holds exactly ONE element — the whole-card
  ``collapsible_panel``, with ``expanded is False``;
* that panel's header IS the status line, and the status line is on
  the card exactly once;
* every panel — the whole-card one and the detail ones — carries the
  fold arrow (``down-small-ccm_outlined``, ``icon_position`` ``right``,
  ``icon_expanded_angle`` ``-180``);
* the detail sections are inside the fold, each its own panel with
  ``expanded is False`` and a header that names the section;
* the panels nest only two deep — Feishu allows five container levels
  — and the card stays well under the 200-element budget;
* the payload the notifier sends carries no private key of ours —
  2.0 errors on a property it does not know;
* the Telegram mirror still shows everything, folded sections
  included — it cannot fold.

Every test that can reach the card does it through the PRODUCTION
entry (``FeishuNotifier._rebuild_card`` → ``build_card``), so a test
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


PLAN_ID = "plan-card-v2"

#: Feishu's own cap: "In the Card JSON 2.0 structure, a card supports up
#: to 200 elements or components."  The card must stay well under it.
FEISHU_ELEMENT_BUDGET = 200

#: Feishu's own cap on nesting: "Container components support a maximum
#: of five layers of nested components."  The card uses two — the
#: whole-card panel and the detail panels inside it.
FEISHU_CONTAINER_DEPTH_LIMIT = 5


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _summary(
    *,
    phase: str = "executing",
    verification_status: Optional[str] = "running",
    tasks_total: int = 13,
    tasks_completed: int = 5,
    tasks_failed: int = 2,
    tasks_pending: int = 5,
    tasks_in_progress: int = 0,
    tasks_skipped: int = 1,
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
                "stop_reason": None,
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


def _execution_payload(
    *,
    pending: int = 5,
    completed: int = 3,
    failed: int = 2,
    skipped: int = 1,
    running: int = 1,
) -> Dict[str, Any]:
    """A plan with enough rows for every section to have something."""
    tasks: List[Dict[str, Any]] = []
    for i in range(running):
        tasks.append({"id": f"R-{i}", "title": f"正在跑 {i}", "status": "in_progress"})
    for i in range(completed):
        tasks.append({
            "id": f"D-{i}", "title": f"跑完了 {i}", "status": "completed",
            "end_ts": "2026-12-28T01:00:00",
        })
    for i in range(failed):
        tasks.append({
            "id": f"F-{i}", "title": f"失败的任务 {i}", "status": "failed",
            "failure_reason": f"断言失败 {i}",
            "end_ts": "2026-12-28T02:00:00",
        })
    for i in range(pending):
        tasks.append({
            "id": f"P-{i}", "title": f"等着 {i}", "status": "pending",
            "depends_on": ["F-0"] if i == 0 else [],
        })
    for i in range(skipped):
        tasks.append({
            "id": f"S-{i}", "title": f"跳过了 {i}", "status": "skipped",
            "end_ts": "2026-12-28T03:00:00",
        })
    return {"tasks": tasks}


def _verification_payload(
    *,
    status: str = "running",
    running_vps: int = 2,
    completed_vps: int = 2,
    failed_vps: int = 1,
    skipped_vps: int = 1,
) -> Dict[str, Any]:
    return {
        "plan_id": PLAN_ID,
        "verification_status": status,
        "verification_round": 1,
        "max_rounds": 4,
        "stop_reason": None,
        "current_vp": None,
        "vps": [
            {
                "id": f"VP-{i:03d}", "title": f"验证点 {i}", "status": "running",
                "method": "pytest", "layer": "L1",
            }
            for i in range(running_vps)
        ],
        "completed_vps": [
            {"id": f"VP-C{i:03d}", "title": f"已完成的验证点 {i}"}
            for i in range(completed_vps)
        ],
        "failed_vps": [
            {
                "id": f"VP-F{i:03d}", "title": f"失败的验证点 {i}",
                "actual_result": "断言失败",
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
        "last_updated_at": "2026-12-28T00:00:00Z",
    }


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


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _elements(card: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The card's body elements — Card JSON 2.0's ``body.elements``."""
    body = card.get("body")
    assert isinstance(body, dict), f"the card has no body: {sorted(card)}"
    elements = body.get("elements")
    assert isinstance(elements, list), f"the body has no elements: {body}"
    return elements


def _all_elements(elements: Any) -> List[Dict[str, Any]]:
    """Every component of a card — the panels' children included."""
    found: List[Dict[str, Any]] = []
    for element in elements or []:
        if not isinstance(element, dict):
            continue
        found.append(element)
        if element.get("tag") == "collapsible_panel":
            found.extend(_all_elements(element.get("elements")))
    return found


def _outer_panel(card: Dict[str, Any]) -> Dict[str, Any]:
    """The card's whole-body panel — the one element the body holds."""
    elements = _elements(card)
    assert len(elements) == 1, (
        "the card's body must be ONE whole-card panel; got "
        f"{len(elements)} elements"
    )
    panel = elements[0]
    assert panel.get("tag") == "collapsible_panel", panel
    return panel


def _panels(card: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Every folded panel of the card — the whole-card one and its inner ones."""
    return [
        element for element in _all_elements(_elements(card))
        if element.get("tag") == "collapsible_panel"
    ]


def _inner_panels(card: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The folded sections INSIDE the whole-card panel."""
    return [
        element for element in _all_elements(_outer_panel(card).get("elements"))
        if element.get("tag") == "collapsible_panel"
    ]


def _panel_title(panel: Dict[str, Any]) -> str:
    header = panel.get("header") or {}
    title = header.get("title") or {}
    return str(title.get("content") or "")


def _folded_text(card: Dict[str, Any]) -> str:
    """The text the operator sees while the card is folded.

    The whole-card panel's header IS the status line, so a folded card
    shows the coloured header plus this one line — the glance the card
    exists for.
    """
    header = _outer_panel(card).get("header") or {}
    return str((header.get("title") or {}).get("content") or "")


def _count_elements(elements: Any) -> int:
    """How many components a card holds — the panels' children included."""
    total = 0
    for element in elements or []:
        if not isinstance(element, dict):
            continue
        total += 1
        if element.get("tag") == "collapsible_panel":
            total += _count_elements(element.get("elements"))
    return total


# ---------------------------------------------------------------------------
# 1. The card speaks Card JSON 2.0
# ---------------------------------------------------------------------------


def test_the_card_declares_schema_two():
    """``schema`` says 2.0 — without it the card is 1.0."""
    card = _build(_summary(), execution=_execution_payload())

    assert card.get("schema") == "2.0", card.get("schema")


def test_the_body_lives_under_body_elements():
    """The body moved under ``body.elements``; the 1.0 key is gone."""
    card = _build(_summary(), execution=_execution_payload())

    assert "elements" not in card, (
        "Card JSON 2.0 errors on a property it does not know — the 1.0 "
        f"top-level 'elements' must not be there: {sorted(card)}"
    )
    assert _elements(card), "the card has no body elements"


def test_the_note_component_is_gone():
    """``note`` does not exist in 2.0 — the footer is a plain-text block."""
    card = _build(_summary(), execution=_execution_payload())

    assert not [
        element for element in _elements(card)
        if isinstance(element, dict) and element.get("tag") == "note"
    ], "the note component does not exist in Card JSON 2.0"


def test_every_builder_produces_a_two_zero_card():
    """All three builders speak the same version.

    ``build_card`` is the production path; the two shims exist for the
    tests written against the old API.  A shim that still spoke 1.0
    would put a 1.0 card on the wire whenever a caller used it.
    """
    summary = _summary()
    execution = _execution_payload()
    verification = _verification_payload()

    progress_card = cards.build_progress_card(PLAN_ID, summary, execution)
    verification_card = cards.build_verification_card(
        PLAN_ID, verification, tasks_info=summary["tasks"],
        task_progress=execution["tasks"],
    )
    produced = cards.build_card(
        PLAN_ID,
        _plan_status(),
        summary,
        execution,
        verification,
    )

    for name, card in (
        ("build_card", produced),
        ("build_progress_card", progress_card),
        ("build_verification_card", verification_card),
    ):
        assert card.get("schema") == "2.0", f"{name}: {card.get('schema')}"
        assert "elements" not in card, f"{name} still speaks 1.0"
        assert card.get("body", {}).get("elements") is not None, name


def test_the_footer_is_a_notation_plain_text_block():
    """The footer's WORDS are unchanged; only its component is new.

    The docs' own replacement for the ``note`` component is "a regular
    text component with notation font size, grey font color".

    2026-12-29: the footer now lives INSIDE the whole-card panel —
    it is one click away, not gone.  The assertion that matters is
    that it is still a notation/grey plain-text block wherever it sits.
    """
    card = _build(_summary(), execution=_execution_payload())

    footers = [
        element for element in _all_elements(_elements(card))
        if element.get("tag") == "div"
        and "刷新于" in (cards._element_content(element) or "")
    ]
    assert footers, "the card lost its refresh stamp"
    text = footers[0]["text"]
    assert text.get("tag") == "plain_text", text
    assert text.get("text_size") == "notation", text
    assert text.get("text_color") == "grey", text


def test_the_header_and_the_config_survived():
    """2.0 changed the body, not the header."""
    card = _build(_summary(), execution=_execution_payload())

    header = card.get("header") or {}
    assert header.get("title", {}).get("content"), header
    assert header.get("template"), header
    assert card.get("config") == {"wide_screen_mode": True}, card.get("config")


# ---------------------------------------------------------------------------
# 2. The long sections fold away
# ---------------------------------------------------------------------------


def test_the_detail_sections_are_folded_panels():
    """The lists go into panels, collapsed, each with a titled header."""
    card = _build(_summary(), execution=_execution_payload())

    panels = _inner_panels(card)
    assert panels, "a card with task lists has no folded section"

    titles = [_panel_title(panel) for panel in panels]
    for wanted in (
        "等待中的任务",
        "最近完成活动",
        "失败任务详情",
        "跳过的任务",
    ):
        assert any(wanted in title for title in titles), (
            f"the {wanted} section is not folded: {titles}"
        )

    for panel in panels:
        assert panel.get("expanded") is False, (
            f"a folded section must be collapsed by default: {_panel_title(panel)!r}"
        )
        assert _panel_title(panel).strip(), "a panel must say what it holds"
        assert panel.get("elements"), (
            f"the {_panel_title(panel)!r} panel holds nothing"
        )


def test_the_status_line_the_bar_and_the_footer_stay_open():
    """The glance stays glanceable — the status line needs no click.

    2026-12-29: the whole card folds, so the bar and the footer are
    one click away.  The status line is NOT: it is the whole-card
    panel's HEADER, so it is on the card while the card is folded.  It
    is the one line that answers "where am I", and it is on the card
    exactly once.
    """
    card = _build(_summary(), execution=_execution_payload())

    folded = _folded_text(card)
    assert "📍 当前状态" in folded, folded

    # The bar and the footer are inside the fold — present, not open.
    inside = "\n".join(cards.element_text_runs(_outer_panel(card)["elements"]))
    assert "📋 任务执行状态" in inside, inside
    assert "刷新于" in inside, inside

    # And the status line is said once — the header says it, the body
    # does not say it again.
    runs = cards.card_text_runs(card)
    assert sum(1 for run in runs if "📍 当前状态" in run) == 1, runs


def test_the_status_line_is_the_first_body_element():
    """The unified line stays first — the card's own contract.

    2026-12-29: "first" is now "the header of the one panel the body
    holds".  The status line is still the first thing the operator
    reads, and it is still said once.
    """
    card = _build(_summary(), execution=_execution_payload())

    panel = _outer_panel(card)
    assert "📍 当前状态" in _panel_title(panel), _panel_title(panel)
    assert panel.get("expanded") is False, panel.get("expanded")


def test_the_folded_text_is_still_on_the_card():
    """A folded section is folded, not gone.

    The card's text must still carry the rows — the Telegram mirror
    cannot fold, and the operator's ``Ctrl+F`` must still find a task.
    """
    card = _build(_summary(), execution=_execution_payload())

    text = "\n".join(cards.card_text_runs(card))
    assert "等着 0" in text, text
    assert "失败的任务 0" in text, text


def test_the_verification_lists_are_folded_too():
    """The verification window folds its lists as well."""
    card = _build(
        _summary(phase="verification", verification_status="running"),
        verification=_verification_payload(),
        verification_in_flight=True,
    )

    titles = [_panel_title(panel) for panel in _inner_panels(card)]
    for wanted in ("最近完成的 VP", "失败 VP", "跳过 VP"):
        assert any(wanted in title for title in titles), (
            f"the {wanted} section is not folded: {titles}"
        )


def test_the_progress_bar_stays_open_on_the_verification_card():
    """The bar is on the card — one click away, not gone.

    2026-12-29: the whole card folds, so the verification bar lives
    inside the fold.  What must not happen is that it disappears: a
    card that shows nothing but a status line is not a card.
    """
    card = _build(
        _summary(phase="verification", verification_status="running"),
        verification=_verification_payload(),
        verification_in_flight=True,
    )

    inside = "\n".join(cards.element_text_runs(_outer_panel(card)["elements"]))
    assert "📊 验证进度" in inside, inside


# ---------------------------------------------------------------------------
# 3. The whole card folds
# ---------------------------------------------------------------------------


def test_the_body_is_one_whole_card_panel():
    """The body holds ONE element — the panel that folds the whole card."""
    card = _build(_summary(), execution=_execution_payload())

    elements = _elements(card)
    assert len(elements) == 1, (
        "the whole card must fold as one panel; the body holds "
        f"{len(elements)} elements"
    )
    panel = elements[0]
    assert panel.get("tag") == "collapsible_panel", panel.get("tag")
    assert panel.get("expanded") is False, panel.get("expanded")
    assert panel.get("elements"), "the whole-card panel holds nothing"


def test_the_whole_card_panel_is_titled_with_the_status_line():
    """The panel's header is the status line — said once, not twice."""
    card = _build(_summary(), execution=_execution_payload())

    panel = _outer_panel(card)
    title = _panel_title(panel)
    assert "📍 当前状态" in title, title

    # The header says it, so the body must not say it again.
    inside = "\n".join(cards.element_text_runs(panel.get("elements") or []))
    assert "📍 当前状态" not in inside, inside


def test_a_card_without_a_status_line_still_folds():
    """A plan with no phase row still folds — and loses nothing.

    2026-12-29: there is no status line to name the panel, so the
    header falls back to a fixed label.  What must NOT happen is an
    element going missing to pay for the label.
    """
    card = _build(
        _summary(phase="", verification_status=None),
        execution=_execution_payload(),
    )

    panel = _outer_panel(card)
    assert "📍 当前状态" not in _panel_title(panel), _panel_title(panel)
    assert _panel_title(panel).strip(), "the panel must say what it holds"

    # Nothing was dropped: the bar and the footer are still inside.
    inside = "\n".join(cards.element_text_runs(panel.get("elements") or []))
    assert "📋 任务执行状态" in inside, inside
    assert "刷新于" in inside, inside


def test_every_panel_carries_the_fold_arrow():
    """A fold nobody can see is not a fold.

    2026-12-29: the panel's header carries the arrow.  ``icon``,
    ``icon_position`` and ``icon_expanded_angle`` all live in
    ``header`` — NOT in the title — and they are what tells the
    operator that the line opens something.
    """
    card = _build(_summary(), execution=_execution_payload())

    panels = _panels(card)
    assert len(panels) >= 2, (
        "the card must have the whole-card panel AND its inner ones: "
        f"{[_panel_title(p) for p in panels]}"
    )
    for panel in panels:
        header = panel.get("header") or {}
        icon = header.get("icon") or {}
        assert icon.get("tag") == "standard_icon", header
        assert icon.get("token") == "down-small-ccm_outlined", header
        assert icon.get("size") == "16px 16px", header
        assert header.get("icon_position") == "right", header
        assert header.get("icon_expanded_angle") == -180, header


def test_the_whole_card_panel_carries_the_arrow_too():
    """The OUTER panel is the one the operator sees first — it too
    carries the arrow, or the whole-card fold is invisible."""
    card = _build(_summary(), execution=_execution_payload())

    header = _outer_panel(card).get("header") or {}
    assert (header.get("icon") or {}).get("token") == "down-small-ccm_outlined", header
    assert header.get("icon_position") == "right", header
    assert header.get("icon_expanded_angle") == -180, header


def test_every_panel_has_a_visible_border():
    """A collapsed panel without an edge is a line of text.

    The docs' own example draws the panel with
    ``{"color": "grey", "corner_radius": "5px"}``; without it the
    operator cannot tell there is anything behind the title.
    """
    card = _build(_summary(), execution=_execution_payload())

    for panel in _panels(card):
        assert panel.get("border") == {"color": "grey", "corner_radius": "5px"}, (
            f"the {_panel_title(panel)!r} panel has no visible border"
        )


# ---------------------------------------------------------------------------
# 4. The shape the API accepts
# ---------------------------------------------------------------------------


def test_the_panels_nest_only_two_deep():
    """Panels nest now — but only two deep.

    The docs allow five container levels; the card uses two: the
    whole-card panel and the detail panels inside it.  A deeper nest
    would be a card the client may refuse.
    """
    card = _build(_summary(), execution=_execution_payload())

    def depth(elements: Any, level: int = 0) -> int:
        deepest = level
        for element in elements or []:
            if not isinstance(element, dict):
                continue
            if element.get("tag") == "collapsible_panel":
                deepest = max(deepest, depth(element.get("elements"), level + 1))
        return deepest

    deepest = depth(_elements(card))
    assert deepest == 2, (
        f"the card nests {deepest} container levels — the contract is two "
        "(the whole-card panel and its inner panels)"
    )
    assert deepest <= FEISHU_CONTAINER_DEPTH_LIMIT, deepest


def test_the_card_stays_well_under_the_element_budget():
    """Feishu caps a 2.0 card at 200 elements."""
    card = _build(_summary(), execution=_execution_payload())

    total = _count_elements(_elements(card))
    assert total < FEISHU_ELEMENT_BUDGET, (
        f"the card holds {total} components — Feishu's cap is "
        f"{FEISHU_ELEMENT_BUDGET}"
    )


def test_the_payload_carries_no_private_key():
    """2.0 ERRORS on a property it does not know; ours must not go out.

    The card dict carries ``_heartbeat`` — a marker of ours, for the
    fingerprint.  1.0 ignored it; 2.0 does not.
    """
    card = _build(_summary(), execution=_execution_payload())

    assert "_heartbeat" in card, "the heartbeat marker is gone"

    payload = cards.card_payload(card)
    assert "_heartbeat" not in payload, payload
    assert set(payload) == set(cards.CARD_TOP_LEVEL_KEYS), sorted(payload)

    # And what goes on the wire is exactly that.
    wire = json.loads(json.dumps(payload, ensure_ascii=False))
    assert "_heartbeat" not in wire, wire
    assert wire["schema"] == "2.0", wire


# ---------------------------------------------------------------------------
# 5. The Telegram mirror
# ---------------------------------------------------------------------------


def test_the_mirror_shows_the_folded_sections():
    """Telegram has no folding — everything the card says must arrive."""
    from notifications import feishu_notifier as fn

    card = _build(_summary(), execution=_execution_payload())
    rendered = fn._render_card_as_markdown(card, PLAN_ID)

    assert "等待中的任务" in rendered, rendered
    assert "失败的任务 0" in rendered, rendered
    assert "刷新于" in rendered, rendered


# ---------------------------------------------------------------------------
# Fixtures that need the plan snapshot
# ---------------------------------------------------------------------------


def _plan_status():
    from plan_status import PlanStatus

    return PlanStatus(
        plan_id=PLAN_ID,
        phase="executing",
        verification_status="running",
        verification_round=1,
        verification_max_rounds=4,
        tasks={
            "total": 12, "completed": 5, "failed": 2,
            "pending": 5, "in_progress": 0, "skipped": 0,
        },
    )
