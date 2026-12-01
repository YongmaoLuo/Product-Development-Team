"""The zombie-round file guard, demoted to a redundant guard.

``backend/zombie_rounds.py`` used to be the only thing that stopped a
dead verification round from writing the plan's terminal state: the
watchdog wrote a mark into the plan directory, the round read it back
before it wrote, and a round that had been written off was refused.

That guard was real, and it is still real — but it was a *file* guard
sitting next to a *database* that knows which generation owns the plan.
The file can only see what somebody remembered to write into it, and
the database knows the generation as of the last committed write.  So
the file guard is now **redundant**: the decisive guard is the
generation the fact carries, compared with the generation the row
holds, inside the transaction that performs the write.

This file is demoted, not deleted.  Everything it used to do it still
does:

* the marker lives where it always lived (``.verification_zombie_rounds.json``
  in the plan directory);
* the key is still the round's own token;
* ``invalidate`` still records why the round died and who said so;
* ``clear`` still retires exactly one round's mark;
* every read still degrades to "nothing is invalidated" rather than
  raising.

What these tests pin down:

* the marker keeps its place, its keys and its semantics;
* the marker is **not** the decider — the database is, and the case the
  marker cannot see (the mark was never written, or it was cleared)
  is exactly the case the database covers;
* a fact from a superseded generation is discarded by the production
  terminal write: the phase neither advances nor retreats, the version
  does not move, and the attempt is audited with both epochs;
* the current generation is not refused by anything.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

import server as srv
import verification_loop as vl
import zombie_rounds
from plan_state import PlanState
from state_authority import (
    ReasonCode,
    finish_stage,
    stage_epoch_for,
    start_stage,
)
from state_machine.repositories.routing_repository import ConflictError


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


def _stale_audit(state_db: Path, plan_id: str) -> list[dict[str, Any]]:
    """The rows that say a fact was discarded for being late."""
    return [
        row
        for row in _audit_rows(state_db, plan_id)
        if row["reason_code"] == ReasonCode.STALE_EPOCH.value
    ]


def _verification_row(state_db: Path, plan_id: str) -> dict[str, Any]:
    """The plan's ``plan_verification`` row, as a plain dict."""
    conn = sqlite3.connect(str(state_db))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM plan_verification WHERE plan_id = ?", (plan_id,)
        ).fetchone()
        return dict(row) if row is not None else {}
    finally:
        conn.close()


def _seed_running_verification(data_root, plan_id: str) -> None:
    """The row the round start stamped: the round is still running."""
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    conn = data_root.connect()
    try:
        VerificationRepository(conn).insert(plan_id, "running")
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# The marker keeps its shape
# ---------------------------------------------------------------------------


def test_the_marker_keeps_its_place(
    isolated_data_root, make_plan
) -> None:
    """The marker is still the hidden file in the plan directory."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)
    plan_dir = isolated_data_root.plan_dir(plan_id)

    zombie_rounds.invalidate(
        plan_dir, "round-1", reason="verification_log_stale", actor="watchdog"
    )

    marker = plan_dir / ".verification_zombie_rounds.json"
    assert marker.exists()
    assert zombie_rounds.zombie_rounds_path(plan_dir) == marker


def test_the_marker_is_keyed_by_the_round_token(
    isolated_data_root, make_plan
) -> None:
    """One round's mark is another round's business, and clearing is exact."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)
    plan_dir = isolated_data_root.plan_dir(plan_id)

    zombie_rounds.invalidate(
        plan_dir, "round-1", reason="stale_log", actor="watchdog"
    )
    zombie_rounds.invalidate(
        plan_dir, "round-2", reason="dead_executor", actor="watchdog"
    )

    assert zombie_rounds.is_invalidated(plan_dir, "round-1") is True
    assert zombie_rounds.is_invalidated(plan_dir, "round-2") is True
    assert zombie_rounds.is_invalidated(plan_dir, "round-3") is False

    zombie_rounds.clear(plan_dir, "round-1")

    assert zombie_rounds.is_invalidated(plan_dir, "round-1") is False
    assert zombie_rounds.is_invalidated(plan_dir, "round-2") is True


