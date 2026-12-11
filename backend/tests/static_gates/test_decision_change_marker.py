"""The decision-change marker gate: an unmarked protected change must fail.

Why this file exists
--------------------
``backend/tests/golden/`` holds the snapshots of what the user actually
sees, and ``backend/plan_visibility.py`` is the one place that decides
which plans are visible at all.  A change to either of them changes what
the product *says*, and the material asks for such a change to carry
``decision-change: <id>`` — the id of the decision it answers — so that
a reader of the history can tell which decision moved.

Nothing enforced that, so the requirement was a sentence in a document
rather than a rule: an unmarked change to a golden could land and CI
would be green, and the history would not say which decision it belonged
to.  ``scripts/check_decision_change_marker.py`` is the rule; this file is
what proves the rule has teeth.

Each case below builds a *throwaway* git repository — its own commits,
its own history — and runs the real script over it.  Nothing is borrowed
from this repository's history on purpose: a gate that can only be
demonstrated against the history of the branch that wrote it is a gate
whose verdict is a coincidence of that branch.

The four cases are the four answers the gate has to give:

* a protected change with no marker is refused;
* the same change with a marker is accepted;
* a file that did not exist before is accepted (the pure-addition
  exemption — otherwise the commit that *creates* a golden would lock
  itself out);
* a change to an unprotected path is accepted whatever its message says.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
import yaml

#: The repository root — three levels up from ``backend/tests/static_gates/``.
REPO_ROOT = Path(__file__).resolve().parents[3]

#: The script under test.  A gate that is not in the repository is a gate
#: that cannot be run, and a test that cannot run is a test that cannot
#: fail.
GATE_SCRIPT = REPO_ROOT / "scripts" / "check_decision_change_marker.py"

#: The protected directory: every file under it is a snapshot of the
#: user-visible surface.
GOLDEN_DIR = "backend/tests/golden"

#: The protected module: the single place that decides which plans are
#: visible.
VISIBILITY_MODULE = "backend/plan_visibility.py"

#: The workflow the gate is wired into.  The leading dot is part of the
#: path — ``github/workflows/ci.yml`` is a different path, and it is not
#: a file in this repository.
WORKFLOW = ".github/workflows/ci.yml"


def _git(repo: Path, *args: str) -> str:
    """Run ``git`` inside ``repo`` and return its stdout.

    ``core.hooksPath`` is pointed at ``/dev/null`` and signing is turned
    off, so that a hook installed on this machine — or a key it happens
    to have — cannot make a commit in the throwaway repository fail.  A
    commit that could not be made would read as a gate that refused the
    change, and this file is about the gate's behaviour.
    """
    result = subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=str(repo),
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed in {repo.name}: {result.stderr.strip()}"
        )
    return result.stdout


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    """A throwaway git repository with no history borrowed from this one."""
    path = tmp_path / "gate-repo"
    path.mkdir()
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "gate@example.invalid")
    _git(path, "config", "user.name", "Decision Change Gate")
    return path


def _write(repo: Path, relative: str, text: str) -> None:
    """Write ``text`` to ``relative`` inside ``repo``."""
    target = repo / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _commit(repo: Path, message: str) -> str:
    """Commit everything in ``repo`` and return the new commit's sha."""
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD").strip()


