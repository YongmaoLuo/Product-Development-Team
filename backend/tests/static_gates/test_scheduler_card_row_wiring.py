"""The scheduler's collapsed card shows four things, and it reads them
from one row.

Why this gate exists
--------------------
The panel draws **one** card per plan, and a card is written folded:
what the operator reads at a glance is on it, and the plan's progress
lines are asked for when the card is opened.

Four things are on the folded card: the plan's **name**, its **phase**,
how long it has been **running**, and whether it **holds capacity**.
All four have to come out of the **same** read.  Four things that came
from four reads would be a card that looks right and is wrong: a phase
that is thirty seconds old beside a duration that is brand new reads
as one moment, and nothing on the page says otherwise.

So all four come out of **one row** of the read model's own ``plans``
array — the row the server built while it was measuring them.  The
card does not go looking for them anywhere else, and it does not ask
the server for anything while it is folded.

The duration is the **plan** clock.  The *slot* clock — the time since
the scheduler took the plan's slot — restarts at zero whenever the
scheduler restarts, so a card that showed it would say 「0 秒」 for a
plan that has been working for half an hour.  The server measured the
plan's own clock on the same read and wrote it as ``runtime.label``;
the card shows that label as it is.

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

#: The function that draws the panel's one list of cards.
_RENDERER = "renderSchedulerCards"

#: The function that draws one card.
_CARD = "schedulerCard"

#: The function that combines a phase and the label the server sent
#: into the one string the panel shows.
_FORMAT_PHASE = "formatPhase"

#: The four things a folded card shows, and the row field each of them
#: comes from.
_COLLAPSED_FIELDS = ("plan_name", "phase", "runtime", "capacity")

#: The sources the collapsed state must not be built from.
#:
#: The two clocks are the same kind of trap: ``running_sec`` is the
#: plan's own seconds as the *table* read them and ``elapsed_sec`` is
#: the slot clock, and both are measured against something other than
#: the plan's own start.  The queue and the running block are not the
#: card rows: a card that read them would show two moments at once.
_FORBIDDEN_SOURCES = (
    "running_sec",
    "elapsed_sec",
    "queue_length",
    "data.running",
    "data.queue",
    "state.running",
    "state.queue",
)

#: The Chinese words the server sends as phase labels.  A card that
#: carries one of them has a map of its own — and two maps are two
#: answers to the same question.
_SERVER_PHASE_WORDS = (
    "排队中",
    "执行中",
    "验证中",
    "验证失败",
    "需求澄清",
)

#: The groups the panel draws, in the order the operator reads them:
#: what runs, what waits, and what needs the operator.  They are the
#: three the server sends; a plan that is over **and done** is not
#: drawn at all.
_SPANS = ("running", "queued", "attention")

#: The attribute that carries the group a card belongs to.
_SPAN_ATTRIBUTE = "data-span"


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
    renderer reads the row's measurements, the template draws them.
    """
    return _function_body(source, _RENDERER) + "\n" + _function_body(
        source, _CARD
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_card_reads_four_collapsed_fields() -> None:
    """The folded card's four things must all come off the one row.

    The rows are the read model's own ``plans`` — one row per plan,
    built by the server while it was measuring the plan.  The name, the
    phase, the runtime and the capacity are read from that row and
    from nowhere else: a field the card had to go and look up would be
    a field measured at a different moment from the three beside it.

    The runtime and the capacity arrive as **labels** the server wrote
    — 「30 分 30 秒」, 「占用」 — and the card shows them as they are.
    It does not measure a duration of its own, and it never reads the
    slot clock, which restarts at zero whenever the scheduler restarts.
    """
    source = _source(_APP_JS)
    renderer = _function_body(source, _RENDERER)
    card = _function_body(source, _CARD)
    path = _card_path(source)

    assert "data.plans" in renderer, (
        f"{_RENDERER}() does not read the read model's `plans` array, so "
        "the cards are drawn from something other than the rows the "
        "server measured."
    )

    for field in _COLLAPSED_FIELDS:
        assert field in path, (
            f"the collapsed card never reads `{field!r}`. The four "
            "things a folded card shows are the plan's name, its phase, "
            "how long it has been running and whether it holds "
            "capacity — and all four come off the card's own row."
        )

    assert "runtime.label" in renderer, (
        f"{_RENDERER}() does not read the row's `runtime.label`. The "
        "duration the operator reads is the server's own measurement of "
        "the plan's clock, written as a label; a card that measured it "
        "again would be a second answer to the same question."
    )
    assert "capacity.label" in renderer, (
        f"{_RENDERER}() does not read the row's `capacity.label`. The "
        "capacity the operator reads is the server's own measurement."
    )

    for forbidden in _FORBIDDEN_SOURCES:
        assert forbidden not in path, (
            f"the collapsed card reads `{forbidden!r}`. The four things "
            "a folded card shows come off its own row: the slot clock "
            "restarts at zero when the scheduler restarts, and the "
            "queue and running blocks are not the card rows."
        )


def test_card_uses_format_phase() -> None:
    """The phase must be drawn by ``formatPhase``, from the row's own words.

    There is exactly one way the panel says what a phase is called, and
    it is the function that combines the machine value with the label
    the server sent.  A card that said it any other way would be a
    second answer to the same question — and the server's answer is the
    one every other surface uses.

    So the card hands ``formatPhase`` the row's ``phase`` and the row's
    ``label``, and carries no phase word of its own.
    """
    source = _source(_APP_JS)
    renderer = _function_body(source, _RENDERER)
    card = _function_body(source, _CARD)

    assert re.search(r"function\s+" + _FORMAT_PHASE + r"\s*\(", source), (
        f"frontend/app.js has no {_FORMAT_PHASE}() function. The phase "
        "is shown one way and one way only."
    )

    assert _FORMAT_PHASE + "(" in card, (
        f"{_CARD}() does not draw the phase through {_FORMAT_PHASE}(). "
        "A card that named the phase itself would be a second answer to "
        "the same question."
    )

    assert _FORMAT_PHASE + "(" not in renderer, (
        f"{_RENDERER}() formats the phase itself. The phase is formatted "
        f"in one place — {_CARD}() — so the words a phase is called by "
        "cannot drift apart between the places that show it."
    )

    assert re.search(r"phase\s*:\s*item\.phase\b", card), (
        f"{_CARD}() does not hand the row's own `phase` to "
        f"{_FORMAT_PHASE}(). The phase in brackets has to be the one "
        "the server sent."
    )
    assert re.search(r"label\s*:\s*item\.label\b", card), (
        f"{_CARD}() does not hand the row's own `label` to "
        f"{_FORMAT_PHASE}(). The Chinese word in front of the brackets "
        "has to be the server's."
    )

    for word in _SERVER_PHASE_WORDS:
        assert word not in card, (
            f"{_CARD}() carries the phase word {word!r} itself. The "
            "phase's name is the server's, and a card that keeps one "
            "of its own is a second map."
        )


def test_card_does_not_request_status() -> None:
    """A folded card must cost nothing but the read that drew it.

    The panel polls its read model every five seconds.  A renderer
    that asked for a plan's detail while the card was folded would
    spend one request per plan per poll on words the operator may
    never look at — and the plan's detail is asked for when the card
    is opened, and only then.

    So the drawing path asks for nothing: no ``api()`` call, no
    ``/status``, and no opening of a card behind the operator's back.
    """
    source = _source(_APP_JS)
    renderer = _function_body(source, _RENDERER)
    card = _function_body(source, _CARD)

    for body, name in ((renderer, _RENDERER), (card, _CARD)):
        assert "api(" not in body, (
            f"{name}() makes a request. A folded card costs nothing but "
            "the read that drew it; the plan's detail is asked for "
            "when the operator opens the card."
        )
        assert "/status" not in body, (
            f"{name}() asks for a plan's status. That is the detail the "
            "operator opens the card for."
        )
        assert "toggleSchedulerCard" not in body, (
            f"{name}() opens a card. A card is opened by the operator, "
            "not by the renderer."
        )


def test_cards_are_drawn_in_span_order() -> None:
    """The cards must be drawn grouped: what runs, what waits.

    The panel's one list holds every plan the scheduler knows about,
    and the group a card belongs to is the card's own attribute
    (``data-span``) — the stylesheet tells the groups apart by that very
    attribute.  A card that does not say which group it belongs to is a
    card the panel cannot draw.

    And the groups come in the order the operator reads them: a plan
    that is waiting is read after the plan that is working, not before
    it.  The order is a **stable** one, so the plans of one group keep
    the order the read model gave them.
    """
    source = _source(_APP_JS)
    renderer = _function_body(source, _RENDERER)
    card = _function_body(source, _CARD)

    assert _SPAN_ATTRIBUTE in card, (
        f"{_CARD}() writes no {_SPAN_ATTRIBUTE!r}. The group a card "
        "belongs to is the card's own attribute, and the stylesheet "
        "tells the groups apart by it."
    )

    order = re.search(
        r"const\s+SCHEDULER_SPAN_ORDER\s*=\s*\[([^\]]*)\]", source
    )
    assert order is not None, (
        "frontend/app.js declares no SCHEDULER_SPAN_ORDER. The panel "
        "draws what runs, then what waits, then what is over, and the "
        "order it draws by is a name of its own."
    )

    spans = tuple(re.findall(r"\"([^\"]*)\"", order.group(1)))
    assert spans == _SPANS, (
        f"SCHEDULER_SPAN_ORDER holds {spans!r}, not {_SPANS!r}. The "
        "panel draws what runs, then what waits — and nothing else, "
        "because the server sends nothing else."
    )

    assert "SCHEDULER_SPAN_ORDER" in renderer, (
        f"{_RENDERER}() does not draw the cards by SCHEDULER_SPAN_ORDER. "
        "The groups come in the order the operator reads them."
    )
