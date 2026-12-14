"""The authority's per-plan lock — what ``apply`` does under concurrency.

``apply`` is the one door every state change goes through, and two
writers arriving at the same door is the normal case, not the exotic
one: eight plans run at once, and each of them writes.  The three
properties pinned here are the ones that decide whether that works:

* **Eight writers of ONE plan do not overwrite each other.**  They
  queue behind the plan's lock, each of them sees the version the
  previous one committed, and the plan ends up at version +8 with
  eight audit rows — one per attempt.  A lost update would show up
  here as a version that did not move eight times.
* **Eight writers of EIGHT plans do not queue behind each other.**
  This is the property a *global* mutex would silently take away: the
  writes would all still land, and the only symptom would be that the
  eight plans take as long as one.  The test measures the wall clock of
  the concurrent run against the serial baseline — and the negative
  control at the end is the same workload with all eight writers on
  ONE plan, which is what a global lock would make of it.
* **A plan that is held is a refusal, not a crash.**  When somebody
  else holds the write lock, the caller is told ``PLAN_LOCK_TIMEOUT``
  — one of the five codes in the closed enum — instead of being handed
  a raw ``sqlite3.OperationalError``.

A note on the wall-clock measurement
------------------------------------

SQLite allows one writer per database, so the *transaction* of eight
concurrent applies is serialised whatever the authority's lock does.
What the authority's lock decides is whether the work around the
transaction — opening the connection, the self-healing migration, the
announcement that follows the commit — happens one plan at a time or
eight at a time.  So the measurement gives every write an announcement
that costs a fixed interval: without it the ratio would measure
SQLite's write lock rather than the authority's, and the test would
say nothing about the lock at all.

The tests run against a REAL SQLite file (the harness's per-test data
root), because the semantics under test are the semantics of a
transaction, of a row and of a lock — not of a mock.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Sequence

import pytest

from notifications.state_events import STATE_EVENT_BUS
from state_authority import (
    BUSY_TIMEOUT_SECONDS,
    Actor,
    ApplyResult,
    Expectation,
    ReasonCode,
    Transition,
    apply,
)

#: How many writers arrive at the same time.
THREADS = 8

#: How many writes each of them makes.
WRITES_PER_PLAN = 50

#: How long the holder of the write lock keeps it in the test that
#: pins the budget — longer than the budget itself, on purpose: a
#: writer that waited the holder out would have absorbed the hold.
HOLD_SECONDS = 8.0

#: What the announcement after a commit costs, in seconds.  It is the
#: part of a write that is NOT serialised by the database, so it is the
#: part that can show whether two plans are writing at the same time.
#:
#: The announcement has to **dominate** the part that is serialised — the
#: commit — or the ratio below measures the disk and not the lock.  At
#: 3 ms it did not: on the 4-vCPU runner the concurrent run came back at
#: 2.15x the serial baseline (CI run 49206890543: 0.898 s against
#: 1.933 s) and the case failed for a reason that had nothing to do with
#: the code under test.  20 ms is 8 s of announcement across the 400
#: writes, which held the ratio at 4-5x both on an idle machine and on
#: one at load 28 — the margin this comparison needs.
ANNOUNCEMENT_SECONDS = 0.02


# ---------------------------------------------------------------------------
# Reading the state back
# ---------------------------------------------------------------------------


def _routing_row(state_db: Path, plan_id: str) -> dict[str, Any]:
    """The ``plan_routing`` row of ``plan_id`` as a plain dict."""
    conn = sqlite3.connect(str(state_db))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM plan_routing WHERE plan_id = ?", (plan_id,)
        ).fetchone()
        return dict(row) if row is not None else {}
    finally:
        conn.close()


def _audit_rows(state_db: Path, plan_id: str) -> list[dict[str, Any]]:
    """Every ``state_audit`` row of ``plan_id``, oldest first."""
    conn = sqlite3.connect(str(state_db))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT * FROM state_audit WHERE plan_id = ? ORDER BY rowid",
            (plan_id,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# The helpers the concurrency tests share
# ---------------------------------------------------------------------------


def _write_everything(
    plan_ids: Sequence[str],
    threads: int,
    writes_per_plan: int = WRITES_PER_PLAN,
) -> float:
    """Write ``writes_per_plan`` times to every plan, from ``threads``
    threads, and return the wall clock it took.

    Thread ``i`` writes to ``plan_ids[i::threads]`` — so one thread
    writes to all the plans, and eight threads write to one plan each.
    Every write announces itself, so the announcement handler the caller
    subscribed is on the path.
    """
    barrier = threading.Barrier(threads)
    failures: list[BaseException] = []
    guard = threading.Lock()

    def writer(index: int) -> None:
        try:
            barrier.wait(timeout=30)
            for _ in range(writes_per_plan):
                for plan_id in plan_ids[index::threads]:
                    apply(
                        plan_id,
                        Expectation(phase="executing"),
                        Transition(
                            event={"reason": "cross_plan_write"},
                            reason="cross_plan_write",
                        ),
                        Actor(role="route"),
                    )
        except BaseException as exc:  # noqa: BLE001 - reported, not swallowed
            with guard:
                failures.append(exc)

    workers = [threading.Thread(target=writer, args=(index,)) for index in range(threads)]
    started = time.monotonic()
    for thread in workers:
        thread.start()
    for thread in workers:
        thread.join(timeout=120)
    elapsed = time.monotonic() - started

    assert failures == [], f"a writer raised: {failures!r}"
    assert not any(thread.is_alive() for thread in workers), "a writer did not finish"
    return elapsed


def _announce_slowly(_event: Any) -> None:
    """A subscriber that takes a fixed interval to react."""
    time.sleep(ANNOUNCEMENT_SECONDS)


# ---------------------------------------------------------------------------
# Eight writers, one plan
# ---------------------------------------------------------------------------


def test_eight_threads_on_one_plan(isolated_data_root, make_plan) -> None:
    """Eight writers of one plan: every write lands, none overwrites
    another.

    They queue behind the plan's lock, so each of them reads the
    version the previous one committed and commits the next one.  The
    version therefore moves by exactly eight, and the audit trail
    carries one row per attempt — a refusal would show up here as a
    missing row.
    """
    plan_id = make_plan(phase="executing", version=0)

    barrier = threading.Barrier(THREADS)
    results: list[ApplyResult] = []
    failures: list[BaseException] = []
    guard = threading.Lock()

    def writer() -> None:
        try:
            barrier.wait(timeout=30)
            result = apply(
                plan_id,
                Expectation(phase="executing"),
                Transition(reason="eight_writers_one_plan"),
                Actor(role="route"),
            )
            with guard:
                results.append(result)
        except BaseException as exc:  # noqa: BLE001 - reported, not swallowed
            with guard:
                failures.append(exc)

    workers = [threading.Thread(target=writer) for _ in range(THREADS)]
    for thread in workers:
        thread.start()
    for thread in workers:
        thread.join(timeout=120)

    assert failures == [], f"a writer raised: {failures!r}"
    assert len(results) == THREADS
    assert all(result.ok for result in results), [
        (result.ok, result.code) for result in results
    ]
    assert not any(result.code == ReasonCode.PLAN_LOCK_TIMEOUT for result in results)

    # Every writer committed its own version: 1..8, no gaps and no
    # repeats.  A lost update would show up as two writers reporting
    # the same version.
    assert sorted(result.version for result in results) == list(range(1, THREADS + 1))

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["version"] == THREADS

    audits = _audit_rows(isolated_data_root.state_db, plan_id)
    assert len(audits) == THREADS
    assert all(audit["outcome"] == "applied" for audit in audits)


# ---------------------------------------------------------------------------
# Eight writers, eight plans
# ---------------------------------------------------------------------------


@pytest.mark.time_sensitive
def test_cross_plan_is_not_serialised(isolated_data_root, make_plan) -> None:
    """Eight plans, fifty writes each: the writers overlap.

    The lock is keyed by ``plan_id``, so a writer of one plan never
    waits for a writer of another.  The wall clock of the concurrent
    run is therefore well below the serial baseline — the baseline
    being the same four hundred writes made one after another.

    The negative control is the point of the test: the same four
    hundred writes with all eight writers on ONE plan are serialised
    by the lock, and their wall clock is the serial one.  So the ratio
    above is a fact about the lock being per-plan, not about the
    machine being fast — replace the per-plan lock with a global mutex
    and the concurrent run collapses onto the control.
    """
    plan_ids = [make_plan(phase="executing", version=0) for _ in range(THREADS)]

    STATE_EVENT_BUS.subscribe(_announce_slowly)
    try:
        serial = _write_everything(plan_ids, threads=1)
        concurrent = _write_everything(plan_ids, threads=THREADS)
        on_one_plan = _write_everything([plan_ids[0]] * THREADS, threads=THREADS)
    finally:
        STATE_EVENT_BUS.unsubscribe(_announce_slowly)

    assert concurrent < serial / 3, (
        f"the concurrent run was not faster than the serial baseline: "
        f"concurrent={concurrent:.3f}s serial={serial:.3f}s"
    )
    # The control: one lock for the eight writers is the serial run.
    assert on_one_plan > serial / 2, (
        f"the control did not serialise: on_one_plan={on_one_plan:.3f}s "
        f"serial={serial:.3f}s"
    )


# ---------------------------------------------------------------------------
# A busy plan is a refusal
# ---------------------------------------------------------------------------


def test_lock_timeout_is_reason_code(isolated_data_root, make_plan) -> None:
    """Somebody else holding the write lock is a refusal, not a crash.

    The holder keeps the write lock for the whole call, so this is not
    a race: the second writer waits out the busy timeout (5 s) and is
    then told ``PLAN_LOCK_TIMEOUT`` — one of the five codes in the
    closed enum — instead of a raw ``sqlite3.OperationalError``
    escaping the authority's contract, and instead of hanging.
    """
    plan_id = make_plan(phase="executing", version=0)

    holder = sqlite3.connect(str(isolated_data_root.state_db), isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    holder.execute(
        "UPDATE plan_routing SET substage = 'held' WHERE plan_id = ?", (plan_id,)
    )
    try:
        started = time.monotonic()
        result = apply(
            plan_id,
            Expectation(phase="executing"),
            Transition(reason="blocked_by_the_holder"),
            Actor(role="route"),
        )
        waited = time.monotonic() - started
    finally:
        holder.execute("ROLLBACK")
        holder.close()

    assert result.ok is False
    assert result.code == ReasonCode.PLAN_LOCK_TIMEOUT
    # It waited for the budget instead of failing at once, and it came
    # back instead of hanging.
    assert waited >= 1.0, f"it gave up after {waited:.3f}s, not after the budget"
    assert waited < BUSY_TIMEOUT_SECONDS + 1.5, (
        f"it took {waited:.3f}s to give up; the budget is "
        f"{BUSY_TIMEOUT_SECONDS:.3f}s"
    )


def test_a_hold_longer_than_the_budget_is_refused(
    isolated_data_root, make_plan
) -> None:
    """A hold that outlasts the budget is refused, not absorbed.

    The holder keeps the write lock for longer than the budget.  A
    writer that simply waited the holder out would have succeeded —
    and the hold would have been absorbed, which is the one thing the
    budget exists to prevent: a plan that stays busy past the budget
    is a plan the caller is told about, not a plan the caller waits
    for indefinitely.

    So the writer must come back with ``PLAN_LOCK_TIMEOUT``, and it
    must come back at the budget rather than when the holder finally
    lets go.
    """
    plan_id = make_plan(phase="executing", version=0)

    holder = sqlite3.connect(
        str(isolated_data_root.state_db),
        isolation_level=None,
        check_same_thread=False,
    )
    holder.execute("BEGIN IMMEDIATE")
    holder.execute(
        "UPDATE plan_routing SET substage = 'held' WHERE plan_id = ?", (plan_id,)
    )

    def release_later() -> None:
        time.sleep(HOLD_SECONDS)
        try:
            holder.execute("ROLLBACK")
            holder.close()
        except sqlite3.Error:
            pass

    releaser = threading.Thread(target=release_later, daemon=True)
    releaser.start()
    try:
        started = time.monotonic()
        result = apply(
            plan_id,
            Expectation(phase="executing"),
            Transition(reason="held_past_the_budget"),
            Actor(role="route"),
        )
        waited = time.monotonic() - started
    finally:
        releaser.join(timeout=HOLD_SECONDS + 5.0)

    assert result.ok is False
    assert result.code == ReasonCode.PLAN_LOCK_TIMEOUT, (
        f"the hold of {HOLD_SECONDS:.1f}s was absorbed instead of refused: "
        f"ok={result.ok} code={result.code} waited={waited:.3f}s"
    )
    assert waited < BUSY_TIMEOUT_SECONDS + 1.5, (
        f"it took {waited:.3f}s to refuse; the budget is "
        f"{BUSY_TIMEOUT_SECONDS:.3f}s and the hold was {HOLD_SECONDS:.1f}s"
    )


# ---------------------------------------------------------------------------
# A transaction that fails leaves nothing behind
# ---------------------------------------------------------------------------


def test_a_failed_transaction_leaves_the_version_alone(
    isolated_data_root, make_plan
) -> None:
    """A write that fails inside the transaction changes nothing.

    The version bump, the phase history and the audit row share one
    transaction, so a failure half way through rolls all of it back:
    the plan keeps the version it had, and the trail keeps no row for
    an attempt that did not happen.
    """
    plan_id = make_plan(phase="executing", version=3)

    with pytest.raises(ValueError):
        apply(
            plan_id,
            Expectation(phase="executing"),
            Transition(
                table_writes={
                    "plan_tasks": {"task_id": "t1", "not_a_column": "typo"}
                },
                reason="a column that does not exist",
            ),
            Actor(role="route"),
        )

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["version"] == 3
    assert row["current_phase"] == "executing"
    assert _audit_rows(isolated_data_root.state_db, plan_id) == []
