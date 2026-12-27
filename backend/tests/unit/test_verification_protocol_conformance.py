"""Conformance: the model's prediction against the real functions and the
real persistence.

What this file is for
----------------------
F1-F6 stated the verification protocol as an explicit state machine and
checked it exhaustively.  That proves the protocol is coherent; it says
nothing about whether the CODE implements that protocol.

So here the two are put side by side.  For every decision the protocol
makes, the model's own transition function is run on the same facts the
production code is given, and the production code is asked the same
question -- through the real functions, against a real SQLite
``state.db`` and a real ``pause_state.json``.  The two answers have to
agree.

The dimension this file adds is exactly that agreement.  The behaviour of
the production code is already pinned by
``test_verification_shutdown_interruption.py``,
``test_verification_shutdown_recovery_requeues.py``,
``test_verification_auto_entry_round_resume.py`` and
``tests/unit/verification/test_round_scope_record.py``; nothing here
repeats those assertions.  What is new here is the **other side** of the
comparison: the model's answer, computed by the model's own code, next to
the real answer, read back out of the real database and the real files.

What is real here
-----------------
* the database is a real SQLite file, written through the real
  repository; the suite's own per-test database is the one every reader
  resolves (the ``PDT_STATE_DB_PATH`` redirect and the
  ``server._state_db_path`` patch agree on it);
* the checkpoint is a real ``pause_state.json``, written through the real
  writer;
* the recovery scan, the terminal writer, the shutdown-evidence readers,
  the start-round resolver and the round-scope recorder are the
  production functions, unmodified.

The only thing that is not real is the child PROCESS, and only where the
question is about an exit status.

How a disagreement is handled
------------------------------
A disagreement between the model and the code is a **failure**: the two
answers have to be the same answer, and the comparison is what says so.
There is no list of known differences any more -- every decision the two
sides make is compared, including the one where the code is deliberately
more conservative than a model with no notion of a stale row (a
``running`` row the startup scan leaves alone, because there is nothing
to rebuild it from).  That case is compared too, so the difference
cannot rot unnoticed.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple

import pytest

import server as server_mod
import verification_loop
from pause_state import PAUSE_CHECKPOINT_FILENAME, write_pause_checkpoint
from plan_state import PlanState
from routes import verification as routes_verification
from shutdown_checkpoint import SHUTDOWN_STOP_REASON

from . import _verification_protocol_model as vpm
from . import _verification_round_model as round_model


#: The plan this file works with.  A plan of its own, so nothing here
#: can touch a plan another test owns.
PLAN_ID = "20261223-conformance-plan-1"

#: The round the plan had reached when the server went down.
ROUND_N = 3

#: The crash terminal the racing writer stamped on the round.
CRASH_REASON = "post_repair_verification_crashed"


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A plan tree and a state database that belong to THIS test."""
    plans_root = tmp_path / "plans"
    plans_root.mkdir()
    db_path = tmp_path / "state.db"
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(db_path))
    monkeypatch.setattr(server_mod, "PLANS_DIR", plans_root)
    monkeypatch.setattr(server_mod, "_plan_dir", lambda pid: plans_root / pid)
    monkeypatch.setattr(server_mod, "_verification_state", {})
    monkeypatch.setattr(server_mod, "_verification_legacy_state", {})
    server_mod._reset_shutdown_flag()
    yield {
        "plans_root": plans_root,
        "db_path": db_path,
    }
    server_mod._reset_shutdown_flag()


def _plan_dir(env: Mapping[str, Any], plan_id: str) -> Path:
    """The plan's own directory, created on demand.

    One tree can hold several plans, and the recovery scan walks all of
    them -- so a case that needs two plans (a fresh checkpoint and a
    stale one, say) puts both in the same tree and lets one scan answer
    for both.
    """
    plan_dir = env["plans_root"] / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    return plan_dir


def _stamps(*, fresh: bool) -> Tuple[str, str]:
    """``(started_at, paused_at)`` for a run and the checkpoint that ended it.

    ``fresh=True`` is a checkpoint written during the run (the server went
    down under it); ``fresh=False`` is a checkpoint left over from an
    earlier run of the same plan, which says nothing about this one.
    """
    paused = datetime.now(timezone.utc)
    started = paused - timedelta(minutes=1) if fresh else paused + timedelta(minutes=1)
    return (
        started.astimezone().replace(tzinfo=None).isoformat(),
        paused.isoformat(),
    )


def _seed_row(
    db_path: Path,
    plan_id: str,
    status: str,
    *,
    started_at: str,
    stop_reason: Optional[str] = None,
    round_no: int = ROUND_N,
    runtime_state: Any = None,
    executor_state: Any = None,
) -> None:
    """A ``plan_verification`` row, written through the real repository.

    ``runtime_state`` defaults to ``None`` -- which is what the column
    holds for every plan in production, because nothing on the normal
    verification path writes it.
    """
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.routing_repository import RoutingRepository
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    conn = open_db(str(db_path))
    try:
        migrate(conn)
        if RoutingRepository(conn).current(plan_id) is None:
            RoutingRepository(conn).insert(plan_id, "verification_running")
        VerificationRepository(conn).insert(
            plan_id,
            status,
            round=round_no,
            max_rounds=5,
            verification_stop_reason=stop_reason,
            runtime_state=runtime_state,
            executor_state=executor_state,
            results={"status": status, "recorded_by": "_persist_verification_terminal"},
            started_at=started_at,
        )
    finally:
        conn.close()


