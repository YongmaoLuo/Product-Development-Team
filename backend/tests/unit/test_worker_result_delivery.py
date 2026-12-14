"""The worker's result has to come back even when the wake-up does not.

2026-12-14 (CI run 49218831283, job ``Unit tests (root-4)``).  A
verification attempt handed its blocking call to a worker thread and
waited for the answer.  The answer never arrived: the hand-back that
carries a worker thread's outcome back to the event loop is a
cross-thread wake-up, and when that wake-up is lost the future the
awaiting task holds is never resolved.  The task then sits on the only
bound it has — the work clock, ~13 minutes — while the CI worker's own
60-second timeout fires and kills the process.  The dump showed the main
thread parked in the event loop's ``select()`` with no worker thread
left to hand anything back.

The loss does not have to be a lost wake-up to be fatal: a worker whose
outcome is a ``StopIteration`` cannot be set on an asyncio Future at
all (``set_exception`` raises ``TypeError`` for it), and that setter
raises *inside* the loop's own callback, so the future stays pending
forever as well.

So the delivery is taken off the wake-up entirely: the outcome is parked
in a plain future the event loop polls on its own timer, and the loop
takes it from there whenever it is ready.  A lost wake-up then costs one
poll interval instead of the whole budget.

These cases pin that behaviour, and — just as important — pin that the
tests are *sensitive* to it: the control case below shows that
``asyncio.to_thread`` really does hang under the same broken wake-up, so
a green run here means the delivery path was used, not that the
scenario is unreproducible.
"""

from __future__ import annotations

import asyncio
import sys
import threading
from pathlib import Path
from typing import Any, List, Optional

