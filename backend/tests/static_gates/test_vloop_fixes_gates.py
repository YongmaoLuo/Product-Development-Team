"""2026-12-20 — the contract the vLoop fixes are not allowed to erode.

What this gate is
-----------------
The vLoop fixes (PR ``20261220-vloop-fixes``) shipped three kinds of
artefact: seven negative-control scripts, one budget constant, and a
set of test suites.  None of them is the fix itself — the fix is in
``backend/`` — and every one of them can rot silently:

* **The seven negative controls.**  ``scripts/negctl_vloop_defect1.sh``
  … ``negctl_vloop_defect7.sh`` are the controls for defects 1–7: each
  one installs the *pre-fix* source into a copy of ``backend/`` and
  shows that the regression suite is red on it, then restores the copy
  and shows the suite is green again.  A control that is deleted stops
  proving anything, and nothing else in the repository would notice:
  a green behavioural suite measures a difference between two versions
  of the same code unless somebody proves the difference was there to
  begin with.
* **The budget constant.**  ``ClaudeCodingTool.MAX_PROMPT_TOKENS`` is
  180K.  The judgment-sharding fix (defect 5) *shards* the results; it
  does not raise the ceiling.  The cheapest way to make a budget-shaped
  bug disappear is to raise the budget, so the ceiling is pinned.
* **The marker registry.**  ``backend/pytest.ini`` runs
  ``--strict-markers`` and the CI lanes select by marker expression, so
  a new marker is not a one-line addition: it is a name the default
  lanes must be shown to exclude, the serial lane must be shown to
  collect, and a frozen baseline has to be written down next to the
  lane that owns it.  The marker list is frozen — this gate checks that
  the freeze still holds, without touching the frozen list.

What this gate does NOT do
--------------------------
It does not run the negative controls (that is CI's job — see
``test_ci_wires_negctl.py``), and it does not check that the suites
they drive are green.  It checks the *shape* of the contract: the
scripts exist, they verify what they copy by digest and byte
comparison, they never reach for a bare ``diff`` (see below), the
ceiling did not move, and no marker was added.

The bare-``diff`` rule
----------------------
On macOS a ``diff`` on ``PATH`` is not necessarily ``/usr/bin/diff``:
a toolchain installed earlier on the ``PATH`` can shadow it with a
binary that reports "no differences" for files that differ.  A negative
control that compares two trees with a hijacked ``diff`` therefore
*proves the opposite of what it claims*.  The controls are written
against ``cmp`` and ``shasum -a 256``; this gate keeps them that way,
and permits ``git diff`` (a git subcommand, not a ``PATH`` lookup) and
an absolute ``/usr/bin/diff``.

Scope, stated honestly: this reads files.  It cannot prove that the
controls still *pass* — only that they are still there, still hash
what they copy, and still compare bytes the honest way.
"""

from __future__ import annotations

import ast
import configparser
import re
import sys
from pathlib import Path

#: The repository root. Every path below is spelled from here, so the
#: gate does not care which directory pytest was started in.
REPO_ROOT = Path(__file__).resolve().parents[3]

#: ``backend/`` — needed for the import of ``coding_tool`` below.
BACKEND_DIR = REPO_ROOT / "backend"

#: Where the negative controls live.
SCRIPTS_DIR = REPO_ROOT / "scripts"

#: The registry the suite runs under (``--strict-markers``).
BACKEND_PYTEST_INI = BACKEND_DIR / "pytest.ini"

#: The registry whose frozen baseline this gate reads.  The baseline
#: lives in the macOS keychain gate because that is the gate that
#: froze it; it is *read* here, never *written* — a gate that edits the
#: baseline it compares against is not a gate.
FROZEN_MARKER_SOURCE = (
    BACKEND_DIR
    / "tests"
    / "static_gates"
    / "test_keychain_macos_job_is_a_merge_gate.py"
)

#: The seven negative controls, one per defect of this PRD.  Spelled
#: out rather than generated: the numbers are the defects, and a
#: generated name would silently accept a defect 8 (or a defect 0).
NEGCTL_SCRIPTS = (
    "negctl_vloop_defect1.sh",
    "negctl_vloop_defect2.sh",
    "negctl_vloop_defect3.sh",
    "negctl_vloop_defect4.sh",
    "negctl_vloop_defect5.sh",
    "negctl_vloop_defect6.sh",
    "negctl_vloop_defect7.sh",
)

#: The prefix the controls share, used to catch a control that is
#: renamed out of the family (the check below compares the *set* of
#: files in ``scripts/`` against :data:`NEGCTL_SCRIPTS`).
NEGCTL_PREFIX = "negctl_vloop_defect"

#: The digest command the controls use to prove that the file they
#: restored is byte-for-byte the file they took out.
_HASH_COMMAND = "shasum -a 256"

