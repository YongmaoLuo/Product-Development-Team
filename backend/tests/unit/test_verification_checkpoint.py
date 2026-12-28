"""The verification checkpoint is keyed by ``(command, tree sha)``.

What this pins
--------------
The cross-verify step re-runs a task's ``test_command`` on a ladder of
budgets.  When the first rung times out, the next rung starts from
zero: every command runs again and every test node that already passed
runs again.  The checkpoint is what stops that — it remembers what an
earlier rung already finished, so the next rung spends its budget on
what is left.

The dangerous part of "remember what an earlier run finished" is not
the remembering; it is the **key**.  A result is only worth reusing
when it describes the same command on the same tree:

* the **command** — the text, verbatim.  A checkpoint never applies to
  a different command, and the command is never narrowed either;
* the **tree sha** — the HEAD of the tree the command ran against.  A
  different sha is different code, so every result the checkpoint
  holds describes code that is no longer there.

A checkpoint that cannot be trusted is worse than no checkpoint: it
would let a result from another tree, or a half-written record, count
as evidence.  So a damaged checkpoint is dropped **whole**, and a
checkpoint whose tree does not match is dropped **whole** too.

The lifecycle is just as strict: a checkpoint belongs to one upgrade
chain and goes when the chain ends, so the next chain — and the next
round instance — start with nothing to read.

What these tests hold in place
------------------------------
* a hit on ``(command, tree sha)`` reuses the finished command;
* a different tree sha → no reuse, the command runs again;
* a different command → no reuse;
* a missing or damaged checkpoint → dropped whole, everything runs
  again;
* the output log is **appended**, so a second attempt cannot erase
  what the first one produced;
* after the chain ends, the checkpoint is gone and the next chain does
  not read it;
* the per-node hook writes nothing at all when no checkpoint log is
  named — the default is silence;
* a checkpoint that cannot be written is skipped, and a disk that
  refuses one does not fail the verification;
* a plan directory that is empty or relative names no place for a
  checkpoint, so none is written anywhere;
* a command that cannot be narrowed within the flag limit runs whole;
* the vacuity gate reads the output of a **reused** command;
* the attempt numbers are 1-based and they are the ladder's;
* a child without a checkpoint does not inherit the parent's checkpoint
  variables.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import agent as agent_module  # noqa: E402
import verification_checkpoint  # noqa: E402
from agent import AutonomousAgent  # noqa: E402
from verification_checkpoint import (  # noqa: E402
    NODE_COMMAND_ENV,
    NODE_LOG_ENV,
    VerificationCheckpoint,
)


# ---------------------------------------------------------------------------
# Doubles
# ---------------------------------------------------------------------------


class _ScriptExhausted(BaseException):
    """Raised when the runner is called more often than the script allows."""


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

    def event_names(self) -> List[str]:
        return [e["event"] for e in self.events]

    def events_named(self, name: str) -> List[Dict[str, Any]]:
        return [e for e in self.events if e["event"] == name]


class _StubTask:
    """The two fields ``_cross_verify_test_result`` reads off a task."""

    def __init__(self, commands: List[str], project_dir: Path) -> None:
        self.id = "task-verification-checkpoint"
        self.project_dir = str(project_dir)
        self.test_commands = list(commands)
        self.test_command = self.test_commands[0] if self.test_commands else ""

    def get_test_commands(self) -> List[str]:
        return list(self.test_commands)


class _StubTaskManager:
    """The one thing the checkpoint root is derived from."""

    def __init__(self, tasks_file: Path) -> None:
        self.tasks_file = Path(tasks_file)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _git_repo(path: Path) -> Path:
    """A git repository with one commit — a tree to verify against."""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(path),
            "-c",
            "user.email=checkpoint@example.invalid",
            "-c",
            "user.name=checkpoint",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "initial",
        ],
        check=True,
    )
    return path


def _commit(path: Path, message: str) -> None:
    """A commit in the repository — a different tree."""
    subprocess.run(
        [
            "git",
            "-C",
            str(path),
            "-c",
            "user.email=checkpoint@example.invalid",
            "-c",
            "user.name=checkpoint",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            message,
        ],
        check=True,
    )


@pytest.fixture
def project_dir(tmp_path: Path) -> Path:
    """A tree with a sha — the half of the key that names the code."""
    return _git_repo(tmp_path / "project")


@pytest.fixture
def plan_dir(tmp_path: Path) -> Path:
    """The plan directory the checkpoints live under.

    It is a **sibling** of the tree, not a directory inside it: a
    checkpoint written into the verified tree would be a change to the
    very thing the verification is a statement about.
    """
    directory = tmp_path / "plan"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "tasks.json").write_text("{}", encoding="utf-8")
    return directory


def _make_agent(logger: Any, project_dir: Path, plan_dir: Path) -> AutonomousAgent:
    """An ``AutonomousAgent`` with only the fields this method touches."""
    stub = object.__new__(AutonomousAgent)
    stub.logger = logger
    stub.project_dir = Path(project_dir)
    stub.task_manager = _StubTaskManager(plan_dir / "tasks.json")
    return stub


def _install_runner(
    monkeypatch: pytest.MonkeyPatch,
    script: List[Any],
    after_call: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    """Replace ``agent.run_bounded`` with a scripted one.

    ``after_call`` is called with the number of the call that just
    finished — the test uses it to change the tree between two rungs.

    A script entry is an exit code, the string ``"timeout"``, or a
    ``{"returncode": ..., "stdout": ..., "stderr": ...}`` mapping: the
    mapping is how a test gives a command an output of its own.
    """
    calls: List[Dict[str, Any]] = []

    def _fake_run_bounded(cmd: Any, **kwargs: Any) -> subprocess.CompletedProcess:
        calls.append({"cmd": cmd, "timeout": kwargs.get("timeout")})
        if len(calls) > len(script):
            raise _ScriptExhausted(
                f"the runner was called {len(calls)} times but the script "
                f"only describes {len(script)} calls"
            )
        if after_call is not None:
            after_call(len(calls))
        outcome = script[len(calls) - 1]
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(
                cmd=cmd, timeout=kwargs.get("timeout")
            )
        stdout = "1 passed in 0.01s"
        stderr = ""
        if isinstance(outcome, dict):
            returncode = int(outcome.get("returncode", 0))
            stdout = str(outcome.get("stdout", stdout))
            stderr = str(outcome.get("stderr", stderr))
        else:
            returncode = int(outcome)
        return subprocess.CompletedProcess(
            args=cmd, returncode=returncode, stdout=stdout, stderr=stderr
        )

    monkeypatch.setattr(agent_module, "run_bounded", _fake_run_bounded)
    return calls


def _verify(agent: AutonomousAgent, task: _StubTask):
    return agent._cross_verify_test_result(
        task=task,
        ai_claimed_passed=False,
        ai_reason="",
        coder_response="",
    )


# ---------------------------------------------------------------------------
# The key: a hit reuses, a miss does not
# ---------------------------------------------------------------------------


def test_a_hit_on_the_key_reuses_the_finished_command(
    monkeypatch, project_dir, plan_dir
):
    """A command that already passed is not run again on the next rung.

    The first command passes, the second runs out of budget, so the
    ladder escalates — and the escalation does not re-run the command
    that already produced its answer.
    """
    monkeypatch.delenv("PDT_CROSS_VERIFY_TIMEOUT_SEC", raising=False)
    monkeypatch.delenv("PDT_CROSS_VERIFY_HEAVY_TIMEOUT_SEC", raising=False)
    calls = _install_runner(monkeypatch, [0, "timeout", 0])

    logger = _RecordingLogger()
    agent = _make_agent(logger, project_dir, plan_dir)
    task = _StubTask(
        ["pytest tests/unit/test_a.py -q", "pytest tests/unit/test_b.py -q"],
        project_dir,
    )

    passed, reason = _verify(agent, task)

    assert passed is True, reason
    assert [call["cmd"] for call in calls] == [
        "pytest tests/unit/test_a.py -q",
        "pytest tests/unit/test_b.py -q",
        "pytest tests/unit/test_b.py -q",
    ], "the command that already passed must not run a second time"


def test_a_miss_on_the_command_runs_it_whole(monkeypatch, project_dir, plan_dir):
    """A checkpoint entry is only ever used for its own command.

    The checkpoint of the first command says nothing about the second
    one, so the second one runs from the beginning.
    """
    monkeypatch.delenv("PDT_CROSS_VERIFY_TIMEOUT_SEC", raising=False)
    monkeypatch.delenv("PDT_CROSS_VERIFY_HEAVY_TIMEOUT_SEC", raising=False)
    calls = _install_runner(monkeypatch, [0, "timeout", 0])

    logger = _RecordingLogger()
    agent = _make_agent(logger, project_dir, plan_dir)
    task = _StubTask(
        ["pytest tests/unit/test_a.py -q", "pytest tests/unit/test_b.py -q"],
        project_dir,
    )

    _verify(agent, task)

    ran = [call["cmd"] for call in calls]
    assert ran.count("pytest tests/unit/test_b.py -q") == 2, ran


def test_a_different_tree_is_not_reused(monkeypatch, project_dir, plan_dir):
    """A tree that changed between two rungs invalidates the checkpoint.

    The checkpoint describes the code the first rung ran against.  A
    commit in between means the code is not that code any more, so
    nothing the checkpoint holds may be believed — every command runs
    again.
    """
    monkeypatch.delenv("PDT_CROSS_VERIFY_TIMEOUT_SEC", raising=False)
    monkeypatch.delenv("PDT_CROSS_VERIFY_HEAVY_TIMEOUT_SEC", raising=False)

    def _commit_after_first_call(count: int) -> None:
        if count == 2:
            _commit(project_dir, "the tree moved")

    calls = _install_runner(
        monkeypatch, [0, "timeout", 0, 0], after_call=_commit_after_first_call
    )

    logger = _RecordingLogger()
    agent = _make_agent(logger, project_dir, plan_dir)
    task = _StubTask(
        ["pytest tests/unit/test_a.py -q", "pytest tests/unit/test_b.py -q"],
        project_dir,
    )

    _verify(agent, task)

    ran = [call["cmd"] for call in calls]
    assert ran.count("pytest tests/unit/test_a.py -q") == 2, (
        "a checkpoint written against another tree must not be reused"
    )


# ---------------------------------------------------------------------------
# A checkpoint that cannot be trusted
# ---------------------------------------------------------------------------


def test_a_checkpoint_of_another_tree_is_dropped_whole(tmp_path):
    """The tree sha is part of the read, not only of the write."""
    directory = tmp_path / "chain"
    checkpoint = VerificationCheckpoint(directory, "sha-one")
    checkpoint.record_command(
        "pytest tests/unit/test_a.py -q", attempt=1, exit_code=0, timed_out=False
    )

    other = VerificationCheckpoint(directory, "sha-two")
    state = other.load()

    assert state.stale is True
    assert state.records == {}
    assert not (directory / "progress.jsonl").exists()


def test_a_checkpoint_without_a_known_tree_is_dropped_whole(tmp_path):
    """A tree whose sha cannot be read names no tree — nothing is reused."""
    directory = tmp_path / "chain"
    checkpoint = VerificationCheckpoint(directory, "sha-one")
    checkpoint.record_command(
        "pytest tests/unit/test_a.py -q", attempt=1, exit_code=0, timed_out=False
    )

    unknown = VerificationCheckpoint(directory, "")
    state = unknown.load()

    assert state.stale is True
    assert state.records == {}
    assert not (directory / "progress.jsonl").exists()


def test_a_tree_that_stops_having_a_sha_reuses_nothing(
    monkeypatch, project_dir, plan_dir
):
    """A sha that cannot be read on the second rung invalidates the first.

    The checkpoint was written against a tree that could be named.  When
    the next rung cannot name the tree any more, there is nothing to
    compare the stored rows against — so the answer is the same as a
    tree that changed: nothing may be reused.
    """
    monkeypatch.delenv("PDT_CROSS_VERIFY_TIMEOUT_SEC", raising=False)
    monkeypatch.delenv("PDT_CROSS_VERIFY_HEAVY_TIMEOUT_SEC", raising=False)
    calls = _install_runner(monkeypatch, [0, "timeout", 0, 0])

    import verification_lineage

    real_current_head = verification_lineage.current_head
    state = {"calls": 0}

    def _sometimes_unknown(repo_root):
        state["calls"] += 1
        if state["calls"] > 2:
            return None
        return real_current_head(repo_root)

    monkeypatch.setattr(verification_lineage, "current_head", _sometimes_unknown)

    logger = _RecordingLogger()
    agent = _make_agent(logger, project_dir, plan_dir)
    task = _StubTask(
        ["pytest tests/unit/test_a.py -q", "pytest tests/unit/test_b.py -q"],
        project_dir,
    )

    _verify(agent, task)

    ran = [call["cmd"] for call in calls]
    assert ran.count("pytest tests/unit/test_a.py -q") == 2, (
        "nothing may be reused when the tree cannot be named: {0}".format(ran)
    )


def test_a_record_of_another_command_is_never_found(tmp_path):
    """The command text is half of the key."""
    checkpoint = VerificationCheckpoint(tmp_path / "chain", "sha-one")
    checkpoint.record_command(
        "pytest tests/unit/test_a.py -q", attempt=1, exit_code=0, timed_out=False
    )

    state = checkpoint.load()

    assert state.record_for("pytest tests/unit/test_a.py -q") is not None
    assert state.record_for("pytest tests/unit/test_b.py -q") is None


def test_a_truncated_progress_file_drops_the_whole_checkpoint(tmp_path):
    """A file that ends in the middle of a line cannot be believed."""
    directory = tmp_path / "chain"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "progress.jsonl").write_text(
        '{"command": "pytest tests/unit/test_a.py -q", "tree_sha": "sha-one", '
        '"attempt": 1, "exit_code": 0, "timed_out": false, "completed": true, '
        '"output_path": "", "output_offset": 0, "output_length": 0, '
        '"timestamp": 1.0}\n'
        '{"command": "pytest tests/unit/test_b.py -q", "tree_sha": "sha-on',
        encoding="utf-8",
    )

    checkpoint = VerificationCheckpoint(directory, "sha-one")
    state = checkpoint.load()

    assert state.corrupt is True
    assert state.records == {}
    assert not (directory / "progress.jsonl").exists()


def test_an_illegal_line_drops_the_whole_checkpoint(tmp_path):
    """A line that is not JSON at all drops the whole checkpoint."""
    directory = tmp_path / "chain"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "progress.jsonl").write_text(
        '{"command": "pytest tests/unit/test_a.py -q", "tree_sha": "sha-one", '
        '"attempt": 1, "exit_code": 0, "timed_out": false}\n'
        "this is not json\n",
        encoding="utf-8",
    )

    checkpoint = VerificationCheckpoint(directory, "sha-one")
    state = checkpoint.load()

    assert state.corrupt is True
    assert state.records == {}


def test_a_damaged_node_file_drops_the_whole_checkpoint(tmp_path):
    """The node results are part of the checkpoint, so damage to them counts."""
    directory = tmp_path / "chain"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "progress.jsonl").write_text("", encoding="utf-8")
    (directory / "nodes.jsonl").write_text("{oops\n", encoding="utf-8")

    checkpoint = VerificationCheckpoint(directory, "sha-one")
    state = checkpoint.load()

    assert state.corrupt is True
    assert not (directory / "nodes.jsonl").exists()


def test_a_missing_checkpoint_is_not_damage(tmp_path):
    """Nothing on disk yet is a chain that has not written anything."""
    checkpoint = VerificationCheckpoint(tmp_path / "chain", "sha-one")
    state = checkpoint.load()

    assert state.corrupt is False
    assert state.stale is False
    assert state.records == {}


# ---------------------------------------------------------------------------
# The output log is appended, never overwritten
# ---------------------------------------------------------------------------


def test_the_output_log_keeps_the_earlier_attempt(tmp_path):
    """A second attempt cannot erase what the first one produced."""
    checkpoint = VerificationCheckpoint(tmp_path / "chain", "sha-one")
    first = checkpoint.record_command(
        "pytest tests/unit/test_a.py -q",
        attempt=1,
        exit_code=None,
        timed_out=True,
        output="the first attempt got this far",
    )
    second = checkpoint.record_command(
        "pytest tests/unit/test_a.py -q",
        attempt=2,
        exit_code=0,
        timed_out=False,
        output="the second attempt finished",
    )

    assert checkpoint.read_output(first) == "the first attempt got this far"
    assert checkpoint.read_output(second) == "the second attempt finished"

    whole = (tmp_path / "chain" / "output.log").read_text(encoding="utf-8")
    assert "the first attempt got this far" in whole
    assert "the second attempt finished" in whole


def test_the_progress_rows_keep_both_attempts(tmp_path):
    """Every attempt is a row of its own."""
    checkpoint = VerificationCheckpoint(tmp_path / "chain", "sha-one")
    checkpoint.record_command(
        "pytest tests/unit/test_a.py -q",
        attempt=1,
        exit_code=None,
        timed_out=True,
    )
    checkpoint.record_command(
        "pytest tests/unit/test_a.py -q", attempt=2, exit_code=0, timed_out=False
    )

    rows = [
        json.loads(line)
        for line in (tmp_path / "chain" / "progress.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]

    assert [row["attempt"] for row in rows] == [1, 2]
    assert rows[0]["timed_out"] is True
    assert rows[1]["exit_code"] == 0


# ---------------------------------------------------------------------------
# The lifecycle
# ---------------------------------------------------------------------------


def test_the_checkpoint_is_removed_when_the_chain_ends(
    monkeypatch, project_dir, plan_dir
):
    """The chain's checkpoint goes with the chain."""
    monkeypatch.delenv("PDT_CROSS_VERIFY_TIMEOUT_SEC", raising=False)
    monkeypatch.delenv("PDT_CROSS_VERIFY_HEAVY_TIMEOUT_SEC", raising=False)
    _install_runner(monkeypatch, ["timeout", "timeout", "timeout"])

    logger = _RecordingLogger()
    agent = _make_agent(logger, project_dir, plan_dir)
    task = _StubTask(["pytest tests/unit/test_a.py -q"], project_dir)

    _verify(agent, task)

    root = plan_dir / "verification_checkpoints"
    leftovers = list(root.iterdir()) if root.exists() else []
    assert leftovers == [], "the checkpoint of a finished chain must be removed"


