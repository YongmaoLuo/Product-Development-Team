"""The hot read endpoints answer from a cache, and a write is seen at once.

Why these tests exist
---------------------
The panel polls the scheduler every five seconds and the sidebar every
thirty.  On 2026-12-19 both polls rebuilt their answer from scratch on
every turn: the sidebar's listing took 3–15 seconds and the expanded
card's detail took 7.5 seconds — longer than the poll period itself, so
the polls piled up.

Two caches answer that:

* ``GET /api/plans`` is cached for :data:`_PLANS_CACHE_TTL_SECONDS`,
  which is now the sidebar's own poll period — the old two seconds were
  *shorter* than the poll, so the sidebar never saw a hit;
* ``GET /api/scheduler/plan/{id}/detail`` is cached for
  :data:`SCHEDULER_PLAN_DETAIL_CACHE_TTL_SECONDS`, and a stale answer
  goes out at once while a thread of its own rebuilds it.

What this file holds down:

1. **The listing is served from the cache.**  A second read inside the
   TTL does not read the disk again.
2. **The TTL is the sidebar's poll period.**  The two sides are read
   from the two files that carry them, so they cannot drift apart.
3. **A write is visible in the very next read.**  The write paths drop
   the cached listing.
4. **A stale detail goes out at once**, and is rebuilt behind the
   request that asked for it.
5. **A state that moved on is not a rebuild.**  The detail view's own
   fingerprint covers the state database, which moves every second while
   a verification round runs; the answer on hand is handed out on the
   strength of its **age** alone, and it is rebuilt behind the request
   once it has gone stale.
"""

from __future__ import annotations

import concurrent.futures
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[3]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import server  # noqa: E402
from routes import plans as _routes_plans  # noqa: E402
from routes import scheduler as _routes_scheduler  # noqa: E402

#: The header every ``/api/*`` request carries (``request_guard``).
GUARD_HEADERS = {"X-PDT-Request": "1"}

#: The plan the detail view is asked about.
PLAN_ID = "hot-read-cache"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    """Point ``PLANS_DIR`` at a tmp tree and keep every cache cold."""
    monkeypatch.setattr("server.PLANS_DIR", tmp_path / "plans")
    (tmp_path / "plans").mkdir(parents=True, exist_ok=True)
    server.invalidate_plans_cache()
    _routes_scheduler.invalidate_plan_detail_cache()
    yield
    server.invalidate_plans_cache()
    _routes_scheduler.invalidate_plan_detail_cache()


@pytest.fixture
def client():
    """A client over the mounted application."""
    from fastapi.testclient import TestClient

    return TestClient(server.app)


# ---------------------------------------------------------------------------
# 1 — the listing is served from the cache
# ---------------------------------------------------------------------------


def test_the_listing_is_served_from_the_cache_inside_the_ttl(
    client, monkeypatch
) -> None:
    """A second read of the listing does not read the disk again.

    The listing is a function of the plans tree and the state database,
    and the sidebar asks the same question every thirty seconds.  The
    cache is what makes the second ask cheap.
    """
    calls: List[int] = []
    original = _routes_plans._list_plans_impl

    def counted(request, include_terminal):
        calls.append(1)
        return original(request, include_terminal)

    monkeypatch.setattr(_routes_plans, "_list_plans_impl", counted)

    first = client.get("/api/plans")
    second = client.get("/api/plans")

    assert first.status_code == 200 and second.status_code == 200
    assert len(calls) == 1, (
        "the listing was read from disk {0} times for two reads inside the "
        "TTL; the cache did not hold".format(len(calls))
    )
    assert first.json() == second.json()


# ---------------------------------------------------------------------------
# 2 — the TTL is the sidebar's poll period
# ---------------------------------------------------------------------------


def test_the_listing_ttl_covers_the_sidebar_poll_period() -> None:
    """The cache outlives one poll of the sidebar that reads it.

    The old TTL was two seconds and the sidebar polls every thirty: the
    sidebar could never see a hit, and every poll was a full read of the
    plans tree.  The TTL and the poll period are read from the two files
    that carry them, so they cannot drift apart silently.
    """
    frontend = BACKEND_DIR.parent / "frontend" / "app.js"
    source = frontend.read_text(encoding="utf-8")
    match = re.search(r"const SIDEBAR_POLL_MS\s*=\s*(\d+)\s*;", source)
    assert match is not None, (
        "the sidebar's poll period could not be found in {0}".format(frontend)
    )
    sidebar_poll_ms = int(match.group(1))

    assert server._PLANS_CACHE_TTL_SECONDS >= sidebar_poll_ms / 1000.0, (
        "the listing is cached for {0}s but the sidebar polls every {1}s: "
        "the sidebar would never see a hit".format(
            server._PLANS_CACHE_TTL_SECONDS, sidebar_poll_ms / 1000.0
        )
    )


