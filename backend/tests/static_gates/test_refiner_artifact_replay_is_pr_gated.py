"""The refiner artifact replay is a pull-request gate, and this gate says
whether the workflow still says so.

Why this gate exists
---------------------

The dependency-graph convergence change is a change to the executor's last
correctness gate: a dependency edge that names a split parent has to
resolve to that parent's children, and the guard that rejects a cycle has
to keep rejecting it. The evidence for that change is not a unit test — it
is the vendored ``refiner_15`` product (49 candidate rows, eleven of which
name the parent task ``15`` after it was split into ``15-1``..``15-4``)
replayed through the **real** pipeline. ``backend/tests/e2e/
test_refiner_artifact_replay.py`` is that replay, and test-design decision
point 5 makes it mandatory.

Mandatory is not the same as gated. The e2e layer is split in two:

* the pull-request lane runs on every pull request and names its files
  EXPLICITLY — a smoke subset, because the lane that used to select the
  whole tree by marker had grown to 342 tests and 17 minutes, and a pull
  request cannot wait that long;
* the nightly lane runs the whole tree by marker, once a night. Its
  verdict is a REPORT: it is not in the merge gate and it does not run on
  pull requests, so a red replay there is read the next morning.

So a file that is merely ``e2e``-marked is covered by the nightly and
gated by nothing. The contract that keeps the two halves together —
``backend/tests/static_gates/test_ci_lanes_match_marker_contracts.py`` —
asserts that every e2e-marked file has SOME lane. It cannot say which: a
file that is only in the nightly satisfies it.

The replay suite has to be in the pull-request lane's explicit list,
because that is the only place a red replay blocks a merge. This gate is
what keeps it there: it reads the workflow and says whether the replay is
named by the lane that gates a pull request.

What this gate checks
---------------------

1. ``test_replay_file_is_in_the_e2e_on_demand_list`` — the replay is one
   of the files the pull-request lane hands pytest, and that lane runs on
   pull requests.
2. ``test_replay_file_carries_e2e_marker`` — the file carries the ``e2e``
   marker, so the lane's marker expression selects it. A file named in a
   list but not marked is deselected, and the list buys nothing.
3. ``test_nightly_sweep_covers_it_by_marker`` — the nightly's sweep really
   does cover the file: it sweeps the tree the file lives in, it excludes
   no directory the file sits under, and the file carries no
   ``time_sensitive`` case, so ``-m "e2e and not time_sensitive"``
   selects it there too. The file is therefore covered TWICE — gated on
   the pull request and reported on the nightly — which is the layering
   the two lanes are for.

Lanes are found by what they DO, not by what they are CALLED
--------------------------------------------------------------

Every lookup here is content-based: the pull-request lane is "the e2e
invocation that names files instead of sweeping a tree", and the nightly
is "the e2e invocation that sweeps one". A job can be renamed — and a
renamed lane that keeps its behaviour must keep its coverage, so a gate
that goes red on a rename is a gate that gets deleted. A name is also
foolable: a job that took over an old name while running something else
would satisfy a name-based lookup silently, and the check would then be
reading a different lane's behaviour.

What this gate does not claim
-----------------------------

It does not run pytest, does not replay the product, and does not prove
the suite passes. It reads the workflow and the replay module's AST. A
green run here means "the workflow still names the replay in the lane
that gates a pull request, and still sweeps it by marker in the lane that
reports" — not "the replay passed".
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Set, Tuple

import yaml

#: Repository root. ``backend/tests/static_gates/`` is three levels deep.
REPO_ROOT: Path = Path(__file__).resolve().parents[3]

#: The workflow under test.
WORKFLOW: Path = REPO_ROOT / ".github" / "workflows" / "ci.yml"

#: The replay suite: the vendored ``refiner_15`` product replayed through
#: the real pipeline.
REPLAY_FILE: Path = (
    REPO_ROOT / "backend" / "tests" / "e2e" / "test_refiner_artifact_replay.py"
)

#: How a pytest invocation spells the replay suite: relative to the
#: step's working directory, which is ``backend/``.
REPLAY_PATH: str = "tests/e2e/test_refiner_artifact_replay.py"

#: The marker expression BOTH e2e lanes select with: the e2e cases, minus
#: the ones that need the runner to themselves.
E2E_MARKER: str = "e2e and not time_sensitive"


# ---------------------------------------------------------------------------
# Readers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Invocation:
    """One pytest command line, read out of the workflow."""

    #: The job the command line lives in. Recorded, never looked up by.
    job: str

    #: That job's ``if:`` condition.
    condition: str

    #: The marker expression the command line selects with.
    marker: str

    #: The positional path arguments.
    paths: Tuple[str, ...]

    #: The paths the command line excludes with ``--ignore=``.
    ignored: Tuple[str, ...]


def _workflow() -> Dict[str, Any]:
    """The parsed workflow.

    Parsed rather than scanned: the lane carries a long comment above its
    pytest step, and a line-oriented scan finds prose before it finds the
    command. A comment is not data.
    """
    parsed = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(parsed, dict), (
        "ci.yml did not parse into a mapping; this gate reads it as YAML "
        "and cannot work with anything else"
    )
    return parsed


def _parse_invocation(run: str, job: str, condition: str) -> _Invocation:
    """Read one pytest command line."""
    flat = run.replace("\\\n", " ")
    marker_match = re.search(r'-m\s+"([^"]+)"', flat)
    marker = marker_match.group(1) if marker_match else ""
    ignored = tuple(re.findall(r"--ignore=(\S+)", flat))
    paths: List[str] = []
    for token in flat.split():
        token = token.strip("\"'")
        if token.startswith("-") or not token.startswith("tests/"):
            continue
        paths.append(token)
    return _Invocation(
        job=job,
        condition=condition,
        marker=marker,
        paths=tuple(paths),
        ignored=ignored,
    )


def _invocations(workflow: Mapping[str, Any]) -> List[_Invocation]:
    """Every pytest command line in *workflow*, in file order."""
    found: List[_Invocation] = []
    jobs = workflow.get("jobs") or {}
    for job_name, job in jobs.items():
        if not isinstance(job, dict):
            continue
        condition = str(job.get("if", ""))
        for step in job.get("steps") or []:
            if not isinstance(step, dict):
                continue
            run = step.get("run")
            if not isinstance(run, str) or not re.search(r"-m\s+pytest", run):
                continue
            found.append(_parse_invocation(run, str(job_name), condition))
    return found


def _e2e_invocations(workflow: Mapping[str, Any]) -> List[_Invocation]:
    """The invocations that select the e2e layer by marker."""
    return [inv for inv in _invocations(workflow) if inv.marker == E2E_MARKER]


def _named_subset(workflow: Mapping[str, Any]) -> List[_Invocation]:
    """The e2e invocations that NAME their files instead of sweeping."""
    return [
        inv
        for inv in _e2e_invocations(workflow)
        if inv.paths and all(path.endswith(".py") for path in inv.paths)
    ]


def _tree_sweep(workflow: Mapping[str, Any]) -> List[_Invocation]:
    """The e2e invocations that sweep a directory."""
    return [
        inv
        for inv in _e2e_invocations(workflow)
        if any(not path.endswith(".py") for path in inv.paths)
    ]


def _pull_request_lane(workflow: Mapping[str, Any]) -> _Invocation:
    """The e2e lane that names its files, asserted to be exactly one."""
    lanes = _named_subset(workflow)
    assert len(lanes) == 1, (
        "expected exactly one e2e invocation that names files rather "
        f"than sweeping a tree, found {len(lanes)} "
        f"({[inv.job for inv in lanes]}). This gate reads the "
        "pull-request lane out of the workflow by what it does; if the "
        "layer grows a second named subset, this gate has to say which "
        "one gates a pull request."
    )
    return lanes[0]


def _sweep_lane(workflow: Mapping[str, Any]) -> _Invocation:
    """The e2e lane that sweeps the tree, asserted to be exactly one."""
    lanes = _tree_sweep(workflow)
    assert len(lanes) == 1, (
        "expected exactly one e2e invocation that sweeps a tree, found "
        f"{len(lanes)} ({[inv.job for inv in lanes]}). The sweep is what "
        "covers every e2e file the pull-request lane does not name, so "
        "this gate has to know which invocation it is."
    )
    return lanes[0]


def _covers(invocation: _Invocation, backend_relative: str) -> bool:
    """Does this invocation collect *backend_relative*?

    A path argument ending in ``.py`` is a FILE; any other is a
    DIRECTORY, and pytest collects everything under it. That is the
    distinction that makes ``tests/`` a sweep and a named list a list.
    """
    for ignored in invocation.ignored:
        if backend_relative == ignored or backend_relative.startswith(
            ignored.rstrip("/") + "/"
        ):
            return False
    for argument in invocation.paths:
        if argument.endswith(".py"):
            if backend_relative == argument:
                return True
        elif backend_relative == argument or backend_relative.startswith(
            argument.rstrip("/") + "/"
        ):
            return True
    return False


def _marker_names(node: ast.AST) -> Set[str]:
    """The marker names an expression references.

    ``pytest.mark.e2e`` yields ``{"e2e"}``; a bare ``pytest.mark`` (as in
    ``pytest.mark.parametrize``) yields nothing, because the marker is the
    ATTRIBUTE, not the namespace.
    """
    names: Set[str] = set()
    for sub in ast.walk(node):
        if (
            isinstance(sub, ast.Attribute)
            and isinstance(sub.value, ast.Attribute)
            and sub.value.attr == "mark"
            and isinstance(sub.value.value, ast.Name)
            and sub.value.value.id == "pytest"
        ):
            names.add(sub.attr)
    return names


def _module_markers(tree: ast.Module) -> Set[str]:
    """The markers a module applies to EVERY test in it (``pytestmark``)."""
    marks: Set[str] = set()
    for node in tree.body:
        value = None
        targets: List[ast.expr] = []
        if isinstance(node, ast.Assign):
            value, targets = node.value, node.targets
        elif isinstance(node, ast.AnnAssign):
            value, targets = node.value, [node.target]
        if value is None:
            continue
        for target in targets:
            if isinstance(target, ast.Name) and target.id == "pytestmark":
                marks |= _marker_names(value)
    return marks


def _test_function_markers(tree: ast.Module) -> Dict[str, Set[str]]:
    """The markers on each TEST function, keyed by name.

    Only functions pytest would collect (``test*``) are counted: a
    helper that happens to be decorated must not make a file look like it
    holds a ``time_sensitive`` case.
    """
    found: Dict[str, Set[str]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not node.name.startswith("test"):
            continue
        marks: Set[str] = set()
        for decorator in node.decorator_list:
            marks |= _marker_names(decorator)
        found[node.name] = marks
    return found


def _replay_tree() -> ast.Module:
    """The replay module's AST."""
    return ast.parse(
        REPLAY_FILE.read_text(encoding="utf-8"), filename=str(REPLAY_FILE)
    )


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------


