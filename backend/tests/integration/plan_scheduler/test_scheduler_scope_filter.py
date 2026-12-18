"""Integration tests: the scheduler's scope filter, over HTTP.

Background
----------
The scheduler's panel draws one card per plan, and the panel's plan list
is **not** the plan list — it is the panel's *scope*: the plans the
scheduler has something to do with.  A plan is in scope when it carries
one of the three facts the scheduler already reads — a task, an
execution, a verification.  A plan that carries none of the three and
is still in a creation phase is a leftover of finished work, and a
leftover is not a plan anybody is working on.

The dangerous way to get this wrong is to filter on the plan's **name**.
Six leftovers in the operator's own tree happen to be called ``p1``,
``plan``, ``start``, ``vp-probe``, ``smoke-e2e-20260926`` and
``smoke-degraded-20260926``, and a name filter would hide those six —
until the next leftover is called something else, and until a real plan
is called ``p1``.  So the criterion is **facts**, and the cases below
keep the facts and the names apart:

* the six leftover **shapes** are hidden whatever they are called;
* a plan whose **name** looks like a leftover but which carries facts is
  shown;
* a plan whose **name** looks like a real project but which carries no
  facts at all is hidden.

The most dangerous degeneration is the quiet one: an implementation that
cannot read ``plan_tasks`` drops the "has a task" clause, the criterion
becomes "never executed and still creating", and the plans that have
generated their tasks and are waiting to start — the very plans the
scheduler is about to pick up — disappear from the page without a word.
A hidden real plan is worse than an extra leftover card, so the cases
below pin the task-bearing plan explicitly.

What this file holds down
-------------------------
1. **The scope filter, over HTTP.**  Six leftover shapes out, the real
   plans in, and the two name counter-examples each on the side their
   facts put them.
2. **A failure is not half an answer.**  When the facts cannot be read
   the answer is the idle document — ``200``, no cards, no trace of the
   plan that was on the page a moment ago.  A document whose cards are
   quietly missing would hide a plan without saying so.
3. **The filter is not an authorization.**  A plan the panel does not
   draw is still a plan: it is still in the listing, and its status is
   still readable.  The filter decides which **cards** are drawn and
   nothing else.
4. **The filter does not move the numbers.**  The fleet's reading and
   the count beside it are the same before the filter and after it —
   hiding every card changes neither — and the plan listing is
   byte-for-byte the same.

Why a real engine and not a stand-in
------------------------------------
The filter is a projection, but the chain that produces it is not: the
facts are read by the **production** reader out of the **production**
schema, they travel on the **production** engine's state, and the
**production** builder turns that state into the document the route
answers with.  A stand-in engine would answer a different question —
"does a filter of my own design hide these rows?" — and would pass
while the production chain was broken.

So the cases below drive the real thing: a real SQLite file carrying
the production schema, real plan directories, the real facts reader, the
real engine and the real builder, mounted on the real application and
read through a real ``TestClient``.  Only three things are the case's
own: the clock (it is injected, never monkeypatched — ``time.time``
belongs to the whole process), the lifecycle (the commands would go
through it, and no case here asks for one) and the sink (it writes the
decisions down and touches nothing else).

The scope of the filter
-----------------------
The scope decides the **cards** and nothing else.  The plan is still
there, the fleet still counts it the way the fleet counts every plan,
and the count the panel draws beside the fleet is the same before the
filter and after it.  A filter that counted as it went would move the
number on the page every time a leftover came and went, and the
operator would have no way of telling that the number had moved.
"""

from __future__ import annotations

import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Set, Tuple

import pytest
from fastapi.testclient import TestClient

_BACKEND_DIR = Path(__file__).resolve().parents[3]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import server  # noqa: E402
from plan_scheduler.capacity import CapacityLedger  # noqa: E402
from plan_scheduler.commands import CommandExecutor  # noqa: E402
from plan_scheduler.config import SchedulerConfig  # noqa: E402
from plan_scheduler.engine import PlanSchedulerEngine  # noqa: E402
from plan_scheduler.facts import PlanFactsReader  # noqa: E402
from plan_scheduler.snapshot import build  # noqa: E402
from plan_scheduler.store import SqliteSchedulerStore  # noqa: E402
from state_machine.db.connection import open as open_state_db  # noqa: E402
from tests.fixtures.scheduler_truth import (  # noqa: E402
    RESIDUAL_KINDS,
    make_plan,
    make_residual,
)


