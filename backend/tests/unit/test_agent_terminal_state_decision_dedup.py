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
2. **The same evidence is not asked again once it is answered**
   (``test_the_same_evidence_is_not_asked_again_after_an_answer``).
   The answer is **consumed**: it is recorded in the task's ledger
   entry, against the state it was given for, and the brake reads it
   from there.  ``skip`` settles the task — it is not re-launched and
   nobody is asked about it again.  ``relaunch`` grants exactly one
   more attempt
   (``test_a_relaunch_answer_grants_exactly_one_more_attempt``), and
   when that attempt has been given the answer is spent and the task
   is settled the same way.  Before this was pinned, the answer had no
   effect at all: the same crash evidence was asked again and again,
   and ``skip`` and ``relaunch`` did exactly the same thing — nothing.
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


def test_the_same_evidence_is_not_asked_again_after_an_answer(
    plan_dir: Path,
) -> None:
    """问题被回答之后 → 同一份证据不再被问一次。

    旧的行为：答案只有「把连杀计数清零」这一个副作用，**答案本身没人
    读** —— ``skip`` 和 ``relaunch`` 的效果完全一样（都没有），同一份
    崩溃证据被一遍一遍地问。

    现在答案被记进任务的 ledger，刹车读它：``skip`` 把这个任务**结掉**
    —— 不再重拉、不再问人。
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

    # The same evidence is not asked again: there is still exactly one
    # question, and it is the one that was answered.
    assert len(_questions()) == 1, [q.decision_id for q in _questions()]
    action = second["actions"]["t1"]
    assert "decision_id" not in action, second
    assert action["action"] == retry_ledger.ACTION_HOLD_FOR_RESUME, second

    # The answer is what the brake acted on: it is in the ledger, and it
    # is recorded against the state it was given for.
    entry = retry_ledger.read_task_entry(plan_dir, "t1")
    recorded = entry["terminal_state_answer"]
    assert recorded["option"] == "skip", recorded
    assert recorded["state"] == retry_ledger.STATE_CRASHED, recorded


def test_a_relaunch_answer_grants_exactly_one_more_attempt(
    plan_dir: Path,
) -> None:
    """``relaunch`` → 多给**一次**机会，而且只给一次。

    答案不是没有后果的：``relaunch`` 让刹车再放行一次尝试。这一次尝试
    用掉之后，答案就作废了 —— 任务被结掉，不再重拉，也不再问人。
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
        assert store.answer_if_pending(
            first_id, "relaunch", answered_by="tester"
        )

    second = agent._audit_task_terminal_states()

    # The attempt is granted — and the question is not asked again.
    assert second["actions"]["t1"]["action"] == retry_ledger.ACTION_RETRY_ONCE, second
    assert "decision_id" not in second["actions"]["t1"], second
    assert len(_questions()) == 1, [q.decision_id for q in _questions()]

    # The task is put back in the schedule: that is what the granted
    # attempt means.
    assert ("t1", "pending") in agent.task_manager.status_writes, (
        agent.task_manager.status_writes
    )

    # The attempt is granted **once**.  The task is back in the
    # schedule, it runs again and dies again — and the next audit finds
    # the answer spent, so the task is settled.
    task.status = "completed"
    third = agent._audit_task_terminal_states()
    assert third["actions"]["t1"]["action"] == retry_ledger.ACTION_HOLD_FOR_RESUME, third
    assert len(_questions()) == 1, [q.decision_id for q in _questions()]

    entry = retry_ledger.read_task_entry(plan_dir, "t1")
    assert entry["terminal_state_answer"]["granted"] is True, entry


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


# ---------------------------------------------------------------------------
# 5 — the duplicates that are already there are settled
# ---------------------------------------------------------------------------


def _seed_duplicate(
    plan_id: str,
    task_id: str,
    decision_id: str,
    failure_class: str = retry_ledger.STATE_CRASHED,
) -> str:
    """Write a pending terminal-state question by hand.

    This is the residue the reuse rule leaves behind: rows written by a
    version of the framework that asked the same question again and again.
    The audit has to cope with them, so the case plants them the way the
    old code wrote them.

    **The state is carried, because the real rows carry it.**  A
    terminal-state question is identified by the state it is about — the
    answer is filed against that state — so a residue row that did not
    carry one would not be the same question as the one the framework
    asks.  The question text below already says ``'crashed'``; the row
    says so in the field the answer is filed against, too.
    """
    from hitl.models import Decision

    with HitlStore(resolve_state_db_path()) as store:
        store.insert(
            Decision(
                decision_id=decision_id,
                plan_id=plan_id,
                source=TERMINAL_STATE_DECISION_SOURCE,
                task_id=task_id,
                question="Task [t1] ended in state 'crashed'. What should happen to it?",
                options=["relaunch", "skip", "abort_plan"],
                default_option="skip",
                status="pending",
                created_at="2026-12-12T04:00:00",
                updated_at="2026-12-12T04:00:00",
                failure_class=failure_class,
            )
        )
    return decision_id


