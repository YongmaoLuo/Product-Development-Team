"""2026-12-21 — VP-010: the verification round has exactly ONE authority.

What this gate is
-----------------
``plan_verification.round`` is the single authoritative column for "which
verification round is this plan on".  Two earlier rounds of work made that
authority real:

* **repair-01** made the round a REQUIRED argument of
  ``PlanState.begin_verification`` (no argument → ``TypeError``; round 0 →
  ``ValueError``; neither writes the row), and removed the "no round named
  means round 0" fallback that used to write 0 over the row.
* **repair-06** took ``released_rounds`` out of the round-selection
  derivation: the ledger is an audit record of rounds that were given back,
  never a source of the round that runs.

Both fixes are *behavioural* and both are pinned by unit tests.  What they
did NOT leave behind is a **whole-repository gate**: nothing turns red when
somebody changes the round contract and forgets to move the old call sites
or the old write points with it.  VP-029's deviation reached the
verification stage precisely because it was invisible to every automated
check and had to be found by a human grep.

So this gate turns VP-010's third criterion into executable assertions.
It answers one question — "does the round still have exactly one
authority?" — at four layers:

1. **The signature.**  ``PlanState.begin_verification`` takes the round
   as a required argument; a call that names none raises ``TypeError``, a
   call that names 0 raises ``ValueError``, and both refusals happen
   BEFORE any write, so the authoritative row keeps the round it carries.
2. **The call sites.**  Every ``begin_verification(...)`` call in the whole
   ``backend/`` tree names its round explicitly.  The only calls allowed
   to name none are the refusal-path negative controls, and those have to
   sit inside a ``pytest.raises(TypeError)`` block — a rejection path is
   the one place where "this call names no round" is the POINT.
3. **The write points.**  No write point falls back to round 0, and the
   set of write points is CLOSED: the production callers of
   ``PlanState.set_verification_round`` are exactly the three listed in
   :data:`EXPECTED_ROUND_WRITE_POINTS`, and the only production file that
   writes the ``round`` column in SQL is the repository.
4. **The read source.**  The round is read from the authoritative row;
   ``released_rounds`` is an audit ledger, not a source.  That behaviour is
   already pinned by a dedicated behavioural test, so this gate REFERENCES
   it (and fails if it is deleted or skipped) instead of growing a second
   copy of it.
5. **The write points may not lower the authority.**  A write point that
   invents a round — a literal, or the counter written back unchanged —
   can land a LOWER round on the authoritative row than the one it
   carries, and the plan then looks like it spent fewer rounds than it
   did.  The value a write point writes must be either NAMED by the
   caller (and then compared with the counter before it is written) or
   DERIVED from the counter in one step (the counter plus one).  A
   literal is a second round source: it is a number that comes from
   nowhere.

Every scanner in this file is a pure function over source text, and every
scanner has a negative control: a deliberately broken sample is fed to the
scanner and the scanner is required to report it.  A gate whose scanner
finds nothing because it looks at the wrong thing is indistinguishable
from a gate that finds nothing because there is nothing to find — the
negative controls are what tell the two apart.

2026-12-21 (VP-032): layer 5 was added because the ``plan_state.py``
write point still wrote a LITERAL round (``set_verification_round(1)``)
and no rule in this file noticed.  The defect was invisible to every
existing rule, which is the same failure mode the gate was built for.
The broken sample that proves layer 5 fires is kept in this file, below
(:data:`BROKEN_ROUND_WRITE_POINT_SAMPLE`) — remove it and
``test_the_broken_sample_is_still_in_the_gate`` goes red, because a rule
with nothing to report cannot be told apart from a rule that never
fires.

Scope, stated honestly
----------------------
This gate reads files and calls one method on a throwaway database.  It
cannot prove that the round contract is *right* — it proves that the
contract still has the shape it is supposed to have, and that the shape is
checked by something that fails when it is broken.
"""

from __future__ import annotations

import ast
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Tuple

import pytest

#: The repository root — every path below is spelled from here, so the
#: gate does not care which directory pytest was started in.
REPO_ROOT = Path(__file__).resolve().parents[3]

#: ``backend/`` — the tree this gate scans.
BACKEND_DIR = REPO_ROOT / "backend"

#: The backend package root, on ``sys.path`` so the gate can import the
#: module whose contract it pins.
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


# ---------------------------------------------------------------------------
# The closed sets
# ---------------------------------------------------------------------------
#
# Both sets are CLOSED: a new entry is not "an addition", it is a change
# to the contract, and whoever makes it has to come here and say why.

#: The production call sites that write the authoritative round.
#: One entry per file, with the number of write points that file may
#: hold.
#:
#: The set is CLOSED and it is still THREE entries after VP-032 — the
#: change VP-032 made was to the VALUE one of those write points
#: writes, not to the set of write points and not to any existing rule.
#: Every rule above this list is still in force, unchanged.
#:
#: * ``backend/plan_state.py`` — ``start_repair_execution`` names the
#:   plan's FIRST round, and the number it names is DERIVED from the
#:   authority it read (counter + 1, lower bound 1): a plan that has not
#:   run a round yet carries a counter of 0, and 0 is "no round ran yet",
#:   not a round a verification can start on.  It used to write the
#:   LITERAL ``1`` — a number that came from nowhere and landed on the
#:   authoritative row whatever the row carried (2026-12-21, VP-032).
#: * ``backend/verification/orchestrator.py`` — writes back the round the
#:   running verification NAMED, and only when it is higher than the
#:   counter.  The write is monotonic: a placeholder round must not write
#:   a higher counter down, because lowering it would erase rounds the
#:   plan has already spent.
#: * ``backend/routes/verification.py`` — the repair-resume endpoint
#:   writes the next round (counter + 1) before it hands the plan to the
#:   repair executor.
EXPECTED_ROUND_WRITE_POINTS: Dict[str, int] = {
    "backend/plan_state.py": 1,
    "backend/routes/verification.py": 1,
    "backend/verification/orchestrator.py": 1,
}

