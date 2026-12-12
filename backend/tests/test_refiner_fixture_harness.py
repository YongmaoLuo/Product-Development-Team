"""The fixture harness derives, isolates and replays the vendored refiner product.

What this pins
--------------
``backend/tests/fixtures/refiner_15/`` holds one real product: the
candidate list a real plan carried after task ``15`` was split into
``15-1``..``15-4`` and the downstream rows still named the removed
parent.  ``backend/tests/test_refiner_fixture_validity.py`` pins the
artifact; this file pins the **harness** the dependency-graph replay
tests drive it with.

Four contracts, one per test:

* :func:`load_fixture` hands out an independent copy every time.  A
  harness that leaked its rows would let one test's mutation decide
  another test's verdict, and the leak would only show up as a
  test that passes alone and fails in a shard;
* :func:`make_variant` applies the five declared mutations — remove,
  remove_subtree, inject_self_loop, inject_cycle, drop_dep — to a
  **copy**, so the base fixture stays the base fixture;
* :func:`precreate_declared_files` creates a parent directory and an
  empty file for every declared path, and nothing else;
* :func:`replay_refine` writes **only** under the ``project_dir`` it was
  given.  The replay exists to be run against a throw-away tree, so a
  write that escapes it would land in the repository the test runs in
  — the one place where a stray file is invisible until it is committed.

The model boundary is a ``MagicMock`` whose ``query_json`` returns
``{"tasks": reply}``, so the replay exercises the real merge and
structure-rewrite path without a provider.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Callable, Optional, Set
from unittest.mock import MagicMock

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from tests.fixtures.refiner_15 import harness as harness_module  # noqa: E402
from tests.fixtures.refiner_15.harness import (  # noqa: E402
    load_fixture,
    load_provenance,
    make_variant,
    precreate_declared_files,
    replay_refine,
)

#: The repository root — the tree a replay must leave untouched.
REPO_ROOT = BACKEND_DIR.parent

#: Directories whose contents are noise in a "nothing changed" snapshot.
_NOISE_DIRS = frozenset({
    ".git",
    ".venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".pdt",
    ".ruff_cache",
    ".mypy_cache",
})


#: The coverage artifacts a coverage run drops into the working tree.
#:
#: The repository root's ``.gitignore`` already classifies them as
#: artifacts -- ``.coverage``, ``.coverage.*``, ``coverage.json``,
#: ``coverage.xml`` and the ``htmlcov/`` directory -- and the CI shard
#: step points ``COVERAGE_FILE`` at ``.coverage.<shard>``.  Under
#: ``pytest-cov`` with ``xdist`` every worker therefore writes its own
#: ``backend/.coverage.<host>.pid<pid>.<rand>`` into the very tree the
#: repository snapshot below walks, at whatever moment that worker
#: finishes -- which is *inside* another worker's snapshot window.
#:
#: Those files belong to the tool, not to the replay, so the snapshot
#: has to be blind to them.  To them and to nothing else: the rule is
#: scoped by name rather than by "untracked" or by "ignored", because a
#: rule that hid every untracked file would also hide a replay that
#: escaped into the repository -- which is the one thing this snapshot
#: exists to catch.  And it is applied to the repository snapshot only:
#: the temporary tree keeps every file, because there every file is a
#: fact about the replay.
def _is_coverage_artifact(relative_path: str) -> bool:
    """True for the coverage artifacts the repository's ignore file names.

    Scoped by file name on purpose.  ``.coverage.*`` is the shape
    coverage.py uses for its parallel data files, and it is matched
    *with* the trailing dot so that the tracked ``.coveragerc`` -- whose
    name starts with ".coverage" -- is never mistaken for one.
    """
    name = os.path.basename(relative_path)
    if (
        name == ".coverage"
        or name.startswith(".coverage.")
        or name in ("coverage.json", "coverage.xml")
    ):
        return True
    # The directory form: the HTML report of a coverage run.
    parts = Path(relative_path).parts
    return bool(parts) and parts[0] == "htmlcov"


def _tree(root: Path, ignore: Optional[Callable[[str], bool]] = None) -> Set[str]:
    """Every file under ``root``, as a path relative to ``root``.

    The snapshot is what makes "nothing was written outside the
    project directory" a checkable claim rather than a hope: the
    before-set and the after-set are compared, and a file that
    appeared in between is a write that escaped.

    ``ignore`` is an optional predicate on the relative path; a path it
    accepts is left out of the snapshot.  It exists for the repository
    tree, where the coverage plugin's own artifacts appear mid-run --
    not for the temporary tree, where every file is a fact about the
    replay.
    """
    found: Set[str] = set()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _NOISE_DIRS]
        for name in filenames:
            relative = os.path.relpath(os.path.join(dirpath, name), root)
            if ignore is not None and ignore(relative):
                continue
            found.add(relative)
    return found


@pytest.mark.unit
def test_load_fixture_returns_independent_copy() -> None:
    """Two loads share nothing: a mutation of one is invisible to the other.

    The fixture is the reference case for the whole convergence change,
    so every test that reads it must read the same bytes — but it must
    read them into its *own* rows.  A harness that returned the parsed
    document itself would let the first test that mutates a row decide
    what every later test sees, and the failure would read as a
    dependency-graph bug rather than as a shared mutable fixture.
    """
    first = load_fixture()
    second = load_fixture()

    assert first is not second
    assert first == second, "two loads of the same fixture must agree"
    assert len(first) == 49, "the vendored candidate list has 49 rows"

    # A row that carries a dependency list, so the nested list is
    # mutated too -- a shallow copy would leave that list shared.
    target = next(task for task in first if task.get("depends_on"))
    target_id = target["id"]
    target["title"] = "mutated by the first load"
    target["depends_on"].append("999")

    third = load_fixture()
    fresh = next(task for task in third if task["id"] == target_id)

    assert fresh["title"] != "mutated by the first load"
    assert "999" not in fresh["depends_on"]
    assert len(third) == 49


@pytest.mark.unit
def test_make_variant_applies_each_op() -> None:
    """Each declared mutation does what its name says, to a copy.

    The five operations are the ones a dependency-graph test needs to
    build the situation it wants to look at: a missing task
    (``remove``), a missing subtree (``remove_subtree``), a task that
    waits for itself (``inject_self_loop``), two tasks that wait for
    each other (``inject_cycle``) and a single edge that is not there
    (``drop_dep``).  The base fixture has to survive all of them —
    a variant that edited the base in place would make the second
    operation in a test see the first one's result.
    """
    base = load_fixture()
    base_ids = {task["id"] for task in base}

    # -- remove: one row is gone -------------------------------------
    removed = make_variant(base, [("remove", "34")])
    assert "34" not in {task["id"] for task in removed}
    assert "34" in base_ids, "the base fixture must not be edited"

    # -- remove_subtree: the row and its breakdown children are gone ---
    subtree = make_variant(base, [("remove_subtree", "15")])
    subtree_ids = {task["id"] for task in subtree}
    assert not subtree_ids & {"15-1", "15-2", "15-3", "15-4"}
    assert {"15-1", "15-2", "15-3", "15-4"} <= base_ids

    # -- inject_self_loop: the task waits for itself -------------------
    looped = make_variant(base, [("inject_self_loop", "18")])
    looped_by_id = {task["id"]: task for task in looped}
    assert "18" in looped_by_id["18"]["depends_on"]

    # -- inject_cycle: two tasks wait for each other -------------------
    cycled = make_variant(base, [("inject_cycle", "16", "17")])
    cycled_by_id = {task["id"]: task for task in cycled}
    assert "17" in cycled_by_id["16"]["depends_on"]
    assert "16" in cycled_by_id["17"]["depends_on"]

    # -- drop_dep: one edge is gone, the others stay -------------------
    dropped = make_variant(base, [("drop_dep", "18", "15")])
    dropped_by_id = {task["id"]: task for task in dropped}
    assert "15" not in dropped_by_id["18"]["depends_on"]
    assert "15-1" in dropped_by_id["18"]["depends_on"], (
        "only the named edge may be dropped"
    )

    # Every variant is a different object from the base.
    for variant in (removed, subtree, looped, cycled, dropped):
        assert variant is not base
        assert variant[0] is not base[0]

    # The base fixture survives every operation -- including its nested
    # dependency lists, which a shallow copy would share.
    base_by_id = {task["id"]: task for task in base}
    assert "15" in base_by_id["18"]["depends_on"], (
        "the variant must not edit the base fixture's dependency lists"
    )
    assert "18" not in base_by_id["18"]["depends_on"]
    assert "17" not in base_by_id["16"]["depends_on"]

    # And a variant shares no nested list with the base: a test that
    # edits a variant's dependency list in place must not edit the
    # base's.  The row picked here is one no operation touched, so
    # nothing has rebound its list on the way.
    dropped_by_id["34"]["depends_on"].append("edited-in-the-variant")
    assert "edited-in-the-variant" not in base_by_id["34"]["depends_on"], (
        "the variant must not share the base fixture's dependency lists"
    )


@pytest.mark.unit
def test_precreate_declared_files_creates_each_path(tmp_path: Path) -> None:
    """Every declared path exists under the root, as an empty file.

    The declared write domain is what a task says it will touch.  The
    helper builds the tree those declarations point at, so a replay can
    run against a project that looks like the plan expects — and it
    builds **only** that: no extra file, no content, nothing outside
    the root it was given.
    """
    base = load_fixture()
    root = tmp_path / "proj"

    precreate_declared_files(root, base)

    declared = {
        path
        for task in base
        for path in (task.get("files_to_modify") or [])
    }
    assert declared, "the fixture declares files to modify"

    for relative in sorted(declared):
        created = root / relative
        assert created.is_file(), f"{relative} was not created"
        assert created.read_text(encoding="utf-8") == "", (
            f"{relative} was created with content"
        )


@pytest.mark.unit
def test_replay_refine_writes_only_under_project_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The replay lands under ``project_dir`` and nowhere else.

    The replay is run against a throw-away tree, so a write that
    escaped it would land in the repository the test runs in — the one
    place where a stray file stays invisible until it is committed.
    Three snapshots make that checkable: the temporary tree (every new
    file must be inside the project directory), the working directory
    (any *relative* write would land there) and the repository itself
    (an absolute write to the checkout would land there).
    """
    base = load_fixture()
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)

    before_tmp = _tree(tmp_path)
    before_repo = _tree(REPO_ROOT, ignore=_is_coverage_artifact)

    refined = replay_refine(base, project_dir, reply_tasks=base)

    assert isinstance(refined, list)
    assert refined, "the replay must return the refined task list"
    assert all(isinstance(task, dict) for task in refined)

    # -- the replay landed on disk, inside the project directory ------
    new_files = _tree(tmp_path) - before_tmp
    assert new_files, "the replay must write its result to disk"
    assert all(
        str((tmp_path / name)).startswith(str(project_dir))
        for name in new_files
    ), f"the replay wrote outside the project directory: {sorted(new_files)}"

    # -- the working directory stayed empty ----------------------------
    assert list(outside.iterdir()) == [], (
        "the replay wrote into the working directory"
    )

    # -- the repository did not change ---------------------------------
    assert _tree(REPO_ROOT, ignore=_is_coverage_artifact) - before_repo == set(), (
        "the replay wrote into the repository"
    )

    # -- what landed is the task list it returned ----------------------
    written = project_dir / "tasks.json"
    assert written.is_file(), "the replay must persist the refined task list"
    payload = json.loads(written.read_text(encoding="utf-8"))
    assert [task["id"] for task in payload] == [
        task["id"] for task in refined
    ]

    # -- negative control: a real write is still caught -----------------
    #
    # The coverage exclusion above is what lets this test pass under
    # ``pytest-cov``; it is also the easiest way to make the test pass
    # for the wrong reason.  A snapshot that stopped reporting *any*
    # new file would let a replay that escaped into the repository look
    # exactly like one that did not.  So the detection is exercised
    # here, against a real file written into the real repository inside
    # the snapshot window -- and the control lives in THIS test on
    # purpose: a control that ran beside it in another xdist worker
    # would drop its file into this test's own window.
    stray = BACKEND_DIR / f"negative-control-stray-{os.getpid()}.txt"
    stray.unlink(missing_ok=True)  # a stale copy from a killed run
    before_control = _tree(REPO_ROOT, ignore=_is_coverage_artifact)
    try:
        stray.write_text(
            "a real write, not a coverage artifact\n", encoding="utf-8"
        )
        caught = _tree(REPO_ROOT, ignore=_is_coverage_artifact) - before_control
    finally:
        stray.unlink(missing_ok=True)

    assert os.path.relpath(stray, REPO_ROOT) in caught, (
        "the repository snapshot stopped reporting real writes -- the "
        "coverage exclusion is too broad"
    )

    # -- and the exclusion is narrow in the other direction too ---------
    #
    # The tracked ``.coveragerc`` starts with ".coverage" and is still
    # part of the snapshot: a prefix rule of ".coverage*" would have
    # dropped it, and with it any future file whose name merely starts
    # like a coverage artifact.
    assert ".coveragerc" in before_repo, (
        "the tracked .coveragerc must be part of the repository snapshot"
    )

    # The same rule, end to end, on a tree of our own: a coverage
    # artifact is invisible to the snapshot, a real file is not.
    fake_repo = tmp_path / "fake-repo"
    fake_repo.mkdir()
    (fake_repo / ".coverage.host.pid123.rand").write_text("x", encoding="utf-8")
    (fake_repo / "htmlcov").mkdir()
    (fake_repo / "htmlcov" / "index.html").write_text("<html>", encoding="utf-8")
    (fake_repo / "tasks.json").write_text("{}", encoding="utf-8")
    fake_snapshot = _tree(fake_repo, ignore=_is_coverage_artifact)
    assert ".coverage.host.pid123.rand" not in fake_snapshot, (
        "a coverage artifact must be invisible to the repository snapshot"
    )
    assert "htmlcov/index.html" not in fake_snapshot, (
        "a coverage report directory must be invisible to the repository "
        "snapshot"
    )
    assert "tasks.json" in fake_snapshot, (
        "a real file must be visible to the repository snapshot"
    )


