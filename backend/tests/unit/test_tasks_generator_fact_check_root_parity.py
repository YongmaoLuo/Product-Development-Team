"""The tasks fact check runs against the tree the generation agent read.

Background
----------
The tasks generator's repository-fact check answers one question:
*do the repository references in this task list resolve against the
checkout the generation agent actually read?*  The agent reads exactly
one tree — the ``cwd`` its coding tool was built with — and every
citation in the list is relative to that tree.

So the fact-check base and the agent's working root must be the
**same** tree.  When they are not, the check does not merely become
useless, it becomes *wrong*: a list generated against tree A and
judged against tree B reports every citation of A as missing and every
citation of B as present — findings that are not findings at all, and
a clean report that is not clean.

This module pins that base:

* the caller names the tree — ``repo_root`` (the phase route hands
  over the coding tool's ``cwd``) or ``import_project_dir`` (the fast
  lane's own checkout) — then that tree is the **only** base.  If it
  cannot be used, the check is **skipped** and the report says why; it
  is never run against a different tree;
* the caller names neither — then the plan's first declared workspace
  that exists on disk is the base (the declaration the plan itself
  made).

What is pinned here is the *observable* outcome — the report written
to ``plan_dir/repo_fact_report.json`` (``skipped`` /
``skipped_reason`` / ``findings``) — and not the name of a private
method: the base is a property of the run, not of an implementation.

TDD spec
--------
1. ``test_the_named_root_is_the_only_base``
2. ``test_the_named_root_wins_over_the_named_import_checkout``
3. ``test_the_named_import_checkout_is_the_only_base``
4. ``test_a_named_root_that_does_not_exist_skips_instead_of_using_another_tree``
5. ``test_a_named_root_equal_to_the_plan_directory_skips_instead_of_using_another_tree``
6. ``test_a_named_import_checkout_that_does_not_exist_skips_instead_of_using_another_tree``
7. ``test_the_declared_workspace_is_the_base_when_the_caller_named_nothing``
"""

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2] \
    if not os.environ.get("PDT_DEV_REPO") \
    else Path(os.environ["PDT_DEV_REPO"]) / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


import tasks_generator as _tg  # noqa: E402


#: A marker only the first fake repository registers.
MARKER_ONLY_IN_A = "pytest.mark.only_in_a"

#: A marker only the second fake repository registers.
MARKER_ONLY_IN_B = "pytest.mark.only_in_b"

#: A citation that resolves only inside the first fake repository.
FILE_ONLY_IN_A = "backend/only_in_a.py:2"

#: A citation that resolves only inside the second fake repository.
FILE_ONLY_IN_B = "backend/only_in_b.py:2"


class MockCodingTool:
    """A coding tool that answers nothing — no model is called here."""

    def query(self, *args, **kwargs):  # pragma: no cover — unused
        return ""

    def query_json(self, *args, **kwargs):  # pragma: no cover — unused
        return {}


def _make_tree(prefix: str, marker: str, file_name: str) -> Path:
    """A fake repository with its own marker registry and its own file.

    The two trees are told apart by what they register and what they
    hold, so a finding tells which tree the check ran against.
    """
    root = Path(tempfile.mkdtemp(prefix=prefix))
    (root / "pytest.ini").write_text(
        "[pytest]\n"
        "markers =\n"
        "    %s: A marker only this tree registers.\n" % marker,
        encoding="utf-8",
    )
    (root / "backend").mkdir()
    (root / "backend" / file_name).write_text(
        "a = 1\nb = 2\nc = 3\n", encoding="utf-8"
    )
    return root


def _task(description: str = "") -> Dict[str, Any]:
    """One task in the shape the generator hands around."""
    return {
        "id": "1",
        "title": "a task",
        "description": description,
        "status": "pending",
    }


@pytest.fixture
def plan_dir():
    """A fresh plan directory."""
    d = Path(tempfile.mkdtemp(prefix="ac-tasks-fact-parity-plan-"))
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def tree_a():
    """The first fake repository."""
    d = _make_tree("ac-tasks-fact-parity-a-", "only_in_a", "only_in_a.py")
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def tree_b():
    """The second fake repository."""
    d = _make_tree("ac-tasks-fact-parity-b-", "only_in_b", "only_in_b.py")
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def plans_dir(monkeypatch):
    """Redirect the plans root so the execution log stays in /tmp."""
    d = Path(tempfile.mkdtemp(prefix="ac-tasks-fact-parity-plans-"))
    monkeypatch.setenv("PDT_PLANS_DIR", str(d))
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _declare_workspace(plan_dir: Path, workspace: Path) -> None:
    """Let the plan declare *workspace* as its own checkout."""
    (plan_dir / "prd.json").write_text(
        json.dumps({
            "constraints": {
                "primary_project_dir": str(workspace),
            },
        }),
        encoding="utf-8",
    )


