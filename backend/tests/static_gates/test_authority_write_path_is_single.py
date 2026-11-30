"""The authority write path is single: one door, and proof that it is one.

Why this gate exists
--------------------
The authority harness (``backend/tests/fixtures/authority_harness.py``)
claims to be the only place in the test tree that writes a
``plan_routing`` row.  A claim like that is worth nothing unless
something checks it, and this file is that something -- stated from the
other end than its sibling ``test_no_handwritten_authority_inserts.py``,
which carries the scanner.

Three things are pinned here.

1. **The write path is single.**  Every statement in the test tree that
   writes an authority row is the harness's own.  There is no third
   door, and no list of modules that are allowed one.

2. **The door is real.**  The harness does write a row, with its own
   SQL -- a gate that allows a module nobody looked at is a gate with a
   hole in it, and a scanner that stopped matching anything would look
   exactly the same from the outside.

3. **The negative control has teeth.**  A hand-written statement in a
   test file is caught.  This is the part that separates a rule from a
   decoration: the same function that passes on the real tree has to
   fail on a tree that grows a statement.

The harness writer itself is pinned too, because a writer that accepts
any column is a writer that lets a test write a row the application
cannot read back: an unknown column would be a typo, and a typo that is
silently dropped is a fixture that does not say what it says.

The production tree
-------------------
The test tree answers "who may write a routing row in a *test*".  The
production tree answers a different question: **who may write an
authority row at runtime?**  The answer is one module --
``backend/state_authority.py`` -- because that is where the row's
version, generation and epoch are decided together.  A second writer is
a second opinion about the same row, and two opinions about a version
counter is a lost update.

That rule is pinned by the second half of this file, and it is scanned
over the **whole repository** (``backend/`` and ``tools/`` alike), so a
script outside the backend package cannot be a second door either.
Every ``tests`` tree is skipped: the test tree's writer is the harness,
and the sibling gate holds it to that.

There is no exception left
--------------------------
``backend/routes/plans.py`` used to seed the routing row of a plan that
has just been created, with a statement of its own.  It does not any
more: the seed asks the authority's door for the row
(``state_authority.ensure_routing_row``), and the authority is the only
module in the repository that writes an authority row.

So the rule has no exception, and the gate does not need one: a
production module other than ``backend/state_authority.py`` that writes
a row of the authority table is an offender, full stop.  The negative
control plants exactly such a statement in a production file and the
gate has to fail.

The scope of that rule is the repository's own definition of
first-party source -- :mod:`source_scan` -- so a scratch tree that is
not in the repository is not a second door, and a tracked directory
that is added later cannot go unread.

The import rules
----------------
The one-writer rule is only half of the structure.  The other half is
the direction of the dependencies: the authority does not know the
application, the child processes do not know the state database, and the
status reader does not know the authority.  Those are claims about
imports, so they are checked the same way the write path is -- by
reading the AST of the real files, and by proving that the check fails
when a real file grows a real import.
"""

from __future__ import annotations

import ast
import contextlib
import fcntl
import re
import sqlite3
import sys
import tempfile
import warnings
from pathlib import Path
from typing import Iterator, NamedTuple, Optional

import pytest

# ``source_scan`` is the repository's own answer to "what counts as
# first-party source".  It is a module of this directory, and this
# directory is on ``sys.path`` for the modules that live in it -- the
# same way the sibling gates import it.
import source_scan

# The sibling gate carries the scanner.  It is a module of this
# directory, and this directory is on ``sys.path`` for the modules that
# live in it -- the same way the sibling gates import ``source_scan``.
import test_no_handwritten_authority_inserts as scan_module

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))


#: The modules this branch changed.  Each of them used to write an
#: authority row with its own SQL; each of them now reaches the
#: harness.
_MIGRATED_MODULES = (
    "backend/tests/conftest.py",
    "backend/tests/unit/test_plan_status_builder.py",
    "backend/tests/unit/test_routing_schema_columns.py",
    "backend/tests/migration/test_routing_migration_preservation.py",
)


def test_the_write_path_is_single() -> None:
    """Only the harness writes a routing row."""
    scan = scan_module.scan_test_tree()
    offenders = scan_module.find_offenders(scan)

    assert not offenders, (
        "more than one place writes an authority row. The harness is the "
        "door:\n  " + "\n  ".join(offenders)
    )


def test_the_door_is_real() -> None:
    """The harness really writes a routing row, with its own SQL.

    Without this, "the harness is the only writer" would also be true
    of a tree where the harness had stopped writing -- and a scanner
    that matched nothing at all would look identical from the outside.
    """
    scan = scan_module.scan_test_tree()

    assert scan_module.HARNESS in scan, (
        "the authority harness writes no routing row -- the scanner has "
        "stopped matching, or the harness lost its writer"
    )


def test_the_modules_this_branch_changed_no_longer_hand_write() -> None:
    """The migrated modules reach the harness now."""
    scan = scan_module.scan_test_tree()

    for rel in _MIGRATED_MODULES:
        assert rel not in scan, (
            f"{rel} still writes an authority row with its own SQL -- it "
            f"must reach the harness"
        )


