"""The release ledger is an AUDIT trail — it never moves a start.

2026-11-01 (verification convergence, §2 / §3): a round that was
BLOCKED before it dispatched any verification point — the base-drift
preflight, the service preflight — does not consume a round number.
``VerificationRepository.release_round`` (task 6) hands the number back:
the counter is rewound by exactly one, and the release is recorded in
``executor_state["released_rounds"]`` as ``{round, reason, released_at}``.

2026-12-20 (round-semantics fix, defect 1): the ORDER of the readings
is part of the contract, and this file is migrated to it.  The ledger
used to be read FIRST, and it moved the start past the round that was
still in flight — a plan parked on an unfinished round was stepped over,
and the verdicts that round was holding were judged under a round that
never ran.

The contract now:

  * an interrupted / parked row (``running`` / ``loop_stopped`` /
    ``waiting_for_quota`` with a round > 0) is resumed IN PLACE —
    ``(current_round, True)``.  The ledger never overrides it: a plan
    must not skip the round whose FAILED / DEFERRED verdicts are still
    waiting to be judged;
  * a checkpoint that names a handed-back round claims no round — it
    does not reopen that number, and it does not move the start either;
  * a checkpoint that names a round which was NOT handed back is a
    genuine interruption and resumes that round;
  * for a row that is NOT interrupted, the round this start WRITES is
    derived from the authoritative counter ALONE: ``current_round + 1``.
    The ledger takes NO part in choosing it — it is an audit trail
    ("this number was handed back"), and it is read for exactly one
    question: does a checkpoint name a handed-back round?

MIGRATION NOTE 2026-12-21 (repair-06, PRD decision point 0 /
VP-010 (3)/(4)): the ledger used to VOTE — it named the round above
the counter, and that number was the round that ran.  That made the
audit trail a SECOND source of rounds: one counter wrote different
rounds depending on the ledger.  The ledger keeps its audit meaning
(it is never deleted, cleared or rewritten) and it keeps its one
question (was a checkpoint's round handed back?), but the number that
gets written is derived from the counter alone.  A release rewinds the
counter by exactly one, so the counter's next round IS the handed-back
number — that is why most of the expectations below are unchanged.

MIGRATION NOTE: the four cases that encoded the superseded contract
(the ledger read first, so a handed-back number moved an interrupted
row) keep their functions — their EXPECTATIONS follow the new contract.
``test_interrupted_row_with_pending_release_resumes_current_round`` and
``test_non_interrupted_row_with_pending_release_runs_fresh`` pin the
two halves of the order explicitly.
"""

from __future__ import annotations

import json

import pytest

# ``server`` seeds ``sys.modules['server']`` and pulls the routers in at
# its own import time; reaching ``routes.verification`` first trips a
# circular import. Same ordering the application itself uses.
import server  # noqa: F401  (imported for its side effect, not used)
from routes.verification import (
    _preserved_release_ledger_blob,
    _resolve_start_round,
)


def _row(round_n: int, status: str, released: list) -> dict:
    """A ``plan_verification`` row as the repository hands it back."""
    return {
        "round": round_n,
        "verification_status": status,
        "executor_state": {"released_rounds": released},
    }


# ---------------------------------------------------------------------------
# A handed-back number does not move an interrupted row
# ---------------------------------------------------------------------------


def test_released_round_starts_fresh():
    """MIGRATED 2026-12-20 — an interrupted row is resumed, not moved.

    The name is the superseded contract's ("a handed-back round starts
    fresh") and is kept so the migration stays traceable.

    The release rewound the counter from 3 to 2 and left the status at
    ``loop_stopped``: the row still says its round never finished, so
    it is resumed IN PLACE at its own number.  The ledger does not get
    to move the start past it — round 2 still holds verdicts that have
    not been judged yet.

    The handed-back number is not lost either: it stays pending in the
    ledger, and it runs fresh once the row is no longer interrupted
    (see ``test_non_interrupted_row_with_pending_release_runs_fresh``).
    """
    row = {
        "round": 2,
        "verification_status": "loop_stopped",
        "executor_state": {
            "released_rounds": [{"round": 3, "reason": "base_drift_conflicts"}],
        },
    }

    assert _resolve_start_round(row, None) == (2, True)


def test_released_round_starts_fresh_after_a_running_row():
    """MIGRATED 2026-12-20 — ``running`` reads the same way.

    ``running`` says the same thing as ``loop_stopped`` — this round
    was cut short — and it says it about the round the row is on, so
    the ledger cannot move the start off it.
    """
    row = {
        "round": 2,
        "verification_status": "running",
        "executor_state": {
            "released_rounds": [{"round": 3, "reason": "service_preflight_failed"}],
        },
    }

    assert _resolve_start_round(row, None) == (2, True)


