"""The parallel-agent number comes from the fleet — not from a second
request.

Why this gate exists
--------------------
The capacity row answers two questions about **one instant**: how many
plans are working, and how much load those plans carry.  The two used
to be answered by two requests: the scheduler's read model for the
first, and ``GET /api/system/active`` for the second.  Two requests are
two moments — a plan may finish between them — and the second one wore
the label 「并行 Agent」 while carrying the count of *entries*, because
``total_active`` counts execution entries and verification entries, not
agents.

So the second read is gone.  The number the row draws comes out of the
fleet's block, out of the same response that carries the plan count,
and it carries the unit the server sent with it.

The rules
---------
* ``frontend/app.js``: the scheduler page never asks
  ``/api/system/active``; the read that answered it is gone with the
  function that made it.
* The strip is drawn from the read model's own fleet block — one
  function, one reading, both rows.
* The parallel-agent number and its unit come from that same block:
  the load and the unit that explains it travel together.
* The strip is quiet and owns no timer: it is a mapping, not a read.

Why the shape, and not the behaviour
------------------------------------
These are shape gates, like the rest of ``static_gates/``: they run on
a plain Python environment with no JS toolchain, so they pin the
contract in the source rather than executing the page.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Optional


_REPO_ROOT = Path(__file__).resolve().parents[3]
_APP_JS = _REPO_ROOT / "frontend" / "app.js"
_INDEX_HTML = _REPO_ROOT / "frontend" / "index.html"

#: The function that used to make the second read.  It is gone, and
#: the gate says so: a function that is merely unused still carries
#: the second reading in the page's source.
_OLD_READER = "loadSchedulerAgentCount"

#: The endpoint that used to answer 「how many agents are running right
#: now」.  The fleet's block answers it, out of the read model.
_ACTIVE_PATH = "/system/active"

#: The one function that draws the strip.
_STRIP_FN = "renderFleetStrip"

#: The function that draws the scheduler view out of the read model.
_RENDER_FN = "renderScheduler"

#: The fields of the fleet's reading the parallel-agent readout draws.
_AGENT_LOAD = "agent_load"
_AGENT_LOAD_LABEL = "agent_load_label"

#: The element that carries the parallel-agent number.
_AGENT_COUNT_ID = "scheduler-view-agent-count"

#: The label an operator reads next to the number.
_AGENT_COUNT_LABEL = "并行 Agent"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _source(path: Path) -> str:
    """Return the text of ``path`` as UTF-8.

    ``errors="replace"`` keeps a stray byte from turning a shape gate
    into an unhandled ``UnicodeDecodeError``.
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
    """Return the right-hand side of ``const <name> = ...;``."""
    match = re.search(
        r"\b(?:const|let|var)\s+" + re.escape(name) + r"\s*=\s*([^;]+);",
        body,
    )
    return match.group(1).strip() if match else None


def _element_source(body: str, element_id: str) -> Optional[str]:
    """Return the name of the value written into ``element_id``."""
    match = re.search(
        r"\[\s*\"" + re.escape(element_id) + r"\"\s*,\s*([A-Za-z_$][\w$]*)\s*\]",
        body,
    )
    return match.group(1) if match else None


def _field_of(body: str, element_id: str) -> Optional[str]:
    """Return the fleet field that feeds ``element_id``."""
    value = _element_source(body, element_id)
    if value is None:
        return None
    source = _const_source(body, value)
    if source is None:
        return None
    match = re.search(r"\.([A-Za-z_$][\w$]*)", source)
    return match.group(1) if match else None


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_scheduler_no_longer_requests_system_active() -> None:
    """The scheduler page must not ask the API a second question.

    Two requests are two moments.  A plan may finish between them, and
    the two numbers on screen would then describe two instants — the
    very thing the fleet's reading exists to prevent.

    The read is gone with the function that made it: a function that
    is merely unused still carries the second reading in the page, and
    the next author may call it again.
    """
    source = _source(_APP_JS)

    assert _OLD_READER not in source, (
        f"{_OLD_READER}() still exists. It reads the fleet a second "
        "time, and the two readings are two moments."
    )

    assert _ACTIVE_PATH not in source, (
        f"frontend/app.js still names `{_ACTIVE_PATH}`. The fleet's "
        "block answers the same question out of the read model the "
        "panel already has."
    )

    assert not re.search(
        r"api\(\s*[\"']" + re.escape(_ACTIVE_PATH) + r"[\"']", source
    ), (
        f"frontend/app.js still calls api(\"{_ACTIVE_PATH}\"). The "
        "scheduler page reads one model; the strip is a mapping of it."
    )


