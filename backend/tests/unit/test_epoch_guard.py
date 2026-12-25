"""Unit tests for the generation guard — ``start_stage`` / ``finish_stage``.

A *stage* is one executor's turn with a plan: the execution stage, the
verification stage, a repair stage.  The guard is what makes the turn
exclusive.  ``start_stage`` mints a generation — the counter in
``plan_routing.executor_epoch`` — and hands back the ``StageHandle``
that owns it; ``finish_stage`` carries that handle back and the
authority compares it with the row inside the transaction that
performs the write.

The properties pinned here are the ones a version cannot express:

* **A late fact is discarded.**  An executor that was superseded and
  wakes up afterwards must not be able to write the plan's terminal
  state: the phase neither advances nor retreats, the version does not
  move, and the attempt is audited with ``STALE_EPOCH``.
* **Only one ending lands per generation.**  The second finish inside
  one generation is stale — even though it reads the latest version,
  which is exactly why the version is not enough.
* **A replayed fact is idempotent.**  The same sequence number twice
  changes nothing: no second write, no second audit row, no version
  bump.

The tests run against a REAL SQLite file (the harness's per-test data
root) and a REAL transaction, because the semantics under test are the
semantics of a transaction and of a row — not of a mock.  The stale
handle is *constructed* (two starts, then the older handle) rather
than waited for, so the suite stays deterministic and milliseconds
slow instead of minutes.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest

from state_authority import (
    Actor,
    Expectation,
    ReasonCode,
    StageRefused,
    Transition,
    apply,
    finish_stage,
    start_stage,
)


def _routing_row(state_db: Path, plan_id: str) -> dict[str, Any]:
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


def _audit_rows(state_db: Path, plan_id: str) -> list[dict[str, Any]]:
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


def _verification_row(state_db: Path, plan_id: str) -> dict[str, Any]:
    """The ``plan_verification`` row of ``plan_id`` as a plain dict."""
    conn = sqlite3.connect(str(state_db))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM plan_verification WHERE plan_id = ?", (plan_id,)
        ).fetchone()
        return dict(row) if row is not None else {}
    finally:
        conn.close()


def _stale_audit(state_db: Path, plan_id: str) -> list[dict[str, Any]]:
    """The audit rows that say a fact was discarded for being late."""
    return [
        row
        for row in _audit_rows(state_db, plan_id)
        if row["reason_code"] == ReasonCode.STALE_EPOCH.value
    ]


# ---------------------------------------------------------------------------
# The generation is minted, and it is minted once
# ---------------------------------------------------------------------------


def test_start_stage_mints_the_next_generation(
    isolated_data_root, make_plan
) -> None:
    """A start hands out the generation after the one that was there."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)

    handle = start_stage(plan_id, role="execution")

    assert handle.plan_id == plan_id
    assert handle.role == "execution"
    # The previous generation plus one.
    assert handle.epoch == 2
    assert handle.token

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["executor_epoch"] == 2
    assert row["executor_token"] == handle.token
    assert row["executor_role"] == "execution"
    assert row["version"] == 4