def test_a_hand_written_statement_in_a_test_file_is_caught(tmp_path) -> None:
    """The negative control: the rule can fail.

    The same function the gate calls is pointed at a tree that grows a
    hand-written statement, and it has to report the module.
    """
    fake_tests = tmp_path / "backend" / "tests" / "unit"
    fake_tests.mkdir(parents=True)
    probe = fake_tests / "test_probe.py"
    # The statement is put together with a format operation rather than
    # with ``+``: this file must not fold into the phrase it looks for.
    statement = "INSERT INTO %s (plan_id, current_phase, updated_at) " \
        "VALUES (?, ?, ?)" % "plan_routing"
    probe.write_text(
        "def test_probe():\n"
        "    conn.execute(\n"
        f"        {statement!r}\n"
        "    )\n",
        encoding="utf-8",
    )

    scan = scan_module.scan_test_tree(base=tmp_path)
    offenders = scan_module.find_offenders(scan)

    assert offenders, (
        "a hand-written statement in a test file was not caught -- the "
        f"rule has no teeth. The scan found {scan!r}"
    )


def test_the_harness_writer_refuses_a_column_the_table_does_not_have(
    isolated_data_root,
) -> None:
    """The harness writer is strict about the row's shape.

    A column the table does not have is a typo.  A typo that is
    silently dropped produces a row that does not say what the test
    meant it to say, which is the failure this whole harness exists to
    prevent.
    """
    from tests.fixtures.authority_harness import insert_plan_routing_row

    conn = isolated_data_root.connect()
    try:
        with pytest.raises(ValueError) as excinfo:
            insert_plan_routing_row(conn, "p-typo", no_such_column="x")
    finally:
        conn.close()

    assert "no_such_column" in str(excinfo.value)


def test_the_harness_writer_writes_a_row_that_reads_back(
    isolated_data_root,
) -> None:
    """The door opens: the harness writes a row, and the row is there.

    This is the write path the rest of the tree is supposed to use, so
    it is pinned end to end -- through the writer, into the table, and
    back out again.
    """
    from tests.fixtures.authority_harness import insert_plan_routing_row

    conn = isolated_data_root.connect()
    try:
        insert_plan_routing_row(
            conn,
            "p-written",
            current_phase="executing",
            version=3,
        )
        conn.commit()

        row = conn.execute(
            "SELECT current_phase, version FROM plan_routing "
            "WHERE plan_id = ?",
            ("p-written",),
        ).fetchone()
    finally:
        conn.close()

    assert row == ("executing", 3), (
        f"the harness writer did not write what it was told to write: {row!r}"
    )


def test_the_harness_writer_replaces_a_row_that_is_there(
    isolated_data_root,
) -> None:
    """``replace=True`` writes the row over the one that is already there.

    This is the policy a hand-written ``INSERT OR REPLACE`` used to spell
    out, and the migrated modules depend on it: a fixture that seeds the
    same plan twice has to end up with the second row, not with an
    integrity error.
    """
    from tests.fixtures.authority_harness import insert_plan_routing_row

    conn = isolated_data_root.connect()
    try:
        insert_plan_routing_row(conn, "p-replaced", current_phase="queued")
        insert_plan_routing_row(
            conn, "p-replaced", replace=True, current_phase="executing"
        )
        conn.commit()

        rows = conn.execute(
            "SELECT current_phase FROM plan_routing WHERE plan_id = ?",
            ("p-replaced",),
        ).fetchall()
    finally:
        conn.close()

    assert rows == [("executing",)], (
        f"replace=True did not replace the row: {rows!r}"
    )


def test_the_harness_writer_ignores_a_row_that_is_there(
    isolated_data_root,
) -> None:
    """``ignore=True`` leaves the row that is already there alone.

    This is the policy a hand-written ``INSERT OR IGNORE`` used to spell
    out, and it is the opposite of ``replace``: the row that is there
    stays, and the write that was refused leaves no trace.
    """
    from tests.fixtures.authority_harness import insert_plan_routing_row

    conn = isolated_data_root.connect()
    try:
        insert_plan_routing_row(conn, "p-ignored", current_phase="queued")
        insert_plan_routing_row(
            conn, "p-ignored", ignore=True, current_phase="executing"
        )
        conn.commit()

        rows = conn.execute(
            "SELECT current_phase FROM plan_routing WHERE plan_id = ?",
            ("p-ignored",),
        ).fetchall()
    finally:
        conn.close()

    assert rows == [("queued",)], (
        f"ignore=True did not leave the row alone: {rows!r}"
    )


# ---------------------------------------------------------------------------
# The production tree: one writer, and proof that the rule has teeth
# ---------------------------------------------------------------------------
#
# The rule the second half of this file holds:
#
#   * **In production code, exactly one module writes an authority row**
#     -- ``backend/state_authority.py``.  Every other module reads the
#     row, or asks the authority to write it.
#
# The scan is over the **whole repository**, not over ``backend/``: a
# script under ``tools/`` that opened the database and wrote a routing
# row would be a second door exactly as much as a module under
# ``backend/`` would be.  Every ``tests`` tree is skipped -- the test
# tree's writer is the harness, and the sibling gate holds it to that.
#
# What counts as a write
# ----------------------
# The three verbs that write, and the table has to be the **target** of
# the verb:
#
#   * ``INSERT INTO <table>``;
#   * ``UPDATE <table>``;
#   * ``DELETE FROM <table>``.
#
# The target, not merely the name: a statement that writes another
# table and mentions the routing table in a subquery is not a write to
# the routing table.  The table is matched on a word boundary, so the
# temporary table the schema migration copies through
# (``plan_routing_v5``) is not a match -- the migration rebuilds the
# table, and that is a different operation from writing a row of it.

#: The one module allowed to write an authority row in production code.
PRODUCTION_WRITER = "backend/state_authority.py"

