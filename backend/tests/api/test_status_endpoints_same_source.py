"""Five outlets, one snapshot (task 15 / repair-06).

The PRD names five places a reader can learn where a plan is:

* ``GET /api/plan/{id}/status`` — the card's own push;
* ``GET /api/plan/{id}/state`` — the state the card reads;
* ``GET /api/execution/{id}/status`` — the execution poller;
* ``GET /api/verification/{id}/status`` — the verification poller;
* ``GET /api/system/active`` — the roster of what is running now.

They used to be five answers to one question.  Each read its own tables
and recomputed the phase, and nothing stopped two of them from
disagreeing — which is what a card showing one phase while the API
behind it shows another is made of.

The claim this file pins is the one the PRD makes: **the five are the
same source**.  Not "usually agree" — the same snapshot, projected five
ways.  The strong form of the claim is the version: two outlets that
report different versions of a plan are describing different plans,
whatever else they agree about.

What this file pins
-------------------

* every outlet reports the same ``(version, phase, epoch)``;
* every outlet carries the same envelope — the same FIELDS, not only the
  same values;
* the frontend's own key (``current_phase``) is there and holds the
  snapshot's phase, so the card and the API cannot drift apart;
* the roster entry is the same snapshot as the plan's own answer, so
  the list of what is running cannot describe a different record than
  the detail it links to.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import server  # noqa: E402  — imported first: the routes import it back

client = TestClient(server.app)


#: The fields every outlet publishes.  The same set, in every answer.
ENVELOPE = {
    "plan_id", "phase", "current_phase", "phase_source", "version", "epoch",
    "executor", "generated_at", "divergences",
}


# ---------------------------------------------------------------------------
# The fixture
# ---------------------------------------------------------------------------


@pytest.fixture
def active_plan(isolated_data_root, make_plan):
    """A plan that is being executed, and that every outlet can answer about.

    The routing row carries the phase, the version and the generation,
    the executor identity puts the plan on the roster, and the task list
    keeps the phase rule from refusing (a plan with files but no rows is
    "I cannot say").

    The execution row is what makes the phase survive: ``executing`` is
    the one phase that describes a PROCESS, so the snapshot refutes it
    when nothing is running behind it.  Its verdict is a terminal one,
    so the watchdog has nothing to judge and no second writer moves the
    version between the reads.
    """
    plan_id = make_plan(phase="executing", version=42, epoch=7)
    plan_dir = isolated_data_root.plan_dir(plan_id)
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "tasks.json").write_text(
        json.dumps({"tasks": []}), encoding="utf-8"
    )

    conn = isolated_data_root.connect()
    try:
        conn.execute(
            "UPDATE plan_routing SET executor_role = ?, executor_pid = ?, "
            "executor_started_at = ? WHERE plan_id = ?",
            ("execution", os.getpid(), "2026-11-13T00:00:00Z", plan_id),
        )
        conn.execute(
            "INSERT INTO plan_execution ("
            "plan_id, attempt_count, exec_status, project_dir, "
            "started_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?)",
            (
                plan_id, 1, "completed", str(plan_dir),
                "2026-11-13T00:00:00Z", "2026-11-13T00:00:00Z",
            ),
        )
        conn.commit()
    finally:
        conn.close()

    return plan_id


def _body(url: str) -> dict:
    """The body of an outlet, asserted to have answered."""
    response = client.get(url)
    assert response.status_code == 200, (
        f"{url} answered {response.status_code}: {response.text}"
    )
    return response.json()


# ---------------------------------------------------------------------------
# The five outlets
# ---------------------------------------------------------------------------


def _the_five_outlets(plan_id: str) -> dict:
    """The five answers, by name.

    The roster answers with a LIST, so the plan's own row in it is the
    answer — the row that says what is running right now.
    """
    roster = _body("/api/system/active")
    entries = [
        row for row in roster["details"] if row["plan_id"] == plan_id
    ]
    assert entries, (
        "the plan declares an executor and is in a dispatch phase, so it "
        "belongs on the roster — the roster is not answering about it"
    )
    return {
        "plan_status": _body(f"/api/plan/{plan_id}/status"),
        "plan_state": _body(f"/api/plan/{plan_id}/state"),
        "execution_status": _body(f"/api/execution/{plan_id}/status"),
        "verification_status": _body(f"/api/verification/{plan_id}/status"),
        "roster": entries[0],
    }


def test_the_five_outlets_agree(active_plan):
    """One record, one version, one phase, one generation.

    Strictly equal on all three — the claim the PRD makes is not "the
    five usually agree", it is "the five are the same source".
    """
    answers = _the_five_outlets(active_plan)

    versions = {name: body["version"] for name, body in answers.items()}
    assert set(versions.values()) == {42}, versions

    phases = {name: body["phase"] for name, body in answers.items()}
    assert set(phases.values()) == {"executing"}, phases

    epochs = {name: body["epoch"] for name, body in answers.items()}
    assert set(epochs.values()) == {7}, epochs


def test_every_outlet_carries_the_same_envelope(active_plan):
    """The same FIELDS, not only the same values.

    An answer that carries the version but not the epoch is an answer a
    reader has to guess about — and a reader that has to guess is a
    reader that can be wrong.
    """
    answers = _the_five_outlets(active_plan)

    for name, body in answers.items():
        missing = ENVELOPE - set(body)
        assert not missing, (
            f"the {name} answer does not carry {sorted(missing)}"
        )


def test_the_frontend_key_holds_the_snapshot_phase(active_plan):
    """``current_phase`` — the key the card reads — is the snapshot's phase.

    The frontend reads ``state.current_phase`` and
    ``plan.current_phase || plan.status``.  So the key the card renders
    has to be there, and it has to hold what the snapshot says — the
    card and the API behind it are then reading the same answer.
    """
    answers = _the_five_outlets(active_plan)

    for name, body in answers.items():
        assert body["current_phase"] == "executing", (
            f"the {name} answer publishes current_phase="
            f"{body['current_phase']!r}"
        )


def test_the_generation_is_published_as_a_number(active_plan):
    """The generation is a number everywhere, not a string.

    A reader comparing two answers has to be able to compare them
    without parsing them first.
    """
    answers = _the_five_outlets(active_plan)

    for name, body in answers.items():
        assert isinstance(body["epoch"], int), (
            f"the {name} answer publishes epoch={body['epoch']!r}"
        )
        assert isinstance(body["version"], int), (
            f"the {name} answer publishes version={body['version']!r}"
        )


# ---------------------------------------------------------------------------
# The roster
# ---------------------------------------------------------------------------


def test_the_roster_entry_is_the_same_snapshot(active_plan):
    """``GET /api/system/active`` publishes the same identity.

    The roster is the other half of the card: the list of what is
    running.  A roster entry that carried a different version than the
    plan's own status endpoint would be the same plan described two
    ways.
    """
    roster = _body("/api/system/active")

    entries = [d for d in roster["details"] if d["plan_id"] == active_plan]
    assert entries, (
        "the plan declares an executor and is in a dispatch phase, so it "
        "belongs on the roster — the roster is not answering about it"
    )
    entry = entries[0]

    plan_status = _body(f"/api/plan/{active_plan}/status")

    assert entry["version"] == plan_status["version"]
    assert entry["phase"] == plan_status["phase"]
    assert entry["epoch"] == plan_status["epoch"]
