"""Unit tests for the stage lifecycle — binding the pid and renewing the lease.

A *stage* is one executor's turn with a plan.  ``start_stage`` mints the
generation that owns the turn and ``finish_stage`` ends it.  Between
those two ends the executor is a *process*, and the row has to say so:
a plan that names the process that owns it can be checked by anybody,
and a plan that names nobody can only be guessed at.

That is what these two doors are for.

``bind_pid``
    Writes the pid — and the moment that process started — into the row
    of the generation the handle names.  It is a write *within* one
    generation: the generation counter does not move, because the
    process being described is the process of the generation that is
    already current.

``renew_lease``
    Extends the lease of that generation — but only while its owner is
    still running.  A lease that keeps being renewed for a process that
    has already exited is a lease that keeps a dead plan alive, and a
    plan nobody is working on any more must not go on looking like one.

The properties pinned here:

* **A binding stays inside its generation.**  The pid is written, the
  generation counter does not move, and the token is still the one the
  generation was given.
* **A late binding is discarded.**  A handle from a superseded
  generation gets ``STALE_EPOCH``, writes nothing to the plan, and
  leaves a row in the audit trail.
* **A dead owner gets no lease.**  Once the process has exited the
  lease is not extended — the lease keeps the value it had, which is
  what lets it run out.
* **An expired lease with a dead owner ends in an inferred terminal
  state.**  Nobody is going to write the ending any more, so the
  authority infers it — and records the inference in the audit trail,
  because an inferred ending that leaves no trace is an ending nobody
  can learn from.

The tests run against a REAL SQLite file (the harness's per-test data
root) and, where the liveness of a process is the thing under test, a
REAL process: a real child, terminated and reaped, so that the kernel's
answer about its pid is the answer the assertion is about.  A double
would have made the liveness question disappear instead of answering it.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional

import pytest

from state_authority import (
    ReasonCode,
    bind_pid,
    renew_lease,
    start_stage,
)


# ---------------------------------------------------------------------------
# The marker the cases that drive a real process carry
# ---------------------------------------------------------------------------

# ``backend/pytest.ini`` — the config a ``backend/tests`` run resolves —
# runs pytest with ``--strict-markers``, and pytest checks a marker at the
# moment it is *used* (``pytest.mark.<name>``), so a case that carries a
# marker the governing config does not declare aborts collection for its
# whole module.  ``needs_real_process`` is declared in the repo-root
# ``pytest.ini`` and not in ``backend/pytest.ini``, whose marker list is
# frozen; the module registers the marker with the live config before it
# uses it — the pattern
# ``backend/tests/integration/test_context_pack_reduces_exploration.py``
# established for ``observational``.
_NEEDS_REAL_PROCESS_DESCRIPTION = (
    "needs_real_process: cases that drive a real server / real subprocess / "
    "real repository rather than a fixture double, so they need a quiet "
    "machine and a port to themselves."
)


def _register_needs_real_process_marker() -> None:
    """Declare the ``needs_real_process`` marker with the live pytest config."""
    config = getattr(pytest.mark, "_config", None)
    if config is None:  # pragma: no cover - a collection always has a config
        return
    known = {
        line.split(":")[0].split("(")[0].strip()
        for line in config.getini("markers")
    }
    if "needs_real_process" not in known:
        config.addinivalue_line("markers", _NEEDS_REAL_PROCESS_DESCRIPTION)


_register_needs_real_process_marker()

_NEEDS_REAL_PROCESS = pytest.mark.needs_real_process


# ---------------------------------------------------------------------------
# Reading the row back
# ---------------------------------------------------------------------------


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


def _audit_detail(row: dict[str, Any]) -> dict[str, Any]:
    """The ``detail`` column of an audit row, decoded."""
    raw = row.get("detail")
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


# ---------------------------------------------------------------------------
# A real child process
# ---------------------------------------------------------------------------


def _spawn_child(seconds: float = 30.0) -> subprocess.Popen:
    """A child process that stays alive for ``seconds``."""
    return subprocess.Popen(
        [sys.executable, "-c", f"import time; time.sleep({seconds})"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _stop_child(child: subprocess.Popen) -> None:
    """Stop the child and reap it, so its pid is gone for good.

    Reaping is the part that matters: a child that has exited but has
    not been waited for is still a row in the process table, and a pid
    that is still there is a pid the authority is right to call alive.
    """
    if child.poll() is None:
        child.terminate()
    try:
        child.wait(timeout=10)
    except subprocess.TimeoutExpired:  # pragma: no cover - a stuck child
        child.kill()
        child.wait(timeout=10)


# ---------------------------------------------------------------------------
# Binding the pid
# ---------------------------------------------------------------------------


def test_bind_pid_within_epoch(isolated_data_root, make_plan) -> None:
    """A binding inside the current generation writes the pid and moves nothing else."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)

    handle = start_stage(plan_id, role="execution")
    result = bind_pid(handle, pid=1234, started_at="2026-11-12T10:00:00Z")

    assert result.ok is True
    assert result.code is None

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["executor_pid"] == 1234
    assert row["executor_started_at"] == "2026-11-12T10:00:00Z"
    # The generation does not move: the process is described INSIDE the
    # generation that is already current.  A binding that bumped the
    # counter would retire the generation it is describing.
    assert row["executor_epoch"] == handle.epoch
    assert row["executor_token"] == handle.token


