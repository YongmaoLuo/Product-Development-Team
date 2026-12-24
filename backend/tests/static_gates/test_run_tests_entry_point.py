"""The whole-tree entry point has to run the whole tree — in time to matter.

Why this gate exists
--------------------
``scripts/run_tests.sh`` is the entry point the acceptance criteria name:
*from the repository root, run ``scripts/run_tests.sh``; exit code 0 and 0
failed*. The tree it points at collects 8482 tests. Until 2026-10-28 the
script handed that whole tree to a single pytest process, so the run took
hours; the recorded acceptance attempt was killed at its 3600 s budget
with the log stopped at 29%, and nothing in the log said where it had got
to.

The repair is in the **execution mode**, not in the tested behaviour:
several workers, one worker per module, and the modules whose ceilings
only hold when the runner is theirs alone run in a phase of their own.
Nothing about the tests changed, and nothing about *which* tests run may
change either — a gate that goes green by dropping tests measures
nothing, which is the failure this repository keeps writing gates about.

What this pins
--------------
1. **The default run is a parallel run.** Without it the entry point is
   the thing that timed out.
2. **An explicit worker count is never duplicated.** ``-n`` twice is not
   "twice as fast"; it is two contradictory answers to one question.
3. **One worker is still available.** The serial mode is the pre-2026-10-28
   behaviour, and a runner that cannot parallelise still has to be able
   to run the tree.
4. **The phases are the whole tree.** Every test file under
   ``backend/tests`` is in exactly one of them: none missing (a test that
   silently stopped running) and none twice (a test that runs twice,
   whose second verdict nobody reads).
5. **Nothing narrows the set.** The entry point adds no flag of its own
   but the worker count, the distribution mode and the durations report:
   no marker filter, no ``--ignore``, no deselected case. The count has
   to be the count.
6. **A run that stalls can be located.** Unbuffered output and the
   slowest-test report, so a log that stops mid-run names the test.

Scope, stated honestly: this reads the entry point's own command line
(through its dry-run mode) and compares the files its phases cover with
the files the tree holds. It does not collect the tree — a collection
imports every test module in a second interpreter, which costs about a
hundred seconds and gives the tree a second process in which import-time
side effects happen while seven workers run the same modules. It does not
prove that a full run passes either — that is what running the entry
point is for.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_RUNNER = _REPO_ROOT / "scripts" / "run_tests.sh"
_TESTS_ROOT = _REPO_ROOT / "backend" / "tests"

#: The marker the dry-run mode prints each phase's command line under.
_DRY_RUN_MARKER = "PDT_RUN_TESTS_DRY_RUN "

#: The ceiling the entry point puts on its own worker count. The CI
#: shards run ``-n 8`` and the measurement behind that number says the
#: curve flattens past it.
_MAX_WORKERS = 8


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _run_entry_point(
    *args: str, env: dict[str, str] | None = None, dry_run: bool = True,
) -> subprocess.CompletedProcess:
    """Run ``scripts/run_tests.sh`` and return the completed process."""
    environ = dict(os.environ)
    if dry_run:
        environ["PDT_TEST_DRY_RUN"] = "1"
    if env:
        environ.update(env)
    return subprocess.run(
        ["bash", str(_RUNNER), *args],
        cwd=_REPO_ROOT, env=environ, capture_output=True, text=True,
    )


#: The dry runs already made, keyed by what asked for them.
#:
#: Every dry run costs the script a walk of the whole test tree, and the
#: gates below ask the same questions of the same command line over and
#: over. One run per distinct question is enough.
_DRY_RUN_CACHE: dict[tuple, list[dict]] = {}


def _phases(*args: str, env: dict[str, str] | None = None) -> list[dict]:
    """The phases the entry point says it would run.

    Each phase is a dict with the phase's name, its targets, the full
    pytest command line and the environment it would run under.
    """
    key = (args, tuple(sorted((env or {}).items())))
    cached = _DRY_RUN_CACHE.get(key)
    if cached is not None:
        return cached
    proc = _run_entry_point(*args, env=env)
    assert proc.returncode == 0, (
        f"the entry point refused to describe its own run "
        f"(exit {proc.returncode}).\nstdout:\n{proc.stdout}\n"
        f"stderr:\n{proc.stderr}"
    )
    phases = [
        json.loads(line[len(_DRY_RUN_MARKER):])
        for line in proc.stdout.splitlines()
        if line.startswith(_DRY_RUN_MARKER)
    ]
    assert phases, (
        "the dry-run mode printed no command line. The entry point has to "
        "be able to say what it would run without running it — that is "
        "what makes the parallel arguments, the default worker count, an "
        "explicit override and the serial fallback assertable at all."
    )
    _DRY_RUN_CACHE[key] = phases
    return phases


def _numprocesses(phase: dict) -> list[str]:
    """Every worker count the command line carries, in order.

    Both spellings count: ``-n 8`` and ``--numprocesses=8`` ask the same
    question, and a command line that answers it twice is a command line
    that answers it ambiguously.
    """
    argv = phase["argv"]
    found: list[str] = []
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg in ("-n", "--numprocesses"):
            found.append(argv[index + 1])
            index += 2
            continue
        if arg.startswith("--numprocesses="):
            found.append(arg.split("=", 1)[1])
        elif arg.startswith("-n") and len(arg) > 2 and arg[2:].isdigit():
            found.append(arg[2:])
        index += 1
    return found


def _cpu_count() -> int:
    """The machine's CPU count, as the entry point sees it."""
    if sys.platform == "darwin":
        out = subprocess.run(
            ["sysctl", "-n", "hw.ncpu"], capture_output=True, text=True,
        ).stdout.strip()
        if out.isdigit():
            return int(out)
    return os.cpu_count() or 1


def _is_covered(path: Path, targets: list[Path]) -> bool:
    """True when *path* is one of *targets* or lives under one of them.

    ``abspath`` rather than ``resolve``: several of the tree's top-level
    test modules are symlinks into a subdirectory, and resolving one
    would answer the question about its destination rather than about the
    file pytest is actually asked to collect.
    """
    absolute = Path(os.path.abspath(path))
    for target in targets:
        target = Path(os.path.abspath(target))
        if absolute == target or target in absolute.parents:
            return True
    return False


def _tree_test_files() -> list[Path]:
    """Every test file under the tests root."""
    return sorted(_TESTS_ROOT.rglob("test_*.py"))


def _phase_owners(
    phases: list[dict], tree_files: list[Path],
) -> dict[Path, list[str]]:
    """Which phases cover which tree file.

    The coverage is computed by walking each file up to the tests root
    once and looking the ancestors up afterwards, rather than by asking
    every phase about every file: the tree holds hundreds of files and
    the phases hold hundreds of targets, and the naive version of this
    question costs hundreds of thousands of path comparisons.
    """
    root = Path(os.path.abspath(_TESTS_ROOT))
    by_ancestor: dict[Path, list[Path]] = {root: []}
    absolute_files: dict[str, Path] = {}
    for path in tree_files:
        absolute = Path(os.path.abspath(path))
        absolute_files[str(absolute)] = absolute
        by_ancestor[root].append(absolute)
        parent = absolute.parent
        while parent != root and parent.parent != parent:
            by_ancestor.setdefault(parent, []).append(absolute)
            parent = parent.parent

    owners: dict[Path, list[str]] = {}
    for phase in phases:
        for target in phase["targets"]:
            absolute = Path(os.path.abspath(target))
            if absolute.is_dir():
                covered = by_ancestor.get(absolute, [])
            else:
                one = absolute_files.get(str(absolute))
                covered = [one] if one is not None else []
            for path in covered:
                owners.setdefault(path, []).append(phase["phase"])
    return owners


# ---------------------------------------------------------------------------
# 1. The default run is a parallel run
# ---------------------------------------------------------------------------


