"""Mutation probes: the resolver and the dangling verdict have teeth.

Why this file exists
--------------------
A green suite says the implementation agrees with the assertions.  It
does not say the assertions would *notice* if the implementation
regressed -- and for the dependency-graph convergence change (2026-12-10)
that is the whole question.  The change moved the parent/child id
equivalence into one function, ``framework.task_graph.resolve``, and
put two surfaces onto it: the validator
(:func:`framework.task_graph.find_dangling_references`) and the replay
suite that puts a real product through the real pipeline.

Those two surfaces are why the rule is worth having, and the rule is
worth nothing if it can be deleted without anything going red.  So it
gets **mutation probes**, one per direction the test design names
(``test-design.md``, decision point 8):

* **M1** -- ``resolve`` always succeeds: it answers ``Resolved`` with
  every id in the plan, so nothing is ever missing.  The negative
  controls have to go red -- the truly-dangling cases of the truth
  table (``tests/test_task_graph_resolve.py``), the dangling suite
  (``tests/test_task_graph_dangling_prefix.py``), the negative family
  (``tests/integration/test_refiner_dependency_graph_negative.py``)
  and the replay (``tests/e2e/test_refiner_artifact_replay.py``).
* **M2** -- ``resolve`` reads the ids literally again: a dependency on
  a split parent names nothing that exists, so it is missing again.
  The parent-reference *positive* cases have to go red -- the truth
  table's expansion cases, the dangling suite's parent-reference case
  and the replay.
* **V1** -- ``find_dangling_references`` is changed back to the literal
  ``dep not in ids`` check it replaced.  The dangling suite
  (``tests/test_task_graph_dangling_prefix.py``) and the replay suite
  have to go red.

V1 is not one of the test design's four directions: it guards the
validator's own call site, which the resolver is supposed to replace,
and it is kept because a validator that keeps its own literal check
would pass every suite that only exercises the resolver.

The change left three more writes behind that a suite has to notice:

* **M3a** -- the refiner's fold is skipped, so the audit's
  serialization patch is never put back.  The assembly
  (``tests/integration/test_refiner_dependency_graph_assembly.py``)
  and the replay suite have to go red.
* **M3b** -- the split inheritance is skipped, so the children of a
  split task wait for nothing.  The inheritance suite
  (``tests/test_refiner_split_inheritance.py``) and the protected
  family (``tests/integration/test_refiner_dependency_graph_protected.py``)
  have to go red.
* **M4** -- the protected restore is a whole-dict overwrite again, so
  the dependency structure is rolled back with the content.  The
  protected suite (``tests/test_refiner_protected_tasks.py``) and the
  protected family have to go red.

How a probe runs
----------------
A probe never touches the tree it was launched from.  It:

1. copies the repository into its own ``tmp_path``, leaving ``.venv``
   and the other heavy parts behind -- a copy that followed the
   virtualenv would move hundreds of megabytes, and the interpreter's
   site-packages with them;
2. runs the target suites **on that copy, unmutated**, and requires
   the run to be green -- exit code exactly ``0``.  This is the
   control run, and it is what tells the two failures apart: without
   it "the case did not go red" and "the probe's environment is
   broken" look the same, because both leave the suite green.
   pytest's ``4`` (a usage error) and ``5`` (an empty collection) are
   not green either -- they mean the tests never ran;
3. rewrites **one function** in the copy, located with :mod:`ast` so
   the probe knows which function it is mutating.  A mutation that
   changes nothing is a failure and not a no-op: a probe that silently
   did nothing would read as a table without weight;
4. runs the target suites in a subprocess whose ``cwd`` is the copy's
   ``backend/`` and whose ``PYTHONPATH`` carries the copy, so the
   mutated module is the module under test;
5. requires the run to have gone red **in the named cases** -- not
   merely to have exited non-zero.  A run that failed to collect, or
   that died for some other reason, is not a red.

The module under review is digested before and after the probe, so a
probe that left a mutant behind fails its own test.

M3 and M4 -- the folding, the inheritance and the protected repair --
append to this file; the copy-and-run machinery below is what they
reuse.
"""

from __future__ import annotations

import ast
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

import pytest

#: ``backend/`` -- the directory the probes' copies carry, and the
#: directory the tree under review lives in.
BACKEND_DIR = Path(__file__).resolve().parents[2]

#: The repository root -- one level above ``backend/``.
REPO_ROOT = BACKEND_DIR.parent

#: The module both probes mutate, relative to ``backend/``.
TASK_GRAPH = "framework/task_graph.py"

#: The names that are never copied into a probe's scratch tree.
#: ``.venv`` is the big one -- it is hundreds of megabytes -- and
#: ``.git`` is the one that would let the copy answer questions about
#: the tree it was copied from.
COPY_EXCLUDES = frozenset(
    {".git", ".pytest_cache", ".venv", "__pycache__", "node_modules"}
)

