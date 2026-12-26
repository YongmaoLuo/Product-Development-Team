"""The frontend must not carry a second phase table of its own.

Why this gate exists
--------------------
The visibility of a plan is decided in **one** place: the server's
``backend/plan_visibility.py``.  ``sidebar_visible()`` answers whether a
plan belongs in the sidebar, ``scheduler_span()`` answers which group a
scheduler card belongs to, and ``detail_contract()`` answers what the
expanded card says.  The scheduler panel draws what the server sends it:
the span of a card is the server's word, not the page's.

The page used to answer a second time.  ``SCHEDULER_TERMINAL_PHASES``
was the page's own list of "the phases that are over", and
``renderSchedulerTerminalPlans()`` used it to decide which plans were
drawn in a terminal block of their own — a block the server's read model
does not have, in a place the markup does not have either.  The third
span, ``terminal``, was in the page's ``SCHEDULER_SPAN_ORDER`` and in
the list's ``data-span-order`` attribute as well.

That was a **second answer to the same question**, and it answered it
differently from the server: the server says "a plan that is over and
done has no group — it is simply not drawn" (``backend/plan_visibility.py``,
``scheduler_span``), while the page said "a plan that is over is drawn
in a group of its own".  Two answers to one question is how the sidebar, the
scheduler and the detail card came to disagree in the first place.

The rule has moved on since: the server now sends the groups it draws
the cards in — ``running``, ``queued`` and ``attention``, the last one
for the plans that did not finish successfully and that the operator
has to deal with — plus ``finished``, for the plans that finished
successfully and are still recent enough to be worth remembering.
The page still keeps no table of its own, and it still names the groups
the server sends and nothing else.  What the page may **not** do is
count them in prose: how many groups the panel has is the server's
answer, and a comment that says it is a second answer to that question
too.

The rule
--------
* ``frontend/app.js`` declares **no** phase→visibility / phase→group
  table of its own: no ``SCHEDULER_TERMINAL_PHASES``, no
  ``renderSchedulerTerminalPlans()``, no ``loadSchedulerTerminalPlans()``
  and no ``schedulerPlanPhase()``.
* The page asks **no** membership question about a phase: there is no
  ``phase in {...}`` and no ``set.has(phase)`` anywhere in it.  A
  membership question is a decision; the decision belongs to the server.
* The span vocabulary of the page is **exactly** the server's groups —
  ``running``, ``queued``, ``attention`` and ``finished`` — in the
  script's ``SCHEDULER_SPAN_ORDER`` and in the list's ``data-span-order``.
  One span too many is a group the server never sends; one too few is a
  plan the panel cannot place.
* The page does not read the terminal listing (``/plans?
  include_terminal=true``) any more: the scheduler panel consumes the
  read model the server sends it, and nothing else.
* The **stylesheet** styles the server's groups and no other: the
  set of ``[data-span="..."]`` selectors it holds is exactly
  ``running``, ``queued``, ``attention`` and ``finished``.  The quote
  style is not part of the contract — ``[data-span='terminal']`` names a
  group just as much as ``[data-span="terminal"]`` does.  Neither is the
  way the value is written: an unquoted ``[data-span=terminal]`` and a
  case-flagged ``[data-span="terminal" i]`` name it just as much.
* No comment in the three frontend files may **count** the groups: a
  comment that says ``three groups``, ``third group`` or ``三组`` claims
  something about the panel's shape, and that shape is the server's
  answer.  A prose claim is a second answer — it is right until the
  server sends a group the page has not heard of, and nobody notices
  the day it stops being right.  So the page **names** the groups it
  handles and says nothing about how many there are.
* A comment may **deny** the claim, and only a real denial counts.
  The denial has to be in the same sentence and before the claim it
  denies, and one denial covers one claim — a sentence that denies one
  claim and then makes another does not get the second one for free.
  The ``terminal``-next-to-a-grouping-word check follows the same rule
  with the relation in mind: there the denial has to sit between the
  two words, because what is denied is the relation between them.
  The denial is counted **per sentence** as well: every sentence of the
  comment that names a group has to deny it.  A comment that denies the
  relation in one sentence and states it in the next has not denied
  anything — "the terminal state is not a group.  But it is a group of
  its own." is a claim, not a denial.
* The **action** matrix stays: ``SCHEDULER_ACTIONS_BY_PHASE`` and
  ``SCHEDULER_ACTION_LABEL_BY_PHASE`` say which buttons a plan's phase
  offers and how they read.  That is a phase→*command* mapping, not a
  phase→*visibility* mapping, and the buttons on a failed plan depend on
  it.  This gate must not become a licence to delete it.

Scan target
-----------
``frontend/app.js``, ``frontend/index.html`` and ``frontend/style.css``,
read as source.  This is a shape gate, like the rest of
``static_gates/``: it runs on a plain Python environment with no JS
toolchain, so it pins the contract in the source rather than executing
the page.

The review queue has three kinds of waiting item of its own (a pull
request to merge, a HITL decision, an approval) and it draws them in
three containers of its own.  That is the review queue's business:
this gate forbids a third **group of scheduler cards**, not a third
container anywhere on the page.  Its prose says "three kinds of
waiting item" and not "three groups", so the two never read as the
same thing.
"""

from __future__ import annotations

import re
from pathlib import Path


_REPO_ROOT = Path(__file__).resolve().parents[3]
_APP_JS = _REPO_ROOT / "frontend" / "app.js"
_INDEX_HTML = _REPO_ROOT / "frontend" / "index.html"
_STYLE_CSS = _REPO_ROOT / "frontend" / "style.css"