def test_the_default_run_uses_several_workers() -> None:
    """The entry point has to spread the tree over several workers.

    A single-process run of 8482 tests takes hours; the recorded
    acceptance attempt was killed at 3600 s with the log at 29%. The
    default therefore carries a worker count.
    """
    phases = _phases()
    parallel = phases[0]
    counts = _numprocesses(parallel)
    assert counts, (
        "the default run carries no worker count. The whole tree in one "
        "process is what timed out; the entry point has to run it the "
        "way the CI shards run it."
    )


def test_the_default_worker_count_is_the_cpu_count_capped_at_eight() -> None:
    """The default is the machine's CPU count, and never more than eight.

    The cap is the CI shards' number: the measurement behind it says the
    curve flattens past eight workers and then reverses, so a bigger
    default buys nothing and costs a slower, flakier suite.
    """
    phases = _phases()
    counts = _numprocesses(phases[0])
    assert len(counts) == 1, (
        f"the default run carries {len(counts)} worker counts ({counts!r}); "
        "it must carry exactly one."
    )
    assert counts[0] == str(min(_cpu_count(), _MAX_WORKERS)), (
        f"the default worker count is {counts[0]!r}; it must be the "
        f"machine's CPU count ({_cpu_count()}) capped at {_MAX_WORKERS}."
    )
    assert int(counts[0]) <= _MAX_WORKERS, (
        f"the default worker count is {counts[0]!r}, above the cap of "
        f"{_MAX_WORKERS}."
    )


def test_the_worker_count_comes_from_the_interpreter_not_the_shell(
    tmp_path: Path,
) -> None:
    """The CPU count that decides the worker count is the interpreter's.

    The entry point and this gate have to answer "how many CPUs does this
    machine have" the same way, or the gate fails on a machine that is
    perfectly fine. They used to answer it differently: the entry point
    asked the shell (``nproc``, ``sysctl``) and the gate asked Python
    (``os.cpu_count()``).

    The two answers differ in the repository's own CI replica. That
    container pins ``os.cpu_count()`` to the cloud runner's CPU count (see
    ``sitecustomize.py`` in the venv, which is what makes the replica's
    four-vCPU shape visible to the code under test), while ``nproc`` in
    the same container answers with the host's CPU count — 18 on the
    machine this was written on. The entry point then spread the tree over
    eight workers on a runner that has four CPUs, and this gate failed
    there with "the default worker count is '8'; it must be the machine's
    CPU count (4) capped at eight" — a red that says nothing about the
    tree and everything about two places counting CPUs differently.

    So the interpreter is the single answer. A shell tool that reports a
    different number must not be able to move the worker count.
    """
    expected = min(os.cpu_count() or 1, _MAX_WORKERS)
    # A number the entry point must not land on: different from the
    # expected one, and above one so the run stays a parallel run (a
    # worker count of one is the serial mode, which carries no count at
    # all and would fail this gate for the wrong reason).
    lying_count = 2 if expected != 2 else 3

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    lying_nproc = fake_bin / "nproc"
    lying_nproc.write_text(f"#!/bin/sh\necho {lying_count}\n")
    lying_nproc.chmod(0o755)

    phases = _phases(env={"PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}"})
    counts = _numprocesses(phases[0])
    assert counts == [str(expected)], (
        f"the entry point chose {counts!r} workers; it must choose "
        f"{expected!r}. The CPU count comes from the interpreter "
        f"(os.cpu_count() == {os.cpu_count()}), not from a shell tool that "
        "can report something else."
    )


def test_the_parallel_body_keeps_a_module_in_one_worker() -> None:
    """``--dist loadscope`` — one worker per module.

    The integration and e2e modules hold module-level server fixtures.
    Scattering one module's tests across workers is how a fixture ends up
    racing another worker for the same port, and the failure looks like a
    flaky test rather than like a scheduling mistake.
    """
    phases = _phases()
    argv = phases[0]["argv"]
    assert "--dist" in argv, (
        "the parallel body carries no ``--dist``. The default is "
        "``--dist load``: it splits a module's tests across workers."
    )
    assert argv[argv.index("--dist") + 1] == "loadscope", (
        "the parallel body's distribution mode is not ``loadscope``."
    )


# ---------------------------------------------------------------------------
# 2. An explicit worker count is never duplicated
# ---------------------------------------------------------------------------


def test_an_explicit_worker_count_is_never_duplicated() -> None:
    """``-n 3`` stays ``-n 3``.

    Two worker counts on one command line is not "twice as fast"; it is
    two contradictory answers to one question, and which one wins is
    decided by an argument parser rather than by the person who typed
    the command.
    """
    phases = _phases("-n", "3")
    counts = _numprocesses(phases[0])
    assert counts == ["3"], (
        f"``-n 3`` produced the worker counts {counts!r}; the explicit one "
        "must be the only one."
    )


def test_the_equals_form_of_an_explicit_worker_count_is_respected() -> None:
    """``--numprocesses=5`` is the same question as ``-n 5``."""
    phases = _phases("--numprocesses=5")
    counts = _numprocesses(phases[0])
    assert counts == ["5"], (
        f"``--numprocesses=5`` produced the worker counts {counts!r}; the "
        "explicit one must be the only one."
    )


def test_the_worker_count_environment_variable_wins_over_the_default() -> None:
    """``PDT_TEST_WORKERS`` is the operator's dial."""
    phases = _phases(env={"PDT_TEST_WORKERS": "4"})
    counts = _numprocesses(phases[0])
    assert counts == ["4"], (
        f"``PDT_TEST_WORKERS=4`` produced the worker counts {counts!r}."
    )


def test_an_invalid_worker_count_is_refused() -> None:
    """A worker count that is not a number is an error, not a default.

    Falling back to the default would run a suite the operator did not
    ask for and say nothing about it; failing says what happened.
    """
    proc = _run_entry_point(env={"PDT_TEST_WORKERS": "many"})
    assert proc.returncode != 0, (
        "``PDT_TEST_WORKERS=many`` was accepted. A count that is not a "
        "number has to be refused rather than quietly replaced."
    )
    assert "PDT_TEST_WORKERS" in proc.stderr, (
        "the refusal does not name the variable that carried the bad "
        f"value:\n{proc.stderr}"
    )


# ---------------------------------------------------------------------------
# 3. The serial mode still exists
# ---------------------------------------------------------------------------


def test_one_worker_keeps_the_run_serial() -> None:
    """``PDT_TEST_WORKERS=1`` runs the whole tree in one process.

    The serial mode is the behaviour this entry point had before it grew
    a worker count, and a machine that cannot parallelise still has to be
    able to run the tree.
    """
    phases = _phases(env={"PDT_TEST_WORKERS": "1"})
    assert len(phases) == 1, (
        f"a serial run described {len(phases)} phases; a run with no "
        "concurrency has nothing to protect and needs one phase."
    )
    serial = phases[0]
    assert _numprocesses(serial) == [], (
        f"a serial run carries the worker counts {_numprocesses(serial)!r}."
    )
    assert "--dist" not in serial["argv"], (
        "a serial run carries ``--dist``; it means nothing without a "
        "worker count."
    )
    assert [Path(t).name for t in serial["targets"]] == ["tests"], (
        "a serial run does not point at the whole tree; its targets are "
        f"{serial['targets']!r}."
    )


# ---------------------------------------------------------------------------
# 4. The two phases are the whole tree
# ---------------------------------------------------------------------------


def test_the_two_phases_cover_every_test_file() -> None:
    """Every test file under ``backend/tests`` is in one of the phases.

    The phases are a partition of the tree, not two lists that have to be
    kept in step by hand: the entry point computes them from the tree at
    run time, so a file added tomorrow lands in a phase without anyone
    editing the script — and a file that landed in neither would be a
    test that silently stopped running.
    """
    phases = _phases()
    tree_files = _tree_test_files()
    owners = _phase_owners(phases, tree_files)
    missing = [path for path in tree_files if path not in owners]
    assert not missing, (
        f"{len(missing)} test file(s) are in neither phase and would stop "
        f"running:\n" + "\n".join(f"  {path}" for path in missing)
    )


