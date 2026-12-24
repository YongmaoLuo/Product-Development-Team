"""The summary endpoint's task counts must agree with the card's arithmetic.

The incident (2026-12-24 21:50-21:51)
-------------------------------------
Plan ``20261202-perpetual-mock-1`` passed its third verification round
(113/113 VPs PASSED, 21:50:49) and its phase became ``completed``
(21:50:52).  The card said 「✅ 验证通过」 — correct.  Six seconds later a
SECOND card arrived saying 「❌ 失败」, while the plan was in fact
finished: ``phase=completed``, ``verification_status=passed``.

One defect produced that second card, and it was in the counts.
``GET /api/plan/{id}/summary`` counted tasks into five buckets —
``completed`` / ``failed`` / ``pending`` / ``in_progress`` — and
``skipped`` was not one of them.  A task that was deliberately NOT run
(``repair-48``, superseded by round 2) entered no bucket at all, while
still being counted in ``total``.  The card's terminal branch asks
"``completed + failed + skipped >= total``?" and got ``149 >= 150`` —
false — so it fell through to 「❌ 失败」.

The same counts were also the wrong shape for the OTHER endpoint: the
status endpoint counts with ``plan_status._task_counts``, which keeps
``superseded`` / ``voided`` rows out of ``total`` (they are not work —
the dispatcher refuses to schedule them), and the summary did not.  One
plan, two counting rules, two different verdicts.

What is pinned here
-------------------
* a skipped task is counted in its own bucket, and ``total`` is the
  number of tasks that were counted;
* ``superseded`` / ``voided`` rows enter no bucket and are not part of
  ``total``;
* the summary and the status endpoint answer with the SAME numbers for
  the same plan — one counting rule, two endpoints;
* the counts the summary hands the card make the card say 「✅ 已完成」,
  and the counts it used to hand over made it say 「❌ 失败」 — that
  last case is the regression this file exists to catch.

Every case goes through the production route (``GET
/api/plan/{id}/summary``): the counts under test are the ones the
endpoint returns, not the ones an internal helper computes.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Iterable, Tuple

import pytest
from fastapi.testclient import TestClient

from notifications.cards import _resolve_header
from plan_status import PlanStatus
from server import app

pytestmark = pytest.mark.unit

client = TestClient(app)

PLAN_ID = "20261224-summary-counts"


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def plan_env(monkeypatch, tmp_path):
    """A plan tree and a state database that belong to this test only.

    ``PDT_STATE_DB_PATH`` is the operator override the resolver honours
    first, and it skips the live-database guard on purpose: a test that
    reads the operator's ``state.db`` is a test that can write to it.
    """
    plans_dir = tmp_path / "plans"
    plans_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("server.PLANS_DIR", plans_dir)
    db_path = tmp_path / "state.db"
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(db_path))
    _seed_state_rows(db_path, PLAN_ID)
    return plans_dir, db_path


def _seed_state_rows(db_path, plan_id: str) -> None:
    """The durable rows that make this plan a plan.

    The status endpoint refuses to answer for a plan whose rows are
    missing — "the phase rule refused to invent one" — so a plan the
    status endpoint can speak about needs a routing phase and an
    execution row.
    """
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.execution_repository import (
        ExecutionRepository,
    )
    from state_machine.repositories.routing_repository import (
        RoutingRepository,
    )

    conn = open_db(db_path)
    try:
        migrate(conn)
        RoutingRepository(conn).insert(plan_id=plan_id, phase="completed")
        ExecutionRepository(conn).insert(
            plan_id=plan_id, exec_status="completed",
        )
    finally:
        conn.close()


def _seed_plan(plans_dir, plan_id: str, task_ids: Iterable[str]) -> None:
    """Write the plan's static DAG.

    The on-disk tasks carry no status, exactly like a real plan's:
    ``tasks.json`` is the DAG, ``plan_tasks`` is the runtime ledger.
    """
    plan_dir = plans_dir / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "tasks.json").write_text(
        json.dumps({
            "tasks": [
                {"id": tid, "title": f"task {tid}", "status": "pending"}
                for tid in task_ids
            ],
        }),
        encoding="utf-8",
    )
    (plan_dir / "interview.json").write_text(
        json.dumps({
            "requirement": "count the tasks the plan actually did",
            "created_at": "2026-12-24T12:00:00Z",
        }),
        encoding="utf-8",
    )


def _seed_ledger(db_path, plan_id: str, rows: Iterable[Tuple[str, str]]) -> None:
    """Write the runtime ledger (``plan_tasks``) the summary overlays."""
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate

    conn = open_db(db_path)
    try:
        migrate(conn)
        conn.executemany(
            "INSERT OR REPLACE INTO plan_tasks "
            "(plan_id, task_id, status, updated_at) VALUES (?, ?, ?, ?)",
            [
                (plan_id, tid, status, "2026-12-24T12:00:00Z")
                for tid, status in rows
            ],
        )
    finally:
        conn.close()


def _summary_tasks(plan_id: str) -> Dict[str, Any]:
    """The counts the production endpoint reports."""
    response = client.get(f"/api/plan/{plan_id}/summary")
    assert response.status_code == 200, response.text
    return response.json()["tasks"]


def _status_counts(plan_id: str) -> Dict[str, Any]:
    """The counts the status endpoint reports — the other counting rule."""
    response = client.get(f"/api/plan/{plan_id}/status")
    assert response.status_code == 200, response.text
    return response.json()["tasks"]


def _finished_plan_status(plan_id: str, tasks: Dict[str, Any]) -> PlanStatus:
    """The snapshot the card reads for a plan that is done.

    ``phase="completed"`` with a passed verification and nothing in
    flight — the shape the incident's card had.
    """
    return PlanStatus(
        plan_id=plan_id,
        phase="completed",
        verification_status="passed",
        verification_round=1,
        verification_max_rounds=4,
        execution_in_flight=False,
        verification_in_flight=False,
        post_processing_seen=False,
        tasks=dict(tasks),
    )


# ---------------------------------------------------------------------------
# The counts
# ---------------------------------------------------------------------------


def test_a_skipped_task_is_counted_in_its_own_bucket(plan_env):
    """The defect itself: 149 completed + 1 skipped is 150 finished.

    ``skipped`` was missing from the summary's bucket dict, so the
    skipped task entered no bucket while still being part of ``total``.
    """
    plans_dir, db_path = plan_env
    ids = [f"t-{i}" for i in range(149)] + ["repair-48"]
    _seed_plan(plans_dir, PLAN_ID, ids)
    _seed_ledger(
        db_path, PLAN_ID,
        [(tid, "completed") for tid in ids[:-1]] + [("repair-48", "skipped")],
    )

    counts = _summary_tasks(PLAN_ID)

    assert counts["skipped"] == 1
    assert counts["completed"] == 149
    assert counts["total"] == 150


def test_superseded_and_voided_rows_are_not_work_and_stay_out_of_total(
    plan_env,
):
    """A task the plan will never run is not a task the plan did.

    ``superseded`` (the work was handed to other tasks) and ``voided``
    (the premise was revoked) rows are not work: they enter no bucket
    and they are not part of ``total``.  The status endpoint has always
    counted them this way — the summary did not, and the two disagreed
    about the same plan.
    """
    plans_dir, db_path = plan_env
    ids = ["t-1", "t-2", "t-3", "t-4"]
    _seed_plan(plans_dir, PLAN_ID, ids)
    _seed_ledger(
        db_path, PLAN_ID,
        [
            ("t-1", "completed"),
            ("t-2", "completed"),
            ("t-3", "superseded"),
            ("t-4", "voided"),
        ],
    )

    counts = _summary_tasks(PLAN_ID)

    assert counts["total"] == 2
    assert counts["completed"] == 2
    for bucket in ("skipped", "failed", "pending", "in_progress"):
        assert counts[bucket] == 0
    # Nothing anywhere carries the not-work statuses.
    assert "superseded" not in counts
    assert "voided" not in counts


def test_the_summary_and_the_status_endpoint_count_the_same_plan_the_same_way(
    plan_env,
):
    """One plan, one counting rule.

    The card reads the summary while the status object carries the
    other rule; when they disagree, the card can contradict the page
    that shows the same plan.  The counts must be the same numbers.
    """
    plans_dir, db_path = plan_env
    ids = ["t-1", "t-2", "t-3", "t-4", "t-5"]
    _seed_plan(plans_dir, PLAN_ID, ids)
    _seed_ledger(
        db_path, PLAN_ID,
        [
            ("t-1", "completed"),
            ("t-2", "completed"),
            ("t-3", "completed"),
            ("t-4", "skipped"),
            ("t-5", "superseded"),
        ],
    )

    summary = _summary_tasks(PLAN_ID)
    status = _status_counts(PLAN_ID)

    assert summary == status
    assert summary["total"] == 4
    assert summary["skipped"] == 1


def test_a_skipped_task_makes_the_card_say_completed_not_failed(plan_env):
    """The operator-visible outcome: 「✅ 已完成」, not 「❌ 失败」.

    The card's terminal branch reads the summary's counts and asks
    "``completed + failed + skipped >= total``?".  With the skipped
    bucket missing, the answer was "no" and the card said the plan had
    FAILED — while the plan had passed every verification point.
    """
    plans_dir, db_path = plan_env
    ids = ["t-1", "t-2", "t-3"]
    _seed_plan(plans_dir, PLAN_ID, ids)
    _seed_ledger(
        db_path, PLAN_ID,
        [("t-1", "completed"), ("t-2", "completed"), ("t-3", "skipped")],
    )

    counts = _summary_tasks(PLAN_ID)
    header = _resolve_header(_finished_plan_status(PLAN_ID, counts), counts)

    assert header["title"] == f"✅ 已完成 · {PLAN_ID}"
    assert header["color"] == "green"


def test_the_counts_the_summary_used_to_report_read_as_failed(plan_env):
    """The negative control: the old counts are what said 「❌ 失败」.

    Without this case the case above could pass for the wrong reason
    (a card that says 「✅ 已完成」 for any counts at all).  These are the
    counts the endpoint reported before the fix — the skipped task
    counted in ``total`` and in no bucket — and they are what the card
    read at 21:51:03.
    """
    counts_before_the_fix = {
        "total": 3, "completed": 2, "failed": 0,
        "pending": 0, "in_progress": 0,
    }
    header = _resolve_header(
        _finished_plan_status(PLAN_ID, counts_before_the_fix),
        counts_before_the_fix,
    )

    assert header["title"] == f"❌ 失败 · {PLAN_ID}"
