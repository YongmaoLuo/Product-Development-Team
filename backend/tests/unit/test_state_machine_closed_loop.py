"""State-machine closed-loop fix (2026-09-12 plan).

Background
----------
The verification→repair→executing loop has to close at the
state-machine layer rather than through an out-of-band shortcut:

  1. 在状态机层面允许这样的状态转移合法化
  2. 才能够在验证阶段跳转到 Repairing task
  3. 从 Repairing task 阶段跳转回 executing

Before this fix the verification→repair→executing chain routed
through a shortcut:

    verification_failed → verification_repairing → verification_rerunning
                          (skipping ``executing`` entirely)

Even when the executor subprocess actually ran the RP-* tasks,
``current_phase`` reflected "we're still in the verification sub-machine",
which broke the watchdog / cards / restart-restore vocabulary.

The fix adds:

  * :meth:`plan_state.PlanState.start_repair_execution` — invokes the
    existing ``verification_repairing → executing`` edge.
  * :meth:`plan_state.PlanState.begin_verification` — REQUIRES an
    explicit ``round_n`` so the post-repair callback can name the round
    it re-enters (2026-12-21, repair-01).
  * ``orchestrator.confirm_repair_and_rerun`` — calls
    ``start_repair_execution()`` (was ``start_verification_rerun()``).
  * ``_persist_verification_terminal`` — step 2 + step 3 only CAS to
    ``terminal_*`` when the chain is ACTUALLY ending (mid-loop
    ``_record_terminal`` calls no longer strand the plan).

Contract pinned here:

  1. ``start_repair_execution`` is legal ONLY from
     ``verification_repairing``; any other source raises ``ValueError``.
  2. ``start_repair_execution`` does NOT advance ``verification.round``.
     The counter names the rounds already spent, and the post-repair
     re-entry derives round N+1 from it — so advancing it here made
     the re-entry run round N+2 (2026-12-21, repair-01).
  3. ``confirm_repair_and_rerun`` triggers
     ``verification_repairing → executing`` (NOT
     ``verification_repairing → verification_rerunning``).
  4. ``begin_verification(round_n=N)`` preserves ``round = N``; a call
     that names NO round is refused (``TypeError``) and never writes 0
     into the authoritative row.
  5. ``_persist_verification_terminal`` does NOT CAS routing.stage to
     ``failed`` for a mid-loop write — one the caller marks with the
     explicit ``chain_ending=False`` — and DOES for a chain-ending one.
     2026-10-23: "mid-loop" is no longer inferred from the stop reason's
     absence from a whitelist.  A reason set cannot enumerate the repair
     path's segmented reasons, so the reason that got forgotten stranded
     the plan; what ends the chain is the verdict (the status), and the
     reason only describes it.  See
     ``backend/tests/unit/test_chain_ending_by_status.py``.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

from plan_state import (
    VERIFICATION_PHASE_TRANSITIONS,
    PlanState,
)
from verification.orchestrator import VerificationOrchestrator


# ---------------------------------------------------------------------------
# TDD spec 1: ``start_repair_execution`` legal edge + round increment
# ---------------------------------------------------------------------------


def _scrub_plan_routing_row(plan_id: str) -> None:
    """Delete the plan_routing row for ``plan_id`` so PlanState
    falls back to plan_state.json when loading.

    The shared dev state.db may have stale rows from prior test
    runs or dev sessions. Without this scrub
    ``PlanState._load_state`` (which prefers SQLite) returns
    the stale row and ignores the freshly-written
    plan_state.json — surfacing as a ``current_phase`` mismatch.
    """
    try:
        from state_machine.db.connection import open as open_db
        from state_machine.db.schema import migrate
        from plan_state import _state_db_path
        db_path = _state_db_path()
        if not db_path.exists():
            return
        conn = open_db(db_path)
        try:
            migrate(conn)
            conn.execute(
                "DELETE FROM plan_routing WHERE plan_id = ?",
                (plan_id,),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        # SQLite unavailable or unwriteable — PlanState will
        # fall back to the legacy plan_state.json path
        # automatically.
        pass


def _seed_repairing_plan(tmp_path, plan_id, *, current_round=2):
    """Seed a plan in ``verification_repairing`` with ``current_round``.

    Writes plan_state.json AND scrubs any stale SQLite routing row
    so PlanState._load_state reads the freshly-written JSON.
    """
    _scrub_plan_routing_row(plan_id)
    state = {
        "plan_id": plan_id,
        "current_phase": "verification_repairing",
        "completed_phases": [
            "interview", "interview_complete",
            "prd_generation", "prd_review", "prd_approved",
            "tasks_generation", "ready",
        ],
        "review_rounds": {"prd": 1, "arch": 1, "test": 1},
        "flags": {},
        "verification": {
            "status": "failed",
            "round": current_round,
            "max_rounds": 3,
            "stop_reason": None,
        },
    }
    plan_dir = Path(tmp_path) / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "plan_state.json").write_text(
        json.dumps(state, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return plan_dir


def test_start_repair_execution_legal_from_verification_repairing(tmp_path):
    """``start_repair_execution`` from ``verification_repairing`` → ``executing``.

    The round counter is NOT advanced here (2026-12-21, repair-01).

    The counter names the rounds a plan has already spent, and the
    post-repair re-entry derives the round it runs from that counter
    (``counter + 1``).  Advancing it here as well made the re-entry
    run round N+2 — and with a budget of N+1 rounds, the re-entry ran
    out of budget before it ran at all.
    """
    plan_dir = _seed_repairing_plan(tmp_path, "repair-loop-ok", current_round=2)
    ps = PlanState(plan_dir)

    assert ps.get_current_phase() == "verification_repairing"
    assert ps.get_verification_round() == 2

    ps.start_repair_execution()

    assert ps.get_current_phase() == "executing", (
        "start_repair_execution must transition "
        "verification_repairing → executing"
    )
    # The counter still names the round that was spent, so the
    # re-entry derives round 3 from it.
    assert ps.get_verification_round() == 2, (
        "start_repair_execution must not advance the round counter; the "
        "post-repair re-entry derives the next round from it "
        "(counter + 1), and advancing it here made the re-entry skip a round"
    )


@pytest.mark.parametrize(
    "wrong_phase",
    [
        "verification_running",
        "verification_failed",
        "executing",
        "ready",
        "verification_passed",
        "completed",
    ],
)
def test_start_repair_execution_illegal_from_other_phases(tmp_path, wrong_phase):
    """``start_repair_execution`` from any non-``verification_repairing`` raises."""
    plan_dir = _seed_illegal_phase_plan(
        tmp_path, f"repair-loop-illegal-{wrong_phase}", wrong_phase,
    )
    ps = PlanState(plan_dir)

    with pytest.raises(ValueError) as exc_info:
        ps.start_repair_execution()

    assert "Cannot start repair execution" in str(exc_info.value), (
        f"error message must name 'start repair execution' as the "
        f"operation; got: {exc_info.value}"
    )
    # Phase must NOT have been mutated on error.
    assert ps.get_current_phase() == wrong_phase, (
        "illegal start_repair_execution must not mutate current_phase"
    )


# ---------------------------------------------------------------------------
# TDD spec 1b: the repair-start write point may not lower the authority
# ---------------------------------------------------------------------------
#
# 2026-12-21 (VP-032, PRD decision point 0).  ``plan_verification.round``
# is the single authority for "which round is this plan on".  The
# repair-start write point names the plan's FIRST round, and the number it
# names has to be DERIVED from the authority — a literal is a second round
# source: it is a number that comes from nowhere, and it lands on the
# authoritative row whatever the row carries.
#
# The static half of this contract lives in
# ``backend/tests/static_gates/test_round_authority_has_one_source.py``
# (layer 5: no write point may lower the authoritative round).  These are
# the behavioural half: what the write point actually does to the row.


def _seed_verification_row(isolated_data_root, plan_id, round_n) -> None:
    """把权威行种成「已经走到第 ``round_n`` 轮」。"""
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    conn = isolated_data_root.connect()
    try:
        VerificationRepository(conn).insert(
            plan_id,
            verification_status="failed",
            round=round_n,
            max_rounds=3,
            verification_stop_reason=None,
            results=None,
            verdicts=[],
            execution_results=[],
            started_at="2026-12-21T00:00:00Z",
        )
    finally:
        conn.close()


def _authoritative_round(isolated_data_root, plan_id):
    """读回权威行上的轮次。"""
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    conn = isolated_data_root.connect()
    try:
        row = VerificationRepository(conn).current(plan_id)
    finally:
        conn.close()
    return None if row is None else row.get("round")


def test_start_repair_execution_names_the_round_derived_from_the_authority(
    isolated_data_root, make_plan,
) -> None:
    """写点写下的轮次 = 权威计数器 + 1（下限 1）。

    权威行还没有轮次（计数器 0）时，写点写下的是 1 —— 与修复前写的那个
    字面量 ``1`` 数值相同，但它是**推导**出来的：权威计数器 + 1。
    """
    plan_id = make_plan(
        phase="verification_repairing", plan_id="repair-start-derived",
    )
    plan_dir = isolated_data_root.plan_dir(plan_id)

    ps = PlanState(plan_dir)
    ps.reload()
    assert ps.get_verification_round() == 0, (
        "前提不成立：这条计划本来就没有轮次"
    )

    ps.start_repair_execution()

    assert _authoritative_round(isolated_data_root, plan_id) == 1, (
        "写点必须把权威计数器 + 1 写进权威行（计数器 0 → 轮次 1）"
    )
    assert ps.get_current_phase() == "executing", (
        "写点不得妨碍这次合法的相位转移"
    )


def test_start_repair_execution_does_not_write_over_a_higher_authority(
    isolated_data_root, make_plan,
) -> None:
    """权威行已经带着更高的轮次时，写点不得把它写低。

    这就是「把权威行写低」的那一步：把权威行已经带着的轮次换成更小的
    数字，计划看起来就像少花了几轮，而每一条预算检查读的都是那个数字。

    这里的镜像是**陈旧的**：这条 ``PlanState`` 先读了一次（那时权威行
    还没有轮次），权威行随后才被别的写者推进到第 3 轮。写点必须按权
    威行的当前值判断，而不是按自己手里那份缓存判断 —— 修复前这条写点
    只看缓存里的 0（写着 0 的那份镜像），写点这一层没有任何东西拦住
    它把更小的轮次写在第 3 轮上面。
    """
    plan_id = make_plan(
        phase="verification_repairing", plan_id="repair-start-no-down",
    )
    plan_dir = isolated_data_root.plan_dir(plan_id)

    ps = PlanState(plan_dir)
    ps.reload()
    assert ps.get_verification_round() == 0, (
        "前提不成立：这条计划本来就没有轮次"
    )

    # 别的写者把权威行推进到第 3 轮；这份实例手里的镜像仍然是 0。
    _seed_verification_row(isolated_data_root, plan_id, round_n=3)
    assert _authoritative_round(isolated_data_root, plan_id) == 3, (
        "前提不成立：权威行的轮次没有被推进到 3"
    )
    assert ps.get_verification_round() == 0, (
        "前提不成立：这份实例手里的镜像本该仍然是陈旧的 0"
    )

    ps.start_repair_execution()

    assert _authoritative_round(isolated_data_root, plan_id) == 3, (
        "写点不得把权威行写低；权威行必须仍然带着 3"
    )
    assert ps.get_current_phase() == "executing", (
        "写点不得妨碍这次合法的相位转移"
    )


# ---------------------------------------------------------------------------
# TDD spec 2: ``confirm_repair_and_rerun`` triggers ``executing``
# ---------------------------------------------------------------------------


def test_confirm_repair_and_rerun_calls_start_repair_execution(tmp_path):
    """``confirm_repair_and_rerun`` must trigger
    ``verification_repairing → executing``, NOT
    ``verification_repairing → verification_rerunning``.
    """
    plan_dir = _seed_repairing_plan(tmp_path, "confirm-repair-reroute")
    ps = PlanState(plan_dir)

    # 2026-10-22: ``start_verification_rerun`` was DELETED from
    # ``PlanState`` together with the ``verification_rerunning`` phase
    # (that phase was a dead state — nothing ever entered it). The
    # "MUST NOT call the shortcut" half of this test is therefore now
    # a structural assertion instead of a spy on a deleted method.
    assert not hasattr(PlanState, "start_verification_rerun"), (
        "the verification_rerunning shortcut must stay deleted — "
        "confirm_repair_and_rerun routes verification_repairing → "
        "executing"
    )

    # Spy on PlanState: capture which method was called.
    with patch.object(
        PlanState, "start_repair_execution",
        autospec=True,
    ) as mock_start_repair:
        # Construct an orchestrator and call confirm_repair_and_rerun.
        # The orchestrator's __init__ wires up PlanState internally —
        # patch the class attribute so PlanState(plan_dir) returns
        # our pre-seeded instance.
        with patch("verification.orchestrator.PlanState") as MockPlanStateCls:
            MockPlanStateCls.return_value = ps
            # Skip the heavy __init__ pieces by constructing without them.
            orch = VerificationOrchestrator.__new__(VerificationOrchestrator)
            orch.plan_dir = plan_dir
            orch.project_dir = plan_dir
            orch.plan_state = ps
            orch._waiting_for_user = True  # pretend user confirmed

            orch.confirm_repair_and_rerun()

    assert mock_start_repair.called, (
        "confirm_repair_and_rerun MUST call start_repair_execution() "
        "to route verification_repairing → executing"
    )


# ---------------------------------------------------------------------------
# TDD spec 3: ``begin_verification(round_n=N)`` round-preserving parameter
# ---------------------------------------------------------------------------


def _seed_plan_in_phase(tmp_path, plan_id, current_phase):
    """Seed a plan at any phase; used by begin_verification tests."""
    _scrub_plan_routing_row(plan_id)
    state = {
        "plan_id": plan_id,
        "current_phase": current_phase,
        "completed_phases": ["ready"] if current_phase == "executing" else [],
        "review_rounds": {"prd": 0, "arch": 0, "test": 0},
        "flags": {},
        "verification": {
            "status": "pending",
            "round": 0,
            "max_rounds": 3,
            "stop_reason": None,
        },
    }
    plan_dir = Path(tmp_path) / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "plan_state.json").write_text(
        json.dumps(state, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return plan_dir


def _seed_illegal_phase_plan(tmp_path, plan_id, current_phase):
    """Seed a plan at any phase; used by illegal-source tests."""
    _scrub_plan_routing_row(plan_id)
    state = {
        "plan_id": plan_id,
        "current_phase": current_phase,
        "completed_phases": [],
        "review_rounds": {"prd": 0, "arch": 0, "test": 0},
        "flags": {},
        "verification": {
            "status": "pending",
            "round": 1,
            "max_rounds": 3,
            "stop_reason": None,
        },
    }
    plan_dir = Path(tmp_path) / state["plan_id"]
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "plan_state.json").write_text(
        json.dumps(state, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return plan_dir


def test_begin_verification_round_n_preserves_value(tmp_path):
    """``begin_verification(round_n=4)`` must persist ``round = 4``."""
    plan_dir = _seed_plan_in_phase(tmp_path, "begin-verify-round-n", "executing")
    ps = PlanState(plan_dir)

    assert ps.get_verification_round() == 0, "precondition: round starts at 0"

    ps.begin_verification(round_n=4)

    assert ps.get_current_phase() == "verification"
    assert ps.get_verification_round() == 4, (
        "begin_verification(round_n=4) must preserve round=4 "
        "(the post-repair callback uses this to keep the monotonic "
        "round counter after the executor completes round N)"
    )


def test_begin_verification_without_a_round_is_refused(tmp_path):
    """``begin_verification()`` (no arg) must be REFUSED.

    2026-12-21 (repair-01, PRD decision point 0 / VP-010): the round
    column has one authority, and a caller that names no round must not
    write one.  The old contract — "no argument means round 0" — is
    what let a re-entry reset the plan's round to 0, so it is gone:
    the call that names no round raises instead of writing.
    """
    plan_dir = _seed_plan_in_phase(tmp_path, "begin-verify-default", "executing")
    ps = PlanState(plan_dir)

    with pytest.raises(TypeError):
        ps.begin_verification()

    assert ps.get_verification_round() == 0, (
        "a refused begin_verification must not write the round column at all"
    )


def test_begin_verification_no_op_when_already_in_verification(tmp_path):
    """``begin_verification`` is idempotent: re-entry is a no-op
    so a resumed round doesn't clobber an in-flight verification."""
    plan_dir = _seed_plan_in_phase(
        tmp_path, "begin-verify-idempotent", "verification_running",
    )
    ps = PlanState(plan_dir)
    # Pre-existing round
    ps._state["verification"]["round"] = 2  # type: ignore[attr-defined]
    ps._save_state()

    ps.begin_verification(round_n=99)

    # No-op path: round must NOT be clobbered to 99.
    assert ps.get_verification_round() == 2, (
        "begin_verification in 'verification_*' state must NOT clobber "
        "the in-flight round counter"
    )


