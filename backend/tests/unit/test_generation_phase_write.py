"""生成阶段的写入：只写权威记录，不派生执行器（2026-11-13）。

背景
----
PRD / 架构 / 测试生成阶段不是「执行」阶段 —— 它们不进入任务队列，不派发
任何执行器，只往权威记录里写一笔。PRD 的硬约束就是这么写的：
「PRD / 架构 / 测试生成阶段不进入任务队列，只写权威记录」。

这里把这条约束落成可测的四件事，在一次真实的相位推进上：

1. **相位与版本一起走完一个事务** —— 写的是 ``PlanState._save_state`` →
   ``RoutingRepository.write_plan_state`` → ``state_authority.apply``，
   期望里带着调用方**读到**的那个版本，所以两个数在一个事务里一起动；
2. **执行器三列仍然是 NULL** —— 生成阶段没有执行器可言；
3. **不派生任何子进程** —— 没有 ``plan_execution`` 行，计划的进程账本上
   一条记录也没有；
4. **不产生任何事实行** —— 事实通道（``executor_facts.jsonl``）是执行器
   写的，生成阶段不写。

第 1 条里那个「版本会变吗」曾是一个悬案：``routing_repository`` 的文档说它
「不拥有 version」，看上去版本不会动。实际上版本由权威拥有、由权威自增 ——
所以版本**会**动，而且必须和相位在同一个事务里动。这条测试把这个事实钉住。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Dict, List

import executor_facts
import process_ledger
from plan_state import PlanState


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


def _execution_rows(state_db: Path, plan_id: str) -> List[Dict[str, Any]]:
    """Every ``plan_execution`` row of ``plan_id``."""
    conn = sqlite3.connect(str(state_db))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT * FROM plan_execution WHERE plan_id = ?", (plan_id,)
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# The phase and the version move together
# ---------------------------------------------------------------------------


def test_a_generation_phase_advance_moves_the_phase_and_the_version(
    isolated_data_root, make_plan
) -> None:
    """The write is one transaction: the phase moved, so the version moved with it."""
    plan_id = make_plan(phase="interview_complete", version=5, epoch=1)
    plan_dir = isolated_data_root.plan_dir(plan_id)

    PlanState(plan_dir).transition_to("prd_generation")

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "prd_generation"
    # The version is the authority's, and the authority counts every
    # committed write: the phase cannot move without it.
    assert row["version"] == 6


def test_the_generation_phase_advance_is_audited(
    isolated_data_root, make_plan
) -> None:
    """The write went through the authority, so the authority has a row for it."""
    plan_id = make_plan(phase="interview_complete", version=5, epoch=1)
    plan_dir = isolated_data_root.plan_dir(plan_id)

    PlanState(plan_dir).transition_to("prd_generation")

    rows = _audit_rows(isolated_data_root.state_db, plan_id)
    assert len(rows) == 1
    assert rows[0]["outcome"] == "applied"
    assert "prd_generation" in str(rows[0]["detail"])


def test_a_generation_phase_advance_leaves_the_executor_columns_null(
    isolated_data_root, make_plan
) -> None:
    """A generation phase has no executor, and the row says so."""
    plan_id = make_plan(phase="interview_complete", version=5, epoch=1)
    plan_dir = isolated_data_root.plan_dir(plan_id)
    before = _routing_row(isolated_data_root.state_db, plan_id)

    PlanState(plan_dir).transition_to("prd_generation")

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["executor_role"] is None
    assert row["executor_pid"] is None
    assert row["executor_token"] is None
    # The generation the row was born with is still the generation it
    # names: the write did not mint an executor, so it did not touch
    # the executor's columns at all.
    assert row["executor_epoch"] == before["executor_epoch"] == 1


# ---------------------------------------------------------------------------
# Nothing is dispatched
# ---------------------------------------------------------------------------


def test_a_generation_phase_advance_spawns_no_process(
    isolated_data_root, make_plan
) -> None:
    """No execution row, no ledger record: nothing was handed to anybody."""
    plan_id = make_plan(phase="interview_complete", version=5, epoch=1)
    plan_dir = isolated_data_root.plan_dir(plan_id)

    PlanState(plan_dir).transition_to("prd_generation")

    assert _execution_rows(isolated_data_root.state_db, plan_id) == []
    assert process_ledger.live_records(plan_dir) == {}
    assert not process_ledger.ledger_path(plan_dir).exists()


def test_a_generation_phase_advance_writes_no_facts(
    isolated_data_root, make_plan
) -> None:
    """The fact channel belongs to the executor; a generation phase writes none."""
    plan_id = make_plan(phase="interview_complete", version=5, epoch=1)
    plan_dir = isolated_data_root.plan_dir(plan_id)

    PlanState(plan_dir).transition_to("prd_generation")

    facts_path = executor_facts.facts_path(plan_dir)
    assert not facts_path.exists()
    assert list(executor_facts.read_facts(facts_path)) == []


# ---------------------------------------------------------------------------
# The write carries the version the caller read
# ---------------------------------------------------------------------------


def test_a_stale_expectation_moves_nothing(
    isolated_data_root, make_plan
) -> None:
    """The expectation names the version the caller read, so a stale write loses.

    The write is refused when the row is not what the caller saw — and the
    refusal moves nothing: neither the phase nor the version.  This is the
    other half of "the expectation carries the version the caller read":
    carrying it is what makes the write safe, and carrying a stale one is
    what makes it harmless.
    """
    from state_authority import (
        Actor,
        Expectation,
        ReasonCode,
        Transition,
        apply,
    )

    plan_id = make_plan(phase="interview_complete", version=5, epoch=1)

    result = apply(
        plan_id,
        Expectation(phase="interview_complete", version=4, epoch=1),
        Transition(target_phase="prd_generation", reason="stale_generation_write"),
        Actor(role="route"),
    )

    assert result.ok is False
    assert result.code == ReasonCode.VERSION_CONFLICT

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "interview_complete"
    assert row["version"] == 5
