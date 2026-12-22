"""An interrupted round is resumed BEFORE the release ledger is read.

2026-12-20 (round-semantics fix, defect 1): the release
ledger (``executor_state["released_rounds"]``) used to be read first,
so a row that was still parked on an unfinished round was moved past
it::

    row = {"round": 1, "verification_status": "waiting_for_quota",
           "executor_state": {"released_rounds": [{"round": 2}]}}
    _resolve_start_round(row, None)   # -> (2, False)   the old answer

Round 1 was parked by the quota, so it still holds the FAILED /
DEFERRED verdicts that have not been judged yet.  Starting round 2
instead skips them — they are judged under a round that never ran, or
dropped on the floor.

The ORDER is the contract:

  1. an interrupted / parked row (``running`` / ``loop_stopped`` /
     ``waiting_for_quota`` with a round > 0) is resumed IN PLACE:
     ``(current_round, True)``;
  2. a checkpoint that names a round which was NOT handed back is a
     genuine interruption and resumes that round;
  3. otherwise the round this start WRITES is derived from the
     authoritative counter ALONE: ``current_round + 1``.

The ledger (``executor_state["released_rounds"]``) is an AUDIT trail —
"this number was handed back" — and it takes NO part in choosing the
round that runs.  It is read for exactly ONE question: does a
checkpoint name a round that was handed back (and therefore claims no
round)?  A release rewinds the counter by exactly one, so the counter's
next round IS the handed-back number; the ledger never gets a vote, so
the same counter always writes the same round.

Pure function, zero mocks: the decision is a table, and the table is
what this file pins.
"""

from __future__ import annotations

import pytest

# ``server`` seeds ``sys.modules['server']`` and pulls the routers in at
# its own import time; reaching ``routes.verification`` first trips a
# circular import. Same ordering the application itself uses.
import server  # noqa: F401  (imported for its side effect, not used)
import routes.verification as _verification_module
from routes.verification import _resolve_start_round


#: The statuses that say "this round never finished".
INTERRUPTED_STATUSES = ("running", "loop_stopped", "waiting_for_quota")


def _row(round_n, status, released=None):
    """A ``plan_verification`` row as the repository hands it back."""
    row = {"round": round_n, "verification_status": status}
    if released is not None:
        row["executor_state"] = {"released_rounds": released}
    return row


# ---------------------------------------------------------------------------
# The defect: a parked round must not be stepped over
# ---------------------------------------------------------------------------


def test_parked_round_1_with_stale_released_round_2_resumes_round_1():
    """Round 1 is parked and holds verdicts; the start resumes IT.

    The quota parked the plan on round 1, so round 1 still carries the
    FAILED / DEFERRED verdicts that have not been judged.  The ledger
    still names round 2 — a stale record from an attempt that was
    handed back — and reading it first moved the start to round 2:
    round 1's verdicts were then judged under a round that never ran.

    The row's own state is the authority on which round is in flight,
    and it says round 1.
    """
    row = {
        "round": 1,
        "verification_status": "waiting_for_quota",
        "executor_state": {"released_rounds": [{"round": 2}]},
    }

    assert _resolve_start_round(row, None) == (1, True)


@pytest.mark.parametrize("status", INTERRUPTED_STATUSES)
def test_interrupted_status_beats_pending_release_record(status):
    """Every interrupted status wins over a pending release.

    The three statuses say the same thing — this round was cut short —
    and they say it about a round that is still on the row.  A
    handed-back number above the counter is a ledger entry; it is not
    allowed to move the start off the round that is in flight.

    ``round=1`` is in the matrix on purpose: "the counter is below 1" is
    not a reason to treat the row as finished.
    """
    for round_n in (1, 3):
        row = _row(round_n, status, released=[{"round": round_n + 1}])

        assert _resolve_start_round(row, None) == (round_n, True), (
            f"status={status!r} round={round_n}: the interrupted round "
            "must be resumed in place"
        )


# ---------------------------------------------------------------------------
# A genuine release still runs the handed-back number — fresh
# ---------------------------------------------------------------------------


