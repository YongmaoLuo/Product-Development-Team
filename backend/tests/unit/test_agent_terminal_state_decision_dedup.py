"""The terminal-state question is asked **once** per task.

What is pinned here
-------------------
A task that keeps crashing trips the brake again and again, and every
trip asks a human the same question: *what should happen to this
task?*  Before this was pinned, each trip created another decision, so
a task that crashed nine times put nine identical questions on the
operator's panel — nine times the operator has to read it, and once
the information they need.

The question is identified by the triple the decision itself carries:
the plan, the source it was filed under, and the task it is about.
Four things are pinned:

1. **Two terminal events ask one question**
   (``test_two_terminal_events_ask_one_question``).  The second event
   finds the open question and reuses it — the same decision id, and
   **one** row in the store.
2. **A settled question can be asked again**
   (``test_a_settled_question_can_be_asked_again``).  Open means open:
   a question that was answered, defaulted or marked unroutable is
   settled, and a task that crashed once and was answered is a task
   that may crash again.  The human who answered it must get to answer
   the next one too.
3. **A question about another task is another question**
   (``test_another_task_gets_its_own_question``) — the task is part of
   the identity, not just the plan.
4. **A paused question is still open**
   (``test_a_paused_question_is_reused``).  ``paused`` says the asker
   stopped waiting; the question itself is unanswered, so a new
   terminal event must not pile a second copy of it on the panel.

The audit is driven from the **production entry point**
(:meth:`AutonomousAgent._audit_task_terminal_states`), not by calling
the asking method directly: the wiring is what this pins, and a test
that called the method itself would pass even if the audit never asked.

Hermeticity
-----------
Both the plans root and the state database are redirected into the
test's own ``tmp_path``, so the operator's own tree and database are
never touched.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, List, Optional

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import retry_ledger  # noqa: E402
from agent import (  # noqa: E402
    TERMINAL_STATE_DECISION_SOURCE,
    AutonomousAgent,
)
from config_paths import resolve_state_db_path  # noqa: E402
from hitl import service as hitl_service  # noqa: E402
from hitl.store import HitlStore  # noqa: E402

#: The plan the questions are about.
PLAN_ID = "plan-under-test"


class _FakeTask:
    """The subset of ``SubTask`` the audit reads."""

    def __init__(self, task_id, status="completed", **fields):
        self.id = task_id
        self.status = status
        self.project_dir = fields.get("project_dir")
        self.commit_sha = fields.get("commit_sha")
        self.deliverable = fields.get("deliverable", "code")
        self.report_path = fields.get("report_path")
        self.verification_only = fields.get("verification_only", False)


class _FakeTaskManager:
    def __init__(self, tasks, tasks_file):
        self.tasks = tasks
        self.tasks_file = tasks_file
        self.status_writes: List[tuple] = []

    def update_task_status(self, task_id, status):
        self.status_writes.append((task_id, status))
        for task in self.tasks:
            if task.id == task_id:
                task.status = status


@pytest.fixture()
def plan_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A plan directory, a plans root and a state database of our own."""
    plans = tmp_path / "plans"
    plans.mkdir()
    monkeypatch.setenv("PDT_PLANS_DIR", str(plans))
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(tmp_path / "state.db"))

    plan = plans / PLAN_ID
    plan.mkdir()
    (plan / "tasks.json").write_text("{}", encoding="utf-8")
    return plan


def _agent(plan_dir: Path, tasks, plan_id: str = PLAN_ID) -> AutonomousAgent:
    """An agent built without ``__init__``, holding only what the audit uses."""
    agent = AutonomousAgent.__new__(AutonomousAgent)
    agent.task_manager = _FakeTaskManager(tasks, plan_dir / "tasks.json")
    agent.plan_id = plan_id
    agent.logger = None
    agent._dispatcher_blocked = set()
    agent._session_task_completed_counts = {}
    agent._stalled_retry_timeouts = {}
    return agent


def _write_crash(plan_dir: Path, stamp: str, **fields) -> None:
    logs = plan_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / f"executor_crash_{stamp}.json").write_text(
        json.dumps(fields), encoding="utf-8"
    )


def _questions(plan_id: str = PLAN_ID) -> List[Any]:
    """The terminal-state questions this plan has been asked."""
    return [
        decision
        for decision in hitl_service.list_decisions(plan_id)
        if str(getattr(decision, "source", "")) == TERMINAL_STATE_DECISION_SOURCE
    ]


# ---------------------------------------------------------------------------
# 1 — two terminal events, one question
# ---------------------------------------------------------------------------