def test_the_historical_duplicates_are_settled(plan_dir: Path) -> None:
    """三条历史 pending → 审计之后只剩一条 pending。

    去重只挡住**新的**重复：同一任务已经有三条 pending 时，复用其中一条
    并回答它，另外两条还在 —— 而调度闸门是被**任何**一条 open 决策挡住
    的，于是任务永远进不了调度。
    """
    _write_crash(
        plan_dir, "20261212T040000000000Z",
        active_task_id="t1",
        death_class=retry_ledger.STATE_CRASHED,
    )
    _seed_duplicate(PLAN_ID, "t1", "dup-1")
    _seed_duplicate(PLAN_ID, "t1", "dup-2")
    _seed_duplicate(PLAN_ID, "t1", "dup-3")
    task = _FakeTask("t1", status="completed")
    agent = _agent(plan_dir, [task])

    summary = agent._audit_task_terminal_states()
    kept = summary["actions"]["t1"]["decision_id"]
    assert kept, summary

    questions = _questions()
    pending = [q for q in questions if q.status == "pending"]
    assert len(pending) == 1, [(q.decision_id, q.status) for q in questions]
    assert pending[0].decision_id == kept, [q.decision_id for q in questions]


def test_answering_the_question_unblocks_the_task(plan_dir: Path) -> None:
    """回答那条留着的 → 任务真的解除阻塞。

    这是上面那条的**后果**：闸门读的是 open 的决策，被回答的那条不再
    open，所以任务必须重新进入调度。结算重复项用的状态不能是
    ``paused`` —— paused 也算 open（``hitl.service.BLOCKING_STATUSES``），
    那样任务还是被挡着。
    """
    _write_crash(
        plan_dir, "20261212T040000000000Z",
        active_task_id="t1",
        death_class=retry_ledger.STATE_CRASHED,
    )
    _seed_duplicate(PLAN_ID, "t1", "dup-1")
    _seed_duplicate(PLAN_ID, "t1", "dup-2")
    task = _FakeTask("t1", status="completed")
    agent = _agent(plan_dir, [task])

    summary = agent._audit_task_terminal_states()
    kept = summary["actions"]["t1"]["decision_id"]
    assert kept, summary

    assert "t1" in hitl_service.blocked_task_ids(PLAN_ID), (
        "the question is still open, so the task is still held back"
    )

    with HitlStore(resolve_state_db_path()) as store:
        assert store.answer_if_pending(kept, "skip", answered_by="tester")

    assert "t1" not in hitl_service.blocked_task_ids(PLAN_ID), (
        "the task must be schedulable again once the question is answered"
    )


def test_the_settled_duplicates_are_not_open_any_more(plan_dir: Path) -> None:
    """被结算的重复项不是 open —— 审计行里说清楚了是 superseded。"""
    _write_crash(
        plan_dir, "20261212T040000000000Z",
        active_task_id="t1",
        death_class=retry_ledger.STATE_CRASHED,
    )
    _seed_duplicate(PLAN_ID, "t1", "dup-1")
    _seed_duplicate(PLAN_ID, "t1", "dup-2")
    _seed_duplicate(PLAN_ID, "t1", "dup-3")
    task = _FakeTask("t1", status="completed")
    agent = _agent(plan_dir, [task])

    agent._audit_task_terminal_states()

    questions = {q.decision_id: q for q in _questions()}
    settled = [
        decision_id
        for decision_id, decision in questions.items()
        if decision.status == "unroutable"
    ]
    assert sorted(settled) == ["dup-2", "dup-3"], [
        (q.decision_id, q.status) for q in questions.values()
    ]
    # The one that is kept is still the question the operator is asked.
    kept = [q for q in questions.values() if q.status == "pending"]
    assert len(kept) == 1, [(q.decision_id, q.status) for q in questions.values()]


# ---------------------------------------------------------------------------
# 6 — the audit reads the decision table once
# ---------------------------------------------------------------------------