def test_the_next_chain_does_not_read_the_previous_one(
    monkeypatch, project_dir, plan_dir
):
    """The next chain starts with nothing to read.

    The first chain ends on a timeout with a checkpoint full of what it
    had finished; the second chain must not inherit any of it.
    """
    monkeypatch.delenv("PDT_CROSS_VERIFY_TIMEOUT_SEC", raising=False)
    monkeypatch.delenv("PDT_CROSS_VERIFY_HEAVY_TIMEOUT_SEC", raising=False)
    calls = _install_runner(monkeypatch, ["timeout", "timeout", "timeout"])

    logger = _RecordingLogger()
    agent = _make_agent(logger, project_dir, plan_dir)
    task = _StubTask(["pytest tests/unit/test_a.py -q"], project_dir)

    _verify(agent, task)
    first_chain = len(calls)

    calls.clear()
    _verify(agent, task)

    assert len(calls) == 3, (
        "the second chain must run the command on every rung of its own "
        "ladder, and reuse nothing of the first chain's"
    )
    assert first_chain == 3


# ---------------------------------------------------------------------------
# The per-node hook
# ---------------------------------------------------------------------------


class _FakeReport:
    """The part of a pytest report the hook reads."""

    def __init__(self, nodeid: str, outcome: str, when: str = "call") -> None:
        self.nodeid = nodeid
        self.outcome = outcome
        self.when = when
        self.duration = 0.01


