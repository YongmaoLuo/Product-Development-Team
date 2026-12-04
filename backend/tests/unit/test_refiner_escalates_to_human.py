"""
The refiner's THIRD outcome: escalate to a human instead of splitting.

The incident this pins
======================

The refiner used to have two answers: split the task, or leave the task
list alone.  Both are answers a machine can give.  A third question is
not: "splitting this task cannot possibly fix this — the problem is in
the acceptance criterion, or in a layer the task is explicitly
forbidden to change, or the requirement contradicts itself".

For those failures the old behaviour was to keep decomposing.  Every
decomposition reproduced the same failure one level deeper, the task
died at the breakdown cap, and its whole downstream went with it.  The
refiner's judgement ("splitting will not help here") was never even
asked for.

So the refiner may now say "a human has to decide", and the executor
turns that into a HITL question: the task and everything downstream of
it stop being scheduled while the question is open, and answering it
releases them again.

What these tests pin
====================

a) An ``ESCALATE_TO_HUMAN`` reply asks exactly ONE question, about the
   right task, with options a human can pick — and the task is NOT
   marked failed.
b) A normal task-list reply asks NO question (the negative control).
c) A question that cannot be asked (the service raises) falls back to
   the old behaviour — the task fails — and says so.
d) An escalation with no reason is NOT an escalation: the refiner that
   gave up does not get to hold the plan.

Everything here drives the production entry point
``AutonomousAgent._execute_task_with_retry``.  No test calls
``_refine_after_failure`` by hand, because an outcome that is only
reachable by calling the method by hand is not an outcome.
"""

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest


_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))


# The real string the production tails classify. Taken from the producer
# (the cross-verify rejection) so a rename on the producer side fails
# here rather than quietly re-routing the failure tail.
AUDIT_REJECTION = (
    "audit_second_pass_failed: evidence table truncated at row 40 of 118"
)


def _escalate_reply(**overrides):
    """A well-formed escalation reply, with the given fields replaced."""
    reply = {
        "verdict": "ESCALATE_TO_HUMAN",
        "why_split_wont_help": (
            "The acceptance criterion is the defect: the test asserts on a "
            "field the requirement never defines, so no implementation of "
            "the task can satisfy it."
        ),
        "question": (
            "Should the acceptance criterion of task 1 be rewritten, or "
            "should the task be dropped?"
        ),
        "options": [
            "Rewrite the acceptance criterion",
            "Drop the task",
        ],
        "default_option": "Rewrite the acceptance criterion",
        "diagnosis": (
            "The failure sits in the test standard, not in the "
            "implementation: every decomposition inherits the same "
            "criterion and fails the same way."
        ),
    }
    reply.update(overrides)
    return reply


class _FakeCodingTool:
    """A coding tool that answers every query with one canned reply.

    The reply is what the refiner's LLM would have said.  The refiner
    itself is the real one — this test is about what the executor does
    with the refiner's answer, not about how the refiner parses it.
    """

    def __init__(self, reply):
        self.reply = reply
        self.prompts = []

    def query_json(self, *args, **kwargs):
        self.prompts.append(args[0] if args else "")
        return self.reply


class _RecordingLogger:
    """A logger that remembers the events written to it."""

    def __init__(self):
        self.events = []

    def _record(self, level, event, message="", **kwargs):
        self.events.append(
            {
                "level": level,
                "event": event,
                "message": message,
                "task_id": kwargs.get("task_id"),
                "data": kwargs.get("data") or {},
            }
        )

    def info(self, event, message="", **kwargs):
        self._record("info", event, message, **kwargs)

    def warning(self, event, message="", **kwargs):
        self._record("warning", event, message, **kwargs)

    def error(self, event, message="", **kwargs):
        self._record("error", event, message, **kwargs)

    def debug(self, event, message="", **kwargs):
        self._record("debug", event, message, **kwargs)

    def names(self):
        return [e["event"] for e in self.events]

    def first(self, event):
        for entry in self.events:
            if entry["event"] == event:
                return entry
        return None