def _row(db_path: Path, plan_id: str) -> Dict[str, Any]:
    """The plan's own ``plan_verification`` row, as the database sees it."""
    from state_machine.db.connection import open as open_db
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    conn = open_db(str(db_path))
    try:
        row = VerificationRepository(conn).current(plan_id)
    finally:
        conn.close()
    assert row is not None, "the plan's verification row must still be there"
    return row


def _phase(plan_dir: Path) -> str:
    """The plan's phase, as a reader of the plan would see it."""
    return PlanState(plan_dir).get_current_phase()


def _write_checkpoint(
    plan_dir: Path,
    *,
    kind: str = "verification",
    reason: str = SHUTDOWN_STOP_REASON,
    paused_at: str,
    round_no: Optional[int] = None,
) -> Dict[str, Any]:
    """Write the checkpoint the shutdown path would have written.

    It goes through the public writer -- which owns the schema version --
    and then rewrites the one field the test needs to pin.
    """
    document = dict(
        write_pause_checkpoint(plan_dir, kind=kind, reason=reason)
    )
    document["paused_at"] = paused_at
    if round_no is not None:
        document["verification_round"] = round_no
    (plan_dir / PAUSE_CHECKPOINT_FILENAME).write_text(
        json.dumps(document), encoding="utf-8"
    )
    return document


def _logical_stamps(started_at: str, paused_at: str) -> Tuple[int, int]:
    """The real stamps, as the model's logical clock sees them.

    The model compares ``paused_at >= run_started_at``; this maps the two
    real timestamps onto that comparison, so the model's "fresh" and the
    code's "fresh" are the same fact and not two opinions about it.
    """
    def _parse(text: str) -> Optional[datetime]:
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.astimezone()
        return parsed

    started, paused = _parse(started_at), _parse(paused_at)
    if started is None or paused is None:
        return (1, 0)
    return (1, 2 if paused >= started else 0)


def _model_state(**facts: Any) -> vpm.ModelState:
    """A model state that says the same thing as the real world does."""
    base: Dict[str, Any] = dict(
        phase="verification_running",
        verification_status="running",
        stop_reason=None,
        runtime_state_present=False,
        checkpoint=None,
        run_started_at=None,
        boot_state=vpm.BOOT_DOWN,
        memory_state_rebuilt=False,
        worker=vpm.WORKER_IDLE,
        shutdown_flag=False,
        verification_shutdown_mark=False,
        operator_cancel=False,
        now=0,
    )
    base.update(facts)
    return vpm.ModelState(**base)


def _model_apply(state: vpm.ModelState, action: str) -> Optional[vpm.ModelState]:
    """The model's own successor for one action, or ``None``."""
    for name, successor in vpm.Model().successors(state):
        if name == action:
            return successor
    return None


def _model_boot_prediction(
    *,
    phase: str,
    status: str,
    stop_reason: Optional[str],
    checkpoint: Optional[vpm.Checkpoint],
    run_started_at: Optional[int],
    runtime_state_present: bool = False,
) -> Dict[str, Any]:
    """What the model says the startup scan does to this plan."""
    after = _model_apply(
        _model_state(
            phase=phase,
            verification_status=status,
            stop_reason=stop_reason,
            checkpoint=checkpoint,
            run_started_at=run_started_at,
            runtime_state_present=runtime_state_present,
        ),
        "boot_recover_scan",
    )
    assert after is not None, "the model has no boot_recover_scan transition"
    return {
        "phase": after.phase,
        "status": after.verification_status,
        "stop_reason": after.stop_reason,
        "rebuilt": after.memory_state_rebuilt,
    }


def _real_boot_outcome(env: Mapping[str, Any], plan_id: str) -> Dict[str, Any]:
    """What the real startup scan does to this plan.

    The scan walks the WHOLE tree, so every plan in it is answered by the
    same call.
    """
    server_mod._recover_verification_states(env["plans_root"])
    row = _row(env["db_path"], plan_id)
    return {
        "phase": _phase(_plan_dir(env, plan_id)),
        "status": row["verification_status"],
        "stop_reason": row["verification_stop_reason"],
        "rebuilt": plan_id in server_mod._verification_legacy_state,
    }


def _model_shutdown_evidence(state: vpm.ModelState) -> bool:
    """The model's answer to "did the server's own shutdown end this round?".

    Two proofs, either one enough: the in-process per-plan mark, and the
    fresh verification checkpoint on disk.  The model spells the second
    one :attr:`durable_shutdown_evidence`; the first one is the mark the
    shutdown left on the plan's own record.

    This is the WORKER-EXIT side's question, and it is a different
    question from the one the terminal writer asks: the writer reads the
    durable evidence only (see
    :attr:`vpm.ModelState.durable_shutdown_evidence`).
    """
    return bool(
        state.verification_shutdown_mark
        or state.durable_shutdown_evidence
    )


