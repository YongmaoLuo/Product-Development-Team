"""The upgrade chain resumes: a timeout does not throw the work away.

The defect this pins
--------------------
The cross-verify step runs a task's ``test_command`` on a ladder of
budgets.  When the first rung times out, the next rung used to start
from zero: every command ran again, and every test node that had
already passed ran again.  The work the first rung finished was thrown
away, and the only thing the second rung learned from it was "it did
not finish".

The checkpoint (``backend/verification_checkpoint.py``) is what stops
that.  These tests use **real subprocesses** and **real timeouts** —
a mocked runner could not show that a killed child leaves behind the
results it had already produced, which is the whole point.

What these tests hold in place
------------------------------
1. **The differential**: the same command, run once with a budget big
   enough and once with a budget that runs out, reaches the **same
   verdict**.  The resumed path is not a different judgement; it is
   the same judgement with less work.
2. **The resume really resumes**: the command that already passed is
   not run again, and the nodes that already passed are not run again.
3. **A partial pass never covers a failure**: the first command passes
   and the second one does not; the second attempt runs only the
   second command, and the verdict is still FAILED.
4. **The command text is not narrowed**: the checkpoint is keyed by the
   original command, and the command it records is the original one —
   the flags that skip the finished nodes are appended to the run, not
   written into the identity of the work.
5. **The command names an interpreter that has pytest**: the command
   runs the interpreter that is running *this* test, not whatever
   ``python`` the machine's ``PATH`` happens to offer.  A bare
   ``python`` names the hosted toolchain's interpreter on a CI runner,
   and that one has no pytest in it — so the command would die with
   "No module named pytest" and the environment would be reported as a
   failure of the test.

The budgets are shrunk to seconds through
``PDT_CROSS_VERIFY_TIMEOUT_SEC`` / ``PDT_CROSS_VERIFY_HEAVY_TIMEOUT_SEC``
— the real ladder runs 1800 → 3600 seconds, and a test suite that
waited for those would be a test suite nobody runs.
"""

from __future__ import annotations

import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import agent as agent_module  # noqa: E402
import verification_checkpoint  # noqa: E402
from agent import AutonomousAgent  # noqa: E402


#: How long the slow test sleeps.  It has to be longer than the first
#: rung's budget (so that it is what gets killed) and shorter than the
#: second rung's (so that the resume finishes it).
SLOW_SLEEP_SEC = 3.0


#: The interpreter that runs THIS test — quoted for the shell.
#:
#: The command the verification runs has to name an interpreter that HAS
#: pytest.  A bare ``python`` does not: on a CI runner the ``python`` on
#: ``PATH`` is the hosted toolchain's, and it has no pytest in it, so the
#: command dies with "No module named pytest" — a fact about the
#: *environment* reported as a failure of the *test*.  The interpreter
#: running THIS test has pytest by definition, so the command names that
#: one.  Quoted because the command is handed to a shell
#: (``run_bounded`` runs it with ``shell=True``) and an interpreter path
#: may contain spaces.
PYTHON = shlex.quote(sys.executable or "python3")


# ---------------------------------------------------------------------------
# Doubles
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

    def event_names(self) -> List[str]:
        return [e["event"] for e in self.events]

    def events_named(self, name: str) -> List[Dict[str, Any]]:
        return [e for e in self.events if e["event"] == name]


class _StubTask:
    """The two fields ``_cross_verify_test_result`` reads off a task."""

    def __init__(self, commands: List[str], project_dir: Path) -> None:
        self.id = "task-verification-checkpoint-resume"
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
# The project the verification runs against
# ---------------------------------------------------------------------------

#: The project's own conftest: the same protocol the framework's
#: ``backend/tests/conftest.py`` speaks, so that the nodes this project
#: runs are reported to the checkpoint.
PROJECT_CONFTEST = '''\
import sys

sys.path.append({backend_dir!r})

from verification_checkpoint import record_pytest_report


def pytest_runtest_logreport(report):
    record_pytest_report(report)
'''

