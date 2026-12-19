"""``GET /api/scheduler/state`` — the read model's cache, and the one request
that builds it.

What this file holds down
-------------------------
On 2026-12-18 the panel's poll outran the read model: one snapshot took
longer than the five seconds between two polls, so the polls piled up —
37 worker threads inside ``get_scheduler_state`` at the same moment, each
computing **the same** document, and the 40-token thread pool they all
wanted was full.  ``/health`` was queued behind them and the process
looked dead for an hour and three quarters.

The cache and the single flight are what stop that from happening again,
and this file pins the three things they promise:

1. **One question, one answer.**  Twelve requests that arrive together
   build the read model **once**; the eleven that wait are handed the
   document the first one built.  Without this, the pileup is not twelve
   requests but twelve *snapshots* — and a snapshot is the expensive part.
2. **A stale document is still a document.**  When the cached document
   has gone stale, one request rebuilds it and the others are handed the
   **old** one without waiting — so a slow rebuild does not turn into a
   queue of waiting requests, which is the shape the pileup had.
3. **A write is visible at once.**  A write that changes what the read
   model says drops the cached document, so the next read — inside the
   TTL, not after it — says the new thing.

How the cases are driven
------------------------
Every case goes through the **mounted application** over an ASGI
transport: a request, never a direct call into ``routes.scheduler``.
The concurrency is real concurrency — the requests are in flight at the
same time, and the case can see it, because the thread pool's borrowed
token count is the number of requests that are inside the route right
now.

The clock is a **fake one** (``routes.scheduler._now``), so "the TTL has
passed" is a fact the case states rather than a fact it waits for: no
case in this file sleeps to prove that time passed.

The engine is a **double** whose ``snapshot()`` counts how many times it
was asked and can be made to block, so the window in which a second
request would have computed the same document again is a window the case
opens on purpose.

Why this directory has no ``__init__.py``
-----------------------------------------
The production package is called ``plan_scheduler``, and so is this
directory.  An ``__init__.py`` here would make pytest import this
directory as the **top-level** package ``plan_scheduler`` — and the name
would then mean two things at once, with the winner decided by the order
the files happen to be imported in.  See
``test_scheduler_state_api.py`` in this directory for the whole account.
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import anyio
import httpx
import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[3]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import server  # noqa: E402
from plan_scheduler.capacity import CAPACITY_OVERRIDE_KEY  # noqa: E402
from plan_scheduler.snapshot import build  # noqa: E402
from routes import scheduler as _routes_scheduler  # noqa: E402


#: The endpoint under test — the one the panel polls.
STATE_PATH = "/api/scheduler/state"

#: The operator's capacity knob — the write the freshness case uses.
CAPACITY_PATH = "/api/scheduler/capacity"

#: How many requests arrive together in the concurrency cases.  Enough to
#: be a crowd, few enough that the thread pool (40 tokens) is never the
#: thing under test.
CONCURRENT_REQUESTS = 12


# ---------------------------------------------------------------------------
# The double
# ---------------------------------------------------------------------------


class _FakeStore:
    """The engine's own store, as the capacity write sees it.

    The write goes through the engine — the route opens no database of
    its own — so the double needs a store that can be written on.
    """

    def __init__(self, engine: "_FakeEngine") -> None:
        self._engine = engine

    def set_setting(self, conn: Any, key: str, value: str) -> None:
        self._engine.settings[key] = value

    def delete_setting(self, conn: Any, key: str) -> None:
        self._engine.settings.pop(key, None)


class _FakeEngine:
    """The engine's read side, with a state the case chooses.

    The production engine answers ``snapshot()`` with the read model
    assembled by :func:`plan_scheduler.snapshot.build`.  This one does
    the same thing with a state the case writes, and it counts how many
    times it was asked — the number the concurrency cases are about.

    ``gate`` is what opens the window: while it is set and not released,
    ``snapshot()`` blocks, so a second request that was going to compute
    the same document again is caught in the act.
    """

    enabled = True

    def __init__(self, capacity: int = 4) -> None:
        self.capacity = capacity
        self.settings: Dict[str, str] = {}
        self.gate: Optional[threading.Event] = None
        self.entered = threading.Event()
        self._lock = threading.Lock()
        self._calls = 0
        self._store = _FakeStore(self)
        self._conn = object()

    # -- the read side ----------------------------------------------------

    @property
    def snapshot_calls(self) -> int:
        """How many times the read model was built."""
        with self._lock:
            return self._calls

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            self._calls += 1
        self.entered.set()
        gate = self.gate
        if gate is not None:
            gate.wait(timeout=30.0)
        total, source = self._capacity_and_source()
        return build(
            {
                "capacity": total,
                "capacity_source": source,
                "used": 0,
                "queue": [],
                "running": [],
            }
        )

    # -- the write side ---------------------------------------------------

    def _capacity_and_source(self):
        raw = self.settings.get(CAPACITY_OVERRIDE_KEY)
        if raw is None:
            return (self.capacity, "config")
        return (int(raw), "override")


# ---------------------------------------------------------------------------
# The helpers
# ---------------------------------------------------------------------------


def _client() -> httpx.AsyncClient:
    """A client over the ASGI transport.

    ``httpx.ASGITransport`` is async-only, and the cases here need the
    requests to be in flight **at the same time** — which is the whole
    subject.  The client carries the two invariants the suite's own
    static gate requires of a self-built ASGI client: the base URL and
    the guard header.
    """
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=server.app),
        base_url="http://testserver",
        headers={"X-PDT-Request": "1"},
    )


async def _wait_for(predicate, *, timeout: float = 15.0) -> bool:
    """Wait until *predicate* is true — or give up and say so.

    The wait is for a **condition**, not for a duration: the cases below
    assert on what the application did, never on how long it took.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return False


