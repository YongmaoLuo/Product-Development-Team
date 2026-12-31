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
    so every argv is recorded and can be asserted on.  The stash is
    modelled as what it is in git: one list per repository, with a
    top entry that a push adds and a pop removes.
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
        #: Whether the source checkout has uncommitted tracked changes.
        self.source_dirty: bool = False
        #: The commit the top of the stash list is; ``None`` means the
        #: list is empty.
        self.stash_tip: Optional[str] = None
        #: Whether ``git stash push`` fails.
        self.stash_push_fails: bool = False
        #: Whether ``git stash pop`` fails.
        self.stash_pop_fails: bool = False
        #: Whether the stash leaves the source dirty — the shape of a
        #: submodule with changes of its own, which git does not stash.
        self.stash_leaves_source_dirty: bool = False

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
        if "status" in argv:
            out = " M f.txt\n" if self.source_dirty else ""
            return subprocess.CompletedProcess(argv, 0, out, "")
        if "stash" in argv:
            return self._stash(argv)
        if "rev-parse" in argv and "--quiet" in argv:
            if self.branch_tip is None:
                return subprocess.CompletedProcess(
                    argv, 1, "", "fatal: not a valid ref"
                )
            return subprocess.CompletedProcess(argv, 0, self.branch_tip + "\n", "")
        if "rev-parse" in argv and "refs/stash" in argv:
            if self.stash_tip is None:
                return subprocess.CompletedProcess(
                    argv, 1, "", "fatal: Needed a single revision"
                )
            return subprocess.CompletedProcess(argv, 0, self.stash_tip + "\n", "")
        if "rev-parse" in argv and "--git-common-dir" in argv:
            return subprocess.CompletedProcess(argv, 0, ".git\n", "")
        if "merge-base" in argv:
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(argv, self.git_returncode, "", "")

    def _stash(self, argv: List[str]) -> subprocess.CompletedProcess:
        if "push" in argv:
            if self.stash_push_fails:
                return subprocess.CompletedProcess(
                    argv, 1, "", "fatal: could not save the state"
                )
            self.stash_tip = "s" * 40
            if not self.stash_leaves_source_dirty:
                self.source_dirty = False
            return subprocess.CompletedProcess(argv, 0, "Saved working directory\n", "")
        # ``git stash pop``
        if self.stash_pop_fails:
            return subprocess.CompletedProcess(
                argv, 1, "", "error: could not restore untracked files from stash"
            )
        self.stash_tip = None
        self.source_dirty = True
        return subprocess.CompletedProcess(argv, 0, "Dropped refs/stash@{0}\n", "")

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

    def git_calls(self, *words: str) -> List[List[str]]:
        """The argv of every git call that carries all of ``words``."""
        return [
            call
            for call in self.calls
            if call[0] == "git" and all(word in call for word in words)
        ]

    def index_of(self, *words: str) -> int:
        """Where the first git call carrying ``words`` sits in the order."""
        for position, call in enumerate(self.calls):
            if call[0] == "git" and all(word in call for word in words):
                return position
        raise AssertionError(f"no git call carried {words}: {self.calls}")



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
# 6. A dirty source is stashed for the clone and put back afterwards.
# ---------------------------------------------------------------------------


def test_dirty_source_is_stashed_for_the_clone_and_put_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The clone happens between a stash and its restoration.

    ``git-cow`` clones the *files* of the checkout it runs in, so a
    checkout with uncommitted changes to tracked files is refused — and
    the repository under verification is the operator's own checkout.
    The order is the whole contract: stash, clone, put back.
    """
    binary = _fake_binary(tmp_path)
    monkeypatch.setenv(GIT_COW_BIN_ENV, str(binary))
    fake = _Fake()
    fake.source_dirty = True
    _install(monkeypatch, fake)

    repo, ws = _materialise(tmp_path)

    stash_push = fake.git_calls("stash", "push")
    assert stash_push == [
        [
            "git",
            "-C",
            str(repo),
            "stash",
            "push",
            "-m",
            "pdt-cow-autostash-p1",
        ]
    ]
    assert fake.git_calls("stash", "pop") == [
        ["git", "-C", str(repo), "stash", "pop", "--index"]
    ]
    # The clone sits between them.
    assert fake.index_of("stash", "push") < fake.index_of("stash", "pop")
    cow_position = next(
        position
        for position, call in enumerate(fake.calls)
        if call[0] == str(binary)
    )
    assert fake.index_of("stash", "push") < cow_position
    assert cow_position < fake.index_of("stash", "pop")
    # The worktree was made, and plain git was not asked to.
    assert fake.git_worktree_add_calls() == []


def test_the_stash_is_never_applied_to_the_new_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The new worktree keeps the clean checkout of the baseline commit.

    The stash carries the operator's uncommitted work.  Applying it to
    the verification worktree would put that work into the tree the
    review is about — so the stash is popped back onto the *source*
    and never applied anywhere else.
    """
    binary = _fake_binary(tmp_path)
    monkeypatch.setenv(GIT_COW_BIN_ENV, str(binary))
    fake = _Fake()
    fake.source_dirty = True
    _install(monkeypatch, fake)

    repo, ws = _materialise(tmp_path)

    # No ``stash apply`` at all, and no *git* call aimed at the new
    # worktree: the stash belongs to the source checkout alone.  (The
    # clone call names the worktree, because that is what it makes.)
    assert fake.git_calls("stash", "apply") == []
    assert [call for call in fake.calls if call[0] == "git" and str(ws) in call] == []
    assert all(
        call[call.index("-C") + 1] == str(repo)
        for call in fake.calls
        if call[0] == "git" and "-C" in call
    )


