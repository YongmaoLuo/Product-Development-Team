"""The post-repair re-entry CONTINUES the round counter, not restarts it.

The defect
----------
``_make_repair_on_complete``'s ``_on_repair_complete`` re-enters
verification after a repair execution finished.  It used to do that in
the wrong order:

  1. ``ps.begin_verification()`` — with NO argument.  ``begin_verification``
     reads ``round_n=None`` as "nobody named a round" and writes
     ``round = 0`` into the authoritative ``plan_verification`` row;
  2. only THEN read the current row and ask ``_plan_next_round`` which
     round comes next.

Step 1 destroys the very number step 2 needs.  A plan is in the
``executing`` phase while its repair runs (``PlanState.
start_repair_execution`` moves it there), and ``executing`` is not a
verification state, so ``begin_verification`` is NOT a no-op — it
really writes.  The row step 2 then reads says round 0, so
``_plan_next_round`` answers 1 and the re-entered round is ALWAYS
round 1, however many rounds the plan has already spent.

The contract
------------
  * the current round is READ before anything writes;
  * exactly one ``begin_verification`` happens in the re-entry, and it
    names the NEXT round explicitly (``round_n = current + 1``) — never
    0, and never "no round at all";
  * a plan whose budget is spent writes no new round at all;
  * 2026-12-21 (repair-01, PRD decision point 0 / VP-010): a
    ``begin_verification`` that names NO round is REFUSED, and the
    authoritative row keeps the round it carries.  The method used to
    read "no round named" as "round 0" and write that over the row —
    the write that made a re-entry fall back to round 0.  The round is
    the single authority, so a caller that cannot name one has no
    business moving the plan into the verification phase.
  * 2026-12-21 (VP-031): a ``begin_verification`` that names a round
    LOWER than the one the authoritative row carries is REFUSED too —
    the round column never goes backwards.  The refusal happens before
    anything is written: the row keeps its round and the phase does
    not move.

Hermeticity
------------
The round counter lives in a real SQLite row, so the defect is only
visible when the write and the read hit the SAME store — a stub that
answers every read with a constant would hide it.  Everything here
therefore runs against a real (per-test) state database: the row is
seeded through the production repository, the plan's phase is seeded
through the authority harness, and the callback runs for real.  Only
the round's collaborators (the coding tool, the orchestrator, the
dispatch, the verdict writer) are stand-ins.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import MagicMock

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

# ``server`` first: ``verification_loop`` imports it and ``server`` imports
# back, so importing the inner one first trips the cycle.
import server  # noqa: E402
import verification_loop as vl  # noqa: E402
import round_process_ledger  # noqa: E402
from state_machine.repositories.verification_repository import (  # noqa: E402
    VerificationRepository,
)


# ---------------------------------------------------------------------------
# The recorder
# ---------------------------------------------------------------------------


class _World:
    """Everything the callback touched, recorded as it happened."""

    def __init__(
        self, plan_id: str, plan_dir: Path, project_dir: Path,
    ) -> None:
        self.plan_id = plan_id
        self.plan_dir = plan_dir
        self.project_dir = project_dir
        #: the ``round_n`` of every ``begin_verification`` call, in order.
        #: ``None`` means the call named no round at all — which is the
        #: call the method now REFUSES (it used to land on 0).
        self.begin_calls: List[Optional[int]] = []
        #: every read of the current row: ``(plan_id, round)``
        self.reads: List[Tuple[str, Optional[int]]] = []
        #: the ``round_n`` of every ``init_round`` call, in order
        self.init_rounds: List[int] = []
        #: every terminal verdict the callback wrote
        self.terminals: List[Dict[str, Any]] = []
        #: every round the callback dispatched, with the number it ran under
        self.dispatched: List[Dict[str, Any]] = []
        #: what the orchestrator's judgment phase answers
        self.result: Dict[str, Any] = {
            "status": "failed",
            "repair_tasks": [{"task_id": "RP-1", "title": "fix it"}],
        }

    @property
    def rounds_read(self) -> List[Optional[int]]:
        """The rounds every read of THIS plan's row saw, in order."""
        return [r for pid, r in self.reads if pid == self.plan_id]

    @property
    def last_terminal(self) -> Dict[str, Any]:
        return self.terminals[-1]


# ---------------------------------------------------------------------------
# The world
# ---------------------------------------------------------------------------