def test_bind_pid_with_stale_epoch_is_rejected(isolated_data_root, make_plan) -> None:
    """A handle from a superseded generation binds nothing."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)

    first = start_stage(plan_id, role="execution")
    second = start_stage(plan_id, role="verification")

    result = bind_pid(first, pid=4242, started_at="2026-11-12T10:00:00Z")

    assert result.ok is False
    assert result.code is ReasonCode.STALE_EPOCH

    row = _routing_row(isolated_data_root.state_db, plan_id)
    # Nothing was written: the pid of a superseded generation is not the
    # pid of the plan.
    assert row["executor_pid"] is None
    assert row["executor_epoch"] == second.epoch
    assert row["executor_token"] == second.token

    # The refusal is in the trail.  A refusal that leaves no trace is a
    # refusal nobody can learn from.
    refusals = [
        row
        for row in _audit_rows(isolated_data_root.state_db, plan_id)
        if row["reason_code"] == ReasonCode.STALE_EPOCH.value
    ]
    assert len(refusals) == 1


def test_a_new_generation_inherits_no_owner(isolated_data_root, make_plan) -> None:
    """The pid of the generation before says nothing about the generation after.

    A renewal checks the liveness of the pid in the row, so a pid that
    belongs to somebody else is a pid whose liveness says nothing about
    this stage.  A new generation starts with no owner: the process
    that will run it is not known yet.
    """
    plan_id = make_plan(phase="executing", version=3, epoch=1)

    first = start_stage(plan_id, role="execution")
    assert bind_pid(first, pid=4321, started_at="2026-11-12T10:00:00Z").ok

    second = start_stage(plan_id, role="verification")

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["executor_pid"] is None
    assert row["executor_epoch"] == second.epoch
    assert row["executor_token"] == second.token


@_NEEDS_REAL_PROCESS
def test_a_plan_that_already_ended_does_not_end_again(
    isolated_data_root, make_plan
) -> None:
    """An inference never moves a plan that is already terminal."""
    plan_id = make_plan(
        phase="completed", version=3, epoch=1, lease="2020-01-01T00:00:00Z"
    )

    child = _spawn_child()
    try:
        handle = start_stage(plan_id, role="execution")
        assert bind_pid(
            handle, pid=child.pid, started_at="2026-11-12T10:00:00Z"
        ).ok
        _stop_child(child)
        assert child.poll() is not None

        result = renew_lease(handle, expires_at="2026-11-12T10:05:00Z")

        assert result.ok is False
        # The refusal itself is a closed reason code; the fact that the
        # owner is gone travels in the detail, under ``reason``.
        assert result.code is ReasonCode.STATE_NOT_ALLOWED
        assert (result.detail or {}).get("reason") == "executor_exited"

        row = _routing_row(isolated_data_root.state_db, plan_id)
        # The plan completed; its executor never came back to say so.
        # That is not a failure of the plan.
        assert row["current_phase"] == "completed"
        # The generation is still retired: nobody owns the plan any more.
        assert row["executor_pid"] is None
        assert row["executor_epoch"] == handle.epoch + 1
    finally:
        _stop_child(child)


# ---------------------------------------------------------------------------
# Renewing the lease
# ---------------------------------------------------------------------------


@_NEEDS_REAL_PROCESS
def test_renew_lease_stops_after_exit(isolated_data_root, make_plan) -> None:
    """A lease is not extended for a process that has exited."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)

    child = _spawn_child()
    try:
        handle = start_stage(plan_id, role="execution")
        bound = bind_pid(
            handle, pid=child.pid, started_at="2026-11-12T10:00:00Z"
        )
        assert bound.ok is True

        # While the owner is alive the lease is extended.
        renewed = renew_lease(handle, expires_at="2099-01-01T00:00:00Z")
        assert renewed.ok is True
        row = _routing_row(isolated_data_root.state_db, plan_id)
        assert row["lease_expires_at"] == "2099-01-01T00:00:00Z"

        _stop_child(child)
        # The ground truth the assertion below is about: the process has
        # exited, and it has been reaped, so its pid names nothing.
        assert child.poll() is not None

        before = _routing_row(isolated_data_root.state_db, plan_id)[
            "lease_expires_at"
        ]
        result = renew_lease(handle, expires_at="2099-06-01T00:00:00Z")

        assert result.ok is False
        assert result.code is ReasonCode.STATE_NOT_ALLOWED
        assert (result.detail or {}).get("reason") == "executor_exited"

        after = _routing_row(isolated_data_root.state_db, plan_id)
        # The lease was NOT extended: it keeps the value it had, which is
        # what lets it run out.
        assert after["lease_expires_at"] == before
    finally:
        _stop_child(child)