#: The endpoint under test — the panel's read model.
STATE_PATH = "/api/scheduler/state"

#: The listing the filter must not touch.
PLANS_PATH = "/api/plans"

#: One plan's own status — the third reader of the same plan.
STATUS_PATH = "/api/plan/{plan_id}/status"


# ---------------------------------------------------------------------------
# The world: what the cases read
# ---------------------------------------------------------------------------

#: The phase a plan is in while it has not been worked on yet.  It is a
#: **creation** phase, so a plan in it with no facts at all is a
#: leftover — the shape the filter has to drop.
CREATION_PHASE = "interview"

#: The six leftover shapes, one id each.  The ids carry the shape's own
#: name and nothing else: the filter never reads them, and neither does
#: anything else here.
RESIDUAL_IDS: Tuple[str, ...] = tuple(
    "pdt-td-residual-{0}".format(kind.replace("_", "-"))
    for kind in RESIDUAL_KINDS
)

#: A plan that has generated its tasks and has not started yet.  It is
#: in a creation phase and has no execution and no verification, so the
#: **task** is the only thing that can keep it on the page.
TASKS_ONLY_ID = "pdt-td-tasks-only"

#: A plan that is executing — the scheduler is working on it.
EXECUTING_ID = "pdt-td-executing"

#: A plan that is verifying — it holds a slot too.
VERIFYING_ID = "pdt-td-verifying"

#: A plan that is waiting for its turn.  It carries no facts at all, and
#: it is **not** in a creation phase, so it stays on the page.
QUEUED_ID = "pdt-td-queued"

#: The four real plans of the world.
REAL_IDS: Tuple[str, ...] = (
    TASKS_ONLY_ID,
    EXECUTING_ID,
    VERIFYING_ID,
    QUEUED_ID,
)

#: A plan whose **name** looks like a leftover but which carries a
#: completed task: it is a real plan, and the filter has to show it.
LOOKS_RESIDUAL_ID = "smoke-new-20991231"

#: A plan whose **name** looks like a real project but which carries no
#: facts at all: it is a leftover, and the filter has to hide it.
LOOKS_REAL_ID = "20261001-real-project"

#: Every plan of the world.
ALL_IDS: Tuple[str, ...] = (
    RESIDUAL_IDS + REAL_IDS + (LOOKS_RESIDUAL_ID, LOOKS_REAL_ID)
)

#: The plans the scope keeps: the four real ones and the one whose name
#: looks like a leftover.
EXPECTED_VISIBLE_IDS: Set[str] = set(REAL_IDS) | {LOOKS_RESIDUAL_ID}

#: The plans the scope drops: the six leftover shapes and the one whose
#: name looks like a real project.
EXPECTED_HIDDEN_IDS: Set[str] = set(RESIDUAL_IDS) | {LOOKS_REAL_ID}


# ---------------------------------------------------------------------------
# The doubles — the three things that are the case's own
# ---------------------------------------------------------------------------


class NullLifecycle:
    """The lifecycle the operator's commands would go through.

    The tick does not stop or start anything by itself — it decides, and
    the sink carries the decisions out — so the commands are the only
    thing that would ever reach the lifecycle, and no case here asks
    for one.
    """

    def start_plan(self, plan_id: str, spec: Any = None) -> Any:
        """Start the plan."""
        return None

    def stop_plan(self, plan_id: str, requeue: bool = False) -> Any:
        """Stop the plan."""
        return None

    def pause_plan(self, plan_id: str) -> Any:
        """Park the plan."""
        return None

    def requeue_plan(self, plan_id: str) -> Any:
        """Put the plan back into the waiting phase."""
        return None


