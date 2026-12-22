"""The round counter only ever goes UP.

The contract
------------
``plan_verification.round`` is the ONE authority for "which round is this
plan on" (arch decision point 1 / PRD decision point 0).  A caller that
enters the verification phase NAMES the round it starts on
(:meth:`PlanState.begin_verification`), and the counter it names may not
be lower than the round the authoritative row already carries.

Why it matters
--------------
Before the guard existed, ``begin_verification(round_n=1)`` was accepted
while the authoritative row carried round 3: the method only validated
the TYPE of ``round_n`` and its LOWER bound (``round_n >= 1``), never its
relation to the authority.  The call wrote round 1 over round 3 — the
counter went backwards, the plan looked like it had spent fewer rounds
than it had, and every budget check downstream reads that number.

So:

  * a round BELOW the authoritative one is REFUSED (``ValueError``);
  * a round EQUAL to the authoritative one is ACCEPTED — re-entering on
    the very round the plan is on is a legal path;
  * a round ABOVE it is ACCEPTED, and the authoritative row stores it;
  * the refusal happens BEFORE anything is written: the row keeps the
    round it carried, the phase does not move, and the in-memory copy
    does not change either;
  * the refusal is not bypassed by the "already in a verification phase"
    early return — a plan sitting in a verification phase does not get to
    lower its own counter;
  * a plan with no authoritative row (or a row carrying round 0) has no
    lower bound, so any round of 1 or more is accepted.

Hermeticity
-----------
The round lives in a real SQLite row, so the defect is only visible when
the write and the read hit the SAME store.  Everything here therefore
runs against a per-test state database: the row is seeded through the
production repository and the plan's phase through the authority harness.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Optional

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import plan_state as plan_state_mod  # noqa: E402
from state_machine.repositories.verification_repository import (  # noqa: E402
    VerificationRepository,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _seed_round_row(
    isolated_data_root: Any,
    plan_id: str,
    round_n: int,
    *,
    status: str = "running",
) -> None:
    """把权威行种成「已经走到第 ``round_n`` 轮」。

    The row is written through the production repository — the same door
    the application uses — so the round under test is the round the
    application would read back.
    """
    conn = isolated_data_root.connect()
    try:
        VerificationRepository(conn).insert(
            plan_id,
            verification_status=status,
            round=round_n,
            max_rounds=5,
            verification_stop_reason=None,
            results=None,
            verdicts=[],
            execution_results=[],
            started_at="2026-12-21T00:00:00Z",
        )
    finally:
        conn.close()


def _authoritative_row(isolated_data_root: Any, plan_id: str) -> Optional[Any]:
    """读回权威行（没有行时是 ``None``）。"""
    conn = isolated_data_root.connect()
    try:
        return VerificationRepository(conn).current(plan_id)
    finally:
        conn.close()


def _authoritative_round(isolated_data_root: Any, plan_id: str) -> Optional[int]:
    """读回权威行上的轮次。"""
    row = _authoritative_row(isolated_data_root, plan_id)
    return None if row is None else row.get("round")


# ---------------------------------------------------------------------------
# The refusal
# ---------------------------------------------------------------------------


def test_a_round_below_the_authoritative_one_is_refused(
    isolated_data_root, make_plan,
) -> None:
    """命名一个低于权威行的轮次 → 抛 ``ValueError``。

    The authoritative row carries round 3; naming round 1 renames the
    plan backwards, so the call is refused.  Before the guard existed this
    call succeeded and wrote round 1 over round 3.
    """
    plan_id = make_plan(phase="executing", plan_id="p-auth-lower")
    plan_dir = isolated_data_root.plan_dir(plan_id)
    _seed_round_row(isolated_data_root, plan_id, round_n=3)

    ps = plan_state_mod.PlanState(plan_dir)
    ps.reload()
    assert ps.get_verification_round() == 3, (
        "测试前提不成立：权威行的轮次没有被读成 3"
    )

    with pytest.raises(ValueError) as excinfo:
        ps.begin_verification(round_n=1)

    message = str(excinfo.value)
    assert "authoritative" in message, (
        f"拒绝的理由必须说明是权威行决定的；实际消息：{message!r}"
    )
    assert "3" in message, (
        f"拒绝的理由必须带上权威行此刻携带的轮次；实际消息：{message!r}"
    )


def test_the_refusal_writes_neither_the_round_nor_the_phase(
    isolated_data_root, make_plan,
) -> None:
    """被拒的调用什么都不写：轮次、相位、内存副本都不变。

    The refusal happens BEFORE this method's first assignment, so a
    refused call is not a partial write — it is no write at all.  The
    check reads the row back through a FRESH instance, so a cached copy
    that merely forgot to change cannot make this pass.
    """
    plan_id = make_plan(phase="executing", plan_id="p-auth-no-write")
    plan_dir = isolated_data_root.plan_dir(plan_id)
    _seed_round_row(isolated_data_root, plan_id, round_n=3)

    ps = plan_state_mod.PlanState(plan_dir)
    ps.reload()

    with pytest.raises(ValueError):
        ps.begin_verification(round_n=2)

    assert _authoritative_round(isolated_data_root, plan_id) == 3, (
        "被拒的 begin_verification 不得改写权威行的轮次"
    )
    assert ps.get_verification_round() == 3, (
        "被拒的 begin_verification 不得改写内存里的轮次"
    )
    assert ps.get_current_phase() == "executing", (
        "被拒的 begin_verification 不得移动相位"
    )

    fresh = plan_state_mod.PlanState(plan_dir)
    fresh.reload()
    assert fresh.get_current_phase() == "executing", (
        "被拒的 begin_verification 不得把相位写进状态库"
    )
    assert fresh.get_verification_round() == 3, (
        "被拒的 begin_verification 不得把轮次写进状态库"
    )


# ---------------------------------------------------------------------------
# The two rounds that ARE allowed
# ---------------------------------------------------------------------------


def test_the_round_the_authoritative_row_carries_is_accepted(
    isolated_data_root, make_plan,
) -> None:
    """命名**等于**权威行的轮次仍然被允许。

    The guard compares "lower than", not "must be greater than" — a
    re-entry that names the very round the plan is on is a legal path
    and must keep working.
    """
    plan_id = make_plan(phase="executing", plan_id="p-auth-equal")
    plan_dir = isolated_data_root.plan_dir(plan_id)
    _seed_round_row(isolated_data_root, plan_id, round_n=3)

    ps = plan_state_mod.PlanState(plan_dir)
    ps.reload()

    ps.begin_verification(round_n=3)

    assert _authoritative_round(isolated_data_root, plan_id) == 3, (
        "命名等于权威行的轮次必须照旧写进去"
    )
    assert ps.get_current_phase() == "verification", (
        "命名等于权威行的轮次必须照旧完成相位移动"
    )


def test_a_round_above_the_authoritative_one_is_accepted_and_stored(
    isolated_data_root, make_plan,
) -> None:
    """命名**高于**权威行的轮次被允许，且权威行按新轮次落库。

    The counter moves up, so the row has to carry the NEW round — not
    the old one.  A guard that only refused would leave the row behind
    the plan.
    """
    plan_id = make_plan(phase="executing", plan_id="p-auth-higher")
    plan_dir = isolated_data_root.plan_dir(plan_id)
    _seed_round_row(isolated_data_root, plan_id, round_n=3)

    ps = plan_state_mod.PlanState(plan_dir)
    ps.reload()

    ps.begin_verification(round_n=4)

    assert _authoritative_round(isolated_data_root, plan_id) == 4, (
        "命名高于权威行的轮次必须写进权威行"
    )
    assert ps.get_verification_round() == 4, (
        "内存里的轮次必须跟着权威行走"
    )
    assert ps.get_current_phase() == "verification", (
        "命名高于权威行的轮次必须照旧完成相位移动"
    )


def test_a_plan_without_an_authoritative_row_admits_any_round_of_one_or_more(
    isolated_data_root, make_plan,
) -> None:
    """没有权威行时没有下界：任何 ``>= 1`` 的轮次都放行。

    A plan that has not run a round yet carries no lower bound, so the
    guard must not refuse the first round it is ever given.
    """
    plan_id = make_plan(phase="executing", plan_id="p-auth-no-row")
    plan_dir = isolated_data_root.plan_dir(plan_id)

    ps = plan_state_mod.PlanState(plan_dir)
    ps.reload()
    assert _authoritative_round(isolated_data_root, plan_id) is None, (
        "测试前提不成立：这个计划本该没有权威行"
    )

    ps.begin_verification(round_n=1)

    assert _authoritative_round(isolated_data_root, plan_id) == 1, (
        "没有权威行的计划必须能开始第一轮"
    )
    assert ps.get_current_phase() == "verification", (
        "没有权威行的计划必须照旧完成相位移动"
    )


# ---------------------------------------------------------------------------
# The early return must not be a way around the guard
# ---------------------------------------------------------------------------


def test_the_already_in_verification_early_return_does_not_bypass_the_guard(
    isolated_data_root, make_plan,
) -> None:
    """已经在验证相位 → 提前返回，但**不是**绕过单调性检查的借口。

    ``begin_verification`` is idempotent for a plan that already sits in
    a verification phase: the call is a no-op so a resumed round does not
    clobber an in-flight verification.  That no-op must not become a
    loophole — naming a lower round there is still a refusal, because
    "the plan would not have been written anyway" is not the same thing
    as "the plan may lower its own counter".
    """
    plan_id = make_plan(phase="verification_running", plan_id="p-auth-early")
    plan_dir = isolated_data_root.plan_dir(plan_id)
    _seed_round_row(isolated_data_root, plan_id, round_n=3)

    ps = plan_state_mod.PlanState(plan_dir)
    ps.reload()
    assert ps.get_current_phase() == "verification_running", (
        "测试前提不成立：计划本该已经在验证相位"
    )

    with pytest.raises(ValueError):
        ps.begin_verification(round_n=1)

    assert _authoritative_round(isolated_data_root, plan_id) == 3, (
        "被拒的 begin_verification 不得改写权威行的轮次"
    )
    assert ps.get_current_phase() == "verification_running", (
        "被拒的 begin_verification 不得移动相位"
    )

    fresh = plan_state_mod.PlanState(plan_dir)
    fresh.reload()
    assert fresh.get_current_phase() == "verification_running", (
        "被拒的 begin_verification 不得把相位写进状态库"
    )
    assert fresh.get_verification_round() == 3, (
        "被拒的 begin_verification 不得把轮次写进状态库"
    )