#: The three frontend files this gate reads.  The stylesheet is in the
#: scan because a third span can be written down as a **rule** just as
#: easily as it is written down in the script: the card's ``data-span``
#: attribute is the server's word and the page writes it out unfiltered,
#: so a rule that names a third span is live the moment the server
#: sends one.
_FRONTEND_FILES = (_APP_JS, _INDEX_HTML, _STYLE_CSS)

#: The symbols that made the page a second answer to "is this plan still
#: in play?".  None of them may come back.
_REMOVED_SYMBOLS = (
    "SCHEDULER_TERMINAL_PHASES",
    "renderSchedulerTerminalPlans",
    "loadSchedulerTerminalPlans",
    "schedulerPlanPhase",
)

#: The groups the server sends.  The list is **exactly** these: one
#: more is a group the server never sends, one fewer is a plan the
#: panel cannot place.
_SPANS = ("running", "queued", "attention", "finished")

#: The attribute selector that names a card's span, in every spelling
#: CSS allows.  The value may be unquoted, single-quoted or
#: double-quoted, and the whole selector may carry the
#: case-insensitivity flag.  The operator is captured rather than
#: assumed, so a **matching** operator (``~=``, ``*=``, ``^=``, ``$=``,
#: ``|=``) — which asks whether the value contains a word among a list
#: — is not read as a span declaration.
_SPAN_SELECTOR = re.compile(
    r"\[\s*data-span\s*(?P<operator>[~^$*|]?=)\s*"
    r"(?P<value>\"[^\"]*\"|'[^']*'|[^\s\]\"']+)\s*"
    r"(?P<flags>[iIsS]?)\s*\]",
    re.IGNORECASE,
)

#: The membership questions that would make the page decide again.  Both
#: are matched against the whole file, so a decision written in any
#: shape is caught — not only the one this gate was written for.
_PHASE_MEMBERSHIP_PATTERNS = (
    (r"\.has\(\s*phase\s*\)", "set.has(phase)"),
    (r"\bphase\s+in\s*[\[{(]", "phase in {...}"),
)

#: The words a comment uses when it talks about a **group** of things:
#: the groups the scheduler's cards are drawn in.  ``terminal`` next to
#: one of them is a third group by name — the execution's terminal
#: phases, the terminal report and a plan's terminal state are said
#: without any of these words, so they are left alone.
_GROUPING_WORDS = ("group", "block", "span", "组")

#: The claims that **count** the groups.  ``three groups`` is the
#: shape the stylesheet used; the rest are the shapes the same claim
#: takes in prose.
#:
#: Counting the groups is the page's claim about the panel's shape,
#: and that shape is the server's answer.  The page names the groups
#: it handles — running, queued, attention, finished — and says nothing
#: about how many there are.
_GROUP_COUNT_CLAIMS = (
    r"three\s+groups",
    r"third\s+group",
    r"third\s+span",
    r"三组",
)

#: The negations that turn a claim into the opposite of one.  "A plan
#: that is over is not drawn in a third group" is the contract itself,
#: not a breach of it.  A bare ``no`` is a negation too — "there is no
#: third group of spans" denies the claim without a verb to lean on —
#: and so are ``nor`` and ``neither``.
_NEGATION = re.compile(
    r"\b(not|never|without|no|nor|neither)\b|不再|没有|不是", re.IGNORECASE
)

#: The end of a sentence, in the punctuation the three files use.
_SENTENCE_END = re.compile(r"[.;!?。；！？]")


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


def _span_order(source: str) -> tuple[str, ...]:
    """Return the spans ``SCHEDULER_SPAN_ORDER`` holds, in order.

    Raises :class:`AssertionError` when the declaration is absent, so a
    rename fails loudly instead of matching nothing and passing.
    """
    match = re.search(
        r"const\s+SCHEDULER_SPAN_ORDER\s*=\s*\[([^\]]*)\]", source
    )
    assert match is not None, (
        "frontend/app.js declares no SCHEDULER_SPAN_ORDER. The panel "
        "draws the groups the server sends, and the order it draws them "
        "in is a name of its own."
    )
    return tuple(re.findall(r"[\"']([^\"']+)[\"']", match.group(1)))


def _markup_span_order(html: str) -> tuple[str, ...]:
    """Return the spans the plan list's ``data-span-order`` holds.

    Raises :class:`AssertionError` when the attribute is absent, so a
    list that no longer says which groups it holds fails loudly instead
    of matching nothing and passing.
    """
    match = re.search(r"data-span-order\s*=\s*\"([^\"]*)\"", html)
    assert match is not None, (
        "frontend/index.html has no data-span-order. The plan list has "
        "to say which groups it holds and in what order."
    )
    return tuple(match.group(1).split())


def _comments(text: str, path: Path) -> list[tuple[int, str]]:
    """Every comment in ``text``, as ``(offset, block)``.

    The block comments of the stylesheet, the markup comments of the
    page and the block comments of the script are read the same way.
    The script's line comments are read as **runs**: a paragraph of
    them is one comment, and a claim is often spread over several of
    its lines — "the stylesheet tells the / three groups apart by it"
    is one sentence, not two.

    A comment at the **end** of a line is a comment too, and it is in
    the scan surface: ``const a = 1; // the three groups are told
    apart`` says what the same words say on a line of their own.  A
    trailing comment joins the run of its neighbours, so a claim split
    across a line of code and a trailing comment is still one claim.

    That holds for every line of code, and a line that ends in an
    update operator is one of them: ``cursor++ / 2; // the three
    groups`` carries a comment like any other line, because a postfix
    update ends in a finished value and the ``/`` after it divides.
    The comment after the division is read like the comment after a
    plain value.

    A ``//`` inside a string literal or a regular expression literal
    is not a comment: ``/^https?:\\/\\//i`` is a pattern and
    ``"http://example.com"`` is a string, and reading either of them
    as the start of a comment would scan the rest of the line as
    prose.
    """
    if path.suffix == ".html":
        pattern = r"<!--.*?-->"
    else:
        pattern = r"/\*.*?\*/"
    blocks = [(m.start(), m.group(0)) for m in re.finditer(pattern, text, re.S)]

    if path.suffix == ".js":
        blocks.extend(_js_comment_runs(text))

    return blocks