#: The only production file allowed to write the ``round`` column of the
#: authoritative row in SQL.  Everything else goes through the
#: repository: a second SQL writer is a second round authority.
EXPECTED_ROUND_SQL_WRITERS = frozenset(
    {"backend/state_machine/repositories/verification_repository.py"}
)

#: The files allowed to hold a ``begin_verification`` call that names NO
#: round.  Every such call has to be a refusal-path negative control
#: (inside ``pytest.raises(TypeError)``), and the set is closed.
#:
#: The first three are the refusal-path negative controls of the
#: behavioural suites; the fourth is THIS gate, which has to make the
#: refusals real (a call that names no round) to prove that they are
#: refusals.
KNOWN_ROUNDLESS_NEGATIVE_CONTROLS = frozenset(
    {
        "backend/tests/api/test_start_verification_cas.py",
        "backend/tests/static_gates/test_round_authority_has_one_source.py",
        "backend/tests/unit/test_round_reentry_vloop_fixes.py",
        "backend/tests/unit/test_state_machine_closed_loop.py",
    }
)

#: The behavioural test that already pins "the ledger does not choose the
#: round that runs".  Layer 4 of this gate REFERENCES it rather than
#: duplicating it; if it is deleted or skipped, this gate goes red.
REFERENCED_LEDGER_TEST = (
    "backend/tests/unit/test_round_semantics_vloop_fixes.py",
    "test_released_rounds_never_choose_the_round_that_runs",
)

#: The methods whose calls carry a round.
ROUND_METHODS = ("begin_verification", "set_verification_round")


# ---------------------------------------------------------------------------
# Scanners — pure functions over source text
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MethodCall:
    """One call site of a round-carrying method."""

    path: str
    lineno: int
    method: str
    #: True when the call names a round explicitly (a positional
    #: argument, or the ``round_n`` keyword).
    names_a_round: bool
    #: The exception types of the ``pytest.raises`` block the call sits
    #: in — empty when the call is not inside one.
    rejection_types: Tuple[str, ...]
    #: The literal integer the call passes as the round, when it passes
    #: one (``None`` when the round is computed).
    round_literal: Optional[int]


def _parent_map(tree: ast.AST) -> Dict[ast.AST, ast.AST]:
    """Every node mapped to its parent."""
    return {
        child: parent
        for parent in ast.walk(tree)
        for child in ast.iter_child_nodes(parent)
    }


def _raises_types(with_node: ast.AST) -> Tuple[str, ...]:
    """The exception types named by a ``with`` block's ``pytest.raises``."""
    types: List[str] = []
    for item in getattr(with_node, "items", []):
        context = item.context_expr
        if not (
            isinstance(context, ast.Call)
            and isinstance(context.func, ast.Attribute)
            and context.func.attr == "raises"
        ):
            continue
        for arg in context.args:
            if isinstance(arg, ast.Name):
                types.append(arg.id)
            elif isinstance(arg, ast.Tuple):
                types.extend(
                    element.id for element in arg.elts if isinstance(element, ast.Name)
                )
    return tuple(types)


def _rejection_types(node: ast.AST, parents: Mapping[ast.AST, ast.AST]) -> Tuple[str, ...]:
    """The ``pytest.raises`` types the node sits under, if any."""
    current = node
    while current in parents:
        current = parents[current]
        if isinstance(current, (ast.With, ast.AsyncWith)):
            types = _raises_types(current)
            if types:
                return types
    return ()


def scan_method_calls(source: str, path: str, method: str) -> List[MethodCall]:
    """Every call to ``method`` in ``source``.

    A pure function: it reads source text and returns what it found, so
    a negative control can feed it a deliberately broken sample and see
    whether it reports the breakage.
    """
    tree = ast.parse(source, filename=path)
    parents = _parent_map(tree)
    calls: List[MethodCall] = []
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == method
        ):
            continue
        names_a_round = bool(node.args) or any(
            keyword.arg == "round_n" for keyword in node.keywords
        )
        literal: Optional[int] = None
        for argument in node.args:
            if (
                isinstance(argument, ast.Constant)
                and isinstance(argument.value, int)
                and not isinstance(argument.value, bool)
            ):
                literal = argument.value
        for keyword in node.keywords:
            if (
                keyword.arg == "round_n"
                and isinstance(keyword.value, ast.Constant)
                and isinstance(keyword.value.value, int)
                and not isinstance(keyword.value.value, bool)
            ):
                literal = keyword.value.value
        calls.append(
            MethodCall(
                path=path,
                lineno=node.lineno,
                method=method,
                names_a_round=names_a_round,
                rejection_types=_rejection_types(node, parents),
                round_literal=literal,
            )
        )
    return calls


#: The authoritative table, matched as a whole word: ``plan_verification``
#: is the table, ``plan_verification_result`` is a different one.
_TABLE_RE = re.compile(r"(?<![A-Za-z0-9_])plan_verification(?![A-Za-z0-9_])")

#: A statement that writes the table.
_SQL_WRITE_RE = re.compile(
    r"\b(?:UPDATE|INSERT\s+INTO|REPLACE\s+INTO|INSERT\s+OR\s+REPLACE\s+INTO)\b",
    re.IGNORECASE,
)

#: An assignment to the ``round`` column.  ``max_rounds`` and
#: ``round_id`` are different columns and must not match.
_ROUND_ASSIGN_RE = re.compile(r"(?<![A-Za-z0-9_])round(?![A-Za-z0-9_])\s*=")

#: The bare column name, for the INSERT form where the column list
#: NAMES the columns it writes.
_ROUND_COLUMN_RE = re.compile(r"(?<![A-Za-z0-9_])round(?![A-Za-z0-9_])")


def _exception_name(node: Optional[ast.AST]) -> Optional[str]:
    """The name of the exception a ``raise`` names.

    ``raise TypeError(...)`` names the exception through a CALL, not
    through a bare name, so the name has to be read off the call's
    function.
    """
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        return node.func.id
    return None


def _docstring_constants(tree: ast.AST) -> set:
    """The docstring nodes of a module — prose, not SQL."""
    found = set()
    for node in ast.walk(tree):
        if not isinstance(
            node,
            (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef),
        ):
            continue
        body = getattr(node, "body", None)
        if not body:
            continue
        first = body[0]
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        ):
            found.add(first.value)
    return found


