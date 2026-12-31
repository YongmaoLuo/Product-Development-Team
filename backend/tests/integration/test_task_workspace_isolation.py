"""Every task attempt runs in its own private copy of the project tree.

The accident this pins down
---------------------------
The executor ran the tasks of one layer in ONE worktree.  Two
consequences, both observed on a real plan:

* an attempt that timed out left its edits in the shared tree, and the
  next layer's pre-flight then read a *dirty* tree, saw the task's
  ``test_command`` exit 0, and marked the task completed — with no
  commit and no work;
* a concurrent sibling's edits were counted as *this* attempt's
  undeclared writes and were rolled back.  The repair was undone by the
  very mechanism that was supposed to police it.

Both are consequences of one fact: the attempt had no tree of its own,
so "the change set THIS attempt produced" was not a thing the executor
could compute.

What these tests pin down
--------------------------
1. A successful attempt's change set is landed in the project tree and
   recorded as the ``[task-<id>] ...`` checkpoint commit — the
   convention ``rollback_manager`` and ``_has_task_commit`` depend on.
2. A failed attempt leaves the project tree exactly as it was: no
   commit, no file, not one byte of the overstep.
3. One task's rollback cannot reach another task's work, because the
   rollback happens in the failing task's own copy.

The copy is made by a stand-in for ``git-cow``
-----------------------------------------------
``git-cow`` may not be installed on the machine that runs the suite,
and a test that depends on that is a test whose result depends on
whose machine it ran on.  So the fixture below writes a small script
that copies the tree the way ``git-cow copy`` does — whole tree, own
``.git`` directory — and points ``PDT_GIT_COW_BIN`` at it.  The
executor is therefore exercised through its real code path on every
machine.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from unittest.mock import MagicMock

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

#: The path the fake sub-agent writes when it oversteps.
UNDECLARED_PATH = "scripts/ci_gate.sh"

#: A file task A declares and writes.
DECLARED_A = "docs/a.md"

#: A file task B declares and writes.
DECLARED_B = "docs/b.md"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )


def _rev_parse(repo: Path, ref: str = "HEAD") -> str:
    proc = subprocess.run(
        ["git", "rev-parse", ref],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _log(repo: Path) -> list[str]:
    """Every commit subject in the repository, newest first."""
    proc = subprocess.run(
        ["git", "log", "--format=%s"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )
    return [line for line in proc.stdout.splitlines() if line]


@pytest.fixture()
def fake_git_cow(tmp_path: Path, monkeypatch) -> Path:
    """A stand-in for ``git-cow``, installed as ``PDT_GIT_COW_BIN``.

    It copies the template tree the way ``git-cow copy`` does: the
    whole tree, with its own ``.git`` DIRECTORY (so the copy is an
    independent repository and not a linked worktree).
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
    # The suite pins the mode off; this file is about the isolated
    # path, so it turns it on for its own tests.
    monkeypatch.setenv("PDT_TASK_WORKSPACE", "1")
    return script