def _real_evidence(env: Mapping[str, Any], plan_id: str) -> Dict[str, Any]:
    """What the real readers say about this plan's shutdown evidence."""
    plan_dir = _plan_dir(env, plan_id)
    return {
        "has_checkpoint": verification_loop._has_shutdown_checkpoint(plan_dir),
        "evidence": verification_loop._verification_shutdown_evidence(
            plan_id, plan_dir
        ),
        "round_was_interrupted": routes_verification._round_was_interrupted_by_shutdown(
            plan_id, plan_dir
        ),
    }


# ---------------------------------------------------------------------------
# 1. The startup recovery -- the model's boot action against the real scan
# ---------------------------------------------------------------------------

#: The cases the boot recovery is confronted with.  ``fresh`` says whether
#: the checkpoint was written during the run it claims to have ended.
_BOOT_CASES: Dict[str, Dict[str, Any]] = {
    "a_fresh_shutdown_checkpoint_requeues_the_crash_terminal": {
        "status": "failed",
        "stop_reason": CRASH_REASON,
        "kind": "verification",
        "reason": SHUTDOWN_STOP_REASON,
        "fresh": True,
    },
    "a_fresh_shutdown_checkpoint_requeues_a_running_round": {
        "status": "running",
        "stop_reason": None,
        "kind": "verification",
        "reason": SHUTDOWN_STOP_REASON,
        "fresh": True,
    },
    "a_stale_checkpoint_leaves_the_plan_alone": {
        "status": "failed",
        "stop_reason": CRASH_REASON,
        "kind": "verification",
        "reason": SHUTDOWN_STOP_REASON,
        "fresh": False,
    },
    "a_stale_checkpoint_leaves_a_running_row_alone": {
        "status": "running",
        "stop_reason": None,
        "kind": "verification",
        "reason": SHUTDOWN_STOP_REASON,
        "fresh": False,
    },
    "a_checkpoint_of_another_reason_leaves_the_plan_alone": {
        "status": "failed",
        "stop_reason": CRASH_REASON,
        "kind": "verification",
        "reason": "user_stopped",
        "fresh": True,
    },
    "a_checkpoint_of_another_kind_leaves_the_plan_alone": {
        "status": "failed",
        "stop_reason": CRASH_REASON,
        "kind": "execution",
        "reason": SHUTDOWN_STOP_REASON,
        "fresh": True,
    },
    "no_checkpoint_leaves_the_plan_alone": {
        "status": "failed",
        "stop_reason": CRASH_REASON,
        "kind": None,
        "reason": SHUTDOWN_STOP_REASON,
        "fresh": True,
    },
    "a_finished_round_leaves_the_plan_alone": {
        "status": "passed",
        "stop_reason": None,
        "kind": "verification",
        "reason": SHUTDOWN_STOP_REASON,
        "fresh": True,
    },
}


def _plant_the_case(
    env: Mapping[str, Any], plan_id: str, spec: Mapping[str, Any]
) -> Tuple[str, Optional[vpm.Checkpoint], int]:
    """Put one case's row and checkpoint on disk.

    Returns the model's view of the same facts, so the two sides are
    handed the same world.
    """
    started_at, paused_at = _stamps(fresh=spec["fresh"])
    _seed_row(
        env["db_path"],
        plan_id,
        spec["status"],
        started_at=started_at,
        stop_reason=spec["stop_reason"],
    )
    model_checkpoint = None
    run_stamp, paused_stamp = _logical_stamps(started_at, paused_at)
    if spec["kind"] is not None:
        _write_checkpoint(
            _plan_dir(env, plan_id),
            kind=spec["kind"],
            reason=spec["reason"],
            paused_at=paused_at,
        )
        model_checkpoint = vpm.Checkpoint(
            kind=spec["kind"],
            reason=spec["reason"],
            paused_at=paused_stamp,
        )
    return started_at, model_checkpoint, run_stamp


@pytest.mark.parametrize("case", sorted(_BOOT_CASES))
def test_the_startup_recovery_agrees_with_the_model(env, case):
    """The model's boot action and the real scan reach the same state.

    This is the confrontation the file exists for: the model computes
    what the startup scan does to a plan in this shape, the real scan
    does it to a real plan with a real row and a real checkpoint, and the
    two answers have to be the same answer.
    """
    spec = _BOOT_CASES[case]
    _started_at, model_checkpoint, run_stamp = _plant_the_case(
        env, PLAN_ID, spec
    )

    prediction = _model_boot_prediction(
        phase="verification_running",
        status=spec["status"],
        stop_reason=spec["stop_reason"],
        checkpoint=model_checkpoint,
        run_started_at=run_stamp,
    )
    real = _real_boot_outcome(env, PLAN_ID)

    assert real == prediction, (
        "the model and the code disagree about the startup recovery in the "
        "case %r:\n  model: %r\n  code:  %r" % (case, prediction, real)
    )