def test_the_node_hook_writes_nothing_when_no_log_is_named(tmp_path, monkeypatch):
    """The default is silence: no environment variable, no file."""
    monkeypatch.delenv(NODE_LOG_ENV, raising=False)
    monkeypatch.delenv(NODE_COMMAND_ENV, raising=False)

    target = tmp_path / "nodes.jsonl"
    assert verification_checkpoint.record_pytest_report(
        _FakeReport("tests/unit/test_a.py::test_one", "passed")
    ) is None
    assert not target.exists()
    assert list(tmp_path.iterdir()) == []


def test_the_node_hook_appends_a_row_when_a_log_is_named(tmp_path, monkeypatch):
    """With a log named, every finished node is one appended row."""
    target = tmp_path / "nodes.jsonl"
    monkeypatch.setenv(NODE_LOG_ENV, str(target))
    monkeypatch.setenv(NODE_COMMAND_ENV, "pytest tests/unit/test_a.py -q")

    verification_checkpoint.record_pytest_report(
        _FakeReport("tests/unit/test_a.py::test_one", "passed")
    )
    verification_checkpoint.record_pytest_report(
        _FakeReport("tests/unit/test_a.py::test_two", "failed")
    )

    rows = [
        json.loads(line)
        for line in target.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert [row["nodeid"] for row in rows] == [
        "tests/unit/test_a.py::test_one",
        "tests/unit/test_a.py::test_two",
    ]
    assert [row["status"] for row in rows] == ["passed", "failed"]
    assert rows[0]["command"] == "pytest tests/unit/test_a.py -q"
    assert rows[0]["timestamp"] > 0


def test_the_node_hook_ignores_the_setup_and_teardown_phases(tmp_path, monkeypatch):
    """A setup error is not a test that ran, and a teardown error is not a
    test that failed — so neither is recorded as one."""
    target = tmp_path / "nodes.jsonl"
    monkeypatch.setenv(NODE_LOG_ENV, str(target))

    verification_checkpoint.record_pytest_report(
        _FakeReport("tests/unit/test_a.py::test_one", "passed", when="setup")
    )
    verification_checkpoint.record_pytest_report(
        _FakeReport("tests/unit/test_a.py::test_one", "passed", when="teardown")
    )

    assert not target.exists()


def test_the_test_suite_conftest_carries_the_hook():
    """The framework's own pytest run is wired to the same protocol.

    The hook has to be a **module-level** function in
    ``backend/tests/conftest.py`` for pytest to call it, and it has to
    delegate to the shared writer, so that a project whose own pytest
    runs are the ones being checkpointed speaks the same protocol.
    """
    source = (BACKEND_DIR / "tests" / "conftest.py").read_text(encoding="utf-8")
    tree = ast.parse(source)

    hooks = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "pytest_runtest_logreport"
    ]
    assert len(hooks) == 1, "the conftest must define exactly one such hook"
    assert hooks[0].args.args and hooks[0].args.args[0].arg == "report"


