"""A plan that has ended is not still verifying — and its clock stops.

The defect this pins
--------------------
2026-12-27, on live data: a plan crashed out of execution (the
executor's provider chain failed at 18:52).  The phase was written to
``failed`` — and the ``plan_verification`` row was left holding
``verification_status = 'running'`` from an earlier round.  Two live
plans carried that shape::

    phase=failed, verification_status=running

A plan whose phase says ``failed`` is not verifying anything any more.
A row that says ``running`` is the half that is wrong, and every
reader that repeats it reports a round that is not there — the card
header says 「验证中」 above a body naming a failure that already
happened.

The second half of the same defect is the clock: ``progress_view.
runtime.elapsed_sec`` is ``now - started_at``, so for a plan that died
two days ago it keeps growing for as long as anybody polls it.  The
number stops meaning anything, and a growing number on a dead plan is
the shape an operator reads as "it is still working".

What is pinned
--------------
**The write side.**  Every path that writes a terminal phase closes a
verification row that still claims a live round:

* ``state_authority.apply`` — the door every phase write goes through
  (and the one ``PlanState`` and ``RoutingRepository`` use);
* ``PlanState.transition_to`` — the plan-state layer's own path;
* ``state_authority.finish_stage`` — a stage that ends;
* the lease-expiry inference — the ending nobody is going to write.

and it closes the row **in the same transaction as the phase**, so the
two halves of the fact cannot disagree.

**What it must NOT close.**  A transition that is not an ending (a
re-queue, a move into the verification sub-machine), a row that already
carries a verdict (the verification's own writers own that verdict),
and a round that is still in flight (a verification executor owns the
plan: it writes its own verdict when it ends).

**The read side.**  A row that is ALREADY stale on disk is reported as
the terminal verdict it should have been — in the status endpoint's
top-level fields, in the nested ``verification`` section and in the
summary's ``state.verification`` block — without anybody writing to the
database.

**The clock.**  A plan in a terminal phase reports the duration it
took; a plan that is still in play keeps counting.

The tests run against a REAL SQLite file (the harness's per-test data
root), because the semantics under test are the semantics of a
transaction and of a row — not of a mock.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional

import pytest
from fastapi.testclient import TestClient

import server
from state_authority import (
    Actor,
    Expectation,
    ReasonCode,
    Transition,
    apply,
    bind_pid,
    finish_stage,
    renew_lease,
    start_stage,
)
from state_machine.repositories.execution_repository import ExecutionRepository
from state_machine.repositories.verification_repository import (
    VerificationRepository,
)
from tests.fixtures.authority_harness import insert_plan_routing_row


#: The instant the seeded plan started, and the instant it ended.  Both
#: are fixed, so the duration the clock reports is a number a reader
#: can check by hand.
STARTED_AT = "2026-12-27T10:00:00Z"
ENDED_AT = "2026-12-27T10:30:00Z"

#: The duration between them — what a frozen clock must report.
ELAPSED_SECONDS = 1800


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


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


def _seed_running_verification(root, plan_id: str) -> None:
    """Give ``plan_id`` a verification row that still claims a live round.

    This is the shape the live plans carried: a row stamped ``running``
    by a round that is no longer there.
    """
    conn = root.connect()
    try:
        VerificationRepository(conn).init_round(plan_id, 1, 3)
    finally:
        conn.close()


def _seed_terminal_verification(root, plan_id: str, status: str) -> None:
    """Give ``plan_id`` a verification row that already carries a verdict."""
    conn = root.connect()
    try:
        repo = VerificationRepository(conn)
        repo.init_round(plan_id, 1, 3)
        repo.mark_stopped(plan_id, "max_rounds_reached", status=status)
    finally:
        conn.close()


def _dead_pid() -> int:
    """The pid of a process that is gone.

    The lease-expiry path only infers an ending when the owner is gone,
    so the test needs a pid that names nothing.  A child that has been
    reaped is exactly that.
    """
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return int(child.pid)


@pytest.fixture
def client() -> TestClient:
    """A client on the real application."""
    return TestClient(server.app)


def _seed_plan_tree(root, plan_id: str) -> Path:
    """The plan's directory, with the artefacts a status read needs."""
    plan_dir = root.plan_dir(plan_id)
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "tasks.json").write_text(
        json.dumps({"tasks": []}), encoding="utf-8"
    )
    return plan_dir


