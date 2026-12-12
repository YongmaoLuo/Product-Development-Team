"""The plan listing asks the one control point whether a plan is over.

What is under test
==================

``GET /api/plans`` used to decide for itself whether a plan was still in
play, and it decided with two vocabularies that did not cover the same
words twice:

* a plan that carried a ``plan_verification`` row was judged by the
  **workflow**'s terminal phases alone — and ``archived`` is not one of
  them, so an archived plan that still carried a verification row stayed
  in the sidebar;
* ``import_failed`` was in **no** terminal set at all, so a plan the fast
  lane refused to turn into a runnable plan stayed in the sidebar too.

Both answers the control point (``plan_visibility``) already gives: a
plan that is **put away** — ``archived`` or ``import_failed`` — is not in
play, and a verification loop does not resurrect it.

This file pins the delegation:

* the listing's terminal gate is ``not sidebar_visible(...)`` — the
  control point's answer, not a second one;
* the three vocabularies are the control point's, re-exported under the
  names ``routes.plans`` has always exported (``TERMINAL_PHASES`` and
  friends), so ``plan_lifecycle_service`` and the existing tests keep
  working and there is still exactly one table of each;
* the workflow verdict (``_workflow_phase_is_terminal``) is the control
  point's answer too — the two gates of the listing cannot disagree
  about which plans are over.

The properties
==============

* **archived is terminal, verification row or not** — a plan an operator
  put away is not in play, whatever is still recorded about it;
* **import_failed is terminal** — the material never became a runnable
  plan, so there is nothing to list;
* **an evicted plan stays listed** — the run is over, the plan is not: it
  gave way to another plan and is waiting for its next turn;
* **the workflow verdict agrees with the control point** — for every
  phase, with and without a verification row;
* **a missing verdict is no verdict** — ``None``, an empty string and a
  non-string are normalised by the control point rather than compared as
  if they were words;
* **the default filter changes, the listing does not** —
  ``include_terminal=true`` still shows every plan.
"""

from __future__ import annotations

import json
from typing import Any, Dict

import pytest
from fastapi.testclient import TestClient

import plan_visibility
from plan_visibility import PlanFacts, sidebar_visible

from server import app, invalidate_plans_cache

pytestmark = pytest.mark.unit

client = TestClient(app)


# ---------------------------------------------------------------------------
# The pure judgements
# ---------------------------------------------------------------------------


def _plans_module():
    """``routes.plans``, imported the only way that works.

    ``routes.plans`` imports ``server`` at module level and ``server``
    imports ``routes.plans`` back (for a handful of helpers), so the
    first of the two to be imported has to be ``server``.
    """
    import server  # noqa: F401  — imported first, on purpose
    from routes import plans

    return plans


def test_archived_with_verification_is_not_listed() -> None:
    """An archived plan is over — the verification row does not say otherwise.

    The verification row used to be the one thing that could bring an
    archived plan back into the sidebar: a plan that carries one is
    judged by the *workflow*'s terminal phases alone, and ``archived``
    is not among them.  It cannot work that way: a plan an operator put
    away is not in play, whatever is still recorded about it.
    """
    plans = _plans_module()

    assert plans._plan_is_terminal(
        "archived", None, None, has_verification=True,
    ) is True

    # And without a verification row it was already terminal — the
    # archived phase ends the plan either way.
    assert plans._plan_is_terminal("archived", None, None) is True


def test_import_failed_is_not_listed() -> None:
    """A plan the fast lane refused to import is over.

    ``import_failed`` was in no terminal set at all, so the plan stayed
    in the sidebar: the material never became a runnable plan, and there
    is nothing for the operator to act on.
    """
    plans = _plans_module()

    assert plans._plan_is_terminal("import_failed", None) is True

    # The refusal outranks the verification row too.
    assert plans._plan_is_terminal(
        "import_failed", None, None, has_verification=True,
    ) is True


