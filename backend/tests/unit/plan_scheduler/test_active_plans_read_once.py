"""One snapshot reads the working plans **once**.

Why these tests exist
---------------------
The plan facts are the expensive answer inside the scheduler's read
path: every reading of them walks the plan tables *and* the process
roster — and the roster is the process ledger, which on 2026-12-19 was
45MB for the largest plan.

A single snapshot asked for them three times (the live-plan ids, the
ledger's own count, the running view), and the line asked once more
**per waiting plan** to say whether that plan's directory was busy.  A
tick with five waiting plans therefore read the facts nine times, and
the scheduler's tick runs every five seconds whether anything happened
or not.

The facts are now read once per snapshot and the answer is handed
around.  What this file holds down:

1. **One read per snapshot.**  One ``_read_state()`` reads the facts
   once — not three times, and not once per waiting plan.
2. **The line does not re-read.**  A waiting plan's "is this directory
   busy" is answered from the same reading.
3. **The reconcile phase reads once too.**  The release, the
   reconciliation, the count and the running view share one reading.
4. **The answer is the same answer.**  The state a snapshot builds with
   the shared reading is the state it built before, plan for plan.

The counting is done by a facts double that counts how many times it
was asked — the number is the thing under test, so it is measured
rather than inferred.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[3]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from plan_scheduler.config import SchedulerConfig  # noqa: E402
from plan_scheduler.engine import PlanSchedulerEngine  # noqa: E402
from plan_scheduler.store import SqliteSchedulerStore  # noqa: E402


# ---------------------------------------------------------------------------
# The doubles
# ---------------------------------------------------------------------------


class CountingFacts:
    """The plan facts, counting how often they are read.

    The count is the thing under test: the facts are the expensive
    answer, and every reading of them costs the process roster.
    """

    def __init__(
        self,
        active: Optional[List[Dict[str, Any]]] = None,
        queued: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        self._active = list(active or [])
        self._queued = list(queued or [])
        self.active_plans_calls = 0
        self.queued_plans_calls = 0

    def active_plans(self) -> List[Dict[str, Any]]:
        """The plans that hold compute — counted."""
        self.active_plans_calls += 1
        return [dict(row) for row in self._active]

    def queued_plans(self) -> List[Dict[str, Any]]:
        """The plans that are waiting."""
        self.queued_plans_calls += 1
        return [dict(row) for row in self._queued]

    def has_pending_decision(self, plan_id: str) -> bool:
        """No plan is waiting for a human."""
        return False

    def workspace_key(self, plan_id: str) -> str:
        """The directory the plan works in."""
        return "/tmp/{0}".format(plan_id)

    def parked_plans(self) -> List[Dict[str, Any]]:
        """No plan is parked."""
        return []


class CountingLedger:
    """The capacity ledger, counting how often it is asked.

    It records whether it was **given** the active rows: a ledger that
    had to ask the facts for them itself would be a second reading.
    """

    def __init__(self) -> None:
        self.used_calls = 0
        self.reconcile_calls = 0
        self.workspace_busy_calls = 0
        self.used_without_rows = 0
        self.reconcile_without_rows = 0
        self.workspace_busy_without_rows = 0

    def used(self, active_rows: Any = None) -> int:
        """How many slots are taken."""
        self.used_calls += 1
        if active_rows is None:
            self.used_without_rows += 1
        return 0

    def reconcile(self, active_rows: Any = None) -> None:
        """Bring the slots in line with the facts."""
        self.reconcile_calls += 1
        if active_rows is None:
            self.reconcile_without_rows += 1

    def workspace_busy(self, key: Any, active_rows: Any = None) -> bool:
        """No directory is taken."""
        self.workspace_busy_calls += 1
        if active_rows is None:
            self.workspace_busy_without_rows += 1
        return False


class _ConfigLoader:
    """A loader that hands out one immutable snapshot."""

    def __init__(self, config: Any) -> None:
        self._config = config

    def current(self) -> Any:
        """The configuration snapshot, unchanged."""
        return self._config


# ---------------------------------------------------------------------------
# The helpers
# ---------------------------------------------------------------------------


@pytest.fixture()
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    """A migrated connection, closed when the test is over."""
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate

    connection = open_db(tmp_path / "state.db")
    migrate(connection)
    try:
        yield connection
    finally:
        connection.close()


def _engine(
    conn: sqlite3.Connection, facts: Any, ledger: Any = None
) -> PlanSchedulerEngine:
    """An engine over the given facts and ledger."""
    engine = PlanSchedulerEngine(
        config_loader=_ConfigLoader(SchedulerConfig(capacity=4)),
        store=SqliteSchedulerStore(),
        facts=facts,
        ledger=ledger if ledger is not None else CountingLedger(),
        commands=object(),
        sink=object(),
        conn=conn,
    )
    engine._config = engine._read_config()
    return engine


def _active_row(plan_id: str) -> Dict[str, Any]:
    """One working plan, in the shape the facts hand over."""
    return {
        "plan_id": plan_id,
        "side": "execution",
        "workspace": "/tmp/{0}".format(plan_id),
        "started_at": 1700000000.0,
        "phase": "executing",
    }


def _waiting_row(plan_id: str) -> Dict[str, Any]:
    """One waiting plan, in the shape the facts hand over."""
    return {
        "plan_id": plan_id,
        "priority": 0,
        "seq": None,
        "due": True,
        "phase": "queued",
    }


# ---------------------------------------------------------------------------
# 1 — one read per snapshot
# ---------------------------------------------------------------------------


def test_one_read_state_reads_the_facts_once(conn: sqlite3.Connection) -> None:
    """A snapshot reads the working plans once — not three times."""
    facts = CountingFacts(active=[_active_row("p1")])

    state = _engine(conn, facts)._read_state()

    assert facts.active_plans_calls == 1, (
        "the working plans were read {0} times for one snapshot; they are "
        "one answer and the snapshot reads them once".format(
            facts.active_plans_calls
        )
    )
    assert state["live_plan_ids"] == ["p1"]
    assert state["used"] == 1


def test_the_ledger_is_given_the_rows_the_snapshot_read(conn: sqlite3.Connection) -> None:
    """The ledger's count comes from the reading, not from a second one."""
    facts = CountingFacts(active=[_active_row("p1")])
    ledger = CountingLedger()

    _engine(conn, facts, ledger)._read_state()

    assert ledger.used_calls == 1
    assert ledger.used_without_rows == 0, (
        "the ledger had to read the facts for itself: the snapshot's "
        "reading was not handed to it"
    )