#: A test file whose first test is quick and whose second one is slow.
#: The marker file records what each attempt actually ran.
SAMPLE_TEST = '''\
import os
import time

MARKER = os.environ["PDT_RESUME_MARKER"]


def _write(text):
    with open(MARKER, "a", encoding="utf-8") as handle:
        handle.write(text + "\\n")
        handle.flush()


def test_fast():
    _write("fast")


def test_slow():
    _write("slow-start")
    time.sleep({sleep})
    _write("slow-end")
'''

#: A test file whose quick test passes and whose slow one fails.
FAILING_TEST = '''\
import os
import time

MARKER = os.environ["PDT_RESUME_MARKER"]


def _write(text):
    with open(MARKER, "a", encoding="utf-8") as handle:
        handle.write(text + "\\n")
        handle.flush()


def test_fast_pass():
    _write("fast-pass")


def test_slow_fail():
    _write("slow-fail-start")
    time.sleep({sleep})
    assert False, "the slow test fails on purpose"
'''


def _pytest_command(target: str) -> str:
    """The command the verification runs inside the fake project.

    It names this test's own interpreter (see :data:`PYTHON`), so the
    suite it starts is one that HAS pytest — the same reason the command
    is not allowed to say a bare ``python``.
    """
    return "{0} -m pytest {1} -q".format(PYTHON, target)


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
            "user.email=resume@example.invalid",
            "-c",
            "user.name=resume",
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


def _make_project(
    tmp_path: Path, name: str, test_source: str
) -> Path:
    """A project with a test file, a conftest and a git history."""
    project = _git_repo(tmp_path / name)
    tests = project / "tests"
    tests.mkdir()
    (project / "pytest.ini").write_text(
        "[pytest]\ntestpaths = tests\n", encoding="utf-8"
    )
    (project / "conftest.py").write_text(
        PROJECT_CONFTEST.format(backend_dir=str(BACKEND_DIR)), encoding="utf-8"
    )
    (tests / "test_sample.py").write_text(
        test_source.format(sleep=SLOW_SLEEP_SEC), encoding="utf-8"
    )
    return project


def _make_agent(logger: Any, project_dir: Path, plan_dir: Path) -> AutonomousAgent:
    """An ``AutonomousAgent`` with only the fields this method touches."""
    stub = object.__new__(AutonomousAgent)
    stub.logger = logger
    stub.project_dir = Path(project_dir)
    stub.task_manager = _StubTaskManager(plan_dir / "tasks.json")
    return stub


def _make_plan_dir(tmp_path: Path, name: str) -> Path:
    """A plan directory — a sibling of the tree, never inside it."""
    directory = tmp_path / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "tasks.json").write_text("{}", encoding="utf-8")
    return directory