# ---------------------------------------------------------------------------
# A genuine interruption is still resumed
# ---------------------------------------------------------------------------


def test_genuinely_interrupted_round_still_resumes():
    """An ordinary interruption keeps being resumed in place.

    The release record here is HISTORY: round 1 was handed back, the
    plan moved on and round 2 was then genuinely interrupted. The
    released-round reading must not swallow that — round 2 is
    unfinished work and has to be picked back up at its own number.
    """
    row = {
        "round": 2,
        "verification_status": "loop_stopped",
        "executor_state": {
            "released_rounds": [{"round": 1, "reason": "service_preflight_failed"}],
        },
    }

    assert _resolve_start_round(row, None) == (2, True)


def test_released_round_re_run_and_interrupted_still_resumes():
    """A handed-back round that was RE-RUN is not history any more.

    Round 3 was handed back, the plan ran round 3 again and that
    second attempt was interrupted. The counter is back at 3, so the
    release sits below it — there is no pending release left, and the
    interrupted round is resumed like any other.
    """
    row = {
        "round": 3,
        "verification_status": "loop_stopped",
        "executor_state": {
            "released_rounds": [{"round": 3, "reason": "base_drift_conflicts"}],
        },
    }

    assert _resolve_start_round(row, None) == (3, True)


# ---------------------------------------------------------------------------
# No release record → the old behaviour, untouched
# ---------------------------------------------------------------------------


def test_no_released_rounds_keeps_behaviour():
    """A row that never released anything behaves exactly as before."""
    assert _resolve_start_round(
        {"round": 2, "verification_status": "loop_stopped"}, None,
    ) == (2, True)
    assert _resolve_start_round(
        {"round": 2, "verification_status": "running"}, None,
    ) == (2, True)
    assert _resolve_start_round(
        {"round": 2, "verification_status": "passed"}, None,
    ) == (3, False)
    assert _resolve_start_round(None, None) == (1, False)


# ---------------------------------------------------------------------------
# The checkpoint and the release record
# ---------------------------------------------------------------------------


def test_checkpoint_naming_a_released_round_is_ignored():
    """MIGRATED 2026-12-20 — the released checkpoint claims no round.

    The stop path wrote a checkpoint for round 3; round 3 was then
    handed back.  The checkpoint still names round 3 — but round 3 was
    given back, so it is not reopened, and it does not move the start
    either: the row says ``loop_stopped``, so round 2 is resumed in
    place.

    The second half pins the "ignored" part on its own: on a row that
    is NOT interrupted, the same checkpoint still buys round 3 no
    resume — what happens there is the counter's next round (3), not a
    resumed round 2.
    """
    row = {
        "round": 2,
        "verification_status": "loop_stopped",
        "executor_state": {
            "released_rounds": [{"round": 3, "reason": "base_drift_conflicts"}],
        },
    }
    checkpoint = {"kind": "verification", "verification_round": 3}

    assert _resolve_start_round(row, checkpoint) == (2, True)

    finished = {
        "round": 2,
        "verification_status": "passed",
        "executor_state": {
            "released_rounds": [{"round": 3, "reason": "base_drift_conflicts"}],
        },
    }

    assert _resolve_start_round(finished, checkpoint) == (3, False)


def test_checkpoint_naming_a_genuine_round_still_resumes():
    """A checkpoint that names a round which was NOT handed back wins.

    The checkpoint says round 2 was interrupted; round 2 is not in the
    release record. That is a real interruption and it is resumed.
    """
    row = {
        "round": 2,
        "verification_status": "loop_stopped",
        "executor_state": {
            "released_rounds": [{"round": 3, "reason": "base_drift_conflicts"}],
        },
    }
    checkpoint = {"kind": "verification", "verification_round": 2}

    assert _resolve_start_round(row, checkpoint) == (2, True)


# ---------------------------------------------------------------------------
# A malformed release record is not a reason to raise
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "executor_state",
    [
        {},
        {"released_rounds": None},
        {"released_rounds": "not-a-list"},
        {"released_rounds": ["not-a-dict"]},
        {"released_rounds": [{"reason": "no round number"}]},
        {"released_rounds": [{"round": "not-a-number"}]},
        {"released_rounds": [{"round": 0}]},
        [],
        "not-an-object",
        None,
    ],
)
def test_malformed_release_record_keeps_behaviour(executor_state):
    """Anything unrecognisable reads as "nothing was handed back".

    The blob is free-form — it can hold a list, a string, entries
    without a round number. None of that may raise into a start: the
    old behaviour stands.
    """
    row = {
        "round": 2,
        "verification_status": "loop_stopped",
        "executor_state": executor_state,
    }

    assert _resolve_start_round(row, None) == (2, True)


