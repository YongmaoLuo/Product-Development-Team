"""The routing repository writes through the state authority.

``RoutingRepository`` is the layer the API and the scheduler talk to
when they want to move a plan: ``insert`` creates the row,
``write_plan_state`` writes the plan-state columns, ``try_mark_phase``
is the compare-and-swap.  All three used to write ``plan_routing``
themselves.

They do not any more.  The routing row's phase, version and phase
history are the authority's columns, so the repository reads the row,
hands the authority the phase and version it read, and lets the
authority do the write — in one transaction, with the audit row beside
it.

What that buys, and what is pinned here:

* **the version moves with the write** — a reader that snapshots the
  version sees the change, instead of a row whose phase changed under
  a version that did not;
* **the phase history is written with the phase** — the ledger and the
  move land together, so a plan can never be "executing" without the
  history that says how it got there;
* **the refusals keep their old meaning** — a predicate that no longer
  holds is still a "predicate mismatch", a row that moved under the
  read is still a "version mismatch", and both are still a
  :class:`ConflictError` the API turns into a 409;
* **a caller that names the version it read gets an answer** — the
  version shape of the CAS (``try_mark_phase(plan_id, new_phase,
  expected_version=N)``) turns "your snapshot has fallen behind" into
  ``False`` instead of an exception, because a caller that lost the
  race has to be able to carry on.

The plan-state layer sits above the repository and writes through the
same door, so its phase change is audited the same way — that is what
``test_plan_state_save_uses_apply`` pins.

The tests run against a real SQLite file (the harness's per-test data
root), because what is under test is the behaviour of a row and a
transaction, not of a mock.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

import state_authority
from state_authority import ApplyResult, ReasonCode, Transition
from state_machine.repositories.routing_repository import (
    ConflictError,
    PlanNotFoundError,
    RoutingRepository,
)


def _routing_row(state_db: Path, plan_id: str) -> dict[str, Any]:
    """The ``plan_routing`` row of ``plan_id`` as a plain dict."""
    conn = sqlite3.connect(str(state_db))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM plan_routing WHERE plan_id = ?", (plan_id,)
        ).fetchone()
        return dict(row) if row is not None else {}
    finally:
        conn.close()


def _audit_rows(state_db: Path, plan_id: str) -> list[dict[str, Any]]:
    """Every ``state_audit`` row of ``plan_id``, oldest first."""
    conn = sqlite3.connect(str(state_db))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT * FROM state_audit WHERE plan_id = ? ORDER BY rowid",
            (plan_id,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def _reasons(audit_rows: list[dict[str, Any]]) -> list[str]:
    """The ``reason`` each audit row carries."""
    return [json.loads(row["detail"]).get("reason") for row in audit_rows]


@pytest.fixture
def routing_repo(isolated_data_root):
    """A repository on the test's own database."""
    conn = isolated_data_root.connect()
    try:
        yield RoutingRepository(conn)
    finally:
        conn.close()


@pytest.fixture
def spy_apply(monkeypatch):
    """Record every call to the authority, and let it do the write."""
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    real_apply = state_authority.apply

    def _spy(*args: Any, **kwargs: Any) -> ApplyResult:
        calls.append((args, kwargs))
        return real_apply(*args, **kwargs)

    monkeypatch.setattr(state_authority, "apply", _spy)
    return calls


# ---------------------------------------------------------------------------
# insert
# ---------------------------------------------------------------------------


def test_insert_creates_the_row_through_the_authority(
    isolated_data_root, routing_repo, spy_apply
) -> None:
    """A plan's birth is a write like any other: version 0, audited."""
    plan_id = "inserted-through-the-authority"

    routing_repo.insert(plan_id, "interview")

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "interview"
    assert row["version"] == 0

    audit = _audit_rows(isolated_data_root.state_db, plan_id)
    assert len(audit) == 1
    assert audit[0]["actor_role"] == "routing_repository"
    assert audit[0]["outcome"] == "applied"
    assert _reasons(audit) == ["routing_repository.insert"]


def test_insert_of_a_plan_that_already_has_a_row_is_a_conflict(
    isolated_data_root, routing_repo, make_plan
) -> None:
    """Bootstrapping over an existing row would reset its version."""
    plan_id = make_plan(phase="interview", version=4)

    with pytest.raises(ConflictError):
        routing_repo.insert(plan_id, "interview")

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["version"] == 4
    assert row["current_phase"] == "interview"


# ---------------------------------------------------------------------------
# write_plan_state
# ---------------------------------------------------------------------------