def test_the_checkpoint_is_what_decides_the_requeue(env):
    """The negative control for the confrontation above: the difference is
    the checkpoint, and nothing else.

    Two plans in one tree, one scan, the same row in both -- the only
    difference is whether the checkpoint is fresh.  If the two outcomes
    were the same, the comparison above would be proving nothing.
    """
    fresh_id = PLAN_ID + "-fresh"
    stale_id = PLAN_ID + "-stale"
    _plant_the_case(
        env, fresh_id,
        _BOOT_CASES["a_fresh_shutdown_checkpoint_requeues_the_crash_terminal"],
    )
    _plant_the_case(
        env, stale_id,
        _BOOT_CASES["a_stale_checkpoint_leaves_the_plan_alone"],
    )

    fresh_outcome = _real_boot_outcome(env, fresh_id)
    stale_outcome = _real_boot_outcome(env, stale_id)

    assert fresh_outcome["phase"] == "queued", (
        "a fresh shutdown checkpoint has to requeue the plan; got %r"
        % (fresh_outcome,)
    )
    assert fresh_outcome["status"] == "pending", (
        "the erroneous crash terminal has to go with the requeue; got %r"
        % (fresh_outcome,)
    )
    assert stale_outcome["phase"] != "queued", (
        "a stale checkpoint must not requeue the plan; got %r"
        % (stale_outcome,)
    )
    assert stale_outcome["status"] == "failed", (
        "a stale checkpoint must leave the verdict alone; got %r"
        % (stale_outcome,)
    )


# ---------------------------------------------------------------------------
# 2. The shutdown evidence -- the model's shutdown facts against the readers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case", sorted(_BOOT_CASES))
def test_the_shutdown_evidence_agrees_with_the_model(env, case):
    """The real readers and the model read the same evidence the same way.

    The model's two facts -- "is this a verification checkpoint written by
    a shutdown" and "is it fresh" -- are the real readers' two halves:
    ``_has_shutdown_checkpoint`` reads the first, and the freshness is
    what the second half of the evidence turns on.
    """
    spec = _BOOT_CASES[case]
    started_at, model_checkpoint, run_stamp = _plant_the_case(
        env, PLAN_ID, spec
    )

    # The in-memory round the writer judges a dead worker against: it
    # carries the run's start stamp, which is where the production
    # readers get the freshness from.
    server_mod._verification_legacy_state[PLAN_ID] = {
        "verification_status": spec["status"],
        "verification_round": ROUND_N,
        "started_at": started_at,
    }

    state = _model_state(
        verification_status=spec["status"],
        checkpoint=model_checkpoint,
        run_started_at=run_stamp,
    )
    real = _real_evidence(env, PLAN_ID)

    assert real["has_checkpoint"] == state.checkpoint_is_verification_shutdown, (
        "the model and the code disagree about whether this plan carries a "
        "shutdown checkpoint (case %r):\n  model: %r\n  code:  %r"
        % (case, state.checkpoint_is_verification_shutdown, real["has_checkpoint"])
    )
    assert real["evidence"] == _model_shutdown_evidence(state), (
        "the model and the code disagree about the shutdown evidence (case "
        "%r):\n  model: %r\n  code:  %r"
        % (case, _model_shutdown_evidence(state), real["evidence"])
    )
    assert real["round_was_interrupted"] == real["evidence"], (
        "the two real readers answer the same question differently (case "
        "%r): %r" % (case, real)
    )


def test_the_in_process_mark_is_about_this_plan_only(env):
    """The negative control for the evidence: the mark is per plan.

    The model's shutdown fact is a pair -- the process-level flag AND the
    per-plan mark.  The code's is the same pair.  A plan the shutdown
    never touched is not excused by the flag, and neither model nor code
    may excuse it.
    """
    server_mod._verification_legacy_state[PLAN_ID] = {
        "verification_status": "running",
        "verification_round": ROUND_N,
    }
    server_mod._verification_legacy_state["another-plan"] = {
        "verification_status": "pending",
    }
    server_mod._begin_shutdown()

    assert server_mod._verification_shutdown_interrupted(PLAN_ID) is True
    assert server_mod._verification_shutdown_interrupted("another-plan") is False

    assert _model_state(
        shutdown_flag=True, verification_shutdown_mark=True,
    ).shutdown_evidence is True
    assert _model_state(shutdown_flag=True).shutdown_evidence is False
    assert _model_state(verification_shutdown_mark=True).shutdown_evidence is False


# ---------------------------------------------------------------------------
# 3. The crash writer -- the model's terminal against the real terminal writer
# ---------------------------------------------------------------------------


def _real_crash_terminal(env: Mapping[str, Any], plan_id: str) -> bool:
    """Ask the real terminal writer for the crash verdict and read the row.

    The writer under test is the production one, against the real
    database: whatever it refuses is not in the row, and whatever it
    writes is.
    """
    server_mod._record_verification_terminal(plan_id, "failed", CRASH_REASON)
    row = _row(env["db_path"], plan_id)
    return bool(
        row["verification_status"] == "failed"
        and row["verification_stop_reason"] == CRASH_REASON
    )


def _model_crash_terminal(state: vpm.ModelState) -> bool:
    """Does the model's terminal writer write the crash verdict?"""
    after = _model_apply(state, "crash_verdict_writer")
    assert after is not None, "the model has no crash_verdict_writer transition"
    return after.has_crash_terminal