def test_non_interrupted_row_still_runs_pending_released_round_fresh():
    """No interruption and no genuine checkpoint: the counter decides.

    The VALUE is unchanged — ``(3, False)`` — but the REASON is not:
    the ledger used to pick round 3, and now the counter does.  A
    release rewinds the counter by exactly one, so the counter's next
    round (2 + 1) happens to be the handed-back number; that is the
    construction, not a vote.
    """
    row = _row(2, "passed", released=[{"round": 3}])

    assert _resolve_start_round(row, None) == (3, False)


# ---------------------------------------------------------------------------
# The ledger has no vote at all
# ---------------------------------------------------------------------------


def test_released_rounds_never_choose_the_round_that_runs():
    """The SAME counter writes the SAME round, whatever the ledger says.

    This is the load-bearing case for the single-authority contract:
    the round this start writes is derived from the authoritative
    counter and NOTHING else.  The ledger (``released_rounds``) is an
    audit trail, and if it still had a say then the same counter would
    write different rounds depending on that trail — a second source
    of rounds.

    The counter is 2 in every row below, so every row must answer
    ``(3, False)``.  A ledger that votes (``released=[5]`` → round 5)
    turns this red immediately.
    """
    ledgers = (
        [],
        [{"round": 3}],
        [{"round": 5}],
        [{"round": 4}, {"round": 9}],
    )
    for released in ledgers:
        row = _row(2, "passed", released=released)

        assert _resolve_start_round(row, None) == (3, False), (
            f"released_rounds={released!r} must not change the round that "
            "runs: the counter alone decides it"
        )


def test_a_ledger_above_the_counter_does_not_move_a_fresh_start():
    """Counter 0 with a ledger naming round 4: the answer is round 1.

    The counter has not run any round yet, so the next round is 1 — the
    ledger names 4, and 4 is not it.  A ledger that votes writes 4 here,
    and the same counter with an empty ledger writes 1: two different
    rounds for one counter.
    """
    row = _row(0, "passed", released=[{"round": 4}])

    assert _resolve_start_round(row, None) == (1, False)
    assert _resolve_start_round(_row(0, "passed"), None) == (1, False)


# ---------------------------------------------------------------------------
# The checkpoint
# ---------------------------------------------------------------------------


def test_checkpoint_naming_a_released_round_does_not_reopen_it():
    """A checkpoint that names a handed-back round claims no round.

    The stop path wrote a checkpoint for round 3; round 3 was then
    handed back, so the checkpoint describes an attempt that was thrown
    away.  It does not get to run round 3 again — and it does not get
    to move the start either: the row is interrupted, so the row's own
    round is resumed.
    """
    row = _row(2, "loop_stopped", released=[{"round": 3}])
    checkpoint = {"kind": "verification", "verification_round": 3}

    assert _resolve_start_round(row, checkpoint) == (2, True)


def test_checkpoint_naming_a_genuine_round_resumes_that_round():
    """A checkpoint that names a round which was NOT handed back wins.

    The checkpoint says round 2 was interrupted and round 2 is not in
    the ledger.  That is a real interruption, and it is resumed.
    """
    row = _row(2, "passed", released=[{"round": 3}])
    checkpoint = {"kind": "verification", "verification_round": 2}

    assert _resolve_start_round(row, checkpoint) == (2, True)


def test_checkpoint_alone_resumes_the_round_it_names():
    """No row to read: the checkpoint is the only trace of the round.

    The DB row is the authority on which round was in flight; the
    checkpoint is the fallback for a row that was never written.
    """
    assert _resolve_start_round(None, {"verification_round": 5}) == (5, True)


# ---------------------------------------------------------------------------
# The ordinary cases
# ---------------------------------------------------------------------------


def test_finished_row_advances_to_the_next_round():
    """A round that really finished: the next round is the next one.

    The contrast case.  Without the status check every row would look
    interrupted, so ``resumed`` would never be ``False``.
    """
    assert _resolve_start_round(_row(2, "passed"), None) == (3, False)


def test_parked_row_without_a_round_starts_fresh():
    """Round 0 names no round, so there is nothing to resume.

    The parked state says "this round is unfinished", but round 0 says
    which one is unknown.  Without a round to pick up, the start is an
    ordinary fresh start — and it must not claim to resume a round that
    does not exist.
    """
    assert _resolve_start_round(
        {"round": 0, "verification_status": "waiting_for_quota"}, None,
    ) == (1, False)


