"""The idle scheduler's document — the one the panel polls when nothing runs.

Background
----------
``GET /api/scheduler/state`` is what the operator's panel polls, and it
keeps polling whether or not there is anything to show.  Four ways of
not having a scheduler lead to the same fallback: the engine was never
bound (the scheduler is disabled in the configuration), the engine's
snapshot raises, the engine answers with something that is not a
document, and a caller asks the read model for a state of its own.

The fallback used to answer with an **empty fleet block** — ``fleet``
was ``{}``.  That is the shape the panel cannot draw: the fleet strip
reads ``plan_count``, ``capacity``, ``queue``, ``agent_load``,
``active_entries``, ``over_capacity`` and ``high_load``, and every one
of them was missing.  A panel that has to decide what an absent number
means is a panel that guesses, and a panel that guesses is a panel
that lies.

So the idle document is a **complete reading**: the same document the
busy scheduler answers with, with the numbers at zero.  The three
quantities stay three quantities — the plans that are working, the
work those plans carry, the entries the backend is tracking — and each
one keeps its own unit, so the operator can still tell 「计划数少但
agent 多」 from 「计划数多但 agent 少」.

The three numbers and their units
---------------------------------
* ``plan_count`` — how many **plans** are working;
* ``agent_load`` — how much **work** they carry, an approximation of
  the number of sub-agents, with :data:`plan_scheduler.fleet.AGENT_LOAD_LABEL`;
* ``active_entries`` — how many **entries** the backend is tracking,
  with :data:`plan_scheduler.fleet.ACTIVE_ENTRIES_LABEL`.

The units are read from the fleet module's own constants, not written
out here: a second copy of the words is a second answer to "what does
this number count", and the two would drift the first time one of them
is edited.

The guard header
----------------
Every request here carries ``X-PDT-Request: 1``: the request guard is
middleware over every ``/api/`` path, so a request without the header
never reaches a handler at all.  The suite's hermetic environment
injects the header into every ``TestClient``, which is why the calls
below do not spell it out.

Why this directory has no ``__init__.py``
-----------------------------------------
The production package is called ``plan_scheduler``, and so is this
directory.  A package marker here would make pytest import this
directory as the **top-level** package ``plan_scheduler``, and the name
would then mean two things at once.  This directory deliberately has
none — the sibling files say the whole of it.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict

import pytest
from fastapi.testclient import TestClient

_BACKEND_DIR = Path(__file__).resolve().parents[3]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import server  # noqa: E402
from plan_scheduler.config import DEFAULT_CAPACITY  # noqa: E402
from plan_scheduler.fleet import (  # noqa: E402
    ACTIVE_ENTRIES_LABEL,
    AGENT_LOAD_LABEL,
)

client = TestClient(server.app)

#: The endpoint under test.
STATE_PATH = "/api/scheduler/state"

#: The fields the fleet strip reads.  A field that is not there is a
#: field the panel has to invent, and an invented number is a lie.
FLEET_KEYS = {
    "plan_count",
    "ledger_used",
    "capacity",
    "queue",
    "over_capacity",
    "high_load",
    "agent_load",
    "agent_load_label",
    "active_entries",
    "active_entries_label",
    "stale_plans",
    "computed_at",
}


@pytest.fixture
def no_engine(monkeypatch):
    """Take the engine off the app — and put it back afterwards.

    The handle is ``app.state.scheduler_engine``: the same one the
    lifespan hangs the engine on.  An app without it is a scheduler
    that is disabled in the configuration, which is the ordinary case
    on a machine that does not schedule.
    """
    monkeypatch.delattr(server.app.state, "scheduler_engine", raising=False)
    yield


def _state() -> Dict[str, Any]:
    """The document the endpoint answers with."""
    response = client.get(STATE_PATH)
    assert response.status_code == 200, response.text
    return response.json()


# ---------------------------------------------------------------------------
# 1 — the idle document carries a complete reading
# ---------------------------------------------------------------------------


def test_idle_state_answers_a_complete_fleet(no_engine) -> None:
    """An idle scheduler answers with a reading, not with a hole.

    Every field the fleet strip reads is there, and the numbers are
    zero: an idle scheduler has no plans working, carries no work and
    tracks no entries.  A field that is **missing** would be worse
    than a field that is zero — the panel cannot draw a missing
    number, and it cannot tell "nothing is working" from "the server
    did not say".
    """
    body = _state()

    fleet = body["fleet"]
    assert FLEET_KEYS <= set(fleet), sorted(set(FLEET_KEYS) - set(fleet))
    assert fleet["plan_count"] == 0, fleet
    assert fleet["agent_load"] == 0, fleet
    assert fleet["active_entries"] == 0, fleet
    assert fleet["ledger_used"] == 0, fleet
    assert fleet["stale_plans"] == [], fleet
    assert fleet["over_capacity"] is False, fleet
    assert fleet["high_load"] is False, fleet
    assert isinstance(fleet["computed_at"], str), fleet
    assert fleet["computed_at"], fleet


def test_idle_state_carries_the_unit_labels(no_engine) -> None:
    """Each of the three numbers carries its own unit.

    The unit travels with the number: a number without its unit is a
    number the operator has to guess at, and the entries are never
    dressed as agents.  The words are read from the fleet module's own
    constants, so a second copy cannot drift away from the first.
    """
    fleet = _state()["fleet"]

    assert fleet["agent_load_label"] == AGENT_LOAD_LABEL, fleet
    assert fleet["active_entries_label"] == ACTIVE_ENTRIES_LABEL, fleet


def test_capacity_block_carries_queue(no_engine) -> None:
    """The capacity block says how many plans are waiting.

    The queue is a fourth number, and it is read from the **same**
    queue view the document's ``queue_length`` comes from — not a
    second count of the same queue, which would be a second answer to
    "how many are waiting".
    """
    body = _state()

    assert "queue" in body["capacity"], body["capacity"]
    assert body["capacity"]["queue"] == body["queue_length"], body


def test_fleet_capacity_matches_capacity_total(no_engine) -> None:
    """The fleet's slots are the document's slots.

    The two appear side by side in one document, so a consumer that
    reads one and a consumer that reads the other must not be told two
    different numbers.
    """
    body = _state()

    assert body["fleet"]["capacity"] == body["capacity"]["total"], body
    assert body["fleet"]["capacity"] == DEFAULT_CAPACITY, body


# ---------------------------------------------------------------------------
# 2 — every way of not having a reading gives the same document
# ---------------------------------------------------------------------------


def test_degraded_paths_are_the_same_document(monkeypatch) -> None:
    """An engine that fails gives the same document as no engine at all.

    Two ways of failing: the snapshot **raises**, and the snapshot
    answers with something that is **not a document**.  Both are
    answered with the idle read model, and the idle read model is a
    complete reading — not an empty fleet block that only the first
    path would have produced.
    """

    class _BrokenEngine:
        def snapshot(self) -> Dict[str, Any]:
            raise RuntimeError("the scheduler's state cannot be read")

    class _NotADocumentEngine:
        def snapshot(self) -> Any:
            return None

    readings = []
    for engine in (_BrokenEngine(), _NotADocumentEngine()):
        monkeypatch.setattr(
            server.app.state, "scheduler_engine", engine, raising=False
        )
        body = _state()
        readings.append(body["fleet"])

    for fleet in readings:
        assert FLEET_KEYS <= set(fleet), sorted(set(FLEET_KEYS) - set(fleet))
        assert fleet["plan_count"] == 0, fleet
        assert fleet["agent_load"] == 0, fleet
        assert fleet["active_entries"] == 0, fleet
        assert fleet["over_capacity"] is False, fleet
        assert fleet["high_load"] is False, fleet

    # The two paths answer with the same reading.  The **stamp** is
    # left out of the comparison on purpose: it says when the reading
    # was made, and two readings made at two moments are two moments.
    # Everything else — every number and every unit — is the same.
    first, second = (dict(fleet) for fleet in readings)
    first.pop("computed_at"), second.pop("computed_at")
    assert first == second, readings


# ---------------------------------------------------------------------------
# 3 — the document says what it measures
# ---------------------------------------------------------------------------


def test_body_never_says_active_wins(no_engine) -> None:
    """The document never says the active count is the measure.

    「以 active 为准」 is the wording that made the panel read one
    number as another: the *active* count is a count of agents, and
    the plan count is a count of plans, and the two are not the same
    question.  The document answers three questions — the plans that
    are working, the work they carry, the entries that are tracked —
    and it does not settle one of them by deferring to another.
    """
    response = client.get(STATE_PATH)

    assert response.status_code == 200, response.text
    assert "以 active 为准" not in response.text, response.text