def test_write_plan_state_writes_the_metadata_and_moves_the_version(
    isolated_data_root, routing_repo, make_plan, spy_apply
) -> None:
    """The plan-state columns are written, the phase is left alone."""
    plan_id = make_plan(phase="executing", version=3)

    routing_repo.write_plan_state(
        plan_id,
        phase=None,
        completed_phases=[],
        review_rounds={"round": 2},
        flags={"arch": True},
        last_updated="2026-11-13T09:00:00Z",
    )

    assert spy_apply, "the write did not go through the authority"

    row = _routing_row(isolated_data_root.state_db, plan_id)
    # A metadata write does not move the phase...
    assert row["current_phase"] == "executing"
    # ...but it does move the version: the row changed.
    assert row["version"] == 4
    assert json.loads(row["review_rounds"]) == {"round": 2}
    assert json.loads(row["flags"]) == {"arch": True}
    # The mirror column is **not** one of the columns this write owns.
    # The write path converged: `write_plan_state` takes no `verification`
    # argument any more (arch decision point 3), and the column holds the
    # frozen baseline, whose only writer is
    # `RoutingRepository.write_verification_baseline`.  So the metadata
    # write leaves it exactly as it found it.
    assert row["verification"] is None
    assert row["last_updated"] == "2026-11-13T09:00:00Z"

    audit = _audit_rows(isolated_data_root.state_db, plan_id)
    assert _reasons(audit) == ["routing_repository.write_plan_state"]


def test_write_plan_state_moves_the_phase_when_the_caller_asks(
    isolated_data_root, routing_repo, make_plan
) -> None:
    """The phase moves with the metadata, in the same write."""
    plan_id = make_plan(phase="executing", version=3)

    routing_repo.write_plan_state(
        plan_id,
        phase="verification",
        completed_phases=[],
        review_rounds={},
        flags={},
        last_updated=None,
    )

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "verification"
    assert row["version"] == 4


def test_write_plan_state_merges_the_phase_history(
    isolated_data_root, routing_repo, make_plan
) -> None:
    """A history is append-only: the merge keeps what is already there."""
    plan_id = make_plan(phase="executing", version=3)

    routing_repo.write_plan_state(
        plan_id,
        phase=None,
        completed_phases=["interview"],
        review_rounds={},
        flags={},
        last_updated=None,
    )
    routing_repo.write_plan_state(
        plan_id,
        phase=None,
        completed_phases=["execution"],
        review_rounds={},
        flags={},
        last_updated=None,
    )

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert json.loads(row["completed_phases"]) == ["interview", "execution"]


def test_write_plan_state_can_replace_the_phase_history(
    isolated_data_root, routing_repo, make_plan
) -> None:
    """A rewind replaces the history — that is what a rewind is for."""
    plan_id = make_plan(phase="executing", version=3)

    routing_repo.write_plan_state(
        plan_id,
        phase=None,
        completed_phases=["interview"],
        review_rounds={},
        flags={},
        last_updated=None,
    )
    routing_repo.write_plan_state(
        plan_id,
        phase=None,
        completed_phases=["execution"],
        review_rounds={},
        flags={},
        last_updated=None,
        completed_phases_mode="replace",
    )

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert json.loads(row["completed_phases"]) == ["execution"]


def test_write_plan_state_creates_a_row_that_is_not_there(
    isolated_data_root, routing_repo
) -> None:
    """A plan bootstrapped by a path that skipped ``insert`` still gets a row."""
    plan_id = "bootstrapped-by-the-plan-state-layer"

    routing_repo.write_plan_state(
        plan_id,
        phase="interview",
        completed_phases=[],
        review_rounds={},
        flags={},
        last_updated=None,
    )

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "interview"
    assert row["version"] == 0


# ---------------------------------------------------------------------------
# try_mark_phase
# ---------------------------------------------------------------------------


def test_try_mark_phase_moves_the_phase_through_the_authority(
    isolated_data_root, routing_repo, make_plan, spy_apply
) -> None:
    """The CAS writes the phase, the version and the history together."""
    plan_id = make_plan(phase="queued", version=1)

    assert routing_repo.try_mark_phase(
        plan_id, ("queued",), "executing", substage="dispatch"
    ) is True

    assert spy_apply, "the CAS did not go through the authority"

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "executing"
    assert row["substage"] == "dispatch"
    assert row["version"] == 2
    # The phase we left is completed — the history moves with the phase.
    assert json.loads(row["completed_phases"]) == ["queued"]

    audit = _audit_rows(isolated_data_root.state_db, plan_id)
    assert _reasons(audit) == ["routing_repository.try_mark_phase"]


