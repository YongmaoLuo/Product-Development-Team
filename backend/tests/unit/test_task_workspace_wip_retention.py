"""A task's work is kept until the run proves it worthless.

What this file pins
-------------------
PR #431 gave the executor ONE work-in-progress mechanism: a hard
timeout commits the attempt's private copy, and the next attempt of
the same task continues in it.  Every other exit threw the copy
away, and every one of those exits was throwing away work that had
never been shown to be worthless.

The rule this file pins is:

    只要没有证明当前这份工作的成果是无效的、没有价值的，中间成果就应该留着。

("Unless it has been PROVEN that the result of this work is invalid
and worthless, the intermediate result should be kept.")

So the judgement is not "did the attempt fail" — it is "did the run
prove the work worthless".  A test failure with another attempt to
make is worth keeping (the next attempt continues from it); a test
failure with NO attempt left is not (the next step is a repair task,
and the context of a wrong answer is worth nothing).  A quota wait, a
crash, a timeout and an inline-review block prove nothing at all.

Five contracts, and each of them has a failure mode that looks like
success:

1. **the judgement** — a test failure with another attempt coming
   commits the copy; a test failure with no attempt left does not.
2. **the chain** — a copy that was continued once can be continued
   again.  The old code cleared the flag on continuation, so the
   second failure destroyed the work of the first two attempts.
3. **the sidecar** — the plan's sidecar names the copy, so a NEW
   process can claim it.  A copy only the killed process knew about
   is a copy nobody can ever claim, and that is how a plan fills up
   with directories holding work no run will ever read.
4. **the split** — a child of a split inherits the parent's copy and
   the parent's last answer.
5. **the cleanup** — an interrupted attempt keeps its copy; a landed
   one does not.

The production path is exercised here: the executor's own retry loop
(``_execute_task_with_retry``) with a real copy of a real repository.
A test that called ``_begin_attempt_workspace`` directly would pass
whether or not the attempt loop ever reached it.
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

import agent as agent_module  # noqa: E402
from capacity_wait import QuotaWaitExhausted  # noqa: E402
from coding_tool import HardTimeoutError  # noqa: E402
from task_workspace import (  # noqa: E402
    load_workspace_records,
    workspace_sidecar_path,
)


PASSED_RESPONSE = "Some impl work.\n\nTEST_RESULT: PASSED\nREASON: looks good\n"
FAILED_RESPONSE = "Some impl work.\n\nTEST_RESULT: FAILED\nREASON: the test failed\n"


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

    Built the way ``test_task_workspace_wip_continuation.py`` builds it
    — ``__new__`` instead of ``__init__``, because the real constructor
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
    agent._stop_reason_for_quota_wait = MagicMock()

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


def _write_into_copy(agent, name: str, text: str) -> Path:
    """Write a file into the attempt's private copy, as a sub-agent would."""
    workspace = agent._active_workspace()
    assert workspace is not None and workspace.path
    path = Path(workspace.path) / name
    path.write_text(text, encoding="utf-8")
    return path


def _failing_tests(agent, reason: str = "the test failed"):
    """Make the cross-verify report a test failure."""
    agent._cross_verify_test_result = MagicMock(return_value=(False, reason))


def _no_extra_attempt(agent, task, reason: str = "the test failed"):
    """Make the next failure a REPEAT, so no extra attempt is granted.

    The FIRST occurrence of a failure buys the task one more attempt —
    a mechanism of its own, and one that would make the attempt count
    of these tests a moving target.  A repeat goes straight to the
    refiner, which is the "no attempt left" case these tests are about.
    """
    from failure_classification import classify_failure

    failure = classify_failure(reason, project_dir=agent.project_dir)
    lineage = agent._lineage_id(task.id)
    agent._failure_occurrences[f"{lineage}:{failure.fingerprint}"] = 1


# ---------------------------------------------------------------------------
# 1. the judgement: a test failure with another attempt coming
# ---------------------------------------------------------------------------


