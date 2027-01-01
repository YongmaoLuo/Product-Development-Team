"""A base-merge repair task must run in the project tree, not in a copy.

The accident this pins down
---------------------------
PR #414 gave every task attempt its own private copy of the project
tree (``git-cow``).  The attempt's change set comes back as a patch
that is applied to the project tree and recorded by a one-parent
checkpoint commit.

That is right for a task whose deliverable is a set of edited files.
It is wrong for a **base merge**: the deliverable of a base merge is a
MERGE COMMIT — a commit with two parents, the second one the base —
and the round's probe asks whether the base is an **ancestor** of HEAD
(``git merge-base --is-ancestor <base> HEAD``).  A patch cannot carry
that: applied to the project tree it produces an ordinary one-parent
commit, and the ancestry the probe asks about is gone.

The production symptom was a base conflict that never went away: the
probe still said "the base is not an ancestor", the round wrote the
same repair task again, and the run walked into the repeated-failure
guard and reported the plan as failed.

What these tests pin down
--------------------------
1. A base-merge task runs in the PROJECT tree: the merge commit it
   produces is in the project's history with two parents, and the base
   is an ancestor of the project's HEAD.
2. Every other task still runs in a private copy — the per-attempt copy
   is what keeps a sibling's edits out of this attempt's change set,
   and it must not be switched off to fix the merge.
3. The marker that tells the two apart is the line the base-drift
   description builder writes, and only that line: the merge-**audit**
   repair task is a different task, and it is not a base merge.
"""

from __future__ import annotations

import subprocess
import sys
import uuid
from pathlib import Path
from unittest.mock import MagicMock

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

#: The file the base branch brings in. The merge is what puts it in.
BASE_FILE = "docs/base.md"

#: The file the project branch owns.
OURS_FILE = "docs/ours.md"

#: The line the base-merge description carries — the mark the executor
#: reads to tell a base merge from every other task.
BASE_MERGE_MARKER = "任务类型: base 合并"

#: A description shaped like the one the base-drift builder writes.
BASE_MERGE_DESCRIPTION = (
    "plan=pdt-demo\n"
    "任务类型: base 合并（不是产品代码修复）\n"
    "base_sha: 0123456789abcdef\n"
    "修复步骤：\n"
    "1. git merge 0123456789abcdef —— 把 base 合并进当前分支\n"
)

#: An ordinary task's description: nothing says "merge" about it.
ORDINARY_DESCRIPTION = "Update the documentation to describe the new flag.\n"


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _parents(repo: Path, ref: str = "HEAD") -> list[str]:
    """The parents of ``ref`` — one for an ordinary commit, two for a merge."""
    line = _git(repo, "log", "-1", "--format=%P", ref)
    return line.split() if line else []


def _merge_commits(repo: Path) -> list[list[str]]:
    """The parents of every merge commit in the repository's history."""
    merges: list[list[str]] = []
    for line in _git(repo, "log", "--merges", "--format=%P").splitlines():
        tokens = line.split()
        if len(tokens) >= 2:
            merges.append(tokens)
    return merges


