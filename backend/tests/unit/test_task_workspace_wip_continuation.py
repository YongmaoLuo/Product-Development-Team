"""A hard timeout must not throw the attempt's work away.

What this file pins
-------------------
Two days of production runs hit the executor's hard wall-clock
timeout 35 times.  Every one of those attempts threw its hour of work
away: the attempt works in a **private copy** of the project tree, the
copy is destroyed when the attempt ends, and the next attempt of the
same task starts from the project's HEAD again — the same work, done
twice, and the first hour of it wasted.

The copy is committed instead, and the next attempt CONTINUES from it.

Three contracts, and each of them has a failure mode that looks like
success:

1. **the checkpoint** — a commit in the copy, carrying a fixed
   ``[task-<id>-wip]`` prefix, leaving the copy's tree clean.  A copy
   with nothing to commit must NOT produce an empty commit: an empty
   commit makes the copy's history longer and carries nothing.
2. **the continuation** — the next attempt of the same task runs in the
   SAME copy, not a fresh one, and the copy's baseline stays the one
   the FIRST attempt started from.  A copy that is continued but is not
   resumable (or that belongs to another task) must be destroyed and
   replaced, exactly as before.
3. **the landing** — the change set the continued attempt exports
   covers the FIRST attempt's work AND the second one's.  This is the
   whole point: a checkpoint that is not landed is a checkpoint in a
   directory nobody reads.

The commit lands in the COPY, which is an independent repository of
its own — the project's history is never touched, and the copy is
still destroyed when the task ends.

The production path is exercised here: the executor's own retry loop
(``_execute_task_with_retry``) with a real copy of a real repository.
A test that called ``_begin_attempt_workspace`` directly would pass
whether or not the hard-timeout branch ever reached it.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import MagicMock

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from coding_tool import HardTimeoutError  # noqa: E402
from task_workspace import (  # noqa: E402
    TaskWorkspace,
    checkpoint_workspace,
    create_task_workspace,
    workspace_has_changes,
)


PASSED_RESPONSE = "Some impl work.\n\nTEST_RESULT: PASSED\nREASON: looks good\n"


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD").strip()


def _hard_timeout() -> HardTimeoutError:
    """The executor's own work-budget timeout, verbatim."""
    return HardTimeoutError.for_work_budget(3600, 3600.0)


@pytest.fixture(autouse=True)
def _workspace_on(monkeypatch):
    """Opt in to the per-attempt workspace.

    The suite pins ``PDT_TASK_WORKSPACE=off`` so that a machine's own
    ``git-cow`` cannot decide the result of a test.  A test that is
    ABOUT the workspace opts in by setting the variable itself.
    """
    monkeypatch.setenv("PDT_TASK_WORKSPACE", "on")


@pytest.fixture(autouse=True)
def _fresh_attempt_state():
    """The per-thread attempt handle starts empty for every test.

    ``_ATTEMPT_STATE`` is a ``threading.local`` and pytest runs the
    tests of a file in ONE thread, so a copy one test left in it would
    be found by the next one.  The executor clears it at the end of
    every task (``_end_attempt_workspace``); a test that calls the
    workspace methods directly has to do the same.
    """
    import agent as agent_module

    agent_module._ATTEMPT_STATE.workspace = None
    agent_module._ATTEMPT_STATE.workspace_landed = False
    yield
    agent_module._ATTEMPT_STATE.workspace = None
    agent_module._ATTEMPT_STATE.workspace_landed = False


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
def plan_dir(tmp_path: Path) -> Path:
    """The plan's directory — the workspaces of its tasks live under it."""
    root = tmp_path / "plan"
    root.mkdir()
    return root


