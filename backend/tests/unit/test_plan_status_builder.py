"""``build_plan_status`` — the one public assembly point (task 11).

The assembly used to live in ``routes/plans.py`` as a private helper.
That is where it could not be reached from: ``routes/execution.py`` and
``routes/verification.py`` each read their own tables, and the card was
rendered from a third answer.  The assembly is **public** now, and the
snapshot it returns carries the facts a reader needs in order to say
*who owns this plan* — the record's ``version``, its ``epoch`` and the
``executor`` view.

What these tests pin:

* the snapshot carries the version, the epoch and the executor, read
  out of the routing row — field by field, not "roughly";
* a plan with no routing row still answers, with the defaults
  (``version=0``, no executor) rather than with an exception;
* an executor that has exited keeps its role: only its liveness
  changes;
* the route **delegates**: the assembly happens in one place and the
  route is a caller of it, not a second copy of it.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from tests.fixtures.authority_harness import write_plan_routing_row  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _seed_routing_row(root, plan_id: str, **columns) -> None:
    """Write the ``plan_routing`` row the snapshot reads.

    The executor columns are the ones the authoritative record grew
    (task 2): who owns the plan, which process that is, when it took
    the plan, and which generation the ownership belongs to.

    The row is written through the authority harness -- the one place
    in the test tree that writes an authority row -- so the shape of
    that row is decided there and not here.
    """
    write_plan_routing_row(
        root,
        plan_id,
        replace=True,
        current_phase=columns.get("phase", "executing"),
        version=int(columns.get("version", 0)),
        executor_role=columns.get("role"),
        executor_pid=columns.get("pid"),
        executor_started_at=columns.get("started_at"),
        executor_epoch=columns.get("epoch"),
        completed_phases="[]",
        review_rounds="{}",
        flags="{}",
        verification="null",
        last_updated="2026-11-12T10:00:00",
        updated_at="2026-11-12T10:00:00Z",
    )


def _a_pid_that_is_gone() -> int:
    """A process id that named a process a moment ago and names none now.

    Spawned and reaped here, so the pid is the kernel's to recycle and
    the reader under test has to find nothing there.
    """
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return child.pid


# ---------------------------------------------------------------------------
# The snapshot carries the record's identity
# ---------------------------------------------------------------------------


def test_snapshot_carries_version_epoch_executor(isolated_data_root):
    """The snapshot says who owns the plan, and which generation it is.

    One read answers "where is it" and "who owns it": the version is
    the counter every state write moves, the epoch is the generation
    the ownership belongs to, and the executor view names the owner.
    """
    import os

    from plan_status import ExecutorView, build_plan_status

    plan_id = "p1"
    started_at = "2026-11-12T10:00:00Z"
    _seed_routing_row(
        isolated_data_root,
        plan_id,
        phase="executing",
        version=42,
        role="execution",
        pid=os.getpid(),
        started_at=started_at,
        epoch=7,
    )

    snap = build_plan_status(plan_id)

    assert snap.plan_id == plan_id
    assert snap.version == 42
    assert snap.epoch == 7
    assert snap.executor == ExecutorView(
        role="execution",
        pid=os.getpid(),
        started_at=started_at,
        epoch=7,
        alive=True,
    ), snap.executor
    assert snap.generated_at, (
        "the snapshot must say when it was assembled — two readers that "
        "assembled their own snapshots could not otherwise say which "
        "answer is the newer one"
    )


def test_a_dead_executor_keeps_its_role(isolated_data_root):
    """An executor that exited keeps its role; only its liveness changes.

    The row is the plan's own record and it outlives the process that
    wrote it, so "the executor is gone" and "no executor ever owned
    this plan" are different statements — and only the first of them is
    answered by ``alive=False``.
    """
    from plan_status import build_plan_status

    plan_id = "p-dead"
    dead_pid = _a_pid_that_is_gone()
    _seed_routing_row(
        isolated_data_root,
        plan_id,
        phase="executing",
        version=3,
        role="execution",
        pid=dead_pid,
        started_at="2026-11-12T10:00:00Z",
        epoch=2,
    )

    snap = build_plan_status(plan_id)

    assert snap.executor is not None
    assert snap.executor.role == "execution"
    assert snap.executor.pid == dead_pid
    assert snap.executor.alive is False
    assert snap.executor.epoch == 2


# ---------------------------------------------------------------------------
# A plan with no record still answers
# ---------------------------------------------------------------------------


def test_missing_row_yields_defaults(isolated_data_root):
    """No routing row → the defaults, not an exception.

    A reader asking "where is this plan" must get an answer even when
    the record says nothing: the version is ``0``, there is no executor,
    and the phase is the resting one the default tier gives.
    """
    from plan_status import PHASE_SOURCE_DEFAULT, build_plan_status

    snap = build_plan_status("no-such-plan")

    assert snap.version == 0
    assert snap.epoch == 0
    assert snap.executor is None
    assert snap.phase == "", (
        "a plan with no records at all has no phase — that is the answer "
        "the snapshot has always given for that case"
    )
    assert snap.phase_source == PHASE_SOURCE_DEFAULT


# ---------------------------------------------------------------------------
# One assembly point
# ---------------------------------------------------------------------------


def test_route_delegates_to_public_builder(monkeypatch):
    """The route is a caller of the assembly, not a second copy of it.

    The assembly lives in one place; the route reaches it through the
    public name.  That is what makes "the card says X and the API says
    Y" unexpressible — there is only one X.
    """
    import server  # noqa: F401  — imported first: routes.plans imports it back
    import plan_status
    from routes import plans as routes_plans

    calls = []

    def fake_build(plan_id):
        calls.append(plan_id)
        return "the-snapshot"

    monkeypatch.setattr(plan_status, "build_plan_status", fake_build)

    assert routes_plans._build_plan_status("p1") == "the-snapshot"
    assert calls == ["p1"], (
        "the route must go through the public builder — a private copy of "
        "the assembly is how the two answers drifted apart in the first place"
    )


def test_the_artifact_conflict_is_still_a_409(isolated_data_root):
    """The conflict the route answers is the same 409 the builder raises.

    Two mutually exclusive artefacts in one plan directory is a question
    only a human can answer, so the framework refuses — and it refuses
    with the same body it always did.
    """
    import server  # noqa: F401  — imported first: routes.plans imports it back
    from fastapi import HTTPException

    from plan_status import build_plan_status

    plan_id = "p-conflict"
    plan_dir = isolated_data_root.plan_dir(plan_id)
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "tasks.json").write_text("[]")
    (plan_dir / "verification-plan.md").write_text("# plan\n")

    with pytest.raises(HTTPException) as excinfo:
        build_plan_status(plan_id)

    assert excinfo.value.status_code == 409
    assert excinfo.value.detail["error"] == "artifact_conflict"


# ---------------------------------------------------------------------------
# The rendering point
# ---------------------------------------------------------------------------
#
# The assembly answers "what is this plan".  The rendering answers "what
# does this surface publish" -- and it is the only place that decides,
# so two surfaces cannot publish two different answers about the same
# plan.


def _a_snapshot(**overrides):
    """A snapshot with a known identity, for the renderer to render."""
    from plan_status import PlanStatus

    fields = {
        "plan_id": "p1",
        "phase": "executing",
        "phase_source": "routing",
        "version": 42,
        "epoch": 7,
        "executor": None,
        "generated_at": "2026-11-13T00:00:00Z",
        "tasks": {"total": 3, "completed": 1, "in_progress": 1, "pending": 1},
    }
    fields.update(overrides)
    return PlanStatus(**fields)


def test_every_view_publishes_the_same_envelope():
    """The envelope is the same set of fields in every view.

    Not the same values only -- the same FIELDS.  An answer that carries
    the version but not the epoch is an answer a reader has to guess
    about, and a reader that has to guess can be wrong.
    """
    from plan_status import ENVELOPE_FIELDS, RENDER_VIEWS, render_status

    snapshot = _a_snapshot()

    for view in RENDER_VIEWS:
        rendered = render_status(snapshot, view)
        missing = set(ENVELOPE_FIELDS) - set(rendered)
        assert not missing, (
            f"the {view} rendering does not carry {sorted(missing)}"
        )


def test_every_view_publishes_the_same_values():
    """The envelope says the same thing in every view.

    The identity of the plan -- its version, its generation, its owner,
    the instant -- is the snapshot's.  Two views that published two
    different versions would be describing two different plans.
    """
    from plan_status import RENDER_VIEWS, render_status

    snapshot = _a_snapshot()

    for view in RENDER_VIEWS:
        rendered = render_status(snapshot, view)
        assert rendered["version"] == 42, view
        assert rendered["epoch"] == 7, view
        assert rendered["generated_at"] == "2026-11-13T00:00:00Z", view


def test_the_frontend_key_holds_the_snapshot_phase():
    """``current_phase`` -- the key the card reads -- is the snapshot's.

    The frontend reads ``state.current_phase`` and
    ``plan.current_phase || plan.status``.  The key has to be there, and
    it has to hold what the snapshot says, or the card and the API behind
    it are two readers of two answers.
    """
    from plan_status import render_status

    rendered = render_status(_a_snapshot(phase="verifying"), "state")

    assert rendered["current_phase"] == "verifying"
    assert rendered["current_phase_label"], (
        "a phase without a label leaves the card with nothing to show"
    )


def test_a_view_does_not_carry_another_views_facts():
    """The facts beyond the envelope belong to the surface they name.

    The plan's rendering carries the task counts; the execution and
    verification surfaces carry their own business, not the plan card's.
    """
    from plan_status import render_status

    plan_view = render_status(_a_snapshot(), "plan")
    assert plan_view["tasks"], "the plan rendering carries the task counts"

    for view in ("execution", "verification", "state"):
        rendered = render_status(_a_snapshot(), view)
        assert "tasks" not in rendered, (
            f"the {view} rendering carries the plan card's task counts"
        )


def test_an_unknown_view_is_refused():
    """A view nobody declared is a mistake, and it is loud.

    Silently rendering the default view for a misspelled name would put
    two outlets on one surface by accident -- the kind of drift this
    whole change is about.
    """
    from plan_status import render_status

    with pytest.raises(ValueError):
        render_status(_a_snapshot(), "the-card")


def test_the_degraded_snapshot_still_renders():
    """A plan that could not be read still answers, with an empty identity.

    "I cannot say" is an answer.  What it must not be is a crash on the
    way out, and what it must be is an answer that says it knows
    nothing -- version zero, no phase.
    """
    from plan_status import degraded_status, render_status

    rendered = render_status(degraded_status("p1"), "plan")

    assert rendered["plan_id"] == "p1"
    assert rendered["version"] == 0
    assert rendered["phase"] == ""
    assert rendered["generated_at"]