def test_no_test_file_is_in_two_phases() -> None:
    """Every test file is in exactly one phase.

    Missing is a test that silently stops running; twice is a test that
    runs twice — and the second run is the one whose verdict nobody
    reads. A file in two phases is also the reason the tree is slower
    than it has to be: the same module pays for two sessions.
    """
    phases = _phases()
    tree_files = _tree_test_files()
    assert len(tree_files) > 100, (
        f"the tree holds {len(tree_files)} test file(s). A partition of an "
        "almost empty tree proves nothing — and the empty side is the one "
        "that hides a file that landed in two phases."
    )
    owners = _phase_owners(phases, tree_files)
    doubled = [
        f"  {path} — in {phases_of}" for path, phases_of in owners.items()
        if len(phases_of) > 1
    ]
    assert not doubled, (
        f"{len(doubled)} test file(s) are in more than one phase:\n"
        + "\n".join(doubled)
    )


def test_the_entry_point_adds_no_flag_but_the_parallelism() -> None:
    """The only flags the entry point adds are the ones it promises.

    A flag the script adds on its own is the only way a run gets green by
    running less: ``-m``, ``--ignore``, ``--ignore-glob``, ``--deselect``
    and ``-k`` all narrow the set, and every one of them leaves the exit
    code at 0 while the work stops happening. The caller's own flags are
    passed through, so a dry run with no arguments shows exactly what the
    script adds.
    """
    phases = _phases()
    allowed = {"-n", "--dist", "--durations=25"}
    for phase in phases:
        added = [
            token for token in phase["argv"][1:]
            if token.startswith("-") and token not in allowed
        ]
        assert not added, (
            f"the {phase['phase']} phase adds the flag(s) {added!r}. The "
            "entry point's own flags are the worker count, the "
            "distribution mode and the durations report — anything else it "
            "adds is a flag that can narrow what runs."
        )


def test_nothing_narrows_the_set_of_tests() -> None:
    """No marker filter, no ``--ignore``, no deselected case.

    These are the three ways a run gets green by running less, and each
    of them is a silent hole: the exit code stays 0 and the work simply
    stops happening.
    """
    phases = _phases()
    for phase in phases:
        argv = phase["argv"]
        for forbidden in ("-m", "--ignore", "--ignore-glob", "--deselect"):
            assert forbidden not in argv, (
                f"the {phase['phase']} phase carries ``{forbidden}``; the "
                "set of tests the entry point runs has to be the tree's."
            )


# ---------------------------------------------------------------------------
# 5. The serial phase has the runner to itself
# ---------------------------------------------------------------------------


def test_the_serial_phase_carries_no_worker_count() -> None:
    """The phase whose job is to have the machine to itself must not
    share it.

    The perf modules measure wall-clock latency and peak heap. Run beside
    other workers, ``test_backend_startup_latency_within_10ms`` measures
    the other workers instead of the backend.
    """
    phases = _phases()
    serial = [phase for phase in phases if phase["phase"] == "serial"]
    assert serial, (
        "the entry point describes no serial phase. The perf modules need "
        "a runner to themselves, and the entry point has to give them one."
    )
    for phase in serial:
        assert _numprocesses(phase) == [], (
            f"the serial phase carries the worker counts "
            f"{_numprocesses(phase)!r}; it must run alone."
        )


def test_the_perf_modules_run_in_the_serial_phase() -> None:
    """The perf modules are the ones that run alone.

    Every test in them carries the ``perf`` marker, which is what the CI
    workflow's serial lane selects.
    """
    phases = _phases()
    serial_targets = [
        Path(t) for phase in phases if phase["phase"] == "serial"
        for t in phase["targets"]
    ]
    parallel_targets = [
        Path(t) for phase in phases if phase["phase"] == "parallel"
        for t in phase["targets"]
    ]
    for module in ("perf", "performance"):
        assert any(
            Path(os.path.abspath(target)).name == module
            for target in serial_targets
        ), (
            f"the ``{module}`` module is not in the serial phase; its "
            "ceilings only hold when the runner is theirs alone."
        )
        assert not any(
            Path(os.path.abspath(target)).name == module
            for target in parallel_targets
        ), (
            f"the ``{module}`` module is in the parallel phase as well as "
            "the serial one; it would run twice, and the second run is "
            "the one whose measurement is wrong."
        )


# ---------------------------------------------------------------------------
# 5a. The trees that drive real services do not run beside workers
# ---------------------------------------------------------------------------
#
# The integration tree and the e2e tree drive real servers: they start a
# service on a port, wait for it to answer, and stop it again. Two of
# them that reach for the same port at the same time make each other's
# service look dead — the second one's "the service is not there" is the
# first one's teardown — and the verdict that comes out of that is a
# verdict about the machine rather than about the code.
#
# The CI workflow never puts them beside anything either: its
# ``integration`` lane and its ``e2e`` lane are serial jobs of their own.
# The entry point answers the same way — those trees are not in the
# parallel body.
#
# The tree is still the whole tree. Every file of those trees is in
# exactly one phase, and nothing is skipped or filtered to get there.


#: The modules that drive a live service on a port that is not theirs
#: alone.
#:
#: These are the individual modules requirement #4 names: they start a
#: real service, wait for it to answer and stop it again, and the port
#: they reach for is one another module's too. Beside a worker that is
#: driving its own service, the port answers for the wrong owner and
#: the verdict measures the machine rather than the code.
#:
#: The trees they live in are NOT serial. ``integration`` and ``e2e``
#: hold hundreds of cases, most of which reach for a port that nothing
#: else reaches for, and running them one module at a time is what made
#: the entry point miss its budget by an hour: the ``integration/api``
#: tree alone is 206 cases, each of which starts a server of its own.
#: ``--dist loadscope`` keeps every case of a module in one worker, so
#: the module-level server fixtures and the shared ``state.db`` cleanup
#: reach nothing but their own module — and only the modules that
#: genuinely share a port need a phase of their own.
_SERVICE_DRIVING_MODULES = (
    "integration/api/test_vp_execution_surface_evidence.py",
    "test_api_transport_failure_classification.py",
    "unit/test_verification_service_freshness.py",
    "unit/test_service_manager.py",
)


def test_the_service_driving_trees_run_across_workers() -> None:
    """The integration tree and the e2e tree run in the parallel body.

    The trees drive real services, and ``--dist loadscope`` is what
    keeps them apart: every case of a module stays in one worker, so a
    module's server fixture and its ``state.db`` cleanup reach nothing
    but that module.
    """
    phases = _phases()
    tree_files = _tree_test_files()
    owners = _phase_owners(phases, tree_files)

    for tree in ("integration", "e2e"):
        root = _TESTS_ROOT / tree
        covered = [path for path in tree_files if root in path.parents]
        assert covered, (
            f"the ``{tree}`` tree holds no test file, so this gate would "
            "pass on a tree that no longer has one."
        )
        for path in covered:
            phases_of = owners.get(path, [])
            assert len(phases_of) == 1, (
                f"{path} is in {phases_of!r}; every test file has to be in "
                "exactly one phase — none missing, none twice."
            )
            if path in _isolated_targets(phases):
                continue
            assert phases_of[0] == "parallel", (
                f"{path} runs in the {phases_of[0]!r} phase. The "
                f"``{tree}`` tree is hundreds of cases, most of which "
                "reach for a port nothing else reaches for; running them "
                "one module at a time is what made the entry point miss "
                "its budget."
            )


