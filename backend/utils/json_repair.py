"""LLM JSON repair helper.

Background
----------
``coding_tool.query_json`` and ``self_review._parse_llm_response`` both
grok an LLM response via a bracket-extraction idiom::

    start = text.find('{')
    end = text.rfind('}') + 1
    parsed = json.loads(text[start:end])

This handles "JSON wrapped in conversational prose" but **not** the
common failure mode where the LLM output was truncated mid-way (e.g.
``max_tokens`` wall or provider-side output cap). A truncated reply
often looks like::

    {"findings": [{"severity": "high", "finding": "前置条件：任务 1、

…with the closing brace, the closing quote, and the closing array
all missing. The bracket-extraction idiom happily returns this
fragment, ``json.loads`` raises ``JSONDecodeError``, and the caller
treats the entire stage as failed.

This module provides a tolerant parser that, on parse failure, tries
to repair the truncated JSON by walking the partial token stream and
closing the unterminated bracket context (``{`` / ``[`` / ``"``).
The repair is conservative — it never invents data, only adds
closing punctuation. If repair succeeds, the parsed dict reflects
exactly what the LLM emitted; if it fails, the caller still gets a
``JSONDecodeError`` and can decide whether to retry, fall back, or
propagate.

Design choices
--------------
* We deliberately do NOT swap providers here. Provider-fallback on
  transient JSON failures is a separate concern (see
  ``coding_tool``'s timeout-retry path); this module's job is to
  make the most of one provider's reply before giving up.
* We DO preserve ``atomic_write_json`` at the persistence layer
  (see ``utils.atomic_io``) — even if repair yields a valid dict,
  the write is still atomic; torn writes never reach disk.

Usage::

    from utils.json_repair import parse_llm_json

    parsed = parse_llm_json(llm_reply)  # raises JSONDecodeError on hard failure

    # With fallback:
    parsed = parse_llm_json(llm_reply, fallback={"findings": []})
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple


# v20 (ported from a sibling checkout commit 10f0df2): strip raw
# control characters from the LLM reply BEFORE any other parsing step.
#
# In M1 interactive mode the LLM sometimes echoes raw binary file
# content (e.g. ``Read`` tool output for a non-UTF-8 file) into the
# JSON response, raising ``Invalid control character`` on
# ``json.loads``. Python rejects unescaped control characters in
# string values. Strip ALL control characters (chr 0-31 except
# ``\t \n \r``, plus 0x7f DEL) so the JSON parses cleanly.
#
# This is conservative — the LLM is supposed to emit valid UTF-8
# JSON, so any control character that survived is a side effect of
# the tool chain, not intentional data.
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


#: The characters that may legally follow a backslash inside a JSON
#: string.  A backslash in front of anything else is an escape sequence
#: JSON does not define, and ``json.loads`` refuses the whole document
#: over it ("Invalid \\escape").
#:
#: ``\\`` is on the list, which is why the scan below works on
#: *two-character units* rather than on single characters: the escaped
#: backslash of ``"x\\\\y"`` is one unit and must stay one unit, or the
#: letter after it would be read as a lead character of its own.
_LEGAL_JSON_ESCAPE_LEADS: frozenset[str] = frozenset('"\\/bfnrtu')


def _strip_invalid_json_escapes(text: str) -> str:
    """Delete the backslash of an escape sequence JSON does not define.

    An LLM that answers with a Markdown-flavoured string writes escapes
    JSON has no word for — ``\\``` inside a JSON string, for instance.
    The document is then *not* JSON, and ``json.loads`` refuses it with
    "Invalid \\escape", so a verdict the model did write is lost to a
    punctuation slip.

    The repair is deliberately narrow:

    * the text is scanned **two characters at a time** — a backslash
      and the character it escapes are one unit;
    * a unit whose lead character is legal (``"``, ``\\``, ``/``,
      ``b``, ``f``, ``n``, ``r``, ``t``, ``u``) is kept verbatim, so
      ``"x\\\\y"`` survives as ``"x\\\\y"`` and not as ``"x\\y"``;
    * any other unit loses **only** its backslash — the character that
      followed it stays, because that character is the payload's, not
      the escape's.

    Nothing is invented and nothing is dropped but a backslash that
    escaped nothing.  A trailing backslash has no unit to be part of
    and is kept as it is: a truncated reply is the repair walker's
    business (``_try_repair_truncated_json``), not this function's.
    """
    if "\\" not in text:
        return text

    out: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char != "\\":
            out.append(char)
            index += 1
            continue
        if index + 1 >= length:
            # A backslash at the very end has nothing to escape.
            out.append(char)
            index += 1
            continue
        following = text[index + 1]
        if following in _LEGAL_JSON_ESCAPE_LEADS:
            out.append(char)
            out.append(following)
            index += 2
            continue
        # An illegal escape unit: the backslash goes, the character it
        # escaped stays.
        out.append(following)
        index += 2
    return "".join(out)


def _strip_control_characters(text: str) -> str:
    """Remove raw control characters from the LLM reply.

    Preserves ``\\t`` / ``\\n`` / ``\\r`` (legal in escaped JSON
    strings); strips every other byte in the 0x00-0x1f and 0x7f
    ranges. See the ``_CONTROL_CHARS_RE`` comment above for the
    rationale.
    """
    return _CONTROL_CHARS_RE.sub("", text)


def _strip_code_fence(text: str) -> str:
    """Remove surrounding Markdown code-fence markers if present.

    Recognises the ``\\`\\`\\`json ... \\`\\`\\`` and bare
    ``\\`\\`\\` ... \\`\\`\\`` forms, with optional prose on either
    side. Other shapes are passed through unchanged.

    Bug fix 2026-08-14 (smoke test): the original implementation
    scanned the entire text for the first `` ``` `` and treated it
    as a fence opener, then matched it to the *next* `` ``` ``.
    That was wrong when the JSON document itself contains `` ``` ``
    inside a string field (LLMs routinely emit Markdown-fenced
    examples inside ``description`` strings, e.g.
    ``"## 输入示例\n```json\n{...}\n```"``). The second `` ``` ``
    then became the "closer", and everything between the LLM's
    opening ``{`` and the *next* string-internal `` ``` `` was
    dropped — producing the empty / truncated parse failures seen
    by ``tasks_generator.query_json``.

    Fix: only strip fences when the first `` ``` `` appears *before*
    the first ``{`` / ``[`` in the text. If the JSON starts first,
    any `` ``` `` in the body is by definition inside a string and
    must be left alone. This matches the LLM convention of
    prose-then-fence (``"Here's the plan:\n```json\n{...}\n```"``)
    and rejects the broken JSON-then-fence case.
    """
    stripped = text.strip()
    if "```" not in stripped:
        return text

    # Find the first code fence and the matching closing fence.
    first = stripped.find("```")
    if first == -1:
        return text

    # Bug fix (2026-08-14): if the first JSON opener (``{`` / ``[``)
    # appears BEFORE the first `` ``` ``, the fence opener is inside
    # the JSON (in a string field) — leave the text alone and let
    # ``_extract_json_slice`` walk past it via ``raw_decode``.
    json_opener_idx = stripped.find("{")
    if json_opener_idx == -1:
        json_opener_idx = stripped.find("[")
    if json_opener_idx != -1 and first > json_opener_idx:
        # The JSON opens before the first fence marker — the fence
        # is part of the JSON document, not a wrapping construct.
        return text

    # Skip the opening fence and its optional language tag.
    body_start = first + 3
    # Advance past the language tag (e.g. "json") on the same line.
    nl = stripped.find("\n", body_start)
    if nl == -1:
        # Single-line fenced block — treat the rest as the body.
        body_start = body_start
    else:
        body_start = nl + 1

    # Find the closing fence.
    closing = stripped.find("```", body_start)
    if closing == -1:
        # Unterminated fence — best-effort: return everything after
        # the opening fence, stripped.
        return stripped[body_start:].strip()

    return stripped[body_start:closing].strip()


def _scan_malformed_value_span(
    text: str,
    opener_pos: int,
) -> Optional[Tuple[int, int]]:
    """Bracket-match the value that starts at ``opener_pos``.

    The scan is string- and escape-aware: a ``{`` inside a JSON string
    belongs to the string, and a ``\\"`` does not close it. All three
    bracket characters take part in the depth count.

    Args:
        text: The whole text the value lives in.
        opener_pos: Index of the ``{`` / ``[`` the value starts with.

    Returns:
        ``(start, end)`` — the half-open range of the value (``end``
        exclusive) — when the brackets balance out. ``None`` when they
        never do: the value runs off the end of the reply, which is the
        truncation case and keeps its own handling.
    """
    depth = 0
    in_string = False
    escape_next = False
    i = opener_pos
    n = len(text)
    while i < n:
        ch = text[i]
        if escape_next:
            escape_next = False
            i += 1
            continue
        if in_string:
            if ch == "\\":
                escape_next = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            i += 1
            continue
        if ch == "{" or ch == "[":
            depth += 1
            i += 1
            continue
        if ch == "}" or ch == "]":
            depth -= 1
            i += 1
            if depth == 0:
                return (opener_pos, i)
            continue
        i += 1
    return None


def _extract_json_slice(text: str) -> Optional[str]:
    """Locate the first complete JSON object/array in ``text``.

    Uses :func:`json.JSONDecoder.raw_decode` to walk past the first
    *complete* top-level value. The earlier implementation looked
    for the first ``{`` (or ``[``) up to the last ``}`` / ``]``,
    which concatenated multiple top-level objects when the LLM
    emitted something like ``{"a":1}{"b":2}`` and then raised
    ``JSONDecodeError: Extra data`` — the parser saw valid JSON
    followed by trailing garbage.

    Two modes:

    * **Closed** (no truncation): the decoder walks past the
      first complete object; trailing content is silently dropped.
      Handles "JSON wrapped in conversational prose" and
      "primary-JSON + trailing-JSON" by keeping only the first.

      Every position of the opener is tried (not just the first
      one), and the ``{`` pass runs to exhaustion before the ``[``
      pass starts — so an object further down the text wins over an
      array earlier in it, even when the earlier array is a
      decodable value.

    * **Open-ended** (likely truncation): if no closing bracket
      exists but a bracket opener does, returns the substring
      from the opener to the end of ``text``. The repair walker
      then closes the bracket/quote stack.

    A value that is malformed but *complete* — its brackets balance,
    its syntax does not — is not a candidate at all: the openers
    inside it are fragments of a broken document, and handing one of
    them back would report a nested fragment as a successful parse.
    Such a value is bracket-matched and its range is skipped; when
    nothing else parses, the open-ended path above takes over and the
    caller sees the real ``JSONDecodeError``.
    """
    decoder = json.JSONDecoder()
    # Ranges of values whose syntax is broken. An opener that sits
    # inside one of them cannot start a top-level value of its own — it
    # is a fragment of a malformed document — so it is not tried as a
    # candidate. Without this, a malformed top-level object hands back
    # a nested fragment of itself: the literal ``[]`` of a
    # ``"requirement_deviations": []`` field, for instance, which then
    # parses into an empty list and hides the real failure.
    malformed_spans: List[Tuple[int, int]] = []

    def _in_malformed_span(pos: int) -> bool:
        return any(start <= pos < end for start, end in malformed_spans)

    # Try to find a complete top-level value anywhere in the text.
    #
    # Every *position* of the opener is tried, in order of appearance
    # — not just the first one. The first ``{`` in an LLM reply is
    # often a pseudo-object quoted in prose (e.g. ``{round,
    # round_source}``) and the first ``[`` is often a literal empty
    # array in a Markdown table (e.g. ``(missing `[]`, extra
    # `[]`)``). Under the old "first occurrence only" rule the
    # pseudo-object failed to decode, the fallback latched onto the
    # empty array, and the caller got ``[]`` instead of the real
    # verdict object that appeared further down the reply.
    #
    # ``{`` is still preferred over ``[``: the whole ``{`` pass runs
    # to exhaustion before the ``[`` pass starts, so a decodable
    # object anywhere in the text beats an array.
    for opener in ("{", "["):
        start = 0
        while True:
            opener_pos = text.find(opener, start)
            if opener_pos == -1:
                break
            if _in_malformed_span(opener_pos):
                # This opener sits inside a value that is already known
                # to be malformed — it is a nested fragment of it, not a
                # top-level value of its own. Decoding it would hand
                # back part of the broken document and report it as a
                # successful parse.
                start = opener_pos + 1
                continue
            try:
                obj, end = decoder.raw_decode(text, opener_pos)
                return text[opener_pos:end]
            except json.JSONDecodeError as exc:
                # A failure *at* the end of the text (or an unterminated
                # string) means the value that starts here runs off the
                # end of the reply — it is truncated, not merely
                # malformed. Everything after this point is *inside*
                # that truncated value, so scanning further positions
                # would hand back a nested fragment (e.g. the inner
                # ``{"severity": "low", ...}`` of a truncated
                # ``{"findings": [ ... ``). Stop here and let the
                # open-ended (repair) path below close the value.
                if exc.pos >= len(text) or exc.msg.startswith("Unterminated string"):
                    break
                # The value that starts here is malformed but complete:
                # it closes its brackets, it just cannot be decoded.
                # Bracket-match it and remember the range, so the
                # openers inside it are not mistaken for top-level
                # values of their own. A value that never balances is
                # left unregistered — that is the truncation case
                # above, and it must keep its existing handling.
                span = _scan_malformed_value_span(text, opener_pos)
                if span is not None:
                    malformed_spans.append(span)
                    start = max(opener_pos + 1, span[1])
                    continue
                start = opener_pos + 1

    # No complete value parsed. Try open-ended (truncation case).
    for opener in ("{", "["):
        opener_pos = text.find(opener)
        if opener_pos != -1:
            return text[opener_pos:]
    return None


def _try_repair_truncated_json(text: str) -> Optional[str]:
    """Best-effort repair of an LLM reply that was truncated mid-token.

    Strategy:

    1. Try ``json.loads`` straight. If it works, return as-is.
    2. Otherwise walk ``text`` character-by-character with an escape-
       aware state machine (string context + bracket stack). At the
       end-of-input, close any open string and any open brackets,
       and inject ``null`` if the last non-whitespace char was a
       dangling key separator ``:`` (Python's JSON parser rejects
       ``{"a":}``).
    3. Try parsing the result. If it still fails, trim trailing
       partial tokens (where JSON would expect punctuation like
       ``,`` ``:`` or whitespace) and retry, up to 4 trims.

    Returns the repaired string or ``None`` if no parseable
    fragment can be recovered (e.g. structural corruption deep
    inside a string literal).

    Conservative: the only data this function invents is a single
    ``null`` value when the LLM emitted a key separator with no
    value. Otherwise it only adds closing punctuation or trims
    partial tokens at the tail.
    """
    # Step 1: already valid?
    try:
        json.loads(text)
        return text
    except json.JSONDecodeError:
        pass

    # Step 2: walk + close open contexts (handles dangling colon).
    candidate = _close_open_contexts(text)

    # Step 3: parse; if it still fails, trim trailing partial tokens.
    for _ in range(4):
        try:
            json.loads(candidate)
            return candidate
        except json.JSONDecodeError:
            if len(candidate) < 2:
                break
            candidate = candidate[:-1]

    return None


def _close_open_contexts(text: str) -> str:
    """Append the closing punctuation that ``text`` is missing.

    Scans ``text`` to determine the unterminated bracket/quote state
    at the end-of-string, then appends the right number of ``"``,
    ``]``, ``}`` in LIFO order.

    Note on dangling colons: Python's ``json`` parser rejects
    ``{"a":}`` (a key with no value), so this function also appends
    a ``null`` placeholder whenever the last non-whitespace token
    is a key separator ``:``. This is the only place the walker
    invents data; without it, short-form truncations like
    ``{"findings":`` cannot be repaired.
    """
    open_stack: list[str] = []
    in_string = False
    escape_next = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if escape_next:
            escape_next = False
            i += 1
            continue
        if in_string:
            if ch == "\\":
                escape_next = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            i += 1
            continue
        if ch == "{":
            open_stack.append("}")
            i += 1
            continue
        if ch == "[":
            open_stack.append("]")
            i += 1
            continue
        if ch == "}" or ch == "]":
            if open_stack and open_stack[-1] == ch:
                open_stack.pop()
            i += 1
            continue
        i += 1

    # Build the closing suffix.
    suffix_parts: list[str] = []
    # If we ended inside an unterminated string, close it.
    if in_string:
        suffix_parts.append('"')

    # If the last non-whitespace char BEFORE our new suffix is a
    # dangling punctuation (``:`` needs a value, ``,`` would be
    # followed by an element that never came), handle it:
    #   * ``:`` → inject ``null``
    #   * ``,`` → drop it (no element to follow)
    # Python's JSON parser rejects both raw.
    if not in_string:
        last_non_ws = ""
        for ch in reversed(text):
            if not ch.isspace():
                last_non_ws = ch
                break
        if last_non_ws == ":":
            suffix_parts.append("null")
        elif last_non_ws == ",":
            # Strip the trailing comma from ``text`` before
            # appending the closing suffix.
            text = text.rstrip().rstrip(",").rstrip()

    suffix_parts.extend(reversed(open_stack))
    return text + "".join(suffix_parts)


def parse_llm_json(
    text: str,
    fallback: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Parse an LLM JSON reply, attempting local repair on failure.

    Behaviour matrix:

    ============  ===========  =========  ===========
    input         boundaries?  parse OK?  result
    ============  ===========  =========  ===========
    valid JSON    yes          yes        parsed dict
    prose-wrapped yes          yes        parsed dict
    truncated     yes          no         repair → parsed dict
    unrepairable  yes          no         raise JSONDecodeError
    no boundaries  no          n/a        raise JSONDecodeError
    empty         n/a          n/a        raise JSONDecodeError
    ============  ===========  =========  ===========

    Args:
        text: The raw LLM reply (string).
        fallback: Optional default to return instead of raising when
            repair fails. Use sparingly — silent fallbacks can mask
            real LLM regressions.

    Returns:
        The parsed dict.

    Raises:
        json.JSONDecodeError: when the input is empty, lacks any
            JSON-shaped region, or cannot be repaired back into a
            valid JSON document.
        ValueError: when the input is not a string.
    """
    if not isinstance(text, str):
        raise ValueError(f"parse_llm_json: expected str, got {type(text).__name__}")

    # v20: strip raw control characters before any other parsing step
    # so a stray ``\x00`` from a binary Read doesn't crash ``json.loads``.
    text = _strip_control_characters(text)
    stripped = _strip_code_fence(text)
    # A JSON string may not carry an escape sequence JSON does not
    # define, and one such backslash costs the whole document. The
    # cleaning is parse-only and conservative: it drops a backslash
    # that escapes nothing and leaves every legal escape unit — the
    # escaped backslash of ``"x\\\\y"`` included — exactly as it was.
    # Legal JSON cannot hold an illegal escape, so a legal document
    # comes out of this step byte for byte unchanged.
    cleaned = _strip_invalid_json_escapes(stripped)
    slice_ = _extract_json_slice(cleaned)
    if slice_ is None:
        if fallback is not None:
            return fallback
        raise json.JSONDecodeError(
            "no JSON object / array boundaries found", text, 0
        )

    try:
        return json.loads(slice_)
    except json.JSONDecodeError:
        repaired = _try_repair_truncated_json(slice_)
        if repaired is not None:
            try:
                return json.loads(repaired)
            except json.JSONDecodeError:
                pass
        if fallback is not None:
            return fallback
        # Re-raise the original (not the repaired) error — its
        # ``pos`` points at where the LLM truncated, which is the
        # most actionable diagnostic.
        raise