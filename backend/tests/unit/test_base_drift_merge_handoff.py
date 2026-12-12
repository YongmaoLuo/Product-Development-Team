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

This file pins the three properties that close that hole:

1. **A task that cannot be written is not a task.**  ``persist`` reads
   the row back, and a row that is not there (or that is already
   terminal) is reported as a failure — so no task id is handed out.
2. **The parent writes the task.**  The parent owns the authoritative
   database, so the parent is the one that writes the merge task; the
   round's own id may name a row the executor cannot read.
3. **An empty repair is counted.**  Three consecutive repairs that the
   executor never picked up stop the plan, with a human asked, instead
   of opening the next round for the fourth time.

Every test here has a **negative control**: the case that must NOT
happen, asserted in the same file, so a check that proves nothing
cannot pass here.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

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
# 3. The zero-progress guard
# ---------------------------------------------------------------------------


def _guard(monkeypatch, status: str, count: int):
    """A guard over a merge task whose row is in ``status``."""
    monkeypatch.setattr(
        verification_loop, "_base_drift_merge_progressed",
        lambda plan_id, task_id: status != "pending",
    )
    monkeypatch.setattr(
        verification_loop, "_base_drift_empty_repair_count",
        lambda plan_id: count,
    )
    written: List[int] = []
    monkeypatch.setattr(
        verification_loop, "_record_base_drift_empty_repair",
        lambda plan_id, value: written.append(value),
    )
    stopped: List[bool] = []
    re_entered: List[int] = []
    guard = verification_loop._base_drift_zero_progress_guard(
        PLAN_ID, TASK_ID,
        lambda returncode: re_entered.append(returncode),
        stop=lambda: stopped.append(True),
    )
    return guard, written, stopped, re_entered


def test_a_repair_that_ran_re_enters_the_next_round(monkeypatch):
    """The positive case: the executor touched the task, so the chain goes on."""
    guard, written, stopped, re_entered = _guard(monkeypatch, "failed", 0)

    guard(0)

    assert re_entered == [0], re_entered
    assert stopped == [], stopped
    assert written == [0], written


def test_an_empty_repair_is_counted_and_the_round_still_goes_on(monkeypatch):
    """One empty repair is not a verdict — it is counted, and the chain goes on."""
    guard, written, stopped, re_entered = _guard(monkeypatch, "pending", 0)

    guard(0)

    assert written == [1], written
    assert re_entered == [0], re_entered
    assert stopped == [], stopped


def test_three_empty_repairs_stop_the_plan(monkeypatch):
    """The third empty repair in a row stops the plan instead of looping.

    This is the guard the incident needed: every individual round looked
    like a success, and nothing counted the rounds that achieved
    nothing.
    """
    guard, written, stopped, re_entered = _guard(monkeypatch, "pending", 2)

    guard(0)

    assert written == [3], written
    assert stopped == [True], stopped
    assert re_entered == [], (
        "the chain must NOT re-enter verification after the guard "
        "stopped the plan — that is the loop"
    )


def test_a_repair_that_ran_resets_the_count(monkeypatch):
    """The count is of CONSECUTIVE empty repairs, not of all of them."""
    guard, written, stopped, re_entered = _guard(monkeypatch, "completed", 2)

    guard(0)

    assert written == [0], written
    assert stopped == [], stopped
    assert re_entered == [0], re_entered


def test_the_guard_counts_a_task_the_executor_cannot_see(monkeypatch, tmp_path):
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
