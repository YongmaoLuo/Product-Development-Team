"""The merge ledger in both changelogs has to keep agreeing with the tree.

Why this file exists
--------------------
The merge ledger — the "known leftovers of this merge" block inside the
judgment-semantics section — is the record of what one side of the merge
carried and this tree does not carry.  It is the one place where the
project writes down, in prose, that a piece of the other side is *not*
here and why.

It has already gone stale once, and it went stale silently.  The ledger
was aligned with a **snapshot** of the tree: it said that
``backend/tests/unit/test_single_write_verification_repo.py`` "still runs 5
failed, 4 passed" and named the five cases that were failing.  The next
change to that file (``bc1e786``) rewrote those five cases against the
surviving contract — the names are in no file in the tree any more, and
the file is green.  Nothing went red: the ledger was prose, and no test
read it, so the only thing that noticed was a human with a script.

So the part of the ledger that corroborates the tree has to be made of
things that **cannot** expire quietly, and something has to watch them.
This file is the watcher.  It reads the two changelogs and checks the
claims they make against the tree they describe.

What it pins
------------
1. **Every ``file:line`` the ledger cites resolves.**  The file is in the
   tree, and the line is inside it.  A ledger that points at a line
   which is no longer there points at nothing, and the reader cannot
   tell that from the ledger alone.
2. **Every ``test_*`` case the ledger names is defined in the file the
   entry attributes it to.**  A case name that is in no file is a name
   the tree does not have; the ledger would be pointing a reader at a
   case as if it were still there.
3. **The two languages name the same things, entry by entry.**  The prose
   around a name is translated; the name itself is not.  A reader of one
   language has to learn about a leftover the other language does not
   mention.
4. **The run counts the ledger states agree with the tree.**  This is
   the part that used to rot: a count written into prose is a snapshot,
   and the next edit to the file makes it a lie nobody is told about.
   Handing the count to the gate turns that silence into a red run.  A
   count of *failing* cases is refused outright — the tree has no failing
   case for the ledger to count.
5. **Every cited range opens on a line that says something.**  A range
   that starts on a blank line points at the gap in front of the rule
   rather than at the rule, and a line number that resolves is exactly
   the kind of rot nothing above can see: the existence check is
   satisfied by a blank line just as happily as by the rule.
6. **A case the ledger anchors at a line is anchored at its own
   definition.**  The ledger names a case and then points at a line; the
   two have to mean each other.  A pointer that lands on another case's
   definition is a stale reference wearing a live one's clothes — both
   names exist, both lines exist, and they have stopped meaning each
   other.
7. **A symbol the ledger points at is on the line it points at.**  The
   ledger names a function and then points at the line the function
   lives on; when the function is defined in the file the citation is
   in, the cited line has to carry it.  A pointer that resolves, is not
   blank, and lands on an unrelated line is a stale reference every
   other check above is happy with — the reader follows it and finds
   somebody else's code.  A symbol with no definition in the cited file
   is left alone: the ledger is naming an element that is gone.
8. **A value the ledger cites is carried by the line it cites.**  The
   ledger quotes a sha256 digest and points at the line the freeze
   holds it on; the cited line has to carry the digest, and every line
   of that file that carries it has to be cited.  A citation that
   resolves, is not blank, and lands on a comment that merely *mentions*
   the digest points at the note that explains the pin rather than at
   the pin — and no check above can see that, because the digest is
   right there on the page.

The cases below the checks are the **negative controls**: each takes a
ledger that has been broken on purpose and requires the check above it to
*name the offender*.  Without them, a checker that silently matched
nothing would pass the cases as happily as it passes a correct ledger —
and a gate that cannot go red is not a gate.

Scope, stated honestly: this gate reads the **text** of the two
changelogs and the **files** the text points at.  It cannot judge
whether an entry is complete — that a review job, and the ledger says so
too.  It cannot read a rule off a line and decide the ledger describes
it.  What it can tell is that the pointers are pointed at something: the
names and the line numbers the ledger uses are the ones the tree has, a
cited range opens on a line that says something, a case the ledger
anchors at a line is anchored at its own definition, a symbol the
ledger names at a line is on that line, and a digest the ledger quotes
is carried by the line it cites.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import NamedTuple

#: The repository root — three levels up from ``backend/tests/static_gates/``.
_REPO_ROOT = Path(__file__).resolve().parents[3]

#: The two changelogs, in the two languages they are written in.
_CHANGELOGS = (
    _REPO_ROOT / "CHANGELOG.md",
    _REPO_ROOT / "CHANGELOG.zh.md",
)

#: The sentence that opens the merge ledger, in each language.  The
#: ledger is the block of "known leftovers of this merge" entries: the
#: hunk-by-hunk record of what one side carried and this tree does not.
_SECTION_MARKERS = {
    "CHANGELOG.md": "**Known leftovers of this merge.",
    "CHANGELOG.zh.md": "**本次合并的已知遗留。",
}

#: A name written inside backticks.
_BACKTICK = re.compile(r"`([^`\n]+)`")

#: A ``.py`` file, optionally with the line the ledger points at.
_FILE_TOKEN = re.compile(
    r"^(?P<path>[\w./-]+\.py)(?::(?P<line>\d+)(?:-(?P<last>\d+))?)?$"
)

#: A bare ``:123`` — the ledger's way of saying "another line of the file
#: just named".  It means something only next to the file it follows.
_BARE_LINE = re.compile(r"^:(?P<line>\d+)(?:-(?P<last>\d+))?$")

#: The name of a test case.
_CASE_NAME = re.compile(r"^test_[A-Za-z0-9_]+$")

#: A parenthesised run count.  Both ASCII and full-width parentheses,
#: because the two changelogs are written by two different hands.
_PARENTHESIS = re.compile(r"[（(]([^()（）]*)[)）]")

#: A number and the word that tells you what it counts.
_NUMBER_WITH_WORD = re.compile(
    r"(\d+)\s+(failed|passed|deselected|skipped|xfailed|error|errors)"
)

#: A commit hash, written bare or inside backticks.
_COMMIT = re.compile(r"\b[0-9a-f]{7,64}\b")

#: A pinned value — a 64-digit hex digest.  The ledger quotes one to
#: name the exact bytes a freeze holds, and then points at the line the
#: freeze holds it on.  The quoted value and the cited line have to
#: mean each other.
_PIN_VALUE = re.compile(r"\b[0-9a-f]{64}\b")

#: A test case defined at module level.
_TEST_DEF = re.compile(r"^def (test_[A-Za-z0-9_]+)", re.MULTILINE)

#: A test case's definition line, wherever it sits in the file — a
#: case may be defined inside a class or a helper, and the ledger
#: points at the line that opens the definition.
_DEF_LINE = re.compile(r"^\s*def (?P<name>test_[A-Za-z0-9_]+)\s*\(")

#: A ``path:line`` citation immediately followed by the name of the
#: symbol it points at — the ledger's way of saying "this line is where
#: this function lives".  Both the ASCII and the full-width parentheses
#: count, because the two changelogs are written by two different hands.
_NAMED_ANCHOR = re.compile(
    r"`(?P<path>[\w./-]+\.py):(?P<line>\d+)(?:-(?P<last>\d+))?`"
    r"\s*[（(]\s*`(?P<name>[A-Za-z_][A-Za-z0-9_]*)`\s*[)）]"
)

#: A function's definition, wherever it sits in a file — at module level
#: or inside a class.  The indentation is matched with spaces and tabs
#: only, so a ``def`` is never reached by a match that started on an
#: earlier line.
_DEF = re.compile(
    r"^[ \t]*(?:async[ \t]+)?def[ \t]+(?P<name>[A-Za-z_][A-Za-z0-9_]*)[ \t]*\(",
    re.MULTILINE,
)

#: The words a count may use to say that something did not pass.
_FAILURE_WORDS = frozenset({"failed", "error", "errors"})


class _Claims(NamedTuple):
    """What one ledger entry claims about the tree.

    ``files``
        The ``.py`` files the entry names, in the order it names them.
    ``anchors``
        The lines it points at, as ``(file, first line, last line)``.
        The file is ``None`` for a bare ``:123``, which means "the file
        named just before this" — and means nothing on its own.
    ``cases``
        The test case names the entry names.
    ``counts``
        The run counts the entry states, as
        ``(text, total, says something failed)``.
    ``case_anchors``
        The cases the entry anchors at a line of their own, as
        ``(case name, file, line)``.  The file is ``None`` when the
        entry named no file before the anchor.
    ``symbol_anchors``
        The symbols the entry points at by name, as
        ``(file, first line, last line, symbol name)`` — a citation
        that names the thing it points at.
    """

    text: str
    files: tuple[str, ...]
    anchors: tuple[tuple[str | None, int, int], ...]
    cases: tuple[str, ...]
    counts: tuple[tuple[str, int, bool], ...]
    case_anchors: tuple[tuple[str, str | None, int], ...]
    symbol_anchors: tuple[tuple[str, int, int, str], ...]


def _ledger_block(text: str, marker: str) -> list[str]:
    """The lines of the merge ledger inside ``text``.

    The block starts at the sentence that opens the ledger and ends
    where the next top-level entry of the changelog starts.
    """
    lines = text.splitlines()
    start = next(
        (index for index, line in enumerate(lines) if marker in line), None
    )
    if start is None:
        return []
    end = len(lines)
    for index in range(start + 1, len(lines)):
        if lines[index].startswith("- **"):
            end = index
            break
    return lines[start:end]


def _ledger_entries(block: list[str]) -> list[str]:
    """The ledger's entries — one per bullet — as text.

    The preamble that opens the ledger is not an entry: it is the
    sentence that says what the ledger is for, and it is not a leftover.
    """
    entries: list[str] = []
    current: list[str] = []
    for line in block:
        if line.startswith("  - "):
            if current:
                entries.append("\n".join(current))
            current = [line]
        elif current:
            current.append(line)
    if current:
        entries.append("\n".join(current))
    return entries


def _claims(entry: str) -> _Claims:
    """Read one ledger entry's claims off its text."""
    files: list[str] = []
    anchors: list[tuple[str | None, int, int]] = []
    cases: list[str] = []
    case_anchors: list[tuple[str, str | None, int]] = []
    current: str | None = None
    # The case name the last backticked token carried, if it was one.
    # A bare ``:123`` right after a case name is that case's anchor;
    # anything else in between breaks the pair.
    previous_case: str | None = None

    for match in _BACKTICK.finditer(entry):
        token = match.group(1)

        as_file = _FILE_TOKEN.match(token)
        if as_file:
            current = as_file.group("path")
            if current not in files:
                files.append(current)
            if as_file.group("line"):
                first = int(as_file.group("line"))
                last = int(as_file.group("last") or first)
                anchors.append((current, first, last))
            previous_case = None
            continue

        bare = _BARE_LINE.match(token)
        if bare:
            first = int(bare.group("line"))
            last = int(bare.group("last") or first)
            anchors.append((current, first, last))
            if previous_case is not None:
                case_anchors.append((previous_case, current, first))
            previous_case = None
            continue

        if _CASE_NAME.match(token):
            cases.append(token)
            previous_case = token
            continue

        previous_case = None

    counts: list[tuple[str, int, bool]] = []
    for match in _PARENTHESIS.finditer(entry):
        body = match.group(1)
        if "passed" not in body and "failed" not in body:
            continue
        numbers = _NUMBER_WITH_WORD.findall(body)
        if not numbers:
            continue
        total = sum(int(number) for number, _ in numbers)
        failed = any(
            int(number) > 0 and word in _FAILURE_WORDS
            for number, word in numbers
        )
        counts.append((body, total, failed))

    return _Claims(
        text=entry,
        files=tuple(files),
        anchors=tuple(anchors),
        cases=tuple(cases),
        counts=tuple(counts),
        case_anchors=tuple(case_anchors),
        symbol_anchors=tuple(
            (
                match.group("path"),
                int(match.group("line")),
                int(match.group("last") or match.group("line")),
                match.group("name"),
            )
            for match in _NAMED_ANCHOR.finditer(entry)
        ),
    )


