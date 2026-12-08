"""The terminal checkpoint — what a failed verification loop leaves behind.

2026-12-08.  Three of the four ways a plan stops leave a pause
checkpoint behind: the operator's ``stop``, the server going down
(``shutdown_checkpoint``) and a strict HITL question running out of time
(``_write_hitl_pause_checkpoint``).  The fourth way — the verification
loop ENDING, with the plan routed to ``failed`` — left nothing at all.
Plan ``20261202-perpetual-mock-1`` walked that path on 2026-12-08 and
its ``plans/20261202-perpetual-mock-1/pause_state.json`` did not exist:
a plan that stopped with work unfinished had a directory that said
nothing about where it stopped, which tasks were in flight, or which
ones never ran.

What this file pins:

* a chain-ending FAILURE writes the checkpoint — kind, reason, round,
  and the two task lists (the same helper the operator's stop uses);
* a PASS writes nothing: there is no work left to resume, and a
  checkpoint there would send the next start looking for a round that
  is already finished;
* a MID-LOOP terminal writes nothing: the chain is still going, so the
  plan has not stopped;
* a checkpoint write that RAISES costs the record and nothing else —
  the plan still reaches its terminal state;
* one plan is stamped once per process;
* the new reason is NOT read as a shutdown.  The shutdown predicate
  tells "the server went down under this plan" from "the work died"
  BY THE REASON, so a terminal that borrowed the shutdown word would
  make a failed plan look like a crash — and the two want different
  recoveries.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

# ``server`` first: ``verification_loop`` imports it and ``server`` imports
# back, so importing the inner one first trips the cycle.
import server  # noqa: E402
import verification_loop as vl  # noqa: E402
import pause_state  # noqa: E402
import shutdown_checkpoint  # noqa: E402


# ---------------------------------------------------------------------------
# The world
# ---------------------------------------------------------------------------


@pytest.fixture
def hermetic(tmp_path, monkeypatch):
    """A server whose plans root and state store live under ``tmp_path``.

    Also clears the per-process "already stamped" set, so one test's
    terminal cannot make the next test's terminal look like a repeat.
    """
    plans_root = tmp_path / "plans"
    plans_root.mkdir()
    db_path = tmp_path / "state.db"
    monkeypatch.setattr(server, "PLANS_DIR", plans_root)
    monkeypatch.setattr(server, "_state_db_path", lambda *a, **k: db_path)
    vl.reset_terminal_checkpoint_state()
    yield server, vl, plans_root, db_path
    vl.reset_terminal_checkpoint_state()


def _seed_running_verification(
    db_path: Path,
    plan_id: str,
    plans_root: Path,
    *,
    round_n: int = 3,
    phase: str = "verification_running",
) -> Path:
    """Seed ``plan_routing`` + ``plan_verification`` mid-verification.

    The shape is the one
    ``backend/tests/unit/test_verification_terminal_state_machine.py``
    seeds — a routing row in the verification family and a
    ``plan_verification`` row whose round is the one in flight.
    """
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )
    from tests.fixtures.authority_harness import insert_plan_routing_row

    conn = open_db(db_path)
    try:
        migrate(conn)
        insert_plan_routing_row(
            conn,
            plan_id,
            replace=True,
            substage=None,
            current_phase=phase,
            version=0,
            completed_phases="[]",
            review_rounds="{}",
            flags="{}",
            verification=json.dumps(
                {"status": "running", "round": round_n, "max_rounds": 3,
                 "stop_reason": None}
            ),
            last_updated="2026-12-08T00:00:00",
            updated_at="2026-12-08T00:00:00Z",
        )
        conn.commit()
        repo = VerificationRepository(conn)
        repo.insert(plan_id, "running")
        repo.init_round(plan_id, round_n=round_n, max_rounds=3)
    finally:
        conn.close()

    plan_dir = plans_root / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    return plan_dir


def _write_tasks(plan_dir: Path) -> None:
    """Give the plan two tasks: one running, one never reached."""
    (plan_dir / "tasks.json").write_text(
        json.dumps(
            [
                {"id": "1", "status": "in_progress"},
                {"id": "2", "status": "pending"},
            ]
        ),
        encoding="utf-8",
    )


def _phase(db_path: Path, plan_id: str) -> Optional[str]:
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            "SELECT current_phase FROM plan_routing WHERE plan_id = ?", (plan_id,)
        ).fetchone()
    finally:
        conn.close()
    return None if row is None else row[0]


def _verification_status(db_path: Path, plan_id: str) -> Optional[str]:
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            "SELECT verification_status FROM plan_verification WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
    finally:
        conn.close()
    return None if row is None else row[0]


# ---------------------------------------------------------------------------
# 1. A failed terminal leaves the record
# ---------------------------------------------------------------------------


def test_a_failed_terminal_writes_the_pause_checkpoint(hermetic):
    """The plan stopped with work unfinished — so it says where it stopped.

    This is the whole point of the change: before it, this directory
    held no ``pause_state.json`` at all.
    """
    server, _vl, plans_root, db_path = hermetic
    plan_id = "p-terminal-checkpoint-failed"
    plan_dir = _seed_running_verification(db_path, plan_id, plans_root, round_n=3)
    _write_tasks(plan_dir)

    server._persist_verification_terminal(
        plan_id, "failed", "same_failure_repeated",
    )

    checkpoint = pause_state.read_pause_checkpoint(plan_dir)
    assert checkpoint is not None, (
        "a plan that stopped with work unfinished left no pause checkpoint — "
        "its directory says nothing about where it stopped"
    )
    assert checkpoint["kind"] == "verification"
    assert checkpoint["reason"] == vl.VERIFICATION_TERMINAL_STOP_REASON
    assert checkpoint["verification_round"] == 3, (
        "the checkpoint must name the round the terminal belongs to"
    )
    assert [t["task_id"] for t in checkpoint["interrupted_tasks"]] == ["1"], (
        "the task that was running when the loop ended is the interrupted one"
    )
    assert [t["task_id"] for t in checkpoint["unfinished_tasks"]] == ["1", "2"], (
        "both tasks were unfinished: one was running, one never ran"
    )


def test_the_terminal_checkpoint_records_the_real_project_dir(hermetic, monkeypatch):
    """The project directory is the plan's own — never an invented path."""
    server, _vl, plans_root, db_path = hermetic
    plan_id = "p-terminal-checkpoint-project-dir"
    plan_dir = _seed_running_verification(db_path, plan_id, plans_root)
    project_dir = plans_root.parent / "workspace"
    project_dir.mkdir()
    monkeypatch.setattr(
        server, "_get_project_dir", lambda _pid: project_dir,
    )

    server._persist_verification_terminal(plan_id, "failed", "max_rounds_reached")

    checkpoint = pause_state.read_pause_checkpoint(plan_dir)
    assert checkpoint is not None
    assert checkpoint["project_dir"] == str(project_dir)