def test_two_terminal_events_ask_one_question(plan_dir: Path) -> None:
    """同一个任务崩两次 → 只问一次，库里只有一行。

    这条问题是通过**生产入口**问的：审计跑了一遍（崩溃 → 刹车踩下 →
    问人），又跑了一遍（同一份崩溃记录 → 又一次终态事件）。第二次
    必须复用那条还没被回答的问题。
    """
    _write_crash(
        plan_dir, "20261212T040000000000Z",
        active_task_id="t1",
        death_class=retry_ledger.STATE_CRASHED,
    )
    task = _FakeTask("t1", status="completed")
    agent = _agent(plan_dir, [task])

    first = agent._audit_task_terminal_states()
    second = agent._audit_task_terminal_states()

    first_id = first["actions"]["t1"]["decision_id"]
    second_id = second["actions"]["t1"]["decision_id"]

    assert first_id, first
    assert first_id == second_id, (first_id, second_id)

    questions = _questions()
    assert len(questions) == 1, [q.decision_id for q in questions]
    assert questions[0].decision_id == first_id
    assert questions[0].task_id == "t1"


# ---------------------------------------------------------------------------
# 2 — a settled question can be asked again
# ---------------------------------------------------------------------------


def test_a_settled_question_can_be_asked_again(plan_dir: Path) -> None:
    """问题被回答之后 → 下一次终态事件可以再问一次。

    「open」是有定义的：pending / paused 才是 open。answered、defaulted、
    unroutable 都**已经结掉了** —— 一个答过的任务是可以再崩的，答过它
    的那个人也得能再答一次。
    """
    _write_crash(
        plan_dir, "20261212T040000000000Z",
        active_task_id="t1",
        death_class=retry_ledger.STATE_CRASHED,
    )
    task = _FakeTask("t1", status="completed")
    agent = _agent(plan_dir, [task])

    first = agent._audit_task_terminal_states()
    first_id = first["actions"]["t1"]["decision_id"]
    assert first_id

    with HitlStore(resolve_state_db_path()) as store:
        answered = store.answer_if_pending(
            first_id, "skip", answered_by="tester"
        )
    assert answered, "the question must have been answered"

    second = agent._audit_task_terminal_states()
    second_id = second["actions"]["t1"]["decision_id"]

    assert second_id, second
    assert second_id != first_id, (first_id, second_id)
    assert len(_questions()) == 2, [q.decision_id for q in _questions()]


# ---------------------------------------------------------------------------
# 3 — another task is another question
# ---------------------------------------------------------------------------


def test_another_task_gets_its_own_question(plan_dir: Path) -> None:
    """任务号是问题身份的一部分 —— 另一个任务是另一个问题。

    两个任务都崩了，就该有两个问题：它们要问的事根本不是一回事。
    """
    _write_crash(
        plan_dir, "20261212T040000000000Z",
        active_task_id="t1",
        death_class=retry_ledger.STATE_CRASHED,
    )
    _write_crash(
        plan_dir, "20261212T050000000000Z",
        active_task_id="t2",
        death_class=retry_ledger.STATE_CRASHED,
    )
    tasks = [_FakeTask("t1", status="completed"), _FakeTask("t2", status="completed")]
    agent = _agent(plan_dir, tasks)

    summary = agent._audit_task_terminal_states()

    first_id = summary["actions"]["t1"]["decision_id"]
    second_id = summary["actions"]["t2"]["decision_id"]
    assert first_id and second_id, summary
    assert first_id != second_id, (first_id, second_id)
    assert len(_questions()) == 2, [q.decision_id for q in _questions()]


def test_another_plan_gets_its_own_question(plan_dir: Path) -> None:
    """计划号也是问题身份的一部分 —— 另一个计划是另一个问题。"""
    _write_crash(
        plan_dir, "20261212T040000000000Z",
        active_task_id="t1",
        death_class=retry_ledger.STATE_CRASHED,
    )
    task = _FakeTask("t1", status="completed")
    agent = _agent(plan_dir, [task], plan_id="another-plan")

    summary = agent._audit_task_terminal_states()

    decision_id = summary["actions"]["t1"]["decision_id"]
    assert decision_id, summary
    assert len(_questions("another-plan")) == 1, decision_id
    assert _questions(PLAN_ID) == []


# ---------------------------------------------------------------------------
# 4 — a paused question is still open
# ---------------------------------------------------------------------------


def test_a_paused_question_is_reused(plan_dir: Path) -> None:
    """paused 的问题还是 open —— 下一次终态事件复用它，而不是再问一遍。

    ``paused`` 说的是「提问方不再等了」，问题本身**没有**被回答，所以
    面板上不该出现第二份一模一样的问题。
    """
    _write_crash(
        plan_dir, "20261212T040000000000Z",
        active_task_id="t1",
        death_class=retry_ledger.STATE_CRASHED,
    )
    task = _FakeTask("t1", status="completed")
    agent = _agent(plan_dir, [task])

    first = agent._audit_task_terminal_states()
    first_id = first["actions"]["t1"]["decision_id"]
    assert first_id

    with HitlStore(resolve_state_db_path()) as store:
        paused = store.mark_paused(first_id, note="the asker stopped waiting")
    assert paused, "the question must have been paused"

    second = agent._audit_task_terminal_states()
    second_id = second["actions"]["t1"]["decision_id"]

    assert second_id == first_id, (first_id, second_id)
    assert len(_questions()) == 1, [q.decision_id for q in _questions()]