def _writes_round_column(text: str) -> bool:
    """Does this SQL write the ``round`` column?"""
    if _ROUND_ASSIGN_RE.search(text):
        return True
    if re.search(r"\bINSERT\b", text, re.IGNORECASE):
        # An INSERT names the columns it writes.
        return bool(_ROUND_COLUMN_RE.search(text))
    return False


def scan_sql_round_writers(source: str, path: str) -> List[Tuple[int, str]]:
    """Every statement in ``source`` that writes the round column.

    The scan reads the SQL TEXT.  An interpolated value is not part of
    the text, so a statement that builds its column list at runtime is
    out of scope — documented here rather than pretended away.
    """
    tree = ast.parse(source, filename=path)
    docstrings = _docstring_constants(tree)
    interpolated = {
        id(part)
        for node in ast.walk(tree)
        if isinstance(node, ast.JoinedStr)
        for part in node.values
        if isinstance(part, ast.Constant)
    }
    found: List[Tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            text = "".join(
                part.value
                for part in node.values
                if isinstance(part, ast.Constant)
                and isinstance(part.value, str)
            )
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) in interpolated:
                continue
            if node in docstrings:
                continue
            text = node.value
        else:
            continue
        if not _TABLE_RE.search(text) or not _SQL_WRITE_RE.search(text):
            continue
        if _writes_round_column(text):
            found.append((node.lineno, text))
    return found


# ---------------------------------------------------------------------------
# Tree helpers
# ---------------------------------------------------------------------------


def _relative(path: Path) -> str:
    """The repo-relative path of ``path`` — the gate's currency."""
    return path.relative_to(REPO_ROOT).as_posix()


def backend_python_files() -> List[Path]:
    """Every Python file of the ``backend/`` tree."""
    files: List[Path] = []
    for path in sorted(BACKEND_DIR.rglob("*.py")):
        parts = path.relative_to(BACKEND_DIR).parts
        if ".venv" in parts or "__pycache__" in parts:
            continue
        if "artifacts" in parts:
            continue
        files.append(path)
    return files


def is_production(path: Path) -> bool:
    """Is this a production file rather than a test file?

    The closed write-point sets are about PRODUCTION code: a test may
    seed a row, and a test double may carry an old signature, without
    opening a second round authority.
    """
    parts = path.relative_to(BACKEND_DIR).parts
    if "tests" in parts:
        return False
    return not any(
        part.startswith("test_") or part.startswith("conftest") for part in parts
    )


def production_sources() -> Dict[str, str]:
    """Every production file of the backend tree, by repo-relative path."""
    return {
        _relative(path): path.read_text(encoding="utf-8")
        for path in backend_python_files()
        if is_production(path)
    }


def round_write_point_counts(sources: Mapping[str, str]) -> Dict[str, int]:
    """How many round write points each file holds.

    A pure function over ``{path: source}`` so a negative control can
    feed it a tree with one writer too many.
    """
    counts: Dict[str, int] = {}
    for path, source in sources.items():
        calls = scan_method_calls(source, path, "set_verification_round")
        if calls:
            counts[path] = len(calls)
    return counts


def _plan_state_method(name: str) -> ast.FunctionDef:
    """The AST of a method of ``PlanState``."""
    source = (BACKEND_DIR / "plan_state.py").read_text(encoding="utf-8")
    tree = ast.parse(source, filename="backend/plan_state.py")
    for node in ast.walk(tree):
        if not (isinstance(node, ast.ClassDef) and node.name == "PlanState"):
            continue
        for item in node.body:
            if isinstance(item, ast.FunctionDef) and item.name == name:
                return item
    raise AssertionError(f"PlanState.{name} is not there any more")


def _authoritative_round(plan_id: str) -> Optional[int]:
    """The round the AUTHORITATIVE row carries.

    The in-memory copy is not the evidence: the contract is about the
    row every other reader consults, so the assertion reads THAT row.
    """
    from config_paths import resolve_state_db_path
    from state_machine.db.connection import open as open_db
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    conn = open_db(resolve_state_db_path())
    try:
        row = VerificationRepository(conn).current(plan_id)
    finally:
        conn.close()
    return None if row is None else row.get("round")


# ---------------------------------------------------------------------------
# Layer 1 — the signature
# ---------------------------------------------------------------------------


def test_begin_verification_takes_the_round_as_a_required_argument() -> None:
    """``begin_verification`` has no default for its round argument.

    A default is the old contract in disguise: "no round named" would
    come back as a value, and the value the old fallback used was 0.
    """
    method = _plan_state_method("begin_verification")
    positional = list(method.args.posonlyargs) + list(method.args.args)
    assert [argument.arg for argument in positional] == ["self", "round_n"], (
        "begin_verification must take exactly (self, round_n) — a second "
        f"parameter is a second way to name a round: "
        f"{[argument.arg for argument in positional]}"
    )
    assert method.args.defaults == [], (
        "the round argument must have NO default: a default is how "
        "'no round named' used to become 'round 0'"
    )
    assert method.args.kwonlyargs == [], (
        "the round must not be keyword-only: the call sites name it "
        "positionally as well"
    )


def test_begin_verification_without_a_round_raises_type_error() -> None:
    """A call that names no round is refused.

    ``self`` is a throwaway on purpose: the refusal happens when Python
    binds the arguments, so it cannot be an artefact of the plan state
    the object carries.
    """
    from plan_state import PlanState

    with pytest.raises(TypeError):
        PlanState.begin_verification(object())  # type: ignore[arg-type]


def test_begin_verification_with_round_zero_raises_value_error() -> None:
    """A call that names round 0 is refused.

    0 means "no round ran yet" — it is not a round a verification can
    start on, and it is the value the old fallback wrote over the
    authoritative row.
    """
    from plan_state import PlanState

    with pytest.raises(ValueError):
        PlanState.begin_verification(object(), 0)  # type: ignore[arg-type]


