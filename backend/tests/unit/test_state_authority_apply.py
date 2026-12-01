"""Unit tests for ``state_authority.apply`` — the single write path.

``apply`` is the one door every state change goes through.  The six
properties pinned here are the ones that make the door worth having:

* **The expectation is checked, field by field.**  ``Expectation`` is
  nullable per field, so a caller can check the phase without checking
  the version.  A mismatch is *reported* — ``STATE_NOT_ALLOWED`` for a
  phase that is not the one the caller saw, ``VERSION_CONFLICT`` for a
  snapshot that has fallen behind, ``STALE_EPOCH`` for a writer whose
  generation is no longer the current one — and nothing is written.
* **An illegal edge never reaches the database.**  The transition tables
  are the frozen vocabulary of legal moves; ``apply`` consults them and
  refuses the rest with ``STATE_NOT_ALLOWED``.
* **The waiting phase has one spelling.**  ``queued`` is the only
  spelling the write path produces; ``ready`` is its historical alias
  and is normalized on the way in — for the workflow write and for the
  mirror write alike.
* **A bare phase change is a programmer error, not a conflict.**  An
  ``Expectation`` that checks nothing, attached to a phase change, is
  refused with ``ValueError`` — the phase is the one column every
  writer fights over, and "no precondition at all" is how two writers
  end up disagreeing.
* **A successful write leaves a trail.**  The state change and the
  ``state_audit`` row describing it land in the same transaction, so
  "the phase moved" and "the move was recorded" cannot disagree.
* **A repeated fact is idempotent.**  Replaying a fact whose sequence
  number has already been applied changes nothing: no second write, no
  second audit row, no version bump.

The tests run against a REAL SQLite file (the harness's per-test data
root), because the semantics under test are the semantics of a
transaction and of a row — not of a mock.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from state_authority import (
    Actor,
    ApplyResult,
    Expectation,
    ReasonCode,
    Transition,
    apply,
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


def _verification_row(state_db: Path, plan_id: str) -> dict[str, Any]:
    """The ``plan_verification`` row of ``plan_id`` as a plain dict."""
    conn = sqlite3.connect(str(state_db))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM plan_verification WHERE plan_id = ?", (plan_id,)
        ).fetchone()
        return dict(row) if row is not None else {}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# The expectation is checked, field by field
# ---------------------------------------------------------------------------


def test_phase_mismatch_returns_state_not_allowed(
    isolated_data_root, make_plan
) -> None:
    """A caller that saw a different phase is told so, and writes nothing."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)

    result = apply(
        plan_id,
        Expectation(phase="queued", version=3, epoch=1),
        Transition(target_phase="verification", reason="start_verification"),
        Actor(role="route"),
    )

    assert result.ok is False
    assert result.code == ReasonCode.STATE_NOT_ALLOWED
    # The refusal reports the state that is actually there.
    assert result.phase == "executing"
    assert result.version == 3

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "executing"
    assert row["version"] == 3