import pytest

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from verification_subagent import (  # noqa: E402
    VerificationSubAgent,
    _run_in_thread_lossproof,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _break_the_wakeup(monkeypatch: Any, loop: asyncio.AbstractEventLoop) -> None:
    """Make the loop's cross-thread wake-up a no-op.

    ``call_soon_threadsafe`` is how a worker thread hands its outcome
    back to the loop.  Swallowing it reproduces the CI incident exactly:
    the worker finishes, and the loop never hears about it.

    The patch goes through ``monkeypatch`` so it is undone before the
    loop is torn down — a loop closed with a broken wake-up can hang
    its own shutdown, which would impersonate the very bug under test.
    """
    monkeypatch.setattr(
        loop,
        "call_soon_threadsafe",
        lambda *args, **kwargs: None,
    )


class _RecordingTool:
    """A coding-tool double that records the call and answers with a verdict."""

    def __init__(self) -> None:
        self.calls: int = 0
        self.received_timeout: Optional[int] = None

    def query_json(
        self,
        prompt: Optional[str] = None,
        system_instruction: Optional[str] = None,
        timeout: Optional[int] = None,
        **kwargs: Any,
    ) -> dict:
        self.calls += 1
        self.received_timeout = timeout
        return {"verdict": "PASSED", "reasons": [], "evidence": []}


# ---------------------------------------------------------------------------
# 1. The outcome arrives even though the wake-up does not
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_outcome_arrives_when_the_wakeup_is_lost(monkeypatch):
    """The result comes back on the loop's own beat, not on a wake-up.

    The wake-up is swallowed for the whole case, so the only way this
    can resolve is the poll.
    """
    loop = asyncio.get_running_loop()
    _break_the_wakeup(monkeypatch, loop)
    try:
        result = await asyncio.wait_for(
            _run_in_thread_lossproof(lambda: 42),
            timeout=2,
        )
    finally:
        monkeypatch.undo()
    assert result == 42


@pytest.mark.asyncio
async def test_to_thread_hangs_when_the_wakeup_is_lost(monkeypatch):
    """The control: ``asyncio.to_thread`` cannot survive this.

    If this case stopped hanging, the scenario above would prove
    nothing — a green run would only mean the broken wake-up stopped
    breaking things.  So the loss is pinned here on purpose: the
    hand-back really is a cross-thread wake-up, and it really is
    load-bearing for ``to_thread``.
    """
    loop = asyncio.get_running_loop()
    _break_the_wakeup(monkeypatch, loop)
    try:
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(
                asyncio.to_thread(lambda: 42),
                timeout=2,
            )
    finally:
        monkeypatch.undo()


# ---------------------------------------------------------------------------
# 2. A worker that cannot be set on a Future
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stop_iteration_becomes_a_runtime_error():
    """``StopIteration`` reaches the awaiting side as a ``RuntimeError``.

    ``asyncio.Future.set_exception`` refuses a ``StopIteration`` — it
    cannot tell a generator that ran dry from a real error — and it
    refuses it by raising a ``TypeError`` of its own, which leaves the
    future pending.  The worker side is normalised to a ``RuntimeError``
    so the awaiting side gets an answer it can act on.
    """
    def _dry_generator() -> Any:
        raise StopIteration("the mock ran out")

    with pytest.raises(RuntimeError):
        await asyncio.wait_for(
            _run_in_thread_lossproof(_dry_generator),
            timeout=2,
        )


@pytest.mark.asyncio
async def test_generator_exit_becomes_a_runtime_error():
    """``GeneratorExit`` is normalised the same way.

    A ``GeneratorExit`` set on a Future closes the coroutine that awaits
    it rather than failing it, so it must not travel as itself either.
    """
    def _closed_generator() -> Any:
        raise GeneratorExit()

    with pytest.raises(RuntimeError):
        await asyncio.wait_for(
            _run_in_thread_lossproof(_closed_generator),
            timeout=2,
        )


# ---------------------------------------------------------------------------
# 3. Cancelling stops the polling
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancelling_the_future_stops_the_polling(monkeypatch):
    """A cancelled future is not polled for ever.

    The poll is what keeps the delivery alive, so it has to stop when
    the future is cancelled — otherwise every abandoned attempt leaves
    a timer behind it.  The worker thread itself keeps running to
    completion, exactly as it does with ``asyncio.to_thread``: a thread
    cannot be cancelled from outside.
    """
    loop = asyncio.get_running_loop()
    drains: List[Any] = []
    original_call_later = loop.call_later

    def _spy(delay: float, callback: Any, *args: Any, **kwargs: Any) -> Any:
        # Only the drain counts.  The case's own ``asyncio.sleep`` is a
        # timer too, and counting it would say nothing about the poll.
        if "_drain" in getattr(callback, "__qualname__", ""):
            drains.append(callback)
        return original_call_later(delay, callback, *args, **kwargs)

    monkeypatch.setattr(loop, "call_later", _spy)

    reported: List[Any] = []
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda lp, context: reported.append(context))
    release = threading.Event()

    def _worker() -> str:
        release.wait(5)
        return "late"

    try:
        future = _run_in_thread_lossproof(_worker)

        # The poll is live before the cancel: it has re-scheduled
        # itself at least once.  Without this the assertion below would
        # be satisfied by a poll that never ran at all.
        await asyncio.sleep(0.2)
        assert drains, "the poll never re-scheduled itself"

        future.cancel()
        assert future.cancelled()
        drains_at_cancel = len(drains)

        await asyncio.sleep(0.3)

        # The one drain that was already scheduled runs and stops: it
        # sees the cancelled future and schedules nothing else.
        assert len(drains) == drains_at_cancel, (
            f"the poll kept re-scheduling after the future was cancelled: "
            f"{len(drains) - drains_at_cancel} extra drains in 0.3s"
        )
        assert reported == [], (
            f"the cancelled future left an unhandled exception: {reported}"
        )
    finally:
        release.set()
        loop.set_exception_handler(previous_handler)


# ---------------------------------------------------------------------------
# 4. The production call site
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_attempt_survives_a_lost_wakeup(monkeypatch, tmp_path):
    """The attempt in the verification sub-agent completes anyway.

    This is the case that ties the helper to the place that uses it.
    The sub-agent's attempt runs its blocking call on a worker thread
    and waits for the answer under the work clock; with the wake-up
    broken, only the poll can deliver that answer.  If the call site
    went back to ``asyncio.to_thread`` this case would sit on the
    work clock until the case's own timeout fired.
    """
    loop = asyncio.get_running_loop()
    _break_the_wakeup(monkeypatch, loop)
    tool = _RecordingTool()
    agent = VerificationSubAgent(method="code_review", max_retries=0)
    try:
        verdict = await asyncio.wait_for(
            agent._execute_attempt(
                vp_node={
                    "id": "VP-LOSSPROOF",
                    "title": "lost wake-up",
                    "expected_result": "green",
                },
                coding_tool=tool,
                settings_path=str(tmp_path / "settings.json"),
                log_path=tmp_path / "attempt.log",
                attempt=0,
                project_dir=tmp_path,
            ),
            timeout=10,
        )
    finally:
        monkeypatch.undo()

    # Not vacuous: the attempt really did reach the coding tool, and
    # the answer it got back is the one the verdict was built from.
    assert tool.calls == 1, "the attempt never reached the coding tool"
    assert verdict.verdict == "PASSED", (
        f"the attempt did not come back with the worker's answer: "
        f"{verdict.verdict} / {verdict.reasons}"
    )