def _install_generation_stubs(monkeypatch, gen, tasks_data):
    """Make ``generate()`` run the pipeline's tail and nothing else.

    The model call, the preflight reviewer and the prompt builder are
    replaced; everything after them — the fact check and the report —
    is the production code under test.
    """
    monkeypatch.setattr(gen, "_run_preflight_gate", lambda: None)
    monkeypatch.setattr(
        gen, "_build_plan_prompts", lambda *a, **k: ("prompt", "system")
    )
    monkeypatch.setattr(
        gen, "_generate_with_prompt", lambda *a, **k: tasks_data
    )


def _read_report(plan_dir: Path) -> Dict[str, Any]:
    """The tasks section of the plan's fact report."""
    report_path = plan_dir / "repo_fact_report.json"
    assert report_path.exists(), (
        f"{report_path} was not written by the tasks generation"
    )
    return json.loads(report_path.read_text(encoding="utf-8"))["tasks"]


def _references(tasks_report: Dict[str, Any]) -> List[str]:
    """The references the report lists as findings."""
    return [finding["reference"] for finding in tasks_report["findings"]]


#: A task list that cites one fact of each tree, so the findings say
#: which tree the check ran against.
_CITATIONS_BOTH_TREES = (
    "改 %s 与 %s，并加上 %s 与 %s"
    % (FILE_ONLY_IN_A, FILE_ONLY_IN_B, MARKER_ONLY_IN_A, MARKER_ONLY_IN_B)
)


# ---------------------------------------------------------------------------
# 1. A tree the caller named is the only base.
# ---------------------------------------------------------------------------

def test_the_named_root_is_the_only_base(
    plan_dir, tree_a, tree_b, monkeypatch
):
    """The constructor's root is judged, and the declaration is not.

    The generation agent read the tree the caller named, so that tree
    is the base: a citation that resolves only in the *declared*
    workspace is a finding, and one that resolves only in the named
    tree is not.
    """
    _declare_workspace(plan_dir, tree_b)
    gen = _tg.TasksGenerator(
        MockCodingTool(), plan_dir, repo_root=tree_a,
    )
    _install_generation_stubs(monkeypatch, gen, {
        "tasks": [_task(_CITATIONS_BOTH_TREES)],
    })

    gen.generate()

    report = _read_report(plan_dir)
    assert report["skipped"] is False, (
        f"the named root is usable, so the check must run; got: {report}"
    )
    assert report["skipped_reason"] is None
    assert sorted(_references(report)) == sorted(
        [MARKER_ONLY_IN_B, FILE_ONLY_IN_B]
    ), (
        "the findings must be judged against the named tree; got: "
        f"{report}"
    )


def test_the_named_root_wins_over_the_named_import_checkout(
    plan_dir, tree_a, tree_b, monkeypatch
):
    """Two named trees: the constructor's root is the base."""
    gen = _tg.TasksGenerator(
        MockCodingTool(), plan_dir,
        repo_root=tree_a,
        import_project_dir=str(tree_b),
    )
    _install_generation_stubs(monkeypatch, gen, {
        "tasks": [_task(_CITATIONS_BOTH_TREES)],
    })

    gen.generate()

    report = _read_report(plan_dir)
    assert sorted(_references(report)) == sorted(
        [MARKER_ONLY_IN_B, FILE_ONLY_IN_B]
    ), (
        "the constructor's root must be the base; got: %s" % (report,)
    )