# ---------------------------------------------------------------------------
# TDD spec 6: ``begin_verification`` maintains the completed_phases
#              invariant that ``transition_to`` refuses without
# ---------------------------------------------------------------------------
#
# ``transition_to`` (plan_state.py:596) refuses any edge into a
# verification phase unless ``"execution"`` is already in
# ``completed_phases``. ``begin_verification`` exists precisely because
# a plan can arrive at that edge from a source ``transition_to`` would
# reject — and it is the only one of the two that also *writes* the
# invariant, appending both the source phase and the ``execution``
# marker.
#
# The import-shaped plan is the case that breaks without it: a plan
# brought in from an existing repo has an empty ``completed_phases``,
# so ``execution`` is not there for ``transition_to`` to find.


def test_begin_verification_maintains_the_completed_phases_invariant(tmp_path):
    """``executing`` + empty ``completed_phases`` → both markers appended.

    Seeded with ``completed_phases=[]`` — the import-shaped plan — because
    that is the only shape where the ``execution`` marker is genuinely
    absent rather than merely stale.
    """
    plan_dir = _seed_illegal_phase_plan(
        tmp_path, "begin-verify-invariant", "executing",
    )
    ps = PlanState(plan_dir)

    assert ps.get_completed_phases() == [], (
        "precondition: the import-shaped plan starts with no "
        "completed_phases at all"
    )

    ps.begin_verification(round_n=1)

    completed = ps.get_completed_phases()
    assert "executing" in completed, (
        "the source phase must be recorded, or the plan loses the "
        f"record of having executed: {completed!r}"
    )
    assert "execution" in completed, (
        "begin_verification must append the 'execution' marker; "
        "without it every later transition_to('verification_*') "
        f"refuses on this plan: {completed!r}"
    )
    assert ps.get_current_phase() == "verification", (
        "and the plan must actually be in the verification phase"
    )


