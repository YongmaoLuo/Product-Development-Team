"""The base-drift merge channel must really reach the executor.

2026-12-12, the empty-dispatch incident.  A round was blocked by a
base-drift conflict; the conflict became a merge task; the task was
handed to the repair executor; the executor drained an **empty** queue
and exited successfully; the next round found the same conflict and did
it again — ten times over, while the plan made no progress at all.

The cause was a **visibility** failure, not a logic failure: the
verification worker writes into its own *sandbox copy* of the state
database (see ``routes.verification._worker_sandbox_db``), so the task
row landed in a file that was about to be thrown away.  The executor
reads the authoritative database, so it never saw the task.

This file pins the properties that close that hole:

1. **A task that cannot be written is not a task.**  ``persist`` reads
   the row back, and a row that is not there (or that is already
   terminal) is reported as a failure — so no task id is handed out.
2. **The parent writes the task.**  The parent owns the authoritative
   database, so the parent is the one that writes the merge task; the
   round's own id may name a row the executor cannot read.
3. **An empty repair is counted.**  Three consecutive repairs that the
   executor never picked up stop the plan, with a human asked, instead
   of opening the next round for the fourth time.
4. **The count is counted where it can be read.**  The counter lives in
   the column ``init_round`` does not clear, so a round that starts
   again still finds the streak it left behind.
5. **A parked round is not an empty repair.**  A round that parked for
   quota did not run at all, so it is not counted — and its stop reason
   is not rewritten.
6. **A dispatch is a hand-off.**  The close gate's base-drift dispatch
   hands the loop's outcome over, so the services the merge is about to
   use are not reaped underneath it.
7. **The question asks what the code does.**  The base-drift question
   offers its own answers, and the default is the one the code really
   performs when nobody replies.

Every test here has a **negative control**: the case that must NOT
happen, asserted in the same file, so a check that proves nothing
cannot pass here.

The counting tests run against the **real** storage path: the counter is
read back out of the state database, never out of a monkeypatched
counter function.  A counter that is monkeypatched proves nothing about
the counter.
"""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock

import pytest

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import base_drift  # noqa: E402
import server  # noqa: E402  (first: ``server`` imports ``verification_loop``)
import verification_agent  # noqa: E402
import verification_loop  # noqa: E402
from base_drift import BASE_DRIFT_VP_ID  # noqa: E402
from config_paths import resolve_state_db_path  # noqa: E402
from state_machine.db.connection import open as open_db  # noqa: E402
from state_machine.db.schema import migrate as _migrate  # noqa: E402
from state_machine.repositories.plan_task_repository import (  # noqa: E402
    PlanTaskRepository,
)

PLAN_ID = "p-base-drift-handoff"
TASK_ID = "repair-01"

#: The real ``PlanState``, captured before any test patches it — the
#: double below builds the real one, and a double that built the double
#: would recurse for ever.
_REAL_PLAN_STATE = server.PlanState


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _use_db(tmp_path: Path, monkeypatch) -> Path:
    """Point the ONE resolver the backend uses at a throwaway database."""
    db_path = tmp_path / "state.db"
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(db_path))
    assert resolve_state_db_path() == db_path
    conn = open_db(db_path)
    _migrate(conn)
    conn.close()
    return db_path


def _task(task_id: str = TASK_ID) -> Dict[str, Any]:
    return {
        "id": task_id,
        "task_group": "repair",
        "failed_vp_id": BASE_DRIFT_VP_ID,
        "round": 1,
        "priority": "P0",
        "files_to_modify": ["app.py"],
        "title": "merge origin/main: 1 conflicting file",
        "description": "plan=%s\nmerge the base" % PLAN_ID,
        "test_command": "git merge-base --is-ancestor origin/main HEAD",
    }


def _conflict_report() -> Dict[str, Any]:
    """The conflict evidence a blocked round carries — the real shape."""
    return {
        "status": "conflicts",
        "base_ref": "origin/main",
        "base_sha": "0" * 40,
        "behind": 1,
        "conflict_files": [{"path": "app.py", "conflict_blocks": 1}],
    }


def _seed_row(db_path: Path, plan_id: str, task_id: str, status: str) -> None:
    conn = open_db(db_path)
    try:
        _migrate(conn)
        PlanTaskRepository(conn).add_task(plan_id, _task(task_id))
        if status != "pending":
            PlanTaskRepository(conn).update_task(
                plan_id, task_id, {"status": status},
            )
    finally:
        conn.close()


def _row_status(db_path: Path, plan_id: str, task_id: str) -> str:
    conn = open_db(db_path)
    try:
        rows = PlanTaskRepository(conn).load_all(plan_id)
        return str((rows.get(task_id) or {}).get("status") or "")
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 1. A task that cannot be written is not a task
# ---------------------------------------------------------------------------


def test_a_write_that_lands_is_a_task(tmp_path, monkeypatch):
    """The positive case: the row is written, so it IS a task.

    Without this one, "persist always says no" would satisfy every
    other test in this file.
    """
    db_path = _use_db(tmp_path, monkeypatch)

    assert verification_agent.persist_conflict_repair_task(
        PLAN_ID, _task(), db_path=db_path
    ) is True
    assert _row_status(db_path, PLAN_ID, TASK_ID) == "pending"


def test_a_write_that_lands_in_nothing_is_not_a_task(tmp_path, monkeypatch):
    """The negative control: a write that cannot be read back is not a task.

    The executor reads the row.  A row it cannot find is not a task it
    can run, and an id handed back for it sends the executor after an
    empty queue — the shape the incident had.
    """
    db_path = _use_db(tmp_path, monkeypatch)

    def fake_add_task(self, plan_id, task_dict, expected_version=0):
        return 0

    monkeypatch.setattr(PlanTaskRepository, "add_task", fake_add_task)

    assert verification_agent.persist_conflict_repair_task(
        PLAN_ID, _task(), db_path=db_path
    ) is False


def test_a_task_that_is_already_finished_is_not_a_task(tmp_path, monkeypatch):
    """A finished row is not a task the executor will pick up.

    ``plan_tasks`` is keyed on ``(plan_id, task_id)`` and the upsert
    keeps the row's runtime state, so writing over a finished id
    produces a row that is born finished.  The executor skips such a
    task as ``superseded`` — so handing its id back is an empty
    dispatch.
    """
    db_path = _use_db(tmp_path, monkeypatch)
    _seed_row(db_path, PLAN_ID, TASK_ID, "completed")

    assert verification_agent.persist_conflict_repair_task(
        PLAN_ID, _task(), db_path=db_path
    ) is False


def test_a_failed_persist_hands_back_no_task_id(tmp_path, monkeypatch):
    """The writer that fails must not produce a task id.

    2026-12-12: the writer logged "was not stored" and then returned
    the id anyway.  The caller only asks "is there a task id in the
    report?", so a failed write looked exactly like a successful one.
    """
    db_path = _use_db(tmp_path, monkeypatch)
    monkeypatch.setattr(
        verification_agent, "persist_conflict_repair_task",
        lambda *a, **k: False,
    )

    orchestrator = SimpleNamespace(
        plan_dir=Path(tmp_path) / PLAN_ID,
        project_dir=None,
        _current_round=1,
        # The agent reads the task's id through this staticmethod; a
        # stand-in without it would raise before it ever reaches the
        # write — which is exactly the trap the close gate fell into.
        _base_drift_field=staticmethod(
            verification_agent.Orchestrator._base_drift_field
        ),
    )
    orchestrator.plan_dir.mkdir(parents=True, exist_ok=True)

    task_id = verification_agent.Orchestrator._persist_base_drift_repair_task(
        orchestrator, _conflict_report(),
    )

    assert task_id is None, (
        "a task id was handed back for a write that did not happen — the "
        "loop would dispatch an executor with nothing to run"
    )


def test_a_successful_persist_hands_back_the_task_id(tmp_path, monkeypatch):
    """The positive control for the case above."""
    db_path = _use_db(tmp_path, monkeypatch)

    orchestrator = SimpleNamespace(
        plan_dir=Path(tmp_path) / PLAN_ID,
        project_dir=None,
        _current_round=1,
        # The agent reads the task's id through this staticmethod; a
        # stand-in without it would raise before it ever reaches the
        # write — which is exactly the trap the close gate fell into.
        _base_drift_field=staticmethod(
            verification_agent.Orchestrator._base_drift_field
        ),
    )
    orchestrator.plan_dir.mkdir(parents=True, exist_ok=True)

    task_id = verification_agent.Orchestrator._persist_base_drift_repair_task(
        orchestrator, _conflict_report(),
    )

    assert task_id == TASK_ID, task_id
    assert _row_status(db_path, PLAN_ID, TASK_ID) == "pending"


# ---------------------------------------------------------------------------
# 2. The parent writes the task — into the database the executor reads
# ---------------------------------------------------------------------------