def test_the_refusals_happen_before_any_write() -> None:
    """The guards come before the first write in the method body.

    This is what makes "a refused call does not write the row" a
    structural fact rather than a hope: the refusal returns before the
    method reaches its first assignment or its first write call.
    """
    method = _plan_state_method("begin_verification")
    guard_lines: List[int] = []
    write_lines: List[int] = []
    for node in ast.walk(method):
        if isinstance(node, ast.Raise) and node.exc is not None:
            if _exception_name(node.exc) in ("TypeError", "ValueError"):
                guard_lines.append(node.lineno)
        if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            write_lines.append(node.lineno)
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr
            in {
                "_write_verification_state",
                "set_verification_round",
                "set_verification_status",
                "set_verification_max_rounds",
                "set_verification_stop_reason",
                "transition_to",
                "_save_state",
                "_save_state_to_sqlite",
            }
        ):
            write_lines.append(node.lineno)
    assert guard_lines, (
        "begin_verification must REFUSE a round it cannot use — the "
        "guards are the contract, not a detail"
    )
    assert write_lines, (
        "begin_verification must write the round it was given — a "
        "method that only refuses is not the authority either"
    )
    assert max(guard_lines) < min(write_lines), (
        "every refusal must come before the first write: a refusal that "
        f"happens after a write would leave the row already changed "
        f"(guards at {sorted(guard_lines)}, first write at "
        f"{min(write_lines)})"
    )


def test_a_refused_begin_verification_leaves_the_authoritative_row_alone(
    isolated_data_root, make_plan
) -> None:
    """The refusals do not touch the authoritative row.

    The positive case at the end is the point of this test: it shows
    that the row IS what this method writes, so "the row still carries
    round 2" after a refusal is a fact and not an artefact of nothing
    ever writing rows.
    """
    from plan_state import PlanState
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    plan_id = make_plan(phase="executing", plan_id="gate-round-authority")
    plan_dir = isolated_data_root.plan_dir(plan_id)

    conn = isolated_data_root.connect()
    try:
        VerificationRepository(conn).insert(
            plan_id,
            verification_status="running",
            round=2,
            max_rounds=5,
            verification_stop_reason=None,
            results=None,
            verdicts=[],
            execution_results=[],
            started_at="2026-12-21T00:00:00Z",
        )
    finally:
        conn.close()

    ps = PlanState(plan_dir)
    ps.reload()
    assert ps.get_verification_round() == 2, (
        "precondition: the plan carries round 2 before anything is refused"
    )

    with pytest.raises(TypeError):
        ps.begin_verification()
    assert _authoritative_round(plan_id) == 2, (
        "a refused begin_verification must not write the round column"
    )

    with pytest.raises(ValueError):
        ps.begin_verification(0)
    assert _authoritative_round(plan_id) == 2, (
        "a refused begin_verification must not write the round column "
        "down to 0"
    )

    # The positive control: the row IS what this method writes.
    ps.begin_verification(round_n=4)
    assert _authoritative_round(plan_id) == 4, (
        "the named round must land in the authoritative row — without "
        "this the two assertions above would prove nothing"
    )


# ---------------------------------------------------------------------------
# Layer 2 — the call sites
# ---------------------------------------------------------------------------


def test_every_begin_verification_call_names_a_round() -> None:
    """No call anywhere in the backend tree calls without a round.

    The one exception is a refusal-path negative control: a call that
    names no round is the POINT there, so it has to sit inside a
    ``pytest.raises(TypeError)`` block.
    """
    offenders: List[str] = []
    for path in backend_python_files():
        source = path.read_text(encoding="utf-8")
        for call in scan_method_calls(source, _relative(path), "begin_verification"):
            if call.names_a_round:
                continue
            if "TypeError" in call.rejection_types:
                continue
            offenders.append(
                f"{call.path}:{call.lineno} names no round "
                f"(rejection path: {list(call.rejection_types) or 'none'})"
            )
    assert not offenders, (
        "every begin_verification call must name the round it starts on; "
        "the only calls allowed to name none are the refusal-path "
        f"negative controls:\n" + "\n".join(offenders)
    )


def test_the_roundless_calls_are_only_the_known_negative_controls() -> None:
    """The set of refusal-path negative controls is closed.

    A new roundless call is a change to the contract: whoever adds one
    comes here and says why.
    """
    holders: Dict[str, List[MethodCall]] = {}
    for path in backend_python_files():
        source = path.read_text(encoding="utf-8")
        for call in scan_method_calls(source, _relative(path), "begin_verification"):
            if call.names_a_round:
                continue
            holders.setdefault(call.path, []).append(call)

    assert set(holders) == KNOWN_ROUNDLESS_NEGATIVE_CONTROLS, (
        "the set of files holding a begin_verification call that names "
        "no round is closed; a new one has to be declared here with its "
        f"reason. Found: {sorted(holders)}"
    )
    for path, calls in holders.items():
        for call in calls:
            assert "TypeError" in call.rejection_types, (
                f"{path}:{call.lineno} names no round outside a "
                "pytest.raises(TypeError) block — a refusal path is the "
                "only place where naming no round is the point"
            )


def test_the_call_scanner_reports_a_call_that_names_no_round() -> None:
    """Negative control: the scanner sees a roundless call."""
    sample = "ps.begin_verification()\n"
    calls = scan_method_calls(sample, "sample.py", "begin_verification")
    assert len(calls) == 1, "the scanner must find the call at all"
    assert calls[0].names_a_round is False, (
        "a call without an argument names no round — the scanner must say so"
    )
    assert calls[0].rejection_types == (), (
        "the sample is not inside a pytest.raises block, so it is not a "
        "refusal path"
    )


def test_the_call_scanner_recognises_a_refusal_path() -> None:
    """Negative control: the scanner sees the rejection path.

    A scanner that flagged every roundless call would be useless: the
    refusal-path negative controls are legitimate.  The scanner has to
    tell the two apart.
    """
    sample = (
        "with pytest.raises(TypeError):\n"
        "    ps.begin_verification()\n"
    )
    calls = scan_method_calls(sample, "sample.py", "begin_verification")
    assert len(calls) == 1
    assert calls[0].names_a_round is False
    assert calls[0].rejection_types == ("TypeError",), (
        "the scanner must see that the call sits in a TypeError refusal "
        f"path, got {calls[0].rejection_types}"
    )