def _borrowed_tokens() -> int:
    """How many thread-pool tokens are taken right now.

    A request that is inside the route holds one, so this number is the
    number of requests that are inside the route at this moment.
    """
    return anyio.to_thread.current_default_thread_limiter().borrowed_tokens


class _FakeClock:
    """A clock the case moves by hand.

    ``routes.scheduler`` reads the time through its own ``_now()``, so a
    case can say "the TTL has passed" instead of waiting for it.
    """

    def __init__(self, now: float = 1000.0) -> None:
        self._now = now

    def __call__(self) -> float:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += seconds


# ---------------------------------------------------------------------------
# The fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def isolated_cache():
    """The cache is empty before and after every case.

    The cache is module-level, so a case that leaves a document behind
    would hand it to the next one.
    """
    _routes_scheduler.invalidate_scheduler_state_cache()
    yield
    _routes_scheduler.invalidate_scheduler_state_cache()


@pytest.fixture
def engine(monkeypatch) -> _FakeEngine:
    """Put an engine on the application — and take it away afterwards.

    The handle is ``app.state.scheduler_engine``: the same one the
    lifespan hangs the engine on.  A new engine is a **new** cache key,
    so the next case never sees this one's document.
    """
    double = _FakeEngine()
    monkeypatch.setattr(
        server.app.state, "scheduler_engine", double, raising=False
    )
    return double


@pytest.fixture
def clock(monkeypatch) -> _FakeClock:
    """Put a clock the case moves by hand into the cache."""
    fake = _FakeClock()
    monkeypatch.setattr(_routes_scheduler, "_now", fake)
    return fake


# ---------------------------------------------------------------------------
# 1 — twelve requests, one read model
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_requests_build_the_read_model_once(engine):
    """Twelve requests that arrive together build the document **once**.

    The read model is expensive — it walks the plan table, reads every
    live plan's progress and parses the process ledger — and it is a
    function of the state.  Twelve requests that arrive together are one
    question asked twelve times, and the answer is one document.

    The window is opened on purpose: the engine blocks inside
    ``snapshot()`` until the case releases it, and the case waits until
    all twelve requests are inside the route before it releases anything.
    So the eleven that are not the first one really do arrive while the
    first one is still computing — the moment the pileup of 2026-12-18
    was made of.
    """
    engine.gate = threading.Event()

    async with _client() as client:
        tasks = [
            asyncio.create_task(client.get(STATE_PATH))
            for _ in range(CONCURRENT_REQUESTS)
        ]
        # Every request is inside the route: the route is synchronous, so
        # it runs in the thread pool, and a request that is inside it
        # holds one of the pool's tokens.
        assert await _wait_for(
            lambda: _borrowed_tokens() >= CONCURRENT_REQUESTS
        ), (
            "only {0} of {1} requests were inside the route at once — the "
            "case never opened the window it meant to open".format(
                _borrowed_tokens(), CONCURRENT_REQUESTS
            )
        )
        engine.gate.set()
        responses = await asyncio.gather(*tasks)

    assert [r.status_code for r in responses] == [200] * CONCURRENT_REQUESTS, (
        [r.status_code for r in responses]
    )
    assert engine.snapshot_calls == 1, (
        "the read model was built {0} times for {1} requests that arrived "
        "together; it is a function of the state, so it is built once".format(
            engine.snapshot_calls, CONCURRENT_REQUESTS
        )
    )
    bodies = [r.json() for r in responses]
    assert all(body == bodies[0] for body in bodies), (
        "the requests that waited were not handed the document the first "
        "one built"
    )