def test_the_parent_writes_the_merge_task(tmp_path, monkeypatch):
    """The parent is the one that writes the task.

    The verification worker writes into a sandbox copy of the state
    database; the parent owns the authoritative one.  So the parent
    writes the task the executor is going to run.
    """
    db_path = _use_db(tmp_path, monkeypatch)
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True)

    task_id = verification_loop._ensure_base_drift_repair_task(
        PLAN_ID, plan_dir, None, 1, _conflict_report(),
    )

    assert task_id == TASK_ID, task_id
    assert _row_status(db_path, PLAN_ID, TASK_ID) == "pending", (
        "the merge task must be in the database the executor reads"
    )


def test_the_parent_writes_no_task_when_the_conflict_names_no_file(
    tmp_path, monkeypatch,
):
    """No conflict files means no task — and no dispatch.

    The negative control for the case above: a task without a change
    scope sends the executor off to "fix" files that were never in
    conflict.
    """
    db_path = _use_db(tmp_path, monkeypatch)
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True)

    task_id = verification_loop._ensure_base_drift_repair_task(
        PLAN_ID, plan_dir, None, 1,
        {"status": "conflicts", "base_ref": "origin/main"},
    )

    assert task_id == "", task_id
    conn = open_db(db_path)
    try:
        rows = PlanTaskRepository(conn).load_all(PLAN_ID)
    finally:
        conn.close()
    assert rows == {}, rows


def test_the_parent_writes_no_task_when_the_write_fails(tmp_path, monkeypatch):
    """A write that fails leaves the plan without a task — and says so.

    The parent must not hand out an id it could not back up.
    """
    _use_db(tmp_path, monkeypatch)
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True)

    def boom(*args, **kwargs):
        raise RuntimeError("the database went away")

    monkeypatch.setattr(
        verification_agent, "persist_conflict_repair_task", boom,
    )

    task_id = verification_loop._ensure_base_drift_repair_task(
        PLAN_ID, plan_dir, None, 1, _conflict_report(),
    )

    assert task_id == "", task_id


# ---------------------------------------------------------------------------
# 3. The zero-progress guard — through the REAL storage path
# ---------------------------------------------------------------------------
#
# The counter is read back out of the state database, never out of a
# monkeypatched counter function: a counter that is faked proves
# nothing about the counter, and the bug this file exists for was
# exactly a counter that could not be read.


def _seed_verification_row(
    db_path: Path,
    plan_id: str = PLAN_ID,
    *,
    status: str = "running",
    stop_reason: Any = None,
    round_n: int = 1,
) -> None:
    """The plan's own verification row — the one the counter lives in."""
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    conn = open_db(db_path)
    try:
        _migrate(conn)
        VerificationRepository(conn).insert(
            plan_id,
            verification_status=status,
            round=round_n,
            max_rounds=3,
            verification_stop_reason=stop_reason,
            results=None,
            verdicts=[],
            started_at="2026-12-12T00:00:00Z",
        )
    finally:
        conn.close()


def _verification_row(db_path: Path, plan_id: str = PLAN_ID) -> Dict[str, Any]:
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    conn = open_db(db_path)
    try:
        return dict(VerificationRepository(conn).current(plan_id) or {})
    finally:
        conn.close()


def _stored_count(db_path: Path, plan_id: str = PLAN_ID) -> int:
    """The counter as the DATABASE holds it — the number the guard reads."""
    state = _verification_row(db_path, plan_id).get("executor_state") or {}
    assert isinstance(state, dict), state
    return int(state.get("base_drift_empty_repairs") or 0)


def _guard(plan_id: str = PLAN_ID, task_id: str = TASK_ID):
    """A guard over a real merge task, with no faked counter anywhere."""
    stopped: List[bool] = []
    re_entered: List[int] = []
    guard = verification_loop._base_drift_zero_progress_guard(
        plan_id, task_id,
        lambda returncode: re_entered.append(returncode),
        stop=lambda: stopped.append(True),
    )
    return guard, stopped, re_entered


def test_a_repair_that_ran_re_enters_the_next_round(tmp_path, monkeypatch):
    """The positive case: the executor touched the task, so the chain goes on."""
    db_path = _use_db(tmp_path, monkeypatch)
    _seed_verification_row(db_path)
    _seed_row(db_path, PLAN_ID, TASK_ID, "failed")

    guard, stopped, re_entered = _guard()

    guard(0)

    assert re_entered == [0], re_entered
    assert stopped == [], stopped
    assert _stored_count(db_path) == 0


def test_an_empty_repair_is_counted_and_the_round_still_goes_on(
    tmp_path, monkeypatch,
):
    """One empty repair is not a verdict — it is counted, and the chain goes on."""
    db_path = _use_db(tmp_path, monkeypatch)
    _seed_verification_row(db_path)
    _seed_row(db_path, PLAN_ID, TASK_ID, "pending")

    guard, stopped, re_entered = _guard()

    guard(0)

    assert _stored_count(db_path) == 1, "the empty repair was not counted"
    assert re_entered == [0], re_entered
    assert stopped == [], stopped


def test_three_empty_repairs_stop_the_plan(tmp_path, monkeypatch):
    """The third empty repair in a row stops the plan instead of looping.

    This is the guard the incident needed: every individual round looked
    like a success, and nothing counted the rounds that achieved
    nothing.

    The count is read back out of the database after every step — a
    guard that counted into a column nobody reads would look exactly
    like this one and stop nothing.
    """
    db_path = _use_db(tmp_path, monkeypatch)
    _seed_verification_row(db_path)
    _seed_row(db_path, PLAN_ID, TASK_ID, "pending")

    guard, stopped, re_entered = _guard()

    for attempt in (1, 2):
        guard(0)
        assert _stored_count(db_path) == attempt, (
            f"attempt {attempt} was not counted; the streak in the database "
            f"is {_stored_count(db_path)}"
        )
        assert stopped == [], stopped
        assert re_entered == [0] * attempt, re_entered

    guard(0)

    assert _stored_count(db_path) == 3
    assert stopped == [True], stopped
    assert re_entered == [0, 0], (
        "the chain must NOT re-enter verification after the guard "
        "stopped the plan — that is the loop"
    )


def test_a_repair_that_ran_resets_the_count(tmp_path, monkeypatch):
    """The count is of CONSECUTIVE empty repairs, not of all of them."""
    db_path = _use_db(tmp_path, monkeypatch)
    _seed_verification_row(db_path)
    _seed_row(db_path, PLAN_ID, TASK_ID, "pending")

    guard, stopped, re_entered = _guard()
    guard(0)
    guard(0)
    assert _stored_count(db_path) == 2

    _seed_row(db_path, PLAN_ID, TASK_ID, "completed")
    guard(0)

    assert _stored_count(db_path) == 0
    assert stopped == [], stopped
    assert re_entered == [0, 0, 0], re_entered


def test_the_count_survives_the_next_round(tmp_path, monkeypatch):
    """A round that starts again still finds the streak it left behind.

    This is the negative control for the whole counter.  The counter used
    to live in the blocked-round envelope, and ``init_round`` clears
    that envelope on every round — so every round read the count back as
    zero, the bound was never reached, and the guard never stopped
    anything.

    The counter lives in the column ``init_round`` does not clear, so
    this holds.
    """
    db_path = _use_db(tmp_path, monkeypatch)
    _seed_verification_row(db_path)
    _seed_row(db_path, PLAN_ID, TASK_ID, "pending")

    guard, _stopped, _re_entered = _guard()
    guard(0)
    assert _stored_count(db_path) == 1

    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    conn = open_db(db_path)
    try:
        VerificationRepository(conn).init_round(PLAN_ID, 2, 3)
    finally:
        conn.close()

    assert _stored_count(db_path) == 1, (
        "the streak was wiped by the next round — the guard would never "
        "reach its bound"
    )


def test_a_parked_round_is_not_an_empty_repair(tmp_path, monkeypatch):
    """A round parked for quota did not run — so it is not counted.

    The repair executor parks the plan when every provider ran out of
    quota, and the round's own row says so (``waiting_for_quota``).  The
    guard used to count that round as an empty repair AND rewrite the
    park reason into ``base_drift_conflicts`` — so the operator read
    "the base is in conflict" on a plan that was waiting for quota, and
    three quota waits stopped the plan for the wrong reason.
    """
    db_path = _use_db(tmp_path, monkeypatch)
    _seed_verification_row(
        db_path, status="waiting_for_quota", stop_reason="waiting_for_quota",
    )
    _seed_row(db_path, PLAN_ID, TASK_ID, "pending")

    guard, stopped, re_entered = _guard()

    guard(0)

    row = _verification_row(db_path)
    assert _stored_count(db_path) == 0, (
        "a parked round was counted as an empty repair"
    )
    assert row.get("verification_stop_reason") == "waiting_for_quota", (
        "the park reason was rewritten by a repair that never ran"
    )
    assert row.get("verification_status") == "waiting_for_quota", row
    assert stopped == [], stopped
    assert re_entered == [0], (
        "the chain must continue — the round parked, it did not fail"
    )