def test_start_stage_mints_a_fresh_token_every_time(
    isolated_data_root, make_plan
) -> None:
    """Two starts are two generations, and two identities."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)

    first = start_stage(plan_id, role="execution")
    second = start_stage(plan_id, role="verification")

    assert second.epoch == first.epoch + 1
    assert second.token != first.token


def test_start_stage_on_a_plan_without_a_routing_row_is_refused(
    isolated_data_root,
) -> None:
    """A plan that is not there cannot have a stage started on it."""
    with pytest.raises(StageRefused) as excinfo:
        start_stage("no-such-plan", role="execution")

    assert excinfo.value.result.ok is False
    assert excinfo.value.result.code == ReasonCode.STATE_NOT_ALLOWED


# ---------------------------------------------------------------------------
# A late fact is discarded
# ---------------------------------------------------------------------------


def test_stale_finish_is_discarded_and_audited(
    isolated_data_root, make_plan
) -> None:
    """The older generation's ending is dropped, and the drop is recorded.

    The phase it wanted is a legal one — ``executing -> completed`` is
    an edge the frozen tables have — so a guard that let the write
    through would move the plan.  The phase and the version come back
    byte for byte as they were, and the attempt lands in the audit
    trail carrying the epoch it was made with.
    """
    plan_id = make_plan(phase="executing", version=3, epoch=1)

    first = start_stage(plan_id, role="execution")
    second = start_stage(plan_id, role="verification")
    assert first.epoch < second.epoch

    before = _routing_row(isolated_data_root.state_db, plan_id)
    audit_before = _audit_rows(isolated_data_root.state_db, plan_id)

    result = finish_stage(first, outcome="completed", target_phase="completed")

    assert result.ok is False
    assert result.code == ReasonCode.STALE_EPOCH
    # The refusal reports the state that is actually there.
    assert result.phase == before["current_phase"]
    assert result.version == before["version"]

    after = _routing_row(isolated_data_root.state_db, plan_id)
    assert after["current_phase"] == before["current_phase"]
    assert after["version"] == before["version"]
    assert after["executor_epoch"] == before["executor_epoch"]
    assert after["executor_token"] == before["executor_token"]

    audit = _audit_rows(isolated_data_root.state_db, plan_id)
    assert len(audit) == len(audit_before) + 1
    rejection = audit[-1]
    assert rejection["outcome"] == "rejected"
    assert rejection["reason_code"] == ReasonCode.STALE_EPOCH.value
    # The epoch the refusal carries is the stale one.
    assert rejection["epoch"] == first.epoch
    # And the audit says WHICH comparison said no: the generation, not
    # the token.  A guard that stopped comparing generations would be
    # caught here.
    detail = json.loads(rejection["detail"])
    assert detail["mismatch"] == "epoch"
    assert detail["expected_epoch"] == first.epoch
    assert detail["current_epoch"] == second.epoch


def test_second_finish_in_same_epoch_is_rejected(
    isolated_data_root, make_plan
) -> None:
    """Two endings in one generation: the second one is stale.

    This is the case a version cannot express.  The second ending
    reads the version the first one wrote, so a version check would
    pass it — the generation is what says it may not write.
    """
    plan_id = make_plan(phase="executing", version=3, epoch=1)
    handle = start_stage(plan_id, role="execution")

    first = finish_stage(handle, outcome="completed")
    assert first.ok is True
    assert first.code is None

    before = _routing_row(isolated_data_root.state_db, plan_id)
    # The first ending retired its generation — that is what makes the
    # second one stale, and it is the mechanism, not the outcome, that
    # this test pins down.
    assert before["executor_epoch"] == handle.epoch + 1

    second = finish_stage(handle, outcome="failed", target_phase="failed")

    assert second.ok is False
    assert second.code == ReasonCode.STALE_EPOCH
    assert second.version == before["version"]
    assert second.phase == before["current_phase"]

    after = _routing_row(isolated_data_root.state_db, plan_id)
    assert after["version"] == before["version"]
    assert after["current_phase"] == before["current_phase"]

    rejection = _audit_rows(isolated_data_root.state_db, plan_id)[-1]
    assert rejection["reason_code"] == ReasonCode.STALE_EPOCH.value
    assert json.loads(rejection["detail"])["mismatch"] == "epoch"


# ---------------------------------------------------------------------------
# A replayed fact changes nothing
# ---------------------------------------------------------------------------


def test_task_fact_replay_is_idempotent_by_seq(
    isolated_data_root, make_plan
) -> None:
    """The same fact, applied twice, changes nothing the second time."""
    plan_id = make_plan(phase="executing", version=3, epoch=1, tasks=["task-1"])

    def _write_the_fact() -> Any:
        return apply(
            plan_id,
            Expectation(phase="executing", epoch=1, seq=7),
            Transition(
                table_writes={
                    "plan_tasks": {"task_id": "task-1", "status": "completed"}
                },
                reason="task_finished",
            ),
            Actor(role="execution"),
        )

    first = _write_the_fact()
    assert first.ok is True
    assert first.version == 4

    audit_after_first = _audit_rows(isolated_data_root.state_db, plan_id)
    row_after_first = _routing_row(isolated_data_root.state_db, plan_id)

    second = _write_the_fact()

    assert second.ok is True
    assert second.code is None
    assert second.version == first.version
    assert second.phase == first.phase

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["version"] == row_after_first["version"]
    assert row["last_applied_seq"] == 7
    # The replay did not add a second audit row.
    assert len(_audit_rows(isolated_data_root.state_db, plan_id)) == len(
        audit_after_first
    )


def test_finish_stage_replay_of_the_same_seq_is_idempotent(
    isolated_data_root, make_plan
) -> None:
    """The same ending, delivered twice, ends the stage once."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)
    handle = start_stage(plan_id, role="execution")

    first = finish_stage(handle, outcome="completed", seq=7)
    assert first.ok is True

    audit_after_first = _audit_rows(isolated_data_root.state_db, plan_id)
    row_after_first = _routing_row(isolated_data_root.state_db, plan_id)

    second = finish_stage(handle, outcome="completed", seq=7)

    assert second.ok is True
    assert second.code is None
    assert second.version == first.version
    assert second.phase == first.phase

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["version"] == row_after_first["version"]
    assert row["last_applied_seq"] == 7
    assert len(_audit_rows(isolated_data_root.state_db, plan_id)) == len(
        audit_after_first
    )