@_NEEDS_REAL_PROCESS
def test_expired_lease_writes_inferred_terminal(
    isolated_data_root, make_plan
) -> None:
    """An expired lease whose owner is gone ends in an inferred terminal state."""
    plan_id = make_plan(
        phase="executing", version=3, epoch=1, lease="2020-01-01T00:00:00Z"
    )

    child = _spawn_child()
    try:
        handle = start_stage(plan_id, role="execution")
        bound = bind_pid(
            handle, pid=child.pid, started_at="2026-11-12T10:00:00Z"
        )
        assert bound.ok is True

        _stop_child(child)
        assert child.poll() is not None

        result = renew_lease(handle, expires_at="2026-11-12T10:05:00Z")

        assert result.ok is False
        assert result.code is ReasonCode.STATE_NOT_ALLOWED
        assert (result.detail or {}).get("reason") == "executor_exited"

        row = _routing_row(isolated_data_root.state_db, plan_id)
        # The plan is terminal: nobody is working on it any more.
        assert row["current_phase"] == "failed"
        # Nobody owns it any more: the generation is retired, so a late
        # executor holding the old handle cannot write anything.
        assert row["executor_pid"] is None
        assert row["executor_token"] is None
        assert row["executor_epoch"] == handle.epoch + 1

        rows = _audit_rows(isolated_data_root.state_db, plan_id)

        # The refusal of the renewal is in the trail.
        refusals = [
            row
            for row in rows
            if row["reason_code"] == ReasonCode.STATE_NOT_ALLOWED.value
        ]
        assert len(refusals) == 1

        # And so is the inference, and it says that it was inferred.
        inferences = [
            row
            for row in rows
            if _audit_detail(row).get("inferred") == "terminal"
        ]
        assert len(inferences) == 1
        detail = _audit_detail(inferences[0])
        assert detail["inferred_phase"] == "failed"
        assert detail["pid"] == child.pid
        assert detail["lease_expires_at"] == "2020-01-01T00:00:00Z"
    finally:
        _stop_child(child)