def test_the_call_scanner_sees_a_named_round() -> None:
    """Negative control: the scanner sees a call that DOES name a round."""
    positional = scan_method_calls(
        "ps.begin_verification(4)\n", "sample.py", "begin_verification"
    )
    keyword = scan_method_calls(
        "ps.begin_verification(round_n=4)\n", "sample.py", "begin_verification"
    )
    assert positional[0].names_a_round is True
    assert positional[0].round_literal == 4
    assert keyword[0].names_a_round is True
    assert keyword[0].round_literal == 4


# ---------------------------------------------------------------------------
# Layer 3 — the write points
# ---------------------------------------------------------------------------


def test_no_write_point_falls_back_to_round_zero() -> None:
    """Nothing writes round 0.

    A write of 0 is the defect itself: it resets the counter, and every
    "the next round is the counter plus one" derivation then starts
    from 1 again.  The only round-0 calls allowed are refusal-path
    negative controls — a call that raises writes nothing.
    """
    offenders: List[str] = []
    for path in backend_python_files():
        source = path.read_text(encoding="utf-8")
        for method in ROUND_METHODS:
            for call in scan_method_calls(source, _relative(path), method):
                if call.round_literal != 0:
                    continue
                if call.rejection_types:
                    continue
                offenders.append(
                    f"{call.path}:{call.lineno} writes round 0 through "
                    f"{method}()"
                )
    assert not offenders, (
        "no write point may write round 0:\n" + "\n".join(offenders)
    )


def test_the_round_write_points_are_closed() -> None:
    """The production write points are exactly the three declared ones."""
    counts = round_write_point_counts(production_sources())
    assert counts == EXPECTED_ROUND_WRITE_POINTS, (
        "the set of production round write points is closed. Declared:\n"
        + "\n".join(
            f"  {path} — {count} write point(s)"
            for path, count in sorted(EXPECTED_ROUND_WRITE_POINTS.items())
        )
        + "\nFound:\n"
        + "\n".join(f"  {path} — {count}" for path, count in sorted(counts.items()))
    )


def test_the_write_point_scanner_rejects_an_extra_writer() -> None:
    """Negative control: one writer too many is visible.

    The scanner is fed a tree that has a fourth writer — the shape the
    VP-029 deviation had — and it has to count it.
    """
    synthetic = {
        "backend/plan_state.py": "self.set_verification_round(1)\n",
        "backend/routes/verification.py": "ps.set_verification_round(next_round)\n",
        "backend/verification/orchestrator.py": (
            "self.plan_state.set_verification_round(int(round_number))\n"
        ),
        "backend/somewhere_else.py": "ps.set_verification_round(1)\n",
    }
    counts = round_write_point_counts(synthetic)
    assert counts != EXPECTED_ROUND_WRITE_POINTS, (
        "a fourth write point must not read as the declared set"
    )
    assert counts["backend/somewhere_else.py"] == 1
    assert counts["backend/plan_state.py"] == 1


def test_only_the_repository_writes_the_round_column() -> None:
    """The SQL writer of the round column is the repository, and only it.

    Every other writer of the authoritative row goes through the
    repository too; a second file writing the round column in SQL is a
    second round authority, and that is the shape this rule forbids.
    """
    writers: Dict[str, List[Tuple[int, str]]] = {}
    for path, source in production_sources().items():
        hits = scan_sql_round_writers(source, path)
        if hits:
            writers[path] = hits
    assert set(writers) == set(EXPECTED_ROUND_SQL_WRITERS), (
        "the round column has one SQL writer:\n"
        + "\n".join(
            f"  {path}:{lineno}"
            for path, hits in sorted(writers.items())
            for lineno, _ in hits
        )
    )
    repository = next(iter(EXPECTED_ROUND_SQL_WRITERS))
    assert writers[repository], (
        "the repository must really write the round column — otherwise "
        "this rule proves nothing"
    )


def test_the_sql_scanner_reports_a_second_round_writer() -> None:
    """Negative control: a second SQL round writer is visible.

    The sample is assembled from a template so that the gate's own
    source does not contain a literal its own scanner would read as a
    second writer — a gate must not trip over its own negative control.
    """
    template = (
        "conn.execute(\n"
        "    'UPDATE {table} SET {assignment}, updated_at = ? WHERE plan_id = ?',\n"
        "    (1, 2, 3),\n"
        ")\n"
    )
    sample = template.format(
        table="plan_verification", assignment="round = ?"
    )
    hits = scan_sql_round_writers(sample, "backend/somewhere_else.py")
    assert len(hits) == 1, (
        f"the scanner must report the second round writer, got {hits}"
    )
    assert "round" in hits[0][1]


def test_the_sql_scanner_ignores_a_writer_of_other_columns() -> None:
    """Negative control: a write of another column is not a round writer.

    Several files write the authoritative row — the status, the
    verdicts, the runtime state.  Those are not second round
    authorities, and the scanner must not say they are.
    """
    template = (
        "conn.execute(\n"
        "    'UPDATE {table} SET verification_status = ? WHERE plan_id = ?',\n"
        "    (1, 2),\n"
        ")\n"
    )
    sample = template.format(table="plan_verification")
    assert scan_sql_round_writers(sample, "backend/routes/verification.py") == []


def test_the_sql_scanner_ignores_prose() -> None:
    """Negative control: a docstring is not SQL.

    The gate's own module docstring talks about the rule; a scanner
    that read prose would flag every file that documents the contract.
    """
    sample = (
        '"""A docstring that mentions plan_verification and round = ?."""\n'
        "value = 1\n"
    )
    assert scan_sql_round_writers(sample, "backend/plan_state.py") == []


# ---------------------------------------------------------------------------
# Layer 4 — the read source
# ---------------------------------------------------------------------------


