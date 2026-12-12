"""``GET /api/scheduler/plan/{plan_id}/detail`` — the plan's detail contract.

What is pinned here
-------------------
The detail endpoint answers with a plan's progress, and it answers with
one more thing: **which contract** that progress is drawn under.
``detail_contract`` is ``live`` while the plan is in play, ``history``
once it is not, and ``none`` when there is no plan to speak of.

The answer is not this endpoint's own opinion.  It comes from the one
control point that owns the rule — ``plan_visibility.detail_contract`` —
asked about the facts this route already carries.  That is the point of
the whole arrangement: the panel that draws the progress and the listing
that decides what is in play must not disagree about the same plan, and
two copies of the rule would be a second way for them to disagree.

So three things are pinned here:

1. **The key is there.**  The answer carries ``detail_contract``, always
   — a caller never has to guess between "no such key" and "no contract
   for this plan".
2. **The value is the control point's.**  It is the answer
   ``plan_visibility.detail_contract`` gives for that plan's facts, not a
   second table written here.  A rule that is replaced in the control
   point moves this answer with it.
3. **The three contracts are told apart.**  A plan in play is ``live``, a
   plan that is over is ``history``, and a plan that is not there is
   ``none``.

And one thing about the reader: the panel's open card reads the contract
out of the answer and draws the "nothing to show" wording for a ``none``.
Without that, a plan that is not there is drawn as though it were.

The request carries ``X-PDT-Request: 1`` — the guard every ``/api/*``
request has to satisfy, and the header the bundled UI sends.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi.testclient import TestClient

_BACKEND_DIR = Path(__file__).resolve().parents[3]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

# ``server`` first: it is the application, and it is what puts the
# routers on the app.  ``routes.plans`` is imported **after** it — the
# two modules import each other, and the application's own import order
# is the one that resolves the cycle.
import server  # noqa: E402
import plan_visibility  # noqa: E402
from plan_visibility import PlanFacts  # noqa: E402

client = TestClient(server.app)

#: The endpoint under test.
DETAIL_PATH = "/api/scheduler/plan/{plan_id}/detail"

#: The header every ``/api/*`` request carries (``request_guard``).
GUARD_HEADERS = {"X-PDT-Request": "1"}

#: The three contracts the control point answers with.
DETAIL_LIVE = "live"
DETAIL_HISTORY = "history"
DETAIL_NONE = "none"

#: The panel's own wording for a plan with nothing to show.
EMPTY_DETAIL = "这个计划还没有进度信息"

#: The panel under test — the open card's reader.
_APP_JS = _BACKEND_DIR.parent / "frontend" / "app.js"

#: The function that asks the open plan how it is doing.
_REFRESH_FUNCTION = "refreshExpandedPlan"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _isolated_plans_dir(monkeypatch, tmp_path):
    """Point ``PLANS_DIR`` at a tmp tree, and keep the listing cache cold."""
    monkeypatch.setattr("server.PLANS_DIR", tmp_path / "plans")
    (tmp_path / "plans").mkdir(parents=True, exist_ok=True)
    server.invalidate_plans_cache()
    yield
    server.invalidate_plans_cache()


@pytest.fixture
def seed_plan():
    """Seed a plan directory (and its routing row) — and clean it up after.

    The routing table lives in the session-level hermetic ``state.db``,
    so a row written here outlives the test unless it is deleted again.
    The database path is captured at **setup** time: a test that seeds
    no routing row never migrates that database, and the teardown must
    not open a file that is not there.
    """
    from server import _state_db_path

    db_path = _state_db_path(None)
    seeded: List[str] = []

    def _seed(
        plan_id: str,
        *,
        files: Optional[Dict[str, str]] = None,
        phase: Optional[str] = None,
    ) -> str:
        from server import PLANS_DIR

        plan_dir = PLANS_DIR / plan_id
        plan_dir.mkdir(parents=True, exist_ok=True)
        for name, content in (files or {}).items():
            (plan_dir / name).write_text(content, encoding="utf-8")
        if phase:
            from state_machine.db.connection import open as open_db
            from state_machine.db.schema import migrate
            from state_machine.repositories.routing_repository import (
                RoutingRepository,
            )

            conn = open_db(db_path)
            try:
                migrate(conn)
                repo = RoutingRepository(conn)
                if repo.find(plan_id) is None:
                    repo.insert(plan_id, phase)
            finally:
                conn.close()
        seeded.append(plan_id)
        return plan_id

    yield _seed

    if seeded:
        from state_machine.db.connection import open as open_db
        from state_machine.db.schema import migrate

        conn = open_db(db_path)
        try:
            # The schema may not exist yet: a test that seeds no routing
            # row never migrated this database.
            migrate(conn)
            for plan_id in seeded:
                conn.execute(
                    "DELETE FROM plan_routing WHERE plan_id = ?", (plan_id,)
                )
            conn.commit()
        finally:
            conn.close()


def _detail(plan_id: str):
    """Ask for one plan's detail."""
    return client.get(
        DETAIL_PATH.format(plan_id=plan_id), headers=dict(GUARD_HEADERS)
    )


# ---------------------------------------------------------------------------
# 1 — the key is there
# ---------------------------------------------------------------------------