def test_the_shutdown_interrupted_round_gets_no_crash_terminal(env):
    """The incident's own shape: the shutdown ended the round.

    The model's writer refuses (the per-plan mark holds), and the real
    writer refuses (the fresh checkpoint proves it).  Both have to say
    "no crash terminal", because the round never said anything about the
    product.
    """
    started_at, paused_at = _stamps(fresh=True)
    _seed_row(env["db_path"], PLAN_ID, "running", started_at=started_at)
    _write_checkpoint(_plan_dir(env, PLAN_ID), paused_at=paused_at)
    server_mod._verification_legacy_state[PLAN_ID] = {
        "verification_status": "running",
        "verification_round": ROUND_N,
        "started_at": started_at,
    }
    server_mod._begin_shutdown()

    model_state = _model_state(
        verification_status="running",
        checkpoint=vpm.Checkpoint(
            kind=vpm.VERIFICATION_CHECKPOINT_KIND,
            reason=vpm.SHUTDOWN_STOP_REASON,
            paused_at=2,
        ),
        run_started_at=1,
        shutdown_flag=True,
        verification_shutdown_mark=True,
        worker=vpm.WORKER_EXITED_SHUTDOWN,
    )

    assert _real_crash_terminal(env, PLAN_ID) is False, (
        "the real writer wrote the crash verdict over a round the server "
        "took down with it"
    )
    assert _model_crash_terminal(model_state) is False, (
        "the model wrote the crash verdict over a round the server took "
        "down with it"
    )


def test_a_genuine_crash_still_gets_the_crash_terminal(env):
    """The negative control: a crash that nothing excuses is still a crash.

    Neither model nor code may swallow it -- that is what keeps the
    shutdown handling from turning every broken plan into a plan that
    never says anything again.
    """
    started_at, _paused_at = _stamps(fresh=True)
    _seed_row(env["db_path"], PLAN_ID, "running", started_at=started_at)

    model_state = _model_state(
        verification_status="running",
        run_started_at=1,
        worker=vpm.WORKER_EXITED_CRASH,
    )

    assert _real_crash_terminal(env, PLAN_ID) is True, (
        "the real writer dropped the crash verdict of a genuine crash"
    )
    assert _model_crash_terminal(model_state) is True, (
        "the model dropped the crash verdict of a genuine crash"
    )


# ---------------------------------------------------------------------------
# 4. The round a start runs -- the model's round decision against the real one
# ---------------------------------------------------------------------------

#: ``(name, row, checkpoint)`` -- the decisions the start-round resolver
#: is confronted with.  The row is what the repository holds; the
#: checkpoint is what the plan's directory holds.
_ROUND_CASES: Dict[str, Dict[str, Any]] = {
    "the_interrupted_round_is_resumed": {
        "row": {"round": 3, "verification_status": "running"},
        "checkpoint": {
            "kind": "verification",
            "reason": "server_shutdown",
            "verification_round": 3,
        },
    },
    "a_running_row_is_resumed_even_without_a_checkpoint": {
        "row": {"round": 3, "verification_status": "running"},
        "checkpoint": None,
    },
    "a_parked_row_is_resumed": {
        "row": {"round": 3, "verification_status": "waiting_for_quota"},
        "checkpoint": None,
    },
    "a_stopped_loop_is_resumed": {
        "row": {"round": 3, "verification_status": "loop_stopped"},
        "checkpoint": None,
    },
    "a_checkpoint_names_the_round_when_the_row_does_not": {
        "row": {"round": 0, "verification_status": "not_started"},
        "checkpoint": {
            "kind": "verification",
            "reason": "user_requested",
            "verification_round": 3,
        },
    },
    "a_finished_round_is_followed_by_the_next_one": {
        "row": {"round": 3, "verification_status": "passed"},
        "checkpoint": None,
    },
    "a_new_plan_starts_at_round_one": {
        "row": {"round": 0, "verification_status": "not_started"},
        "checkpoint": None,
    },
    "a_handed_back_round_is_not_reopened": {
        "row": {
            "round": 2,
            "verification_status": "failed",
            "executor_state": {
                "released_rounds": [{"round": 3, "reason": "blocked"}]
            },
        },
        "checkpoint": {
            "kind": "verification",
            "reason": "server_shutdown",
            "verification_round": 3,
        },
    },
    "a_malformed_ledger_reads_as_nothing_handed_back": {
        "row": {
            "round": 2,
            "verification_status": "failed",
            "executor_state": {"released_rounds": "not-a-list"},
        },
        "checkpoint": {
            "kind": "verification",
            "reason": "server_shutdown",
            "verification_round": 3,
        },
    },
    "a_checkpoint_that_names_no_round_is_an_interruption_trace": {
        "row": {"round": 3, "verification_status": "failed"},
        "checkpoint": {
            "kind": "verification",
            "reason": "user_requested",
        },
    },
}


