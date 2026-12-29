"""The scheduler's card detail must be drawn as the backend's sections.

Why this gate exists
--------------------
The detail endpoint answers with a plan's progress in **two** shapes:
the ``lines`` a renderer prints one by one, and the ``sections`` a
panel draws — a status header with a colour and an elapsed time, a
phase banner, a progress bar, the running tasks.

The card used to print the lines and nothing else, so the panel threw
the structure away: a plan's progress bar, its running tasks and its
elapsed time were all there in the answer, and none of them reached
the operator.  The panel is the surface where the plan's state is
read at a glance, so the structure is what it must draw.

Five things are pinned here:

* the detail renderer **reads** the sections, and draws them through
  the section renderer;
* **every** kind the backend produces has a renderer of its own — a
  kind with no renderer is a fact the panel silently drops;
* a kind the panel does **not** know is still drawn, as a generic
  section carrying its own wording — a branch per known kind is not
  enough on its own, because the unknown kind would otherwise leave
  the renderer with nothing said;
* the section's own wording is drawn in **blocks** — the card folds its
  own blocks (the points that are running, the points that finished,
  the points that failed) and the page folds the same ones, so a
  heading that stands on a line of its own opens a fold and the lines
  under it are what the fold holds;
* everything the panel interpolates has been through
  :func:`escapeHtml`, because every one of these values comes from the
  server;
* the **lines are still there**: an answer that carries no sections is
  shown as the paragraphs it has always been, so a backend that has
  not been updated yet does not blank the card.

And two things about the **call sites**, because a renderer nothing
calls is a renderer the operator never sees:

* the open card's reader asks the **detail** endpoint and draws the
  card's sections — the plan's status is a flattened sentence, and it
  throws the plan's structure away;
* the four renderers that draw what the operator sees — the sidebar,
  the card's detail, the card's sections and the progress view — each
  have a call outside their own definition.

The elapsed time has a renderer of its own: a runtime the panel does
not know is said as 「—」, a runtime under a minute in seconds, and a
longer one in minutes and seconds.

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

import pytest


_REPO_ROOT = Path(__file__).resolve().parents[3]
_APP_JS = _REPO_ROOT / "frontend" / "app.js"

#: The function that draws one plan's detail.
_DETAIL_HTML_FUNCTION = "schedulerCardDetailHtml"

#: The function that draws one section of that detail.
_SECTION_HTML_FUNCTION = "schedulerSectionHtml"

#: The function that says how long a run has been going.
_DURATION_FUNCTION = "schedulerFormatDuration"

#: The seven kinds the backend's sections carry.  They arrive in this
#: order — status, phase, task progress, in progress, blocked,
#: verification, failure — and each one says something different, so
#: each one needs a renderer of its own.
_SECTION_KINDS = (
    "status",
    "phase",
    "task_progress",
    "in_progress",
    "blocked",
    "verification",
    "failure",
)

#: The comment that introduces the answer for a kind the panel does
#: not know.  It is where the negative control cuts that answer out —
#: the same shape as the mutation probe that removes it.
_UNKNOWN_KIND_COMMENT = "A kind the panel does not know is still a section"

#: The attribute the generic section carries its kind in.
_LABEL_ATTRIBUTE = 'data-section="'

#: The helpers that draw a section's own wording.  The wording is
#: drawn line by line (``escapeHtmlTextLines``) or grouped into the
#: card's own blocks (``escapeHtmlTextBlocks``) — a heading that
#: stands on a line of its own opens a fold, the way the card folds
#: its own blocks.  Either way the wording comes from the server and
#: is escaped on the way in.
_TEXT_DRAWERS = (
    "escapeHtmlTextLines",
    "escapeHtmlTextBlocks",
)

#: The paragraph a card shows when it has nothing to show at all.
_EMPTY_DETAIL = "这个计划还没有进度信息"

#: The answer for a runtime the panel does not know.
_UNKNOWN_DURATION = "—"

#: The function that asks the open plan how it is doing.  It is the one
#: reader of the plan's detail, and what it draws with is pinned here.
_REFRESH_FUNCTION = "refreshExpandedPlan"

#: The four renderers that draw what the operator sees.  Each of them
#: must be called from somewhere: a renderer nobody calls is a fact the
#: operator never sees, and the code still reads as if it were there.
_VISIBILITY_RENDERERS = (
    "renderSidebar",
    "schedulerCardDetailHtml",
    "schedulerSectionHtml",
    "renderProgressView",
)

#: The renderer that draws the progress view.  It is the plan page's
#: own renderer — the card draws the detail's sections.
_PROGRESS_VIEW_FUNCTION = "renderProgressView"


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
    function no matter what the body contains.  Brace counting would be
    the alternative, and it miscounts the template literals this file
    is full of.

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


def _blanked(source: str, start: int, end: int) -> str:
    """Return ``source[start:end]`` with everything but its newlines blanked.

    The length is kept, so an offset into the blanked text is an offset
    into the original — and a line number is still a line number.
    """
    return "".join(
        char if char == "\n" else " " for char in source[start:end]
    )


def _quoted_end(source: str, start: int, quote: str) -> int:
    """Return the offset just past the quoted string at *start*.

    A backslash escapes the next character, so an escaped quote does
    not end the string.
    """
    index = start + 1
    length = len(source)
    while index < length:
        char = source[index]
        if char == "\\":
            index += 2
            continue
        if char == quote:
            return index + 1
        index += 1
    return length


def _interpolation_end(source: str, start: int) -> int:
    """Return the offset just past the ``{…}`` at *start*.

    The braces are counted, and a string inside the interpolation is
    skipped whole — so a ``}`` that belongs to a string does not close
    the interpolation.
    """
    depth = 0
    index = start
    length = len(source)
    while index < length:
        char = source[index]
        if char in "'\"":
            index = _quoted_end(source, index, char)
            continue
        if char == "`":
            index = _template_end(source, index)
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return index + 1
        index += 1
    return length


def _template_end(source: str, start: int) -> int:
    """Return the offset just past the template literal at *start*.

    A template literal ends at the next unescaped backtick; the
    ``${…}`` interpolations inside it are skipped, because a backtick
    inside one does not end the template.
    """
    index = start + 1
    length = len(source)
    while index < length:
        char = source[index]
        if char == "\\":
            index += 2
            continue
        if char == "`":
            return index + 1
        if char == "$" and index + 1 < length and source[index + 1] == "{":
            index = _interpolation_end(source, index + 1)
            continue
        index += 1
    return length


def _emit_template(source: str, start: int, out: list[str]) -> int:
    """Append the code of the template literal at *start* to *out*.

    The text of the template is a string and is blanked; the ``${…}``
    interpolations are code and are kept.  So a renderer called inside
    an interpolation still counts as a call, and a renderer named in
    the markup does not.
    """
    length = len(source)
    index = start + 1
    text_start = index
    while index < length:
        char = source[index]
        if char == "\\":
            index += 2
            continue
        if char == "`":
            out.append(_blanked(source, text_start, index))
            out.append("`")
            return index + 1
        if char == "$" and index + 1 < length and source[index + 1] == "{":
            out.append(_blanked(source, text_start, index))
            end = _interpolation_end(source, index + 1)
            out.append(source[index + 1 : end])
            index = end
            text_start = index
            continue
        index += 1
    out.append(_blanked(source, text_start, length))
    return length


def _code_only(source: str) -> str:
    """Return *source* with its comments and its strings blanked.

    A renderer's name inside a comment or inside a string is a **word**,
    not a call: the HTML a card carries is markup, and a name written
    in it is not the renderer being drawn.  So the call sites are
    counted on the code alone, and the strings are whitelisted out of
    it.

    The scanner walks the source a character at a time, because the
    cheaper readings get it wrong: an apostrophe in a comment opens a
    "string" that swallows real code, and a ``//`` inside a URL string
    looks like the start of a comment.
    """
    out: list[str] = []
    index = 0
    length = len(source)
    while index < length:
        char = source[index]
        following = source[index + 1] if index + 1 < length else ""
        if char == "/" and following == "/":
            end = source.find("\n", index)
            end = length if end == -1 else end
            out.append(_blanked(source, index, end))
            index = end
            continue
        if char == "/" and following == "*":
            end = source.find("*/", index + 2)
            end = length if end == -1 else end + 2
            out.append(_blanked(source, index, end))
            index = end
            continue
        if char in "'\"":
            end = _quoted_end(source, index, char)
            out.append(_blanked(source, index, end))
            index = end
            continue
        if char == "`":
            index = _emit_template(source, index, out)
            continue
        out.append(char)
        index += 1
    return "".join(out)


def _call_sites(code: str, name: str) -> list[int]:
    """Return the offsets at which *name* is called in *code*.

    The definition is not a call: ``function name(…)`` is where the
    renderer is written down, not where it is used.  So the one match
    the word ``function`` introduces is left out — and only that one,
    so a property called ``function`` does not hide a call.
    """
    pattern = re.compile(r"(?<![\w$.])" + re.escape(name) + r"\s*\(")
    sites: list[int] = []
    for match in pattern.finditer(code):
        before = code[: match.start()]
        if re.search(r"(?<![\w$.])function\s*$", before):
            continue
        sites.append(match.start())
    return sites


def _visibility_call_site_violations(source: str) -> list[str]:
    """Return the visibility renderers that nothing calls.

    A renderer with no call site is a renderer the operator never sees:
    the panel still has it, the code still reads as if the plan's
    progress were on the screen, and nothing says otherwise.  So each
    of the four is asked for a call outside its own definition, and the
    ones that have none are named.
    """
    code = _code_only(source)
    return [
        name
        for name in _VISIBILITY_RENDERERS
        if not _call_sites(code, name)
    ]


def _interpolations(body: str) -> list[str]:
    """Return every ``${…}`` expression in ``body``.

    Only the expressions without a brace of their own are found — an
    interpolation that carries an object literal is not a thing this
    file writes, and a brace-counting regex would misread it.
    """
    return re.findall(r"\$\{([^{}]*)\}", body)


def _base_indent(body: str) -> int:
    """Return the column the function's own statements are written at.

    The body's first line is the ``{`` that opened the function, so it
    is left out of the count; the statements that follow sit one level
    deeper than it, and every branch inside them is deeper again.  A
    return that belongs to the function is written at this column, and
    a return inside a branch is written deeper.
    """
    indents = []
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped or stripped == "{":
            continue
        indents.append(len(line) - len(line.lstrip()))
    assert indents, "the function body carries no statement at all"
    return min(indents)


def _body_with_empty_fallback(body: str) -> str:
    """Return the body with its answer for an unknown kind emptied.

    That answer is the tail of the function — everything from the
    comment that introduces it to the end of the function — so it is
    replaced by a return of an empty string.  This is the shape the
    mutation probe uses: the answer is still there, and it draws
    nothing.
    """
    marker = body.find(_UNKNOWN_KIND_COMMENT)
    assert marker >= 0, (
        "the comment that introduces the answer for an unknown kind is "
        "gone, so the negative control cannot cut that answer out."
    )
    line_start = body.rfind("\n", 0, marker) + 1
    return body[:line_start] + " " * _base_indent(body) + 'return "";\n'


def check_sections_are_read(body: str) -> None:
    """The detail renderer must read the sections and draw them."""
    assert "sections" in body, (
        f"{_DETAIL_HTML_FUNCTION}() never mentions the sections. The "
        "answer carries the plan's structure; a renderer that does not "
        "read it prints the flattened lines and throws the structure "
        "away."
    )
    assert re.search(r"Array\.isArray\([^)]*\.sections[^)]*\)", body), (
        f"{_DETAIL_HTML_FUNCTION}() does not check that the sections are "
        "a list. An answer that carries no sections at all must fall "
        "back to the lines, not raise."
    )
    assert _SECTION_HTML_FUNCTION in body, (
        f"{_DETAIL_HTML_FUNCTION}() does not draw the sections through "
        f"{_SECTION_HTML_FUNCTION}(). Each kind has a renderer of its "
        "own, and the detail renderer is what picks them."
    )


def check_every_kind_has_a_renderer(body: str) -> None:
    """Every kind the backend produces must have a branch of its own."""
    for kind in _SECTION_KINDS:
        assert re.search(r'(kind\s*===\s*|case\s+)"' + re.escape(kind) + r'"', body), (
            f"{_SECTION_HTML_FUNCTION}() has no branch for the "
            f"{kind!r} section. A section with no renderer is a fact "
            "the panel drops on the floor."
        )


def _own_return(body: str, start: int) -> str | None:
    """Return the function's own ``return`` at or after ``start``.

    A return that belongs to the function is written at the function's
    own column; a return inside a branch is written deeper, so the
    depth tells the two apart.  The statement is gathered up to the
    line that closes it, so a return that spans several lines — the
    way the generic section is written — is read whole.

    ``None`` when the function has no return of its own at or after
    ``start``.
    """
    prefix = " " * _base_indent(body)
    lines = body[start:].splitlines()
    for index, line in enumerate(lines):
        if not re.match(re.escape(prefix) + r"return\b", line):
            continue
        statement = [line]
        for follow in lines[index + 1 :]:
            statement.append(follow)
            if follow.rstrip().endswith(";"):
                break
        return "\n".join(statement)
    return None


def check_unknown_kind_has_a_fallback(body: str) -> None:
    """A kind the panel does not know must still be drawn.

    The backend sends the sections it has, and a newer backend may
    send a kind this panel has never heard of.  A branch per known
    kind is not enough on its own: the unknown kind reaches the end
    of the function and falls out of it, so the operator is told
    nothing at all.

    The answer is a return of the function's own — one that is not
    behind another branch — and it draws a generic section: the kind
    it does not know as the section's label, and the wording it was
    sent as the section's text.
    """
    guard_ends = []
    for kind in _SECTION_KINDS:
        match = re.search(r'kind\s*===\s*"' + re.escape(kind) + r'"', body)
        assert match is not None, (
            f"{_SECTION_HTML_FUNCTION}() has no branch for the "
            f"{kind!r} section, so where the known branches end cannot "
            "be told."
        )
        guard_ends.append(match.end())
    last_guard_end = max(guard_ends)

    tail = body[last_guard_end:]

    assert not re.search(r'kind\s*===\s*"', tail), (
        f"{_SECTION_HTML_FUNCTION}() asks which kind it is again after "
        "its last known branch. The answer for a kind the panel does "
        "not know comes after every known branch, not in front of one "
        "of them."
    )

    fallback = _own_return(body, last_guard_end)
    assert fallback is not None, (
        f"{_SECTION_HTML_FUNCTION}() has no answer of its own for a "
        "kind it does not know. Every return it has belongs to a "
        "branch of a kind it knows, so an unknown kind leaves the "
        "function with nothing drawn and nothing said."
    )

    assert "scheduler-detail-section" in fallback, (
        f"{_SECTION_HTML_FUNCTION}() answers an unknown kind with "
        "something that is not a section. An unknown kind is drawn as "
        "a generic section, so the operator still sees it."
    )

    assert _LABEL_ATTRIBUTE in fallback, (
        f"{_SECTION_HTML_FUNCTION}() draws the generic section without "
        "a label. The label is what says which kind the block is."
    )
    value_start = fallback.index(_LABEL_ATTRIBUTE) + len(_LABEL_ATTRIBUTE)
    closing = fallback.find('"', value_start)
    assert closing >= 0, (
        f"{_SECTION_HTML_FUNCTION}() draws the generic section with an "
        "unclosed label."
    )
    value = fallback[value_start:closing]
    assert re.search(r"escapeHtml\(\s*(?:String\(\s*)?kind\s*\)?\s*\)", value), (
        f"{_SECTION_HTML_FUNCTION}() does not label the generic section "
        "with the kind it does not know. The label comes from the "
        "server, so it is escaped on the way in."
    )

    # 2026-12-29: the wording is drawn through the **blocks** helper
    # now — the section's own wording is grouped into the card's own
    # blocks (a heading that stands on its own line opens a fold) and
    # every line under it is escaped on the way in.  The contract this
    # check protects did not change: the generic section still carries
    # the wording it was sent, and that wording still comes from the
    # server escaped — only the helper that draws it is a different
    # one.
    assert any(
        re.search(re.escape(drawer) + r"\(\s*data\.text\s*\)", fallback)
        for drawer in _TEXT_DRAWERS
    ), (
        f"{_SECTION_HTML_FUNCTION}() draws an unknown kind without its "
        "wording. The generic section carries the text it was sent, and "
        "that text comes from the server."
    )


def check_interpolations_are_escaped(body: str) -> None:
    """Every interpolated value must have been through ``escapeHtml``.

    Every value in a section comes from the server — the plan's id,
    the task's title, the failure's reason — so a value that reaches
    ``innerHTML`` verbatim is a script the server (or anything it
    echoes) can run in the operator's browser.
    """
    expressions = _interpolations(body)
    assert expressions, (
        f"{_SECTION_HTML_FUNCTION}() interpolates nothing at all, so the "
        "gate cannot tell whether the values it draws are escaped."
    )
    for expression in expressions:
        assert "escapeHtml(" in expression, (
            f"{_SECTION_HTML_FUNCTION}() interpolates {expression!r} "
            "without escapeHtml(). Every value in a section comes from "
            "the server."
        )


def check_lines_fallback_is_kept(body: str) -> None:
    """The lines must still be drawn when there are no sections."""
    assert "lines" in body, (
        f"{_DETAIL_HTML_FUNCTION}() no longer mentions the lines. An "
        "answer that carries no sections — a backend that has not been "
        "updated yet — would show an empty card."
    )
    assert "<p>" in body, (
        f"{_DETAIL_HTML_FUNCTION}() no longer draws the lines as "
        "paragraphs. The fallback is the paragraphs the card has always "
        "shown."
    )
    assert _EMPTY_DETAIL in body, (
        f"{_DETAIL_HTML_FUNCTION}() no longer says {_EMPTY_DETAIL!r} "
        "when there is nothing at all to show."
    )


def check_duration_is_formatted(body: str) -> None:
    """The runtime must be said the way the card says it."""
    assert _UNKNOWN_DURATION in body, (
        f"{_DURATION_FUNCTION}() does not answer {_UNKNOWN_DURATION!r} "
        "for a runtime it does not know. \"The run has been going for "
        "no time at all\" and \"the panel does not know how long the run "
        "has been going\" are different statements."
    )
    assert "null" in body and "undefined" in body, (
        f"{_DURATION_FUNCTION}() does not treat a missing runtime as an "
        "unknown one. A plan that never started has no runtime, and "
        "that is not the same as a runtime of zero."
    )
    assert "60" in body, (
        f"{_DURATION_FUNCTION}() does not know where the minute is. A "
        "runtime under a minute is counted in seconds and a longer one "
        "in minutes and seconds."
    )
    assert re.search(r'"m\s*"', body), (
        f"{_DURATION_FUNCTION}() has no minutes to answer with."
    )
    assert re.search(r'"s"', body), (
        f"{_DURATION_FUNCTION}() has no seconds to answer with."
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_detail_html_reads_sections() -> None:
    """The detail must be drawn from the sections the answer carries.

    The answer has carried the plan's structure since the detail
    endpoint learned to return it; a renderer that keeps printing the
    flattened lines throws all of it away, and the panel shows a plan's
    progress as a wall of paragraphs.
    """
    body = _function_body(_source(_APP_JS), _DETAIL_HTML_FUNCTION)

    check_sections_are_read(body)


def test_every_section_kind_has_renderer() -> None:
    """Each of the seven kinds must have a renderer of its own.

    The kinds say different things — a status header, a phase banner,
    a progress bar, the running tasks, the blocked tasks, the
    verification round, the failed tasks — and a kind with no renderer
    is a fact the operator never sees.
    """
    body = _function_body(_source(_APP_JS), _SECTION_HTML_FUNCTION)

    check_every_kind_has_a_renderer(body)


def test_section_text_is_escaped() -> None:
    """Everything the panel draws out of a section must be escaped.

    A section carries the plan's id, the task's title, the failure's
    reason — all of them from the server, all of them into
    ``innerHTML``.
    """
    body = _function_body(_source(_APP_JS), _SECTION_HTML_FUNCTION)

    check_interpolations_are_escaped(body)


def test_lines_fallback_kept() -> None:
    """The lines must still be drawn when the answer carries no sections.

    The sections are newer than the lines, and an answer that carries
    only the lines — an older backend, a plan that was never started —
    must still show something.
    """
    body = _function_body(_source(_APP_JS), _DETAIL_HTML_FUNCTION)

    check_lines_fallback_is_kept(body)


def test_duration_formatter() -> None:
    """The runtime must be said the way the card says it.

    A runtime the panel does not know is 「—」, a runtime under a minute
    is counted in seconds, and a longer one in minutes and seconds.
    """
    body = _function_body(_source(_APP_JS), _DURATION_FUNCTION)

    check_duration_is_formatted(body)


def test_unknown_kind_falls_back_to_a_generic_section() -> None:
    """A kind the panel does not know must still be drawn.

    The backend sends the sections it has, and a newer backend may
    send a kind this panel has never heard of.  The panel must not
    drop it on the floor and must not raise: the kind is drawn as a
    generic block carrying its own wording.
    """
    body = _function_body(_source(_APP_JS), _SECTION_HTML_FUNCTION)

    check_unknown_kind_has_a_fallback(body)


def test_the_escaping_gate_has_teeth() -> None:
    """Negative control: an unescaped interpolation must fail.

    The fixture is the section renderer with one escaped value
    unwrapped — everything else is as it is, so a gate that only
    looked for ``escapeHtml`` anywhere in the body would accept it.
    """
    body = _function_body(_source(_APP_JS), _SECTION_HTML_FUNCTION)

    broken = body.replace("escapeHtml(", "rawHtml(", 1)
    assert broken != body, (
        "the fixture no longer unwraps an escaped value, so the negative "
        "control would prove nothing."
    )

    with pytest.raises(AssertionError):
        check_interpolations_are_escaped(broken)


def test_the_duration_gate_has_teeth() -> None:
    """Negative control: a formatter that never says 「—」 must fail.

    The fixture is the runtime formatter with the unknown answer
    removed — the minute boundary and the units are all still there,
    so a gate that only looked for those would accept it.
    """
    body = _function_body(_source(_APP_JS), _DURATION_FUNCTION)

    broken = body.replace(_UNKNOWN_DURATION, "?")
    assert broken != body, (
        "the fixture no longer removes the unknown answer, so the "
        "negative control would prove nothing."
    )
    assert _UNKNOWN_DURATION not in broken, (
        "the fixture still answers an unknown runtime with the dash, so "
        "the negative control would prove nothing."
    )

    with pytest.raises(AssertionError):
        check_duration_is_formatted(broken)


def test_the_unknown_kind_fallback_gate_has_teeth() -> None:
    """Negative control: a fallback that draws nothing must fail.

    The fixture is the section renderer with its answer for an unknown
    kind reduced to an empty string — every known branch is still
    there, so a gate that only counted the branches would accept it.
    """
    body = _function_body(_source(_APP_JS), _SECTION_HTML_FUNCTION)

    broken = _body_with_empty_fallback(body)
    assert broken != body, (
        "the fixture no longer empties the answer for an unknown kind, so "
        "the negative control would prove nothing."
    )

    with pytest.raises(AssertionError):
        check_unknown_kind_has_a_fallback(broken)


def test_refresh_expanded_plan_renders_detail_sections() -> None:
    """The open card must be drawn from the detail endpoint's sections.

    The card is where the plan's state is read at a glance, and the
    detail endpoint answers with the plan's **structure** — a status
    header with a colour and an elapsed time, a phase banner, a
    progress bar, the running tasks.  A reader that asks the plan's
    status instead throws that structure away and prints a flattened
    sentence in its place: the panel draws less than the answer
    carries, and the plan's progress bar, its running tasks and its
    elapsed time never reach the operator.

    So the reader asks the **detail** endpoint and draws its sections
    through the card's own renderer.
    """
    body = _function_body(_source(_APP_JS), _REFRESH_FUNCTION)

    assert f"{_DETAIL_HTML_FUNCTION}(" in body, (
        f"{_REFRESH_FUNCTION}() does not draw the card's detail through "
        f"{_DETAIL_HTML_FUNCTION}(). The answer carries the plan's "
        "structure, and the card is what draws it."
    )

    assert "/scheduler/plan/" in body, (
        f"{_REFRESH_FUNCTION}() does not ask the scheduler's detail "
        "endpoint. The plan's status is a flattened sentence; the detail "
        "is the plan's sections."
    )

    assert "/detail" in body, (
        f"{_REFRESH_FUNCTION}() does not ask for the detail. The sections "
        "come from the detail endpoint and from nowhere else."
    )

    assert f"{_PROGRESS_VIEW_FUNCTION}(" not in body, (
        f"{_REFRESH_FUNCTION}() still draws the progress view. The card "
        "is the plan's sections; the progress view is the plan page's "
        "own renderer, and it lays out a different answer."
    )


def test_visibility_renderers_have_call_sites() -> None:
    """Every visibility renderer must be called from somewhere.

    A renderer nobody calls is a fact the operator never sees.  The
    panel still has it, the code still reads as if the plan's progress
    were on the screen, and nothing says otherwise — the gap is only
    visible to somebody who goes looking for it, which is exactly how
    the card's own renderer ended up as dead code while the plan's
    sections were quietly missing.

    So each of the four renderers must have a call outside its own
    definition.  A name inside a comment or inside a string is a word,
    not a call, and does not count.
    """
    violations = _visibility_call_site_violations(_source(_APP_JS))

    assert violations == [], (
        "these visibility renderers have no call site: "
        + ", ".join(violations)
        + ". A renderer nobody calls is a renderer the operator never "
        "sees."
    )


def test_liveness_gate_rejects_a_renderer_without_call_sites() -> None:
    """Negative control: a renderer nobody calls must be named.

    The fixture is the source with one renderer's **call** cut out and
    its definition left alone — so a scan that counted the definition
    as a call would accept it, and the gate would prove nothing.

    The fixture is a string in memory: the file on disk is not
    touched.
    """
    source = _source(_APP_JS)

    pattern = re.compile(
        r"(?<!function\s)" + re.escape(_DETAIL_HTML_FUNCTION) + r"\("
    )
    assert pattern.search(source), (
        "the fixture no longer finds a call of "
        f"{_DETAIL_HTML_FUNCTION}(), so the negative control would prove "
        "nothing."
    )

    broken = pattern.sub("cut(", source)

    assert f"{_DETAIL_HTML_FUNCTION}(" in broken, (
        "the fixture cut the definition as well, so the negative control "
        "would prove nothing."
    )

    violations = _visibility_call_site_violations(broken)

    assert violations, (
        "a renderer with no call site was not named, so the liveness gate "
        "cannot fail."
    )
    assert _DETAIL_HTML_FUNCTION in violations, (
        f"{_DETAIL_HTML_FUNCTION}() has no call site in the fixture, but "
        f"the scan named {violations!r} instead."
    )
