"""A delegated verification round gets a shutdown checkpoint too.

Background
----------
A verification round runs in one of two places:

* the **legacy** round runs on a thread in the server process, and its
  facts live in ``server._verification_legacy_state`` -- a status
  string, a round number, the thread;
* the **delegated** round runs in a child process
  (``verification_worker.py``), and its in-memory record is the
  **handle**: the process, the role, the generation, the token and the
  plan directory -- and nothing else.  A delegated round carries no
  status string, because its truth is the process and the database.

The shutdown checkpoint writer picks the plans it stamps by that status
string (``shutdown_checkpoint._in_flight_plans`` reads
``verification_status``), so a delegated round was never picked up: it
got **no checkpoint** at all.  The next boot then found no fresh
``server_shutdown`` checkpoint for that plan, so
``verification_loop._recover_verification_states`` had no evidence that
the server went down under the round, did not requeue the plan, and
the round had to be started by hand.

What these tests pin
--------------------
* a delegated round whose worker is still running gets a checkpoint --
  ``kind="verification"``, ``reason="server_shutdown"`` -- and the
  round it had reached;
* a legacy running round is written exactly as it was before: this fix
  must not change the legacy path;
* a handle whose child has **exited** gets no checkpoint -- a finished
  round is not work in flight;
* the handle registry stays a handle registry: the round facts are not
  smuggled back into it;
* and the whole story end to end: the checkpoint the shutdown writes is
  the evidence the startup scan needs to put the plan back in the
  queue.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import server
import shutdown_checkpoint
import verification_loop
from pause_state import read_pause_checkpoint
from plan_state import PlanState
from shutdown_checkpoint import SHUTDOWN_STOP_REASON, reset_shutdown_checkpoint_state


#: The fields a handle record may carry -- and ONLY these (2026-11-25,
#: the state-authority migration): the process, the role, the
#: generation, the token and the plan directory.  A handle record
#: carries no status string and no round fact.
_HANDLE_FIELDS = frozenset(
    {"process", "role", "epoch", "token", "plan_dir"}
)


class _FakeProc:
    """The only thing the shutdown path asks a process.

    ``poll()`` is the kernel's own answer to "is this child still
    running": ``None`` means yes, anything else means it has exited.
    """

    def __init__(self, pid: int = 4242, exit_code: int | None = None) -> None:
        self.pid = pid
        self._exit_code = exit_code

    def poll(self):
        """``None`` means "still running"."""
        return self._exit_code


def _naive_local(moment: datetime) -> str:
    """``moment`` (aware) spelled the way the row spells it.

    The row's ``started_at`` is a naive *local* stamp while
    ``pause_state`` writes ``paused_at`` as an aware UTC one, so the two
    are computed rather than hard-coded -- each test then means the same
    instant whatever timezone it runs in.
    """
    return moment.astimezone().replace(tzinfo=None).isoformat()


def _seed_verification_row(
    plan_id: str, status: str, started_at: str, *, round_no: int = 3,
) -> None:
    """A ``plan_verification`` row in ``status``.

    The row carries **no** runtime state, which is what a delegated
    round's row looks like in production: nothing on the normal
    verification path writes that column, so the startup scan has to
    reach the row through the checkpoint instead.
    """
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    conn = open_db(server._state_db_path())
    try:
        migrate(conn)
        VerificationRepository(conn).insert(
            plan_id,
            status,
            round=round_no,
            max_rounds=5,
            runtime_state=None,
            results={},
            started_at=started_at,
        )
    finally:
        conn.close()


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A server whose shutdown path is observable end to end."""
    reset_shutdown_checkpoint_state()
    server._reset_shutdown_flag()
    monkeypatch.setattr(server, "PLANS_DIR", tmp_path)
    monkeypatch.setattr(server, "_execution_state", {})
    monkeypatch.setattr(server, "_verification_state", {})
    monkeypatch.setattr(server, "_verification_legacy_state", {})
    monkeypatch.setattr(server, "_kill_process_tree", lambda proc: None)
    # The writer's interruption lists are a seam of their own; stubbing
    # them keeps this file a unit test of the wiring.
    monkeypatch.setattr(
        shutdown_checkpoint,
        "_default_interruption_for",
        lambda plan_id, plan_dir: ([], []),
    )
    yield tmp_path
    reset_shutdown_checkpoint_state()
    server._reset_shutdown_flag()


def _handle_record(plan_dir: Path, process: _FakeProc) -> dict:
    """The record a delegated round leaves in the handle registry."""
    return {
        "process": process,
        "role": "verification",
        "epoch": 3,
        "token": "tok-3",
        "plan_dir": str(plan_dir),
    }


