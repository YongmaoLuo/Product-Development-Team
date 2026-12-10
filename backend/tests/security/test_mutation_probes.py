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
gets two **mutation probes**, one per surface:

* **M1** -- ``resolve`` is changed back to reading dependency ids
  literally.  The resolver's truth table
  (``tests/test_task_graph_resolve.py``) and the replay suite
  (``tests/e2e/test_refiner_artifact_replay.py``) have to go red.
* **M2** -- ``find_dangling_references`` is changed back to the literal
  ``dep not in ids`` check it replaced.  The dangling suite
  (``tests/test_task_graph_dangling_prefix.py``) and the replay suite
  have to go red.

How a probe runs
----------------
A probe never touches the tree it was launched from.  It:

1. copies the repository into its own ``tmp_path``, leaving ``.venv``
   and the other heavy parts behind -- a copy that followed the
   virtualenv would move hundreds of megabytes, and the interpreter's
   site-packages with them;
2. rewrites **one function** in the copy, located with :mod:`ast` so
   the probe knows which function it is mutating.  A mutation that
   changes nothing is a failure and not a no-op: a probe that silently
   did nothing would read as a table without weight;
3. runs the target suites in a subprocess whose ``cwd`` is the copy's
   ``backend/`` and whose ``PYTHONPATH`` carries the copy, so the
   mutated module is the module under test;
4. requires the run to have gone red **in the named cases** -- not
   merely to have exited non-zero.  A run that failed to collect, or
   that died for some other reason, is not a red.

The module under review is digested before and after the probe, so a
probe that left a mutant behind fails its own test.

M3 and M4 -- the folding and the protected repair -- append to this
file; the copy-and-run machinery below is what they reuse.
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
# M1 -- the resolver reads the ids literally again
# ---------------------------------------------------------------------------

#: The function M1 mutates.
M1_FUNCTION = "resolve"

#: The line M1 replaces: the resolver's expansion of a dependency id
#: to the breakdown children it was split into.
M1_ANCHOR = "    children = _breakdown_children(dep_id, ids)\n"

#: What replaces it.  With no expansion, a dependency on a split parent
#: names nothing that exists -- which is exactly the pre-2026-12-10
#: behaviour, and exactly the incident: task ``15`` was split into
#: ``15-1..15-4`` and eleven downstream rows still named the parent.
M1_REPLACEMENT = "    children = []  # M1 mutant: the ids are read literally\n"

#: The suites M1 has to turn red: the resolver's truth table and the
#: replay of the real product.
M1_TARGETS = (
    "tests/test_task_graph_resolve.py",
    "tests/e2e/test_refiner_artifact_replay.py",
)

#: The cases M1 has to turn red -- one per suite, so neither suite can
#: stay green while the other one carries the failure.
M1_CASES = (
    "test_r2_missing_parent_expands_to_children",
    "test_e1_replay_accepts_all_49",
)


# ---------------------------------------------------------------------------
# M2 -- the dangling verdict is the literal check again
# ---------------------------------------------------------------------------

#: The function M2 mutates.
M2_FUNCTION = "find_dangling_references"

#: The line M2 replaces: the validator's verdict, taken from the
#: resolver.
M2_ANCHOR = "            if isinstance(resolve(dep, ids, superseded), Dangling):\n"

#: What replaces it: the literal membership test the validator used
#: before the resolver existed.  A split parent is not a row any more,
#: so the literal test calls every one of the eleven stale references
#: missing.
M2_REPLACEMENT = "            if dep not in ids:  # M2 mutant: the literal check\n"

#: The suites M2 has to turn red: the dangling suite and the replay.
M2_TARGETS = (
    "tests/test_task_graph_dangling_prefix.py",
    "tests/e2e/test_refiner_artifact_replay.py",
)

#: The cases M2 has to turn red -- one per suite.
M2_CASES = (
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


def _function_region(source: str, function_name: str) -> Tuple[int, int]:
    """The character offsets of *function_name*'s body in *source*.

    The function is located with :mod:`ast` and not with a line number
    and not with a text search: the probe has to know *which* function
    the mutation lands in, and a line number goes stale the moment the
    module is edited.

    Args:
        source: The module's text.
        function_name: The function to locate.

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
            f"times in {TASK_GRAPH}; the probe has to know exactly which "
            f"function it is mutating"
        )
    node = matches[0]
    lines = source.splitlines(keepends=True)
    start = sum(len(line) for line in lines[: node.lineno - 1])
    end = start + sum(len(line) for line in lines[node.lineno - 1 : node.end_lineno])
    return start, end


def _mutate(source: str, function_name: str, anchor: str, replacement: str) -> str:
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

    Returns:
        The mutated text.
    """
    start, end = _function_region(source, function_name)
    region = source[start:end]
    occurrences = region.count(anchor)
    if occurrences != 1:
        pytest.fail(
            f"the mutation anchor {anchor.strip()!r} occurs {occurrences} "
            f"times inside {function_name}() in {TASK_GRAPH}; it has to "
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


def _imported_module_path(copy_root: Path) -> Path:
    """Where the child's interpreter resolves ``framework.task_graph`` to.

    The probe has to know that the child ran against the *copy*.  If it
    did not, the mutation would not have been the thing under test, and
    the suite would have stayed green for a reason that has nothing to
    do with the assertions.

    Args:
        copy_root: The root of the copy.

    Returns:
        The path the child imported the module from.
    """
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "import framework.task_graph as m; print(m.__file__)",
        ],
        cwd=str(copy_root / "backend"),
        env=_child_environment(copy_root),
        capture_output=True,
        text=True,
        timeout=PROBE_TIMEOUT,
    )
    if completed.returncode != 0:
        pytest.fail(
            "the probe's interpreter could not import framework.task_graph "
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


def test_m1_literal_resolve_turns_tests_red(tmp_path):
    """M1: a literal resolver makes the truth table and the replay red.

    The resolver is changed back to reading dependency ids literally:
    a dependency on a split parent names nothing that exists, so it is
    dangling again.  Two suites have to notice -- the resolver's truth
    table, which states the rule as fifteen cases, and the replay of
    the real product, which is the incident itself.

    The tree under review is digested before and after, so a probe that
    left its mutant behind fails here rather than in the next run.
    """
    production = BACKEND_DIR / TASK_GRAPH
    before = _digest(production)

    copy_root = _copy_tree(tmp_path / "repo")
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


def test_m2_literal_dangling_turns_tests_red(tmp_path):
    """M2: the literal dangling check makes the dangling suite and the replay red.

    The validator is changed back to the ``dep not in ids`` test it
    replaced: a split parent is not a row any more, so the eleven stale
    references are called missing again.  The dangling suite and the
    replay have to notice -- the first states the rule, the second is
    the accident it was written for.

    The tree under review is digested before and after, so a probe that
    left its mutant behind fails here rather than in the next run.
    """
    production = BACKEND_DIR / TASK_GRAPH
    before = _digest(production)

    copy_root = _copy_tree(tmp_path / "repo")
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