def test_a_finished_round_is_not_counted(tmp_path, monkeypatch):
    """A round that already reached a verdict is not counted either."""
    db_path = _use_db(tmp_path, monkeypatch)
    _seed_verification_row(db_path, status="loop_stopped")
    _seed_row(db_path, PLAN_ID, TASK_ID, "pending")

    guard, stopped, re_entered = _guard()

    guard(0)

    assert _stored_count(db_path) == 0
    assert stopped == [], stopped
    assert re_entered == [0], re_entered


def test_the_guard_counts_a_task_the_executor_cannot_see(tmp_path, monkeypatch):
    """A task row that is gone counts as an empty repair.

    The row the executor could not find is exactly the shape the
    incident had: the executor found an empty queue, and the task the
    loop handed it was nowhere.
    """
    db_path = _use_db(tmp_path, monkeypatch)

    assert verification_loop._base_drift_merge_progressed(
        PLAN_ID, TASK_ID
    ) is False, (
        "a task that is not in the database is not a task the executor "
        "picked up"
    )

    _seed_row(db_path, PLAN_ID, TASK_ID, "pending")
    assert verification_loop._base_drift_merge_progressed(
        PLAN_ID, TASK_ID
    ) is False, "a task that is still pending was never picked up"

    _seed_row(db_path, PLAN_ID, TASK_ID, "in_progress")
    assert verification_loop._base_drift_merge_progressed(
        PLAN_ID, TASK_ID
    ) is True, "a task that was in progress WAS picked up"


def test_a_revoked_task_is_not_progress(tmp_path, monkeypatch):
    """A voided or superseded row was never picked up — and never will be.

    The executor does not schedule those two: their premise was revoked
    (``voided``) or they were replaced (``superseded``).  Counting them
    as progress cleared the streak on a merge that never ran.
    """
    db_path = _use_db(tmp_path, monkeypatch)

    for status in ("voided", "superseded"):
        _seed_row(db_path, PLAN_ID, TASK_ID, status)
        assert verification_loop._base_drift_merge_progressed(
            PLAN_ID, TASK_ID
        ) is False, (
            f"a {status} task was counted as progress — the executor will "
            f"never run it, so the merge did not happen"
        )


def test_a_revoked_task_does_not_clear_the_streak(tmp_path, monkeypatch):
    """A revoked row does not reset the count — it is still an empty repair."""
    db_path = _use_db(tmp_path, monkeypatch)
    _seed_verification_row(db_path)
    _seed_row(db_path, PLAN_ID, TASK_ID, "pending")

    guard, stopped, re_entered = _guard()
    guard(0)
    assert _stored_count(db_path) == 1

    _seed_row(db_path, PLAN_ID, TASK_ID, "voided")
    guard(0)

    assert _stored_count(db_path) == 2, (
        "a revoked row cleared the streak — the guard would loop forever"
    )
    assert stopped == [], stopped
    assert re_entered == [0, 0], re_entered


# ---------------------------------------------------------------------------
# 4. The close gate's dispatch is a hand-off (2026-12-12)
# ---------------------------------------------------------------------------
#
# The close gate runs AFTER a round passed and BEFORE the finishing stage:
# the branch is checked against its base one last time, and a conflict
# there becomes a merge task that the repair executor runs.
#
# That dispatch is a hand-off — the merge is still going to run when the
# loop returns — and the loop has to be told.  It was not: the outcome
# stayed "terminal", so the outer finally reaped the services the merge
# was about to use and the plan's phase was stamped ``completed`` while
# the merge executor was still running.


def _conflicts_report() -> SimpleNamespace:
    """A base-drift report as the close gate reads it.

    The gate reads ``report.status`` and the task builder reads the
    conflict's own fields, so the stand-in carries both.
    """
    payload = _conflict_report()
    return SimpleNamespace(
        status="conflicts",
        conflict_files=list(payload["conflict_files"]),
        base_ref=payload["base_ref"],
        base_sha=payload["base_sha"],
        behind=payload["behind"],
        to_dict=lambda: dict(payload),
    )


def _spawn_spy(monkeypatch, tmp_path) -> MagicMock:
    """A spawn that never spawns — the executor is not what is under test."""
    proc = MagicMock()
    proc.pid = 4343
    proc.returncode = 0
    proc.wait = MagicMock(return_value=0)
    proc.poll = MagicMock(return_value=None)
    spawn = MagicMock(name="_spawn_executor_subprocess")
    spawn.side_effect = lambda **kwargs: (proc, tmp_path / "log")
    monkeypatch.setattr(server, "_spawn_executor_subprocess", spawn)
    return spawn


@pytest.fixture(autouse=True)
def _clean_execution_state():
    """Keep the process-global execution state from leaking across tests."""
    with server._execution_state_lock:
        server._execution_state.clear()
    yield
    with server._execution_state_lock:
        server._execution_state.clear()


def test_the_close_gate_hands_the_outcome_over(tmp_path, monkeypatch):
    """A merge dispatched by the close gate is a hand-off, not an ending.

    Without the outcome the loop ends as terminal: the services the
    merge is about to use are reaped underneath it, and the plan's phase
    is stamped ``completed`` while the merge executor is still running.
    """
    db_path = _use_db(tmp_path, monkeypatch)
    _seed_verification_row(db_path)

    plans_root = tmp_path / "plans"
    plan_dir = plans_root / PLAN_ID
    plan_dir.mkdir(parents=True)
    (plan_dir / "tasks.json").write_text("[]", encoding="utf-8")
    monkeypatch.setattr(server, "PLANS_DIR", plans_root)

    project_dir = tmp_path / "worktree"
    project_dir.mkdir()

    monkeypatch.setattr(
        base_drift, "check_and_merge_base",
        lambda *args, **kwargs: _conflicts_report(),
    )
    _spawn_spy(monkeypatch, tmp_path)
    # The callback re-enters verification for real; what is under test here
    # is the hand-off, not the next round.
    monkeypatch.setattr(
        verification_loop, "_make_repair_on_complete",
        lambda *args, **kwargs: (lambda returncode: None),
    )

    outcome = verification_loop._VerificationLoopOutcome()

    blocked = verification_loop._close_base_alignment_gate(
        PLAN_ID, plan_dir, project_dir, 1,
        tool=None, round_token=None, outcome=outcome,
    )

    assert blocked is True, "the close gate must block the round"
    assert outcome.handed_off is True, (
        "the close gate dispatched a merge executor and did not tell the "
        "loop about it — the loop ends as terminal, the services the merge "
        "needs are reaped, and the phase is stamped completed"
    )
    assert outcome.terminal is False


def test_the_close_gate_dispatch_really_happened(tmp_path, monkeypatch):
    """The positive control for the case above: the merge was dispatched."""
    db_path = _use_db(tmp_path, monkeypatch)
    _seed_verification_row(db_path)

    plans_root = tmp_path / "plans"
    plan_dir = plans_root / PLAN_ID
    plan_dir.mkdir(parents=True)
    (plan_dir / "tasks.json").write_text("[]", encoding="utf-8")
    monkeypatch.setattr(server, "PLANS_DIR", plans_root)

    project_dir = tmp_path / "worktree"
    project_dir.mkdir()

    monkeypatch.setattr(
        base_drift, "check_and_merge_base",
        lambda *args, **kwargs: _conflicts_report(),
    )
    spawn = _spawn_spy(monkeypatch, tmp_path)
    monkeypatch.setattr(
        verification_loop, "_make_repair_on_complete",
        lambda *args, **kwargs: (lambda returncode: None),
    )

    verification_loop._close_base_alignment_gate(
        PLAN_ID, plan_dir, project_dir, 1,
        tool=None, round_token=None,
        outcome=verification_loop._VerificationLoopOutcome(),
    )

    assert spawn.call_count == 1, (
        "the close gate did not dispatch the merge executor at all"
    )
    assert _row_status(db_path, PLAN_ID, "repair-01") == "pending", (
        "the merge task was not written into the database the executor reads"
    )


def test_every_base_drift_branch_that_can_hands_over_does(
    tmp_path, monkeypatch,
):
    """The AST gate: a base-drift dispatch in a scope with an outcome has
    to hand it over.

    The scope is what makes the rule checkable: the repair callback's own
    copy of the hand-off has no loop outcome in scope (that round has
    already returned), so the rule is "if the enclosing function HAS an
    outcome, the dispatch must pass it".
    """
    source = (_BACKEND_DIR / "verification_loop.py").read_text(encoding="utf-8")
    tree = ast.parse(source)

    offenders: List[str] = []
    checked = 0
    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        test = node.test
        if not (
            isinstance(test, ast.Compare)
            and len(test.comparators) == 1
            and isinstance(test.comparators[0], ast.Constant)
            and test.comparators[0].value == "repair"
            and isinstance(test.left, ast.Call)
            and isinstance(test.left.func, ast.Name)
            and test.left.func.id == "_base_drift_round_action"
        ):
            continue
        scope = _enclosing_function(tree, node)
        if scope is None or "outcome" not in _parameter_names(scope):
            continue
        checked += 1
        for call in ast.walk(node):
            if not (
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and call.func.attr == "_run_repair_execution_async"
            ):
                continue
            if not any(
                keyword.arg == "outcome" for keyword in call.keywords
            ):
                offenders.append(f"line {call.lineno}")

    assert checked >= 1, (
        "no base-drift branch with an outcome in scope was found — the "
        "gate would pass on a tree that has none"
    )
    assert offenders == [], (
        "a base-drift dispatch did not hand the loop's outcome over: "
        + ", ".join(offenders)
    )


