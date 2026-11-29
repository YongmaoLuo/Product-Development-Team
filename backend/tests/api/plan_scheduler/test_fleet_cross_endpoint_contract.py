"""The active endpoint and the scheduler state read **one** fleet.

Background
----------
Two endpoints answer the same question — *how many plans are working
right now* — and they used to answer it two different ways:

* ``GET /api/scheduler/state`` → ``fleet.plan_count``: the number the
  operator's panel draws as "used", taken from the scheduler's facts;
* ``GET /api/system/active`` → ``total_active``: the number of entries
  the backend is tracking, taken from the two in-memory tables.

The two numbers are different **dimensions** — a plan executing *and*
verifying at the same time is two entries and **one** plan — and
neither endpoint said which was which.  So the panel drew one number,
the API answered another, and nothing in either answer told the reader
that they were counting different things.

The active endpoint now reads the **same projection** the scheduler
state endpoint hands on — the fleet's own reading — and carries the two
fields that make the dimensions explicit:

``plan_count``
    how many **plans** are working, the scheduler's own number;
``active_entries``
    how many **entries** the backend is tracking, with the unit that
    says so (``active_entries_label``).

``total_active`` stays where it was: the same entry count, under its
old name, still an ``int``.  It is what the panel reads for the number
of agents in flight, and it is kept for compatibility.

What these cases pin
--------------------
* the two endpoints' plan counts are the **same number** — and it is 4;
* a plan working on both sides is counted **once** among the plans and
  **twice** among the entries;
* ``total_active`` is still there, still an ``int``, and still the
  entry count;
* an idle system answers **0** for the plan count and carries the
  label — an empty answer is an answer, not a missing key.

The world the cases drive
-------------------------
A **real engine** behind the **mounted app**.  The engine is built by
the production builder (:func:`server._build_scheduler_engine`), so the
facts reader behind ``fleet.plan_count`` is the production one — the
one that was handed :func:`server._live_plan_ids`.  A fake engine
would answer the question about the fake, and the whole point of these
cases is that the two endpoints read *one* projection.

The worker is **not** started: these cases read the engine's snapshot,
and a worker would tick over the very rows the cases are about.  The
engine is bound by hand instead, which is what the worker's first tick
would have done.

The guard header
----------------
Every request here carries ``X-PDT-Request: 1``: the request guard is
middleware over every ``/api/`` path, so a request without the header
never reaches a handler at all.  The suite's hermetic environment
injects the header into every ``TestClient``, which is why the calls
below do not spell it out — and why a 403 in this file would mean the
route sits outside the guarded surface rather than that the caller
forgot a header.

Why this directory has no ``__init__.py``
-----------------------------------------
The production package is called ``plan_scheduler``, and so is this
directory.  A package marker here would make pytest import this
directory as the **top-level** package ``plan_scheduler``, and the name
would then mean two different things at once.  This directory
deliberately has none — the sibling files say the whole of it.
"""

from __future__ import annotations

import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator

import pytest
from fastapi.testclient import TestClient

_BACKEND_DIR = Path(__file__).resolve().parents[3]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import server  # noqa: E402


client = TestClient(server.app)

#: The scheduler's read model — ``fleet.plan_count`` lives here.
STATE_PATH = "/api/scheduler/state"

#: The active endpoint — ``plan_count`` and ``total_active`` live here.
ACTIVE_PATH = "/api/system/active"

#: The plan that works on **both** sides: it executes and it verifies
#: at the same time.  It is two entries and one plan.
DUAL_PLAN_ID = "p-dual"

#: The plans that only execute — two of them, so with the dual plan
#: there are three executions.
EXECUTION_PLAN_IDS = ("p-exec-1", "p-exec-2")

#: The plan that only verifies — one of it, so with the dual plan
#: there are two verifications.
VERIFICATION_PLAN_IDS = ("p-ver-1",)

