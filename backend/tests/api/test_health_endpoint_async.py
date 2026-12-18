"""``/health`` and ``/api/health`` — the liveness probes answer while every
worker thread is busy.

What this file holds down
-------------------------
On 2026-12-18 the backend on port 8000 stopped answering for an hour and
three quarters.  The reason was not the work: 37 worker threads were
inside ``GET /api/scheduler/state``, each rebuilding the same read model,
and the 40 tokens of the thread pool Starlette hands a **synchronous**
handler were all taken.  ``/health`` is a synchronous handler, so it was
queued behind them — and the one endpoint that says whether the process
is alive could not be answered while the process was demonstrably alive.

So the probes must not need a thread.  This file pins that:

1. **The probes answer with every token taken.**  The pool's 40 tokens
   are all borrowed, and ``/health`` and ``/api/health`` still answer
   ``200`` with ``{"status": "ok"}``.
2. **The instrument can fail.**  A **synchronous** handler in the same
   pool, under the same 40 borrowed tokens, does *not* answer — so the
   case above is not passing because the probe was fast, but because it
   does not need a thread at all.
3. **The probes are asynchronous handlers.**  The structural fact behind
   the behaviour, stated so that a change back to ``def`` is visible
   without reading the whole file.

Why the tokens are borrowed here
---------------------------------
The thread pool's limiter belongs to the **event loop** that runs the
application, so the tokens have to be taken in that same loop — which is
what driving the application over ``httpx.ASGITransport`` from an
``async`` test does.  ``TestClient`` runs the application in a portal
thread with a loop of its own, and tokens taken in the test's loop would
be tokens of a different pool.

The client carries the two invariants the suite's own static gate
requires of a self-built ASGI client: the base URL and the guard header
(``/api/health`` is under the guarded prefix, so it needs the header).
"""

from __future__ import annotations

import inspect
import sys
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import server  # noqa: E402


#: The two liveness probes.
HEALTH_PATH = "/health"
API_HEALTH_PATH = "/api/health"

#: The number of tokens the thread pool Starlette hands to synchronous
#: handlers has by default.  The incident of 2026-12-18 was about these
#: 40 slots, so the number is stated rather than read: a pool that grew
#: would be a different pool, and the case below would still pass.
DEFAULT_THREADPOOL_TOKENS = 40

#: How long a request may take before the case calls it stuck.
ANSWER_TIMEOUT_SECONDS = 10.0


def _client(app: Any) -> httpx.AsyncClient:
    """A client over the ASGI transport, in the caller's own event loop.

    ``httpx.ASGITransport`` is async-only, and the point of this file is
    the **thread pool**: the request has to run in the same event loop
    whose pool the case borrows the tokens from.
    """
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers={"X-PDT-Request": "1"},
    )


async def _borrow_every_token() -> Any:
    """Take every token of this loop's thread pool.

    The tokens are taken **on behalf of** distinct borrowers: the
    limiter remembers who holds what and refuses to lend a second token
    to the same borrower, and the borrower of a plain ``acquire()`` is
    the calling task — one task, one token.

    Returns the limiter and the borrowers, so the caller can give the
    tokens back.
    """
    limiter = anyio.to_thread.current_default_thread_limiter()
    borrowers = [object() for _ in range(int(limiter.total_tokens))]
    for borrower in borrowers:
        await limiter.acquire_on_behalf_of(borrower)
    return limiter, borrowers


def _return_every_token(limiter: Any, borrowers: Any) -> None:
    """Give the tokens back."""
    for borrower in borrowers:
        limiter.release_on_behalf_of(borrower)


# ---------------------------------------------------------------------------
# 1 — the probes answer while every token is taken
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [HEALTH_PATH, API_HEALTH_PATH])
async def test_probe_answers_while_every_thread_token_is_taken(path):
    """The probe answers ``200`` with every worker thread busy.

    The tokens are taken **before** the request, in the same event loop
    the request runs in, so the request finds the pool empty of
    available tokens: exactly the state the backend was in for an hour
    and three quarters on 2026-12-18.
    """
    limiter, borrowers = await _borrow_every_token()
    assert limiter.total_tokens == DEFAULT_THREADPOOL_TOKENS, (
        "the thread pool has {0} tokens, not {1}; the incident this file "
        "guards against was about {1} of them".format(
            limiter.total_tokens, DEFAULT_THREADPOOL_TOKENS
        )
    )
    try:
        async with _client(server.app) as client:
            with anyio.fail_after(ANSWER_TIMEOUT_SECONDS):
                response = await client.get(path)
    finally:
        _return_every_token(limiter, borrowers)

    assert response.status_code == 200, (
        "{0} answered {1} while every thread token was taken: {2}".format(
            path, response.status_code, response.text
        )
    )
    assert response.json() == {"status": "ok"}, response.text


# ---------------------------------------------------------------------------
# 2 — the instrument can fail
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_synchronous_handler_is_starved_by_the_same_tokens():
    """A **synchronous** handler does not answer under the same tokens.

    This is the control for the case above.  Without it, "the probe
    answered" could mean "the probe was fast" — and a fast synchronous
    handler would pass the case above too, which is exactly the
    situation of 2026-12-18: the probe was not slow, it was **queued**.

    The application here is a two-line one whose handler is a plain
    ``def``: the smallest thing that is a synchronous handler, put under
    the same 40 borrowed tokens.
    """
    from fastapi import FastAPI

    application = FastAPI()

    @application.get("/sync")
    def sync_handler():
        return {"status": "ok"}

    limiter, borrowers = await _borrow_every_token()
    try:
        async with _client(application) as client:
            with pytest.raises(TimeoutError):
                with anyio.fail_after(2.0):
                    await client.get("/sync")
    finally:
        _return_every_token(limiter, borrowers)


# ---------------------------------------------------------------------------
# 3 — the probes are asynchronous handlers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "handler",
    [server.health_check, server.api_health_check],
    ids=["health", "api_health"],
)
def test_probe_handlers_are_asynchronous(handler):
    """The probe handlers are ``async def``.

    The behaviour above is the claim; this is the mechanism behind it.
    A handler that is not a coroutine function is handed to the thread
    pool, and the thread pool is what runs out.
    """
    assert inspect.iscoroutinefunction(handler), (
        "{0} is not a coroutine function; a synchronous handler needs one "
        "of the thread pool's {1} tokens, and the pool is what ran out on "
        "2026-12-18".format(handler.__name__, DEFAULT_THREADPOOL_TOKENS)
    )