@pytest.mark.parametrize("case", sorted(_ROUND_CASES))
def test_the_start_round_agrees_with_the_model(env, case):
    """The model's round decision and the real one answer the same question.

    Both are given the SAME inputs -- the row the repository holds and
    the checkpoint the plan's directory holds -- so the comparison is
    about the rule, not about the reading of the facts.
    """
    spec = _ROUND_CASES[case]
    started_at, paused_at = _stamps(fresh=True)
    _seed_row(
        env["db_path"], PLAN_ID, spec["row"]["verification_status"],
        started_at=started_at,
        stop_reason=spec["row"].get("verification_stop_reason"),
        round_no=spec["row"].get("round", 0),
        executor_state=spec["row"].get("executor_state"),
    )
    checkpoint = spec["checkpoint"]
    if checkpoint is not None:
        _write_checkpoint(
            _plan_dir(env, PLAN_ID),
            kind=checkpoint.get("kind", "verification"),
            reason=checkpoint.get("reason", "user_requested"),
            paused_at=paused_at,
            round_no=checkpoint.get("verification_round"),
        )

    # The two readers under test, and the model, all read the same facts.
    row = verification_loop._read_verification_record(PLAN_ID)
    real_checkpoint = routes_verification._read_verification_checkpoint(
        _plan_dir(env, PLAN_ID)
    )

    real = verification_loop._resolve_auto_start_round(
        PLAN_ID, _plan_dir(env, PLAN_ID)
    )
    predicted = round_model.resolve_start_round(row, real_checkpoint)

    assert tuple(real) == tuple(predicted), (
        "the model and the code disagree about the round this start runs "
        "(case %r):\n  model: %r\n  code:  %r" % (case, predicted, real)
    )


def test_the_interrupted_round_is_not_restarted_at_one(env):
    """The negative control for the round decision: the two answers differ.

    The interrupted round 3 is resumed as round 3; the finished round 3 is
    followed by round 4.  If both were the same, the comparison above
    would be proving nothing.
    """
    interrupted_id = PLAN_ID + "-interrupted"
    finished_id = PLAN_ID + "-finished"

    started_at, paused_at = _stamps(fresh=True)
    _seed_row(
        env["db_path"], interrupted_id, "running",
        started_at=started_at, round_no=ROUND_N,
    )
    _write_checkpoint(
        _plan_dir(env, interrupted_id), paused_at=paused_at, round_no=ROUND_N,
    )
    started_at, paused_at = _stamps(fresh=True)
    _seed_row(
        env["db_path"], finished_id, "passed",
        started_at=started_at, round_no=ROUND_N,
    )

    interrupted = verification_loop._resolve_auto_start_round(
        interrupted_id, _plan_dir(env, interrupted_id)
    )
    finished = verification_loop._resolve_auto_start_round(
        finished_id, _plan_dir(env, finished_id)
    )

    assert interrupted == (ROUND_N, True), (
        "the interrupted round 3 has to be resumed as round 3, not restarted "
        "as round 1; got %r" % (interrupted,)
    )
    assert finished == (ROUND_N + 1, False), (
        "a finished round has to be followed by the next one; got %r"
        % (finished,)
    )


# ---------------------------------------------------------------------------
# 5. The round scope -- the model's baseline against the real recorder
# ---------------------------------------------------------------------------

#: ``(name, the rounds already on disk, the round being recorded, an
#: explicit baseline given?)`` -- the baseline decisions the recorder is
#: confronted with.  ``rounds`` maps a round number to its ``head_sha``.
#:
#: The baseline is decided over round **INSTANCES**: the instances are
#: handed out in the order the rounds ran, so "the previous round" is the
#: instance right before this one -- whatever its round number says.  The
#: case named ``a_lower_round_number_does_not_make_an_older_instance_the_baseline``
#: is the one that says so: round 4 ran before round 3, so round 4's commit
#: is round 3's baseline, even though 4 > 3.
_SCOPE_CASES: Dict[str, Dict[str, Any]] = {
    "the_previous_instance_is_the_baseline": {
        "rounds": {1: "sha-1", 2: "sha-2"},
        "number": 3,
        "explicit": None,
    },
    "a_lower_round_number_does_not_make_an_older_instance_the_baseline": {
        "rounds": {1: "sha-1", 4: "sha-4"},
        "number": 3,
        "explicit": None,
    },
    "a_previous_instance_without_a_head_falls_back_to_the_nearest_known_head": {
        "rounds": {1: "sha-1", 2: None},
        "number": 3,
        "explicit": None,
    },
    "nothing_known_leaves_the_baseline_unknown": {
        "rounds": {},
        "number": 3,
        "explicit": None,
    },
    "an_explicit_baseline_wins": {
        "rounds": {1: "sha-1", 2: "sha-2"},
        "number": 3,
        "explicit": "sha-explicit",
    },
}


@pytest.mark.parametrize("case", sorted(_SCOPE_CASES))
def test_the_round_scope_baseline_agrees_with_the_model(tmp_path, case):
    """The model's baseline rule and the real recorder choose the same
    baseline.

    The baseline of a round is the commit its change set is computed
    against: the round that cannot compute one re-runs in full, so
    choosing the wrong baseline is not a cosmetic difference.
    """
    spec = _SCOPE_CASES[case]
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()

    from verification_round_scope import (
        load_round_instances,
        record_round_scope,
    )

    for number, head in spec["rounds"].items():
        record_round_scope(
            plan_dir, number,
            head_sha=head,
            prev_head_sha=("sha-%d" % number) if head else None,
        )

    # The instances as they stand **before** the round being recorded takes
    # its own -- that is the table the recorder's decision is made against.
    instances = load_round_instances(plan_dir)
    current_instance = (max(instances) if instances else 0) + 1
    predicted = round_model.baseline_for_instance(
        instances, current_instance, spec["explicit"],
    )

    record_round_scope(
        plan_dir, spec["number"],
        head_sha="sha-new",
        prev_head_sha=spec["explicit"],
    )

    from verification_round_scope import load_round_scope

    recorded = load_round_scope(plan_dir, spec["number"])
    assert recorded is not None
    assert recorded.get("prev_head_sha") == predicted, (
        "the model and the code disagree about the baseline of round %r "
        "(case %r):\n  model: %r\n  code:  %r"
        % (spec["number"], case, predicted, recorded.get("prev_head_sha"))
    )