# ---------------------------------------------------------------------------
# Where the checkpoint may live
# ---------------------------------------------------------------------------


def test_no_checkpoint_without_a_plan_directory(project_dir, tmp_path, monkeypatch):
    """Without a plan directory there is nowhere to put one.

    The empty plan directory used to pass the guard: ``Path("")`` is
    the current directory, and ``str(Path(""))`` is ``"."`` — which is
    a truthy string.  The checkpoint was then written into the working
    directory of the process, which is not the plan directory and is
    not anywhere the plan is supposed to own.

    The test therefore says **where** the process is: the working
    directory is a temporary one, and no checkpoint may appear in it.
    """
    monkeypatch.delenv("PDT_CROSS_VERIFY_TIMEOUT_SEC", raising=False)
    monkeypatch.delenv("PDT_CROSS_VERIFY_HEAVY_TIMEOUT_SEC", raising=False)
    calls = _install_runner(monkeypatch, ["timeout", "timeout", "timeout"])

    monkeypatch.chdir(tmp_path)

    logger = _RecordingLogger()
    agent = _make_agent(logger, project_dir, project_dir)
    agent.task_manager = _StubTaskManager(Path(""))
    task = _StubTask(["pytest tests/unit/test_a.py -q"], project_dir)

    _verify(agent, task)

    assert len(calls) == 3, "the verification runs exactly as it did before"
    assert not (tmp_path / "verification_checkpoints").exists(), (
        "a checkpoint must not be written into the working directory"
    )


