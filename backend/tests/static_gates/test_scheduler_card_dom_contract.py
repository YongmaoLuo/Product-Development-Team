"""The scheduler panel draws its plans in ONE list, and the cards say
which group they belong to.

Why this gate exists
--------------------
The panel used to be three tables — 在跑 (the running plans), 队列
(the queue) and 终态计划 (the terminal plans) — each with its own
body element, its own empty state and its own renderer.  Three bodies
meant three places a plan could be drawn and three places a plan could
be missed: a plan that was neither running nor waiting had to be found
in the third table, and the operator had to read three tables to learn
what the scheduler was doing.

The panel is now **one ordered list** (``#scheduler-plan-list``), and
the group a card belongs to is the card's own attribute:
``data-span``.  Two groups, one list, one card template.

The one-list rule is about the panel's **plans**.  The waiting panel
(``table#scheduler-waiting-table``) is a fixed part of the panel's
contract — it holds the operator's pending questions, not plans — so
it is exempt from the count, and the exemption is checked in the
other direction as well: the waiting panel must still be there.

The panel's three *states* are three different elements, not one
element with three texts: 「没有计划」 (nothing is scheduled) and
「没读到计划」 (nothing could be read) are different facts, and an
operator who reads the first one when the second one happened believes
every plan has finished.  A gate that cannot tell the two apart cannot
catch the panel showing one as the other.

Scan target
-----------
``frontend/index.html`` and ``frontend/style.css``, read as source.
These are shape gates, like the rest of ``static_gates/``: they run on
a plain Python environment with no JS toolchain, so they pin the
contract in the source rather than executing the page.
"""

from __future__ import annotations

import re
from pathlib import Path


_REPO_ROOT = Path(__file__).resolve().parents[3]
_INDEX_HTML = _REPO_ROOT / "frontend" / "index.html"
_STYLE_CSS = _REPO_ROOT / "frontend" / "style.css"

#: The one list the panel draws its plans into.
_PLAN_LIST_ID = "scheduler-plan-list"

#: The waiting panel: the table the operator's pending questions are
#: drawn in.  It is a fixed part of the panel's contract and it holds
#: **no plans** — it is therefore exempt from the one-list rule.
_WAITING_TABLE_ID = "scheduler-waiting-table"

#: The three elements of the waiting panel.  The exemption is not a
#: licence to delete it: all three must still be in the view.
_WAITING_PANEL_IDS = (
    "scheduler-waiting-table",
    "scheduler-waiting-body",
    "scheduler-waiting-empty",
)

#: The ids the three tables, their two card containers and their three
#: bodies used to carry.  They are gone: a selector that resolves to
#: nothing waits forever instead of failing.
_REMOVED_PLAN_CONTAINER_IDS = (
    "scheduler-running-list",
    "scheduler-queue-list",
    "scheduler-terminal-list",
    "scheduler-running-table",
    "scheduler-queue-table",
    "scheduler-terminal-table",
    "scheduler-running-cards",
    "scheduler-queue-cards",
)

#: The three groups, in the order the operator reads them: what runs,
#: what waits, and what needs the operator.  They are the three the
#: server sends — a plan that is over **and done** is not drawn at all.
_SPANS = ("running", "queued", "attention")

#: The attribute that carries a card's group.
_SPAN_ATTRIBUTE = "data-span"

#: The attribute that carries the groups a list holds, and the order
#: it draws them in.
_SPAN_ORDER_ATTRIBUTE = "data-span-order"

#: The class a card carries.
_CARD_CLASS = "scheduler-plan-card"