def test_the_modules_that_drive_a_live_service_run_in_a_phase_of_their_own() -> None:
    """The modules that share a port with another module run alone.

    They are the ones that cannot share a machine with a worker that is
    driving a service of its own: they reach for a port another module
    reaches for, and the port that answers is then the wrong owner's.
    """
    phases = _phases()
    isolated = _isolated_targets(phases)

    for relative in _SERVICE_DRIVING_MODULES:
        path = _TESTS_ROOT / relative
        assert path.exists(), (
            f"{relative} is not in the tree; this gate would pass on a "
            "tree that no longer has it."
        )
        assert path in isolated, (
            f"{relative} drives a live service on a shared port. It has "
            f"to run in a phase of its own; the isolated phases are "
            f"{[str(p) for p in isolated]!r}."
        )


#: The modules whose service teardown a worker pool disturbs.
#:
#: These modules start a real service, wait for it to answer and stop it
#: again, and the suite's own fixture checks that nothing they started is
#: still running when the test ends — ``backend/tests/conftest.py``
#: answers "1 application worker thread(s) outlived their test". The
#: service's watcher thread is that something.
#:
#: Beside seven other workers the service takes longer to die, and the
#: watcher thread is still alive when the fixture looks — so the case ends
#: in a teardown error that says the machine was busy, not that the code
#: is wrong. That is the same defect requirement #4 names, in the other
#: direction: a module that cannot share a machine with a worker that is
#: driving a service of its own.
#:
#: Measured on this tree: run alone, the three cases below pass and hand
#: everything back (``3 passed in 26.41s``). Run in the parallel body,
#: the same three cases pass and then error at teardown, each with a live
#: ``pdt-service-watch-api-*`` thread. The difference is the workers
#: beside them, so they get a phase of their own.
_TEARDOWN_DISTURBED_MODULES = (
    "integration/api/test_api_vp_root_html_after_placeholder_relaunch.py",
    "integration/api/test_api_vp_missing_plan_state_404_after_relaunch.py",
    "integration/api/test_api_vp_health_data_after_placeholder_relaunch.py",
)


def test_the_modules_whose_teardown_a_worker_pool_disturbs_run_alone() -> None:
    """The modules that hand their watcher thread back late run alone.

    They are clean on their own and dirty beside a worker pool, and the
    dirt is the machine's, not the code's.
    """
    phases = _phases()
    isolated = _isolated_targets(phases)

    for relative in _TEARDOWN_DISTURBED_MODULES:
        path = _TESTS_ROOT / relative
        assert path.exists(), (
            f"{relative} is not in the tree; this gate would pass on a "
            "tree that no longer has it."
        )
        assert path in isolated, (
            f"{relative} hands its service's watcher thread back late when "
            "it runs beside workers. It has to run in a phase of its own; "
            f"the isolated phases are {[str(p) for p in isolated]!r}."
        )


#: The modules whose world a worker pool starves.
#:
#: These modules drive the scheduler's own world: a real server, a real
#: batch start, a real plan run and — on top of it — a real browser. The
#: world waits for the plan's run to be over and for the scheduler to
#: give the plan's slot back, and it waits on a wall clock.
#:
#: Beside seven other workers that wait was not enough: the run of the
#: plan was still not over when the wait was, and the case ended in a
#: setup error that says the machine was busy, not that the code is
#: wrong. Measured on this tree: run alone, the world's cases are over in
#: seconds (``7 passed in 5.73s``); in the parallel body, the same
#: module's setup ended in ``the run of pdt-td-exec-startall did not
#: finish within 90.0s``. The difference is the workers beside it, so
#: these modules get a phase of their own.
_WORLD_STARVED_MODULES = (
    "e2e/plan_scheduler/test_scheduler_page_truth_e2e.py",
    "e2e/plan_scheduler/test_scheduler_page_truth_acceptance_e2e.py",
    "e2e/plan_scheduler/test_scheduler_card_interaction_e2e.py",
    "e2e/plan_scheduler/test_scheduler_empty_error_states_e2e.py",
)


def test_the_modules_whose_world_a_worker_pool_starves_run_alone() -> None:
    """The modules whose plan run does not finish beside workers run alone.

    They are quick on their own and stuck beside a worker pool, and the
    difference is the machine's, not the code's.
    """
    phases = _phases()
    isolated = _isolated_targets(phases)

    for relative in _WORLD_STARVED_MODULES:
        path = _TESTS_ROOT / relative
        assert path.exists(), (
            f"{relative} is not in the tree; this gate would pass on a "
            "tree that no longer has it."
        )
        assert path in isolated, (
            f"{relative} waits for a real plan run to be over, and beside "
            "workers that wait runs out. It has to run in a phase of its "
            f"own; the isolated phases are {[str(p) for p in isolated]!r}."
        )


# ---------------------------------------------------------------------------
# 5b. A module that cannot run beside another one does not
# ---------------------------------------------------------------------------
#
# Two shapes of module break when they share a process, or a machine,
# with anything else.
#
# The first rebinds a production module. ``importlib.reload(plan_state)``
# re-executes the module: every name it defines becomes a NEW object,
# while every consumer that imported it earlier — ``server`` holds
# ``PlanState`` — keeps the OLD one. A test that then patches the new
# class patches an object the production code no longer consults, and
# the seam it meant to close stays open.
#
# That is not hypothetical: ``backend/tests/api/
# test_decision_point_add_api.py`` patches ``PlanState.get_state`` and
# asserts the route calls ``transition_to`` — and it fails when a module
# that reloaded ``plan_state`` shares its process. This repository has
# been bitten by the same shape before: a reload of ``coding_tool``
# broke twelve tests in ``test_coding_tool*.py`` in one full-suite run.
#
# The second cannot be beside anything at all. One of them compares two
# measured wall-clock intervals, so a busy machine decides the
# comparison rather than the code. The other watches the working tree
# and the system temporary directory for files that appear while it
# runs, so a file another worker writes is a file it sees — it has
# failed on exactly that, the extra items in its difference being two
# ``tmp.XXXX`` directories a concurrent worker had created.
#
# The entry point cannot fix either module, so it does the only thing it
# can: each of them gets a process of its own, where the rebind reaches
# nothing else and the machine is quiet. The CI workflow gets that for
# free — its ``unit`` lane and its ``root`` lane are separate jobs on
# separate runners.

#: The shape of a test module that rebinds a production module the rest
#: of the process shares. ``importlib.reload(`` at the start of a line
#: is one; so is ``del sys.modules["..."]`` with a literal name. The
#: literal is what tells it apart from the ``del sys.modules[spec.name]``
#: cleanup the tree does for a module it registered under a name of its
#: own, and from the throwaway names it registers.
_REBIND_RE = re.compile(
    r"^[ \t]*(?:importlib\.reload\(|del[ \t]+sys\.modules\[[^A-Za-z_])",
    re.MULTILINE,
)

