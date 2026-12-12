"""``base_drift.classify_work_tree`` — one rule, four answers.

Background
----------
Two places have to answer the same question: *what kind of tree is this
directory?*  The base-drift check has to answer it to decide whether a
gate may be **skipped** ("there is nothing here to check") or must
**fail** ("this could not be checked"); the postprocess-start route has
to answer it to decide whether the finishing stage may start.

For a long time the route carried its **own** copy of that rule, next
to the module's own.  Two copies of one rule are two rules, and the
copy that is written down twice is the copy that drifts.  The rule now
lives in one public function — ``base_drift.classify_work_tree`` — and
both callers ask it.

What is pinned here
-------------------
1. The four answers, for the four situations that produce them:
   ``aligned``, ``broken``, ``no_repository`` and ``unknown``.
2. The decision is made from the **exit code** and from the
   filesystem, never from git's own wording.  The *same* non-zero exit
   in a directory that belongs to a repository and in a directory that
   belongs to no repository are two different answers — and the wording
   git happened to use is not part of the question.
3. The function asks git itself when the caller has no completed
   process to hand it.
4. The report the base-drift check builds on top of the answer has not
   moved: the same four situations still produce the same four
   reports.

Nothing here runs the network: the repositories are built from scratch
in a temporary directory, and the git calls that are not the point of
the test are stubbed.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import base_drift  # noqa: E402
from base_drift import (  # noqa: E402
    STATUS_FAILED,
    STATUS_SKIPPED,
    WORK_TREE_ALIGNED,
    WORK_TREE_BROKEN,
    WORK_TREE_NO_REPOSITORY,
    WORK_TREE_UNKNOWN,
    BaseDriftConfig,
)


def _completed(
    returncode: int,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess:
    """A finished ``git rev-parse --is-inside-work-tree``."""
    return subprocess.CompletedProcess(
        args=["git", "rev-parse", "--is-inside-work-tree"],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


def _a_repository(tmp_path: Path) -> Path:
    """A directory that carries the markers of a repository.

    The marker is a ``.git`` directory, and the directory is **inside**
    it — the way a checkout is.  A broken symlink would do as well;
    what matters is that the filesystem says "there is a repository
    here" no matter what git says about it.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    return repo


def _a_plain_directory(tmp_path: Path) -> Path:
    """A directory that belongs to no repository at all."""
    plain = tmp_path / "plain"
    plain.mkdir()
    # The predicate walks **up** from the directory, so this assertion
    # is about the whole chain of ancestors and not just this
    # directory.  A checkout that happens to live inside a repository
    # would make every "no repository" case here meaningless, and this
    # is the one line that says so out loud.
    assert base_drift._belongs_to_repository(plain) is False, (
        f"{plain} belongs to a repository (one of its ancestors carries "
        "the markers of one) — the 'no repository' cases below would "
        "not mean what they say they mean"
    )
    return plain


def test_a_work_tree_is_aligned(tmp_path):
    """git answered "yes, you are inside a work tree"."""
    repo = _a_repository(tmp_path)

    state = base_drift.classify_work_tree(repo, _completed(0, stdout="true\n"))

    assert state == WORK_TREE_ALIGNED


def test_a_bare_repository_is_broken(tmp_path):
    """git answered, and the answer was "this is not a work tree".

    A bare repository has no working tree, and neither has the
    ``.git`` directory itself.  git **knows** the directory — it says
    so — so this is not "there is nothing here": this is a tree that
    is not there.
    """
    repo = _a_repository(tmp_path)

    state = base_drift.classify_work_tree(repo, _completed(0, stdout="false\n"))

    assert state == WORK_TREE_BROKEN


def test_a_git_failure_inside_a_repository_is_unknown(tmp_path):
    """git could not answer, and there **is** a repository here.

    A missing binary, a timeout, a refused repository, broken
    metadata: all of them are the git call failing, not the absence
    of a tree.  The tree is a git tree (or should be) and nothing
    proves it is aligned — so the answer is "cannot tell", and the
    caller refuses.
    """
    repo = _a_repository(tmp_path)

    state = base_drift.classify_work_tree(
        repo,
        _completed(128, stderr="fatal: detected dubious ownership"),
    )

    assert state == WORK_TREE_UNKNOWN