def test_no_checkpoint_for_a_relative_plan_directory(project_dir, tmp_path, monkeypatch):
    """A relative plan path names no directory until it is resolved.

    The plan directory of a running plan is an absolute path — the
    framework resolves it once, when the plan is loaded.  A relative
    one names a different directory depending on where the process was
    started, so it is not a place a checkpoint may be written to.
    """
    monkeypatch.delenv("PDT_CROSS_VERIFY_TIMEOUT_SEC", raising=False)
    monkeypatch.delenv("PDT_CROSS_VERIFY_HEAVY_TIMEOUT_SEC", raising=False)
    calls = _install_runner(monkeypatch, ["timeout", "timeout", "timeout"])

    monkeypatch.chdir(tmp_path)

    logger = _RecordingLogger()
    agent = _make_agent(logger, project_dir, project_dir)
    agent.task_manager = _StubTaskManager(Path("plan") / "tasks.json")
    task = _StubTask(["pytest tests/unit/test_a.py -q"], project_dir)

    _verify(agent, task)

    assert len(calls) == 3, "the verification runs exactly as it did before"
    assert not (tmp_path / "plan").exists(), (
        "a checkpoint must not be written under a relative plan path"
    )
    assert not (tmp_path / "verification_checkpoints").exists()


def test_no_checkpoint_when_the_tree_has_no_sha(tmp_path, plan_dir, monkeypatch):
    """A tree whose sha cannot be read has no key, so it has no checkpoint."""
    monkeypatch.delenv("PDT_CROSS_VERIFY_TIMEOUT_SEC", raising=False)
    monkeypatch.delenv("PDT_CROSS_VERIFY_HEAVY_TIMEOUT_SEC", raising=False)
    calls = _install_runner(monkeypatch, ["timeout", "timeout", "timeout"])

    plain_tree = tmp_path / "not-a-repo"
    plain_tree.mkdir()

    logger = _RecordingLogger()
    agent = _make_agent(logger, plain_tree, plan_dir)
    task = _StubTask(["pytest tests/unit/test_a.py -q"], plain_tree)

    _verify(agent, task)

    assert len(calls) == 3
    root = plan_dir / "verification_checkpoints"
    leftovers = list(root.iterdir()) if root.exists() else []
    assert leftovers == []


