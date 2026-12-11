"""An open card's detail must be refreshed in the background, and the
card must never go blank while it waits for the new answer.

Why this gate exists
--------------------
The scheduler panel polls its read model every five seconds, and the
open card's own status is read again on every one of those ticks.  The
answer used to be given a lifetime of its own, and when the two were
the same number the answer expired on every poll — and the old code
answered an expiry by **throwing the answer away** and re-opening the
card from scratch.  That did two visible things at once, both of them
wrong:

* the card was **folded and opened again** (the repaint folded it, and
  the re-open put it back), so an open card twitched every five
  seconds;
* the card went **blank** in the meantime, because the answer that was
  thrown away was the only thing it had to show, and the new answer
  had not arrived yet.

So the expiry must not be a *reset*.  It must be a **refresh**: the old
answer stays on the screen, the new one is asked for in the
background, and the card is written in place when the new answer
arrives.  Four promises follow from that, and each is pinned here:

* a **refresh asks only for a card that is open** — a folded card is
  fetched when the operator opens it, not behind their back;
* a **refresh never blanks the card** — the old answer is the card's
  answer until the new one replaces it;
* a **repaint keeps the open card open**, and keeps what it shows:
  deleting the answer is what made the card go blank in the first
  place;
* the repaint **does not toggle** the card — the fold is the
  operator's, and the panel has no business folding a card the
  operator opened.

And one more: a **failed refresh keeps what the card already had**.  A
refresh that fails is a refresh that learned nothing; the card that
was showing the plan's progress must go on showing it.  Only a card
with nothing to show says what went wrong.

Scan target
-----------
``frontend/app.js``, read as source.  These are shape gates, like the
rest of ``static_gates/``: they run on a plain Python environment with
no JS toolchain, so they pin the contract in the source rather than
executing the page.
"""

from __future__ import annotations

import re
from pathlib import Path


_REPO_ROOT = Path(__file__).resolve().parents[3]
_APP_JS = _REPO_ROOT / "frontend" / "app.js"

#: The function that asks the open plan how it is doing.
_REFRESH_FUNCTION = "refreshExpandedPlan"

#: The function that puts the card the operator opened back the way
#: they left it.
_RESTORE_FUNCTION = "schedulerRestoreExpandedCard"

#: The function that opens a card, or folds it again.  The operator's.
_TOGGLE_FUNCTION = "togglePlanCard"

#: The function that puts an answer into the card that is on the page.
_WRITE_FUNCTION = "schedulerWriteCardDetail"

#: The function that finds the card of one plan on the page.
_CARD_ELEMENT_FUNCTION = "schedulerCardElement"

#: The function that writes the word a failed request leaves behind.
_ERROR_HTML_FUNCTION = "schedulerCardErrorHtml"

#: The variable that names the one plan whose card is open.
_EXPANDED_STATE = "_expandedPlanId"

#: The element a card's detail is written into.
_DETAIL_SELECTOR = ".scheduler-plan-detail"

#: The function that draws the panel's one list of cards, and the one
#: that paints the whole panel.
_PLAN_RENDERER = "renderSchedulerCards"
_SCHEDULER_RENDERER = "renderScheduler"

#: The two functions a repaint writes through: the one that writes
#: into a card that is still on the page, and the one that brings a
#: container's cards in line with its rows.
_UPDATE_FUNCTION = "schedulerUpdateCard"
_SYNC_FUNCTION = "schedulerSyncCards"

#: The detail endpoint.  The path is matched loosely because the plan
#: id is interpolated into it.
_DETAIL_PATH = re.compile(r"/scheduler/plan/\$\{[^}]*\}/detail")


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


def _catch_branch(body: str) -> str:
    """Return the part of a function body that runs when it fails.

    The branch starts at the first ``catch`` and runs to the end of the
    body — which is where the ``finally`` that follows it begins.
    """
    index = body.find("catch")
    assert index != -1, "the function has no catch branch"
    return body[index:]


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_refresh_only_for_expanded_card() -> None:
    """A refresh must ask only for a card the operator has open.

    A folded card is worth exactly what the panel already knows, and
    the panel already has that: the plan's progress is asked for when
    the operator opens the card, and only then.  A refresh that asked
    for folded cards would spend one request per plan per poll on
    details nobody is looking at — the very cost the fold exists to
    avoid.

    So the refresh looks at the one open plan, and returns **before it
    asks** when there is none.
    """
    source = _source(_APP_JS)
    refresh = _function_body(source, _REFRESH_FUNCTION)

    request = _DETAIL_PATH.search(refresh)
    assert request is not None, (
        f"{_REFRESH_FUNCTION}() never asks for the plan's detail, so a "
        "card whose answer has grown old never catches up with the plan "
        "it is about."
    )

    early = re.search(
        r"if\s*\(\s*!\s*[A-Za-z_$][\w$]*\s*\)\s*return\s+null", refresh
    )
    assert early is not None, (
        f"{_REFRESH_FUNCTION}() does not return early when no card is "
        "open. A folded card is worth exactly what the panel already "
        "knows, and the panel already has that — so the read is spent "
        "on nothing."
    )

    assert early.start() < request.start(), (
        f"{_REFRESH_FUNCTION}() asks for the detail before it checks "
        "whether a card is open. The check has to come first, or the "
        "check is a comment."
    )


