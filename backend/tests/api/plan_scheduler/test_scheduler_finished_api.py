"""The scheduler page keeps the plans that just finished — over HTTP.

What this file holds down
=========================

A plan that finished successfully used to leave the scheduler page the
moment it finished.  The page now keeps it for a while — in a group of
its own, drawn after the plans that need the operator — and offers a
button that takes the card off the page again.

Both halves are pinned here, and both are pinned **through the mounted
app**: a real request, never a direct call into ``routes.scheduler``.
The failure that guards against is a route that was never registered, a
route registered behind the frontend catch-all, and — the one this
feature is most able to get wrong — a rule that lives in the read model
but is never reached because the panel is served by a different path.

1. **A recently finished plan is on the page**, in the ``finished``
   group, drawn after the attention group.
2. **The window is 30 days and it is inclusive** — exactly thirty days
   is inside it, thirty days and one second is outside it, and a plan
   whose completion time nobody knows is not drawn at all.
3. **The clear takes the card off the page and nothing else**: the
   phase is still ``completed``, the plan's directory and its data are
   still there, and the plan is still in the full plan listing.
4. **The clear is idempotent** — the second press is the same answer.
5. **Only a plan that finished may be cleared** — a plan that is
   running, waiting or asking for a decision is refused with a 409,
   because clearing it would be a way of losing it.
6. **An unknown plan is a 404** and **a request without the guard
   header is a 403**, both before the handler is reached.

The read model is read from the **real** facts reader over the **real**
state database, and the clear is written by the **real** route into the
**real** plan directory.  Only the scheduler's worker thread is left
out: the read model this file asserts on is the production one
(``plan_scheduler.snapshot.build``), fed by the production facts reader
(``plan_scheduler.facts.PlanFactsReader``) over the production tables.

The guard header
----------------
Every request here carries ``X-PDT-Request: 1``: the request guard is
middleware over every ``/api/`` path, so a request without the header
never reaches a handler at all.  The suite's hermetic environment
injects the header into every ``TestClient``, which is why the calls
below do not spell it out — and why the 403 case below has to spell out
the *wrong* value on purpose.

Why this directory has no ``__init__.py``
-----------------------------------------
The production package is called ``plan_scheduler``, and so is this
directory.  An ``__init__.py`` here would make pytest import this
directory as the **top-level** package ``plan_scheduler`` — and the
name would then mean two things at once, with the winner decided by
the order the files happen to be imported in.  The sibling file
``test_scheduler_state_api.py`` says the whole of it.
"""

from __future__ import annotations

import json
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

#: The endpoint the panel reads.
STATE_PATH = "/api/scheduler/state"

#: The endpoint that takes one finished plan off the page.
CLEAR_PATH = "/api/scheduler/plan/{plan_id}/clear"

#: How long a finished plan stays on the page.
WINDOW = timedelta(days=30)

#: The moment the read model is read at.
#:
#: The window is measured against the moment the state was read, and the
#: state carries that moment — so a case that puts a plan exactly thirty
#: days on the edge measures it against a **stated** moment rather than
#: against whenever the case happened to run.  Without this the edge case
#: would be a coin toss: the milliseconds between seeding the stamp and
#: reading the state are enough to push a plan that finished exactly
#: thirty days ago outside the window.
NOW = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)

#: The plan that finished successfully.
DONE_PLAN = "20261226-a-plan-that-finished"

#: The plan that did not finish successfully.
DIED_PLAN = "20261226-a-plan-that-died"

