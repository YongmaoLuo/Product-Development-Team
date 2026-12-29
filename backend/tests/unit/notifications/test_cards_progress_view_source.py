"""The Feishu card renders the shared ``ProgressView`` — it is not a
second translator of the plan snapshot.

``notifications/cards.py`` used to carry its own phase-label tables and
its own count/duration derivation.  Two readers of one plan snapshot
that each translate it separately are how a card says "3/8" while the
page says "3 of 8" — and how one phase ends up with two names.  The
card now builds the SAME ``ProgressView`` the API hands out and renders
that, so the counts, the verification round and the duration on the
card are the very strings every other surface shows.

Pinned here:

  * the card's task summary, verification round and duration are the
    ``ProgressView``'s own strings, verbatim;
  * a phase the label table does not know reads 「未知阶段（<原值>）」 —
    the operator sees the raw value next to the fallback label instead
    of an empty cell;
  * a plan that never ran reads 「—」, not "0 秒" and not a blank.
"""
from __future__ import annotations

from typing import Any, Dict, List

from notifications import cards
from plan_status import PlanStatus, build_progress_view


#: A pinned clock.  The card and the view must read the SAME instant, or
#: the durations on the two surfaces cannot be compared at all.
NOW = 1_700_000_000.0


def _status(**overrides: Any) -> PlanStatus:
    """A plan snapshot in the middle of a verification round."""
    base: Dict[str, Any] = {
        "plan_id": "p1",
        "phase": "verification_running",
        "verification_status": "running",
        "verification_round": 2,
        "verification_max_rounds": 3,
        "tasks": {
            "total": 8,
            "completed": 3,
            "in_progress": 1,
            "failed": 0,
            "skipped": 0,
            "pending": 4,
        },
    }
    base.update(overrides)
    return PlanStatus(**base)


def _card_text(card: Dict[str, Any]) -> str:
    """Every line the card's body renders, joined.

    2026-12-28: the card speaks Card JSON 2.0 (its body is under
    ``body.elements``) and its detail sections are FOLDED into
    ``collapsible_panel`` — a folded section is still ON the card, so
    the lines are read out of the panels too.
    """
    return "\n".join(cards.card_text_runs(card))


def _card_line(card: Dict[str, Any], marker: str) -> str:
    """The one card line that starts with *marker*."""
    matches = [
        line for line in _card_text(card).splitlines()
        if line.startswith(marker)
    ]
    assert len(matches) == 1, (
        f"expected exactly one line starting with {marker!r}; "
        f"got {matches!r}"
    )
    return matches[0]


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_card_text_matches_progress_view():
    """The card's wording IS the view's wording.

    The view is built from the same snapshot and the same clock, so
    every string the card shows about the task counts, the verification
    round and the runtime has to be the view's own string — character
    for character.  A card that re-derives "3/8 完成，1 个进行中" on its
    own is a second source of truth, whatever the wording happens to be
    today.
    """
    status = _status()
    progress = {
        "counts": dict(status.tasks),
        "started_at": NOW - 1830,
    }
    view = build_progress_view(status, progress, now=NOW)

    card = cards.build_card(
        "p1",
        status,
        {"tasks": dict(status.tasks)},
        progress,
        None,
        now=NOW,
    )
    text = _card_text(card)

    assert view.tasks.summary_label in text, (
        f"the card must show the view's task summary "
        f"{view.tasks.summary_label!r}; card text: {text!r}"
    )
    assert view.verification.label in text, (
        f"the card must show the view's verification round "
        f"{view.verification.label!r}; card text: {text!r}"
    )
    assert view.runtime.label in text, (
        f"the card must show the view's runtime {view.runtime.label!r}; "
        f"card text: {text!r}"
    )

    # The summary line must BE the view's sentence, not merely contain
    # it somewhere: a card that wrote its own longer phrasing would
    # still satisfy the containment check above.  The view's sentence
    # sits in the summary slot — right after the percentage — and the
    # card's own parenthesised form ("(3/8)") is gone: that form was
    # the second translation this task removes.
    summary_line = _card_line(card, "**📋 任务执行状态：**")
    pct = round(
        status.tasks.get("completed", 0) * 100 / status.tasks.get("total", 1)
    )
    assert f"{pct}% {view.tasks.summary_label}" in summary_line, (
        f"the task summary must be the view's own sentence "
        f"{view.tasks.summary_label!r}; got {summary_line!r}"
    )
    legacy_form = "({}/{})".format(
        status.tasks.get("completed", 0), status.tasks.get("total", 0)
    )
    assert legacy_form not in summary_line, (
        f"the card must not phrase the counts on its own "
        f"({legacy_form!r}); got {summary_line!r}"
    )


