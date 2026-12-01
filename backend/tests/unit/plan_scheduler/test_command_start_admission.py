"""Unit tests: the explicit start decides on the live-plan count.

Background
----------
The scheduler promises that at most ``N`` plans work at the same time,
and two triggers may put a plan to work: the **tick**, which fills the
free slots, and the **explicit start**, which the operator issues from
the panel.  The tick decides against the **live-plan set** — the plans
that are working right now, the execution side and the verification side
unioned, one plan once.  The explicit start has to decide against the
same set, through the same admission function, or the two triggers
answer different questions about the same machine.

The ledger's own count is not that set.  The ledger records the plans
that went through *admission*, so a plan that was started outside the
scheduler — by ``start_all``, by a verification round started directly,
by an adoption after a restart — is working and is not in it.  A
decision that reads the ledger's count says "there is room" while the
machine is full, and the next plan walks in silently: nothing raises,
nothing slows down, the arithmetic is right for the number it was given.
The same disagreement cuts the other way: the ledger may still be
holding plans that gave way, and a start that trusts it refuses a plan
into a machine that has room.

What this file holds down
-------------------------
1. **``test_full_plan_set_blocks_the_explicit_start``** — the live
   set is full, and the start does not walk in.
2. **``test_room_in_the_plan_set_starts_even_when_the_ledger_is_full``**
   — the live set has room, and the start goes through, whatever the
   ledger's own count says.
3. **``test_requesting_plan_is_counted_once``** — a requester that is
   already working is inside the count once, and it does not push
   itself out.
4. **``test_eviction_candidates_still_come_from_the_ledger``** — the
   candidate set is still the ledger's: the ledger keeps naming the
   plans that may be interrupted, and only that.

The plans are made to work through the **verification side**: a running
verification round is a plan holding compute, and it needs no
subprocess — so the cases stay inside the unit layer.
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

import pytest

from plan_scheduler.capacity import CapacityLedger, admit_plan
from plan_scheduler.commands import CommandExecutor
from plan_scheduler.facts import PlanFactsReader
from plan_scheduler.store import SqliteSchedulerStore
from tests.fixtures.authority_harness import insert_plan_routing_row

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


#: A fixed moment, so that every case reads the same clock.
BASE_EPOCH = datetime(2026, 10, 29, 12, 0, 0, tzinfo=timezone.utc).timestamp()

#: The runtime a plan is protected for — the threshold the cases use.
MIN_RUNTIME = 600.0


class _Clock:
    """A clock the case moves by hand.

    It is callable, because that is what the ledger, the facts reader
    and the executor ask for: ``clock()`` is "what time is it now".
    """

    def __init__(self, now: float = BASE_EPOCH) -> None:
        self._now = float(now)

    def __call__(self) -> float:
        """Return the current moment, in epoch seconds."""
        return self._now

    def advance(self, seconds: float) -> float:
        """Move the clock forward and return the new moment."""
        self._now += float(seconds)
        return self._now


def _utc_iso(epoch: float) -> str:
    """Return the moment as the state database writes timestamps."""
    return (
        datetime.fromtimestamp(epoch, tz=timezone.utc)
        .replace(microsecond=0)
        .strftime("%Y-%m-%dT%H:%M:%SZ")
    )


class _Verdict:
    """What the lifecycle answers when it is asked to do something.

    The executor reads two things off the answer: whether it happened
    (``ok``) and, for a stop, why it did not (``detail``).
    """

    def __init__(self, ok: bool = True, detail: str = "") -> None:
        self.ok = ok
        self.detail = detail


class _Lifecycle:
    """A lifecycle that writes down what it was asked to do.

    One of the cases reaches the eviction path on purpose — the victim
    selection is part of what this file holds down — so the lifecycle
    has to answer there.  It stops nobody for real: it records the
    stop, says that it worked, and the case reads the list back.
    """

    def __init__(self) -> None:
        self.stopped: List[str] = []
        self.requeued: List[str] = []

    def stop_plan(self, plan_id: str, requeue: bool = False) -> _Verdict:
        """Record the stop and say that it worked."""
        self.stopped.append(plan_id)
        return _Verdict(ok=True, detail="stopped")

    def requeue_plan(self, plan_id: str) -> _Verdict:
        """Record the re-queue and say that it worked."""
        self.requeued.append(plan_id)
        return _Verdict(ok=True, detail="queued")


class _World:
    """The case's world: a database, two readers, a ledger and an executor.

    Two readers answer "who is working", and they are given **different
    views** on purpose: the ledger's reader knows the plans whose rows
    say they are working, and the executor's reader also knows the plans
    that are *alive right now* — the ones the panel's live set names.
    The disagreement between the two is the world the rule is about.

    Each side may also be given plans the other does not know: the
    ledger may still hold plans that gave way, and the live set may
    name plans the scheduler never admitted.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        ledger: CapacityLedger,
        store: SqliteSchedulerStore,
        clock: _Clock,
        facts: PlanFactsReader,
        lifecycle: _Lifecycle,
        executor_live: List[str],
        ledger_live: List[str],
    ) -> None:
        self.conn = conn
        self.ledger = ledger
        self.store = store
        self.clock = clock
        self.facts = facts
        self.lifecycle = lifecycle
        self.executor_live = executor_live
        self.ledger_live = ledger_live

    def executor_factory(self, capacity: int) -> CommandExecutor:
        """Return an executor over this world, with this capacity.

        The capacity is a knob, and a case that wants another one asks
        for it here instead of building a second world.
        """
        return CommandExecutor(
            self.store,
            self.ledger,
            self.lifecycle,
            facts=self.facts,
            conn=self.conn,
            capacity=capacity,
            min_runtime_seconds=MIN_RUNTIME,
            clock=self.clock,
        )

    def working(
        self,
        plan_id: str,
        executing: bool = False,
        started_at: Optional[float] = None,
    ) -> None:
        """Make the plan hold compute.

        The plan is on the **verification side** — a round that is
        running — so the case needs no subprocess to make the plan work.
        With ``executing`` it is on both sides: its own subprocess is
        alive as well, which is what a plan that verifies while it
        executes looks like.  ``started_at`` says when the plan's own
        work began — the moment the eligibility rule reads.
        """
        # 路由行由权威 harness 写 —— 测试树里只有它写权威行。
        insert_plan_routing_row(
            self.conn,
            plan_id,
            current_phase="verify_first_pass",
            updated_at=_utc_iso(self.clock()),
        )
        self.conn.execute(
            "INSERT INTO plan_execution (plan_id, attempt_count, project_dir, "
            "stop_reason, task_progress, next_run_at, card_state, flags, "
            "exec_pid, exec_status, started_at, updated_at) "
            "VALUES (?, 0, NULL, NULL, NULL, NULL, NULL, NULL, ?, ?, ?, ?)",
            (
                plan_id,
                os.getpid() if executing else None,
                "running" if executing else None,
                _utc_iso(
                    self.clock() if started_at is None else started_at
                ),
                _utc_iso(self.clock()),
            ),
        )
        self.conn.execute(
            "INSERT INTO plan_verification (plan_id, verification_status, "
            "round, max_rounds, updated_at) VALUES (?, ?, 0, 3, ?)",
            (plan_id, "running", _utc_iso(self.clock())),
        )
        self.conn.commit()

    def alive(self, plan_id: str) -> None:
        """Name the plan as alive right now, without a row of its own.

        This is the plan the ledger never heard of: it was started
        outside the scheduler, so it holds compute and it is not in the
        ledger's own count — while the live set the panel draws knows it.
        """
        self.executor_live.append(plan_id)

    def ledger_knows(self, plan_id: str) -> None:
        """Name the plan as one the ledger's own count still holds.

        The other direction of the disagreement: the ledger has not
        noticed yet that the plan gave way, so its count says the
        machine is fuller than it is.
        """
        self.ledger_live.append(plan_id)

    def queued(self, plan_id: str) -> None:
        """Put the plan in the queue, waiting for a slot.

        The phase says ``queued`` — the phase the start's own branch
        looks for — and the queue row gives the plan a place in the
        line.
        """
        # 路由行由权威 harness 写 —— 测试树里只有它写权威行。
        insert_plan_routing_row(
            self.conn,
            plan_id,
            current_phase="queued",
            updated_at=_utc_iso(self.clock()),
        )
        self.conn.commit()
        self.store.enqueue(self.conn, plan_id)

    def slot(self, plan_id: str, acquired_at: float, priority: int = 0) -> None:
        """Give the plan a slot, taken at ``acquired_at``, at ``priority``.

        The priority is the plan's place in the line: the larger the
        number, the later the plan stands, and the later it stands the
        more the scheduler can afford to interrupt it.
        """
        self.store.upsert_slot(
            self.conn, plan_id, now=_utc_iso(acquired_at), priority=priority
        )