def _record_calls(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    """Record the commands that were run, and run them for real.

    The real runner is kept — these are real subprocesses, real
    timeouts and a real kill — and only the command line is observed.
    """
    real_run_bounded = agent_module.run_bounded
    calls: List[Dict[str, Any]] = []

    def _recording_run_bounded(cmd: Any, **kwargs: Any) -> Any:
        calls.append({"cmd": cmd, "timeout": kwargs.get("timeout")})
        return real_run_bounded(cmd, **kwargs)

    monkeypatch.setattr(agent_module, "run_bounded", _recording_run_bounded)
    return calls


def _verify(agent: AutonomousAgent, task: _StubTask):
    return agent._cross_verify_test_result(
        task=task,
        ai_claimed_passed=False,
        ai_reason="",
        coder_response="",
    )


def _marker_lines(marker: Path) -> List[str]:
    """The lines the marker file holds."""
    if not marker.exists():
        return []
    return [
        line.strip()
        for line in marker.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


# ---------------------------------------------------------------------------
# The differential: one run with a budget, one run that runs out of it
# ---------------------------------------------------------------------------


def test_the_resumed_run_reaches_the_same_verdict_as_the_full_run(
    monkeypatch, tmp_path
):
    """A timeout that is resumed reaches the verdict a full run reaches.

    The full run is given a budget the command cannot possibly exceed;
    the resumed run is given one it will run out of.  The two verdicts
    have to be the same — the second one just got there with less work.
    """
    monkeypatch.setenv("PDT_RESUME_MARKER", str(tmp_path / "marker.txt"))
    project = _make_project(tmp_path, "project", SAMPLE_TEST)
    command = _pytest_command("tests/test_sample.py")

    # -- the full run ------------------------------------------------
    monkeypatch.setenv("PDT_CROSS_VERIFY_TIMEOUT_SEC", "60")
    monkeypatch.setenv("PDT_CROSS_VERIFY_HEAVY_TIMEOUT_SEC", "60")
    full_calls = _record_calls(monkeypatch)
    full_agent = _make_agent(
        _RecordingLogger(), project, _make_plan_dir(tmp_path, "plan-full")
    )
    full_task = _StubTask([command], project)
    full_verdict = _verify(full_agent, full_task)
    assert len(full_calls) == 1, full_calls
    assert full_verdict[0] is True, full_verdict

    # -- the run that runs out of budget and resumes -----------------
    monkeypatch.setenv("PDT_CROSS_VERIFY_TIMEOUT_SEC", "2")
    monkeypatch.setenv("PDT_CROSS_VERIFY_HEAVY_TIMEOUT_SEC", "6")
    resumed_calls = _record_calls(monkeypatch)
    resumed_agent = _make_agent(
        _RecordingLogger(), project, _make_plan_dir(tmp_path, "plan-resumed")
    )
    resumed_task = _StubTask([command], project)
    resumed_verdict = _verify(resumed_agent, resumed_task)

    assert resumed_verdict == full_verdict, (full_verdict, resumed_verdict)
    assert len(resumed_calls) == 2, resumed_calls
    assert resumed_calls[0]["timeout"] == 2, resumed_calls
    assert resumed_calls[1]["timeout"] == 6, resumed_calls


def test_the_resume_runs_only_what_is_left(monkeypatch, tmp_path):
    """The nodes that already passed are not run again.

    The marker file records what each attempt ran: the quick test
    appears **once**, because the second attempt skipped it and ran
    only the slow one that the first attempt was killed in the middle
    of.
    """
    marker = tmp_path / "marker.txt"
    monkeypatch.setenv("PDT_RESUME_MARKER", str(marker))
    monkeypatch.setenv("PDT_CROSS_VERIFY_TIMEOUT_SEC", "2")
    monkeypatch.setenv("PDT_CROSS_VERIFY_HEAVY_TIMEOUT_SEC", "6")

    project = _make_project(tmp_path, "project", SAMPLE_TEST)
    command = _pytest_command("tests/test_sample.py")

    calls = _record_calls(monkeypatch)
    agent = _make_agent(
        _RecordingLogger(), project, _make_plan_dir(tmp_path, "plan")
    )
    task = _StubTask([command], project)

    passed, reason = _verify(agent, task)

    assert passed is True, reason
    assert len(calls) == 2, calls

    lines = _marker_lines(marker)
    assert lines.count("fast") == 1, (
        "the node that already passed must not run again: {0}".format(lines)
    )
    assert "slow-end" in lines, lines
    assert lines.count("slow-start") == 2, (
        "the slow node is what the resume was for: {0}".format(lines)
    )


def test_the_resume_appends_the_flags_and_keeps_the_command(
    monkeypatch, tmp_path
):
    """The command that runs is the original one with flags appended.

    The identity of the work is the original command text: the flags
    that skip the finished nodes are appended to the run, and the
    command the checkpoint is keyed by — and records — stays the
    original, so the checkpoint of this command cannot be mistaken for
    the checkpoint of a different one.
    """
    marker = tmp_path / "marker.txt"
    monkeypatch.setenv("PDT_RESUME_MARKER", str(marker))
    monkeypatch.setenv("PDT_CROSS_VERIFY_TIMEOUT_SEC", "2")
    monkeypatch.setenv("PDT_CROSS_VERIFY_HEAVY_TIMEOUT_SEC", "6")

    project = _make_project(tmp_path, "project", SAMPLE_TEST)
    command = _pytest_command("tests/test_sample.py")

    calls = _record_calls(monkeypatch)
    agent = _make_agent(
        _RecordingLogger(), project, _make_plan_dir(tmp_path, "plan")
    )
    task = _StubTask([command], project)

    # The checkpoint is kept, so that what it recorded can be read.
    monkeypatch.setattr(
        verification_checkpoint.VerificationCheckpoint,
        "cleanup",
        lambda self: None,
    )

    _verify(agent, task)

    assert calls[0]["cmd"] == command
    # The interpreter the command names is THIS test's interpreter, so
    # the suite it starts is one that HAS pytest.  A command that said a
    # bare ``python`` would name whatever the runner's PATH happened to
    # offer — on a CI runner that is the hosted toolchain's, which has no
    # pytest in it, and the run dies with "No module named pytest".  That
    # is a fact about the environment, and it must not be able to fail
    # these tests.
    assert sys.executable in calls[0]["cmd"], calls[0]["cmd"]
    assert calls[1]["cmd"].startswith(command), calls[1]["cmd"]
    assert "--deselect" in calls[1]["cmd"], calls[1]["cmd"]
    assert "tests/test_sample.py::test_fast" in calls[1]["cmd"], calls[1]["cmd"]

    plan_dir = _make_plan_dir(tmp_path, "plan")
    root = plan_dir / "verification_checkpoints"
    recorded = []
    node_rows = []
    for chain in root.iterdir():
        progress = chain / "progress.jsonl"
        if progress.exists():
            for line in progress.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    recorded.append(line)
        nodes = chain / "nodes.jsonl"
        if nodes.exists():
            for line in nodes.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    node_rows.append(line)
    assert recorded, "the chain must have recorded what it ran"
    import json

    commands = {json.loads(line)["command"] for line in recorded}
    assert commands == {command}, commands
    # The node results belong to the **command**, not to the flags that
    # narrowed the run: a node finished by a narrowed run is a node of
    # the original command, and a checkpoint that filed it under the
    # flags would lose it for the rung after the next.
    assert node_rows, "the pytest run must have reported its nodes"
    tagged = {json.loads(line)["command"] for line in node_rows}
    assert tagged == {command}, tagged


# ---------------------------------------------------------------------------
# A partial pass never covers a failure
# ---------------------------------------------------------------------------


def test_a_passing_first_command_does_not_cover_a_failing_second(
    monkeypatch, tmp_path
):
    """The first command passes, the second one does not: it still fails.

    The second attempt runs only the second command — the first one is
    already finished and its answer stands.  The verdict is the union of
    the two, and the union contains a failure, so the verdict is
    FAILED.  A verdict that said "one of them passed, so it passed"
    would be the local pass covering the whole.
    """
    marker = tmp_path / "marker.txt"
    monkeypatch.setenv("PDT_RESUME_MARKER", str(marker))
    monkeypatch.setenv("PDT_CROSS_VERIFY_TIMEOUT_SEC", "2")
    monkeypatch.setenv("PDT_CROSS_VERIFY_HEAVY_TIMEOUT_SEC", "6")

    project = _make_project(tmp_path, "project", FAILING_TEST)
    passing_command = _pytest_command("tests/test_pass.py")
    failing_command = _pytest_command("tests/test_sample.py")

    # A second file: the command that passes.
    (project / "tests" / "test_pass.py").write_text(
        "def test_only():\n    assert True\n", encoding="utf-8"
    )

    calls = _record_calls(monkeypatch)
    agent = _make_agent(
        _RecordingLogger(), project, _make_plan_dir(tmp_path, "plan")
    )
    task = _StubTask([passing_command, failing_command], project)

    passed, reason = _verify(agent, task)

    assert passed is False, "a failing command must not be covered by a passing one"
    assert reason.startswith("pytest exit"), reason

    ran = [call["cmd"] for call in calls]
    assert ran.count(passing_command) == 1, (
        "the command that already passed must not run again: {0}".format(ran)
    )
    failing_runs = [
        command for command in ran if command.startswith(failing_command)
    ]
    assert len(failing_runs) == 2, ran
    assert failing_runs[0] == failing_command, ran
    assert "--deselect" in failing_runs[1], (
        "the second attempt runs only the node that is left: {0}".format(ran)
    )