def test_version_conflict_is_reported(
    isolated_data_root, make_plan
) -> None:
    """A snapshot that has fallen behind is a conflict, not a phase error."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)

    result = apply(
        plan_id,
        Expectation(phase="executing", version=2, epoch=1),
        Transition(target_phase="verification", reason="start_verification"),
        Actor(role="route"),
    )

    assert result.ok is False
    assert result.code == ReasonCode.VERSION_CONFLICT
    assert result.version == 3
    assert result.phase == "executing"

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "executing"
    assert row["version"] == 3


def test_stale_epoch_is_reported(isolated_data_root, make_plan) -> None:
    """A writer from a superseded generation is told it may not write."""
    plan_id = make_plan(phase="executing", version=3, epoch=2)

    result = apply(
        plan_id,
        Expectation(phase="executing", version=3, epoch=1),
        Transition(target_phase="verification", reason="late_fact"),
        Actor(role="route"),
    )

    assert result.ok is False
    assert result.code == ReasonCode.STALE_EPOCH

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "executing"
    assert row["version"] == 3


def test_missing_plan_is_rejected(isolated_data_root) -> None:
    """A plan that is not there cannot be advanced."""
    result = apply(
        "no-such-plan",
        Expectation(phase="executing"),
        Transition(reason="orphan_retry"),
        Actor(role="route"),
    )

    assert result.ok is False
    assert result.code == ReasonCode.STATE_NOT_ALLOWED


# ---------------------------------------------------------------------------
# The transition itself
# ---------------------------------------------------------------------------


def test_illegal_transition_edge_is_rejected(
    isolated_data_root, make_plan
) -> None:
    """A move the frozen tables do not contain never reaches the database."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)

    # A target that is not a phase at all.
    not_a_phase = apply(
        plan_id,
        Expectation(phase="executing", version=3, epoch=1),
        Transition(target_phase="not_a_phase", reason="typo"),
        Actor(role="route"),
    )
    assert not_a_phase.ok is False
    assert not_a_phase.code == ReasonCode.STATE_NOT_ALLOWED

    # A real phase that is not reachable from the current one.
    backwards = apply(
        plan_id,
        Expectation(phase="executing", version=3, epoch=1),
        Transition(target_phase="interview", reason="rewind"),
        Actor(role="route"),
    )
    assert backwards.ok is False
    assert backwards.code == ReasonCode.STATE_NOT_ALLOWED

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "executing"
    assert row["version"] == 3


def test_bare_phase_change_raises(isolated_data_root, make_plan) -> None:
    """A phase change with no expectation at all is a programmer error."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)

    with pytest.raises(ValueError):
        apply(
            plan_id,
            Expectation(),
            Transition(target_phase="verification", reason="bare"),
            Actor(role="route"),
        )

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "executing"
    assert row["version"] == 3


def test_unknown_table_name_raises(isolated_data_root, make_plan) -> None:
    """A table the authority does not know is refused before any write."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)

    with pytest.raises(ValueError):
        apply(
            plan_id,
            Expectation(phase="executing", version=3, epoch=1),
            Transition(
                target_phase="verification",
                table_writes={"plan_bogus": {"some_column": 1}},
                reason="typo",
            ),
            Actor(role="route"),
        )

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "executing"
    assert row["version"] == 3


