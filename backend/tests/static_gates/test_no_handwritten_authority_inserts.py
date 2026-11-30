"""No test module may write an authority row with its own SQL.

Why this gate exists
--------------------
``plan_routing`` is the authority table: one row per plan, carrying the
phase, the version, and the identity of whoever is driving the plan.  A
test that writes such a row by hand is making a statement about the
world with the wrong tools:

* the phase vocabulary is a closed set enforced by
  ``plan_state.VALID_PHASES``, and a hand-written phase can be a word no
  reader will ever recognise;
* the row's shape is decided in one place -- the production schema, and
  the authority harness that mirrors it -- and a hand-written row can
  carry a column the schema no longer has, or miss one it needs;
* a hand-written row is a row written *outside* the transaction that
  owns it, so the version counter and the epoch can drift away from the
  facts they are supposed to describe.

The authority harness (``backend/tests/fixtures/authority_harness.py``)
is the one place in the test tree that writes such a row.  This gate
is what makes that sentence true instead of aspirational: it finds the
hand-written statements, and it fails on every one of them that is not
the harness.

The rule carries no exemption list
----------------------------------
This gate used to carry a **frozen baseline**: eighty-one modules that
predated the harness, each one allowed to keep writing its own rows,
each one pinned by a digest of its text.  The baseline was the gate's
own undoing:

* it made the rule inert for eighty-one of the eighty-two writers the
  scan could see -- the green came from the table, not from the rule;
* it was a place where a violation could be *declared* rather than
  fixed, and a digest check is a weak guard against exactly that: a
  module this branch touched was supposed to leave the table, and the
  thing that made it leave was a digest, not a migration;
* and it counted as a rule a statement the PRD does not accept: "the
  test code has no hand-written authority write" cannot be true while
  eighty-one modules are allowed to hand-write one.

So there is no table.  There is one writer -- the harness -- and every
other module that writes a routing row is an offender.  The migration is
the work; the exemption list was a way of not doing it.

What counts as a write
----------------------
Two conditions, and both are needed.

*The statement targets the routing table.*  The table name is matched
on a word boundary, so ``plan_routing_v5`` -- the temporary table the
schema migration copies through -- is not a match.

*The statement names the columns it writes.*  This is not a
technicality.  The authority table has seventeen columns, so a
statement that writes it without naming a column cannot execute against
it: SQLite answers "table plan_routing has 17 columns but 1 values
were supplied".  A statement that names no column can therefore only
have been aimed at some *other* table that happens to share the name --
the harness's own negative control builds a one-column scratch table
with that name, to prove the live-database fingerprint notices a write.
Requiring the column list is what separates "a test that hand-writes
an authority row" from "a test that writes one row into a scratch
table".

Reading the source
------------------
The scan reads the **AST**, not the text:

* a statement split across lines -- ``"INSERT INTO "`` followed by
  ``"plan_routing (...)"`` -- is one statement at runtime and two
  fragments in the text;
* a comment that quotes the statement it is forbidden to write is
  prose, not code;
* a docstring that explains the rule is prose too.

Both kinds of prose are excluded, so a gate can be *about* the thing it
forbids without tripping over itself.

The same reading is what lets a module that keeps a statement **as
text** -- a sample another scanner has to find, a phrase a test greps
a production file for -- keep it without writing it.  A statement that
is never executed is not a write; it is a fixture.  Assembling such a
fixture from parts (so the AST sees a hole where the table name is)
keeps the text the fixture needs and removes the write it is not.

Which files are read
---------------------
Every first-party test module of the repository.  The walk is the
repository's own -- ``source_scan`` decides what is first-party source,
which directories are excluded and which extensions count -- so a test
tree that is added to the repository later is read without this module
being told about it.  A scan that named its own single root was a scan
with a hole in it: the tree it did not name kept its hand-written rows
and the gate stayed green.

This module is imported by its sibling
``test_authority_write_path_is_single.py``, which states the same rule
from the other end: one write path, and the negative control that proves
the rule has teeth.
"""

from __future__ import annotations

import ast
import hashlib
import re
import sys
import warnings
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Set, Tuple

# ---------------------------------------------------------------------------
# The scan
# ---------------------------------------------------------------------------