#: The table an authority row lives in.  The name is spelled in pieces
#: so that this module's own source does not contain the phrase it
#: looks for -- a scanner that matched itself would have to be excepted
#: from its own rule, and an exception is where gates go to die.
_AUTHORITY_TABLE = "plan_" + "routing"

#: The schema module: the one that owns the table's *shape*.  It is
#: exempt from the write rule, and the exemption is narrow -- it may
#: create, rebuild and drop the table, but it may not write a row of
#: it.
SCHEMA_MODULE = "backend/state_machine/db/schema.py"

#: The three write verbs, each with the shape that names the table it
#: writes.  ``OR REPLACE`` / ``OR IGNORE`` are SQLite's own modifiers
#: and do not change which table is written.
#:
#: The verb is kept next to the pattern because the frozen baseline
#: below is written in verbs: a statement that *creates* a row and a
#: statement that *changes* one are different things, and the freeze
#: has to be able to say which of the two a module may still do.
_WRITE_TARGET_RES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "INSERT",
        re.compile(
            r"\bINSERT\s+(?:OR\s+\w+\s+)?INTO\s+([A-Za-z_]\w*)", re.IGNORECASE
        ),
    ),
    (
        "UPDATE",
        re.compile(r"\bUPDATE\s+(?:OR\s+\w+\s+)?([A-Za-z_]\w*)", re.IGNORECASE),
    ),
    (
        "DELETE",
        re.compile(r"\bDELETE\s+FROM\s+([A-Za-z_]\w*)", re.IGNORECASE),
    ),
)

#: Where the lock that serialises the tree-scanning tests lives.  It is
#: outside the repository (a lock file in the tree would be a tracked
#: artefact) and outside ``tmp_path`` (every parallel worker has its
#: own), so it is shared by the workers of one machine.
_TREE_LOCK_PATH = Path(tempfile.gettempdir()) / "pdt-authority-write-gate.lock"


@contextlib.contextmanager
def _tree_lock():
    """Serialise the tests that look at the working tree.

    The negative controls below edit a production file for a moment.
    Another test in this module -- running in a different worker of the
    same parallel run -- would see that edit and would fail for the
    wrong reason.  The lock is an OS-level file lock, so it holds
    across the workers of one machine and across processes.
    """
    handle = open(_TREE_LOCK_PATH, "a+")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def _authority_write_verbs(shape: str) -> tuple[str, ...]:
    """The write verbs in *shape* that write an authority row.

    *shape* is the statement's literal parts joined together, with the
    parts whose value cannot be known from the source replaced by a
    marker.  A statement assembled from fragments is one statement at
    runtime and several in the text; this is what lets the scan see it
    as one.

    The verbs are returned rather than a boolean because the frozen
    baseline has to say *which* write a legacy module may still do: a
    module that may seed a row may not also be allowed to change one.
    """
    verbs: list[str] = []
    for verb, pattern in _WRITE_TARGET_RES:
        match = pattern.search(shape)
        if match is not None and match.group(1).lower() == _AUTHORITY_TABLE:
            verbs.append(verb)
    return tuple(verbs)


def _writes_an_authority_row(shape: str) -> bool:
    """True when *shape* is a statement that writes an authority row."""
    return bool(_authority_write_verbs(shape))