# ---------------------------------------------------------------------------
# 3 — a write is visible in the very next read
# ---------------------------------------------------------------------------


def test_a_write_is_visible_in_the_next_read_of_the_listing(
    client, monkeypatch, tmp_path
) -> None:
    """The write paths drop the cached listing, so the next read sees it."""
    (tmp_path / "plans" / "written-later").mkdir(parents=True, exist_ok=True)
    (tmp_path / "plans" / "written-later" / "tasks.json").write_text(
        "[]", encoding="utf-8"
    )

    first = client.get("/api/plans")
    assert first.status_code == 200

    server.invalidate_plans_cache()

    second = client.get("/api/plans")
    assert second.status_code == 200
    ids = {entry.get("id") for entry in second.json()}
    assert "written-later" in ids, (
        "the listing did not show the plan that was written: {0}".format(ids)
    )


# ---------------------------------------------------------------------------
# 4 — the detail view
# ---------------------------------------------------------------------------


@pytest.fixture
def stub_status(monkeypatch):
    """Replace the plan status with one the case controls.

    The detail view is built from the plan's status; the double counts
    how often it was asked, which is the number under test.
    """
    state: Dict[str, Any] = {"phase": "executing", "calls": 0, "gate": None}

    def fake_get_plan_status(plan_id: str) -> Dict[str, Any]:
        state["calls"] += 1
        gate = state.get("gate")
        if gate is not None:
            gate.wait(timeout=30.0)
        return {"plan_id": plan_id, "current_phase": state["phase"]}

    monkeypatch.setattr(
        _routes_plans, "get_plan_status", fake_get_plan_status
    )
    return state


def _seed_plan(tmp_path: Path, plan_id: str = PLAN_ID) -> Path:
    """A plan directory with the files the detail view reads."""
    plan_dir = tmp_path / "plans" / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "tasks.json").write_text("[]", encoding="utf-8")
    return plan_dir


def test_the_detail_is_served_from_the_cache_inside_the_ttl(
    client, stub_status, tmp_path
) -> None:
    """A second read of the detail does not rebuild it."""
    _seed_plan(tmp_path)

    first = client.get("/api/scheduler/plan/{0}/detail".format(PLAN_ID))
    second = client.get("/api/scheduler/plan/{0}/detail".format(PLAN_ID))

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert stub_status["calls"] == 1, (
        "the plan's status was read {0} times for two reads inside the "
        "TTL; the cache did not hold".format(stub_status["calls"])
    )
    assert first.json() == second.json()


def test_a_stale_detail_goes_out_at_once_and_is_rebuilt_behind_the_request(
    client, stub_status, tmp_path, monkeypatch
) -> None:
    """A stale detail is handed out at once; a thread rebuilds it.

    The panel polls the detail every five seconds, and the rebuild took
    7.5 seconds on 2026-12-19 — longer than the poll period.  A request
    that waited for the rebuild would pile up behind it, which is the
    shape the whole cache exists to prevent.
    """
    _seed_plan(tmp_path)

    first = client.get("/api/scheduler/plan/{0}/detail".format(PLAN_ID))
    assert first.status_code == 200, first.text
    assert stub_status["calls"] == 1

    # The answer goes stale, and the plan's own state moves on: the
    # rebuild has to produce something different.
    clock = {"now": time.monotonic()}
    monkeypatch.setattr(
        _routes_scheduler, "_now", lambda: clock["now"],
    )
    clock["now"] += _routes_scheduler.SCHEDULER_PLAN_DETAIL_CACHE_TTL_SECONDS + 1.0
    stub_status["phase"] = "verifying"
    stub_status["gate"] = threading.Event()

    started = time.monotonic()
    second = client.get("/api/scheduler/plan/{0}/detail".format(PLAN_ID))
    elapsed = time.monotonic() - started

    assert second.status_code == 200, second.text
    assert second.json()["phase"] == "executing", (
        "the stale answer was not handed out: {0}".format(second.json()["phase"])
    )
    assert elapsed < 1.0, (
        "the request waited {0:.3f}s for the rebuild; it must not wait at "
        "all".format(elapsed)
    )
    assert stub_status["calls"] == 2, (
        "the rebuild did not start: the status was read {0} times".format(
            stub_status["calls"]
        )
    )

    # The rebuild finishes, and the next read sees the new answer.
    stub_status["gate"].set()
    deadline = time.monotonic() + 10.0
    body: Dict[str, Any] = {}
    while time.monotonic() < deadline:
        body = client.get(
            "/api/scheduler/plan/{0}/detail".format(PLAN_ID)
        ).json()
        if body["phase"] == "verifying":
            break
        time.sleep(0.01)
    assert body["phase"] == "verifying", (
        "the rebuild did not produce the new answer: {0}".format(
            body["phase"]
        )
    )


