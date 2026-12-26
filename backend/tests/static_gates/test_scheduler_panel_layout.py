"""The scheduler panel draws one list, and the groups inside it come
in the order the operator reads them.

Why this gate exists
--------------------
The scheduler view used to stack three blocks: 队列 (the queue), 在跑
(the running plans), and 「可操作的计划」 (the plans an operator can act
on).  That third block was built from ``GET /api/plans`` filtered by
phase, which makes it a *superset* of the two blocks above it: every
plan the operator could act on was already named in the queue or in the
running list.  It cost a second request, a second phase filter and a
third copy of the same plan ids, and it sat at the bottom — so the
operator had to scroll past the answer to find the plans.

The order was backwards as well.  The queue was drawn *above* the
running plans, although the question an operator opens the panel with
is "what is running right now, and what is it doing".  The panel read
capacity → 在跑 → 队列, and — since 2026-10-31 — a third block,
终态计划, below the queue.  That one is a *different* block: it holds
the plans that failed, which are in neither the queue nor the running
list, and whose two buttons (「启动」 / 「重跑验证」) have nowhere else
to live.

The panel is now **one list** (2026-11-16): ``#scheduler-plan-list``
holds every plan, and the group a plan belongs to — running or queued —
is the card's own ``data-span`` attribute.  There is no third group: a
plan that is over and done is not drawn in a group of its own, it is
simply not drawn, and that is the server's answer
(``backend/plan_visibility.py``, ``scheduler_span``).  The one group
that was added afterwards — ``finished``, for the plans that finished
successfully and recently — is a group the server **does** send, so it
is named here like the others.

These are properties of the *markup*, invisible in a browser and loud
in a source scan, so they are pinned here rather than at runtime.

The rule
--------
* ``frontend/index.html``: the panel draws its three **states** — a
  failed refresh, a failed read, an empty list — and then its **one
  list of cards**, and the list holds the groups in the order the
  operator reads them: 在跑 (running), 队列 (queued).  Those two, and
  no third.
* The 「可操作的计划」 block is gone — its heading and its three element
  ids.
* The three tables are gone: their bodies, their tables and their two
  card containers go with them, and the one list is what is left.
* ``frontend/app.js``: no call to the deleted renderer or loader is
  left, and no selector points at a deleted element id.

The last one is the failure this gate is really about: a block removed
from the markup but still called from the script leaves
``$("#scheduler-plans-list")`` returning ``null``, and the panel
throws — so the blocks that are still wanted go blank too.

What was rewritten, and what was not
------------------------------------
The three-block order this gate used to pin is gone with the three
blocks, so the two cases that pinned it were **rewritten** rather than
dropped: the case that said 「在跑 comes before 队列」 now says the
*groups* come in that order inside the one list, and the case that said
the 终态计划 block is whole and third now says there is **no third
group** — the list holds the server's two, and nothing else.  The cases
that pin something the panel still has — the deleted 「可操作的计划」
block, the dangling script calls, the queue's 提升 fact — are
untouched.

Scan target
-----------
``frontend/index.html`` and ``frontend/app.js``, read as source.  These
are shape gates, like the rest of ``static_gates/``: they run on a
plain Python environment with no JS toolchain, so they pin the
contract in the source rather than executing the page.
"""

from __future__ import annotations

import re
from pathlib import Path


_REPO_ROOT = Path(__file__).resolve().parents[3]
_INDEX_HTML = _REPO_ROOT / "frontend" / "index.html"
_APP_JS = _REPO_ROOT / "frontend" / "app.js"

#: The one list the panel draws its plans into.
_PLAN_LIST_ID = "scheduler-plan-list"

#: The waiting panel: the table the operator's pending questions are
#: drawn in.  It is a fixed part of the panel's contract and it holds
#: **no plans**, so it is exempt from the "no list after the plan list"
#: rule.
_WAITING_TABLE_ID = "scheduler-waiting-table"

#: The attribute that carries the groups a list holds, and the order it
#: draws them in.
_SPAN_ORDER_ATTRIBUTE = "data-span-order"

#: The groups, in the order the operator reads them: what runs, what
#: waits, what needs the operator, and what has just finished.  They
#: are the groups the server sends.
_SPANS = ("running", "queued", "attention", "finished")

