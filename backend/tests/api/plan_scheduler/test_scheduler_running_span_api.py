"""A round that is running is drawn as running — the card follows the state.

What is pinned here
-------------------
The scheduler page draws a card per plan, and the card's **group** is the
colour the operator sees: ``running`` (the panel's own blue), ``queued``
(yellow), ``attention`` (red) and ``finished`` (green).  The group comes
from the read model, and the read model's own answer is the
**verification round's status** — the word the state machine writes in
``plan_verification.verification_status``.

The claim under test is that the card follows that status and **nothing
else**.  A round that says it is running is drawn as running, however old
its row is; a round that says it is over is drawn in the attention group,
however recent its row is.

Why the row's age must not decide the colour
---------------------------------------------
``plan_verification.updated_at`` is not a heartbeat.  It is written when
a verdict lands and when the round's progress state changes — it is
**not** refreshed by the tick of a round that is still working.  A round
that takes twenty minutes to answer a single verification point therefore
leaves a row that is twenty minutes old while the round is very much
alive, and a reader that judged the round by the row's age would turn the
card red in the middle of the work.

The row's age is still a real signal, but it belongs to the **capacity
ledger** and not to the card: the ledger asks "does this plan still hold
a slot?", and a slot nobody can release is worse than a slot given back
one tick early.  That question is asked by
:meth:`plan_scheduler.facts.PlanFactsReader._verification_is_running`,
which keeps the freshness rule; the card's question is asked by
:meth:`plan_scheduler.facts.PlanFactsReader._verification_round_fact`,
which asks the status and nothing else.

The negative control
--------------------
The case below is the one that fails on the old behaviour: the row says
``running``, the row is an hour old, and the card comes back **red**.
The two companion cases are there so the file cannot go green for the
wrong reason — they show that the same endpoint, reading the same row,
still says ``attention`` when the status says the round is over, and
still says ``running`` when the status says it is in flight.  A reader
that ignored the row altogether would answer the same thing for all
three.

How the card is read
---------------------
The card is read through the **mounted app** — ``GET
/api/scheduler/state`` — over the **real** state database, through the
**real** facts reader and the **real** snapshot builder.  A case that
called ``plan_visibility.scheduler_span`` directly would pin the control
point; this one pins the number the operator's panel actually shows.

The guard header
----------------
Every request here carries ``X-PDT-Request: 1``: the request guard is
middleware over every ``/api/`` path, so a request without the header
never reaches a handler at all.  The suite's hermetic environment
injects the header into every ``TestClient``, which is why the calls
below do not spell it out.
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi.testclient import TestClient

_BACKEND_DIR = Path(__file__).resolve().parents[3]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import server  # noqa: E402
from config_paths import resolve_state_db_path  # noqa: E402
from plan_scheduler.facts import PlanFactsReader  # noqa: E402
from plan_scheduler.snapshot import build  # noqa: E402


client = TestClient(server.app)

#: The endpoint the operator's panel reads.
STATE_PATH = "/api/scheduler/state"

#: The phase a plan is in while its verification round is in flight.
VERIFYING_PHASE = "verification_running"

#: The plan this file follows.
PLAN_ID = "20261231-a-round-that-is-running"

#: The moment the read model is read at.
#:
#: The card's group is not measured against a clock — that is the point
#: of this file — but the read model carries a moment all the same, and
#: a **stated** moment keeps the case from depending on when it ran.
NOW = datetime(2026, 12, 31, 13, 40, 0, tzinfo=timezone.utc)

#: How long ago the round's row was written.
#:
#: It is well past the window the ledger judges a row by
#: (:data:`plan_scheduler.facts.VERIFICATION_STALE_SECONDS`, fifteen
#: minutes) — so the row is stale for the ledger and the card must not
#: care.
STALE_AGE = timedelta(hours=1)


# ---------------------------------------------------------------------------
# The world a case drives
# ---------------------------------------------------------------------------


class _FactsEngine:
    """The engine's read side, reading the **real** facts.

    The production engine answers ``snapshot()`` with the read model
    assembled by :func:`plan_scheduler.snapshot.build` — the same
    function, the same comparator — and it reads the plan facts out of
    the state database through
    :class:`plan_scheduler.facts.PlanFactsReader`.  This one does the
    same thing over the same database: what the panel sees here is what
    the panel sees in production.

    What is left out is the worker thread and its tick.  The tick is
    what *moves* the plans; this file moves them itself, through the
    routing table, and then asks the same reader the same question the
    panel asks.
    """

    def __init__(self, plans_root: Path) -> None:
        self._plans_root = plans_root

    def snapshot(self) -> Dict[str, Any]:
        """Return the read model, read from the state database."""
        from state_machine.db.connection import open as open_db
        from state_machine.db.schema import migrate

        conn = open_db(resolve_state_db_path())
        try:
            migrate(conn)
            # The reader's clock is the **stated** moment, so that "this
            # row is old" is a fact of the case rather than a fact about
            # when the case happened to run.  The reader takes its clock
            # as a parameter precisely so that a rule like that can be
            # exercised without waiting for it.
            facts = PlanFactsReader(
                conn, self._plans_root, clock=lambda: NOW.timestamp()
            ).plan_facts()
        finally:
            conn.close()
        return build(
            {
                "capacity": 4,
                "used": 0,
                "queue": [],
                "running": [],
                "plan_facts": facts,
                "now": NOW.timestamp(),
            }
        )


def _ensure_db() -> None:
    """Make the state database exist, with its tables.

    A case that reads a row needs the table to be there, and the schema
    is what creates it — so the database is created here rather than
    left to the first write.
    """
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate

    conn = open_db(resolve_state_db_path())
    try:
        migrate(conn)
    finally:
        conn.close()


@pytest.fixture()
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A plans root and a state database that belong to this test."""
    plans = tmp_path / "plans"
    plans.mkdir()
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(tmp_path / "state.db"))
    monkeypatch.setenv("PDT_PLANS_DIR", str(plans))
    monkeypatch.setattr(server, "PLANS_DIR", plans)

    engine = _FactsEngine(plans)
    monkeypatch.setattr(
        server.app.state, "scheduler_engine", engine, raising=False
    )
    _ensure_db()
    # The read model is cached; a case that changes the plans must not be
    # answered with the document a previous case left behind.
    from routes import scheduler as routes_scheduler

    routes_scheduler.reset_scheduler_state_cache()
    yield plans
    routes_scheduler.reset_scheduler_state_cache()