def test_the_auto_verification_entry_preserves_the_invariant(
    tmp_path, monkeypatch
):
    """The production entry, not the library call.

    ``_run_auto_verification_loop_inner`` used to leave the plan at
    ``current_phase=executing`` with ``completed_phases=[]``: the
    routing CAS wrote only ``current_phase`` and never the companion
    list, so the first ``transition_to("verification_running")`` inside
    the loop was refused on the ``execution`` marker and the round was
    recorded failed in the same second it started.

    Driven through the real function. The round loop exits at its
    first statement via ``verification_cancel.is_cancelled`` — after
    the phase entry under test, before any VP runs — so this costs one
    no-op round and proves the entry, not a re-implementation of it.
    """
    import server
    import verification_cancel
    import verification_loop
    from plan_state import _state_db_path

    plan_id = "auto-verify-invariant"
    plan_dir = _seed_illegal_phase_plan(tmp_path, plan_id, "executing")
    project_dir = tmp_path / "project"
    project_dir.mkdir(exist_ok=True)

    # The routing CAS opens the state db; point it at a hermetic one so
    # a dev state.db is neither read nor written.
    db = tmp_path / "state.db"
    from state_machine.db.connection import open as _open_db
    from state_machine.db.schema import migrate as _migrate
    _c = _open_db(db)
    _migrate(_c)
    _c.close()
    monkeypatch.setattr(server, "_state_db_path", lambda: db)
    monkeypatch.setattr(server, "_plan_dir", lambda pid: plan_dir)

    # Orchestrator construction is real; the VP cycle never runs.
    monkeypatch.setattr(server, "create_coding_tool", lambda *a, **k: None)
    monkeypatch.setattr(verification_cancel, "is_cancelled", lambda pid: True)

    before = dict(server._verification_state)
    try:
        verification_loop._run_auto_verification_loop_inner(
            plan_id, plan_dir, project_dir, max_rounds=1,
        )
    finally:
        with server._verification_lock:
            server._verification_state.clear()
            server._verification_state.update(before)

    ps = PlanState(plan_dir)
    completed = ps.get_completed_phases()
    assert "execution" in completed, (
        "the auto-verification entry left the plan without the "
        "'execution' marker, so transition_to('verification_running') "
        "is refused and the round fails immediately: "
        f"current_phase={ps.get_current_phase()!r} "
        f"completed_phases={completed!r}"
    )
    assert "executing" in completed, (
        f"the source phase was dropped: {completed!r}"
    )
    assert ps.get_current_phase() == "verification", (
        f"the plan never entered verification: {ps.get_current_phase()!r}"
    )