def _authority_write_statements(text: str) -> list[tuple[int, tuple[str, ...]]]:
    """The statements in *text* that write an authority row, with their verbs.

    The scan reads the AST, so comments and docstrings -- which is where
    the rule and its history are written down -- are invisible to it.  A
    file that does not parse yields no findings: the gate is about
    hand-written statements, and a file that cannot be parsed cannot run
    either.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        warnings.simplefilter("ignore", DeprecationWarning)
        try:
            tree = ast.parse(text)
        except SyntaxError:
            return []
    marked = scan_module._docstring_nodes(tree)
    statements: list[tuple[int, tuple[str, ...]]] = []
    for lineno, shape in scan_module._string_expressions(tree, marked):
        verbs = _authority_write_verbs(shape)
        if verbs:
            statements.append((lineno, verbs))
    return statements


def _authority_writes(text: str) -> list[int]:
    """The line numbers of the statements in *text* that write an authority row."""
    return [lineno for lineno, _verbs in _authority_write_statements(text)]


def _iter_production_files() -> Iterator[Path]:
    """Every first-party production source file of the repository.

    The scope is the repository's own definition of first-party
    source: :func:`source_scan.iter_first_party_sources` walks
    :data:`source_scan.SCAN_ROOTS` -- every tracked top-level
    directory, ``tools/`` included -- with the exclusions that
    definition carries.  The gate then drops the test trees, because
    the test tree's writer is the harness and the sibling gate holds
    it to that.

    This used to be a hand-rolled walk of the filesystem root with a
    hand-maintained list of excluded directory names.  That list was a
    positive enumeration, so every directory that was not in the
    repository was one more leak, and the leak always failed in the
    same direction: a scratch file that had never been committed was
    reported as a second door into the authority table.  The
    repository already answers "what is first-party source" in one
    place, and the answer is kept in step with the tree by
    ``test_every_tracked_directory_is_scanned``; the gate asks that
    question instead of asking it again.

    ``source_scan`` counts ``tests/`` trees as first-party source on
    purpose -- "test code is not production code" is a separate
    concern, and this gate owns it.
    """
    for path in source_scan.iter_first_party_sources():
        rel = source_scan.repo_relative(path)
        if "tests" in rel.parts:
            continue
        yield path


class _FrozenWrite(NamedTuple):
    """What a frozen legacy writer is still allowed to do.

    ``writes`` is how many statements it may keep; ``verbs`` is which
    writes those statements may be.  Both are upper bounds: the day the
    statement is moved behind the authority's door, the freeze has
    nothing left to hold and the gate must not complain about it.
    """

    writes: int
    verbs: tuple[str, ...]


#: The production statements that predate the authority, frozen in
#: place until the migration that moves them behind the door.
#:
#: **The freeze is empty.**  The last legacy writer -- the routing seed
#: in ``backend/routes/plans.py`` -- asks the authority for the row it
#: wants (``state_authority.ensure_routing_row``), so no production
#: module other than ``backend/state_authority.py`` writes an authority
#: row any more.  The rule is therefore literal: one writer, one door,
#: no exception.
#:
#: The mapping is kept because it is the rule's escape hatch.  A
#: production module that has to be migrated in a later task can be
#: named here, and the gate will hold it to exactly the shape it has
#: today instead of failing the whole tree.  The freeze is a count and
#: a set of verbs rather than a checksum of the file: a route is edited
#: by other tasks for reasons that have nothing to do with the write
#: path, and a checksum would rot on the first of those edits and stop
#: meaning anything.  The count and the verbs are the rule itself --
#: "this module may keep one statement, and that statement may only
#: create a row".
LEGACY_PRODUCTION_WRITES: dict[str, _FrozenWrite] = {}


def scan_production_tree() -> dict[str, list[tuple[int, tuple[str, ...]]]]:
    """Every production module that writes an authority row.

    The keys are paths relative to the repository root, so a finding
    names the same file in every checkout.  The values are the
    statements, each with the line it sits on and the verbs it uses.

    Only Python can hold a hand-written statement of the shape this
    gate looks for, so the other first-party sources of the scope --
    the documentation, the shell scripts -- are read by the
    reachability test but not parsed here.
    """
    found: dict[str, list[tuple[int, tuple[str, ...]]]] = {}
    for path in _iter_production_files():
        if path.suffix != ".py":
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        statements = _authority_write_statements(text)
        if statements:
            found[scan_module.relative(path)] = statements
    return found


def production_offenders(
    scan: dict[str, list[tuple[int, tuple[str, ...]]]],
    freeze: Optional[dict[str, _FrozenWrite]] = None,
) -> list[str]:
    """The writers that are not the authority.

    This is the rule, as a function: the gate asserts that the list is
    empty, and the negative control asserts that the list is *not* empty
    when a production module grows a statement of its own.

    Two clauses, one rule:

      * a module that is not in the frozen baseline may not write an
        authority row at all -- it has no door;
      * a module that *is* in the frozen baseline may keep the
        statements the freeze names: at most that many, and only those
        verbs.  A second statement, or a seed that turned into an
        ``UPDATE``, breaks the freeze.

    *freeze* is the set of legacy writers the gate tolerates.  It
    defaults to :data:`LEGACY_PRODUCTION_WRITES` -- which is **empty**,
    because every production writer of an authority row is behind the
    authority's door.  The parameter is there so that the mechanism can
    be exercised, and kept honest, without a legacy writer in the tree.
    """
    if freeze is None:
        freeze = LEGACY_PRODUCTION_WRITES
    offenders: list[str] = []
    for rel, statements in sorted(scan.items()):
        if rel == PRODUCTION_WRITER:
            continue
        frozen = freeze.get(rel)
        if frozen is None:
            where = ", ".join(str(line) for line, _verbs in statements)
            offenders.append(f"{rel} (line {where})")
            continue
        if len(statements) > frozen.writes:
            offenders.append(
                f"{rel} ({len(statements)} statements, the freeze allows "
                f"{frozen.writes})"
            )
            continue
        used = frozenset(verb for _line, verbs in statements for verb in verbs)
        extra = used - frozenset(frozen.verbs)
        if extra:
            offenders.append(
                f"{rel} (writes {', '.join(sorted(extra))}, the freeze allows "
                f"only {', '.join(sorted(frozen.verbs))})"
            )
    return offenders


def test_no_plan_routing_writes_outside_authority() -> None:
    """Only the authority writes an authority row in production code."""
    with _tree_lock():
        scan = scan_production_tree()
    offenders = production_offenders(scan)

    assert not offenders, (
        "more than one module writes an authority row. The authority is "
        "the door -- backend/state_authority.py -- because it is where "
        "the row's version, generation and epoch are decided together. "
        "No production module writes an authority row of its own:\n  "
        + "\n  ".join(offenders)
    )


def test_the_gate_reaches_the_production_tree() -> None:
    """The scan really walked the modules it claims to cover.

    A walk that reaches nothing would make the assertion above pass for
    the wrong reason, and a scan whose scope shrank to one directory
    would look identical from the outside.
    """
    with _tree_lock():
        scanned = {
            scan_module.relative(path) for path in _iter_production_files()
        }

    assert scanned, (
        "the production scan walked nothing -- the gate would pass on an "
        "empty result"
    )

    for expected in (
        "backend/state_authority.py",
        "backend/routes/plans.py",
        "backend/state_machine/db/schema.py",
    ):
        assert expected in scanned, (
            f"the scan never reached {expected} -- the gate is not looking "
            "at the production tree it claims to cover"
        )

    # The scope is the **repository**, not the backend package: a script
    # outside ``backend/`` is a second door exactly as much as a module
    # inside it is.  The walk is rooted at the repository's own
    # first-party roots, so ``scripts/`` and ``tools/`` are in scope
    # whether or not they hold a statement today.
    outside_backend = sorted(
        rel for rel in scanned if not rel.startswith("backend/")
    )
    assert outside_backend, (
        "the production scan only ever walked the backend package -- a "
        "script outside it would be an unguarded second door"
    )

    # ``tools/`` is the root that proves the scope is the repository's
    # and not a hard-wired list of directories: it is a tracked
    # top-level directory that holds no Python at all, so the only way
    # for it to be in the scope is for the scope to be the repository's
    # own definition of first-party source.
    in_tools = sorted(rel for rel in scanned if rel.startswith("tools/"))
    assert in_tools, (
        "the production scan never reached the tools/ tree -- the scope is "
        "not the repository's own definition of first-party source"
    )

    # Every file of the scope sits under one of the repository's
    # declared first-party roots.  This is what keeps a directory that
    # is not in the repository -- an evidence tree, a scratch tree --
    # out of the scan, without a hand-maintained list of directory
    # names to keep up to date.
    outside_roots = sorted(
        rel for rel in scanned if not source_scan.is_under_scan_root(Path(rel))
    )
    assert not outside_roots, (
        "the production scan walked files that are not under any of the "
        "repository's first-party roots -- a file that is not in the "
        "repository is not a second door:\n  " + "\n  ".join(outside_roots)
    )

    # The test tree is not the production tree: its writer is the
    # harness, and the sibling gate holds it to that.
    assert not any("tests" in Path(rel).parts for rel in scanned), (
        "the production scan walked into the test tree -- the harness owns "
        "the test tree's writes and they are not a second production door"
    )


def test_the_one_writer_is_the_authority() -> None:
    """The allowlisted module really writes a routing row.

    Without this, "the authority is the only writer" would also be true
    of a tree where the authority had stopped writing -- and a scanner
    that matched nothing at all would look identical from the outside.

    The second half is the literal form of the rule: the authority is
    the **only** module the scan found writing an authority row.  There
    is no frozen exception left to make room for.
    """
    with _tree_lock():
        scan = scan_production_tree()

    assert PRODUCTION_WRITER in scan, (
        "the authority writes no routing row -- the scanner has stopped "
        "matching, or the authority lost its writer"
    )
    assert set(scan) == {PRODUCTION_WRITER}, (
        "the scan found authority rows written by more than the authority: "
        f"{sorted(scan)}"
    )


def test_the_migrated_seed_goes_through_the_authority_door(
    isolated_data_root,
) -> None:
    """The routing seed of a new plan asks the authority for the row.

    The seed in ``backend/routes/plans.py`` used to write the row with
    a statement of its own.  It now asks
    ``state_authority.ensure_routing_row`` -- and the answer has to be
    safe to ask twice:

      * no row yet → the row is created, with the phase the seed was
        asked for and the version a fresh row has;
      * a row already there → **nothing is written**; the row keeps its
        phase, its version and its generation.

    The second half is the half that matters.  A seed that dragged a
    row back to a default phase would be a second opinion about a
    row, which is the very thing this gate exists to forbid.
    """
    from server import _seed_plan_routing_phase

    _seed_plan_routing_phase("p-door", "interview")

    conn = isolated_data_root.connect()
    try:
        row = conn.execute(
            "SELECT current_phase, version FROM plan_routing WHERE plan_id = ?",
            ("p-door",),
        ).fetchone()
    finally:
        conn.close()

    assert row == ("interview", 0), (
        "the seed did not create the routing row of a plan that had none "
        f"through the authority's door: {row!r}"
    )

    _seed_plan_routing_phase("p-door", "prd_review")

    conn = isolated_data_root.connect()
    try:
        row = conn.execute(
            "SELECT current_phase, version FROM plan_routing WHERE plan_id = ?",
            ("p-door",),
        ).fetchone()
    finally:
        conn.close()

    assert row == ("interview", 0), (
        "the second seed had an opinion about a row that was already there "
        f"-- a seed must not drag a plan back to a phase: {row!r}"
    )


def test_schema_ddl_is_exempt() -> None:
    """The schema module owns the table's *shape*, not its rows.

    The v5 collapse rebuilds the routing table: ``CREATE TABLE
    plan_routing_v5 ... INSERT INTO plan_routing_v5 ... SELECT ... FROM
    plan_routing ... DROP TABLE plan_routing ... RENAME``.  That is DDL
    -- the table is copied through a temporary one and swapped -- and
    the copy is not a row write of the authority table.

    Two things are pinned.  First, the rebuild is really there: a test
    that passed on a tree where the migration had been deleted would
    be pinning nothing.  Second, the schema module writes no row of the
    authority table at all -- the backfill it used to perform with an
    ``UPDATE`` is now part of the copy's ``SELECT``, so the exemption
    covers the whole module rather than a list of lines in it.
    """
    schema_path = scan_module._REPO_ROOT / SCHEMA_MODULE
    text = schema_path.read_text(encoding="utf-8")

    assert "plan_routing_v5" in text, (
        "the schema module no longer rebuilds the routing table -- the "
        "exemption this test grants is now granted to nothing"
    )

    lines = _authority_writes(text)
    assert not lines, (
        "the schema module writes an authority row at line(s) "
        f"{lines}. The backfill belongs to the rebuild's SELECT, not to a "
        "statement of its own: a migration that writes a row of the "
        "authority table is a second writer, and the second writer is "
        "what this whole gate exists to forbid"
    )

    # The rebuild copies through a temporary table; the copy is not a
    # write of the authority table.  The table name is spelled through
    # the constant, so this file does not contain the statement it is
    # talking about -- the sibling gate reads the *source* of every
    # test file, and a file that carried the statement would be
    # reported as a hand-written write.
    assert not _writes_an_authority_row(
        "INSERT INTO plan_routing_v5 (plan_id, current_phase) "
        "SELECT plan_id, current_phase FROM " + _AUTHORITY_TABLE
    ), (
        "a copy through the migration's temporary table must not be "
        "reported as a write of the authority table"
    )


def test_injected_violation_is_caught() -> None:
    """The negative control: the rule can fail.

    The same function the gate calls is pointed at a tree that grows a
    hand-written statement, and it has to report the module.  The
    statement is planted in ``backend/routes/plans.py`` -- the route the
    routing seed moved out of -- for the length of one scan, and the
    file is put back byte for byte afterwards: the tree this test
    leaves behind is the tree it found.
    """
    target = scan_module._REPO_ROOT / "backend" / "routes" / "plans.py"
    original = target.read_bytes()
    probe = (
        "\n\n"
        "#: The negative control of the authority write-path gate: a second\n"
        "#: door into the authority table, planted for one moment.\n"
        "_NEGATIVE_CONTROL_STATEMENT = (\n"
        "    \"UPDATE plan_routing SET current_phase = 'x' \"\n"
        "    \"WHERE plan_id = ?\"\n"
        ")\n"
    )

    with _tree_lock():
        try:
            target.write_bytes(original + probe.encode("utf-8"))
            scan = scan_production_tree()
        finally:
            target.write_bytes(original)

        offenders = production_offenders(scan)

    assert any(
        offender.startswith("backend/routes/plans.py")
        for offender in offenders
    ), (
        "a hand-written statement in a production route was not caught -- "
        f"the rule has no teeth. The scan found {scan!r}"
    )
    assert target.read_bytes() == original, (
        "the negative control did not put the production file back"
    )


def test_the_freeze_holds_exactly_what_it_names() -> None:
    """The freeze holds nothing, because there is no legacy writer left.

    The freeze is the rule's escape hatch: a production module that has
    not been migrated behind the authority's door may be named here, and
    the gate will hold it to the shape it has today rather than failing
    the whole tree.  Since the routing seed moved behind the door, the
    freeze has nothing left to hold -- and that is the point rather than
    an accident: "only the authority writes an authority row" has to be
    a literal fact, not a fact with a footnote.

    The mechanism itself is pinned here, because a mechanism that is
    never exercised rots: a module inside the freeze may keep the
    statements the freeze names, and a module that grows one statement
    too many, or turns its seed into an update, breaks it.
    """
    assert not LEGACY_PRODUCTION_WRITES, (
        "the freeze names a production writer again: "
        f"{sorted(LEGACY_PRODUCTION_WRITES)} -- a module that has not been "
        "migrated behind the authority's door may not be listed here"
    )

    rel = "backend/routes/somewhere_else.py"
    freeze = {rel: _FrozenWrite(writes=1, verbs=("INSERT",))}

    within = {rel: [(2875, ("INSERT",))]}
    assert not production_offenders(within, freeze), (
        "a module that keeps exactly the frozen statements is not an "
        "offender -- the freeze has to allow what it freezes"
    )

    too_many = {rel: [(2875, ("INSERT",)), (2900, ("INSERT",))]}
    assert production_offenders(too_many, freeze), (
        "a module that grows a second statement breaks the freeze"
    )

    wrong_verb = {rel: [(2875, ("UPDATE",))]}
    assert production_offenders(wrong_verb, freeze), (
        "a seed that turns into an update breaks the freeze -- creating a "
        "row and changing one are different things"
    )

    elsewhere = {"backend/routes/elsewhere.py": [(10, ("INSERT",))]}
    assert production_offenders(elsewhere, freeze), (
        "a module that is not in the frozen baseline may not write an "
        "authority row at all"
    )


def test_the_migrated_seed_module_is_a_module_of_this_tree() -> None:
    """The module the freeze used to name is still here -- and it writes nothing.

    The freeze held ``backend/routes/plans.py`` while it seeded the
    routing row with a statement of its own.  The seed now asks the
    authority for the row, so the freeze has no entry left.  Two things
    are pinned here, and they are different: the module is still a file
    of this tree (the migration moved the *statement*, it did not delete
    the route), and the module writes no authority row of its own any
    more (the migration really happened -- a file that had been deleted
    would pass the same assertion).
    """
    rel = "backend/routes/plans.py"
    path = scan_module._REPO_ROOT / rel

    assert path.is_file(), (
        f"{rel} is not a file of this tree -- the routing seed it used to "
        "hold has nowhere to live any more"
    )

    statements = _authority_write_statements(path.read_text(encoding="utf-8"))
    assert not statements, (
        f"{rel} still writes an authority row with a statement of its own "
        f"(line(s) {statements}) -- the seed has to ask the authority for "
        "the row instead of writing it"
    )

    assert rel not in LEGACY_PRODUCTION_WRITES, (
        f"{rel} is in the frozen baseline, but its statement is behind the "
        "authority's door now -- the freeze has to hold nothing"
    )


def test_only_the_routing_table_counts_as_a_write() -> None:
    """The rule covers the whole repository, not just ``backend/``.

    A script under ``tools/`` that opened the database and wrote a
    routing row would be a second door exactly as much as a module
    under ``backend/`` would be, so the scan's target is the table the
    statement names -- wherever the statement lives.
    """
    statement = "UPDATE plan_routing SET current_phase = 'x' WHERE plan_id = ?"

    assert _writes_an_authority_row(statement), (
        "the scan does not recognise the write it exists to forbid"
    )
    assert not _writes_an_authority_row(
        "UPDATE plan_tasks SET status = 'x' WHERE plan_id = ?"
    ), (
        "a write to another table must not be reported as a write to the "
        "authority table"
    )
    assert not _writes_an_authority_row(
        "SELECT current_phase FROM plan_routing WHERE plan_id = ?"
    ), (
        "a read of the authority table is not a write to it"
    )


# ---------------------------------------------------------------------------
# The import rules: the dependency direction is a structure, not a promise
# ---------------------------------------------------------------------------
#
# The one-writer rule is half of the structure.  The other half is the
# direction of the dependencies:
#
#   * the **child processes** (``verification_worker``,
#     ``executor_facts``) do not import the state database -- a child
#     that can reach the authority row can write it, and the whole
#     point of the authority is that the write goes through a door;
#   * the **authority** does not import the application it serves
#     (``routes.*``, ``agent``, ``provider_concurrency``) -- an
#     authority that could call back into the application would have a
#     cycle, and a cycle is a structure that cannot be reasoned about;
#   * the **status reader** (``plan_status``) does not import the
#     authority -- the reader reads the row; it does not get to decide
#     what the row means.
#
# A claim about imports is checked the same way a claim about writes
# is: by reading the AST of the real files, and by proving that the
# check fails when a real file grows a real import.

#: The modules that reach the state database.  A child process that
#: imports one of them can see the authority row -- which is the
#: coupling the architecture forbids.
_STATE_DB_MODULES: tuple[str, ...] = (
    "state_authority",
    "state_machine.db",
    "state_machine.repositories",
    "plan_status",
)

#: The modules the authority may not import: the application it serves
#: (the routes), the agent layer, and the provider's concurrency
#: bookkeeping.
_APPLICATION_MODULES: tuple[str, ...] = (
    "routes",
    "agent",
    "provider_concurrency",
)

#: The child processes: they run outside the backend, and they are not
#: allowed to know the state database exists.
_CHILD_MODULES: tuple[str, ...] = (
    "backend/verification_worker.py",
    "backend/executor_facts.py",
)

#: The status reader: it reads the row, it does not import the writer.
_STATUS_READER = "backend/plan_status.py"


def _imported_modules(text: str) -> set[str]:
    """Every module the source imports, at any level.

    ``import a.b`` contributes ``a.b``; ``from a.b import c``
    contributes ``a.b``.  A relative import (a dot in front) keeps its
    dots, so it can never be mistaken for an absolute module name.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        try:
            tree = ast.parse(text)
        except SyntaxError:
            return set()

    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            prefix = "." * (node.level or 0)
            modules.add(prefix + (node.module or ""))
    return modules