def test_an_unreadable_marker_degrades_to_nothing_invalidated(
    isolated_data_root, make_plan
) -> None:
    """A torn marker answers "nothing is invalidated" — it never raises."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)
    plan_dir = isolated_data_root.plan_dir(plan_id)

    (plan_dir / ".verification_zombie_rounds.json").write_text(
        "{not json at all", encoding="utf-8"
    )

    assert zombie_rounds.is_invalidated(plan_dir, "round-1") is False


# ---------------------------------------------------------------------------
# The marker is not the decider
# ---------------------------------------------------------------------------


def test_the_marker_says_live_while_the_database_says_stale(
    isolated_data_root, make_plan
) -> None:
    """The case the file cannot see is the case the database covers.

    The round's marker was never written — the watchdog saw nothing, or
    the mark was cleared, or the round died in a way nobody recorded.
    The file therefore says "this round is alive".  The database says
    the generation moved on.

    The database is the decider, so the fact is discarded.
    """
    plan_id = make_plan(phase="executing", version=3, epoch=1)
    plan_dir = isolated_data_root.plan_dir(plan_id)

    first = start_stage(plan_id, role="verification", token="round-1")
    # The next generation takes over.
    second = start_stage(plan_id, role="repair")

    # The file guard: it sees nothing at all.
    assert zombie_rounds.is_invalidated(plan_dir, "round-1") is False

    before = _routing_row(isolated_data_root.state_db, plan_id)

    plan_state = PlanState(plan_dir)
    plan_state.reload()
    plan_state.executor_epoch = first.epoch
    with pytest.raises(ConflictError):
        plan_state.transition_to("failed")

    after = _routing_row(isolated_data_root.state_db, plan_id)
    # The phase neither advanced nor retreated, and the version did not
    # move: the fact was discarded, not applied.
    assert after["current_phase"] == before["current_phase"] == "executing"
    assert after["version"] == before["version"]

    refusals = _stale_audit(isolated_data_root.state_db, plan_id)
    assert len(refusals) == 1
    detail = json.loads(refusals[0]["detail"])
    assert detail["expected_epoch"] == first.epoch
    assert detail["current_epoch"] == second.epoch


def test_a_cleared_marker_does_not_resurrect_a_stale_generation(
    isolated_data_root, make_plan
) -> None:
    """Retiring the mark does not retire the generation.

    The mark and the generation are two different facts.  Clearing the
    mark says "this round is no longer interesting"; it says nothing
    about who owns the plan now.
    """
    plan_id = make_plan(phase="executing", version=3, epoch=1)
    plan_dir = isolated_data_root.plan_dir(plan_id)

    first = start_stage(plan_id, role="verification", token="round-1")
    start_stage(plan_id, role="repair")

    zombie_rounds.invalidate(
        plan_dir, "round-1", reason="stale_log", actor="watchdog"
    )
    zombie_rounds.clear(plan_dir, "round-1")

    assert zombie_rounds.is_invalidated(plan_dir, "round-1") is False

    before = _routing_row(isolated_data_root.state_db, plan_id)

    plan_state = PlanState(plan_dir)
    plan_state.reload()
    plan_state.executor_epoch = first.epoch
    with pytest.raises(ConflictError):
        plan_state.transition_to("failed")

    after = _routing_row(isolated_data_root.state_db, plan_id)
    assert after["current_phase"] == before["current_phase"]
    assert after["version"] == before["version"]
    assert len(_stale_audit(isolated_data_root.state_db, plan_id)) == 1


def test_the_current_generation_is_not_refused(
    isolated_data_root, make_plan
) -> None:
    """The guard refuses late facts — not the ones that are on time."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)
    plan_dir = isolated_data_root.plan_dir(plan_id)

    handle = start_stage(plan_id, role="execution")

    plan_state = PlanState(plan_dir)
    plan_state.reload()
    plan_state.executor_epoch = handle.epoch
    plan_state.transition_to("failed")

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "failed"
    assert _stale_audit(isolated_data_root.state_db, plan_id) == []


# ---------------------------------------------------------------------------
# The one door the three kinds of terminal write share
# ---------------------------------------------------------------------------


def test_the_door_takes_the_generation_the_identity_names(
    isolated_data_root, make_plan
) -> None:
    """A writer that kept its token knows its generation from the token.

    The authority remembers which generation each identity was minted
    with, so the writer that never held a handle can still say which
    generation it belongs to — and the door compares that with the row.
    """
    plan_id = make_plan(phase="executing", version=3, epoch=1)

    handle = start_stage(plan_id, role="verification", token="round-1")
    assert stage_epoch_for(plan_id, "round-1") == handle.epoch

    # The next generation takes over.
    second = start_stage(plan_id, role="repair")

    result = finish_stage(
        plan_id=plan_id,
        role="verification",
        outcome="failed",
        epoch=stage_epoch_for(plan_id, "round-1"),
        token="round-1",
        target_phase="failed",
    )

    assert result.ok is False
    assert result.code == ReasonCode.STALE_EPOCH
    assert result.phase == "executing"

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "executing"
    assert row["executor_epoch"] == second.epoch

    refusals = _stale_audit(isolated_data_root.state_db, plan_id)
    assert len(refusals) == 1
    detail = json.loads(refusals[0]["detail"])
    assert detail["expected_epoch"] == handle.epoch
    assert detail["current_epoch"] == second.epoch