@pytest.mark.unit
def test_replay_refine_uses_a_mock_model_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The model boundary is a mock, and the reply is the one we handed in.

    A replay must not reach a provider -- and it must not reach a
    hand-written merge either.  The boundary is a ``MagicMock`` whose
    ``query_json`` answers ``{"tasks": reply}``, so the task list that
    comes out is the list the model was given, which is what makes a
    replay a replay and not a second implementation.

    The mock is recorded here rather than taken on trust: the harness
    builds its model boundary out of ``harness.MagicMock``, and the
    recorded instance shows what the refiner was actually handed.
    """
    base = load_fixture()
    reply = [dict(task, title=f"REPLAYED::{task['title']}") for task in base]
    recorded = []

    class _RecordingMock(MagicMock):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            recorded.append(self)

    monkeypatch.setattr(harness_module, "MagicMock", _RecordingMock)

    refined = replay_refine(base, tmp_path / "proj", reply_tasks=reply)

    # The recorded list grows while it is inspected -- reading an
    # attribute off a mock can build a child mock, and every child is
    # recorded too -- so it is snapshotted before it is walked.
    candidates = list(recorded)
    boundaries = [
        mock
        for mock in candidates
        if isinstance(mock.query_json.return_value, dict)
        and "tasks" in mock.query_json.return_value
    ]
    assert boundaries, "the replay must drive the model through a MagicMock"

    boundary = boundaries[0]
    assert boundary.query_json.called, "the replay must ask the model"

    # The boundary answers the caller's reply.  The comparison is on
    # ids and titles rather than on the whole rows: the merge rewrites
    # ``depends_on`` on the model's own copy of the rows, so the rows
    # the mock still holds are not byte-identical to the ones the caller
    # passed -- but they are the ones the caller passed, and the
    # caller's own reply is untouched.
    answered = boundary.query_json.return_value["tasks"]
    assert [task["id"] for task in answered] == [task["id"] for task in reply]
    assert [task["title"] for task in answered] == [
        task["title"] for task in reply
    ]

    # And the reply is what came out: the merge carried the model's
    # titles, not the candidates' own.
    assert [task["title"] for task in refined] == [
        task["title"] for task in reply
    ]


@pytest.mark.unit
def test_load_provenance_describes_the_vendored_fixture() -> None:
    """The provenance travels with the fixture the harness loads.

    The two files are one artifact: the candidate list says *what* the
    accident produced, the provenance says *where it came from* and
    which bytes were vendored.  A harness that read one without the
    other would let a replay cite a fixture whose provenance no longer
    matches it.
    """
    provenance = load_provenance()

    assert provenance["plan_id"]
    assert provenance["base_commit"]
    assert provenance["dangling_edges"]
    assert provenance["dangling_edges"] == [
        ["18", "15"], ["21", "15"], ["22", "15"], ["23", "15"], ["24", "15"],
        ["25", "15"], ["27", "15"], ["28", "15"], ["29", "15"], ["30", "15"],
        ["39", "15"],
    ]