def test_a_test_failure_with_another_attempt_commits_the_copy(
    repo: Path, plan_dir: Path, tmp_path: Path, monkeypatch,
    fake_git_cow: Path,
):
    """The attempt failed, but the task has another attempt to make.

    The copy is committed as a work in progress and the next attempt
    continues in it — and the copy's baseline is STILL the one the
    first attempt started from, so the change set that is landed
    covers both attempts' work.

    This is the judgement the rule names: the work was not proven
    worthless, so it is kept.
    """
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))
    agent = _build_agent(repo, plan_dir, max_retries=2)
    task = _build_task("9")
    project_head = _head(repo)
    _failing_tests(agent)

    calls: List[int] = []
    observed: Dict[str, Any] = {}

    def _query(*args: Any, **kwargs: Any) -> str:
        calls.append(1)
        _write_into_copy(agent, f"attempt{len(calls)}.txt", "work\n")
        if len(calls) == 1:
            return FAILED_RESPONSE
        workspace = agent._active_workspace()
        observed["path"] = str(workspace.path)
        observed["head"] = workspace.head
        observed["commits"] = _git(
            Path(workspace.path), "log", "--oneline"
        ).strip().splitlines()
        return PASSED_RESPONSE

    agent.coding_tool.query = MagicMock(side_effect=_query)
    # The second attempt must PASS, so the cross-verify is told to fail
    # only the first time.
    agent._cross_verify_test_result = MagicMock(
        side_effect=lambda **kwargs: (
            (False, "the test failed")
            if len(calls) == 1
            else (True, "")
        )
    )

    result = agent._execute_task_with_retry(task, max_retries=2)

    assert result is True, "the second attempt must succeed"
    assert len(calls) == 2, "the task must have been run twice"

    committed = agent.logger.events_named("task_workspace_wip_committed")
    assert len(committed) == 1, (
        "a test failure with another attempt coming must commit the copy"
    )
    assert committed[0]["data"]["attempt"] == 1
    assert committed[0]["data"]["commit"], "the event must name the commit"
    assert committed[0]["task_id"] == task.id

    created = agent.logger.events_named("task_workspace_created")
    continued = agent.logger.events_named("task_workspace_continued")
    assert len(created) == 1, "only the first attempt makes a copy"
    assert len(continued) == 1, "the second attempt continues in that copy"
    assert continued[0]["data"]["path"] == created[0]["data"]["path"]
    assert continued[0]["data"]["head"] == project_head, (
        "the copy's baseline must stay the one the FIRST attempt "
        "started from, or the change set would miss the first attempt"
    )
    assert observed["path"] == created[0]["data"]["path"]
    assert observed["head"] == project_head

    # the landed change set covers BOTH attempts' work
    landed = agent.logger.events_named("task_workspace_landed")
    assert len(landed) == 1
    landed_paths = landed[0]["data"]["paths"]
    assert "attempt1.txt" in landed_paths, landed_paths
    assert "attempt2.txt" in landed_paths, landed_paths
    assert (repo / "attempt1.txt").exists()
    assert (repo / "attempt2.txt").exists()


def test_a_test_failure_with_no_attempt_left_commits_nothing(
    repo: Path, plan_dir: Path, tmp_path: Path, monkeypatch,
    fake_git_cow: Path,
):
    """The task has no attempt left and the answer was proven wrong.

    This is the ONE case where the context is worth nothing: the next
    step is a repair task, and the work of an answer that failed its
    own tests is not a starting point for anybody.  So nothing is
    committed, and the copy is thrown away.

    It is also the case that would waste the most if it were wrong: a
    commit here would leave a work-in-progress commit in a directory
    that is about to be deleted.
    """
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))
    agent = _build_agent(repo, plan_dir, max_retries=1)
    task = _build_task("9")
    _failing_tests(agent)
    _no_extra_attempt(agent, task)

    def _query(*args: Any, **kwargs: Any) -> str:
        _write_into_copy(agent, "attempt1.txt", "work\n")
        return FAILED_RESPONSE

    agent.coding_tool.query = MagicMock(side_effect=_query)

    result = agent._execute_task_with_retry(task, max_retries=1)

    assert result is False, "the task must fail"
    assert agent.coding_tool.query.call_count == 1, (
        "the task must have had exactly one attempt"
    )
    assert not agent.logger.events_named("task_workspace_wip_committed"), (
        "a test failure with no attempt left must not commit the copy"
    )
    created = agent.logger.events_named("task_workspace_created")
    assert len(created) == 1
    copy = Path(created[0]["data"]["path"])
    assert not copy.exists(), (
        "a copy whose work was proven worthless must be thrown away"
    )
    assert load_workspace_records(plan_dir) == {}, (
        "the sidecar must not keep a record of a copy that is gone"
    )


# ---------------------------------------------------------------------------
# 2. the interruptions: nothing was proven, so the work is kept
# ---------------------------------------------------------------------------