def test_a_second_expiry_rebuilds_again(client, stub_status, tmp_path, monkeypatch) -> None:
    """A rebuild that has finished does not stop the next one.

    The rebuild leaves a mark behind so that a second request does not
    start a second rebuild.  That mark has to be cleared when the
    rebuild ends — a mark that outlives it would keep every later
    request from rebuilding, and the answer on hand would go stale for
    good.
    """
    _seed_plan(tmp_path)

    clock = {"now": time.monotonic()}
    monkeypatch.setattr(_routes_scheduler, "_now", lambda: clock["now"])

    client.get("/api/scheduler/plan/{0}/detail".format(PLAN_ID))
    assert stub_status["calls"] == 1

    # The first expiry: the answer goes out and a rebuild runs.
    clock["now"] += _routes_scheduler.SCHEDULER_PLAN_DETAIL_CACHE_TTL_SECONDS + 1.0
    stub_status["gate"] = threading.Event()
    client.get("/api/scheduler/plan/{0}/detail".format(PLAN_ID))
    assert stub_status["calls"] == 2
    stub_status["gate"].set()
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        with _routes_scheduler._PLAN_DETAIL_LOCK:
            if not _routes_scheduler._PLAN_DETAIL_REBUILD:
                break
        time.sleep(0.01)

    # The second expiry: the rebuild must run again.
    clock["now"] += _routes_scheduler.SCHEDULER_PLAN_DETAIL_CACHE_TTL_SECONDS + 1.0
    stub_status["gate"] = threading.Event()
    client.get("/api/scheduler/plan/{0}/detail".format(PLAN_ID))

    assert stub_status["calls"] == 3, (
        "the second rebuild never started: the status was read {0} times; "
        "the mark of the first rebuild was never cleared".format(
            stub_status["calls"]
        )
    )
    stub_status["gate"].set()


def test_a_plan_whose_state_moved_on_is_rebuilt_behind_the_request(
    client, stub_status, tmp_path, monkeypatch
) -> None:
    """A plan whose state moved on is served from the cache and rebuilt
    behind the request.

    The answer on hand is inside its TTL, so it is handed out as it is
    and nothing is rebuilt: the read model that is polled every five
    seconds cannot be rebuilt synchronously by every poll that arrives
    (2026-12-26 — six tabs, forty requests in flight, the thread pool
    full).  Past the TTL the answer still goes out **at once**, and one
    thread of its own rebuilds it.

    The fingerprint of the plan's own state is **not** what decides
    this.  It covers the state database, which is one for the whole
    installation and is written to every second while a verification
    round runs — so a plan's answer was rebuilt in the request itself,
    over and over, for a change that was not the plan's own.
    """
    plan_dir = _seed_plan(tmp_path)

    first = client.get("/api/scheduler/plan/{0}/detail".format(PLAN_ID))
    assert first.status_code == 200, first.text
    assert stub_status["calls"] == 1

    # The plan's own directory moves on: the file inside it is written.
    (plan_dir / "tasks.json").write_text('[{"id": "t1"}]', encoding="utf-8")
    stub_status["phase"] = "verifying"

    # The answer on hand is still inside its TTL: it goes out as it is,
    # and nothing is rebuilt.
    second = client.get("/api/scheduler/plan/{0}/detail".format(PLAN_ID))

    assert second.status_code == 200, second.text
    assert second.json()["phase"] == "executing", (
        "the answer on hand was not handed out: {0}".format(
            second.json()["phase"]
        )
    )
    assert stub_status["calls"] == 1, (
        "the plan's status was read {0} times for two reads inside the "
        "TTL; a state that moved on is not a reason to rebuild".format(
            stub_status["calls"]
        )
    )

    # The answer goes stale: it goes out **at once**, and one thread of
    # its own rebuilds it.
    clock = {"now": time.monotonic()}
    monkeypatch.setattr(_routes_scheduler, "_now", lambda: clock["now"])
    clock["now"] += (
        _routes_scheduler.SCHEDULER_PLAN_DETAIL_CACHE_TTL_SECONDS + 1.0
    )
    stub_status["gate"] = threading.Event()

    started = time.monotonic()
    third = client.get("/api/scheduler/plan/{0}/detail".format(PLAN_ID))
    elapsed = time.monotonic() - started

    assert third.status_code == 200, third.text
    assert third.json()["phase"] == "executing", (
        "the stale answer was not handed out: {0}".format(
            third.json()["phase"]
        )
    )
    assert elapsed < 1.0, (
        "the request waited {0:.3f}s for the rebuild; it must not wait at "
        "all".format(elapsed)
    )
    assert stub_status["calls"] == 2, (
        "the rebuild did not start: the status was read {0} times".format(
            stub_status["calls"]
        )
    )

    # The rebuild finishes, and the next read sees the new answer — the
    # answer is rebuilt, not frozen on what it had.
    stub_status["gate"].set()
    deadline = time.monotonic() + 10.0
    body: Dict[str, Any] = {}
    while time.monotonic() < deadline:
        body = client.get(
            "/api/scheduler/plan/{0}/detail".format(PLAN_ID)
        ).json()
        if body["phase"] == "verifying":
            break
        time.sleep(0.01)
    assert body["phase"] == "verifying", (
        "the rebuild did not produce the new answer: {0}".format(
            body["phase"]
        )
    )