def test_the_named_import_checkout_is_the_only_base(
    plan_dir, tree_a, tree_b, monkeypatch
):
    """The fast lane's own checkout is judged, and the declaration is not."""
    _declare_workspace(plan_dir, tree_b)
    gen = _tg.TasksGenerator(
        MockCodingTool(), plan_dir, import_project_dir=str(tree_a),
    )
    _install_generation_stubs(monkeypatch, gen, {
        "tasks": [_task(_CITATIONS_BOTH_TREES)],
    })

    gen.generate()

    report = _read_report(plan_dir)
    assert report["skipped"] is False, (
        f"the named checkout is usable, so the check must run; got: {report}"
    )
    assert sorted(_references(report)) == sorted(
        [MARKER_ONLY_IN_B, FILE_ONLY_IN_B]
    ), (
        "the findings must be judged against the named checkout; got: "
        f"{report}"
    )


# ---------------------------------------------------------------------------
# 2. A named tree that cannot be used ⇒ skip, never another tree.
# ---------------------------------------------------------------------------

def test_a_named_root_that_does_not_exist_skips_instead_of_using_another_tree(
    plan_dir, tree_b, monkeypatch
):
    """The named tree is not on disk ⇒ the check is skipped.

    Falling back to the declared workspace would judge the list
    against a tree the agent never read: every finding would be about
    the wrong checkout.
    """
    _declare_workspace(plan_dir, tree_b)
    gen = _tg.TasksGenerator(
        MockCodingTool(), plan_dir, repo_root=plan_dir / "nowhere",
    )
    _install_generation_stubs(monkeypatch, gen, {
        "tasks": [_task(_CITATIONS_BOTH_TREES)],
    })

    gen.generate()

    report = _read_report(plan_dir)
    assert report["skipped"] is True, (
        f"a named root that does not exist must skip the check; got: {report}"
    )
    assert report["skipped_reason"] == "no_repo_root"
    assert report["findings"] == []
    assert report["findings_count"] == 0


def test_a_named_root_equal_to_the_plan_directory_skips_instead_of_using_another_tree(
    plan_dir, tree_b, monkeypatch
):
    """The plan directory is not a repository ⇒ the check is skipped."""
    _declare_workspace(plan_dir, tree_b)
    gen = _tg.TasksGenerator(
        MockCodingTool(), plan_dir, repo_root=plan_dir,
    )
    _install_generation_stubs(monkeypatch, gen, {
        "tasks": [_task(_CITATIONS_BOTH_TREES)],
    })

    gen.generate()

    report = _read_report(plan_dir)
    assert report["skipped"] is True, (
        f"the plan directory must not become the base; got: {report}"
    )
    assert report["skipped_reason"] == "no_repo_root"
    assert report["findings"] == []


def test_a_named_import_checkout_that_does_not_exist_skips_instead_of_using_another_tree(
    plan_dir, tree_b, monkeypatch
):
    """The named checkout is not on disk ⇒ the check is skipped."""
    _declare_workspace(plan_dir, tree_b)
    gen = _tg.TasksGenerator(
        MockCodingTool(), plan_dir,
        import_project_dir=str(plan_dir / "nowhere"),
    )
    _install_generation_stubs(monkeypatch, gen, {
        "tasks": [_task(_CITATIONS_BOTH_TREES)],
    })

    gen.generate()

    report = _read_report(plan_dir)
    assert report["skipped"] is True, (
        f"a named checkout that does not exist must skip the check; "
        f"got: {report}"
    )
    assert report["skipped_reason"] == "no_repo_root"
    assert report["findings"] == []


# ---------------------------------------------------------------------------
# 3. Nobody named a tree ⇒ the plan's declaration is the base.
# ---------------------------------------------------------------------------

def test_the_declared_workspace_is_the_base_when_the_caller_named_nothing(
    plan_dir, tree_a, tree_b, monkeypatch
):
    """The declaration still decides when the caller named nothing.

    The fallback is what a plan that only has its own documents runs
    against; dropping it would leave those plans unchecked.
    """
    _declare_workspace(plan_dir, tree_b)
    gen = _tg.TasksGenerator(MockCodingTool(), plan_dir)
    _install_generation_stubs(monkeypatch, gen, {
        "tasks": [_task(_CITATIONS_BOTH_TREES)],
    })

    gen.generate()

    report = _read_report(plan_dir)
    assert report["skipped"] is False, (
        f"the declared workspace is usable, so the check must run; "
        f"got: {report}"
    )
    assert report["skipped_reason"] is None
    assert sorted(_references(report)) == sorted(
        [MARKER_ONLY_IN_A, FILE_ONLY_IN_A]
    ), (
        "the findings must be judged against the declared workspace; "
        f"got: {report}"
    )
