"""Terminal-plan guards: startup recovery, completed settle, and 409 reopen.

Covers the three halves of the 2026-12-24 terminal-state incident:

A. Startup recovery (``verification_loop._recover_verification_states`` and
   ``_requeue_shutdown_interrupted_verification``) reads the plan's phase
   first and FAILS CLOSED: only whitelisted in-flight phases
   (``verification_running`` / ``verification_repairing`` /
   ``verification_rerunning`` / ``queued``) may be requeued or rebuilt into
   memory.  Terminal phases ``completed`` / ``failed`` / ``stopped`` /
   ``archived`` and any non-whitelist / unreadable phase are skipped.
B. When a plan lands on phase ``completed`` while its ``plan_verification``
   row is still non-terminal (running / pending), the row is settled to a
   terminal verdict through the repository (the plan's own credible verdict
   when present, otherwise ``passed``).  Truly running plans (phase
   ``verification_running``) are never stamped over; the write is idempotent.
C. ``POST /api/verification/{plan_id}/start`` and ``reset_rounds`` refuse a
   closed plan (phase ``completed`` / ``archived``) with 409
   ``plan_completed`` by default, and allow it only when the body carries
   ``reopen_completed=true``.  ``failed`` and ``stopped`` keep their old
   behaviour.
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

# ``server`` first: verification_loop imports it and server imports back.
import server as _server_mod  # noqa: E402
import verification_loop as _verification_loop  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from pause_state import PAUSE_CHECKPOINT_FILENAME, write_pause_checkpoint  # noqa: E402
from plan_state import PlanState, TERMINAL_PHASES  # noqa: E402
from shutdown_checkpoint import SHUTDOWN_STOP_REASON  # noqa: E402
from state_machine.db.connection import open as open_db  # noqa: E402
from state_machine.db.schema import migrate  # noqa: E402
from state_machine.repositories.verification_repository import (  # noqa: E402
    VerificationRepository,
)
from tests.fixtures.verification_mode import (  # noqa: E402
    cas_spy,
    make_dev_plan,
    no_worker_thread,
)


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _plans_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    plans = tmp_path / "plans"
    plans.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(_server_mod, "PLANS_DIR", plans)
    return plans


def _phase_dir(plans: Path, plan_id: str, phase: str) -> Path:
    plan_dir = plans / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    PlanState(plan_dir).force_set_phase(phase)
    return plan_dir


def _insert_row(plan_id: str, status: str, *, results=None) -> None:
    conn = open_db(_server_mod._state_db_path())
    try:
        migrate(conn)
        VerificationRepository(conn).insert(
            plan_id,
            status,
            round=1,
            max_rounds=3,
            results=results if results is not None else {},
        )
    finally:
        conn.close()


def _row(plan_id: str):
    conn = open_db(_server_mod._state_db_path())
    try:
        migrate(conn)
        return VerificationRepository(conn).current(plan_id)
    finally:
        conn.close()


def _naive_local(moment: datetime) -> str:
    return moment.astimezone().replace(tzinfo=None).isoformat()


def _stamps(*, fresh: bool) -> tuple[str, str]:
    paused = datetime.now(timezone.utc)
    started = paused - timedelta(minutes=1) if fresh else paused + timedelta(minutes=1)
    return _naive_local(started), paused.isoformat()


def _write_checkpoint(plan_dir: Path, *, paused_at: str) -> None:
    document = dict(
        write_pause_checkpoint(
            plan_dir, kind="verification", reason=SHUTDOWN_STOP_REASON
        )
    )
    document["paused_at"] = paused_at
    (plan_dir / PAUSE_CHECKPOINT_FILENAME).write_text(
        json.dumps(document), encoding="utf-8"
    )


def _runtime(status: str, started_at: str) -> dict:
    return {
        "verification_status": status,
        "verification_round": 3,
        "verification_max_rounds": 5,
        "results": {},
        "started_at": started_at,
        "updated_at": started_at,
        "repair_tasks": [],
    }


@pytest.fixture()
def recover_env(monkeypatch, state_db, tmp_path):
    """Isolated plans tree + registries + runtime loader for recovery tests."""
    plans = _plans_root(tmp_path, monkeypatch)
    legacy: dict = {}
    handles: dict = {}
    monkeypatch.setattr(_server_mod, "_verification_legacy_state", legacy)
    monkeypatch.setattr(_server_mod, "_verification_state", handles)
    table: dict = {}

    def _set_runtime(plan_id: str, runtime):
        table[plan_id] = runtime

    monkeypatch.setattr(
        _server_mod,
        "_load_verification_runtime_state",
        lambda plan_id: table.get(plan_id),
    )
    return plans, legacy, handles, _set_runtime


# ---------------------------------------------------------------------------
# A. Startup recovery guards
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "phase",
    ["completed", "failed", "stopped", "archived"],
)
def test_recovery_skips_terminal_phases(
    phase, tmp_path, monkeypatch, recover_env, caplog
):
    """Terminal phase + running row + fresh checkpoint → NO requeue, NO memory entry."""
    plans, legacy, _handles, set_runtime = recover_env
    plan_id = f"guard-skip-{phase}"
    plan_dir = _phase_dir(plans, plan_id, phase)
    started_at, paused_at = _stamps(fresh=True)
    _write_checkpoint(plan_dir, paused_at=paused_at)
    set_runtime(plan_id, _runtime("running", started_at))

    caplog.set_level(logging.WARNING)
    _server_mod._recover_verification_states(plans)

    assert PlanState(plan_dir).get_current_phase() == phase
    assert plan_id not in legacy, "a terminal plan must not be loaded as recovered"
    assert f"skipped requeue plan={plan_id} phase={phase}" in caplog.text


@pytest.mark.parametrize("phase", ["executing", "post_processing"])
def test_recovery_skips_non_whitelist_non_terminal_requeue(
    phase, tmp_path, monkeypatch, recover_env, caplog
):
    """A non-whitelist phase is not requeued, though it may still be rebuilt."""
    plans, _legacy, _handles, set_runtime = recover_env
    plan_id = f"guard-skip-nonwhitelist-{phase}"
    plan_dir = _phase_dir(plans, plan_id, phase)
    started_at, paused_at = _stamps(fresh=True)
    _write_checkpoint(plan_dir, paused_at=paused_at)
    set_runtime(plan_id, _runtime("running", started_at))

    caplog.set_level(logging.WARNING)
    _server_mod._recover_verification_states(plans)

    assert PlanState(plan_dir).get_current_phase() == phase
    assert f"skipped requeue plan={plan_id} phase={phase}" in caplog.text


def test_recovery_still_requeues_the_normal_verification_running_case(
    tmp_path, monkeypatch, recover_env
):
    """Normal behaviour unchanged: whitelisted phase + fresh checkpoint → queued."""
    plans, legacy, _handles, set_runtime = recover_env
    plan_id = "guard-normal-requeue"
    plan_dir = _phase_dir(plans, plan_id, "verification_running")
    started_at, paused_at = _stamps(fresh=True)
    _write_checkpoint(plan_dir, paused_at=paused_at)
    set_runtime(plan_id, _runtime("running", started_at))

    _server_mod._recover_verification_states(plans)

    assert PlanState(plan_dir).get_current_phase() == "queued"
    assert plan_id in legacy
    assert legacy[plan_id].get("recovered") is True
    assert legacy[plan_id].get("resumed_from_shutdown") is True


def test_recovery_requeues_failed_row_when_phase_is_whitelisted(
    tmp_path, monkeypatch, recover_env
):
    """Phase whitelist is independent of the row's stale ``failed`` status."""
    plans, legacy, _handles, set_runtime = recover_env
    plan_id = "guard-failed-row-requeue"
    plan_dir = _phase_dir(plans, plan_id, "verification_running")
    started_at, paused_at = _stamps(fresh=True)
    _write_checkpoint(plan_dir, paused_at=paused_at)
    _insert_row(plan_id, "failed", results={"status": "failed"})
    set_runtime(plan_id, _runtime("failed", started_at))

    _server_mod._recover_verification_states(plans)

    assert PlanState(plan_dir).get_current_phase() == "queued"
    assert _row(plan_id)["verification_status"] == "pending"