def _enclosing_function(tree, node):
    """The function a node lives in (the innermost one).

    The innermost one is the one with the **latest** definition: a
    nested function is defined after the function that contains it.
    """
    found = []
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            if child is node and isinstance(
                parent, (ast.FunctionDef, ast.AsyncFunctionDef),
            ):
                found.append(parent)
    if not found:
        return None
    return max(found, key=lambda function: function.lineno)


def _parameter_names(function) -> set:
    """The names a function's parameters bind."""
    args = function.args
    names = {arg.arg for arg in args.posonlyargs}
    names |= {arg.arg for arg in args.args}
    names |= {arg.arg for arg in args.kwonlyargs}
    if args.vararg is not None:
        names.add(args.vararg.arg)
    if args.kwarg is not None:
        names.add(args.kwarg.arg)
    return names


# ---------------------------------------------------------------------------
# 5. The write-back check speaks the executor's vocabulary (2026-12-12)
# ---------------------------------------------------------------------------


def test_a_failed_row_is_not_a_task_the_executor_can_run(tmp_path, monkeypatch):
    """A row the executor will never run again is not a task.

    ``add_task`` upserts: writing over an existing id keeps that row's
    runtime state.  So a write onto a ``failed`` row produces a row that
    is born finished — and the executor never runs it.  Handing its id
    back is an empty dispatch.

    The check used to know only ``completed`` / ``skipped`` / ``voided``,
    so a ``failed`` row was read as runnable.
    """
    db_path = _use_db(tmp_path, monkeypatch)
    _seed_row(db_path, PLAN_ID, TASK_ID, "failed")

    assert verification_agent.persist_conflict_repair_task(
        PLAN_ID, _task(), db_path=db_path
    ) is False


def test_a_superseded_row_is_not_a_task_the_executor_can_run(
    tmp_path, monkeypatch,
):
    """Same for a superseded row — the executor never schedules those."""
    db_path = _use_db(tmp_path, monkeypatch)
    _seed_row(db_path, PLAN_ID, TASK_ID, "superseded")

    assert verification_agent.persist_conflict_repair_task(
        PLAN_ID, _task(), db_path=db_path
    ) is False


def test_the_write_back_check_reads_the_executors_own_set():
    """One truth, two readers.

    The write-back check and the dispatcher must agree on what "the
    executor will never run this row again" means — otherwise the
    channel hands out ids the executor will not pick up.
    """
    from agent import _TERMINAL_TASK_STATUSES
    from task_status import EXECUTOR_TERMINAL_TASK_STATUSES

    assert _TERMINAL_TASK_STATUSES == EXECUTOR_TERMINAL_TASK_STATUSES
    assert EXECUTOR_TERMINAL_TASK_STATUSES == frozenset({
        "completed", "failed", "skipped", "superseded", "voided",
    })


# ---------------------------------------------------------------------------
# 6. One ``get_task`` (2026-12-12)
# ---------------------------------------------------------------------------


def test_the_repository_has_one_get_task():
    """A class body keeps the LAST definition — so a second one silently
    replaces the first, and every caller switches to the other shape.

    The two definitions returned different shapes (the second one added
    an ``id`` key), and the callers that had been written against the
    first one were moved onto the second without anybody noticing.
    """
    path = (
        _BACKEND_DIR / "state_machine" / "repositories"
        / "plan_task_repository.py"
    )
    tree = ast.parse(path.read_text(encoding="utf-8"))

    classes = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef)
        and node.name == "PlanTaskRepository"
    ]
    assert len(classes) == 1, classes
    definitions = [
        node for node in classes[0].body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == "get_task"
    ]
    assert len(definitions) == 1, (
        f"PlanTaskRepository defines get_task {len(definitions)} times — the "
        f"last one wins and the others are dead code"
    )


def test_get_task_keeps_its_original_shape(tmp_path, monkeypatch):
    """The shape every existing caller was written against."""
    db_path = _use_db(tmp_path, monkeypatch)
    _seed_row(db_path, PLAN_ID, TASK_ID, "pending")

    conn = open_db(db_path)
    try:
        entry = PlanTaskRepository(conn).get_task(PLAN_ID, TASK_ID)
    finally:
        conn.close()

    assert entry is not None
    assert entry["status"] == "pending"
    assert "id" not in entry, (
        "get_task grew an 'id' key — the callers that were written "
        "against the original shape are reading a different answer"
    )


# ---------------------------------------------------------------------------
# 7. The question asks what the code does (2026-12-12)
# ---------------------------------------------------------------------------


def test_the_base_drift_question_offers_its_own_answers(tmp_path, monkeypatch):
    """The base-drift question is not the unusable-repair question.

    It used to offer the unusable-repair answers with
    ``retry_generation`` as the default — while the code had already
    stopped the plan, so nothing was ever retried.  An expired ``auto``
    question recorded that lie as the answer.
    """
    from verification.orchestrator import (
        BASE_DRIFT_NEVER_PROGRESSED_DEFAULT_OPTION,
        BASE_DRIFT_NEVER_PROGRESSED_OPTIONS,
        REPAIR_UNUSABLE_DEFAULT_OPTION,
    )

    options = list(BASE_DRIFT_NEVER_PROGRESSED_OPTIONS)
    assert options, "the question must offer something"
    assert BASE_DRIFT_NEVER_PROGRESSED_DEFAULT_OPTION in options
    assert BASE_DRIFT_NEVER_PROGRESSED_DEFAULT_OPTION != (
        REPAIR_UNUSABLE_DEFAULT_OPTION
    ), (
        "the default still says 'retry the generation' — the chain has "
        "already stopped, so that is not what the code does"
    )
    assert "retry_generation" not in options, (
        "the base-drift question still offers 'retry the generation' — "
        "nothing is retried on this branch"
    )


def test_the_base_drift_question_is_built_with_those_answers(
    tmp_path, monkeypatch,
):
    """The question that is actually asked carries those answers."""
    from verification.orchestrator import (
        BASE_DRIFT_NEVER_PROGRESSED_DEFAULT_OPTION,
        BASE_DRIFT_NEVER_PROGRESSED_OPTIONS,
    )

    captured: Dict[str, Any] = {}

    class _Decision:
        decision_id = "dec-1"

    def fake_create_decision(request, plan_dir, **kwargs):
        captured["request"] = request
        return _Decision()

    import hitl.service as hitl_service

    monkeypatch.setattr(hitl_service, "create_decision", fake_create_decision)

    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True)

    decision_id = verification_loop._ask_human_about_base_drift_never_progressed(
        plan_dir, PLAN_ID, 3, TASK_ID,
    )

    assert decision_id == "dec-1"
    request = captured["request"]
    assert request.options == list(BASE_DRIFT_NEVER_PROGRESSED_OPTIONS)
    assert request.default_option == BASE_DRIFT_NEVER_PROGRESSED_DEFAULT_OPTION
    assert request.default_option in request.options
    # The question must not be the unusable-repair question in disguise:
    # nothing is regenerated on this branch, so "retry the generation" is
    # not on the table and is not the answer to an expired question.
    from verification.orchestrator import (
        REPAIR_UNUSABLE_DEFAULT_OPTION,
        REPAIR_UNUSABLE_OPTIONS,
    )

    assert "retry_generation" not in request.options, request.options
    assert request.default_option != REPAIR_UNUSABLE_DEFAULT_OPTION
    assert request.options != list(REPAIR_UNUSABLE_OPTIONS)


# ---------------------------------------------------------------------------
# 8. The verdict is written even when the question cannot be asked
# ---------------------------------------------------------------------------


def test_the_verdict_is_written_when_the_question_cannot_be_created(
    tmp_path, monkeypatch,
):
    """A question that could not be created must not swallow the verdict.

    The imports used to sit OUTSIDE the try, and the call to the asker
    outside its own try: an import error or a broken asker took the
    terminal write down with it, and the plan was left parked in
    ``blocked`` with nobody to pick it up.
    """
    written: List[tuple] = []
    monkeypatch.setattr(
        verification_loop, "_record_verification_terminal",
        lambda plan_id, status, reason, **kwargs: written.append(
            (plan_id, status, reason)
        ),
    )

    def boom(*args, **kwargs):
        raise RuntimeError("the decision store is not there")

    import hitl.service as hitl_service

    monkeypatch.setattr(hitl_service, "create_decision", boom)

    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True)

    verification_loop._stop_base_drift_never_progressed(
        PLAN_ID, plan_dir, TASK_ID, None,
    )

    assert written == [
        (PLAN_ID, "loop_stopped", "base_drift_never_progressed"),
    ], written