def test_the_released_rounds_ledger_test_is_still_there() -> None:
    """The behavioural test that pins the ledger is referenced, not copied.

    ``released_rounds`` is the audit record of rounds that were given
    back.  The rule that it must NOT choose the round that runs is
    already pinned by a behavioural test elsewhere in the suite; this
    gate checks that the test is still there and is not skipped, rather
    than growing a second copy of it that could drift.
    """
    path, name = REFERENCED_LEDGER_TEST
    source = (REPO_ROOT / path).read_text(encoding="utf-8")
    tree = ast.parse(source, filename=path)
    definitions = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == name
    ]
    assert definitions, (
        f"{path} no longer defines {name}() — the rule that the ledger "
        "does not choose the round that runs has lost its only "
        "executable form"
    )
    for definition in definitions:
        decorators = [ast.unparse(item) for item in definition.decorator_list]
        assert not any("skip" in decorator for decorator in decorators), (
            f"{name}() is skipped — a skipped pin pins nothing"
        )


# ---------------------------------------------------------------------------
# The scan itself
# ---------------------------------------------------------------------------


def test_the_scan_covers_this_gate() -> None:
    """The gate scans itself, and holds only refusal-path calls.

    A scanner with a hole in it is a gate with a hole in it.  This gate
    makes the refusals REAL — it calls ``begin_verification`` without a
    round to prove that the call is refused — so it holds such calls
    itself.  What it may not hold is one outside a refusal path, and
    that is what this test says.
    """
    gate = _relative(Path(__file__).resolve())
    scanned = {_relative(path) for path in backend_python_files()}
    assert gate in scanned, (
        "the gate must scan itself — a hole in the scan is a hole in the gate"
    )
    source = Path(__file__).resolve().read_text(encoding="utf-8")
    for call in scan_method_calls(source, gate, "begin_verification"):
        if call.names_a_round:
            continue
        assert "TypeError" in call.rejection_types, (
            f"{gate}:{call.lineno} names no round outside a "
            "pytest.raises(TypeError) block — the gate's own calls have "
            "to be refusal paths too"
        )


# ---------------------------------------------------------------------------
# Layer 5 — a write point may not lower the authoritative round
# ---------------------------------------------------------------------------
#
# 2026-12-21 (VP-032, PRD decision point 0).  ``plan_verification.round``
# is the single authority for "which round is this plan on".  A write
# point that writes a LOWER round than the authority carries erases the
# rounds the plan has already spent — every budget check downstream reads
# that number, and the plan then looks younger than it is.
#
# The rule has two halves, and the second half is the one the defect
# needed:
#
#   * the round a write point writes must be either NAMED by the caller
#     (an explicit parameter) or DERIVED from the counter in one step
#     (the counter plus one).  A LITERAL is a second round source: it is
#     a number that comes from nowhere, and it lands on the authoritative
#     row whatever the row carries.
#   * a round that is NAMED by the caller must be compared with the
#     counter before it is written — otherwise the write point cannot
#     show that it is not writing the row down.
#
# The runtime half of the same contract lives in ``PlanState``
# (2026-12-21, VP-031): ``set_verification_round`` refuses a round lower
# than the authoritative row carries.  This layer is the STATIC half: it
# says that the write point may not even TRY to write such a round.


#: The calls that READ the round counter.  ``get_verification_round`` is
#: the plan state's own mirror of it; ``_read_authoritative_round`` reads
#: the authoritative row's ``round`` column directly.
COUNTER_READ_CALLS = frozenset(
    {"get_verification_round", "_read_authoritative_round"}
)

#: The casts that do not change the number they wrap.
_ROUND_CASTS = frozenset({"int", "max", "min"})

#: A DELIBERATELY BROKEN write point — the shape the
#: ``backend/plan_state.py`` write point had on 2026-12-21 (VP-032):
#: it writes a LITERAL round over the authoritative row, whatever the row
#: carries.  A plan whose authority already carries round 3 would have
#: round 1 written over it.
#:
#: This sample is the rule's proof of life: it is kept HERE, in the
#: gate, and the rule is required to report it.  Delete it and
#: ``test_the_broken_sample_is_still_in_the_gate`` goes red — a rule with
#: nothing to report cannot be told apart from a rule that never fires.
BROKEN_ROUND_WRITE_POINT_SAMPLE = (
    "def start_repair_execution(self):\n"
    "    if self.get_verification_round() < 1:\n"
    "        self.set_verification_round(1)\n"
)

#: The same write point, DERIVED from the authority — the shape the
#: production code has after VP-032.  The rule must NOT report it.
DERIVED_ROUND_WRITE_POINT_SAMPLE = (
    "def start_repair_execution(self):\n"
    "    authoritative = _read_authoritative_round(self.plan_dir.name)\n"
    "    if self.get_verification_round() < 1 and authoritative < 1:\n"
    "        self.set_verification_round(authoritative + 1)\n"
)

#: A write point that writes the counter back unchanged — the counter may
#: be lower than the authority, so this write may lower the row.
COUNTER_WRITE_POINT_SAMPLE = (
    "def start_repair_execution(self):\n"
    "    counter = self.get_verification_round()\n"
    "    self.set_verification_round(counter)\n"
)

#: A write point that writes a round the CALLER named, without comparing
#: it with the counter first.
UNGUARDED_NAMED_ROUND_SAMPLE = (
    "def start_verification_cycle(self, round_number: int = 1):\n"
    "    self.plan_state.set_verification_round(int(round_number))\n"
)

#: The same write point, comparing the named round with the counter first
#: — the shape ``backend/verification/orchestrator.py`` has.
GUARDED_NAMED_ROUND_SAMPLE = (
    "def start_verification_cycle(self, round_number: int = 1):\n"
    "    _current = int(self.plan_state.get_verification_round() or 0)\n"
    "    if int(round_number) > _current:\n"
    "        self.plan_state.set_verification_round(int(round_number))\n"
)


@dataclass(frozen=True)
class RoundWriteFinding:
    """One write point that may lower the authoritative round."""

    #: The repo-relative path of the file the write point lives in.
    path: str
    #: The line the write point is on.
    lineno: int
    #: Why the write point is a downgrade risk.
    reason: str
    #: The expression the write point writes.
    expression: str