def test_the_audit_reads_the_decisions_once(plan_dir: Path) -> None:
    """整个审计只读一次决策表 —— 不是每个任务读一次。

    审计走遍计划的任务：二十个任务就是二十次「读整张决策表」。这里读
    的是**生产**的读函数，统计的是它的调用次数。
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

    reads: List[str] = []
    original = hitl_service.list_decisions

    def _counting(plan_id, *args, **kwargs):
        reads.append(plan_id)
        return original(plan_id, *args, **kwargs)

    hitl_service.list_decisions = _counting
    try:
        agent._audit_task_terminal_states()
    finally:
        hitl_service.list_decisions = original

    assert len(reads) == 1, reads


# ---------------------------------------------------------------------------
# 7 — the open-decision vocabulary has one definition
# ---------------------------------------------------------------------------


def test_the_open_statuses_are_not_copied_into_the_agent() -> None:
    """「哪些决策还 open」只有一份定义 —— 服务的那一份。

    agent 模块原来自己抄了一份 ``{"pending", "paused"}``。两份词表就是两
    个答案：服务改了一份，另一份还在原地，agent 就会按旧的答案判断
    「这个问题还在不在等」。
    """
    import agent as agent_module

    assert not hasattr(agent_module, "_OPEN_DECISION_STATUSES"), (
        "the open-decision vocabulary must not be copied into the agent"
    )
    source = Path(agent_module.__file__).read_text(encoding="utf-8")
    assert "hitl_service.OPEN_STATUSES" in source, (
        "the agent must ask the service which decisions are open"
    )


# ---------------------------------------------------------------------------
# 7 — the answer settles the duplicates, wherever the brake lands
# ---------------------------------------------------------------------------


def test_answering_one_of_three_duplicates_settles_the_rest(
    plan_dir: Path,
) -> None:
    """三条重复里答了**一条** → 另外两条被结算，闸门松开。

    旧的行为：结算重复项只挂在 ``ACTION_HITL`` 那条分支上。而答案一旦落地，
    刹车读到的就是那个答案，动作是 ``hold_for_resume`` —— 那条分支根本不走，
    于是另外两条永远 pending，``blocked_task_ids`` 一直含这个任务：操作员
    答过了，计划还是进不了调度。

    所以结算住在**答案落地**那条路上（:meth:`AutonomousAgent.
    _consume_answered_terminal_state_decisions`），不依赖动作分支。
    """
    _write_crash(
        plan_dir, "20261212T040000000000Z",
        active_task_id="t1",
        death_class=retry_ledger.STATE_CRASHED,
    )
    _seed_duplicate(PLAN_ID, "t1", "dup-1")
    _seed_duplicate(PLAN_ID, "t1", "dup-2")
    _seed_duplicate(PLAN_ID, "t1", "dup-3")
    task = _FakeTask("t1", status="completed")
    agent = _agent(plan_dir, [task])

    with HitlStore(resolve_state_db_path()) as store:
        assert store.answer_if_pending("dup-1", "skip", answered_by="tester")

    assert "t1" in hitl_service.blocked_task_ids(PLAN_ID), (
        "the two other questions are still open, so the task is still held back"
    )

    agent._audit_task_terminal_states()

    questions = {q.decision_id: q for q in _questions()}
    assert questions["dup-1"].status == "answered", questions["dup-1"]
    assert questions["dup-2"].status == "unroutable", questions["dup-2"]
    assert questions["dup-3"].status == "unroutable", questions["dup-3"]
    assert "t1" not in hitl_service.blocked_task_ids(PLAN_ID), (
        "the answer settled the duplicates, so the task is schedulable again"
    )


# ---------------------------------------------------------------------------
# 8 — the state is part of the question's identity
# ---------------------------------------------------------------------------


def test_a_question_about_another_state_is_not_reused(plan_dir: Path) -> None:
    """``agent_aborted`` 的问题不是 ``crashed`` 的问题。

    身份里带着状态：答案被记在**它给出的那个状态**上，而刹车按状态读答案
    （:func:`retry_ledger.apply_retry_brake`）。复用一条别的问题，等于把答案
    记到错的状态上 —— 那份答案永远不被读，同一份崩溃证据被一遍一遍地问。
    """
    _write_crash(
        plan_dir, "20261212T040000000000Z",
        active_task_id="t1",
        death_class=retry_ledger.STATE_CRASHED,
    )
    _seed_duplicate(
        PLAN_ID, "t1", "aborted-1",
        failure_class=retry_ledger.STATE_AGENT_ABORTED,
    )
    task = _FakeTask("t1", status="completed")
    agent = _agent(plan_dir, [task])

    summary = agent._audit_task_terminal_states()
    created = summary["actions"]["t1"]["decision_id"]
    assert created, summary
    assert created != "aborted-1", (
        "a question about another state is another question — reusing it "
        "would file the answer against the wrong state"
    )

    questions = {q.decision_id: q for q in _questions()}
    assert questions["aborted-1"].status == "pending", questions["aborted-1"]
    assert questions[created].failure_class == retry_ledger.STATE_CRASHED, (
        questions[created]
    )


def test_answering_one_state_settles_only_that_state(plan_dir: Path) -> None:
    """回答只结算**对应状态**的重复项。

    另一条状态的问题仍然 pending：它问的是另一件事，操作员还没回答它。
    """
    _write_crash(
        plan_dir, "20261212T040000000000Z",
        active_task_id="t1",
        death_class=retry_ledger.STATE_CRASHED,
    )
    _seed_duplicate(
        PLAN_ID, "t1", "aborted-1",
        failure_class=retry_ledger.STATE_AGENT_ABORTED,
    )
    task = _FakeTask("t1", status="completed")
    agent = _agent(plan_dir, [task])

    summary = agent._audit_task_terminal_states()
    created = summary["actions"]["t1"]["decision_id"]
    assert created, summary

    with HitlStore(resolve_state_db_path()) as store:
        assert store.answer_if_pending(created, "skip", answered_by="tester")

    agent._audit_task_terminal_states()

    questions = {q.decision_id: q for q in _questions()}
    assert questions[created].status == "answered", questions[created]
    assert questions["aborted-1"].status == "pending", (
        "the answer was given for the crashed state; the agent_aborted "
        "question is another question and nobody answered it"
    )