#: How long a probe waits for the mutated suite before it gives up.
#: The budget is finite on purpose: a run with no ceiling is a run that
#: can hang the whole probe.
PROBE_TIMEOUT = 600.0

#: pytest's exit codes for "the tests never ran" -- a usage error and
#: an empty collection.  Neither is a red: a run that never collected
#: the tests says nothing about the assertions.
NO_TESTS_RAN = frozenset({4, 5})


# ---------------------------------------------------------------------------
# M1 -- the resolver always succeeds
# ---------------------------------------------------------------------------

#: The function M1 mutates.
M1_FUNCTION = "resolve"

#: The line M1 replaces: the resolver's snapshot of the plan's ids.
M1_ANCHOR = "    ids = frozenset(task_ids)\n"

#: What replaces it.  The resolver now resolves *everything*: every
#: dependency points at every id in the plan, and nothing can ever be
#: missing.  This is the direction the negative controls exist for --
#: the assertions that say "this id names nothing at all" have to
#: notice when the resolver stops being able to say so.
M1_REPLACEMENT = (
    "    ids = frozenset(task_ids)\n"
    '    return Resolved(existing_ids=frozenset(ids), outcome="ok", reason="")'
    "  # M1 mutant: the resolver always succeeds\n"
)

#: The suites M1 has to turn red: the resolver's truth table, the
#: dangling suite, the negative family and the replay of the real
#: product.  Each of the four has to carry a failure -- a mutation
#: that only silences one suite leaves the other three as the only
#: witness.
M1_TARGETS = (
    "tests/test_task_graph_resolve.py",
    "tests/test_task_graph_dangling_prefix.py",
    "tests/integration/test_refiner_dependency_graph_negative.py",
    "tests/e2e/test_refiner_artifact_replay.py",
)

#: The cases M1 has to turn red -- the truly-dangling ones, spread over
#: the four suites.  These are the negative controls: each of them
#: says "this dependency names nothing at all", and a resolver that
#: answers "resolved" for everything takes that away.
#:
#: The cycle-detection cases are deliberately not in this list: the
#: test design says so (``test-design.md`` line 335) and the reason
#: holds here -- the mutant changes the shape of the resolved edge
#: set, so the cycle is still rejected but not necessarily along the
#: same path.  The probe asks for the negative controls to go red, not
#: for the cycle cases to stay green.
M1_CASES = (
    "test_r4_missing_leaf_is_dangling",
    "test_r8_absent_id_without_children_is_dangling",
    "test_r6_superseded_without_children_is_ok_empty",
    "test_truly_missing_is_still_reported",
    "test_i4_removed_leaf_still_dangles",
    "test_i5_removed_parent_with_children_is_accepted",
    "test_e2_removed_id_without_children_is_rejected",
)


# ---------------------------------------------------------------------------
# M2 -- the resolver reads the ids literally again
# ---------------------------------------------------------------------------

#: The function M2 mutates -- the same resolver M1 mutates, in the
#: other direction.
M2_FUNCTION = "resolve"

#: The line M2 replaces: the resolver's expansion of a dependency id
#: to the breakdown children it was split into.
M2_ANCHOR = "    children = _breakdown_children(dep_id, ids)\n"

#: What replaces it.  With no expansion, a dependency on a split parent
#: names nothing that exists -- which is exactly the pre-2026-12-10
#: behaviour, and exactly the incident: task ``15`` was split into
#: ``15-1..15-4`` and eleven downstream rows still named the parent.
M2_REPLACEMENT = "    children = []  # M2 mutant: the ids are read literally\n"

#: The suites M2 has to turn red: the resolver's truth table, the
#: dangling suite and the replay of the real product.
M2_TARGETS = (
    "tests/test_task_graph_resolve.py",
    "tests/test_task_graph_dangling_prefix.py",
    "tests/e2e/test_refiner_artifact_replay.py",
)

#: The cases M2 has to turn red -- the parent-reference *positive*
#: cases: the ones that say "this dependency does name something".
M2_CASES = (
    "test_r2_missing_parent_expands_to_children",
    "test_r3_four_children_all_expand",
    "test_parent_ref_resolves_to_children",
    "test_e1_replay_accepts_all_49",
)

# A known deviation from the test design, written down here instead of
# being dropped quietly.  ``test-design.md`` line 336 puts ``I8``
# (``test_i8_protected_content_kept_depends_on_not_reverted``) in M2's
# expected-red set.  ``I8`` does not react to this mutation: the
# vendored replay fixture runs no output validator -- its harness says
# so at ``tests/fixtures/refiner_15/harness.py`` ("No output
# validator") -- so the replayed round goes through the refiner and the
# structure restore and never through ``resolve()``.  Measured on the
# tree under review: under this mutation ``I8`` stays green while the
# protected family's own dependency case (``I7``) goes red.  The
# expected-red list is therefore the reachable set, and the deviation is
# a fact about the fixture rather than a relaxation of the probe.