@pytest.fixture
def world(monkeypatch: Any, tmp_path: Path, isolated_data_root, make_plan):
    """Wire the callback's world and hand back the recorder."""
    plan_id = make_plan(phase="executing", plan_id="p-round-reentry")
    plan_dir = isolated_data_root.plan_dir(plan_id)
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    w = _World(plan_id, plan_dir, project_dir)

    round_process_ledger.reset_for_tests()

    # --- the round counter's row ------------------------------------------
    def _seed_row(round_n: int, max_rounds: int) -> None:
        conn = isolated_data_root.connect()
        try:
            VerificationRepository(conn).insert(
                plan_id,
                verification_status="running",
                round=round_n,
                max_rounds=max_rounds,
                verification_stop_reason=None,
                results=None,
                verdicts=[],
                execution_results=[],
                started_at="2026-12-20T00:00:00Z",
            )
        finally:
            conn.close()

    w.seed_row = _seed_row

    def _row_round() -> Optional[int]:
        conn = isolated_data_root.connect()
        try:
            row = VerificationRepository(conn).current(plan_id)
        finally:
            conn.close()
        return None if row is None else row.get("round")

    w.row_round = _row_round

    # --- the reads and the writes, in order --------------------------------
    _real_current = VerificationRepository.current

    def _recording_current(self: Any, pid: str) -> Optional[Dict[str, Any]]:
        row = _real_current(self, pid)
        w.reads.append((pid, None if row is None else row.get("round")))
        return row

    monkeypatch.setattr(
        VerificationRepository, "current", _recording_current,
    )

    _real_init_round = VerificationRepository.init_round

    def _recording_init_round(
        self: Any, pid: str, round_n: int, max_rounds: int,
    ) -> None:
        w.init_rounds.append(round_n)
        return _real_init_round(
            self, pid, round_n=round_n, max_rounds=max_rounds,
        )

    monkeypatch.setattr(
        VerificationRepository, "init_round", _recording_init_round,
    )

    _real_plan_state = server.PlanState

    class _RecordingPlanState(_real_plan_state):  # type: ignore[misc, valid-type]
        """The real plan state, with the round writes made visible."""

        def begin_verification(self, round_n: int) -> None:
            w.begin_calls.append(round_n)
            return super().begin_verification(round_n=round_n)

    monkeypatch.setattr(server, "PlanState", _RecordingPlanState)

    # --- the plan ----------------------------------------------------------
    monkeypatch.setattr(server, "_plan_dir", lambda _pid: plan_dir)
    monkeypatch.setattr(
        server, "create_coding_tool", lambda *_a, **_kw: MagicMock(),
    )

    def _no_verification_state():
        raise RuntimeError("this test has no verification state")

    monkeypatch.setattr(
        server, "_open_verification_state", _no_verification_state,
    )

    # --- the orchestrator --------------------------------------------------
    class _Orchestrator:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def check_cycle_conditions(
            self, _report: Any, round_number: Optional[int] = None,
        ) -> Dict[str, Any]:
            return dict(w.result)

        def confirm_repair_and_rerun(self) -> None:
            return None

    monkeypatch.setattr(server, "VerificationOrchestrator", _Orchestrator)

    # --- the terminal write, the reap, the hand-off ------------------------
    def _record_terminal(
        _pid: str, status: str, stop_reason: Optional[str], **kwargs: Any,
    ) -> None:
        w.terminals.append({
            "status": status,
            "stop_reason": stop_reason,
            **kwargs,
        })

    monkeypatch.setattr(
        server, "_record_verification_terminal", _record_terminal,
    )

    def _reap(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(server, "_reap_managed_services", _reap)

    def _hand_off(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(
        server, "_run_repair_execution_async", _hand_off,
    )

    # --- the repair path ---------------------------------------------------
    monkeypatch.setattr(vl, "_repair_path_stop_reason", lambda _pid: "")
    monkeypatch.setattr(
        vl, "_get_pending_repair_tasks", lambda *_a, **_kw: [],
    )

    # --- the dispatch ------------------------------------------------------
    def _dispatch(
        _pid: str, _plan_dir: Path, _orch: Any, round_number: int,
        init_round: bool = False, max_rounds: int = 0, **_kwargs: Any,
    ):
        w.dispatched.append({"round_number": round_number})
        if init_round:
            # 2026-12-28（P7/F4）：轮次号由**派发**在预检放行之后写 ——
            # 与主 loop 同一条路。这个替身要站住这一边：真派发写的正是
            # 这一行，而这一行就是「重入轮把权威行推进到下一轮」这件事。
            conn = isolated_data_root.connect()
            try:
                VerificationRepository(conn).init_round(
                    _pid, round_n=round_number, max_rounds=max_rounds,
                )
            finally:
                conn.close()
        return {}, None

    monkeypatch.setattr(vl, "_dispatch_verification_round", _dispatch)

    import verification_cancel as _vc_mod

    monkeypatch.setattr(_vc_mod, "is_cancelled", lambda _pid: False)

    yield w

    # The callback may leave the plan in the process-wide registries; a
    # leftover entry keeps a later module's "every registry is empty"
    # early exit from firing, so give the registries back as they were.
    server._verification_legacy_state.pop(plan_id, None)
    server._verification_state.pop(plan_id, None)
    round_process_ledger.reset_for_tests()


def _callback(world: _World):
    """The repair-complete callback, as the auto-loop builds it."""
    return vl._make_repair_on_complete(
        world.plan_id, world.project_dir,
        round_token="verification_loop-PREV",
    )


# ---------------------------------------------------------------------------
# The named cases
# ---------------------------------------------------------------------------


def test_repair_reentry_advances_round_without_zero_write(world: _World) -> None:
    """The re-entry reads the current round and writes the NEXT one."""
    world.seed_row(round_n=2, max_rounds=5)

    _callback(world)(0)

    assert world.begin_calls == [3], (
        "the re-entry must write the round counter exactly once and name "
        f"the next round explicitly; it wrote {world.begin_calls} "
        "(None means the call named no round, which lands on 0)"
    )
    assert 0 not in world.rounds_read, (
        "the current row was read as round 0 — the read happened AFTER a "
        f"write had already clobbered it; the reads were "
        f"{world.rounds_read}"
    )
    assert world.init_rounds == [3], (
        f"the next round was not started; init_round got {world.init_rounds}"
    )
    assert world.row_round() == 3, (
        "the authoritative row does not carry the next round"
    )
    assert world.dispatched, "the re-entered round never dispatched"
    assert world.dispatched[-1]["round_number"] == 3, (
        "the re-entered round ran under the wrong round number: "
        f"{world.dispatched[-1]['round_number']}"
    )


def test_repair_reentry_respects_max_rounds_budget(world: _World) -> None:
    """A spent budget stops the chain without minting a round."""
    world.seed_row(round_n=5, max_rounds=5)

    _callback(world)(0)

    assert world.last_terminal["status"] == "loop_stopped", (
        "a plan whose budget is spent must stop the chain, not re-enter"
    )
    assert world.last_terminal["stop_reason"] == "max_rounds_reached"
    assert world.begin_calls == [], (
        "a spent budget must not write a round at all; it wrote "
        f"{world.begin_calls}"
    )
    assert world.init_rounds == [], (
        "a spent budget must not start a round at all; it started "
        f"{world.init_rounds}"
    )
    assert world.row_round() == 5, (
        "the row must keep the round it had — a spent budget is not a "
        "reason to renumber the plan"
    )
    assert not world.dispatched, "a spent budget must not dispatch a round"


def test_begin_verification_without_a_round_is_refused(
    isolated_data_root, make_plan,
) -> None:
    """A ``begin_verification`` that names no round is REFUSED.

    2026-12-21 (repair-01, PRD decision point 0 / VP-010): the round
    column has ONE authority — ``plan_verification.round`` — and a
    caller that names no round must not write one.  The method used to
    read "no round named" as "round 0" and write that over the row, so
    a re-entry that forgot to name its round silently reset the plan to
    round 0.

    So the call is refused, and the row keeps the round it carries.
    """
    plan_id = make_plan(phase="executing", plan_id="p-round-default")
    plan_dir = isolated_data_root.plan_dir(plan_id)

    conn = isolated_data_root.connect()
    try:
        VerificationRepository(conn).insert(
            plan_id,
            verification_status="running",
            round=2,
            max_rounds=5,
            verification_stop_reason=None,
            results=None,
            verdicts=[],
            execution_results=[],
            started_at="2026-12-20T00:00:00Z",
        )
    finally:
        conn.close()

    ps = server.PlanState(plan_dir)
    ps.reload()

    with pytest.raises(TypeError):
        ps.begin_verification()

    with pytest.raises(ValueError):
        # A round of 0 is "no round ran yet" — it is not a round a
        # verification can start on, and writing it is exactly the
        # clobber this contract forbids.
        ps.begin_verification(round_n=0)

    conn = isolated_data_root.connect()
    try:
        row = VerificationRepository(conn).current(plan_id)
    finally:
        conn.close()

    assert row is not None
    assert row["round"] == 2, (
        "a refused begin_verification must leave the authoritative round "
        f"alone; the row carries {row['round']}"
    )
    assert ps.get_verification_round() == 2, (
        "the in-memory round must not be reset either; it carries "
        f"{ps.get_verification_round()}"
    )


# ---------------------------------------------------------------------------
# A round BELOW the authoritative one is refused too (2026-12-21, VP-031)
# ---------------------------------------------------------------------------
#
# The round column has one authority: ``plan_verification.round``.  A
# caller that names a round LOWER than the one the authority carries is
# renaming the plan backwards — the plan would look like it spent fewer
# rounds than it did, and every budget check downstream reads that
# number.  The refusal must happen BEFORE anything is written: the row
# keeps the round it carried, and the phase does not move.


def _seed_round_row(
    isolated_data_root, plan_id: str, round_n: int,
) -> None:
    """把权威行种成「已经走到第 ``round_n`` 轮」。"""
    conn = isolated_data_root.connect()
    try:
        VerificationRepository(conn).insert(
            plan_id,
            verification_status="running",
            round=round_n,
            max_rounds=5,
            verification_stop_reason=None,
            results=None,
            verdicts=[],
            execution_results=[],
            started_at="2026-12-20T00:00:00Z",
        )
    finally:
        conn.close()


def _authoritative_round(isolated_data_root, plan_id: str) -> Optional[int]:
    """读回权威行上的轮次。"""
    conn = isolated_data_root.connect()
    try:
        row = VerificationRepository(conn).current(plan_id)
    finally:
        conn.close()
    return None if row is None else row.get("round")


def test_begin_verification_refuses_a_round_below_the_authoritative_one(
    isolated_data_root, make_plan,
) -> None:
    """命名一个低于权威行的轮次 → 拒绝，且什么都不写。

    2026-12-21 (VP-031 / PRD 决策点 0): 权威行带着 ``round=3`` 时，
    ``begin_verification(round_n=1)`` 必须抛 ``ValueError``。修复前这条
    调用不抛异常，还把权威行写成了 1 —— 轮次被写低，正是决策点 0 要
    禁止的事。
    """
    plan_id = make_plan(phase="executing", plan_id="p-round-lower")
    plan_dir = isolated_data_root.plan_dir(plan_id)
    _seed_round_row(isolated_data_root, plan_id, round_n=3)

    ps = server.PlanState(plan_dir)
    ps.reload()
    assert ps.get_verification_round() == 3, (
        "测试前提不成立：权威行的轮次没有被读成 3"
    )

    with pytest.raises(ValueError):
        ps.begin_verification(round_n=1)

    assert _authoritative_round(isolated_data_root, plan_id) == 3, (
        "被拒的 begin_verification 不得改写权威行的轮次"
    )
    assert ps.get_verification_round() == 3, (
        "被拒的 begin_verification 不得改写内存里的轮次"
    )
    assert ps.get_current_phase() == "executing", (
        "被拒的 begin_verification 不得移动相位"
    )

    fresh = server.PlanState(plan_dir)
    fresh.reload()
    assert fresh.get_current_phase() == "executing", (
        "被拒的 begin_verification 不得把相位写进状态库"
    )
    assert fresh.get_verification_round() == 3, (
        "被拒的 begin_verification 不得把轮次写进状态库"
    )


def test_begin_verification_accepts_the_round_the_authoritative_row_carries(
    isolated_data_root, make_plan,
) -> None:
    """对照：命名**等于**权威行的轮次仍然被允许。

    守卫比的是「低于」，不是「必须大于」—— 合法重入命名的就是权威行
    此刻带着的那一轮，这一条必须照旧放行。
    """
    plan_id = make_plan(phase="executing", plan_id="p-round-equal")
    plan_dir = isolated_data_root.plan_dir(plan_id)
    _seed_round_row(isolated_data_root, plan_id, round_n=3)

    ps = server.PlanState(plan_dir)
    ps.reload()

    ps.begin_verification(round_n=3)

    assert _authoritative_round(isolated_data_root, plan_id) == 3, (
        "命名等于权威行的轮次必须照旧写进去"
    )
    assert ps.get_current_phase() == "verification", (
        "命名等于权威行的轮次必须照旧完成相位移动"
    )
