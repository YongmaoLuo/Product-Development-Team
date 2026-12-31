"""Unit tests for :mod:`verification_workspace` — the copy-on-write worktree.

What this pins
--------------
A verification worktree used to be written out file by file by
``git worktree add``.  Where the filesystem supports it, ``git-cow``
makes the same linked worktree by cloning the files instead, so the
blocks are shared until somebody writes.  That is an optimisation, and
an optimisation must not change what the flow produces:

  1. **The copy-on-write call asks for the same worktree git would.**
     The two forms of ``git worktree add`` — a new branch at the
     baseline commit, and an existing branch — have their ``git-cow``
     counterparts one for one.
  2. **The tool is optional.**  It is third-party, so when it is not
     installed the flow falls back to plain git and nothing else
     changes.
  3. **A refusal is not a failure.**  ``git-cow`` exits ``3`` when the
     filesystem cannot clone and exits ``2`` when it refuses the job —
     a dirty source checkout, an unusable destination, a ``GIT_DIR``
     that overrides the repository.  Both happen before the worktree
     exists, so plain git can still do it.
  4. **Any other failure is a failure.**  It is raised, with
     ``git-cow``'s own complaint attached, rather than silently
     replaced by a different worktree.
  5. **The guards still come first.**  The branch checks run before
     ``git-cow`` is called at all: a copy-on-write clone is not a way
     around "this branch belongs to somebody else".

The process boundary is the seam these tests stand in for: the module
runs everything through ``bounded_subprocess.run_bounded``, so
replacing that one function shows the exact argv the module ran.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import List, Optional

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import verification_workspace as vw
from verification_workspace import GIT_COW_BIN_ENV, WorkspaceConflictError

_BRANCH = "fix/p1-verification"
_SHA = "a" * 40


# ---------------------------------------------------------------------------
# The fake process boundary.
# ---------------------------------------------------------------------------


class _Fake:
    """Answers the calls :mod:`verification_workspace` makes.

    ``git`` and ``git-cow`` are told apart by the name of the binary,
    so every argv is recorded and can be asserted on.
    """

    def __init__(
        self,
        cow_returncode: int = 0,
        cow_stderr: str = "",
        git_returncode: int = 0,
    ) -> None:
        self.cow_returncode = cow_returncode
        self.cow_stderr = cow_stderr
        self.git_returncode = git_returncode
        #: Every argv the module ran, in order.
        self.calls: List[List[str]] = []
        #: The commit the branch points at; ``None`` means it is absent.
        self.branch_tip: Optional[str] = None
        #: The ``git worktree list --porcelain`` output.
        self.worktrees: str = ""

    def __call__(self, command, **kwargs) -> subprocess.CompletedProcess:
        argv = list(command)
        self.calls.append(argv)
        if argv[0] == "git":
            return self._git(argv)
        return subprocess.CompletedProcess(
            argv, self.cow_returncode, "", self.cow_stderr
        )

    def _git(self, argv: List[str]) -> subprocess.CompletedProcess:
        if "worktree" in argv and "list" in argv:
            return subprocess.CompletedProcess(argv, 0, self.worktrees, "")
        if "rev-parse" in argv and "--quiet" in argv:
            if self.branch_tip is None:
                return subprocess.CompletedProcess(
                    argv, 1, "", "fatal: not a valid ref"
                )
            return subprocess.CompletedProcess(argv, 0, self.branch_tip + "\n", "")
        if "merge-base" in argv:
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(argv, self.git_returncode, "", "")

    def cow_calls(self, binary: str) -> List[List[str]]:
        """The argv of every ``git-cow`` call."""
        return [call for call in self.calls if call[0] == binary]

    def git_worktree_add_calls(self) -> List[List[str]]:
        """The argv of every ``git worktree add`` call."""
        return [
            call
            for call in self.calls
            if call[0] == "git" and "worktree" in call and "add" in call
        ]


def _fake_binary(tmp_path: Path, name: str = "git-cow") -> Path:
    """Create an executable stand-in for the ``git-cow`` binary.

    The tests never run it — the fake process boundary answers first —
    but the binary has to *exist and be executable*, because that is
    how the module decides whether the tool is installed.
    """
    binary = tmp_path / name
    binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    binary.chmod(0o755)
    return binary


def _install(monkeypatch: pytest.MonkeyPatch, fake: _Fake) -> None:
    """Put the fake at the process boundary."""
    monkeypatch.setattr(vw, "run_bounded", fake)


def _materialise(tmp_path: Path) -> tuple:
    """Run :func:`_materialise` against the fake; return the paths."""
    repo = tmp_path / "repo"
    ws = tmp_path / "ws" / "p1"
    vw._materialise(repo, ws, _BRANCH, _SHA)
    return repo, ws


# ---------------------------------------------------------------------------
# 1. The copy-on-write call asks for the same worktree git would.
# ---------------------------------------------------------------------------


def test_cow_call_for_a_new_branch_mirrors_git_worktree_add(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A new branch at the baseline commit is the same ask in both tools.

    ``git worktree add -b <branch> <path> <sha>`` becomes
    ``git-cow add --require-cow -b <branch> <path> <sha>`` — same
    branch, same path, same commit.  ``--require-cow`` is the only
    addition: it makes the tool *say* that it cannot clone instead of
    quietly writing every byte.
    """
    binary = _fake_binary(tmp_path)
    monkeypatch.setenv(GIT_COW_BIN_ENV, str(binary))
    fake = _Fake()
    _install(monkeypatch, fake)

    repo, ws = _materialise(tmp_path)

    assert fake.cow_calls(str(binary)) == [
        [
            str(binary),
            "-C",
            str(repo),
            "add",
            "--require-cow",
            "-b",
            _BRANCH,
            str(ws),
            _SHA,
        ]
    ]
    # Plain git is not asked to do the same work a second time.
    assert fake.git_worktree_add_calls() == []