def test_try_mark_phase_refuses_a_phase_it_did_not_expect(
    isolated_data_root, routing_repo, make_plan
) -> None:
    """A predicate that no longer holds is a conflict, and writes nothing."""
    plan_id = make_plan(phase="executing", version=3)

    with pytest.raises(ConflictError) as excinfo:
        routing_repo.try_mark_phase(plan_id, ("queued",), "executing")

    assert "predicate mismatch" in excinfo.value.reason

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "executing"
    assert row["version"] == 3


def test_try_mark_phase_of_a_plan_that_is_not_there(
    routing_repo,
) -> None:
    """A plan that does not exist is not a conflict — it is a typo."""
    with pytest.raises(PlanNotFoundError):
        routing_repo.try_mark_phase("no-such-plan", ("queued",), "executing")


def test_try_mark_phase_retries_when_the_row_moved_under_it(
    monkeypatch, isolated_data_root, routing_repo, make_plan
) -> None:
    """A metadata write between the read and the write is not a lost update.

    The CAS reads the row, then writes against the reading it made.  A
    writer that commits in between moves the version without moving the
    phase — the predicate still holds, so the CAS reads the row again
    and writes against what is there now.
    """
    plan_id = make_plan(phase="queued", version=1)
    real_apply = state_authority.apply
    attempts = {"n": 0}

    def _racing_apply(*args: Any, **kwargs: Any) -> ApplyResult:
        attempts["n"] += 1
        if attempts["n"] == 1:
            # Somebody else writes the row between our read and our write.
            real_apply(
                args[0],
                args[1],
                Transition(
                    table_writes={"plan_routing": {"substage": "other-writer"}},
                    reason="other_writer",
                ),
                args[3],
                db_path=kwargs.get("db_path"),
            )
            return ApplyResult(
                ok=False,
                code=ReasonCode.VERSION_CONFLICT,
                version=2,
                phase="queued",
            )
        return real_apply(*args, **kwargs)

    monkeypatch.setattr(state_authority, "apply", _racing_apply)

    assert routing_repo.try_mark_phase(plan_id, ("queued",), "executing") is True

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "executing"
    # 1 -> 2 (the other writer) -> 3 (our CAS).
    assert row["version"] == 3


def test_a_cas_that_never_wins_is_a_version_conflict(
    monkeypatch, isolated_data_root, routing_repo, make_plan
) -> None:
    """A row that keeps moving ends in the old "version mismatch" conflict."""
    plan_id = make_plan(phase="queued", version=1)

    monkeypatch.setattr(
        state_authority,
        "apply",
        lambda *args, **kwargs: ApplyResult(
            ok=False,
            code=ReasonCode.VERSION_CONFLICT,
            version=99,
            phase="queued",
        ),
    )

    with pytest.raises(ConflictError) as excinfo:
        routing_repo.try_mark_phase(plan_id, ("queued",), "executing")

    assert "version mismatch" in excinfo.value.reason

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "queued"
    assert row["version"] == 1


# ---------------------------------------------------------------------------
# The phases a CAS may write
# ---------------------------------------------------------------------------


def test_the_cas_stages_the_phase_it_is_told(
    isolated_data_root, routing_repo, make_plan
) -> None:
    """A mirror write is not the workflow making a step.

    The routing CAS stages the phase its caller named.  That includes a
    value the current vocabulary does not carry any more — a historical
    phase an older writer left behind — and the row keeps it
    **verbatim**: the residual is the whole point of staging it.  The
    workflow's own rules (the frozen edge tables, the phase
    vocabulary) are the *workflow's* rules; the CAS is the row being
    told what somebody else decided.
    """
    plan_id = make_plan(phase="verification_running", version=1)

    assert routing_repo.try_mark_phase(
        plan_id, ("verification_running",), "verification_rerunning"
    ) is True

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "verification_rerunning"
    assert row["version"] == 2


def test_the_cas_refuses_to_stage_nothing(
    isolated_data_root, routing_repo, make_plan
) -> None:
    """An empty target is not a phase — and it is refused.

    The CAS refuses it with the conflict the callers already handle,
    and the row is left exactly as it was.
    """
    plan_id = make_plan(phase="verification_running", version=1)

    with pytest.raises(ConflictError):
        routing_repo.try_mark_phase(
            plan_id, ("verification_running",), ""
        )

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "verification_running"
    assert row["version"] == 1


# ---------------------------------------------------------------------------
# The write goes through the authority
# ---------------------------------------------------------------------------


