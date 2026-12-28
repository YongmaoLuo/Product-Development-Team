"""Moving a frozen baseline is a MOVE, not a loosening (2026-12-28).

Why this file exists
--------------------
``backend/verification_loop.py`` is pinned byte for byte by
``FROZEN_R10_SURFACE_SHA256``: the change-surface gate excludes the file
from the diff and holds it still by hashing it instead.  A file that
changes **by design** — reviewed, approved, merged — has to move its
pin forward, and moving a pin is exactly the kind of edit that can fail
in two directions at once:

* **It can be done too well.**  An entry deleted, an exemption added, or
  the equality assertion loosened into a containment check all turn the
  gate green while the file it was written to protect is no longer held
  at all.
* **It can be done by hand.**  A hash copied out of a message is a claim
  about a file rather than a measurement of one, and the first later
  edit of that file slips through a gate that never sees a byte.

So this file pins the move itself:

* the frozen table still carries exactly the entries it carried before
  the move — the same keys, the same count, nothing added, nothing
  dropped;
* the pin on ``backend/verification_loop.py`` is the sha256 of that
  file's bytes **on disk**, measured here rather than trusted;
* the gate's own comparison still walks **every** entry of the table and
  compares it by **equality**, and still asserts that nothing
  mismatched.

The negative controls are the point: each one takes the gate's real
source text, weakens it in the way the failure above takes shape, and
requires the check to go red.  A check that cannot be seen to fail is
not a check.
"""

from __future__ import annotations

import ast
import hashlib
import sys
from pathlib import Path
from typing import List

#: The gate module that owns the frozen table lives in the static-gates
#: directory, so that directory goes on ``sys.path`` first — the same two
#: lines the sibling contract gate uses for the same reason.
_GATE_DIR = Path(__file__).resolve().parent.parent / "static_gates"
sys.path.insert(0, str(_GATE_DIR))

from test_verification_mode_scope_gates import (  # noqa: E402
    FROZEN_R10_SURFACE_SHA256,
    REPO_ROOT,
)

#: The entries the frozen table carried before the 2026-12-28 move.
#:
#: They are written down rather than derived: "the table still says what
#: it said" is only checkable against a recorded baseline.  Deriving them
#: from the table would compare the table with itself and pass.
EXPECTED_TABLE_KEYS = frozenset({
    "frontend/app.js",
    "frontend/style.css",
    "backend/verification_loop.py",
})

#: The file whose pin this move carried forward.
MOVED_FILE = "backend/verification_loop.py"

#: The gate that holds the frozen table byte for byte.
GATE_FILE = _GATE_DIR / "test_verification_mode_scope_gates.py"

#: The function in that gate which does the comparison.
GATE_FUNCTION = "test_r10_waiting_phase_rename_surface_is_frozen"


# ---------------------------------------------------------------------------
# The helper the checks below share
# ---------------------------------------------------------------------------


def gate_problems(source: str) -> List[str]:
    """What is wrong with the frozen gate's own comparison in *source*.

    Three things have to hold, and each of them can be broken in a way
    that leaves the gate green:

    * the gate **walks every entry** of the frozen table — a
      comprehension over a hard-coded file list holds one file and
      leaves the rest free;
    * the gate compares each entry by **equality** — a containment check
      ("is the hash one of the accepted ones?") answers a different
      question and accepts a file it should hold;
    * the gate **asserts** that nothing mismatched — a bare ``assert
      True`` (or a skipped assertion) holds nothing at all.
    """
    problems: List[str] = []
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return [f"the gate's source does not parse: {exc}"]

    functions = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == GATE_FUNCTION
    ]
    if not functions:
        return [f"the gate no longer has a {GATE_FUNCTION}()"]
    gate = functions[0]

    # 1. the comparison walks every entry of the table
    walks_the_table = False
    for node in ast.walk(gate):
        if not isinstance(node, ast.Call):
            continue
        if not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr != "items":
            continue
        if "FROZEN_R10_SURFACE_SHA256" in ast.dump(node.func.value):
            walks_the_table = True
    if not walks_the_table:
        problems.append(
            "the gate no longer walks every entry of FROZEN_R10_SURFACE_SHA256"
        )

    # 2. the mismatched list is built by an EQUALITY comparison
    mismatch_lists = [
        node for node in ast.walk(gate)
        if isinstance(node, ast.ListComp)
    ]
    equality_compared = False
    containment_compared = False
    for comp in mismatch_lists:
        for generator in comp.generators:
            for condition in generator.ifs:
                if not isinstance(condition, ast.Compare):
                    continue
                for op in condition.ops:
                    if isinstance(op, (ast.Eq, ast.NotEq)):
                        equality_compared = True
                    elif isinstance(op, (ast.In, ast.NotIn)):
                        containment_compared = True
    if not equality_compared:
        problems.append(
            "the mismatched list is no longer built by an equality comparison"
        )
    if containment_compared:
        problems.append(
            "the mismatched list is built by a containment check — that "
            "answers a different question than an equality comparison"
        )

    # 3. the gate ASSERTS that nothing mismatched
    asserts_equality = False
    for node in ast.walk(gate):
        if not isinstance(node, ast.Assert):
            continue
        test = node.test
        if not isinstance(test, ast.Compare) or len(test.ops) != 1:
            continue
        if not isinstance(test.ops[0], ast.Eq):
            continue
        if isinstance(test.left, ast.Name) and test.left.id == "mismatched":
            asserts_equality = True
    if not asserts_equality:
        problems.append(
            "the gate no longer asserts `mismatched == []`"
        )

    return problems


# ---------------------------------------------------------------------------
# 1. The table still holds the same entries
# ---------------------------------------------------------------------------