# ---------------------------------------------------------------------------
# The script's own scanner
#
# The script is read as source, not executed, so there is no JS engine
# to ask where a comment starts.  A hand-written scanner is what tells
# a ``//`` that opens a comment from a ``//`` that sits inside a string
# or a regular expression — the difference between reading the page's
# prose and reading a URL as if it were prose.
# ---------------------------------------------------------------------------


#: The keywords a regular expression may follow.  After anything else
#: a ``/`` divides: ``return /x/`` starts a pattern, ``a / b`` does
#: not.
_REGEX_PRECEDING_KEYWORDS = frozenset(
    {
        "await",
        "case",
        "delete",
        "do",
        "else",
        "in",
        "instanceof",
        "new",
        "of",
        "return",
        "throw",
        "typeof",
        "void",
        "yield",
    }
)


def _skip_string(text: str, index: int) -> int:
    """Return the index just past the string literal at ``index``."""
    quote = text[index]
    i = index + 1
    n = len(text)
    while i < n:
        char = text[i]
        if char == "\\":
            i += 2
            continue
        if char == quote:
            return i + 1
        if char == "\n":
            # A string that does not close on its own line is not one
            # this scanner can trust.  Stop at the end of the line
            # rather than swallow the rest of the file.
            return i
        i += 1
    return n


def _skip_regex(text: str, index: int) -> int:
    """Return the index just past the regular expression at ``index``."""
    i = index + 1
    n = len(text)
    in_class = False
    while i < n:
        char = text[i]
        if char == "\\":
            i += 2
            continue
        if char == "[":
            in_class = True
        elif char == "]":
            in_class = False
        elif char == "/" and not in_class:
            i += 1
            while i < n and text[i] in "dgimsuvy":
                i += 1
            return i
        elif char == "\n":
            return i
        i += 1
    return n


def _regex_may_follow(last: str | None, last_word: str) -> bool:
    """Could the ``/`` at this point start a regular expression?

    After a name, a number or a finished value a ``/`` divides; after
    an operator or an opening bracket it starts a pattern.

    A postfix update is a finished value: ``cursor++`` is a complete
    expression, so the ``/`` that follows it divides.  It is the same
    for the prefix form ``++cursor`` — the expression ends in a value
    either way — so the two signs are read as one token and the state
    they leave behind is the state of a value, not the state of an
    operator.  A state of an operator would make the ``/`` of a
    division look like the start of a pattern, and a pattern runs on
    until its next ``/`` — which is where a trailing comment begins.
    """
    if last is None:
        return True
    if last == "value":
        return last_word in _REGEX_PRECEDING_KEYWORDS
    if last == "close":
        return False
    return True


def _scan_code(
    text: str,
    index: int,
    found: list[tuple[int, str]],
    in_expression: bool = False,
) -> int:
    """Scan the script's code from ``index``; return where it stopped.

    ``in_expression`` is True inside a template literal's ``${...}``,
    where the matching ``}`` ends the scan.

    An update operator is read as **one token**: ``cursor++`` and
    ``++cursor`` are both a finished expression, so the state they
    leave behind is the state of a value.  Read as two operators they
    would leave the state of an operator, and in that state the ``/``
    of a division is taken for the start of a pattern — which runs on
    until its next ``/``, which is where the trailing comment after it
    begins.  The two signs are therefore eaten together, and only when
    they are the same sign: in ``a - -b`` the first sign is followed by
    a space and stays an operator.
    """
    i = index
    n = len(text)
    depth = 0
    last: str | None = None
    last_word = ""
    while i < n:
        char = text[i]
        if char in " \t":
            i += 1
            continue
        if char == "\n":
            last = None
            last_word = ""
            i += 1
            continue
        if char == "/" and text.startswith("//", i):
            end = text.find("\n", i)
            end = n if end == -1 else end + 1
            found.append((i, text[i:end]))
            i = end
            last = None
            last_word = ""
            continue
        if char == "/" and text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end == -1 else end + 2
            last = None
            last_word = ""
            continue
        if char in "'\"":
            i = _skip_string(text, i)
            last = "value"
            last_word = ""
            continue
        if char == "`":
            i = _scan_template(text, i, found)
            last = "value"
            last_word = ""
            continue
        if char == "/":
            if _regex_may_follow(last, last_word):
                i = _skip_regex(text, i)
                last = "value"
            else:
                i += 1
                last = "operator"
            last_word = ""
            continue
        if char in "+-" and text.startswith(char * 2, i):
            # An update operator is one token, and it leaves a finished
            # value behind: ``cursor++`` is a complete expression, so
            # the ``/`` that follows it divides rather than opening a
            # pattern.  Only the two same signs are eaten together —
            # in ``a - -b`` the first sign is followed by a space.
            i += 2
            last = "value"
            last_word = ""
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            if in_expression and depth == 0:
                return i + 1
            depth -= 1
        if char.isalnum() or char in "_$":
            last_word += char
            last = "value"
        else:
            last_word = ""
            if char in ")]}":
                last = "close"
            elif char in "([{":
                last = "open"
            else:
                last = "operator"
        i += 1
    return i


