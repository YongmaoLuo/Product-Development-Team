"""The merge ledger states no run counts — a count in prose is a snapshot.

Why this file exists
--------------------
The merge ledger in both changelogs is the record of what one side of
the merge carried and this tree does not carry.  Its entries used to end
with the numbers of one pytest run: a passed count, a deselected count,
a count per file.  Every one of those numbers was a copy of a moment.

The sibling gate ``test_changelog_merge_ledger_claims.py`` already
checks a stated count against the tree — and that check is exactly why
the counts have to go rather than be re-pinned.  A count passes when it
happens to equal the number of cases in some file the entry names, so a
count *invented* to equal that number passes too; and a count that is
merely right today goes stale the next time a file gains or loses a
case.  The ledger is the one record that is supposed not to expire
quietly, and a number copied out of a run is a copy of the past: the
next commit turns it into a lie nobody is told about.

So this gate refuses the shape outright.  The ledger may name *which
gate* pins a fact; it may not state *how many cases ran* when it did.
A gate that runs on every change is the evidence; a number is a
snapshot of one of its runs.

What it pins
------------
1. **Neither changelog's merge ledger states a run count.**  Any
   ``<n> passed`` / ``<n> failed`` / ``<n> deselected`` / ``<n> skipped``
   / ``<n> xfailed`` / ``<n> error`` shape is refused, in either width
   of parenthesis.
2. **Both changelogs carry a merge ledger, and it has entries.**  A
   gate that reads a ledger which is not there checks nothing and says
   nothing: deleting the ledger would leave every rule above passing
   vacuously.  The marker has to be there and the ledger has to have
   entries — this is the non-empty check that closes that gap.

The cases below the checks are the **negative controls**: each takes a
ledger broken on purpose and requires the check above it to *name the
offender*.  Without them, a checker that silently matched nothing would
pass the cases as happily as it passes a correct ledger — and a gate
that cannot go red is not a gate.

Scope, stated honestly: this gate reads the **text** of the two
changelogs.  It does not judge whether a ledger entry is complete —
that is a review job — and it does not decide whether the gate an entry
points at is green: that gate runs on every change, and its own result
is the evidence.  What this gate checks is narrower, and is the part
that actually rots: the ledger must not carry a number that can go
stale behind the gate's back.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

#: The gate module that owns the ledger slicing and parsing lives in this
#: directory, so the directory goes on ``sys.path`` first.  This is the
#: same two lines the sibling gates use for the same reason.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_changelog_merge_ledger_claims import (  # noqa: E402
    _CHANGELOGS,
    _SECTION_MARKERS,
    _ledger_block,
    _ledger_entries,
)

#: A run count written into prose — a number and the word that says what
#: it counts.  The list is the set of words a pytest summary uses, so a
#: count copied out of one is caught whichever word it was copied with.
_RUN_COUNT = re.compile(
    r"\d+\s*(?:failed|passed|deselected|skipped|xfailed|errors?)\b"
)

#: A parenthesised span, in either of the two widths the two changelogs
#: are written in — the English one uses ASCII brackets, the Chinese one
#: uses full-width ones, and both are the same claim.
_PARENTHESIS = re.compile(r"[（(][^()（）]*[)）]")


def _span_around(text: str, start: int) -> tuple[int, int] | None:
    """The parenthesised span ``start`` sits in, if there is one.

    The span is reported rather than the bare match so that a count
    inside a longer parenthesis — ``(1 passed, 18 deselected)`` — is
    named whole: the reader has to see the text that is being refused,
    not a fragment of it.
    """
    for match in _PARENTHESIS.finditer(text):
        if match.start() <= start < match.end():
            return match.start(), match.end()
    return None


def _count_problems(text: str) -> list[str]:
    """Why the text states a run count.

    A number in prose is a copy of one run.  It agrees with the tree
    until the tree moves, and then it is wrong in a way no gate reports:
    the run it describes happened, the tree it describes is not there
    any more, and the sentence goes on saying it is.
    """
    problems: list[str] = []
    seen: set[tuple[int, int]] = set()
    for match in _RUN_COUNT.finditer(text):
        span = _span_around(text, match.start())
        if span is None:
            span = (match.start(), match.end())
        if span in seen:
            continue
        seen.add(span)
        problems.append(
            f"{text[span[0]:span[1]]} — the ledger states a run count; "
            "name the gate that pins the fact instead, and let the count "
            "live in that gate's own result"
        )
    return problems


def _ledger_text(path: Path) -> str:
    """The merge ledger's text in the changelog at ``path``.

    The ledger is the block that opens with the sentence naming what
    the merge left behind and runs until the next top-level entry of
    the changelog starts.
    """
    marker = _SECTION_MARKERS[path.name]
    text = path.read_text(encoding="utf-8")
    return "\n".join(_ledger_block(text, marker))


def _ledger_problems(path: Path) -> list[str]:
    """Why the changelog's merge ledger states a run count."""
    return _count_problems(_ledger_text(path))