def test_a_quota_wait_commits_the_copy_and_keeps_it(
    repo: Path, plan_dir: Path, tmp_path: Path, monkeypatch,
    fake_git_cow: Path,
):
    """The provider ran out of room, which says nothing about the work.

    The task stays eligible for another dispatch, so the copy is
    committed and left on disk: that dispatch continues from it.
    """
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))
    agent = _build_agent(repo, plan_dir, max_retries=2)
    task = _build_task("9")

    def _query(*args: Any, **kwargs: Any) -> str:
        _write_into_copy(agent, "attempt1.txt", "work\n")
        raise QuotaWaitExhausted()

    agent.coding_tool.query = MagicMock(side_effect=_query)

    result = agent._execute_task_with_retry(task, max_retries=2)

    assert result is False, "the task is not failed by a quota wait"
    committed = agent.logger.events_named("task_workspace_wip_committed")
    assert len(committed) == 1, (
        "a quota wait must not throw the attempt's work away"
    )
    created = agent.logger.events_named("task_workspace_created")
    copy = Path(created[0]["data"]["path"])
    assert copy.exists(), "the copy must survive the interruption"
    records = load_workspace_records(plan_dir)
    assert records["9"]["path"] == str(copy), (
        "the sidecar must name the copy the next dispatch will claim"
    )


def test_a_crash_commits_the_copy_and_keeps_it(
    repo: Path, plan_dir: Path, tmp_path: Path, monkeypatch,
    fake_git_cow: Path,
):
    """The run crashed.  Nothing was proven about the work."""
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))
    agent = _build_agent(repo, plan_dir, max_retries=2)
    task = _build_task("9")

    def _query(*args: Any, **kwargs: Any) -> str:
        _write_into_copy(agent, "attempt1.txt", "work\n")
        raise RuntimeError("the run crashed")

    agent.coding_tool.query = MagicMock(side_effect=_query)

    result = agent._execute_task_with_retry(task, max_retries=2)

    assert result is False
    committed = agent.logger.events_named("task_workspace_wip_committed")
    assert len(committed) == 1, (
        "a crash must not throw the attempt's work away"
    )
    created = agent.logger.events_named("task_workspace_created")
    assert Path(created[0]["data"]["path"]).exists()


def test_an_inline_review_block_commits_the_copy_and_keeps_it(
    repo: Path, plan_dir: Path, tmp_path: Path, monkeypatch,
    fake_git_cow: Path,
):
    """The review says "this commit should not be made".

    It does NOT say "this work is worthless": the task is put back to
    ``pending`` and will be dispatched again, so the copy is committed
    and the next dispatch continues from it.
    """
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))
    agent = _build_agent(repo, plan_dir, max_retries=2)
    task = _build_task("9")
    agent._get_git_diff_stat_for_review = MagicMock(
        return_value="diff --git a/f.txt b/f.txt"
    )
    agent._inline_spec_code_review = MagicMock(
        return_value={
            "should_block": True,
            "reason": "the change does not do what the spec says",
        }
    )

    def _query(*args: Any, **kwargs: Any) -> str:
        _write_into_copy(agent, "attempt1.txt", "work\n")
        return PASSED_RESPONSE

    agent.coding_tool.query = MagicMock(side_effect=_query)

    result = agent._execute_task_with_retry(task, max_retries=2)

    assert result is False, "the blocked commit is not a completion"
    assert agent.logger.events_named("inline_review_blocked"), (
        "the review must have blocked the commit"
    )
    committed = agent.logger.events_named("task_workspace_wip_committed")
    assert len(committed) == 1, (
        "an inline-review block must not throw the work away"
    )
    created = agent.logger.events_named("task_workspace_created")
    assert Path(created[0]["data"]["path"]).exists(), (
        "the copy must survive, the task is pending again"
    )


# ---------------------------------------------------------------------------
# 3. the chain: a continued copy can be continued again
# ---------------------------------------------------------------------------