def _forbidden_match(module: str, forbidden: tuple[str, ...]) -> Optional[str]:
    """The forbidden name *module* falls under, or ``None``.

    A name matches when it *is* the forbidden module or when it is
    inside it (``routes.plans`` is inside ``routes``).  ``agent_tools``
    is not inside ``agent``: the boundary is the dot, so a longer name
    that merely starts with the same letters is a different module.
    """
    for name in forbidden:
        if module == name or module.startswith(name + "."):
            return name
    return None


def _import_violations(
    module_path: str,
    text: str,
    forbidden: tuple[str, ...],
) -> list[str]:
    """The forbidden imports in *text*, named for the report."""
    violations: list[str] = []
    for module in sorted(_imported_modules(text)):
        matched = _forbidden_match(module, forbidden)
        if matched is not None:
            violations.append(f"{module_path} imports {module}")
    return violations


def _read_module(rel: str) -> str:
    """The source of the repository module at *rel*."""
    return (scan_module._REPO_ROOT / rel).read_text(encoding="utf-8")


def test_the_child_processes_do_not_import_the_state_database() -> None:
    """A child process may not reach the state database.

    The children run outside the backend, with the executor's token in
    their environment.  A child that could import the state database
    could read the authority row -- and, through any module that writes
    it, write it too.  The one-writer rule is about the *shape* of the
    code, and a child that imports the door is a second door.
    """
    violations: list[str] = []
    for rel in _CHILD_MODULES:
        violations.extend(
            _import_violations(rel, _read_module(rel), _STATE_DB_MODULES)
        )

    assert not violations, (
        "a child process imports the state database:\n  "
        + "\n  ".join(violations)
        + "\nThe child runs outside the backend; it may not read or write "
        "the authority row."
    )


