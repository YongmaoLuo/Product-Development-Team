"""The watchdog must not conclude a round the parent is waiting for (2026-12-16).

Live incident
-------------
Plan ``20261210-pdt-generation-groun``, verification round 1, 2026-12-16.
Every time below is local, and every one of them is in the production log:

* **12:05:15** — the auto-loop started the round and dispatched it to a
  child process.  The parent CLAIMED the round
  (``server._claim_verification_round``): that claim is the word that says
  "the parent is waiting for this round and judges it itself".
* **13:04:44** — the child exited (0).  The parent was still asleep in its
  wait.
* **13:06:00** — the watchdog reaped the round anyway.  The ending it wrote
  came from a report nobody had judged: ``verification_status=failed``, and
  the generation was retired (15 → 16).
* **13:31:58** — the parent woke up, read the child's exit, and carried on
  with the failed-round handling — on the ALREADY-RETIRED generation 15.
* **13:46:28** — the repair dispatch was refused as stale (the generation
  had moved on).  The refusal left ``outcome`` untouched, so the outcome
  was still TERMINAL.
* **13:46:29** — ``_settle_phase_after_verification_loop`` read that
  terminal outcome, saw the phase was ``executing``, and stamped the plan
  ``completed``.

The plan ended with ``phase=completed``, ``verification_status=failed`` and
two repair tasks (``repair-06`` / ``repair-07``) still pending.  Two
defects, one chain:

1. the watchdog's legacy pass reaped a round the parent was waiting for —
   the waiter's claim was never asked about;
2. a REFUSED dispatch was counted as a terminal exit, so the caller
   promoted the phase.

These tests drive the two decisions that produced that chain, and they
drive them through the production entries: the watcher's own tick, and the
dispatcher whose refusal the caller reads.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


class _ExitedChild:
    """A worker child that has already exited.

    ``poll()`` answering an exit code is what makes the watchdog conclude
    anything at all — a child that is still running has said nothing yet,
    and nothing may be concluded about a quiet child.  This one is the
    13:04:44 state of the incident: gone, exit 0.
    """

    pid = 424242

    def poll(self):
        return 0

    def wait(self, timeout=None):
        return 0


def _handle_record(plan_id: str, plan_dir: Path) -> dict:
    """A handle record of the shape ``server._handle_fields`` produces.

    ``server._process_of`` reads the ``process`` field of a dict, so this
    is what the handle table holds for a delegated round: a process, a
    role, an epoch, a token and the plan directory — and no status string
    and no verdict.
    """
    return {
        "process": _ExitedChild(),
        "role": "verification",
        "epoch": 15,
        "token": f"round-token-{plan_id}",
        "plan_dir": str(plan_dir),
    }


@pytest.fixture
def clean_verification_tables():
    """Empty the process-global tables the watchdog reads — before and after.

    ``_verification_state`` / ``_verification_handles`` /
    ``_verification_legacy_state`` / ``_verification_waiters`` are module
    globals on ``server``.  A test that leaves a plan in the handle table
    hands the NEXT test a round that is not its own, and a test that
    leaves a waiter claim behind makes the next test's round look like one
    somebody is waiting for.
    """
    import server

    def _clear() -> None:
        server._verification_state.clear()
        server._verification_handles.clear()
        server._verification_legacy_state.clear()
        server._verification_waiters.clear()

    _clear()
    yield
    _clear()


@pytest.fixture
def reap_spy(monkeypatch):
    """Replace the reap with a recorder and return the recorder's list.

    The reap is the thing that writes the ending, so the question these
    tests ask is not "did the round end" but "did the WATCHDOG write the
    ending".  A stubbed reap answers exactly that question and nothing
    else: it cannot write a verdict, so a test that passes here passed on
    the decision, not on a side effect.
    """
    import verification_loop

    reaped: list = []
    monkeypatch.setattr(
        verification_loop,
        "_reap_delegated_round",
        lambda plan_id, state: reaped.append((plan_id, state)),
    )
    return reaped


def _plan_dir_for(server, plan_id: str) -> Path:
    """The plan's directory under the session's isolated plans tree."""
    plan_dir = server.PLANS_DIR / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    return plan_dir


# ---------------------------------------------------------------------------
# 1. The waiter guard
# ---------------------------------------------------------------------------


def test_a_waited_for_round_is_not_reaped_by_the_lazy_check(
    clean_verification_tables, reap_spy,
):
    """The guard itself: a round the parent waits for is not the watchdog's.

    Before the fix this reached ``_reap_delegated_round`` with the parent's
    waiter claim in force, and the ending it wrote came from a report
    nobody judged.
    """
    import server
    import verification_loop

    plan_id = "20260101-waited-round"
    plan_dir = _plan_dir_for(server, plan_id)
    record = _handle_record(plan_id, plan_dir)
    server._verification_state[plan_id] = record

    server._claim_verification_round(plan_id)
    verification_loop._lazy_check_verification(plan_id)

    assert reap_spy == [], (
        "the watchdog reaped a round the parent was waiting for — the "
        "ending it wrote came from a report nobody judged"
    )

    server._release_verification_round(plan_id)
    verification_loop._lazy_check_verification(plan_id)

    assert reap_spy == [(plan_id, record)], (
        "once the parent stopped waiting, the watchdog must be able to "
        "conclude the round — the guard is a deferral, not a veto"
    )


def test_the_watcher_tick_does_not_conclude_a_waited_for_round(
    clean_verification_tables, reap_spy,
):
    """The same guard, reached the way the watchdog reaches it.

    The watcher's legacy pass walks ``_verification_legacy_state`` and
    calls the lazy check for every plan in it — so a plan holding BOTH a
    legacy record (the auto-loop writes one) and a handle record (the
    delegated round) is reaped from there, before the parent's own waiter
    claim is ever asked about.  This is the 13:06:00 reap.
    """
    import server

    plan_id = "20260101-watched-round"
    plan_dir = _plan_dir_for(server, plan_id)
    record = _handle_record(plan_id, plan_dir)
    server._verification_state[plan_id] = record
    # The auto-loop's own legacy record — the reason the watcher's legacy
    # pass reaches this plan at all.
    server._verification_legacy_state[plan_id] = {
        "verification_status": "running",
        "verification_round": 1,
    }

    server._claim_verification_round(plan_id)
    server._watcher_tick()

    assert reap_spy == [], (
        "the watcher's tick concluded a round the parent was waiting for — "
        "this is the reap that retired the generation while the parent was "
        "still asleep"
    )

    server._release_verification_round(plan_id)
    server._watcher_tick()

    assert reap_spy, (
        "with nobody waiting, the watchdog must still be able to conclude "
        "the round — otherwise the guard would strand every delegated "
        "round whose parent died"
    )
    assert {plan_id for plan_id, _ in reap_spy} == {plan_id}
    assert all(state is record for _, state in reap_spy)


# ---------------------------------------------------------------------------
# 2. A refused dispatch is not a terminal exit
# ---------------------------------------------------------------------------


def test_a_stale_generation_refusal_is_not_a_terminal_outcome(monkeypatch):
    """The refusal is a refusal, not a verdict.

    A stale generation means the round that asked for the repair has been
    overtaken: this run dispatches nothing and concludes nothing.  Counting
    that as a terminal exit lets the caller promote the plan's
    ``executing`` phase to ``completed``.
    """
    import server
    import verification_loop

    plan_id = "20260101-stale-plan"
    _plan_dir_for(server, plan_id)
    monkeypatch.setattr(
        verification_loop, "_repair_generation_is_stale", lambda pid: True,
    )

    outcome = server._VerificationLoopOutcome()
    result = verification_loop._run_repair_execution_async(
        plan_id, server.PLANS_DIR, outcome=outcome,
    )

    assert result == {"status": "skipped", "reason": "stale_generation"}
    assert server._VerificationLoopOutcome is verification_loop._VerificationLoopOutcome, (
        "the outcome the dispatcher fills and the outcome the caller reads "
        "must be the same class"
    )
    assert outcome.refused is True, (
        "a dispatch that was refused dispatched nothing and concluded "
        "nothing — it is a refusal, and the outcome has to say so"
    )
    assert outcome.terminal is False, (
        "a refused dispatch must not read as a terminal exit: a terminal "
        "outcome lets the caller promote the plan's ``executing`` phase to "
        "``completed``"
    )


def test_a_refused_repair_does_not_promote_the_plan_to_completed(monkeypatch):
    """The whole 13:46:28 → 13:46:29 chain, from the refusal to the phase.

    The refusal produces the outcome; the caller (``routes/execution.py``)
    hands that outcome to ``_settle_phase_after_verification_loop``; that
    function is what stamped ``completed`` onto a plan whose verification
    was ``failed`` and whose repair tasks were still pending.
    """
    import server
    import verification_loop
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from tests.fixtures.authority_harness import insert_plan_routing_row

    plan_id = "20260101-stale-settle"
    plan_dir = _plan_dir_for(server, plan_id)
    monkeypatch.setattr(
        verification_loop, "_repair_generation_is_stale", lambda pid: True,
    )

    db = server._state_db_path()
    conn = open_db(db)
    try:
        migrate(conn)
        insert_plan_routing_row(
            conn,
            plan_id,
            replace=True,
            current_phase="executing",
            version=0,
            completed_phases="[]",
            review_rounds="{}",
            flags="{}",
            verification="null",
            last_updated="2026-01-01T00:00:00",
            updated_at="2026-01-01T00:00:00Z",
        )
        conn.commit()
    finally:
        conn.close()

    outcome = server._VerificationLoopOutcome()
    verification_loop._run_repair_execution_async(
        plan_id, server.PLANS_DIR, outcome=outcome,
    )
    server._settle_phase_after_verification_loop(plan_dir, outcome)

    conn = open_db(db)
    try:
        row = conn.execute(
            "SELECT current_phase FROM plan_routing WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
    finally:
        conn.close()

    assert row is not None and row[0] == "executing", (
        "the plan was stamped ``completed`` while its verification was "
        "failed and its repair tasks were still pending — the refused "
        "dispatch was counted as a terminal exit"
    )
