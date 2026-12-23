"""同一次修复生成失败，只问一条 HITL（2026-12-22）。

What this pins
--------------
2026-12-22 22:23:32 的实测：第 4 轮的修复任务生成返回了一条不能解析成
修复任务的回复（模型只回了一个裸 task 对象 → ``empty_parse``，0 条修复
任务）。**同一个事件**从四个互不知道对方的提问点各自发出一条问题，
操作员在同一秒里收到了 4 条「⏳ HITL 决策待处理」。

四个提问点都是**同一个事件**的四个视角：

* ``orchestrator._ask_human_about_unusable_repair_content`` —— 模型原文；
* ``verification_loop._ask_human_about_unusable_repair`` —— 本轮失败的点；
* ``verification_loop._ask_human_about_dead_end_without_repair`` —— 有失败
  却一条修复任务都没有；
* ``verification_loop._ask_human_about_repair_budget_exhausted`` —— 轮次
  预算用尽。

所以这个事件只问一次：第一条问题还开着（pending / paused）的时候，其余
三个视角不再问。

本文件钉住的是：

1. **那个形状只产生一条问题**（验收样例）—— 修复前是 4 条。
2. **那条问题仍然说得清发生了什么** —— 模型原文与失败的 VP 清单都在里面，
   去重没有把它变成空话。
3. **事件仍然到达人** —— 一条都还没问过时，dead-end 那一支照问不误。
4. **别的族不受影响** —— out-of-scope 的问题一个 VP 一问，与本族无关。
5. **提问 fail-open** —— 决策库读不出来时照问：读不出重复是噪音，读不出
   问题则是一个悄悄死掉的计划。

The entry point is the production one
--------------------------------------
The case drives ``VerificationOrchestrator.check_cycle_conditions`` — the
method the auto-loop calls — so the orchestrator's own question is asked
by the **production** path, not by a hand-written call into a private
method.  The three loop-side views are then asked the way the loop asks
them.

Test command::

    pytest backend/tests/unit/test_repair_hitl_one_question.py -v
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Tuple
from unittest.mock import patch

import inspect
import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

# ``server`` first: ``verification_loop`` imports it and ``server`` imports
# back, so importing the inner one first trips the cycle.
import server  # noqa: E402,F401
import verification_loop  # noqa: E402
from config_paths import resolve_state_db_path  # noqa: E402
from hitl.store import HitlStore  # noqa: E402
from repair_generator import RepairGenerationError  # noqa: E402
from verification.orchestrator import (  # noqa: E402
    OUT_OF_SCOPE_OPTIONS,
    REPAIR_UNUSABLE_OPTIONS,
    VerificationOrchestrator,
)

#: The plan the round fails on.
PLAN_ID = "p-one-question"

#: The round the incident happened in.
ROUND = 4

#: The point that failed in that round.
VP_ID = "VP-029"


# ---------------------------------------------------------------------------
# The fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def state_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A state database that belongs to this test."""
    db = tmp_path / "state.db"
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(db))
    return db


@pytest.fixture
def delivered(monkeypatch: pytest.MonkeyPatch) -> None:
    """The outlet says the question reached somebody.

    A question nobody was delivered to is settled as ``unroutable`` on the
    spot, and a settled question is not an **open** one — so the family's
    guard would not see it.  The delivery is not what this file is about,
    so it is replaced by the one answer that keeps the question open.
    """
    import hitl.service as hitl_service

    monkeypatch.setattr(
        hitl_service,
        "dispatch",
        lambda *_a, **_kw: SimpleNamespace(delivered=1),
    )


def _write_plan_state(plan_dir: Path) -> None:
    state = {
        "plan_id": plan_dir.name,
        "current_phase": "executing",
        "completed_phases": ["execution"],
        "review_rounds": {"prd": 0, "arch": 0, "test": 0},
        "flags": {},
        "verification": {
            "status": "pending",
            "round": 0,
            "max_rounds": 3,
            "stop_reason": None,
        },
    }
    (plan_dir / "plan_state.json").write_text(
        json.dumps(state), encoding="utf-8"
    )


def _failed_report() -> Dict[str, Any]:
    """The round's report: one failed point."""
    return {
        "overall_status": "FAILED",
        "verification_results": [
            {
                "id": VP_ID,
                "status": "FAILED",
                "title": "login returns 500",
                "actual_result": "assert 0 == 1",
                "evidence": "tests/test_x.py::test_y",
            },
        ],
        "requirement_deviations": [],
    }


def _unusable_content() -> List[Dict[str, Any]]:
    """The model's own words — one attributed fragment, one not.

    This is the incident's shape: the reply carried content about one
    point and content that named no point at all.
    """
    return [
        {
            "vp_id": VP_ID,
            "text": "这个判据本身写错了",
            "kind": "unknown_key:escalations",
        },
        {
            "vp_id": None,
            "text": "我改不了这一条",
            "kind": "unknown_key:escalations",
        },
    ]


