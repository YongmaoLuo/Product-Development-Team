"""The interrupted-agent list is answerable over HTTP.

The gap this closes
-------------------
The backend recovered the **plans** at boot (the execution states, the
verification states) and said nothing about the **agents**.  Nothing
read the plan's session sidecar at boot, so "which agent was
interrupted?" only ever surfaced when some component happened to need
its own key again — which is not an answer a restart can give, and not
an answer a person can ask.

This endpoint is that answer, over the same transport as everything
else: ``GET /api/plan/{plan_id}/interrupted-agents``.

What it answers
----------------
* the sidecar's in-flight section — a dispatch that started and never
  reached its terminal state (this is the source that survives a hard
  kill, because the record is written before the dispatch goes out);
* the verification point attempt records — a key that is still there
  after a restart is an attempt that never finished;
* the shutdown checkpoint — the executor's tasks a graceful stop caught
  in flight.

An empty list is an answer: "nothing was interrupted".
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import server  # noqa: E402
from dispatch_sessions import open_dispatch_session  # noqa: E402
from plan_sessions import KEY_PRD, save_session_id  # noqa: E402

client = TestClient(server.app)

PLAN_ID = "plan-interrupted-agents"


def _plan_dir() -> Path:
    plan_dir = server.PLANS_DIR / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    return plan_dir


def test_the_endpoint_names_the_interrupted_agents():
    plan_dir = _plan_dir()
    open_dispatch_session(
        plan_dir, key=KEY_PRD, kind="prd_generation",
    )

    response = client.get(f"/api/plan/{PLAN_ID}/interrupted-agents")

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["plan_id"] == PLAN_ID
    assert payload["count"] == 1, payload
    row = payload["interrupted"][0]
    assert row["key"] == KEY_PRD
    assert row["kind"] == "prd_generation"
    assert row["session_id"]
    assert row["source"] == "session_sidecar"


def test_the_endpoint_names_a_verification_point_attempt_that_never_finished():
    plan_dir = _plan_dir()
    save_session_id(plan_dir, "vp:1:VP-015", "a-vp-session")

    response = client.get(f"/api/plan/{PLAN_ID}/interrupted-agents")

    assert response.status_code == 200, response.text
    rows = response.json()["interrupted"]
    vp_rows = [row for row in rows if row["source"] == "vp_session_sidecar"]
    assert len(vp_rows) == 1, rows
    assert vp_rows[0]["key"] == "vp:1:VP-015"
    assert vp_rows[0]["session_id"] == "a-vp-session"


def test_the_endpoint_answers_an_empty_list_for_a_clean_plan():
    plan_dir = _plan_dir()
    (plan_dir / "prd.json").write_text("{}", encoding="utf-8")

    response = client.get(f"/api/plan/{PLAN_ID}/interrupted-agents")

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["interrupted"] == []
    assert payload["count"] == 0


def test_the_endpoint_404s_for_a_plan_that_does_not_exist():
    response = client.get("/api/plan/no-such-plan-at-all/interrupted-agents")

    assert response.status_code == 404