def test_the_round_numbered_baseline_reader_is_gone(tmp_path):
    """The round-numbered baseline reader no longer exists.

    A round number is not an identity -- the counter is reset, and the same
    number then names two different rounds.  A reader that picks a
    baseline by round number therefore picks another round's tree, and a
    baseline picked that way is not checked for lineage at all: the change
    set computed against it is the difference between two unrelated trees,
    which is every file in the repository.

    The reader is gone rather than guarded, because nothing called it and
    its only remaining reader would have been a second, divergent answer
    to "which commit is this round's change set computed against?".
    """
    import verification_round_scope

    assert not hasattr(verification_round_scope, "nearest_known_head"), (
        "the round-numbered baseline reader is back; a round number is not "
        "an identity"
    )
    assert "nearest_known_head" not in verification_round_scope.__all__

    # The instance-ordered reader is the one that answers the question.
    from verification_round_scope import (
        load_round_instances,
        nearest_known_instance_head,
        record_round_scope,
    )

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    record_round_scope(plan_dir, 1, head_sha="sha-1")
    record_round_scope(plan_dir, 2, head_sha=None, prev_head_sha="sha-0")
    record_round_scope(plan_dir, 4, head_sha="sha-4")

    instances = load_round_instances(plan_dir)
    assert sorted(instances) == [1, 2, 3], (
        "the real table does not hold the instances that were written: %r"
        % (instances,)
    )
    # The negative control: instance 2 knows a BASELINE but not its own
    # commit, so it is not a known head.  The answer for instance 3 comes
    # from instance 1 -- and never from instance 2's baseline.
    assert nearest_known_instance_head(instances, 3) == "sha-1", (
        "the reader answered with an instance that does not know its own "
        "commit"
    )
    assert "sha-0" not in (nearest_known_instance_head(instances, 3),)


def test_the_round_scope_record_is_the_one_the_model_describes(tmp_path):
    """The record itself: the fields the model says a round carries, and
    no others.

    A round whose record carries a field the model does not know about is
    a record whose meaning has grown without the model noticing.
    """
    from verification_round_scope import (
        load_round_scope,
        load_round_scopes,
        record_round_scope,
    )

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    record_round_scope(plan_dir, 1, head_sha="sha-1")
    record_round_scope(
        plan_dir, 2, head_sha="sha-2", changed=["a.py", "b.py"],
    )

    predicted = round_model.round_entry(
        2, "sha-2",
        round_model.baseline_for_instance({"1": {"head_sha": "sha-1"}}, 2),
        ["a.py", "b.py"],
    )
    recorded = load_round_scope(plan_dir, 2)
    assert recorded == predicted, (
        "the model and the code disagree about the record of round 2:\n"
        "  model: %r\n  code:  %r" % (predicted, recorded)
    )

    # Every round is readable, and each one is readable on its own: no
    # cross-round fallback, or a missing round would be answered with
    # another round's change set.
    assert sorted(load_round_scopes(plan_dir)) == [1, 2]
    assert load_round_scope(plan_dir, 3) is None


def test_a_rewrite_keeps_the_baseline_the_round_already_has(tmp_path):
    """The negative control for the baseline: the two answers differ.

    A round that already knows its baseline keeps it when it is written
    again without one -- a rewrite must not turn a computable change set
    back into "unknown".  A round written with an explicit baseline gets
    that one instead.

    **Only a verified baseline is kept.**  A baseline nobody checked may be
    another tree entirely (the round-numbered ledger used to carry those,
    and the migration copied them across); keeping it is how one wrong
    baseline survives every later round.
    """
    from verification_round_scope import load_round_scope, record_round_scope

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    record_round_scope(plan_dir, 1, head_sha="sha-1")
    record_round_scope(
        plan_dir, 2, head_sha="sha-2", prev_head_sha="sha-1",
        lineage="verified",
    )

    # Written again, with no baseline of its own: the one it had stays.
    record_round_scope(plan_dir, 2, head_sha="sha-2-again")
    kept = load_round_scope(plan_dir, 2)
    assert kept["prev_head_sha"] == "sha-1", (
        "a rewrite dropped the baseline the round already had: %r" % (kept,)
    )

    # Written with an explicit baseline: that one wins.
    record_round_scope(
        plan_dir, 2, head_sha="sha-2-third", prev_head_sha="sha-explicit",
    )
    explicit = load_round_scope(plan_dir, 2)
    assert explicit["prev_head_sha"] == "sha-explicit"

    # An UNVERIFIED baseline is not kept: it may be another tree, and the
    # whole point of the lineage status is that an unchecked baseline is
    # not trusted.
    record_round_scope(
        plan_dir, 3, head_sha="sha-3", prev_head_sha="sha-unverified",
        lineage="unverified",
    )
    record_round_scope(plan_dir, 3, head_sha="sha-3-again")
    unchecked = load_round_scope(plan_dir, 3)
    assert unchecked.get("prev_head_sha") != "sha-unverified", (
        "an unverified baseline survived a rewrite: %r" % (unchecked,)
    )