#: The modules that watch the machine, or the working tree, while they
#: run. The entry point names them; this list is the other half of that
#: promise.
#:
#: ``test_verification_api.py`` is here for a third reason: it drives a
#: real server, and a request it makes can hang until the suite's own
#: timeout ends the test with ``os._exit(1)`` — which kills the worker
#: the test runs in. A worker that dies mid-run is the one failure this
#: entry point has to survive: xdist's ``loadscope`` scheduler cannot
#: recover from it, and the session ends with an INTERNALERROR and no
#: report at all, so the log says nothing about which test failed. A
#: module that can take a whole phase down with it runs in a phase of
#: its own, where the damage stops at that phase.
_SOLO_MODULES = (
    "integration/test_hotpath_load.py",
    "integration/test_secret_launcher_publish.py",
    "test_verification_api.py",
    "integration/api/test_vp_execution_surface_evidence.py",
    "test_api_transport_failure_classification.py",
    "unit/test_verification_service_freshness.py",
    "unit/test_service_manager.py",
    "integration/api/test_api_vp_root_html_after_placeholder_relaunch.py",
    "integration/api/test_api_vp_missing_plan_state_404_after_relaunch.py",
    "integration/api/test_api_vp_health_data_after_placeholder_relaunch.py",
    # The modules that drive the scheduler's own world: a real server, a
    # real batch start, a real plan run, a real browser on top of it.
    # The world's plan run waits on a wall clock (90 s), and beside seven
    # other workers that wait was not enough — the run of the plan was
    # still not over when the wait was, and the case ended in a setup
    # error that says the machine was busy rather than that the code is
    # wrong. Run alone, the same world is over in seconds.
    "e2e/plan_scheduler/test_scheduler_page_truth_e2e.py",
    "e2e/plan_scheduler/test_scheduler_page_truth_acceptance_e2e.py",
    "e2e/plan_scheduler/test_scheduler_card_interaction_e2e.py",
    "e2e/plan_scheduler/test_scheduler_empty_error_states_e2e.py",
    # The module that drives the execution side's own world: a real
    # server, a real executor subprocess, and a real HITL decision that
    # has to cross the process boundary.  Beside seven other workers it
    # has failed in exactly one shape — the plan's phase came back
    # ``failed`` and the executor's pid was never reported, so the
    # verdict described the machine rather than the code.  Run alone,
    # the same module passes.
    "e2e/test_hitl_execution_strict_e2e.py",
)


def _rebinding_modules() -> list[Path]:
    """The test modules that rebind a production module.

    Read off the tree's own sources, so the list is never a hand-written
    one that goes stale the day a test starts reloading a module.
    """
    found: list[Path] = []
    for path in sorted(_TESTS_ROOT.rglob("test_*.py")):
        try:
            source = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if _REBIND_RE.search(source):
            found.append(path)
    return found


def _solo_modules() -> list[Path]:
    """The modules that have to run with the machine to themselves."""
    return [_TESTS_ROOT / relative for relative in _SOLO_MODULES]


def _isolated_targets(phases: list[dict]) -> list[Path]:
    """Every module that gets a phase of its own."""
    return [
        Path(os.path.abspath(target))
        for phase in phases if phase["phase"] == "isolated"
        for target in phase["targets"]
    ]


def test_the_tree_has_modules_that_rebind_a_shared_module() -> None:
    """The hazard this section is about is still in the tree.

    A comparison against an empty set proves nothing, and an empty set is
    exactly what a detection that stopped matching would produce.
    """
    modules = _rebinding_modules()
    assert modules, (
        "no test module rebinds a production module any more. If that is "
        "true, the entry point's isolated phases are guarding against "
        "nothing — and if it is not true, the detection has stopped "
        "matching and the tree is exposed again."
    )


def test_a_rebinding_module_runs_in_a_process_of_its_own() -> None:
    """One module, one process, no worker pool.

    A worker pool is exactly what lets the rebind reach the modules
    beside it: the rebind happens in one worker, and the module that
    needed the old class is in another.
    """
    phases = _phases()
    isolated = [phase for phase in phases if phase["phase"] == "isolated"]
    assert isolated, (
        "the entry point describes no isolated phase. A module that "
        "reloads a production module rebinds it for every other module "
        "in the same process, and the entry point has to keep it away "
        "from them."
    )
    for phase in isolated:
        assert len(phase["targets"]) == 1, (
            f"an isolated phase carries {len(phase['targets'])} targets "
            f"({phase['targets']!r}). It has to be one module in a "
            "process of its own."
        )
        assert _numprocesses(phase) == [], (
            f"the isolated phase for {phase['targets'][0]} carries the "
            f"worker counts {_numprocesses(phase)!r}; it must run alone."
        )
        assert "--dist" not in phase["argv"], (
            f"the isolated phase for {phase['targets'][0]} carries "
            "``--dist``; it means nothing without a worker count."
        )


def test_the_isolated_phases_are_exactly_the_modules_that_have_to_run_alone() -> None:
    """The isolated phases and the modules that need them are the same set.

    Both directions matter: an isolated phase for a module that needs
    none is a test that runs slower for no reason, and a module that
    needs one and is not isolated is the hazard itself.
    """
    phases = _phases()
    isolated = set(_isolated_targets(phases))
    expected = set(_rebinding_modules()) | set(_solo_modules())
    assert isolated == expected, (
        "the entry point's isolated phases and the modules that have to "
        "run alone are not the same set.\n"
        f"only in the entry point: {sorted(str(p) for p in isolated - expected)}\n"
        f"only in the tree: {sorted(str(p) for p in expected - isolated)}"
    )


def test_no_module_that_has_to_run_alone_is_in_the_parallel_phase() -> None:
    """The parallel body holds none of them.

    The parallel body is one process per worker, and every module in it
    shares the ``sys.modules`` of the worker it lands on — and the
    machine, and the temporary directory.
    """
    phases = _phases()
    parallel_targets = [
        Path(t) for phase in phases if phase["phase"] == "parallel"
        for t in phase["targets"]
    ]
    for module in _rebinding_modules() + _solo_modules():
        assert not _is_covered(module, parallel_targets), (
            f"{module.name} is in the parallel phase. It has to run with "
            "the machine to itself, and the parallel body is the opposite "
            "of that."
        )


# ---------------------------------------------------------------------------
# 5c. A phase that fails does not take the rest of the run with it
# ---------------------------------------------------------------------------