def test_a_project_dir_that_cannot_be_read_records_none(hermetic, monkeypatch):
    """A plan whose project dir cannot be resolved records ``null``.

    Not a guessed path: a checkpoint that points a resume at the wrong
    directory is worse than one that points nowhere.
    """
    server, _vl, plans_root, db_path = hermetic
    plan_id = "p-terminal-checkpoint-no-project-dir"
    plan_dir = _seed_running_verification(db_path, plan_id, plans_root)

    def _boom(_pid):
        raise RuntimeError("no project dir for you")

    monkeypatch.setattr(server, "_get_project_dir", _boom)

    server._persist_verification_terminal(plan_id, "failed", "max_rounds_reached")

    checkpoint = pause_state.read_pause_checkpoint(plan_dir)
    assert checkpoint is not None
    assert checkpoint["project_dir"] is None


# ---------------------------------------------------------------------------
# 2. What must NOT be written
# ---------------------------------------------------------------------------


def test_a_passed_terminal_writes_no_checkpoint(hermetic):
    """A plan that passed owes nothing — there is no round to resume.

    A checkpoint here would send the next start looking for an
    interrupted round that is already finished.

    The CONTROL plan is what makes this test mean something: in the
    same process, and through the same writer, a failed plan DID get a
    checkpoint.  Without that control "no checkpoint" would also be
    what a writer that never ran produces — and the test would pass
    for the wrong reason.
    """
    server, _vl, plans_root, db_path = hermetic
    control_id = "p-terminal-checkpoint-control-failed"
    control_dir = _seed_running_verification(db_path, control_id, plans_root)
    passed_id = "p-terminal-checkpoint-passed"
    passed_dir = _seed_running_verification(
        db_path, passed_id, plans_root, round_n=2,
    )

    server._persist_verification_terminal(
        control_id, "failed", "max_rounds_reached",
    )
    server._persist_verification_terminal(passed_id, "passed", "")

    assert pause_state.read_pause_checkpoint(control_dir) is not None, (
        "the control plan got no checkpoint, so this test cannot tell "
        "'a pass writes nothing' from 'the writer never ran'"
    )
    assert not (passed_dir / pause_state.PAUSE_CHECKPOINT_FILENAME).exists(), (
        "a plan that PASSED must not leave a resume point"
    )