def test_a_checkpoint_written_into_the_verified_tree_is_refused(
    tmp_path, monkeypatch
):
    """A checkpoint inside the tree would change the thing being measured.

    The plan directory here sits inside the tree and the tree does not
    ignore it, so there is nowhere safe to put the checkpoint and the
    verification runs without one.
    """
    tree = _git_repo(tmp_path / "project")
    inner_plan = tree / "verification_state" / "demo"
    inner_plan.mkdir(parents=True)
    (inner_plan / "tasks.json").write_text("{}", encoding="utf-8")

    monkeypatch.delenv("PDT_CROSS_VERIFY_TIMEOUT_SEC", raising=False)
    monkeypatch.delenv("PDT_CROSS_VERIFY_HEAVY_TIMEOUT_SEC", raising=False)
    calls = _install_runner(monkeypatch, ["timeout", "timeout", "timeout"])

    logger = _RecordingLogger()
    agent = _make_agent(logger, tree, inner_plan)
    task = _StubTask(["pytest tests/unit/test_a.py -q"], tree)

    _verify(agent, task)

    assert len(calls) == 3
    assert not (inner_plan / "verification_checkpoints").exists()


def test_a_checkpoint_in_an_ignored_plan_directory_is_allowed(
    tmp_path, monkeypatch
):
    """A plan directory the tree ignores does not dirty the tree."""
    tree = _git_repo(tmp_path / "project")
    (tree / ".gitignore").write_text("verification_state/\n", encoding="utf-8")
    inner_plan = tree / "verification_state" / "demo"
    inner_plan.mkdir(parents=True)
    (inner_plan / "tasks.json").write_text("{}", encoding="utf-8")

    monkeypatch.delenv("PDT_CROSS_VERIFY_TIMEOUT_SEC", raising=False)
    monkeypatch.delenv("PDT_CROSS_VERIFY_HEAVY_TIMEOUT_SEC", raising=False)
    _install_runner(monkeypatch, ["timeout", "timeout", "timeout"])

    logger = _RecordingLogger()
    agent = _make_agent(logger, tree, inner_plan)
    task = _StubTask(["pytest tests/unit/test_a.py -q"], tree)

    _verify(agent, task)

    root = inner_plan / "verification_checkpoints"
    assert root.exists(), "an ignored plan directory may hold the checkpoint"
    assert list(root.iterdir()) == [], "and it is removed when the chain ends"


# ---------------------------------------------------------------------------
# A checkpoint that cannot be written
# ---------------------------------------------------------------------------


def test_a_checkpoint_that_cannot_be_written_is_skipped(tmp_path):
    """A checkpoint that cannot be written is skipped, not raised.

    The directory of the checkpoint is a file here, so every write to
    it fails.  The failure is a fact about the disk, not about the code
    under test, and it must not travel out of the checkpoint.
    """
    directory = tmp_path / "chain"
    directory.write_text("this is a file, not a directory", encoding="utf-8")

    checkpoint = VerificationCheckpoint(directory, "sha-one")
    record = checkpoint.record_command(
        "pytest tests/unit/test_a.py -q", attempt=1, exit_code=0, timed_out=False
    )

    assert record is None, "an attempt that could not be recorded is not recorded"


def test_a_checkpoint_that_cannot_be_written_does_not_break_the_verification(
    monkeypatch, project_dir, plan_dir
):
    """A disk that refuses the checkpoint must not fail the verification.

    The checkpoint is what remembers the work an earlier rung finished.
    A disk that cannot take it is not evidence about the code, so the
    verification has to go on exactly as it went before the checkpoint
    existed: every rung runs every command again, and the verdict is
    the verdict the chain always reaches.
    """
    monkeypatch.delenv("PDT_CROSS_VERIFY_TIMEOUT_SEC", raising=False)
    monkeypatch.delenv("PDT_CROSS_VERIFY_HEAVY_TIMEOUT_SEC", raising=False)
    calls = _install_runner(monkeypatch, [0, "timeout", 0, 0])

    def _refuse(self, *args: Any, **kwargs: Any) -> Any:
        raise OSError("simulated disk full")

    monkeypatch.setattr(
        verification_checkpoint.VerificationCheckpoint,
        "record_command",
        _refuse,
    )

    logger = _RecordingLogger()
    agent = _make_agent(logger, project_dir, plan_dir)
    task = _StubTask(
        ["pytest tests/unit/test_a.py -q", "pytest tests/unit/test_b.py -q"],
        project_dir,
    )

    passed, reason = _verify(agent, task)

    assert passed is True, reason
    assert len(calls) == 4, (
        "without a checkpoint nothing is reused, so every rung runs every "
        "command again: {0}".format(calls)
    )


