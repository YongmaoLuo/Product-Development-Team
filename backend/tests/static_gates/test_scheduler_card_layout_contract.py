"""The scheduler panel's layout is a contract: the one plan list comes
first, the finishing block follows it, and the waiting block follows
that.

Why this gate exists
--------------------
The scheduler view used to draw two tables — one for the running plans
and one for the queue — and each block was a triple: a heading, an
empty state and the table itself.  A table cannot be folded, so each
block now draws its plans as **cards**, and the panel has **one** list:
``#scheduler-plan-list``.  Every plan the scheduler knows about is a
card in it, and the card says which group it belongs to — running,
queued or terminal — through its own ``data-span`` attribute.

A card layout breaks in ways a browser never shows: the list can end
up below the block that belongs to the plans being finished, a block's
heading can end up over the wrong cards, and a block can end up
outside the view it belongs to.  All three are invisible on the page
and loud in a source scan, so the contract is pinned here rather than
at runtime.

The rule
--------
* ``frontend/index.html``: the scheduler view draws the plan list
  first, then the finishing block — heading, empty state, cards — and
  then the waiting block — heading, empty state, table.  The two
  blocks are whole, and nothing is wedged between them.
* The panel's headings are the ones it has: 框架修复, 待你审核, 收尾 and
  等待中, in that order.  The 框架修复 heading wears the subtitle class
  beside its own, so the scan counts it as one of the panel's headings;
  the review queue's heading wears a class of its own as well, and that
  is what keeps it out of the panel's blocks.
* The plan list is a ``<ul>`` — the cards are its items — and the
  finishing block's card container carries the ``scheduler-plan-cards``
  class, so the stylesheet has something to hang the card layout on.
* The old containers are **gone**: the two tables, their list
  containers and their two card containers.  The ids the panel is read
  through now are all there.

Scan target
-----------
``frontend/index.html``, read as source.  This is a shape gate, like
the rest of ``static_gates/``: it runs on a plain Python environment
with no JS toolchain, so it pins the contract in the source rather
than executing the page.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest


_REPO_ROOT = Path(__file__).resolve().parents[3]
_INDEX_HTML = _REPO_ROOT / "frontend" / "index.html"

#: The panel's one list: every plan the scheduler knows about is a card
#: in it, and the card says which group it belongs to.
_PLAN_LIST_ID = "scheduler-plan-list"

#: The finishing block: its heading, its empty state and its cards.
#: A plan that is being finished holds no slot and waits for no
#: capacity, so the block is the only place the operator sees that a
#: plan reached the finishing stage at all.
_FINISHING_SUBTITLE = "收尾"
_FINISHING_EMPTY_ID = "scheduler-finishing-empty"
_FINISHING_CARDS_ID = "scheduler-finishing-cards"

#: The waiting block: its heading, its empty state and its table.
_WAITING_SUBTITLE = "等待中"
_WAITING_EMPTY_ID = "scheduler-waiting-empty"
_WAITING_TABLE_ID = "scheduler-waiting-table"

#: The class the card containers carry.
_CARDS_CLASS = "scheduler-plan-cards"

#: The framework-fix block's heading.  The panel draws that block above
#: the review queue, and its heading wears the subtitle class beside
#: its own — so the panel's scan counts it as one of the headings the
#: panel draws, and the gate has to expect it there.
_FRAMEWORK_FIX_SUBTITLE = "框架修复"

#: The headings the scheduler view draws, in the order the panel is
#: expected to draw them.
_EXPECTED_SUBTITLES = ("框架修复", "待你审核", "收尾", "等待中")

#: The class every block heading of the panel carries.
_SUBTITLE_CLASS = "scheduler-subtitle"

#: The class the review queue's own heading wears.  It carries the
#: subtitle class beside it, but the review queue is not one of the
#: panel's blocks: it says what is waiting for the operator's answer,
#: not what the scheduler is doing.
_REVIEW_HEADING_CLASS = "scheduler-review-heading"

#: The ids the old two-table panel used.  They are gone: the panel has
#: one list now, and a card that is drawn as a table row cannot be
#: folded.  Their absence is pinned, because an id that is still in
#: the markup is an id a reader waits for a card that is never drawn.
_REMOVED_CONTAINER_IDS = (
    "scheduler-running-list",
    "scheduler-queue-list",
    "scheduler-terminal-list",
    "scheduler-running-table",
    "scheduler-queue-table",
    "scheduler-terminal-table",
    "scheduler-running-cards",
    "scheduler-queue-cards",
)

#: The ids the panel is read through now: its one list, and the three
#: the waiting panel is made of.  The end-to-end cases and the other
#: gates select on them, and a selector that resolves to nothing waits
#: for ever instead of failing.
_PRESENT_CONTAINER_IDS = (
    "scheduler-plan-list",
    "scheduler-waiting-empty",
    "scheduler-waiting-table",
    "scheduler-waiting-body",
)

#: A heading of the scheduler view, with the classes it wears.
_HEADING_RE = re.compile(
    r"<h3[^>]*\bclass=\"([^\"]*)\"[^>]*>(.*?)</h3>", re.DOTALL
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _source(path: Path) -> str:
    """Return the text of ``path`` as UTF-8.

    ``errors="replace"`` keeps a stray byte from turning a shape gate
    into an unhandled ``UnicodeDecodeError`` — a gate that dies on a
    malformed byte reports nothing useful about the contract it was
    written to protect.
    """
    return path.read_text(encoding="utf-8", errors="replace")


def _section_html(html: str, section_id: str) -> str:
    """Return the HTML of the ``<section id=section_id>`` element.

    The element ends at the first ``</section>`` after its opening tag:
    the scheduler view holds no nested ``<section>``, so the first close
    is the right one, and a wrong id raises rather than returning the
    whole document.
    """
    match = re.search(
        r"<section[^>]*\bid=\"" + re.escape(section_id) + r"\"[^>]*>", html
    )
    assert match is not None, f'<section id="{section_id}"> not found'
    end = html.find("</section>", match.end())
    assert end != -1, f'<section id="{section_id}"> is never closed'
    return html[match.start() : end]


def _headings(view: str) -> list[tuple[str, str, int]]:
    """Return ``(classes, text, offset)`` for every ``<h3>`` in ``view``."""
    return [
        (match.group(1), match.group(2).strip(), match.start())
        for match in _HEADING_RE.finditer(view)
    ]


def _subtitle_headings(view: str) -> list[tuple[str, int]]:
    """Return ``(text, offset)`` for every heading that is a subtitle.

    The class is looked for **as a class**, not as a piece of the
    attribute: ``scheduler-finishing-subtitle`` is a different class
    from ``scheduler-subtitle``, and a heading that carries the latter
    carries it whatever else it wears beside it.
    """
    return [
        (text, offset)
        for classes, text, offset in _headings(view)
        if _SUBTITLE_CLASS in classes.split()
    ]


def _block_headings(view: str) -> list[tuple[str, int]]:
    """Return ``(text, offset)`` for every *block* heading of the panel.

    The review queue's heading is not one of them: it says what is
    waiting for the operator's answer, and it wears its own class so
    that the panel's scan does not count it as a block of the panel's
    plans.
    """
    return [
        (text, offset)
        for classes, text, offset in _headings(view)
        if _SUBTITLE_CLASS in classes.split()
        and _REVIEW_HEADING_CLASS not in classes.split()
    ]


def _subtitle_offset(view: str, heading: str) -> int:
    """Return the offset of the block heading ``heading`` in ``view``.

    Raises :class:`AssertionError` when the heading is absent or appears
    more than once, so a gate that cannot find what it looks for fails
    loudly instead of matching nothing and passing.
    """
    offsets = [
        offset for title, offset in _block_headings(view) if title == heading
    ]
    assert len(offsets) == 1, (
        f"the scheduler view must carry exactly one 「{heading}」 block, "
        f"found {len(offsets)}"
    )
    return offsets[0]


def _offset_of(view: str, element_id: str) -> int:
    """Return the offset of the element ``element_id`` in ``view``.

    Raises :class:`AssertionError` when the element is absent, so a
    container that was renamed or dropped fails loudly instead of
    matching nothing and passing.
    """
    offset = view.find(f'id="{element_id}"')
    assert offset != -1, f'no element carries the id "{element_id}"'
    return offset


def _tag_of(html: str, element_id: str) -> str:
    """Return the opening tag of the element ``element_id``.

    Raises :class:`AssertionError` when no element carries the id.
    """
    match = re.search(
        r"<[a-zA-Z][^>]*\bid=\"" + re.escape(element_id) + r"\"[^>]*>", html
    )
    assert match is not None, f'no element carries the id "{element_id}"'
    return match.group(0)


# ---------------------------------------------------------------------------
# The rules
# ---------------------------------------------------------------------------


def check_cards_container_order(view: str) -> None:
    """The plan list comes first, then the finishing block, then the waiting one.

    The panel answers "what is the scheduler doing" before "what is
    being finished" and "what is being waited on", and the plan list is
    the first of the three: it holds every plan the scheduler knows
    about, and the card says which group it belongs to.  The blocks
    below it are the ones that hold no plan of their own — a plan that
    is being finished is in no queue and in no running line, and an
    entry the operator is waiting on is not a plan at all.

    Each block is a whole: heading, empty state, and the thing itself.
    A heading above cards that live further down is not a moved block,
    it is a mismatched pair.

    Nothing may be wedged between the two blocks either: a third block
    in the middle would put the answer out of reach.
    """
    plan_list_at = _offset_of(view, _PLAN_LIST_ID)

    finishing_at = _subtitle_offset(view, _FINISHING_SUBTITLE)
    finishing_empty_at = _offset_of(view, _FINISHING_EMPTY_ID)
    finishing_cards_at = _offset_of(view, _FINISHING_CARDS_ID)

    waiting_at = _subtitle_offset(view, _WAITING_SUBTITLE)
    waiting_empty_at = _offset_of(view, _WAITING_EMPTY_ID)
    waiting_table_at = _offset_of(view, _WAITING_TABLE_ID)

    assert plan_list_at < finishing_at, (
        f"the scheduler view draws the 「{_FINISHING_SUBTITLE}」 block "
        f"above the {_PLAN_LIST_ID!r} list. The list is what the operator "
        "opened the panel to see; the blocks below it hold nothing of "
        "their own."
    )

    assert finishing_at < finishing_empty_at < finishing_cards_at, (
        f"the 「{_FINISHING_SUBTITLE}」 block is not whole: its heading, "
        "its empty state and its cards must all stay together."
    )

    assert finishing_cards_at < waiting_at, (
        f"the scheduler view draws the 「{_WAITING_SUBTITLE}」 block "
        f"above the {_FINISHING_CARDS_ID!r} container. What is being "
        "finished comes before what is being waited on."
    )

    assert waiting_at < waiting_empty_at < waiting_table_at, (
        f"the 「{_WAITING_SUBTITLE}」 block is not whole: its heading, "
        "its empty state and its table must all stay together."
    )

    between = [
        title
        for title, offset in _block_headings(view)
        if finishing_at < offset < waiting_at
    ]
    assert not between, (
        f"the scheduler view has another block between 「{_FINISHING_SUBTITLE}」 "
        f"and 「{_WAITING_SUBTITLE}」: {between}. Nothing may be wedged "
        "between the two."
    )


def check_subtitles_unchanged(view: str) -> None:
    """The panel's headings must be 框架修复, 待你审核, 收尾 and 等待中, in that order.

    The card is a change of surface, not a change of the panel's
    reading order: the operator still reads the framework-fix block,
    then the review queue, then the plans, then what is being
    finished, then what is being waited on.  A heading that changed,
    or one that appeared out of order, would change what the panel
    says — and the fold would have taken a meaning with it.
    """
    titles = [title for title, _ in _subtitle_headings(view)]
    assert titles == list(_EXPECTED_SUBTITLES), (
        "the scheduler view must draw exactly the 框架修复, 待你审核, "
        f"收尾 and 等待中 headings, in that order; found {titles}."
    )


def check_card_containers(html: str) -> None:
    """The plan list is a ``<ul>``, and the finishing cards carry the card class.

    Without a container the renderer has nowhere to draw a plan: it
    would fall back to writing rows into a table, and the panel could
    never show a plan as a card that opens on demand.  The list is a
    ``<ul>`` because the cards are its items — the browser then draws
    the panel's one list as a list rather than as a run of blocks.

    Without the class the stylesheet has nothing to hang the card
    layout on.
    """
    plan_list = _tag_of(html, _PLAN_LIST_ID)
    assert plan_list.startswith("<ul"), (
        f"#{_PLAN_LIST_ID} is not a <ul>: {plan_list!r}. The panel's one "
        "list holds the cards as its items, so it has to be a list."
    )

    finishing = _tag_of(html, _FINISHING_CARDS_ID)
    assert _CARDS_CLASS in finishing, (
        f"the {_FINISHING_CARDS_ID!r} container does not carry the "
        f".{_CARDS_CLASS} class; without it the stylesheet has nothing "
        "to hang the card layout on."
    )


def check_list_containers(html: str) -> None:
    """The old containers must be gone, and the new ids must be there.

    The panel has one list now.  The old tables and their card
    containers went with it: a card that is drawn as a table row cannot
    be folded, and a second container for the same plans is a second
    place the operator looks for them.

    Their absence is pinned, because an id that is still in the markup
    is an id a reader waits for a card that is never drawn — and a
    reader that waits for ever does not fail.

    The ids the panel is read through now are pinned in the other
    direction: the end-to-end cases and the other gates select on them,
    and a selector that resolves to nothing waits for ever instead of
    failing.
    """
    for removed_id in _REMOVED_CONTAINER_IDS:
        assert f'id="{removed_id}"' not in html, (
            f"index.html still carries #{removed_id}. The panel has one "
            "list now, and a card that is drawn as a table row cannot be "
            "folded — the old containers go with the tables."
        )

    for present_id in _PRESENT_CONTAINER_IDS:
        assert f'id="{present_id}"' in html, (
            f"index.html has no #{present_id}. The panel is read through "
            "it, and a selector that resolves to nothing waits for ever "
            "instead of failing."
        )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_cards_container_order() -> None:
    """The plan list comes first, then the finishing block, then the waiting one.

    Each block is a whole — heading, empty state, and the thing itself
    — and nothing may be wedged between the two blocks.
    """
    view = _section_html(_source(_INDEX_HTML), "scheduler-view")

    check_cards_container_order(view)


def test_subtitles_unchanged() -> None:
    """The panel's headings must be 框架修复, 待你审核, 收尾 and 等待中, in that order.

    The card is a change of surface, not of the panel's reading order.
    """
    view = _section_html(_source(_INDEX_HTML), "scheduler-view")

    check_subtitles_unchanged(view)


def test_card_containers_carry_the_cards_class() -> None:
    """The plan list must be a ``<ul>``, and the finishing cards must carry the class.

    A container is where the renderer draws a plan; the class is what
    the stylesheet hangs the card layout on.  Either one missing means
    the panel falls back to the table it was meant to leave behind.
    """
    html = _source(_INDEX_HTML)

    check_card_containers(html)


def test_list_containers_are_kept() -> None:
    """The old containers must be gone, and the ids the panel is read through must be there.

    The cards are the rendering surface now; the ids the end-to-end
    cases and the other gates read the panel through are the ones the
    panel has today.
    """
    html = _source(_INDEX_HTML)

    check_list_containers(html)


def test_the_gate_has_teeth() -> None:
    """Negative control: a panel whose blocks are in the wrong order must fail.

    The fixture is the panel with the finishing block's cards and the
    waiting block's table swapped — the finishing block's cards land
    where the waiting table was, and the table where the cards were.
    Every id is still there, so a gate that only looked for the
    containers would accept it.  The gate has to notice the order.
    """
    view = _section_html(_source(_INDEX_HTML), "scheduler-view")

    swapped = view.replace(
        f'id="{_FINISHING_CARDS_ID}"', 'id="__swapped__"', 1
    )
    swapped = swapped.replace(
        f'id="{_WAITING_TABLE_ID}"', f'id="{_FINISHING_CARDS_ID}"', 1
    )
    swapped = swapped.replace('id="__swapped__"', f'id="{_WAITING_TABLE_ID}"', 1)
    assert swapped != view, (
        "the fixture no longer swaps the finishing cards and the waiting "
        "table, so the negative control would prove nothing."
    )

    with pytest.raises(AssertionError):
        check_cards_container_order(swapped)


def test_the_subtitle_gate_has_teeth() -> None:
    """Negative control: a renamed block heading must fail.

    The fixture is the panel with the 收尾 heading renamed.  The
    containers are all still where they were, so a gate that only
    looked at the containers would accept it — the heading is what
    says which block a card belongs to.
    """
    view = _section_html(_source(_INDEX_HTML), "scheduler-view")

    renamed = view.replace(f">{_FINISHING_SUBTITLE}<", ">正在收尾<", 1)
    assert renamed != view, (
        "the fixture no longer renames the 收尾 heading, so the negative "
        "control would prove nothing."
    )

    with pytest.raises(AssertionError):
        check_subtitles_unchanged(renamed)


def test_the_framework_fix_heading_is_pinned() -> None:
    """Negative control: renaming the 框架修复 heading must fail the gate.

    The framework-fix block is the scheduler view's own block: its
    heading wears the subtitle class beside its own, so the panel's
    scan counts it as one of the headings the panel draws, and it comes
    first — the block sits above the review queue.

    The panel as it is drawn has to pass the gate: the heading is part
    of the contract, not an accident the gate tolerates.  The fixture
    is the panel with that heading renamed — the other three headings
    are all still there, in the order they were in, so only the pin on
    框架修复 makes the gate notice.
    """
    view = _section_html(_source(_INDEX_HTML), "scheduler-view")

    assert _EXPECTED_SUBTITLES[0] == _FRAMEWORK_FIX_SUBTITLE, (
        "the expected headings no longer start with the framework-fix "
        "heading, so the constant and the expected set have drifted "
        "apart."
    )

    check_subtitles_unchanged(view)

    renamed = view.replace(f">{_FRAMEWORK_FIX_SUBTITLE}<", ">框架修补<", 1)
    assert renamed != view, (
        "the fixture no longer renames the 框架修复 heading, so the "
        "negative control would prove nothing."
    )
    assert f">{_FRAMEWORK_FIX_SUBTITLE}<" not in renamed, (
        "the fixture still carries the 框架修复 heading, so the negative "
        "control would prove nothing."
    )

    with pytest.raises(AssertionError) as excinfo:
        check_subtitles_unchanged(renamed)

    message = str(excinfo.value)
    for heading in _EXPECTED_SUBTITLES:
        assert heading in message, (
            f"the gate's failure message does not name the {heading!r} "
            "heading, so it does not tell the reader what it expected."
        )