def test_the_authority_does_not_import_the_application() -> None:
    """The authority does not know the application it serves.

    ``routes.*`` is the application; ``agent`` is the layer that drives
    it; ``provider_concurrency`` is the bookkeeping of the provider
    calls it makes.  An authority that imported one of them would be
    able to call back into the layer above it, and the dependency would
    run both ways -- which is the structure the whole design is built
    to avoid.
    """
    violations = _import_violations(
        PRODUCTION_WRITER, _read_module(PRODUCTION_WRITER), _APPLICATION_MODULES
    )

    assert not violations, (
        "the authority imports the application:\n  "
        + "\n  ".join(violations)
        + "\nThe dependency has to run one way: the authority is under "
        "the routes, never above them."
    )


def test_the_status_reader_does_not_import_the_authority() -> None:
    """The status reader reads the row; it does not import its writer.

    ``plan_status`` renders what the row says.  If it imported the
    authority it could *ask* the authority instead of reading the row,
    and the rendering would stop being a reading -- it would become a
    second opinion about the row, which is what the one-writer rule
    exists to prevent.
    """
    violations = _import_violations(
        _STATUS_READER, _read_module(_STATUS_READER), ("state_authority",)
    )

    assert not violations, (
        "the status reader imports the authority:\n  "
        + "\n  ".join(violations)
        + "\nThe reader reads the row. It does not get to decide what the "
        "row means."
    )