#: The panel's three states, each its own element: a refresh that
#: failed, a read that failed, and a list with nothing in it.
_STATE_IDS = (
    "scheduler-stale-banner",
    "scheduler-error",
    "scheduler-empty",
)

#: The ids of the deleted 「可操作的计划」 block.  All of them must be
#: gone from the markup, and none of them may be named by the script.
_REMOVED_ELEMENT_IDS = (
    "scheduler-plans-list",
    "scheduler-plans-table",
    "scheduler-plans-empty",
)

#: The words of the deleted block.  The heading is what the operator
#: read; the empty-state text is the only other place the same idea
#: was written down.
_REMOVED_WORDS = ("可操作的计划", "没有可操作的计划")

#: One fact of a card: the object that carries the name it is known by
#: and the label it is drawn under.  A fact holds no object of its own,
#: so it can be matched without counting braces.
_FACT_RE = re.compile(r"\{[^{}]*?name:\s*\"(?P<name>[^\"]+)\"[^{}]*?\}", re.DOTALL)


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


def _element_span(html: str, element_id: str) -> tuple[str, int, int]:
    """Return ``(tag name, start, end)`` of the element ``element_id``.

    The element ends at the first close of its *own* tag after its
    opening tag: the scheduler panel nests no element of the same kind
    inside the ones this gate looks at, so the first close is the right
    one.  The tag is derived from the element rather than assumed, so
    that a piece that changed its kind is reported as what it is now.

    A missing id raises rather than returning the whole document, so a
    gate that cannot find what it looks for fails loudly instead of
    matching nothing and passing.
    """
    match = re.search(
        r"<([a-z]+)[^>]*\bid=\"" + re.escape(element_id) + r"\"", html
    )
    assert match is not None, f'id="{element_id}" not found'
    tag = match.group(1)
    end = html.find(f"</{tag}>", match.end())
    assert end != -1, f'id="{element_id}" is never closed'
    return tag, match.start(), end + len(tag) + 3


def _attribute(attributes: str, name: str) -> str | None:
    """Return the value of the attribute ``name``, or ``None``."""
    match = re.search(r"\b" + re.escape(name) + r"\s*=\s*\"([^\"]*)\"", attributes)
    return match.group(1) if match else None


def _span_groups(view: str) -> tuple[str, ...]:
    """Return the groups the panel's one list holds, in the order it
    draws them.

    The order is the list's own declaration — the group a card belongs
    to is the card's ``data-span`` attribute, and the list says which
    groups it holds and in what order.
    """
    match = re.search(
        r"<(ul|ol)[^>]*\bid=\"" + re.escape(_PLAN_LIST_ID) + r"\"([^>]*)>",
        view,
    )
    assert match is not None, f'id="{_PLAN_LIST_ID}" not found'
    order = _attribute(match.group(2), _SPAN_ORDER_ATTRIBUTE)
    assert order is not None, (
        f'#{_PLAN_LIST_ID} does not carry {_SPAN_ORDER_ATTRIBUTE!r}. The '
        "list has to say which groups it holds and in what order."
    )
    return tuple(order.split())


def _function_body(source: str, name: str) -> str:
    """Return the body text of the top-level ``function name(...)``.

    The body ends at the first line that is exactly ``}`` — the file's
    top-level functions close at column zero, so that line ends the
    function no matter what the body contains.

    Raises :class:`AssertionError` when the declaration is absent, so a
    rename that nobody updates the gate with fails loudly instead of
    matching nothing and passing.
    """
    pattern = re.compile(
        r"^(?:async\s+)?function\s+" + re.escape(name) + r"\s*\([^)]*\)",
        re.MULTILINE,
    )
    match = pattern.search(source)
    assert match is not None, f"function {name}() not found in the source"
    lines = source[match.end() :].splitlines()
    collected: list[str] = []
    for line in lines:
        if line.rstrip() == "}":
            return "\n".join(collected)
        collected.append(line)
    raise AssertionError(f"unterminated function {name}()")