def test_unknown_phase_composed_form():
    """A phase nobody knows reads 「未知阶段（<原值>）」.

    The fallback label alone ("未知阶段") hides WHICH phase the plan is
    in, and the raw value alone ("weird_phase") is the English code the
    single-source work is trying to retire.  The card shows both, in
    the same composed form every other phase uses.
    """
    status = _status(
        phase="no_such_phase",
        verification_status="",
        verification_round=0,
    )

    card = cards.build_card(
        "p1",
        status,
        {"tasks": dict(status.tasks)},
        None,
        None,
        now=NOW,
    )
    text = _card_text(card)

    assert "未知阶段（no_such_phase）" in text, (
        f"an unknown phase must render as 未知阶段（<原值>）; card text: {text!r}"
    )


def test_never_run_renders_dash():
    """A plan that never ran reads 「—」.

    "0 秒" is a lie: a plan that has not started has no duration, and
    a duration of zero is a different fact (it started a moment ago).
    The dash is the one rendering that says "there is no clock here".
    """
    status = _status(
        phase="queued",
        verification_status="",
        verification_round=0,
        tasks={},
    )

    card = cards.build_card(
        "p1",
        status,
        None,
        None,
        None,
        now=NOW,
    )
    text = _card_text(card)

    view = build_progress_view(status, None, now=NOW)
    assert view.runtime.label == "—", (
        f"a plan that never ran must read as the dash; got {view.runtime.label!r}"
    )
    assert "—" in text, (
        f"the card must render the dash for a plan that never ran; "
        f"card text: {text!r}"
    )


def test_every_card_builder_can_be_pinned_to_one_instant():
    """The whole card family can be pinned to one clock.

    ``build_card`` takes the moment it renders at; the two wrappers
    that delegate to it must take it too.  A caller that renders the
    card and the page side by side would otherwise get two runtimes
    for the same plan — the exact drift this task removes, one layer
    up.
    """
    status = _status()
    summary = {"tasks": dict(status.tasks)}
    progress = {"counts": dict(status.tasks), "started_at": NOW - 1830}

    view = build_progress_view(status, progress, now=NOW)
    assert view.runtime.has_run, "the fixture must be a plan that ran"

    progress_card = cards.build_progress_card(
        "p1",
        summary,
        progress,
        plan_status=status,
        now=NOW,
    )
    assert view.runtime.label in _card_text(progress_card), (
        f"the progress card must show the runtime of the pinned instant "
        f"({view.runtime.label!r}); card text: {_card_text(progress_card)!r}"
    )

    verification_card = cards.build_verification_card(
        "p1",
        {"verification_status": "running", "verification_round": 2},
        tasks_info=dict(status.tasks),
        plan_status=status,
        now=NOW,
    )
    assert "—" in _card_text(verification_card), (
        "a verification card whose snapshot carries no clock must say so; "
        f"card text: {_card_text(verification_card)!r}"
    )