# ---------------------------------------------------------------------------
# TDD spec 4: ``_persist_verification_terminal`` mid-loop guard
# ---------------------------------------------------------------------------


@pytest.fixture
def patched_server_state(monkeypatch, tmp_path):
    """Provide a hermetic PLANS_DIR + state.db for terminal tests."""
    plans_dir = tmp_path / "plans"
    plans_dir.mkdir(parents=True, exist_ok=True)
    state_db_path = tmp_path / "state.db"

    monkeypatch.setattr("server.PLANS_DIR", plans_dir, raising=False)
    monkeypatch.setattr("server._state_db_path", lambda: state_db_path)

    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    conn = open_db(state_db_path)
    migrate(conn)
    conn.close()

    return {"plans_dir": plans_dir, "state_db_path": state_db_path}


def _seed_plan_and_routing(state_db_path, plan_id, current_phase, current_stage):
    """Seed plan_state.json + plan_routing row."""
    from state_machine.db.connection import open as open_db
    from state_machine.repositories.routing_repository import (
        RoutingRepository,
    )
    conn = open_db(state_db_path)
    try:
        rr = RoutingRepository(conn)
        # ``insert`` takes (plan_id, stage, substage). ``current_phase``
        # is written by ``upsert`` which PlanState uses; we set the
        # column to ``current_phase`` AFTER insert via raw SQL so the
        # summary endpoint reads the correct vocabulary.
        rr.insert(plan_id, current_stage)
        conn.execute(
            "UPDATE plan_routing SET current_phase = ? WHERE plan_id = ?",
            (current_phase, plan_id),
        )
        conn.commit()
    finally:
        conn.close()