#: The panel's three states.  Each one is its own element and its own
#: class.
_STATE_IDS = (
    "scheduler-empty",
    "scheduler-error",
    "scheduler-stale-banner",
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


def _element(html: str, element_id: str) -> tuple[str, str, int]:
    """Return ``(tag, attributes, offset)`` of the element ``element_id``.

    The attributes are the whole attribute string of the opening tag, so
    that a caller can read any of them without re-parsing the tag.

    A missing id raises rather than returning the whole document, so a
    gate that cannot find what it looks for fails loudly instead of
    matching nothing and passing.
    """
    match = re.search(
        r"<([a-z]+)([^>]*\bid=\"" + re.escape(element_id) + r"\"[^>]*)>",
        html,
    )
    assert match is not None, f'id="{element_id}" not found'
    return match.group(1), match.group(2), match.start()


def _attribute(attributes: str, name: str) -> str | None:
    """Return the value of the attribute ``name``, or ``None``.

    Only the double-quoted form is recognised: the markup writes its
    attributes that way, and a gate that accepts both would accept a
    spelling the page never uses.
    """
    match = re.search(r"\b" + re.escape(name) + r"\s*=\s*\"([^\"]*)\"", attributes)
    return match.group(1) if match else None


def _classes(attributes: str) -> list[str]:
    """Return the class names the attribute string carries."""
    value = _attribute(attributes, "class")
    return value.split() if value else []


def _element_extent(html: str, element_id: str) -> tuple[int, int]:
    """Return the ``(start, end)`` of the element ``element_id``.

    The element ends at the first close of its *own* tag after its
    opening tag: the scheduler view nests no table inside the waiting
    panel's table, so the first close is the right one.

    A missing id raises rather than returning the whole document, so a
    gate that cannot find what it looks for fails loudly instead of
    matching nothing and passing.
    """
    match = re.search(
        r"<([a-z]+)([^>]*\bid=\"" + re.escape(element_id) + r"\"[^>]*)>",
        html,
    )
    assert match is not None, f'id="{element_id}" not found'
    tag = match.group(1)
    end = html.find(f"</{tag}>", match.end())
    assert end != -1, f'id="{element_id}" is never closed'
    return match.start(), end + len(tag) + 3


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_single_ordered_list_container() -> None:
    """The panel must draw its plans into exactly one list.

    Three tables meant three renderers and three bodies; one list means
    one place a plan is drawn and one place a plan can be missed.  The
    list is an ordered list (``<ul>``), because the order of the cards
    is the order the operator reads them in.

    The **waiting panel** is not one of that lists: it holds the
    operator's pending questions and no plan at all, and it is a fixed
    part of the panel's contract.  So it is taken out before the count
    — and the exemption is checked in the other direction too, because
    an exemption that quietly became a deletion would leave the
    operator without the questions they are waiting on.

    The rule is not weakened by the exemption: one list of plans more
    than the plan list still fails.

    The three old table ids are gone with the tables: a selector that
    resolves to nothing waits forever instead of failing, so an id that
    stays behind is a promise the markup no longer keeps.
    """
    html = _source(_INDEX_HTML)
    view = _section_html(html, "scheduler-view")

    tag, attributes, _ = _element(view, _PLAN_LIST_ID)
    assert tag == "ul", (
        f"#{_PLAN_LIST_ID} is a <{tag}>, not a <ul>. The panel draws an "
        "ordered list of cards: the order of the cards is the order the "
        "operator reads them in."
    )
    assert _CARD_CLASS not in _classes(attributes), (
        f"#{_PLAN_LIST_ID} carries the card class itself. The list is the "
        "container the cards go into; the card is what goes in."
    )

    # The waiting panel is cut out before the count: it is a fixed part
    # of the panel's contract and it draws no plan.
    wait_start, wait_end = _element_extent(view, _WAITING_TABLE_ID)
    plan_area = view[:wait_start] + view[wait_end:]

    lists = re.findall(r"<(ul|ol|tbody)\b", plan_area)
    assert lists == ["ul"], (
        "the scheduler view must hold exactly one list of plans — the "
        f"plan list — and nothing else; found {lists}. Every list of "
        "plans in the panel is a second place a plan can be drawn."
    )

    # And the exemption is not a licence to delete the waiting panel.
    for element_id in _WAITING_PANEL_IDS:
        assert f'id="{element_id}"' in view, (
            f"the scheduler view no longer carries {element_id!r}. The "
            "waiting panel holds the questions the operator is waiting "
            "on; it is exempt from the one-list rule, not optional."
        )

    for element_id in _REMOVED_PLAN_CONTAINER_IDS:
        assert f'id="{element_id}"' not in html, (
            f"index.html still carries the id {element_id!r}. The three "
            "tables and their two card containers are gone; the ids go "
            "with them."
        )


def test_three_state_containers_distinct() -> None:
    """The panel's three states must be three different elements.

    「没有计划」 and 「没读到计划」 are different facts.  An operator who
    reads the first one when the second one happened believes every plan
    has finished — the quietest and the most expensive failure the panel
    can have.  One element with three texts cannot keep them apart: the
    script can only show one of them at a time.

    So the three states are three elements, and each one carries a class
    of its own: two states that shared their class would be one state
    wearing two names.
    """
    view = _section_html(_source(_INDEX_HTML), "scheduler-view")

    states: list[tuple[str, set[str], int]] = []
    for state_id in _STATE_IDS:
        _, attributes, offset = _element(view, state_id)
        classes = set(_classes(attributes))
        assert classes, (
            f"#{state_id} carries no class at all. The three states are "
            "told apart by their own class, not by their text."
        )
        states.append((state_id, classes, offset))

    offsets = [offset for _, _, offset in states]
    assert len(set(offsets)) == len(_STATE_IDS), (
        "the panel's three states are not three different elements; a "
        "state that shares an element with another state cannot be shown "
        "without the other one."
    )

    for index, (state_id, classes, _) in enumerate(states):
        others: set[str] = set()
        for other_index, (_, other_classes, _) in enumerate(states):
            if other_index != index:
                others |= other_classes
        own = classes - others
        assert own, (
            f"#{state_id} shares every class it carries with another "
            "state container. The three states have to be told apart by "
            "a class of their own."
        )


def test_span_grouping_present() -> None:
    """The group a card belongs to must be the card's own attribute.

    The list holds every plan the scheduler knows about, and the group
    it belongs to — running or queued — is said by the card itself
    (``data-span``).  A group that is a second container instead is the
    three tables all over again.

    The list says which groups it holds and in what order, and the
    stylesheet tells the groups apart through that very attribute: a
    card that does not say which group it belongs to is a card the
    panel cannot draw.
    """
    view = _section_html(_source(_INDEX_HTML), "scheduler-view")
    css = _source(_STYLE_CSS)

    _, attributes, _ = _element(view, _PLAN_LIST_ID)
    order = _attribute(attributes, _SPAN_ORDER_ATTRIBUTE)
    assert order is not None, (
        f"#{_PLAN_LIST_ID} does not say which groups it holds. The list "
        f"must carry {_SPAN_ORDER_ATTRIBUTE!r}, so that the groups it "
        "draws are the server's groups and not the panel's guess."
    )
    assert tuple(order.split()) == _SPANS, (
        f"#{_PLAN_LIST_ID} holds the groups {tuple(order.split())}, not "
        f"{_SPANS}. The panel draws what runs, then what waits — and "
        "nothing else, because the server sends nothing else."
    )

    for span in _SPANS:
        selector = f'[{_SPAN_ATTRIBUTE}="{span}"]'
        assert selector in css, (
            f"style.css has no rule that selects {selector}. The groups "
            "are told apart by the card's own attribute, and the "
            "stylesheet is what tells them apart."
        )
        assert f".{_CARD_CLASS}" in css, (
            f"style.css has no rule for .{_CARD_CLASS}. A card that is "
            "not styled is not a card."
        )