@pytest.fixture()
def fake_git_cow(tmp_path: Path) -> Path:
    """A stand-in for ``git-cow``: copies the tree, ``.git`` and all.

    A plain copy is not a copy-on-write clone, but it is an
    INDEPENDENT repository with its own ``.git`` directory and its own
    object store — which is the property the workspace depends on.
    """
    script = tmp_path / "fake-git-cow"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import shutil, sys\n"
        "argv = sys.argv[1:]\n"
        "positional = [a for a in argv if not a.startswith('--')]\n"
        "if positional and positional[0] == 'copy':\n"
        "    shutil.copytree(positional[1], positional[2], symlinks=True)\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def _make_copy(
    repo: Path, tmp_path: Path, monkeypatch, fake_git_cow: Path,
    task_id: str = "task-1", attempt: int = 1,
) -> TaskWorkspace:
    """A private copy of ``repo``, made the way the executor makes it."""
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))
    workspace = create_task_workspace(
        repo, tmp_path / "ws", task_id, attempt,
    )
    assert workspace.enabled, workspace.reason
    assert workspace.path is not None
    return workspace


# ---------------------------------------------------------------------------
# the checkpoint itself
# ---------------------------------------------------------------------------


def test_a_checkpoint_commits_the_copy_and_leaves_its_tree_clean(
    repo: Path, tmp_path: Path, monkeypatch, fake_git_cow: Path,
):
    """The checkpoint is a real commit, and the copy is clean after it."""
    workspace = _make_copy(repo, tmp_path, monkeypatch, fake_git_cow)
    head_before = _head(workspace.path)
    (workspace.path / "work.txt").write_text(
        "an hour of work\n", encoding="utf-8",
    )

    sha = checkpoint_workspace(workspace, task_id="task-1", attempt=2)

    assert sha, "the checkpoint must produce a commit"
    assert sha != head_before, "the copy's HEAD must move"
    assert _head(workspace.path) == sha
    assert _git(workspace.path, "log", "-1", "--pretty=%s").strip() == (
        "[task-task-1-wip] attempt 2: checkpoint after hard timeout"
    )
    assert _git(workspace.path, "status", "--porcelain").strip() == "", (
        "the copy must be clean after the checkpoint"
    )
    # The commit is the COPY's.  The project's history is not touched.
    assert sha not in _git(repo, "log", "--all", "--pretty=%H")


def test_a_copy_with_nothing_to_commit_is_not_committed(
    repo: Path, tmp_path: Path, monkeypatch, fake_git_cow: Path,
):
    """No changes means no commit — an empty commit carries nothing."""
    workspace = _make_copy(repo, tmp_path, monkeypatch, fake_git_cow)
    head_before = _head(workspace.path)

    assert checkpoint_workspace(workspace, task_id="task-1", attempt=2) == ""

    assert _head(workspace.path) == head_before, (
        "an empty commit is not a checkpoint"
    )
    commits = _git(workspace.path, "log", "--oneline").strip().splitlines()
    assert len(commits) == 1, commits


def test_a_checkpoint_that_cannot_be_written_does_not_raise(tmp_path: Path):
    """A git failure must not break the retry it was meant to protect."""
    workspace = TaskWorkspace(
        task_id="task-1",
        attempt=1,
        enabled=True,
        path=tmp_path / "gone",
        head="deadbeef",
    )

    assert checkpoint_workspace(workspace, task_id="task-1", attempt=2) == ""


def test_a_copy_without_an_identity_of_its_own_is_still_committed(
    repo: Path, tmp_path: Path, monkeypatch, fake_git_cow: Path,
):
    """A copy built by CLONING does not carry the source's local config.

    That is the linked-worktree path: the copy has no ``user.email``
    of its own, and a commit without one is refused.  A work in
    progress is a framework artefact in a throwaway copy, so it gets a
    framework identity.
    """
    workspace = _make_copy(repo, tmp_path, monkeypatch, fake_git_cow)
    _git(workspace.path, "config", "--unset", "user.email")
    _git(workspace.path, "config", "--unset", "user.name")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "no-global-config"))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(tmp_path / "no-system-config"))
    (workspace.path / "work.txt").write_text("work\n", encoding="utf-8")

    sha = checkpoint_workspace(workspace, task_id="task-1", attempt=2)

    assert sha, "the checkpoint must not be refused for want of an identity"


# ---------------------------------------------------------------------------
# the executor's own retry loop
# ---------------------------------------------------------------------------


