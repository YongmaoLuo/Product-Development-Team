"""The scheduler's copy of the verification vocabulary cannot drift.

Why this file exists
====================

The scheduler's facts layer has to say whether a verification round is
**over** — a round that reached a verdict and will not start another one
by itself.  The words that mean that are owned by the state machine's
verification repository, which is the only writer of the column and the
only place the closed vocabulary lives:

    ``state_machine.repositories.verification_repository``
    ``._TERMINAL_VERIFICATION_STATUSES``

The scheduler's facts layer mirrors the words rather than importing them
at module scope — the same trade ``backend/verification_loop.py`` makes,
and for the same reason: the import graph stays as it is, and the layer
that reads the rows does not depend on the layer that writes them.

A mirror is a copy, and a copy drifts.  So the copy is **pinned here**:
if the owner adds a word and the mirror does not, this test is red.  The
failure it names is the one that matters — a round that ended with a
verdict nobody here knows about would be read as a round that is still
going, and the plan that carries it would be drawn as work in progress
when it is not.

The mirror is the scheduler's own, and the test is about the scheduler's
own reading: the words the facts layer answers with are the words the
repository writes.
"""

from __future__ import annotations

from plan_scheduler import facts


def test_the_mirrored_terminal_statuses_are_the_repositorys() -> None:
    """The local mirror equals the closed set the repository owns."""
    from state_machine.repositories import verification_repository as repo_mod

    assert facts._TERMINAL_VERIFICATION_STATUSES == (
        repo_mod._TERMINAL_VERIFICATION_STATUSES
    )


def test_the_running_word_is_the_one_the_server_calls_in_flight() -> None:
    """The word that means "in flight" is the server's own word."""
    import server

    assert facts._RUNNING_VERIFICATION_STATUS in (
        server._VERIFICATION_IN_FLIGHT_STATUSES
    )
