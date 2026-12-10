"""The pre-fix rejection of the ``refiner_15`` fixture is recorded, and it
is still reproducible.

Why this file exists
--------------------

The dependency-graph convergence change makes a dependency edge that names
a split parent resolve to that parent's children.  The fixture is the
artifact the change is aimed at: 49 candidate tasks in which the parent id
``15`` was split into ``15-1``..``15-4`` while eleven downstream tasks kept
naming the removed parent.

A change like that is only worth making if the input it was aimed at was
refused *before*, for the reason the accident recorded.  "Before" has to
be a fact and not a recollection, so this file does two things:

* it checks the committed report (``tests/fixtures/refiner_15/
  baseline_evidence.md``) against the provenance metadata -- the commit
  the fixture was captured against, and the eleven dangling edges the
  provenance lists; and
* it **re-runs** the replay, in a detached worktree of the pre-fix commit,
  and requires the report it produces to be the committed report byte for
  byte.

The second half is what keeps the first half honest.  A committed report
that nobody re-derives is a story; the runner
(``tests/fixtures/refiner_15/baseline_runner.py``) is the machine that
tells the story apart from the fact.  The re-run also pins the runner's
exit-code contract: it exits ``0`` only when the pre-fix code refused the
fixture with ``DanglingTaskDependency`` and exactly eleven pairs.

The two halves are kept apart on purpose
-----------------------------------------
The first half reads two files that are in the tree: the committed report
and the committed provenance.  The second half needs the pre-fix commit,
and CI checks out shallow, so the commit is not in the clone there.  So
the first half is not allowed to depend on the second one -- an assertion
gated on a commit the clone may not have is an assertion that does not
run where it matters most.  The runner fetches the one commit it needs
from ``origin``, which is what keeps the second half running in CI too,
but the first half does not lean on that.

What this file cannot see
-------------------------

The replay proves that the pre-fix commit refuses this input.  It does not
prove that refusing it was the *right* behaviour, and it does not prove
anything about the post-fix code -- that is the E1/E2 half of the same
decision point, and it lives in its own module.  The runner is also
deliberately blind to the checkout it is pointed at: it reports what the
baseline did, and the comparison against the provenance is made here.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

#: ``backend/`` -- the directory the runner is invoked from, and the root
#: of the importable ``tests`` package.
BACKEND_DIR = Path(__file__).resolve().parents[2]

#: The repository root, one level above ``backend/``.
REPO_ROOT = BACKEND_DIR.parent

#: The vendored fixture directory.
FIXTURE_DIR = BACKEND_DIR / "tests" / "fixtures" / "refiner_15"

#: The vendored candidate list.
FIXTURE_PATH = FIXTURE_DIR / "refiner_15.json"

#: The provenance metadata that travels with it.
PROVENANCE_PATH = FIXTURE_DIR / "provenance.json"

#: The committed evidence report the runner produces.
REPORT_PATH = FIXTURE_DIR / "baseline_evidence.md"

#: The runner that produces it.
RUNNER_PATH = FIXTURE_DIR / "baseline_runner.py"

#: The eleven dangling edges the pre-fix code reports.  Read from the
#: provenance rather than restated, so the two cannot drift.
EXPECTED_PAIRS = [
    (str(task), str(dep))
    for task, dep in json.loads(
        PROVENANCE_PATH.read_text(encoding="utf-8")
    )["dangling_edges"]
]

#: The exception the pre-fix code raises for those edges.
EXPECTED_EXCEPTION = "DanglingTaskDependency"

#: The edge the accident report names first.
REPRESENTATIVE_EDGE = ("18", "15")

# The worktree helpers live in the runner module: the runner owns the
# contract for how a baseline checkout is created and destroyed, and a
# second copy of that contract in the test would be a second place to
# forget it.  The import path is the namespace sub-package the runner
# lives in -- ``tests/fixtures/refiner_15/`` carries no ``__init__.py``.
from tests.fixtures.refiner_15 import baseline_runner  # noqa: E402
from tests.fixtures.refiner_15.baseline_runner import (  # noqa: E402
    create_baseline_worktree,
    remove_baseline_worktree,
)


#: The report line that states whether the replay ran against the commit
#: the fixture was captured against.
MATCHES_LINE = "- baseline matches the captured commit: yes"


def _reported_baseline_head(report: str) -> str:
    """Return the commit the report says the baseline checkout sat on.

    The report carries two commit-ish lines: one the runner copied out of
    the provenance, and one it read off the checkout with ``git rev-parse``.
    This reads the second one -- the *observed* one -- because a report
    that quotes the input back at itself proves nothing.
    """
    for line in report.splitlines():
        if line.startswith("- baseline checkout HEAD:"):
            parts = line.split("`")
            if len(parts) >= 2:
                return parts[1]
    raise AssertionError(
        "the report does not carry a '- baseline checkout HEAD:' line"
    )


def _run_runner(fixture: Path, baseline_root: Path, out: Path, provenance=None):
    """Run the baseline replay in its own process.

    A separate process is not a preference here: importing the baseline's
    ``task_manager`` into the process that runs this suite would leave the
    baseline's modules in ``sys.modules`` for every later test in the
    session.

    ``provenance`` is passed explicitly for a derived fixture: the runner
    looks for the provenance file next to the fixture it is given, and a
    fixture written into a temporary directory has no neighbour.
    """
    command = [
        sys.executable,
        str(RUNNER_PATH),
        "--fixture",
        str(fixture),
        "--baseline-root",
        str(baseline_root),
        "--out",
        str(out),
    ]
    if provenance is not None:
        command += ["--provenance", str(provenance)]
    return subprocess.run(
        command,
        cwd=str(BACKEND_DIR),
        capture_output=True,
        text=True,
    )


@pytest.fixture(scope="module")
def baseline_replay(tmp_path_factory):
    """Replay the fixture against the pre-fix commit, once, for the module.

    The detached worktree is created at a unique path under the test's own
    temporary directory and is removed when the module is done -- the
    removal runs even when the replay failed, so a red run does not leave
    a checkout behind in the repository's worktree registry.  The main
    checkout is never written to: ``git worktree add`` registers a second
    working tree and leaves this one alone.

    The pre-fix commit is obtained if the clone does not carry it.  CI
    checks out shallow, and a shallow clone does not have it; the runner
    fetches that one commit from ``origin``.  Only when the commit cannot
    be obtained at all does this skip -- the assertions that do not need
    a replay are not gated on it.
    """
    parent = tmp_path_factory.mktemp("refiner15-baseline")
    provenance = json.loads(PROVENANCE_PATH.read_text(encoding="utf-8"))
    base_commit = provenance["base_commit"]

    if not baseline_runner.ensure_commit_available(REPO_ROOT, base_commit):
        pytest.skip(
            f"the pre-fix commit {base_commit} is not in this clone and could "
            "not be fetched from origin; the replay cannot be re-derived here"
        )

    worktree = create_baseline_worktree(REPO_ROOT, base_commit, parent)
    out_path = parent / "baseline_evidence.md"
    try:
        completed = _run_runner(FIXTURE_PATH, worktree, out_path)
        report = (
            out_path.read_text(encoding="utf-8") if out_path.is_file() else ""
        )
        yield SimpleNamespace(
            returncode=completed.returncode,
            stdout=completed.stdout,
            stderr=completed.stderr,
            report=report,
            worktree=worktree,
        )
    finally:
        remove_baseline_worktree(REPO_ROOT, worktree)


@pytest.mark.e2e
def test_baseline_rejection_is_recorded() -> None:
    """The committed report records the refusal, and names the commit it saw.

    Two things are asserted here and neither is the other's echo: the
    report **names the exception** the pre-fix code raised, and it **names
    the commit** the fixture was captured against.  The commit is read
    from the provenance rather than restated, so a report that drifted to
    a different commit is caught instead of agreeing with itself.

    Both inputs are files in this tree, so this assertion holds wherever
    the tree is checked out -- including the shallow clone CI makes.
    """
    committed = REPORT_PATH.read_text(encoding="utf-8")
    provenance = json.loads(PROVENANCE_PATH.read_text(encoding="utf-8"))
    base_commit = provenance["base_commit"]

    assert EXPECTED_EXCEPTION in committed, (
        f"the committed report does not name the {EXPECTED_EXCEPTION} the "
        "pre-fix code raised"
    )
    assert base_commit in committed, (
        "the committed report does not name the commit the fixture was "
        "captured against"
    )

    # The commit the replay *ran against* is the one the report read off
    # the checkout; the commit the fixture was *captured against* is the
    # one the provenance names.  Pinning the two together is the point:
    # a report that quotes the provenance back at itself would satisfy
    # the two assertions above even if the replay had run against some
    # other tree entirely.
    assert _reported_baseline_head(committed) == base_commit, (
        "the report says the baseline checkout sat on a different commit "
        "than the one the fixture was captured against"
    )
    assert MATCHES_LINE in committed, (
        "the report does not state that the replay ran against the commit "
        "the fixture was captured against"
    )


@pytest.mark.e2e
def test_evidence_names_all_eleven_edges() -> None:
    """Every dangling edge the provenance lists is named in the report.

    The list is read from the provenance, so the report cannot agree with
    the provenance by being written from the same constant twice: a pair
    that the pre-fix code did not actually report is missing from the
    report, and this is where that shows up.

    Both inputs are files in this tree, so this assertion holds wherever
    the tree is checked out -- including the shallow clone CI makes.
    """
    committed = REPORT_PATH.read_text(encoding="utf-8")

    assert len(EXPECTED_PAIRS) == 11, (
        "the provenance records eleven dangling edges; the fixture drifted"
    )
    for task, dependency in EXPECTED_PAIRS:
        edge = f"{task} -> {dependency}"
        assert edge in committed, (
            f"the committed report does not name the dangling edge {edge}"
        )

    assert REPRESENTATIVE_EDGE in EXPECTED_PAIRS
    assert f"{REPRESENTATIVE_EDGE[0]} -> {REPRESENTATIVE_EDGE[1]}" in committed


@pytest.mark.e2e
def test_the_replay_agrees_with_the_committed_report(baseline_replay) -> None:
    """The replay saw what the committed report says it saw.

    The committed report is a file; this is the other half of the
    evidence -- the pre-fix code really did refuse this input with this
    exception and these eleven edges.  The replay is what turns the
    report from a claim into a re-derivation, so its verdict is compared
    against the committed copy here.
    """
    provenance = json.loads(PROVENANCE_PATH.read_text(encoding="utf-8"))
    base_commit = provenance["base_commit"]

    assert EXPECTED_EXCEPTION in baseline_replay.report, (
        "the replay did not raise the exception the committed report names"
    )
    assert base_commit in baseline_replay.report, (
        "the replay did not run against the commit the committed report names"
    )
    assert _reported_baseline_head(baseline_replay.report) == base_commit, (
        "the replay ran against a different commit than the one the fixture "
        "was captured against"
    )
    assert MATCHES_LINE in baseline_replay.report, (
        "the replay's report does not state that it ran against the commit "
        "the fixture was captured against"
    )
    for task, dependency in EXPECTED_PAIRS:
        edge = f"{task} -> {dependency}"
        assert edge in baseline_replay.report, (
            f"the replay did not report the dangling edge {edge}"
        )


@pytest.mark.e2e
def test_the_committed_report_is_what_the_runner_reproduces(
    baseline_replay,
) -> None:
    """Re-running the runner yields the committed report, byte for byte.

    The report is the acceptance evidence, so it has to be the output of
    the runner rather than a document somebody typed.  Comparing the two
    byte for byte also pins the runner's exit-code contract: the runner
    exits ``0`` only when the pre-fix code refused the fixture with
    ``DanglingTaskDependency`` and exactly eleven pairs, and this is the
    only assertion in the file that checks the exit code itself.
    """
    assert baseline_replay.returncode == 0, (
        "the baseline runner did not exit 0.\n"
        f"stdout:\n{baseline_replay.stdout}\n"
        f"stderr:\n{baseline_replay.stderr}"
    )

    committed = REPORT_PATH.read_text(encoding="utf-8")
    assert baseline_replay.report == committed, (
        "the report the runner just produced is not the committed report; "
        "the committed copy has to be the runner's own output"
    )


@pytest.mark.e2e
def test_the_runner_refuses_an_input_without_the_eleven_edges(
    baseline_replay, tmp_path
) -> None:
    """The exit-code rule is load-bearing: drop the edges and it exits 1.

    Without this, "exit 0 on eleven pairs" could be a runner that exits 0
    whatever happens.  The derived input removes the eleven ``-> 15``
    edges from the fixture -- the same removal the provenance's
    ``serialized_patch`` describes -- so the pre-fix code has nothing
    dangling to report and the runner has to refuse to call that a pass.
    """
    payload = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    dangling = {task for task, _ in EXPECTED_PAIRS}
    for row in payload["updated_tasks"]:
        if row["id"] in dangling:
            row["depends_on"] = [
                dep for dep in (row.get("depends_on") or []) if dep != "15"
            ]
    derived = tmp_path / "refiner_15_without_the_parent.json"
    derived.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    out_path = tmp_path / "baseline_evidence.md"
    completed = _run_runner(
        derived,
        baseline_replay.worktree,
        out_path,
        provenance=PROVENANCE_PATH,
    )

    assert completed.returncode == 1, (
        "the runner exited 0 for an input that carries none of the eleven "
        "dangling edges; its exit code is not tied to the verdict"
    )
    derived_report = out_path.read_text(encoding="utf-8")
    assert "- pairs: none (0 pairs)" in derived_report, (
        "the derived input still produced dangling edges; the derivation "
        "did not remove the eleven it was meant to"
    )


@pytest.mark.e2e
def test_the_replay_leaves_the_input_untouched(baseline_replay) -> None:
    """The replay reads the fixture; it does not write into this checkout.

    The baseline checkout is read, and the report is written to the path
    the caller chose -- but the checkout under review is not written to.
    A replay that rewrote its own input would make every later assertion
    in the session meaningless, so the input's bytes are pinned here
    against the hash the provenance recorded at capture time.
    """
    provenance = json.loads(PROVENANCE_PATH.read_text(encoding="utf-8"))
    digest = hashlib.sha256(FIXTURE_PATH.read_bytes()).hexdigest()

    assert digest == provenance["vendored_sha256"], (
        "the vendored fixture changed; the replay is supposed to read it, "
        "not rewrite it"
    )


@pytest.mark.e2e
def test_the_required_assertions_hold_without_a_baseline_checkout() -> None:
    """The two required assertions must not depend on a replay.

    They pin the committed report against the committed provenance, and
    both of those are files in this tree -- so neither can be contingent
    on the pre-fix commit being reachable.  That matters because CI
    checks out shallow: the commit the fixture was captured against is
    not in the clone there, and an assertion that is gated on it is an
    assertion that never runs where the gate matters most.

    So the two assertions are called here with nothing but the tree they
    read.  If either of them grew a dependency on the replay, this call
    stops being callable and the suite says so.
    """
    test_baseline_rejection_is_recorded()
    test_evidence_names_all_eleven_edges()


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    """Run a git command in *cwd* and insist that it worked."""
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def _commit(repo: Path, message: str) -> str:
    """Commit whatever is in the work tree and return the commit's sha."""
    _git(
        repo,
        "-c",
        "user.email=baseline@example.invalid",
        "-c",
        "user.name=Baseline Replay",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        message,
    )
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