class _RecordingLogger:
    """A logger that keeps every event it is handed."""

    def __init__(self) -> None:
        self.events: List[Dict[str, Any]] = []

    def _record(self, level: str, event: str, message: str, **kwargs: Any) -> None:
        self.events.append(
            {"level": level, "event": event, "message": message, **kwargs}
        )

    def info(self, event: str, message: str, **kwargs: Any) -> None:
        self._record("info", event, message, **kwargs)

    def warning(self, event: str, message: str, **kwargs: Any) -> None:
        self._record("warning", event, message, **kwargs)

    def error(self, event: str, message: str, **kwargs: Any) -> None:
        self._record("error", event, message, **kwargs)

    def debug(self, event: str, message: str, **kwargs: Any) -> None:
        self._record("debug", event, message, **kwargs)

    def events_named(self, name: str) -> List[Dict[str, Any]]:
        return [e for e in self.events if e["event"] == name]


def _build_agent(repo: Path, plan_dir: Path, max_retries: int = 2):
    """An ``AutonomousAgent`` with the fields the retry loop touches.

    Built the way ``test_agent_hard_timeout_restart.py`` builds it —
    ``__new__`` instead of ``__init__``, because the real constructor
    starts a lock broker, opens a task database and resolves a coding
    tool, none of which the retry loop depends on.
    """
    from agent import AutonomousAgent

    agent = AutonomousAgent.__new__(AutonomousAgent)
    agent.project_dir = repo
    agent.logger = _RecordingLogger()

    agent.retry_manager = __import__("retry_manager").RetryManager()

    agent.coding_tool = MagicMock()

    agent.executor = MagicMock()
    agent.executor.had_previous_timeout = MagicMock(return_value=False)

    agent.task_manager = MagicMock()
    # The plan's directory decides where the workspaces of its tasks
    # live, so the copies of this test never leave the test's own
    # temporary directory.
    agent.task_manager.tasks_file = str(plan_dir / "tasks.json")
    agent.task_manager.update_task_status = MagicMock()
    agent.task_manager.record_task_failure = MagicMock()
    agent.task_manager.record_task_superseded = MagicMock(return_value=False)

    agent.config = MagicMock()
    agent.config.executor_system_prompt = ""
    agent.config.max_retries = max_retries

    agent.subagent_cfg = None
    agent.parse_files_from_response = MagicMock(return_value={})

    agent.git_manager = MagicMock()
    agent.git_manager.get_changed_files = MagicMock(return_value=[])

    agent._commit_task_changes = MagicMock()
    agent._task_declared_files_exist = MagicMock(return_value=True)
    agent._get_git_diff_stat_for_review = MagicMock(return_value="")
    agent._clean_test_command = lambda cmd: cmd
    agent._cross_verify_test_result = MagicMock(return_value=(True, ""))
    # The "skip-already-done" pre-flight is a different feature; it is
    # switched off here so the test is about the checkpoint.
    agent._preflight_test_command_skip = MagicMock(return_value=None)
    agent._refine_after_failure = MagicMock(return_value=False)

    agent._session_task_completed_counts = {}
    agent._failure_occurrences = {}
    agent._refinement_count = 0

    return agent


def _build_task(task_id: str = "9"):
    from task import SubTask

    return SubTask(
        id=task_id,
        title="Test task",
        description="Implement X",
        test_command="echo test",
        status="pending",
    )


