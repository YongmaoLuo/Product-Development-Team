"""The status endpoints are projections of ONE snapshot (task 13 / repair-06).

What this file pins
-------------------

Three endpoints used to answer "where is this plan" from three
different places: the plan status endpoint assembled the snapshot,
the execution endpoint read the ``plan_execution`` row and recomputed
the phase, and the verification endpoint read the routing row and
recomputed it again.  Each answer was internally consistent and the
three answers could disagree — which is what a card showing one phase
and an API showing another is made of.

Now the three endpoints are **projections of the same snapshot**, and
the projection carries the snapshot's identity:

* ``version`` — the record's version.  Strictly equal across the
  three, because they describe one record;
* ``epoch`` — the generation the ownership belongs to;
* ``executor`` — who owns the plan;
* ``generated_at`` — when the answer was assembled.  Equal within a
  second across the three, because three requests are three reads of
  one moment.

The equality of ``version`` is the strong claim and the one worth
having: two endpoints that describe different versions of a plan are
describing different plans, whatever else they agree about.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import server  # noqa: E402  — imported first: the routes import it back

client = TestClient(server.app)


# ---------------------------------------------------------------------------
# The fixture
# ---------------------------------------------------------------------------


@pytest.fixture
def seeded_plan(isolated_data_root, make_plan):
    """A plan with a record, a directory and a task list.

    The three endpoints answer different questions, so each of them
    needs something to answer about: the routing row gives the phase
    and the version, the directory makes the plan exist for the routes
    that look for it, and the task list keeps the phase rule from
    refusing (a plan with files but no rows is "I cannot say").

    The execution row is what makes the phase survive: ``executing`` is
    the one phase that describes a PROCESS, so the snapshot refutes it
    when nothing is running behind it.  Its verdict is a terminal one,
    so the watchdog has nothing to judge and no second writer moves the
    version between the three requests.
    """
    plan_id = make_plan(phase="executing", version=42, epoch=7)
    plan_dir = isolated_data_root.plan_dir(plan_id)
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "tasks.json").write_text(
        json.dumps({"tasks": []}), encoding="utf-8"
    )
    _seed_execution_row(isolated_data_root, plan_id, plan_dir)
    return plan_id


def _seed_execution_row(root, plan_id: str, plan_dir: Path) -> None:
    """The execution record of a run that happened."""
    conn = root.connect()
    try:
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


def _bodies(plan_id: str):
    """The three status answers, as JSON bodies."""
    answers = {}
    for name, url in (
        ("plan", f"/api/plan/{plan_id}/status"),
        ("execution", f"/api/execution/{plan_id}/status"),
        ("verification", f"/api/verification/{plan_id}/status"),
    ):
        response = client.get(url)
        assert response.status_code == 200, (
            f"{url} answered {response.status_code}: {response.text}"
        )
        answers[name] = response.json()
    return answers


# ---------------------------------------------------------------------------
# The envelope
# ---------------------------------------------------------------------------


def test_three_endpoints_share_version(seeded_plan):
    """One record, one version, three answers.

    Strictly equal — not "close", not "the same record as far as
    anybody can tell".
    """
    bodies = _bodies(seeded_plan)

    assert bodies["plan"]["version"] == 42
    assert (
        bodies["plan"]["version"]
        == bodies["execution"]["version"]
        == bodies["verification"]["version"]
    )


def test_epoch_and_executor_match(seeded_plan):
    """The generation and the owner are the snapshot's, in every answer.

    A takeover changes the generation without changing the phase, so
    two endpoints that agree on the phase can still be describing two
    different owners.  The epoch is what tells them apart.
    """
    bodies = _bodies(seeded_plan)

    assert bodies["plan"]["epoch"] == 7
    assert (
        bodies["plan"]["epoch"]
        == bodies["execution"]["epoch"]
        == bodies["verification"]["epoch"]
    )
    assert (
        bodies["plan"]["executor"]
        == bodies["execution"]["executor"]
        == bodies["verification"]["executor"]
    )


def test_generated_at_within_one_second(seeded_plan):
    """The three answers were assembled at the same moment.

    A second of tolerance, because the stamps are second-resolution:
    the claim is "these describe one moment", not "these were
    assembled by the same instruction".
    """
    bodies = _bodies(seeded_plan)

    stamps = []
    for name, body in bodies.items():
        assert body.get("generated_at"), (
            f"the {name} answer does not say when it was assembled — two "
            "answers that cannot be compared cannot be checked"
        )
        stamps.append(datetime.fromisoformat(
            body["generated_at"].replace("Z", "+00:00")
        ))

    spread = (max(stamps) - min(stamps)).total_seconds()
    assert spread <= 1.0, (
        f"the three answers were assembled {spread:.1f}s apart — they do "
        "not describe one moment"
    )


def test_every_answer_carries_the_same_envelope(seeded_plan):
    """The envelope is the same set of fields in all three answers.

    Not the same values only — the same FIELDS.  An answer that
    carries the version but not the epoch is an answer a reader has to
    guess about.
    """
    bodies = _bodies(seeded_plan)

    envelope = {
        "plan_id", "phase", "phase_source", "version", "epoch",
        "executor", "generated_at", "divergences",
    }
    for name, body in bodies.items():
        missing = envelope - set(body)
        assert not missing, (
            f"the {name} answer does not carry {sorted(missing)}"
        )


def test_the_phase_is_the_snapshot_phase(seeded_plan):
    """The phase every answer publishes is the one the record holds.

    The endpoints used to derive the phase themselves, each from its
    own tables.  Now they publish the snapshot's phase — which is why
    the three cannot disagree about it.
    """
    bodies = _bodies(seeded_plan)

    assert bodies["plan"]["phase"] == "executing"
    assert bodies["execution"]["phase"] == "executing"
    assert bodies["verification"]["phase"] == "executing"


# ---------------------------------------------------------------------------
# The plan state endpoint is the same source too
# ---------------------------------------------------------------------------


def test_the_state_endpoint_shares_the_envelope(seeded_plan):
    """``GET /api/plan/{id}/state`` answers from the same snapshot.

    It used to read ``PlanState.get_state()`` — a fourth independent
    source, with its own fallback to a legacy sidecar.  A reader that
    compared it with the three status endpoints was comparing four
    answers about one plan.
    """
    response = client.get(f"/api/plan/{seeded_plan}/state")
    assert response.status_code == 200, response.text
    body = response.json()

    bodies = _bodies(seeded_plan)

    assert body["version"] == bodies["plan"]["version"]
    assert body["epoch"] == bodies["plan"]["epoch"]
    assert body["phase"] == bodies["plan"]["phase"]
    assert body["generated_at"] == bodies["plan"]["generated_at"]