def _build_mock_agent(tmp_path, refiner_reply=None):
    """A bare ``AutonomousAgent`` with every external dep mocked.

    Mirrors the harness of ``test_refiner_split_gate.py``: the real
    ``_refine_after_failure`` runs, the real ``TaskRefiner`` runs, and
    the only stand-ins are the LLM (the fake tool above) and the HITL
    service (patched per test).
    """
    from agent import AutonomousAgent
    from refiner import TaskRefiner
    from retry_manager import RetryManager
    from task import SubTask

    agent = AutonomousAgent.__new__(AutonomousAgent)
    agent.project_dir = Path(str(tmp_path / "project"))
    agent.plan_id = "test-plan"
    agent.logger = _RecordingLogger()

    agent.retry_manager = RetryManager()
    agent.config = MagicMock()
    agent.config.executor_system_prompt = ""
    agent.config.max_retries = 2

    cheat_response = "Some impl work.\n\nTEST_RESULT: PASSED\nREASON: looks good\n"
    agent.coding_tool = MagicMock()
    agent.coding_tool.query = MagicMock(return_value=cheat_response)

    agent.executor = MagicMock()
    agent.executor.had_previous_timeout = MagicMock(return_value=False)

    task_manager = MagicMock()
    task_manager.requirement = "Build something small."
    agent.task_manager = task_manager
    # The plan directory is where the HITL question is written down.
    task_manager.tasks_file = str(tmp_path / "tasks.json")

    agent.subagent_cfg = None
    agent.parse_files_from_response = MagicMock(return_value={})
    agent.git_manager = MagicMock()
    agent.git_manager.get_changed_files = MagicMock(return_value=[])
    agent._commit_task_changes = MagicMock()
    agent._task_declared_files_exist = MagicMock(return_value=True)
    agent._get_git_diff_stat_for_review = MagicMock(return_value="")
    agent._clean_test_command = lambda cmd: cmd
    agent._session_task_completed_counts = {}

    # The gate's own state, mirrored from ``__init__``.
    agent._failure_occurrences = {}
    agent._refinement_count = 0

    task = SubTask(
        id="1",
        title="Test task",
        description="Implement X",
        test_command="echo test",
        status="pending",
    )
    task_manager.tasks = [task]
    # No breakdown children exist, so the failure tail writes "failed"
    # (this is what the real task manager answers when the refiner
    # produced no children).
    task_manager.record_task_superseded = MagicMock(return_value=False)

    if refiner_reply is None:
        # The normal refiner: it echoes the task list back unchanged.
        agent.refiner = MagicMock()
        agent.refiner.refine = MagicMock(
            side_effect=lambda **kwargs: kwargs["tasks"],
        )
    else:
        agent.refiner = TaskRefiner(
            coding_tool=_FakeCodingTool(refiner_reply),
            logger=None,
            project_dir=None,
        )
    agent._persist_refiner_output = MagicMock()

    return agent, task


def _fail(reason: str):
    return (False, reason)


def _run(agent, task_id: str = "1", max_retries: int = 2):
    """Drive the production retry loop once and return the outcome."""
    from task import SubTask

    agent._cross_verify_test_result = MagicMock(
        side_effect=[_fail(AUDIT_REJECTION)] * (max_retries + 1),
    )
    task = SubTask(
        id=task_id,
        title="Test task",
        description="Implement X",
        test_command="echo test",
        status="pending",
    )
    return agent._execute_task_with_retry(task, max_retries=max_retries)


@pytest.fixture
def decisions(monkeypatch):
    """Every question asked through the HITL service, recorded."""
    from hitl import service as hitl_service

    asked = []

    def _fake_create_decision(request, plan_dir, **kwargs):
        asked.append(
            {"request": request, "plan_dir": plan_dir, "kwargs": kwargs}
        )
        return MagicMock(decision_id="decision-1")

    monkeypatch.setattr(hitl_service, "create_decision", _fake_create_decision)
    return asked


# ---------------------------------------------------------------------------
# a) The escalation asks exactly one question, and fails nothing
# ---------------------------------------------------------------------------


def test_an_escalation_asks_one_question_and_holds_the_task(tmp_path, decisions):
    """The headline behaviour.

    The refiner says "splitting cannot fix this".  The executor asks a
    human exactly one question, about the task that failed, with
    options to pick from — and the task is NOT marked failed, because
    nobody has decided anything yet.
    """
    agent, task = _build_mock_agent(tmp_path, refiner_reply=_escalate_reply())

    result = _run(agent)

    assert result is False, "the attempt did not succeed, and that is true"

    # Exactly one question, about the right task.
    assert len(decisions) == 1, (
        f"an escalation asks exactly one question; got {len(decisions)}"
    )
    request = decisions[0]["request"]
    assert request.task_id == "1"
    assert request.source == "executor_refiner"
    assert request.plan_id == "test-plan"
    assert request.options, "a question with no options cannot be answered"
    assert "Rewrite the acceptance criterion" in request.options
    assert request.question.strip()
    assert request.failure_class, "the question says which failure it is about"

    # The question waits for a person, and it stays answerable.
    assert decisions[0]["kwargs"].get("require_answer") is True
    assert decisions[0]["kwargs"].get("settle_unrouted") is False

    # The task is NOT failed: it keeps the status it had, so it is
    # still there to run once the human has answered.
    agent.task_manager.record_task_failure.assert_not_called()
    agent.task_manager.record_task_superseded.assert_not_called()
    assert task.status == "pending", (
        f"an escalated task must keep its status; got {task.status!r}"
    )

    # The escalation is on the record.
    event = agent.logger.first("refiner_escalated_to_human")
    assert event is not None, (
        f"the escalation must be recorded; events: {agent.logger.names()}"
    )
    assert event["data"]["decision_id"] == "decision-1"
    assert event["data"]["task_id"] == "1"
    assert "acceptance criterion" in event["data"]["why_split_wont_help"]