def test_no_row_starts_at_round_one():
    """No row and no checkpoint: an ordinary fresh start at round 1."""
    assert _resolve_start_round(None, None) == (1, False)


# ---------------------------------------------------------------------------
# A malformed ledger is not a reason to raise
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
        {"released_rounds": [{"round": -3}]},
        [],
        "not-an-object",
        None,
        pytest.param(
            {"released_rounds": [{"round": 3}, {"round": 3}]},
            id="released_rounds=[{'round': 3}, {'round': 3}]",
        ),
        pytest.param(
            {"released_rounds": [{"round": "x"}, {"round": "x"}]},
            id="released_rounds=[{'round': 'x'}, {'round': 'x'}]",
        ),
    ],
)
def test_malformed_release_record_reads_as_no_release(executor_state):
    """Anything unrecognisable reads as "nothing was handed back".

    The blob is free-form — it can hold a list, a string, entries
    without a round number, and the SAME round twice.  None of that
    may raise into a start, and none of it may be mistaken for a
    release: the row is read exactly as if the ledger were empty.

    A repeated round is the case that would look like two hand-backs
    if the ledger were counted instead of set — the counter would be
    rewound twice and the start would jump over a round.  It is read
    as ONE hand-back, and as no hand-back at all when the repeated
    number is not a number: neither shape moves the start off the
    authoritative counter, and neither raises.
    """
    row = {
        "round": 2,
        "verification_status": "loop_stopped",
        "executor_state": executor_state,
    }

    assert _resolve_start_round(row, None) == (2, True)

    finished = {
        "round": 2,
        "verification_status": "passed",
        "executor_state": executor_state,
    }

    assert _resolve_start_round(finished, None) == (3, False)


# ---------------------------------------------------------------------------
# The ledger is not read at all unless a checkpoint names a round
# ---------------------------------------------------------------------------


def test_ledger_is_not_read_when_no_checkpoint_names_a_round(monkeypatch):
    """The audit trail is not consulted when there is nothing to ask it.

    The ledger answers exactly ONE question: "does a checkpoint name a
    round that was handed back?".  With no checkpoint naming a round
    there is no such question, so the ledger is not read AT ALL — a
    start cannot be moved by a record it never consults.

    The stub raises on every read, so an unconditional read fails the
    case loudly instead of quietly returning the right number.
    """
    calls = []

    def _explode(row):
        calls.append(row)
        raise AssertionError(
            "the release ledger must not be read when no checkpoint names a round"
        )

    monkeypatch.setattr(
        _verification_module, "_released_round_numbers", _explode
    )

    row = _row(2, "passed", released=[{"round": 3}])

    assert _resolve_start_round(row, None) == (3, False)
    assert not calls, "the ledger was read although no checkpoint named a round"

    # The ledger IS read when a checkpoint names a round — that is the
    # one question it answers, and it is still read exactly once.
    calls.clear()

    def _spy(row):
        calls.append(row)
        return frozenset()

    monkeypatch.setattr(_verification_module, "_released_round_numbers", _spy)

    assert _resolve_start_round(row, {"verification_round": 3}) == (2, True)
    assert len(calls) == 1, "the ledger must still be read for a checkpoint"


# ---------------------------------------------------------------------------
# A repeated round is ONE hand-back, not two
# ---------------------------------------------------------------------------


def test_duplicate_round_in_the_ledger_still_means_that_round_was_handed_back():
    """``{"round": 2}`` twice is still "round 2 was handed back".

    The ledger is de-duplicated, so a repeated number is ONE hand-back
    and not two: a checkpoint that names round 2 therefore claims no
    round, and the start falls back to the authoritative counter
    (``(round + 1, False)``).  Counting the entries instead of the
    rounds would rewind the counter twice and skip a round.
    """
    row = _row(2, "passed", released=[{"round": 2}, {"round": 2}])
    checkpoint = {"kind": "verification", "verification_round": 2}

    assert _resolve_start_round(row, checkpoint) == (3, False)