def test_cow_call_for_an_existing_branch_mirrors_git_worktree_add(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """An existing branch is the same ask in both tools.

    The branch outlived its worktree, so the flow re-attaches it: the
    branch name is the commit-ish, exactly as in
    ``git worktree add <path> <branch>``.
    """
    binary = _fake_binary(tmp_path)
    monkeypatch.setenv(GIT_COW_BIN_ENV, str(binary))
    fake = _Fake()
    fake.branch_tip = "b" * 40
    _install(monkeypatch, fake)

    repo = tmp_path / "repo"
    ws = tmp_path / "ws" / "p1"
    vw._materialise(repo, ws, _BRANCH, _SHA)

    assert fake.cow_calls(str(binary)) == [
        [
            str(binary),
            "-C",
            str(repo),
            "add",
            "--require-cow",
            str(ws),
            _BRANCH,
        ]
    ]
    assert fake.git_worktree_add_calls() == []


# ---------------------------------------------------------------------------
# 2. The tool is optional.
# ---------------------------------------------------------------------------


def test_missing_cow_binary_falls_back_to_git_worktree_add(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A tool that is not installed is not an error.

    ``git-cow`` is third-party, so the flow has to work without it —
    and the worktree it produces has to be the one plain git would
    have made.
    """
    monkeypatch.setenv(GIT_COW_BIN_ENV, str(tmp_path / "not-installed"))
    fake = _Fake()
    _install(monkeypatch, fake)

    repo, ws = _materialise(tmp_path)

    assert fake.git_worktree_add_calls() == [
        ["git", "-C", str(repo), "worktree", "add", "-b", _BRANCH, str(ws), _SHA]
    ]


# ---------------------------------------------------------------------------
# 3. A refusal is not a failure.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "returncode",
    [2, 3],
    ids=["refused", "cannot-clone"],
)
def test_cow_refusal_falls_back_to_git_worktree_add(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, returncode: int
):
    """``git-cow`` declining is not the worktree failing.

    Exit ``3`` is ``--require-cow`` on a filesystem that cannot clone;
    exit ``2`` is a refusal — a dirty source checkout, an unusable
    destination, a ``GIT_DIR`` that overrides the repository.  Both
    happen before the worktree exists, so plain git can still do the
    job, and the flow must not turn a decline into a failed plan.
    """
    binary = _fake_binary(tmp_path)
    monkeypatch.setenv(GIT_COW_BIN_ENV, str(binary))
    fake = _Fake(cow_returncode=returncode, cow_stderr="git-cow: refused")
    _install(monkeypatch, fake)

    repo, ws = _materialise(tmp_path)

    assert fake.cow_calls(str(binary)), "git-cow was not tried at all"
    assert fake.git_worktree_add_calls() == [
        ["git", "-C", str(repo), "worktree", "add", "-b", _BRANCH, str(ws), _SHA]
    ]


# ---------------------------------------------------------------------------
# 4. Any other failure is a failure.
# ---------------------------------------------------------------------------


def test_cow_failure_raises_with_its_own_complaint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A failure that is not a refusal is raised, not swallowed.

    Git's own status comes back through ``git-cow`` (128 for a branch
    that is checked out elsewhere), and the complaint carries the
    reason.  Falling back here would hide the reason behind a second,
    different error.
    """
    binary = _fake_binary(tmp_path)
    monkeypatch.setenv(GIT_COW_BIN_ENV, str(binary))
    fake = _Fake(
        cow_returncode=128,
        cow_stderr="fatal: 'fix/p1-verification' is already used by worktree",
    )
    _install(monkeypatch, fake)

    with pytest.raises(WorkspaceConflictError) as excinfo:
        _materialise(tmp_path)

    assert "already used by worktree" in str(excinfo.value)
    assert str(tmp_path / "ws" / "p1") in str(excinfo.value)
    # No second attempt behind the failure.
    assert fake.git_worktree_add_calls() == []


# ---------------------------------------------------------------------------
# 5. The guards still come first.
# ---------------------------------------------------------------------------


def test_branch_guards_run_before_git_cow_is_called(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A branch checked out elsewhere is refused before anything is created.

    The clone is an optimisation of the *creation*; it is not a way
    around the rules that decide whether the creation is allowed at
    all.  ``git-cow`` is never called, so it can never take a branch
    that belongs to somebody else.
    """
    binary = _fake_binary(tmp_path)
    monkeypatch.setenv(GIT_COW_BIN_ENV, str(binary))
    fake = _Fake()
    fake.branch_tip = "b" * 40
    fake.worktrees = (
        "worktree /somewhere/else\n"
        f"HEAD {'b' * 40}\n"
        f"branch refs/heads/{_BRANCH}\n"
    )
    _install(monkeypatch, fake)

    with pytest.raises(WorkspaceConflictError) as excinfo:
        _materialise(tmp_path)

    assert "already checked out in another worktree" in str(excinfo.value)
    assert fake.cow_calls(str(binary)) == []
    assert fake.git_worktree_add_calls() == []


def test_a_branch_outside_the_baseline_is_refused_before_git_cow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A branch that does not descend from the baseline is refused.

    This is the other half of the same rule: the branch belongs to
    somebody else, so it is never taken over — not by git, and not by a
    clone of git.
    """
    binary = _fake_binary(tmp_path)
    monkeypatch.setenv(GIT_COW_BIN_ENV, str(binary))
    fake = _Fake()
    fake.branch_tip = "b" * 40
    _install(monkeypatch, fake)
    # ``merge-base --is-ancestor`` answers "not an ancestor".
    monkeypatch.setattr(vw, "_history_contains", lambda *args: False)

    with pytest.raises(WorkspaceConflictError) as excinfo:
        _materialise(tmp_path)

    assert "does not descend from the reviewed baseline" in str(excinfo.value)
    assert fake.cow_calls(str(binary)) == []