#: The plan that is still working.
WORKING_PLAN = "20261226-a-plan-still-working"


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
            facts = PlanFactsReader(conn, self._plans_root).plan_facts()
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

    The clear reads the plan's phase out of the routing table, and a
    database that is not there at all is a different answer from a
    database that is there and does not know the plan: the first is
    "the state cannot be read" (503), the second is "no such plan"
    (404).  A case about the second needs the first to be out of the
    way, so the database is created here.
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
    plan_id: str,
    phase: str,
    *,
    finished_ago: Optional[timedelta] = None,
    plans_root: Optional[Path] = None,
) -> None:
    """Write the plan's routing row — the way the workflow writes it.

    ``finished_ago`` is how long ago the plan finished: it lands in the
    routing row's own ``last_updated``, which is the column the facts
    reader reads the completion time from.  ``None`` writes no stamp at
    all — a plan whose completion time nobody knows.
    """
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.routing_repository import RoutingRepository

    conn = open_db(resolve_state_db_path())
    try:
        migrate(conn)
        last_updated = None
        if finished_ago is not None:
            last_updated = _iso(NOW - finished_ago)
        RoutingRepository(conn).write_plan_state(
            plan_id,
            phase=phase,
            completed_phases=[],
            review_rounds={},
            flags={},
            last_updated=last_updated,
        )
    finally:
        conn.close()

    if plans_root is not None:
        plan_dir = plans_root / plan_id
        plan_dir.mkdir(parents=True, exist_ok=True)
        (plan_dir / "plan_state.json").write_text(
            json.dumps({"plan_id": plan_id, "current_phase": phase}),
            encoding="utf-8",
        )


def _state() -> Dict[str, Any]:
    """The scheduler's read model, as the panel receives it."""
    response = client.get(STATE_PATH)
    assert response.status_code == 200, response.text
    return response.json()


def _cards() -> List[Dict[str, Any]]:
    """The cards the panel draws."""
    return list(_state()["plans"])


def _spans() -> List[str]:
    """The group of each card, in the order the cards come out."""
    return [str(card["span"]) for card in _cards()]


