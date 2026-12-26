"""The empty-diff gate must honour the ``__NO_FILE_CHANGES__`` read-only sentinel.

Background
----------
2026-12-25: plan ``20261210-hitl-lifecycle-overhaul``'s repair sub-task
``repair-108-1`` declared

    files_to_modify=["__NO_FILE_CHANGES__"]
    test_command=""

— a read-only task whose deliverable is the ANSWER ("confirm the merge has
landed"), not a diff.  The executor's empty-diff gate read the unchanged
working tree as "the sub-agent produced nothing" and failed the task twice
with ``empty_diff_no_changes``.  Every task that depended on it was then
held, and the plan loop stopped with nothing dispatchable.

Why the gate could not see the declaration
-------------------------------------------
The gate asks "is this task audit-style?" and answered it from two signals:

* ``verification_only`` — stamped by the task GENERATOR's post-processing
  (``tasks_generator.py``) and only when the task also carries a non-empty
  ``test_command``.  The verification loop's read-only repair tasks carry
  neither, so this signal was absent.
* ``_looks_like_audit_task`` — short-circuits to ``False`` for EVERY repair
  task (2026-09-20 post-mortem: a repair that changes nothing leaves the
  failure set byte-identical and the loop reports false convergence).

So the sentinel — the one signal that says "this task declares that it
changes nothing" — was never read, and a task that said out loud that it
owes no diff was failed for producing no diff.

What this file pins
-------------------
The sentinel is an EXPLICIT declaration, so the gate reads it.  These tests
drive the REAL ``_execute_task_with_retry`` against a REAL (tmp) git
repository, because a gate that only exists in a copy of the branch cannot
be observed — the same lesson ``test_empty_diff_sees_committed_work.py``
records.

The negative half matters as much as the positive one: a repair task whose
``files_to_modify`` is NOT the sentinel keeps its non-audit verdict, or the
2026-09-20 protection would be reopened.  An EMPTY ``files_to_modify`` is
not a declaration either — the sentinel is something the author writes down.
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from unittest.mock import MagicMock

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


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
    """A tiny git repository holding one committed file."""
    root = tmp_path / "repo"
    root.mkdir()
    (root / "README.md").write_text("base\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "gate@example.com")
    _git(root, "config", "user.name", "read-only sentinel gate")
    _git(root, "add", "README.md")
    _git(root, "commit", "-q", "-m", "base")
    return root


def _task_id() -> str:
    """A unique repair task id.

    The refused-write marker is keyed by task id and lives in the system
    temp dir; a fixed id would let one run's marker leak into the next
    one's diagnosis.  The ``repair-`` prefix is kept because it is one of
    the two signals that make this a REPAIR task.
    """
    return f"repair-108-1-{uuid.uuid4().hex[:10]}"


def _make_task(declaration: list[str], *, task_id: str | None = None):
    """A read-only repair task with the given ``files_to_modify``.

    The shape is the one the verification loop produced on 2026-12-25: a
    repair row with no ``test_command`` and no ``verification_only`` flag.
    """
    from task import SubTask

    return SubTask(
        id=task_id or _task_id(),
        title="核验合并已落地",
        description="只读核验：确认合并已经落地并给出结论，不修改任何文件。",
        test_command="",
        files_to_modify=list(declaration),
        task_group="repair-round-1",
    )


def _make_agent(repo: Path, *, on_query):
    """An ``AutonomousAgent`` skeleton whose sub-agent is ``on_query``.

    Everything around the gate under test is neutralised so that a
    failure can only come from the gate.  The parts that ARE the gate
    stay real: the working tree, the git history, the change-set
    computation, the audit classifier and the empty-diff decision.

    ``_looks_like_audit_task`` and ``_expects_clean_tree`` are NOT mocked:
    a repair task must be classified non-audit by the production
    classifier, so the sentinel is the only thing that can turn this task
    into an audit task.  Mocking them away would make the positive test
    pass for the wrong reason.
    """
    from agent import AutonomousAgent
    from git_manager import GitManager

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
    # The plan state lives OUTSIDE the repository under test, so the
    # runtime's own bookkeeping never shows up in the change set.
    agent.task_manager.tasks_file = (
        Path(tempfile.mkdtemp(prefix="pdt-readonly-sentinel-gate-")) / "tasks.json"
    )
    agent.task_manager.record_task_superseded.return_value = False
    agent.plan_id = "pdt-readonly-sentinel-gate"
    agent.rollback_manager = MagicMock()
    agent.rollback_manager.create_task_commit.side_effect = lambda **kw: (
        f"[task-{kw.get('task_id')}] {kw.get('title', '')}\n"
        f"\nTask ID: {kw.get('task_id')}\n"
    )
    agent._session_task_completed_counts = {}
    agent._failure_occurrences = {}
    agent._refinement_count = 0

    # A REAL git manager over the tmp repository: the executor's own
    # "which files did the sub-agent change" answer has to come from the
    # repository, not from a fixture that agrees with the expectation.
    agent.git_manager = GitManager(str(repo))

    agent.coding_tool = MagicMock()
    agent.coding_tool.query.side_effect = on_query

    agent._preflight_test_command_skip = MagicMock(return_value=False)
    agent._parse_test_result = MagicMock(return_value=(True, ""))
    agent._cross_verify_test_result = MagicMock(return_value=(True, ""))
    agent._get_git_diff_stat_for_review = MagicMock(return_value="")
    agent._refine_after_failure = MagicMock()
    agent._persist_task_status = MagicMock()
    agent._commit_task_changes = MagicMock()
    agent._audit_task_second_pass = MagicMock(return_value=(True, ""))
    return agent


def _read_only_query(calls: dict[str, int]):
    """A fake sub-agent that changes nothing and answers.

    This is what a read-only task's sub-agent looks like from the
    executor's side: the working tree is untouched, and the answer is the
    deliverable.
    """

    def _query(*_args, **_kwargs) -> str:
        calls["n"] = calls.get("n", 0) + 1
        return "核验完成：合并已落地，无需修改任何文件。\nTEST_RESULT: PASSED"

    return _query


def _completed(agent, task) -> bool:
    """Whether the run marked ``task`` ``completed``."""
    return any(
        call.args[:2] == (task.id, "completed")
        for call in agent.task_manager.update_task_status.call_args_list
    )


def _recorded_texts(agent) -> list[str]:
    """Every failure text the run recorded, in the order it recorded them."""
    texts: list[str] = []
    for call in agent.task_manager.record_task_failure.call_args_list:
        if len(call.args) >= 2 and isinstance(call.args[1], str):
            texts.append(call.args[1])
    for call in agent.retry_manager.record_attempt.call_args_list:
        if len(call.args) >= 2 and isinstance(call.args[1], str):
            texts.append(call.args[1])
    return texts


def _logged_events(agent, level: str) -> list[str]:
    """Every log event name the run emitted at ``level``."""
    logger = getattr(agent.logger, level)
    return [call.args[0] for call in logger.call_args_list if call.args]


# ---------------------------------------------------------------------------
# The precondition: the sentinel is the ONLY signal that can save this task
# ---------------------------------------------------------------------------


def test_the_repair_task_is_not_audit_classified_without_the_sentinel(repo: Path):
    """The production classifier says "not audit" — the sentinel says otherwise.

    If this ever stops holding, the positive test below would pass for the
    wrong reason (the classifier would have accepted the task on its own),
    and the 2026-09-20 repair protection would be gone without anybody
    noticing.
    """
    from agent import AutonomousAgent, is_repair_task

    task = _make_task(["__NO_FILE_CHANGES__"])
    agent = AutonomousAgent.__new__(AutonomousAgent)

    assert is_repair_task(task) is True, (
        "the task must be a repair task — that is what makes the sentinel "
        "the deciding signal"
    )
    assert agent._looks_like_audit_task(task) is False, (
        "a repair task must never be classified audit-style (2026-09-20 "
        "post-mortem): the sentinel is read at the gate, not by widening "
        "the classifier"
    )
    assert getattr(task, "verification_only", False) is False, (
        "the generator never stamps verification_only on these rows"
    )


# ---------------------------------------------------------------------------
# 1 — the positive case: a read-only repair task completes
# ---------------------------------------------------------------------------


def test_a_readonly_sentinel_repair_task_with_an_empty_diff_completes(repo: Path):
    """The task declared that it changes nothing, so nothing is a pass.

    The sub-agent changed no file; the sentinel said that was the plan;
    the gate must accept the empty diff instead of failing the task and
    stranding everything that depended on it.
    """
    calls: dict[str, int] = {}
    agent = _make_agent(repo, on_query=_read_only_query(calls))
    task = _make_task(["__NO_FILE_CHANGES__"])

    ok = agent._execute_task_with_retry(task, max_retries=2)

    assert calls["n"] == 1, (
        f"the task was retried {calls['n']} times — the empty diff was "
        "treated as a failure instead of as the declared outcome"
    )
    assert ok is True, (
        "a task that declared the read-only sentinel and produced no diff "
        "must complete: its deliverable is the answer, not a diff"
    )
    assert _completed(agent, task), (
        "the task must be marked completed — it did exactly what it said"
    )
    texts = _recorded_texts(agent)
    assert not any(
        text.startswith("empty_diff_no_changes") for text in texts
    ), f"the task was classified as an empty diff: {texts!r}"
    assert not any(
        text.startswith("undeclared_write:") for text in texts
    ), (
        "a read-only task must not be mistaken for a write-contract "
        f"failure: {texts!r}"
    )
    events = _logged_events(agent, "info")
    assert "task_audit_no_diff_accepted" in events, (
        "the empty diff must be accepted through the audit branch, and the "
        f"acceptance must be recorded; logged info events: {events!r}"
    )
    assert "task_empty_diff_no_changes" not in _logged_events(agent, "warning"), (
        "the empty-diff failure warning must not be emitted for a task "
        "that declared the read-only sentinel"
    )


# ---------------------------------------------------------------------------
# 2 — the negative controls: only the sentinel buys the exemption
# ---------------------------------------------------------------------------


def test_a_repair_task_with_a_concrete_file_still_fails_on_an_empty_diff(
    repo: Path,
):
    """A repair task that names a file must still produce it.

    Same shape as the accepted task — same id scheme, same group, same
    empty ``test_command`` — with ONE difference: it declares a concrete
    file instead of the sentinel.  Its empty diff is a real failure.
    """
    calls: dict[str, int] = {}
    agent = _make_agent(repo, on_query=_read_only_query(calls))
    task = _make_task(["src/x.py"])

    ok = agent._execute_task_with_retry(task, max_retries=1)

    assert ok is False, (
        "a repair task that declares a concrete file and produced no diff "
        "must still fail — the sentinel exemption is not a blanket "
        "exemption for repair tasks"
    )
    assert not _completed(agent, task)
    texts = _recorded_texts(agent)
    assert any(
        text.startswith("empty_diff_no_changes") for text in texts
    ), f"the empty diff was not reported as one: {texts!r}"
    assert "task_audit_no_diff_accepted" not in _logged_events(agent, "info"), (
        "a repair task with a concrete file must not be accepted as an "
        "audit task"
    )


def test_a_repair_task_with_no_declared_files_still_fails_on_an_empty_diff(
    repo: Path,
):
    """An empty ``files_to_modify`` is not a declaration.

    The sentinel is something the author writes DOWN.  An empty list says
    only that nothing was listed, which is what the 2026-09-09 audit's
    two-constant scheme exists to keep distinguishable from a deliberate
    read-only declaration.
    """
    calls: dict[str, int] = {}
    agent = _make_agent(repo, on_query=_read_only_query(calls))
    task = _make_task([])

    ok = agent._execute_task_with_retry(task, max_retries=1)

    assert ok is False, (
        "a repair task that declares nothing at all and produced no diff "
        "must still fail — an empty list is not the read-only sentinel"
    )
    assert not _completed(agent, task)
    texts = _recorded_texts(agent)
    assert any(
        text.startswith("empty_diff_no_changes") for text in texts
    ), f"the empty diff was not reported as one: {texts!r}"
    assert "task_audit_no_diff_accepted" not in _logged_events(agent, "info"), (
        "a repair task with an empty declaration must not be accepted as an "
        "audit task"
    )