def test_evicted_queued_plan_stays_listed() -> None:
    """A stopped run is not always a dead plan.

    An eviction stops the run and puts the plan **back in the queue** to
    wait for its next turn.  The phase says ``queued`` and the execution
    row says ``stopped``; the stop reason is what says which of the two
    meanings is the right one.  A listing that filters the victim out
    hides a plan that is still going to run.
    """
    plans = _plans_module()

    assert plans._plan_is_terminal("queued", "stopped", "evicted:u") is False

    # The exception is narrow: it needs the ``evicted:`` reason.  A run
    # that was stopped for any other reason really is over.
    assert plans._plan_is_terminal(
        "queued", "stopped", "user_requested",
    ) is True


def test_workflow_verdict_matches_listing() -> None:
    """The two gates of the listing cannot disagree about what is over.

    The listing filters twice: once on the plan's whole verdict
    (``_plan_is_terminal``) and once on the phase alone, after the
    runtime claim was refuted (``_workflow_phase_is_terminal``).  The
    second one asks the control point, so the two gates answer with one
    vocabulary.
    """
    plans = _plans_module()

    # The concrete answers first — the words the leak was about.
    assert plans._workflow_phase_is_terminal("archived") is True
    assert plans._workflow_phase_is_terminal(
        "archived", has_verification=True,
    ) is True
    assert plans._workflow_phase_is_terminal("import_failed") is True
    assert plans._workflow_phase_is_terminal(
        "import_failed", has_verification=True,
    ) is True
    assert plans._workflow_phase_is_terminal(
        "completed", has_verification=True,
    ) is True
    # ``postprocess_failed`` is parked, not over: the plan waits for a
    # decision to continue, so it has to stay findable.
    assert plans._workflow_phase_is_terminal(
        "postprocess_failed", has_verification=True,
    ) is False
    assert plans._workflow_phase_is_terminal("executing") is False

    phases = (
        "",
        "queued",
        "executing",
        "interview",
        "completed",
        "failed",
        "stopped",
        "verification_passed",
        "verification_failed",
        "postprocess_failed",
        "archived",
        "import_failed",
    )

    for phase in phases:
        for has_verification in (False, True):
            expected = plan_visibility.workflow_phase_is_terminal(
                phase, has_verification=has_verification,
            )
            assert plans._workflow_phase_is_terminal(
                phase, has_verification=has_verification,
            ) is expected, (phase, has_verification)

            # And the control point's own answer is the visibility
            # answer for a plan whose only fact is its phase: a phase
            # that hides the plan ends it, with or without a run.
            assert expected is (not sidebar_visible(PlanFacts(
                phase=phase, has_verification=has_verification,
            ))), (phase, has_verification)


def test_the_vocabularies_are_the_control_points() -> None:
    """One table of each — re-exported, not re-implemented.

    ``routes.plans.TERMINAL_PHASES`` (and its two siblings) are the
    names ``plan_lifecycle_service`` and the existing tests reach for.
    They are the control point's tables, imported under those names, so
    a second copy cannot start drifting away from the control point.
    """
    plans = _plans_module()

    assert plans.TERMINAL_PHASES is plan_visibility.LISTING_TERMINAL_PHASES
    assert (
        plans.WORKFLOW_TERMINAL_PHASES
        is plan_visibility.WORKFLOW_TERMINAL_PHASES
    )
    assert (
        plans.TERMINAL_EXEC_STATUSES
        is plan_visibility.TERMINAL_EXEC_STATUSES
    )

    # The sets themselves did not move: the notification layer keeps its
    # own copy of the terminal phases, and the two must stay equal.
    assert plans.TERMINAL_PHASES == frozenset({
        "completed", "failed", "stopped",
        "verification_passed",
        "verification_failed",
        "postprocess_failed",
        "archived",
    })