def _phase_in_db(plan_id: str) -> Optional[str]:
    """The phase the plan carries **in the database**."""
    from state_machine.db.connection import open as open_db

    conn = open_db(resolve_state_db_path())
    try:
        row = conn.execute(
            "SELECT current_phase FROM plan_routing WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
    finally:
        conn.close()
    return None if row is None else str(row[0])


# ---------------------------------------------------------------------------
# 1. A recently finished plan is on the page
# ---------------------------------------------------------------------------


def test_a_recently_finished_plan_is_on_the_page(world: Path) -> None:
    """A plan that finished successfully gets a card.

    It is drawn in a group of its own: it is not working, it is not
    waiting and it does not need a decision — it is over, and it is
    still recent enough to be worth remembering.
    """
    _seed(DONE_PLAN, "completed", finished_ago=timedelta(days=5),
          plans_root=world)

    cards = _cards()

    assert len(cards) == 1, cards
    assert cards[0]["span"] == "finished", cards
    assert cards[0]["phase"] == "completed", cards
    assert cards[0]["plan_id"] == DONE_PLAN, cards


def test_the_finished_group_is_drawn_after_the_attention_group(
    world: Path,
) -> None:
    """The finished group comes last.

    The operator reads the work that is going on first, and the work
    that needs a decision next; what just worked is read after both.
    """
    _seed(WORKING_PLAN, "executing", plans_root=world)
    _seed(DIED_PLAN, "stopped", plans_root=world)
    _seed(DONE_PLAN, "completed", finished_ago=timedelta(minutes=5),
          plans_root=world)

    assert _spans() == ["running", "attention", "finished"], _cards()
    assert [card["plan_id"] for card in _cards()] == [
        WORKING_PLAN,
        DIED_PLAN,
        DONE_PLAN,
    ], _cards()


# ---------------------------------------------------------------------------
# 2. The window
# ---------------------------------------------------------------------------


def test_exactly_thirty_days_is_inside_the_window(world: Path) -> None:
    """The window is inclusive: thirty days exactly is still inside.

    The rule is ``now - completed_at <= 30 days``, so a plan that
    finished exactly thirty days ago is on the page.  A rule that read
    ``<`` would drop it, and the boundary would depend on which way the
    comparison was written.
    """
    _seed(DONE_PLAN, "completed", finished_ago=WINDOW, plans_root=world)

    assert _spans() == ["finished"], _cards()


def test_thirty_days_and_one_second_is_outside_the_window(world: Path) -> None:
    """One second past the window is outside it.

    A plan that finished long ago is the one the finished group must
    not dig out, and the rule has to say so at the second, not at the
    day.
    """
    _seed(
        DONE_PLAN,
        "completed",
        finished_ago=WINDOW + timedelta(seconds=1),
        plans_root=world,
    )

    assert _cards() == [], _cards()


def test_a_finished_plan_with_no_completion_time_is_not_on_the_page(
    world: Path,
) -> None:
    """A plan whose completion time nobody knows gets no card.

    Without a completion time the window cannot be measured, and the
    conservative direction is the one that hides it: a plan that
    finished long ago is the one the finished group must not dig out.
    """
    _seed(DONE_PLAN, "completed", finished_ago=None, plans_root=world)

    assert _cards() == [], _cards()


# ---------------------------------------------------------------------------
# 3. The clear
# ---------------------------------------------------------------------------


def test_the_clear_takes_the_card_off_the_page(world: Path) -> None:
    """The clear does what the button says: the card goes."""
    _seed(DONE_PLAN, "completed", finished_ago=timedelta(minutes=5),
          plans_root=world)
    assert _spans() == ["finished"], _cards()

    response = client.post(CLEAR_PATH.format(plan_id=DONE_PLAN))

    assert response.status_code == 200, response.text
    assert response.json() == {"plan_id": DONE_PLAN, "cleared": True}, (
        response.text
    )
    assert _cards() == [], _cards()


def test_the_clear_changes_no_phase_and_deletes_no_data(world: Path) -> None:
    """The clear is a **UI dismissal** and nothing else.

    The plan's phase is not stamped, nothing is deleted, and the plan
    does not leave the plan listing: only the scheduler page forgets it.
    The plan's own history — that it completed, what it produced, when —
    is still exactly where it was.
    """
    _seed(DONE_PLAN, "completed", finished_ago=timedelta(minutes=5),
          plans_root=world)
    data_file = world / DONE_PLAN / "plan_state.json"
    data_before = data_file.read_text(encoding="utf-8")

    response = client.post(CLEAR_PATH.format(plan_id=DONE_PLAN))

    assert response.status_code == 200, response.text
    # The phase is still the phase the plan finished with.
    assert _phase_in_db(DONE_PLAN) == "completed", _phase_in_db(DONE_PLAN)
    # The plan's own directory and its data are still there.
    assert data_file.is_file(), sorted(
        str(path) for path in (world / DONE_PLAN).iterdir()
    )
    assert data_file.read_text(encoding="utf-8") == data_before
    # And the plan is still in the full listing — the clear did not
    # delete it from anywhere.
    listing = client.get("/api/plans", params={"include_terminal": "true"})
    assert listing.status_code == 200, listing.text
    listed = [str(row.get("id")) for row in listing.json()]
    assert DONE_PLAN in listed, listed


def test_clearing_twice_is_the_same_answer(world: Path) -> None:
    """The clear is idempotent.

    There is no undo, so there is nothing for a second press to undo:
    the second press is the same answer and leaves one record.
    """
    _seed(DONE_PLAN, "completed", finished_ago=timedelta(minutes=5),
          plans_root=world)

    first = client.post(CLEAR_PATH.format(plan_id=DONE_PLAN))
    second = client.post(CLEAR_PATH.format(plan_id=DONE_PLAN))

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert first.json() == second.json(), (first.text, second.text)
    records = [
        path.name
        for path in (world / DONE_PLAN).iterdir()
        if path.name == "scheduler_cleared.json"
    ]
    assert records == ["scheduler_cleared.json"], records


# ---------------------------------------------------------------------------
# 4. What the clear refuses
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "phase", ["executing", "queued", "stopped", "failed", "archived"]
)
def test_a_plan_that_did_not_finish_is_refused(
    world: Path, phase: str
) -> None:
    """Only a plan that finished may be cleared.

    A plan that is running, waiting or asking for a decision is the
    operator's work, and clearing it would be a way of losing it — so
    that is a 409, not a quiet success.
    """
    _seed(WORKING_PLAN, phase, plans_root=world)

    response = client.post(CLEAR_PATH.format(plan_id=WORKING_PLAN))

    assert response.status_code == 409, response.text
    assert response.json()["error"] == "conflict", response.text