def test_refresh_never_blanks_detail() -> None:
    """A refresh must never leave the card empty.

    The card's answer is worth reading until the new one is here.  A
    refresh that emptied the card first — and put the new answer in
    when it arrived — would show the operator a blank card for the
    length of a request, every five seconds, for as long as the card
    was open.  That is the same blank window the old code had, only
    moved.

    So both paths of the refresh hand back **an answer** — the progress
    on the way it worked, the word that says what went wrong on the way
    it did not — and the write puts that answer **into** the card it
    already has, without emptying it first.

    The one place a card is emptied is the **explicit fold**: a card
    the operator closed must not keep the detail of a plan they are no
    longer looking at.
    """
    source = _source(_APP_JS)

    refresh = _function_body(source, _REFRESH_FUNCTION)
    branch = _catch_branch(refresh)
    try_part = refresh[: refresh.index("catch")]

    for part, name in (
        (try_part, "the successful path"),
        (branch, "the failing path"),
    ):
        assert re.search(r"return\s*\{[^}]*\bhtml\b", part), (
            f"{_REFRESH_FUNCTION}() returns no answer on {name}. A path "
            "that returns nothing writes nothing, and the card keeps "
            "whatever it had — which is not the same as answering."
        )

    write = _function_body(source, _WRITE_FUNCTION)
    assert 'innerHTML = ""' not in write, (
        f"{_WRITE_FUNCTION}() empties the card before it writes the new "
        "answer. The answer the card already has stays on the screen "
        "until the new one replaces it — an open card must not go blank "
        "while it waits."
    )
    assert _DETAIL_SELECTOR in write, (
        f"{_WRITE_FUNCTION}() does not write into the card's detail. A "
        "refresh that writes nowhere leaves the card showing the past "
        "for ever."
    )

    toggle = _function_body(source, _TOGGLE_FUNCTION)
    assert 'innerHTML = ""' in toggle, (
        f"{_TOGGLE_FUNCTION}() never empties the card it folds. A folded "
        "card must not keep the detail of a plan the operator is no "
        "longer looking at."
    )


def test_stale_cache_is_refreshed_not_deleted() -> None:
    """A repaint must keep the open card open, and keep what it shows.

    The panel redraws its cards every five seconds, and the redraw
    writes the cards **folded** — the fold is the operator's, and a
    card that is written folded is a closed card.  So after the repaint
    the open card is put back the way the operator left it: the fold
    state goes back to "open", and the answer that was on the card
    stays on it.

    What the restore must **not** do is clear the detail: throwing the
    answer away is what made the card go blank in the first place, and
    the answer is the plan's, not the repaint's.

    And the restore has to run **after** the cards are drawn —
    restoring before would restore a card the repaint then replaces.
    """
    source = _source(_APP_JS)

    restore = _function_body(source, _RESTORE_FUNCTION)

    assert 'dataset.expanded = "true"' in restore, (
        f"{_RESTORE_FUNCTION}() does not put the open card back. A "
        "repaint would close it under the operator's eyes."
    )
    assert "innerHTML" not in restore, (
        f"{_RESTORE_FUNCTION}() empties the card. Throwing the answer "
        "away is what made the card go blank: the answer stays until the "
        "new one replaces it."
    )
    assert _DETAIL_SELECTOR not in restore, (
        f"{_RESTORE_FUNCTION}() touches the card's detail. The detail "
        "belongs to the operator and to the plan, not to the repaint."
    )

    render = _function_body(source, _SCHEDULER_RENDERER)
    draw_at = render.index(f"{_PLAN_RENDERER}(")
    restore_at = render.index(f"{_RESTORE_FUNCTION}(")
    assert draw_at < restore_at, (
        f"{_SCHEDULER_RENDERER}() puts the open card back before it draws "
        "the cards, so the restore lands on a card the repaint then "
        "replaces."
    )