def test_a_copy_continued_twice_is_still_continued_the_third_time(
    repo: Path, plan_dir: Path, tmp_path: Path, monkeypatch,
    fake_git_cow: Path,
):
    """The flag must not be cleared on continuation.

    The old code cleared ``resumable`` when the copy was continued, so
    the copy could be continued exactly ONCE.  The attempt that finds
    it continued and produces nothing new has no commit of its own to
    re-establish the flag — so the THIRD attempt found a copy that was
    not worth continuing, threw it away, and started from the
    project's HEAD again.  The first attempt's hour of work, gone.

    A retry chain is a chain: every link of it is worth keeping until
    the run proves otherwise.
    """
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))
    agent = _build_agent(repo, plan_dir, max_retries=3)
    task = _build_task("9")
    project_head = _head(repo)
    _no_extra_attempt(agent, task)

    calls: List[int] = []
    paths: List[str] = []

    def _query(*args: Any, **kwargs: Any) -> str:
        calls.append(1)
        workspace = agent._active_workspace()
        paths.append(str(workspace.path))
        if len(calls) == 1:
            # The first attempt produces work.
            _write_into_copy(agent, "attempt1.txt", "work\n")
        # The second and third attempts produce NOTHING new.  There is
        # no commit for them to make, so nothing re-establishes the
        # flag they inherited.
        return FAILED_RESPONSE

    agent.coding_tool.query = MagicMock(side_effect=_query)
    agent._cross_verify_test_result = MagicMock(return_value=(False, "the test failed"))

    result = agent._execute_task_with_retry(task, max_retries=3)

    assert result is False
    assert len(calls) == 3, "the task must have been run three times"
    assert len(set(paths)) == 1, (
        f"every attempt must work in the SAME copy: {paths}"
    )
    created = agent.logger.events_named("task_workspace_created")
    continued = agent.logger.events_named("task_workspace_continued")
    assert len(created) == 1, "only the first attempt makes a copy"
    assert len(continued) == 2, (
        "the second AND the third attempt must continue in that copy"
    )
    for event in continued:
        assert event["data"]["path"] == created[0]["data"]["path"]
        assert event["data"]["head"] == project_head, (
            "the baseline must stay the FIRST attempt's baseline"
        )
    committed = agent.logger.events_named("task_workspace_wip_committed")
    assert len(committed) == 1, (
        "only the attempt that produced work has a commit to make"
    )


# ---------------------------------------------------------------------------
# 4. the sidecar: a NEW process can claim the copy
# ---------------------------------------------------------------------------


def test_a_new_process_claims_the_copy_the_sidecar_names(
    repo: Path, plan_dir: Path, tmp_path: Path, monkeypatch,
    fake_git_cow: Path,
):
    """The handle lives in the process; the record lives in the plan.

    After a stop or a crash the thread-local handle is gone, and the
    copy on disk is an orphan that nobody recognises.  The sidecar is
    what the next process reads — and this is the whole point of it:
    the session survived the restart, so the working copy has to
    survive it too.

    The test simulates the restart from INSIDE the executor's own retry
    loop: the handle is cleared between the two attempts, exactly as a
    new process would find it.
    """
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))
    agent = _build_agent(repo, plan_dir, max_retries=2)
    task = _build_task("9")
    _no_extra_attempt(agent, task)
    # The plan's task list, so that the orphan sweep can tell that
    # this task is still live and must not be reclaimed.
    agent.task_manager.tasks = [task]

    # The restart.  It happens right after the checkpoint — the work is
    # committed and recorded, and then the process that held the
    # handle is gone.  The next attempt knows nothing except what the
    # plan's sidecar says.
    original_checkpoint = agent._checkpoint_attempt_workspace

    def _checkpoint(task_, attempt_: int) -> str:
        sha = original_checkpoint(task_, attempt_)
        agent_module._ATTEMPT_STATE.workspace = None
        return sha

    agent._checkpoint_attempt_workspace = _checkpoint

    calls: List[int] = []
    observed: Dict[str, Any] = {}

    def _query(*args: Any, **kwargs: Any) -> str:
        calls.append(1)
        _write_into_copy(agent, f"attempt{len(calls)}.txt", "work\n")
        return FAILED_RESPONSE

    agent.coding_tool.query = MagicMock(side_effect=_query)
    agent._cross_verify_test_result = MagicMock(return_value=(False, "the test failed"))

    result = agent._execute_task_with_retry(task, max_retries=2)

    assert result is False
    created = agent.logger.events_named("task_workspace_created")
    reclaimed = agent.logger.events_named("task_workspace_reclaimed")
    assert len(created) == 1, "no new copy may be made"
    assert len(reclaimed) == 1, (
        "the second attempt must claim the copy the sidecar names"
    )
    assert reclaimed[0]["data"]["path"] == created[0]["data"]["path"], (
        "the claimed copy must be the copy the first attempt made"
    )
    assert reclaimed[0]["data"]["head"] == created[0]["data"]["head"], (
        "the claimed copy keeps the baseline it started from"
    )
    assert reclaimed[0]["task_id"] == task.id
    # The task then failed for good — a test failure with no attempt
    # left — so the copy is discarded and the record with it.  What
    # this test is about is the claim in between: the second attempt
    # found the copy through the sidecar alone.


