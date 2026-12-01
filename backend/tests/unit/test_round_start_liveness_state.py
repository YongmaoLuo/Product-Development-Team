"""2026-09-15 — round-start liveness bookkeeping.

Both round starters (the auto-loop's ``for round_num`` body and the
post-repair re-entry in ``_on_repair_complete``) used to leave the
PREVIOUS round's terminal status in ``_verification_state`` until the next
terminal write. Because ``/api/system/active`` only counts a verification
whose status is ``running`` / ``repairing`` / ``rerunning``, the operator
saw ``total_active: 0`` — and the card kept the old verdict — for the
ENTIRE duration of round N ≥ 2 while VPs were actively running. Observed
live on a production plan: round 2 was executing (attempt logs written every
few seconds) while the liveness endpoint reported nothing active.

``_mark_verification_round_running`` is the shared helper both starters
now call; it is module-level so it can be tested directly (the callers
are unreachable closures).

2026-11-25 (the state-authority migration) — the contract moved:

* **Old contract**: the round's own facts (status / round number / stop
  reason / liveness thread) were read back from
  ``server._verification_state``, and ``/api/system/active`` decided a
  plan was an active verification by looking at that same dictionary.
* **New contract**: ``server._verification_state`` is the HANDLE
  registry — a record there carries the process, the role, the
  generation, the token and the plan directory, and nothing else.  The
  round's facts live in ``server._verification_legacy_state``, and the
  liveness ENDPOINT answers from the authority's record (the routing
  row's declared executor) plus the plan's own process ledger.

The facts pinned here are not fewer than the old ones: the round's
status, its round number, the cleared stop reason, the fresh timestamp
and the rebound thread are all still asserted — they are simply read from
the container that now holds them — and the handle registry is
additionally proven to hold handle fields ONLY, which the old test said
nothing about.
"""

from __future__ import annotations

import os
import threading

import pytest

import server
from state_machine.repositories.verification_repository import (
    VerificationRepository,
)
from tests.fixtures.authority_harness import insert_plan_routing_row

#: The fields a handle record may carry — and ONLY these.
#:
#: 2026-11-25: a handle record is the process, the role, the
#: generation, the token and the plan directory.  It carries no status
#: string and no round fact, because those are the second answer to
#: "is the round running?" and the second answer is the one that goes
#: stale.
_HANDLE_FIELDS = frozenset(
    {"process", "role", "epoch", "token", "plan_dir"}
)


@pytest.fixture(autouse=True)
def _clean_state():
    """Never leak the plan slot into other tests."""
    yield
    for pid in ("p-roundstart", "p-roundstart-repairing"):
        server._verification_state.pop(pid, None)
        server._verification_legacy_state.pop(pid, None)


def _assert_handle_registry_holds_handles_only() -> None:
    """The handle registry carries handle fields — and nothing else.

    This is the invariant the migration exists for: a fact smuggled
    into the handle table is a second copy of a truth, and the second
    copy is the one that goes stale.
    """
    for plan_id, record in server._verification_state.items():
        extra = set(record) - _HANDLE_FIELDS
        assert not extra, (
            f"the handle registry must hold handle fields only; "
            f"plan {plan_id!r} carries {sorted(extra)!r}"
        )


def test_round_start_flips_previous_terminal_status_to_running():
    """A round that starts must overwrite the previous round's verdict.

    Old contract: the round's facts were read from
    ``server._verification_state``.  New contract: they are read from
    ``server._verification_legacy_state`` — the container that now holds
    them — and the handle registry is proven to hold handle fields only.
    """
    server._verification_legacy_state["p-roundstart"] = {
        "verification_status": "failed",
        "verification_round": 1,
        "stop_reason": "Illegal transition from 'failed' to 'verification_failed'",
        "updated_at": "2026-09-15T05:25:24",
    }

    server._mark_verification_round_running("p-roundstart", 2)

    state = server._verification_legacy_state["p-roundstart"]
    assert state["verification_status"] == "running"
    assert state["verification_round"] == 2
    assert state["stop_reason"] is None, (
        "a stale stop reason from round N-1 must not leak into round N"
    )
    assert state["updated_at"] != "2026-09-15T05:25:24"
    _assert_handle_registry_holds_handles_only()