def test_the_verdict_is_written_when_the_ask_itself_raises(
    tmp_path, monkeypatch,
):
    """The same, one level up: the ask raises, the verdict still lands."""
    written: List[tuple] = []
    monkeypatch.setattr(
        verification_loop, "_record_verification_terminal",
        lambda plan_id, status, reason, **kwargs: written.append(
            (plan_id, status, reason)
        ),
    )

    def boom(*args, **kwargs):
        raise RuntimeError("the asker exploded")

    monkeypatch.setattr(
        verification_loop,
        "_ask_human_about_base_drift_never_progressed",
        boom,
    )

    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True)

    verification_loop._stop_base_drift_never_progressed(
        PLAN_ID, plan_dir, TASK_ID, None,
    )

    assert written == [
        (PLAN_ID, "loop_stopped", "base_drift_never_progressed"),
    ], written


# ---------------------------------------------------------------------------
# 9. The passed exit says WHICH kind of exit it was (2026-12-12)
# ---------------------------------------------------------------------------
#
# The close gate runs AFTER a round passed and BEFORE the finishing
# stage: the branch is checked against its base one last time, and a
# conflict there becomes a merge task that the repair executor runs
# AFTERWARDS.  So the round that passed did not END the workflow — it
# handed it over.
#
# The repair callback ended its round instance as terminal whenever it
# returned, and its ``finally`` reaps the plan's services when the round
# ends as terminal.  So the merge was about to use the very services the
# reap took away from underneath it — the same defect this PR fixed on
# the auto-loop path, on the path the fix had not reached.