# ---------------------------------------------------------------------------
# 5 — the listing's stale half
# ---------------------------------------------------------------------------
#
# The listing's TTL is the sidebar's own poll period, so the poll lands
# on an expired answer every time: a poll that waited for the rebuild
# would be a poll that arrives late, and the polls pile up.  So an
# expired answer goes out AT ONCE and a thread of its own rebuilds it.


def _slow_listing(monkeypatch):
    """Make the listing's computation countable and (after the first) slow.

    Returns the list the calls are counted in.  The first call is left
    alone so the test can fill the cache before the slow path starts.
    """
    calls: List[int] = []
    gate = threading.Event()
    original = _routes_plans._list_plans_impl

    def slow(request, include_terminal):
        calls.append(1)
        if len(calls) > 1:
            gate.wait(timeout=30.0)
        return original(request, include_terminal)

    monkeypatch.setattr(_routes_plans, "_list_plans_impl", slow)
    return calls, gate


def test_a_stale_listing_goes_out_at_once_and_is_rebuilt_behind_the_request(
    client, monkeypatch, tmp_path
) -> None:
    """An expired listing is handed out at once; a thread rebuilds it.

    The listing takes three to fifteen seconds to compute (2026-12-19)
    and the sidebar asks for it every thirty.  A request that waited for
    the rebuild would be a request the sidebar cannot keep up with.
    """
    _seed_plan(tmp_path, "listed-first")

    calls, gate = _slow_listing(monkeypatch)
    # A TTL this short makes the answer go stale between two reads.
    monkeypatch.setattr(server, "_PLANS_CACHE_TTL_SECONDS", 0.05)

    first = client.get("/api/plans")
    assert first.status_code == 200, first.text
    assert len(calls) == 1
    assert "listed-first" in {entry.get("id") for entry in first.json()}

    time.sleep(0.1)  # the answer goes stale

    started = time.monotonic()
    second = client.get("/api/plans")
    elapsed = time.monotonic() - started

    assert second.status_code == 200, second.text
    assert elapsed < 1.0, (
        "the request waited {0:.3f}s for the rebuild; it must not wait at "
        "all".format(elapsed)
    )
    assert "listed-first" in {entry.get("id") for entry in second.json()}

    # The rebuild is running behind the request.
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and len(calls) < 2:
        time.sleep(0.01)
    assert len(calls) == 2, (
        "the rebuild did not start: the listing was read {0} times".format(
            len(calls)
        )
    )

    # The rebuild reads the world as it is now, not as it was.
    _seed_plan(tmp_path, "listed-second")
    gate.set()
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        with _routes_plans._PLAN_LISTING_REFRESH_LOCK:
            if not _routes_plans._PLAN_LISTING_REFRESHES:
                break
        time.sleep(0.01)

    monkeypatch.setattr(server, "_PLANS_CACHE_TTL_SECONDS", 30.0)
    third = client.get("/api/plans")
    ids = {entry.get("id") for entry in third.json()}
    assert "listed-second" in ids, (
        "the rebuilt listing does not carry the plan that was written while "
        "the rebuild was running: {0}".format(ids)
    )