def test_an_injected_import_is_caught() -> None:
    """The negative control: the import rule can fail.

    A line is added to a real production module for the length of one
    scan, and the scan has to report it.  The file is put back byte for
    byte afterwards -- the tree this test leaves behind is the tree it
    found.
    """
    target = scan_module._REPO_ROOT / "backend" / "plan_status.py"
    original = target.read_bytes()
    probe = (
        "\n\n"
        "#: The negative control of the import gate: the reader asking the\n"
        "#: writer what the row means, planted for one moment.\n"
        "import state_authority  # noqa: E402\n"
    )

    with _tree_lock():
        try:
            target.write_bytes(original + probe.encode("utf-8"))
            text = target.read_text(encoding="utf-8")
            violations = _import_violations(
                _STATUS_READER, text, ("state_authority",)
            )
        finally:
            target.write_bytes(original)

    assert violations, (
        "an injected import was not caught -- the rule has no teeth. The "
        f"scan found {violations!r}"
    )
    assert target.read_bytes() == original, (
        "the negative control did not put the production file back"
    )


# ---------------------------------------------------------------------------
# The rebuild's exemption is only safe while the rebuild keeps the values
# ---------------------------------------------------------------------------
#
# The schema module is exempt from the write rule because it owns the
# table's shape.  The price of that exemption is that the copy it makes
# has to carry the values across unchanged -- a rebuild that dropped a
# row's phase would be a silent data change, and the gate would be
# green while it happened.
#
# So the rule of the backfill is pinned here, next to the exemption it
# belongs to: a populated ``current_phase`` wins verbatim, an empty one
# is derived from ``stage``, and a row with neither becomes
# ``interview``.