def _requirement_book(plan_dir: Path) -> None:
    """Declare a requirement book — so the passed exit reaches the gate."""
    from tests.fixtures.postprocess.builders import make_item, make_spec

    (plan_dir / "postprocess.json").write_text(
        json.dumps(
            make_spec([make_item(id="open-pr", action="开一个 PR")]),
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def _aligned_report() -> SimpleNamespace:
    """A base-drift report that says "the branch is in sync with its base"."""
    return SimpleNamespace(status=base_drift.STATUS_NONE)


def _gate_world(tmp_path: Path, monkeypatch) -> Dict[str, Any]:
    """A plan with a requirement book, a project, and a conflicting base."""
    plans_root = tmp_path / "plans"
    plan_dir = plans_root / PLAN_ID
    plan_dir.mkdir(parents=True)
    (plan_dir / "tasks.json").write_text("[]", encoding="utf-8")
    _requirement_book(plan_dir)

    project_dir = tmp_path / "worktree"
    project_dir.mkdir()

    monkeypatch.setattr(server, "PLANS_DIR", plans_root)
    monkeypatch.setattr(server, "_plan_dir", lambda _pid: plan_dir)
    monkeypatch.setattr(server, "_get_project_dir", lambda _pid: project_dir)
    return {"plan_dir": plan_dir, "project_dir": project_dir}


def test_the_close_gate_dispatch_is_a_handoff_for_the_caller(
    tmp_path, monkeypatch,
):
    """The passed exit says the work went somewhere else.

    Without this, the caller cannot tell a dispatch from an ending, and
    it ends the round as terminal — which reaps the services the merge
    is about to use.
    """
    db_path = _use_db(tmp_path, monkeypatch)
    _seed_verification_row(db_path)
    _gate_world(tmp_path, monkeypatch)
    monkeypatch.setattr(
        base_drift, "check_and_merge_base",
        lambda *args, **kwargs: _conflicts_report(),
    )
    _spawn_spy(monkeypatch, tmp_path)
    monkeypatch.setattr(
        verification_loop, "_make_repair_on_complete",
        lambda *args, **kwargs: (lambda returncode: None),
    )

    handed_off = verification_loop._handle_passed_round(
        PLAN_ID, 2, MagicMock(), round_token=None,
    )

    assert handed_off is True, (
        "the close gate dispatched a merge executor and the round still "
        "called itself terminal — the services the merge is about to use "
        "are reaped underneath it"
    )


def test_a_passed_round_that_ended_is_not_a_handoff(tmp_path, monkeypatch):
    """The base is aligned: the round ended, and that is not a hand-off."""
    db_path = _use_db(tmp_path, monkeypatch)
    _seed_verification_row(db_path)
    _gate_world(tmp_path, monkeypatch)
    monkeypatch.setattr(
        base_drift, "check_and_merge_base",
        lambda *args, **kwargs: _aligned_report(),
    )
    started: List[str] = []
    monkeypatch.setattr(
        verification_loop, "_start_postprocess",
        lambda plan_id, on_failure=None: started.append(plan_id),
    )

    handed_off = verification_loop._handle_passed_round(
        PLAN_ID, 2, MagicMock(), round_token=None,
    )

    assert handed_off is False, (
        "a round that wrote its own terminal was reported as a hand-off — "
        "its services would never be reaped"
    )
    assert started == [PLAN_ID], started


@pytest.fixture
def passed_round(monkeypatch, tmp_path):
    """The repair callback's world — a re-entered round that PASSES.

    This is the production entry point of the defect: the callback is
    built by ``_make_repair_on_complete``, the round it re-enters ends
    in ``passed``, and the close gate is consulted on the way out.
    """
    import round_process_ledger

    db_path = _use_db(tmp_path, monkeypatch)
    _seed_verification_row(db_path)
    world = _gate_world(tmp_path, monkeypatch)

    monkeypatch.setattr(server, "PlanState", lambda *_a, **_kw: MagicMock())
    monkeypatch.setattr(
        server, "create_coding_tool", lambda *_a, **_kw: MagicMock(),
    )

    reaps: List[Dict[str, Any]] = []

    def _reap(_pid, _dir, reason, owner_token=None, **_kw):
        reaps.append({"reason": reason, "owner_token": owner_token})

    monkeypatch.setattr(server, "_reap_managed_services", _reap)

    started: List[str] = []
    monkeypatch.setattr(
        verification_loop, "_start_postprocess",
        lambda plan_id, on_failure=None: started.append(plan_id),
    )

    # The re-entered round runs in-process here and answers "passed".
    monkeypatch.setattr(
        verification_loop, "_dispatch_verification_round",
        lambda *_a, **_kw: ({}, None),
    )

    class _Orchestrator:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def check_cycle_conditions(
            self, _report: Any, round_number: Optional[int] = None,
        ) -> Dict[str, Any]:
            return {"status": "passed", "repair_tasks": []}

        def confirm_repair_and_rerun(self) -> None:
            return None

    monkeypatch.setattr(server, "VerificationOrchestrator", _Orchestrator)

    monkeypatch.setattr(
        verification_loop, "_repair_path_stop_reason", lambda _pid: "",
    )
    monkeypatch.setattr(
        verification_loop, "_get_pending_repair_tasks", lambda *_a, **_kw: [],
    )
    monkeypatch.setattr(
        verification_loop, "_clear_repair_not_drained_guard", lambda _pid: None,
    )

    import verification_cancel as _vc_mod

    monkeypatch.setattr(_vc_mod, "is_cancelled", lambda _pid: False)

    yield SimpleNamespace(
        db_path=db_path,
        plan_dir=world["plan_dir"],
        project_dir=world["project_dir"],
        reaps=reaps,
        started=started,
    )

    round_process_ledger.reset_for_tests()


def test_the_repair_callback_does_not_reap_the_services_the_merge_needs(
    passed_round, monkeypatch,
):
    """The production path: a close-gate dispatch must not reap.

    The callback's ``finally`` reaps the plan's services when the round
    ends as terminal.  The merge executor that the close gate dispatched
    is about to use those very services, so a terminal end here is
    "services reaped underneath the merge" — the defect this PR fixed
    on the auto-loop path.
    """
    monkeypatch.setattr(
        base_drift, "check_and_merge_base",
        lambda *args, **kwargs: _conflicts_report(),
    )
    _spawn_spy(monkeypatch, passed_round.plan_dir.parent)

    callback = verification_loop._make_repair_on_complete(
        PLAN_ID, passed_round.project_dir, None, round_token=None,
    )
    # The close gate's own callback belongs to the NEXT round; it is not
    # what is under test here.  It is stubbed AFTER the callback under
    # test is built — the builder is the very thing being stubbed.
    monkeypatch.setattr(
        verification_loop, "_make_repair_on_complete",
        lambda *args, **kwargs: (lambda returncode: None),
    )

    callback(0)

    assert passed_round.reaps == [], (
        "the round reaped the plan's services while the merge executor "
        "the close gate dispatched was still about to use them"
    )


def test_the_repair_callback_reaps_when_the_round_really_ended(
    passed_round, monkeypatch,
):
    """The positive control: a round that ended does reap."""
    monkeypatch.setattr(
        base_drift, "check_and_merge_base",
        lambda *args, **kwargs: _aligned_report(),
    )

    callback = verification_loop._make_repair_on_complete(
        PLAN_ID, passed_round.project_dir, None, round_token=None,
    )
    callback(0)

    assert passed_round.reaps, (
        "a round that really ended did not reap its services — they "
        "would outlive the workflow that started them"
    )


# ---------------------------------------------------------------------------
# 10. The close gate's dispatch is counted too (2026-12-12)
# ---------------------------------------------------------------------------
#
# The other two base-drift dispatch sites wrap their callback in the
# zero-progress guard, so an empty dispatch is counted and three in a
# row stop the plan.  The close gate's dispatch did not — so on THAT
# entry point the promise did not hold: the merge was never picked up,
# over and over, and nothing counted it.


def _captured_close_gate_dispatch(tmp_path, monkeypatch):
    """Run the close gate and hand back the callback it dispatched.

    The callback the gate builds belongs to the NEXT round — what is
    under test here is the GUARD the gate wrapped around it, so that
    callback stands down and the round's row stays ``running`` the way a
    real re-entry would leave it.
    """
    _seed_verification_row(_use_db(tmp_path, monkeypatch))
    world = _gate_world(tmp_path, monkeypatch)
    monkeypatch.setattr(
        base_drift, "check_and_merge_base",
        lambda *args, **kwargs: _conflicts_report(),
    )
    monkeypatch.setattr(
        verification_loop, "_make_repair_on_complete",
        lambda *args, **kwargs: (lambda returncode: None),
    )

    captured: Dict[str, Any] = {}

    def _capture(*args, **kwargs):
        captured["on_complete"] = kwargs.get("on_complete")

    monkeypatch.setattr(server, "_run_repair_execution_async", _capture)

    verification_loop._close_base_alignment_gate(
        PLAN_ID, world["plan_dir"], world["project_dir"], 1,
        tool=None, round_token=None,
        outcome=verification_loop._VerificationLoopOutcome(),
    )
    return captured


def test_the_close_gate_dispatch_counts_an_empty_repair(tmp_path, monkeypatch):
    """The close gate's dispatch is guarded, like the other two.

    The merge task is written, and the executor leaves it ``pending`` —
    an empty dispatch.  It has to be counted, or the plan retries
    forever on this entry point.
    """
    db_path = _use_db(tmp_path, monkeypatch)
    captured = _captured_close_gate_dispatch(tmp_path, monkeypatch)

    guarded = captured["on_complete"]
    assert callable(guarded), "the close gate dispatched no callback"

    guarded(0)

    assert _stored_count(db_path) == 1, (
        "the close gate's empty dispatch was not counted — the plan "
        "retries this entry point forever"
    )


def test_three_empty_close_gate_dispatches_stop_the_plan(
    tmp_path, monkeypatch,
):
    """Three in a row stop the plan — on this entry point too."""
    db_path = _use_db(tmp_path, monkeypatch)
    captured = _captured_close_gate_dispatch(tmp_path, monkeypatch)
    guarded = captured["on_complete"]

    written: List[tuple] = []
    monkeypatch.setattr(
        verification_loop, "_record_verification_terminal",
        lambda plan_id, status, reason, **kwargs: written.append(
            (plan_id, status, reason)
        ),
    )

    class _Decision:
        decision_id = "dec-1"

    import hitl.service as hitl_service

    monkeypatch.setattr(
        hitl_service, "create_decision",
        lambda request, plan_dir, **kwargs: _Decision(),
    )

    for attempt in (1, 2):
        guarded(0)
        assert _stored_count(db_path) == attempt, (
            f"attempt {attempt} was not counted; the streak in the "
            f"database is {_stored_count(db_path)}"
        )
        assert written == [], written

    guarded(0)

    # 2026-12-13（第三轮评审）：守卫生效的那一刻，这一段 base-drift
    # episode 就结束了 —— 连续空修复的计数跟着它一起清零。所以这里断言的
    # 是 **0**，不是 3。
    #
    # 留着 3 的话，一段被人工接手（或者被恢复）之后重新开始的那一段
    # episode，会在**第一次**空修复时就再次触发停链：人已经把基准 reconciled
    # 好了，计划却再也没有机会自己往前走一步。
    assert _stored_count(db_path) == 0, (
        "the streak outlived the episode it belonged to — the next "
        f"episode would start from {_stored_count(db_path)}"
    )
    assert written == [
        (PLAN_ID, "loop_stopped", "base_drift_never_progressed"),
    ], written


# ---------------------------------------------------------------------------
# 11. A round the operator stopped is not an empty repair (2026-12-12)
# ---------------------------------------------------------------------------
#
# A pause is the operator's own stop.  The pause writes no verification
# status, so the round's row still said ``running`` and the guard read
# it as "a round that ran" — and counted an empty repair for it.  Three
# pauses and resumes were enough to stop the plan and ask a human about
# a merge the operator had killed on purpose.


def test_a_paused_round_is_not_an_empty_repair(tmp_path, monkeypatch):
    """The operator's own pause is not something the round did."""
    db_path = _use_db(tmp_path, monkeypatch)
    _seed_verification_row(db_path)
    _seed_row(db_path, PLAN_ID, TASK_ID, "pending")

    with server._execution_state_lock:
        server._execution_state[PLAN_ID] = {
            "status": "stopped",
            "stop_reason": "paused",
        }

    guard, stopped, re_entered = _guard()

    guard(0)

    assert _stored_count(db_path) == 0, (
        "a round the operator paused was counted as an empty repair"
    )
    assert stopped == [], stopped
    assert re_entered == [0], re_entered


def test_a_cancelled_round_is_not_an_empty_repair(tmp_path, monkeypatch):
    """The operator's stop is not something the round did either."""
    db_path = _use_db(tmp_path, monkeypatch)
    _seed_verification_row(db_path)
    _seed_row(db_path, PLAN_ID, TASK_ID, "pending")

    import verification_cancel as _vc_mod

    monkeypatch.setattr(_vc_mod, "is_cancelled", lambda _pid: True)

    guard, stopped, re_entered = _guard()

    guard(0)

    assert _stored_count(db_path) == 0, (
        "a round the operator stopped was counted as an empty repair"
    )
    assert stopped == [], stopped
    assert re_entered == [0], re_entered


def test_a_running_round_is_still_counted(tmp_path, monkeypatch):
    """The positive control: an ordinary round still counts."""
    db_path = _use_db(tmp_path, monkeypatch)
    _seed_verification_row(db_path)
    _seed_row(db_path, PLAN_ID, TASK_ID, "pending")

    with server._execution_state_lock:
        server._execution_state[PLAN_ID] = {
            "status": "running",
            "stop_reason": None,
        }

    guard, stopped, re_entered = _guard()

    guard(0)

    assert _stored_count(db_path) == 1, (
        "an ordinary running round was not counted — the guard cannot "
        "stop a plan that never progresses"
    )
    assert stopped == [], stopped
    assert re_entered == [0], re_entered


def test_a_pause_that_did_not_land_is_still_counted(tmp_path, monkeypatch):
    """The kill did not land: the plan is STILL running, so it counts."""
    db_path = _use_db(tmp_path, monkeypatch)
    _seed_verification_row(db_path)
    _seed_row(db_path, PLAN_ID, TASK_ID, "pending")

    with server._execution_state_lock:
        server._execution_state[PLAN_ID] = {
            "status": "stopped",
            "stop_reason": "pause_kill_incomplete",
        }

    guard, _stopped, _re_entered = _guard()

    guard(0)

    assert _stored_count(db_path) == 1, (
        "a round that is still running was not counted"
    )


# ---------------------------------------------------------------------------
# 12. The streak ends with the episode (2026-12-12)
# ---------------------------------------------------------------------------
#
# The counter counts CONSECUTIVE empty repairs, but only the guard's own
# "the merge was observed to advance" reset used to clear it.  A streak
# that outlived the episode it belonged to was a stale number: two empty
# repairs, then the base was aligned by hand — the next episode's FIRST
# empty repair landed on three and stopped the plan, although the
# docstring promises the first two chances.


def test_the_streak_ends_when_the_base_is_aligned(tmp_path, monkeypatch):
    """The base is in sync again: the episode is over, the streak with it."""
    db_path = _use_db(tmp_path, monkeypatch)
    _seed_verification_row(db_path)
    _gate_world(tmp_path, monkeypatch)
    monkeypatch.setattr(
        base_drift, "check_and_merge_base",
        lambda *args, **kwargs: _aligned_report(),
    )
    started: List[str] = []
    monkeypatch.setattr(
        verification_loop, "_start_postprocess",
        lambda plan_id, on_failure=None: started.append(plan_id),
    )

    guard, _stopped, _re_entered = _guard()
    guard(0)
    guard(0)
    assert _stored_count(db_path) == 2

    verification_loop._handle_passed_round(
        PLAN_ID, 2, MagicMock(), round_token=None,
    )

    assert _stored_count(db_path) == 0, (
        "the streak outlived the episode it belonged to — the next "
        "episode's first empty repair would stop the plan"
    )

    # And the next episode starts from one, not from three.
    guard, stopped, _re_entered = _guard()
    guard(0)
    assert _stored_count(db_path) == 1, (
        "the next episode did not start from the beginning"
    )
    assert stopped == [], stopped


def test_the_streak_ends_when_the_plan_passes(tmp_path, monkeypatch):
    """A plan that passed is not in a base-drift episode any more."""
    db_path = _use_db(tmp_path, monkeypatch)
    _seed_verification_row(db_path)
    _seed_row(db_path, PLAN_ID, TASK_ID, "pending")

    guard, _stopped, _re_entered = _guard()
    guard(0)
    guard(0)
    assert _stored_count(db_path) == 2

    # A plan with no requirement book: the round writes its own
    # terminal, and the episode is over.
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True)
    monkeypatch.setattr(server, "PLANS_DIR", tmp_path / "plans")
    monkeypatch.setattr(server, "_plan_dir", lambda _pid: plan_dir)

    verification_loop._handle_passed_round(
        PLAN_ID, 2, MagicMock(), round_token=None,
    )

    assert _stored_count(db_path) == 0, (
        "the streak outlived the plan that passed — a plan that drifts "
        "again would be stopped by its first empty repair"
    )


# ---------------------------------------------------------------------------
# 13. The third review round (2026-12-13)
# ---------------------------------------------------------------------------
#
# Six findings, one file:
#
# 1. a clean merge's re-verify runs SYNCHRONOUSLY — "the next round
#    started" is not "the work went somewhere else".  Only the second one
#    is a hand-off; the first one means the round ENDED, and an ended
#    round's services are reaped and its phase is settled.
# 2. a pause whose kill did not land did not stop the plan — the round ran,
#    so its empty repair is counted.
# 3. every exit that ends a base-drift episode ends the streak with it.
# 4. a counter that could not be written says so out loud.
# 5. a streak that is already zero is not written again.
# 6. "the conflict became a task" has ONE implementation.


def _merged_report() -> SimpleNamespace:
    """A base-drift report as the close gate reads a CLEAN merge."""
    payload = {
        "status": base_drift.STATUS_MERGED,
        "base_ref": "origin/main",
        "base_sha": "b" * 40,
        "behind": 1,
        "ahead": 0,
        "head_before": "a" * 40,
        "head_after": "c" * 40,
        "merge_commit": "d" * 40,
    }
    return SimpleNamespace(
        status=base_drift.STATUS_MERGED, to_dict=lambda: dict(payload),
    )


def _dirty_tree_report() -> SimpleNamespace:
    """A base-drift report that says "the working tree is dirty"."""
    return SimpleNamespace(status=base_drift.STATUS_DIRTY_TREE)


def _seed_routing_row(db_path: Path, plan_id: str, phase: str) -> None:
    """The plan's routing row — the phase the settle reads."""
    from tests.fixtures.authority_harness import insert_plan_routing_row

    conn = open_db(db_path)
    try:
        _migrate(conn)
        insert_plan_routing_row(
            conn,
            plan_id,
            replace=True,
            current_phase=phase,
            version=0,
            completed_phases="[]",
            review_rounds="{}",
            flags="{}",
            verification="null",
            last_updated="2026-12-13T00:00:00",
            updated_at="2026-12-13T00:00:00Z",
        )
        conn.commit()
    finally:
        conn.close()


def _phase(db_path: Path, plan_id: str = PLAN_ID) -> Any:
    """The plan's phase as the database holds it."""
    conn = open_db(db_path)
    try:
        row = conn.execute(
            "SELECT current_phase FROM plan_routing WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def _start_a_round(db_path: Path, plan_id: str = PLAN_ID) -> None:
    """The next episode's round begins — the row goes back to ``running``.

    This is what a new episode looks like on disk: the round starts
    again.  The counter lives in the column ``init_round`` does not
    clear, so the streak survives the round boundary — which is exactly
    why the episode's end has to clear it by hand.
    """
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    conn = open_db(db_path)
    try:
        _migrate(conn)
        VerificationRepository(conn).init_round(
            plan_id, round_n=2, max_rounds=3,
        )
    finally:
        conn.close()


class _PhaseHoldingPlanState:
    """The real ``PlanState``, except that starting a round leaves the phase.

    The round's own ``begin_verification`` moves the plan out of
    ``executing`` — correct in production, but the property under test
    here is "a plan that is still ``executing`` is settled when the
    workflow really ended", and the double keeps the phase where the
    test put it so that the property is observable at all.

    Everything else is the real thing: the phase is read from the
    authoritative row and the transition is the real transition.
    """

    def __init__(self, plan_dir: Any) -> None:
        self._real = _REAL_PLAN_STATE(plan_dir)

    def reload(self) -> Any:
        return self._real.reload()

    def begin_verification(self, round_n: Optional[int] = None) -> None:
        return None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


@pytest.fixture
def clean_merge_world(tmp_path, monkeypatch):
    """A plan whose base was merged in, and whose next round is blocked.

    The close gate starts the next round SYNCHRONOUSLY, so everything
    this fixture arms is the real thing: the real close gate, the real
    re-verify, the real repair callback.  Only the parts that would
    reach outside the test are stubbed (the coding tool, the
    orchestrator, the round dispatch).
    """
    db_path = _use_db(tmp_path, monkeypatch)
    _seed_verification_row(db_path, round_n=1)
    _seed_routing_row(db_path, PLAN_ID, "executing")
    world = _gate_world(tmp_path, monkeypatch)

    monkeypatch.setattr(
        base_drift, "check_and_merge_base",
        lambda *args, **kwargs: _merged_report(),
    )
    monkeypatch.setattr(
        verification_loop, "_record_dispatch_bindings",
        lambda *a, **k: None,
    )
    monkeypatch.setattr(
        verification_loop, "_repair_path_stop_reason", lambda _pid: "",
    )
    monkeypatch.setattr(
        verification_loop, "_get_pending_repair_tasks", lambda *a, **k: [],
    )
    monkeypatch.setattr(
        verification_loop, "_clear_repair_not_drained_guard",
        lambda _pid: None,
    )
    monkeypatch.setattr(
        server, "create_coding_tool", lambda *_a, **_kw: MagicMock(),
    )
    monkeypatch.setattr(server, "PlanState", _PhaseHoldingPlanState)

    import verification_cancel as _vc_mod

    monkeypatch.setattr(_vc_mod, "is_cancelled", lambda _pid: False)

    reaps: List[Dict[str, Any]] = []

    def _reap(_pid: Any, _dir: Any, reason: str, owner_token: Any = None,
              **_kw: Any) -> None:
        reaps.append({"reason": reason, "owner_token": owner_token})

    monkeypatch.setattr(server, "_reap_managed_services", _reap)

    class _Orchestrator:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def check_cycle_conditions(
            self, _report: Any, round_number: Optional[int] = None,
        ) -> Dict[str, Any]:
            return {"status": "passed", "repair_tasks": []}

        def confirm_repair_and_rerun(self) -> None:
            return None

    monkeypatch.setattr(server, "VerificationOrchestrator", _Orchestrator)

    yield SimpleNamespace(
        db_path=db_path,
        plan_dir=world["plan_dir"],
        project_dir=world["project_dir"],
        reaps=reaps,
    )

    import round_process_ledger

    round_process_ledger.reset_for_tests()


def test_a_clean_merge_whose_next_round_is_blocked_reaps_and_settles(
    clean_merge_world, monkeypatch,
):
    """The re-verify ran and ENDED — so the workflow ended with it.

    The close gate starts the next round synchronously.  When that round
    comes back having dispatched nothing (its services were not usable),
    the workflow is over: the plan's services have to be reaped and the
    plan's phase has to be settled.

    Before this round's fix the gate called every one of these "a
    hand-off", so neither happened: the services stayed up and the plan
    stayed ``executing``.
    """
    world = clean_merge_world
    # The next round's services could not be used: the round dispatched
    # nothing and measured nothing.
    monkeypatch.setattr(
        verification_loop, "_dispatch_verification_round",
        lambda *_a, **_kw: (
            {
                "stop_reason": verification_loop.SERVICE_PREFLIGHT_ERROR_KIND,
                "summary": "the service was not usable",
            },
            None,
        ),
    )

    outcome = verification_loop._VerificationLoopOutcome()
    verification_loop._handle_passed_round(
        PLAN_ID, 1, server.PlanState(world.plan_dir),
        round_token=None, outcome=outcome,
    )

    assert outcome.terminal is True, (
        "the re-verify ran to its end and dispatched nothing — the "
        "workflow ended with it, but the loop was told the work went "
        "somewhere else, so nothing was reaped and nothing was settled"
    )
    assert outcome.handed_off is False
    assert world.reaps, (
        "the round that ended took its services down with it — nobody "
        "reaped them, so they stayed up for ever"
    )

    verification_loop._settle_phase_after_verification_loop(
        world.plan_dir, outcome,
    )
    assert _phase(world.db_path) == "completed", (
        "the plan was still ``executing`` after the workflow ended"
    )


def test_a_clean_merge_whose_next_round_cannot_claim_reaps_and_settles(
    clean_merge_world, monkeypatch,
):
    """The same, on the other early exit: the ownership claim was refused.

    The claim is refused when another live round holds the plan's
    service-owner role.  This round starts no service of its own, so
    there is nothing of its own to reap — but it IS over, and it wrote
    its verdict, so the workflow is over with it.
    """
    world = clean_merge_world
    monkeypatch.setattr(
        verification_loop, "_claim_round_instance_ownership",
        lambda *_a, **_kw: False,
    )

    outcome = verification_loop._VerificationLoopOutcome()
    verification_loop._handle_passed_round(
        PLAN_ID, 1, server.PlanState(world.plan_dir),
        round_token=None, outcome=outcome,
    )

    assert outcome.terminal is True, (
        "the round that could not claim the plan ended — the workflow "
        "ended with it, but the loop was told the work went somewhere "
        "else"
    )
    assert world.reaps, (
        "the round that ended did not reap its services"
    )

    verification_loop._settle_phase_after_verification_loop(
        world.plan_dir, outcome,
    )
    # The round wrote its own verdict (the claim was refused), so the
    # plan is resting on THAT — what matters here is that it is not
    # left mid-flight in ``executing`` with nothing running.
    assert _phase(world.db_path) != "executing", (
        "the plan was still ``executing`` after the workflow ended"
    )


def test_a_pause_whose_kill_did_not_land_is_still_counted(
    tmp_path, monkeypatch,
):
    """The kill did not land: the plan is STILL running, so it counts.

    The pause sets the cooperative cancel flag FIRST and kills
    afterwards.  When the kill does not land, the executor goes back to
    running — and the flag alone would make the guard read that as "the
    operator stopped this round" and skip the count.  The round DID run,
    so its empty repair is something the round did.
    """
    db_path = _use_db(tmp_path, monkeypatch)
    _seed_verification_row(db_path)
    _seed_row(db_path, PLAN_ID, TASK_ID, "pending")

    import verification_cancel as _vc_mod

    monkeypatch.setattr(_vc_mod, "is_cancelled", lambda _pid: True)

    # The production shape: the flag is set, the kill did not land, so
    # the executor is running again and the record says why.
    with server._execution_state_lock:
        server._execution_state[PLAN_ID] = {
            "status": "running",
            "stop_reason": "pause_kill_incomplete",
        }

    guard, stopped, re_entered = _guard()

    guard(0)

    assert _stored_count(db_path) == 1, (
        "a round that was still running was not counted — the guard "
        "believed the cancel flag and skipped a round the operator had "
        "not actually stopped"
    )
    assert stopped == [], stopped
    assert re_entered == [0], re_entered


def test_the_streak_ends_when_the_close_gate_finds_a_dirty_tree(
    tmp_path, monkeypatch,
):
    """A dirty tree ends the episode — and the streak with it."""
    db_path = _use_db(tmp_path, monkeypatch)
    _seed_verification_row(db_path)
    world = _gate_world(tmp_path, monkeypatch)
    monkeypatch.setattr(
        base_drift, "check_and_merge_base",
        lambda *args, **kwargs: _dirty_tree_report(),
    )

    guard, _stopped, _re_entered = _guard()
    guard(0)
    guard(0)
    assert _stored_count(db_path) == 2

    verification_loop._close_base_alignment_gate(
        PLAN_ID, world["plan_dir"], world["project_dir"], 2,
        tool=None, round_token=None,
        outcome=verification_loop._VerificationLoopOutcome(),
    )

    assert _stored_count(db_path) == 0, (
        "the streak outlived the episode it belonged to — the next "
        "episode's first empty repair would stop the plan"
    )

    # The next episode starts: a new round begins (the row goes back to
    # ``running``), and its FIRST empty repair has to be the first one
    # of the new episode — not the third of the old one.
    _start_a_round(db_path)

    guard, stopped, _re_entered = _guard()
    guard(0)
    assert _stored_count(db_path) == 1, (
        "the next episode did not start from the beginning"
    )
    assert stopped == [], stopped


def test_the_streak_ends_when_the_conflict_became_no_task(
    tmp_path, monkeypatch,
):
    """A conflict that became no task ends the episode too."""
    db_path = _use_db(tmp_path, monkeypatch)
    _seed_verification_row(db_path)
    world = _gate_world(tmp_path, monkeypatch)
    monkeypatch.setattr(
        base_drift, "check_and_merge_base",
        lambda *args, **kwargs: _conflicts_report(),
    )
    # The task could not be written: there is nothing to repair with.
    monkeypatch.setattr(
        verification_loop, "_ensure_base_drift_repair_task",
        lambda *a, **k: "",
    )

    guard, _stopped, _re_entered = _guard()
    guard(0)
    guard(0)
    assert _stored_count(db_path) == 2

    verification_loop._close_base_alignment_gate(
        PLAN_ID, world["plan_dir"], world["project_dir"], 2,
        tool=None, round_token=None,
        outcome=verification_loop._VerificationLoopOutcome(),
    )

    assert _stored_count(db_path) == 0, (
        "the streak outlived the episode it belonged to"
    )


def test_a_counter_that_cannot_be_written_says_so(tmp_path, monkeypatch,
                                                  caplog):
    """A write that did not land is not a silence.

    The repository answers whether the merge landed.  The answer used to
    be thrown away, so a counter that could not be written (the plan has
    no verification row) was invisible: the count stayed at zero, the
    guard never reached its bound, and nothing said why.
    """
    import logging

    _use_db(tmp_path, monkeypatch)

    class _Repo:
        """A repository whose merge says: there is no row to write into."""

        def current(self, _plan_id: str) -> Dict[str, Any]:
            return {}

        def merge_executor_state(
            self, _plan_id: str, _key: str, _value: Any,
        ) -> bool:
            return False

    monkeypatch.setattr(
        verification_loop._server, "_open_verification_state",
        lambda: (None, None, _Repo()),
    )

    with caplog.at_level(logging.WARNING, logger="server"):
        verification_loop._record_base_drift_empty_repair(PLAN_ID, 2)

    warnings = [
        record for record in caplog.records
        if "empty-repair counter could not be written" in record.getMessage()
    ]
    assert warnings, (
        "a counter that could not be written was silent — the guard then "
        "counts nothing and nothing says why"
    )
    message = warnings[0].getMessage()
    assert PLAN_ID in message, message
    assert base_drift.BASE_DRIFT_VP_ID in message, message
    assert "2" in message, message


def test_a_progressed_repair_does_not_write_a_zero(tmp_path, monkeypatch):
    """A streak that is already zero is not written again.

    The guard wrote the zero on every round that made progress — a
    BEGIN IMMEDIATE and an ``updated_at`` bump for a counter that was
    already zero.  The reset reads first and writes only when there is
    something to clear.
    """
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    db_path = _use_db(tmp_path, monkeypatch)
    _seed_verification_row(db_path)
    # The executor picked the task up: the merge progressed.
    _seed_row(db_path, PLAN_ID, TASK_ID, "completed")

    writes: List[tuple] = []
    original = VerificationRepository.merge_executor_state

    def _spy(self, plan_id, key, value):
        writes.append((plan_id, key, value))
        return original(self, plan_id, key, value)

    monkeypatch.setattr(
        VerificationRepository, "merge_executor_state", _spy,
    )

    guard, stopped, re_entered = _guard()

    guard(0)

    assert writes == [], (
        f"the counter was written although it was already zero: {writes}"
    )
    assert stopped == [], stopped
    assert re_entered == [0], re_entered


def test_the_conflict_becomes_a_task_through_one_implementation():
    """One operation, one name.

    The close gate used to call ``_persist_close_base_drift_repair_task``
    — a one-line wrapper around ``_ensure_base_drift_repair_task``.  Two
    names for one operation means a reader has to find the wrapper to
    learn who really does the work, and a monkeypatch of the wrapper
    (the test suite has one) stops reaching the implementation.
    """
    source = (_BACKEND_DIR / "verification_loop.py").read_text(encoding="utf-8")
    tree = ast.parse(source)

    defined = {
        node.name for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    assert "_persist_close_base_drift_repair_task" not in defined, (
        "the wrapper is back: the same operation has two names again"
    )

    callers = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
    ]
    written_by = {
        call.func.id for call in callers
        if call.func.id in {
            "_persist_close_base_drift_repair_task",
            "_ensure_base_drift_repair_task",
        }
    }
    assert written_by == {"_ensure_base_drift_repair_task"}, (
        f"the conflict became a task through {sorted(written_by)}"
    )