# ---------------------------------------------------------------------------
# V1 -- the validator's own literal check
# ---------------------------------------------------------------------------

#: The function V1 mutates.
V1_FUNCTION = "find_dangling_references"

#: The line V1 replaces: the validator's verdict, taken from the
#: resolver.
V1_ANCHOR = "            if isinstance(resolve(dep, ids, superseded), Dangling):\n"

#: What replaces it: the literal membership test the validator used
#: before the resolver existed.  A split parent is not a row any more,
#: so the literal test calls every one of the eleven stale references
#: missing.
V1_REPLACEMENT = "            if dep not in ids:  # V1 mutant: the literal check\n"

#: The suites V1 has to turn red: the dangling suite and the replay.
V1_TARGETS = (
    "tests/test_task_graph_dangling_prefix.py",
    "tests/e2e/test_refiner_artifact_replay.py",
)

#: The cases V1 has to turn red -- one per suite.
V1_CASES = (
    "test_parent_ref_resolves_to_children",
    "test_e1_replay_accepts_all_49",
)


# ---------------------------------------------------------------------------
# The copy
# ---------------------------------------------------------------------------


def _ignore_entry(directory: str, names: List[str]) -> List[str]:
    """The names under *directory* that the copy leaves behind.

    Args:
        directory: The directory :func:`shutil.copytree` is reading.
        names: The names it found there.

    Returns:
        The names to skip.
    """
    ignored = [name for name in names if name in COPY_EXCLUDES]
    ignored.extend(name for name in names if name.endswith(".pyc"))
    return ignored


def _copy_tree(destination: Path) -> Path:
    """Copy the repository into *destination* and return it.

    The copy is what the mutation is written to.  ``symlinks=True``
    keeps the relative symlinks in ``backend/tests/`` pointing at their
    neighbours inside the copy, and ``.venv`` is left behind -- a copy
    that followed the virtualenv would move hundreds of megabytes, and
    the interpreter's site-packages with them.
    """
    shutil.copytree(
        REPO_ROOT,
        destination,
        symlinks=True,
        ignore=_ignore_entry,
    )
    return destination


# ---------------------------------------------------------------------------
# The mutation
# ---------------------------------------------------------------------------


def _function_region(
    source: str,
    function_name: str,
    module_path: str = TASK_GRAPH,
) -> Tuple[int, int]:
    """The character offsets of *function_name*'s body in *source*.

    The function is located with :mod:`ast` and not with a line number
    and not with a text search: the probe has to know *which* function
    the mutation lands in, and a line number goes stale the moment the
    module is edited.

    Args:
        source: The module's text.
        function_name: The function to locate.
        module_path: The module's path relative to ``backend/``, named
            in the failure so that a probe aimed at the wrong file says
            which file it meant.

    Returns:
        The ``(start, end)`` offsets of the function's source.
    """
    tree = ast.parse(source)
    matches = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == function_name
    ]
    if len(matches) != 1:
        pytest.fail(
            f"the mutation target {function_name}() was found {len(matches)} "
            f"times in {module_path}; the probe has to know exactly which "
            f"function it is mutating"
        )
    node = matches[0]
    lines = source.splitlines(keepends=True)
    start = sum(len(line) for line in lines[: node.lineno - 1])
    end = start + sum(len(line) for line in lines[node.lineno - 1 : node.end_lineno])
    return start, end


def _mutate(
    source: str,
    function_name: str,
    anchor: str,
    replacement: str,
    module_path: str = TASK_GRAPH,
) -> str:
    """Replace *anchor* with *replacement* inside *function_name*'s body.

    The anchor has to occur exactly once inside the function's body.  A
    miss is a failure and not a no-op: a mutation that silently
    changed nothing would leave the suite green, and the probe would
    read as a table without weight.

    Args:
        source: The module's text.
        function_name: The function to mutate.
        anchor: The text the mutation replaces.
        replacement: The text that replaces it.
        module_path: The module's path relative to ``backend/``, named
            in the failure so that a probe aimed at the wrong file says
            which file it meant.

    Returns:
        The mutated text.
    """
    start, end = _function_region(source, function_name, module_path)
    region = source[start:end]
    occurrences = region.count(anchor)
    if occurrences != 1:
        pytest.fail(
            f"the mutation anchor {anchor.strip()!r} occurs {occurrences} "
            f"times inside {function_name}() in {module_path}; it has to "
            f"occur exactly once for the mutation to mean what it says"
        )
    return source[:start] + region.replace(anchor, replacement, 1) + source[end:]


# ---------------------------------------------------------------------------
# The subprocess
# ---------------------------------------------------------------------------