#: The byte comparison the controls use for the same purpose.
_BYTE_COMPARE = re.compile(r"(?<![\w./-])cmp(?![\w./-])")

#: A ``diff`` used as a command.  The lookbehind rejects a path
#: (``/usr/bin/diff`` — the form that is safe) and the lookahead
#: rejects an English word (``differs``, ``different`` — neither is a
#: command).  ``git diff`` is excluded by the caller, because that is
#: a git subcommand and not a ``PATH`` lookup.
_BARE_DIFF = re.compile(r"(?<![\w./-])diff(?![\w./-])")

#: ``git diff`` — a git subcommand.  ``git`` is a word boundary away
#: from the ``diff`` token.
_GIT_DIFF = re.compile(r"\bgit\s+$")

#: Pytest's own decorators.  They are not registry entries and must
#: not be demanded of ``backend/pytest.ini``.
_BUILTIN_MARKERS = frozenset(
    {
        "deprecated",
        "filterwarnings",
        "parametrize",
        "raises",
        "skip",
        "skipif",
        "ufunc",
        "usfixtures",
        "warning",
        "xfail",
    }
)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _script_path(name: str) -> Path:
    """The path of one negative control."""
    return SCRIPTS_DIR / name


def _code_lines(text: str) -> list[tuple[int, str]]:
    """The lines of a shell script that are code, with their numbers.

    A comment-only line is dropped: a control is *allowed* to mention
    ``diff`` in prose (this very rule is written down in one of them),
    and a gate that cannot tell a mention from a call is a gate that
    cries wolf.
    """
    out: list[tuple[int, str]] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        out.append((lineno, line))
    return out


def _declared_markers(ini_path: Path) -> frozenset[str]:
    """The marker names one ``pytest.ini`` registers.

    ``configparser`` rather than a regex: the block is an indented
    multi-line value whose entries carry long descriptions containing
    colons, backticks and quotes, and a hand-rolled line parser is how
    this repository's other gates end up matching their own prose.
    """
    parser = configparser.ConfigParser()
    parser.read(ini_path, encoding="utf-8")
    raw = parser["pytest"]["markers"]
    return frozenset(
        line.split(":", 1)[0].strip()
        for line in raw.splitlines()
        if line.strip() and not line.strip().startswith("#")
    )