@pytest.fixture()
def world(tmp_path: Path):
    """An executor over an in-memory database that carries the real schema."""
    from state_machine.db.schema import migrate

    conn = sqlite3.connect(":memory:")
    migrate(conn)
    clock = _Clock()
    store = SqliteSchedulerStore()
    executor_live: List[str] = []
    ledger_live: List[str] = []

    def _executor_ids() -> set:
        return set(executor_live)

    def _ledger_ids() -> set:
        return set(ledger_live)

    # The ledger's reader knows the rows; the executor's reader knows the
    # rows *and* the plans that are alive right now.
    ledger_facts = PlanFactsReader(
        conn, tmp_path / "plans", clock=clock, live_plan_ids=_ledger_ids
    )
    facts = PlanFactsReader(
        conn, tmp_path / "plans", clock=clock, live_plan_ids=_executor_ids
    )
    ledger = CapacityLedger(store, ledger_facts, clock)
    lifecycle = _Lifecycle()
    try:
        yield _World(
            conn,
            ledger,
            store,
            clock,
            facts,
            lifecycle,
            executor_live,
            ledger_live,
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 1. The full live-plan set stops the start
# ---------------------------------------------------------------------------


def test_full_plan_set_blocks_the_explicit_start(world: _World) -> None:
    """The machine is full by the live-plan count; the start must not walk in.

    Four plans are working and the ledger knows them.  Two more are
    alive right now and the ledger has never heard of them — they were
    started outside the scheduler.  The live set says **six** plans are
    working, the capacity is six, and there is no room for a seventh.

    A start that reads the ledger's count sees four, finds room, and
    lets the seventh plan in: the machine is full and nobody noticed.
    The start has to read the live set — the set the tick admits
    against and the panel draws.
    """
    for index in range(4):
        world.working("r{0}".format(index))
    world.alive("r4")
    world.alive("r5")
    world.queued("p1")

    assert world.ledger.used() == 4, (
        "the ledger's count is not the four plans it knows: {0!r}".format(
            world.ledger.used()
        )
    )
    assert len(world.facts.active_plans()) == 6, (
        "the live set does not know the six plans that are working: "
        "{0!r}".format(world.facts.active_plans())
    )

    result = world.executor_factory(6).start("p1")

    assert result.outcome == "blocked_by_capacity", (
        "the start walked into a full machine: {0!r}".format(result)
    )
    assert result.detail == "no_eligible_victim", (
        "the start did not wait for a room to come free: {0!r}".format(result)
    )
    assert world.lifecycle.stopped == [], (
        "the start interrupted somebody while the machine was full: "
        "{0!r}".format(world.lifecycle.stopped)
    )


# ---------------------------------------------------------------------------
# 2. Room in the live-plan set is room
# ---------------------------------------------------------------------------


def test_room_in_the_plan_set_starts_even_when_the_ledger_is_full(
    world: _World,
) -> None:
    """The live set has room, so the plan starts — whatever the ledger says.

    Two plans are working and the live set says so.  Four more the
    ledger has not let go of yet — plans that gave way and whose slots
    it still holds — make the ledger's own count six.  The capacity is
    six.

    The ledger's count says the machine is full; the live set says it
    holds two plans and has room for four more.  A start that trusts
    the ledger refuses a plan into a machine that has room, and the
    operator watches a plan wait for nothing.  The start follows the
    live set, which is the number the panel draws.
    """
    world.working("r1")
    world.working("r2")
    for index in range(4):
        world.ledger_knows("gone{0}".format(index))
    world.queued("p1")

    assert world.ledger.used() == 6, (
        "the ledger's count is not the six plans it holds: {0!r}".format(
            world.ledger.used()
        )
    )
    assert len(world.facts.active_plans()) == 2, (
        "the live set does not know the two plans that are working: "
        "{0!r}".format(world.facts.active_plans())
    )

    result = world.executor_factory(6).start("p1")

    assert result.outcome == "started", (
        "the start refused a plan although there was room: {0!r}".format(
            result
        )
    )
    assert result.detail == "slot_free", (
        "the start did not take the free room: {0!r}".format(result)
    )


# ---------------------------------------------------------------------------
# 3. The requester is counted once
# ---------------------------------------------------------------------------


def test_requesting_plan_is_counted_once(world: _World) -> None:
    """A requester that is already working is inside the count once.

    The requester is in the live-plan set — it is the same plan, and it
    is already running.  It is counted **once**: it is inside the
    count the set already carries, and it is never added to it again.

    That is what keeps it from pushing itself out.  The count is one,
    the capacity of two leaves room, and the plan is admitted.  A count
    of two — the requester counted twice — would be a full machine and
    would refuse the plan that is already running.
    """
    world.alive("p1")
    world.queued("p1")

    executor = world.executor_factory(2)
    live_ids = executor._live_plan_ids()

    assert live_ids == ["p1"], (
        "the requester is in the live set more than once, or not at all: "
        "{0!r}".format(live_ids)
    )
    assert admit_plan(
        plan_count=len(live_ids),
        capacity_total=2,
        requesting_plan_id="p1",
        live_ids=live_ids,
    ) is True, (
        "the requester was counted twice and pushed itself out of the "
        "machine it is already running on"
    )

    result = executor.start("p1")

    assert result.outcome == "conflict", (
        "the start did not recognise the requester as already running: "
        "{0!r}".format(result)
    )
    assert result.detail == "running", (
        "the start did not recognise the requester as already running: "
        "{0!r}".format(result)
    )
    assert world.lifecycle.stopped == [], (
        "the start interrupted somebody to start a plan that was already "
        "running: {0!r}".format(world.lifecycle.stopped)
    )


# ---------------------------------------------------------------------------
# 4. The candidates are still the ledger's
# ---------------------------------------------------------------------------


def test_eviction_candidates_still_come_from_the_ledger(world: _World) -> None:
    """The candidate set is the ledger's — the ledger keeps that job.

    Two plans are working and the capacity is one, so the start has to
    interrupt somebody.  Who may be interrupted is the ledger's answer:
    the candidates are the plans that are working **and** have been
    running for at least ``M`` seconds, and each candidate carries the
    priority the policy reads.

    The victim is the plan that stands last in the line — the larger
    priority number — and the two plans have run for as long as each
    other, so nothing but the priority can decide.  The start takes the
    room that plan gives up.
    """
    world.working("20261029-alpha", started_at=BASE_EPOCH - 3600)
    world.slot("20261029-alpha", BASE_EPOCH - 3000, priority=0)
    world.working("20260101-beta", started_at=BASE_EPOCH - 3600)
    world.slot("20260101-beta", BASE_EPOCH - 700, priority=-10)
    world.queued("p1")

    candidates = world.ledger.evictable(world.clock(), MIN_RUNTIME)
    assert {entry["plan_id"] for entry in candidates} == {
        "20261029-alpha",
        "20260101-beta",
    }, "both plans are old enough to be interrupted: {0!r}".format(
        candidates
    )
    priorities = {entry["plan_id"]: entry["priority"] for entry in candidates}
    assert priorities == {"20261029-alpha": 0, "20260101-beta": -10}, (
        "the candidates do not carry the priority of their slots: "
        "{0!r}".format(priorities)
    )

    result = world.executor_factory(1).start("p1")

    assert result.outcome == "started", (
        "the start did not take the room the victim gave up: {0!r}".format(
            result
        )
    )
    assert result.detail == "evicted:20261029-alpha", (
        "the victim was not the plan that stands last in the line: "
        "{0!r}".format(result)
    )
    assert world.lifecycle.stopped == ["20261029-alpha"], (
        "the start interrupted the wrong plan: {0!r}".format(
            world.lifecycle.stopped
        )
    )