#: The pre-v5 shape of the routing table: it still had a ``stage``
#: column, and the phase column was nullable.
_V4_ROUTING_DDL = """
CREATE TABLE plan_routing (
  plan_id TEXT PRIMARY KEY,
  stage TEXT NOT NULL,
  substage TEXT,
  version INTEGER NOT NULL DEFAULT 0,
  current_phase TEXT,
  completed_phases TEXT,
  review_rounds TEXT,
  flags TEXT,
  verification TEXT,
  last_updated TEXT,
  updated_at TEXT NOT NULL
)
"""

#: One row per branch of the backfill rule, and what the phase column
#: has to read back as.
_BACKFILL_ROWS: tuple[tuple[str, str, Optional[str], str], ...] = (
    # (plan_id, stage, current_phase, expected phase after the rebuild)
    ("kept-verbatim", "verification_running", "verification_running",
     "verification_running"),
    ("kept-against-stage", "tasks_ready", "verification_repairing",
     "verification_repairing"),
    ("derived-ready", "tasks_ready", None, "ready"),
    ("derived-queued", "tasks_queued", None, "queued"),
    ("derived-completed", "terminal_done", None, "completed"),
    ("derived-failed", "terminal_failed", None, "failed"),
    ("derived-verification", "verification_idle", None, "verification"),
    ("derived-vocabulary", "prd_review", None, "prd_review"),
    ("derived-empty-phase", "interview", "", "interview"),
    ("derived-empty-stage", "", None, "interview"),
)


def test_the_schema_rebuild_keeps_the_backfill_semantics(tmp_path) -> None:
    """The rebuild carries every phase across unchanged.

    The schema module may not write a row of the authority table, so
    the backfill happens inside the rebuild's ``SELECT``.  That is only
    allowed because the expression it evaluates is the documented rule:
    a populated ``current_phase`` is kept verbatim (even against a
    ``stage`` that disagrees), an empty one is derived from ``stage``,
    and a row with neither becomes ``interview``.
    """
    from state_machine.db.schema import migrate
    from tests.fixtures.authority_harness import seed_legacy_plan_routing

    db_path = tmp_path / "state.db"
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        conn.execute(_V4_ROUTING_DDL)
        conn.execute("CREATE TABLE schema_version (version INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO schema_version (version) VALUES (4)")
        # The rows are written through the harness: it owns the one
        # statement in the test tree that writes an authority row, and
        # the legacy seeder writes exactly the columns it is given --
        # which is what a pre-v5 row is.
        seed_legacy_plan_routing(
            conn,
            [
                {
                    "plan_id": plan_id,
                    "stage": stage,
                    "current_phase": current_phase,
                    "updated_at": "2026-11-13T00:00:00Z",
                }
                for plan_id, stage, current_phase, _expected in _BACKFILL_ROWS
            ],
        )

        migrate(conn)

        phases = dict(
            conn.execute("SELECT plan_id, current_phase FROM plan_routing")
        )
        columns = [row[1] for row in conn.execute("PRAGMA table_info(plan_routing)")]
    finally:
        conn.close()

    assert "stage" not in columns, (
        "the rebuild left the stage column behind -- the collapse did not "
        "happen at all"
    )
    for plan_id, _stage, _current, expected in _BACKFILL_ROWS:
        assert phases.get(plan_id) == expected, (
            f"the rebuild moved {plan_id!r} to {phases.get(plan_id)!r}, "
            f"expected {expected!r}. The backfill rule is: a populated "
            "current_phase is kept verbatim, an empty one is derived from "
            "stage, and a row with neither becomes 'interview'."
        )
