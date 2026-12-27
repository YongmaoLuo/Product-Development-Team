"""The card header and body must never contradict each other.

Observed on a real plan during its round-1 repair execution:

  * ``plan_routing.verification``      → ``{"status": "failed", round: 1}``
  * ``plan_verification``              → ``verification_status='running'``,
                                          ``updated_at`` 98 minutes earlier
  * ``plan_routing.current_phase``     → ``executing``
  * live ``verification_in_flight``    → ``False``
  * a ``repair-r1-*`` task             → ``in_progress``

``/api/plan/{id}/status`` takes its top-level ``verification_status``
from ``plan_verification``, and the card header is a pure function of
that snapshot. So the header rendered "🔄 验证中 round 1/4" directly
above a body reading "执行中 → 正在跑 [repair-r1-01]" — for the whole
repair round.

Root cause on the write side: every TERMINAL round exit goes through
``_record_terminal`` → ``complete_round``, but the REPAIR exits returned
to the executor without writing any verdict, leaving the column at the
``running`` value stamped at round start. Every state write in this
codebase is best-effort by design (a failed write must never break the
workflow), so the miss was silent.

**This file used to pin the READ-SIDE answer to that miss.** The read
path reconciled the two stores: a TERMINAL mirror verdict overrode a
stale ``plan_verification`` value at the read site, and the override was
logged through a rate-limited warning.

**That reconciliation is gone.** The mirror column is no longer a
source: the write path no longer advances it, its one remaining writer
freezes the reviewed baseline into it, and a column that holds a frozen
baseline cannot answer "what is this plan's verdict". So there is
nothing in it to reconcile against, and letting it override the
authoritative row published a verdict no write path supported.

Pinned here — the SURVIVING contract:

  * the snapshot reports the ``plan_verification`` row, and the mirror
    column does not reach it (parsed or as a JSON string);
  * the overlay and its rate-limited warning are gone from the read
    path — the machinery is removed, not merely unused;
  * two stores both claiming a LIVE state is not a conflict and is left
    alone;
  * the drift is still reported as a divergence, so a write-side miss
    stays visible instead of being papered over;
  * a live execution outranks a stale verification status in the header;
  * the degraded out-of-process path keeps its previous header.

The companion file ``tests/unit/test_plan_status_routing_override_removed.py``
pins the same rule from the other side — that the column is not read at
all, statement by statement.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from notifications.cards import _resolve_header
from plan_status import PlanStatus, find_divergences
from tests.fixtures.authority_harness import insert_plan_routing_row


# ---------------------------------------------------------------------------
# Helpers — mirroring tests/unit/test_plan_status.py's seeders
# ---------------------------------------------------------------------------


@pytest.fixture
def state_db(tmp_path, monkeypatch):
    import server
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate

    db = tmp_path / "state.db"
    conn = open_db(db)
    migrate(conn)
    conn.close()
    monkeypatch.setattr(server, "_state_db_path", lambda request=None: db)
    return db


def _seed_routing(db: Path, plan_id: str, phase: str, verification="null") -> None:
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate

    payload = verification if isinstance(verification, str) else json.dumps(verification)
    conn = open_db(db)
    try:
        migrate(conn)
        insert_plan_routing_row(
            conn,
            plan_id,
            replace=True,
            current_phase=phase,
            version=0,
            completed_phases="[]",
            review_rounds="{}",
            flags="{}",
            verification=payload,
            last_updated="2026-10-05T14:39:19Z",
            updated_at="2026-10-05T14:39:19Z",
        )
        conn.commit()
    finally:
        conn.close()


def _seed_verification_row(db: Path, plan_id: str, status: str,
                           round_n: int = 1, max_rounds: int = 4,
                           stop_reason=None) -> None:
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    conn = open_db(db)
    try:
        migrate(conn)
        repo = VerificationRepository(conn)
        repo.init_round(plan_id, round_n=round_n, max_rounds=max_rounds)
        conn.execute(
            "UPDATE plan_verification SET verification_status = ? WHERE plan_id = ?",
            (status, plan_id),
        )
        if stop_reason is not None:
            conn.execute(
                "UPDATE plan_verification SET verification_stop_reason = ? "
                "WHERE plan_id = ?",
                (stop_reason, plan_id),
            )
        conn.commit()
    finally:
        conn.close()


def _seed_tasks(db: Path, plan_id: str, rows) -> None:
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.plan_task_repository import (
        PlanTaskRepository,
    )

    conn = open_db(db)
    try:
        migrate(conn)
        repo = PlanTaskRepository(conn)
        for row in rows:
            fields = dict(row)
            task_id = str(fields.pop("id"))
            status = fields.pop("status", None)
            repo.add_task(plan_id, {"id": task_id, **fields})
            if status is not None:
                repo.update_task(plan_id, task_id, {"status": status})
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# The snapshot reports the row; the mirror column is not a source
# ---------------------------------------------------------------------------


def test_the_authoritative_row_wins_over_a_stale_mirror_column(
    state_db, clean_execution_state,
):
    """The exact shape from the incident — with the other answer.

    The mirror says the round failed; the authoritative row says it is
    still running.  The mirror is stale by construction — nothing
    advances it any more — so the row answers, and the card header
    renders "🔄 验证中" above a body reading "正在跑 [repair-r1-01]",
    which is the truth about this plan.
    """
    import server

    plan_id = "plan-stale"
    _seed_routing(
        state_db, plan_id, "executing",
        verification={"status": "failed", "round": 1, "max_rounds": 4},
    )
    _seed_verification_row(state_db, plan_id, "running")
    _seed_tasks(state_db, plan_id, [
        {"id": "repair-r1-01", "title": "fix the keychain path",
         "status": "in_progress"},
    ])

    st = server._build_plan_status(plan_id)

    assert st.verification_status == "running", (
        "the stale mirror column overrode the authoritative row; the card "
        f"header will now contradict its own body: {st.to_dict()!r}"
    )


def test_the_row_round_and_budget_travel_with_the_verdict(
    state_db, clean_execution_state,
):
    """Round and max_rounds come from the row too — the header's
    "round N/M" suffix reads them from the same place.

    The mirror carries different numbers on purpose: a field the two
    stores happen to agree on proves nothing about which one the
    snapshot read.
    """
    import server

    plan_id = "plan-stale-rounds"
    _seed_routing(
        state_db, plan_id, "executing",
        verification={"status": "failed", "round": 3, "max_rounds": 4},
    )
    _seed_verification_row(state_db, plan_id, "running", round_n=1, max_rounds=4)
    _seed_tasks(state_db, plan_id, [{"id": "1", "title": "t", "status": "in_progress"}])

    st = server._build_plan_status(plan_id)

    assert (st.verification_round, st.verification_max_rounds) == (1, 4), (
        f"the round or the budget came from the mirror: {st.to_dict()!r}"
    )


def test_the_row_stop_reason_travels_with_the_verdict(
    state_db, clean_execution_state,
):
    """The stop reason is the row's, and the mirror's is not consulted."""
    import server

    plan_id = "plan-stale-stop-reason"
    _seed_routing(
        state_db, plan_id, "executing",
        verification={
            "status": "failed", "round": 9, "max_rounds": 3,
            "stop_reason": "max_rounds_reached",
        },
    )
    _seed_verification_row(
        state_db, plan_id, "failed", round_n=1, max_rounds=4,
        stop_reason="user_stopped",
    )

    st = server._build_plan_status(plan_id)

    assert st.verification_stop_reason == "user_stopped", st.to_dict()


def test_the_mirror_column_is_ignored_whatever_shape_it_arrives_in(
    state_db, clean_execution_state,
):
    """``plan_routing.verification`` is a TEXT column holding JSON.

    Whether the repository hands it back parsed or as a string is not
    something the read path may depend on — because it does not read it
    at all.  Both shapes produce the same answer: the row's.
    """
    import server

    for i, payload in enumerate((
        {"status": "failed", "round": 2, "max_rounds": 4},
        json.dumps({"status": "failed", "round": 2, "max_rounds": 4}),
    )):
        plan_id = f"plan-shape-{i}"
        _seed_routing(state_db, plan_id, "executing", verification=payload)
        _seed_verification_row(state_db, plan_id, "running")
        _seed_tasks(state_db, plan_id, [
            {"id": "1", "title": "t", "status": "in_progress"},
        ])

        st = server._build_plan_status(plan_id)

        assert st.verification_status == "running", payload
        assert st.verification_round == 1, payload


def test_two_live_stores_are_not_treated_as_a_conflict(
    state_db, clean_execution_state,
):
    """Both saying "running" is the NORMAL shape of a round in progress.
    Picking a winner there would invent an answer neither store supports."""
    import server

    plan_id = "plan-both-live"
    _seed_routing(
        state_db, plan_id, "verification_running",
        verification={"status": "running", "round": 1, "max_rounds": 4},
    )
    _seed_verification_row(state_db, plan_id, "running")
    _seed_tasks(state_db, plan_id, [{"id": "1", "title": "t", "status": "pending"}])

    st = server._build_plan_status(plan_id)

    assert st.verification_status == "running"


# ---------------------------------------------------------------------------
# The overlay and its rate-limited warning are gone from the read path
# ---------------------------------------------------------------------------


def test_the_reconciliation_machinery_is_gone(state_db, clean_execution_state):
    """Removed, not merely unused.

    A rate-limit table that no longer has a writer is the kind of
    leftover that invites the next reader to "just use it" — and the
    constants are the only place the old rule is still written down.
    """
    from routes import plans as routes_plans
    import plan_status

    for name in (
        "_RECONCILE_LOGGED",
        "_RECONCILE_LOG_WINDOW_SECONDS",
        "_RECONCILE_LOG_MAX_ENTRIES",
    ):
        assert not hasattr(routes_plans, name), (
            f"routes.plans still carries {name!r}"
        )
    for name in (
        "set_stale_verification_warner",
        "_announce_stale_verification",
        "_STALE_VERIFICATION_WARNER",
        "_TERMINAL_VERIFICATION_STATUSES",
    ):
        assert not hasattr(plan_status, name), (
            f"plan_status still carries {name!r}"
        )


def test_the_reconciliation_is_not_logged(state_db, clean_execution_state, caplog):
    """There is no reconciliation to announce.

    The old read path logged a rate-limited warning every time it
    preferred the mirror's verdict over the row's.  With the overlay
    gone there is nothing to announce, so the warning is gone too — and
    a warning that still fired would be announcing a reconciliation that
    no longer happens.
    """
    import logging

    import server

    plan_id = "plan-stale-logged"
    _seed_routing(
        state_db, plan_id, "executing",
        verification={"status": "failed", "round": 1, "max_rounds": 4},
    )
    _seed_verification_row(state_db, plan_id, "running")
    _seed_tasks(state_db, plan_id, [{"id": "1", "title": "t", "status": "in_progress"}])

    with caplog.at_level(logging.WARNING, logger="server"):
        server._build_plan_status(plan_id)

    assert not any(
        "is stale" in r.getMessage() for r in caplog.records
    ), [r.getMessage() for r in caplog.records]


def test_repeated_reads_stay_silent(state_db, clean_execution_state, caplog):
    """``/api/plan/{id}/status`` is polled several times a minute per plan.

    There is no per-poll warning left to bury the log — not because it
    was rate-limited, but because there is no reconciliation to report.
    """
    import logging

    import server

    plan_id = "plan-stale-chatty"
    _seed_routing(
        state_db, plan_id, "executing",
        verification={"status": "failed", "round": 1, "max_rounds": 4},
    )
    _seed_verification_row(state_db, plan_id, "running")
    _seed_tasks(state_db, plan_id, [{"id": "1", "title": "t", "status": "in_progress"}])

    with caplog.at_level(logging.WARNING, logger="server"):
        for _ in range(20):
            server._build_plan_status(plan_id)

    hits = [r for r in caplog.records if "is stale" in r.getMessage()]
    assert not hits, f"{len(hits)} reconciliation warnings for 20 identical reads"


def test_a_stale_mirror_does_not_leak_a_rate_limit_table(
    state_db, clean_execution_state,
):
    """A long-lived server must not accumulate an entry per plan forever.

    There is no table to accumulate any more: the warning that needed
    the limit is gone with the overlay that produced it.
    """
    import server
    from routes import plans as routes_plans

    for i in range(40):
        plan_id = f"plan-churn-{i}"
        _seed_routing(
            state_db, plan_id, "executing",
            verification={"status": "failed", "round": 1, "max_rounds": 4},
        )
        _seed_verification_row(state_db, plan_id, "running")
        _seed_tasks(state_db, plan_id, [
            {"id": "1", "title": "t", "status": "in_progress"},
        ])
        server._build_plan_status(plan_id)

    assert not hasattr(routes_plans, "_RECONCILE_LOGGED"), (
        "the rate-limit table is back on the read path"
    )


# ---------------------------------------------------------------------------
# Divergence reporting
# ---------------------------------------------------------------------------


def _status(**kw) -> PlanStatus:
    base = dict(
        plan_id="p", phase="executing", verification_status="running",
        verification_round=1, verification_max_rounds=4,
        execution_in_flight=True, verification_in_flight=False,
        tasks={"total": 68, "completed": 65, "failed": 2, "in_progress": 1},
    )
    base.update(kw)
    return PlanStatus(**base)


def test_stale_running_verification_during_execution_is_reported():
    codes = [d.code for d in find_divergences(_status())]

    assert "stale_running_verification_during_execution" in codes


def test_a_live_verification_round_is_not_a_divergence():
    """The normal in-round shape: both stores say running, and a round
    really is running."""
    codes = [
        d.code for d in find_divergences(
            _status(phase="verification_running", verification_in_flight=True)
        )
    ]

    assert "stale_running_verification_during_execution" not in codes


def test_a_terminal_verdict_is_not_a_divergence():
    codes = [d.code for d in find_divergences(_status(verification_status="failed"))]

    assert "stale_running_verification_during_execution" not in codes


# ---------------------------------------------------------------------------
# Header resolution
# ---------------------------------------------------------------------------


def _header(**kw) -> str:
    st = _status(**kw)
    return _resolve_header(st, dict(st.tasks))["title"]


def test_a_live_execution_outranks_a_stale_running_verdict():
    """The contradiction itself. The header must describe the work that
    is actually happening."""
    title = _header(verification_status="running", execution_in_flight=True)

    assert "验证中" not in title
    assert "修复执行中" in title


def test_a_live_verification_round_still_says_verifying():
    title = _header(
        phase="verification_running", verification_status="running",
        execution_in_flight=False,
    )

    assert "🔄 验证中" in title


def test_the_degraded_out_of_process_path_keeps_its_header():
    """``_status_from_summary`` documents ``execution_in_flight=False``
    as the safe degraded direction. The header guard keys on that flag,
    so a plan that really is verifying keeps its label.

    2026-12-27: the header's 「🔄 验证中」 needs a phase in the
    verification chain — or no phase at all (the legacy shims).  A plan
    that is EXECUTING is not verifying, and a cached ``running`` verdict
    may not rename it: that is the stale-column trap this change
    closes.
    """
    title = _header(
        phase="verification_running",
        verification_status="running",
        execution_in_flight=False,
    )

    assert "🔄 验证中" in title

    # The counterpart: an executing plan says what it is doing, even
    # when the verification column still reads ``running``.
    executing = _header(
        phase="executing",
        verification_status="running",
        execution_in_flight=False,
    )

    assert "验证中" not in executing
    assert "执行中" in executing


def test_repair_execution_header_carries_the_round():
    title = _header(verification_status="failed", execution_in_flight=True)

    assert "round 1/4" in title