def _events(logger, level: str, event: str) -> list:
    """Every call to ``logger.<level>`` whose FIRST argument is ``event``.

    The executor names its log events by their first argument
    (``logger.info("task_completed", ...)``), so that is what identifies
    one.
    """
    return [
        call for call in getattr(logger, level).call_args_list
        if call.args and call.args[0] == event
    ]


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    """A tiny git repository holding one committed, declared file."""
    root = tmp_path / "repo"
    (root / "docs").mkdir(parents=True)
    (root / DECLARED_A).write_text("original\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "workspace@example.com")
    _git(root, "config", "user.name", "task workspace isolation")
    _git(root, "add", DECLARED_A)
    _git(root, "commit", "-q", "-m", "base")
    return root


@pytest.fixture()
def plan_dir(tmp_path: Path) -> Path:
    """The plan directory — the state root of the run."""
    root = tmp_path / "plan"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _make_task(task_id: str, declares: list[str]):
    from task import SubTask

    return SubTask(
        id=task_id,
        title="Change the documentation",
        description="Describe the new flag.",
        test_command="",
        files_to_modify=list(declares),
    )


def _make_agent(repo: Path, plan_dir: Path):
    """An ``AutonomousAgent`` skeleton over a real tmp repository.

    The pieces around the change under test are neutralised — the
    pre-flight, the cross-verification, the audit second pass — so that
    what a test observes is the isolation and nothing else.  The git
    manager and the rollback manager are REAL: the checkpoint commit's
    message and the commit itself are what the tests read.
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
    agent.plan_id = "pdt-task-workspace-isolation"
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


def _write_in_attempt_tree(agent, rel: str, content: str) -> Path:
    """Write ``rel`` into the tree THIS attempt is working in.

    A sub-agent writes into its own working directory; that directory is
    the attempt's private copy while one is active, and the project
    tree otherwise.  Writing into the right one is the whole point of
    the isolation, so the fake resolves it the same way the executor
    does.
    """
    tree = agent._attempt_project_dir(None)
    target = tree / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return tree


# ---------------------------------------------------------------------------
# 1. A successful attempt lands its checkpoint commit in the project tree
# ---------------------------------------------------------------------------


def test_a_successful_attempt_lands_its_commit_in_the_project_tree(
    repo: Path, plan_dir: Path, fake_git_cow: Path,
):
    """The change set is committed in the PROJECT, with the task prefix.

    The commit has to be in the project tree and not in the copy: the
    checkpoint commit is what ``rollback_manager`` and
    ``_has_task_commit`` read, and a commit that lives in a deleted copy
    is a commit nobody can find.
    """
    agent = _make_agent(repo, plan_dir)
    task = _make_task(f"repair-ws-{uuid.uuid4().hex[:8]}", [DECLARED_A])
    trees: list[Path] = []

    def _fake_query(*_args, **_kwargs) -> str:
        trees.append(
            _write_in_attempt_tree(agent, DECLARED_A, "updated\n")
        )
        return "Done.\nTEST_RESULT: PASSED"

    agent.coding_tool.query.side_effect = _fake_query

    ok = agent._execute_task_with_retry(task, max_retries=1)

    assert ok is True, "the attempt did not complete"
    assert trees, "the sub-agent never ran"
    assert trees[0] != repo, (
        "the attempt worked in the project tree itself — the private "
        "copy was not used"
    )
    subjects = _log(repo)
    assert any(
        subject.startswith(f"[task-{task.id}]") for subject in subjects
    ), (
        "the checkpoint commit is missing from the project's history: "
        f"{subjects!r}"
    )
    assert (repo / DECLARED_A).read_text(encoding="utf-8") == "updated\n", (
        "the landed change is not in the project's working tree"
    )
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )
    assert status.stdout.strip() == "", (
        "the project tree is dirty after the checkpoint commit: "
        f"{status.stdout!r}"
    )


# ---------------------------------------------------------------------------
# 2. A failed attempt leaves the project tree untouched
# ---------------------------------------------------------------------------


def test_a_failed_attempt_leaves_the_project_tree_clean(
    repo: Path, plan_dir: Path, fake_git_cow: Path,
):
    """An overstepping attempt leaves nothing behind in the project.

    The overstep is written into the attempt's own copy and the copy is
    destroyed with the attempt, so the project tree never saw it: no
    commit, no file, no dirty byte.
    """
    agent = _make_agent(repo, plan_dir)
    task = _make_task(f"repair-ws-{uuid.uuid4().hex[:8]}", [DECLARED_A])

    def _fake_query(*_args, **_kwargs) -> str:
        _write_in_attempt_tree(agent, DECLARED_A, "updated\n")
        _write_in_attempt_tree(agent, UNDECLARED_PATH, "#!/bin/sh\n")
        return "Done.\nTEST_RESULT: PASSED"

    agent.coding_tool.query.side_effect = _fake_query

    ok = agent._execute_task_with_retry(task, max_retries=1)

    assert ok is False, (
        "the attempt wrote a file the task never declared and still "
        "reported success"
    )
    assert _log(repo) == ["base"], (
        "the failed attempt wrote a commit into the project tree: "
        f"{_log(repo)!r}"
    )
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )
    assert status.stdout.strip() == "", (
        "the failed attempt left files in the project tree: "
        f"{status.stdout!r}"
    )
    assert not (repo / UNDECLARED_PATH).exists(), (
        "the oversteped file reached the project tree"
    )


# ---------------------------------------------------------------------------
# 3. One task's rollback cannot reach another task's work
# ---------------------------------------------------------------------------


def test_one_tasks_rollback_cannot_erase_a_siblings_changes(
    repo: Path, plan_dir: Path, fake_git_cow: Path,
):
    """A rollback happens in the failing task's own copy.

    The two tasks overlap on purpose: task B writes a file while task A
    is failing, and task A's attempt oversteps, so A's rollback runs
    while B's work is on disk.  Under a shared tree, A's change set
    would contain B's file (it is in the tree and A never declared it),
    the gate would count it as A's overstep, and the rollback would put
    the tree back — erasing B's work.

    With a copy per attempt, A's rollback can only reach A's copy.
    """
    agent_a = _make_agent(repo, plan_dir)
    agent_b = _make_agent(repo, plan_dir)
    task_a = _make_task(f"repair-wsa-{uuid.uuid4().hex[:8]}", [DECLARED_A])
    task_b = _make_task(f"repair-wsb-{uuid.uuid4().hex[:8]}", [DECLARED_B])

    b_wrote = threading.Event()
    a_finished = threading.Event()
    b_states: list[dict[str, object]] = []

    def _query_b(*_args, **_kwargs) -> str:
        tree = _write_in_attempt_tree(agent_b, DECLARED_B, "b's work\n")
        b_wrote.set()
        # Stay alive until task A's attempt is over, so A's rollback
        # runs while B's work is on disk.
        a_finished.wait(timeout=60)
        # The check happens HERE, inside B's attempt: the copy is
        # destroyed when the attempt ends, so afterwards there is
        # nothing left to look at.  Every attempt records its own
        # verdict — the FIRST one is the one that matters, because a
        # later attempt writes the file again and would paper over
        # what the rollback did.
        survived = (tree / DECLARED_B).is_file()
        b_states.append(
            {
                "survived": survived,
                "content": (
                    (tree / DECLARED_B).read_text(encoding="utf-8")
                    if survived
                    else ""
                ),
            }
        )
        return "Done.\nTEST_RESULT: PASSED"

    def _query_a(*_args, **_kwargs) -> str:
        # A's attempt starts once B's work is on disk.
        b_wrote.wait(timeout=60)
        _write_in_attempt_tree(agent_a, DECLARED_A, "a's work\n")
        _write_in_attempt_tree(agent_a, UNDECLARED_PATH, "#!/bin/sh\n")
        return "Done.\nTEST_RESULT: PASSED"

    agent_b.coding_tool.query.side_effect = _query_b
    agent_a.coding_tool.query.side_effect = _query_a

    result: dict[str, bool] = {}

    def _run_b() -> None:
        result["b"] = agent_b._execute_task_with_retry(task_b, max_retries=1)

    worker = threading.Thread(target=_run_b)
    worker.start()
    try:
        result["a"] = agent_a._execute_task_with_retry(task_a, max_retries=1)
    finally:
        a_finished.set()
        worker.join(timeout=120)

    assert result.get("a") is False, (
        "task A overstepped and still reported success"
    )
    assert b_states, "task B never ran"
    assert b_states[0].get("survived") is True, (
        "task A's rollback erased task B's work — the rollback reached "
        "a tree that was not its own"
    )
    assert b_states[0].get("content") == "b's work\n", (
        "task B's work was changed by task A's rollback"
    )
    assert result.get("b") is True, "task B did not complete"
    assert (repo / DECLARED_B).read_text(encoding="utf-8") == "b's work\n", (
        "task B's work did not reach the project tree"
    )
    assert not (repo / UNDECLARED_PATH).exists(), (
        "task A's overstep reached the project tree"
    )


# ---------------------------------------------------------------------------
# 4. The pre-flight reads a clean copy, not the shared tree
# ---------------------------------------------------------------------------


def test_the_preflight_runs_on_a_clean_copy_of_the_project(
    repo: Path, plan_dir: Path, fake_git_cow: Path,
):
    """A dirty project tree cannot make the pre-flight skip a task.

    The pre-flight asks "is the work already done?".  Asked of a tree
    somebody else left dirty, the answer is about their leftovers: a
    task whose ``test_command`` exits 0 because of a sibling's
    uncommitted change was marked completed without ever being done.

    So the pre-flight runs on a clean copy at HEAD.  Here the sibling's
    uncommitted file makes the command pass — in the PROJECT tree — and
    the pre-flight must still say "not done".
    """
    from agent import AutonomousAgent

    agent = _make_agent(repo, plan_dir)
    # The pre-flight is the thing under test here, so the skeleton's
    # neutralised version is replaced by the real one.
    agent._preflight_test_command_skip = (
        AutonomousAgent._preflight_test_command_skip.__get__(agent)
    )
    task = _make_task(f"repair-ws-{uuid.uuid4().hex[:8]}", [DECLARED_A])

    # A sibling's uncommitted change makes the command exit 0 — but
    # only in the project tree, not in a clean copy at HEAD.
    (repo / "sibling.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
    task.test_command = "python sibling.py"

    seen: dict[str, str] = {}

    def _fake_run_bounded(command, cwd=None, **_kwargs):
        seen["cwd"] = str(cwd)
        # The command passes only where the sibling's file is: in the
        # project tree it is there, in a clean copy at HEAD it is not.
        passed = (Path(str(cwd)) / "sibling.py").is_file()
        return subprocess.CompletedProcess(
            args=command,
            returncode=0 if passed else 1,
            stdout="",
            stderr="",
        )

    import agent as agent_module

    original = agent_module.run_bounded
    agent_module.run_bounded = _fake_run_bounded
    try:
        verdict = agent._preflight_test_command_skip(task)
    finally:
        agent_module.run_bounded = original

    assert seen.get("cwd"), "the pre-flight never ran a command"
    assert Path(seen["cwd"]) != repo, (
        "the pre-flight ran in the project tree — a dirty tree can make "
        "it skip a task that was never done"
    )
    assert verdict is False, (
        "the pre-flight read the sibling's uncommitted change as proof "
        f"that the work was already done (verdict={verdict!r})"
    )
    assert isinstance(AutonomousAgent, type)


# ---------------------------------------------------------------------------
# 6. The lock broker belongs to the project, not to the copy
# ---------------------------------------------------------------------------


def test_the_dispatch_talks_to_the_projects_lock_broker(
    repo: Path, plan_dir: Path, fake_git_cow: Path,
):
    """The Edit/Write guard has to reach the broker that is running.

    The broker binds the socket derived from the PROJECT's path, and
    its lock keys are project-relative.  A sub-agent working in a
    private copy of the project therefore has to be pointed at the
    PROJECT's socket — a socket derived from the copy's path names a
    broker that does not exist, and the guard reads a missing socket
    as "no lock layer", which allows every edit.
    """
    from file_lock_protocol import socket_path

    agent = _make_agent(repo, plan_dir)
    task = _make_task(f"repair-ws-{uuid.uuid4().hex[:8]}", [DECLARED_A])
    seen: dict[str, str] = {}

    def _fake_query(*_args, **_kwargs) -> str:
        from coding_tool import _DISPATCH_LOCK_BROKER

        seen["broker"] = str(_DISPATCH_LOCK_BROKER.get() or "")
        seen["tree"] = str(agent._attempt_project_dir(None))
        return "Done.\nTEST_RESULT: PASSED"

    agent.coding_tool.query.side_effect = _fake_query

    agent._execute_task_with_retry(task, max_retries=1)

    assert seen.get("broker"), "the dispatch published no lock broker"
    assert Path(seen["broker"]) == socket_path(repo), (
        "the dispatch points at the copy's lock broker, not the "
        f"project's: {seen['broker']!r}"
    )
    assert seen.get("tree") != str(repo), (
        "the attempt worked in the project tree itself"
    )


# ---------------------------------------------------------------------------
# 7. A previous attempt's sub-agent is stopped when the next one starts
# ---------------------------------------------------------------------------


def test_a_retry_stops_the_previous_attempts_sub_agent(
    repo: Path, plan_dir: Path, fake_git_cow: Path,
):
    """An abandoned attempt must not keep writing.

    A timed-out attempt leaves a sub-agent running.  The next attempt
    replaces the handle that names it, so without an explicit stop the
    abandoned child would run for the rest of the task's budget,
    writing into a copy nobody reads any more.
    """
    import agent as agent_module

    agent = _make_agent(repo, plan_dir)
    stopped: list[object] = []
    agent.coding_tool._graceful_shutdown = lambda proc: stopped.append(proc)
    task = _make_task(f"repair-ws-{uuid.uuid4().hex[:8]}", [DECLARED_A])

    children: list[object] = []

    def _fake_query(*_args, **_kwargs) -> str:
        child = MagicMock()
        child.poll.return_value = None
        children.append(child)
        agent_module._ATTEMPT_STATE.process_holder.process = child
        # The first attempt oversteps, so the task is retried.
        if len(children) == 1:
            _write_in_attempt_tree(agent, UNDECLARED_PATH, "#!/bin/sh\n")
        return "Done.\nTEST_RESULT: PASSED"

    agent.coding_tool.query.side_effect = _fake_query

    agent._execute_task_with_retry(task, max_retries=2)

    assert len(children) == 2, (
        f"the task was not retried (attempts: {len(children)})"
    )
    assert children[0] in stopped, (
        "the first attempt's sub-agent was not stopped when the second "
        "attempt started"
    )


# ---------------------------------------------------------------------------
# 8. One task's checkpoint commit carries only its own paths
# ---------------------------------------------------------------------------


def test_a_checkpoint_commit_carries_only_its_own_paths(
    repo: Path, plan_dir: Path, fake_git_cow: Path,
):
    """The commit records this task's change set, and nothing else.

    The index of the project tree is shared state, so a commit that
    staged whatever happened to be there would carry a sibling's files
    into this task's checkpoint.
    """
    agent = _make_agent(repo, plan_dir)
    task = _make_task(f"repair-ws-{uuid.uuid4().hex[:8]}", [DECLARED_A])

    # Somebody else's change set, already staged in the project's
    # index — the shape a sibling's half-finished commit leaves.
    (repo / "sibling.md").write_text("sibling\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "sibling.md"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )

    def _fake_query(*_args, **_kwargs) -> str:
        _write_in_attempt_tree(agent, DECLARED_A, "updated\n")
        return "Done.\nTEST_RESULT: PASSED"

    agent.coding_tool.query.side_effect = _fake_query

    assert agent._execute_task_with_retry(task, max_retries=1) is True

    committed = subprocess.run(
        ["git", "show", "--name-only", "--format=%s", "HEAD"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert "sibling.md" not in committed, (
        "the checkpoint commit carries a sibling's staged file:\n"
        f"{committed}"
    )
    assert DECLARED_A in committed, (
        f"the checkpoint commit does not carry the task's own change:\n"
        f"{committed}"
    )


# ---------------------------------------------------------------------------
# 5. The attempt's own sub-agent process is stopped with the attempt
# ---------------------------------------------------------------------------


def test_the_attempts_own_sub_agent_process_is_stopped_with_the_attempt(
    repo: Path, plan_dir: Path, fake_git_cow: Path,
):
    """The child the attempt started is stopped when the attempt ends.

    The coding tool is shared by every task of a layer, so the child it
    spawns cannot be told apart by the tool — the instance-level handle
    names whichever dispatch wrote last.  The attempt's own holder names
    its own child, and stopping that one is what keeps an abandoned
    attempt from writing on.
    """
    import agent as agent_module

    agent = _make_agent(repo, plan_dir)
    stopped: list[object] = []
    agent.coding_tool._graceful_shutdown = lambda proc: stopped.append(proc)

    child = MagicMock()
    child.poll.return_value = None

    def _fake_query(*_args, **_kwargs) -> str:
        # The dispatch records its child in the attempt's holder.
        agent_module._ATTEMPT_STATE.process_holder.process = child
        return "Done.\nTEST_RESULT: PASSED"

    agent.coding_tool.query.side_effect = _fake_query
    task = _make_task(f"repair-ws-{uuid.uuid4().hex[:8]}", [DECLARED_A])

    agent._execute_task_with_retry(task, max_retries=1)

    assert stopped == [child], (
        "the attempt's own sub-agent process was not stopped with the "
        f"attempt (stopped={stopped!r})"
    )


def test_a_tool_without_a_graceful_shutdown_still_stops_the_writing(
    repo: Path, plan_dir: Path, fake_git_cow: Path, tmp_path: Path,
):
    """The fallback stops the writing, not only the leader.

    ``ClaudeCodingTool`` has a graceful shutdown; the vendor CLIs do
    not, so the attempt's stop falls back to the process group.  The
    child is spawned with ``start_new_session``, so it LEADS its own
    group — and the CLI it runs has children of its own.  Killing the
    leader alone would leave those writing, which is the thing the stop
    exists to prevent.

    So the proof is the writing: a grandchild appends to a file, and
    the file must stop growing once the attempt has ended.
    """
    import agent as agent_module

    heartbeat = tmp_path / "heartbeat.txt"
    grandchild_src = tmp_path / "grandchild.py"
    grandchild_src.write_text(
        "import pathlib, sys, time\n"
        "path = pathlib.Path(sys.argv[1])\n"
        "while True:\n"
        "    with path.open('a') as handle:\n"
        "        handle.write('x\\n')\n"
        "    time.sleep(0.05)\n",
        encoding="utf-8",
    )
    writer_src = tmp_path / "writer.py"
    writer_src.write_text(
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, sys.argv[2], sys.argv[1]])\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )

    agent = _make_agent(repo, plan_dir)
    # The vendor CLIs have no graceful shutdown.
    agent.coding_tool._graceful_shutdown = None

    child = subprocess.Popen(
        [sys.executable, str(writer_src), str(heartbeat), str(grandchild_src)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        def _fake_query(*_args, **_kwargs) -> str:
            agent_module._ATTEMPT_STATE.process_holder.process = child
            return "Done.\nTEST_RESULT: PASSED"

        agent.coding_tool.query.side_effect = _fake_query
        task = _make_task(f"repair-ws-{uuid.uuid4().hex[:8]}", [DECLARED_A])

        # Wait until the grandchild is really writing.
        deadline = time.monotonic() + 10.0
        while (
            not heartbeat.exists() or heartbeat.stat().st_size == 0
        ) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert heartbeat.exists() and heartbeat.stat().st_size > 0, (
            "the fixture never started writing; the test proves nothing"
        )

        agent._execute_task_with_retry(task, max_retries=1)

        time.sleep(0.3)
        size_after = heartbeat.stat().st_size
        time.sleep(0.5)
        assert heartbeat.stat().st_size == size_after, (
            "the abandoned sub-agent is still writing: the fallback killed "
            "the leader but not its group"
        )
    finally:
        try:
            os.killpg(os.getpgid(child.pid), signal.SIGKILL)
        except (OSError, ProcessLookupError, PermissionError):
            pass
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


# ---------------------------------------------------------------------------
# 9. The SHA written back is THIS task's commit
# ---------------------------------------------------------------------------


def test_the_written_back_sha_is_the_commit_this_task_made(
    repo: Path, plan_dir: Path, fake_git_cow: Path,
):
    """The row names this task's commit, not a sibling's.

    Two attempts of one layer commit into the SAME project tree, so the
    tree's HEAD is shared state.  If the SHA is read after the lock is
    released, a sibling that committed in between owns the HEAD — and
    this task's row would name the sibling's commit as its own.

    The race is made deterministic here: the sibling is told to commit
    as soon as this task's commit returns, and this task's read of
    HEAD waits for the sibling to be done.  So WITHOUT the lock around
    the read the sibling always wins and the row names the wrong
    commit; WITH it the sibling cannot commit until the read is over,
    and the row names this task's own.
    """
    agent = _make_agent(repo, plan_dir)
    task_a = _make_task("task-ws-a", [DECLARED_A])
    task_b = _make_task("task-ws-b", [DECLARED_B])

    class _RacingGitManager:
        """A git manager whose HEAD a sibling can move."""

        def __init__(self) -> None:
            self.head = ""
            self.a_committed = threading.Event()
            self.b_committed = threading.Event()
            self._guard = threading.Lock()

        def commit(self, message: str) -> None:
            with self._guard:
                self.head = message
            if "[task-task-ws-a]" in message:
                self.a_committed.set()
            else:
                self.b_committed.set()

        def commit_staged(self, message: str, paths=None) -> None:
            self.commit(message)

        def rev_parse(self, ref: str = "HEAD") -> str:
            # Wait for the sibling to be done — IF it is allowed to
            # commit at all.  Under the lock it is not, and this wait
            # times out; without the lock it is, and the wait returns
            # at once.
            self.b_committed.wait(timeout=2.0)
            with self._guard:
                return self.head

    racing = _RacingGitManager()
    agent.git_manager = racing
    agent.rollback_manager = MagicMock()
    agent.rollback_manager.create_task_commit.side_effect = (
        lambda **kwargs: f"[task-{kwargs['task_id']}] checkpoint commit"
    )
    written: list[tuple[str, str]] = []
    agent.task_manager.update_task_commit_sha = (
        lambda task_id, sha: written.append((task_id, sha))
    )

    def _sibling() -> None:
        racing.a_committed.wait(timeout=10.0)
        agent._commit_task_changes(task_b, [DECLARED_B])

    threads = [
        threading.Thread(target=lambda: agent._commit_task_changes(task_a, [DECLARED_A])),
        threading.Thread(target=_sibling),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30.0)
    for thread in threads:
        assert not thread.is_alive(), "the commit threads did not finish"

    mine = [sha for task_id, sha in written if task_id == task_a.id]
    assert mine, (
        "the task's commit SHA was never written back: "
        f"written={written!r}"
    )
    assert "[task-task-ws-a]" in mine[0], (
        "the row names a sibling's commit: "
        f"{mine[0]!r} (written={written!r})"
    )


# ---------------------------------------------------------------------------
# 10. A refused checkpoint commit does not orphan the landing
# ---------------------------------------------------------------------------


def test_a_refused_checkpoint_commit_leaves_the_project_tree_unchanged(
    repo: Path, plan_dir: Path, fake_git_cow: Path,
):
    """A landing whose checkpoint commit is refused is undone, and the
    attempt reports FAILURE.

    The landing applies the attempt's change set to the project tree;
    the checkpoint commit records it.  When the commit is refused, the
    change set would be ORPHANED: the tree would hold a change set
    that no commit records and that no later commit picks up either,
    because the later commit stages only its own paths.

    So the landing is undone, and the project tree goes back to what
    it was before the attempt.

    And the attempt delivered NOTHING, so it says so.  A row that
    says "completed" with no commit and no files is exactly the
    empty-diff case the restart audit reads as "this task produced
    nothing" — except that nothing would ever run it again, because
    the completion fact and the session counter both claim the task
    is done.
    """
    from agent import FACT_TASK_COMPLETED

    agent = _make_agent(repo, plan_dir)
    task = _make_task(f"repair-ws-{uuid.uuid4().hex[:8]}", [DECLARED_A])

    # The row's status, as the agent wrote it.  ``update_task_status``
    # and ``record_task_failure`` are the two writers of the status and
    # the LAST one to run is the row's status — the executor writes the
    # row through one path (the comment at the write says so), so the
    # order of these calls IS the row's state.
    row: dict[str, str] = {}

    def _write_status(_task_id, status, *_args, **_kwargs):
        row["status"] = status

    def _write_failure(_task_id, error, *_args, **_kwargs):
        row["status"] = "failed"
        row["failure_reason"] = error

    agent.task_manager.update_task_status.side_effect = _write_status
    agent.task_manager.record_task_failure.side_effect = _write_failure
    # The completion fact is what the restart audit reads to decide
    # whether this task produced anything, so its absence is part of
    # the verdict.
    agent._record_task_boundary = MagicMock()

    def _fake_query(*_args, **_kwargs) -> str:
        _write_in_attempt_tree(agent, DECLARED_A, "updated\n")
        return "Done.\nTEST_RESULT: PASSED"

    agent.coding_tool.query.side_effect = _fake_query
    # The repository's own commit-message rule refuses the message.
    agent._commit_message_violation = MagicMock(
        return_value="the message names a model"
    )

    ok = agent._execute_task_with_retry(task, max_retries=1)

    assert ok is False, (
        "the attempt reported success although its checkpoint commit was "
        "refused and its change set was undone — it delivered nothing"
    )
    assert row.get("status") == "failed", (
        "the refused attempt did not record a failure, so the row still "
        f"claims a delivery no commit records: {row!r}"
    )
    assert "refused" in row.get("failure_reason", ""), (
        "the recorded failure does not name the refused commit: "
        f"{row!r}"
    )
    assert not _events(agent.logger, "info", "task_completed"), (
        "the refused attempt logged a completion: "
        f"{_events(agent.logger, 'info', 'task_completed')!r}"
    )
    assert not [
        call for call in agent._record_task_boundary.call_args_list
        if call.args and call.args[0] == FACT_TASK_COMPLETED
    ], (
        "the refused attempt wrote a completion fact — the restart audit "
        "reads that fact as 'this task produced something'"
    )
    assert not agent._session_task_completed_counts, (
        "the refused attempt counted as a completion in this session — a "
        "later run would restore 'completed' from that counter and never "
        f"run the task again: {agent._session_task_completed_counts!r}"
    )

    assert _log(repo) == ["base"], (
        "the refused commit still wrote a commit into the project tree: "
        f"{_log(repo)!r}"
    )
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )
    assert status.stdout.strip() == "", (
        "the refused commit left the landed change set in the project "
        f"tree: {status.stdout!r}"
    )
    assert (repo / DECLARED_A).read_text(encoding="utf-8") == "original\n", (
        "the landing was not undone: the project tree still holds the "
        "attempt's change"
    )


def test_a_refused_checkpoint_commit_that_cannot_be_undone_still_fails(
    repo: Path, plan_dir: Path, fake_git_cow: Path,
):
    """A landing that CANNOT be undone is still a failed attempt.

    The revert is the undo of the landing.  When it fails — a sibling
    touched the same file, say — the project tree keeps the change
    set, and that is worth saying out loud.  But the attempt still
    delivered nothing that any commit records, so it still fails: the
    row must not say "completed", and the attempt must not report
    success.
    """
    agent = _make_agent(repo, plan_dir)
    task = _make_task(f"repair-ws-{uuid.uuid4().hex[:8]}", [DECLARED_A])

    row: dict[str, str] = {}

    def _write_status(_task_id, status, *_args, **_kwargs):
        row["status"] = status

    def _write_failure(_task_id, error, *_args, **_kwargs):
        row["status"] = "failed"
        row["failure_reason"] = error

    agent.task_manager.update_task_status.side_effect = _write_status
    agent.task_manager.record_task_failure.side_effect = _write_failure

    def _fake_query(*_args, **_kwargs) -> str:
        _write_in_attempt_tree(agent, DECLARED_A, "updated\n")
        return "Done.\nTEST_RESULT: PASSED"

    agent.coding_tool.query.side_effect = _fake_query
    agent._commit_message_violation = MagicMock(
        return_value="the message names a model"
    )
    # The undo of the landing fails.
    agent._revert_landed_workspace = MagicMock(
        return_value=(False, "the patch does not apply")
    )

    ok = agent._execute_task_with_retry(task, max_retries=1)

    assert ok is False, (
        "the attempt reported success although its checkpoint commit was "
        "refused and its change set could not be undone"
    )
    assert row.get("status") == "failed", (
        "the attempt whose landing could not be undone did not record a "
        f"failure: {row!r}"
    )
    assert "could not be undone" in row.get("failure_reason", ""), (
        "the recorded failure does not say the landing could not be "
        f"undone: {row!r}"
    )
    assert _events(agent.logger, "error", "task_workspace_land_revert_failed"), (
        "the failure to undo the landing was not logged"
    )
    assert _events(agent.logger, "error", "task_checkpoint_commit_refused"), (
        "the refused commit was not logged as a failure"
    )
    assert not _events(agent.logger, "info", "task_completed"), (
        "the attempt logged a completion: "
        f"{_events(agent.logger, 'info', 'task_completed')!r}"
    )