def _named_tokens(text: str) -> set[str]:
    """The names a piece of text carries.

    Translated prose around them, untranslated names inside them — the
    rule the bilingual orphan-reaper gate follows.  These are the names
    that have to match across the two languages: a path, a case name, a
    commit.
    """
    tokens = set(_BACKTICK.findall(text))
    tokens.update(_COMMIT.findall(text))
    return tokens


def _test_cases_in(path: Path) -> set[str]:
    """The test cases a file defines."""
    if not path.is_file():
        return set()
    return set(_TEST_DEF.findall(path.read_text(encoding="utf-8")))


def _anchor_problems(claims: _Claims) -> list[str]:
    """Why the entry's ``file:line`` citations do not resolve."""
    problems: list[str] = []
    for path, first, last in claims.anchors:
        if path is None:
            problems.append(
                f":{first} — a line number with no file: the entry says "
                "which line, not which file"
            )
            continue
        target = _REPO_ROOT / path
        if not target.is_file():
            problems.append(f"{path}:{first} — the file is not in the tree")
            continue
        lines = len(target.read_text(encoding="utf-8").splitlines())
        if first < 1 or last > lines:
            problems.append(
                f"{path}:{first} — the file has {lines} lines"
            )
    return problems


def _blank_anchor_problems(claims: _Claims) -> list[str]:
    """Why a cited line opens on a line that says nothing.

    A range that opens on a blank line points at the gap in front of
    the rule rather than at the rule: the reader lands on an empty
    line and has to go looking for what the entry meant.  A line
    number that resolves is exactly the kind of rot that nothing else
    in this file sees — the existence check is satisfied by a blank
    line just as happily as by the rule.
    """
    problems: list[str] = []
    for path, first, _last in claims.anchors:
        if path is None:
            continue
        target = _REPO_ROOT / path
        if not target.is_file():
            continue
        lines = target.read_text(encoding="utf-8").splitlines()
        if not 1 <= first <= len(lines):
            continue
        if lines[first - 1].strip():
            continue
        problems.append(
            f"{path}:{first} — the line the citation opens on is blank"
        )
    return problems