def test_a_hard_timeout_commits_the_copy_and_the_next_attempt_continues_in_it(
    repo: Path, plan_dir: Path, tmp_path: Path, monkeypatch,
    fake_git_cow: Path,
):
    """The whole mechanism, through the executor's own retry loop.

    The first attempt works in a private copy, times out, and the copy
    is committed.  The second attempt runs in the SAME copy — the
    ``task_workspace_continued`` event names the path the
    ``task_workspace_created`` event named — and the copy's baseline is
    still the one the first attempt started from.

    And the change set that comes back covers BOTH attempts: the
    project tree ends up with the first attempt's file AND the second
    one's.  That is the acceptance core — a checkpoint that is not
    landed is a checkpoint in a directory nobody reads.
    """
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))
    agent = _build_agent(repo, plan_dir)
    task = _build_task("9")
    project_head = _head(repo)

    calls: List[int] = []
    observed: Dict[str, Any] = {}

    def _query(*args: Any, **kwargs: Any) -> str:
        calls.append(1)
        workspace = agent._active_workspace()
        copy = Path(workspace.path)
        if len(calls) == 1:
            # The first attempt works in the copy and runs out of time.
            (copy / "attempt1.txt").write_text(
                "the first attempt's work\n", encoding="utf-8",
            )
            raise _hard_timeout()
        # The second attempt starts in the copy the first one left.
        observed["path"] = str(copy)
        observed["subject"] = _git(copy, "log", "-1", "--pretty=%s").strip()
        observed["status"] = _git(copy, "status", "--porcelain").strip()
        observed["commits"] = _git(copy, "log", "--oneline").strip().splitlines()
        (copy / "attempt2.txt").write_text(
            "the second attempt's work\n", encoding="utf-8",
        )
        return PASSED_RESPONSE

    agent.coding_tool.query = MagicMock(side_effect=_query)

    result = agent._execute_task_with_retry(task, max_retries=2)

    assert result is True, "the task must survive its first hard timeout"
    assert len(calls) == 2, "the second attempt must have happened"

    # 1. the checkpoint
    committed = agent.logger.events_named("task_workspace_wip_committed")
    assert len(committed) == 1, (
        "the hard timeout must commit the attempt's private copy"
    )
    assert committed[0]["data"]["attempt"] == 1
    assert committed[0]["data"]["commit"], "the event must name the commit"
    assert committed[0]["task_id"] == task.id

    # 2. the continuation
    created = agent.logger.events_named("task_workspace_created")
    continued = agent.logger.events_named("task_workspace_continued")
    assert len(created) == 1, "only the first attempt makes a copy"
    assert len(continued) == 1, "the second attempt continues in that copy"
    assert continued[0]["data"]["path"] == created[0]["data"]["path"], (
        "the second attempt must run in the SAME copy"
    )
    assert continued[0]["data"]["attempt"] == 2
    assert continued[0]["data"]["head"] == project_head, (
        "the copy's baseline must stay the one the FIRST attempt "
        "started from, or the change set would miss the first attempt"
    )

    # the copy itself, as the second attempt found it
    assert observed["path"] == created[0]["data"]["path"]
    assert observed["subject"] == (
        "[task-9-wip] attempt 1: checkpoint after hard timeout"
    ), observed["subject"]
    assert observed["status"] == "", (
        "the copy must be clean when the next attempt starts"
    )
    assert len(observed["commits"]) == 2, observed["commits"]

    # 3. the landing — both attempts' work reaches the project
    landed = agent.logger.events_named("task_workspace_landed")
    assert len(landed) == 1, "the continued attempt must land its change set"
    landed_paths = landed[0]["data"]["paths"]
    assert "attempt1.txt" in landed_paths, landed_paths
    assert "attempt2.txt" in landed_paths, landed_paths
    assert (repo / "attempt1.txt").exists(), (
        "the first attempt's work must reach the project tree"
    )
    assert (repo / "attempt2.txt").exists(), (
        "the second attempt's work must reach the project tree"
    )

    # the work in progress commit stayed in the copy
    assert "[task-9-wip]" not in _git(repo, "log", "--all", "--pretty=%s")


