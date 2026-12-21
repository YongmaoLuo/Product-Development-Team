"""A directory claim in the lock broker (2026-12-21).

What this pins
--------------
The broker arbitrates between tasks that write the same bytes.  Before
2026-12-21 it compared CANONICAL KEYS, which is enough when every
claim names one file — and wrong the moment a claim names a subtree:

* a task holding ``backend/app/db`` and a task taking
  ``backend/app/db/schema.py`` were two different keys, so the second
  one sailed straight in and the two wrote the same file;
* the same pair in the other order (file first, directory second) had
  the same hole.

The broker now compares CLAIMS: a directory claim covers the subtree
it names, and the two sides of that pair block each other.

The other half of the contract is RE-ENTRANCY.  The Edit/Write hook
acquires one concrete file per edit, and those files live under the
directory the task already holds — so a task taking a file inside its
own directory claim must succeed, not queue behind itself until the
acquire timeout expires.

And the third half is ATOMICITY (PR #313, finding #1).  Two claims that
OVERLAP use DIFFERENT lock files, so the OS ``flock`` cannot serialise
them the way it used to serialise two tasks that wanted the same file.
The broker therefore has to reserve the claim atomically with the
conflict check, or two tasks can both pass the check and both walk
away holding the same bytes.
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import file_lock_broker as broker_module  # noqa: E402
from file_lock_broker import FileLockBroker  # noqa: E402
from file_lock_protocol import (  # noqa: E402
    ACQUIRED,
    ALREADY_HELD,
    DEADLOCK,
    TIMED_OUT,
    locks_dir_for_plan,
)


@pytest.fixture
def broker(tmp_path):
    """A running broker on a throwaway project dir, always torn down."""
    project = tmp_path / "project"
    project.mkdir(parents=True, exist_ok=True)
    b = FileLockBroker(project, locks_dir_for_plan(tmp_path / "plans"))
    b.start()
    try:
        yield b
    finally:
        b.stop()


def _wait_until(predicate, timeout=3.0, interval=0.02):
    """Poll ``predicate`` until true, or return False on timeout."""
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


# ---------------------------------------------------------------------------
# the cross-task conflict
# ---------------------------------------------------------------------------
def test_a_directory_claim_blocks_another_task_from_taking_a_file_under_it(
    broker,
):
    """The subtree claim is held, so the file under it is not free.

    Without this the two tasks would run at the same time and write the
    same bytes, which is the whole thing the broker exists to stop.
    """
    assert broker.acquire("A", "backend/app/db/", 5) == ACQUIRED

    state = broker.acquire("B", "backend/app/db/schema.py", 0.3)
    assert state == TIMED_OUT, (
        f"the file under somebody else's directory claim was granted: {state!r}"
    )


def test_a_file_claim_blocks_another_task_from_taking_the_directory_above_it(
    broker,
):
    """The same pair, the other way round.

    A directory claim that covers a file somebody else holds is a claim
    on bytes that are already spoken for.
    """
    assert broker.acquire("A", "backend/app/db/schema.py", 5) == ACQUIRED

    state = broker.acquire("B", "backend/app/db/", 0.3)
    assert state == TIMED_OUT, (
        f"the directory claim over somebody else's file was granted: {state!r}"
    )


def test_a_directory_claim_does_not_block_a_sibling_directory(broker):
    """``backend/app/db/`` is not ``backend/app/db2/``.

    The boundary is the path separator. A prefix rule would serialise
    two independent trees behind each other.
    """
    assert broker.acquire("A", "backend/app/db/", 5) == ACQUIRED

    assert broker.acquire("B", "backend/app/db2/other.py", 5) == ACQUIRED


def test_two_different_files_under_one_claimed_directory_still_run_together(
    broker,
):
    """Two tasks on two different files are ordinary parallel work."""
    assert broker.acquire("A", "backend/app/db/one.py", 5) == ACQUIRED
    assert broker.acquire("B", "backend/app/db/two.py", 5) == ACQUIRED


# ---------------------------------------------------------------------------
# re-entrancy
# ---------------------------------------------------------------------------
def test_the_same_task_may_take_a_file_inside_its_own_directory_claim(broker):
    """The hook acquires one concrete file per edit — inside the claim.

    This is the case that would deadlock the task against itself: it
    already holds ``backend/app/db/`` and now asks for
    ``backend/app/db/schema.py``, which its own claim covers.
    """
    assert broker.acquire("A", "backend/app/db/", 5) == ACQUIRED

    state = broker.acquire("A", "backend/app/db/schema.py", 0.3)
    assert state == ACQUIRED, (
        f"a task blocked on its own directory claim: {state!r}"
    )


def test_the_same_task_may_take_the_same_file_twice(broker):
    """The mid-task re-edit case, unchanged: ALREADY_HELD, never a wait."""
    assert broker.acquire("A", "backend/app/db/schema.py", 5) == ACQUIRED
    assert broker.acquire("A", "backend/app/db/schema.py", 5) == ALREADY_HELD


def test_a_blocked_task_recovers_when_the_holder_releases(broker):
    """Queueing is not failing: the waiter proceeds after the release."""
    import threading
    import time

    assert broker.acquire("A", "backend/app/db/", 5) == ACQUIRED

    outcome: dict = {}

    def _waiter():
        outcome["state"] = broker.acquire("B", "backend/app/db/schema.py", 30.0)

    thread = threading.Thread(target=_waiter)
    thread.start()
    try:
        assert _wait_until(
            lambda: broker._waiting_for.get("B") == "backend/app/db/schema.py"
        ), "B never entered the wait state"
        time.sleep(0.4)
        assert outcome.get("state") is None, (
            "the waiter gave up early; it should still be queued"
        )
        broker.release("A")
    finally:
        thread.join(timeout=30)

    assert outcome.get("state") == ACQUIRED, outcome


# ---------------------------------------------------------------------------
# the atomicity of the conflict check (PR #313, finding #1)
# ---------------------------------------------------------------------------
def test_two_overlapping_claims_cannot_be_acquired_at_the_same_time(
    broker, monkeypatch
):
    """A directory claim and a file under it are MUTUALLY exclusive.

    The two claims use DIFFERENT lock files — ``backend/app/db`` and
    ``backend/app/db/schema.py`` — so the OS ``flock`` cannot serialise
    them the way it serialised two tasks that wanted the same file.
    Before the reservation existed, both tasks passed the conflict check
    while neither of them had recorded its holding, and both walked
    away holding the same bytes.

    The race is reproduced DETERMINISTICALLY, without betting on a
    sleep: the first task is parked inside the OS-lock step — the exact
    window between "the conflict check passed" and "the holding is
    recorded" — and the second task is started while it is parked.  The
    patched lock records every caller that reaches it, so the test can
    see whether the second task got that far.

    The expectation is that only ONE task ever reaches the OS-lock step
    (the other is turned away by the reservation) and that exactly one
    task ends up holding the claim.
    """
    real_flock = broker_module._flock_nonblocking
    arrived: list = []
    parked = threading.Event()
    release = threading.Event()

    def _patched_flock(path):
        arrived.append(str(path))
        parked.set()
        # Park here: this is the window the race lived in.
        release.wait(10)
        return real_flock(path)

    monkeypatch.setattr(broker_module, "_flock_nonblocking", _patched_flock)

    outcome: dict = {}

    def _first():
        outcome["B"] = broker.acquire("B", "backend/app/db/schema.py", 5)

    thread_b = threading.Thread(target=_first, name="B")
    thread_b.start()
    try:
        assert parked.wait(5), "B never reached the OS-lock step"
        # B holds nothing yet: it is between the conflict check and the
        # recorded holding.  This is exactly where the second task used
        # to walk straight in.
        assert broker.held("B") == [], (
            f"B was already recorded as holding: {broker.held('B')!r}"
        )

        def _second():
            outcome["C"] = broker.acquire("C", "backend/app/db/", 2)

        thread_c = threading.Thread(target=_second, name="C")
        thread_c.start()
        # Either C reached the OS-lock step too (the race) or it was
        # turned away and gave up.  Both are observations, not bets: the
        # assertion below is about the OUTCOME.
        deadline = 8.0
        import time as _time

        start = _time.monotonic()
        while _time.monotonic() - start < deadline:
            if len(arrived) > 1 or "C" in outcome:
                break
            _time.sleep(0.02)
        release.set()
        thread_c.join(timeout=15)
    finally:
        release.set()
        thread_b.join(timeout=15)

    assert outcome.get("B") == ACQUIRED, outcome
    assert outcome.get("C") == TIMED_OUT, (
        "the overlapping claim was granted while the first one was still "
        f"in flight: {outcome!r}"
    )
    assert len(arrived) == 1, (
        "both tasks reached the OS-lock step, so the reservation did not "
        f"close the window between the conflict check and the holding: "
        f"{arrived!r}"
    )
    assert broker.held("B") == ["backend/app/db/schema.py"], broker.holders()
    assert broker.held("C") == [], broker.holders()


def test_a_reservation_is_withdrawn_when_the_os_lock_cannot_be_taken(
    broker, monkeypatch
):
    """A failed attempt must not leave the claim reserved forever.

    The reservation is a promise: it is withdrawn the moment the claim
    becomes a holding, and the moment the attempt fails.  A leaked
    reservation would block every overlapping claim for the life of the
    broker — a worse failure than the race it closes.
    """
    def _explode(path):
        raise OSError("cannot open the lock file")

    monkeypatch.setattr(broker_module, "_flock_nonblocking", _explode)

    state = broker.acquire("A", "backend/app/db/", 2)
    assert state != ACQUIRED, state

    assert broker._reserved == {}, (
        f"the reservation was not withdrawn: {broker._reserved!r}"
    )

    # And the claim is free again for whoever wants it.
    monkeypatch.undo()
    assert broker.acquire("B", "backend/app/db/schema.py", 5) == ACQUIRED


# ---------------------------------------------------------------------------
# the lifecycle of a reservation (PR #313, pass 2, finding A)
# ---------------------------------------------------------------------------
def test_a_release_during_an_in_flight_acquire_cannot_publish_the_claim(
    broker, monkeypatch
):
    """A released task's late lock must not become a holding.

    The window is real: the task has been given the claim (the
    reservation exists) but has not yet recorded the holding, and the OS
    lock file is still being taken.  If the task is released in that
    window — the executor cancelled it, or the task ended — the
    reservation is withdrawn, another task may take the overlapping
    claim, and the released task's OS lock then arrives too late.

    Publishing it anyway would leave two tasks holding the same bytes:
    the released one on ``backend/app/db/schema.py`` and the other on
    the directory ``backend/app/db`` above it.

    So the acquisition checks that the reservation is still ITS OWN
    before it publishes, and refuses when it is not.
    """
    real_flock = broker_module._flock_nonblocking
    arrived = threading.Event()
    let_go = threading.Event()

    def _patched_flock(path):
        # Only the released task is parked; the other one has to be
        # able to reach the OS lock.
        if threading.current_thread().name == "A":
            arrived.set()
            let_go.wait(10)
        return real_flock(path)

    monkeypatch.setattr(broker_module, "_flock_nonblocking", _patched_flock)

    outcome: dict = {}

    def _a():
        outcome["A"] = broker.acquire("A", "backend/app/db/schema.py", 5)

    thread_a = threading.Thread(target=_a, name="A")
    thread_a.start()
    try:
        assert arrived.wait(5), "A never reached the OS-lock step"
        # A has been given the claim but holds nothing yet.
        assert broker.held("A") == [], broker.holders()
        assert "A" in broker._reserved, broker._reserved

        # The executor cancels A: the release withdraws the reservation.
        broker.release("A")
        assert broker._reserved == {}, (
            f"the release did not withdraw the reservation: "
            f"{broker._reserved!r}"
        )

        # The claim is free, so B may take the overlapping directory.
        assert broker.acquire("B", "backend/app/db/", 5) == ACQUIRED

        # A's OS lock finally comes back — far too late.
        let_go.set()
        thread_a.join(timeout=15)
    finally:
        let_go.set()
        thread_a.join(timeout=15)

    assert outcome.get("A") == TIMED_OUT, (
        "the released task's acquisition reported success: "
        f"{outcome!r}"
    )
    assert broker.held("A") == [], (
        f"the released task recorded a holding anyway: {broker.holders()!r}"
    )
    assert broker.held("B") == ["backend/app/db"], broker.holders()


def test_a_targeted_release_leaves_an_unrelated_reservation_alone(
    broker, monkeypatch
):
    """Releasing one key must not cancel an acquisition of another.

    The release names the keys it is releasing.  A reservation on a key
    the caller did NOT name belongs to an acquisition that is still in
    flight, and withdrawing it would make that acquisition fail for no
    reason the caller asked for.
    """
    real_flock = broker_module._flock_nonblocking
    arrived = threading.Event()
    let_go = threading.Event()

    def _patched_flock(path):
        if threading.current_thread().name == "A":
            arrived.set()
            let_go.wait(10)
        return real_flock(path)

    monkeypatch.setattr(broker_module, "_flock_nonblocking", _patched_flock)

    outcome: dict = {}

    def _a():
        outcome["A"] = broker.acquire("A", "backend/app/db/schema.py", 5)

    thread_a = threading.Thread(target=_a, name="A")
    thread_a.start()
    try:
        assert arrived.wait(5), "A never reached the OS-lock step"

        # A release of a DIFFERENT key must not touch A's reservation.
        broker.release("A", ["backend/other.py"])
        assert "A" in broker._reserved, (
            f"a targeted release withdrew an unrelated reservation: "
            f"{broker._reserved!r}"
        )

        let_go.set()
        thread_a.join(timeout=15)
    finally:
        let_go.set()
        thread_a.join(timeout=15)

    assert outcome.get("A") == ACQUIRED, outcome
    assert broker.held("A") == ["backend/app/db/schema.py"], broker.holders()


# ---------------------------------------------------------------------------
# the deadlock walk sees EVERY overlapping holder (PR #313, finding #2)
# ---------------------------------------------------------------------------
def test_a_deadlock_hidden_behind_a_second_holder_is_reported(broker):
    """The cycle walk must look at ALL the holders, not just the first.

    ``R`` holds ``z.py`` and asks for the directory ``backend/app/db/``.
    Two tasks hold files under that directory: ``T1`` (which is itself
    waiting for ``z.py``) and ``T2`` (which waits for nothing).  Only
    ``T1`` is part of the cycle, and it is NOT the first holder the
    broker finds.

    Following only the first holder reported "no cycle" and left the
    two wedged tasks waiting for the acquire timeout — a deadlock
    billed as a slow plan.
    """
    assert broker.acquire("R", "z.py", 5) == ACQUIRED
    # T2 is acquired FIRST, so it comes first in the broker's holder map.
    assert broker.acquire("T2", "backend/app/db/b.py", 5) == ACQUIRED
    assert broker.acquire("T1", "backend/app/db/a.py", 5) == ACQUIRED

    # T1 now wants z.py, which R holds — so T1 waits.
    outcome: dict = {}

    def _t1_waiter():
        outcome["T1"] = broker.acquire("T1", "z.py", 8)

    thread = threading.Thread(target=_t1_waiter, name="T1")
    thread.start()
    try:
        assert _wait_until(
            lambda: broker._waiting_for.get("T1") == "z.py"
        ), "T1 never entered the wait state"
        # R wants the directory that both T1 and T2 hold files under.
        # R and T1 are waiting for each other's bytes: a cycle.
        state = broker.acquire("R", "backend/app/db/", 8)
        assert state == DEADLOCK, (
            "the cycle R -> T1 -> R was not reported: "
            f"{state!r} (the walk stopped at the first holder, T2)"
        )
    finally:
        thread.join(timeout=20)

    assert outcome.get("T1") in (TIMED_OUT, DEADLOCK), outcome