def _case_anchor_problems(claims: _Claims) -> list[str]:
    """Why a case is anchored at a line that is not its own definition.

    The ledger names a case and then points at a line: the reader
    follows the pointer expecting to land on that case.  A pointer
    that lands on some *other* case's definition is a stale reference
    wearing a live one's clothes — the line is there, the case is
    there, and the two have stopped meaning each other.  No other
    check in this file can see that: the line resolves, and the case
    is defined somewhere in the file.
    """
    problems: list[str] = []
    for case, path, line in claims.case_anchors:
        if path is None:
            continue
        target = _REPO_ROOT / path
        if not target.is_file():
            continue
        lines = target.read_text(encoding="utf-8").splitlines()
        if not 1 <= line <= len(lines):
            continue
        defined = _DEF_LINE.match(lines[line - 1])
        if defined is not None and defined.group("name") == case:
            continue
        problems.append(
            f"{case} (:{line}) — {path}:{line} is not that case's definition"
        )
    return problems


def _case_problems(claims: _Claims) -> list[str]:
    """Why the entry's test case names are not in the files it names."""
    holders: dict[str, set[str]] = {}
    for path in claims.files:
        for name in _test_cases_in(_REPO_ROOT / path):
            holders.setdefault(name, set()).add(path)

    problems: list[str] = []
    for case in claims.cases:
        where = holders.get(case, set())
        if not where:
            problems.append(
                f"{case} — none of the files this entry names defines it"
            )
        elif len(where) > 1:
            problems.append(
                f"{case} — defined in {sorted(where)}: the entry does not "
                "say which file it means"
            )
    return problems