def _orchestrator(
    tmp_path: Path,
    unusable_content: List[Dict[str, Any]],
) -> Tuple[Any, Path, Dict[str, Any], Dict[str, Any]]:
    """Run one failed round through the **production** orchestrator path.

    The repair generator answers with a reply that cannot be turned into a
    repair task, so the round raises the structural failure the incident
    had, and the orchestrator asks its own question about it.

    Returns ``(orchestrator, plan_dir, report, result)``.
    """
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    project_dir = tmp_path / "projects" / "project"
    project_dir.mkdir(parents=True, exist_ok=True)
    _write_plan_state(plan_dir)

    report = _failed_report()
    failed_vps = [
        {"id": VP_ID, "title": "login returns 500", "priority": "high"},
    ]

    with patch(
        "verification.verification_report_reader.extract_failed_vps_with_paths",
        return_value=failed_vps,
    ), patch("verification.orchestrator.VerificationAgent"), \
         patch("verification.orchestrator.RepairTaskGenerator"), \
         patch("repair_generator.RepairTaskAssembler") as assembler:
        assembler.return_value.assemble.return_value = []

        orch = VerificationOrchestrator(plan_dir, project_dir, object())
        orch.verification_agent.run_full_verification.return_value = report
        orch.repair_generator.generate_repair_contents.side_effect = (
            RepairGenerationError(
                "the reply held no usable task",
                round_number=ROUND,
                failed_vp_ids=[VP_ID],
                kind="empty_parse",
            )
        )
        orch.repair_generator.last_unusable_content = list(unusable_content)

        orch.start_verification_cycle(round_number=ROUND)
        result = orch.check_cycle_conditions(report, round_number=ROUND)

    return orch, plan_dir, report, result


def _decisions() -> List[Any]:
    """The plan's decisions, as the store holds them."""
    with HitlStore(resolve_state_db_path()) as store:
        return list(store.list_by_plan(PLAN_ID))


def _ask_the_loop_views(
    orch: Any, plan_dir: Path, report: Dict[str, Any],
) -> None:
    """Ask the three loop-side views of the same event, in the loop's order."""
    verification_loop._ask_human_about_unusable_repair(
        orch,
        plan_dir,
        ROUND,
        {"repair_generation_error_kind": "empty_parse"},
        report,
    )
    verification_loop._ask_human_about_dead_end_without_repair(
        orch, plan_dir, ROUND, "1 个失败项",
    )
    _ask_the_budget_view(plan_dir)


def _ask_the_budget_view(plan_dir: Path) -> None:
    """Ask the budget tail's view of the event.

    The tail's round argument only exists in the fixed code — the
    negative control runs this file against the base source, where the
    tail does not know a round — so it is passed when the signature takes
    it.  What this file asserts is the **number** of questions, not the
    signature; the round itself is pinned by
    :func:`test_the_budget_question_carries_the_round_of_the_failing_generation`.
    """
    budget = verification_loop._ask_human_about_repair_budget_exhausted
    if "round_number" in inspect.signature(budget).parameters:
        budget(
            plan_dir, ROUND, "the reply held no usable task",
            "empty_parse", ROUND,
        )
    else:
        budget(
            plan_dir, ROUND, "the reply held no usable task", "empty_parse",
        )


# ---------------------------------------------------------------------------
# 1 — the acceptance shape: one event, one question
# ---------------------------------------------------------------------------


def test_the_incident_shape_asks_exactly_one_question(
    tmp_path: Path, state_db: Path, delivered: None,
) -> None:
    """同一次修复生成失败 → 恰好一条问题。

    修复前这个形状在同一轮里建了 4 条 verification 决策（其中 2 条来自
    orchestrator 的内容问题 —— 按归属分组，VP-029 一组、无法归属一组）。
    """
    orch, plan_dir, report, result = _orchestrator(
        tmp_path, _unusable_content(),
    )

    # The production path reached the structural failure and asked.
    assert result.get("repair_generation_error_kind") == "empty_parse"

    _ask_the_loop_views(orch, plan_dir, report)

    decisions = _decisions()
    assert len(decisions) == 1, [
        (d.source, d.vp_id, d.round, d.options) for d in decisions
    ]
    decision = decisions[0]
    assert decision.source == "verification"
    assert decision.round == ROUND
    assert decision.status == "pending"
    assert decision.options == list(REPAIR_UNUSABLE_OPTIONS)