def test_missing_and_non_string_facts_do_not_raise() -> None:
    """A missing verdict is no verdict.

    ``exec_status`` and ``stop_reason`` arrive from a database column
    that may hold anything.  A non-string is not a word, so it is
    normalised to the empty word rather than compared as if it were one
    — and no call may raise on the way there.
    """
    plans = _plans_module()

    assert plans._plan_is_terminal("executing", None) is False
    assert plans._plan_is_terminal("executing", "") is False
    assert plans._plan_is_terminal("executing", 123) is False
    assert plans._plan_is_terminal("executing", None, None) is False
    assert plans._plan_is_terminal("executing", None, 123) is False
    assert plans._plan_is_terminal(None, None, None) is False
    assert plans._plan_is_terminal("", None, None) is False


# ---------------------------------------------------------------------------
# The production route
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _fresh_listing(monkeypatch, tmp_path):
    """Point the listing at this test's own plans tree."""
    monkeypatch.setattr("server.PLANS_DIR", tmp_path / "plans")
    (tmp_path / "plans").mkdir(parents=True, exist_ok=True)
    invalidate_plans_cache()
    yield
    invalidate_plans_cache()


def _seed_plan(plan_id: str) -> None:
    """Materialise the plan directory a routing row has to match.

    ``tasks.json`` is what makes the listing's artifact heuristic answer
    ``queued``; the directory is also what makes the tree and the state
    database describe each other (the listing refuses to answer when
    they do not).
    """
    from server import PLANS_DIR

    plan_dir = PLANS_DIR / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "tasks.json").write_text(
        json.dumps({
            "plan_id": plan_id,
            "tasks": [{"id": "1", "title": "wait for the next turn"}],
        }),
        encoding="utf-8",
    )


def _seed_routing_row(plan_id: str, phase: str) -> None:
    """Write the routing row that carries the phase."""
    from server import _state_db_path
    from state_machine.db.connection import open as db_open
    from state_machine.db.schema import migrate
    from state_machine.repositories.routing_repository import RoutingRepository

    conn = db_open(_state_db_path(None))
    try:
        migrate(conn)
        RoutingRepository(conn).insert(plan_id, phase)
    finally:
        conn.close()


def _seed_verification_row(plan_id: str) -> None:
    """Write the verification row that used to resurrect an archived plan."""
    from server import _state_db_path
    from state_machine.db.connection import open as db_open
    from state_machine.db.schema import migrate
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    conn = db_open(_state_db_path(None))
    try:
        migrate(conn)
        VerificationRepository(conn).insert(plan_id, "running")
    finally:
        conn.close()


def _listing(*, include_terminal: bool = False) -> Dict[str, Any]:
    """The default listing, read through the production route."""
    invalidate_plans_cache()
    response = client.get(
        "/api/plans",
        params={"include_terminal": "true"} if include_terminal else None,
    )
    assert response.status_code == 200, response.text
    return {entry["id"]: entry for entry in response.json()}


def test_the_listing_does_not_return_archived_or_import_failed_plans() -> None:
    """The default listing says no to both — and yes to everything else.

    Three plans, one listing, two answers.  The archived one still
    carries a verification row (the combination that used to keep it in
    the sidebar), the import-failed one never became a runnable plan,
    and the third is waiting for its turn — so it stays.

    The last assertion is the boundary of this change: the *filter*
    changed, the listing did not.  ``include_terminal=true`` still shows
    every plan, terminal ones included.
    """
    archived = "20261210-archived-with-verification"
    refused = "20261210-import-failed"
    waiting = "20261210-waiting"

    for plan_id in (archived, refused, waiting):
        _seed_plan(plan_id)

    _seed_routing_row(archived, "archived")
    _seed_routing_row(refused, "import_failed")
    _seed_routing_row(waiting, "queued")
    _seed_verification_row(archived)

    entries = _listing()

    assert archived not in entries, (
        f"an archived plan is still in the listing: {sorted(entries)!r}"
    )
    assert refused not in entries, (
        f"a plan the fast lane refused is still in the listing: "
        f"{sorted(entries)!r}"
    )
    assert waiting in entries, (
        f"a plan waiting for its turn is missing from the listing: "
        f"{sorted(entries)!r}"
    )

    every = _listing(include_terminal=True)
    assert archived in every, sorted(every)
    assert refused in every, sorted(every)
    assert waiting in every, sorted(every)