def _symbol_anchor_problems(claims: _Claims) -> list[str]:
    """Why a symbol the ledger points at is not on the line it points at.

    The ledger names a function and points at the line the function
    lives on.  The two have to mean each other: when the named symbol
    *is* defined in the file the citation is in, the cited line has to
    be a line that carries it.  Otherwise the reader follows the
    pointer and arrives at somebody else's code — and no other check
    in this file can tell, because the line resolves, the line is not
    blank, and the symbol exists.

    A symbol with no definition in the cited file is left alone: the
    ledger is naming an element that is gone and pointing at where it
    used to live, and there is no definition left to find.
    """
    problems: list[str] = []
    for path, first, last, name in claims.symbol_anchors:
        target = _REPO_ROOT / path
        if not target.is_file():
            continue
        text = target.read_text(encoding="utf-8")
        lines = text.splitlines()
        if not 1 <= first <= len(lines) or last > len(lines):
            continue
        definition = next(
            (
                text.count("\n", 0, found.start("name")) + 1
                for found in _DEF.finditer(text)
                if found.group("name") == name
            ),
            None,
        )
        if definition is None:
            # The element is gone; the ledger points at where it used
            # to live, and there is no definition to hold it to.
            continue
        if any(name in line for line in lines[first - 1:last]):
            continue
        where = f"{path}:{first}" if first == last else f"{path}:{first}-{last}"
        problems.append(
            f"{where} — the ledger cites it for {name}, but that line does "
            f"not carry {name} (the definition is at {path}:{definition})"
        )
    return problems


def _value_anchor_problems(claims: _Claims) -> list[str]:
    """Why a value the ledger cites is not carried by the lines it cites.

    The ledger quotes a digest — the exact bytes a freeze holds — and
    points at the line the freeze holds it on.  The two have to mean
    each other: the cited file has to carry the digest, the cited line
    has to be a line that carries it, and every line of that file that
    carries it has to be cited.

    A comment that *mentions* the digest does not carry it: the note
    that says "the pin was moved to X" is not the pin.  A citation that
    lands on such a note resolves, is not blank, and leaves every other
    check in this file happy — while sending the reader to the
    explanation instead of to the thing being explained.

    A file that carries no digest at all is left alone: the ledger may
    be quoting a value that belongs to another file, or naming an
    element that is gone.
    """
    problems: list[str] = []
    values = set(_PIN_VALUE.findall(claims.text))
    if not values:
        return problems

    for path in dict.fromkeys(
        path for path, _first, _last in claims.anchors if path is not None
    ):
        target = _REPO_ROOT / path
        if not target.is_file():
            continue
        lines = target.read_text(encoding="utf-8").splitlines()
        here = [
            value for value in values if any(value in line for line in lines)
        ]
        if not here:
            continue
        carriers = [
            index
            for index, line in enumerate(lines, start=1)
            if any(value in line for value in here)
            and not line.strip().startswith("#")
        ]
        citations = [
            (first, last)
            for anchor_path, first, last in claims.anchors
            if anchor_path == path
        ]
        for first, last in citations:
            if any(first <= carrier <= last for carrier in carriers):
                continue
            problems.append(
                f"{path}:{first} — the ledger pins a value here, but no "
                "line this citation covers carries it"
            )
        for carrier in carriers:
            if any(first <= carrier <= last for first, last in citations):
                continue
            problems.append(
                f"{path}:{carrier} — carries the pinned value, but no "
                "citation of the ledger covers it"
            )
    return problems


def _count_problems(claims: _Claims) -> list[str]:
    """Why the entry's run counts do not match the tree."""
    sizes = {
        path: len(_test_cases_in(_REPO_ROOT / path)) for path in claims.files
    }
    problems: list[str] = []
    for body, total, failed in claims.counts:
        if failed:
            problems.append(
                f"({body}) — the ledger states a failing run; the tree has "
                "no failing case for it to count"
            )
        elif total not in sizes.values() and total != len(claims.cases):
            problems.append(
                f"({body}) — no file this entry names has {total} cases "
                f"(they have {sorted(sizes.values())}), and the entry names "
                f"{len(claims.cases)}"
            )
    return problems