def test_the_one_question_still_says_what_happened(
    tmp_path: Path, state_db: Path, delivered: None,
) -> None:
    """去重没有把问题变成空话：模型原文与失败的 VP 清单都在里面。

    这一条问题可能就是操作者关于这个事件**唯一**看到的一条，所以它必须
    自带上下文。
    """
    orch, plan_dir, report, result = _orchestrator(
        tmp_path, _unusable_content(),
    )

    _ask_the_loop_views(orch, plan_dir, report)

    decisions = _decisions()
    assert len(decisions) == 1
    question = decisions[0].question

    # The model's own words — every fragment, attributed or not.
    assert "这个判据本身写错了" in question
    assert "我改不了这一条" in question
    # The failed points that are pending repair.
    assert VP_ID in question


def test_the_first_view_is_the_one_that_asks(
    tmp_path: Path, state_db: Path, delivered: None,
) -> None:
    """The orchestrator's content question is the one that reaches a human.

    It is the first of the four views to run, and it is the one that
    carries the model's own words — so it is the one the operator reads.
    """
    orch, plan_dir, report, result = _orchestrator(
        tmp_path, _unusable_content(),
    )

    decisions = _decisions()
    assert len(decisions) == 1
    assert decisions[0].vp_id is None, (
        "the reply names one point and one unattributed fragment, so the "
        "question is about the plan rather than about that point"
    )


# ---------------------------------------------------------------------------
# 2 — the event still reaches a human
# ---------------------------------------------------------------------------


def test_the_budget_question_carries_the_round_of_the_failing_generation(
    tmp_path: Path, state_db: Path, delivered: None,
) -> None:
    """预算问题带着失败生成的那一轮。

    这条尾巴跑在循环结束之后，它自己不知道轮次；轮次是那条失败生成发生
    的那一轮。没有轮次，「同一轮」就无从判断，这条尾巴也就认不出前面
    那条关于同一个事件的问题。
    """
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)

    decision_id = verification_loop._ask_human_about_repair_budget_exhausted(
        plan_dir, ROUND, "the reply held no usable task", "empty_parse", ROUND,
    )

    assert decision_id
    decisions = _decisions()
    assert len(decisions) == 1
    assert decisions[0].round == ROUND

def test_the_dead_end_is_still_asked_when_nothing_was_asked_yet(
    tmp_path: Path, state_db: Path, delivered: None,
) -> None:
    """「有真的失败、却没有任何修复任务」时仍然要问人。

    这是 dead-end 那一支的原意：去重只压掉**重复**的问题，不压掉第一个。
    """
    orch, plan_dir, report, result = _orchestrator(
        tmp_path, [],
    )

    assert not _decisions(), "the round left unusable content, so nothing"

    verification_loop._ask_human_about_dead_end_without_repair(
        orch, plan_dir, ROUND, "1 个失败项",
    )

    decisions = _decisions()
    assert len(decisions) == 1
    assert decisions[0].options == list(REPAIR_UNUSABLE_OPTIONS)
    assert "no repair task" in decisions[0].question


# ---------------------------------------------------------------------------
# 3 — other families are not touched
# ---------------------------------------------------------------------------


def test_a_question_of_another_family_is_not_suppressed(
    tmp_path: Path, state_db: Path, delivered: None,
) -> None:
    """别的族照问：out-of-scope 是**一个 VP 一个问题**，不是同一个事件。

    这一族与「修复生成不可用」无关：每个 VP 各问各的。
    """
    orch, plan_dir, report, result = _orchestrator(
        tmp_path, _unusable_content(),
    )

    orch._ask_a_human_about(
        {"id": "VP-777", "actual_result_summary": "not in scope"},
        None,
        ROUND,
    )

    decisions = _decisions()
    assert len(decisions) == 2, [
        (d.source, d.vp_id, d.options) for d in decisions
    ]
    out_of_scope = [
        d for d in decisions if d.options == list(OUT_OF_SCOPE_OPTIONS)
    ]
    assert len(out_of_scope) == 1
    assert out_of_scope[0].vp_id == "VP-777"


# ---------------------------------------------------------------------------
# 4 — the question is fail-open
# ---------------------------------------------------------------------------


def test_the_question_is_still_asked_when_the_store_cannot_be_read(
    tmp_path: Path, state_db: Path, delivered: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """决策库读不出来 → 照问。

    读不出重复只是噪音；读不出问题则是一个悄悄死掉的计划。
    """
    import hitl.service as hitl_service

    def _boom(*_a: Any, **_kw: Any) -> List[Any]:
        raise RuntimeError("the decision store is not reachable")

    monkeypatch.setattr(hitl_service, "list_decisions", _boom)

    orch, plan_dir, report, result = _orchestrator(
        tmp_path, _unusable_content(),
    )

    decisions = _decisions()
    assert len(decisions) == 1, (
        "the question was swallowed because the store could not be read"
    )
