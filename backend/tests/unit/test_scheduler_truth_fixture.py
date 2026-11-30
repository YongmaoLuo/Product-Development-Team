"""The scheduler-truth test data factories (test decision point 11).

The new scheduler-page cases need a lot of combinations — a phase, with or
without tasks, with or without an execution row, with or without a
verification row, with a fresh or a stale heartbeat — and every one of them
has to be written into a *test* database.  Writing the operator's own
``.pdt/state.db`` would corrupt real plans; seeding only the six leftover
*names* would prove nothing except that a name can be filtered.

So the data is made by factories, and this module pins their contract:

* the four kinds of rows a plan is made of are written from the parameters,
  not from the test's imagination;
* a factory refuses to write outside a temporary directory, and refuses the
  repository's state database by name;
* the six leftover shapes are reproduced as *shapes* (what is in the plan
  directory), not as names;
* every :class:`PlanSeed` says what the plan looks like, and the production
  readers agree with it.

The last point is the one that makes the factories worth having: the
expectation a seed carries is not the test author's opinion, it is what
``plan_facts()`` and ``active_plans()`` — the production readers — report
about the rows the factory wrote.
"""

from __future__ import annotations

import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
from _pytest.outcomes import Failed

from plan_scheduler.facts import PlanFactsReader
from tests.fixtures.scheduler_truth import (
    RESIDUAL_KINDS,
    make_plan,
    make_residual,
    seed_state_db,
)

#: The repository root: ``backend/tests/unit/<this file>`` is three parents
#: below it.  Derived from this file's own location so the check does not
#: depend on the working directory the suite happens to run in.
_REPO_ROOT = Path(__file__).resolve().parents[3]

#: A fixed start time for the execution row.  A fixed stamp is the only way
#: to assert that the row carries *the* start time the caller handed over
#: rather than a stamp of the moment the factory ran.
_STARTED_AT = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
_STARTED_AT_TEXT = "2026-01-01T12:00:00Z"


def _epoch(text: str) -> float:
    """Return the epoch seconds of a ``...Z`` timestamp."""
    return (
        datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ")
        .replace(tzinfo=timezone.utc)
        .timestamp()
    )


# ---------------------------------------------------------------------------
# 1. The four kinds of rows
# ---------------------------------------------------------------------------


def test_make_plan_writes_routing_tasks_execution_verification(tmp_path):
    """The parameters decide the rows: phase, tasks, execution, verification."""
    db_path = tmp_path / "state.db"
    plans_dir = tmp_path / "plans"

    seed = make_plan(
        db_path,
        plans_dir,
        "pdt-td-four-rows",
        phase="verification_running",
        tasks=("completed", "voided"),
        execution=True,
        execution_started_at=_STARTED_AT,
        verification=True,
        heartbeat_age_sec=60,
    )

    conn = sqlite3.connect(db_path)
    try:
        routing = conn.execute(
            "SELECT current_phase FROM plan_routing WHERE plan_id = ?",
            ("pdt-td-four-rows",),
        ).fetchone()
        assert routing == ("verification_running",), routing

        statuses = [
            row[0]
            for row in conn.execute(
                "SELECT status FROM plan_tasks WHERE plan_id = ? ORDER BY task_id",
                ("pdt-td-four-rows",),
            )
        ]
        assert statuses == ["completed", "voided"], statuses

        execution = conn.execute(
            "SELECT exec_status, exec_pid, started_at FROM plan_execution "
            "WHERE plan_id = ?",
            ("pdt-td-four-rows",),
        ).fetchone()
        assert execution is not None, "no execution row was written"
        assert execution[0] == "running", execution
        assert execution[1], "a running execution row must name a process"
        assert execution[2] == _STARTED_AT_TEXT, execution

        verification = conn.execute(
            "SELECT verification_status, updated_at FROM plan_verification "
            "WHERE plan_id = ?",
            ("pdt-td-four-rows",),
        ).fetchone()
        assert verification is not None, "no verification row was written"
        assert verification[0] == "running", verification
        heartbeat_age = time.time() - _epoch(verification[1])
        assert 59 <= heartbeat_age <= 61, heartbeat_age
    finally:
        conn.close()

    assert (plans_dir / "pdt-td-four-rows").is_dir()

    # A single seed is accepted as well as a collection of them, and
    # writing a seed twice replaces its rows rather than adding a second
    # copy of them.
    seed_state_db(db_path, seed)
    conn = sqlite3.connect(db_path)
    try:
        routing_rows = conn.execute(
            "SELECT COUNT(*) FROM plan_routing WHERE plan_id = ?",
            ("pdt-td-four-rows",),
        ).fetchone()[0]
        assert routing_rows == 1, routing_rows
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 2. The refusal
# ---------------------------------------------------------------------------


def test_refuses_repository_state_db(tmp_path):
    """The operator's own database is refused, and so is any other tree."""
    repo_db = _REPO_ROOT / ".pdt" / "state.db"
    existed_before = repo_db.exists()

    with pytest.raises(Failed, match="refusing to seed the repository state database"):
        make_plan(repo_db, tmp_path / "plans", "pdt-td-refused")

    assert repo_db.exists() == existed_before, (
        "the refused call must not have touched the repository database"
    )

    outside = _REPO_ROOT / "pdt-td-outside-the-temporary-root.db"
    with pytest.raises(Failed, match="outside the temporary directory"):
        make_plan(outside, tmp_path / "plans", "pdt-td-refused")

    assert not outside.exists(), (
        "the refused call must not have created a file outside the temporary root"
    )