def test_a_claim_falls_back_to_a_fresh_copy_when_the_path_is_gone(
    repo: Path, plan_dir: Path, tmp_path: Path, monkeypatch,
    fake_git_cow: Path,
):
    """A record whose copy has been deleted is a stale record.

    The claim refuses it, forgets it, and makes a fresh copy — the
    behaviour before the sidecar existed.
    """
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))
    agent = _build_agent(repo, plan_dir, max_retries=2)
    task = _build_task("9")

    def _query(*args: Any, **kwargs: Any) -> str:
        _write_into_copy(agent, "attempt1.txt", "work\n")
        return FAILED_RESPONSE

    agent.coding_tool.query = MagicMock(side_effect=_query)
    agent._cross_verify_test_result = MagicMock(return_value=(False, "the test failed"))

    result = agent._execute_task_with_retry(task, max_retries=2)

    assert result is False
    created = agent.logger.events_named("task_workspace_created")
    copy = Path(created[0]["data"]["path"])
    # The copy is deleted behind the sidecar's back — a swept
    # workspace root, or an operator's cleanup.
    shutil.rmtree(copy, ignore_errors=True)
    agent_module._ATTEMPT_STATE.workspace = None

    fresh = agent._begin_attempt_workspace(task, 3)

    assert str(fresh.path) != str(copy), (
        "a copy that is gone cannot be claimed"
    )
    assert Path(fresh.path).exists()
    assert not agent.logger.events_named("task_workspace_reclaimed"), (
        "a stale record must not be reported as a claim"
    )


def test_the_sidecar_is_written_next_to_the_plan(
    repo: Path, plan_dir: Path, tmp_path: Path, monkeypatch,
    fake_git_cow: Path,
):
    """The record is a file in the plan's directory, not in the database.

    The database is the plan's authoritative state and this feature
    only reads it; the record has to survive a crash the database did
    not, and it has to be readable by a process that never opened the
    database.
    """
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))
    agent = _build_agent(repo, plan_dir, max_retries=2)
    task = _build_task("9")

    def _query(*args: Any, **kwargs: Any) -> str:
        _write_into_copy(agent, "attempt1.txt", "work\n")
        # A quota wait is not a verdict on the work, so the copy is
        # kept and the record stays.
        raise QuotaWaitExhausted()

    agent.coding_tool.query = MagicMock(side_effect=_query)

    agent._execute_task_with_retry(task, max_retries=2)

    sidecar = workspace_sidecar_path(plan_dir)
    assert sidecar.is_file(), (
        f"the sidecar must exist at {sidecar}"
    )
    assert sidecar.name == ".pdt-workspaces.json"
    records = load_workspace_records(plan_dir)
    assert "9" in records
    assert records["9"]["path"]
    assert records["9"]["head"] == _head(repo), (
        "the record must name the baseline the copy started from"
    )
    assert records["9"]["attempt"] >= 1, (
        "the record must name the attempt the copy holds"
    )
    assert records["9"]["wip_commit"], (
        "the record must name the work-in-progress commit"
    )
    assert records["9"]["kept"] is True, (
        "the record must say the copy was deliberately kept"
    )


# ---------------------------------------------------------------------------
# 5. the split: the child inherits the parent's copy
# ---------------------------------------------------------------------------


