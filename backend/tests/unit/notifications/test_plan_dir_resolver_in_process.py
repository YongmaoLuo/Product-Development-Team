"""The notifier reads plan state **in process**, from the route handlers.

Why this file exists
--------------------
On 2026-12-16 the notifier's four data fetches were changed from
``GET http://127.0.0.1:8000/...`` to a direct call of the handler that
serves the same body.  The change removed an HTTP hop from a process
calling *itself*: the request queued behind the very work the notifier
was reporting on, and a :8000 restart on that day left uvicorn waiting
on ``Waiting for connections to close.`` for requests this process had
opened against itself.

What the four fetches promise their callers is unchanged by that work,
so that is what this file pins:

* a plan that exists -> the handler's dict;
* a plan that does not exist -> ``None``, and **no exception**;
* a handler that refuses (an ``HTTPException``) -> ``None``;
* a handler that answers with a non-200 ``JSONResponse`` -> ``None``;
* a handler that blows up -> ``None``, and **no exception**.

The fetches are read-only for the notifier, but they are the *only*
thing standing between a card and a plan that no longer exists, so
"returns ``None``" and "raises" have to be told apart: the first means
"nothing to show yet", the second means "the worker thread died".

The fixture below builds a real plan — directory, ``state.db`` and the
three rows the handlers read — rather than stubbing the handlers, so
the answers these tests check are the answers the production handlers
give.  The stubbed-handler cases are the ones that pin the *edges*
(``None`` instead of an exception); the unstubbed ones pin the *wiring*
(``fetch_plan_status`` reaches ``routes.plans.get_plan_status``, and
not some other handler).
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[3]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from notifications.plan_dir_resolver import (  # noqa: E402
    fetch_execution_progress,
    fetch_plan_status,
    fetch_summary,
    fetch_verification_progress,
)

#: The plan the fixture builds.  A dated name, because the plans tree
#: classifies a plan's age from its directory name.
PLAN_ID = "20261216-in-process-fetch"


@pytest.fixture
def seeded_plan(isolated_plans_dir, tmp_path):
    """A plan on disk plus the three state rows the handlers read.

    ``isolated_plans_dir`` is the suite-wide autouse fixture in
    ``backend/tests/conftest.py``: it points ``server.PLANS_DIR`` and
    ``server._state_db_path`` at this test's ``tmp_path`` and sets the
    ``PDT_PLANS_DIR`` / ``PDT_STATE_DB_PATH`` knobs to the same place,
    so nothing here can reach the operator's own tree.

    The rows are the ones the four handlers read:

    * ``plan_routing`` — the phase (``/api/plan/{id}/status`` refuses
      with 503 when it cannot find them);
    * ``plan_execution`` — the project dir and the pid
      (``/api/execution/{id}/progress`` answers 404 without it);
    * ``plan_verification`` — the progress state
      (``/api/verification/{id}/progress`` answers 404 "verification
      not started" without it).
    """
    plans_dir = isolated_plans_dir
    plans_dir.mkdir(parents=True, exist_ok=True)

    plan_dir = plans_dir / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "interview.json").write_text(
        json.dumps({
            "requirement": "Read the plan state in process",
            "created_at": "2026-12-16T00:00:00Z",
        }),
        encoding="utf-8",
    )
    (plan_dir / "tasks.json").write_text(
        json.dumps({"tasks": []}), encoding="utf-8",
    )

    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.execution_repository import (
        ExecutionRepository,
    )
    from state_machine.repositories.routing_repository import (
        RoutingRepository,
    )
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    conn = open_db(tmp_path / "state.db")
    try:
        migrate(conn)
        RoutingRepository(conn).insert(plan_id=PLAN_ID, phase="executing")
        ExecutionRepository(conn).insert(
            plan_id=PLAN_ID,
            project_dir=str(tmp_path / "project"),
            exec_pid=os.getpid(),
            exec_status="running",
        )
        VerificationRepository(conn).insert(
            plan_id=PLAN_ID,
            verification_status="running",
            progress_state={
                "current_vp": {"id": "VP-1", "title": "A task", "started_at": None},
            },
        )
        yield PLAN_ID
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# The happy path — the real handlers, answering with the real bodies
# ---------------------------------------------------------------------------


def test_plan_status_answers_with_the_plan_snapshot(seeded_plan):
    """``/api/plan/{id}/status`` read in process, body and all."""
    payload = fetch_plan_status(seeded_plan)

    assert isinstance(payload, dict), (
        f"fetch_plan_status returned {type(payload).__name__}, not a dict"
    )
    assert payload["plan_id"] == seeded_plan


def test_summary_answers_with_the_aggregated_plan(seeded_plan):
    payload = fetch_summary(seeded_plan)

    assert isinstance(payload, dict), (
        f"fetch_summary returned {type(payload).__name__}, not a dict"
    )
    assert payload["plan_id"] == seeded_plan


def test_execution_progress_answers_with_the_counts(seeded_plan):
    payload = fetch_execution_progress(seeded_plan)

    assert isinstance(payload, dict), (
        f"fetch_execution_progress returned {type(payload).__name__}, not a dict"
    )
    assert payload["plan_id"] == seeded_plan


def test_verification_progress_answers_with_the_round(seeded_plan):
    payload = fetch_verification_progress(seeded_plan)

    assert isinstance(payload, dict), (
        f"fetch_verification_progress returned {type(payload).__name__}, "
        "not a dict"
    )
    assert payload["plan_id"] == seeded_plan


# ---------------------------------------------------------------------------
# The wiring — each fetch reaches its OWN handler
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "fetch, module_name, handler_name, expected_args",
    [
        (fetch_plan_status, "routes.plans", "get_plan_status", ("wiring-plan",)),
        # ``get_plan_summary`` takes the request first; ``None`` is the
        # value the other in-process callers pass (``routes/plans.py``
        # already calls ``_get_plan_summary_body(None, plan_id, sm)``),
        # and the handler does not read it.
        (
            fetch_summary,
            "routes.plans",
            "get_plan_summary",
            (None, "wiring-plan"),
        ),
        (
            fetch_execution_progress,
            "routes.execution",
            "get_execution_progress",
            ("wiring-plan",),
        ),
        (
            fetch_verification_progress,
            "routes.verification",
            "get_verification_progress",
            ("wiring-plan",),
        ),
    ],
)
def test_each_fetch_calls_its_own_handler(
    monkeypatch, fetch, module_name, handler_name, expected_args
):
    """A fetch that reached the wrong handler would still answer a dict.

    The bodies are similar enough that "the fetch returned something"
    proves nothing about *which* handler produced it — so the handler
    itself is stood in for, and the call is recorded.
    """
    seen = {}

    def _spy(*args, **kwargs):
        seen["args"] = args
        seen["kwargs"] = kwargs
        return {"plan_id": "spy"}

    monkeypatch.setattr(f"{module_name}.{handler_name}", _spy)

    assert fetch("wiring-plan") == {"plan_id": "spy"}
    assert seen["args"] == expected_args, (
        f"{module_name}.{handler_name} was called with {seen['args']!r}, "
        f"expected {expected_args!r}"
    )


# ---------------------------------------------------------------------------
# The refusals — None, never an exception
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "fetch",
    [
        fetch_plan_status,
        fetch_summary,
        fetch_execution_progress,
        fetch_verification_progress,
    ],
)
def test_a_plan_that_does_not_exist_answers_none(fetch):
    """A plan that is not there is "nothing to show", not a crash."""
    assert fetch("no-such-plan-in-process") is None


@pytest.mark.parametrize(
    "fetch",
    [
        fetch_plan_status,
        fetch_summary,
        fetch_execution_progress,
        fetch_verification_progress,
    ],
)
def test_a_handler_that_refuses_answers_none(monkeypatch, fetch):
    """``HTTPException`` is the handler saying no; the fetch says ``None``."""
    from fastapi import HTTPException

    def _refuse(*args, **kwargs):
        raise HTTPException(404, "Plan not found")

    monkeypatch.setattr("routes.plans.get_plan_status", _refuse)
    monkeypatch.setattr("routes.plans.get_plan_summary", _refuse)
    monkeypatch.setattr("routes.execution.get_execution_progress", _refuse)
    monkeypatch.setattr("routes.verification.get_verification_progress", _refuse)

    assert fetch("refused-plan") is None


@pytest.mark.parametrize(
    "fetch",
    [
        fetch_plan_status,
        fetch_summary,
        fetch_execution_progress,
        fetch_verification_progress,
    ],
)
def test_a_non_200_answer_is_none(monkeypatch, fetch):
    """A handler that answers with a refusal body is not a body."""
    from fastapi.responses import JSONResponse

    def _refuse(*args, **kwargs):
        return JSONResponse(
            status_code=503, content={"detail": "plan data unavailable"},
        )

    monkeypatch.setattr("routes.plans.get_plan_status", _refuse)
    monkeypatch.setattr("routes.plans.get_plan_summary", _refuse)
    monkeypatch.setattr("routes.execution.get_execution_progress", _refuse)
    monkeypatch.setattr("routes.verification.get_verification_progress", _refuse)

    assert fetch("refused-plan") is None


@pytest.mark.parametrize(
    "fetch",
    [
        fetch_plan_status,
        fetch_summary,
        fetch_execution_progress,
        fetch_verification_progress,
    ],
)
def test_a_handler_that_explodes_answers_none(monkeypatch, fetch):
    """An unexpected error is swallowed, logged, and answered with ``None``.

    The notifier's worker thread reads ``None`` as "retry next tick";
    an exception would kill the watch instead.
    """
    def _boom(*args, **kwargs):
        raise RuntimeError("the handler blew up")

    monkeypatch.setattr("routes.plans.get_plan_status", _boom)
    monkeypatch.setattr("routes.plans.get_plan_summary", _boom)
    monkeypatch.setattr("routes.execution.get_execution_progress", _boom)
    monkeypatch.setattr("routes.verification.get_verification_progress", _boom)

    assert fetch("exploding-plan") is None


def test_a_body_that_is_not_a_dict_answers_none(monkeypatch):
    """A handler that answers with something else is not a body either."""
    monkeypatch.setattr(
        "routes.plans.get_plan_status", lambda plan_id: ["not", "a", "dict"],
    )

    assert fetch_plan_status("odd-plan") is None


def test_a_200_json_response_answers_with_its_body(monkeypatch):
    """A handler that answers 200 as a ``JSONResponse`` is still a body.

    The status route answers with a plain dict today and with a
    ``JSONResponse`` when it refuses; the 200-with-a-body shape is the
    one that has to keep working if the handler ever answers every case
    the same way.
    """
    from fastapi.responses import JSONResponse

    monkeypatch.setattr(
        "routes.plans.get_plan_status",
        lambda plan_id: JSONResponse(status_code=200, content={"plan_id": plan_id}),
    )

    assert fetch_plan_status("json-plan") == {"plan_id": "json-plan"}


def test_the_body_is_encoded_the_way_the_http_version_delivered_it(monkeypatch):
    """The direct call must deliver what FastAPI's serialisation delivered.

    Over HTTP the handler's answer went through ``jsonable_encoder`` on
    its way out, so a ``datetime`` in the payload reached the caller as
    an ISO string.  A direct call hands over the handler's *raw* dict,
    and the difference lands in the one place that cannot absorb it: the
    notifier writes the payload into its card snapshot with
    ``json.dumps``, which refuses a ``datetime``.
    """
    from datetime import datetime, timezone

    monkeypatch.setattr(
        "routes.plans.get_plan_status",
        lambda plan_id: {
            "plan_id": plan_id,
            "created_at": datetime(2026, 12, 16, 9, 0, tzinfo=timezone.utc),
        },
    )

    payload = fetch_plan_status("encoded-plan")

    assert isinstance(payload, dict)
    # ``isoformat()`` — the exact form FastAPI's own serialisation
    # produced for this value over HTTP.
    assert payload["created_at"] == "2026-12-16T09:00:00+00:00", (
        f"created_at is {payload['created_at']!r} — the raw datetime "
        "reached the caller instead of its encoded form"
    )
    # The caller's own use of the payload: it writes it out as JSON.
    assert json.loads(json.dumps(payload))["plan_id"] == "encoded-plan"