# ---------------------------------------------------------------------------
# What an allowed ending does
# ---------------------------------------------------------------------------


def test_finish_stage_retires_the_generation(
    isolated_data_root, make_plan
) -> None:
    """An ending retires its generation and leaves nobody owning the plan."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)
    handle = start_stage(plan_id, role="execution")

    result = finish_stage(handle, outcome="completed")

    assert result.ok is True
    assert result.code is None

    row = _routing_row(isolated_data_root.state_db, plan_id)
    # The next start mints the generation after this one, so a handle
    # from this generation can never be mistaken for the current one.
    assert row["executor_epoch"] == handle.epoch + 1
    # The executor columns say NULL when nobody owns the plan.
    assert row["executor_role"] is None
    assert row["executor_pid"] is None
    assert row["executor_token"] is None


def test_finish_stage_moves_the_phase_when_the_edge_exists(
    isolated_data_root, make_plan
) -> None:
    """The ending may carry the phase the plan ends up in."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)
    handle = start_stage(plan_id, role="execution")

    result = finish_stage(handle, outcome="completed", target_phase="completed")

    assert result.ok is True
    assert result.phase == "completed"

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "completed"


def test_finish_stage_refuses_a_phase_the_plan_may_not_go_to(
    isolated_data_root, make_plan
) -> None:
    """An edge the frozen tables do not have is refused, not performed."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)
    handle = start_stage(plan_id, role="execution")

    result = finish_stage(handle, outcome="completed", target_phase="interview")

    assert result.ok is False
    assert result.code == ReasonCode.STATE_NOT_ALLOWED

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "executing"


# ---------------------------------------------------------------------------
# The single-round path
# ---------------------------------------------------------------------------
#
# The single-round path (``auto_fix=False``) runs ONE round and ends with
# a terminal write.  That write is the round's ending, so it has to
# carry the round's generation — a round that wakes up after the next
# generation took over must not close a plan that is no longer its own.
#
# The case is built by DRIVING the route: the round's stubbed
# orchestrator lets the next generation take over the plan in the middle
# of the round, which is exactly the window a late verdict arrives in.


def _seed_a_single_round_plan(isolated_data_root: Any, plan_id: str) -> Any:
    """Give ``plan_id`` everything the single-round path needs to run.

    The route reads the plan's directory, its project directory and its
    verification row before it starts a round, and it refuses a start
    whose project directory it cannot resolve.  The row is seeded with
    the status a running round carries (``running``), so the verdict's
    ABSENCE afterwards means "the fact was discarded" rather than "the
    row was never there".
    """
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    plan_dir = isolated_data_root.plan_dir(plan_id)
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "tasks.json").write_text(
        json.dumps({"tasks": []}), encoding="utf-8"
    )
    (plan_dir / "plan_state.json").write_text(
        json.dumps(
            {
                "plan_id": plan_id,
                "current_phase": "ready",
                "completed_phases": [],
                "review_rounds": {"prd": 0, "arch": 0, "test": 0},
                "flags": {"arch_enabled": False, "test_enabled": False},
            }
        ),
        encoding="utf-8",
    )
    project_dir = plan_dir / "project"
    project_dir.mkdir(parents=True, exist_ok=True)

    conn = isolated_data_root.connect()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO plan_execution "
            "(plan_id, attempt_count, project_dir, exec_status, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (plan_id, 0, str(project_dir), "completed", "2026-01-01T00:00:00Z"),
        )
        conn.commit()
    finally:
        conn.close()

    conn = isolated_data_root.connect()
    try:
        VerificationRepository(conn).init_round(
            plan_id, round_n=1, max_rounds=3
        )
    finally:
        conn.close()
    return project_dir


def test_the_single_rounds_late_verdict_is_discarded(
    isolated_data_root, make_plan, monkeypatch
) -> None:
    """A round that was overtaken does not close the plan.

    The round's verdict is TWO facts: the status on
    ``plan_verification`` and the phase on ``plan_routing``.  A round
    that was overtaken must land NEITHER of them — a verdict that lands
    on one half and not the other is the split-brain the guard exists
    to prevent.

    What it leaves behind is exactly one audit row, and that row
    carries the generation the late verdict was made with.
    """
    import server
    from routes import verification as routes_verification

    monkeypatch.setattr(server, "PLANS_DIR", isolated_data_root.plans_dir)

    plan_id = make_plan(phase="executing", version=3, epoch=1)
    server._verification_legacy_state.pop(plan_id, None)
    _seed_a_single_round_plan(isolated_data_root, plan_id)

    state_db = isolated_data_root.state_db
    taken_over: dict[str, Any] = {}

    class _RoundThatIsOvertaken:
        """The round's orchestrator, with the takeover in the middle.

        The verdict is computed first and written afterwards, so the
        takeover belongs between the two: the round is working, the
        plan moves on, and the verdict arrives late.
        """

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def start_verification_cycle(
            self,
            round_number: int = 1,
            force: bool = False,
            resume: bool = False,
            round_instance: int = 0,
        ) -> dict[str, Any]:
            return {
                "verification_results": [{"status": "FAILED"}],
                "summary": "the round finished its work",
                "execution_profile": {},
            }

        def check_cycle_conditions(
            self, report: dict[str, Any], round_number: int = 1
        ) -> dict[str, Any]:
            # The generation the round was given is the one the row
            # names right now — the round minted it when it started.
            taken_over["stale_epoch"] = _routing_row(state_db, plan_id)[
                "executor_epoch"
            ]
            # The next generation takes the plan over.
            taken_over["handle"] = start_stage(plan_id, role="repair")
            row = _routing_row(state_db, plan_id)
            taken_over["phase"] = row["current_phase"]
            taken_over["version"] = row["version"]
            return {
                "status": "failed",
                "stop_reason": "the round's verdict arrives late",
                "repair_tasks": [],
            }

    monkeypatch.setattr(server, "VerificationOrchestrator", _RoundThatIsOvertaken)
    monkeypatch.setattr(server, "create_coding_tool", lambda *args, **kwargs: None)

    try:
        routes_verification.start_verification(
            plan_id, server.StartVerificationRequest(auto_fix=False)
        )

        # The round runs in a thread: wait for it to end before reading
        # the rows it was going to write.
        thread = None
        for _ in range(400):
            record = server._verification_legacy_state.get(plan_id) or {}
            candidate = record.get("thread")
            if candidate is not None:
                thread = candidate
                if not candidate.is_alive():
                    break
            time.sleep(0.01)
        assert thread is not None, "the round's thread never started"
        thread.join(timeout=10)
        assert not thread.is_alive(), "the round's thread did not finish"

        # The verdict landed NOWHERE.
        verdict = _verification_row(state_db, plan_id)
        assert verdict["verification_status"] == "running", (
            "a round that was overtaken must not write its verdict: "
            f"verification_status is {verdict['verification_status']!r}"
        )

        # The plan's phase and version did not move.
        after = _routing_row(state_db, plan_id)
        assert after["current_phase"] == taken_over["phase"]
        assert after["version"] == taken_over["version"]

        # And the attempt left exactly one trace, carrying the
        # generation the late verdict was made with.
        refusals = _stale_audit(state_db, plan_id)
        assert len(refusals) == 1, (
            f"expected exactly one STALE_EPOCH audit row, got {len(refusals)}"
        )
        assert refusals[0]["epoch"] == taken_over["stale_epoch"]
        detail = json.loads(refusals[0]["detail"] or "{}")
        assert detail["expected_epoch"] == taken_over["stale_epoch"]
        assert detail["current_epoch"] == taken_over["handle"].epoch
    finally:
        server._verification_legacy_state.pop(plan_id, None)


def test_the_single_round_start_is_refused_when_no_generation_can_be_minted(
    isolated_data_root, make_plan, monkeypatch
) -> None:
    """A round that cannot be guarded must not run.

    The single-round path's ending carries the round's generation.  A
    round whose generation could not be minted has no ending that CAN
    be guarded — and an ending that cannot be guarded lands whatever it
    says.  So the START is refused, in the one envelope every refusal
    travels in, instead of letting the round run unguarded.
    """
    import server
    from routes import verification as routes_verification
    from state_authority import ApplyResult, StageRefused

    monkeypatch.setattr(server, "PLANS_DIR", isolated_data_root.plans_dir)

    plan_id = make_plan(phase="executing", version=3, epoch=1)
    server._verification_legacy_state.pop(plan_id, None)
    _seed_a_single_round_plan(isolated_data_root, plan_id)

    def _refused_mint(*args: Any, **kwargs: Any) -> Any:
        raise StageRefused(
            ApplyResult(
                ok=False,
                code=ReasonCode.EXECUTOR_RUNNING,
                version=3,
                phase="executing",
            )
        )

    monkeypatch.setattr(
        routes_verification, "_mint_round_generation", _refused_mint
    )

    try:
        response = routes_verification.start_verification(
            plan_id, server.StartVerificationRequest(auto_fix=False)
        )

        # The refusal travels in the ONE envelope, with the authority's
        # own code — a caller can branch on it without reading prose.
        assert response.status_code == 409
        body = json.loads(response.body)
        assert body["error"]["code"] == ReasonCode.EXECUTOR_RUNNING.value
        assert body["error"]["current_phase"] == "executing"
        assert body["error"]["version"] == 3

        # And no round ran: the plan's own state still says the round
        # is running, because nothing wrote a verdict on it.
        verdict = _verification_row(isolated_data_root.state_db, plan_id)
        assert verdict["verification_status"] == "running"
    finally:
        server._verification_legacy_state.pop(plan_id, None)


def test_the_single_round_start_is_refused_when_the_authority_cannot_be_reached(
    isolated_data_root, make_plan, monkeypatch
) -> None:
    """An authority that cannot be reached refuses the start too.

    The other refusal branch — the authority SAYING no — is not the
    only way a single-round start can be refused.  When the authority
    cannot be reached AT ALL, the generation cannot be minted, and a
    round whose ending cannot be guarded must not run.  That refusal
    travels in the same machine-decidable envelope: the caller branches
    on the code, and the phase and the version say WHICH state the
    plan was in when it was refused.

    The envelope's phase and version are the routing row's OWN values —
    read while the row can still be read.  The row is the plan's
    actual state, and a refusal that names a state the plan is not in
    is a refusal a caller cannot act on.
    """
    import server
    from routes import verification as routes_verification

    monkeypatch.setattr(server, "PLANS_DIR", isolated_data_root.plans_dir)

    plan_id = make_plan(phase="executing", version=3, epoch=1)
    server._verification_legacy_state.pop(plan_id, None)
    _seed_a_single_round_plan(isolated_data_root, plan_id)

    def _unreachable_mint(*args: Any, **kwargs: Any) -> Any:
        # The authority could not be reached at all.  That is not a
        # refusal the authority made — the caller has to render it.
        return None

    monkeypatch.setattr(
        routes_verification, "_mint_round_generation", _unreachable_mint
    )

    try:
        response = routes_verification.start_verification(
            plan_id, server.StartVerificationRequest(auto_fix=False)
        )

        # The refusal travels in the ONE envelope: a caller branches on
        # the code alone, without reading prose.
        assert response.status_code == 409
        body = json.loads(response.body)
        assert set(body["error"]) == {"code", "current_phase", "version"}
        assert body["error"]["code"] == ReasonCode.STATE_NOT_ALLOWED.value

        # The envelope names the state the plan is ACTUALLY in — the
        # routing row, read after the refusal.  The refusal itself
        # moved nothing: the row still says what the envelope says.
        row = _routing_row(isolated_data_root.state_db, plan_id)
        assert body["error"]["current_phase"] == row["current_phase"]
        assert body["error"]["version"] == row["version"]
        assert isinstance(body["error"]["version"], int)

        # No round ran: the plan's own state still says the round is
        # running, because nothing wrote a verdict on it, and no
        # worker was published for it either.
        verdict = _verification_row(isolated_data_root.state_db, plan_id)
        assert verdict["verification_status"] == "running"
        record = server._verification_legacy_state.get(plan_id) or {}
        assert record.get("thread") is None

        # And the claim this request took went back: the plan does not
        # stay "starting" for the rest of the claim's life although
        # nothing is starting.
        assert server._verification_start_in_progress(plan_id) is False
    finally:
        server._verification_legacy_state.pop(plan_id, None)
