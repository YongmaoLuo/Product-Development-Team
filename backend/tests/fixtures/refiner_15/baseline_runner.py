"""Replay the ``refiner_15`` fixture against a pre-fix checkout of this repo.

Why this file exists
--------------------

The dependency-graph convergence change makes a dependency edge that names
a split parent resolve to that parent's children: the fixture's eleven
``-> 15`` edges become edges to ``15-1``..``15-4``.  A change like that
is only worth making if the input it is aimed at was refused before, so
the "before" has to be a fact and not a recollection.

This module is the fact.  It takes a fixture, a checkout of the commit
the fixture was captured against, and reports what that checkout does with
the fixture.  The pre-fix code compares dependency ids literally, so the
eleven edges that name the removed parent ``15`` are dangling, and
``task_manager._ensure_acyclic`` refuses the list with
``DanglingTaskDependency`` -- listing every offending
``<task> -> <missing>`` pair.

How the replay is kept honest
-----------------------------

* The baseline's ``backend/`` and the baseline's repository root go to the
  front of ``sys.path``, and every entry that points inside *this*
  checkout is removed first.  Without that, the code that runs is the code
  that happens to sit next to this file rather than the baseline's.
* The module that was actually imported is recorded in the report, by its
  path relative to the baseline root.  A report that cannot name the file
  it exercised is not evidence about that file.
* The commit the checkout sat on is read back with ``git rev-parse`` and
  compared with the commit the provenance names, and the report states
  whether the two agree.  The report's ``base_commit`` line is copied out
  of the provenance, so on its own it says only what the runner was told;
  the agreement line says what the runner *saw*.
* The runner exits ``0`` only when the pre-fix code raised
  ``DanglingTaskDependency`` with exactly eleven pairs and ``18 -> 15``
  among them.  Any other outcome -- a different exception, a different
  count, no exception at all -- exits ``1``.
* The report is written before the runner exits, whatever the outcome, so
  a refusal is documented rather than silent.
* The commit the fixture was captured against is obtained if the clone
  does not carry it.  CI checks out shallow, and a shallow clone does not
  have the pre-fix commit, so it is fetched from ``origin`` by its sha --
  one commit, not a history.  Without that, the replay would have nothing
  to check out in CI and would quietly stop running there.

This module is imported by ``tests/e2e/test_refiner_baseline_evidence.py``
for its worktree helpers, and executed as a script for the replay itself.
The replay has to run in its own process: importing the baseline's
``task_manager`` into the process that runs the test suite would leave the
baseline's modules in ``sys.modules`` for every later test in the session.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

#: The repository this file lives in.  Derived from the file's own
#: location so the runner does not depend on the directory it was started
#: from: ``backend/tests/fixtures/refiner_15/baseline_runner.py`` is four
#: levels below the root.
REPO_ROOT = Path(__file__).resolve().parents[4]

#: The number of dangling edges the pre-fix code reports for the fixture.
EXPECTED_PAIR_COUNT = 11

#: The edge the accident report names first.
EXPECTED_EDGE = ("18", "15")

#: The exception the pre-fix code raises for those edges.
EXPECTED_EXCEPTION = "DanglingTaskDependency"

#: Where the committed copy of the report lives, relative to the
#: repository root.
COMMITTED_REPORT_PATH = "tests/fixtures/refiner_15/baseline_evidence.md"

#: The prefix of the unique directory a baseline worktree is created in.
#: Two replays may run at the same time, and two worktrees cannot share a
#: directory -- one that clobbered the other's checkout would produce a
#: report about somebody else's tree.
_WORKTREE_PREFIX = "refiner15-baseline-"


class BaselineError(RuntimeError):
    """The baseline replay could not be set up, or produced no verdict."""


# ---------------------------------------------------------------------------
# Reading the inputs
# ---------------------------------------------------------------------------


def load_fixture_rows(fixture_path: Path) -> List[dict]:
    """Return the candidate list the vendored fixture carries.

    The fixture is a refiner product: the envelope holds metadata and the
    candidate list lives under ``updated_tasks``.  A fixture without one
    is not a task list, and replaying it would report on nothing.
    """
    payload = json.loads(Path(fixture_path).read_text(encoding="utf-8"))
    rows = payload.get("updated_tasks")
    if not isinstance(rows, list) or not rows:
        raise BaselineError(
            f"{fixture_path} does not carry a non-empty 'updated_tasks' list"
        )
    return rows


def load_provenance(provenance_path: Path) -> dict:
    """Return the provenance metadata that travels with the fixture."""
    path = Path(provenance_path)
    if not path.is_file():
        raise BaselineError(f"the provenance file {path} is missing")
    return json.loads(path.read_text(encoding="utf-8"))


def sha256_of(path: Path) -> str:
    """The sha256 of a file's bytes."""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def baseline_head(baseline_root: Path) -> Optional[str]:
    """The commit the baseline checkout sits on, or ``None`` if unknowable.

    ``None`` means "this directory is not a git checkout", not "the commit
    is unknown" -- the two are different, and only the second one is a
    problem.
    """
    try:
        completed = subprocess.run(
            ["git", "-C", str(baseline_root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
        )
    except OSError:
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout.strip() or None


# ---------------------------------------------------------------------------
# Pointing the interpreter at the baseline
# ---------------------------------------------------------------------------


def activate_baseline(baseline_root: Path) -> None:
    """Put the baseline's code at the front of ``sys.path``.

    Two entries go in: the baseline's ``backend/`` (where ``task_manager``
    and its siblings live) and the baseline's repository root.  This
    checkout's own ``backend/`` and repository root come out first,
    because they would otherwise satisfy the very same imports -- and then
    the replay would be a report about the fixed code, which is the one
    thing this report must not be.

    Only those two directories are removed, and not everything that
    happens to live inside the checkout: the interpreter's own
    ``site-packages`` is under ``backend/.venv/``, and dropping it would
    take ``pydantic`` with it.
    """
    baseline_root = Path(baseline_root).resolve()
    baseline_backend = baseline_root / "backend"
    if not (baseline_backend / "task_manager.py").is_file():
        raise BaselineError(
            f"{baseline_root} does not look like a checkout of this "
            "repository: backend/task_manager.py is missing"
        )

    shadowing = {REPO_ROOT.resolve(), (REPO_ROOT / "backend").resolve()}
    kept: List[str] = []
    for entry in sys.path:
        try:
            resolved = Path(entry or ".").resolve()
        except OSError:
            kept.append(entry)
            continue
        if resolved in shadowing:
            continue
        kept.append(entry)
    sys.path[:] = kept
    sys.path.insert(0, str(baseline_root))
    sys.path.insert(0, str(baseline_backend))


def _require_inside_baseline(module_file: str, baseline_root: Path) -> str:
    """Return *module_file*'s path relative to the baseline root.

    The import is checked rather than assumed: the report names the file
    the verdict came from, and a name that is not the baseline's file
    would be a lie.
    """
    path = Path(module_file).resolve()
    if baseline_root not in path.parents:
        raise BaselineError(
            f"the imported module came from {path}, which is not inside the "
            f"baseline checkout {baseline_root}"
        )
    return str(path.relative_to(baseline_root))


# ---------------------------------------------------------------------------
# The replay
# ---------------------------------------------------------------------------


def replay(baseline_root: Path, rows: Sequence[dict]) -> Dict[str, Any]:
    """Run the baseline's own guard over the fixture and report what it did.

    The baseline's ``SubTask`` model builds the task objects and the
    baseline's ``task_manager._ensure_acyclic`` judges them, so the
    verdict is the pre-fix code's own verdict rather than a re-statement
    of it.
    """
    baseline_root = Path(baseline_root).resolve()
    activate_baseline(baseline_root)

    from task import SubTask  # noqa: E402  (import after the path change)
    import task_manager  # noqa: E402

    module_path = _require_inside_baseline(task_manager.__file__, baseline_root)
    _require_inside_baseline(
        sys.modules[SubTask.__module__].__file__, baseline_root
    )

    tasks = [SubTask(**row) for row in rows]

    observation: Dict[str, Any] = {
        "baseline_module": module_path,
        "exception": None,
        "exception_module": None,
        "exception_message": None,
        "pairs": [],
    }
    try:
        task_manager._ensure_acyclic(tasks)
    except Exception as exc:  # noqa: BLE001 - the verdict is the exception
        pairs = getattr(exc, "pairs", None)
        observation["exception"] = type(exc).__name__
        observation["exception_module"] = type(exc).__module__
        observation["exception_message"] = str(exc)
        if pairs is not None:
            observation["pairs"] = [(str(t), str(d)) for t, d in pairs]
    return observation


def is_the_expected_refusal(observation: Dict[str, Any]) -> bool:
    """True iff the replay saw the refusal the accident recorded.

    Three conditions, all of them load-bearing: the exception type, the
    number of edges, and the representative edge.  A run that raised the
    right exception with the wrong edges is a different accident, and a
    run that raised nothing is not an accident at all.
    """
    if observation.get("exception") != EXPECTED_EXCEPTION:
        return False
    pairs = observation.get("pairs") or []
    if len(pairs) != EXPECTED_PAIR_COUNT:
        return False
    return EXPECTED_EDGE in pairs


# ---------------------------------------------------------------------------
# The report
# ---------------------------------------------------------------------------


def _backend_relative(path: Path) -> str:
    """Render *path* relative to ``backend/`` when it is inside it.

    The runner is invoked from ``backend/``, so the paths the report
    quotes have to be relative to that directory -- a path relative to
    the repository root does not resolve from where the command runs.

    A path outside ``backend/`` is rendered as its own name rather than
    as an absolute path: the report ships in the repository, and an
    absolute path of the machine it was produced on identifies that
    machine.
    """
    try:
        return str(Path(path).resolve().relative_to(REPO_ROOT / "backend"))
    except ValueError:
        return Path(path).name


def _edge_text(pairs: Sequence[Tuple[str, str]]) -> str:
    return ", ".join(f"{task} -> {dep}" for task, dep in pairs)


def render_report(observation: Dict[str, Any], fixture_path: Path) -> str:
    """Render the evidence report.

    The report is deterministic on purpose: it names no timestamp, no
    absolute path and no machine, so a re-run of the runner produces the
    same bytes as the committed copy and the two can be compared.
    """
    pairs = observation.get("pairs") or []
    base_commit = observation.get("base_commit") or ""
    fixture_rel = _backend_relative(fixture_path)
    runner_rel = "tests/fixtures/refiner_15/baseline_runner.py"

    lines: List[str] = []
    lines.append("# Baseline evidence: the pre-fix rejection of the `refiner_15` fixture")
    lines.append("")
    lines.append("## What this report is")
    lines.append("")
    lines.append(
        "The `refiner_15` fixture is the contract artifact of the "
        "dependency-graph"
    )
    lines.append(
        "convergence change: 49 candidate tasks in which the parent id `15` "
        "was split"
    )
    lines.append(
        "into `15-1`..`15-4` while eleven downstream tasks kept naming the "
        "removed"
    )
    lines.append(
        "parent.  The fix makes a dependency edge that names a split parent "
        "resolve"
    )
    lines.append("to that parent's children.")
    lines.append("")
    lines.append(
        "Before the fix, the same input was refused.  This report is the "
        "recorded"
    )
    lines.append(
        "proof of that refusal: the fixture replayed against the pre-fix "
        "commit in a"
    )
    lines.append(
        "detached worktree, with the pre-fix code's own verdict quoted in "
        "full.  It"
    )
    lines.append(
        "is the negative control the acceptance report cites -- the fixture "
        "is only"
    )
    lines.append(
        "worth something if the code it is replayed against refuses it for "
        "the reason"
    )
    lines.append("the accident recorded.")
    lines.append("")
    lines.append(
        "The report is produced by "
        f"`{runner_rel}` and is re-derived by "
        "`tests/e2e/test_refiner_baseline_evidence.py`,"
    )
    lines.append(
        "which requires the runner's output to match this file byte for "
        "byte."
    )
    lines.append("")
    lines.append("## How to reproduce")
    lines.append("")
    lines.append("Every path below is relative to `backend/`.")
    lines.append("")
    lines.append("```bash")
    lines.append(
        f'git worktree add --detach "$BASELINE_ROOT" {base_commit or "<base_commit>"}'
    )
    lines.append(
        f"cd backend && .venv/bin/python {runner_rel} \\"
    )
    lines.append(f"  --fixture {fixture_rel} \\")
    lines.append('  --baseline-root "$BASELINE_ROOT" \\')
    lines.append('  --out "$OUT"')
    lines.append('git worktree remove --force "$BASELINE_ROOT"')
    lines.append("```")
    lines.append("")
    lines.append(
        "`$BASELINE_ROOT` is a fresh directory for the detached worktree and "
        "`$OUT` is"
    )
    lines.append(
        f"where the report is written -- `{COMMITTED_REPORT_PATH}` for the "
        "committed copy."
    )
    lines.append("")
    lines.append("## The replay")
    lines.append("")
    lines.append(f"- fixture: `{fixture_rel}`")
    lines.append(f"- fixture sha256: `{observation.get('fixture_sha256', '')}`")
    lines.append(f"- base_commit: `{base_commit}`")
    lines.append(f"- baseline checkout HEAD: `{observation.get('baseline_head') or 'unknown'}`")
    # The commit the fixture was captured against is copied out of the
    # provenance; the commit the replay actually ran against is read off
    # the checkout.  The report says whether those two are the same, so
    # a reader does not have to eyeball two lines to find out, and a
    # replay against the wrong tree cannot pass for the right one.
    lines.append(
        "- baseline matches the captured commit: "
        + ("yes" if observation.get("baseline_matches_captured_commit") else "no")
    )
    lines.append(
        f"- baseline module under test: `{observation.get('baseline_module') or 'unknown'}`"
    )
    lines.append(f"- tasks replayed: {observation.get('task_count', 0)}")
    exception = observation.get("exception")
    if exception:
        lines.append(
            f"- exception: `{exception}` (raised in "
            f"`{observation.get('exception_module')}`)"
        )
        lines.append(
            f"- exception message: `{observation.get('exception_message')}`"
        )
    else:
        lines.append("- exception: none -- the baseline accepted the fixture")
    lines.append(
        f"- pairs: {_edge_text(pairs) or 'none'} ({len(pairs)} pairs)"
    )
    lines.append(f"- runner exit code: {observation.get('exit_code', 1)}")
    if observation.get("error"):
        lines.append(f"- error: {observation['error']}")
    lines.append("")
    lines.append("## The dangling edges")
    lines.append("")
    if pairs:
        for index, (task, dep) in enumerate(pairs, start=1):
            lines.append(f"{index}. `{task} -> {dep}`")
    else:
        lines.append("The baseline reported no dangling edge.")
    lines.append("")
    lines.append("## What the runner checks")
    lines.append("")
    lines.append(
        "The runner exits `0` only when the pre-fix code raised "
        f"`{EXPECTED_EXCEPTION}`"
    )
    lines.append(
        f"with exactly {EXPECTED_PAIR_COUNT} pairs and "
        f"`{EXPECTED_EDGE[0]} -> {EXPECTED_EDGE[1]}` among them.  Any other"
    )
    lines.append(
        "outcome -- a different exception, a different number of edges, no "
        "exception at"
    )
    lines.append("all -- exits `1`.")
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# The baseline worktree
# ---------------------------------------------------------------------------


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess:
    """Run a git command in the repository at *repo_root*.

    ``GIT_TERMINAL_PROMPT`` is switched off: a git command that wanted
    credentials would otherwise sit on a prompt that nobody can answer,
    and a test that hangs is worse than a test that fails.
    """
    environment = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    return subprocess.run(
        ["git", "-C", str(Path(repo_root).resolve()), *args],
        check=False,
        capture_output=True,
        text=True,
        env=environment,
    )


def commit_is_present(repo_root: Path, commit: str) -> bool:
    """Whether *commit* can be resolved in the repository at *repo_root*."""
    return _git(repo_root, "cat-file", "-e", f"{commit}^{{commit}}").returncode == 0


def _repository_is_shallow(repo_root: Path) -> bool:
    completed = _git(repo_root, "rev-parse", "--is-shallow-repository")
    return completed.returncode == 0 and completed.stdout.strip() == "true"


def fetch_commit(repo_root: Path, commit: str) -> bool:
    """Fetch one commit from ``origin`` by its sha.

    Only the named commit is asked for.  A shallow clone is asked for it
    with a depth of one, because that is all it needs and the history
    behind it would be a waste; a full clone is asked for it without a
    depth, because giving a full clone a depth would shorten its history.
    """
    args = ["fetch", "--no-tags"]
    if _repository_is_shallow(repo_root):
        args += ["--depth", "1"]
    args += ["origin", commit]
    return _git(repo_root, *args).returncode == 0


def ensure_commit_available(repo_root: Path, commit: str) -> bool:
    """Make sure *commit* can be checked out from the repository.

    A clone that already carries the commit needs nothing done to it.  A
    shallow clone -- which is what CI makes -- does not carry it, and
    cannot be asked for it by name, so it is fetched from ``origin`` by
    its sha.  The answer is whether the commit can be resolved
    afterwards, not whether the fetch reported success.
    """
    if commit_is_present(repo_root, commit):
        return True
    if not fetch_commit(repo_root, commit):
        return False
    return commit_is_present(repo_root, commit)


def create_baseline_worktree(
    repo_root: Path, base_commit: str, parent_dir: Path
) -> Path:
    """Create a detached worktree of *base_commit* at a unique path.

    The path is unique because two replays may run at the same time, and
    two worktrees cannot share a directory.  The unique directory that
    holds the checkout is created first and the checkout goes *inside* it,
    because ``git worktree add`` refuses a target path that already
    exists -- and because the administrative name git derives from the
    directory's name has to differ between two concurrent checkouts too.

    A failure leaves nothing behind: the half-created directory is removed
    before the error is re-raised.

    The commit is obtained first if the clone does not carry it -- see
    :func:`ensure_commit_available`.  That writes into the repository's
    object store and nothing else: no file in the checkout is touched.

    The main checkout is not modified.  ``git worktree add`` registers a
    second working tree in the repository's administrative directory and
    reads the commit; it writes nothing into the checkout it was run from.
    """
    repo_root = Path(repo_root).resolve()
    parent_dir = Path(parent_dir)
    parent_dir.mkdir(parents=True, exist_ok=True)
    unique_dir = Path(
        tempfile.mkdtemp(prefix=_WORKTREE_PREFIX, dir=str(parent_dir))
    )
    checkout = unique_dir / f"checkout-{secrets.token_hex(4)}"
    try:
        if not ensure_commit_available(repo_root, base_commit):
            raise BaselineError(
                f"the commit {base_commit} is not in {repo_root} and could "
                "not be fetched from origin"
            )
        subprocess.run(
            [
                "git",
                "-C",
                str(repo_root),
                "worktree",
                "add",
                "--detach",
                str(checkout),
                base_commit,
            ],
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        shutil.rmtree(unique_dir, ignore_errors=True)
        detail = getattr(exc, "stderr", "") or str(exc)
        raise BaselineError(
            f"could not create the baseline worktree for {base_commit}: "
            f"{detail.strip()}"
        ) from exc
    except BaselineError:
        shutil.rmtree(unique_dir, ignore_errors=True)
        raise
    return checkout


def remove_baseline_worktree(repo_root: Path, checkout: Path) -> None:
    """Remove a worktree created by :func:`create_baseline_worktree`.

    The removal is forced and its failure is not raised: a cleanup path
    must not stop because git had something to say, and the unique
    directory is removed either way so no half-removed checkout is left on
    disk.
    """
    checkout = Path(checkout)
    try:
        subprocess.run(
            [
                "git",
                "-C",
                str(Path(repo_root).resolve()),
                "worktree",
                "remove",
                "--force",
                str(checkout),
            ],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError:
        pass
    unique_dir = checkout.parent
    if unique_dir.name.startswith(_WORKTREE_PREFIX):
        shutil.rmtree(unique_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# The command line
# ---------------------------------------------------------------------------


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Replay the fixture against the baseline and write the report.

    Returns the exit code rather than raising: the report is the
    evidence, and it has to be written whether the replay succeeded or
    not.
    """
    parser = argparse.ArgumentParser(
        description=(
            "Replay a refiner fixture against a pre-fix checkout and write "
            "the evidence report."
        )
    )
    parser.add_argument(
        "--fixture",
        required=True,
        help="the vendored fixture (a refiner product) to replay",
    )
    parser.add_argument(
        "--baseline-root",
        required=True,
        help="the detached worktree of the pre-fix commit to replay against",
    )
    parser.add_argument(
        "--out",
        required=True,
        help="where the evidence report is written",
    )
    parser.add_argument(
        "--provenance",
        default=None,
        help=(
            "the provenance metadata (defaults to the provenance file next "
            "to the fixture)"
        ),
    )
    args = parser.parse_args(argv)

    fixture_path = Path(args.fixture).expanduser().resolve()
    baseline_root = Path(args.baseline_root).expanduser().resolve()
    out_path = Path(args.out).expanduser().resolve()
    provenance_path = (
        Path(args.provenance).expanduser().resolve()
        if args.provenance
        else fixture_path.parent / "provenance.json"
    )

    observation: Dict[str, Any] = {
        "base_commit": "",
        "baseline_head": None,
        "baseline_matches_captured_commit": False,
        "baseline_module": None,
        "exception": None,
        "exception_module": None,
        "exception_message": None,
        "pairs": [],
        "task_count": 0,
        "fixture_sha256": "",
        "error": None,
    }

    try:
        rows = load_fixture_rows(fixture_path)
        provenance = load_provenance(provenance_path)
        observation["base_commit"] = str(provenance.get("base_commit") or "")
        observation["task_count"] = len(rows)
        observation["fixture_sha256"] = sha256_of(fixture_path)
        observation["baseline_head"] = baseline_head(baseline_root)
        observation["baseline_matches_captured_commit"] = bool(
            observation["baseline_head"]
        ) and observation["baseline_head"] == observation["base_commit"]
        observation.update(replay(baseline_root, rows))
    except BaselineError as exc:
        observation["error"] = str(exc)
        exit_code = 1
    else:
        exit_code = 0 if is_the_expected_refusal(observation) else 1

    observation["exit_code"] = exit_code
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        render_report(observation, fixture_path), encoding="utf-8"
    )
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