def test_a_mid_loop_terminal_writes_no_checkpoint(hermetic):
    """A mid-loop terminal does not stop the plan — so it records nothing.

    ``chain_ending=False`` says the executor subprocess is still in
    flight: the chain is still going, the plan has not stopped, and
    there is no interruption to describe.
    """
    server, _vl, plans_root, db_path = hermetic
    plan_id = "p-terminal-checkpoint-mid-loop"
    plan_dir = _seed_running_verification(db_path, plan_id, plans_root)

    server._persist_verification_terminal(
        plan_id, "failed", "no_repair_tasks", chain_ending=False,
    )

    assert not (plan_dir / pause_state.PAUSE_CHECKPOINT_FILENAME).exists(), (
        "a mid-loop terminal leaves the plan running; it stopped nowhere"
    )


# ---------------------------------------------------------------------------
# 3. The write must not be able to break the terminal
# ---------------------------------------------------------------------------


def test_a_raising_checkpoint_write_does_not_break_the_terminal(hermetic, monkeypatch):
    """A checkpoint that cannot be written costs the record, not the verdict.

    The terminal path is where the plan's verdict is decided; a file
    that cannot be written must not take the verdict with it.
    """
    server, _vl, plans_root, db_path = hermetic
    plan_id = "p-terminal-checkpoint-raises"
    plan_dir = _seed_running_verification(db_path, plan_id, plans_root)

    def _boom(*_args, **_kwargs):
        raise RuntimeError("the disk is on fire")

    monkeypatch.setattr(pause_state, "write_pause_checkpoint", _boom)

    server._persist_verification_terminal(plan_id, "failed", "max_rounds_reached")

    assert _verification_status(db_path, plan_id) == "failed", (
        "the verdict did not land: the checkpoint write broke the terminal"
    )
    assert _phase(db_path, plan_id) == "failed", (
        "the plan did not reach its terminal phase: the checkpoint write "
        "broke the terminal"
    )
    assert not (plan_dir / pause_state.PAUSE_CHECKPOINT_FILENAME).exists()


# ---------------------------------------------------------------------------
# 4. Once per plan per process
# ---------------------------------------------------------------------------