def test_a_hard_timeout_with_no_work_leaves_the_copy_to_be_thrown_away(
    repo: Path, plan_dir: Path, tmp_path: Path, monkeypatch,
    fake_git_cow: Path,
):
    """A copy with nothing in it carries nothing forward.

    There is nothing to commit, so there is no work-in-progress commit
    and the copy is not worth continuing: the next attempt gets a
    fresh copy of the project as it is NOW, which is a better baseline
    than the stale one the old copy carries.
    """
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))
    agent = _build_agent(repo, plan_dir)
    task = _build_task("9")

    def _query(*args: Any, **kwargs: Any) -> str:
        # The first attempt writes nothing at all.
        if agent.coding_tool.query.call_count <= 1:
            raise _hard_timeout()
        return PASSED_RESPONSE

    agent.coding_tool.query = MagicMock(side_effect=_query)

    result = agent._execute_task_with_retry(task, max_retries=2)

    assert result is True
    assert not agent.logger.events_named("task_workspace_wip_committed"), (
        "a copy with nothing in it must not produce a commit"
    )
    assert not agent.logger.events_named("task_workspace_continued"), (
        "a copy with nothing in it is not worth continuing"
    )
    created = agent.logger.events_named("task_workspace_created")
    assert len(created) == 2, (
        "the second attempt must get a fresh copy of the project"
    )
    assert created[0]["data"]["path"] != created[1]["data"]["path"]


# ---------------------------------------------------------------------------
# the copy that is continued, and the ones that are not
# ---------------------------------------------------------------------------


def test_a_resumable_copy_is_continued_and_keeps_its_baseline(
    repo: Path, plan_dir: Path, tmp_path: Path, monkeypatch,
    fake_git_cow: Path,
):
    """The continued copy is the same directory, with the same baseline."""
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))
    agent = _build_agent(repo, plan_dir)
    task = _build_task("9")

    first = agent._begin_attempt_workspace(task, 1)
    first.resumable = True

    second = agent._begin_attempt_workspace(task, 2)

    assert str(second.path) == str(first.path), (
        "the copy must be continued, not replaced"
    )
    assert first.path.exists(), "the copy must not be destroyed"
    assert second.head == first.head, (
        "the baseline must stay the one the first attempt started from"
    )
    # 2027-01-02 — the copy STAYS resumable.  It used to be cleared
    # here, and the clearing was the bug: a copy that had been
    # continued once could not be continued again, so the second
    # attempt's failure threw away the work the first two attempts
    # had done.  A retry chain is a chain — every link of it is worth
    # keeping until the run proves otherwise.
    assert second.resumable is True, (
        "a continued copy must stay continuable for the whole chain"
    )
    continued = agent.logger.events_named("task_workspace_continued")
    assert len(continued) == 1
    assert continued[0]["data"]["path"] == str(first.path)
    assert continued[0]["data"]["head"] == first.head


def test_a_copy_that_is_not_resumable_is_replaced_by_a_fresh_one(
    repo: Path, plan_dir: Path, tmp_path: Path, monkeypatch,
    fake_git_cow: Path,
):
    """A copy that was not marked resumable is destroyed, as before."""
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))
    agent = _build_agent(repo, plan_dir)
    task = _build_task("9")

    first = agent._begin_attempt_workspace(task, 1)
    first_path = Path(first.path)

    second = agent._begin_attempt_workspace(task, 2)

    assert str(second.path) != str(first_path)
    assert not first_path.exists(), "the copy must be destroyed"
    assert not agent.logger.events_named("task_workspace_continued")


def test_a_copy_of_another_task_is_never_continued(
    repo: Path, plan_dir: Path, tmp_path: Path, monkeypatch,
    fake_git_cow: Path,
):
    """Another task's copy is another task's business."""
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))
    agent = _build_agent(repo, plan_dir)

    first = agent._begin_attempt_workspace(_build_task("9"), 1)
    first.resumable = True

    second = agent._begin_attempt_workspace(_build_task("10"), 2)

    assert str(second.path) != str(first.path)
    assert not agent.logger.events_named("task_workspace_continued")


def test_the_copy_is_destroyed_when_the_task_ends(
    repo: Path, plan_dir: Path, tmp_path: Path, monkeypatch,
    fake_git_cow: Path,
):
    """The copy is still the task's own — it does not outlive the task."""
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))
    agent = _build_agent(repo, plan_dir)

    workspace = agent._begin_attempt_workspace(_build_task("9"), 1)
    path = Path(workspace.path)
    assert path.exists()

    agent._end_attempt_workspace()

    assert not path.exists(), "the copy must be destroyed with the task"
