"""The fleet strip: one reading, the server's booleans, no local
arithmetic.

Why this gate exists
--------------------
The capacity row answers two questions about **one instant**: how many
**plans** are working, and how much **load** those plans carry.  The
two used to be answered by two requests — the scheduler's read model
for the first, ``GET /api/system/active`` for the second — so the two
numbers on screen were two moments, and the second one wore the label
「并行 Agent」 while carrying the count of *entries*: a plan that
executes and verifies at the same time is one plan and two entries.  A
number under the wrong name is worse than no number, because it is
believed.

So the strip is one function over one reading.  ``renderFleetStrip()``
draws the fleet's block out of the scheduler's read model, and the
server's booleans decide how it looks.

The rules
---------
* The strip reads the server's booleans — ``over_capacity`` and
  ``high_load`` — and compares no two numbers of its own.  A fleet that
  is over its slots is a fact the server knows; a page that works it
  out from two numbers is a second, quieter source of truth.
* The readouts are bound to different fields and carry different
  units: the plan count counts plans, the load counts concurrent tasks
  and verification points, and the entries count entries.  A number
  and its unit travel together, or the number means nothing.
* No number is clamped.  Seven plans against six slots is seven, and
  that is the fact the strip exists for.
* The ledger's own count is diagnosis only and moves no displayed
  field, so the page does not read it.

Why the shape, and not the behaviour
------------------------------------
These are shape gates, like the rest of ``static_gates/``: they run on
a plain Python environment with no JS toolchain, so they pin the
contract in the source rather than executing the page.  The rules are
therefore written against the *shape* of the code — a named function, a
field bound to one element, a unit bound to another — and each of
those shapes is one an author would plausibly get wrong in a way that
only shows up in the browser.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Optional


_REPO_ROOT = Path(__file__).resolve().parents[3]
_APP_JS = _REPO_ROOT / "frontend" / "app.js"
_INDEX_HTML = _REPO_ROOT / "frontend" / "index.html"

#: The one function that draws the strip.
_STRIP_FN = "renderFleetStrip"

#: The fields of the fleet's reading the strip draws.
_PLAN_COUNT = "plan_count"
_CAPACITY = "capacity"
_QUEUE = "queue"
_AGENT_LOAD = "agent_load"
_AGENT_LOAD_LABEL = "agent_load_label"
_ACTIVE_ENTRIES = "active_entries"
_ACTIVE_ENTRIES_LABEL = "active_entries_label"
_OVER_CAPACITY = "over_capacity"
_HIGH_LOAD = "high_load"

#: The ledger's own count.  Diagnosis only: it moves no displayed
#: field, so the page may not read it.
_LEDGER_USED = "ledger_used"

#: The element that carries the plan count, on the home page and on
#: the scheduler view.
_PLAN_ELEMENT = "scheduler-capacity-used"
_PLAN_ELEMENT_VIEW = "scheduler-view-capacity-used"

#: The element that carries the load, and the one that carries the
#: entries — the two numbers that are not plans.
_AGENT_ELEMENT = "scheduler-capacity-agent-count"
_AGENT_ELEMENT_VIEW = "scheduler-view-agent-count"
_ENTRIES_ELEMENT = "scheduler-capacity-active-entries"
_ENTRIES_ELEMENT_VIEW = "scheduler-view-active-entries"

#: The elements that carry the unit of each of the two non-plan
#: numbers.
_AGENT_UNIT_ELEMENT = "scheduler-capacity-agent-unit"
_ENTRIES_UNIT_ELEMENT = "scheduler-capacity-entries-unit"

#: The markers of the server's two booleans.
_OVER_ELEMENT = "scheduler-capacity-over"
_HIGH_ELEMENT = "scheduler-capacity-high"

#: The label the entries number wears.  It is never 「并行 Agent」:
#: that name belongs to the load, and a number under the wrong name is
#: worse than no number.
_ENTRIES_LABEL = "活动条目数"
_AGENT_LABEL = "并行 Agent"
_PLAN_LABEL = "计划数"

#: A label span in the capacity row.
_LABEL_SPAN = re.compile(
    r'<span class="scheduler-capacity-label">(.*?)</span>', re.DOTALL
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


def _strip_comments(source: str) -> str:
    """Return ``source`` with its ``//`` and ``/* ... */`` comments removed.

    A gate that reads prose as code is a gate that fails on a well
    written comment and passes on a badly written one.
    """
    out: list[str] = []
    index = 0
    length = len(source)
    while index < length:
        char = source[index]
        if char == "/" and index + 1 < length and source[index + 1] == "/":
            while index < length and source[index] != "\n":
                index += 1
            continue
        if char == "/" and index + 1 < length and source[index + 1] == "*":
            index += 2
            while index + 1 < length and not (
                source[index] == "*" and source[index + 1] == "/"
            ):
                index += 1
            index += 2
            continue
        out.append(char)
        index += 1
    return "".join(out)


def _function_code(source: str, name: str) -> str:
    """Return the body of ``function name(...)`` with comments removed."""
    return _strip_comments(_function_body(source, name))


def _const_source(body: str, name: str) -> Optional[str]:
    """Return the right-hand side of ``const <name> = ...;``.

    Returns ``None`` when the constant is not declared in ``body``.
    """
    match = re.search(
        r"\b(?:const|let|var)\s+" + re.escape(name) + r"\s*=\s*([^;]+);",
        body,
    )
    return match.group(1).strip() if match else None


def _element_source(body: str, element_id: str) -> Optional[str]:
    """Return the name of the value written into ``element_id``.

    The strip writes its numbers as ``["#some-id", someValue]`` pairs,
    so the value that feeds an element is the name beside it.
    """
    match = re.search(
        r"\[\s*\"" + re.escape(element_id) + r"\"\s*,\s*([A-Za-z_$][\w$]*)\s*\]",
        body,
    )
    return match.group(1) if match else None


def _field_of(body: str, element_id: str) -> Optional[str]:
    """Return the fleet field that feeds ``element_id``.

    Follows the element to the value it is written from, and that value
    to the field it is read from — so the gate follows the *wiring*
    rather than trusting a name.
    """
    value = _element_source(body, element_id)
    if value is None:
        return None
    source = _const_source(body, value)
    if source is None:
        return None
    match = re.search(r"\.([A-Za-z_$][\w$]*)", source)
    return match.group(1) if match else None


def _labels_before(html: str, element_id: str) -> list[str]:
    """Return the text of every capacity label before the element.

    The labels are what name the numbers, so the gate asks the markup
    itself which name a number wears.  The list is returned in the order
    the markup puts them: a row may name itself first (the plan row
    heads with 「计划数」) and then name the number inside it (「已用」).
    """
    at = html.find('id="' + element_id + '"')
    assert at != -1, f"frontend/index.html has no element id={element_id!r}"
    return [m.group(1).strip() for m in _LABEL_SPAN.finditer(html[:at])]


def _label_before(html: str, element_id: str) -> str:
    """Return the text of the last capacity label before the element.

    The label is what names the number beside it, so the gate asks the
    markup itself which name a number wears.
    """
    labels = _labels_before(html, element_id)
    if not labels:
        return ""
    return labels[-1]


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_fleet_strip_reads_server_booleans() -> None:
    """The strip's looks come from the server's booleans.

    ``over_capacity`` and ``high_load`` are decided where the numbers
    are: the server knows how many plans hold a slot and how much work
    they carry, and it says which of the two facts is louder.  A page
    that compares the numbers itself has a second source of truth — and
    the two do not have to agree, because the page's comparison is
    decided by whatever the page happens to hold at that moment.

    So the two booleans are read, and they reach **two different
    markers**: a fleet over its slots wears the alarm, and a fleet that
    merely carries a lot of work wears the load marker instead.  The
    two do not stack, and the load marker is never the alarm.
    """
    body = _function_code(_source(_APP_JS), _STRIP_FN)

    over = _const_source(body, "over")
    high = _const_source(body, "high")
    assert over is not None and _OVER_CAPACITY in over, (
        f"renderFleetStrip() does not read the server's `{_OVER_CAPACITY}` "
        "boolean. The alarm is the server's to raise."
    )
    assert high is not None and _HIGH_LOAD in high, (
        f"renderFleetStrip() does not read the server's `{_HIGH_LOAD}` "
        "boolean. The load marker is the server's to raise."
    )

    over_element = _element_source(body, "#" + _OVER_ELEMENT)
    high_element = _element_source(body, "#" + _HIGH_ELEMENT)
    assert over_element is not None, (
        f"renderFleetStrip() never writes the over-capacity marker "
        f"`#{_OVER_ELEMENT}`."
    )
    assert high_element is not None, (
        f"renderFleetStrip() never writes the load marker "
        f"`#{_HIGH_ELEMENT}`."
    )
    assert over_element != high_element, (
        "the over-capacity marker and the load marker are the same "
        "element. A fleet over its slots and a fleet carrying a lot of "
        "work are two different facts, and one element cannot say both."
    )

    assert over_element == "over", (
        f"the over-capacity marker is written from {over_element!r} and "
        "not from the server's boolean."
    )
    assert high_element == "high", (
        f"the load marker is written from {high_element!r} and not from "
        "the server's boolean."
    )


def test_the_page_compares_no_two_numbers_of_its_own() -> None:
    """The frontend must not compare the fleet's numbers itself.

    The two comparisons this rule forbids are ``agent_load > capacity``
    and ``plan_count > capacity``.  Both are the server's judgement:
    the server has the fleet's whole reading at once and has already
    decided what ``over_capacity`` and ``high_load`` mean.  A page
    that compares the numbers again decides the same question a second
    time — and decides it from a subset, so the two can differ.
    """
    source = _strip_comments(_source(_APP_JS))

    for left, right in ((_AGENT_LOAD, _CAPACITY), (_PLAN_COUNT, _CAPACITY)):
        for pattern in (
            left + r"\s*[<>]=?\s*" + right,
            right + r"\s*[<>]=?\s*" + left,
        ):
            assert not re.search(pattern, source), (
                f"frontend/app.js compares `{left}` with `{right}`. The "
                "frontend must not compare the fleet's numbers: the "
                "server's booleans are the decision, and a second "
                "comparison is a second answer to the same question."
            )


def test_two_readouts_with_distinct_units() -> None:
    """The readouts are bound to different fields and carry different
    units.

    The three numbers are three dimensions: plans, the load those
    plans carry, and the entries the backend is tracking.  Folding two
    of them into one number — or drawing one number under the other's
    unit — is the mistake this whole change is about: the old row wore
    the label 「并行 Agent」 over a count of entries.

    So the wiring is followed from the element to the field that feeds
    it, and each number is checked to wear its own unit.
    """
    body = _function_code(_source(_APP_JS), _STRIP_FN)

    plan_field = _field_of(body, "#" + _PLAN_ELEMENT)
    agent_field = _field_of(body, "#" + _AGENT_ELEMENT)
    entries_field = _field_of(body, "#" + _ENTRIES_ELEMENT)

    assert plan_field == _PLAN_COUNT, (
        f"the plan count is drawn from {plan_field!r} and not from the "
        f"fleet's `{_PLAN_COUNT}`. The number of plans is the fleet's "
        "own; the page may not count them itself."
    )
    assert agent_field == _AGENT_LOAD, (
        f"the parallel-agent number is drawn from {agent_field!r} and not "
        f"from the fleet's `{_AGENT_LOAD}`. The load is the server's "
        "number of concurrent tasks and verification points."
    )
    assert entries_field == _ACTIVE_ENTRIES, (
        f"the entries number is drawn from {entries_field!r} and not from "
        f"the fleet's `{_ACTIVE_ENTRIES}`."
    )

    assert len({plan_field, agent_field, entries_field}) == 3, (
        "the three numbers are drawn from fewer than three fields: two "
        "dimensions have been folded into one number, and the operator "
        "cannot tell 「计划数少但 agent 多」 from 「计划数多但 agent 少」."
    )

    agent_unit = _field_of(body, "#" + _AGENT_UNIT_ELEMENT)
    entries_unit = _field_of(body, "#" + _ENTRIES_UNIT_ELEMENT)
    assert agent_unit == _AGENT_LOAD_LABEL, (
        f"the parallel-agent unit is drawn from {agent_unit!r} and not "
        f"from the fleet's `{_AGENT_LOAD_LABEL}`. The unit travels with "
        "the number it explains."
    )
    assert entries_unit == _ACTIVE_ENTRIES_LABEL, (
        f"the entries unit is drawn from {entries_unit!r} and not from "
        f"the fleet's `{_ACTIVE_ENTRIES_LABEL}`."
    )
    assert agent_unit != entries_unit, (
        "the load and the entries wear the same unit. They are different "
        "dimensions: a load of eight concurrent tasks is not eight "
        "entries."
    )

    html = _source(_INDEX_HTML)
    assert _label_before(html, _ENTRIES_ELEMENT) == _ENTRIES_LABEL, (
        f"the entries number must wear the label 「{_ENTRIES_LABEL}」 and "
        f"not 「{_AGENT_LABEL}」: the entries are not agents and not "
        "plans."
    )
    assert _label_before(html, _AGENT_ELEMENT) == _AGENT_LABEL, (
        f"the parallel-agent number must wear the label 「{_AGENT_LABEL}」."
    )
    plan_labels = _labels_before(html, _PLAN_ELEMENT)
    assert plan_labels and plan_labels[0] == _PLAN_LABEL, (
        f"the plan count must wear the label 「{_PLAN_LABEL}」, so the "
        "three numbers are told apart at a glance. The plan row heads "
        "with the name of what it counts."
    )


def test_no_ledger_used_in_frontend() -> None:
    """The frontend must not read the ledger's own count.

    That count is the old number: the slot table records only the
    plans that went through admission, so it under-counts the plans
    that are working.  It is kept for diagnosis — how many working
    plans the ledger could not see — and it moves no displayed field.

    A page that rendered it beside the plan count would be showing the
    old lie next to the new truth, and the operator would have no way
    of telling which of the two the scheduler was using.
    """
    for path in (_APP_JS, _INDEX_HTML):
        source = _source(path)
        assert _LEDGER_USED not in source, (
            f"{path.name} reads `{_LEDGER_USED}`. That count is the "
            "diagnosis of what the ledger could not see; it is not a "
            "number the page shows."
        )


def test_the_numbers_are_not_clamped() -> None:
    """Seven plans against six slots is seven.

    Clamping the count to the slot count would hide exactly the fact
    the strip exists for — and it would leave the admission check,
    which reads the same number, admitting one more plan into a fleet
    that is already over.
    """
    body = _function_code(_source(_APP_JS), _STRIP_FN)

    for clamp in ("Math.min", "Math.max", "parseInt"):
        assert clamp not in body, (
            f"renderFleetStrip() uses {clamp}. The count is drawn as the "
            "server gave it; a clamped count is a fleet that looks "
            "healthier than it is."
        )


def test_the_strip_is_written_to_both_bars() -> None:
    """One function draws both capacity rows.

    The home page and the scheduler view carry the same numbers, and
    they carry them from the same reading.  Two functions drawing the
    two rows would be two renderings of one reading — and the two
    could differ, which is exactly what the two-row layout used to
    allow.
    """
    body = _function_code(_source(_APP_JS), _STRIP_FN)

    for element in (
        _PLAN_ELEMENT,
        _PLAN_ELEMENT_VIEW,
        _AGENT_ELEMENT,
        _AGENT_ELEMENT_VIEW,
        _ENTRIES_ELEMENT,
        _ENTRIES_ELEMENT_VIEW,
    ):
        assert _element_source(body, "#" + element) is not None, (
            f"renderFleetStrip() never writes `#{element}`. Both rows "
            "are drawn by this one function, so a number that appears "
            "on only one of them is a number the other row cannot be "
            "compared with."
        )

    for element in (_OVER_ELEMENT, _HIGH_ELEMENT):
        assert _element_source(body, "#" + element) is not None, (
            f"renderFleetStrip() never writes `#{element}`."
        )