def test_a_repeated_terminal_writes_one_checkpoint(hermetic, monkeypatch):
    """A second terminal for the same plan does not stamp a second checkpoint.

    The first checkpoint's ``paused_at`` must not be overwritten by a
    later one — the same rule ``shutdown_checkpoint`` keeps for the same
    reason.
    """
    server, _vl, plans_root, db_path = hermetic
    plan_id = "p-terminal-checkpoint-twice"
    plan_dir = _seed_running_verification(db_path, plan_id, plans_root)

    calls: List[Dict[str, Any]] = []
    real_write = pause_state.write_pause_checkpoint

    def _counting_write(*args, **kwargs):
        calls.append(dict(kwargs))
        return real_write(*args, **kwargs)

    monkeypatch.setattr(pause_state, "write_pause_checkpoint", _counting_write)

    server._persist_verification_terminal(plan_id, "failed", "max_rounds_reached")
    first = pause_state.read_pause_checkpoint(plan_dir)
    server._persist_verification_terminal(plan_id, "failed", "max_rounds_reached")
    second = pause_state.read_pause_checkpoint(plan_dir)

    assert len(calls) == 1, (
        f"the terminal wrote {len(calls)} checkpoints for one plan; "
        "the second one overwrites the first one's paused_at"
    )
    assert first is not None and second is not None
    assert first["paused_at"] == second["paused_at"]


# ---------------------------------------------------------------------------
# 5. The reason is its own word
# ---------------------------------------------------------------------------


def test_the_terminal_reason_is_not_read_as_a_shutdown(hermetic):
    """The new reason must not be mistaken for "the server went down".

    ``shutdown_checkpoint.is_shutdown_interrupted`` tells "the server
    shut down under this plan" from "the work died" BY THE REASON.  A
    terminal that borrowed the shutdown word would make a failed plan
    look like a crash — and the two want different recoveries.

    The freshness check is deliberately given a stamp that PASSES it,
    so the reason word is the only thing that can make the predicate
    say no.
    """
    server, _vl, plans_root, db_path = hermetic
    plan_id = "p-terminal-checkpoint-reason"
    plan_dir = _seed_running_verification(db_path, plan_id, plans_root)

    server._persist_verification_terminal(plan_id, "failed", "max_rounds_reached")

    checkpoint = pause_state.read_pause_checkpoint(plan_dir)
    assert checkpoint is not None
    reason = checkpoint["reason"]
    assert reason != shutdown_checkpoint.SHUTDOWN_STOP_REASON, (
        "the terminal must not borrow the shutdown's word"
    )
    assert reason not in {"hitl_strict_timeout", "user_requested", "user_pause"}

    assert shutdown_checkpoint.is_shutdown_interrupted(
        plan_dir,
        kind="verification",
        run_started_at="2020-01-01T00:00:00+00:00",
    ) is False, (
        "a terminal checkpoint was read as a server shutdown"
    )


def test_the_terminal_reason_is_a_word_of_its_own():
    """The reason is a dedicated constant, not one borrowed from a sibling.

    The three existing checkpoint reasons each say something specific
    about WHO took the work away; this one says the verification loop
    ended, and it has to be a different word for the shutdown predicate
    to be able to tell them apart.
    """
    assert vl.VERIFICATION_TERMINAL_STOP_REASON == "verification_terminal"
    assert vl.VERIFICATION_TERMINAL_STOP_REASON != shutdown_checkpoint.SHUTDOWN_STOP_REASON
    assert vl.VERIFICATION_TERMINAL_STOP_REASON != "hitl_strict_timeout"


# ---------------------------------------------------------------------------
# 6. The criterion, stated once
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status,sqlite_status,expected",
    [
        ("failed", "failed", True),
        ("verification_failed", "failed", True),
        ("loop_stopped", "loop_stopped", True),
        ("verification_loop_stopped", "failed", True),
        ("passed", "passed", False),
        ("verification_passed", "failed", False),
    ],
)
def test_which_terminals_owe_work(status, sqlite_status, expected):
    """The rule that decides whether a terminal leaves a resume point.

    A failure owes work; a pass does not.  The spelling nobody knows
    falls back to the column's own word — the verdict the plan is
    actually routed to.
    """
    assert vl._terminal_needs_pause_checkpoint(status, sqlite_status) is expected