# ---------------------------------------------------------------------------
# 2 — the line does not re-read
# ---------------------------------------------------------------------------


def test_a_waiting_line_does_not_read_the_facts_again(conn: sqlite3.Connection) -> None:
    """A waiting plan's "is this directory busy" is answered from the read.

    The line asks the question once per waiting plan, and the answer is
    the same every time: it is the set of plans that hold compute, which
    the snapshot has already read.
    """
    facts = CountingFacts(
        active=[_active_row("p1")],
        queued=[_waiting_row("w1"), _waiting_row("w2"), _waiting_row("w3")],
    )
    ledger = CountingLedger()

    state = _engine(conn, facts, ledger)._read_state()

    assert ledger.workspace_busy_calls == 3, (
        "the line did not ask about every waiting plan: {0} questions for "
        "three plans".format(ledger.workspace_busy_calls)
    )
    assert ledger.workspace_busy_without_rows == 0, (
        "the line read the facts again for every waiting plan: {0} of {1} "
        "questions had to fetch the rows themselves".format(
            ledger.workspace_busy_without_rows, ledger.workspace_busy_calls
        )
    )
    assert facts.active_plans_calls == 1, (
        "the facts were read {0} times for one snapshot with three "
        "waiting plans".format(facts.active_plans_calls)
    )
    assert len(state["queued"]) == 3


# ---------------------------------------------------------------------------
# 3 — the reconcile phase reads once too
# ---------------------------------------------------------------------------


def test_the_reconcile_phase_reads_the_facts_once(conn: sqlite3.Connection) -> None:
    """The reconcile phase reads the working plans once, not four times."""
    facts = CountingFacts(active=[_active_row("p1")])
    ledger = CountingLedger()
    engine = _engine(conn, facts, ledger)
    engine._state = engine._read_state()
    facts.active_plans_calls = 0
    ledger.used_calls = 0
    ledger.reconcile_calls = 0

    engine._phase_reconcile_capacity()

    assert facts.active_plans_calls == 1, (
        "the reconcile phase read the working plans {0} times; the "
        "release, the reconciliation, the count and the running view are "
        "one answer".format(facts.active_plans_calls)
    )
    assert ledger.reconcile_calls == 1
    assert ledger.reconcile_without_rows == 0, (
        "the reconciliation had to read the facts for itself"
    )
    assert ledger.used_calls == 1
    assert ledger.used_without_rows == 0, (
        "the ledger's count had to read the facts for itself"
    )


# ---------------------------------------------------------------------------
# 4 — the answer is the same answer
# ---------------------------------------------------------------------------


def test_the_state_is_the_same_state_the_shared_reading_produces(
    conn: sqlite3.Connection,
) -> None:
    """Sharing the reading does not change what the state says."""
    facts = CountingFacts(
        active=[_active_row("p1"), _active_row("p2")],
        queued=[_waiting_row("w1")],
    )
    ledger = CountingLedger()
    engine = _engine(conn, facts, ledger)

    state = engine._read_state()

    assert state["used"] == 2
    assert state["live_plan_ids"] == ["p1", "p2"]
    assert [row["plan_id"] for row in state["running"]] == ["p1", "p2"]
    assert [row["plan_id"] for row in state["queued"]] == ["w1"]


def test_the_optional_argument_leaves_the_old_behaviour_alone(
    conn: sqlite3.Connection,
) -> None:
    """The ledger still answers when nobody hands it the rows.

    The parameter is optional, so every caller that does not know about
    it keeps the behaviour it had: the ledger reads the facts itself.
    """
    from plan_scheduler.capacity import CapacityLedger

    facts = CountingFacts(active=[_active_row("p1")])
    ledger = CapacityLedger(
        facts=facts, store=SqliteSchedulerStore(), conn=conn
    )

    assert ledger.used() == 1
    assert facts.active_plans_calls == 1
    assert ledger.workspace_busy("/tmp/p1") is True
    assert facts.active_plans_calls == 2
