"""The per-attempt workspace module: copy, reset, patch, land.

What is worth pinning here
---------------------------
The module has four jobs, and each of them has a failure mode that
looks like success:

* **copy** — a copy that is not independent (a linked worktree, a
  shared object store) is not a copy at all, and a copy that is not a
  repository cannot be committed in;
* **reset** — a copy that carries the source's uncommitted changes is
  not a clean copy, and the whole point of the copy is that the
  attempt starts from HEAD;
* **patch** — a patch that misses the files the attempt CREATED is not
  the attempt's change set;
* **land** — a patch that cannot be applied must leave the project tree
  exactly as it was.  A half-applied patch leaves conflict markers in
  the tree, and the next attempt inherits them.

The degradation path is pinned too: a missing ``git-cow`` must not
fail a run, it must run the attempt in the project directory and say
so.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from task_workspace import (  # noqa: E402
    WORKSPACE_ENV,
    WorkspacePatchError,
    create_task_workspace,
    default_workspace_root,
    land_workspace_patch,
    reset_workspace_to_head,
    resolve_git_cow_bin,
    workspace_mode,
    workspace_patch,
)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    """A tiny git repository with one committed file."""
    root = tmp_path / "repo"
    root.mkdir()
    (root / "f.txt").write_text("a\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "ws@example.com")
    _git(root, "config", "user.name", "task workspace")
    _git(root, "add", "f.txt")
    _git(root, "commit", "-q", "-m", "base")
    return root


@pytest.fixture()
def fake_git_cow(tmp_path: Path) -> Path:
    """A stand-in for ``git-cow``: copies the tree, ``.git`` and all.

    It speaks both verbs the workspace uses:

    * ``copy`` — the whole tree, ``.git`` and all;
    * ``add`` — a linked worktree at the given commit, with the
      checkout's own untracked files along (which is what
      ``git-cow add --untracked`` does).

    The ``add`` half shells out to ``git worktree add``, because the
    linked-worktree path reads the worktree's admin directory (its
    ``HEAD`` and its ``index``) — a fake that did not produce a real
    linked worktree would test nothing.
    """
    script = tmp_path / "fake-git-cow"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, shutil, subprocess, sys\n"
        "argv = sys.argv[1:]\n"
        "cwd = None\n"
        "if '-C' in argv:\n"
        "    i = argv.index('-C')\n"
        "    cwd = argv[i + 1]\n"
        "    argv = argv[:i] + argv[i + 2:]\n"
        "verb = argv[0]\n"
        "positional = [a for a in argv[1:] if not a.startswith('--')]\n"
        "def run(args):\n"
        "    return subprocess.run(args, cwd=cwd, check=True,\n"
        "                          capture_output=True, text=True)\n"
        "if verb == 'copy':\n"
        "    template, dest = positional[-2], positional[-1]\n"
        "    shutil.copytree(template, dest, symlinks=True)\n"
        "    print(json.dumps({'method': 'copytree', 'path': dest}))\n"
        "elif verb == 'add':\n"
        "    path, commit = positional[-2], positional[-1]\n"
        "    run(['git', 'worktree', 'add', '--detach', path, commit])\n"
        "    listing = run(['git', 'ls-files', '--others',\n"
        "                   '--exclude-standard', '--directory']).stdout\n"
        "    ignored = run(['git', 'ls-files', '--others', '--ignored',\n"
        "                   '--exclude-standard', '--directory']).stdout\n"
        "    for line in (listing + ignored).splitlines():\n"
        "        line = line.strip()\n"
        "        if not line:\n"
        "            continue\n"
        "        rel = line.rstrip('/')\n"
        "        src = os.path.join(cwd, rel)\n"
        "        dst = os.path.join(path, rel)\n"
        "        if os.path.exists(dst):\n"
        "            continue\n"
        "        if os.path.isdir(src):\n"
        "            shutil.copytree(src, dst, symlinks=True)\n"
        "        elif os.path.exists(src):\n"
        "            os.makedirs(os.path.dirname(dst), exist_ok=True)\n"
        "            shutil.copy2(src, dst, follow_symlinks=False)\n"
        "    print(json.dumps({'method': 'worktree', 'path': path}))\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


@pytest.fixture()
def worktree_repo(tmp_path: Path) -> Path:
    """A LINKED WORKTREE — the shape the executor's project tree has.

    ``git-cow copy`` refuses this shape outright ("``.git`` is a
    file, so this is a linked worktree"), and the executor's plan
    worktrees are exactly this shape, so a copy path that only works
    for an ordinary repository is a copy path that never runs.
    """
    main = tmp_path / "main"
    main.mkdir()
    _git(main, "init", "-q")
    _git(main, "config", "user.email", "ws@example.com")
    _git(main, "config", "user.name", "task workspace")
    (main / "f.txt").write_text("a\n", encoding="utf-8")
    _git(main, "add", "f.txt")
    _git(main, "commit", "-q", "-m", "base")
    worktree = tmp_path / "wt"
    _git(main, "worktree", "add", "-q", "--detach", str(worktree), "HEAD")
    return worktree


# ---------------------------------------------------------------------------
# the mode knob
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value,expected",
    [
        ("", "auto"),
        ("0", "off"),
        ("off", "off"),
        ("FALSE", "off"),
        ("1", "on"),
        ("on", "on"),
        ("true", "on"),
        ("nonsense", "auto"),
    ],
)
def test_the_mode_knob_is_read_from_the_environment(
    monkeypatch, value: str, expected: str,
):
    monkeypatch.setenv(WORKSPACE_ENV, value)
    assert workspace_mode() == expected


def test_the_workspace_is_off_when_the_mode_says_so(
    repo: Path, tmp_path: Path, monkeypatch,
):
    monkeypatch.setenv(WORKSPACE_ENV, "off")
    workspace = create_task_workspace(
        repo, tmp_path / "ws", "task-1", 1,
    )
    assert workspace.enabled is False
    assert WORKSPACE_ENV in workspace.reason


# ---------------------------------------------------------------------------
# the binary
# ---------------------------------------------------------------------------


def test_the_git_cow_binary_is_named_by_the_environment(
    tmp_path: Path, monkeypatch,
):
    script = tmp_path / "git-cow"
    script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    script.chmod(0o755)
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(script))
    assert resolve_git_cow_bin() == str(script)


def test_a_missing_git_cow_degrades_instead_of_failing(
    repo: Path, tmp_path: Path, monkeypatch,
):
    """A machine without ``git-cow`` must still be able to run a plan."""
    monkeypatch.setenv(WORKSPACE_ENV, "auto")
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(tmp_path / "absent"))
    monkeypatch.setattr(
        "task_workspace.GIT_COW_BIN_CANDIDATES", ("/nonexistent/git-cow",)
    )
    monkeypatch.setattr("task_workspace.shutil.which", lambda _name: None)
    workspace = create_task_workspace(repo, tmp_path / "ws", "task-1", 1)
    assert workspace.enabled is False
    assert workspace.path is None
    assert "git-cow" in workspace.reason


# ---------------------------------------------------------------------------
# the copy
# ---------------------------------------------------------------------------


def test_the_copy_is_an_independent_repository_at_head(
    repo: Path, tmp_path: Path, fake_git_cow: Path, monkeypatch,
):
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))
    monkeypatch.setenv(WORKSPACE_ENV, "on")

    # The source tree is dirty: the copy must not be.
    (repo / "f.txt").write_text("dirty\n", encoding="utf-8")
    (repo / "untracked.txt").write_text("new\n", encoding="utf-8")

    workspace = create_task_workspace(repo, tmp_path / "ws", "task-1", 1)
    try:
        assert workspace.enabled is True
        assert workspace.path is not None
        assert (workspace.path / ".git").is_dir(), (
            "the copy has no independent .git directory"
        )
        assert (workspace.path / "f.txt").read_text(encoding="utf-8") == "a\n", (
            "the copy carries the source's uncommitted changes"
        )
        assert not (workspace.path / "untracked.txt").exists(), (
            "the copy carries the source's untracked files"
        )
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(workspace.path),
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        assert head == workspace.head
    finally:
        workspace.destroy()
    assert not workspace.path.exists(), "the copy was not deleted"


def test_the_copy_keeps_the_ignored_files_the_tests_need(
    repo: Path, tmp_path: Path, fake_git_cow: Path, monkeypatch,
):
    """A virtualenv is not a change set, and deleting it breaks the run."""
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))
    monkeypatch.setenv(WORKSPACE_ENV, "on")
    (repo / ".gitignore").write_text(".venv/\n", encoding="utf-8")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-q", "-m", "ignore")
    (repo / ".venv").mkdir()
    (repo / ".venv" / "python").write_text("binary\n", encoding="utf-8")

    workspace = create_task_workspace(repo, tmp_path / "ws", "task-1", 1)
    try:
        assert workspace.enabled is True
        assert (workspace.path / ".venv" / "python").exists(), (
            "the copy lost the project's ignored files"
        )
    finally:
        workspace.destroy()


def test_the_reset_puts_a_dirty_copy_back_at_head(
    repo: Path, tmp_path: Path,
):
    copy = tmp_path / "copy"
    _git(repo, "clone", "-q", str(repo), str(copy))
    (copy / "f.txt").write_text("dirty\n", encoding="utf-8")
    (copy / "extra.txt").write_text("new\n", encoding="utf-8")
    head = reset_workspace_to_head(copy)
    assert (copy / "f.txt").read_text(encoding="utf-8") == "a\n"
    assert not (copy / "extra.txt").exists()
    assert head == subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(copy),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


# ---------------------------------------------------------------------------
# the patch and the landing
# ---------------------------------------------------------------------------


def test_the_patch_carries_the_files_the_attempt_created(
    repo: Path, tmp_path: Path, fake_git_cow: Path, monkeypatch,
):
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))
    monkeypatch.setenv(WORKSPACE_ENV, "on")
    workspace = create_task_workspace(repo, tmp_path / "ws", "task-1", 1)
    try:
        (workspace.path / "f.txt").write_text("changed\n", encoding="utf-8")
        (workspace.path / "new.txt").write_text("created\n", encoding="utf-8")
        patch, paths = workspace_patch(workspace, workspace.head)
        assert "new.txt" in paths, (
            "the file the attempt CREATED is not in its change set"
        )
        assert "f.txt" in paths
        assert "new.txt" in patch
    finally:
        workspace.destroy()


def test_an_unreadable_change_set_is_not_an_empty_one(
    repo: Path, tmp_path: Path, fake_git_cow: Path, monkeypatch,
):
    """A change set that cannot be READ must not look like an empty one.

    "The attempt changed nothing" and "the change set could not be
    exported" are different answers.  Reported as the same answer, the
    second one lands nothing and the attempt is recorded as a task with
    no deliverable — the same silent shape as the accident this whole
    feature exists to prevent: a task marked completed with no commit
    and no work, and nobody able to say why.
    """
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))
    monkeypatch.setenv(WORKSPACE_ENV, "on")
    workspace = create_task_workspace(repo, tmp_path / "ws", "task-1", 1)
    try:
        (workspace.path / "f.txt").write_text("changed\n", encoding="utf-8")
        # A baseline that names no commit: the diff cannot be taken.
        with pytest.raises(WorkspacePatchError):
            workspace_patch(workspace, "0" * 40)
    finally:
        workspace.destroy()


def test_a_landing_applies_the_change_set(
    repo: Path, tmp_path: Path, fake_git_cow: Path, monkeypatch,
):
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))
    monkeypatch.setenv(WORKSPACE_ENV, "on")
    workspace = create_task_workspace(repo, tmp_path / "ws", "task-1", 1)
    try:
        (workspace.path / "f.txt").write_text("changed\n", encoding="utf-8")
        (workspace.path / "new.txt").write_text("created\n", encoding="utf-8")
        patch, paths = workspace_patch(workspace, workspace.head)
        ok, detail = land_workspace_patch(repo, patch, paths)
        assert ok is True, f"the landing failed: {detail}"
        assert (repo / "f.txt").read_text(encoding="utf-8") == "changed\n"
        assert (repo / "new.txt").read_text(encoding="utf-8") == "created\n"
        # The change set is in the WORKING TREE and nothing is staged:
        # the index of the project tree is shared state, and a sibling
        # that staged its own change set there would otherwise end up
        # in this task's checkpoint commit.
        staged = subprocess.run(
            ["git", "diff", "--cached", "--name-only"],
            cwd=str(repo),
            check=True,
            capture_output=True,
            text=True,
        ).stdout.split()
        assert staged == [], (
            f"the landing staged the change set: {staged!r}"
        )
        dirty = subprocess.run(
            ["git", "diff", "--name-only"],
            cwd=str(repo),
            check=True,
            capture_output=True,
            text=True,
        ).stdout.split()
        assert sorted(dirty) == ["f.txt"]
    finally:
        workspace.destroy()


def test_a_landing_that_cannot_be_applied_leaves_the_tree_alone(
    repo: Path, tmp_path: Path, fake_git_cow: Path, monkeypatch,
):
    """A conflicting patch must not leave conflict markers behind."""
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))
    monkeypatch.setenv(WORKSPACE_ENV, "on")
    workspace = create_task_workspace(repo, tmp_path / "ws", "task-1", 1)
    try:
        (workspace.path / "f.txt").write_text("from the attempt\n", encoding="utf-8")
        patch, paths = workspace_patch(workspace, workspace.head)

        # Somebody else moved the same file on.
        (repo / "f.txt").write_text("from a sibling\n", encoding="utf-8")
        _git(repo, "add", "f.txt")
        _git(repo, "commit", "-q", "-m", "sibling")

        ok, detail = land_workspace_patch(repo, patch, paths)
        assert ok is False, "a conflicting patch was reported as applied"
        assert detail
        assert (repo / "f.txt").read_text(encoding="utf-8") == (
            "from a sibling\n"
        ), "the failed landing changed the project tree"
        status = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(repo),
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        assert status.strip() == "", (
            f"the failed landing left the tree dirty: {status!r}"
        )
    finally:
        workspace.destroy()


# ---------------------------------------------------------------------------
# the linked-worktree source
# ---------------------------------------------------------------------------
#
# The executor's project tree is very often a LINKED WORKTREE — a
# directory whose ``.git`` is a file.  ``git-cow copy`` refuses that
# shape outright, so without a second path the whole feature is dead on
# the machines it was written for: the copy is made, the copy is
# refused, and the attempt runs in the shared tree exactly as it did
# before.


def test_a_linked_worktree_is_copied_too(
    worktree_repo: Path, tmp_path: Path, fake_git_cow: Path, monkeypatch,
):
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))
    monkeypatch.setenv(WORKSPACE_ENV, "on")

    workspace = create_task_workspace(
        worktree_repo, tmp_path / "ws", "task-1", 1,
    )
    try:
        assert workspace.enabled is True, workspace.reason
        assert workspace.path is not None
        assert (workspace.path / ".git").is_dir(), (
            "the copy has no independent .git directory — it is still a "
            "linked worktree of the project"
        )
        assert (workspace.path / "f.txt").read_text(encoding="utf-8") == "a\n"
        project_head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(worktree_repo),
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        assert workspace.head == project_head
    finally:
        workspace.destroy()


def test_the_copy_of_a_linked_worktree_is_not_registered_as_one(
    worktree_repo: Path, tmp_path: Path, fake_git_cow: Path, monkeypatch,
):
    """The repository's worktree list must not grow with every attempt.

    The copy is made the way ``git-cow add`` makes one — a linked
    worktree — and is then given an independent ``.git`` of its own.
    The linked worktree it was born as has to be unregistered, or every
    attempt leaves a stale entry in the repository.
    """
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))
    monkeypatch.setenv(WORKSPACE_ENV, "on")
    main = worktree_repo.parent / "main"

    workspace = create_task_workspace(
        worktree_repo, tmp_path / "ws", "task-1", 1,
    )
    try:
        listed = subprocess.run(
            ["git", "worktree", "list"],
            cwd=str(main),
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        assert str(workspace.path) not in listed, (
            "the copy is still registered as a worktree of the "
            "repository"
        )
    finally:
        workspace.destroy()


def test_a_copy_keeps_the_ignored_files_the_tests_need(
    worktree_repo: Path, tmp_path: Path, fake_git_cow: Path, monkeypatch,
):
    """The virtualenv the task's ``test_command`` runs with must survive.

    A real ``test_command`` is ``backend/.venv/bin/python3 -m pytest
    ...``, and a virtualenv is not in git — so it is an IGNORED file,
    and the copy has to keep it.  A copy without it cannot run a single
    test.
    """
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))
    monkeypatch.setenv(WORKSPACE_ENV, "on")
    # The virtualenv is excluded by the repository's own exclude file
    # — that is where a project's virtualenv usually lives.
    exclude = worktree_repo.parent / "main" / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    exclude.write_text("backend/.venv\n", encoding="utf-8")
    (worktree_repo / "backend" / ".venv").mkdir(parents=True)
    (worktree_repo / "backend" / ".venv" / "python").write_text(
        "binary\n", encoding="utf-8"
    )

    workspace = create_task_workspace(
        worktree_repo, tmp_path / "ws", "task-1", 1,
    )
    try:
        assert workspace.enabled is True, workspace.reason
        assert (workspace.path / "backend" / ".venv" / "python").exists(), (
            "the copy lost the project's ignored files — its tests "
            "cannot run"
        )
    finally:
        workspace.destroy()


def test_a_copy_drops_the_sources_untracked_files(
    worktree_repo: Path, tmp_path: Path, fake_git_cow: Path, monkeypatch,
):
    """A sibling's new file must not be in the copy.

    It is the shape of the accident this feature exists for: a
    concurrent task's uncommitted new file was in the shared tree, the
    next layer's pre-flight read it as proof that the work was already
    done, and the task was marked completed with nothing committed.
    """
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))
    monkeypatch.setenv(WORKSPACE_ENV, "on")
    (worktree_repo / "sibling.py").write_text("x\n", encoding="utf-8")

    workspace = create_task_workspace(
        worktree_repo, tmp_path / "ws", "task-1", 1,
    )
    try:
        assert workspace.enabled is True, workspace.reason
        assert not (workspace.path / "sibling.py").exists(), (
            "the copy carries the source's untracked files — a "
            "sibling's leftovers are read as this attempt's work"
        )
        status = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(workspace.path),
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        assert status.strip() == "", (
            f"the copy is not clean: {status!r}"
        )
    finally:
        workspace.destroy()


def test_the_change_set_of_a_linked_worktree_copy_is_only_the_attempts(
    worktree_repo: Path, tmp_path: Path, fake_git_cow: Path, monkeypatch,
):
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))
    monkeypatch.setenv(WORKSPACE_ENV, "on")
    exclude = worktree_repo.parent / "main" / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    exclude.write_text("backend/.venv\n", encoding="utf-8")
    (worktree_repo / "backend" / ".venv").mkdir(parents=True)
    (worktree_repo / "backend" / ".venv" / "python").write_text(
        "binary\n", encoding="utf-8"
    )

    workspace = create_task_workspace(
        worktree_repo, tmp_path / "ws", "task-1", 1,
    )
    try:
        (workspace.path / "f.txt").write_text("changed\n", encoding="utf-8")
        (workspace.path / "new.txt").write_text("created\n", encoding="utf-8")
        patch, paths = workspace_patch(workspace, workspace.head)
        assert sorted(paths) == ["f.txt", "new.txt"]
        assert "backend/.venv" not in patch, (
            "the virtualenv is in the attempt's change set — it would be "
            "landed in the project"
        )
    finally:
        workspace.destroy()


def test_a_deleted_file_is_part_of_the_change_set(
    repo: Path, tmp_path: Path, fake_git_cow: Path, monkeypatch,
):
    """A file the attempt DELETED is a change, and it has to land."""
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))
    monkeypatch.setenv(WORKSPACE_ENV, "on")
    workspace = create_task_workspace(repo, tmp_path / "ws", "task-1", 1)
    try:
        (workspace.path / "f.txt").unlink()
        patch, paths = workspace_patch(workspace, workspace.head)
        assert "f.txt" in paths
        ok, detail = land_workspace_patch(repo, patch, paths)
        assert ok is True, f"the landing failed: {detail}"
        assert not (repo / "f.txt").exists(), (
            "the deletion did not reach the project tree"
        )
    finally:
        workspace.destroy()


# ---------------------------------------------------------------------------
# the real git-cow
# ---------------------------------------------------------------------------


def test_the_real_git_cow_copies_a_linked_worktree(
    worktree_repo: Path, tmp_path: Path, monkeypatch,
):
    """The production path, against the real tool.

    The fake above emulates ``git-cow``; this one does not.  It is
    skipped when the tool is not installed, because the tool is
    optional — but where it IS installed, this is the only test that
    proves the copy the executor really makes.
    """
    import shutil as _shutil

    binary = _shutil.which("git-cow")
    if not binary:
        pytest.skip("git-cow is not installed")
    monkeypatch.setenv("PDT_GIT_COW_BIN", binary)
    monkeypatch.setenv(WORKSPACE_ENV, "on")

    workspace = create_task_workspace(
        worktree_repo, tmp_path / "ws", "task-1", 1,
    )
    try:
        assert workspace.enabled is True, workspace.reason
        assert (workspace.path / ".git").is_dir()
        assert (workspace.path / "f.txt").read_text(encoding="utf-8") == "a\n"
        (workspace.path / "f.txt").write_text("changed\n", encoding="utf-8")
        patch, paths = workspace_patch(workspace, workspace.head)
        assert paths == ["f.txt"]
        ok, detail = land_workspace_patch(repo_or(worktree_repo), patch, paths)
        assert ok is True, f"the landing failed: {detail}"
    finally:
        workspace.destroy()


def repo_or(path: Path) -> Path:
    """The repository a linked worktree belongs to."""
    return path.parent / "main"


# ---------------------------------------------------------------------------
# where the copies live
# ---------------------------------------------------------------------------


def test_the_copies_live_outside_the_project_tree(
    repo: Path, tmp_path: Path,
):
    """A copy inside the project would be copied into the next copy."""
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    root = default_workspace_root(plan_dir, repo)
    assert repo.resolve() not in root.resolve().parents
    assert root != repo


def test_a_plan_inside_the_project_falls_back_to_the_temp_root(
    repo: Path,
):
    """The self-hosting case: the plan directory IS in the project."""
    plan_dir = repo / "plans" / "p1"
    plan_dir.mkdir(parents=True)
    root = default_workspace_root(plan_dir, repo)
    assert repo.resolve() not in root.resolve().parents