def test_replay_file_is_in_the_e2e_on_demand_list() -> None:
    """The pull-request lane hands pytest the replay file.

    This is the load-bearing assertion of the file: the replay suite is
    the acceptance evidence for the dependency-graph convergence change,
    and the pull-request lane is the only lane whose red verdict blocks
    a merge. The nightly reports; this lane gates.
    """
    workflow = _workflow()
    lane = _pull_request_lane(workflow)

    ci_text = WORKFLOW.read_text(encoding="utf-8")
    assert REPLAY_PATH in ci_text, (
        f"{REPLAY_PATH} does not appear in ci.yml at all. The replay "
        "suite is the acceptance evidence for the dependency-graph "
        "convergence change, and a file the workflow does not mention is "
        "a file no lane collects."
    )

    assert REPLAY_PATH in lane.paths, (
        f"{REPLAY_PATH} is not one of the files the pull-request e2e lane "
        f"hands pytest (it names {list(lane.paths)}). The lane selects by "
        f"marker ({E2E_MARKER!r}) over the files it names, so a file that "
        "is not named is not collected — and the nightly is a REPORT, not "
        "a gate: a red replay there is read the next morning."
    )

    assert "pull_request" in lane.condition, (
        "the lane that names the replay does not run on pull requests "
        f"(if: {lane.condition!r}). A lane that gates nothing gates no "
        "merge, and the replay would be back to being a nightly report."
    )