def _scan_template(
    text: str, index: int, found: list[tuple[int, str]]
) -> int:
    """Scan a template literal; return the index just past its end."""
    i = index + 1
    n = len(text)
    while i < n:
        char = text[i]
        if char == "\\":
            i += 2
            continue
        if char == "`":
            return i + 1
        if char == "$" and i + 1 < n and text[i + 1] == "{":
            i = _scan_code(text, i + 2, found, in_expression=True)
            continue
        i += 1
    return n


def _js_line_comments(text: str) -> list[tuple[int, str]]:
    """Every ``//`` comment in ``text``, as ``(offset, comment)``.

    The comment runs to the end of its line, and the newline is part
    of it — a claim written over two lines stays one claim.
    """
    found: list[tuple[int, str]] = []
    _scan_code(text, 0, found)
    return found


def _js_comment_runs(text: str) -> list[tuple[int, str]]:
    """The script's line comments, grouped into runs.

    A run is a stretch of consecutive lines that each carry a line
    comment — a line of its own or one at the end of a line of code.
    The run is one comment as far as the contract is concerned: a
    claim is often written over several lines, and the line of code
    that carries one of them does not break the sentence apart.
    """
    runs: list[tuple[int, str]] = []
    parts: list[str] = []
    run_offset = 0
    run_line = 0
    line = 1
    consumed = 0
    for offset, comment in _js_line_comments(text):
        line += text.count("\n", consumed, offset)
        consumed = offset
        comment_line = line
        line += comment.count("\n")
        consumed = offset + len(comment)
        if parts and comment_line != run_line + 1:
            runs.append((run_offset, "".join(parts)))
            parts = []
        if not parts:
            run_offset = offset
        parts.append(comment)
        run_line = comment_line
    if parts:
        runs.append((run_offset, "".join(parts)))
    return runs


def _sentences(block: str) -> list[str]:
    """The sentences of one comment block."""
    return [
        part.strip()
        for part in _SENTENCE_END.split(block)
        if part.strip()
    ]


def _claims(sentence: str) -> list[tuple[int, str]]:
    """The group-counting claims in ``sentence``, as ``(offset, matched)``.

    The offset is the position in the sentence, and it is what the
    denial is measured against: a denial that comes *after* a claim
    denies something else.
    """
    found: list[tuple[int, str]] = []
    for pattern in _GROUP_COUNT_CLAIMS:
        for match in re.finditer(pattern, sentence, re.IGNORECASE):
            found.append((match.start(), match.group(0)))
    return sorted(found)


def _negations(text: str) -> list[int]:
    """Where the negations are in ``text``."""
    return [match.start() for match in _NEGATION.finditer(text)]


def _grouping_words(text: str) -> list[int]:
    """Where the grouping words are in ``text``."""
    positions: list[int] = []
    for word in _GROUPING_WORDS:
        for match in re.finditer(re.escape(word), text, re.IGNORECASE):
            positions.append(match.start())
    return sorted(positions)


def _claims_left(sentence: str) -> list[str]:
    """The claims in ``sentence`` that the sentence does not deny.

    A denial has to be in the same sentence and **before** the claim,
    and it covers the claim that comes right after it: the last
    denial before a claim is the one that counts, and if another claim
    stands between that denial and this one, the denial belongs to
    that other claim.  A sentence that denies one claim and then
    makes another is not a licence for the second one.
    """
    left: list[str] = []
    for offset, matched in _claims(sentence):
        earlier = [n for n in _negations(sentence) if n < offset]
        if earlier:
            last = max(earlier)
            # A claim between the denial and this one took the denial:
            # the denial was written for that claim, not for this one.
            spent = any(last < other < offset for other, _ in _claims(sentence))
            if not spent:
                continue
        left.append(matched)
    return left


def _terminal_group_denied(block: str) -> bool:
    """Does every sentence that names a group deny it?

    What is denied is a **relation**: that the terminal word belongs
    to a group.  The denial therefore has to come before the later of
    the two words — between them, or before both of them.  A denial
    that comes after both of them talks about something else, which is
    why the old wording "… running, queued or terminal … (data-span),
    not a second list" is still a claim and is still reported.

    The denial is counted **per sentence**: every sentence that names a
    group has to deny it.  A comment that denies the relation in one
    sentence and states it in the next does not get the second one for
    free — "the terminal state is not a group.  But it is a group of
    its own." is a claim, not a denial.
    """
    for sentence in _sentences(block):
        terms = [
            match.start()
            for match in re.finditer(r"terminal", sentence, re.IGNORECASE)
        ]
        groups = _grouping_words(sentence)
        if not groups:
            continue
        negations = _negations(sentence)
        for group in groups:
            # The denial has to come before the later of the two words:
            # before the group it denies, and before the terminal word
            # it denies the relation to.
            limit = max([group] + terms)
            if not any(n < limit for n in negations):
                return False
    return True


def _names_a_terminal_group(block: str) -> bool:
    """Does this comment say ``terminal`` next to a grouping word?

    The two words have to be in the same comment — that is the scope
    the contract writes down — and the comment has to deny the
    relation between them for the comment to be left alone.
    """
    low = block.lower()
    if "terminal" not in low:
        return False
    if not any(word in low for word in _GROUPING_WORDS):
        return False
    return not _terminal_group_denied(block)