def _parity_problems(
    english: list[_Claims], chinese: list[_Claims]
) -> list[str]:
    """Why the two languages do not name the same things."""
    if len(english) != len(chinese):
        return [
            f"the two ledgers have {len(english)} and {len(chinese)} entries"
        ]
    problems: list[str] = []
    for index, (en, zh) in enumerate(zip(english, chinese), start=1):
        en_tokens = _named_tokens(en.text)
        zh_tokens = _named_tokens(zh.text)
        if en_tokens != zh_tokens:
            problems.append(
                f"entry {index}: only in CHANGELOG.md "
                f"{sorted(en_tokens - zh_tokens)}, only in CHANGELOG.zh.md "
                f"{sorted(zh_tokens - en_tokens)}"
            )
    return problems


def _ledger_claims(path: Path) -> list[_Claims]:
    """The claims of one changelog's merge ledger."""
    marker = _SECTION_MARKERS[path.name]
    text = path.read_text(encoding="utf-8")
    return [
        _claims(entry)
        for entry in _ledger_entries(_ledger_block(text, marker))
    ]


# ---------------------------------------------------------------------------
# The checks
# ---------------------------------------------------------------------------


def test_every_line_the_ledger_cites_is_in_the_tree() -> None:
    """Every ``file:line`` the ledger points at resolves.

    A ledger that points at a line which is no longer there points at
    nothing — and the reader has no way to tell that from the ledger
    alone.  The line has to *be there*.

    What the line *says* is still a review job: no check here reads a
    rule off a line and decides the ledger describes it.  What this
    gate does check is where the pointer *sits* — a cited range opens
    on a line that says something, and a case the ledger anchors at a
    line is anchored at its own definition.  Those two are checked
    below, and they are not the same claim as "the line says what the
    ledger says it says": a pointer can resolve, be blank, and be a
    stranger's line all at once, and the reader is left with nothing
    to follow.
    """
    for path in _CHANGELOGS:
        for entry in _ledger_claims(path):
            problems = _anchor_problems(entry)
            assert not problems, (
                f"{path.name} points at lines the tree does not have: "
                f"{problems}"
            )


def test_every_cited_range_opens_on_a_line_that_says_something() -> None:
    """Every cited line opens on a line that says something.

    A range that opens on a blank line points at the gap in front of
    the rule rather than at the rule.  The line number resolves, so
    without this check that rot is invisible: a reader follows the
    pointer, lands on an empty line, and concludes the entry lies.
    """
    for path in _CHANGELOGS:
        for entry in _ledger_claims(path):
            problems = _blank_anchor_problems(entry)
            assert not problems, (
                f"{path.name} cites lines that open on a blank line: "
                f"{problems}"
            )


def test_every_case_the_ledger_names_is_in_the_file_it_is_attributed_to() -> (
    None
):
    """Every ``test_*`` name the ledger names is defined where it says.

    A name that is in no file is a name the tree does not have.  The
    ledger would be pointing a reader at a case as if it were still
    there — which is exactly how the ledger came to name five cases that
    ``bc1e786`` had already rewritten away.
    """
    for path in _CHANGELOGS:
        for entry in _ledger_claims(path):
            problems = _case_problems(entry)
            assert not problems, (
                f"{path.name} names cases the tree does not have: {problems}"
            )


def test_every_case_anchored_at_a_line_is_anchored_at_its_definition() -> None:
    """A case the ledger points at is pointed at by its own definition.

    The ledger names a case and then points at a line.  The two have to
    mean each other: a pointer that lands on another case's definition
    is a stale reference wearing a live one's clothes — the line
    resolves, the case exists, and neither check above can see that
    they have stopped meaning each other.
    """
    for path in _CHANGELOGS:
        for entry in _ledger_claims(path):
            problems = _case_anchor_problems(entry)
            assert not problems, (
                f"{path.name} points cases at lines that are not their "
                f"definitions: {problems}"
            )


def test_the_two_languages_name_the_same_things() -> None:
    """The two changelogs name the same names, entry by entry.

    The prose is translated — the names are not.  If one language names
    a leftover the other does not, the reader of that language learns
    about a merge leftover the other reader never hears about, and the
    two files stop being one record in two languages.
    """
    english = _ledger_claims(_CHANGELOGS[0])
    chinese = _ledger_claims(_CHANGELOGS[1])

    problems = _parity_problems(english, chinese)
    assert not problems, (
        f"the two merge ledgers do not name the same things: {problems}"
    )