def test_recovery_does_not_load_terminal_phase_running_row_without_checkpoint(
    state_db, tmp_path, monkeypatch, recover_env
):
    """A terminal plan's running row must not become a recovered in-memory round."""
    plans, legacy, _handles, set_runtime = recover_env
    plan_id = "guard-terminal-no-entry"
    plan_dir = _phase_dir(plans, plan_id, "completed")
    started_at, _paused_at = _stamps(fresh=True)
    set_runtime(plan_id, _runtime("running", started_at))

    _server_mod._recover_verification_states(plans)

    assert plan_id not in legacy
    assert PlanState(plan_dir).get_current_phase() == "completed"


def test_recovery_fails_closed_on_unreadable_or_unknown_phase(
    tmp_path, monkeypatch, recover_env, caplog
):
    """Unknown / raising phase reads are not evidence for a requeue."""
    plans, legacy, _handles, set_runtime = recover_env
    plan_ids = []
    for plan_id, raise_read in (("guard-unknown-phase", False),
                                ("guard-raising-phase", True)):
        plan_dir = plans / plan_id
        plan_dir.mkdir(parents=True, exist_ok=True)
        plan_ids.append((plan_dir, plan_id))
        started_at, paused_at = _stamps(fresh=True)
        _write_checkpoint(plan_dir, paused_at=paused_at)
        set_runtime(plan_id, _runtime("running", started_at))

    real_plan_state = _server_mod.PlanState

    class _WeirdPhaseState:
        def __init__(self, plan_dir):
            self._plan_dir = Path(plan_dir)

        def get_current_phase(self):
            if self._plan_dir.name == "guard-raising-phase":
                raise RuntimeError("phase read failed")
            return "phase-that-does-not-exist"

        def force_set_phase(self, phase):
            raise AssertionError("must not write a phase for an unreadable plan")

    monkeypatch.setattr(_server_mod, "PlanState", _WeirdPhaseState)

    caplog.set_level(logging.WARNING)
    _server_mod._recover_verification_states(plans)

    for _plan_dir, plan_id in plan_ids:
        assert plan_id not in legacy
    assert "skipped requeue" in caplog.text
    assert real_plan_state is not None