def test_a_split_child_inherits_its_parent_copy(
    repo: Path, plan_dir: Path, tmp_path: Path, monkeypatch,
    fake_git_cow: Path,
):
    """A child of a split continues the parent's work.

    The refiner splits a task that was too big, and the parent's
    half-finished work is in the parent's copy.  The child that is
    dispatched first inherits that copy — the same directory and the
    same baseline — so the parent's work is not thrown away by the
    split.

    The record is MOVED, not copied: two tasks working in one
    directory would be two attempts writing into the same tree.
    """
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))
    agent = _build_agent(repo, plan_dir, max_retries=2)
    parent = _build_task("9")
    project_head = _head(repo)

    parent_workspace = agent._begin_attempt_workspace(parent, 1)
    parent_path = Path(parent_workspace.path)
    (parent_path / "parent.txt").write_text("half done\n", encoding="utf-8")
    agent._checkpoint_attempt_workspace(parent, 1)

    child = _build_task("9-1")
    child_workspace = agent._begin_attempt_workspace(child, 1)

    assert str(child_workspace.path) == str(parent_path), (
        "the child must work in the copy its parent left behind"
    )
    assert child_workspace.head == project_head, (
        "the child keeps the parent's baseline"
    )
    assert child_workspace.resumable is True
    reclaimed = agent.logger.events_named("task_workspace_reclaimed")
    assert len(reclaimed) == 1
    assert reclaimed[0]["data"]["inherited_from"] == "9"
    records = load_workspace_records(plan_dir)
    assert records["9-1"]["path"] == str(parent_path)
    assert "9" not in records, (
        "the record must be moved to the child, not copied"
    )


def test_a_split_child_is_told_what_its_parent_said(
    repo: Path, plan_dir: Path, tmp_path: Path, monkeypatch,
    fake_git_cow: Path,
):
    """The child's brief carries the parent's last answer.

    The child works in the copy the parent left behind; without the
    parent's answer it starts from nothing in a tree that already
    holds half-finished work.
    """
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))
    agent = _build_agent(repo, plan_dir, max_retries=2)
    parent = _build_task("9")

    parent_workspace = agent._begin_attempt_workspace(parent, 1)
    (Path(parent_workspace.path) / "parent.txt").write_text(
        "half done\n", encoding="utf-8"
    )
    agent._remember_coder_response("9", "the parent's answer")
    agent._checkpoint_attempt_workspace(parent, 1)

    child = _build_task("9-1")
    agent._begin_attempt_workspace(child, 1)

    block = agent._inherited_parent_answer_block(child)
    assert "the parent's answer" in block, block
    assert "[9]" in block, block


# ---------------------------------------------------------------------------
# 6. the cleanup: what is destroyed and what is kept
# ---------------------------------------------------------------------------


def test_an_interrupted_attempt_keeps_its_copy_and_a_landed_one_loses_it(
    repo: Path, plan_dir: Path, tmp_path: Path, monkeypatch,
    fake_git_cow: Path,
):
    """The copy is destroyed when the work landed, and kept otherwise.

    A landed copy is a second copy of work that is already in the
    project tree; an interrupted copy is the only copy of work that
    exists nowhere else.
    """
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))

    # --- the landed one ---
    agent = _build_agent(repo, plan_dir, max_retries=2)
    task = _build_task("9")

    def _query(*args: Any, **kwargs: Any) -> str:
        _write_into_copy(agent, "attempt1.txt", "work\n")
        return PASSED_RESPONSE

    agent.coding_tool.query = MagicMock(side_effect=_query)

    result = agent._execute_task_with_retry(task, max_retries=2)

    assert result is True
    created = agent.logger.events_named("task_workspace_created")
    landed_copy = Path(created[0]["data"]["path"])
    assert not landed_copy.exists(), (
        "a copy whose work was landed is debris and must be deleted"
    )
    assert load_workspace_records(plan_dir) == {}, (
        "the sidecar must forget a landed copy"
    )

    # --- the interrupted one ---
    agent2 = _build_agent(repo, plan_dir, max_retries=2)
    task2 = _build_task("10")

    def _query2(*args: Any, **kwargs: Any) -> str:
        _write_into_copy(agent2, "attempt1.txt", "work\n")
        raise QuotaWaitExhausted()

    agent2.coding_tool.query = MagicMock(side_effect=_query2)

    result2 = agent2._execute_task_with_retry(task2, max_retries=2)

    assert result2 is False
    created2 = agent2.logger.events_named("task_workspace_created")
    kept_copy = Path(created2[0]["data"]["path"])
    assert kept_copy.exists(), (
        "an interrupted attempt's copy must survive"
    )
    assert load_workspace_records(plan_dir)["10"]["path"] == str(kept_copy)