def test_a_delegated_round_gets_a_verification_checkpoint(env):
    """The worker is still running: the round is in flight, so it is stamped."""
    plan_id = "delegated-checkpoint"
    plan_dir = env / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    server._verification_state[plan_id] = _handle_record(
        plan_dir, _FakeProc(),
    )

    server._shutdown_checkpoint_pass()

    checkpoint = read_pause_checkpoint(plan_dir)
    assert checkpoint is not None, "the delegated round got no checkpoint"
    assert checkpoint["kind"] == "verification"
    assert checkpoint["reason"] == SHUTDOWN_STOP_REASON


def test_a_delegated_round_is_stamped_with_the_round_it_reached(env):
    """The checkpoint names the round, so a resume knows what to pick up."""
    plan_id = "delegated-checkpoint-round"
    plan_dir = env / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    server._verification_state[plan_id] = _handle_record(
        plan_dir, _FakeProc(),
    )
    server._verification_legacy_state[plan_id] = {
        "verification_round": 3,
    }

    server._shutdown_checkpoint_pass()

    checkpoint = read_pause_checkpoint(plan_dir)
    assert checkpoint is not None
    assert checkpoint["verification_round"] == 3


def test_a_legacy_running_round_is_still_checkpointed(env):
    """The legacy path is unchanged: same record, same round number."""
    plan_id = "legacy-checkpoint"
    plan_dir = env / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    server._verification_legacy_state[plan_id] = {
        "verification_status": "running",
        "verification_round": 2,
    }

    server._shutdown_checkpoint_pass()

    checkpoint = read_pause_checkpoint(plan_dir)
    assert checkpoint is not None
    assert checkpoint["kind"] == "verification"
    assert checkpoint["reason"] == SHUTDOWN_STOP_REASON
    assert checkpoint["verification_round"] == 2


def test_a_legacy_round_keeps_its_own_record_when_a_handle_exists(env):
    """A plan with both tables is written the way the legacy table says.

    The legacy record is the legacy table's business; the delegated
    synthesis only fills in for the plans the legacy table does not
    answer for.
    """
    plan_id = "both-tables"
    plan_dir = env / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    server._verification_state[plan_id] = _handle_record(
        plan_dir, _FakeProc(),
    )
    server._verification_legacy_state[plan_id] = {
        "verification_status": "running",
        "verification_round": 5,
    }

    server._shutdown_checkpoint_pass()

    checkpoint = read_pause_checkpoint(plan_dir)
    assert checkpoint is not None
    assert checkpoint["verification_round"] == 5


def test_an_exited_handle_gets_no_checkpoint(env):
    """The child has exited: the round is over, and nothing is in flight."""
    plan_id = "delegated-exited"
    plan_dir = env / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    server._verification_state[plan_id] = _handle_record(
        plan_dir, _FakeProc(exit_code=0),
    )

    server._shutdown_checkpoint_pass()

    assert read_pause_checkpoint(plan_dir) is None, (
        "a round whose worker has exited is not work in flight"
    )


def test_the_handle_registry_stays_a_handle_registry(env):
    """The round facts are not smuggled back into the handle record."""
    plan_id = "delegated-handle-fields"
    plan_dir = env / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    server._verification_state[plan_id] = _handle_record(
        plan_dir, _FakeProc(),
    )

    server._shutdown_checkpoint_pass()

    for plan_key, record in server._verification_state.items():
        extra = set(record) - _HANDLE_FIELDS
        assert not extra, (
            f"the handle registry must hold handle fields only; plan "
            f"{plan_key!r} carries {sorted(extra)!r}"
        )


def test_a_delegated_plan_is_requeued_after_the_shutdown(env):
    """The whole story: the shutdown stamps it, the next boot picks it up.

    The checkpoint is the *evidence* that the server went down under
    this round, and without it the startup scan treats the round as a
    crash: the plan stays parked at ``verification_running`` and nobody
    picks it up again.
    """
    plan_id = "delegated-requeue"
    plan_dir = env / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    PlanState(plan_dir).force_set_phase("verification_running")
    started_at = _naive_local(
        datetime.now(timezone.utc) - timedelta(minutes=1)
    )
    _seed_verification_row(plan_id, "running", started_at)
    server._verification_state[plan_id] = _handle_record(
        plan_dir, _FakeProc(),
    )

    server._shutdown_checkpoint_pass()
    assert read_pause_checkpoint(plan_dir) is not None, (
        "the delegated round got no checkpoint, so nothing can prove the "
        "server went down under it"
    )

    verification_loop._recover_verification_states(env)

    assert PlanState(plan_dir).get_current_phase() == "queued"