def test_the_refiner_is_told_about_the_third_outcome(tmp_path, decisions):
    """The prompt must name the outcome, or the refiner cannot use it."""
    agent, _ = _build_mock_agent(tmp_path, refiner_reply=_escalate_reply())

    _run(agent)

    prompt = agent.refiner.coding_tool.prompts[0]
    assert "ESCALATE_TO_HUMAN" in prompt
    assert "why_split_wont_help" in prompt
    assert "options" in prompt


# ---------------------------------------------------------------------------
# b) The negative control: a normal refinement asks nothing
# ---------------------------------------------------------------------------


def test_a_normal_task_list_asks_no_question(tmp_path, decisions):
    """The escalation must not become the easy way out.

    A refiner that returns a task list has answered the question it was
    asked, and no human is interrupted.
    """
    agent, task = _build_mock_agent(tmp_path)

    _run(agent)

    assert decisions == [], (
        f"a normal refinement must not open a HITL question; got {decisions}"
    )
    assert "refiner_escalated_to_human" not in agent.logger.names()


# ---------------------------------------------------------------------------
# c) A question that cannot be asked falls back to the old behaviour
# ---------------------------------------------------------------------------


def test_a_question_that_cannot_be_asked_falls_back_to_failing(tmp_path, monkeypatch):
    """Fail-open towards the old behaviour, never a crash.

    If the HITL service raises, the escalation is lost — and a lost
    escalation must not leave the task in limbo.  It fails the way it
    used to fail, and the failure is on the record.
    """
    from hitl import service as hitl_service

    agent, task = _build_mock_agent(tmp_path, refiner_reply=_escalate_reply())

    def _boom(request, plan_dir, **kwargs):
        raise RuntimeError("the decision store is not there")

    monkeypatch.setattr(hitl_service, "create_decision", _boom)

    result = _run(agent)

    assert result is False
    agent.task_manager.record_task_failure.assert_called()
    warning = agent.logger.first("refiner_escalation_failed")
    assert warning is not None, (
        f"a refused question must be recorded; events: {agent.logger.names()}"
    )
    assert "RuntimeError" in warning["data"]["error_type"]


# ---------------------------------------------------------------------------
# d) An escalation with no reason is not an escalation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "broken",
    [
        {"why_split_wont_help": ""},
        {"why_split_wont_help": "   "},
    ],
)
def test_an_escalation_without_a_reason_is_refused(tmp_path, decisions, broken):
    """An escalation with no reason is a refiner that gave up.

    It must not be able to hold the plan: the task fails the way it
    used to fail, and no human is interrupted.
    """
    agent, task = _build_mock_agent(
        tmp_path, refiner_reply=_escalate_reply(**broken),
    )

    result = _run(agent)

    assert result is False
    assert decisions == [], (
        f"an escalation without a reason must not ask a human; got {decisions}"
    )
    agent.task_manager.record_task_failure.assert_called()
    warning = agent.logger.first("refiner_escalation_invalid")
    assert warning is not None, (
        f"a refused escalation must be recorded; events: {agent.logger.names()}"
    )


# ---------------------------------------------------------------------------
# e) Only a real escalation may hold a task
# ---------------------------------------------------------------------------


def test_a_stand_in_for_the_refiner_cannot_claim_an_escalation(tmp_path, decisions):
    """The escalation signal is a sentinel, not a truthy value.

    Every other test in the suite that stubs ``_refine_after_failure``
    gets a stand-in back — and a stand-in returns whatever a mock
    returns, which is truthy.  If "escalated" were read as "the return
    value is truthy", every one of those stand-ins would silently stop
    the task from being marked failed.  So the signal is a sentinel, and
    a stand-in cannot produce it.
    """
    agent, task = _build_mock_agent(tmp_path)
    agent._refine_after_failure = MagicMock()

    result = _run(agent)

    assert result is False
    assert decisions == [], (
        f"a stand-in for the refiner must not open a question; got {decisions}"
    )
    agent.task_manager.record_task_failure.assert_called()