def test_the_counts_the_ledger_states_agree_with_the_tree() -> None:
    """The run counts the ledger states are the tree's counts.

    A count written into prose is a snapshot, and the next edit to the
    file makes it a lie nobody is told about.  Handing the count to this
    gate turns that silence into a red run: the count is checked here
    instead of being asserted in the ledger.
    """
    for path in _CHANGELOGS:
        for entry in _ledger_claims(path):
            problems = _count_problems(entry)
            assert not problems, (
                f"{path.name} states counts the tree does not have: "
                f"{problems}"
            )


def test_every_symbol_the_ledger_points_at_is_on_the_line_it_points_at() -> (
    None
):
    """A symbol the ledger points at is on the line it points at.

    The ledger names a function and then points at the line the
    function lives on.  The two have to mean each other: when the
    named symbol *is* defined in the file the citation is in, the
    cited line has to be a line that carries it.

    A pointer that resolves, is not blank, and lands on an unrelated
    line is invisible to every other check in this file — the line is
    there, the symbol is there, and the reader who follows the
    pointer arrives at somebody else's code.  That is exactly how
    ``backend/verification_loop.py:8317`` came to be cited for
    ``_record_verification_terminal`` after the function moved to
    ``:8355``: the citation still resolved, it just no longer pointed
    at what it claimed to point at.

    A symbol that is *not* defined in the file the ledger cites is
    left alone: the ledger is naming an element that is gone and
    pointing at where it used to live, and there is no definition
    left to find.
    """
    for path in _CHANGELOGS:
        for entry in _ledger_claims(path):
            problems = _symbol_anchor_problems(entry)
            assert not problems, (
                f"{path.name} points symbols at lines that do not carry "
                f"them: {problems}"
            )


def test_every_value_the_ledger_cites_is_carried_where_it_points() -> None:
    """A value the ledger cites is carried by the line it cites.

    The ledger quotes a sha256 digest — the exact bytes a freeze holds
    — and points at the line the freeze holds it on.  The two have to
    mean each other: the cited file has to carry the digest, the cited
    line has to be a line that carries it, and every line of that file
    that carries it has to be cited.

    A pointer that resolves, is not blank, and lands on a comment that
    merely *mentions* the digest is a stale reference wearing a live
    one's clothes — the reader follows the pointer and arrives at the
    note that explains the pin instead of at the pin.  No check above
    can see that: the digest is on the page, the line resolves, and the
    line is not blank.
    """
    for path in _CHANGELOGS:
        for entry in _ledger_claims(path):
            problems = _value_anchor_problems(entry)
            assert not problems, (
                f"{path.name} cites a value at lines that do not carry it: "
                f"{problems}"
            )


# ---------------------------------------------------------------------------
# The negative controls: each check has to be able to go red
# ---------------------------------------------------------------------------


def _a_ledger_entry(text: str) -> _Claims:
    """The claims of a ledger entry written on purpose."""
    return _claims(text)