def test_authority_owned_column_cannot_be_written(
    isolated_data_root, make_plan
) -> None:
    """A caller may not fight the authority for the phase or the version."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)

    with pytest.raises(ValueError):
        apply(
            plan_id,
            Expectation(phase="executing", version=3, epoch=1),
            Transition(
                target_phase="verification",
                table_writes={"plan_routing": {"current_phase": "completed"}},
                reason="reach for the phase directly",
            ),
            Actor(role="route"),
        )

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "executing"
    assert row["version"] == 3


def test_the_frozen_tables_refuse_the_documented_example_edge(
    isolated_data_root, make_plan
) -> None:
    """``executing -> verification_running`` is not an edge the tables have.

    The production move is ``executing -> verification`` and then
    ``verification -> verification_running`` — two edges, not one.
    ``plan_state.transition_to`` refuses the single-step version with
    "Illegal transition", and the authority refuses it the same way: a
    write path that is more permissive than the code it replaces is a
    write path that lets a plan enter verification without the round
    that verification starts from.
    """
    plan_id = make_plan(phase="executing", version=3, epoch=1)

    result = apply(
        plan_id,
        Expectation(phase="executing", version=3, epoch=1),
        Transition(
            target_phase="verification_running",
            table_writes={"plan_verification": {"verification_status": "running"}},
            event=None,
            reason="start_verification",
        ),
        Actor(role="route"),
    )

    assert result.ok is False
    assert result.code == ReasonCode.STATE_NOT_ALLOWED

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "executing"
    assert row["version"] == 3


def test_refusal_is_audited(isolated_data_root, make_plan) -> None:
    """A refusal leaves a trail too — that is the whole point of the trail.

    The plan's own row is untouched by a refusal, but the attempt is
    recorded: a disagreement between two writers is only visible if
    both attempts are named.
    """
    plan_id = make_plan(phase="executing", version=3, epoch=1)

    apply(
        plan_id,
        Expectation(phase="queued", version=3, epoch=1),
        Transition(target_phase="verification", reason="start_verification"),
        Actor(role="route"),
    )

    audit = _audit_rows(isolated_data_root.state_db, plan_id)
    assert len(audit) == 1
    assert audit[0]["outcome"] == "rejected"
    assert audit[0]["reason_code"] == ReasonCode.STATE_NOT_ALLOWED.value
    assert audit[0]["actor_role"] == "route"


# ---------------------------------------------------------------------------
# The vocabulary: one spelling for the waiting phase
# ---------------------------------------------------------------------------


def test_a_mirror_write_normalizes_the_legacy_waiting_phase(
    isolated_data_root, make_plan
) -> None:
    """A mirror write that names ``ready`` lands on ``queued``.

    The routing row is a *mirror* of a decision somebody else took, so
    the frozen edge tables are not consulted for it.  The vocabulary
    is consulted either way: the write path does not produce ``ready``
    — a plan that waits for a decision is spelled ``queued`` — and a
    row that carried ``ready`` would sit in a phase the execution start
    does not recognize (see
    ``backend/tests/unit/test_execution_start_phases.py``).
    """
    plan_id = make_plan(phase="tasks_generation", version=3, epoch=1)

    result = apply(
        plan_id,
        Expectation(phase="tasks_generation", version=3, epoch=1),
        Transition(
            target_phase="ready",
            enforce_transition=False,
            reason="mirror_a_decision_taken_elsewhere",
        ),
        Actor(role="routing_repository"),
    )

    assert result.ok is True
    assert result.code is None
    assert result.phase == "queued"

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "queued"


def test_a_workflow_write_normalizes_the_legacy_waiting_phase(
    isolated_data_root, make_plan
) -> None:
    """A workflow write that names ``ready`` lands on ``queued`` too.

    The two kinds of write answer the vocabulary question the same
    way, so the row cannot come to depend on which door the write came
    through.
    """
    plan_id = make_plan(phase="tasks_generation", version=3, epoch=1)

    result = apply(
        plan_id,
        Expectation(phase="tasks_generation", version=3, epoch=1),
        Transition(target_phase="ready", reason="await_the_decision"),
        Actor(role="route"),
    )

    assert result.ok is True
    assert result.code is None
    assert result.phase == "queued"

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "queued"


def test_a_target_that_is_not_a_phase_is_refused(
    isolated_data_root, make_plan
) -> None:
    """Neither kind of write may write nothing.

    An empty target and a target that is not a string are both refused
    with ``STATE_NOT_ALLOWED``, and the row is left exactly as it was:
    a mirror write may record a decision somebody else took, but it
    may not record the absence of one.
    """
    plan_id = make_plan(phase="tasks_generation", version=3, epoch=1)

    empty = apply(
        plan_id,
        Expectation(phase="tasks_generation", version=3, epoch=1),
        Transition(
            target_phase="",
            enforce_transition=False,
            reason="no_phase_named",
        ),
        Actor(role="routing_repository"),
    )
    assert empty.ok is False
    assert empty.code == ReasonCode.STATE_NOT_ALLOWED

    not_a_string = apply(
        plan_id,
        Expectation(phase="tasks_generation", version=3, epoch=1),
        Transition(target_phase=123, reason="not_a_phase_at_all"),
        Actor(role="route"),
    )
    assert not_a_string.ok is False
    assert not_a_string.code == ReasonCode.STATE_NOT_ALLOWED

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "tasks_generation"
    assert row["version"] == 3


# ---------------------------------------------------------------------------
# A successful write
# ---------------------------------------------------------------------------


def test_audit_row_written_on_success(
    isolated_data_root, make_plan
) -> None:
    """The state change and the audit row describing it land together."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)

    result = apply(
        plan_id,
        Expectation(phase="executing", version=3, epoch=1),
        Transition(
            target_phase="verification",
            table_writes={"plan_verification": {"verification_status": "pending"}},
            event=None,
            reason="start_verification",
        ),
        Actor(role="route"),
    )

    assert result.ok is True
    assert result.code is None
    assert result.version == 4
    assert result.phase == "verification"

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "verification"
    assert row["version"] == 4

    audit = _audit_rows(isolated_data_root.state_db, plan_id)
    assert len(audit) == 1
    assert audit[0]["outcome"] == "applied"
    assert audit[0]["reason_code"] is None
    assert audit[0]["actor_role"] == "route"
    assert audit[0]["epoch"] == 1

    # The declared table write was applied too.
    verification = _verification_row(isolated_data_root.state_db, plan_id)
    assert verification["verification_status"] == "pending"


