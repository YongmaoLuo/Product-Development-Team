"""The vocabulary of "an ended plan is not still verifying".

The behaviour is pinned in
``backend/tests/unit/test_plan_terminal_verification_truth.py`` — the
write paths, the read paths and the clock.  This file pins the
**vocabulary** those behaviours are built on, because a vocabulary is
where two readers drift apart quietly: the writer needs a status the
column can hold, the reader needs the same status, and the reason has
to say something an operator can read.

What is pinned here:

* the set of phases that end a plan without being a verification
  verdict, and the fact that no phase outside it has a closure — the
  verification's own endings write their own verdict, and a phase that
  is still in play closes nothing;
* that every closure names a status the ``verification_status`` column
  can actually hold (``passed`` / ``failed`` / ``loop_stopped`` — the
  repository's own closed set) and a reason of its own;
* that the read side and the write side answer the SAME question the
  same way — one rule, two sides;
* that a round that is still in flight keeps its own answer, and a row
  that already carries a verdict is never second-guessed.
"""

from __future__ import annotations

from plan_state import (
    LIVE_VERIFICATION_STATUSES,
    TERMINAL_NON_VERIFICATION_PHASES,
    TERMINAL_VERIFICATION_CLOSURES,
    normalized_verification_verdict,
    terminal_verification_closure,
)


#: The statuses the ``verification_status`` column can hold as a
#: verdict.  This is the repository's own closed set
#: (``state_machine.repositories.verification_repository``), mirrored
#: here so the vocabulary file states it in full.
COLUMN_VERDICT_STATUSES = {"passed", "failed", "loop_stopped"}


def test_the_closure_covers_every_terminal_non_verification_phase() -> None:
    """Every phase in the set has a closure, and no phase outside it has one."""
    for phase in TERMINAL_NON_VERIFICATION_PHASES:
        assert terminal_verification_closure(phase) is not None, phase
        assert phase in TERMINAL_VERIFICATION_CLOSURES, phase
    # The phases that are not an ending have no closure: the
    # verification's own endings write their own verdict, and a phase
    # that is still in play closes nothing.
    for phase in ("executing", "verification", "verification_running",
                  "verification_failed", "verification_repairing",
                  "queued", "user_stopping"):
        assert terminal_verification_closure(phase) is None, phase


def test_the_closure_uses_the_column_own_vocabulary() -> None:
    """A closure names a status the column can hold, and a reason of its own."""
    for phase, (status, reason) in TERMINAL_VERIFICATION_CLOSURES.items():
        assert status in COLUMN_VERDICT_STATUSES, (phase, status)
        assert reason and reason.startswith("plan_"), (phase, reason)


def test_the_live_statuses_are_the_two_that_claim_a_round_is_running() -> None:
    """The set of "still running" words is exactly the two the code uses."""
    assert LIVE_VERIFICATION_STATUSES == {"running", "in_progress"}


def test_the_read_side_and_the_write_side_agree() -> None:
    """One rule, two sides: a read and a write cannot disagree."""
    for phase, (status, reason) in TERMINAL_VERIFICATION_CLOSURES.items():
        read_status, read_reason = normalized_verification_verdict(
            phase, "running", None, verification_in_flight=False
        )
        assert (read_status, read_reason) == (status, reason), phase


def test_a_round_that_is_still_in_flight_keeps_its_own_answer() -> None:
    """A live round is not closed by a reader."""
    assert normalized_verification_verdict(
        "failed", "running", None, verification_in_flight=True
    ) == ("running", None)


def test_a_row_that_already_carries_a_verdict_keeps_it() -> None:
    """The verification's own verdict is never second-guessed."""
    assert normalized_verification_verdict(
        "failed", "passed", "max_rounds_reached", verification_in_flight=False
    ) == ("passed", "max_rounds_reached")


def test_a_plan_that_is_still_in_play_keeps_its_running_round() -> None:
    """A phase that is not an ending leaves the row alone."""
    assert normalized_verification_verdict(
        "verification_running", "running", None, verification_in_flight=False
    ) == ("running", None)