def _unwrap_round_casts(node: ast.AST) -> ast.AST:
    """The number inside a cast (``int(x)`` → ``x``)."""
    while (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in _ROUND_CASTS
        and node.args
    ):
        node = node.args[0]
    return node


def _reads_the_counter(node: ast.AST) -> bool:
    """Does this expression read the round counter?

    ``int(round or 0)`` counts: the ``or 0`` is a guard, not a source.
    """
    node = _unwrap_round_casts(node)
    if isinstance(node, ast.BoolOp):
        return any(_reads_the_counter(value) for value in node.values)
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr in COUNTER_READ_CALLS
    if isinstance(func, ast.Name):
        return func.id in COUNTER_READ_CALLS
    return False


def _parameter_names(func: ast.FunctionDef) -> set:
    """The names the enclosing function takes as parameters."""
    arguments = func.args
    return {
        argument.arg
        for argument in (
            list(getattr(arguments, "posonlyargs", []))
            + list(arguments.args)
            + list(arguments.kwonlyargs)
        )
    }


def _local_binding(
    func: ast.FunctionDef, name: str, before_lineno: int,
) -> Optional[ast.AST]:
    """The last assignment to ``name`` inside ``func`` before a line."""
    found: Optional[ast.AST] = None
    for node in ast.walk(func):
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        else:
            continue
        if node.lineno >= before_lineno:
            continue
        for target in targets:
            if isinstance(target, ast.Name) and target.id == name:
                if found is None or node.lineno > found.lineno:
                    found = node
    return found


def _round_expression_shape(
    expr: ast.AST, func: ast.FunctionDef, before_lineno: int, depth: int = 0,
) -> Tuple[str, Optional[int], Optional[str]]:
    """What kind of round does this expression write?

    Returns ``(kind, amount, name)``:

    * ``("read", 0, None)`` — the expression reads the counter.
    * ``("advance", n, None)`` — the expression reads the counter and
      adds ``n`` to it.
    * ``("param", None, name)`` — the expression is a parameter of the
      enclosing function: the CALLER named the round.
    * ``("constant", value, None)`` — the expression is a literal.
    * ``("unknown", None, None)`` — none of the above.
    """
    expr = _unwrap_round_casts(expr)
    if (
        isinstance(expr, ast.Constant)
        and isinstance(expr.value, int)
        and not isinstance(expr.value, bool)
    ):
        return ("constant", expr.value, None)
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
        right = expr.right
        if (
            isinstance(right, ast.Constant)
            and isinstance(right.value, int)
            and not isinstance(right.value, bool)
        ):
            inner = _round_expression_shape(
                expr.left, func, before_lineno, depth + 1
            )
            if inner[0] == "read":
                return ("advance", right.value, None)
            if inner[0] == "advance":
                return ("advance", (inner[1] or 0) + right.value, None)
        return ("unknown", None, None)
    if isinstance(expr, ast.Name):
        if expr.id in _parameter_names(func):
            return ("param", None, expr.id)
        binding = _local_binding(func, expr.id, before_lineno)
        if binding is None or depth >= 5:
            return ("unknown", None, None)
        value = getattr(binding, "value", None)
        if value is None:
            return ("unknown", None, None)
        return _round_expression_shape(value, func, before_lineno, depth + 1)
    if _reads_the_counter(expr):
        return ("read", 0, None)
    return ("unknown", None, None)


def _enclosing_function(
    node: ast.AST, parents: Mapping[ast.AST, ast.AST],
) -> Optional[ast.FunctionDef]:
    """The function a node sits in."""
    current = node
    while current in parents:
        current = parents[current]
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return current
    return None


def _has_monotonic_guard(
    call_node: ast.AST,
    param_name: str,
    func: ast.FunctionDef,
    parents: Mapping[ast.AST, ast.AST],
) -> bool:
    """Is the named round compared with the counter before it is written?

    The write point has to be inside a ``if <named round> > <counter>``
    test: a round the caller named may still be lower than the counter,
    and a write point may not write the row down.
    """
    current = call_node
    while current in parents:
        current = parents[current]
        if not isinstance(current, ast.If):
            continue
        for compare in ast.walk(current.test):
            if not isinstance(compare, ast.Compare):
                continue
            if not any(isinstance(op, ast.Gt) for op in compare.ops):
                continue
            if not compare.comparators:
                continue
            left = compare.left
            right = compare.comparators[0]
            for side, other in ((left, right), (right, left)):
                name = _unwrap_round_casts(side)
                if not (isinstance(name, ast.Name) and name.id == param_name):
                    continue
                other_shape = _round_expression_shape(
                    other, func, call_node.lineno
                )
                if other_shape[0] in ("read", "advance"):
                    return True
    return False


def _downgrade_reason(
    shape: Tuple[str, Optional[int], Optional[str]], guarded: bool,
) -> Optional[str]:
    """Why this write point may lower the authority — ``None`` when it may not."""
    kind, amount, _name = shape
    if kind == "param":
        if not guarded:
            return (
                "the caller named the round, but the write point does not "
                "compare it with the counter — a write point may not write "
                "a round it cannot show is not lower than the authority"
            )
        return None
    if kind == "advance":
        if (amount or 0) >= 1:
            return None
        return (
            "the derived round does not advance the counter — a write "
            "point that writes the counter back unchanged may lower the "
            "authority"
        )
    if kind == "read":
        return (
            "writes the counter itself — the counter may be lower than the "
            "authoritative row, and a write point may never write the row down"
        )
    if kind == "constant":
        return (
            f"writes the literal round {amount} — a literal is a second "
            "round source: it is a number that comes from nowhere, and it "
            "lands on the authoritative row whatever the row carries"
        )
    return (
        "the written round is neither named by the caller nor derived from "
        "the counter"
    )