def _child_environment(copy_root: Path) -> Dict[str, str]:
    """The environment the probe's subprocess runs in.

    Two things are set deliberately:

    * ``PYTHONPATH`` carries the copy's ``backend`` and the copy's
      root, so ``import framework`` and ``import backend`` both
      resolve to the copy and not to the tree the probe was launched
      from;
    * the parent's ``PDT_*`` scratch roots are dropped, so the child
      installs a hermetic environment of its own instead of sharing
      the parent's state database and fake ``$HOME``.

    The ``PYTEST_XDIST_*`` variables go with them: the child is not an
    xdist worker, and a child that believed it was would scope its
    scratch roots under the parent's worker directory.

    Args:
        copy_root: The root of the copy.

    Returns:
        The environment the subprocess runs in.
    """
    backend = copy_root / "backend"
    environment = dict(os.environ)
    real_home = environment.pop("PDT_TEST_REAL_HOME", None)
    for name in list(environment):
        if name.startswith("PDT_") or name.startswith("PYTEST_XDIST"):
            del environment[name]
    for name in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS"):
        environment.pop(name, None)
    if real_home:
        environment["HOME"] = real_home
    environment["PYTHONPATH"] = os.pathsep.join([str(backend), str(copy_root)])
    return environment


@dataclass(frozen=True)
class ProbeRun:
    """What the probe's subprocess reported.

    Attributes:
        returncode: pytest's exit code.
        output: Everything the run wrote, on both streams.
        timed_out: The run was killed before it finished.
    """

    returncode: int
    output: str
    timed_out: bool = False


def _run_suite(copy_root: Path, targets: Sequence[str]) -> ProbeRun:
    """Run *targets* inside the copy, with the copy on the import path.

    Args:
        copy_root: The root of the copy.
        targets: The test files to run, relative to the copy's
            ``backend/``.

    Returns:
        What the run reported.
    """
    backend = copy_root / "backend"
    environment = _child_environment(copy_root)
    command = [sys.executable, "-m", "pytest", *targets, "-q", "--tb=short"]
    with tempfile.TemporaryDirectory(prefix="mutation-probe-pycache-") as cache:
        # The bytecode cache points at a throw-away directory: a
        # compiled file records its source's mtime in whole seconds, so
        # a same-size mutation made in the same second as the last
        # compile would be masked by the stale cache -- and the mutant
        # would silently not be the thing that ran.
        environment["PYTHONPYCACHEPREFIX"] = cache
        try:
            completed = subprocess.run(
                command,
                cwd=str(backend),
                env=environment,
                capture_output=True,
                text=True,
                timeout=PROBE_TIMEOUT,
            )
        except subprocess.TimeoutExpired as exc:
            return ProbeRun(
                returncode=-1,
                output=_as_text(exc.stdout) + _as_text(exc.stderr),
                timed_out=True,
            )
    return ProbeRun(
        returncode=completed.returncode,
        output=(completed.stdout or "") + (completed.stderr or ""),
    )


def _as_text(value: object) -> str:
    """Whatever the subprocess gave us, as text.

    A timed-out run's output arrives as bytes on some platforms and as
    text on others; the probe wants one shape.
    """
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _imported_module_path(
    copy_root: Path,
    module_name: str = "framework.task_graph",
) -> Path:
    """Where the child's interpreter resolves *module_name* to.

    The probe has to know that the child ran against the *copy*.  If it
    did not, the mutation would not have been the thing under test, and
    the suite would have stayed green for a reason that has nothing to
    do with the assertions.

    Args:
        copy_root: The root of the copy.
        module_name: The module the probe mutated, as an import name.

    Returns:
        The path the child imported the module from.
    """
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            f"import {module_name} as m; print(m.__file__)",
        ],
        cwd=str(copy_root / "backend"),
        env=_child_environment(copy_root),
        capture_output=True,
        text=True,
        timeout=PROBE_TIMEOUT,
    )
    if completed.returncode != 0:
        pytest.fail(
            f"the probe's interpreter could not import {module_name} "
            f"from the copy:\n{completed.stdout}\n{completed.stderr}"
        )
    return Path(completed.stdout.strip()).resolve()


# ---------------------------------------------------------------------------
# The verdict
# ---------------------------------------------------------------------------


def _failed_lines(output: str) -> List[str]:
    """The lines pytest's summary reported as failures.

    Only the summary's own lines count.  The rest of the output names
    failing tests too -- in the traceback, in the progress line -- and
    a probe that matched on those would match on the *name* of a test
    rather than on the report that it failed.

    Args:
        output: The run's output.

    Returns:
        The summary lines that report a failure.
    """
    return [
        line
        for line in output.splitlines()
        if line.startswith("FAILED ") or line.startswith("ERROR ")
    ]