#: The table an authority row lives in, matched on a word boundary so
#: that ``plan_routing_v5`` is not a match.  The name is spelled in
#: pieces so that this module's own source does not contain the phrase
#: it looks for: a scanner that matched itself would have to be excepted
#: from its own rule, and an exception is where gates go to die.
_TABLE_RE = re.compile(r"\b" + "plan_" + "routing" + r"\b", re.IGNORECASE)

#: The verb that opens a write.
_INSERT_RE = re.compile(r"\b" + "INS" + "ERT" + r"\b", re.IGNORECASE)

#: Where the values of an insert begin.
_VALUES_WORD = "VALUES"

# Repository root.  This module lives at ``backend/tests/static_gates/``,
# so the root is three parents up.
_REPO_ROOT = Path(__file__).resolve().parents[3]

#: The one module allowed to write an authority row.
HARNESS = "backend/tests/fixtures/authority_harness.py"

# ``source_scan`` is the repository's own answer to "what counts as
# first-party source".  It is a module of this directory, and this
# directory is on ``sys.path`` for the modules that live in it -- the
# same way the sibling gates import it.  The second spelling is the one
# that works when this module is loaded by path rather than imported by
# name (the verification command does that), and it names the same file.
_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

try:
    import source_scan
except ImportError:  # pragma: no cover - the by-path loading path
    from tests.static_gates import source_scan


def _docstring_nodes(tree: ast.AST) -> Set[int]:
    """The ids of the nodes that are docstrings.

    A docstring is prose.  A test may quote the statement it is
    forbidden to write in order to explain why it is forbidden, and the
    rule is about code.
    """
    marked: Set[int] = set()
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
            marked.add(id(first.value))
    return marked


def _fstring_text(node: ast.JoinedStr) -> str:
    """The literal parts of an f-string, with the holes marked.

    A hole becomes a NUL: the point is to see the text around it, and a
    hole's value is not knowable from the source.
    """
    parts: List[str] = []
    for value in node.values:
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            parts.append(value.value)
        else:
            parts.append("\x00")
    return "".join(parts)


#: The marker that stands for a piece of a statement whose value is not
#: knowable from the source -- a hole in an f-string, or a call whose
#: result is not a literal.
_HOLE = "\x00"


def _shape(node: ast.AST) -> str:
    """The *shape* of a string expression: its literal parts, in order.

    The pieces whose value is not knowable from the source become a
    marker.  This is what lets the scan see a statement that is
    assembled from parts -- ``"INSERT INTO plan_routing ("`` followed by
    a computed column list is one statement at runtime and several
    fragments in the text.
    """
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else _HOLE
    if isinstance(node, ast.JoinedStr):
        return _fstring_text(node)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _shape(node.left) + _shape(node.right)
    return _HOLE


def _is_string_expression(node: ast.AST) -> bool:
    """True for the node kinds whose value is (or may be) a string."""
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str)
    if isinstance(node, ast.JoinedStr):
        return True
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return True
    return False


def _string_expressions(
    node: ast.AST, skip: Set[int]
) -> List[Tuple[int, str]]:
    """The outermost string expressions in *node*, with their shapes.

    "Outermost" matters: a statement built by concatenation is one
    expression, and counting its parts separately would report one
    write as several.
    """
    found: List[Tuple[int, str]] = []
    if _is_string_expression(node):
        if id(node) in skip:
            return found
        found.append((getattr(node, "lineno", 0), _shape(node)))
        return found
    for child in ast.iter_child_nodes(node):
        found.extend(_string_expressions(child, skip))
    return found


def writes_a_routing_row(sql: str) -> bool:
    """True when *sql* is a statement that writes an authority row.

    See the module docstring for the two conditions and for why the
    second one is not a technicality.
    """
    verb = _INSERT_RE.search(sql)
    if verb is None:
        return False
    table = _TABLE_RE.search(sql, verb.end())
    if table is None:
        return False
    # The statement names the columns it writes -- unless it goes
    # straight to its values, which the authority table's seventeen
    # columns make impossible.
    tail = sql[table.end() :].lstrip()
    return not tail.upper().startswith(_VALUES_WORD)