def _run_gate(
    repo: Path,
    base: str,
    head: str,
    body_file: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run the gate over ``base..head`` inside ``repo``."""
    argv = [
        sys.executable,
        str(GATE_SCRIPT),
        "--base",
        base,
        "--head",
        head,
        "--root",
        str(repo),
    ]
    if body_file is not None:
        argv += ["--body-file", str(body_file)]
    return subprocess.run(argv, check=False, capture_output=True, text=True)


# ---------------------------------------------------------------------------
# The four answers the gate has to give
# ---------------------------------------------------------------------------


def test_unmarked_golden_change_is_rejected(repo: Path) -> None:
    """A golden that changes without the marker is refused.

    The golden existed before the change, so the change is a *modification*
    of a decision's appearance — exactly the case the marker exists for.
    The gate has to say which path it refused, because "something in
    ``backend/tests/golden/`` is wrong" is not something a reader of a CI
    log can act on.
    """
    _write(repo, f"{GOLDEN_DIR}/detail.json", '{"sections": []}\n')
    base = _commit(repo, "test: add the detail golden")
    _write(repo, f"{GOLDEN_DIR}/detail.json", '{"sections": ["plan"]}\n')
    head = _commit(repo, "test: change the detail golden")

    result = _run_gate(repo, base, head)

    assert result.returncode == 1, (
        f"the gate exited {result.returncode} for a golden change with no "
        f"marker; stdout:\n{result.stdout}\nstderr:\n{result.stderr}\n"
        f"An unmarked change to a decision's appearance has to be refused — "
        f"otherwise the requirement is a sentence nobody checks."
    )
    assert f"{GOLDEN_DIR}/detail.json" in result.stderr, (
        f"the gate refused the change but did not name the path; stderr:\n"
        f"{result.stderr}\n"
        f"A refusal that does not say which path it refused is not a "
        f"refusal a reader can act on."
    )
    assert "decision-change" in result.stderr, (
        f"the gate's refusal does not say what was missing; stderr:\n"
        f"{result.stderr}\n"
        f"The missing marker is the whole reason the gate exists."
    )


def test_marked_golden_change_is_accepted(repo: Path) -> None:
    """The same change, carrying the marker, is accepted.

    The marker lives in the commit message's body, which is where a
    trailer belongs: the subject line says *what* changed, the body says
    which decision it answers.
    """
    _write(repo, f"{GOLDEN_DIR}/detail.json", '{"sections": []}\n')
    base = _commit(repo, "test: add the detail golden")
    _write(repo, f"{GOLDEN_DIR}/detail.json", '{"sections": ["plan"]}\n')
    head = _commit(
        repo,
        "test: change the detail golden\n\ndecision-change: G5-3",
    )

    result = _run_gate(repo, base, head)

    assert result.returncode == 0, (
        f"the gate refused a golden change that carries the marker; "
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}\n"
        f"A gate that refuses a marked change is not a gate, it is an "
        f"obstacle — and the marker is exactly what it asks for."
    )


def test_pure_addition_is_exempt(repo: Path) -> None:
    """A golden that did not exist before needs no marker.

    This is the exemption that keeps the gate from locking itself out:
    the commit that *creates* the first golden would otherwise be an
    unmarked change to a protected path, and the branch could never
    introduce one.  The rule is about *changing* a decision's appearance,
    and a file that was not there has no appearance to change.
    """
    _write(repo, "frontend/app.js", "// app\n")
    base = _commit(repo, "test: add the frontend")
    _write(repo, f"{GOLDEN_DIR}/sidebar.json", '{"rows": []}\n')
    head = _commit(repo, "test: add the sidebar golden")

    result = _run_gate(repo, base, head)

    assert result.returncode == 0, (
        f"the gate refused the commit that *created* a golden; stdout:\n"
        f"{result.stdout}\nstderr:\n{result.stderr}\n"
        f"A file that did not exist before cannot be a changed decision — "
        f"without this exemption the first golden could never be added."
    )


def test_unprotected_change_needs_no_marker(repo: Path) -> None:
    """A change outside the protected paths needs no marker.

    The gate has to be about the paths it protects and nothing else.  A
    gate that asked for a marker on every commit in the repository would
    be a gate whose marker says nothing, because it would be carried by
    changes that answer no decision at all.
    """
    _write(repo, "frontend/app.js", "// app\n")
    base = _commit(repo, "test: add the frontend")
    _write(repo, "frontend/app.js", "// app v2\n")
    head = _commit(repo, "test: change the frontend")

    result = _run_gate(repo, base, head)

    assert result.returncode == 0, (
        f"the gate refused a change to an unprotected path; stdout:\n"
        f"{result.stdout}\nstderr:\n{result.stderr}\n"
        f"The marker is about decisions, and a change to the frontend "
        f"answers none."
    )


def test_the_pull_request_body_can_carry_the_marker(
    repo: Path, tmp_path: Path
) -> None:
    """The pull request body is a second place the marker can live.

    The decision an author is answering is often written in the pull
    request's description rather than in the message of a commit that was
    amended three times since.  The gate reads the body from a file, so
    that CI can hand it the body without putting it on a command line
    where a quote in it would become part of the command.
    """
    _write(repo, f"{GOLDEN_DIR}/detail.json", '{"sections": []}\n')
    base = _commit(repo, "test: add the detail golden")
    _write(repo, f"{GOLDEN_DIR}/detail.json", '{"sections": ["plan"]}\n')
    head = _commit(repo, "test: change the detail golden")

    body = tmp_path / "pr-body.txt"
    body.write_text(
        "This answers the sidebar decision.\n\ndecision-change: G5-3\n",
        encoding="utf-8",
    )

    result = _run_gate(repo, base, head, body_file=body)

    assert result.returncode == 0, (
        f"the gate refused a golden change whose pull request body carries "
        f"the marker; stdout:\n{result.stdout}\nstderr:\n{result.stderr}\n"
        f"The body is a source of the marker, so a body that carries it "
        f"has to satisfy the gate."
    )


# ---------------------------------------------------------------------------
# The paths the gate names
# ---------------------------------------------------------------------------


def test_the_paths_the_gate_names_are_real_and_unique() -> None:
    """Every path this gate and this file name really exists, once.

    A gate that protects a path nothing has is a gate that protects
    nothing, and it reads as coverage.  The workflow path is spelled
    with its leading dot on purpose: ``github/workflows/ci.yml`` is a
    different path, and it is not a file in this repository — which is
    what a path that lost its dot would silently become.
    """
    assert GATE_SCRIPT.is_file(), (
        f"{GATE_SCRIPT} does not exist, so there is no gate to run"
    )
    assert (REPO_ROOT / GOLDEN_DIR).is_dir(), (
        f"{GOLDEN_DIR} is not a directory in this repository, so the "
        f"protected path protects nothing"
    )
    assert (REPO_ROOT / VISIBILITY_MODULE).is_file(), (
        f"{VISIBILITY_MODULE} is not a file in this repository, so the "
        f"protected path protects nothing"
    )
    assert (REPO_ROOT / WORKFLOW).is_file(), (
        f"{WORKFLOW} is not a file in this repository, so the gate has no "
        f"workflow to be wired into"
    )
    assert WORKFLOW.startswith("."), (
        f"{WORKFLOW} has lost its leading dot — 'github/workflows/ci.yml' "
        f"is a different path, and it is not a file in this repository"
    )

    named = (GOLDEN_DIR, VISIBILITY_MODULE, WORKFLOW)
    assert len(set(named)) == len(named), (
        f"a path is listed twice in {named!r}; a list that names the same "
        f"path twice says the path twice and checks it once"
    )


# ---------------------------------------------------------------------------
# The gate has to be wired into CI
# ---------------------------------------------------------------------------
#
# A gate that is not run by anything is a file in a repository.  The same
# is true of a job that exists but compares the wrong range, or a job
# that is outside the merge gate's ``needs`` — it runs, it fails, and
# nothing closes.  Each of those ways to rot is one assertion below.


#: The job that runs the gate.
MARKER_JOB = "decision-change-marker"

#: The terminal job that decides whether a pull request may merge.
MERGE_GATE_JOB = "merge-gate"


@pytest.fixture(scope="module")
def workflow() -> dict:
    """The workflow, as data."""
    if not (REPO_ROOT / WORKFLOW).is_file():
        pytest.fail(
            f"{WORKFLOW} does not exist; there is no CI to wire the "
            f"decision-change marker gate into"
        )
    import yaml

    return yaml.safe_load((REPO_ROOT / WORKFLOW).read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def jobs(workflow: dict) -> dict:
    """The workflow's jobs."""
    return workflow.get("jobs") or {}


def _needs_of(job: dict) -> list[str]:
    """The job's ``needs:`` as a list.

    GitHub accepts both a scalar and a sequence, so both shapes are
    normalised here — a check that only understood one of them would
    pass on the shape it knows and miss the other.
    """
    needs = job.get("needs")
    if needs is None:
        return []
    if isinstance(needs, str):
        return [needs]
    return [str(name) for name in needs]


class TestTheGateIsWiredIntoCI:
    def test_the_job_exists_and_only_runs_on_pull_requests(self, jobs: dict) -> None:
        """There is a job, and it runs on pull requests.

        The gate compares the pull request's diff against its base, and a
        dispatch or a schedule has no pull request to compare — a job
        scoped to those triggers would either never run (so it gates
        nothing) or run against a diff that is not a pull request's diff
        (so it judges the wrong thing).
        """
        assert MARKER_JOB in jobs, (
            f"ci.yml has no `{MARKER_JOB}` job, so the decision-change "
            f"marker gate never runs in CI. A gate that only runs on the "
            f"machine of the person who wrote it proves nothing to anybody "
            f"else."
        )
        job = jobs[MARKER_JOB]
        condition = str(job.get("if", ""))
        assert "github.event_name == 'pull_request'" in condition, (
            f"the `{MARKER_JOB}` job's `if:` is {condition!r}, which does "
            f"not admit a pull request"
        )
        assert "workflow_dispatch" not in condition, (
            f"the `{MARKER_JOB}` job's `if:` is {condition!r}, which admits "
            f"more than a pull request — a second trigger does not make "
            f"the gate cover more, it makes it judge a diff that is not "
            f"the pull request's"
        )

    def test_the_checkout_is_deep(self, jobs: dict) -> None:
        """The clone holds the base commit and the commit range.

        The gate reads both out of the repository's history, and
        actions/checkout's default (``fetch-depth: 1``) is a shallow
        clone in which neither exists.
        """
        job = jobs[MARKER_JOB]
        checkout = next(
            (
                step
                for step in (job.get("steps") or [])
                if isinstance(step, dict)
                and "actions/checkout" in str(step.get("uses", ""))
            ),
            None,
        )
        assert checkout is not None, (
            f"the `{MARKER_JOB}` job does not check the repository out, so "
            f"the gate has no working tree and no git history to read"
        )
        depth = (checkout.get("with") or {}).get("fetch-depth")
        assert str(depth) == "0", (
            f"the `{MARKER_JOB}` job's checkout has fetch-depth={depth!r}. "
            f"The gate reads the base commit and the commit range out of "
            f"the history, and a depth-1 clone does not hold either."
        )

    def test_the_job_diffs_the_pull_request_against_its_base(self, jobs: dict) -> None:
        """The command names the pull request's base and its head.

        The base is the pull request's own base commit — not
        ``origin/main``, which is a moving ref naming whatever main
        happens to be when the job runs.  The head is the commit the
        pull request proposes.
        """
        job = jobs[MARKER_JOB]
        runs = [
            str(step.get("run", ""))
            for step in (job.get("steps") or [])
            if isinstance(step, dict) and step.get("run")
        ]
        holder = [body for body in runs if "check_decision_change_marker.py" in body]
        assert holder, (
            f"the `{MARKER_JOB}` job does not run "
            f"scripts/check_decision_change_marker.py; the gate is a script "
            f"until something runs it, and a script nobody runs is "
            f"indistinguishable from one that passed"
        )
        body = holder[0]
        assert "--base ${{ github.event.pull_request.base.sha }}" in body, (
            f"the `{MARKER_JOB}` job does not name the pull request's base "
            f"commit; the `run:` body is:\n{body}\n"
            f"Without it the gate measures some other diff than this pull "
            f"request's."
        )
        assert "--head ${{ github.sha }}" in body, (
            f"the `{MARKER_JOB}` job does not name the pull request's head "
            f"commit; the `run:` body is:\n{body}\n"
            f"Without it the gate measures a diff that does not end at the "
            f"change this pull request proposes."
        )

    def test_the_merge_gate_closes_on_it(self, jobs: dict) -> None:
        """A red marker gate blocks the merge.

        A job outside the merge gate's ``needs`` is unmonitored: it
        fails, and nothing closes.  That is the whole reason this
        repository has a terminal merge gate.
        """
        gate = jobs.get(MERGE_GATE_JOB)
        assert gate is not None, (
            f"ci.yml has no `{MERGE_GATE_JOB}` job; without it nothing "
            f"aggregates the pull request's jobs and no failure blocks a "
            f"merge"
        )
        needs = _needs_of(gate)
        assert MARKER_JOB in needs, (
            f"the merge gate needs {needs!r}, which does not include "
            f"`{MARKER_JOB}`. The marker gate would run on every pull "
            f"request and its failure would block nothing — a red gate "
            f"that closes no gate is a gate nobody has to fix."
        )