def test_apply_result_shape_is_the_documented_one(
    isolated_data_root, make_plan
) -> None:
    """The result reads the way the contract documents it."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)

    result = apply(
        plan_id,
        Expectation(phase="executing", version=3, epoch=1),
        Transition(target_phase="verification", reason="start_verification"),
        Actor(role="route"),
    )

    assert repr(result) == (
        "ApplyResult(ok=True, code=None, version=4, phase='verification')"
    )


def test_rejected_apply_leaves_the_row_untouched(
    isolated_data_root, make_plan
) -> None:
    """A refusal writes nothing to the plan's own row."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)
    before = _routing_row(isolated_data_root.state_db, plan_id)

    apply(
        plan_id,
        Expectation(phase="executing", version=2, epoch=1),
        Transition(target_phase="verification", reason="stale"),
        Actor(role="route"),
    )

    after = _routing_row(isolated_data_root.state_db, plan_id)
    assert after["current_phase"] == before["current_phase"]
    assert after["version"] == before["version"]
    assert after["updated_at"] == before["updated_at"]


# ---------------------------------------------------------------------------
# Facts: a replayed sequence number is a no-op
# ---------------------------------------------------------------------------


def test_lock_timeout_is_reported(isolated_data_root, make_plan) -> None:
    """A write that cannot get the lock is refused, not crashed on.

    The holder keeps the write lock for the whole call, so this is not
    a race: the second writer waits out the connection's busy timeout
    (5 s) and is then told ``PLAN_LOCK_TIMEOUT`` — one of the five
    codes in the closed enum — instead of a raw SQLite error escaping
    the authority's contract.
    """
    plan_id = make_plan(phase="executing", version=3, epoch=1)

    holder = sqlite3.connect(str(isolated_data_root.state_db), isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    holder.execute(
        "UPDATE plan_routing SET substage = 'held' WHERE plan_id = ?", (plan_id,)
    )
    try:
        result = apply(
            plan_id,
            Expectation(phase="executing", version=3, epoch=1),
            Transition(target_phase="verification", reason="blocked"),
            Actor(role="route"),
        )
    finally:
        holder.execute("ROLLBACK")
        holder.close()

    assert result.ok is False
    assert result.code == ReasonCode.PLAN_LOCK_TIMEOUT


def test_duplicate_seq_is_idempotent(isolated_data_root, make_plan) -> None:
    """Replaying an already-applied fact changes nothing at all."""
    plan_id = make_plan(phase="executing", version=3, epoch=1)

    first = apply(
        plan_id,
        Expectation(phase="executing", epoch=1, seq=7),
        Transition(reason="task_finished"),
        Actor(role="execution"),
    )
    assert first.ok is True
    assert first.version == 4

    second = apply(
        plan_id,
        Expectation(phase="executing", epoch=1, seq=7),
        Transition(reason="task_finished"),
        Actor(role="execution"),
    )
    assert second.ok is True
    assert second.version == 4
    assert second.phase == "executing"

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["version"] == 4
    assert row["last_applied_seq"] == 7

    # The replay did not add a second audit row.
    assert len(_audit_rows(isolated_data_root.state_db, plan_id)) == 1