def _assert_control_green(
    run: ProbeRun,
    targets: Sequence[str],
) -> None:
    """The unmutated control run has to be green -- and only green.

    The control run is the probe's own baseline: the same suites, in
    the same copy, *before* the mutation is written.  Without it the
    probe cannot tell two failures apart -- "the case did not go red"
    and "the probe's environment is broken" both read as a suite that
    stayed green, so a broken probe passes as a probe with teeth.

    The exit code has to be exactly ``0``.  pytest's ``4`` (a usage
    error) and ``5`` (an empty collection) are not green either: they
    mean the tests never ran, and a run that never ran says nothing
    about the assertions.

    Args:
        run: What the unmutated subprocess reported.
        targets: The test files the control run was supposed to run.
    """
    assert not run.timed_out, (
        f"the unmutated control run over {list(targets)} did not finish "
        f"within {PROBE_TIMEOUT} seconds; a run that never answered says "
        "nothing about the assertions"
    )
    assert run.returncode == 0, (
        f"the unmutated control run over {list(targets)} exited "
        f"{run.returncode}, not 0.  The probe cannot tell 'the case did "
        "not go red' from 'the probe environment is broken' unless the "
        "unmutated run is green to begin with.\n"
        f"{run.output}"
    )


def _assert_went_red(
    run: ProbeRun,
    cases: Sequence[str],
    paths: Sequence[str],
) -> None:
    """The mutated suite has to have failed, in the named cases.

    Args:
        run: What the subprocess reported.
        cases: The case names that have to be among the failures.
        paths: The test files that have to carry a failure.
    """
    assert not run.timed_out, (
        f"the mutated suite did not finish within {PROBE_TIMEOUT} seconds; "
        "a run that never answered says nothing about the assertions"
    )
    assert run.returncode != 0, (
        "the mutated suite exited 0 -- the mutation did not make anything "
        "red, so the assertions it was aimed at do not carry weight.\n"
        f"{run.output}"
    )
    assert run.returncode not in NO_TESTS_RAN, (
        f"pytest exited {run.returncode}, which means the tests never ran "
        "(a usage error or an empty collection); that is not a red.\n"
        f"{run.output}"
    )
    failed = _failed_lines(run.output)
    assert failed, (
        "the mutated suite exited non-zero but reported no failing test; "
        "the run failed for some other reason.\n"
        f"{run.output}"
    )
    for case in cases:
        assert any(case in line for line in failed), (
            f"the mutation did not turn {case} red; the failing tests were: "
            f"{failed}"
        )
    for path in paths:
        assert any(path in line for line in failed), (
            f"no test in {path} went red; the failing tests were: {failed}"
        )


