"""The collapsed card's duration must be the plan's own clock.

Why this gate exists
--------------------
The scheduler panel has two clocks to choose from, and they answer
different questions:

* the **slot** clock — the time since the scheduler took the plan's
  slot.  It is measured against the tick, so it restarts at zero
  whenever the scheduler restarts, and it is the number the eviction
  rule is applied to.
* the **plan** clock — the time since the plan itself started.  It is
  what an operator means by 「已运行」.

The panel used to show the slot clock under a header that said
「已运行(秒)」 — a heading that promised a duration and delivered a
bare number of seconds measured from the wrong origin.  After a
scheduler restart a plan that had been running for an hour showed
``0``, and the header still said 「已运行」.  The page was not broken;
it was wrong about the thing it named.

The rule now
------------
The panel draws **one** card per plan, and a card is written folded.
What the folded card shows about the duration is the server's own
measurement of the plan's clock, written as a label
(``runtime.label``) while the server was reading the very same row
the card is drawn from.

So:

* the card's duration fact reads ``runtime.label`` and shows it as it
  is — the server already measured it, and a second measurement is a
  second answer to the same question.  The card never reads
  ``elapsed_sec``: that is the slot clock, and a card that showed it
  would say 「0 秒」 for a plan that has been working for half an hour;
* the fact is labelled 「已运行」.  The old 「已运行(秒)」 wording is
  gone from the script and from the markup: the fact no longer shows
  seconds, it shows a duration.

The three table renderers the card replaced still read the slot clock
for the rows they draw — that is their own contract, and it is pinned
by ``test_scheduler_card_expand_wiring.py``.  This gate is about the
**card**: the surface the operator reads.

Scan target
-----------
``frontend/app.js`` and ``frontend/index.html``, read as source.  These
are shape gates, like the rest of ``static_gates/``: they run on a
plain Python environment with no JS toolchain, so they pin the
contract in the source rather than executing the page.
"""

from __future__ import annotations

import re
from pathlib import Path


_REPO_ROOT = Path(__file__).resolve().parents[3]
_APP_JS = _REPO_ROOT / "frontend" / "app.js"
_INDEX_HTML = _REPO_ROOT / "frontend" / "index.html"

#: The function that draws the panel's one list of cards.
_RENDERER = "renderSchedulerCards"

#: The function that draws one card.
_CARD = "schedulerCard"

#: The old header wording, in either parenthesis style.
_OLD_HEADER_RE = re.compile(r"已运行\s*[（(]\s*秒\s*[）)]")

#: The label the duration fact carries.
_DURATION_LABEL = "已运行"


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


def _card_path(source: str) -> str:
    """Return the source of the collapsed card's own drawing path.

    The path is the renderer that draws the list and the card template
    it draws each card with.  Both are part of one contract: the
    renderer reads the row's measurement, the template draws it.
    """
    return _function_body(source, _RENDERER) + "\n" + _function_body(
        source, _CARD
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_duration_reads_plan_clock() -> None:
    """The card's duration must be the plan clock, read off the row.

    ``runtime.label`` is the server's own measurement of the plan's
    clock — the time since the plan started — taken while the server
    was reading the very row the card is drawn from.  The card shows
    that label as it is.

    The card must not read ``elapsed_sec``.  That is the **slot**
    clock: it restarts at zero whenever the scheduler restarts, so a
    card that showed it would say 「0 秒」 for a plan that has been
    working for half an hour, and it would be wrong in a way nobody
    could see.

    And the card must not measure a duration of its own: the server
    already measured it, and a second measurement is a second answer
    to the same question.
    """
    source = _source(_APP_JS)
    renderer = _function_body(source, _RENDERER)
    path = _card_path(source)

    assert "runtime.label" in renderer, (
        f"{_RENDERER}() does not read the row's `runtime.label`. The "
        "duration the operator reads is the server's measurement of the "
        "plan's own clock, taken on the same read that drew the card."
    )

    assert "elapsed_sec" not in path, (
        "the collapsed card reads `elapsed_sec`. That is the slot "
        "clock: it restarts at zero when the scheduler restarts, so a "
        "card that showed it would say 「0 秒」 for a plan that has been "
        "working for half an hour."
    )

    assert "running_sec" not in path, (
        "the collapsed card reads `running_sec`. The card's duration is "
        "the label the server measured for this very row — `runtime."
        "label` — and not a number the card digs out of the row "
        "itself."
    )

    assert "schedulerDurationText(" not in path, (
        "the collapsed card formats a duration of its own. The server "
        "measured the plan's clock and wrote it as a label; a second "
        "format is a second answer to the same question."
    )


def test_the_duration_fact_is_not_headed_in_seconds() -> None:
    """The duration fact must be labelled 「已运行」, not 「已运行(秒)」.

    The fact shows a duration now — 「30 分 30 秒」 — so a label that
    promises seconds is wrong twice over: it names a unit the fact
    does not use, and it promises the operator a number they cannot
    read at a glance.

    The label lives in the script now: the card's duration fact
    carries it, so the old wording is looked for in the script as well
    as in the markup.
    """
    source = _source(_APP_JS)
    renderer = _function_body(source, _RENDERER)

    assert re.search(r'name:\s*"runtime"', renderer), (
        f"{_RENDERER}() writes no `runtime` fact; the duration the "
        "operator reads is not written with the field it comes from."
    )

    assert re.search(r'label:\s*"' + _DURATION_LABEL + r'"', renderer), (
        f"{_RENDERER}()'s duration fact is not labelled 「{_DURATION_LABEL}」; "
        "the operator is left with a number nobody can read."
    )

    for path in (_APP_JS, _INDEX_HTML):
        assert _OLD_HEADER_RE.search(_source(path)) is None, (
            f"{path.name} still says 「已运行(秒)」. The duration fact "
            "shows a duration now, not a number of seconds."
        )