def test_a_failing_phase_does_not_stop_the_other_phases(tmp_path: Path) -> None:
    """Every phase runs, whatever the phase before it did.

    The entry point runs the tree in phases, and the phases hold
    different things: the parallel body, the modules that have to run
    alone, the perf modules. A failing test in the parallel body says
    nothing about the perf modules — and a run that stops at the first
    failing phase is a run that never ran the perf modules at all, which
    is a tree that quietly stopped being the tree.

    The exit code still has to report the failure: the phases run, and
    then the run says it failed.
    """
    failing = tmp_path / "test_pdt_entry_point_fails.py"
    failing.write_text(
        "def test_it_fails():\n"
        "    assert False, 'this phase fails on purpose'\n",
        encoding="utf-8",
    )
    # A module that reloads a module is one the entry point gives a
    # phase of its own, so the two targets below land in two different
    # phases: the failing one first, the second one after it.
    alone = tmp_path / "test_pdt_entry_point_alone.py"
    alone.write_text(
        "import importlib\n"
        "import os\n"
        "\n"
        "\n"
        "def test_it_runs():\n"
        "    importlib.reload(os)\n"
        "    assert True\n",
        encoding="utf-8",
    )
    proc = _run_entry_point("-v", str(failing), str(alone), dry_run=False)
    assert proc.returncode != 0, (
        "a run whose phase failed has to say so; the exit code was 0.\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    assert "test_pdt_entry_point_alone.py::test_it_runs" in proc.stdout, (
        "the phase after the failing one did not run. A phase's failure "
        "must not stop the phases behind it — the tree has to be run, "
        "and then the run has to say it failed.\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )


# ---------------------------------------------------------------------------
# 5d. A phase's temporary directory leaves room for the tree's socket
# ---------------------------------------------------------------------------
#
# The entry point hands every phase a temporary directory of its own, so
# the module that watches the temporary directory sees this run's files
# and nothing else. That directory has to be SHORT, though, and the
# reason is in the tree rather than in the entry point: the lock broker
# derives its ``AF_UNIX`` socket path from the temporary directory, and
# an ``AF_UNIX`` path is capped at 104 bytes on macOS.
#
# macOS hands out ``/var/folders/xx/<30 chars>/T`` as its temporary
# directory — already ~50 bytes — and the phases were nested under it
# ("<TMPDIR>/run-tests.XXXXXX/parallel"), which pushed the socket past
# the cap. Every test that starts a broker in such a phase then failed
# at setup with ``OSError: AF_UNIX path too long``, and the repository's
# own ``test_socket_path_survives_a_deep_checkout`` — which pins the
# bound at 100 — failed for the same reason.
#
# So the entry point cannot nest its phases under a temporary directory
# whose length it does not control. It measures instead.

#: The bound the repository's own broker test pins: the derived
#: ``AF_UNIX`` socket path has to stay under it.
_SOCKET_PATH_BOUND = 100

#: What the tree puts between a phase's temporary directory and the
#: socket: the hermetic environment's own lock root
#: (``tempfile.mkdtemp(prefix="lk-")`` — the prefix and the eight random
#: characters ``mkdtemp`` adds) and the socket file itself
#: (``pdt-lock-<16 hex digits>.sock``).
_LOCK_ROOT_NAME = "lk-" + "x" * 8
_SOCKET_FILE_NAME = "pdt-lock-" + "x" * 16 + ".sock"


def _phase_tmpdirs(tmp_path: Path) -> list[str]:
    """The temporary directory each phase of a run is handed.

    The entry point runs a phase with ``TMPDIR`` pointing at a directory
    of its own, so a phase can be observed by running it with a stub in
    place of pytest: the stub records the ``TMPDIR`` it was given and
    exits 0.
    """
    record = tmp_path / "phase-tmpdirs.txt"
    stub = tmp_path / "record_tmpdir.sh"
    stub.write_text(
        "#!/bin/sh\n"
        'printf \'%s\\n\' "${TMPDIR:-}" >> "$PDT_STUB_TMPDIR_RECORD"\n'
        "exit 0\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    # A temporary directory long enough to break the socket path — which
    # is what macOS hands out by default. The entry point cannot know how
    # long the machine's temporary directory is, so it has to survive one
    # that is too long.
    long_tmpdir = tmp_path / ("d" * 60)
    long_tmpdir.mkdir()
    proc = _run_entry_point(
        env={
            "PYTEST_BIN": str(stub),
            "PDT_STUB_TMPDIR_RECORD": str(record),
            "TMPDIR": str(long_tmpdir),
        },
        dry_run=False,
    )
    assert proc.returncode == 0, (
        f"the entry point did not run against the stub "
        f"(exit {proc.returncode}).\nstdout:\n{proc.stdout}\n"
        f"stderr:\n{proc.stderr}"
    )
    recorded = [line for line in record.read_text().splitlines() if line]
    assert recorded, (
        "no phase reported a temporary directory, so the check below would "
        "prove nothing."
    )
    return recorded


def test_a_phase_leaves_room_for_the_brokers_socket_path(tmp_path: Path) -> None:
    """The phase's temporary directory has to be short.

    The tree's lock broker binds an ``AF_UNIX`` socket whose path is
    derived from the temporary directory, and an ``AF_UNIX`` path is
    capped at 104 bytes on macOS. A phase whose temporary directory is
    long enough to push the socket past the cap fails every test that
    starts a broker — and the tree's own
    ``test_socket_path_survives_a_deep_checkout`` fails with it.
    """
    for tmpdir in _phase_tmpdirs(tmp_path):
        socket_path = f"{tmpdir}/{_LOCK_ROOT_NAME}/{_SOCKET_FILE_NAME}"
        assert len(socket_path) < _SOCKET_PATH_BOUND, (
            f"the phase's temporary directory is {len(tmpdir)} bytes long, "
            f"so the broker's socket path measures {len(socket_path)} bytes "
            f"and does not fit in an AF_UNIX path:\n"
            f"  {socket_path}\n"
            "Every test that starts a broker in this phase fails at setup "
            "with 'OSError: AF_UNIX path too long'."
        )


# ---------------------------------------------------------------------------
# 6. A run that stalls can be located
# ---------------------------------------------------------------------------


def test_the_run_leaves_locatable_progress() -> None:
    """Unbuffered output and a slowest-test report.

    The recorded acceptance attempt's log stopped mid-run and said
    nothing about where. Unbuffered output means the log ends at the test
    that was running, and the durations report names the tests that were
    slow enough to matter.
    """
    phases = _phases()
    for phase in phases:
        assert "--durations=25" in phase["argv"], (
            f"the {phase['phase']} phase carries no ``--durations``; a run "
            "that stalls has to name the tests that were slow."
        )
        assert phase["env"].get("PYTHONUNBUFFERED") == "1", (
            f"the {phase['phase']} phase runs with PYTHONUNBUFFERED="
            f"{phase['env'].get('PYTHONUNBUFFERED')!r}; a killed run has "
            "to show the test it was on."
        )


# ---------------------------------------------------------------------------
# 7. The caller's own target is kept
# ---------------------------------------------------------------------------


def test_an_explicit_target_is_kept() -> None:
    """``run_tests.sh backend/tests/unit`` still runs just that subtree.

    The subtree is split across more than one phase — the modules that
    have to run alone run in a phase of their own — but every target of
    every phase stays inside the subtree the caller named, and the
    phases between them cover all of it. A phase that reached outside
    would run tests the caller did not ask for.
    """
    phases = _phases("backend/tests/unit")
    wanted = _TESTS_ROOT / "unit"
    for phase in phases:
        for target in phase["targets"]:
            assert _is_covered(Path(target), [wanted]), (
                f"the {phase['phase']} phase reaches outside the requested "
                f"subtree: {target}"
            )
    subtree = [
        path for path in _tree_test_files() if _is_covered(path, [wanted])
    ]
    assert subtree, (
        "the requested subtree holds no test file; the check above would "
        "prove nothing."
    )
    owners = _phase_owners(phases, subtree)
    missing = [path for path in subtree if path not in owners]
    assert not missing, (
        f"{len(missing)} test file(s) of the requested subtree are in "
        f"neither phase:\n" + "\n".join(f"  {path}" for path in missing)
    )


def test_a_flag_is_passed_through_to_both_phases() -> None:
    """``-k`` reaches the phases that have tests to filter.

    A flag that only reached the parallel body would filter half the
    tree, which is the same failure as filtering too much: the run
    reports on a set the caller did not ask for.
    """
    phases = _phases("-k", "smoke")
    for phase in phases:
        assert "-k" in phase["argv"], (
            f"the {phase['phase']} phase dropped the caller's ``-k``."
        )
        assert phase["argv"][phase["argv"].index("-k") + 1] == "smoke"


# ---------------------------------------------------------------------------
# 8. A worker that dies does not take the report with it
# ---------------------------------------------------------------------------
#
# The parallel body used to be handed the tree's DIRECTORIES, and a
# directory target is a collection the FILESYSTEM decides: pytest walks
# the directory when the session starts, and it walks it again for every
# worker that joins the session — including the worker that replaces one
# that died.
#
# A worker dies here for a reason that is in the tree: pytest-timeout's
# ``thread`` method ends a test that ran out of its budget with
# ``os._exit(1)``, and that kills the worker the test runs in. The
# replacement worker walks the tree again, and if anything about the tree
# changed in between — a file appeared, an order changed — the collection
# it comes back with is not the collection the session started with.
#
# xdist's ``loadscope`` scheduler answers that difference by refusing the
# replacement worker's collection: it logs the difference and returns
# without registering the worker, so the next work assignment looks the
# worker up in a table it was never entered in. The controller dies with
# an INTERNALERROR, pytest exits 3, and the tree is left half run with no
# report at all — which is what the recorded acceptance attempt of
# 2026-10-28 ran into.
#
# So the parallel body is handed the tree's FILES: the collection is
# decided by the entry point before the run starts, every worker collects
# that same list, and the replacement worker's list is the same list by
# construction.


def test_the_parallel_body_is_handed_the_tree_s_files() -> None:
    """The parallel body's targets are files, not the directories.

    A directory target is a collection the filesystem decides, and the
    filesystem can change its mind while the run is in flight. A file
    target is a decision the entry point made before the run started, and
    nobody can take it back while the run is going.
    """
    phases = _phases()
    parallel = phases[0]
    assert parallel["targets"], "the parallel body has no targets at all."
    directories = [target for target in parallel["targets"] if os.path.isdir(target)]
    assert not directories, (
        f"{len(directories)} of the parallel body's targets are "
        f"directories ({directories[:3]!r}). The collection of a directory "
        "is decided by the filesystem, and the filesystem can change it "
        "while the run is in flight — which is how a worker that dies "
        "leaves the session with no report at all and the tree half run."
    )


def _tree_that_changes_under_the_run(tmp_path: Path) -> Path:
    """A tree whose modules kill the worker they run in, once each.

    Each module writes a test file of its own next to itself and then
    ends the process the way pytest-timeout's ``thread`` method ends a
    test that ran out of its budget: ``os._exit(1)``. The file it wrote
    is the change — the session's collection was made before the file
    existed, and the replacement worker's collection is made after it
    does.

    The sleep is there to keep work in the queue. A replacement worker
    takes a few seconds to come up, and a session that has nothing left
    to hand out shuts it down before the scheduler ever looks it up; the
    failure this is about needs the queue to be non-empty at the moment
    the worker dies.
    """
    tree = tmp_path / "tree"
    tree.mkdir()
    for index in range(3):
        (tree / f"test_pdt_entry_point_{index:02d}.py").write_text(
            "import os\n"
            "import time\n"
            "from pathlib import Path\n"
            "\n"
            "\n"
            "def test_it_crashes_its_worker_once():\n"
            "    here = Path(__file__).parent\n"
            "    marker = here / ('crashed-' + Path(__file__).name + '.marker')\n"
            "    if not marker.exists():\n"
            "        marker.write_text('crashed', encoding='utf-8')\n"
            "        (here / 'test_pdt_entry_point_generated.py').write_text(\n"
            "            'def test_it_was_generated():\\n'\n"
            "            '    assert True\\n',\n"
            "            encoding='utf-8',\n"
            "        )\n"
            "        os._exit(1)\n"
            "    time.sleep(4)\n"
            "    assert True\n",
            encoding="utf-8",
        )
    return tree


def test_a_tree_that_changes_under_the_run_does_not_end_the_session(
    tmp_path: Path,
) -> None:
    """A worker that dies must not take the report with it.

    The run has to end with a report that names the test whose worker
    died, and every other module has to have run. A session that dies
    with an INTERNALERROR ends with neither: pytest exits 3, the tree is
    half run, and the log says nothing about which test failed — which is
    the one thing a gate must not do.
    """
    tree = _tree_that_changes_under_the_run(tmp_path)
    # The run below starts inside this test, so it has to finish inside
    # this test's own timeout. The marker tells the entry point that the
    # run is an inner one: an inner run is stopped sooner when it says
    # nothing, so a session that lost its report does not eat the whole
    # timeout of the test that started it.
    proc = _run_entry_point(
        "-v", "-n", "2", str(tree),
        env={"PDT_RUN_TESTS_INSIDE": "1"},
        dry_run=False,
    )
    assert "INTERNALERROR" not in proc.stdout + proc.stderr, (
        "the session ended with an INTERNALERROR — pytest's own answer to a "
        "session that cannot decide — and a run like that leaves the tree "
        "half run with no report at all.\n"
        f"stdout:\n{proc.stdout[-4000:]}\nstderr:\n{proc.stderr[-4000:]}"
    )
    assert proc.returncode == 1, (
        f"the run exited {proc.returncode}. The module that killed its "
        "worker failed, so the run has to say so — a run that ends "
        "without a verdict is not a verdict.\n"
        f"stdout:\n{proc.stdout[-4000:]}\nstderr:\n{proc.stderr[-4000:]}"
    )
    for index in range(3):
        module = f"test_pdt_entry_point_{index:02d}.py"
        assert module in proc.stdout, (
            f"{module} did not run. The tree has to run to the end: a run "
            "that stops halfway has not run the tree.\n"
            f"stdout:\n{proc.stdout[-4000:]}"
        )


def test_the_run_after_an_internal_error_repeats_the_phase_exactly(
    tmp_path: Path,
) -> None:
    """The run that follows an INTERNALERROR is the same run.

    Exit code 3 is pytest's INTERNALERROR: the session itself died and no
    report was written. The phase used to run again with the worker
    replacement turned off (``--max-worker-restart=0``), which ends the
    session at the first worker death: the report names the test whose
    worker died, and every test queued behind it never runs. A run like
    that is not the tree — it is a part of the tree, and its exit code
    (1, "a phase failed") does not say so.

    So the phase runs again exactly as it ran the first time. The tree can
    finish; and if it cannot, the second run ends the way the first one
    did and the gate says "inconclusive" instead of "failed".
    """
    record = tmp_path / "invocations.txt"
    counts = tmp_path / "counts.txt"
    stub = tmp_path / "pytest_stub.sh"
    stub.write_text(
        "#!/bin/sh\n"
        "count=0\n"
        'if [ -f "$PDT_STUB_COUNT_FILE" ]; then\n'
        '    count=$(cat "$PDT_STUB_COUNT_FILE")\n'
        "fi\n"
        "count=$((count + 1))\n"
        'printf \'%s\' "$count" > "$PDT_STUB_COUNT_FILE"\n'
        "printf '%s\\n' \"$@\" >> \"$PDT_STUB_ARGV_RECORD\"\n"
        "printf -- '---\\n' >> \"$PDT_STUB_ARGV_RECORD\"\n"
        'if [ "$count" -eq 1 ]; then exit 3; fi\n'
        "exit 0\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "test_pdt_entry_point_one.py").write_text(
        "def test_it_passes():\n"
        "    assert True\n",
        encoding="utf-8",
    )
    proc = _run_entry_point(
        str(tree),
        env={
            "PYTEST_BIN": str(stub),
            "PDT_STUB_ARGV_RECORD": str(record),
            "PDT_STUB_COUNT_FILE": str(counts),
        },
        dry_run=False,
    )
    assert proc.returncode == 0, (
        f"the run exited {proc.returncode}; the second run passed, so the "
        "run has to say so.\n"
        f"stdout:\n{proc.stdout[-4000:]}\nstderr:\n{proc.stderr[-4000:]}"
    )
    invocations = [
        block for block in record.read_text(encoding="utf-8").split("---\n")
        if block.strip()
    ]
    assert len(invocations) == 2, (
        f"the phase ran {len(invocations)} time(s); it runs once, and once "
        "more when the first run ended without a report."
    )
    assert invocations[0] == invocations[1], (
        "the run that follows an INTERNALERROR is not the run that "
        "failed:\n"
        f"first:  {invocations[0]!r}\nsecond: {invocations[1]!r}"
    )


def test_a_dead_worker_does_not_cost_the_phase_its_report(
    tmp_path: Path,
) -> None:
    """A worker that dies must not take the phase's report with it.

    The tree's modules kill the worker they run in, the way
    pytest-timeout's ``thread`` method kills a test that ran out of its
    budget.  xdist's ``loadscope`` scheduler answers a dead worker by
    re-queuing the work units that worker held — including the unit
    whose tests have all been reported already.  A unit like that is
    handed to the replacement worker with nothing left in it: the worker
    reports nothing back, and the session waits forever for a report
    that is never coming.  The phase is then killed by the runner's
    watchdog, the tree is left half run, and the log says nothing about
    which test failed.

    So the phase has to end with a report.  A phase that loses its
    report has not run the tree, and the run that follows it is the run
    that decides — the report of the run that lost its report is the
    report nobody reads.

    The worker count is one on purpose: with one worker the work unit
    that is re-queued empty is the one the dead worker had finished,
    and the session waits for a report that cannot come.  With more
    workers the empty unit may be handed to a worker that has other
    work to do, and the session survives by accident.

    The distribution mode is the one the gate runs with.  The
    ``loadscope`` scheduler keeps every test of a module together, so
    the module that dies is a whole work unit — and a work unit whose
    tests have all been reported already is re-queued as it is, empty.
    The ``load`` scheduler hands out single tests and re-queues only
    the ones that have not run, so it does not lose the report.
    """
    tree = tmp_path / "tree"
    tree.mkdir()
    # The module that runs first holds two tests, so the worker that
    # runs it holds a work unit whose tests are all reported already
    # by the time it dies in the module that runs next.
    (tree / "test_pdt_entry_point_00.py").write_text(
        "def test_it_passes_first():\n"
        "    assert True\n"
        "\n"
        "\n"
        "def test_it_passes_second():\n"
        "    assert True\n",
        encoding="utf-8",
    )
    (tree / "test_pdt_entry_point_01.py").write_text(
        "import os\n"
        "import time\n"
        "from pathlib import Path\n"
        "\n"
        "\n"
        "def test_it_kills_its_worker_once():\n"
        "    here = Path(__file__).parent\n"
        "    marker = here / ('killed-' + Path(__file__).name + '.marker')\n"
        "    if not marker.exists():\n"
        "        marker.write_text('killed', encoding='utf-8')\n"
        "        os._exit(1)\n"
        "    time.sleep(1)\n"
        "    assert True\n",
        encoding="utf-8",
    )
    (tree / "test_pdt_entry_point_02.py").write_text(
        "def test_it_passes_last():\n"
        "    assert True\n",
        encoding="utf-8",
    )
    proc = _run_entry_point(
        "-v", "-n", "1", "--dist", "loadscope", str(tree),
        env={
            "PDT_RUN_TESTS_INSIDE": "1",
            "PDT_NESTED_IDLE_LIMIT_SECONDS": "45",
        },
        dry_run=False,
    )
    output = proc.stdout + proc.stderr
    assert "stopped reporting" not in output, (
        "the phase lost its report: the session stopped reporting and the "
        "rest of the tree did not run.  A phase that loses its report says "
        "nothing about which test failed.\n"
        f"stdout:\n{proc.stdout[-4000:]}\nstderr:\n{proc.stderr[-4000:]}"
    )
    assert re.search(r"\d+ failed", output), (
        "the run has to name the failure.  The module that killed its "
        "worker failed, and the report has to say so.\n"
        f"stdout:\n{proc.stdout[-4000:]}\nstderr:\n{proc.stderr[-4000:]}"
    )


# ---------------------------------------------------------------------------
# 6a. A lane hands its phase a command line it can run
# ---------------------------------------------------------------------------
#
# The lanes are the other partition of the same tree: the marker
# expressions instead of the structure. A lane is a run like any other
# run, and it runs its phases through the same bounded runner — so its
# argv has to reach the runner the way the structural phases' argv does.
#
# It did not. The lane handed ``run_phase`` its argv and nothing else,
# and ``run_phase`` reads its third argument as the phase's silence
# budget: the lane's third argument was its TARGET, and the runner
# cannot read a path as a number. Every lane run therefore died with
# ``ValueError: could not convert string to float`` before it ran a
# single test — and the lane is what the CI verification runner asks
# for (``--lane unit``).


def test_a_lane_hands_its_phase_a_command_line_it_can_run(
    tmp_path: Path,
) -> None:
    """A lane runs its phase instead of dying before the first test.

    The stub stands in for pytest, so the test asks one question: does
    the phase get a command line whose first word is a program and whose
    second word is the lane's target?
    """
    record = tmp_path / "argv.txt"
    stub = tmp_path / "pytest_stub.sh"
    stub.write_text(
        "#!/bin/sh\n"
        'printf \'%s\\n\' "$@" >> "$PDT_STUB_ARGV_RECORD"\n'
        "exit 0\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "test_pdt_lane_runs.py").write_text(
        "def test_it_passes():\n"
        "    assert True\n",
        encoding="utf-8",
    )
    proc = _run_entry_point(
        str(tree),
        "--lane",
        "unit",
        env={"PYTEST_BIN": str(stub), "PDT_STUB_ARGV_RECORD": str(record)},
        dry_run=False,
    )
    assert proc.returncode == 0, (
        f"the lane run exited {proc.returncode}; a lane that cannot hand "
        "its phase a command line is a lane that runs nothing.\n"
        f"stdout:\n{proc.stdout[-4000:]}\nstderr:\n{proc.stderr[-4000:]}"
    )
    assert record.exists(), (
        "the lane never ran a phase. The lane's phases are runs like any "
        "other run.\n"
        f"stdout:\n{proc.stdout[-4000:]}\nstderr:\n{proc.stderr[-4000:]}"
    )
    argv = record.read_text(encoding="utf-8").splitlines()
    assert str(tree) in argv, (
        f"the phase did not get the lane's target:\n{argv!r}"
    )
    assert "-n" in argv, (
        f"the lane's phase lost its worker count:\n{argv!r}"
    )
    first_flag = next(
        index for index, arg in enumerate(argv) if arg.startswith("-")
    )
    assert argv.index(str(tree)) < first_flag, (
        "the lane's target has to come before the lane's flags: a command "
        "line that names a flag before its target is a command line pytest "
        f"reads differently.\n{argv!r}"
    )


# ---------------------------------------------------------------------------
# 6b. A phase that is still collecting is not a phase that lost its report
# ---------------------------------------------------------------------------
#
# A phase that is still collecting says nothing at all: every worker of
# an xdist session collects the whole list of targets, so the tree's
# collection is paid once per worker and takes minutes on a loaded
# machine. That silence is not the silence of a session that lost its
# report — the runner's bound for the second is what keeps a stalled
# session from being reported as a passing one, and it is far shorter
# than the collection of a tree of this size.
#
# So the two silences get two bounds: a short one for a phase that is
# running tests, and a long one for a phase that is still collecting.


def test_a_collecting_phase_gets_a_longer_silence_budget(
    tmp_path: Path,
) -> None:
    """Collecting is not running, and the two do not get the same bound.

    The tree's collection is slow, and a phase that is collecting has
    said nothing about its tests. A runner that cannot tell the two
    silences apart either stops a collection that is about to finish, or
    lets a session that has lost its report run until the whole budget
    is gone.
    """
    tree = tmp_path / "slow-collection"
    tree.mkdir()
    # The conftest is imported while the tree is collected, so the
    # collection is silent for as long as the sleep lasts.
    (tree / "conftest.py").write_text(
        "import time\n"
        "\n"
        "time.sleep(6)\n",
        encoding="utf-8",
    )
    (tree / "test_pdt_slow_collection.py").write_text(
        "def test_it_passes():\n"
        "    assert True\n",
        encoding="utf-8",
    )
    proc = _run_entry_point(
        str(tree),
        env={
            "PDT_COLLECT_IDLE_LIMIT_SECONDS": "2",
            # A run that starts inside another run gets the nested run's
            # bounds — that is what keeps a nested run inside the timeout
            # of the test that started it. The bounds this test asks for
            # are the ones under test, so the nested run is told that it
            # is not nested: without that, the collect bound asked for
            # here is the nested one, and the phase is never stopped by
            # it.
            "PDT_RUN_TESTS_INSIDE": "0",
        },
        dry_run=False,
    )
    output = proc.stdout + proc.stderr
    assert proc.returncode != 0, (
        "the phase was given two seconds of silence while it was still "
        "collecting, and it was supposed to be stopped by that bound — a "
        "run that ignores the bound cannot tell a collection from a "
        "session that lost its report.\n"
        f"stdout:\n{proc.stdout[-4000:]}\nstderr:\n{proc.stderr[-4000:]}"
    )
    assert "stopped reporting after 2" in output, (
        "the phase did not report the silence it was stopped by:\n"
        f"{output[-4000:]}"
    )