@pytest.fixture()
def fake_git_cow(tmp_path: Path, monkeypatch) -> Path:
    """A stand-in for ``git-cow``, installed as ``PDT_GIT_COW_BIN``.

    It copies the template tree the way ``git-cow copy`` does: the whole
    tree, with its own ``.git`` DIRECTORY (so the copy is an independent
    repository and not a linked worktree).
    """
    script = tmp_path / "fake-git-cow"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, shutil, sys\n"
        "args = [a for a in sys.argv[1:] if not a.startswith('--')]\n"
        "template, dest = args[-2], args[-1]\n"
        "shutil.copytree(template, dest, symlinks=True)\n"
        "print(json.dumps({'method': 'copytree', 'path': dest}))\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(script))
    # The suite pins the mode off; this file is about the isolated path,
    # so it turns it on for its own tests.
    monkeypatch.setenv("PDT_TASK_WORKSPACE", "1")
    return script


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    """A repository whose base branch has moved on and is not an ancestor."""
    root = tmp_path / "repo"
    (root / "docs").mkdir(parents=True)
    (root / OURS_FILE).write_text("ours\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "merge@example.com")
    _git(root, "config", "user.name", "base merge")
    _git(root, "add", OURS_FILE)
    _git(root, "commit", "-q", "-m", "ours")
    main_branch = _git(root, "rev-parse", "--abbrev-ref", "HEAD")

    # The base branch moves on: a commit that is NOT an ancestor of the
    # project branch, which is what "the base drifted" means.
    _git(root, "checkout", "-q", "-b", "base")
    (root / BASE_FILE).write_text("base\n", encoding="utf-8")
    _git(root, "add", BASE_FILE)
    _git(root, "commit", "-q", "-m", "base work")

    # ... and the project branch moves on too, so the merge is a real one
    # with two parents rather than a fast-forward.
    _git(root, "checkout", "-q", main_branch)
    (root / OURS_FILE).write_text("ours, edited\n", encoding="utf-8")
    _git(root, "commit", "-q", "-am", "ours, edited")
    return root


@pytest.fixture()
def plan_dir(tmp_path: Path) -> Path:
    """The plan directory — the state root of the run."""
    root = tmp_path / "plan"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _make_task(task_id: str, description: str, declares: list[str],
               test_command: str = ""):
    from task import SubTask

    return SubTask(
        id=task_id,
        title="Merge the base into this branch",
        description=description,
        test_command=test_command,
        files_to_modify=list(declares),
    )


def _make_agent(repo: Path, plan_dir: Path):
    """An ``AutonomousAgent`` skeleton over a real tmp repository.

    The pieces around the change under test are neutralised — the
    pre-flight, the cross-verification, the audit second pass — so that
    what a test observes is the workspace and the merge, and nothing
    else.  The git manager and the rollback manager are REAL: the
    commits in the project's history are what the tests read.
    """
    from agent import AutonomousAgent
    from git_manager import GitManager
    from rollback_manager import RollbackManager

    agent = AutonomousAgent.__new__(AutonomousAgent)
    agent.project_dir = repo
    agent.subagent_cfg = None
    agent.logger = MagicMock()
    agent.config = MagicMock()
    agent.config.executor_system_prompt = "fake prompt"
    agent.executor = MagicMock()
    agent.executor.had_previous_timeout.return_value = False
    agent.retry_manager = MagicMock()
    agent.retry_manager.get_retry_prompt_modifier.return_value = ""
    agent.task_manager = MagicMock()
    agent.task_manager.tasks_file = plan_dir / "tasks.json"
    agent.task_manager.record_task_superseded.return_value = False
    agent.plan_id = "pdt-base-merge-workspace"
    agent.rollback_manager = RollbackManager(str(repo))
    agent._session_task_completed_counts = {}
    agent._failure_occurrences = {}
    agent._refinement_count = 0
    agent.git_manager = GitManager(str(repo))
    agent.coding_tool = MagicMock()

    agent._preflight_test_command_skip = MagicMock(return_value=False)
    agent._parse_test_result = MagicMock(return_value=(True, ""))
    agent._cross_verify_test_result = MagicMock(return_value=(True, ""))
    agent._task_declared_files_exist = MagicMock(return_value=True)
    agent._get_git_diff_stat_for_review = MagicMock(return_value="")
    agent._refine_after_failure = MagicMock()
    agent._persist_task_status = MagicMock()
    agent._audit_task_second_pass = MagicMock(return_value=(True, ""))
    return agent


def _events(logger, level: str, event: str) -> list:
    """Every call to ``logger.<level>`` whose FIRST argument is ``event``."""
    return [
        call for call in getattr(logger, level).call_args_list
        if call.args and call.args[0] == event
    ]


def _spy_on_workspace_creation(monkeypatch) -> list:
    """Record every ``create_task_workspace`` call the executor makes."""
    import agent as agent_module

    calls: list = []
    original = agent_module.create_task_workspace

    def _spy(*args, **kwargs):
        calls.append((args, kwargs))
        return original(*args, **kwargs)

    monkeypatch.setattr(agent_module, "create_task_workspace", _spy)
    return calls


# ---------------------------------------------------------------------------
# 1. A base merge runs in the project tree, and its merge commit survives
# ---------------------------------------------------------------------------


def test_a_base_merge_task_merges_in_the_project_tree(
    repo: Path, plan_dir: Path, fake_git_cow: Path, monkeypatch,
):
    """The merge commit has to be in the PROJECT's history.

    This drives the real ``_execute_task_with_retry`` against a real
    repository, because the thing under test is where the attempt WORKS:
    a copy of the tree cannot be observed from the project afterwards,
    and the bug is precisely that the merge did not land in the project.
    """
    agent = _make_agent(repo, plan_dir)
    base_sha = _git(repo, "rev-parse", "base")
    task = _make_task(
        f"repair-r1-{uuid.uuid4().hex[:8]}",
        BASE_MERGE_DESCRIPTION,
        declares=[BASE_FILE],
        test_command=(
            f'git merge-base --is-ancestor {base_sha} HEAD '
            '&& test -z "$(git ls-files -u)"'
        ),
    )
    workspace_calls = _spy_on_workspace_creation(monkeypatch)
    trees: list[Path] = []

    def _fake_query(*_args, **_kwargs) -> str:
        tree = agent._attempt_project_dir(task)
        trees.append(tree)
        subprocess.run(
            ["git", "merge", "--no-ff", "-m", "Merge the base", base_sha],
            cwd=str(tree),
            check=True,
            capture_output=True,
            text=True,
        )
        return "Done.\nTEST_RESULT: PASSED"

    agent.coding_tool.query.side_effect = _fake_query

    ok = agent._execute_task_with_retry(task, max_retries=1)

    assert trees, "the sub-agent never ran"
    assert trees[0] == repo, (
        "the base merge ran in a private copy of the tree — its merge "
        "commit cannot survive the landing, and the base never becomes "
        "an ancestor of the project's HEAD"
    )
    assert workspace_calls == [], (
        "a base merge task asked for a private copy of the tree; the "
        f"calls were: {workspace_calls!r}"
    )
    merges = _merge_commits(repo)
    assert merges, (
        "the project's history holds no merge commit — the base merge "
        "did not land in the project tree"
    )
    assert any(base_sha in parents for parents in merges), (
        "no merge commit in the project's history has the base as a "
        f"parent; merges: {merges!r}"
    )
    assert subprocess.run(
        ["git", "merge-base", "--is-ancestor", base_sha, "HEAD"],
        cwd=str(repo),
        capture_output=True,
        text=True,
    ).returncode == 0, (
        "the base is not an ancestor of the project's HEAD — the merge "
        "commit was flattened into an ordinary commit"
    )
    assert ok is True, "the base merge task did not complete"


def test_a_base_merge_task_is_told_it_runs_in_the_project_directory(
    repo: Path, plan_dir: Path, fake_git_cow: Path,
):
    """The skip is said out loud, so an operator can see why.

    The event name is the contract: ``task_workspace_skipped_base_merge``
    is what tells a reader that this attempt had no private copy — and
    why.
    """
    agent = _make_agent(repo, plan_dir)
    base_sha = _git(repo, "rev-parse", "base")
    task = _make_task(
        f"repair-r1-{uuid.uuid4().hex[:8]}",
        BASE_MERGE_DESCRIPTION,
        declares=[BASE_FILE],
    )

    def _fake_query(*_args, **_kwargs) -> str:
        tree = agent._attempt_project_dir(task)
        subprocess.run(
            ["git", "merge", "--no-ff", "-m", "Merge the base", base_sha],
            cwd=str(tree),
            check=True,
            capture_output=True,
            text=True,
        )
        return "Done.\nTEST_RESULT: PASSED"

    agent.coding_tool.query.side_effect = _fake_query

    agent._execute_task_with_retry(task, max_retries=1)

    skipped = _events(agent.logger, "info", "task_workspace_skipped_base_merge")
    assert skipped, (
        "the executor did not log the base-merge skip — an attempt that "
        "has no private copy is indistinguishable from a degraded run"
    )
    detail = " ".join(
        str(arg) for call in skipped for arg in call.args[1:]
    )
    assert "base merge task runs in the project directory" in detail, (
        f"the skip log does not say the task runs in the project "
        f"directory; detail: {detail!r}"
    )


# ---------------------------------------------------------------------------
# 2. Every other task still runs in a private copy
# ---------------------------------------------------------------------------


def test_an_ordinary_task_still_runs_in_a_private_copy(
    repo: Path, plan_dir: Path, fake_git_cow: Path, monkeypatch,
):
    """The per-attempt copy must survive the fix for the base merge.

    The copy is what keeps a sibling's edits out of this attempt's
    change set.  A fix that turned the copy off for every task would
    make the base merge work and break everything else — so this is
    pinned here, on the same production entry as the fix.
    """
    agent = _make_agent(repo, plan_dir)
    task = _make_task(
        f"repair-r1-{uuid.uuid4().hex[:8]}",
        ORDINARY_DESCRIPTION,
        declares=[OURS_FILE],
    )
    workspace_calls = _spy_on_workspace_creation(monkeypatch)
    trees: list[Path] = []

    def _fake_query(*_args, **_kwargs) -> str:
        tree = agent._attempt_project_dir(task)
        trees.append(tree)
        (tree / OURS_FILE).write_text("updated\n", encoding="utf-8")
        return "Done.\nTEST_RESULT: PASSED"

    agent.coding_tool.query.side_effect = _fake_query

    ok = agent._execute_task_with_retry(task, max_retries=1)

    assert ok is True, "the ordinary task did not complete"
    assert trees, "the sub-agent never ran"
    assert trees[0] != repo, (
        "the ordinary task ran in the project tree itself — the private "
        "copy is not being used any more"
    )
    assert len(workspace_calls) == 1, (
        "an ordinary task asked for "
        f"{len(workspace_calls)} private copies; expected exactly one"
    )
    assert not _events(
        agent.logger, "info", "task_workspace_skipped_base_merge"
    ), (
        "an ordinary task was treated as a base merge — the marker "
        "matches more than the base-merge description"
    )
    assert _events(agent.logger, "info", "task_workspace_created"), (
        "the executor did not report that it made a private copy"
    )


# ---------------------------------------------------------------------------
# 3. The marker is the builder's line, and only that line
# ---------------------------------------------------------------------------


def test_the_marker_recognises_the_base_merge_description():
    """The pure function behind the decision."""
    from base_drift import is_base_merge_task_description

    assert is_base_merge_task_description(BASE_MERGE_DESCRIPTION) is True
    assert is_base_merge_task_description(ORDINARY_DESCRIPTION) is False
    assert is_base_merge_task_description("") is False
    assert is_base_merge_task_description(None) is False


def test_the_marker_is_the_line_the_builder_writes():
    """The real builder's output is recognised; the audit task's is not.

    The base-drift channel writes two different repair tasks: one that
    merges the base in, and one that fixes the CONTENT of a merge that
    an auditor rejected.  The second one is not a merge — the merge is
    already in the tree — so it must not be mistaken for one.
    """
    from base_drift import (
        build_conflict_repair_task,
        is_base_merge_task_description,
    )

    conflict = build_conflict_repair_task(
        {
            "conflict_files": [
                {"path": OURS_FILE, "conflict_blocks": 2},
            ],
            "base_ref": "origin/main",
            "base_sha": "0123456789abcdef0123456789abcdef01234567",
            "behind": 3,
        },
        plan_id="pdt-demo",
        project_dir="/tmp/project",
        round_number=1,
    )
    assert conflict is not None
    assert BASE_MERGE_MARKER in conflict["description"], (
        "the base-merge description no longer carries the marker line — "
        "the executor's decision would be made on a line that is gone"
    )
    assert is_base_merge_task_description(conflict["description"]) is True

    audit = build_conflict_repair_task(
        {
            "conflict_files": [
                {"path": OURS_FILE, "conflict_blocks": 2},
            ],
            "base_ref": "origin/main",
            "base_sha": "0123456789abcdef0123456789abcdef01234567",
            "behind": 3,
            "merge_audit": {
                "merge_sha": "89abcdef",
                "parents": ["1111111", "2222222"],
                "base": "3333333",
                "verdict": "fail",
                "reason": "the merged content dropped a side",
                "summary": "one file",
                "files": [],
            },
        },
        plan_id="pdt-demo",
        project_dir="/tmp/project",
        round_number=1,
    )
    assert audit is not None
    assert is_base_merge_task_description(audit["description"]) is False, (
        "the merge-audit repair task was taken for a base merge — it "
        "delivers a content fix, not a merge commit"
    )