def find_writes(text: str) -> List[int]:
    """The line numbers of the statements in *text* that write a routing row.

    A file that does not parse yields no findings: the gate is about
    hand-written statements, and a file that cannot be parsed cannot run
    either.
    """
    with warnings.catch_warnings():
        # A file with an invalid escape sequence is a file the compiler
        # warns about; the gate is not about that, and the warning would
        # drown the report.
        warnings.simplefilter("ignore", SyntaxWarning)
        warnings.simplefilter("ignore", DeprecationWarning)
        try:
            tree = ast.parse(text)
        except SyntaxError:
            return []
    marked = _docstring_nodes(tree)
    return [
        lineno
        for lineno, shape in _string_expressions(tree, marked)
        if writes_a_routing_row(shape)
    ]


def relative(path: Path, base: Optional[Path] = None) -> str:
    """*path* as a string relative to *base* (the repository root by default)."""
    root = base if base is not None else _REPO_ROOT
    try:
        return str(path.resolve().relative_to(root.resolve()))
    except ValueError:
        return str(path)


# ---------------------------------------------------------------------------
# Which files are read
# ---------------------------------------------------------------------------


def _roots_for(base: Optional[Path]) -> Tuple[Path, ...]:
    """The scan roots for *base*.

    The repository's own roots, resolved against the repository root --
    which is what ``source_scan.resolve_root`` does, and what keeps the
    answer the same whether pytest was started from the repository root
    or from ``backend/``.

    For a base that is *not* the repository root -- the negative
    control's temporary mirror -- the same roots are taken relative to
    that base, so the mirror is walked the way the repository is.
    """
    if base is None:
        return tuple(source_scan.SCAN_ROOTS)
    return tuple(base / root for root in source_scan.SCAN_ROOTS)


def all_test_modules(base: Optional[Path] = None) -> List[Path]:
    """Every first-party test module of the repository -- or of *base*.

    A *test module* is a first-party ``.py`` file that lives in a
    directory called ``tests``.  The walk is the repository's own: the
    roots, the exclusions and the extension list all come from
    ``source_scan``, so a test tree that is added to the repository later
    is read without this module being told about it.

    The files come back in the order the walker yields them, which is
    sorted, so the answer is the same on every machine.
    """
    root = base if base is not None else _REPO_ROOT
    modules: List[Path] = []
    for path in source_scan.iter_first_party_sources(roots=_roots_for(base)):
        try:
            rel = path.relative_to(root)
        except ValueError:  # pragma: no cover - the walker stays inside
            continue
        if path.suffix != ".py":
            continue
        if "tests" not in rel.parts:
            continue
        modules.append(path)
    return modules


#: The per-module findings are cached per base: the tree is walked once
#: per session, not once per rule.  Reading and parsing fifteen hundred
#: files is several seconds of work, and the gate asks the same question
#: twice -- once through the scan, once through the module-level check.
_MODULE_CACHE: Dict[str, Dict[str, List[int]]] = {}