def test_the_frozen_table_still_holds_the_same_entries() -> None:
    """The move changed a value, not a set.

    An entry dropped from the table is a file the gate stops holding; an
    entry added is a file the gate starts holding.  Both turn the gate
    green while changing what it means.
    """
    assert set(FROZEN_R10_SURFACE_SHA256) == set(EXPECTED_TABLE_KEYS), (
        "the frozen table changed its entry set: expected "
        f"{sorted(EXPECTED_TABLE_KEYS)}, got "
        f"{sorted(FROZEN_R10_SURFACE_SHA256)}"
    )
    assert len(FROZEN_R10_SURFACE_SHA256) == len(EXPECTED_TABLE_KEYS), (
        "the frozen table changed its entry count: expected "
        f"{len(EXPECTED_TABLE_KEYS)}, got {len(FROZEN_R10_SURFACE_SHA256)}"
    )


def test_the_moved_file_is_still_pinned() -> None:
    """The file the move carried forward is still in the table.

    The move moved a pin.  A pin that was *dropped* instead of moved
    would leave the file free — and the table would still be green.
    """
    assert MOVED_FILE in FROZEN_R10_SURFACE_SHA256, (
        f"{MOVED_FILE} is no longer pinned by the frozen table: the pin "
        "was dropped, not moved"
    )


# ---------------------------------------------------------------------------
# 2. The pin is a measurement, not a claim
# ---------------------------------------------------------------------------


def test_the_moved_pin_is_the_hash_of_the_file_on_disk() -> None:
    """The pin is the sha256 of the file's own bytes.

    A pin that was typed by hand — or left at the pre-move value — is a
    claim about a file.  This one is measured here, from the same bytes
    the gate compares.
    """
    frozen = FROZEN_R10_SURFACE_SHA256[MOVED_FILE]
    actual = hashlib.sha256(
        (REPO_ROOT / MOVED_FILE).read_bytes()
    ).hexdigest()
    assert frozen == actual, (
        f"the frozen pin on {MOVED_FILE} does not match the file on disk:\n"
        f"  frozen: {frozen}\n  actual: {actual}"
    )


def test_the_pin_is_written_down_in_the_gate_source() -> None:
    """The value in the table is the value in the gate's own source text.

    The gate compares the table as it was IMPORTED, and an imported
    constant is whatever the source says it is.  So the literal in the
    source is compared with the bytes on disk as well: the value that
    is checked is the value that is actually written down.
    """
    source = GATE_FILE.read_text(encoding="utf-8")
    frozen = FROZEN_R10_SURFACE_SHA256[MOVED_FILE]
    assert frozen in source, (
        f"the frozen pin on {MOVED_FILE} is not written down in the gate's "
        "own source — the pin was dropped, not moved"
    )


# ---------------------------------------------------------------------------
# 3. The gate itself was not loosened
# ---------------------------------------------------------------------------


def test_the_gate_still_compares_every_entry_by_equality() -> None:
    """The gate still does what it was written to do.

    Every entry of the table, compared by equality, and an assertion
    that nothing mismatched.
    """
    problems = gate_problems(GATE_FILE.read_text(encoding="utf-8"))
    assert problems == [], (
        "the frozen gate was loosened:\n  " + "\n  ".join(problems)
    )


# ---------------------------------------------------------------------------
# 4. The negative controls — the check has teeth
# ---------------------------------------------------------------------------


def test_a_containment_check_instead_of_equality_is_caught() -> None:
    """**Negative control.**  A containment check is caught.

    "Is this hash one of the accepted ones?" accepts a file the gate
    should hold.  The gate's own source text is weakened in exactly that
    way here, and the check has to go red on it.
    """
    source = GATE_FILE.read_text(encoding="utf-8")
    weakened = source.replace(
        ".hexdigest() != expected",
        ".hexdigest() not in (expected,)",
    )
    assert weakened != source, (
        "the gate's comparison text changed — this negative control no "
        "longer weakens anything"
    )
    problems = gate_problems(weakened)
    assert problems != [], (
        "the check accepted a gate that compares by containment instead "
        "of equality — it would not have caught that loosening"
    )


def test_a_weakened_assertion_is_caught() -> None:
    """**Negative control.**  A dropped assertion is caught.

    ``assert mismatched == []`` is the assertion that holds the table.
    Replacing it with something that is always true turns the gate
    green while it holds nothing; the check has to go red on that.
    """
    source = GATE_FILE.read_text(encoding="utf-8")
    weakened = source.replace(
        "assert mismatched == [],",
        "assert True,",
    )
    assert weakened != source, (
        "the gate's assertion text changed — this negative control no "
        "longer weakens anything"
    )
    problems = gate_problems(weakened)
    assert problems != [], (
        "the check accepted a gate whose assertion was weakened — it "
        "would not have caught that loosening"
    )


def test_a_hard_coded_file_list_is_caught() -> None:
    """**Negative control.**  A gate that stops walking the table is caught.

    A comparison over a hard-coded list of files holds those files and
    lets the rest of the table go free.  The check has to go red on it.
    """
    source = GATE_FILE.read_text(encoding="utf-8")
    weakened = source.replace(
        "for rel, expected in FROZEN_R10_SURFACE_SHA256.items()",
        "for rel, expected in [(MOVED_FILE, 'deadbeef')]",
    )
    assert weakened != source, (
        "the gate's iteration text changed — this negative control no "
        "longer weakens anything"
    )
    problems = gate_problems(weakened)
    assert problems != [], (
        "the check accepted a gate that no longer walks the frozen table "
        "— it would not have caught that loosening"
    )