def _frozen_marker_baseline() -> frozenset[str]:
    """The marker set the repository froze, read from the frozen list.

    The baseline lives in the macOS keychain gate (it is the gate that
    froze it).  It is read out of that file's *source* — with ``ast``,
    so the names are taken from the literal that is actually there —
    rather than imported: importing a sibling test module drags its
    collection into this one, and copying the list here would make two
    lists to keep in sync, which is exactly what the freeze is trying
    to prevent.
    """
    tree = ast.parse(FROZEN_MARKER_SOURCE.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        if not any(
            getattr(target, "id", None) == "_BASELINE_MARKERS"
            for target in node.targets
        ):
            continue
        call = node.value
        if not isinstance(call, ast.Call) or not call.args:
            raise AssertionError(
                f"{FROZEN_MARKER_SOURCE.name}: _BASELINE_MARKERS is no "
                f"longer a call with one argument — this gate cannot read "
                f"the frozen baseline any more"
            )
        elements = call.args[0]
        if not isinstance(elements, (ast.Set, ast.List, ast.Tuple)):
            raise AssertionError(
                f"{FROZEN_MARKER_SOURCE.name}: _BASELINE_MARKERS is no "
                f"longer a literal collection of marker names"
            )
        return frozenset(
            element.value
            for element in elements.elts
            if isinstance(element, ast.Constant)
            and isinstance(element.value, str)
        )
    raise AssertionError(
        f"{FROZEN_MARKER_SOURCE.name} declares no _BASELINE_MARKERS — the "
        f"frozen marker list this gate compares against is gone"
    )


def _markers_used_in(path: Path) -> set[str]:
    """The registry markers one Python file carries.

    ``pytest.mark.<name>`` is read out of the AST, so a marker used as
    a decorator, inside a ``pytestmark =`` assignment, or anywhere
    else is found the same way.  Pytest's own decorators are not
    registry entries and are not reported.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and node.attr != "mark"
            and isinstance(node.value, ast.Attribute)
            and isinstance(node.value.value, ast.Name)
            and node.value.value.id == "pytest"
            and node.value.attr == "mark"
        ):
            if node.attr not in _BUILTIN_MARKERS:
                found.add(node.attr)
    return found


def _vloop_suites() -> list[Path]:
    """The test suites this PRD added."""
    return sorted(
        path
        for path in (BACKEND_DIR / "tests").rglob("*vloop*.py")
        if path.is_file()
    )


def _source_prompt_token_ceiling() -> int | None:
    """The prompt ceiling as ``backend/coding_tool.py`` spells it.

    Read out of the AST rather than imported: the source is the
    authority, and a stale ``__pycache__`` entry (this repository has
    been bitten by those) would otherwise decide what the gate sees.
    """
    tree = ast.parse(
        (BACKEND_DIR / "coding_tool.py").read_text(encoding="utf-8")
    )
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        if node.name != "ClaudeCodingTool":
            continue
        for item in node.body:
            if not isinstance(item, ast.Assign):
                continue
            if not any(
                getattr(target, "id", None) == "MAX_PROMPT_TOKENS"
                for target in item.targets
            ):
                continue
            if isinstance(item.value, ast.Constant) and isinstance(
                item.value.value, int
            ):
                return item.value.value
    return None


# ---------------------------------------------------------------------------
# The seven negative controls are still there, and still verify by digest
# ---------------------------------------------------------------------------


def test_all_seven_negctl_scripts_present_and_hash_verified() -> None:
    """All seven controls exist, and each one verifies by digest + bytes.

    Two facts, and both of them can rot without anything else in the
    repository noticing:

    * **The script is gone.**  The control is the only artefact that
      proves the regression suite is red on the pre-fix source.  A
      deleted control leaves a green suite measuring a difference that
      may never have existed.
    * **The script no longer verifies what it copies.**  The control
      installs a bad file into a copy of ``backend/``, runs the suite
      (red), restores the file, and runs the suite again (green).  The
      restore is only evidence if it is checked: the control compares
      the restored file with ``cmp`` and digests it with
      ``shasum -a 256``, and a control that stopped doing so would
      happily pass with a corrupted copy still in place.

    The set is compared, not just the membership: a control renamed out
    of the family (or an eighth one added) is a change to the contract
    this gate is about, and it has to be written down here rather than
    appear by accident.
    """
    present = sorted(
        path.name
        for path in SCRIPTS_DIR.glob(f"{NEGCTL_PREFIX}*.sh")
        if path.is_file()
    )
    assert present == sorted(NEGCTL_SCRIPTS), (
        f"the negative controls of this PRD are not the seven they are "
        f"supposed to be (found {present}). Every defect of the round has "
        f"one control, and the controls are named after the defect they "
        f"cover."
    )

    missing: list[str] = []
    unverified: list[str] = []
    for name in NEGCTL_SCRIPTS:
        path = _script_path(name)
        if not path.is_file():
            missing.append(name)
            continue
        code = _code_lines(path.read_text(encoding="utf-8"))
        if not any(_HASH_COMMAND in line for _, line in code):
            unverified.append(f"{name} (no `{_HASH_COMMAND}`)")
        if not any(_BYTE_COMPARE.search(line) for _, line in code):
            unverified.append(f"{name} (no `cmp` byte comparison)")

    assert not missing, (
        f"negative controls missing from scripts/: {missing}. Each of the "
        f"seven defects has a control, and a control that is not there "
        f"proves nothing."
    )
    assert not unverified, (
        f"negative controls that no longer verify what they copy: "
        f"{unverified}. The restore step is only evidence when it is "
        f"checked byte for byte (`cmp`) and by digest "
        f"(`{_HASH_COMMAND}`); a control that skips that check can pass "
        f"with the pre-fix source still installed in its copy."
    )


# ---------------------------------------------------------------------------
# ...and none of them trusts a bare `diff`
# ---------------------------------------------------------------------------


def test_negctl_scripts_avoid_bare_diff() -> None:
    """No control compares trees with a bare ``diff``.

    On macOS, ``diff`` on ``PATH`` is not necessarily ``/usr/bin/diff``:
    a toolchain earlier on the ``PATH`` can shadow it with a binary
    that reports "no differences" for files that do differ.  A control
    that compares two copies of ``backend/`` with such a ``diff``
    reports the *opposite* of what it means — the negative control
    would certify a corrupted copy as restored.

    The controls therefore compare with ``cmp`` and
    ``shasum -a 256``.  Two forms are allowed: ``git diff`` (a git
    subcommand, not a ``PATH`` lookup) and an absolute path such as
    ``/usr/bin/diff``.
    """
    offenders: list[str] = []
    for name in NEGCTL_SCRIPTS:
        path = _script_path(name)
        if not path.is_file():
            offenders.append(f"{name}: the script does not exist")
            continue
        for lineno, line in _code_lines(path.read_text(encoding="utf-8")):
            for match in _BARE_DIFF.finditer(line):
                before = line[: match.start()]
                if _GIT_DIFF.search(before):
                    continue
                offenders.append(f"{name}:{lineno}: {line.strip()}")

    assert not offenders, (
        f"bare `diff` in a negative control: {offenders}. `diff` on PATH "
        f"can be shadowed by a toolchain that reports 'no differences' for "
        f"files that differ, which would make the control certify a "
        f"corrupted copy as restored. Use `cmp`, `shasum -a 256`, an "
        f"absolute path such as /usr/bin/diff, or `git diff`."
    )


# ---------------------------------------------------------------------------
# The prompt ceiling did not move
# ---------------------------------------------------------------------------


def test_max_prompt_tokens_is_180000() -> None:
    """``MAX_PROMPT_TOKENS`` is still 180K.

    The judgment-sharding fix (defect 5) shards a round's results over
    several prompts so that a must-include entry (a FAILED / DEFERRED
    verdict) is never truncated away.  It does **not** raise the
    ceiling: the ceiling is the framework's own compaction budget, and
    raising it would hide the shape of the bug behind a bigger number.

    So the constant is pinned.  The cheapest way to make a
    budget-shaped bug disappear is to raise the budget, and a gate that
    does not watch the number cannot tell that apart from a fix.

    The number is read twice, and both readings have to agree: once
    out of the source (the authority — a stale ``__pycache__`` entry
    would otherwise decide what this gate sees) and once off the
    imported class (the value the framework actually runs with).  The
    import is also checked for provenance, because a checkout whose
    ``sys.path`` puts another tree first would otherwise have this gate
    measure that other tree's ceiling.
    """
    source_value = _source_prompt_token_ceiling()
    assert source_value == 180_000, (
        f"backend/coding_tool.py declares "
        f"ClaudeCodingTool.MAX_PROMPT_TOKENS = {source_value}, not "
        f"180000. The judgment sharding fix shards the results; it does "
        f"not raise the ceiling. Raising the budget here would hide the "
        f"shape of the defect instead of fixing it."
    )

    if str(BACKEND_DIR) not in sys.path:
        sys.path.insert(0, str(BACKEND_DIR))
    import coding_tool
    from coding_tool import ClaudeCodingTool

    imported_from = Path(coding_tool.__file__).resolve()
    assert imported_from == (BACKEND_DIR / "coding_tool.py").resolve(), (
        f"`coding_tool` was imported from {imported_from}, not from this "
        f"checkout ({BACKEND_DIR / 'coding_tool.py'}). This gate would be "
        f"measuring another tree's ceiling."
    )

    assert ClaudeCodingTool.MAX_PROMPT_TOKENS == 180_000, (
        f"ClaudeCodingTool.MAX_PROMPT_TOKENS is "
        f"{ClaudeCodingTool.MAX_PROMPT_TOKENS}, not 180000. The judgment "
        f"sharding fix shards the results; it does not raise the ceiling. "
        f"Raising the budget here would hide the shape of the defect "
        f"instead of fixing it."
    )


# ---------------------------------------------------------------------------
# No marker was added
# ---------------------------------------------------------------------------


def test_no_new_pytest_markers_introduced() -> None:
    """The marker registry is unchanged, and the vLoop suites add none.

    ``backend/pytest.ini`` runs ``--strict-markers``, and the CI lanes
    select by marker expression.  A new marker is therefore not a
    one-line addition: it is a name the default lanes must be shown to
    exclude, the serial lane must be shown to collect, and a frozen
    baseline has to be written down next to the lane that owns it.

    The registry is compared against the frozen baseline **by
    equality** — a marker added and a marker removed are both changes
    to a contract whose whole content is "unchanged".  The baseline is
    read from the file that froze it and is not written to by this
    gate.

    And the second half: the suites this round added must not carry a
    marker of their own.  A marker used by a vLoop suite that is not
    in the registry is a case that aborts collection under
    ``--strict-markers`` — a module that collects nothing, in a run
    that looks green over an empty room.
    """
    declared = _declared_markers(BACKEND_PYTEST_INI)
    baseline = _frozen_marker_baseline()

    added = sorted(declared - baseline)
    removed = sorted(baseline - declared)
    assert not added and not removed, (
        f"backend/pytest.ini's marker list changed (+{added} -{removed}). "
        f"The list is frozen: a new marker has to be excluded by the "
        f"default lanes, collected by the serial one, and written down "
        f"in the frozen baseline next to the lane that owns it."
    )

    undeclared: dict[str, set[str]] = {}
    for path in _vloop_suites():
        used = _markers_used_in(path) - declared
        if used:
            undeclared[path.name] = used

    assert not undeclared, (
        f"vLoop test suites carry markers that backend/pytest.ini does "
        f"not declare: {undeclared}. Under --strict-markers such a case "
        f"aborts collection for its whole module, and the run looks "
        f"green over an empty room."
    )