#: Three executions and two verifications, one of the plans on both
#: sides — four plans, five entries.
EXPECTED_PLAN_COUNT = 4
EXPECTED_ACTIVE_ENTRIES = 5


# ---------------------------------------------------------------------------
# The helpers
# ---------------------------------------------------------------------------


@contextmanager
def _busy_fleet() -> Iterator[None]:
    """Make three executions and two verifications live for the block.

    The records are the shapes the two tables really hold: an execution
    record says it is running and has not ended, a verification record
    says its round is cycling.  Both are read through the predicates
    that decide what "working" means, so these records are alive.

    One plan is on **both** sides — it executes and it verifies — which
    is the case the two numbers have to tell apart: five entries, four
    plans.

    Both tables are cleaned up afterwards.  They are process globals,
    and a record left behind would decide the next case's answer.
    """
    server._execution_state.update({
        plan_id: {"status": "running", "ended_at": None}
        for plan_id in EXECUTION_PLAN_IDS
    })
    server._execution_state[DUAL_PLAN_ID] = {
        "status": "running",
        "ended_at": None,
    }
    server._verification_state.update({
        plan_id: {"verification_status": "running", "thread": None}
        for plan_id in VERIFICATION_PLAN_IDS
    })
    server._verification_state[DUAL_PLAN_ID] = {
        "verification_status": "running",
        "thread": None,
    }
    try:
        yield
    finally:
        server._execution_state.clear()
        server._verification_state.clear()


@pytest.fixture
def scheduler(monkeypatch) -> Iterator[Any]:
    """The production scheduler engine, bound and hung on the app.

    The engine is the production one: it is built by the production
    builder, so the facts reader behind ``fleet.plan_count`` is the
    production reader — the one that was handed
    :func:`server._live_plan_ids`.  A reader that was not handed it
    would answer from the database's rows alone, and the two endpoints
    would disagree — which is exactly what these cases are about, so a
    fake would answer the question about the fake.

    The worker is not started (see the module docstring), so the engine
    is bound by hand: that is the binder the worker's first tick would
    have called.
    """
    from plan_scheduler.engine import PlanSchedulerEngine

    monkeypatch.setattr(PlanSchedulerEngine, "start", lambda self: self)

    runtime = server._build_scheduler_engine()
    engine = runtime.engine
    assert engine is not None, "the scheduler engine could not be built"
    assert engine._bind(), "the scheduler engine could not be bound"

    monkeypatch.setattr(
        server.app.state, "scheduler_engine", engine, raising=False
    )
    try:
        yield engine
    finally:
        # The engine opened the database itself, so stopping it gives
        # the connection back.
        engine.stop()


def _active() -> Dict[str, Any]:
    """The active endpoint's answer, as the API says it."""
    response = client.get(ACTIVE_PATH)
    assert response.status_code == 200, response.text
    return response.json()


def _fleet() -> Dict[str, Any]:
    """The scheduler's fleet reading, as the panel reads it."""
    response = client.get(STATE_PATH)
    assert response.status_code == 200, response.text
    return response.json()["fleet"]


# ---------------------------------------------------------------------------
# 1 — the two endpoints read one projection
# ---------------------------------------------------------------------------


def test_plan_count_matches_scheduler_state(scheduler: Any) -> None:
    """The two endpoints' plan counts are the **same** number.

    Not "the same today" — the *same number*, read from the same
    projection.  The scheduler state endpoint hands the fleet's reading
    on unchanged, and the active endpoint reads that very reading, so
    the two cannot drift apart the way two counters do.

    Four plans are working here: three that execute, one that verifies,
    and one that does both — four plans, five entries.
    """
    with _busy_fleet():
        active = _active()
        fleet = _fleet()

    assert active["plan_count"] == EXPECTED_PLAN_COUNT, active
    assert fleet["plan_count"] == EXPECTED_PLAN_COUNT, fleet
    assert active["plan_count"] == fleet["plan_count"], (
        f"the active endpoint says {active['plan_count']} plan(s) are "
        f"working while the scheduler state says {fleet['plan_count']} — "
        "the two answers are read from two places and must not be "
        "allowed to drift apart"
    )