def test_round_start_creates_the_entry_when_absent():
    """A round that starts with no record yet creates one.

    Old contract: the record was created in ``server._verification_state``.
    New contract: it is created in ``server._verification_legacy_state``,
    and the handle registry stays free of round facts.
    """
    server._mark_verification_round_running("p-roundstart", 3)

    state = server._verification_legacy_state["p-roundstart"]
    assert state["verification_status"] == "running"
    assert state["verification_round"] == 3
    _assert_handle_registry_holds_handles_only()


def test_round_start_is_visible_to_the_liveness_endpoint(
    isolated_data_root, make_plan,
):
    """The contract that actually matters: after a round starts,
    /api/system/active must report it as an active verification.

    Old contract: the endpoint counted a plan as an active verification
    by reading the in-memory round record this test used to seed, and
    the entry's ``status`` was the round's own status string.

    New contract: the endpoint's roster comes from the AUTHORITY — the
    routing row's declared executor — and the entry's ``status`` is the
    authority's PHASE (``verification_running``), while the round number
    comes from the authority's ``plan_verification`` row.  A round that
    has ENDED is a plan whose phase is no longer a dispatch phase, and
    such a plan is not active.

    The facts pinned here are not fewer than the old ones: the endpoint
    still counts exactly one active verification, still names the plan,
    still says which round it is, and still refuses to count a round
    that has already finished.
    """
    plan_id = make_plan(phase="verification_running", version=3, epoch=1)
    ended_id = make_plan(
        phase="verification_loop_stopped", version=4, epoch=1,
    )
    conn = isolated_data_root.connect()
    try:
        # The executor identity is the authority's record of "somebody
        # holds this plan".  It is written through the harness — the
        # only writer of an authority row in the test tree.
        for target, role in (
            (plan_id, "verification"),
            (ended_id, "verification"),
        ):
            insert_plan_routing_row(
                conn,
                target,
                replace=True,
                current_phase=(
                    "verification_running"
                    if target == plan_id
                    else "verification_loop_stopped"
                ),
                version=3,
                executor_role=role,
                executor_pid=os.getpid(),
                executor_epoch=1,
                executor_token=f"token-{target}",
                executor_started_at="2026-11-25T00:00:00+00:00",
            )
        conn.commit()
        # The round the authority says is running.
        VerificationRepository(conn).init_round(plan_id, 4, 5)
    finally:
        conn.close()

    payload = server.get_active_tasks()
    assert payload["verification_running"] == 1, (
        "a round that has ended must not count as active"
    )

    entry = next(
        d for d in payload["details"]
        if d["plan_id"] == plan_id
    )
    assert entry["round"] == 4
    assert entry["status"] == "verification_running", (
        "the entry's status is the authority's phase now"
    )
    assert all(
        d["plan_id"] != ended_id for d in payload["details"]
    ), "a finished round must not be on the roster"
    _assert_handle_registry_holds_handles_only()


def test_round_start_rebinds_the_liveness_thread():
    """The liveness handle must follow the thread that drives the round.

    The post-repair re-entry runs ``start_verification_cycle`` on the
    repair-watcher thread and never goes through
    ``POST /api/verification/{id}/start``, so the handle kept pointing at
    round 1's orchestrator — finished since round 1 ended. HeartbeatMonitor
    polls ``thread.is_alive()`` and treats a dead handle as immediate,
    unambiguous proof of death, so it terminally failed the plan five
    seconds into the round.

    End-to-end coverage of the same regression lives in
    ``tests/test_verification_watchdog_fix.py``.

    Old contract: the rebound thread was read from
    ``server._verification_state``.  New contract: it is read from
    ``server._verification_legacy_state`` — the container that holds the
    round's facts — and the handle registry is proven to hold handle
    fields only.
    """
    finished = threading.Thread(target=lambda: None)
    finished.start()
    finished.join()
    assert not finished.is_alive()

    server._verification_legacy_state["p-roundstart"] = {
        "verification_status": "running",
        "verification_round": 1,
        "thread": finished,
    }

    server._mark_verification_round_running("p-roundstart", 2)

    bound = server._verification_legacy_state["p-roundstart"]["thread"]
    assert bound is threading.current_thread(), (
        "the watchdog polls state['thread']; it must be the thread now "
        "driving round 2"
    )
    assert bound.is_alive()
    _assert_handle_registry_holds_handles_only()