@pytest.mark.e2e
def test_a_shallow_clone_can_still_reach_the_pre_fix_commit(tmp_path) -> None:
    """A clone that lacks the commit can obtain it, so the replay is real.

    CI checks out with the default ``fetch-depth: 1``, so the commit the
    fixture was captured against is simply not there -- the replay would
    have nothing to check out.  The runner's answer is to fetch that one
    commit from ``origin`` by its sha, which a shallow clone can do: the
    server hands over the single object and its tree, and a detached
    worktree can then be made of it.

    The scratch repository below is shaped like that clone -- one commit
    deep, with an older commit out of reach -- so the fetch is exercised
    for real rather than described.
    """
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    old_commit = _commit(origin, "the pre-fix commit")
    _commit(origin, "a later commit")

    shallow = tmp_path / "shallow"
    _git(tmp_path, "clone", "-q", "--depth", "1", f"file://{origin}", str(shallow))

    assert not baseline_runner.commit_is_present(shallow, old_commit), (
        "the shallow clone is supposed to be unable to see the older commit; "
        "if it can, this test is not exercising the shallow case at all"
    )

    assert baseline_runner.ensure_commit_available(shallow, old_commit), (
        "the runner could not obtain the pre-fix commit in a shallow clone; "
        "the replay would silently degrade to a skip"
    )
    assert baseline_runner.commit_is_present(shallow, old_commit), (
        "the runner reported success but the commit is still not in the clone"
    )