def test_detail_carries_the_detail_contract(seed_plan):
    """The answer says which contract the plan's progress is drawn under.

    The key is always there — a caller never has to guess between "no
    such key" and "no contract for this plan".
    """
    plan_id = seed_plan(
        "plan-contract-key",
        files={"tasks.json": "[]"},
        phase="verification",
    )

    response = _detail(plan_id)

    assert response.status_code == 200, response.text
    body = response.json()

    assert "detail_contract" in body, body
    assert isinstance(body["detail_contract"], str), body
    assert body["detail_contract"] in (
        DETAIL_LIVE, DETAIL_HISTORY, DETAIL_NONE,
    ), body


# ---------------------------------------------------------------------------
# 2 — the value is the control point's
# ---------------------------------------------------------------------------


def test_detail_contract_is_the_control_points_answer(seed_plan):
    """The value is the one control point's answer, not a second table.

    The control point is asked about the facts the route already carries,
    so the panel that draws the progress and the listing that decides
    what is in play cannot disagree about the same plan.
    """
    plan_id = seed_plan(
        "plan-contract-source",
        files={"tasks.json": "[]"},
        phase="verification",
    )

    response = _detail(plan_id)
    assert response.status_code == 200, response.text
    body = response.json()

    expected = plan_visibility.detail_contract(
        PlanFacts(phase=body["phase"]),
    )
    assert body["detail_contract"] == expected, (
        body, expected,
    )
    assert expected == DETAIL_LIVE, expected


def test_detail_contract_follows_the_control_point(seed_plan, monkeypatch):
    """A rule that is replaced in the control point moves this answer too.

    The control point is asked through its module attribute, so a second
    copy of the rule written in the route would ignore this — and the
    route's own table would be exactly the drift the control point
    exists to end.
    """
    plan_id = seed_plan(
        "plan-contract-follows",
        files={"tasks.json": "[]"},
        phase="verification",
    )

    monkeypatch.setattr(
        plan_visibility,
        "detail_contract",
        lambda facts: "answer-of-the-control-point",
    )

    response = _detail(plan_id)

    assert response.status_code == 200, response.text
    assert response.json()["detail_contract"] == "answer-of-the-control-point", (
        response.text
    )


# ---------------------------------------------------------------------------
# 3 — the three contracts are told apart
# ---------------------------------------------------------------------------


def test_detail_contract_of_a_plan_in_play_is_live(seed_plan):
    """A plan that is still in play is drawn under the live contract."""
    plan_id = seed_plan(
        "plan-contract-live",
        files={"tasks.json": "[]"},
        phase="verification",
    )

    response = _detail(plan_id)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["phase"] == "verification", body
    assert body["detail_contract"] == DETAIL_LIVE, body


def test_detail_contract_of_a_plan_that_is_over_is_history(seed_plan):
    """A plan that is over is drawn under the history contract."""
    plan_id = seed_plan(
        "plan-contract-history",
        files={"tasks.json": "[]"},
        phase="completed",
    )

    response = _detail(plan_id)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["phase"] == "completed", body
    assert body["detail_contract"] == DETAIL_HISTORY, body


def test_detail_contract_without_a_plan_is_none(seed_plan):
    """A plan that is not there is ``none`` — there is nothing to draw.

    A directory with no routing row and no plan file is not a plan at
    all: there was nothing to read, so the contract is ``none`` rather
    than a plan to remember.
    """
    plan_id = seed_plan("plan-contract-none")

    response = _detail(plan_id)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["phase"] == "", body
    assert body["detail_contract"] == DETAIL_NONE, body


# ---------------------------------------------------------------------------
# 4 — the panel reads the contract
# ---------------------------------------------------------------------------


def _function_body(source: str, name: str) -> str:
    """Return the body text of the top-level ``function name(...)``.

    The body ends at the first line that is exactly ``}`` — the file's
    top-level functions close at column zero, so that line ends the
    function no matter what the body contains.
    """
    pattern = re.compile(
        r"^(?:async\s+)?function\s+" + re.escape(name) + r"\s*\([^)]*\)",
        re.MULTILINE,
    )
    match = pattern.search(source)
    assert match is not None, f"function {name}() not found in the source"
    lines = source[match.end() :].splitlines()
    collected: list[str] = []
    for line in lines:
        if line.rstrip() == "}":
            return "\n".join(collected)
        collected.append(line)
    raise AssertionError(f"unterminated function {name}()")


def test_the_open_card_reads_the_detail_contract():
    """The panel's reader must read the contract the answer carries.

    A reader that ignores it draws a plan that is not there as though it
    were, and the "nothing to show" wording never reaches the operator.
    """
    source = _APP_JS.read_text(encoding="utf-8", errors="replace")
    body = _function_body(source, _REFRESH_FUNCTION)

    assert "detail_contract" in body, (
        f"{_REFRESH_FUNCTION}() does not read the detail contract. The "
        "answer says which contract the plan's progress is drawn under, "
        "and the card is what reads it."
    )

    assert EMPTY_DETAIL in body, (
        f"{_REFRESH_FUNCTION}() does not say {EMPTY_DETAIL!r} for a plan "
        "with nothing to show. A contract of 'none' means there is no "
        "plan to draw."
    )

    assert "schedulerCardDetailHtml(" in body, (
        f"{_REFRESH_FUNCTION}() no longer draws the card's detail. Every "
        "contract other than 'none' keeps the card's own renderer."
    )