def _iso(moment: datetime) -> str:
    """Return the moment the way the state database writes timestamps."""
    return moment.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _seed(
    phase: str,
    *,
    status: str,
    updated_at: Optional[datetime] = None,
) -> None:
    """Write the plan's routing row and its verification row.

    The routing row is written through the production repository — the
    same door production writes it through — and the verification row
    directly, because that table is written by the round's own code and
    the case needs to put a **word** in it.

    ``updated_at`` is when the round's row was written.  It defaults to
    an hour ago, which is well past the fifteen-minute window the
    capacity ledger judges a row by.
    """
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.routing_repository import RoutingRepository

    conn = open_db(resolve_state_db_path())
    try:
        migrate(conn)
        RoutingRepository(conn).write_plan_state(
            PLAN_ID,
            phase=phase,
            completed_phases=[],
            review_rounds={},
            flags={},
            last_updated=_iso(NOW),
        )
        conn.execute(
            "INSERT INTO plan_verification "
            "(plan_id, verification_status, round, max_rounds, updated_at) "
            "VALUES (?, ?, 0, 3, ?)",
            (
                PLAN_ID,
                status,
                _iso(updated_at or (NOW - STALE_AGE)),
            ),
        )
    finally:
        conn.close()


def _cards() -> List[Dict[str, Any]]:
    """The cards the panel draws."""
    response = client.get(STATE_PATH)
    assert response.status_code == 200, response.text
    return list(response.json()["plans"])


def _span() -> Optional[str]:
    """The group this plan's card is drawn in."""
    cards = [card for card in _cards() if card.get("plan_id") == PLAN_ID]
    assert len(cards) == 1, cards
    return str(cards[0]["span"])


# ---------------------------------------------------------------------------
# The card follows the status
# ---------------------------------------------------------------------------


def test_a_running_round_is_drawn_as_running_even_when_its_row_is_old(
    world: Path,
) -> None:
    """A round that says it is running is running, whatever its row's age.

    The row is an hour old.  It is stale for the **capacity ledger** —
    the ledger has to be able to give a slot back — but the card's
    question is "is this round still in flight?", and the round's own
    status is what answers it.  A round that has not written its row for
    an hour is a round that is working: the row is written when a verdict
    lands, not on every tick, so a long round leaves an old row behind
    while it is very much alive.

    Before the fix this card came back ``attention`` — red — and the
    operator was told to deal with a plan that was being worked on.
    """
    _seed(VERIFYING_PHASE, status="running")

    assert _span() == "running", _cards()


def test_a_round_that_is_over_is_drawn_as_attention(world: Path) -> None:
    """A round that says it is over needs the operator — whatever its age.

    The other half of the rule, and the reason the case above cannot go
    green for the wrong reason: the same endpoint, reading the same row,
    still says ``attention`` when the status says the round is over.
    """
    _seed(VERIFYING_PHASE, status="failed")

    assert _span() == "attention", _cards()


def test_a_round_that_is_running_is_drawn_as_running_when_its_row_is_fresh(
    world: Path,
) -> None:
    """A fresh row and an old row say the same thing.

    The age of the row is not an input: this case and the one above
    differ in nothing but the age of the row, and they have to come back
    with the same group.
    """
    _seed(VERIFYING_PHASE, status="running", updated_at=NOW)

    assert _span() == "running", _cards()