def _without_comments(text: str, blocks: list[tuple[int, str]]) -> str:
    """``text`` with its comment blocks blanked out.

    The offsets are preserved — only the characters are replaced — so
    a position in the result is a position in ``text``, and the line
    numbers the report prints are the ones a reader finds in the
    file.
    """
    chars = list(text)
    for offset, block in blocks:
        for index in range(offset, offset + len(block)):
            if chars[index] != "\n":
                chars[index] = " "
    return "".join(chars)


def _stylesheet_spans(css: str) -> set[str]:
    """The spans the stylesheet writes a rule for.

    A card's ``data-span`` is the server's word and the page writes it
    out unfiltered, so a rule that names a span is live the moment the
    server sends that span.  The set is what the stylesheet *holds*,
    not what it should hold: the caller compares it.

    **Every** legal spelling of the value is read: unquoted
    (``[data-span=terminal]``), single-quoted, double-quoted, and with
    the case-insensitivity flag (``[data-span="terminal" i]``).  The
    flag says the match ignores case, so the span it names is the same
    one however it is cased — the name is normalised to lower case.

    The operator is read, not assumed: ``=`` declares the span, while
    a matching operator (``~=``, ``*=``, ``^=``, ``$=``, ``|=``) asks
    whether the attribute's value contains a word among a list, which
    is not a span declaration at all.
    """
    spans: set[str] = set()
    for match in _SPAN_SELECTOR.finditer(css):
        if match.group("operator") != "=":
            continue
        value = match.group("value")
        if value[0] in "\"'":
            value = value[1:-1]
        if not value:
            continue
        if "i" in match.group("flags").lower():
            value = value.lower()
        spans.add(value)
    return spans


def _stylesheet_span_problems(css: str) -> list[str]:
    """The ways the stylesheet's span set departs from the server's."""
    spans = _stylesheet_spans(css)
    if spans == set(_SPANS):
        return []
    return [
        f"the stylesheet writes a rule for the spans {sorted(spans)!r}, "
        f"not {sorted(_SPANS)!r}. The stylesheet describes exactly the "
        "groups the server sends — one more is a group the server never "
        "sends, one fewer is a card the panel cannot place."
    ]


def _comment_problems(text: str, path: Path) -> list[str]:
    """The comments of one file that count the groups or name one of their own."""
    problems: list[str] = []
    for offset, block in _comments(text, path):
        line = text.count("\n", 0, offset) + 1

        if _names_a_terminal_group(block):
            problems.append(
                f"{path.name}:{line}: the comment names a group the server "
                f"does not send — {block.strip().splitlines()[0][:70]!r}"
            )

        for sentence in _sentences(block):
            if not _claims_left(sentence):
                continue
            problems.append(
                f"{path.name}:{line}: the comment counts the groups "
                f"— {sentence[:70]!r}"
            )
    return problems


def _stylesheet_rule_problems(css: str, path: Path) -> list[str]:
    """The claims the stylesheet's **rules** make.

    The stylesheet is held to the stricter rule: it is entirely about
    the plan list, so a claim in its rules — the text that is not a
    comment — is a claim with no denial to hide behind.
    """
    problems: list[str] = []
    rules = _without_comments(css, _comments(css, path))
    for offset, matched in _claims(rules):
        line = rules.count("\n", 0, offset) + 1
        problems.append(
            f"{path.name}:{line}: the stylesheet still counts the groups "
            f"— {matched!r}"
        )
    return problems


def _group_count_problems(files: tuple[Path, ...]) -> list[str]:
    """Every place the given frontend files count the groups.

    The same judgement the comment test makes, applied to whatever
    files it is handed — so a negative control can run it against a
    **copy** of the frontend instead of the tree the product ships.
    """
    problems: list[str] = []
    for path in files:
        problems.extend(_comment_problems(_source(path), path))
    for path in files:
        if path.suffix == ".css":
            problems.extend(_stylesheet_rule_problems(_source(path), path))
    return problems


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_the_frontend_has_no_phase_table_of_its_own() -> None:
    """The page must not answer "is this plan over?" by itself.

    Each of the four symbols is a way of deciding, on the page, which
    plans are terminal and therefore which plans are drawn.  The server
    answers that once (``scheduler_span()``), and the page used to
    answer it a second time — in a table, in a renderer and in a loader
    that had no caller and no DOM target left.
    """
    source = _source(_APP_JS)

    for symbol in _REMOVED_SYMBOLS:
        assert symbol not in source, (
            f"frontend/app.js declares {symbol!r} again. The visibility "
            "of a plan is decided in backend/plan_visibility.py and in "
            "nowhere else; a second answer to the same question is how "
            "the panel and the server came to disagree."
        )


def test_the_frontend_asks_no_membership_question_about_a_phase() -> None:
    """No phase may be tested for membership on the page.

    A membership test is a decision in disguise: ``phase in {...}`` says
    "this phase is over" and ``set.has(phase)`` says the same thing in
    another spelling.  Neither may appear in the frontend, in any
    function, in any shape.
    """
    source = _source(_APP_JS)

    for pattern, described in _PHASE_MEMBERSHIP_PATTERNS:
        assert not re.search(pattern, source), (
            f"frontend/app.js still asks {described} — a membership "
            "question about a phase is a visibility decision, and the "
            "decision belongs to the server."
        )