# ---------------------------------------------------------------------------
# 2 — a plan on both sides is one plan
# ---------------------------------------------------------------------------


def test_plan_count_dedupes_dual_activity(scheduler: Any) -> None:
    """A plan that executes *and* verifies is **one** plan.

    It holds one slot, not two.  Counting it twice would say the
    scheduler is over capacity while it is not — the same mistake the
    live plan set exists to prevent.

    The **entries** are a different dimension and are counted as they
    are: the dual plan is two entries, so five entries belong to four
    plans.
    """
    with _busy_fleet():
        active = _active()

    assert active["plan_count"] == EXPECTED_PLAN_COUNT, active
    assert active["active_entries"] == EXPECTED_ACTIVE_ENTRIES, active
    assert active["total_active"] == EXPECTED_ACTIVE_ENTRIES, active
    assert active["execution_running"] == 3, active
    assert active["verification_running"] == 2, active


# ---------------------------------------------------------------------------
# 3 — the compatibility field stays
# ---------------------------------------------------------------------------


def test_total_active_preserved(scheduler: Any) -> None:
    """``total_active`` is still there, still an int, still the entries.

    It is the field the panel reads for the number of agents in flight
    and it is read by the frontend's own wiring gate
    (``tests/static_gates/test_scheduler_agent_count_wiring.py``), so it
    does not move: the same number, under the old name.
    """
    with _busy_fleet():
        active = _active()

    assert "total_active" in active, active
    assert isinstance(active["total_active"], int), active
    assert not isinstance(active["total_active"], bool), active
    assert active["total_active"] == EXPECTED_ACTIVE_ENTRIES, active
    assert active["total_active"] == active["active_entries"], active


# ---------------------------------------------------------------------------
# 4 — nothing working is an answer
# ---------------------------------------------------------------------------


def test_empty_state_returns_zero_plan_count(scheduler: Any) -> None:
    """Nothing working → the plan count is **0**, and the label is there.

    An empty answer is an answer.  The idle case is the one that breaks
    a count written as "the first element of something": the endpoint
    that answers "0" on the busy path and "nothing at all" on the idle
    one leaves the reader guessing which state it is looking at.

    The label travels with the number even here — a reader that gets a
    count with no unit cannot tell a plan count from an entry count.
    """
    server._execution_state.clear()
    server._verification_state.clear()

    active = _active()

    assert active["plan_count"] == 0, active
    assert active["active_entries"] == 0, active
    assert active["total_active"] == 0, active
    assert active["active_entries_label"], active


# ---------------------------------------------------------------------------
# 5 — no scheduler is a fallback, not a failure
# ---------------------------------------------------------------------------


def test_plan_count_falls_back_without_a_scheduler(
    scheduler: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No scheduler on the app → the process's own tables answer.

    The endpoint is polled by the supervisor and by the heartbeat, and a
    backend that has not started its scheduler yet — or has stopped it —
    still has to answer.  A 503 here would take the poller down with
    it, so the fallback is the process's own tables: the two sides
    unioned by plan id, which is the same rule the fleet uses.

    The number is therefore still **4** — three executions, two
    verifications, one plan on both sides — and the endpoint answers
    200.
    """
    monkeypatch.setattr(
        server.app.state, "scheduler_engine", None, raising=False
    )

    with _busy_fleet():
        response = client.get(ACTIVE_PATH)

    assert response.status_code == 200, response.text
    active = response.json()
    assert active["plan_count"] == EXPECTED_PLAN_COUNT, active
    assert active["active_entries"] == EXPECTED_ACTIVE_ENTRIES, active
    assert active["active_entries_label"], active
