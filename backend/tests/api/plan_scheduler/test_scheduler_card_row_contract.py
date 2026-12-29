"""The scheduler's card rows, over HTTP.

What is pinned here
-------------------
``GET /api/scheduler/state`` is what the panel polls, so the shape of
the card rows it carries is a **contract**, not an implementation
detail: the panel draws one card template, and a row that grew or lost
a key would leave the template with a hole in it.

The document is read through the **mounted app** — a real request,
never a direct call into ``routes.scheduler`` — because the failure
this guards against is a route that answers with something else
entirely: the frontend catch-all is a GET too, and a path that reaches
it is answered with a file rather than with the read model.

1. **The card row's key set is closed.**  Exactly the eight the
   contract declares — the plan's name, its phase and the label beside
   it, the group it is drawn in, the runtime, the capacity occupancy
   and the plan's lifecycle.  One key more is a decision, not an
   accident.
2. **The leftovers are not on the page.**  The rows the scheduler's
   scope drops out do not come back as cards, and the plans that did
   something do — the task-bearing one included, because a plan that
   has generated tasks and has not started yet is a plan the scheduler
   is about to pick up.
3. **The fleet is passed on, and the count is its own.**  The reading
   comes back value by value, and ``capacity.used`` is the fleet's
   ``plan_count`` — the two are one number written twice, so a
   consumer that reads one and a consumer that reads the other cannot
   be told two different things.

The guard header
----------------
Every request here carries ``X-PDT-Request: 1``: the request guard is
middleware over every ``/api/`` path, so a request without the header
never reaches a handler at all.  The suite's hermetic environment
injects the header into every ``TestClient``, which is why the calls
below do not spell it out — and why a 403 in this file would mean the
route sits outside the guarded surface rather than that the caller
forgot a header.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi.testclient import TestClient

_BACKEND_DIR = Path(__file__).resolve().parents[3]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import server  # noqa: E402
from plan_scheduler.snapshot import build  # noqa: E402


client = TestClient(server.app)

#: The endpoint under test.
STATE_PATH = "/api/scheduler/state"

#: The keys a card row carries — and no others.
CARD_ROW_KEYS = {
    "plan_id",
    "plan_name",
    "span",
    "phase",
    "label",
    "runtime",
    "capacity",
    "lifecycle",
}


class _FakeEngine:
    """The engine's read side, with a state to read.

    The production engine answers ``snapshot()`` with the read model
    assembled by :func:`plan_scheduler.snapshot.build` — the same
    function, the same filter.  This one does the same thing with a
    state the test chooses, so the endpoint is exercised against the
    very projection the scheduler itself uses.
    """

    def __init__(self, state: Optional[Dict[str, Any]] = None) -> None:
        self._state = state if state is not None else {}

    def snapshot(self) -> Dict[str, Any]:
        return build(self._state)


@pytest.fixture
def install_engine(monkeypatch):
    """Put an engine on the app — and take it away afterwards.

    The handle is ``app.state.scheduler_engine``: the same one the
    lifespan hangs the engine on.
    """

    def _install(state: Optional[Dict[str, Any]] = None) -> _FakeEngine:
        engine = _FakeEngine(state)
        monkeypatch.setattr(
            server.app.state, "scheduler_engine", engine, raising=False
        )
        return engine

    return _install


def _plan_fact(
    plan_id: str,
    phase: str = "executing",
    task_count: int = 0,
    has_execution: bool = False,
    has_verification: bool = False,
) -> Dict[str, Any]:
    """One row of the plan facts, shaped like the reader writes it."""
    return {
        "plan_id": plan_id,
        "phase": phase,
        "task_count": task_count,
        "has_execution": has_execution,
        "has_verification": has_verification,
        "started_at": None,
        "workspace": "/ws",
    }


def _fleet(plan_count: int) -> Dict[str, Any]:
    """The fleet's reading, shaped like the fleet's own projection."""
    return {
        "plan_count": plan_count,
        "ledger_used": 3,
        "capacity": 6,
        "queue": 1,
        "over_capacity": False,
        "high_load": False,
        "agent_load": 5,
        "agent_load_label": "并发任务/验证点数与轮内模型步骤（约等于子 agent 数）",
        "active_entries": plan_count,
        "active_entries_label": "活动条目数（执行与验证条目累加）",
        "stale_plans": [],
        "computed_at": "2026-11-01T10:00:00+08:00",
    }


def _state(
    plan_facts: List[Dict[str, Any]], fleet: Dict[str, Any]
) -> Dict[str, Any]:
    """The state of one tick, as the engine hands it to the snapshot."""
    return {
        "capacity": 6,
        "used": fleet["plan_count"],
        "now": 1000.0,
        "min_runtime_seconds": 600,
        "queue": [],
        "running": [],
        "plan_facts": plan_facts,
        "fleet": fleet,
    }


def _leftovers(count: int) -> List[Dict[str, Any]]:
    """Rows of the leftover shape: a creation phase and no facts at all."""
    return [
        _plan_fact(f"leftover-{index}", phase="interview")
        for index in range(count)
    ]


# ---------------------------------------------------------------------------
# The card row's shape
# ---------------------------------------------------------------------------


def test_card_row_contract_over_http(install_engine) -> None:
    """The cards come back with exactly the keys the contract declares.

    The panel draws one card template, so every row has to carry the
    same keys: a row that grew one would leave the template with a
    hole, and a row that lost one would leave the panel reading a key
    that is not there.

    The rows on the page are the plans the scheduler's scope keeps —
    the six leftovers are not among them — and the fleet's reading is
    handed on value by value, with ``capacity.used`` being the fleet's
    own ``plan_count``.
    """
    fleet = _fleet(4)
    install_engine(
        _state(
            _leftovers(6)
            + [
                _plan_fact("p-tasks", phase="interview", task_count=2),
                _plan_fact("p-execution", phase="executing", has_execution=True),
                _plan_fact("p-verification", phase="executing", has_verification=True),
                _plan_fact("p-queued", phase="queued"),
            ],
            fleet,
        )
    )

    response = client.get(STATE_PATH)

    assert response.status_code == 200, response.text
    body = response.json()

    assert set(body["plans"][0]) == CARD_ROW_KEYS, sorted(body["plans"][0])
    assert len(body["plans"]) == 4, body["plans"]
    assert {row["plan_id"] for row in body["plans"]} == {
        "p-tasks",
        "p-execution",
        "p-verification",
        "p-queued",
    }

    # The fleet is passed on value by value, and the count the panel
    # draws is the fleet's own.
    assert body["fleet"] == fleet, body["fleet"]
    assert body["capacity"]["used"] == body["fleet"]["plan_count"] == 4


def test_the_idle_document_carries_the_same_keys(monkeypatch) -> None:
    """A scheduler that is not running answers the same document.

    The panel polls the endpoint whether or not anything is running, so
    the idle answer has to have the same shape as a busy one: the
    ``plans`` are an empty list and the ``fleet`` key is there.  A
    caller that branches on "is there anything to show" before it can
    read the answer is a caller with two answers to one question.
    """
    monkeypatch.delattr(server.app.state, "scheduler_engine", raising=False)

    response = client.get(STATE_PATH)

    assert response.status_code == 200, response.text
    body = response.json()

    assert body["plans"] == []
    assert "fleet" in body, sorted(body)
    assert body["capacity"]["used"] == 0