def _digest(path: Path) -> str:
    """The digest of the file's bytes."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---------------------------------------------------------------------------
# The probes
# ---------------------------------------------------------------------------


def test_m1_always_resolving_turns_the_negative_controls_red(tmp_path):
    """M1: a resolver that always succeeds makes the negative controls red.

    The resolver is changed so that it answers ``Resolved`` with every
    id in the plan, whatever the dependency names: nothing can ever be
    missing any more.  This is the direction the negative controls
    exist for -- the cases that say "this id names nothing at all" have
    to notice when the resolver stops being able to say so.

    Four suites have to notice, and each of them has to carry a
    failure: the resolver's truth table, the dangling suite, the
    negative family and the replay of the real product.  One green
    suite among them would be enough to carry the probe, so all four
    are asked for.

    The control run comes first: the same four suites, in the same
    copy, before the mutation.  Without it the probe could not tell
    "the case did not go red" from "the probe's environment is broken".

    The tree under review is digested before and after, so a probe that
    left its mutant behind fails here rather than in the next run.
    """
    production = BACKEND_DIR / TASK_GRAPH
    before = _digest(production)

    copy_root = _copy_tree(tmp_path / "repo")

    control = _run_suite(copy_root, M1_TARGETS)
    _assert_control_green(control, M1_TARGETS)

    module = copy_root / "backend" / TASK_GRAPH
    source = module.read_text(encoding="utf-8")
    module.write_text(
        _mutate(source, M1_FUNCTION, M1_ANCHOR, M1_REPLACEMENT),
        encoding="utf-8",
    )

    origin = _imported_module_path(copy_root)
    assert origin.is_relative_to((copy_root / "backend").resolve()), (
        f"the probe's subprocess imported framework.task_graph from "
        f"{origin} instead of from the copy at {copy_root}; the mutation "
        "would not have been the thing under test"
    )

    run = _run_suite(copy_root, M1_TARGETS)
    _assert_went_red(run, M1_CASES, M1_TARGETS)

    assert _digest(production) == before, (
        "the probe changed the module in the tree it was launched from; a "
        "probe that leaves a mutant behind has changed the thing it was "
        "measuring"
    )


def test_m2_literal_resolve_turns_the_parent_ref_cases_red(tmp_path):
    """M2: a literal resolver makes the parent-reference cases red.

    The resolver is changed back to reading dependency ids literally:
    a dependency on a split parent names nothing that exists, so it is
    missing again.  This is the other direction of the same function
    -- M1 makes the resolver too generous, M2 makes it too strict --
    and the cases that have to notice are the *positive* ones: the
    ones that say "this dependency does name something".

    Three suites have to notice: the resolver's truth table, the
    dangling suite and the replay of the real product.

    The control run comes first: the same three suites, in the same
    copy, before the mutation.  Without it the probe could not tell
    "the case did not go red" from "the probe's environment is broken".

    The tree under review is digested before and after, so a probe that
    left its mutant behind fails here rather than in the next run.
    """
    production = BACKEND_DIR / TASK_GRAPH
    before = _digest(production)

    copy_root = _copy_tree(tmp_path / "repo")

    control = _run_suite(copy_root, M2_TARGETS)
    _assert_control_green(control, M2_TARGETS)

    module = copy_root / "backend" / TASK_GRAPH
    source = module.read_text(encoding="utf-8")
    module.write_text(
        _mutate(source, M2_FUNCTION, M2_ANCHOR, M2_REPLACEMENT),
        encoding="utf-8",
    )

    origin = _imported_module_path(copy_root)
    assert origin.is_relative_to((copy_root / "backend").resolve()), (
        f"the probe's subprocess imported framework.task_graph from "
        f"{origin} instead of from the copy at {copy_root}; the mutation "
        "would not have been the thing under test"
    )

    run = _run_suite(copy_root, M2_TARGETS)
    _assert_went_red(run, M2_CASES, M2_TARGETS)

    assert _digest(production) == before, (
        "the probe changed the module in the tree it was launched from; a "
        "probe that leaves a mutant behind has changed the thing it was "
        "measuring"
    )


def test_v1_literal_dangling_check_turns_the_dangling_suite_red(tmp_path):
    """V1: the validator's literal check makes the dangling suite and the replay red.

    The validator is changed back to the ``dep not in ids`` test it
    replaced: a split parent is not a row any more, so the eleven stale
    references are called missing again.  The dangling suite and the
    replay have to notice -- the first states the rule, the second is
    the accident it was written for.

    This is the validator's own call site, not the resolver's: the
    resolver may be perfect and the validator may still be reading the
    ids literally behind its back.

    The control run comes first: the same two suites, in the same copy,
    before the mutation.  Without it the probe could not tell "the case
    did not go red" from "the probe's environment is broken".

    The tree under review is digested before and after, so a probe that
    left its mutant behind fails here rather than in the next run.
    """
    production = BACKEND_DIR / TASK_GRAPH
    before = _digest(production)

    copy_root = _copy_tree(tmp_path / "repo")

    control = _run_suite(copy_root, V1_TARGETS)
    _assert_control_green(control, V1_TARGETS)

    module = copy_root / "backend" / TASK_GRAPH
    source = module.read_text(encoding="utf-8")
    module.write_text(
        _mutate(source, V1_FUNCTION, V1_ANCHOR, V1_REPLACEMENT),
        encoding="utf-8",
    )

    origin = _imported_module_path(copy_root)
    assert origin.is_relative_to((copy_root / "backend").resolve()), (
        f"the probe's subprocess imported framework.task_graph from "
        f"{origin} instead of from the copy at {copy_root}; the mutation "
        "would not have been the thing under test"
    )

    run = _run_suite(copy_root, V1_TARGETS)
    _assert_went_red(run, V1_CASES, V1_TARGETS)

    assert _digest(production) == before, (
        "the probe changed the module in the tree it was launched from; a "
        "probe that leaves a mutant behind has changed the thing it was "
        "measuring"
    )


# ---------------------------------------------------------------------------
# M3 -- the fold and the inheritance
# ---------------------------------------------------------------------------

#: The module M3 mutates, relative to ``backend/``: the refiner, which
#: owns the two writes to the dependency graph that this convergence
#: change left it.
REFINER = "refiner.py"


# ---------------------------------------------------------------------------
# M3a -- the fold is skipped
# ---------------------------------------------------------------------------

#: The function M3a mutates: the fold that puts the audit's
#: serialization patch back onto the rows this round returned.
M3A_FUNCTION = "_fold_serialization"

#: The line M3a replaces: the audit's serialized patch, read at the
#: top of the fold.
M3A_ANCHOR = '        serialized = necessity.get("serialized") or {}\n'

#: What replaces it.  The rows come back as they went in: the
#: collision the audit found is not serialized, and a collision that
#: is not serialized is a collision that runs -- two tasks writing the
#: same bytes at the same time.
M3A_REPLACEMENT = "        return tasks  # M3a mutant: the fold is skipped\n"

#: The suites M3a has to turn red: the assembly, which puts the
#: audit's edge in front of the validator, and the replay of the real
#: product.
M3A_TARGETS = (
    "tests/integration/test_refiner_dependency_graph_assembly.py",
    "tests/e2e/test_refiner_artifact_replay.py",
)

#: The cases M3a has to turn red -- one per suite, so neither suite can
#: stay green while the other one carries the failure.
M3A_CASES = (
    "test_i3_validate_sees_the_returned_list",
    "test_e6_recorded_serialized_patch_is_folded_once",
)


# ---------------------------------------------------------------------------
# M3b -- the split inheritance is skipped
# ---------------------------------------------------------------------------

#: The function M3b mutates: the inheritance that gives every split
#: child the dependencies of the task it was split out of.
M3B_FUNCTION = "_inherit_split_dependencies"

#: The line M3b replaces: the walk over the split families.
M3B_ANCHOR = (
    "        for parent, child in TaskRefiner._split_children(old_tasks, new_tasks):\n"
)

#: What replaces it.  The walk is given nothing to walk, so the
#: function does nothing -- the same no-op as ``pass``.  The children
#: then wait for nothing, and the row that was waiting for the parent
#: waits for a child that waits for nothing.
M3B_REPLACEMENT = (
    "        for parent, child in ():  "
    "# M3b mutant: the inheritance is skipped\n"
)

#: The suites M3b has to turn red: the unit suite that states the
#: inheritance, and the protected family, whose children carry the
#: dependencies of the task they were split out of.
M3B_TARGETS = (
    "tests/test_refiner_split_inheritance.py",
    "tests/integration/test_refiner_dependency_graph_protected.py",
)

#: The cases M3b has to turn red -- one per suite.
M3B_CASES = (
    "test_children_inherit_parent_deps",
    "test_i8_protected_content_kept_depends_on_not_reverted",
)


# ---------------------------------------------------------------------------
# M4 -- the protected repair is a whole-dict overwrite again
# ---------------------------------------------------------------------------

#: The module M4 mutates, relative to ``backend/``: the structure
#: planner that decides which row the plan ends up with.
REFINER_STRUCTURE = "refiner_structure.py"

#: The function M4 mutates: the structure planner that decides which
#: row the plan ends up with.
M4_FUNCTION = "plan_refiner_structure"

#: The line M4 replaces: the protected row's restore -- the field-level
#: merge that keeps the content and leaves the dependency alone.
M4_ANCHOR = "        effective_by_id[tid] = _restore_protected(original, replacement)\n"

#: What replaces it: the pre-refinement dict, whole.  This is the line
#: the 2026-10-14 and 2026-10-29 incidents ran on -- the content is
#: frozen, which is what the protection is for, and ``depends_on`` is
#: frozen with it, so the downstream row waits for the parent that was
#: removed.
M4_REPLACEMENT = (
    "        effective_by_id[tid] = original  "
    "# M4 mutant: the whole-dict overwrite\n"
)

#: The suites M4 has to turn red: the unit suite that states the
#: restore's boundary, and the protected family that runs the real
#: round.
M4_TARGETS = (
    "tests/test_refiner_protected_tasks.py",
    "tests/integration/test_refiner_dependency_graph_protected.py",
)

#: The cases M4 has to turn red -- one per suite.  The first two are
#: the two halves of the restore's boundary: the dependency is not
#: rolled back (``S2``), and the restore is a field-level overlay
#: rather than a whole-dict replacement (``S3``).  A whole-dict
#: overwrite breaks both, so both have to go red.
M4_CASES = (
    "test_protected_restore_keeps_new_depends_on",
    "test_protected_restore_keeps_unknown_new_keys",
    "test_i8_protected_content_kept_depends_on_not_reverted",
)


# ---------------------------------------------------------------------------
# The probes
# ---------------------------------------------------------------------------


def test_m3_skipping_the_fold_makes_the_replay_tests_red(tmp_path):
    """M3a: a fold that is skipped makes the assembly and the replay red.

    The fold is the refiner's one write of the audit's serialization
    patch: the collision the audit found is put back onto the rows
    this round returned, once.  Without the fold the rows come back as
    the model wrote them, and the model knows nothing about the
    collision.

    Two suites have to notice.  The assembly puts the audit's edge in
    front of the validator and asserts the validator saw the list that
    was returned -- a fold that does not fold leaves the edge out of
    that snapshot.  The replay of the real product is the incident
    itself: a collision that is not serialized is a collision that
    runs.

    The control run comes first: the same two suites, in the same copy,
    before the mutation.  Without it the probe could not tell "the case
    did not go red" from "the probe's environment is broken".

    The tree under review is digested before and after, so a probe that
    left its mutant behind fails here rather than in the next run.
    """
    production = BACKEND_DIR / REFINER
    before = _digest(production)

    copy_root = _copy_tree(tmp_path / "repo")

    control = _run_suite(copy_root, M3A_TARGETS)
    _assert_control_green(control, M3A_TARGETS)

    module = copy_root / "backend" / REFINER
    source = module.read_text(encoding="utf-8")
    module.write_text(
        _mutate(
            source,
            M3A_FUNCTION,
            M3A_ANCHOR,
            M3A_REPLACEMENT,
            module_path=REFINER,
        ),
        encoding="utf-8",
    )

    origin = _imported_module_path(copy_root, "refiner")
    assert origin.is_relative_to((copy_root / "backend").resolve()), (
        f"the probe's subprocess imported refiner from {origin} instead of "
        f"from the copy at {copy_root}; the mutation would not have been "
        "the thing under test"
    )

    run = _run_suite(copy_root, M3A_TARGETS)
    _assert_went_red(run, M3A_CASES, M3A_TARGETS)

    assert _digest(production) == before, (
        "the probe changed the module in the tree it was launched from; a "
        "probe that leaves a mutant behind has changed the thing it was "
        "measuring"
    )


def test_m3_skipping_split_inheritance_makes_them_red(tmp_path):
    """M3b: an inheritance that is skipped makes the unit suite and the family red.

    A task that was split into children does the parent's work, so the
    children wait for what the parent waited for.  Without the
    inheritance the children wait for nothing, and the plan that was
    meant to be ordered behind the parent is not ordered behind
    anything.

    Two suites have to notice.  The unit suite states the inheritance
    as it is -- the parent's dependencies in front of the child's own,
    without duplicates.  The protected family runs the real round over
    a repair task that was split, and asserts that the children carry
    the upstream task the parent was waiting for.

    The control run comes first: the same two suites, in the same copy,
    before the mutation.  Without it the probe could not tell "the case
    did not go red" from "the probe's environment is broken".

    The tree under review is digested before and after, so a probe that
    left its mutant behind fails here rather than in the next run.
    """
    production = BACKEND_DIR / REFINER
    before = _digest(production)

    copy_root = _copy_tree(tmp_path / "repo")

    control = _run_suite(copy_root, M3B_TARGETS)
    _assert_control_green(control, M3B_TARGETS)

    module = copy_root / "backend" / REFINER
    source = module.read_text(encoding="utf-8")
    module.write_text(
        _mutate(
            source,
            M3B_FUNCTION,
            M3B_ANCHOR,
            M3B_REPLACEMENT,
            module_path=REFINER,
        ),
        encoding="utf-8",
    )

    origin = _imported_module_path(copy_root, "refiner")
    assert origin.is_relative_to((copy_root / "backend").resolve()), (
        f"the probe's subprocess imported refiner from {origin} instead of "
        f"from the copy at {copy_root}; the mutation would not have been "
        "the thing under test"
    )

    run = _run_suite(copy_root, M3B_TARGETS)
    _assert_went_red(run, M3B_CASES, M3B_TARGETS)

    assert _digest(production) == before, (
        "the probe changed the module in the tree it was launched from; a "
        "probe that leaves a mutant behind has changed the thing it was "
        "measuring"
    )


def test_m4_reverting_depends_on_in_the_protected_repair_makes_them_red(tmp_path):
    """M4: a whole-dict overwrite makes the unit suite and the family red.

    The protection on a repair task freezes the *content* the repair
    round decided.  It must not freeze the dependency structure: the
    refiner pointed the downstream row at the children its parent was
    split into, and a whole-dict overwrite put the removed parent id
    back.  The plan then waited for a task that was not there any more
    -- 2026-10-14, seven refusals; 2026-10-29.

    The mutation is the line the incidents ran on: the pre-refinement
    dict written over the refiner's entry.

    Two suites have to notice.  The unit suite states the restore's
    boundary -- the content is restored field by field and the
    dependency is the refiner's to keep.  The protected family runs the
    real round and asserts that the dependency the refiner wrote
    survived the protection.

    The control run comes first: the same two suites, in the same copy,
    before the mutation.  Without it the probe could not tell "the case
    did not go red" from "the probe's environment is broken".

    The tree under review is digested before and after, so a probe that
    left its mutant behind fails here rather than in the next run.
    """
    production = BACKEND_DIR / REFINER_STRUCTURE
    before = _digest(production)

    copy_root = _copy_tree(tmp_path / "repo")

    control = _run_suite(copy_root, M4_TARGETS)
    _assert_control_green(control, M4_TARGETS)

    module = copy_root / "backend" / REFINER_STRUCTURE
    source = module.read_text(encoding="utf-8")
    module.write_text(
        _mutate(
            source,
            M4_FUNCTION,
            M4_ANCHOR,
            M4_REPLACEMENT,
            module_path=REFINER_STRUCTURE,
        ),
        encoding="utf-8",
    )

    origin = _imported_module_path(copy_root, "refiner_structure")
    assert origin.is_relative_to((copy_root / "backend").resolve()), (
        f"the probe's subprocess imported refiner_structure from {origin} "
        f"instead of from the copy at {copy_root}; the mutation would not "
        "have been the thing under test"
    )

    run = _run_suite(copy_root, M4_TARGETS)
    _assert_went_red(run, M4_CASES, M4_TARGETS)

    assert _digest(production) == before, (
        "the probe changed the module in the tree it was launched from; a "
        "probe that leaves a mutant behind has changed the thing it was "
        "measuring"
    )