"""``/continue`` must advance the plan, not just the interview file.

The hole this pins
------------------
``POST /api/interview/{id}/continue`` let the conversational interview
finish — ``interview.json`` said ``status: "complete"`` — but never moved
the plan's phase.  The plan stayed in ``interview`` while
``POST /api/prd/{id}/generate`` accepts ``interview_complete`` as its only
legal predecessor, so the very next call died with::

    Illegal transition from 'interview' to 'prd_generation'

``POST /api/interview/{id}/answer`` — the direct path — already moved the
plan.  Both now go through one helper, and the cases below pin that:

* a completing turn advances the phase to ``interview_complete``;
* an unfinished turn leaves the phase alone;
* a plan that has already moved on is left exactly where it is (no
  regression, no exception);
* the direct path still advances, and still answers the same way.

No model is called: ``Interviewer._query_interviewer`` is replaced with a
canned JSON payload and the coding tool is a stub.  The plan tree is
redirected into ``tmp_path`` — the tree the server owns is never touched.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


#: The five dimensions the interview has to cover.
REQUIRED_DIMENSIONS = (
    "background",
    "goals",
    "scope",
    "constraints",
    "acceptance",
)


#: What the interviewer says when the five dimensions are covered.
_COMPLETE_PAYLOAD = json.dumps(
    {
        "complete": True,
        "questions": [],
        "dimensions": {dim: f"{dim} content" for dim in REQUIRED_DIMENSIONS},
    }
)

#: What the interviewer says when it is still asking.
_INCOMPLETE_PAYLOAD = json.dumps(
    {
        "complete": False,
        "questions": ["What does done look like for this one?"],
        "dimensions": {"background": "some background"},
    }
)


class _StubCodingTool:
    """The model is replaced, so this tool is never asked anything."""


def _make_plan_dir(tmp_path: Path, plan_id: str, current_phase: str) -> Path:
    """A plan directory in a throwaway tree, sitting in ``current_phase``."""
    plan_dir = tmp_path / "plan_store" / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    state = {
        "plan_id": plan_id,
        "current_phase": current_phase,
        "completed_phases": [],
        "review_rounds": {"prd": 0, "arch": 0, "test": 0},
        "flags": {},
        "verification": {
            "status": "pending",
            "round": 0,
            "max_rounds": 3,
            "stop_reason": None,
        },
    }
    (plan_dir / "plan_state.json").write_text(
        json.dumps(state, indent=2), encoding="utf-8"
    )
    # An interview already under way: the route loads this file.
    (plan_dir / "interview.json").write_text(
        json.dumps(
            {
                "plan_id": plan_id,
                "created_at": "2026-01-01T00:00:00Z",
                "status": "in_progress",
                "dimensions": {},
                "chat_history": [],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return plan_dir


def _stub_query(payload: str):
    """An ``Interviewer._query_interviewer`` that returns ``payload``."""

    def _fake_query(self):
        return payload

    return _fake_query


def _phase_of(plan_dir: Path) -> str:
    """The plan's phase, read the way the server reads it."""
    from plan_state import PlanState

    return PlanState(plan_dir).get_state()["current_phase"]


@pytest.fixture
def client(tmp_path, monkeypatch):
    """A test client whose plan tree and model are both redirected."""
    from server import app

    monkeypatch.setattr("server.PLANS_DIR", tmp_path / "plan_store")
    monkeypatch.setattr(
        "server.create_coding_tool", lambda *args, **kwargs: _StubCodingTool()
    )
    return TestClient(app)


def test_continue_completing_the_interview_advances_the_phase(
    tmp_path, monkeypatch, client
):
    """The conversational path ends where the direct path ends."""
    plan_id = "b18-continue-complete"
    plan_dir = _make_plan_dir(tmp_path, plan_id, "interview")
    monkeypatch.setattr(
        "interviewer.Interviewer._query_interviewer", _stub_query(_COMPLETE_PAYLOAD)
    )

    response = client.post(
        f"/api/interview/{plan_id}/continue", json={"reply": "说完了，就这些"}
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["plan_id"] == plan_id
    assert payload["complete"] is True
    assert set(payload["dimensions"]) == set(REQUIRED_DIMENSIONS)

    # The plan moved on — this is the edge the PRD generation needs.
    assert _phase_of(plan_dir) == "interview_complete"

    # The interview file says what it always said.
    interview = json.loads((plan_dir / "interview.json").read_text(encoding="utf-8"))
    assert interview["status"] == "complete"


def test_continue_that_is_not_complete_leaves_the_phase_alone(
    tmp_path, monkeypatch, client
):
    """An unfinished turn advances nothing."""
    plan_id = "b18-continue-incomplete"
    plan_dir = _make_plan_dir(tmp_path, plan_id, "interview")
    monkeypatch.setattr(
        "interviewer.Interviewer._query_interviewer",
        _stub_query(_INCOMPLETE_PAYLOAD),
    )

    response = client.post(
        f"/api/interview/{plan_id}/continue", json={"reply": "还没说完"}
    )

    assert response.status_code == 200, response.text
    assert response.json()["complete"] is False
    assert _phase_of(plan_dir) == "interview"


@pytest.mark.parametrize("current_phase", ["interview_complete", "prd_review"])
def test_continue_leaves_a_plan_that_has_already_moved_on(
    tmp_path, monkeypatch, client, current_phase
):
    """No regression, and no exception: the guard keeps the plan put."""
    plan_id = "b18-continue-already-" + current_phase.replace("_", "-")
    plan_dir = _make_plan_dir(tmp_path, plan_id, current_phase)
    monkeypatch.setattr(
        "interviewer.Interviewer._query_interviewer", _stub_query(_COMPLETE_PAYLOAD)
    )

    response = client.post(
        f"/api/interview/{plan_id}/continue", json={"reply": "再说一句"}
    )

    assert response.status_code == 200, response.text
    assert response.json()["complete"] is True
    assert _phase_of(plan_dir) == current_phase


def test_answer_still_advances_the_phase(tmp_path, client):
    """The direct path keeps its behaviour — it only shares the helper now."""
    plan_id = "b18-answer-complete"
    plan_dir = _make_plan_dir(tmp_path, plan_id, "interview")

    responses = []
    for dimension in REQUIRED_DIMENSIONS:
        response = client.post(
            f"/api/interview/{plan_id}/answer",
            json={"dimension": dimension, "answer": f"{dimension} answer"},
        )
        assert response.status_code == 200, response.text
        responses.append(response.json())

    # The first four answers leave the plan where it was …
    assert responses[0]["current_phase"] == "interview"
    assert responses[0]["complete"] is False

    # … and the fifth one completes the interview and moves the plan.
    final = responses[-1]
    assert final["complete"] is True
    assert final["current_phase"] == "interview_complete"
    assert _phase_of(plan_dir) == "interview_complete"