def scan_round_downgrade_writes(
    sources: Mapping[str, str],
) -> List[RoundWriteFinding]:
    """Every write point that may lower the authoritative round.

    A pure function over ``{path: source}``, so a negative control can
    feed it a deliberately broken write point and see whether it reports
    the breakage.
    """
    findings: List[RoundWriteFinding] = []
    for path, source in sources.items():
        tree = ast.parse(source, filename=path)
        parents = _parent_map(tree)
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "set_verification_round"
            ):
                continue
            expression: Optional[ast.AST] = None
            if node.args:
                expression = node.args[0]
            else:
                for keyword in node.keywords:
                    if keyword.arg == "round_n":
                        expression = keyword.value
            func = _enclosing_function(node, parents)
            if func is None:
                findings.append(
                    RoundWriteFinding(
                        path, node.lineno,
                        "the write point is not inside a function", "",
                    )
                )
                continue
            if expression is None:
                findings.append(
                    RoundWriteFinding(
                        path, node.lineno,
                        "names no round — a write point that names no round "
                        "writes whatever the setter defaults to", "",
                    )
                )
                continue
            shape = _round_expression_shape(expression, func, node.lineno)
            guarded = False
            if shape[0] == "param" and shape[2]:
                guarded = _has_monotonic_guard(node, shape[2], func, parents)
            reason = _downgrade_reason(shape, guarded)
            if reason is None:
                continue
            findings.append(
                RoundWriteFinding(
                    path, node.lineno, reason, ast.unparse(expression),
                )
            )
    return findings


def test_no_write_point_may_lower_the_authoritative_round() -> None:
    """No production write point may write a round that lowers the row.

    The write point's round must be NAMED by the caller (and compared
    with the counter) or DERIVED from the counter in one step.  A
    literal is a second round source.
    """
    findings = scan_round_downgrade_writes(production_sources())
    assert not findings, (
        "no write point may lower the authoritative round:\n"
        + "\n".join(
            f"  {finding.path}:{finding.lineno} — {finding.reason} "
            f"(writes {finding.expression})"
            for finding in findings
        )
    )


def test_the_downgrade_scanner_reports_the_broken_sample() -> None:
    """Negative control: the rule reports a write point with a literal.

    This is the defect VP-032 was about: ``set_verification_round(1)``
    writes a number that came from nowhere over the authoritative row.
    """
    findings = scan_round_downgrade_writes(
        {"backend/plan_state.py": BROKEN_ROUND_WRITE_POINT_SAMPLE}
    )
    assert len(findings) == 1, (
        f"the rule must report the broken sample exactly once, got {findings}"
    )
    assert "literal" in findings[0].reason, (
        f"the reason must name the literal, got {findings[0].reason!r}"
    )


def test_the_downgrade_scanner_does_not_report_the_derived_sample() -> None:
    """Negative control: the SAME write point, derived, is not reported.

    Without this the rule would be "always red" — a rule that reports
    everything is as useless as a rule that reports nothing.
    """
    assert scan_round_downgrade_writes(
        {"backend/plan_state.py": DERIVED_ROUND_WRITE_POINT_SAMPLE}
    ) == [], (
        "a write point that derives its round from the counter must not "
        "be reported"
    )


def test_the_downgrade_scanner_reports_a_write_point_that_writes_the_counter() -> None:
    """Negative control: writing the counter back may lower the row.

    The counter may be lower than the authority (a mirror goes stale),
    so a write point that writes the counter unchanged is a write point
    that may lower the row.
    """
    findings = scan_round_downgrade_writes(
        {"backend/plan_state.py": COUNTER_WRITE_POINT_SAMPLE}
    )
    assert len(findings) == 1, (
        f"the rule must report the sample exactly once, got {findings}"
    )
    assert "counter" in findings[0].reason, (
        f"the reason must name the counter, got {findings[0].reason!r}"
    )


def test_the_downgrade_scanner_reports_an_unguarded_named_round() -> None:
    """Negative control: a named round that is never compared is reported.

    The caller may name a round; the write point still has to show that
    the named round is not lower than the counter before it writes it.
    """
    findings = scan_round_downgrade_writes(
        {"backend/verification/orchestrator.py": UNGUARDED_NAMED_ROUND_SAMPLE}
    )
    assert len(findings) == 1, (
        f"the rule must report the sample exactly once, got {findings}"
    )
    assert "compare" in findings[0].reason, (
        f"the reason must name the missing comparison, got {findings[0].reason!r}"
    )


def test_the_downgrade_scanner_accepts_a_guarded_named_round() -> None:
    """Negative control: the guarded shape is not reported.

    This is the shape ``backend/verification/orchestrator.py`` has: the
    round the running verification NAMED, compared with the counter
    before it is written.
    """
    assert scan_round_downgrade_writes(
        {"backend/verification/orchestrator.py": GUARDED_NAMED_ROUND_SAMPLE}
    ) == [], (
        "a named round that is compared with the counter first must not "
        "be reported"
    )


def test_the_broken_sample_is_still_in_the_gate() -> None:
    """The sample that gives the rule its teeth is still here.

    Remove :data:`BROKEN_ROUND_WRITE_POINT_SAMPLE` from this gate and
    this test goes red: the rule would have nothing left to report, and
    a rule with nothing to report is indistinguishable from a rule that
    never fires.
    """
    assert BROKEN_ROUND_WRITE_POINT_SAMPLE, (
        "the deliberately broken sample must still be in the gate"
    )
    findings = scan_round_downgrade_writes(
        {"backend/plan_state.py": BROKEN_ROUND_WRITE_POINT_SAMPLE}
    )
    assert findings, (
        "the rule must report the sample the gate keeps — otherwise the "
        "rule's green light on the production tree proves nothing"
    )


def test_the_downgrade_scanner_sees_every_production_write_point() -> None:
    """The rule is not scanning an empty set.

    A scanner that finds no write point at all would report no
    downgrade, and the rule would be green for the wrong reason.
    """
    sources = production_sources()
    seen = sum(
        len(scan_method_calls(source, path, "set_verification_round"))
        for path, source in sources.items()
    )
    assert seen == sum(EXPECTED_ROUND_WRITE_POINTS.values()), (
        "the rule must see every declared production write point; "
        f"declared {sum(EXPECTED_ROUND_WRITE_POINTS.values())}, saw {seen}"
    )