@pytest.mark.asyncio
async def test_a_second_request_after_the_first_is_served_from_the_cache(engine):
    """The second request inside the TTL does not build the document again.

    The panel polls every five seconds and the cache keeps the document
    for five seconds, so the second poll is answered out of the cache.
    """
    async with _client() as client:
        first = await client.get(STATE_PATH)
        second = await client.get(STATE_PATH)

    assert first.status_code == 200 and second.status_code == 200
    assert engine.snapshot_calls == 1, (
        "the read model was built {0} times for two requests inside the "
        "TTL".format(engine.snapshot_calls)
    )


# ---------------------------------------------------------------------------
# 2 — a stale document is handed out while a background thread rebuilds it
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_stale_document_is_handed_out_while_a_background_rebuild_runs(
    engine, clock
):
    """When the document has gone stale, it goes out **at once** — and one
    background thread rebuilds it.

    This is the shape the pileup had: a rebuild that takes longer than
    the poll period, and every poll that arrives in the meantime adding
    another request that computes the same thing.

    The rebuild therefore does **not** happen in the request that found
    the document stale.  The request hands out the document that is
    there — a document that is one poll period old is one the panel
    could not have told apart from a fresh one — and a thread of its own
    rebuilds the next one.  The request does not wait, and it does not
    hold a token of the thread pool while it waits: the panel polls
    every five seconds, and a rebuild that takes longer than that would
    otherwise pile up requests that are all waiting for the same answer.
    """
    # The first request builds the document.  The clock does not move, so
    # the document is fresh.
    async with _client() as client:
        await client.get(STATE_PATH)
    assert engine.snapshot_calls == 1

    # The TTL passes, and the engine's answer moves on: the rebuild must
    # produce a document that says something different.
    clock.advance(_routes_scheduler.SCHEDULER_STATE_CACHE_TTL_SECONDS + 1.0)
    engine.capacity = 9
    engine.gate = threading.Event()

    answered: Dict[int, httpx.Response] = {}

    async with _client() as client:

        async def one(index: int) -> None:
            answered[index] = await client.get(STATE_PATH)

        tasks = [
            asyncio.create_task(one(index))
            for index in range(CONCURRENT_REQUESTS)
        ]

        # Every request is answered — **while the rebuild is still
        # running**.  That is the whole point: the rebuild must not turn
        # into a queue of waiting requests.
        assert await _wait_for(
            lambda: len(answered) >= CONCURRENT_REQUESTS
        ), (
            "only {0} of {1} requests were answered while the rebuild was "
            "running; the stale document must be handed out without "
            "waiting for the new one".format(
                len(answered), CONCURRENT_REQUESTS
            )
        )

        stale = [response.json() for response in answered.values()]
        assert all(body["capacity"]["total"] == 4 for body in stale), (
            "a request that was answered during the rebuild was handed the "
            "new document; it must be handed the old one: {0}".format(
                [body["capacity"]["total"] for body in stale]
            )
        )
        assert engine.snapshot_calls == 2, (
            "the read model was built {0} times; one rebuild is "
            "enough".format(engine.snapshot_calls)
        )

        # The rebuild is still running: the requests did not wait for it.
        assert not engine.gate.is_set()
        engine.gate.set()
        await asyncio.gather(*tasks)

    # And the next request sees the document the rebuild produced.  The
    # rebuild runs in a thread of its own, so the case waits for the
    # answer it is after rather than for a duration.
    async with _client() as client:
        body: Dict[str, Any] = {}
        for _ in range(300):
            response = await client.get(STATE_PATH)
            body = response.json()
            if body["capacity"]["total"] == 9:
                break
            await asyncio.sleep(0.01)
    assert body["capacity"]["total"] == 9, (
        "the rebuild did not produce the new document: {0}".format(
            body["capacity"]["total"]
        )
    )


@pytest.mark.asyncio
async def test_ten_expired_requests_rebuild_the_read_model_once(engine, clock):
    """Ten requests that arrive together after the TTL rebuild it once.

    The rebuild is single-flight: the second request that finds the
    document stale does not start a second rebuild, and the nine after
    it do not either.  Ten rebuilds of the same document would be the
    pileup this cache exists to prevent.
    """
    async with _client() as client:
        await client.get(STATE_PATH)
    assert engine.snapshot_calls == 1

    clock.advance(_routes_scheduler.SCHEDULER_STATE_CACHE_TTL_SECONDS + 1.0)
    engine.gate = threading.Event()

    answered: Dict[int, httpx.Response] = {}

    async with _client() as client:

        async def one(index: int) -> None:
            answered[index] = await client.get(STATE_PATH)

        tasks = [
            asyncio.create_task(one(index))
            for index in range(10)
        ]
        assert await _wait_for(lambda: len(answered) >= 10)
        engine.gate.set()
        await asyncio.gather(*tasks)

    assert engine.snapshot_calls == 2, (
        "the read model was built {0} times for ten expired requests; it "
        "is a function of the state, so it is built once".format(
            engine.snapshot_calls
        )
    )