# ---------------------------------------------------------------------------
# The round verdict: the last bare write the legacy loop has
# ---------------------------------------------------------------------------
#
# ``verification_loop._record_round_verdict_persist`` writes the round's
# verdict into ``plan_verification`` — the PLAN's column — and the only
# guard it had was the file marker: the round read the mark back and
# stayed quiet if somebody had written it down.
#
# The marker can only see what somebody remembered to write into it, so
# the round nobody noticed dying wrote its verdict onto a plan that had
# moved on.  The database is the decider: the round's own generation —
# the one its own token was minted with — compared with the row inside
# the very transaction that performs the write.


def test_a_late_round_verdict_is_discarded_by_the_database(
    isolated_data_root, make_plan, monkeypatch
) -> None:
    """The verdict of an overtaken generation never reaches the column.

    The round's generation was superseded while the round was still
    working, so the verdict that arrives afterwards is a fact from a
    generation that is no longer in charge.  The file marker says the
    round is alive — nobody wrote the mark down — and the database says
    the generation moved on.  The database is the decider.
    """
    plan_id = make_plan(phase="executing", version=3, epoch=1)
    plan_dir = isolated_data_root.plan_dir(plan_id)
    monkeypatch.setattr(srv, "PLANS_DIR", isolated_data_root.plans_dir)
    _seed_running_verification(isolated_data_root, plan_id)

    first = start_stage(plan_id, role="verification", token="round-1")
    # The next generation takes over.
    second = start_stage(plan_id, role="repair")

    # The file guard: it sees nothing at all.
    assert zombie_rounds.is_invalidated(plan_dir, "round-1") is False

    vl._record_round_verdict_persist(
        plan_id, "round-1", "failed", "late_verdict", {"results": {}},
    )

    row = _verification_row(isolated_data_root.state_db, plan_id)
    assert row["verification_status"] == "running", (
        "the verdict of an overtaken generation was written into "
        "plan_verification — the plan now reports a verdict for a round "
        "that no longer owns it"
    )

    refusals = _stale_audit(isolated_data_root.state_db, plan_id)
    assert len(refusals) == 1, (
        f"the discarded verdict left {len(refusals)} STALE_EPOCH rows "
        "behind — exactly one is what a refusal leaves"
    )
    detail = json.loads(refusals[0]["detail"])
    assert detail["expected_epoch"] == first.epoch
    assert detail["current_epoch"] == second.epoch


def test_the_verdict_of_the_current_generation_still_lands(
    isolated_data_root, make_plan, monkeypatch
) -> None:
    """The guard refuses late facts — not the ones that are on time."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)
    monkeypatch.setattr(srv, "PLANS_DIR", isolated_data_root.plans_dir)
    _seed_running_verification(isolated_data_root, plan_id)

    start_stage(plan_id, role="verification", token="round-1")

    vl._record_round_verdict_persist(
        plan_id, "round-1", "failed", "round_failed", {"results": {}},
    )

    row = _verification_row(isolated_data_root.state_db, plan_id)
    assert row["verification_status"] == "failed", (
        "the verdict of the round that owns the plan was refused — the "
        "guard is refusing more than the late facts"
    )
    assert _stale_audit(isolated_data_root.state_db, plan_id) == []


def test_the_file_guard_refuses_before_the_database_is_asked(
    isolated_data_root, make_plan, monkeypatch
) -> None:
    """A round that was declared dead does not get to speak for the plan.

    The marker is an early exit, not the decider: it can say "this
    round is dead" and end the matter, but it cannot say "this round is
    late".  A dead round is therefore refused without the generation
    ever being in question — and without a generation refusal being
    recorded, because none was asked for.
    """
    plan_id = make_plan(phase="executing", version=3, epoch=1)
    plan_dir = isolated_data_root.plan_dir(plan_id)
    monkeypatch.setattr(srv, "PLANS_DIR", isolated_data_root.plans_dir)
    _seed_running_verification(isolated_data_root, plan_id)

    first = start_stage(plan_id, role="verification", token="round-1")
    start_stage(plan_id, role="repair")

    zombie_rounds.invalidate(
        plan_dir, "round-1", reason="stale_log", actor="watchdog"
    )

    vl._record_round_verdict_persist(
        plan_id, "round-1", "failed", "late_verdict", {"results": {}},
    )

    row = _verification_row(isolated_data_root.state_db, plan_id)
    assert row["verification_status"] == "running", (
        "a round that was declared dead wrote its verdict into "
        "plan_verification"
    )
    assert _stale_audit(isolated_data_root.state_db, plan_id) == [], (
        "the file guard answered first, so the generation was never in "
        "question — a generation refusal was recorded for a write that "
        "never got that far (stale epoch %r)" % (first.epoch,)
    )