# ---------------------------------------------------------------------------
# A command that cannot be narrowed
# ---------------------------------------------------------------------------


def test_a_command_with_too_many_finished_nodes_is_not_narrowed():
    """A command whose flags would be too long runs whole.

    The flags are appended to the command text, and the text is handed
    to a shell: a suite with thousands of finished nodes would produce
    a command the operating system refuses to start, and a runner that
    cannot start is a runner error — which reads as a failed
    verification rather than as a command that was too long.  A command
    that cannot be narrowed within the limit is not narrowed at all.
    """
    command = "pytest tests/unit -q"
    node = "tests/unit/test_a.py::test_case"

    narrowed = verification_checkpoint.narrow_to_pending_nodes(command, [node])
    assert narrowed is not None, "a few finished nodes still narrow the command"

    many = [
        "tests/unit/test_{0}.py::test_case_{0}".format(index)
        for index in range(5000)
    ]
    flags = " ".join("--deselect {0}".format(item) for item in many)
    assert len(flags) > verification_checkpoint.MAX_NARROW_FLAG_CHARS, (
        "the flags of this many nodes are past the limit"
    )

    assert verification_checkpoint.narrow_to_pending_nodes(command, many) is None, (
        "a command that is too long to narrow must run whole"
    )


def test_a_narrowed_run_that_could_not_start_runs_whole(
    monkeypatch, project_dir, plan_dir
):
    """A narrowed command the runner could not start runs whole.

    The flags that skip the finished nodes are appended to the command
    text, and the text is handed to a shell: a command too long for the
    operating system cannot start at all.  A runner that could not
    start it says nothing about the code — so the whole command runs
    again, unnarrowed, which is the answer a run without a checkpoint
    would have given.
    """
    monkeypatch.delenv("PDT_CROSS_VERIFY_TIMEOUT_SEC", raising=False)
    monkeypatch.delenv("PDT_CROSS_VERIFY_HEAVY_TIMEOUT_SEC", raising=False)

    # One node is known to have passed, so the command is narrowed.
    monkeypatch.setattr(
        verification_checkpoint.VerificationCheckpoint,
        "passed_nodes",
        lambda self, command: ["tests/unit/test_a.py::test_one"],
    )

    command = "pytest tests/unit/test_a.py -q"
    calls: List[Dict[str, Any]] = []

    def _fake_run_bounded(cmd: Any, **kwargs: Any) -> subprocess.CompletedProcess:
        calls.append({"cmd": cmd, "timeout": kwargs.get("timeout")})
        if "--deselect" in str(cmd):
            raise OSError("argument list too long")
        return subprocess.CompletedProcess(
            args=cmd, returncode=0, stdout="1 passed in 0.01s", stderr=""
        )

    monkeypatch.setattr(agent_module, "run_bounded", _fake_run_bounded)

    logger = _RecordingLogger()
    agent = _make_agent(logger, project_dir, plan_dir)
    task = _StubTask([command], project_dir)

    passed, reason = _verify(agent, task)

    assert passed is True, reason
    assert len(calls) == 2, calls
    assert "--deselect" in calls[0]["cmd"], calls[0]["cmd"]
    assert calls[1]["cmd"] == command, calls[1]["cmd"]


# ---------------------------------------------------------------------------
# The vacuity gate reads the output of a reused command
# ---------------------------------------------------------------------------


def test_the_vacuity_gate_reads_the_output_of_a_reused_command(
    monkeypatch, project_dir, plan_dir
):
    """A reused command's output counts towards the vacuity gate.

    The gate asks whether the run that produced the verdict really ran
    any test.  A command that was **reused** — that an earlier rung
    finished and that this rung therefore did not run — still produced
    output, and that output is part of the union the gate reads.  A
    reused command that ran no tests must not become a PASSED verdict
    by being reused.
    """
    monkeypatch.delenv("PDT_CROSS_VERIFY_TIMEOUT_SEC", raising=False)
    monkeypatch.delenv("PDT_CROSS_VERIFY_HEAVY_TIMEOUT_SEC", raising=False)

    vacuous = {
        "returncode": 0,
        "stdout": "collected 0 items\n\nno tests ran in 0.01s\n",
        "stderr": "",
    }
    # The second command says nothing a reader can count as a test:
    # no zero signature, and no positive evidence either.
    quiet = {"returncode": 0, "stdout": "nothing to report\n", "stderr": ""}
    calls = _install_runner(monkeypatch, [vacuous, "timeout", quiet])

    logger = _RecordingLogger()
    agent = _make_agent(logger, project_dir, plan_dir)
    task = _StubTask(
        ["pytest tests/unit/test_a.py -q", "pytest tests/unit/test_b.py -q"],
        project_dir,
    )

    passed, reason = _verify(agent, task)

    assert passed is False, "a run that executed no tests must not pass"
    assert "ran no tests" in reason, reason
    assert "vacuous_pass" in reason, reason

    ran = [call["cmd"] for call in calls]
    assert ran.count("pytest tests/unit/test_a.py -q") == 1, (
        "the command whose output the gate reads must be the reused one: "
        "{0}".format(ran)
    )
    assert ran.count("pytest tests/unit/test_b.py -q") == 2, ran


