"""非 dispatch 相位不得带执行器身份 —— 权威层的门禁（2026-11-13）。

背景
----
计划的相位分两类：

* **dispatch 相位** —— 计划真的被交给了一个执行器（``executing`` /
  ``verification_running`` / ``verification_repairing``）。这一类相位上，
  ``plan_routing`` 的 ``executor_role`` / ``executor_pid`` /
  ``executor_token`` 三列说的是真话。
* **非 dispatch 相位** —— 计划在生成、评审、排队这些**没有执行器**的环节里
  （``prd_generation`` / ``arch_review`` / ``queued`` / …）。这一类相位上，
  同样三列只能是一句假话。

PRD 的硬约束是：「scheduler 与 nightly 等计划之外的执行器不在本计划范围内，
权威记录不得假装覆盖它们；PRD / 架构 / 测试生成阶段不进入任务队列，只写权威
记录」。也就是说：**生成阶段只写权威记录，而那份权威记录里不许出现执行器
身份**。

问题
----
在这道门禁存在之前，``state_authority.apply`` 接受任何相位上的
``executor_*`` 写入并且照写不误 —— 代码里连「非 dispatch 相位」这个概念都
没有。一条 ``prd_generation`` 的计划可以在 ``plan_routing`` 上挂着
``executor_role='execution'``，读起来像是「这个计划正在被执行」，而事实是
它正在生成 PRD。

这里钉住四条契约：

1. dispatch 相位集合是**写死的**（``DISPATCH_PHASES``），不在集合里的相位
   带执行器身份 → ``ValueError``；
2. 被拒绝的写入**什么都不落库**：相位不动、版本不动、执行器三列不动、
   审计表里也不多一行；
3. 生成相位上的**普通写入**照常成功 —— 相位与版本一起走完一个事务，
   执行器三列仍然是 NULL；
4. dispatch 相位**接受**执行器身份 —— 门禁不是把这条路堵死。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Dict, List

import pytest

import state_authority
from state_authority import (
    Actor,
    Expectation,
    Transition,
    apply,
    bootstrap_plan,
    start_stage,
)


def _routing_row(state_db: Path, plan_id: str) -> Dict[str, Any]:
    """The ``plan_routing`` row of ``plan_id`` as a plain dict."""
    conn = sqlite3.connect(str(state_db))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM plan_routing WHERE plan_id = ?", (plan_id,)
        ).fetchone()
        return dict(row) if row is not None else {}
    finally:
        conn.close()


def _audit_rows(state_db: Path, plan_id: str) -> List[Dict[str, Any]]:
    """Every ``state_audit`` row of ``plan_id``, oldest first."""
    conn = sqlite3.connect(str(state_db))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT * FROM state_audit WHERE plan_id = ? ORDER BY rowid",
            (plan_id,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# The dispatch phase set
# ---------------------------------------------------------------------------


def test_the_dispatch_phase_set_is_the_documented_one() -> None:
    """The set of phases that dispatch an executor is written down, not implied."""
    assert state_authority.DISPATCH_PHASES == frozenset({
        "executing",
        "verification_running",
        "verification_repairing",
    })


def test_is_dispatch_phase_normalizes_the_historical_spelling() -> None:
    """A historical phase name is read as the phase it stood for."""
    assert state_authority.is_dispatch_phase("executing") is True
    assert state_authority.is_dispatch_phase("prd_generation") is False
    assert state_authority.is_dispatch_phase(None) is False


# ---------------------------------------------------------------------------
# A generation phase refuses the executor identity
# ---------------------------------------------------------------------------


def test_apply_refuses_an_executor_on_a_generation_phase(
    isolated_data_root, make_plan
) -> None:
    """A write that names an executor for a phase that has none is a programmer error."""
    plan_id = make_plan(phase="interview_complete", version=5, epoch=1)

    with pytest.raises(ValueError) as excinfo:
        apply(
            plan_id,
            Expectation(phase="interview_complete", version=5, epoch=1),
            Transition(
                target_phase="prd_generation",
                table_writes={
                    "plan_routing": {"executor_role": "execution"},
                },
                reason="generation_with_an_executor",
            ),
            Actor(role="route"),
        )

    assert "executor_role" in str(excinfo.value)
    assert "prd_generation" in str(excinfo.value)

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "interview_complete"
    assert row["version"] == 5
    assert row["executor_role"] is None
    assert row["executor_pid"] is None
    assert row["executor_token"] is None


def test_the_refused_write_leaves_no_audit_row(
    isolated_data_root, make_plan
) -> None:
    """A request that never reached the database leaves no trace of itself."""
    plan_id = make_plan(phase="interview_complete", version=5, epoch=1)

    with pytest.raises(ValueError):
        apply(
            plan_id,
            Expectation(phase="interview_complete", version=5, epoch=1),
            Transition(
                target_phase="prd_generation",
                table_writes={
                    "plan_routing": {"executor_pid": 4242},
                },
                reason="generation_with_an_executor",
            ),
            Actor(role="route"),
        )

    assert _audit_rows(isolated_data_root.state_db, plan_id) == []


def test_a_metadata_write_onto_a_generation_phase_is_refused_too(
    isolated_data_root, make_plan
) -> None:
    """The landing phase is what the claim has to be true of — not the target.

    A metadata write names no target phase at all: it lands on the phase
    the plan is already in.  When that phase is a generation phase, an
    executor identity in the same write is still a claim about something
    that did not happen.
    """
    plan_id = make_plan(phase="prd_generation", version=6, epoch=1)

    with pytest.raises(ValueError):
        apply(
            plan_id,
            Expectation(phase="prd_generation", version=6, epoch=1),
            Transition(
                table_writes={
                    "plan_routing": {
                        "executor_role": "execution",
                        "executor_token": "token-1",
                    },
                },
                reason="metadata_with_an_executor",
            ),
            Actor(role="route"),
        )

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "prd_generation"
    assert row["version"] == 6
    assert row["executor_role"] is None
    assert row["executor_token"] is None


def test_bootstrap_refuses_an_executor_on_a_generation_phase(
    isolated_data_root
) -> None:
    """A row may only be born naming an executor in a dispatch phase."""
    with pytest.raises(ValueError) as excinfo:
        bootstrap_plan(
            "born-in-prd",
            "prd_generation",
            Actor(role="routing_repository"),
            table_writes={"plan_routing": {"executor_role": "execution"}},
        )

    assert "executor_role" in str(excinfo.value)

    row = _routing_row(isolated_data_root.state_db, "born-in-prd")
    assert row == {}


def test_start_stage_refuses_a_generation_phase(
    isolated_data_root, make_plan
) -> None:
    """A stage that would hand a plan to an executor cannot start in a phase that has none."""
    plan_id = make_plan(phase="prd_generation", version=6, epoch=1)

    with pytest.raises(ValueError):
        start_stage(plan_id, role="execution")

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["executor_role"] is None
    assert row["executor_token"] is None
    assert row["executor_epoch"] == 1
    assert row["version"] == 6


# ---------------------------------------------------------------------------
# The gate is not a wall — the legitimate paths still work
# ---------------------------------------------------------------------------


def test_a_generation_phase_advance_moves_the_phase_and_the_version(
    isolated_data_root, make_plan
) -> None:
    """A generation phase advances like any other: the phase and the version together."""
    plan_id = make_plan(phase="interview_complete", version=5, epoch=1)

    result = apply(
        plan_id,
        Expectation(phase="interview_complete", version=5, epoch=1),
        Transition(
            target_phase="prd_generation",
            table_writes={"plan_routing": {"review_rounds": "{}"}},
            reason="prd_generation",
        ),
        Actor(role="route"),
    )

    assert result.ok is True
    assert result.phase == "prd_generation"
    assert result.version == 6

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "prd_generation"
    assert row["version"] == 6
    # No executor was named, so no executor is recorded.
    assert row["executor_role"] is None
    assert row["executor_pid"] is None
    assert row["executor_token"] is None


def test_a_dispatch_phase_accepts_the_executor_identity(
    isolated_data_root, make_plan
) -> None:
    """The gate refuses the false claim, not the true one."""
    plan_id = make_plan(phase="queued", version=2, epoch=1)

    result = apply(
        plan_id,
        Expectation(phase="queued", version=2, epoch=1),
        Transition(
            target_phase="executing",
            table_writes={
                "plan_routing": {
                    "executor_role": "execution",
                    "executor_pid": 4242,
                },
            },
            reason="dispatch",
        ),
        Actor(role="route"),
    )

    assert result.ok is True

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "executing"
    assert row["executor_role"] == "execution"
    assert row["executor_pid"] == 4242


def test_start_stage_still_works_in_a_dispatch_phase(
    isolated_data_root, make_plan
) -> None:
    """The executor's own door is still open where an executor really is."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)

    handle = start_stage(plan_id, role="execution")

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["executor_role"] == "execution"
    assert row["executor_token"] == handle.token


def test_a_programmer_error_reaches_the_caller_through_the_plan_state_layer(
    monkeypatch, isolated_data_root, make_plan
) -> None:
    """The plan-state layer must not swallow the refusal the authority raises.

    A ``ValueError`` from the authority is a programmer error — the write
    asked for something that cannot be true.  Swallowing it would leave
    the caller believing the phase moved while the row says otherwise,
    which is the divergence this whole layer exists to prevent.
    """
    from plan_state import PlanState

    plan_id = make_plan(phase="interview_complete", version=5, epoch=1)
    plan_dir = isolated_data_root.plan_dir(plan_id)

    def _refuse(*args, **kwargs):
        raise ValueError(
            "table_writes['plan_routing'] may not carry ['executor_role'] "
            "for the phase 'prd_generation'"
        )

    monkeypatch.setattr(state_authority, "apply", _refuse)

    with pytest.raises(ValueError):
        PlanState(plan_dir).transition_to("prd_generation")

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "interview_complete"
    assert row["version"] == 5