def test_the_frontend_span_vocabulary_is_exactly_the_servers_spans() -> None:
    """The page's groups must be the server's, and only those.

    The server sends ``running``, ``queued``, ``attention`` and
    ``finished``.  A group on the page that the server never sends — the
    ``terminal`` one that used to be there — is the same defect as a
    second phase table, spelled differently.  One group too few is just
    as wrong: a card the panel cannot place is a plan the operator
    cannot see.

    Both places the vocabulary is written down are checked: the script's
    order and the list's own attribute.
    """
    spans = _span_order(_source(_APP_JS))

    assert spans == _SPANS, (
        f"SCHEDULER_SPAN_ORDER holds {spans!r}, not {_SPANS!r}. The "
        "page must know exactly the groups the server sends."
    )

    groups = _markup_span_order(_source(_INDEX_HTML))

    assert groups == _SPANS, (
        f"the plan list holds the groups {groups!r}, not {_SPANS!r}. The "
        "list says which groups it holds, and it must say the server's "
        "groups — no more and no fewer."
    )


def test_the_frontend_does_not_read_the_terminal_listing() -> None:
    """The scheduler panel must not fetch the terminal listing itself.

    ``/plans?include_terminal=true`` is the listing that keeps the plans
    that are over.  The scheduler panel does not draw them — the server
    sends the active ones — so a request for that listing is a second
    source of plans, and the second source is where a page-side phase
    table came from in the first place.
    """
    source = _source(_APP_JS)

    assert "include_terminal" not in source, (
        "frontend/app.js still reads the terminal listing "
        "(`/plans?include_terminal=true`). The scheduler panel draws "
        "the read model the server sends it; a second listing is a "
        "second answer."
    )


def test_the_phase_to_action_matrix_stays() -> None:
    """The buttons' own matrix must survive the cleanup.

    ``SCHEDULER_ACTIONS_BY_PHASE`` says which commands a plan's phase
    offers and ``SCHEDULER_ACTION_LABEL_BY_PHASE`` says how the button
    reads — a failed plan's 「启动」 reads 「重新排队执行」, and the
    re-run button reads differently from it.  That is a phase→*command*
    mapping, not a phase→*visibility* mapping, and deleting it with the
    phase table would take the operator's buttons with it.
    """
    source = _source(_APP_JS)

    for symbol in (
        "SCHEDULER_ACTIONS_BY_PHASE",
        "SCHEDULER_ACTION_LABEL_BY_PHASE",
    ):
        assert symbol in source, (
            f"frontend/app.js no longer declares {symbol!r}. That matrix "
            "says which buttons a phase offers and how they read; it is "
            "not a visibility table and must not go with it."
        )


def test_the_stylesheet_describes_exactly_the_servers_spans() -> None:
    """The stylesheet must style the server's groups and no others.

    A card's ``data-span`` is the server's word, and the script writes
    it out unfiltered — there is no whitelist between the server's span
    and the attribute in the markup.  A rule that names a span the
    server never sends is therefore **live**: the moment the server
    sends that span, the rule styles it.

    The set is compared for **equality**, not for containment: an extra
    selector is a group the server never sends, and a missing one is a
    card the panel cannot place.
    """
    problems = _stylesheet_span_problems(_source(_STYLE_CSS))

    assert problems == [], (
        f"frontend/style.css writes a rule for a span the server never "
        f"sends — {problems[0]}"
    )


def test_no_comment_counts_the_groups() -> None:
    """No comment may count the groups of plans.

    How many groups the panel has is the server's answer: it is read
    out of the read model, and the page draws the groups the server
    sends.  A comment that counts them — "the three groups are told
    apart by that attribute" — is a claim about the panel's shape
    written in prose, and a prose claim is a second answer: it is right
    until the server sends a group the page has not heard of, and
    nobody notices the day it stops being right.

    Two shapes are caught:

    * a comment that says ``terminal`` next to a grouping word — that
      is a group the server does **not** send, by name.  The execution's
      terminal phases, a plan's terminal state and the terminal report
      are said without a grouping word and are left alone;
    * a comment that counts the groups.  **Every** comment in the three
      files is read for that claim: a comment that does not happen to
      use the word "span" is not about something else.

    A comment may deny the claim, and only a real denial counts: the
    denial is in the same sentence and before the claim it denies
    ("there is no third group of spans"), and one denial covers one
    claim.  The ``terminal``-next-to-a-grouping-word shape is denied
    the same way, with the relation in mind — the denial has to sit
    between the two words.

    The stylesheet is held to the stricter rule: it is entirely about
    the plan list, so a claim in its **rules** — the text that is not a
    comment — is a claim with no denial to hide behind.
    """
    problems = _group_count_problems(_FRONTEND_FILES)

    assert problems == [], (
        "the frontend still counts the groups of plans:\n  "
        + "\n  ".join(problems)
    )


def test_a_denial_needs_the_same_sentence_and_comes_first() -> None:
    """A negation only denies the claim that follows it.

    "There is no third group of spans" denies the claim — a bare
    ``no`` is a denial like any other.  "The third group of spans is
    not there" does not: the denial comes after the claim and is
    about something else.  And a sentence that denies one claim and
    then makes another does not get the second one for free.
    """
    assert _claims_left("There is no third group of spans.") == []
    assert _claims_left(
        "The three groups of scheduler cards are told apart by that attribute."
    ) == ["three groups"]
    assert _claims_left("The third group of spans is not there.") == ["third group"]
    assert _claims_left(
        "There is no third group of spans, and the three groups are told "
        "apart by that attribute."
    ) == ["three groups"]