def test_terminal_phase_set_matches_plan_state():
    """The recovery's terminal vocabulary is the phase module's own set."""
    assert {"completed", "failed", "stopped", "archived"} == set(TERMINAL_PHASES)


# ---------------------------------------------------------------------------
# B. Completed phase settles a non-terminal plan_verification row
# ---------------------------------------------------------------------------


def _settle_setup(tmp_path, monkeypatch, plan_id: str, phase: str,
                  row_status: str, results=None) -> Path:
    plans = _plans_root(tmp_path, monkeypatch)
    plan_dir = _phase_dir(plans, plan_id, phase)
    _insert_row(plan_id, row_status, results=results)
    return plan_dir


def test_give_back_completed_settles_a_running_row(tmp_path, monkeypatch, state_db):
    """Production entry: postprocess give-back to completed settles a running row."""
    plan_id = "guard-settle-giveback"
    _settle_setup(tmp_path, monkeypatch, plan_id, "post_processing", "running")

    moved = _verification_loop._give_back_postprocess_phase(plan_id, "completed")

    assert moved is True
    assert PlanState(_server_mod._plan_dir(plan_id)).get_current_phase() == "completed"
    assert _row(plan_id)["verification_status"] == "passed"


def test_settle_phase_after_loop_keeps_credible_verdict(tmp_path, monkeypatch, state_db):
    """Production entry: a row carrying a credible terminal envelope keeps it."""
    plan_id = "guard-settle-credible"
    results = {"status": "failed", "recorded_by": "_persist_verification_terminal"}
    plan_dir = _settle_setup(tmp_path, monkeypatch, plan_id, "executing", "pending",
                             results=results)

    _verification_loop._settle_phase_after_verification_loop(plan_dir, None)

    assert PlanState(plan_dir).get_current_phase() == "completed"
    assert _row(plan_id)["verification_status"] == "failed"


def test_settle_phase_after_loop_leaves_terminal_row_untouched(
    tmp_path, monkeypatch, state_db
):
    """Production entry: an already-terminal row and its results are untouched."""
    plan_id = "guard-settle-terminal"
    results = {"status": "passed", "recorded_by": "_persist_verification_terminal",
               "keep": "me"}
    plan_dir = _settle_setup(tmp_path, monkeypatch, plan_id, "executing", "passed",
                             results=results)

    _verification_loop._settle_phase_after_verification_loop(plan_dir, None)

    assert PlanState(plan_dir).get_current_phase() == "completed"
    row = _row(plan_id)
    assert row["verification_status"] == "passed"
    assert row.get("results") == results
    assert _verification_loop._settle_verification_row_for_completed_phase(
        plan_id, source="test-idempotence"
    ) is None


def test_settle_never_touches_a_truly_running_verification(tmp_path, monkeypatch, state_db):
    """The phase is the gate: a plan still at verification_running is left alone."""
    plan_id = "guard-settle-running"
    _settle_setup(tmp_path, monkeypatch, plan_id, "verification_running", "running")

    result = _verification_loop._settle_verification_row_for_completed_phase(
        plan_id, source="test-running"
    )

    assert result is None
    assert _row(plan_id)["verification_status"] == "running"