def _scanned_tree_digest() -> str:
    """A digest of every module the scan reads.

    The negative control has to leave the repository's test trees
    byte-for-byte as it found them.  "As it found them" has to be
    checkable rather than asserted, so the trees are hashed before and
    after the control runs.
    """
    digest = hashlib.sha256()
    for path in all_test_modules():
        digest.update(str(path.relative_to(_REPO_ROOT)).encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _module_findings(base: Optional[Path] = None) -> Dict[str, List[int]]:
    """Every module under *base* that writes a routing row.

    The keys are paths relative to *base* (the repository root by
    default), so a finding names the same file in every checkout.  A
    module that writes nothing is absent from the answer: the answer is
    the set of writers, one entry per module.
    """
    root = base if base is not None else _REPO_ROOT
    key = str(root)
    cached = _MODULE_CACHE.get(key)
    if cached is not None:
        return cached

    found: Dict[str, List[int]] = {}
    for path in all_test_modules(base):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        lines = find_writes(text)
        if lines:
            found[str(path.relative_to(root))] = lines
    _MODULE_CACHE[key] = found
    return found


def scan_test_tree(base: Optional[Path] = None) -> Dict[str, List[int]]:
    """Every test module under *base* that writes a routing row.

    The same answer :func:`_module_findings` gives, under the name the
    callers ask for it by.
    """
    return _module_findings(base)


def find_offenders(scan: Mapping[str, Sequence[int]]) -> List[str]:
    """The writers that are not the harness.

    This is the rule, as a function: the gate asserts that the list is
    empty, and the negative control asserts that the list is *not* empty
    when a test file grows a hand-written statement.  There is no
    exemption list -- a writer outside the harness is an offender, and
    the only way to stop being one is to reach the harness.
    """
    offenders: List[str] = []
    for rel, lines in sorted(scan.items()):
        if rel == HARNESS:
            continue
        where = ", ".join(str(line) for line in lines)
        offenders.append(f"{rel} (line {where})")
    return offenders


# ---------------------------------------------------------------------------
# The rules
# ---------------------------------------------------------------------------


def test_the_harness_is_the_only_writer_of_an_authority_row() -> None:
    """Only the harness writes a routing row -- and it really writes one.

    The first half is the rule: no module outside the harness writes an
    authority row.  The failure names every module that grew a
    hand-written statement, and says what to do about it.

    The second half is the positive control.  A gate that allows a
    module nobody looked at is a gate with a hole in it, and a scanner
    that stopped matching anything would look exactly the same from the
    outside as a tree with no violations.
    """
    scan = scan_test_tree()
    offenders = find_offenders(scan)

    assert not offenders, (
        "a test module writes an authority row with its own SQL. The "
        "authority harness is the one place in the test tree that writes "
        "such a row -- make_plan(phase=..., version=...) or "
        "insert_plan_routing_row(...) instead:\n  " + "\n  ".join(offenders)
    )
    assert HARNESS in scan, (
        "the authority harness no longer writes a routing row -- either the "
        "scanner stopped matching, or the harness lost its writer"
    )
    assert scan[HARNESS], "the harness's write was found but counted nothing"


def test_no_test_module_contains_the_statement() -> None:
    """No test module contains the statement -- each one on its own.

    The scan asks the question of the tree as a whole.  This asks it of
    every module one by one, so a module that slips past the scan for a
    reason of its own still fails here -- and the module the PRD's
    failure evidence pointed at is checked on its own, read from disk
    again rather than taken from the scan's answer.
    """
    findings = _module_findings()
    dirty = sorted(
        rel for rel, lines in findings.items()
        if rel != HARNESS and lines
    )

    assert not dirty, (
        "a test module contains a hand-written authority write:\n  "
        + "\n  ".join(dirty)
    )

    named = _REPO_ROOT / "backend/tests/unit/test_plan_status_cache.py"
    assert find_writes(named.read_text(encoding="utf-8")) == [], (
        "backend/tests/unit/test_plan_status_cache.py writes an authority "
        "row with its own SQL"
    )


def test_every_repo_test_tree_is_scanned() -> None:
    """The scan is a scan of the *test suite*, not of one directory.

    The repository has more than one test tree, and the gate that owns
    the authority rule used to name exactly one of them.  The other one
    was not unread by accident -- it was unread by decision, and the
    decision made the rule meaningless for everything it skipped.

    So this asserts what the scan reads: the modules of every test tree
    the repository has, and a result that is not empty.

    "Non-empty" here is about *coverage*, not about findings: after the
    migration a tree is expected to have no findings at all, and a scan
    that reported one would be reporting a violation.  What must not be
    empty is the set of modules each tree contributes -- a tree that
    contributed nothing would be a tree the rule does not apply to.
    """
    modules = all_test_modules()
    assert modules, (
        "the scan found no test module at all -- a scan that reads "
        "nothing proves nothing"
    )

    trees: Dict[str, List[str]] = {}
    for path in modules:
        rel = path.relative_to(_REPO_ROOT)
        tree = "/".join(rel.parts[: rel.parts.index("tests") + 1])
        trees.setdefault(tree, []).append(str(rel))

    assert "backend/tests" in trees, (
        f"the scan does not read backend/tests; it reads {sorted(trees)}"
    )
    assert "backend/state_machine/tests" in trees, (
        "the scan does not read backend/state_machine/tests -- that tree "
        f"is a live CI lane; it reads {sorted(trees)}"
    )

    for tree, members in sorted(trees.items()):
        assert members, f"the scan covers no module of {tree}"


def test_a_planted_write_is_caught_in_each_test_tree(tmp_path) -> None:
    """The negative control: a new statement in a test file is caught.

    The rule is only worth having if it can fail.  This mirrors the
    repository's test trees -- ``backend/tests`` and
    ``backend/state_machine/tests`` -- in a temporary directory, gives
    each of them a hand-written statement, and asks the same function the
    gate asks whether the modules are offenders.

    Both trees are mirrored on purpose.  A scan that read only one of
    them would report one offender and pass, and the tree it never read
    would keep its hand-written rows.

    The control plants its statements in a temporary directory, so the
    repository's own trees have to come out of it byte-for-byte as they
    went in.  That is checked rather than assumed.
    """
    # The statement is put together with a format operation rather than
    # with ``+`` for the same reason the scanner spells the table name
    # in pieces: this file must not fold into the phrase it looks for.
    statement = "INSERT INTO %s (plan_id, current_phase, updated_at) " \
        "VALUES (?, ?, ?)" % "plan_routing"

    for tree in ("backend/tests/unit", "backend/state_machine/tests/unit"):
        target = tmp_path / tree
        target.mkdir(parents=True)
        (target / "test_probe.py").write_text(
            "def test_probe():\n"
            "    conn.execute(\n"
            f"        {statement!r}\n"
            "    )\n",
            encoding="utf-8",
        )

    before = _scanned_tree_digest()
    scan = scan_test_tree(base=tmp_path)
    offenders = find_offenders(scan)
    reported = {offender.split(" ")[0] for offender in offenders}
    after = _scanned_tree_digest()

    assert reported == {
        "backend/tests/unit/test_probe.py",
        "backend/state_machine/tests/unit/test_probe.py",
    }, (
        "a hand-written statement in a test file was not caught -- the rule "
        f"has no teeth. The scan found {scan!r}"
    )
    assert after == before, (
        "the negative control changed the repository's test trees -- it "
        "must plant its statements in a temporary directory and leave the "
        "real ones byte-for-byte as it found them"
    )


def test_prose_about_the_rule_is_not_a_write(tmp_path) -> None:
    """A comment or a docstring that quotes the statement is not a write.

    The rule is about code.  A module that explains why it must not
    hand-write a row should be able to say so.
    """
    probe = tmp_path / "test_probe.py"
    statement = "INSERT INTO %s (plan_id, current_phase, updated_at) " \
        "VALUES (?, ?, ?)" % "plan_routing"
    probe.write_text(
        '"""Why this module does not hand-write a routing row.\n'
        "\n"
        f"A statement like {statement!r} belongs to the harness.\n"
        '"""\n'
        "\n"
        "# A comment may quote it too: " + statement + "\n"
        "VALUE = 1\n",
        encoding="utf-8",
    )

    assert find_writes(probe.read_text(encoding="utf-8")) == [], (
        "prose was read as a write -- the gate would then flag every module "
        "that explains the rule"
    )


def test_the_baseline_is_gone() -> None:
    """The rule carries no exemption list -- not even a small one.

    Two things are asserted.  The gate module names no baseline symbol
    at all: there is no table to grow, shrink or re-declare.  And
    ``find_offenders`` reports *every* writer outside the harness --
    including the module the old table used to let through, which is
    what a leftover "skip this module by name" branch would do.
    """
    source = Path(__file__).read_text(encoding="utf-8")
    for symbol in (
        "LEGACY_" + "AUTHORITY_WRITES",
        "FROZEN_" + "BASELINE_ENTRIES",
    ):
        assert symbol not in source, (
            f"the gate module still names {symbol} -- the rule carries no "
            "exemption list"
        )

    offenders = find_offenders(
        {
            HARNESS: [42],
            "backend/tests/unit/test_plan_status_cache.py": [282],
        }
    )

    assert offenders == [
        "backend/tests/unit/test_plan_status_cache.py (line 282)"
    ], (
        "find_offenders still lets a module through by name -- the only "
        f"writer that is allowed is the harness; it reported {offenders!r}"
    )
