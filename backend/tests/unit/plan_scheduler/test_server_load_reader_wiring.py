"""The scheduler engine's load reader — wired into the **production** assembly.

Background
----------
The scheduler's panel draws 「并行 Agent 数」 — the **load** the working
plans carry.  The engine sums that load over the live plans through a
reader the caller injects (:func:`plan_scheduler.fleet.collect_agent_load`).
A reader that is not injected is a reader that is never called: the
engine then reads no load at all, every live plan is reported as
unreadable, and the number on the panel is a permanent zero — a fact
about the wiring, not about the fleet.

The production assembly (:func:`server._build_scheduler_engine`) is the
one place that hands the engine its collaborators, and the reader
belongs there: the task counts live in the task tables and the
verification counts live in the verification registries, and the
scheduler must not reach into either.

What these cases pin
--------------------
1. **The production assembly injects a reader.**  The engine the
   production builder produces carries a load reader, and it is not
   ``None``.  A reader nobody wired is a reader nobody can call.
2. **The reader answers the contract's number.**  A plan's load is the
   plan's tasks in progress plus the plan's verification points in
   progress — read through the readers the server already has, so the
   panel's number and the scheduler's number cannot disagree.
3. **The fleet reading is the one the panel draws.**  Through the
   production read model the load is the sum over the live plans, and a
   plan the reader cannot read is **named** (stale) rather than
   silently counted as zero.

The world the cases drive
-------------------------
The engine is the **production** one — built by
:func:`server._build_scheduler_engine` — and the reading is read through
the engine's own read model, which is what the panel's endpoint serves.
A fake engine would answer the question about the fake.

The worker is **not** started: these cases read the engine's read model,
and a worker would tick over the very rows the cases are about.  The
engine is bound by hand instead, which is what the worker's first tick
would have done.

Everything is hermetic: no network, no sleeping, no plan is started or
stopped, and the two readers the load is built from are stubbed — the
cases are about the **wiring** and the **arithmetic**, not about the
task table or the verification registry.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, Optional

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[3]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import server  # noqa: E402
from tests.fixtures.authority_harness import insert_plan_routing_row  # noqa: E402


#: The plan the cases make live.  It is not a real plan: the two
#: readers the load is built from are stubbed, so the plan needs
#: nothing on disk.
PLAN_ID = "p-load"

#: The task rows the stubbed task reader hands back.  Two are running
#: and two are not — the number that reaches the panel is the two.
TASK_ROWS: Dict[str, Dict[str, Any]] = {
    "t-1": {"status": "in_progress"},
    "t-2": {"status": "in_progress"},
    "t-3": {"status": "pending"},
    "t-4": {"status": "completed"},
}

#: The verification progress the stubbed verification reader hands back.
#: Three verification points are running.
VERIFICATION_PROGRESS: Dict[str, Any] = {
    "plan_id": PLAN_ID,
    "counts": {
        "total": 5,
        "completed": 1,
        "failed": 0,
        "skipped": 0,
        "in_progress": 3,
        "pending": 1,
    },
}

#: The load the contract names: two tasks in progress plus three
#: verification points in progress.
EXPECTED_LOAD = 5


@pytest.fixture
def stub_readers(monkeypatch) -> None:
    """Stub the two reads the load is built from.

    The **task** side is the task table's own bucket count, and the
    **verification** side is the verification progress read.  Both are
    stubbed here so the cases pin the wiring and the arithmetic rather
    than the contents of two stores that have their own cases.
    """
    monkeypatch.setattr(
        server, "_read_task_rows", lambda plan_id: dict(TASK_ROWS)
    )
    monkeypatch.setattr(
        server,
        "get_verification_progress",
        lambda plan_id: dict(VERIFICATION_PROGRESS),
    )


@pytest.fixture
def engine(monkeypatch) -> Iterator[Any]:
    """The production scheduler engine, built and bound.

    Built by the production builder, so the reader under test is the
    one the production assembly hands the engine — a reader wired into
    a test's own engine would answer the question about the test.
    """
    from plan_scheduler.engine import PlanSchedulerEngine

    monkeypatch.setattr(PlanSchedulerEngine, "start", lambda self: self)

    runtime = server._build_scheduler_engine()
    built = runtime.engine
    assert built is not None, "the scheduler engine could not be built"
    assert built._bind(), "the scheduler engine could not be bound"
    try:
        yield built
    finally:
        built.stop(timeout=5.0)


@pytest.fixture
def live_plan(isolated_data_root) -> Iterator[str]:
    """Make one plan live for the block, and clean up afterwards.

    The live set is the **authority's roster** — the same answer
    ``_live_plan_ids`` gives — and a plan is on it when its routing row
    declares an executor identity and the process facts say the
    executor is running.  The in-memory table (``server._execution_state``)
    is a record cache, not a roster: a record left there does not put a
    plan on the list any more, so the fixture writes the routing row the
    authority owns, through the harness that owns the writes in the
    test tree.

    The executor identity names **this** process: a live process, so the
    liveness probe answers truthfully instead of failing on a pid that
    is not there.  The row is written for the block only — the database
    is this test's own, so nothing outlives it.
    """
    conn = isolated_data_root.connect()
    try:
        insert_plan_routing_row(
            conn,
            PLAN_ID,
            current_phase="executing",
            executor_role="execution",
            executor_pid=os.getpid(),
        )
        conn.commit()
    finally:
        conn.close()
    try:
        yield PLAN_ID
    finally:
        server._execution_state.pop(PLAN_ID, None)


# ---------------------------------------------------------------------------
# 1 — the production assembly injects a reader
# ---------------------------------------------------------------------------


def test_the_production_assembly_injects_a_load_reader(engine: Any) -> None:
    """The engine the production builder produces carries a load reader.

    The reader is the engine's only way to learn what the working plans
    carry, and the production assembly is where it is handed over.
    A reader that is ``None`` is a reader that is never called: the
    fleet's load is then a permanent zero and every live plan is
    reported as unreadable — a fact about the wiring, not about the
    fleet.
    """
    assert engine._load_reader is not None, (
        "the production assembly built an engine with no load reader: "
        "the fleet's 「并行 Agent 数」 can only ever be zero"
    )
    assert callable(engine._load_reader)


# ---------------------------------------------------------------------------
# 2 — the reader answers the contract's number
# ---------------------------------------------------------------------------


def test_the_reader_answers_tasks_plus_verification_in_progress(
    engine: Any, stub_readers: None
) -> None:
    """A plan's load is its tasks in progress plus its verification points.

    The two counts come from the two reads the server already has — the
    task rows' own bucket count and the verification progress read — so
    the scheduler's number and the panel's number are the same number.

    The reader is reached through the engine the production builder
    produced: this is the reader the panel's endpoint ends up calling.
    """
    load = engine._load_reader(PLAN_ID)

    assert load == EXPECTED_LOAD, (
        f"the reader answered {load}, not {EXPECTED_LOAD}: the plan "
        "carries two tasks in progress and three verification points in "
        "progress"
    )


def test_a_plan_that_cannot_be_read_is_raised_not_swallowed(
    engine: Any, monkeypatch
) -> None:
    """A read that fails is raised — the engine names the plan instead.

    The engine's own contract is that a plan whose load cannot be read
    counts zero and is **named** as stale, and that only works if the
    reader says "I could not read this".  A reader that swallowed the
    failure and answered zero would make a broken plan look like an
    idle one, and the operator would never learn whose contribution is
    missing.
    """

    def _boom(_plan_id: str) -> Dict[str, Any]:
        raise RuntimeError("the verification registry could not be read")

    monkeypatch.setattr(server, "get_verification_progress", _boom)

    with pytest.raises(RuntimeError):
        engine._load_reader(PLAN_ID)


def test_a_plan_that_has_not_started_verifying_carries_no_verification_load(
    engine: Any, monkeypatch
) -> None:
    """"Verification not started" is an answer, and it counts zero.

    Every plan that is still executing is in that state, and it is a
    resting state rather than a fault: the plan carries no verification
    load at all.  The engine's failure contract is for reads that
    *fail*, and this one did not fail — so it must not make the plan
    stale, and it must not be answered as "could not read".
    """
    from fastapi import HTTPException

    def _not_started(_plan_id: str) -> Dict[str, Any]:
        raise HTTPException(404, {"error": "verification not started"})

    monkeypatch.setattr(server, "get_verification_progress", _not_started)
    monkeypatch.setattr(
        server,
        "_read_task_rows",
        lambda plan_id: {"t-1": {"status": "in_progress"}},
    )

    assert engine._load_reader(PLAN_ID) == 1


# ---------------------------------------------------------------------------
# 2b — the round's own model step is load too
# ---------------------------------------------------------------------------
#
# 2026-12-29: the panel said 「并行 Agent 0」 for twenty minutes while the
# judge was working.  The load counted verification *points*, and the judge
# is not a verification point — so the one sub-agent that was really busy
# was the one the number could not see.
#
# The step is read off the progress payload's own ``activity`` block, and
# it counts **once** — and only when no verification point is in flight
# (the points in flight are counted already).


def _progress(activity: Optional[Dict[str, Any]], in_progress: int) -> Dict[str, Any]:
    """A verification progress payload with the given activity."""
    payload: Dict[str, Any] = {
        "plan_id": PLAN_ID,
        "counts": {
            "total": 5,
            "completed": 1,
            "failed": 0,
            "skipped": 0,
            "in_progress": in_progress,
            "pending": 1,
        },
    }
    if activity is not None:
        payload["activity"] = activity
    return payload


@pytest.mark.parametrize(
    "kind",
    ["planning", "judging", "merge_audit"],
)
def test_the_round_model_step_is_load(
    engine: Any, monkeypatch, kind: str,
) -> None:
    """A round in a model step carries one sub-agent — even with no VP in flight.

    ``planning`` is the round asking the model for the verification plan,
    ``judging`` is the report judgment, ``merge_audit`` is the audit over
    the merged files.  In all three a model is working while
    ``counts["in_progress"]`` is zero.
    """
    monkeypatch.setattr(
        server,
        "_read_task_rows",
        lambda plan_id: {"t-1": {"status": "pending"}},
    )
    monkeypatch.setattr(
        server,
        "get_verification_progress",
        lambda plan_id: _progress({"kind": kind, "label": "…"}, 0),
    )

    assert engine._load_reader(PLAN_ID) == 1, (
        f"the round's {kind} step runs a model — it is load, even with no "
        "verification point in flight"
    )


def test_a_model_step_is_not_counted_twice(
    engine: Any, monkeypatch,
) -> None:
    """Points in flight are already counted — the step is not added on top.

    While verification points are running, the activity block is absent
    (the round names the point, not the step), so the load stays the
    points' own count.
    """
    monkeypatch.setattr(
        server,
        "_read_task_rows",
        lambda plan_id: {"t-1": {"status": "pending"}},
    )
    monkeypatch.setattr(
        server,
        "get_verification_progress",
        lambda plan_id: _progress({"kind": "judging", "label": "…"}, 3),
    )

    assert engine._load_reader(PLAN_ID) == 3, (
        "the three points in flight are the three sub-agents — the step "
        "must not be added on top of them"
    )


def test_a_step_that_runs_no_model_is_not_load(
    engine: Any, monkeypatch,
) -> None:
    """``summarizing`` is the executor's own bookkeeping — no model runs.

    It is the window between the last verification point and the
    judgment: aggregating verdicts.  Counting it would invent an agent.
    """
    monkeypatch.setattr(
        server,
        "_read_task_rows",
        lambda plan_id: {"t-1": {"status": "pending"}},
    )
    monkeypatch.setattr(
        server,
        "get_verification_progress",
        lambda plan_id: _progress({"kind": "summarizing", "label": "…"}, 0),
    )

    assert engine._load_reader(PLAN_ID) == 0


def test_a_finished_round_carries_no_load(
    engine: Any, monkeypatch,
) -> None:
    """A round that is over carries no activity at all — so no load.

    The progress payload only carries an ``activity`` block while the
    round is live.  A finished round that still says 「正在复核验证结论」
    in its log must not make the plan look busy.
    """
    monkeypatch.setattr(
        server,
        "_read_task_rows",
        lambda plan_id: {"t-1": {"status": "pending"}},
    )
    monkeypatch.setattr(
        server,
        "get_verification_progress",
        lambda plan_id: _progress(None, 0),
    )

    assert engine._load_reader(PLAN_ID) == 0


def test_the_panel_sees_the_round_that_is_judging(
    live_plan: str, engine: Any, monkeypatch
) -> None:
    """The panel's 「并行 Agent」 counts the round that is judging.

    This is the **production path**: the read model the panel's endpoint
    serves, read through the engine the production builder produced.
    A round in the judgment phase has no verification point in flight —
    the judge is not a point — and the panel used to say 「并行 Agent 0」
    for the twenty minutes the judgment took.
    """
    monkeypatch.setattr(
        server,
        "_read_task_rows",
        lambda plan_id: {"t-1": {"status": "pending"}},
    )
    monkeypatch.setattr(
        server,
        "get_verification_progress",
        lambda plan_id: _progress(
            {"kind": "judging", "label": "⚖️ 正在复核验证结论"}, 0,
        ),
    )

    document = engine.snapshot()
    fleet = document["fleet"]

    assert fleet["agent_load"] == 1, (
        f"the round that is judging is work the fleet carries — got {fleet!r}"
    )
    assert fleet["stale_plans"] == [], fleet


# ---------------------------------------------------------------------------
# 3 — the fleet reading is the one the panel draws
# ---------------------------------------------------------------------------


def test_the_fleet_reading_carries_the_load_of_the_live_plans(
    live_plan: str, engine: Any, stub_readers: None
) -> None:
    """Through the production read model the load is the sum of the live plans.

    The panel's 「并行 Agent 数」 is read out of the fleet block of the
    read model, so this is the number the operator actually sees.  One
    live plan carrying five points of work makes a fleet load of five,
    and no plan is reported as stale — the reader answered every plan.
    """
    document = engine.snapshot()
    fleet = document["fleet"]

    assert fleet["agent_load"] == EXPECTED_LOAD, fleet
    assert fleet["stale_plans"] == [], (
        f"the live plan was reported as unreadable: {fleet['stale_plans']!r}"
    )


def test_the_fleet_names_a_plan_the_reader_cannot_read(
    live_plan: str, engine: Any, monkeypatch
) -> None:
    """A plan the reader cannot read counts zero — and is named.

    The degradation is the engine's, not the reader's: the reader
    raises, the engine counts the plan zero and hands the id back.  The
    operator then sees a load that is short and sees whose
    contribution is missing, instead of a number that is quietly wrong.
    """
    monkeypatch.setattr(
        server, "_read_task_rows", lambda plan_id: dict(TASK_ROWS)
    )

    def _boom(_plan_id: str) -> Dict[str, Any]:
        raise RuntimeError("the verification registry could not be read")

    monkeypatch.setattr(server, "get_verification_progress", _boom)

    document = engine.snapshot()
    fleet = document["fleet"]

    assert fleet["agent_load"] == 0, fleet
    assert fleet["stale_plans"] == [PLAN_ID], fleet