def test_restore_does_not_toggle() -> None:
    """The repaint must not fold a card and open it again.

    The fold is the **operator's**: they opened the card, and nothing
    else moves it.  A repaint that re-opened an open card through the
    toggle would fold it first — the toggle is what folds a card — and
    the operator would watch their card close and open again every
    five seconds.

    So the repaint puts the open card back the way it was: it sets the
    fold state to "open", and it never calls the toggle, never folds
    the card, and never empties it.
    """
    source = _source(_APP_JS)
    restore = _function_body(source, _RESTORE_FUNCTION)

    assert _TOGGLE_FUNCTION + "(" not in restore, (
        f"{_RESTORE_FUNCTION}() calls {_TOGGLE_FUNCTION}(). The toggle is "
        "the operator's: it folds and opens the card. The repaint must "
        "not fold a card and open it again — that is the twitch the "
        "operator sees every five seconds."
    )

    assert '"false"' not in restore, (
        f"{_RESTORE_FUNCTION}() folds a card. A card the operator opened "
        "stays open."
    )

    assert 'innerHTML = ""' not in restore, (
        f"{_RESTORE_FUNCTION}() empties the card. The answer the operator "
        "is reading stays on it until the new one replaces it."
    )


def test_failure_keeps_cached_content() -> None:
    """A failed refresh must keep what the card already shows.

    A refresh that fails learned nothing new about the plan.  The card
    that was showing the plan's progress must go on showing it — the
    failure is worth saying only where there is nothing else to say.

    So the failure is handed back as the word that says what went
    wrong, the write does not empty the card first, and the write is
    the one that decides which card the answer goes to.  A card whose
    refresh failed is a card that says what went wrong — not a card
    that went blank.
    """
    source = _source(_APP_JS)

    refresh = _function_body(source, _REFRESH_FUNCTION)
    branch = _catch_branch(refresh)

    assert f"{_ERROR_HTML_FUNCTION}(" in branch, (
        f"{_REFRESH_FUNCTION}() does not say what went wrong when the "
        "refresh fails. The card would keep showing an answer that is no "
        "longer being kept fresh, without saying that the refresh "
        "failed."
    )
    assert "innerHTML" not in branch, (
        f"{_REFRESH_FUNCTION}() writes into the card itself. The write "
        f"belongs to {_WRITE_FUNCTION}(), which is what decides which "
        "card the answer goes to."
    )

    write = _function_body(source, _WRITE_FUNCTION)
    assert 'innerHTML = ""' not in write, (
        f"{_WRITE_FUNCTION}() empties the card before it writes the "
        "answer. A failed refresh is a refresh that learned nothing; the "
        "answer the card has is still the best answer there is."
    )
    assert _DETAIL_SELECTOR in write, (
        f"{_WRITE_FUNCTION}() does not write into the card's detail, so "
        "the failure is never said where the operator is looking."
    )
    assert f"{_CARD_ELEMENT_FUNCTION}(" in write, (
        f"{_WRITE_FUNCTION}() does not look the card up again. The panel "
        "repaints every five seconds, so the card that was open when the "
        "request went out may be a different one by the time the answer "
        "comes back — the answer has to go to the card that is on the "
        "page now."
    )


def test_identical_answer_is_not_written_back() -> None:
    """A repaint must not rewrite the detail that is on the card.

    The panel repaints every five seconds, and a repaint that wrote
    the detail again would tear down and rebuild the very element the
    operator may be reading — for no change at all.  Worse, a repaint
    that wrote the fold state again would close the card the operator
    opened.

    So the repaint writes **the header and the actions** and nothing
    else: the detail and the fold state belong to the operator and to
    the plan.  The detail is written by one function — the one that
    puts an answer into the card that is still the open one.
    """
    source = _source(_APP_JS)

    for name in (_UPDATE_FUNCTION, _SYNC_FUNCTION):
        body = _function_body(source, name)
        assert _DETAIL_SELECTOR not in body, (
            f"{name}() writes into the card's detail. The detail belongs "
            "to the operator and to the plan; the repaint writes the "
            "header and the actions."
        )
        assert "dataset.expanded" not in body, (
            f"{name}() writes the card's fold state. The fold is the "
            "operator's, and a repaint that folded the open card would "
            "close it under their eyes."
        )

    write = _function_body(source, _WRITE_FUNCTION)
    assert _DETAIL_SELECTOR in write, (
        f"{_WRITE_FUNCTION}() does not write into the card's detail, so "
        "nothing ever says what the plan is doing."
    )
    assert _EXPANDED_STATE in write, (
        f"{_WRITE_FUNCTION}() does not check which card is open, so an "
        "answer can be written into a card the operator has folded."
    )