def test_try_mark_phase_goes_through_apply(
    monkeypatch, isolated_data_root, routing_repo, make_plan
) -> None:
    """The CAS asks the authority to do the write — once, and with what it read.

    A CAS that went around the authority would have to re-implement the
    version check, the phase history and the audit trail.  This pins
    that it does not: the authority is called exactly once, and it is
    handed the phase and the version the repository read.
    """
    plan_id = make_plan(phase="queued", version=1)
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    real_apply = state_authority.apply

    def _spy(*args: Any, **kwargs: Any) -> ApplyResult:
        calls.append((args, kwargs))
        return real_apply(*args, **kwargs)

    monkeypatch.setattr(state_authority, "apply", _spy)

    assert routing_repo.try_mark_phase(plan_id, ("queued",), "executing") is True

    # Once: a CAS that has to ask twice is a CAS that guessed.
    assert len(calls) == 1
    args, _kwargs = calls[0]
    assert args[0] == plan_id
    expectation = args[1]
    assert expectation.phase == "queued"
    assert expectation.version == 1
    transition = args[2]
    assert transition.target_phase == "executing"
    assert transition.reason == "routing_repository.try_mark_phase"
    # The routing row mirrors a decision somebody else made — the
    # workflow's edge tables are not consulted here.
    assert transition.enforce_transition is False
    assert args[3].role == "routing_repository"

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "executing"
    assert row["version"] == 2

    # The trail says the authority did it.
    audit = _audit_rows(isolated_data_root.state_db, plan_id)
    assert _reasons(audit) == ["routing_repository.try_mark_phase"]
    assert audit[0]["outcome"] == "applied"


def test_plan_state_save_uses_apply(
    isolated_data_root, make_plan
) -> None:
    """The plan-state layer's phase change is the authority's write too.

    ``PlanState`` sits above the repository: it decides which phase a
    plan is in, and the row is written through the same door.  The
    audit row is the proof — a write that did not go through the
    authority would leave no trail.
    """
    from plan_state import PlanState

    plan_id = make_plan(phase="queued", version=1)
    plan_state = PlanState(isolated_data_root.plan_dir(plan_id))

    plan_state.transition_to("executing")

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "executing"
    assert row["version"] == 2

    audit = _audit_rows(isolated_data_root.state_db, plan_id)
    assert _reasons(audit) == ["routing_repository.write_plan_state"]
    assert audit[0]["actor_role"] == "routing_repository"
    assert audit[0]["outcome"] == "applied"


# ---------------------------------------------------------------------------
# The version CAS
# ---------------------------------------------------------------------------


def test_version_conflict_returns_false(
    isolated_data_root, routing_repo, make_plan
) -> None:
    """A snapshot that has fallen behind is an answer, not an error.

    The caller named the version it read; the row has moved on since.
    The answer is "no" — ``False`` — and the row is left exactly as it
    was: no phase, no version, no column.
    """
    plan_id = make_plan(phase="queued", version=3)

    assert routing_repo.try_mark_phase(
        plan_id, "executing", expected_version=2
    ) is False

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "queued"
    assert row["version"] == 3
    assert row["substage"] is None

    # Nothing was applied.  The refusal is audited — a disagreement
    # between two writers is worth seeing — but it is not a write to
    # the plan's row.
    audit = _audit_rows(isolated_data_root.state_db, plan_id)
    assert [entry["outcome"] for entry in audit] == ["rejected"]
    assert audit[0]["reason_code"] == ReasonCode.VERSION_CONFLICT.value


def test_the_version_cas_moves_the_phase_at_the_version_it_names(
    isolated_data_root, routing_repo, make_plan
) -> None:
    """The version the caller named is the one the move happens at."""
    plan_id = make_plan(phase="queued", version=3)

    assert routing_repo.try_mark_phase(
        plan_id, "executing", expected_version=3
    ) is True

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "executing"
    assert row["version"] == 4

    audit = _audit_rows(isolated_data_root.state_db, plan_id)
    assert _reasons(audit) == ["routing_repository.try_mark_phase"]
    assert audit[0]["outcome"] == "applied"


def test_a_cas_the_authority_refuses_writes_nothing(
    isolated_data_root, routing_repo, make_plan
) -> None:
    """A move the authority refuses leaves the row exactly as it was.

    The refusal is the authority's answer — ``STATE_NOT_ALLOWED`` — and
    the plan's row is untouched: not the phase, not the version, not
    the substage.
    """
    plan_id = make_plan(phase="queued", version=1)

    with pytest.raises(ConflictError):
        routing_repo.try_mark_phase(plan_id, ("queued",), "")

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "queued"
    assert row["version"] == 1
    assert row["substage"] is None

    audit = _audit_rows(isolated_data_root.state_db, plan_id)
    assert [entry["outcome"] for entry in audit] == ["rejected"]
    assert audit[0]["reason_code"] == ReasonCode.STATE_NOT_ALLOWED.value