class NullSink:
    """The exit that only says what it decided — the dry-run one.

    It writes the decisions down and touches nothing else, so a case can
    see what the tick decided without the world moving under it.
    """

    def __init__(self) -> None:
        self.batches: List[List[Dict[str, Any]]] = []

    def apply(self, decisions: Any) -> List[Dict[str, Any]]:
        """Write the decisions down and hand back what they were."""
        batch = [dict(decision) for decision in decisions]
        self.batches.append(batch)
        return batch


class StaticConfigLoader:
    """A configuration loader that always answers the same snapshot."""

    def __init__(self, **overrides: Any) -> None:
        self.config = SchedulerConfig(**overrides)

    def current(self) -> SchedulerConfig:
        """Return the snapshot."""
        return self.config


# ---------------------------------------------------------------------------
# The world
# ---------------------------------------------------------------------------


@dataclass
class World:
    """What a case drives: the engine and the readers around it.

    Attributes:
        client: the mounted application, read over HTTP.
        engine: the production engine under test.
        facts: the production facts reader the engine reads through.
        conn: the case's own connection on the case's own database.
        plans_root: the plans tree the case reads.
        db_path: the case's own state database.
    """

    client: TestClient
    engine: Any
    facts: Any
    conn: sqlite3.Connection
    plans_root: Path
    db_path: Path

    # -- the reads ---------------------------------------------------------

    def state(self) -> Dict[str, Any]:
        """Return the scheduler's read model, as the panel gets it.

        The route answers from a five-second cache, so the cache is
        dropped before every read: a comparison of two read models that
        both came out of the cache would prove nothing.  (The listing
        below is dropped for the same reason, and says so.)
        """
        server.invalidate_scheduler_state_cache()
        response = self.client.get(STATE_PATH)
        assert response.status_code == 200, response.text
        return response.json()

    def visible_ids(self) -> Set[str]:
        """Return the ids of the plans the panel draws."""
        return {row["plan_id"] for row in self.state()["plans"]}

    def listing(self) -> List[Dict[str, Any]]:
        """Return the plan listing, read fresh.

        The route answers from a two-second cache, so the cache is
        dropped before every read: a comparison of two listings that
        both came out of the cache would prove nothing.
        """
        server.invalidate_plans_cache()
        response = self.client.get(PLANS_PATH)
        assert response.status_code == 200, response.text
        return response.json()

    def listed_ids(self) -> Set[str]:
        """Return the ids the plan listing carries."""
        return {str(row["id"]) for row in self.listing()}

    def facts_of(self, plan_id: str) -> Dict[str, Any]:
        """Return one plan's fact row, as the reader writes it."""
        for row in self.facts.plan_facts():
            if row["plan_id"] == plan_id:
                return row
        raise AssertionError(
            "the reader knows no plan called {0!r}".format(plan_id)
        )


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    """Build the world the cases read, and take it away afterwards.

    The world is a real SQLite file carrying the production schema, a
    real plans tree, the production reader, the production engine and
    the production builder — mounted on the application the panel
    really reads.
    """
    plans_root = tmp_path / "plans"
    db_path = tmp_path / "state.db"

    # The suite's own isolation already points the module global and the
    # environment at this case's root; saying so here makes the world
    # self-contained instead of depending on which fixture put it there.
    monkeypatch.setattr(server, "PLANS_DIR", plans_root, raising=False)
    monkeypatch.setenv("PDT_PLANS_DIR", str(plans_root))
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(db_path))

    # --- the six leftover shapes ---------------------------------------
    # A creation phase, no tasks, no execution, no verification — and
    # the files a finished run leaves behind.  The ids are the shape's
    # own name; the filter never reads them.
    for plan_id, kind in zip(RESIDUAL_IDS, RESIDUAL_KINDS):
        make_plan(db_path, plans_root, plan_id, phase=CREATION_PHASE)
        make_residual(plans_root, plan_id, kind)

    # --- the four real plans -------------------------------------------
    # The one that has generated its tasks and has not started yet, the
    # one that is executing, the one that is verifying, and the one that
    # is waiting for its turn.
    make_plan(
        db_path,
        plans_root,
        TASKS_ONLY_ID,
        phase=CREATION_PHASE,
        tasks=("completed",),
    )
    make_plan(
        db_path,
        plans_root,
        EXECUTING_ID,
        phase="executing",
        execution=True,
    )
    make_plan(
        db_path,
        plans_root,
        VERIFYING_ID,
        phase="verification_running",
        verification=True,
    )
    make_plan(db_path, plans_root, QUEUED_ID, phase="queued")

    # --- the two name counter-examples ----------------------------------
    # One looks like a leftover and carries a task; one looks like a
    # real project and carries nothing at all.
    make_plan(
        db_path,
        plans_root,
        LOOKS_RESIDUAL_ID,
        phase=CREATION_PHASE,
        tasks=("completed",),
    )
    make_plan(db_path, plans_root, LOOKS_REAL_ID, phase=CREATION_PHASE)

    # --- the production chain -------------------------------------------
    conn = open_state_db(db_path)
    facts = PlanFactsReader(conn, plans_root)
    store = SqliteSchedulerStore()
    ledger = CapacityLedger(store, facts, conn=conn)
    config_loader = StaticConfigLoader(
        enabled=True,
        capacity=6,
        min_runtime_seconds=600.0,
        tick_seconds=0.01,
        command_timeout_seconds=10.0,
    )
    commands = CommandExecutor(
        store,
        ledger,
        NullLifecycle(),
        facts=facts,
        conn=conn,
        capacity=6,
        min_runtime_seconds=600.0,
        config_provider=config_loader,
    )
    engine = PlanSchedulerEngine(
        config_loader=config_loader,
        store=store,
        facts=facts,
        ledger=ledger,
        commands=commands,
        sink=NullSink(),
        conn=conn,
        plans_dir=plans_root,
        load_reader=lambda plan_id: 2,
    )

    # The handle the lifespan hangs the engine on — the same one the
    # panel's request reads.
    monkeypatch.setattr(
        server.app.state, "scheduler_engine", engine, raising=False
    )

    try:
        yield World(
            client=TestClient(server.app),
            engine=engine,
            facts=facts,
            conn=conn,
            plans_root=plans_root,
            db_path=db_path,
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# The helpers
# ---------------------------------------------------------------------------


def fleet_reading(fleet: Dict[str, Any]) -> Dict[str, Any]:
    """Return the fleet's reading without its generation stamp.

    The stamp says **when** the reading was computed, so two readings
    taken a moment apart carry two stamps — that is the clock moving,
    not the filter moving the numbers.  Every other field is the
    reading proper, and the reading proper is what has to be equal.
    """
    return {
        key: value for key, value in fleet.items() if key != "computed_at"
    }


# ---------------------------------------------------------------------------
# 1. The scope filter
# ---------------------------------------------------------------------------


def test_residual_shapes_hidden_real_plans_visible(world: World) -> None:
    """The six leftover shapes are not on the page; the real plans are.

    The leftovers are the shapes a finished run leaves behind: a
    creation phase and no facts at all.  The panel does not draw them.
    The plans that did something are drawn, every one of them.

    The assertion is on the **whole** set, not on a containment: a
    filter that hid the real plans and the leftovers alike would pass a
    containment check, and an extra card nobody asked for is a card the
    operator has to read.
    """
    visible = world.visible_ids()

    assert visible == EXPECTED_VISIBLE_IDS, sorted(visible)

    # The six leftover shapes are out, one by one — the shapes, not the
    # names: the filter is asked the same question about each of them.
    for plan_id in RESIDUAL_IDS:
        assert plan_id not in visible, (
            "the leftover shape {0!r} is on the page: {1!r}".format(
                plan_id, sorted(visible)
            )
        )

    # And the four real plans are in, one by one.
    for plan_id in REAL_IDS:
        assert plan_id in visible, (
            "the real plan {0!r} is not on the page: {1!r}".format(
                plan_id, sorted(visible)
            )
        )


def test_tasks_only_plan_visible(world: World) -> None:
    """A plan that has generated its tasks and has not started is drawn.

    This is the case the whole criterion exists for.  The plan is in a
    **creation** phase, it has **no** execution and **no** verification
    — the only fact it carries is its task — and it is a plan the
    scheduler is about to pick up.

    An implementation that cannot read ``plan_tasks`` drops this clause,
    and the criterion quietly becomes "never executed and still
    creating": the plan disappears, silently, and the operator is never
    told.  The facts are asserted here as well as the visibility, so
    the case says *why* the plan is on the page and not merely that it
    is.
    """
    facts = world.facts_of(TASKS_ONLY_ID)

    assert facts["phase"] == CREATION_PHASE, facts
    assert facts["task_count"] == 1, facts
    assert facts["has_execution"] is False, facts
    assert facts["has_verification"] is False, facts

    assert TASKS_ONLY_ID in world.visible_ids(), sorted(world.visible_ids())


# ---------------------------------------------------------------------------
# 2. The two name counter-examples
# ---------------------------------------------------------------------------


def test_name_looks_residual_but_has_facts_visible(world: World) -> None:
    """A plan called like a leftover is drawn when it carries facts.

    The name is not evidence.  ``smoke-new-20991231`` is called like
    one of the leftovers, and it is a creation phase with a completed
    task — a real plan, waiting for its turn.  A filter that read names
    would hide it, and the next real plan called the same way would be
    hidden with it.
    """
    facts = world.facts_of(LOOKS_RESIDUAL_ID)

    assert facts["phase"] == CREATION_PHASE, facts
    assert facts["task_count"] == 1, facts
    assert facts["has_execution"] is False, facts
    assert facts["has_verification"] is False, facts

    assert LOOKS_RESIDUAL_ID in world.visible_ids(), sorted(
        world.visible_ids()
    )


def test_name_looks_real_but_zero_facts_hidden(world: World) -> None:
    """A plan called like a real project is hidden when it has no facts.

    ``20261001-real-project`` is called like a real project and it is a
    creation phase with nothing at all — no task, no execution, no
    verification.  It is a leftover, and the criterion is the facts, so
    it is hidden.

    And hidden is **hidden from the panel**, not gone: the listing
    still carries it and its status is still readable.  The filter
    decides which cards are drawn; it decides nothing about whether a
    plan exists.
    """
    facts = world.facts_of(LOOKS_REAL_ID)

    assert facts["phase"] == CREATION_PHASE, facts
    assert facts["task_count"] == 0, facts
    assert facts["has_execution"] is False, facts
    assert facts["has_verification"] is False, facts

    assert LOOKS_REAL_ID not in world.visible_ids(), sorted(
        world.visible_ids()
    )

    # The plan is still a plan: the listing carries it ...
    listed = world.listed_ids()
    assert LOOKS_REAL_ID in listed, sorted(listed)

    # ... and its status is still readable.
    response = world.client.get(STATUS_PATH.format(plan_id=LOOKS_REAL_ID))
    assert response.status_code == 200, response.text


# ---------------------------------------------------------------------------
# 3. The failure is not half an answer
# ---------------------------------------------------------------------------


def test_plan_facts_error_returns_idle_document(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the facts cannot be read, the answer is the idle document.

    The chain is the production one: the reader raises, the snapshot
    raises, and the route answers with the idle document.  Half a set
    of facts would hide the plans it did not read, and a hidden plan is
    the one failure the cards must not have — so the answer is "nothing
    is running", which is a thing the operator can see, and not a
    document whose cards are quietly missing.

    The idle document is the one an empty state builds, so the case
    also pins that an empty state is an empty list of cards and not an
    error.
    """
    assert build({})["plans"] == [], "an empty state has no cards"

    def boom() -> List[Dict[str, Any]]:
        raise RuntimeError("the card facts could not be read")

    monkeypatch.setattr(world.facts, "plan_facts", boom)

    response = world.client.get(STATE_PATH)

    assert response.status_code == 200, response.text
    body = response.json()

    # No cards at all — not the cards that could be read before the
    # failure, and not the cards of the plans that happen to be there.
    assert body["plans"] == [], body["plans"]
    # The fleet is a **complete reading** with the numbers at zero, not
    # an empty block: an absent number is a number the panel has to
    # guess at, and a panel that guesses is a panel that lies.
    assert body["fleet"]["plan_count"] == 0, body["fleet"]
    assert body["fleet"]["agent_load"] == 0, body["fleet"]
    assert body["fleet"]["active_entries"] == 0, body["fleet"]
    assert body["fleet"]["ledger_used"] == 0, body["fleet"]
    assert body["fleet"]["stale_plans"] == [], body["fleet"]
    assert body["fleet"]["over_capacity"] is False, body["fleet"]
    assert body["fleet"]["high_load"] is False, body["fleet"]
    assert body["fleet"]["computed_at"], body["fleet"]
    assert body["capacity"]["used"] == 0, body["capacity"]

    # And no plan leaks into the answer: not by name, and not by the
    # path of the world the case ran in.
    for plan_id in ALL_IDS:
        assert plan_id not in response.text, plan_id
    assert str(world.plans_root) not in response.text, (
        "the idle document must not carry the path of the case's world"
    )
    assert "Traceback" not in response.text, (
        "the idle document must not carry the failure that produced it"
    )


# ---------------------------------------------------------------------------
# 4. The filter moves nothing else
# ---------------------------------------------------------------------------


def test_scope_filter_does_not_change_fleet_or_plans_api(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The filter decides the cards, and nothing else.

    Two things are pinned here, and both of them are about what the
    filter must **not** do:

    * the **numbers** — the fleet's reading and the count beside it are
      the same whether every card is drawn or none of them is.  A
      filter that counted as it went would move the number on the page
      every time a leftover came and went, and the operator would have
      no way of telling that the number had moved;
    * the **listing** — ``GET /api/plans`` answers the same before the
      filter and after it, and it still carries the plans the panel
      does not draw.  The panel's scope is the panel's business; the
      sidebar is the sidebar's.
    """
    baseline = world.state()
    baseline_fleet = baseline["fleet"]
    baseline_reading = fleet_reading(baseline_fleet)
    baseline_used = baseline["capacity"]["used"]
    baseline_listing = world.listing()

    assert baseline_fleet, (
        "the world has working plans, so the fleet is not empty: the "
        "case below would prove nothing"
    )
    assert baseline_used == baseline_fleet["plan_count"], baseline

    # --- every card hidden ----------------------------------------------
    monkeypatch.setattr(
        "plan_scheduler.snapshot.in_scheduler_scope",
        lambda facts: False,
    )

    hidden = world.state()

    assert hidden["plans"] == [], hidden["plans"]
    assert fleet_reading(hidden["fleet"]) == baseline_reading, hidden["fleet"]
    assert hidden["fleet"]["plan_count"] == baseline_fleet["plan_count"], (
        hidden["fleet"]
    )
    assert hidden["capacity"]["used"] == baseline_used, hidden["capacity"]

    # --- every card drawn -----------------------------------------------
    monkeypatch.setattr(
        "plan_scheduler.snapshot.in_scheduler_scope",
        lambda facts: True,
    )

    shown = world.state()

    assert {row["plan_id"] for row in shown["plans"]} == set(ALL_IDS), (
        sorted(row["plan_id"] for row in shown["plans"])
    )
    assert fleet_reading(shown["fleet"]) == baseline_reading, shown["fleet"]
    assert shown["fleet"]["plan_count"] == baseline_fleet["plan_count"], (
        shown["fleet"]
    )
    assert shown["capacity"]["used"] == baseline_used, shown["capacity"]

    # --- and the listing is untouched -----------------------------------
    listing = world.listing()

    assert listing == baseline_listing, (
        "the plan listing moved when the panel's scope did"
    )
    listed = {str(row["id"]) for row in listing}
    assert EXPECTED_HIDDEN_IDS <= listed, sorted(listed)