def test_replay_file_carries_e2e_marker() -> None:
    """The replay module carries the ``e2e`` marker.

    A file named in a list but not marked is DESELECTED by the lane's
    ``-m "e2e and not time_sensitive"``: the list would buy nothing, and
    the lane would report green over a suite it never ran.

    The marker is also spelled literally (``pytest.mark.e2e``) on
    purpose: ``backend/tests/static_gates/
    test_ci_lanes_match_marker_contracts.py`` finds e2e files by scanning
    the source for that spelling, so a module that binds the marker to
    another name is invisible to the layer's own coverage contract.
    """
    assert REPLAY_FILE.is_file(), (
        f"{REPLAY_FILE} does not exist. The replay suite is the acceptance "
        "evidence for the dependency-graph convergence change; without it "
        "there is nothing to gate."
    )

    text = REPLAY_FILE.read_text(encoding="utf-8")
    tree = ast.parse(text, filename=str(REPLAY_FILE))

    assert "e2e" in _module_markers(tree), (
        "the replay module does not apply the ``e2e`` marker to every "
        "test in it (its module-level markers are "
        f"{sorted(_module_markers(tree))}). The pull-request lane selects "
        f"with {E2E_MARKER!r}, so an unmarked file in its list is "
        "deselected and never runs."
    )

    assert "pytest.mark.e2e" in text, (
        "the replay module does not spell the marker as "
        "``pytest.mark.e2e``. The layer's coverage contract "
        "(test_ci_lanes_match_marker_contracts.py) finds e2e files by "
        "scanning the source for that spelling, so a module that binds "
        "the marker to another name is invisible to it."
    )