def _the_first_blank_line(path: Path) -> int:
    """The number of the first line of ``path`` that says nothing.

    Used to write a ledger that opens a citation on a blank line
    without hard-coding a line number that the tree may move.
    """
    for index, text in enumerate(
        path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        if not text.strip():
            return index
    raise AssertionError(f"{path} has no blank line to point at")


def _a_definition_line_other_than(path: Path, case: str) -> int:
    """The number of a line that defines some case other than ``case``.

    Used to write a ledger that points a case at the wrong line
    without hard-coding a line number that the tree may move.
    """
    for index, text in enumerate(
        path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        if text.startswith("def test_") and not text.startswith(f"def {case}("):
            return index
    raise AssertionError(f"{path} defines no case other than {case}")


def test_a_ledger_citing_a_line_that_is_not_there_is_reported() -> None:
    """A citation into a line the file does not have is reported."""
    entry = _a_ledger_entry(
        "  - *A side —* `backend/verification_loop.py:999999` is not in the\n"
        "    merged tree."
    )

    problems = _anchor_problems(entry)

    assert problems, "a citation past the end of the file passed the check"
    assert "999999" in problems[0]


def test_a_ledger_citing_a_range_that_opens_on_a_blank_line_is_reported() -> (
    None
):
    """A range that opens on a blank line is reported.

    A range that starts on an empty line points at the gap in front of
    the rule rather than at the rule: the reader lands on nothing and
    has to go looking for what the entry meant.  The line number
    resolves, so the existence check above sees nothing wrong with it.
    """
    target = _REPO_ROOT / "backend/routes/verification.py"
    blank = _the_first_blank_line(target)

    entry = _a_ledger_entry(
        "  - *A side —* `backend/routes/verification.py:"
        f"{blank}-{blank + 1}` is not in the\n"
        "    merged tree."
    )

    problems = _blank_anchor_problems(entry)

    assert problems, "a range opening on a blank line passed the check"
    assert str(blank) in problems[0]


def test_a_ledger_naming_a_case_that_does_not_exist_is_reported() -> None:
    """A case name that is in no file is reported."""
    entry = _a_ledger_entry(
        "  - *A side —* `test_a_case_nobody_wrote` in\n"
        "    `backend/tests/unit/test_single_write_verification_repo.py` "
        "is not in the tree."
    )

    problems = _case_problems(entry)

    assert problems, "a case name that exists nowhere passed the check"
    assert "test_a_case_nobody_wrote" in problems[0]


def test_a_ledger_anchoring_a_case_at_another_case_is_reported() -> None:
    """A case anchored at a line that is not its own is reported.

    The ledger names a case and then points at a line: the reader
    follows the pointer expecting to land on that case.  A pointer
    that lands on some *other* case's definition is a stale reference
    wearing a live one's clothes — the line is there, the case is
    there, and the two have stopped meaning each other.  Nothing else
    in this gate can see that.
    """
    repo = _REPO_ROOT / "backend/tests/unit/test_single_write_verification_repo.py"
    other = _a_definition_line_other_than(
        repo, "test_a_replayed_reset_writes_no_routing_row"
    )

    entry = _a_ledger_entry(
        "  - *A side —* `backend/tests/unit/test_single_write_verification_repo.py`\n"
        "    `test_a_replayed_reset_writes_no_routing_row` (`:"
        f"{other}`).\n"
    )

    problems = _case_anchor_problems(entry)

    assert problems, "a case anchored at another case's line passed the check"
    assert "test_a_replayed_reset_writes_no_routing_row" in problems[0]


def test_two_languages_naming_different_things_are_reported() -> None:
    """A ledger whose two languages disagree is reported."""
    english = [_claims("  - *A side —* `backend/verification_loop.py:1708`")]
    chinese = [_claims("  - *某一侧 ——* `backend/verification_loop.py:1709`")]

    problems = _parity_problems(english, chinese)

    assert problems, "two ledgers naming different things passed the check"
    assert "entry 1" in problems[0]


def test_a_ledger_stating_a_count_the_tree_does_not_have_is_reported() -> (
    None
):
    """A run count the tree does not have is reported.

    The count in the ledger is the part that used to rot: the file was
    rewritten and the count nobody checked went on describing the run
    that no longer happens.  Here the file has seven cases and the
    ledger says nine.
    """
    entry = _a_ledger_entry(
        "  - *A side —* `backend/tests/unit/test_single_write_verification_repo.py`\n"
        "    is green today (9 passed)."
    )

    problems = _count_problems(entry)

    assert problems, "a count the tree does not have passed the check"
    assert "9" in problems[0]


def test_a_ledger_stating_a_failing_run_is_reported() -> None:
    """A ledger that states a failing run is reported.

    Nothing in the tree is failing, so a count of failing cases is a
    snapshot of a state that is gone.
    """
    entry = _a_ledger_entry(
        "  - *A side —* `backend/tests/unit/test_single_write_routes.py`\n"
        "    still runs (5 failed, 4 passed)."
    )

    problems = _count_problems(entry)

    assert problems, "a failing run count passed the check"
    assert any("failing run" in problem for problem in problems)


def test_a_ledger_pointing_a_symbol_at_a_line_that_does_not_carry_it_is_reported() -> (
    None
):
    """A symbol cited at a line that does not carry it is reported.

    The citation is fabricated to name ``:8317`` — the line the ledger
    used to cite for ``_record_verification_terminal`` before the
    function moved to ``:8355``.  The line resolves, the symbol *is*
    defined in the file, and the line still does not carry it: the
    exact shape of a stale pointer that no other check in this file
    can see.
    """
    target = _REPO_ROOT / "backend/verification_loop.py"
    lines = target.read_text(encoding="utf-8").splitlines()
    assert len(lines) >= 8317, (
        "backend/verification_loop.py no longer has an 8317th line: this "
        "control has to be rebuilt against the tree"
    )
    assert "_record_verification_terminal" not in lines[8317 - 1], (
        "the 8317th line now carries _record_verification_terminal: this "
        "control has to be rebuilt against the tree"
    )

    entry = _a_ledger_entry(
        "  - *A side —* `backend/verification_loop.py:8317`"
        " (`_record_verification_terminal`) is not in the merged tree.\n"
    )

    problems = _symbol_anchor_problems(entry)

    assert problems, (
        "a symbol cited at a line that does not carry it passed the check"
    )
    assert "8317" in problems[0]


# ---------------------------------------------------------------------------
# The controls for the pinned-value check
# ---------------------------------------------------------------------------


def _the_pinned_value_and_its_file() -> tuple[str, Path]:
    """The value the merge ledger quotes, and the file that carries it.

    Both are read out of the ledger rather than written down here: when
    the pin moves forward, the controls below have to follow it instead
    of pointing at a file that no longer carries it.
    """
    for entry in _ledger_claims(_CHANGELOGS[0]):
        found = _PIN_VALUE.search(entry.text)
        if found is None:
            continue
        value = found.group(0)
        for path, _first, _last in entry.anchors:
            if path is None:
                continue
            target = _REPO_ROOT / path
            if target.is_file() and value in target.read_text(
                encoding="utf-8"
            ):
                return value, target
    raise AssertionError(
        "the merge ledger quotes no pinned value that one of the files it "
        "cites carries"
    )


def _code_lines_carrying(path: Path, value: str) -> list[int]:
    """The numbers of the *code* lines of ``path`` that carry ``value``.

    A line whose content starts with ``#`` is a comment: a comment may
    mention the value while explaining the pin, and a pointer that
    lands there points at the explanation, not at the pin.
    """
    return [
        index
        for index, text in enumerate(
            path.read_text(encoding="utf-8").splitlines(), start=1
        )
        if value in text and not text.strip().startswith("#")
    ]


def _comment_lines_carrying(path: Path, value: str) -> list[int]:
    """The numbers of the comment lines of ``path`` that carry ``value``."""
    return [
        index
        for index, text in enumerate(
            path.read_text(encoding="utf-8").splitlines(), start=1
        )
        if value in text and text.strip().startswith("#")
    ]


def _a_line_not_carrying(path: Path, value: str) -> int:
    """The number of a line of ``path`` that does not carry ``value``."""
    for index, text in enumerate(
        path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        if value not in text and text.strip():
            return index
    raise AssertionError(f"{path} has no line that does not carry {value}")


def _relative(path: Path) -> str:
    """The path of ``path`` the way the ledger writes it."""
    return str(path.relative_to(_REPO_ROOT))


def test_a_ledger_pinning_a_value_at_a_comment_that_mentions_it_is_reported() -> (
    None
):
    """A pin cited at a comment that merely mentions it is reported.

    The comment says the pin was moved *to* the digest; the pin itself
    is a line further down.  A reader who follows the pointer has to
    land on the pin, and the ledger says the pin is here — so it has to
    be here.
    """
    value, gate = _the_pinned_value_and_its_file()
    comments = _comment_lines_carrying(gate, value)
    assert comments, f"{gate} has no comment mentioning the value"

    entry = _a_ledger_entry(
        "  - *A side —* the pin is `"
        f"{value}` at\n"
        f"    `{_relative(gate)}:{comments[0]}`.\n"
    )

    problems = _value_anchor_problems(entry)

    assert problems, "a pin cited at a comment line passed the check"
    assert any(
        f"{_relative(gate)}:{comments[0]} " in problem
        for problem in problems
    ), f"the comment line was not named: {problems}"


def test_a_ledger_pinning_a_value_at_a_line_that_does_not_carry_it_is_reported() -> (
    None
):
    """A pin cited at a line that does not carry it is reported.

    The line resolves and is not blank, and the digest is nowhere near
    it: the pointer names a line the pin does not live on.
    """
    value, gate = _the_pinned_value_and_its_file()
    other = _a_line_not_carrying(gate, value)

    entry = _a_ledger_entry(
        "  - *A side —* the pin is `"
        f"{value}` at\n"
        f"    `{_relative(gate)}:{other}`.\n"
    )

    problems = _value_anchor_problems(entry)

    assert problems, "a pin cited at a line that does not carry it passed"
    assert any(
        f"{_relative(gate)}:{other} " in problem for problem in problems
    ), f"the line that does not carry the value was not named: {problems}"


def test_a_ledger_covering_only_one_of_the_pins_it_quotes_is_reported() -> None:
    """A ledger that cites one of two pins is reported.

    The gate holds the digest in two tables.  A ledger that points at
    one of them and says nothing about the other has not told the
    reader where the second pin lives.
    """
    value, gate = _the_pinned_value_and_its_file()
    carriers = _code_lines_carrying(gate, value)
    assert len(carriers) >= 2, (
        f"{gate} carries the value on {len(carriers)} code lines: this "
        "control has to be rebuilt against the tree"
    )

    entry = _a_ledger_entry(
        "  - *A side —* the pin is `"
        f"{value}` at\n"
        f"    `{_relative(gate)}:{carriers[0]}`.\n"
    )

    problems = _value_anchor_problems(entry)

    assert problems, "a ledger covering one of two pins passed the check"
    assert any(
        f"{_relative(gate)}:{carriers[1]} " in problem for problem in problems
    ), f"the pin nobody cited was not named: {problems}"


def test_a_ledger_covering_every_line_that_carries_the_value_is_accepted() -> (
    None
):
    """A ledger that cites every line carrying the value is accepted.

    The positive control: the check must not report a ledger that
    points at all of them.  The line numbers are read out of the tree
    rather than written down, so the control follows the pin when it
    moves.
    """
    value, gate = _the_pinned_value_and_its_file()
    carriers = _code_lines_carrying(gate, value)
    assert carriers, f"{gate} carries the value on no code line"

    citations = " and ".join(
        f"`{_relative(gate)}:{carrier}`" for carrier in carriers
    )
    entry = _a_ledger_entry(
        "  - *A side —* the pin is `"
        f"{value}` at\n"
        f"    {citations}.\n"
    )

    problems = _value_anchor_problems(entry)

    assert not problems, (
        "a ledger citing every line that carries the value was reported: "
        f"{problems}"
    )