@pytest.mark.asyncio
async def test_a_state_that_moved_on_is_rebuilt_by_the_request_that_found_it(
    engine, clock, monkeypatch
):
    """A write is visible in the very next read — not one poll later.

    The rebuild of a **stale** document is left to a background thread,
    because the document that goes out is still a usable answer.  The
    rebuild of a document whose **state has moved on** is not: that
    document describes a state that is not there any more, and the write
    that moved the state on has to be visible in the very next read.

    So the request that finds the changed state rebuilds it itself, and
    the answer it hands out is the new one.
    """
    async with _client() as client:
        first = await client.get(STATE_PATH)
    assert first.json()["capacity"]["total"] == 4

    # The state moves on: the fingerprint the cache reads changes.
    state = {"fingerprint": ("before",)}
    monkeypatch.setattr(
        _routes_scheduler, "_state_fingerprint", lambda: state["fingerprint"]
    )
    engine.capacity = 9
    state["fingerprint"] = ("after",)

    async with _client() as client:
        response = await client.get(STATE_PATH)

    assert response.status_code == 200
    assert response.json()["capacity"]["total"] == 9, (
        "the request was answered with the document of the state before "
        "the write: {0}".format(response.json()["capacity"]["total"])
    )
    assert engine.snapshot_calls == 2, (
        "the read model was not rebuilt by the request that found the "
        "changed state: {0} builds".format(engine.snapshot_calls)
    )


# ---------------------------------------------------------------------------
# 3 — a write is visible to the next read
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_write_is_visible_to_the_next_read(engine):
    """A write drops the cached document, so the next read says the new thing.

    The capacity knob is a write the read model carries: the number in
    force and where it came from are two of the document's own facts.  So
    the write has to be visible **inside** the TTL, not after it — the
    panel must not keep drawing the capacity the operator has just
    changed.
    """
    async with _client() as client:
        before = await client.get(STATE_PATH)
        assert before.status_code == 200, before.text
        assert before.json()["capacity"]["total"] == 4, before.text
        assert before.json()["capacity"]["source"] == "config", before.text

        write = await client.post(CAPACITY_PATH, json={"total": 9})
        assert write.status_code == 200, write.text

        after = await client.get(STATE_PATH)

    assert after.status_code == 200, after.text
    assert after.json()["capacity"]["total"] == 9, (
        "the read after the write still says the old capacity: {0}".format(
            after.json()["capacity"]
        )
    )
    assert after.json()["capacity"]["source"] == "override", after.text


@pytest.mark.asyncio
async def test_the_partitions_are_cached_separately(engine):
    """``all``, ``plans`` and ``framework_fix`` are three documents.

    The partition is part of the cache key: a caller that asks for the
    ordinary partition must not be handed the framework-fix one, and
    neither of them may be handed the other's answer.
    """
    async with _client() as client:
        for kind in ("all", "plans", "framework_fix"):
            response = await client.get(STATE_PATH, params={"kind": kind})
            assert response.status_code == 200, response.text

    # Three partitions, three documents — and each of them was built.
    assert engine.snapshot_calls == 3, (
        "the three partitions were answered from {0} builds; they are "
        "three different documents".format(engine.snapshot_calls)
    )


@pytest.mark.asyncio
async def test_two_engines_never_share_a_document(monkeypatch):
    """A document built for one engine is never handed to another.

    The engine is part of the cache key: two applications — or two
    engines — must never be handed each other's read model.
    """
    first = _FakeEngine(capacity=4)
    second = _FakeEngine(capacity=9)
    monkeypatch.setattr(
        server.app.state, "scheduler_engine", first, raising=False
    )

    async with _client() as client:
        one = await client.get(STATE_PATH)
        monkeypatch.setattr(
            server.app.state, "scheduler_engine", second, raising=False
        )
        two = await client.get(STATE_PATH)

    assert one.json()["capacity"]["total"] == 4, one.text
    assert two.json()["capacity"]["total"] == 9, (
        "the second engine was handed the first engine's read model: "
        "{0}".format(two.json()["capacity"])
    )
    assert first.snapshot_calls == 1 and second.snapshot_calls == 1