# ---------------------------------------------------------------------------
# 6. The divergences between the model and the code
# ---------------------------------------------------------------------------


def test_the_startup_recovery_leaves_a_stale_row_alone_on_both_sides(env):
    """The conservative half of the startup scan, on both sides.

    A row that says ``running`` while the plan carries no runtime state
    and no shutdown checkpoint is a STALE row: a row that says "running"
    while the plan is doing something else.  The code leaves it alone on
    purpose -- it is not a live round -- and the model says the same
    thing.

    Both answers are the same answer, and both are "not rebuilt": the
    model does not rebuild a round it has nothing to rebuild it from,
    and the code does not either.
    """
    started_at, _paused_at = _stamps(fresh=True)
    _seed_row(env["db_path"], PLAN_ID, "running", started_at=started_at)
    # No checkpoint, and no runtime state: the code's conservative half.
    real = _real_boot_outcome(env, PLAN_ID)

    prediction = _model_boot_prediction(
        phase="verification_running",
        status="running",
        stop_reason=None,
        checkpoint=None,
        run_started_at=1,
    )

    assert prediction["rebuilt"] is real["rebuilt"] is False, (
        "the model and the code disagree about the in-memory rebuild: "
        "\n  model: %r\n  code:  %r" % (prediction, real)
    )
    assert real["phase"] == prediction["phase"] == "verification_running"


def test_the_crash_writer_reads_the_same_evidence_on_both_sides(env):
    """The terminal writer's evidence, read the same way on both sides.

    The writer asks one question -- "did the server's own shutdown end
    this round?" -- and the evidence it accepts is the DURABLE one: the
    fresh verification shutdown checkpoint on disk.  The in-process
    per-plan mark is not part of that refusal: it dies with the process,
    while the write it guards outlives it.

    The two corners say the same thing on both sides:

    * an UNMARKED plan with a FRESH checkpoint: the checkpoint proves
      the interruption, so both sides refuse to write;
    * a MARKED plan with a STALE checkpoint: the checkpoint cannot prove
      it, and the mark is not the evidence this writer reads, so both
      sides write.
    """
    fresh_id = PLAN_ID + "-fresh"
    stale_id = PLAN_ID + "-stale"

    # -- corner one: no mark, a fresh checkpoint -------------------------
    started_at, paused_at = _stamps(fresh=True)
    _seed_row(env["db_path"], fresh_id, "running", started_at=started_at)
    _write_checkpoint(_plan_dir(env, fresh_id), paused_at=paused_at)

    real_fresh = _real_crash_terminal(env, fresh_id)
    model_fresh = _model_crash_terminal(
        _model_state(
            verification_status="running",
            checkpoint=vpm.Checkpoint(
                kind=vpm.VERIFICATION_CHECKPOINT_KIND,
                reason=vpm.SHUTDOWN_STOP_REASON,
                paused_at=2,
            ),
            run_started_at=1,
            shutdown_flag=True,
            verification_shutdown_mark=False,
            worker=vpm.WORKER_EXITED_SHUTDOWN,
        )
    )

    assert real_fresh is False, (
        "the real writer wrote the crash verdict over a round a fresh "
        "shutdown checkpoint proves was interrupted"
    )
    assert model_fresh is False, (
        "the model wrote the crash verdict over a round a fresh shutdown "
        "checkpoint proves was interrupted"
    )
    assert model_fresh == real_fresh

    # -- corner two: the mark, a stale checkpoint ------------------------
    started_at, paused_at = _stamps(fresh=False)
    _seed_row(env["db_path"], stale_id, "running", started_at=started_at)
    _write_checkpoint(_plan_dir(env, stale_id), paused_at=paused_at)
    server_mod._verification_legacy_state[stale_id] = {
        "verification_status": "running",
        "verification_round": ROUND_N,
        "started_at": started_at,
    }
    server_mod._begin_shutdown()

    real_stale = _real_crash_terminal(env, stale_id)
    model_stale = _model_crash_terminal(
        _model_state(
            verification_status="running",
            checkpoint=vpm.Checkpoint(
                kind=vpm.VERIFICATION_CHECKPOINT_KIND,
                reason=vpm.SHUTDOWN_STOP_REASON,
                paused_at=0,
            ),
            run_started_at=1,
            shutdown_flag=True,
            verification_shutdown_mark=True,
            worker=vpm.WORKER_EXITED_SHUTDOWN,
        )
    )

    assert real_stale is True, (
        "the real writer dropped the crash verdict of a round whose "
        "checkpoint cannot prove the interruption"
    )
    assert model_stale is True, (
        "the model dropped the crash verdict of a round whose checkpoint "
        "cannot prove the interruption"
    )
    assert model_stale == real_stale