def test_a_git_failure_outside_any_repository_is_no_repository(tmp_path):
    """git could not answer, and there is no repository here at all.

    There is no branch and no base in a directory that belongs to no
    repository, so there is nothing to be stale — whatever git's
    complaint was, and in whatever language it said it.
    """
    plain = _a_plain_directory(tmp_path)

    state = base_drift.classify_work_tree(
        plain,
        _completed(128, stderr="fatal: not a git repository"),
    )

    assert state == WORK_TREE_NO_REPOSITORY


def test_the_same_non_zero_exit_means_two_different_things(tmp_path):
    """The exit code alone does not decide it — the filesystem does.

    This is the whole point of the classification: git's failure is
    the same failure in both directories, and the answer is not the
    same, because one of them has a tree that nobody may vouch for
    and the other has no tree at all.
    """
    inside = _completed(128, stderr="fatal: something went wrong")

    in_repo = base_drift.classify_work_tree(_a_repository(tmp_path), inside)
    outside = base_drift.classify_work_tree(
        _a_plain_directory(tmp_path), inside
    )

    assert in_repo == WORK_TREE_UNKNOWN
    assert outside == WORK_TREE_NO_REPOSITORY


def test_the_wording_git_used_does_not_change_the_answer(tmp_path):
    """A git that speaks another language answers the same way.

    The rule reads the exit code and the filesystem, never git's own
    wording, so a localized git cannot change the answer.
    """
    plain = _a_plain_directory(tmp_path)

    english = base_drift.classify_work_tree(
        plain,
        _completed(128, stderr="fatal: not a git repository (or any of "
                               "the parent directories): .git"),
    )
    chinese = base_drift.classify_work_tree(
        plain,
        _completed(128, stderr="fatal: 这不是一个 git 仓库（或其任何父目录）：.git"),
    )

    assert english == chinese == WORK_TREE_NO_REPOSITORY


def test_the_function_asks_git_when_the_caller_has_no_process(tmp_path):
    """Without a completed process, the function runs git itself.

    The caller may hand over a process it ran with a budget of its
    own; when it has none, the function runs the call itself.
    """
    calls = []

    def _runner(project_dir, args, timeout_sec=base_drift.DEFAULT_TIMEOUT_SEC):
        calls.append((str(project_dir), list(args), timeout_sec))
        return _completed(0, stdout="true\n")

    repo = _a_repository(tmp_path)

    state = base_drift.classify_work_tree(repo, git_runner=_runner)

    assert state == WORK_TREE_ALIGNED
    assert calls == [
        (str(repo), ["rev-parse", "--is-inside-work-tree"],
         base_drift.DEFAULT_TIMEOUT_SEC)
    ]


def test_the_check_still_reports_the_same_way(tmp_path):
    """The reports on top of the answer have not moved.

    ``skipped`` means "there is nothing here to check" and keeps an
    empty excerpt; ``failed`` means "this could not be checked" and
    keeps git's own complaint.  The report is what the operator sees,
    so it is pinned here as well as the classification.
    """
    plain = _a_plain_directory(tmp_path)

    report = base_drift.check_and_merge_base(
        plain,
        config=BaseDriftConfig(enabled=True),
        git_runner=lambda *args, **kwargs: _completed(
            128, stderr="fatal: not a git repository"
        ),
    )

    assert report.status == STATUS_SKIPPED
    assert report.stderr_excerpt == ""

    report = base_drift.check_and_merge_base(
        _a_repository(tmp_path),
        config=BaseDriftConfig(enabled=True),
        git_runner=lambda *args, **kwargs: _completed(
            128, stderr="fatal: detected dubious ownership"
        ),
    )

    assert report.status == STATUS_FAILED
    assert "dubious ownership" in report.stderr_excerpt