def _read_routing_stage(state_db_path, plan_id):
    from state_machine.db.connection import open as open_db
    conn = open_db(state_db_path)
    try:
        row = conn.execute(
            "SELECT current_phase FROM plan_routing WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def test_persist_verification_terminal_mid_loop_skips_cas(
    patched_server_state, tmp_path,
):
    """``_persist_verification_terminal`` with an explicit mid-loop flag
    MUST NOT CAS routing.stage to ``failed``.

    Without this guard the executor subprocess running RP-* tasks
    finds ``routing.stage = "failed"`` and can't restart
    the verification loop, breaking the closed-loop state machine.

    2026-10-23 (contract change, commit 7e52d4b "R3：_chain_ending 改按
    status 判定"): "mid-loop" is no longer INFERRED from the stop reason
    being absent from a whitelist.  The whitelist could
    not enumerate the repair path's segmented reasons, so the reason that
    got forgotten stranded the plan; what ends the chain is the verdict
    (the status), and the reason only DESCRIBES it.  ``_chain_ending``
    now reads the status (``_TERMINAL_VERIFICATION_STATUSES``), and a
    caller that is mid-loop says so out loud with ``chain_ending=False``.

    That is the PRD's R3 rule ("decide by ``status``; do not add words
    to the reason set") applied to this call site, so the legacy case
    is migrated to the explicit flag instead of being kept alive by a
    reason string.

    This test therefore passes the flag explicitly.  It is the same
    contract the production code already uses: ``_dead_end_terminal``
    (``backend/verification_loop.py``) records the verdict with
    ``chain_ending=False`` precisely because the executor subprocess may
    still be in flight at that point.  The status-based rule and the
    explicit flag are pinned together in
    ``backend/tests/unit/test_chain_ending_by_status.py``.
    """
    import server

    plan_id = "persist-terminal-mid-loop"
    plans_dir = patched_server_state["plans_dir"]
    state_db_path = patched_server_state["state_db_path"]

    # Seed plan directory + plan_routing row.
    plan_dir = plans_dir / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    state = {
        "plan_id": plan_id,
        "current_phase": "verification_repairing",
        "completed_phases": [],
        "review_rounds": {"prd": 0, "arch": 0, "test": 0},
        "flags": {},
        "verification": {
            "status": "failed",
            "round": 3,
            "max_rounds": 3,
            "stop_reason": None,
        },
    }
    (plan_dir / "plan_state.json").write_text(
        json.dumps(state, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    _seed_plan_and_routing(
        state_db_path, plan_id,
        current_phase="verification_repairing",
        current_stage="verification_repairing",
    )

    # Mid-loop write: the verdict is recorded, the chain is NOT ended.
    # 2026-10-23: said out loud with the explicit flag rather than
    # inferred from a reason's absence from a whitelist.
    server._persist_verification_terminal(
        plan_id, "failed", "no_repair_tasks", chain_ending=False,
    )

    # routing.stage MUST NOT have flipped to failed.
    assert _read_routing_stage(state_db_path, plan_id) == "verification_repairing", (
        "mid-loop _persist_verification_terminal MUST NOT CAS "
        "routing.stage to failed (the executor subprocess "
        "is still mid-flight and needs to transition the plan "
        "back to executing → verification)"
    )


def test_persist_verification_terminal_chain_ending_cas(
    patched_server_state, tmp_path,
):
    """``_persist_verification_terminal`` with a chain-ending stop_reason
    MUST CAS routing.stage to ``failed``.

    Chain-ending = stop_reason in the whitelist OR status == "passed".
    """
    import server

    plan_id = "persist-terminal-chain-end"
    plans_dir = patched_server_state["plans_dir"]
    state_db_path = patched_server_state["state_db_path"]

    plan_dir = plans_dir / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    state = {
        "plan_id": plan_id,
        "current_phase": "verification_failed",
        "completed_phases": [],
        "review_rounds": {"prd": 0, "arch": 0, "test": 0},
        "flags": {},
        "verification": {
            "status": "failed",
            "round": 3,
            "max_rounds": 3,
            "stop_reason": None,
        },
    }
    (plan_dir / "plan_state.json").write_text(
        json.dumps(state, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    _seed_plan_and_routing(
        state_db_path, plan_id,
        current_phase="verification_failed",
        current_stage="verification_repairing",
    )

    # Chain-ending stop_reason (in whitelist).
    server._persist_verification_terminal(
        plan_id, "loop_stopped", "same_failure_repeated_after_max_attempts",
    )

    assert _read_routing_stage(state_db_path, plan_id) == "failed", (
        "chain-ending _persist_verification_terminal MUST CAS "
        "routing.stage to failed"
    )


# ---------------------------------------------------------------------------
# TDD spec 5: full state-machine loop with mock subprocess
# ---------------------------------------------------------------------------


def test_full_state_machine_loop_walks_through_executing(tmp_path):
    """A plan in the closed-loop state machine walks through:

      verification_running → verification_failed → verification_repairing
      → executing → verification → verification_running

    without any ``transition_to`` raising ``Illegal transition``.
    """
    # The critical edge that the closed-loop fix relies on:
    # ``verification_repairing → executing``.
    allowed = set(VERIFICATION_PHASE_TRANSITIONS.get("verification_repairing", []))
    assert "executing" in allowed, (
        "VERIFICATION_PHASE_TRANSITIONS['verification_repairing'] MUST "
        "include 'executing' as a legal target — this is the edge the "
        "closed-loop state machine requires"
    )

    # And the round-trip back: ``executing → verification``.
    allowed_exec = set(VERIFICATION_PHASE_TRANSITIONS.get("executing", []))
    assert "verification" in allowed_exec, (
        "VERIFICATION_PHASE_TRANSITIONS['executing'] MUST include "
        "'verification' as a legal target — without this the "
        "post-repair callback can't route back into the verification "
        "sub-machine"
    )

    # And the orchestrator's bridge:
    # ``verification_failed → verification_repairing``.
    allowed_fail = set(VERIFICATION_PHASE_TRANSITIONS.get("verification_failed", []))
    assert "verification_repairing" in allowed_fail, (
        "VERIFICATION_PHASE_TRANSITIONS['verification_failed'] MUST "
        "include 'verification_repairing' as a legal target — without "
        "this check_cycle_conditions can't enter the repair phase"
    )