def test_nightly_sweep_covers_it_by_marker() -> None:
    """The nightly's sweep collects the replay file too.

    The two lanes are supposed to be two views of one layer: the
    pull-request lane gates the subset it names, and the nightly reports
    on the whole layer by marker. A file that only one of them collects
    is a file one of them has quietly stopped covering — which is how
    the layer lost 342 cases once already.
    """
    workflow = _workflow()
    lane = _sweep_lane(workflow)

    assert _covers(lane, REPLAY_PATH), (
        f"the nightly e2e sweep does not collect {REPLAY_PATH} (it "
        f"collects {list(lane.paths)} and ignores {list(lane.ignored)}). "
        "The file would then be covered by the pull-request lane only, "
        "and the two lanes are meant to be two views of the same layer."
    )

    assert lane.marker == E2E_MARKER, (
        f"the nightly e2e sweep selects with {lane.marker!r} instead of "
        f"{E2E_MARKER!r}. The pull-request lane selects with the latter, "
        "so a file that is covered by one lane is not covered by the "
        "other, and the two have stopped being the same experiment."
    )

    tree = _replay_tree()
    assert "time_sensitive" not in _module_markers(tree), (
        "the replay module is marked ``time_sensitive`` for every test in "
        f"it. The nightly selects with {E2E_MARKER!r}, so a "
        "``time_sensitive`` module is deselected there and covered by "
        "nothing."
    )

    time_sensitive = sorted(
        name
        for name, marks in _test_function_markers(tree).items()
        if "time_sensitive" in marks
    )
    assert not time_sensitive, (
        "these replay cases are marked ``time_sensitive``: "
        f"{time_sensitive}. The nightly's selection excludes them, so they "
        "are covered by the pull-request lane alone."
    )


# ---------------------------------------------------------------------------
# Negative control -- proof that the checks above are not vacuous
# ---------------------------------------------------------------------------


def test_the_coverage_reader_reports_a_file_the_lane_does_not_name() -> None:
    """The reader the checks above depend on is not vacuous.

    A reader that answered "covered" for every input would satisfy the
    first check for the wrong reason — and would go on satisfying it if
    the expectation were ever emptied to match it. So the same reader is
    handed a lane whose list does NOT name the replay file, and has to
    report it as uncovered.

    The premise is asserted first: the real lane has to cover the file,
    or the red below would be indistinguishable from a red that was
    already there.
    """
    lane = _pull_request_lane(_workflow())
    assert _covers(lane, REPLAY_PATH), (
        "the pull-request lane does not cover the replay file even before "
        "the list is doctored, so the control below would prove nothing"
    )

    without = _Invocation(
        job=lane.job,
        condition=lane.condition,
        marker=lane.marker,
        paths=tuple(path for path in lane.paths if path != REPLAY_PATH),
        ignored=lane.ignored,
    )
    assert not _covers(without, REPLAY_PATH), (
        "the reader still reports the replay file as covered after it was "
        "removed from the lane's list; the coverage check is not reading "
        "the list"
    )