def test_an_unknown_plan_is_not_found(world: Path) -> None:
    """A plan that is not there is a 404, not a 200.

    The clear writes a record for the plan it was asked about, so
    answering 200 for a plan that does not exist would leave a record
    for a plan nobody can ever see.
    """
    response = client.post(
        CLEAR_PATH.format(plan_id="20261226-no-such-plan")
    )

    assert response.status_code == 404, response.text
    assert response.json()["error"] == "not_found", response.text


def test_a_request_without_the_guard_header_is_refused(world: Path) -> None:
    """The clear sits inside the guarded surface.

    A request that arrives without ``X-PDT-Request`` never reaches a
    handler at all: the guard is middleware over every ``/api/`` path.
    The 403 here is the guard's own answer, and it means the endpoint
    is not a hole in the surface the UI drives.
    """
    _seed(DONE_PLAN, "completed", finished_ago=timedelta(minutes=5),
          plans_root=world)

    response = client.post(
        CLEAR_PATH.format(plan_id=DONE_PLAN),
        headers={"X-PDT-Request": "not-the-value"},
    )

    assert response.status_code == 403, response.text
    assert response.json()["error"] == "forbidden", response.text
    # The card is still on the page: the request never got that far.
    assert _spans() == ["finished"], _cards()


# ---------------------------------------------------------------------------
# 5. Nothing else moves
# ---------------------------------------------------------------------------


def test_the_counts_do_not_move(world: Path) -> None:
    """The counts are the population, and the population did not change.

    The counts are counted off the whole facts, before the view that
    draws the cards filters anything out — so a finished plan was
    already counted before this feature existed, and drawing its card
    does not make it a second plan.
    """
    _seed(DONE_PLAN, "completed", finished_ago=timedelta(minutes=5),
          plans_root=world)

    counts = _state()["counts"]

    assert counts["total"] == 1, counts
    assert counts["by_phase"].get("completed") == 1, counts
    assert counts["active"] == 0, counts


def test_a_cleared_plan_is_still_counted(world: Path) -> None:
    """The clear takes the **card** off the page, not the plan off the
    population.

    The counts are the population the cards are a view of.  A clear
    that moved a plan out of the count would make the count and the
    card disagree about the same population.
    """
    _seed(DONE_PLAN, "completed", finished_ago=timedelta(minutes=5),
          plans_root=world)

    response = client.post(CLEAR_PATH.format(plan_id=DONE_PLAN))
    assert response.status_code == 200, response.text

    counts = _state()["counts"]
    assert counts["total"] == 1, counts
    assert counts["by_phase"].get("completed") == 1, counts


def test_the_sidebar_still_hides_the_finished_plan(world: Path) -> None:
    """The clear did not move the plan into the sidebar.

    The change is about the scheduler page and only about the scheduler
    page: the listing (the sidebar) keeps its own rule about what work
    is left to do, and a finished plan is not work.
    """
    _seed(DONE_PLAN, "completed", finished_ago=timedelta(minutes=5),
          plans_root=world)

    listing = client.get("/api/plans")

    assert listing.status_code == 200, listing.text
    listed = [str(row.get("id")) for row in listing.json()]
    assert DONE_PLAN not in listed, listed