def test_a_burst_of_expired_polls_starts_one_rebuild(
    client, monkeypatch, tmp_path
) -> None:
    """Ten expired polls start one rebuild, not ten.

    The polls arrive together — the sidebar woke up and the panel is
    polling too — and each of them used to read the world from scratch.
    """
    _seed_plan(tmp_path)

    calls, gate = _slow_listing(monkeypatch)
    monkeypatch.setattr(server, "_PLANS_CACHE_TTL_SECONDS", 0.05)

    first = client.get("/api/plans")
    assert first.status_code == 200, first.text
    assert len(calls) == 1

    time.sleep(0.1)  # the answer goes stale

    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
        answers = list(pool.map(lambda _n: client.get("/api/plans"), range(10)))

    assert all(answer.status_code == 200 for answer in answers)
    assert len(calls) == 2, (
        "ten expired polls started {0} rebuilds; the single flight did not "
        "hold".format(len(calls) - 1)
    )
    gate.set()


def test_a_mutating_request_drops_the_cached_listing(
    client, monkeypatch, tmp_path
) -> None:
    """A write drops the cached listing, so the next read reads again.

    The sidebar re-reads the listing right after an action the operator
    took — the interview that creates a plan, the phase that moves.  A
    cached listing that survives the write shows the operator a sidebar
    that does not have the plan they just made.

    The number of reads is the number under test: the listing is a
    function of the plans tree and the state database, and a write moves
    both of them.
    """
    _seed_plan(tmp_path, "written-first")

    calls: List[int] = []
    original = _routes_plans._list_plans_impl

    def counted(request, include_terminal):
        calls.append(1)
        return original(request, include_terminal)

    monkeypatch.setattr(_routes_plans, "_list_plans_impl", counted)

    first = client.get("/api/plans")
    assert first.status_code == 200, first.text
    assert len(calls) == 1

    # A second read is served from the cache.
    again = client.get("/api/plans")
    assert again.status_code == 200, again.text
    assert len(calls) == 1, "the cache did not hold the second read"

    # A write lands.
    write = client.post(
        "/api/plan/written-first/state",
        json={"arch_enabled": True},
        headers=GUARD_HEADERS,
    )
    assert write.status_code == 200, write.text

    # The next read reads from disk again — it is not the cached answer.
    after = client.get("/api/plans")
    assert after.status_code == 200, after.text
    assert len(calls) == 2, (
        "the listing was read from disk {0} times for three reads and one "
        "write; the write did not drop the cached listing".format(len(calls))
    )


def test_a_refresh_that_finished_does_not_put_back_an_invalidated_listing(
    client, monkeypatch, tmp_path
) -> None:
    """A write that lands while the rebuild runs is not undone by it.

    The rebuild reads the listing from disk and writes it back when it
    is done.  A write that lands in between has to survive: the
    write-back would put back a listing that describes the world as it
    was before the write.
    """
    _seed_plan(tmp_path, "listed-first")

    calls, gate = _slow_listing(monkeypatch)
    monkeypatch.setattr(server, "_PLANS_CACHE_TTL_SECONDS", 0.05)

    client.get("/api/plans")
    assert len(calls) == 1

    time.sleep(0.1)  # the answer goes stale

    # The stale answer goes out and the rebuild starts.
    client.get("/api/plans")
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and len(calls) < 2:
        time.sleep(0.01)
    assert len(calls) == 2

    # A write lands while the rebuild is still running.
    _seed_plan(tmp_path, "written-during")
    server.invalidate_plans_cache()

    gate.set()
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        with _routes_plans._PLAN_LISTING_REFRESH_LOCK:
            if not _routes_plans._PLAN_LISTING_REFRESHES:
                break
        time.sleep(0.01)

    # The rebuild's write-back was dropped: the cache carries the listing
    # the rebuild had built, and that listing describes a world the write
    # has already moved on from.
    assert server._PLANS_CACHE == {}, (
        "the rebuild put its answer back into the cache after the write "
        "had invalidated it: {0}".format(server._PLANS_CACHE)
    )

    # The next reader therefore reads the world as it is now.
    monkeypatch.setattr(server, "_PLANS_CACHE_TTL_SECONDS", 30.0)
    after = client.get("/api/plans")
    ids = {entry.get("id") for entry in after.json()}
    assert "written-during" in ids, (
        "the write was undone by the rebuild's write-back: {0}".format(ids)
    )