#: The card's shape, as it was BEFORE the move onto ``ProgressView``.
#:
#: This is the reference the relocation is measured against: the
#: elements the card renders, the theme colour and the header title.
#: It was taken from the pre-change module — the same card built from
#: the old and the new code produced byte-identical skeletons, and
#: only the wording differed.
#:
#: 2026-12-28: the card speaks Card JSON **2.0** now, so the shape
#: carries the ``schema`` and the body's components live under
#: ``body.elements``.  The FOOTER changed with it: the ``note``
#: component does not exist in 2.0, so it is a plain-text component
#: with notation font size and a grey font colour — the docs' own
#: replacement.  Everything else is the same skeleton.
#:
#: 2026-12-29: the WHOLE card folds, so the body is ONE
#: ``collapsible_panel``.  Its header carries the status line, and the
#: status line carries the plan's RUNTIME — wording that moves on its
#: own, so the shape records the header's KEYS and not its content
#: (the same rule the footer's timestamp follows).  The sections
#: themselves are unchanged: the same components, in the same order,
#: one level down.
_EXPECTED_CARD_SHAPE = {
    "schema": "2.0",
    "config": {"wide_screen_mode": True},
    "header_template": "blue",
    "header_title": "🔄 验证中 · p1 round 2/3",
    "elements": [
        {
            "tag": "collapsible_panel",
            "expanded": False,
            "header_keys": ["icon", "icon_expanded_angle", "icon_position", "title"],
            "title_keys": ["content", "tag"],
            "border": {"color": "grey", "corner_radius": "5px"},
            "elements": [
                {"tag": "hr"},
                {"tag": "div", "text_keys": ["content", "tag"]},
                {"tag": "hr"},
                {"tag": "hr"},
                {"tag": "div", "text_keys": ["content", "tag", "text_color", "text_size"]},
            ],
        },
    ],
}


def _element_shape(element: Dict[str, Any]) -> Dict[str, Any]:
    """One component's shape — its tag and the keys of its text."""
    item: Dict[str, Any] = {"tag": element.get("tag")}
    text = element.get("text")
    if isinstance(text, dict):
        item["text_keys"] = sorted(text.keys())
    return item


def _card_shape(card: Dict[str, Any]) -> Dict[str, Any]:
    """The card's shape — everything that is NOT wording.

    The timestamp in the footer is the one part of the shape that
    moves on its own, so the footer's inner TEXT is left out while the
    components it holds are still counted.  2026-12-29: the whole-card
    panel's header carries the status line, and the status line carries
    the plan's runtime — so the header's title CONTENT is left out the
    same way, and the header's KEYS are counted instead.
    """
    elements: List[Dict[str, Any]] = []
    for element in (card.get("body") or {}).get("elements") or []:
        item: Dict[str, Any] = {"tag": element.get("tag")}
        if element.get("tag") == "collapsible_panel":
            item["expanded"] = element.get("expanded")
            header = element.get("header") or {}
            item["header_keys"] = sorted(header.keys())
            title = header.get("title")
            item["title_keys"] = (
                sorted(title.keys()) if isinstance(title, dict) else []
            )
            item["border"] = element.get("border")
            item["elements"] = [
                _element_shape(inner) for inner in element.get("elements") or []
            ]
        else:
            text = element.get("text")
            if isinstance(text, dict):
                item["text_keys"] = sorted(text.keys())
        elements.append(item)
    header = card.get("header") or {}
    title = header.get("title")
    return {
        "schema": card.get("schema"),
        "config": card.get("config"),
        "header_template": header.get("template"),
        "header_title": title.get("content") if isinstance(title, dict) else title,
        "elements": elements,
    }


def test_card_shape_is_unchanged():
    """The move is a relocation: the same card, new wording.

    The plan's test design asks for a golden sample of the card's
    shape — apart from the phase wording, the elements, the buttons,
    the links and the theme colour must be the ones the card rendered
    before.  A relocation that quietly drops a section, adds one or
    recolours the card is a DIFFERENT card, and no wording assertion
    would notice: the wording assertions all pass on a card that lost
    its "最近完成活动" section, as long as the phase text is right.
    """
    status = _status()
    progress = {
        "counts": dict(status.tasks),
        "started_at": NOW - 1830,
    }

    # No pinned clock here on purpose: the shape must not depend on
    # it, so the very same expectation holds for the module as it was
    # BEFORE the move — which is what makes it a sample of the card
    # and not of this implementation.
    card = cards.build_card(
        "p1",
        status,
        {"tasks": dict(status.tasks)},
        progress,
        None,
    )

    assert _card_shape(card) == _EXPECTED_CARD_SHAPE, (
        "the card's shape changed; the relocation must move the wording, "
        f"not the card: {_card_shape(card)!r}"
    )