def test_settle_is_idempotent_on_second_call(tmp_path, monkeypatch, state_db):
    """First settle writes one verdict; second call is a no-op."""
    plan_id = "guard-settle-idempotent"
    _settle_setup(tmp_path, monkeypatch, plan_id, "completed", "running")

    first = _verification_loop._settle_verification_row_for_completed_phase(
        plan_id, source="test-first"
    )
    second = _verification_loop._settle_verification_row_for_completed_phase(
        plan_id, source="test-second"
    )

    assert first == "passed"
    assert second is None
    assert _row(plan_id)["verification_status"] == "passed"


def test_terminal_status_mirror_matches_repository():
    """The local terminal-status mirror equals the repository's closed set."""
    from state_machine.repositories import verification_repository as repo_mod

    assert _verification_loop._VERIFICATION_TERMINAL_STATUSES == (
        repo_mod._TERMINAL_VERIFICATION_STATUSES
    )


# ---------------------------------------------------------------------------
# C. Routes: 409 plan_completed guard + reopen_completed opt-in
# ---------------------------------------------------------------------------


@pytest.fixture()
def client():
    return TestClient(_server_mod.app)


@pytest.mark.parametrize("endpoint,body", [
    ("start", None),
    ("reset_rounds", {}),
])
@pytest.mark.parametrize("closed_phase", ["completed", "archived"])
def test_closed_plan_is_refused_with_409_by_default(
    endpoint, body, closed_phase, client, make_dev_plan
):
    plan = make_dev_plan()
    PlanState(plan.plan_dir).force_set_phase(closed_phase)

    if endpoint == "start":
        resp = client.post(f"/api/verification/{plan.plan_id}/start")
    else:
        resp = client.post(f"/api/verification/{plan.plan_id}/reset_rounds", json=body)

    assert resp.status_code == 409, resp.text
    payload = resp.json()
    assert payload.get("error") == "plan_completed", payload
    assert payload.get("current_phase") == closed_phase, payload
    assert "已收尾的计划需显式 reopen" in payload.get("detail", ""), payload
    assert PlanState(plan.plan_dir).get_current_phase() == closed_phase


def test_start_reopen_completed_allows_the_start_and_logs(
    client, make_dev_plan, no_worker_thread, caplog
):
    plan = make_dev_plan()
    PlanState(plan.plan_dir).force_set_phase("completed")
    caplog.set_level(logging.WARNING)

    resp = client.post(
        f"/api/verification/{plan.plan_id}/start",
        json={"reopen_completed": True},
    )

    assert resp.status_code == 200, resp.text
    assert PlanState(plan.plan_dir).get_current_phase() == "verification_running"
    assert "reopen_completed=true" in caplog.text
    assert plan.plan_id in caplog.text


def test_reset_rounds_reopen_completed_and_failed_stopped_still_allowed(
    client, make_dev_plan, caplog
):
    completed = make_dev_plan()
    PlanState(completed.plan_dir).force_set_phase("completed")
    caplog.set_level(logging.WARNING)
    resp = client.post(
        f"/api/verification/{completed.plan_id}/reset_rounds",
        json={"reopen_completed": True},
    )
    assert resp.status_code == 200, resp.text
    assert "reopen_completed=true" in caplog.text

    failed = make_dev_plan()
    PlanState(failed.plan_dir).force_set_phase("failed")
    resp_failed_reset = client.post(
        f"/api/verification/{failed.plan_id}/reset_rounds", json={}
    )
    assert resp_failed_reset.status_code == 200, resp_failed_reset.text

    stopped = make_dev_plan()
    PlanState(stopped.plan_dir).force_set_phase("stopped")
    resp_stopped_reset = client.post(
        f"/api/verification/{stopped.plan_id}/reset_rounds", json={}
    )
    assert resp_stopped_reset.status_code == 200, resp_stopped_reset.text


def test_failed_plan_start_still_allowed(client, make_dev_plan, no_worker_thread):
    plan = make_dev_plan()
    PlanState(plan.plan_dir).force_set_phase("failed")
    resp = client.post(f"/api/verification/{plan.plan_id}/start")
    assert resp.status_code == 200, resp.text
    assert PlanState(plan.plan_dir).get_current_phase() == "verification_running"


def test_missing_body_in_reset_rounds_still_400(client, make_dev_plan):
    plan = make_dev_plan()
    PlanState(plan.plan_dir).force_set_phase("completed")
    resp = client.post(f"/api/verification/{plan.plan_id}/reset_rounds")
    # FastAPI's own missing-body validation (422) or the route's explicit
    # 400 both prove the missing-body contract was not replaced by 409.
    assert resp.status_code in (400, 422), resp.text