def test_a_terminal_group_claim_is_denied_only_between_the_words() -> None:
    """The denial has to sit between the terminal word and the group.

    "The terminal state is not drawn in a third group of spans" denies
    the relation, so it is left alone.  The old stylesheet wording —
    "the group a card belongs to — running, queued or terminal — is the
    card's own attribute (data-span), not a second list" — puts its
    denial after both words, so it talks about something else and
    stays a claim.
    """
    assert _names_a_terminal_group(
        "// The terminal state is not drawn in a third group of spans."
    ) is False
    assert _names_a_terminal_group(
        "// the group a card belongs to — running, queued or terminal — is "
        "the card's own attribute (data-span), not a second list"
    ) is True
    assert _names_a_terminal_group(
        "// The execution's terminal phases end in a terminal report."
    ) is False


def test_a_denial_covers_only_the_sentence_that_makes_the_claim() -> None:
    """One sentence's denial does not speak for the next sentence.

    "The terminal state is not a group" denies the relation in that
    sentence.  "But it is a group of its own" states it in the next
    one, and the first denial does not carry the second one — a
    comment that walks back its own denial is a claim.
    """
    assert _names_a_terminal_group(
        "// The terminal state is not a group.  But it is a group of its own."
    ) is True


def test_the_stylesheet_span_scan_reads_both_quote_styles() -> None:
    """The quote style is not a way to hide a span.

    A rule that names a third span is live the moment the server
    sends that span, and it is just as live when the attribute value
    is written in single quotes.
    """
    assert _stylesheet_spans(
        '.a[data-span="running"], .b[data-span=\'queued\']'
    ) == {"running", "queued"}
    assert _stylesheet_spans(".a[data-span='terminal']") == {"terminal"}


def test_the_stylesheet_span_scan_reads_every_legal_spelling() -> None:
    """The way the value is written is not a way to hide a span.

    CSS lets the value of an attribute selector be written unquoted, in
    single quotes or in double quotes, and it lets the whole selector
    carry the case-insensitivity flag.  All of those name the same
    span, so all of them are read.

    A **matching** operator is a different attribute altogether:
    ``[data-span~="terminal"]`` asks whether the attribute's value
    contains the word "terminal" among a list of words — it does not
    declare a span, so it is not read as one.
    """
    assert _stylesheet_spans(".a[data-span=terminal]") == {"terminal"}
    assert _stylesheet_spans(".a[data-span='terminal']") == {"terminal"}
    assert _stylesheet_spans('.a[data-span="terminal"]') == {"terminal"}
    assert _stylesheet_spans('.a[data-span="terminal" i]') == {"terminal"}
    assert _stylesheet_spans(".a[data-span = 'terminal' ]") == {"terminal"}
    # The flag says the match ignores case, so the span it names is
    # the same one however it is cased.
    assert _stylesheet_spans('.a[data-span="TERMINAL" i]') == {"terminal"}
    # A matching operator is not a span declaration.
    assert _stylesheet_spans('.a[data-span~="terminal"]') == set()
    assert _stylesheet_spans('.a[data-span*="terminal"]') == set()


def test_a_trailing_comment_is_in_the_scan_surface() -> None:
    """A comment at the end of a line is a comment.

    ``const probe = 1; // the three groups are told apart by that
    attribute`` says exactly what the same words say on a line of
    their own.  The contract is about what the page claims, not about
    where the words happen to sit on the line.
    """
    source = "const probe = 1; // The three groups of scheduler cards\n"

    blocks = [block for _, block in _comments(source, _APP_JS)]

    assert any("three groups" in block for block in blocks), (
        "a comment at the end of a line is not in the scan surface"
    )


def test_a_trailing_comment_joins_the_run_of_its_neighbours() -> None:
    """A claim split across two lines is still one claim.

    A comment is often written over several lines, and the line of
    code that carries one of them does not break the sentence apart.
    The whole-line comment and the trailing comment next to it are one
    run, so the claim is read as the single claim it is.
    """
    source = (
        "// The three groups of scheduler cards\n"
        "const probe = 1; // are told apart by that attribute.\n"
    )

    blocks = [block for _, block in _comments(source, _APP_JS)]

    assert len(blocks) == 1, (
        f"the run was split into {len(blocks)} comments: {blocks!r}"
    )
    assert "three groups" in blocks[0]
    assert "told apart" in blocks[0]


def test_a_double_slash_inside_a_literal_is_not_a_comment() -> None:
    """``//`` inside a string or a pattern is not a comment.

    ``/^https?:\\/\\//i`` is a regular expression that matches a URL
    scheme and ``"http://example.com/api"`` is a string.  Reading
    either of them as the start of a comment would scan the rest of
    the line as prose — and the line after it as prose too.
    """
    source = (
        "const link = /^https?:\\/\\//i.test(raw) ? raw : \"\";\n"
        "const url = \"http://example.com/api\";\n"
    )

    assert _comments(source, _APP_JS) == []


def test_a_comment_after_a_pattern_literal_is_still_found() -> None:
    """The scanner reads **past** a pattern to the comment after it.

    A line can hold both: a pattern that contains ``//`` and a real
    comment at the end of it.  Skipping the pattern is right; skipping
    the comment along with it is not — that would leave a second way
    for a claim to hide, on the very line the scanner just learned to
    be careful about.
    """
    source = (
        "const link = /^https?:\\/\\//i.test(raw) ? raw : \"\"; "
        "// The three groups of scheduler cards\n"
    )

    blocks = [block.strip() for _, block in _comments(source, _APP_JS)]

    assert blocks == ["// The three groups of scheduler cards"], (
        f"the comment that follows a pattern literal was misread: {blocks!r}"
    )