def _fact(body: str, name: str) -> str | None:
    """Return the fact of *body* that is known by *name*.

    A fact is the object a renderer hands to the card: it carries the
    name it is known by, the label it is drawn under and the value it
    shows.  It holds no object of its own, so it is matched without
    counting braces.

    Returns ``None`` when the body carries no such fact, so the caller
    can fail with a message about the fact rather than about a regex.
    """
    for match in _FACT_RE.finditer(body):
        if match.group("name") == name:
            return match.group(0)
    return None


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_panel_layout_rewritten_not_deleted() -> None:
    """The panel's layout is its states first, then its one list.

    This case replaces the old two-block order case — 「在跑 above
    队列」 — with the order the panel has now.  The panel says what
    state it is in first (a refresh that failed, a read that failed, an
    empty list), and draws its plans after that, in the one list.

    The old case was rewritten, not dropped: what it protected — the
    operator reads the answer before the leftovers — is now the group's
    order inside the list, which the next case pins.

    The waiting panel is cut out before the "no list after the plan
    list" check: it draws the operator's pending questions and no plan,
    and it is a fixed part of the panel's contract.  The rule is not
    weakened by the exemption — one list of plans more than the plan
    list still fails.
    """
    view = _section_html(_source(_INDEX_HTML), "scheduler-view")

    state_offsets = []
    for state_id in _STATE_IDS:
        _, start, end = _element_span(view, state_id)
        state_offsets.append((state_id, start, end))

    ordered = [state_id for state_id, _, _ in sorted(state_offsets, key=lambda s: s[1])]
    assert ordered == list(_STATE_IDS), (
        "the panel's states must be drawn in the order "
        f"{list(_STATE_IDS)} — the failed refresh first, then the failed "
        f"read, then the empty list; found {ordered}."
    )

    _, list_at, list_end = _element_span(view, _PLAN_LIST_ID)
    last_state_end = max(end for _, _, end in state_offsets)
    assert last_state_end < list_at, (
        "the panel draws its plans before it says which state it is in. "
        "A state the operator reads after the plans is a state the "
        "operator reads too late."
    )

    # The waiting panel is not a list of plans: it is cut out before
    # the trailing scan.
    _, wait_at, wait_end = _element_span(view, _WAITING_TABLE_ID)
    assert wait_at >= list_end, (
        f"the waiting panel (#{_WAITING_TABLE_ID}) is drawn before the plan "
        "list. The panel's plan area ends with the one list of cards."
    )
    trailing = view[list_end:wait_at] + view[wait_end:]

    assert not re.search(r"<(ul|ol|tbody)\b", trailing), (
        "the panel draws another list of plans after the plan list. The "
        "panel's plan area ends with the one list of cards."
    )


def test_running_cards_before_queue_cards() -> None:
    """The running group must be drawn before the queued group.

    The panel answers "what is running right now" before "what is
    waiting" — the queue is the remainder, and it used to sit above the
    answer.  The two blocks are one list now, so the order the blocks
    had is the order the groups have inside it.

    Nothing may be wedged between the two groups either: a group in the
    middle would put the answer back out of reach.
    """
    view = _section_html(_source(_INDEX_HTML), "scheduler-view")
    groups = _span_groups(view)

    assert groups == _SPANS, (
        f"the plan list must hold the groups {_SPANS}; found {groups}. "
        "The panel draws what runs, then what waits — and nothing else, "
        "because the server sends nothing else."
    )

    running_at = groups.index("running")
    queue_at = groups.index("queued")
    assert running_at < queue_at, (
        "the scheduler panel draws 队列 above 在跑. The operator opens the "
        "panel to see what is running; the queue is what is left over."
    )

    between = [
        group
        for group in groups
        if running_at < groups.index(group) < queue_at
    ]
    assert not between, (
        f"the scheduler panel has another group between 在跑 and 队列: "
        f"{between}. Nothing may be wedged between the two."
    )


def test_plans_block_is_gone() -> None:
    """The 「可操作的计划」 block must no longer exist in the markup.

    It was a superset of the two blocks that remain: it listed every
    plan of every actionable phase, while the queue lists the waiting
    ones and the running list the ones holding a slot.  Every plan it
    showed was already shown twice, and the operator had to scroll to
    the bottom of the panel to see it.
    """
    html = _source(_INDEX_HTML)

    for word in _REMOVED_WORDS:
        assert word not in html, (
            f"index.html still carries {word!r}. The 「可操作的计划」 block "
            "is a superset of the queue and the running list, and it is "
            "gone."
        )

    for element_id in _REMOVED_ELEMENT_IDS:
        assert element_id not in html, (
            f"index.html still carries the id {element_id!r}. The block it "
            "belongs to is gone; the element goes with it."
        )