# ---------------------------------------------------------------------------
# The attempt numbers
# ---------------------------------------------------------------------------


def _progress_rows(plan_dir: Path) -> List[Dict[str, Any]]:
    """The rows the chain recorded, in the order they were written."""
    root = plan_dir / "verification_checkpoints"
    rows: List[Dict[str, Any]] = []
    chains = sorted(root.iterdir()) if root.exists() else []
    for chain in chains:
        progress = chain / "progress.jsonl"
        if not progress.exists():
            continue
        for line in progress.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
    return rows


def test_the_attempt_numbers_are_one_based_and_match_the_ladder(
    monkeypatch, project_dir, plan_dir
):
    """The chain's attempt numbers are 1-based, and they are the ladder's.

    This path does **not** emit a ``command_timed`` fact: the fact
    writer belongs to the verification-worker path, and the cross-verify
    chain has no round fact context of its own.  The attempt number is
    therefore asserted where this path does record it — in the
    checkpoint's ``progress.jsonl`` and in the cross-verify events —
    and it is the same numbering the ``command_timed`` fact uses
    (``verification_worker`` clamps it to ``max(1, ...)``).

    The heavy lane's ladder is 1800 → 3600: the first attempt spends
    1800 seconds, the second 3600, and they are attempts 1 and 2.
    """
    monkeypatch.delenv("PDT_CROSS_VERIFY_TIMEOUT_SEC", raising=False)
    monkeypatch.delenv("PDT_CROSS_VERIFY_HEAVY_TIMEOUT_SEC", raising=False)
    calls = _install_runner(monkeypatch, ["timeout", "timeout", "timeout"])

    # The checkpoint is kept, so that what it recorded can be read.
    monkeypatch.setattr(
        verification_checkpoint.VerificationCheckpoint,
        "cleanup",
        lambda self: None,
    )

    logger = _RecordingLogger()
    agent = _make_agent(logger, project_dir, plan_dir)
    task = _StubTask(["pytest tests/unit -q"], project_dir)

    _verify(agent, task)

    assert [call["timeout"] for call in calls] == [1800, 3600], calls
    assert len(calls) == 2, "the heavy lane's ladder has two rungs"

    rows = _progress_rows(plan_dir)
    assert [row["attempt"] for row in rows] == [1, 2], rows
    assert [row["timed_out"] for row in rows] == [True, True], rows

    reverifies = logger.events_named("test_cross_verify_reverify")
    assert len(reverifies) == 1, logger.event_names()
    assert reverifies[0]["data"]["attempt"] == 1, reverifies[0]["data"]
    assert reverifies[0]["data"]["timeout_used"] == 1800, reverifies[0]["data"]
    assert reverifies[0]["data"]["next_timeout"] == 3600, reverifies[0]["data"]

    inconclusive = logger.events_named("test_cross_verify_inconclusive")
    assert len(inconclusive) == 1, logger.event_names()
    assert inconclusive[0]["data"]["attempts"] == 2, inconclusive[0]["data"]
    assert inconclusive[0]["data"]["budget_ladder"] == [1800, 3600], (
        inconclusive[0]["data"]
    )


# ---------------------------------------------------------------------------
# The environment of the verification command
# ---------------------------------------------------------------------------


def test_the_child_environment_does_not_inherit_a_stale_checkpoint_log(
    project_dir, plan_dir, monkeypatch
):
    """Without a checkpoint the child must not write into the parent's log.

    The two variables name the log of the process that started this
    one.  A child that inherited them would append its own node
    results to a log that belongs to somebody else, under a command
    that is not its own — and the next rung would then believe nodes
    it never ran.
    """
    monkeypatch.setenv(NODE_LOG_ENV, "/tmp/stale-nodes.jsonl")
    monkeypatch.setenv(NODE_COMMAND_ENV, "pytest tests/unit/test_a.py -q")

    agent = _make_agent(_RecordingLogger(), project_dir, plan_dir)

    env = agent._verification_child_env(None, "pytest tests/unit/test_a.py -q")

    assert NODE_LOG_ENV not in env, (
        "a child without a checkpoint must not append to a log it does not own"
    )
    assert NODE_COMMAND_ENV not in env


def test_the_child_environment_names_the_checkpoint_when_there_is_one(
    project_dir, plan_dir, monkeypatch
):
    """With a checkpoint the child is told where to report its nodes."""
    monkeypatch.delenv(NODE_LOG_ENV, raising=False)
    monkeypatch.delenv(NODE_COMMAND_ENV, raising=False)

    agent = _make_agent(_RecordingLogger(), project_dir, plan_dir)
    checkpoint = VerificationCheckpoint(plan_dir / "chain", "sha-one")

    env = agent._verification_child_env(
        checkpoint, "pytest tests/unit/test_a.py -q"
    )

    assert env[NODE_LOG_ENV] == str(checkpoint.nodes_path)
    assert env[NODE_COMMAND_ENV] == "pytest tests/unit/test_a.py -q"