def test_a_trailing_comment_after_a_postfix_update_is_in_the_scan_surface() -> None:
    """The trailing comment after ``++`` / ``--`` is in the scan surface.

    A postfix update ends in a **value**: ``cursor++`` is a finished
    expression, so a ``/`` right after it divides and a ``//`` right
    after it opens a comment.  A scanner that reads ``++`` as two
    operators leaves the line in the state of an operator, and in that
    state the ``/`` of a division is taken for the start of a pattern —
    which then swallows the ``//`` of the comment along with it.

    The words say the same thing wherever they sit on the line, so the
    line that carries the update has to carry its comment too.
    """
    for shape in (
        "const probe = cursor++ / 2; // {claim}\n",
        "const probe = cursor-- / 2; // {claim}\n",
        "const probe = cursor++/2; // {claim}\n",
    ):
        source = shape.format(claim="The three groups of scheduler cards")

        blocks = [block for _, block in _comments(source, _APP_JS)]

        assert any("three groups" in block for block in blocks), (
            f"a trailing comment after a postfix update is not in the "
            f"scan surface: {shape!r} -> {blocks!r}"
        )


def test_the_gate_catches_an_unknown_span_in_a_mutated_copy(tmp_path) -> None:
    """The scan has teeth: a third span written into a copy is caught.

    The mutation is made on a **copy** of the frontend files, in a
    temporary directory.  The tree this gate reads is the tree the
    product ships, and a gate is not the place to plant a violation in
    it — the copy is what makes the negative control safe to run.
    """
    frontend = tmp_path / "frontend"
    frontend.mkdir()
    copies = []
    for path in _FRONTEND_FILES:
        copy = frontend / path.name
        copy.write_text(_source(path), encoding="utf-8")
        copies.append(copy)

    assert _group_count_problems(tuple(copies)) == [], (
        "the frontend files as they stand already describe a third group"
    )

    stylesheet = frontend / "style.css"
    stylesheet.write_text(
        _source(_STYLE_CSS)
        + '\n.a[data-span="terminal"] { border-left: 1px solid red; }\n',
        encoding="utf-8",
    )

    problems = _stylesheet_span_problems(
        stylesheet.read_text(encoding="utf-8")
    ) + _group_count_problems(tuple(copies))

    assert problems != [], (
        "a stylesheet rule that names a third span was not caught"
    )


def test_the_gate_catches_a_claim_in_a_trailing_comment_in_a_copy(
    tmp_path,
) -> None:
    """A claim in a trailing comment of a copy is caught too.

    The same copy rule applies: the violation is planted in a copy,
    and the copy is what the gate's own judgement is run against.
    """
    frontend = tmp_path / "frontend"
    frontend.mkdir()
    copies = []
    for path in _FRONTEND_FILES:
        copy = frontend / path.name
        copy.write_text(_source(path), encoding="utf-8")
        copies.append(copy)

    script = frontend / "app.js"
    script.write_text(
        _source(_APP_JS)
        + "\nconst probe = 1; // The three groups of scheduler cards\n",
        encoding="utf-8",
    )

    problems = _group_count_problems(tuple(copies))

    assert problems != [], (
        "a third-group claim in a trailing comment was not caught"
    )


def test_the_gate_catches_a_claim_after_a_postfix_update_in_a_copy(
    tmp_path,
) -> None:
    """The scan has teeth on the postfix-update shape too.

    The copy rule applies again: the violation is planted in a copy,
    and the copy is what the gate's own judgement is run against.  The
    shape matters — the division between the update and the comment is
    what used to hide the comment from the scan.
    """
    frontend = tmp_path / "frontend"
    frontend.mkdir()
    copies = []
    for path in _FRONTEND_FILES:
        copy = frontend / path.name
        copy.write_text(_source(path), encoding="utf-8")
        copies.append(copy)

    script = frontend / "app.js"
    script.write_text(
        _source(_APP_JS)
        + "\nconst probe = cursor++ / 2; "
        + "// The three groups of scheduler cards\n",
        encoding="utf-8",
    )

    problems = _group_count_problems(tuple(copies))

    assert problems != [], (
        "a third-group claim in a trailing comment after a postfix update "
        "was not caught"
    )


def test_the_gate_catches_every_spelling_of_an_unknown_span_in_a_copy(
    tmp_path,
) -> None:
    """The unquoted and the case-flagged spellings are caught too.

    The quoted spelling has a control of its own above; this one
    covers the two spellings that used to slip through the scan — the
    unquoted value and the value carrying the case-insensitivity flag.
    A rule that names a third span is live the moment the server sends
    that span, whichever way the value is written.
    """
    for rule in (
        ".a[data-span=terminal] { border-left: 1px solid red; }",
        '.a[data-span="terminal" i] { border-left: 1px solid red; }',
    ):
        frontend = tmp_path / "frontend"
        if frontend.exists():
            for stale in frontend.iterdir():
                stale.unlink()
        else:
            frontend.mkdir()
        copies = []
        for path in _FRONTEND_FILES:
            copy = frontend / path.name
            copy.write_text(_source(path), encoding="utf-8")
            copies.append(copy)

        stylesheet = frontend / "style.css"
        stylesheet.write_text(
            _source(_STYLE_CSS) + "\n" + rule + "\n", encoding="utf-8"
        )

        problems = _stylesheet_span_problems(
            stylesheet.read_text(encoding="utf-8")
        ) + _group_count_problems(tuple(copies))

        assert problems != [], (
            f"a stylesheet rule that names a third span was not caught: {rule}"
        )