def test_app_js_has_no_dangling_plans_call() -> None:
    """The script must not call what the markup no longer has.

    ``$("#scheduler-plans-list")`` returns ``null`` when the element is
    gone, and the renderer throws on the next line — so the panel that
    is still wanted goes blank with it.  The load of ``/api/plans`` is
    a second cost for a block that no longer exists: one request fewer
    on every open of the scheduler view.
    """
    source = _source(_APP_JS)

    for name in ("loadSchedulerPlans", "renderSchedulerPlans"):
        assert name not in source, (
            f"app.js still names {name}(). The 「可操作的计划」 block is "
            "gone; the call that fed it has to go with it."
        )

    for element_id in _REMOVED_ELEMENT_IDS:
        assert element_id not in source, (
            f"app.js still selects #{element_id}. The element is gone, so "
            "the selector resolves to null and the panel throws."
        )


def test_queue_cards_keep_the_promotion_fact() -> None:
    """The queue must keep its 提升 fact, and an absent promotion
    must still read as 「—」.

    The promotion is the one number the queue adds to the plan list —
    how far up the queue the plan was pushed — so removing a *block*
    must not take a *fact* with it.  The empty value stays a dash
    rather than an empty cell: a blank cell reads as "not filled in
    yet", while 「—」 reads as "there is nothing here", which is what an
    unpromoted plan means.
    """
    body = _function_body(_source(_APP_JS), "renderSchedulerQueue")

    assert "promote_order" in body, (
        "renderSchedulerQueue() no longer reads promote_order; the 提升 "
        "fact would be empty for every card."
    )

    fact = _fact(body, "promote_order")
    assert fact is not None, (
        "renderSchedulerQueue() has no promote_order fact any more; the "
        "queue's own number — how far up the plan was pushed — would be "
        "missing from every card."
    )
    assert 'label: "提升"' in fact, (
        "the promote_order fact is not labelled 提升 any more; the card "
        "would show a number nobody can read."
    )

    assert '"—"' in body, (
        "renderSchedulerQueue() no longer falls back to 「—」 for a plan "
        "without a promotion. The dash says \"there is nothing here\"; an "
        "empty cell says \"not filled in yet\"."
    )


# ---------------------------------------------------------------------------
# There is no third group
# ---------------------------------------------------------------------------

#: The group the failed plans used to be drawn in.  It used to be a
#: block of its own, with a heading, an empty state and a table, and
#: then the third group of the one list.
_TERMINAL_SPAN = "terminal"


def test_there_is_no_third_terminal_group() -> None:
    """The plan list must hold the server's groups and no group of its own.

    The terminal group used to be there: the failed plans were drawn in
    it, below the queue.  It is gone now, and the reason is a contract
    rather than a preference — **the server says a plan that is over
    **and done** has no group at all, it is simply not drawn**
    (``backend/plan_visibility.py``, ``scheduler_span``).  A group in
    the markup that the server never sends is the page answering the
    same question a second time, and the two answers were never the
    same: the server stopped drawing the finished plans, and the page
    kept a place to draw them.

    The group that took its place is the **attention** group, and it is
    the server's own: the plans that did not finish successfully and
    that the operator has to deal with.  The list holds exactly the
    groups the server sends — no more, and no fewer.
    """
    view = _section_html(_source(_INDEX_HTML), "scheduler-view")

    groups = _span_groups(view)

    assert _TERMINAL_SPAN not in groups, (
        f"the plan list still holds a {_TERMINAL_SPAN!r} group; the groups "
        f"are {groups}. A plan that is over and done is not drawn in a "
        "group of its own — it is not drawn at all, and that is the "
        "server's answer."
    )

    assert groups == _SPANS, (
        f"the plan list holds the groups {groups}, not {_SPANS}. The list "
        "holds the groups the server sends, and the server sends exactly "
        "these."
    )