def test_release_record_read_from_a_json_string():
    """MIGRATED 2026-12-21 — the blob is read, and the COUNTER decides.

    The blob may still be a JSON string — it is read, not assumed.

    On the interrupted row the ledger does not speak, so the answer is
    the resumed round: ``(2, True)``.  The second half proves the
    string really WAS parsed: the ledger inside the STRING names round
    5 — and the round that runs is still the counter's next round (3).
    The 5 in the string proves the blob was read; it does not decide
    which round runs.
    """
    row = {
        "round": 2,
        "verification_status": "loop_stopped",
        "executor_state": '{"released_rounds": [{"round": 3}]}',
    }

    assert _resolve_start_round(row, None) == (2, True)

    finished = {
        "round": 2,
        "verification_status": "passed",
        "executor_state": '{"released_rounds": [{"round": 5}]}',
    }

    assert _resolve_start_round(finished, None) == (3, False)


# ---------------------------------------------------------------------------
# The order of the readings — the ledger speaks LAST
# ---------------------------------------------------------------------------


def test_interrupted_row_with_pending_release_resumes_current_round():
    """The row's own state wins over a pending release.

    Round 2 is still in flight — the row says ``loop_stopped`` — and
    the ledger names round 3 as handed back.  Reading the ledger first
    would run round 3 and drop round 2's unjudged verdicts; the row is
    the authority on which round is in flight, so the start resumes
    round 2 in place.
    """
    row = _row(2, "loop_stopped", [{"round": 3}])

    assert _resolve_start_round(row, None) == (2, True)


def test_non_interrupted_row_with_pending_release_runs_fresh():
    """No interruption: the counter's next round runs — as a NEW round.

    The row finished (``passed``), so there is nothing to resume.  The
    number that runs is the counter's next round (2 + 1 = 3), which is
    the handed-back number as well — a release rewinds the counter by
    exactly one — but the ledger does not pick it: the ledger only
    records that 3 was handed back.
    """
    row = _row(2, "passed", [{"round": 3}])

    assert _resolve_start_round(row, None) == (3, False)


# ---------------------------------------------------------------------------
# The ledger survives a hard reset — the blob the reset writes back
# ---------------------------------------------------------------------------


def test_release_ledger_blob_is_preserved_verbatim():
    """A reset writes the ledger back exactly as it was.

    2026-12-22 (VP-028): the reset used to NULL the whole
    ``executor_state`` column, and the ledger lives in that column — so
    one operator hard reset erased the audit trail.  The reset now
    writes back a blob that holds the ledger and nothing else: the
    entries keep their round, their reason and their timestamp, and the
    number of entries does not change.
    """
    entries = [
        {
            "round": 3,
            "reason": "base_drift_conflicts",
            "released_at": "2026-12-21T10:11:12",
        },
        {
            "round": 2,
            "reason": "service_preflight_failed",
            "released_at": "2026-12-21T12:13:14",
        },
    ]

    blob = _preserved_release_ledger_blob(
        json.dumps({"released_rounds": entries}),
    )

    assert blob is not None
    assert json.loads(blob) == {"released_rounds": entries}


def test_audit_trail_absent_means_no_blob():
    """A row without a ledger keeps the NULL semantics it has today.

    The blob may hold runtime keys only (``orphaned_vp_ids``, the
    zero-progress counter).  Those are cleared, and with no ledger to
    preserve there is nothing to write back: the column stays empty.
    """
    assert _preserved_release_ledger_blob(None) is None
    assert _preserved_release_ledger_blob(
        json.dumps({"orphaned_vp_ids": ["VP-007"]}),
    ) is None


@pytest.mark.parametrize(
    "raw",
    [
        "not json at all",
        "[]",
        '"a bare string"',
        '{"released_rounds": "not-a-list"}',
        '{"released_rounds": null}',
    ],
)
def test_malformed_release_ledger_blob_is_tolerated(raw):
    """A blob that is not a JSON object reads as "no ledger" — no raise.

    The column is free-form and a previous writer may have left
    anything in it.  Reading it must never raise into the reset's
    path: an unrecognisable blob costs the caller the ledger, not the
    reset.
    """
    assert _preserved_release_ledger_blob(raw) is None