def _seed_execution_row(root, plan_id: str, *, started_at: str) -> None:
    """The execution row of a run that happened — the plan clock's origin."""
    conn = root.connect()
    try:
        ExecutionRepository(conn).insert(
            plan_id,
            project_dir=str(root.plan_dir(plan_id)),
            exec_status="failed",
            started_at=started_at,
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# (a) Every terminal-write path closes a running verification row
# ---------------------------------------------------------------------------


def test_apply_to_a_terminal_phase_closes_a_running_verification_row(
    isolated_data_root, make_plan
) -> None:
    """The door every phase write goes through closes the row."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)
    _seed_running_verification(isolated_data_root, plan_id)

    result = apply(
        plan_id,
        Expectation(phase="executing", version=3, epoch=1),
        Transition(target_phase="failed", reason="the executor crashed"),
        Actor(role="route"),
    )

    assert result.ok is True
    row = _verification_row(isolated_data_root.state_db, plan_id)
    assert row["verification_status"] == "failed"
    assert row["verification_stop_reason"] == "plan_failed"


def test_the_plan_state_layer_closes_a_running_verification_row(
    isolated_data_root, make_plan
) -> None:
    """``PlanState.transition_to`` — the layer the workflow writes through."""
    from plan_state import PlanState

    plan_id = make_plan(phase="executing", version=3, epoch=1)
    _seed_running_verification(isolated_data_root, plan_id)

    PlanState(isolated_data_root.plan_dir(plan_id)).transition_to("failed")

    row = _verification_row(isolated_data_root.state_db, plan_id)
    assert row["verification_status"] == "failed"
    assert row["verification_stop_reason"] == "plan_failed"


def test_a_finished_stage_closes_a_running_verification_row(
    isolated_data_root, make_plan
) -> None:
    """``finish_stage`` — the ending of a stage."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)
    _seed_running_verification(isolated_data_root, plan_id)
    handle = start_stage(plan_id, role="execution")

    result = finish_stage(
        handle, outcome="failed", target_phase="failed"
    )

    assert result.ok is True
    row = _verification_row(isolated_data_root.state_db, plan_id)
    assert row["verification_status"] == "failed"
    assert row["verification_stop_reason"] == "plan_failed"


def test_the_inferred_terminal_state_closes_a_running_verification_row(
    isolated_data_root, make_plan
) -> None:
    """The ending nobody is going to write: the lease ran out, the owner is gone."""
    plan_id = make_plan(
        phase="executing",
        version=3,
        epoch=1,
        # The lease has run out: without that, the owner being gone is
        # not enough — the holder still has the exit to report.
        lease="2020-01-01T00:00:00Z",
    )
    _seed_running_verification(isolated_data_root, plan_id)
    handle = start_stage(plan_id, role="execution")
    bind_pid(handle, pid=_dead_pid(), started_at="2026-12-27T10:00:00Z")

    result = renew_lease(handle, expires_at="2026-12-27T10:05:00Z")

    assert result.ok is False
    assert result.code == ReasonCode.STATE_NOT_ALLOWED
    assert result.phase == "failed"
    row = _verification_row(isolated_data_root.state_db, plan_id)
    assert row["verification_status"] == "failed"
    assert row["verification_stop_reason"] == "plan_failed"


def test_the_phase_and_the_verdict_land_together(
    isolated_data_root, make_plan
) -> None:
    """One transaction, one fact: the phase and the verdict cannot disagree."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)
    _seed_running_verification(isolated_data_root, plan_id)

    apply(
        plan_id,
        Expectation(phase="executing", version=3, epoch=1),
        Transition(target_phase="stopped", reason="the operator stopped it"),
        Actor(role="route"),
    )

    routing = _routing_row(isolated_data_root.state_db, plan_id)
    assert routing["current_phase"] == "stopped"
    row = _verification_row(isolated_data_root.state_db, plan_id)
    assert row["verification_status"] == "loop_stopped"
    assert row["verification_stop_reason"] == "plan_stopped"


# ---------------------------------------------------------------------------
# (b) What the helper must NOT close
# ---------------------------------------------------------------------------


def test_a_requeue_does_not_close_the_row(
    isolated_data_root, make_plan
) -> None:
    """A re-queue is not an ending: the verification will continue."""
    plan_id = make_plan(phase="failed", version=3, epoch=1)
    _seed_running_verification(isolated_data_root, plan_id)

    apply(
        plan_id,
        Expectation(phase="failed", version=3, epoch=1),
        Transition(target_phase="queued", reason="the operator re-queued it"),
        Actor(role="route"),
    )

    row = _verification_row(isolated_data_root.state_db, plan_id)
    assert row["verification_status"] == "running"
    assert row["verification_stop_reason"] is None


def test_a_move_into_the_verification_submachine_does_not_close_the_row(
    isolated_data_root, make_plan
) -> None:
    """Moving into the verification sub-machine is not an ending."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)
    _seed_running_verification(isolated_data_root, plan_id)

    apply(
        plan_id,
        Expectation(phase="executing", version=3, epoch=1),
        Transition(target_phase="verification", reason="start_verification"),
        Actor(role="route"),
    )

    row = _verification_row(isolated_data_root.state_db, plan_id)
    assert row["verification_status"] == "running"
    assert row["verification_stop_reason"] is None


def test_a_row_that_already_carries_a_verdict_is_left_alone(
    isolated_data_root, make_plan
) -> None:
    """The verification's own verdict is not second-guessed."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)
    _seed_terminal_verification(
        isolated_data_root, plan_id, "passed"
    )

    apply(
        plan_id,
        Expectation(phase="executing", version=3, epoch=1),
        Transition(target_phase="failed", reason="the executor crashed"),
        Actor(role="route"),
    )

    row = _verification_row(isolated_data_root.state_db, plan_id)
    assert row["verification_status"] == "passed"
    assert row["verification_stop_reason"] == "max_rounds_reached"


def test_a_round_that_owns_the_plan_is_not_closed(
    isolated_data_root, make_plan
) -> None:
    """A verification executor owns the plan: it writes its own verdict."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)
    _seed_running_verification(isolated_data_root, plan_id)
    # The verification round takes the plan over.
    start_stage(plan_id, role="verification")
    assert (
        _routing_row(isolated_data_root.state_db, plan_id)["executor_role"]
        == "verification"
    )

    apply(
        plan_id,
        Expectation(phase="executing", version=3, epoch=1),
        Transition(target_phase="failed", reason="the executor crashed"),
        Actor(role="route"),
    )

    row = _verification_row(isolated_data_root.state_db, plan_id)
    assert row["verification_status"] == "running"
    assert row["verification_stop_reason"] is None


def test_a_metadata_write_does_not_close_the_row(
    isolated_data_root, make_plan
) -> None:
    """A write that sets no phase sets no ending either."""
    plan_id = make_plan(phase="failed", version=3, epoch=1)
    _seed_running_verification(isolated_data_root, plan_id)

    apply(
        plan_id,
        Expectation(phase="failed", version=3, epoch=1),
        Transition(
            target_phase=None,
            table_writes={"plan_routing": {"substage": None}},
            reason="a metadata write",
        ),
        Actor(role="route"),
    )

    row = _verification_row(isolated_data_root.state_db, plan_id)
    assert row["verification_status"] == "running"
    assert row["verification_stop_reason"] is None


# ---------------------------------------------------------------------------
# (c) The read side: a row that is already stale on disk
# ---------------------------------------------------------------------------


def _seed_stale_plan(root, plan_id: str, *, phase: str = "failed") -> None:
    """A plan whose phase ended while its verification row stayed live."""
    plan_dir = _seed_plan_tree(root, plan_id)
    conn = root.connect()
    try:
        insert_plan_routing_row(
            conn,
            plan_id,
            current_phase=phase,
            version=3,
            executor_epoch=1,
            updated_at=ENDED_AT,
        )
    finally:
        conn.close()
    _seed_execution_row(root, plan_id, started_at=STARTED_AT)
    _seed_running_verification(root, plan_id)


def test_the_status_endpoint_reports_the_terminal_verdict(
    isolated_data_root, client
) -> None:
    """``GET /api/plan/{id}/status`` does not say 「验证中」 about a dead plan."""
    plan_id = "20261227-stale-verification-status"
    _seed_stale_plan(isolated_data_root, plan_id)

    response = client.get(f"/api/plan/{plan_id}/status")

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["verification_status"] == "failed"
    assert payload["verification_stop_reason"] == "plan_failed"


def test_the_progress_endpoint_reports_the_terminal_verdict(
    isolated_data_root, client
) -> None:
    """``GET /api/verification/{id}/progress`` agrees with the status one."""
    plan_id = "20261227-stale-verification-progress"
    _seed_stale_plan(isolated_data_root, plan_id)
    # The progress endpoint answers 404 until the executor has written
    # the round's progress state; the seed gives it one.
    conn = isolated_data_root.connect()
    try:
        VerificationRepository(conn).update_progress_state(
            plan_id, None, [], [], []
        )
    finally:
        conn.close()

    response = client.get(f"/api/verification/{plan_id}/progress")

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["verification_status"] == "failed"
    assert payload["stop_reason"] == "plan_failed"


def test_the_summary_agrees_with_the_status_endpoint(
    isolated_data_root, client
) -> None:
    """The summary's ``state.verification`` block says the same thing."""
    plan_id = "20261227-stale-verification-summary"
    _seed_stale_plan(isolated_data_root, plan_id)

    response = client.get(f"/api/plan/{plan_id}/summary")

    assert response.status_code == 200, response.text
    payload = response.json()
    block = (payload.get("state") or {}).get("verification") or {}
    assert block.get("status") == "failed"
    assert block.get("stop_reason") == "plan_failed"


def test_a_live_plan_still_reports_its_running_round(
    isolated_data_root, client
) -> None:
    """A plan that is still in play keeps saying 「验证中」."""
    plan_id = "20261227-live-verification"
    _seed_stale_plan(isolated_data_root, plan_id, phase="verification_running")

    response = client.get(f"/api/plan/{plan_id}/status")

    assert response.status_code == 200, response.text
    assert response.json()["verification_status"] == "running"


# ---------------------------------------------------------------------------
# (d) The clock of a plan that has ended
# ---------------------------------------------------------------------------


def test_the_clock_of_a_terminal_plan_is_frozen(
    isolated_data_root, client
) -> None:
    """A dead plan reports the duration it took, not the time since."""
    plan_id = "20261227-frozen-clock"
    _seed_stale_plan(isolated_data_root, plan_id)

    response = client.get(f"/api/plan/{plan_id}/status")

    assert response.status_code == 200, response.text
    runtime = response.json()["progress_view"]["runtime"]
    assert runtime["elapsed_sec"] == ELAPSED_SECONDS


def test_the_clock_does_not_move_when_the_plan_is_polled_again(
    isolated_data_root, client
) -> None:
    """Two reads, one answer: the number does not grow under the operator."""
    plan_id = "20261227-frozen-clock-twice"
    _seed_stale_plan(isolated_data_root, plan_id)

    first = client.get(f"/api/plan/{plan_id}/status").json()
    second = client.get(f"/api/plan/{plan_id}/status").json()

    assert (
        first["progress_view"]["runtime"]["elapsed_sec"]
        == second["progress_view"]["runtime"]["elapsed_sec"]
        == ELAPSED_SECONDS
    )


def test_the_clock_of_a_live_plan_still_counts(
    isolated_data_root, client
) -> None:
    """A plan that is still in play keeps its clock running."""
    plan_id = "20261227-live-clock"
    _seed_stale_plan(isolated_data_root, plan_id, phase="executing")

    response = client.get(f"/api/plan/{plan_id}/status")

    assert response.status_code == 200, response.text
    runtime = response.json()["progress_view"]["runtime"]
    # The clock is measured against now, so it is at least the duration
    # between the start and the moment of the read.
    assert runtime["elapsed_sec"] >= ELAPSED_SECONDS


def test_a_terminal_plan_without_a_readable_end_keeps_counting() -> None:
    """A clock that cannot know when the plan ended keeps the old behaviour."""
    from plan_status import build_progress_view

    view = build_progress_view(
        {"phase": "failed"},
        {"started_at": STARTED_AT},
        now=1_800_000_000.0,
    )
    # No ``terminal_at``: the clock has nothing to freeze against, and a
    # wrong frozen duration is a claim nobody made.
    assert view.runtime.elapsed_sec is not None
    assert view.runtime.elapsed_sec > ELAPSED_SECONDS


def test_a_terminal_plan_with_a_readable_end_is_frozen() -> None:
    """The same view, with the end: the clock stops."""
    from plan_status import build_progress_view

    view = build_progress_view(
        {"phase": "failed", "terminal_at": ENDED_AT},
        {"started_at": STARTED_AT},
        now=1_800_000_000.0,
    )
    assert view.runtime.elapsed_sec == ELAPSED_SECONDS


def test_the_end_stamp_is_published_by_the_plan_view_only() -> None:
    """The end stamp rides in the plan view, and in no other view.

    The clock needs the moment the plan ended, and the plan's status
    endpoint publishes it.  The **envelope** is a different thing: it is
    in every answer, and two of those answers — the verification status
    endpoint and the execution status endpoint — publish a **closed**
    key set.  An end stamp in the envelope grows those two answers, and
    growing a published shape breaks a reader that pinned it.

    So the stamp is a plan-view fact.  This case pins the rule, because
    the shape of the two other answers is pinned elsewhere and a reader
    of those files would not know that the stamp was ever meant to be
    there.
    """
    from plan_status import (
        ENVELOPE_FIELDS,
        RENDER_VIEWS,
        PlanStatus,
        render_status,
    )

    assert "terminal_at" not in ENVELOPE_FIELDS, (
        "the end stamp is in the envelope, so it grows every published "
        "answer — two of them publish a closed key set"
    )

    snapshot = PlanStatus(
        plan_id="p1",
        phase="failed",
        phase_source="routing",
        version=3,
        epoch=1,
        generated_at=ENDED_AT,
        terminal_at=ENDED_AT,
    )
    for view in RENDER_VIEWS:
        rendered = render_status(snapshot, view)
        if view == "plan":
            assert rendered.get("terminal_at") == ENDED_AT, view
        else:
            assert "terminal_at" not in rendered, (
                f"the {view} answer publishes the end stamp, and its key "
                f"set is a published contract: {sorted(rendered)}"
            )