# ---------------------------------------------------------------------------
# 3. The six leftover shapes
# ---------------------------------------------------------------------------

#: What each leftover shape leaves behind in the plan directory.  The names
#: are the ones the operator's own leftovers carry; the *contents* are
#: synthetic.
_RESIDUAL_FILES: dict[str, tuple[str, ...]] = {
    "hitl": ("hitl_decisions.jsonl", "usage_report.json"),
    "execution_log": ("execution.log",),
    "llm_sessions": ("llm_sessions.jsonl",),
    "notifications": ("notifications",),
    "interview_only": ("interview.json",),
    "interview_only_2": ("interview.json",),
}


def test_residual_six_shapes(tmp_path):
    """Six shapes, and each of them is invisible because of its facts."""
    plans_dir = tmp_path / "plans"
    db_path = tmp_path / "state.db"

    assert set(RESIDUAL_KINDS) == set(_RESIDUAL_FILES), (
        "the factory and this test must cover the same six shapes"
    )

    for kind, expected in _RESIDUAL_FILES.items():
        plan_id = f"pdt-td-residual-{kind}"
        make_residual(plans_dir, plan_id, kind)

        plan_dir = plans_dir / plan_id
        assert plan_dir.is_dir(), kind
        for name in expected:
            assert (plan_dir / name).exists(), f"{kind}: {name}"

        # The leftover is invisible because of what it *is*, not because of
        # what it is called: an interview-phase plan with no task, no
        # execution and no verification never enters the scheduler's scope.
        seed = make_plan(db_path, plans_dir, plan_id, phase="interview")
        assert seed.expected_visible is False, kind

    # The two interview shapes are two different smoke scenarios: the same
    # file name, a different scenario behind it.
    first = (plans_dir / "pdt-td-residual-interview_only" / "interview.json").read_text(
        encoding="utf-8"
    )
    second = (
        plans_dir / "pdt-td-residual-interview_only_2" / "interview.json"
    ).read_text(encoding="utf-8")
    assert first != second, "the two interview shapes must differ"


# ---------------------------------------------------------------------------
# 4. The expectations
# ---------------------------------------------------------------------------

#: The data matrix: phase, tasks, execution, verification, heartbeat age,
#: and the facts each of them is expected to produce.
#:
#: The rows are the ones the test design names — the six leftovers, a plan
#: with tasks but no execution, execution only, a fresh and a stale
#: verification heartbeat, a queued plan, a terminal plan, an unknown phase,
#: and a plan whose name looks like a leftover but whose facts are real.
_SCENARIOS: tuple[tuple, ...] = (
    # phase, tasks, execution, verification, age,
    # task_count, has_execution, has_verification, alive, expected_visible
    ("interview", (), False, False, None,
     0, False, False, False, False),
    ("tasks_generation", ("completed", "voided"), False, False, None,
     2, False, False, False, True),
    ("executing", ("completed",), True, False, None,
     1, True, False, True, True),
    ("verification_running", ("completed",), False, True, 60,
     1, False, True, True, True),
    ("verification_running", ("completed",), False, True, 1200,
     1, False, True, False, True),
    ("queued", (), False, False, None,
     0, False, False, False, True),
    ("completed", ("completed",), True, True, 60,
     1, True, True, False, True),
    ("no_such_phase", (), False, False, None,
     0, False, False, False, True),
    ("interview", ("completed",), False, False, None,
     1, False, False, False, True),
)


def test_plan_seed_expectations_match_facts(tmp_path):
    """A seed says what the plan looks like — and production agrees."""
    db_path = tmp_path / "state.db"
    plans_dir = tmp_path / "plans"

    seeds = {}
    for index, scenario in enumerate(_SCENARIOS):
        (
            phase,
            tasks,
            execution,
            verification,
            age,
            task_count,
            has_execution,
            has_verification,
            alive,
            expected_visible,
        ) = scenario
        plan_id = f"pdt-td-scenario-{index}"
        seed = make_plan(
            db_path,
            plans_dir,
            plan_id,
            phase=phase,
            tasks=tasks,
            execution=execution,
            verification=verification,
            heartbeat_age_sec=age,
        )
        seeds[plan_id] = seed

        assert seed.task_count == task_count, (plan_id, seed)
        assert seed.has_execution is has_execution, (plan_id, seed)
        assert seed.has_verification is has_verification, (plan_id, seed)
        assert seed.alive is alive, (plan_id, seed)
        assert seed.expected_visible is expected_visible, (plan_id, seed)

    conn = sqlite3.connect(db_path)
    try:
        reader = PlanFactsReader(conn, plans_dir)
        facts = {row["plan_id"]: row for row in reader.plan_facts()}
        active = {row["plan_id"] for row in reader.active_plans()}

        for plan_id, seed in seeds.items():
            row = facts.get(plan_id)
            assert row is not None, f"{plan_id} is not in the plan facts"
            assert row["phase"] == seed.phase, (plan_id, row)
            assert row["task_count"] == seed.task_count, (plan_id, row)
            assert row["has_execution"] is seed.has_execution, (plan_id, row)
            assert row["has_verification"] is seed.has_verification, (plan_id, row)
            assert (plan_id in active) is seed.alive, (
                plan_id,
                "the production reader and the seed disagree about liveness",
            )
    finally:
        conn.close()