# ---------------------------------------------------------------------------
# The checks
# ---------------------------------------------------------------------------


def test_neither_changelog_states_a_run_count_in_its_merge_ledger() -> None:
    """Neither merge ledger states a run count.

    The ledger is the record that has to survive the next commit.  A
    number in it is the one thing in it that cannot: the count
    describes a run that happened once, and the tree it describes is
    the tree of the next commit.
    """
    for path in _CHANGELOGS:
        problems = _ledger_problems(path)
        assert not problems, (
            f"{path.name} states run counts in its merge ledger: {problems}"
        )


def test_both_changelogs_carry_a_merge_ledger_with_entries_in_it() -> None:
    """Both changelogs carry a merge ledger, and it has entries.

    This is the non-empty check.  A gate that reads a ledger which is
    not there checks nothing and says nothing: delete the ledger and
    every rule above it passes without ever having looked at anything.
    The marker has to be there, and what it opens has to have entries —
    otherwise the count rule above it is a rule about nothing.
    """
    for path in _CHANGELOGS:
        marker = _SECTION_MARKERS[path.name]
        text = path.read_text(encoding="utf-8")
        assert marker in text, (
            f"{path.name} carries no merge ledger: the sentence that opens "
            f"it ({marker!r}) is not in the file, so the rules above it "
            "would pass without reading a single entry"
        )

        entries = _ledger_entries(_ledger_block(text, marker))
        assert entries, (
            f"{path.name} carries a merge ledger with no entries in it, so "
            "the rules above it would pass over an empty block"
        )


# ---------------------------------------------------------------------------
# The negative controls: each check has to be able to go red
# ---------------------------------------------------------------------------


def test_an_entry_stating_a_run_count_is_reported() -> None:
    """An entry that states a run count is reported, and the count is named.

    This is the shape the ledger used to carry at the end of an entry:
    the file is green, and the sentence says by how much.  The number is
    what has to go, so the report has to carry the number back.
    """
    entry = (
        "  - *A side —* `backend/verification_loop.py` is gone, and the "
        "gate that pins its disappearance is green (10 passed)."
    )

    problems = _count_problems(entry)

    assert problems, "a run count passed the check"
    assert "10 passed" in problems[0]


def test_an_entry_stating_a_run_count_and_a_selection_is_reported() -> None:
    """An entry that states two counts is reported, and both are named.

    The second number is what a filtered run adds: the count of cases
    that ran beside the count of cases that did not.  Both are copies
    of one run, and the report has to carry the whole parenthesis, not
    the first match inside it.
    """
    entry = (
        "  - *A side —* `backend/tests/unit/test_single_write_routes.py` "
        "passes on this tree (1 passed, 18 deselected)."
    )

    problems = _count_problems(entry)

    assert problems, "a run count passed the check"
    assert "1 passed" in problems[0]
    assert "18 deselected" in problems[0]


def test_an_entry_that_names_a_gate_instead_of_a_count_passes() -> None:
    """An entry that points at a gate states no count, and passes.

    This is the shape the ledger is allowed to have: the sentence says
    which gate pins the fact, and the gate's own result — which is run
    on every change — is the evidence.  Nothing here goes stale, because
    there is no number to go stale.
    """
    entry = (
        "  - *A side —* `backend/verification_loop.py` is gone; the gate "
        "that pins its disappearance is "
        "`backend/tests/static_gates/test_verification_mirror_write_removed.py`."
    )

    assert not _count_problems(entry)