def test_the_strip_is_drawn_from_the_state_fleet() -> None:
    """The strip reads the read model's own fleet block.

    The fleet block travels on the same response as the queue and the
    running plans, so the plans on screen and the load beside them are
    described by the same moment.
    """
    body = _function_code(_source(_APP_JS), _RENDER_FN)

    assert _STRIP_FN + "(" in body, (
        f"{_RENDER_FN}() never calls {_STRIP_FN}(), so the capacity rows "
        "are not drawn from the read model."
    )

    assert re.search(
        re.escape(_STRIP_FN) + r"\(\s*[A-Za-z_$][\w$]*\.fleet\s*\)", body
    ), (
        f"{_RENDER_FN}() does not call {_STRIP_FN}() with the read "
        "model's fleet block. The strip is drawn from the one reading "
        "that carries the plan count as well."
    )


def test_the_parallel_agent_number_comes_from_the_fleet() -> None:
    """The number and its unit come out of the same block.

    The load is the fleet's own number of concurrent tasks and
    verification points, and the unit that explains it travels with
    it: a number without its unit is a number the operator has to
    guess at, and a number under the wrong unit is worse.
    """
    body = _function_code(_source(_APP_JS), _STRIP_FN)

    assert _field_of(body, "#" + _AGENT_COUNT_ID) == _AGENT_LOAD, (
        f"the parallel-agent number is not drawn from the fleet's "
        f"`{_AGENT_LOAD}`. It used to be drawn from the count of "
        "entries, which is a different number under the same name."
    )

    unit = _field_of(body, "#scheduler-view-agent-unit")
    assert unit == _AGENT_LOAD_LABEL, (
        f"the parallel-agent unit is not drawn from the fleet's "
        f"`{_AGENT_LOAD_LABEL}`. The unit is the server's, so no "
        "consumer can call the load 「the number of agents」."
    )


def test_the_parallel_agent_element_is_present() -> None:
    """The capacity row must carry the parallel-agent number.

    Without the element there is nowhere to put the number, and without
    the 「并行 Agent」 label the number is a mystery: the row already
    shows 「已用」「共」「队列」, and a fourth bare number would be read
    as another slot counter.
    """
    html = _source(_INDEX_HTML)

    assert _AGENT_COUNT_ID in html, (
        f"frontend/index.html has no `{_AGENT_COUNT_ID}` element, so the "
        "parallel-agent number has nowhere to be written."
    )

    assert _AGENT_COUNT_LABEL in html, (
        f"frontend/index.html never writes 「{_AGENT_COUNT_LABEL}」, so the "
        "number in the capacity row is unlabelled and reads as another "
        "slot counter."
    )


def test_the_strip_is_quiet_and_owns_no_timer() -> None:
    """The strip is a mapping, not a read.

    It paints no error banner over a panel that is otherwise working,
    and it drives no clock of its own: the panel is refreshed by the
    plan's own refresh cycle, and a second timer would mean two clocks
    disagreeing about when the panel was last read.
    """
    body = _function_code(_source(_APP_JS), _STRIP_FN)

    assert "renderSchedulerError" not in body, (
        f"{_STRIP_FN}() calls renderSchedulerError(). That function "
        "paints an error banner over the whole panel; a missing number "
        "in a row must not make a working panel look broken."
    )

    for timer in ("setInterval", "setTimeout"):
        assert timer not in body, (
            f"{_STRIP_FN}() calls {timer}(). The strip rides along with "
            "the panel's refresh; it must not own a timer of its own."
        )