def test_a_copy_with_nothing_in_it_is_not_committed(
    repo: Path, plan_dir: Path, tmp_path: Path, monkeypatch,
    fake_git_cow: Path,
):
    """An empty commit carries nothing.

    The copy of an attempt that changed nothing has nothing to keep,
    so no work-in-progress commit is written for it — and the copy is
    not worth continuing either.
    """
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))
    agent = _build_agent(repo, plan_dir, max_retries=2)
    task = _build_task("9")

    def _query(*args: Any, **kwargs: Any) -> str:
        return FAILED_RESPONSE

    agent.coding_tool.query = MagicMock(side_effect=_query)
    agent._cross_verify_test_result = MagicMock(return_value=(False, "the test failed"))

    agent._execute_task_with_retry(task, max_retries=2)

    committed = agent.logger.events_named("task_workspace_wip_committed")
    assert not committed, (
        "a copy with nothing in it must not produce a commit"
    )
    created = agent.logger.events_named("task_workspace_created")
    copy = Path(created[0]["data"]["path"])
    assert not copy.exists(), (
        "a copy with nothing in it carries nothing forward"
    )


# ---------------------------------------------------------------------------
# 7. the orphan sweep: what is debris and what is not
# ---------------------------------------------------------------------------


def test_the_sweep_reclaims_a_copy_no_task_can_run_again(
    repo: Path, plan_dir: Path, tmp_path: Path, monkeypatch,
    fake_git_cow: Path,
):
    """A record whose task can never run again is debris.

    The rule, written down so that it can be tested:

    * a record whose task id is among the plan's LIVE tasks is kept —
      that task may run again and claim it;
    * a record whose task id is the PARENT of a live task
      (``<id>-<n>``) is kept — the child inherits it;
    * a record whose copy was DELIBERATELY KEPT is kept as long as
      the task is still in the plan: the plan may run it again, and
      throwing the work away before that happens is the waste the
      this rule exists to avoid;
    * anything else is destroyed and forgotten.

    Only the plan's own sidecar is consulted, and only a directory
    inside the plan's own workspace root is destroyed.
    """
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))
    agent = _build_agent(repo, plan_dir, max_retries=2)

    live = _build_task("10")
    dead = _build_task("9")
    dead.status = "completed"

    # A copy for a task that is still live.
    live_workspace = agent._begin_attempt_workspace(live, 1)
    live_copy = Path(live_workspace.path)
    (live_copy / "live.txt").write_text("work\n", encoding="utf-8")
    agent._checkpoint_attempt_workspace(live, 1)

    # A copy for a task that is gone from the plan for good.
    agent_module._ATTEMPT_STATE.workspace = None
    dead_workspace = agent._begin_attempt_workspace(dead, 1)
    dead_copy = Path(dead_workspace.path)
    (dead_copy / "dead.txt").write_text("work\n", encoding="utf-8")
    agent._checkpoint_attempt_workspace(dead, 1)

    assert live_copy.exists() and dead_copy.exists()
    assert set(load_workspace_records(plan_dir)) == {"10", "9"}

    # The plan knows that task 10 may run again, and that task 9 is
    # no longer part of the plan at all.
    agent.task_manager.tasks = [live]

    agent._reclaim_orphan_workspaces()

    assert not dead_copy.exists(), (
        "a copy whose task is gone from the plan is debris and must go"
    )
    assert live_copy.exists(), (
        "a copy of a task that may run again must be kept"
    )
    records = load_workspace_records(plan_dir)
    assert "9" not in records, "the stale record must be forgotten"
    assert "10" in records, "the live record must be kept"


def test_the_sweep_keeps_a_deliberately_kept_copy_of_a_failed_task(
    repo: Path, plan_dir: Path, tmp_path: Path, monkeypatch,
    fake_git_cow: Path,
):
    """A failed task's copy is not debris while the task is in the plan.

    The interruption arms commit the copy precisely because the run did
    NOT prove the work worthless — a crash, a quota wait, an API error.
    The task may be marked failed, but the plan still holds it and may
    run it again, so the work stays.

    This is the difference the sweep must not make: "the task failed"
    is not "the work is worthless", and the copy is the only place the
    work exists.
    """
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))
    agent = _build_agent(repo, plan_dir, max_retries=2)

    crashed = _build_task("9")
    crashed.status = "failed"

    workspace = agent._begin_attempt_workspace(crashed, 1)
    copy = Path(workspace.path)
    (copy / "work.txt").write_text("an hour of work\n", encoding="utf-8")
    agent._checkpoint_attempt_workspace(crashed, 1)

    agent.task_manager.tasks = [crashed]

    agent._reclaim_orphan_workspaces()

    assert copy.exists(), (
        "a deliberately kept copy must not be reclaimed while its task "
        "is still in the plan"
    )
    assert "9" in load_workspace_records(plan_dir)