def test_a_failed_stash_pop_is_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A stash that cannot be put back is loud, not swallowed.

    The operator's uncommitted work is sitting in that stash.  The
    error says which stash it is, so the operator can find it — and
    git keeps the entry when a pop fails, so nothing is lost.
    """
    binary = _fake_binary(tmp_path)
    monkeypatch.setenv(GIT_COW_BIN_ENV, str(binary))
    fake = _Fake()
    fake.source_dirty = True
    fake.stash_pop_fails = True
    _install(monkeypatch, fake)

    with pytest.raises(WorkspaceConflictError) as excinfo:
        _materialise(tmp_path)

    message = str(excinfo.value)
    assert "pdt-cow-autostash-p1" in message
    assert "git stash list" in message
    # The worktree was still made; only the restore failed.
    assert fake.cow_calls(str(binary))


def test_a_failed_stash_push_falls_back_to_git_worktree_add(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A stash that could not be made is not a reason to fail the plan.

    Plain ``git worktree add`` does not care about a dirty source, so
    it does the job — and the clone is not even attempted, because the
    source it would clone from is still dirty.
    """
    binary = _fake_binary(tmp_path)
    monkeypatch.setenv(GIT_COW_BIN_ENV, str(binary))
    fake = _Fake()
    fake.source_dirty = True
    fake.stash_push_fails = True
    _install(monkeypatch, fake)

    repo, ws = _materialise(tmp_path)

    assert fake.git_worktree_add_calls() == [
        ["git", "-C", str(repo), "worktree", "add", "-b", _BRANCH, str(ws), _SHA]
    ]
    assert fake.cow_calls(str(binary)) == []


def test_a_source_that_stays_dirty_falls_back_to_git_worktree_add(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A source the stash could not clean is not cloned from.

    A submodule with changes of its own is the shape of this: git
    stashes tracked files, not a submodule's checkout, so the source
    stays dirty.  Cloning it would copy a tree that is not the
    baseline's, so plain git does the job instead.
    """
    binary = _fake_binary(tmp_path)
    monkeypatch.setenv(GIT_COW_BIN_ENV, str(binary))
    fake = _Fake()
    fake.source_dirty = True
    fake.stash_leaves_source_dirty = True
    _install(monkeypatch, fake)

    repo, ws = _materialise(tmp_path)

    assert fake.git_worktree_add_calls() == [
        ["git", "-C", str(repo), "worktree", "add", "-b", _BRANCH, str(ws), _SHA]
    ]
    assert fake.cow_calls(str(binary)) == []
    # The operator's work goes back where it was: the stash that was
    # made is popped, not left behind.
    assert fake.git_calls("stash", "pop") == [
        ["git", "-C", str(repo), "stash", "pop", "--index"]
    ]
    assert fake.stash_tip is None


def test_a_clean_source_is_never_stashed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A clean source is cloned as it is.

    The stash exists for the operator's uncommitted work; a checkout
    with none has nothing to put aside, and pushing an empty stash
    onto the repository's stash list is a change nobody asked for.
    """
    binary = _fake_binary(tmp_path)
    monkeypatch.setenv(GIT_COW_BIN_ENV, str(binary))
    fake = _Fake()
    fake.source_dirty = False
    _install(monkeypatch, fake)

    _materialise(tmp_path)

    assert fake.git_calls("stash") == []
    assert fake.cow_calls(str(binary))


def test_a_stash_that_is_not_ours_is_not_popped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Somebody else's stash is not the one that gets popped.

    The stash list is shared by every worktree of a repository, so an
    entry can land on top of ours while the clone runs.  Popping then
    would restore somebody else's changes onto the source checkout and
    leave ours in the list.
    """
    binary = _fake_binary(tmp_path)
    monkeypatch.setenv(GIT_COW_BIN_ENV, str(binary))
    fake = _Fake()
    fake.source_dirty = True
    _install(monkeypatch, fake)

    def somebody_else_pushes_while_the_clone_runs(argv, **kwargs):
        # Somebody else pushes a stash while the clone runs.
        if argv[0] == str(binary):
            fake.stash_tip = "o" * 40
        return fake(argv, **kwargs)

    monkeypatch.setattr(vw, "run_bounded", somebody_else_pushes_while_the_clone_runs)

    with pytest.raises(WorkspaceConflictError) as excinfo:
        _materialise(tmp_path)

    message = str(excinfo.value)
    assert "pdt-cow-autostash-p1" in message
    assert "no longer the top of the stash list" in message
    # Ours is still in the list; nothing was popped.
    assert fake.stash_tip == "o" * 40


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
