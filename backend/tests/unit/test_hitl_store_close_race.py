"""Closing a store must not free the handle under a running ``COMMIT``.

Background
----------
CI run 49175028481 (unit-10) died with SIGSEGV whose faulting frame was

    backend/hitl/store.py:663 in _txn        <- self._conn.execute("COMMIT")

reached from

    backend/hitl/store.py:483 in mark_unroutable
    backend/hitl/service.py:744 in _run       <- the hitl-dispatch thread

while the same process's main thread was closing the very same store.

Why it happened
---------------
``HitlStore.close()`` closed the connection without taking the store's
own lock, while the background settlement thread was inside
``BEGIN IMMEDIATE`` … ``COMMIT`` on that connection.  The ``COMMIT``
therefore ran against a freed handle: on CPython/SQLite that raises
``ProgrammingError: Cannot operate on a closed database``, and on the
CI's Linux build it faults in C — the SIGSEGV above.

What this pins
--------------
1. ``close()`` is serialised against a transaction that is still
   running: it returns only after that transaction has committed.
2. The settlement really lands: the row is committed, and readable
   through another connection, after the close.

The ordering comes from events, not from sleeping and hoping.  The slow
transaction waits for the main thread's ``close()`` before it commits,
so the close is *always* called while the transaction is open — and the
transaction can never commit before the close has been entered.

Test command::

    pytest backend/tests/unit/test_hitl_store_close_race.py -v
"""

from __future__ import annotations

import contextlib
import sqlite3
import threading
import time
from pathlib import Path
from typing import Iterator, List

import pytest

from hitl.models import Decision, DecisionRequest, DecisionStatus
from hitl.store import HitlStore


#: How long the slow transaction waits after the row is written and
#: before it commits.  This is the window CI's load made wide enough to
#: fault; here it only has to be long enough for the close to be *in*.
#: The ordering itself is established by the events below.
COMMIT_GAP_SEC = 0.3

#: How long a wait for an event may take before the test gives up.
WAIT_SEC = 30.0

#: The plan the question belongs to.
PLAN_ID = "p1"


def _decision() -> Decision:
    """The question the settlement settles."""
    return Decision.from_request(
        DecisionRequest(
            plan_id=PLAN_ID,
            source="failure_review",
            question="[failure_review] 问题",
            options=["ack"],
            default_option="ack",
        )
    )


def test_close_waits_for_the_transaction_that_is_still_running(
    state_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A close that overlaps a settlement waits for it — and loses nothing.

    This is the crash of CI run 49175028481, made deterministic: the
    settlement thread writes its row inside an open transaction, the
    main thread closes the store while that transaction is still open,
    and the transaction commits afterwards.
    """
    store = HitlStore(state_db, audit_dir=tmp_path / "audit")
    decision = _decision()
    store.insert(decision)

    txn_started = threading.Event()
    row_written = threading.Event()
    close_entered = threading.Event()
    commit_done = threading.Event()
    errors: List[BaseException] = []
    settled: List[bool] = []
    commit_at: List[float] = []

    @contextlib.contextmanager
    def _slow_txn(self: HitlStore) -> Iterator[sqlite3.Connection]:
        """The real ``_txn``, with the commit pushed past the close."""
        conn = self._conn
        try:
            conn.execute("BEGIN IMMEDIATE")
            txn_started.set()
            yield conn
            # The row is written and the transaction is still open —
            # this is the state the CI crash was in.
            row_written.set()
            assert close_entered.wait(WAIT_SEC), (
                "the main thread never called close()"
            )
            time.sleep(COMMIT_GAP_SEC)
            conn.execute("COMMIT")
            commit_at.append(time.monotonic())
            commit_done.set()
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

    monkeypatch.setattr(HitlStore, "_txn", _slow_txn)

    original_close = HitlStore.close

    def _close(self: HitlStore) -> None:
        # Signal *before* delegating: the transaction must not be able
        # to commit before the close has been entered, and the close
        # must not be able to return before the commit.
        close_entered.set()
        original_close(self)

    monkeypatch.setattr(HitlStore, "close", _close)

    def _settle() -> None:
        try:
            settled.append(
                store.mark_unroutable(decision.decision_id, note="nobody")
            )
        except BaseException as exc:  # noqa: BLE001 — the failure is the finding
            errors.append(exc)

    worker = threading.Thread(target=_settle, name="hitl-close-race", daemon=True)
    worker.start()

    assert txn_started.wait(WAIT_SEC), (
        "the settlement thread never began its transaction"
    )
    assert row_written.wait(WAIT_SEC), (
        "the settlement thread never wrote its row inside the transaction"
    )

    called_at = time.monotonic()
    store.close()
    returned_at = time.monotonic()

    worker.join(timeout=WAIT_SEC)

    assert not worker.is_alive(), "the settlement thread never finished"
    assert not errors, f"the settlement thread failed: {errors!r}"
    assert settled == [True], f"the settlement did not happen: {settled!r}"
    assert commit_done.is_set(), "the transaction never committed"
    assert called_at < commit_at[0], (
        f"the close was called at {called_at!r}, after the commit at "
        f"{commit_at[0]!r} — the race was never set up"
    )
    assert returned_at >= commit_at[0], (
        f"close() returned at {returned_at!r}, before the COMMIT at "
        f"{commit_at[0]!r} — the connection was freed under the commit"
    )

    # The settlement really landed: another connection sees it.
    with HitlStore(state_db, audit_dir=tmp_path / "audit") as reader:
        stored = reader.get(decision.decision_id)

    assert stored is not None, "the decision is not stored at all"
    assert stored.status == DecisionStatus.UNROUTABLE.value, (
        f"the settlement was not committed: status={stored.status!r}"
    )


def test_close_twice_is_not_an_error(
    state_db: Path, tmp_path: Path
) -> None:
    """Closing an already closed store is a no-op, not an exception.

    ``close()`` is called from ``finally`` blocks and from context
    managers, so the same store is closed more than once in practice.
    The second close must not raise on a handle that is already gone.
    """
    store = HitlStore(state_db, audit_dir=tmp_path / "audit")

    store.close()
    store.close()