def test_the_sweep_keeps_a_parent_copy_a_child_can_inherit(
    repo: Path, plan_dir: Path, tmp_path: Path, monkeypatch,
    fake_git_cow: Path,
):
    """A split parent's copy is its children's to inherit.

    The parent's row is gone from the task list — the split replaced
    it — but the children that inherit its work are there, so its copy
    is not an orphan.
    """
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))
    agent = _build_agent(repo, plan_dir, max_retries=2)

    parent = _build_task("9")
    child = _build_task("9-1")

    parent_workspace = agent._begin_attempt_workspace(parent, 1)
    parent_copy = Path(parent_workspace.path)
    (parent_copy / "parent.txt").write_text("work\n", encoding="utf-8")
    agent._checkpoint_attempt_workspace(parent, 1)

    # The split replaced the parent with its child.
    agent.task_manager.tasks = [child]

    agent._reclaim_orphan_workspaces()

    assert parent_copy.exists(), (
        "a split parent's copy must survive for the child that "
        "inherits it"
    )
    assert "9" in load_workspace_records(plan_dir)


def test_a_crashed_task_copy_survives_the_next_dispatch(
    repo: Path, plan_dir: Path, tmp_path: Path, monkeypatch,
    fake_git_cow: Path,
):
    """The crash arm keeps its copy, and the NEXT task's dispatch does
    not take it away.

    The crash marks the task failed, and "failed" is a terminal status.
    A sweep that read "failed" as "this work is worthless" would
    destroy the copy the crash arm deliberately committed — which is
    the waste this rule exists to avoid: an hour of work, thrown away because
    the run crashed rather than because the work was wrong.
    """
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))
    agent = _build_agent(repo, plan_dir, max_retries=2)
    task = _build_task("9")

    def _query(*args: Any, **kwargs: Any) -> str:
        _write_into_copy(agent, "attempt1.txt", "work\n")
        raise RuntimeError("the run crashed")

    agent.coding_tool.query = MagicMock(side_effect=_query)

    agent._execute_task_with_retry(task, max_retries=2)

    created = agent.logger.events_named("task_workspace_created")
    crashed_copy = Path(created[0]["data"]["path"])
    assert crashed_copy.exists(), "the crash arm must keep the copy"

    # The next task of the plan is dispatched in the same process.
    agent.task_manager.tasks = [task]
    other = _build_task("10")
    agent._begin_attempt_workspace(other, 1)

    assert crashed_copy.exists(), (
        "the next task's dispatch must not take the crashed task's copy"
    )
    assert "9" in load_workspace_records(plan_dir)


def test_a_chain_that_ends_in_a_proven_failure_discards_its_copy(
    repo: Path, plan_dir: Path, tmp_path: Path, monkeypatch,
    fake_git_cow: Path,
):
    """A chain that ends in a verdict gives up the whole copy.

    The first attempt failed and another was coming, so the copy was
    committed and kept.  The second attempt failed too, and that was
    the last one: the answer was proven wrong and the next step is a
    repair task.  The verdict is about the whole chain, so the copy
    goes — the first attempt's committed work included.

    Without this the chain would end with a work-in-progress commit
    sitting in a directory nobody will ever read, and the sidecar
    would keep pointing at it.
    """
    monkeypatch.setenv("PDT_GIT_COW_BIN", str(fake_git_cow))
    agent = _build_agent(repo, plan_dir, max_retries=2)
    task = _build_task("9")
    _no_extra_attempt(agent, task)

    def _query(*args: Any, **kwargs: Any) -> str:
        _write_into_copy(agent, "attempt1.txt", "work\n")
        return FAILED_RESPONSE

    agent.coding_tool.query = MagicMock(side_effect=_query)
    agent._cross_verify_test_result = MagicMock(
        return_value=(False, "the test failed")
    )

    result = agent._execute_task_with_retry(task, max_retries=2)

    assert result is False
    committed = agent.logger.events_named("task_workspace_wip_committed")
    assert len(committed) == 1, (
        "the first attempt had another attempt coming, so it committed"
    )
    created = agent.logger.events_named("task_workspace_created")
    copy = Path(created[0]["data"]["path"])
    assert not copy.exists(), (
        "a chain that ended in a proven failure must give up its copy"
    )
    assert load_workspace_records(plan_dir) == {}, (
        "the sidecar must forget a copy that is gone"
    )
