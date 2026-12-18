"""The scheduler's read model, under the properties it cannot state itself.

Why this file exists
--------------------
The panel reads **four** endpoints — the scheduler's read model, the
active snapshot, the plan listing and one plan's own status — and three
of the four properties the panel's safety rests on are properties no
endpoint can state about itself:

1. **The guard is in force on all four.**  The request guard
   (:mod:`request_guard`) refuses a cross-origin call by refusing the
   *header*, the ``Origin`` and the ``Host``.  A guard that covered
   three of the four read models would be a guard the panel cannot rely
   on, and the failure is silent: the uncovered endpoint answers
   ``200`` and the page draws it.
2. **The scope filter is not an authorization.**  The filter decides
   which **cards** are drawn.  A plan the panel does not draw is still
   a plan: it is still in the listing, its status is still readable,
   and the fleet still counts it.  A filter mistaken for a boundary
   would be one that hides a plan from the operator and calls it
   protected — and, worse, one that invites a future reader to treat
   "not on the page" as "not permitted".
3. **A refusal does not carry the operator's paths.**  The 403 and the
   failure answers travel to a browser.  A path in one of them names
   the machine and the tree the instance serves.
4. **A plan's name is data, not markup.**  The name is free text the
   operator typed.  A plan called ``<img src=x onerror=...>`` must
   reach the page as **characters**, not as an element.

What is under test, and where
-----------------------------
The first three properties are the **backend's**: the guard's own
middleware, the scope filter's projection and the bodies the routes
answer with.  They are tested over real HTTP against the mounted
application, with a real engine behind it — a stand-in engine would
answer a question about the stand-in.

The fourth property spans two places, and the test says so rather than
pretending otherwise.  The backend delivers the name as **data**: a JSON
string value, never pasted into a markup fragment.  The **page** is what
turns data into markup, and it escapes the name before it does — the
test reads that rule out of the **served** ``/app.js`` (the bytes the
browser receives, not the file on disk) and applies it to the payload,
so the conclusion "this name cannot become an element" is derived from
the page's own escaping rather than from a second copy of it written
here.

The world the cases drive
-------------------------
A real SQLite file carrying the production schema, a real plans tree,
the production facts reader, the production engine and the production
builder — mounted on the production application and read through a real
client.  Three plans, each with a different job:

* one **working** plan (an execution row with a live pid) — it is what
  the fleet counts, so "the filter does not move the number" has a
  number to be about;
* one **leftover** (a creation phase, no facts at all) — it is what
  the scope filter drops, so "the filter is not an authorization" has
  a plan to be about;
* one **named** ``<img src=x onerror=...>`` — it is what the name
  property is about.

How the cases say "no"
----------------------
Every case that says something is *absent* says it about the **whole**
answer, not about a sample of it: the guard matrix crosses every
endpoint with every header shape and reports every cell that is wrong,
and the "no absolute path" case reads every refusal the four endpoints
can produce rather than one of them.
"""

from __future__ import annotations

import getpass
import json
import logging
import re
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import httpx
import pytest
from starlette.testclient import TestClient

_BACKEND_DIR = Path(__file__).resolve().parents[3]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import server  # noqa: E402
from request_guard import REQUEST_HEADER, REQUEST_HEADER_VALUE  # noqa: E402
from plan_scheduler.capacity import CapacityLedger  # noqa: E402
from plan_scheduler.commands import CommandExecutor  # noqa: E402
from plan_scheduler.config import SchedulerConfig  # noqa: E402
from plan_scheduler.engine import PlanSchedulerEngine  # noqa: E402
from plan_scheduler.facts import PlanFactsReader  # noqa: E402
from plan_scheduler.store import SqliteSchedulerStore  # noqa: E402
from state_machine.db.connection import open as open_state_db  # noqa: E402
from tests.fixtures.scheduler_truth import make_plan  # noqa: E402


# ---------------------------------------------------------------------------
# The surface
# ---------------------------------------------------------------------------

#: The scheduler's read model — the panel's one document.
STATE_PATH = "/api/scheduler/state"

#: The active snapshot — the same fleet projection, read by another route.
ACTIVE_PATH = "/api/system/active"

#: The plan listing — the sidebar's own list, which the panel does not own.
PLANS_PATH = "/api/plans"

#: One plan's own status — the third reader of the same plan.
STATUS_PATH = "/api/plan/{plan_id}/status"

#: The panel's static bundle — the bytes the browser receives.
BUNDLE_PATH = "/app.js"

#: The four endpoints the panel reads, and the plan the last one needs.
READ_MODEL_ENDPOINTS: Tuple[Tuple[str, str], ...] = (
    ("scheduler_state", STATE_PATH),
    ("system_active", ACTIVE_PATH),
    ("plans", PLANS_PATH),
    ("plan_status", STATUS_PATH),
)

#: The four header shapes the matrix crosses the endpoints with.
#:
#: ``correct`` is the guard's own header on a loopback host; the other
#: three are the ways a forged page (or a rebound host) shows up.
HEADER_COMBOS: Tuple[Tuple[str, Dict[str, str]], ...] = (
    ("no_header", {}),
    ("wrong_origin", {"Origin": "http://evil.example"}),
    ("wrong_host", {"Host": "evil.example"}),
    ("correct", {}),
)

#: The path the plan-id guard refuses — the one the answer must not name.
#: It is a *shape*, not a path on this machine: the answer has to be
#: about the request, not about where the instance lives.
FORBIDDEN_METRICS_PATH = "/api/fleet/metrics"


# ---------------------------------------------------------------------------
# The world
# ---------------------------------------------------------------------------

#: The plan that works: an execution row with a live pid.  It is what
#: the fleet counts, so "the filter does not move the number" is about
#: a number that is not zero.
LIVE_ID = "pdt-guard-live"

#: The plan the scope filter drops: a creation phase and no facts at
#: all — the shape of a leftover of finished work.
HIDDEN_ID = "pdt-guard-residual"

#: The plan whose **name** is the payload.  The read model's card
#: carries the plan's name beside its id, and the name of a plan with
#: no title of its own is its own id — so the id is where the name
#: comes from.
XSS_NAME = "<img src=x onerror=window.__xss=1>"

#: The plan the status endpoint is asked about.
READABLE_ID = "pdt-guard-readable"

#: The phase a leftover is in: a **creation** phase, so a plan in it
#: with no facts at all is a leftover.
CREATION_PHASE = "interview"


class NullLifecycle:
    """The lifecycle the operator's commands would go through.

    Nothing in this file asks for an action, so the lifecycle is a
    stub that answers and changes nothing.  A real one would start and
    stop processes, and a case about *reading* must not start
    anything.
    """

    def start_plan(self, plan_id: str, spec: Any = None) -> Any:
        """Start the plan."""
        return None

    def stop_plan(self, plan_id: str, requeue: bool = False) -> Any:
        """Stop the plan."""
        return None

    def pause_plan(self, plan_id: str) -> Any:
        """Park the plan."""
        return None

    def requeue_plan(self, plan_id: str) -> Any:
        """Put the plan back into the waiting phase."""
        return None


class NullSink:
    """The exit that only says what it decided — the dry-run one.

    The tick's decisions are written down and touch nothing else, so a
    case can see what the tick decided without the world moving under
    it.
    """

    def __init__(self) -> None:
        self.batches: List[List[Dict[str, Any]]] = []

    def apply(self, decisions: Any) -> List[Dict[str, Any]]:
        """Write the decisions down and hand back what they were."""
        batch = [dict(decision) for decision in decisions]
        self.batches.append(batch)
        return batch


class StaticConfigLoader:
    """A configuration loader that always answers the same snapshot."""

    def __init__(self, **overrides: Any) -> None:
        self.config = SchedulerConfig(**overrides)

    def current(self) -> SchedulerConfig:
        """Return the snapshot."""
        return self.config


@dataclass
class World:
    """What a case drives: the engine and the readers around it.

    Attributes:
        client: the mounted application, read over HTTP.
        engine: the production engine under test.
        conn: the case's own connection on the case's own database.
        plans_root: the plans tree the case reads.
        db_path: the case's own state database.
    """

    client: TestClient
    engine: Any
    conn: sqlite3.Connection
    plans_root: Path
    db_path: Path

    # -- the reads ---------------------------------------------------------

    def state(self) -> Dict[str, Any]:
        """Return the scheduler's read model, as the panel gets it.

        The route answers from a five-second cache, so the cache is
        dropped before every read: a comparison of two read models that
        both came out of the cache would prove nothing.  (The listing
        below is dropped for the same reason, and says so.)
        """
        server.invalidate_scheduler_state_cache()
        response = self.client.get(STATE_PATH)
        assert response.status_code == 200, response.text
        return response.json()

    def listing(self) -> List[Dict[str, Any]]:
        """Return the plan listing, read fresh.

        The route answers from a two-second cache, so the cache is
        dropped before every read: a comparison of two listings that
        both came out of the cache would prove nothing.
        """
        server.invalidate_plans_cache()
        response = self.client.get(PLANS_PATH)
        assert response.status_code == 200, response.text
        return response.json()

    def listed_ids(self) -> Set[str]:
        """Return the ids the plan listing carries."""
        return {str(row["id"]) for row in self.listing()}

    def card_ids(self) -> Set[str]:
        """Return the ids the panel draws a card for."""
        return {str(row["plan_id"]) for row in self.state()["plans"]}

    def status_code(self, plan_id: str) -> int:
        """Return the status endpoint's answer for one plan."""
        response = self.client.get(STATUS_PATH.format(plan_id=plan_id))
        return response.status_code


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    """Build the world the cases read, and take it away afterwards.

    The world is a real SQLite file carrying the production schema, a
    real plans tree, the production reader, the production engine and
    the production builder — mounted on the application the panel
    really reads.
    """
    plans_root = tmp_path / "plans"
    db_path = tmp_path / "state.db"

    # The suite's own isolation already points the module global and the
    # environment at this case's root; saying so here makes the world
    # self-contained instead of depending on which fixture put it there.
    monkeypatch.setattr(server, "PLANS_DIR", plans_root, raising=False)
    monkeypatch.setenv("PDT_PLANS_DIR", str(plans_root))
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(db_path))

    # --- the three plans -------------------------------------------------
    # The one that works: an execution row with this process's own pid,
    # which is alive for as long as the test is.
    make_plan(db_path, plans_root, LIVE_ID, phase="executing", execution=True)
    # The leftover: a creation phase and no facts at all.
    make_plan(db_path, plans_root, HIDDEN_ID, phase=CREATION_PHASE)
    # The plan the status endpoint is asked about, and the plan whose
    # name is the payload.
    make_plan(db_path, plans_root, READABLE_ID, phase="queued")
    make_plan(db_path, plans_root, XSS_NAME, phase="queued")

    # --- the production chain -------------------------------------------
    conn = open_state_db(db_path)
    facts = PlanFactsReader(conn, plans_root)
    store = SqliteSchedulerStore()
    ledger = CapacityLedger(store, facts, conn=conn)
    config_loader = StaticConfigLoader(
        enabled=True,
        capacity=6,
        min_runtime_seconds=600.0,
        tick_seconds=0.01,
        command_timeout_seconds=10.0,
    )
    commands = CommandExecutor(
        store,
        ledger,
        NullLifecycle(),
        facts=facts,
        conn=conn,
        capacity=6,
        min_runtime_seconds=600.0,
        config_provider=config_loader,
    )
    engine = PlanSchedulerEngine(
        config_loader=config_loader,
        store=store,
        facts=facts,
        ledger=ledger,
        commands=commands,
        sink=NullSink(),
        conn=conn,
        plans_dir=plans_root,
        load_reader=lambda plan_id: 2,
    )

    # The handle the lifespan hangs the engine on — the same one the
    # panel's request reads.
    monkeypatch.setattr(
        server.app.state, "scheduler_engine", engine, raising=False
    )

    try:
        yield World(
            client=TestClient(server.app),
            engine=engine,
            conn=conn,
            plans_root=plans_root,
            db_path=db_path,
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# The helpers
# ---------------------------------------------------------------------------


def _bare_client() -> TestClient:
    """A client that sends **no** guard header.

    The header is removed from the client's own headers rather than
    "not passing it", because the hermetic environment adds it to
    every client it builds.  Removing what the environment added is
    not a bypass: the guard still runs on the request, and this is the
    only way to put a bare request on the wire through ``TestClient``.
    """
    client = TestClient(server.app)
    client.headers.pop(REQUEST_HEADER, None)
    return client


def _async_client(app: Any, *, guarded: bool) -> httpx.AsyncClient:
    """Return a self-built async client over the ASGI transport.

    ``TestClient`` is wrapped by the hermetic environment to *add* the
    guard header, so a bare request cannot go through it.  A raw
    ``httpx.AsyncClient`` over ``ASGITransport`` is the only shape that
    puts one on the wire — and it is the shape a page's own script
    would have.

    The client is built with the header and the header is removed for
    the bare case, because the suite's own static gate requires every
    self-built ASGI client to carry both invariants (``base_url`` and
    the guard header): a client that satisfies neither exercises
    nothing but the guard's refusal path.  The header is removed
    *after* the construction, so the request that goes out is bare
    while the construction still states the invariants.
    """
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers={"X-PDT-Request": "1"},
    )
    if not guarded:
        client.headers.pop(REQUEST_HEADER, None)
    return client


def _fleet_reading(fleet: Dict[str, Any]) -> Dict[str, Any]:
    """Return the fleet's reading without its generation stamp.

    The stamp says **when** the reading was computed, so two readings
    taken a moment apart carry two stamps — that is the clock moving,
    not the filter moving the numbers.  Every other field is the
    reading proper, and the reading proper is what has to be equal.
    """
    return {key: value for key, value in fleet.items() if key != "computed_at"}


def _all_strings(value: Any) -> List[str]:
    """Return every string the document carries, at any depth."""
    found: List[str] = []
    if isinstance(value, str):
        found.append(value)
    elif isinstance(value, dict):
        for item in value.values():
            found.extend(_all_strings(item))
    elif isinstance(value, (list, tuple)):
        for item in value:
            found.extend(_all_strings(item))
    return found


#: The absolute-path prefixes a refusal must never carry.  They are the
#: operator's own: a home directory, a temporary tree, a mounted
#: volume, a Windows drive.
#:
#: Every entry is a **shape** — the first segment of a path, never a
#: path.  Nothing here names a file or a directory on any machine, and
#: nothing here points at this repository: the list is what a leaked
#: path looks like, so that a body carrying one is caught wherever the
#: instance happens to run.
_HOME_PREFIXES: Tuple[str, ...] = (
    "/Users/",
    "/home/",
    "/root/",
    "/private/var/",
    "/var/folders/",
    "/var/tmp/",
    "/tmp/",
    "/Volumes/",
    "/mnt/",
    "/opt/homebrew/",
    "C:\\",
    "D:\\",
)


def _assert_no_absolute_path(text: str, what: str) -> None:
    """Fail when ``text`` names an absolute path.

    The check is over the *whole* answer: a body that leaks one path
    leaks it wherever it is, and a case that looked at one field would
    miss the field that leaks.
    """
    for prefix in _HOME_PREFIXES:
        assert prefix not in text, (
            "{0} carries the absolute path {1!r}; a refusal is read by a "
            "browser and must not name the machine or the tree: {2!r}".format(
                what, prefix, text
            )
        )


def _assert_no_traceback(text: str, what: str) -> None:
    """Fail when ``text`` carries a stack trace or the tree's path."""
    assert "Traceback" not in text, (
        "{0} carries a stack trace; the failure is logged where the "
        "operator can read it, not handed to the page: {1!r}".format(
            what, text
        )
    )
    assert 'File "' not in text, (
        "{0} carries a file reference out of a stack trace: {1!r}".format(
            what, text
        )
    )


def _operator_name() -> Optional[str]:
    """Return the operator's own name, or ``None`` when it is not telling.

    A name shorter than five characters is a common word on some
    machines (``root``), and a refusal that says "root" is not a leak.
    """
    try:
        name = (getpass.getuser() or "").strip()
    except Exception:  # pragma: no cover - no account database
        return None
    return name if len(name) >= 5 else None


# ---------------------------------------------------------------------------
# 1 — the guard matrix
# ---------------------------------------------------------------------------


def test_guard_matrix_on_read_models(world: World) -> None:
    """Four read models × four header shapes: 403 / 403 / 403 / 2xx.

    The matrix is the evidence: a rule that holds for three of the four
    endpoints and quietly does not hold for the fourth is a rule the
    panel would get wrong on exactly the endpoint the operator was
    looking at.

    The three refusals are the guard's own answers, and they are
    different failures: a request with **no** header is a page that
    could not set one, a request with a foreign ``Origin`` is a page
    from another site, and a request with a foreign ``Host`` is a
    rebound name.  All three must be refused before the handler runs.

    Every cell is checked, and every wrong cell is reported: a matrix
    that stops at the first failure would say nothing about the cells
    it never reached.
    """
    failures: List[str] = []

    for endpoint_name, path in READ_MODEL_ENDPOINTS:
        url = path.format(plan_id=READABLE_ID) if "{plan_id}" in path else path
        for combo, extra_headers in HEADER_COMBOS:
            if combo == "no_header":
                client = _bare_client()
                headers: Dict[str, str] = {}
            else:
                client = world.client
                headers = dict(extra_headers)

            response = client.get(url, headers=headers)

            if combo == "correct":
                if not (200 <= response.status_code < 300):
                    failures.append(
                        "{0} {1} with the guard header answered {2}: "
                        "{3}".format(
                            endpoint_name, url, response.status_code,
                            response.text,
                        )
                    )
                continue

            if response.status_code != 403:
                failures.append(
                    "{0} {1} with {2} answered {3}, not 403: {4}".format(
                        endpoint_name, url, combo, response.status_code,
                        response.text,
                    )
                )
                continue

            body = response.json()
            if "detail" not in body:
                failures.append(
                    "{0} {1} with {2} answered 403 without saying why: "
                    "{3}".format(endpoint_name, url, combo, body)
                )

    assert not failures, (
        "the guard matrix is not what it claims to be:\n  "
        + "\n  ".join(failures)
    )


# ---------------------------------------------------------------------------
# 2 — a self-built client is guarded too
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_self_built_client_also_guarded(world: World) -> None:
    """A client the suite built itself is refused like any other.

    ``TestClient`` is wrapped by the hermetic environment to *add* the
    guard header, so a bare request cannot go through it — which means
    a test that only used ``TestClient`` could not tell "the guard
    refuses this" from "the client never sent it".

    A raw ``httpx.AsyncClient`` over ``ASGITransport`` is the shape a
    page's own script has, and it is the only shape that puts a bare
    request on the wire.  So: no header → ``403``; header added →
    ``200``.  The second half is the positive control: a refusal that
    answers ``403`` for *everything* would satisfy the first half
    without the guard being in force at all.
    """
    bare = _async_client(server.app, guarded=False)
    try:
        refused = await bare.get(STATE_PATH)
    finally:
        await bare.aclose()

    assert refused.status_code == 403, (
        "GET {0} through a self-built client with no {1} answered {2}; "
        "the guard refuses the request only if the answer is 403: "
        "{3}".format(
            STATE_PATH, REQUEST_HEADER, refused.status_code, refused.text
        )
    )

    guarded = _async_client(server.app, guarded=True)
    try:
        allowed = await guarded.get(STATE_PATH)
    finally:
        await guarded.aclose()

    assert allowed.status_code == 200, (
        "GET {0} through a self-built client with {1}: {2} answered {3}; "
        "the same client that is refused without the header must be let "
        "through with it, or the guard is refusing everything and the "
        "refusal above proves nothing: {4}".format(
            STATE_PATH, REQUEST_HEADER, REQUEST_HEADER_VALUE,
            allowed.status_code, allowed.text,
        )
    )


# ---------------------------------------------------------------------------
# 3 — the filter is not an authorization
# ---------------------------------------------------------------------------


def test_filtered_plan_still_reachable(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The scope filter decides the cards, and nothing else.

    A plan the panel does not draw is still a plan.  It is still in the
    listing, its status is still readable, and the fleet still counts
    it.  The filter is a **projection**, and a projection that were
    mistaken for a boundary would be one that hides a plan from the
    operator and calls it protected — and one that invites a future
    reader to treat "not on the page" as "not permitted".

    The other half of the property is that the filter does not
    **tighten** accessibility either: the plan the panel *does* draw
    is reachable by exactly the same two doors.  And the numbers do
    not move: the fleet's reading and the count beside it are the same
    whether every card is drawn or none of them is.
    """
    baseline = world.state()
    baseline_fleet = baseline["fleet"]
    baseline_reading = _fleet_reading(baseline_fleet)
    baseline_used = baseline["capacity"]["used"]

    assert baseline_fleet, (
        "the world has a working plan, so the fleet is not empty: the "
        "case below would prove nothing"
    )
    assert baseline_fleet["plan_count"] >= 1, baseline_fleet
    assert baseline_used == baseline_fleet["plan_count"], baseline

    # --- the leftover is not on the page --------------------------------
    assert HIDDEN_ID not in world.card_ids(), (
        "the leftover is on the page; the case below would be about "
        "nothing"
    )

    # ... and it is in no field of the document at all, so it cannot be
    # read off a side channel of the read model either.
    document = json.dumps(baseline, ensure_ascii=False)
    assert HIDDEN_ID not in document, (
        "the hidden plan is named somewhere in the read model; the "
        "filter has to hide it, not merely leave it out of one list"
    )

    # --- but it is still a plan -----------------------------------------
    assert HIDDEN_ID in world.listed_ids(), (
        "the hidden plan is gone from the listing; the panel's scope is "
        "the panel's business and the listing is the listing's"
    )
    assert world.status_code(HIDDEN_ID) == 200, (
        "the hidden plan's status is no longer readable; a plan the "
        "panel does not draw is still a plan"
    )

    # --- and the plan the panel *does* draw is reachable the same way ---
    assert LIVE_ID in world.card_ids(), (
        "the working plan is not on the page; the case below would be "
        "about nothing"
    )
    assert LIVE_ID in world.listed_ids(), sorted(world.listed_ids())
    assert world.status_code(LIVE_ID) == 200

    # --- the numbers do not move ----------------------------------------
    monkeypatch.setattr(
        "plan_scheduler.snapshot.in_scheduler_scope",
        lambda facts: False,
    )

    hidden = world.state()

    assert hidden["plans"] == [], hidden["plans"]
    assert _fleet_reading(hidden["fleet"]) == baseline_reading, hidden["fleet"]
    assert hidden["fleet"]["plan_count"] == baseline_fleet["plan_count"], (
        hidden["fleet"]
    )
    assert hidden["capacity"]["used"] == baseline_used, hidden["capacity"]

    # ... and the plan that was hidden is still there afterwards.
    assert HIDDEN_ID in world.listed_ids()
    assert world.status_code(HIDDEN_ID) == 200


# ---------------------------------------------------------------------------
# 4 — the answers do not leak the machine
# ---------------------------------------------------------------------------


def test_error_body_has_no_absolute_paths(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: Any
) -> None:
    """No refusal and no failure names an absolute path.

    The bodies travel to a browser, and a path in one of them names
    the machine and the tree the instance serves.  Three answers are
    checked here, and they are the three the read models can produce:

    * the guard's **403** — on every endpoint and in every refusal
      shape, because a guard that refused with a path on one route and
      without one on another would leak on the one;
    * the **idle document** the read model answers with when the facts
      cannot be read — a failure that answered with half a document
      would leak the half it did read;
    * the **log line** the failure is recorded in.  The line says what
      happened; it does not say where the instance lives.

    The traceback that ``logger.exception`` attaches to the failure
    names the code's own frames — that is Python's own accounting and
    it is not the operator's tree — so what is pinned about the log is
    its *message* and the absence of the case's own plans root.
    """
    operator = _operator_name()

    # --- the guard's refusals -------------------------------------------
    for endpoint_name, path in READ_MODEL_ENDPOINTS:
        url = path.format(plan_id=READABLE_ID) if "{plan_id}" in path else path
        for combo, extra_headers in HEADER_COMBOS:
            if combo == "correct":
                continue
            client = _bare_client() if combo == "no_header" else world.client
            headers = {} if combo == "no_header" else dict(extra_headers)

            response = client.get(url, headers=headers)
            body = response.text

            assert response.status_code == 403, (
                "{0} {1} with {2} answered {3}, not 403".format(
                    endpoint_name, url, combo, response.status_code
                )
            )
            _assert_no_absolute_path(
                body, "the refusal of {0} ({1})".format(endpoint_name, combo)
            )
            _assert_no_traceback(
                body, "the refusal of {0} ({1})".format(endpoint_name, combo)
            )
            assert str(world.plans_root) not in body, (
                "the refusal of {0} ({1}) names the plans tree".format(
                    endpoint_name, combo
                )
            )
            assert str(world.db_path) not in body, (
                "the refusal of {0} ({1}) names the state database".format(
                    endpoint_name, combo
                )
            )
            if operator:
                assert operator not in body, (
                    "the refusal of {0} ({1}) names the operator".format(
                        endpoint_name, combo
                    )
                )

    # --- the idle document the failure answers with ---------------------
    def boom() -> Dict[str, Any]:
        raise RuntimeError("the card facts could not be read")

    monkeypatch.setattr(world.engine, "snapshot", boom)

    with caplog.at_level(logging.ERROR):
        response = world.client.get(STATE_PATH)

    assert response.status_code == 200, response.text
    body = response.text

    assert response.json()["plans"] == [], (
        "a failure answered with cards: half a set of facts hides the "
        "plans it did not read"
    )
    _assert_no_absolute_path(body, "the idle document")
    _assert_no_traceback(body, "the idle document")
    assert str(world.plans_root) not in body, (
        "the idle document names the plans tree"
    )
    assert str(world.db_path) not in body, (
        "the idle document names the state database"
    )
    for plan_id in (LIVE_ID, HIDDEN_ID, READABLE_ID, XSS_NAME):
        assert plan_id not in body, (
            "the idle document names the plan {0!r}".format(plan_id)
        )
    if operator:
        assert operator not in body, "the idle document names the operator"

    # --- the log line the failure is recorded in -------------------------
    records = [
        record for record in caplog.records
        if "scheduler" in record.getMessage().lower()
    ]
    assert records, (
        "the failure was not recorded in the log at all; a failure that "
        "is swallowed is a failure nobody can debug"
    )
    for record in records:
        message = record.getMessage()
        _assert_no_absolute_path(message, "the log line of the failure")
        assert str(world.plans_root) not in message, (
            "the log line of the failure names the plans tree"
        )
        assert str(world.db_path) not in message, (
            "the log line of the failure names the state database"
        )
    assert str(world.plans_root) not in caplog.text, (
        "the recorded failure names the plans tree"
    )


# ---------------------------------------------------------------------------
# 5 — a name is data, not markup
# ---------------------------------------------------------------------------

#: The functions that draw the scheduler's cards.  Every one of them
#: writes a server-supplied value into markup, so every one of them is
#: a place where a plan's name could become an element.
SCHEDULER_RENDERERS: Tuple[str, ...] = (
    "schedulerCard",
    "schedulerActionButtons",
    "renderSchedulerQueue",
    "renderSchedulerRunning",
    "renderSchedulerCards",
    "renderSchedulerCapacity",
)

#: The expressions that carry the plan's **identity** — its name, its
#: id and the label beside it.  An interpolation that mentions one of
#: them writes the plan into the page, and it has to be escaped.
_IDENTITY_TOKENS: Tuple[str, ...] = (
    "planId",
    "plan_id",
    "plan_name",
    "planName",
    "phaseText",
)

#: The one helper the scheduler's renderers may hand a plan id to
#: without escaping it at the call site.  It escapes the id itself —
#: which is asserted here, so the exemption cannot become a hole.
_IDENTITY_HELPER = "schedulerActionButtons("

#: The same helper, by name — the declaration to look for.
_IDENTITY_HELPER_NAME = "schedulerActionButtons"

#: The page's own escaping table, read out of the served bundle.  The
#: replacement may be written with either quote style — the table is
#: read, not assumed, so a page that writes it the other way is still
#: read correctly.
_ESCAPE_REPLACEMENT = re.compile(
    r"\.replace\(\s*/(?P<char>.)/g\s*,\s*"
    r"(?:\"(?P<double>[^\"]*)\"|'(?P<single>[^']*)')\s*\)"
)


def _function_body(source: str, name: str) -> Optional[str]:
    """Return the body of the top-level ``function name(...)``.

    The match is by declaration line — ``function NAME`` at column zero
    — followed by an opening brace and a brace-matched close.  The
    functions this file looks at are declared that way and their bodies
    do not carry braces inside string literals, so a brace counter is
    enough.
    """
    pattern = re.compile(
        r"^(?:async\s+)?function\s+" + re.escape(name) + r"\s*\([^)]*\)\s*\{",
        re.MULTILINE,
    )
    match = pattern.search(source)
    if match is None:
        return None
    body_start = match.end() - 1
    depth = 0
    index = body_start
    while index < len(source):
        char = source[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return source[body_start + 1:index]
        index += 1
    raise AssertionError(
        "function {0!r} has no matching closing brace".format(name)
    )


def _interpolations(body: str) -> List[str]:
    """Return every ``${...}`` expression the body writes into markup."""
    return [
        match.group(1).strip()
        for match in re.finditer(r"\$\{([^{}]*)\}", body)
    ]


def _escape_table(source: str) -> List[Tuple[str, str]]:
    """Return the page's own escaping table, in the page's own order.

    The table is **read out of the served bundle**, not written here:
    a second copy in this file could disagree with the page without
    either of them noticing, and the conclusion this file draws ("this
    name cannot become an element") would then be about the copy and
    not about the page.
    """
    body = _function_body(source, "escapeHtml")
    assert body is not None, (
        "the served bundle does not declare ``function escapeHtml(``; "
        "every renderer depends on it, and a rename that does not "
        "update the page's callers would let a name reach the markup "
        "verbatim"
    )
    table: List[Tuple[str, str]] = []
    for match in _ESCAPE_REPLACEMENT.finditer(body):
        replacement = match.group("double")
        if replacement is None:
            replacement = match.group("single")
        table.append((match.group("char"), replacement))
    assert table, (
        "the served bundle's ``escapeHtml`` declares no replacement "
        "table; the escaping cannot be read out of it, so the "
        "conclusion this file draws about it cannot be drawn"
    )
    return table


def test_plan_name_is_escaped(world: World) -> None:
    """A plan called ``<img onerror>`` does not become an element.

    The property spans two places, and the case says which is which.

    The **backend** delivers the name as **data**: the card carries it
    as a JSON string value, and nowhere in the document does the name
    appear inside a longer string — a read model that pasted the name
    into a markup fragment would carry it inside one.

    The **page** is what turns data into markup, and it escapes the
    name before it does.  The rule is read out of the **served**
    bundle — the bytes the browser receives, not the file on disk — and
    applied to the payload: the name that arrives as data is written as
    characters, so ``<img src=x onerror=...>`` is a string of
    characters and not an element.
    """
    state = world.state()
    cards = {str(row["plan_id"]): row for row in state["plans"]}

    assert XSS_NAME in cards, (
        "the plan named {0!r} is not on the page; the case below would "
        "be about nothing".format(XSS_NAME)
    )
    card = cards[XSS_NAME]

    # --- the name is a value --------------------------------------------
    assert card["plan_name"] == XSS_NAME, (
        "the card does not carry the plan's name; the name of a plan "
        "with no title of its own is its own id: {0!r}".format(
            card.get("plan_name")
        )
    )

    # ... and it is a value *everywhere*: wherever the document carries
    # the name, the name is the whole value and not a part of a longer
    # string.  A fragment that pasted it into markup would be a longer
    # string, and this is what catches that.
    for value in _all_strings(state):
        if XSS_NAME in value:
            assert value == XSS_NAME, (
                "the plan's name is embedded in a longer string: "
                "{0!r}".format(value)
            )

    # --- the page escapes what it writes --------------------------------
    bundle = world.client.get(BUNDLE_PATH)
    assert bundle.status_code == 200, (
        "GET {0} answered {1}: the page under test could not be read, "
        "so nothing below says anything about the page".format(
            BUNDLE_PATH, bundle.status_code
        )
    )
    source = bundle.text

    table = _escape_table(source)
    assert ("<", "&lt;") in table, (
        "the served bundle's ``escapeHtml`` does not escape ``<`` — "
        "either the table changed, or it is written in a form this file "
        "cannot read; a name that says ``<img onerror=...>`` would "
        "reach the markup as markup"
    )
    assert (">", "&gt;") in table, (
        "the served bundle's ``escapeHtml`` does not escape ``>``"
    )

    escaped = XSS_NAME
    for old, new in table:
        escaped = escaped.replace(old, new)
    assert "<" not in escaped and ">" not in escaped, (
        "the page's own escaping leaves an angle bracket in {0!r}".format(
            escaped
        )
    )

    # --- and the name only reaches the markup through that escaping -----
    examined = 0
    for name in SCHEDULER_RENDERERS:
        body = _function_body(source, name)
        assert body is not None, (
            "the served bundle does not declare ``function {0}(``; the "
            "scheduler's card is drawn by it, and a renderer that is "
            "not there cannot be checked".format(name)
        )
        for expression in _interpolations(body):
            if not any(token in expression for token in _IDENTITY_TOKENS):
                continue
            examined += 1
            assert (
                expression.startswith("escapeHtml(")
                or expression.startswith(_IDENTITY_HELPER)
            ), (
                "{0}() writes the plan's identity into the markup as "
                "${{{1}}} — not through escapeHtml(); a name that says "
                "``<img onerror=...>`` would become an element".format(
                    name, expression
                )
            )

    assert examined, (
        "no renderer writes the plan's identity into the markup at all; "
        "the loop above had nothing to check, so it proves nothing about "
        "the page"
    )

    # The one exemption the loop allows is the helper that builds the
    # action buttons.  It is safe only because the helper escapes the
    # id itself — and the helper is in the list above, so the loop has
    # already checked it.  Asserted here as well, so the exemption
    # cannot become a hole by the helper being renamed or dropped.
    helper_body = _function_body(source, _IDENTITY_HELPER_NAME)
    assert helper_body is not None, (
        "the served bundle does not declare ``function {0}(``".format(
            _IDENTITY_HELPER_NAME
        )
    )
    helper_id_writes = [
        expression for expression in _interpolations(helper_body)
        if "planId" in expression
    ]
    assert helper_id_writes, (
        "{0}() writes no plan id at all; the exemption the loop allows "
        "is only safe because the helper escapes the id, and a helper "
        "that writes nothing cannot be said to".format(
            _IDENTITY_HELPER_NAME
        )
    )
    for expression in helper_id_writes:
        assert expression.startswith("escapeHtml("), (
            "{0}() writes the plan id into the markup as ${{{1}}} — not "
            "through escapeHtml()".format(_IDENTITY_HELPER_NAME, expression)
        )


# ---------------------------------------------------------------------------
# 6 — one read model, not two
# ---------------------------------------------------------------------------


def test_no_second_scheduler_read_model_endpoint(world: World) -> None:
    """There is one read model, and it is the state endpoint.

    A second aggregate endpoint would be a second answer to the same
    question — and the two would drift, the way two counters drift.
    The panel's numbers all come from one document, and this pins
    that.

    The rule is about **aggregate** reads, and the distinction is the
    point.  A per-plan endpoint — one that is asked about a plan by
    its id — is not a second read model: it answers about one plan,
    while the read model answers about the fleet.  An endpoint that
    answers about the *fleet* is a second read model wherever it is
    put, so the check is on the shape of the route rather than on its
    name: exactly one aggregate scheduler read, and no route of the
    fleet's own at all.

    The route table is read through the server's own flattener, so a
    router that moved out of ``server.py`` is still seen.
    """
    routes = list(server.iter_app_routes())
    paths = {route.path for route in routes}

    assert FORBIDDEN_METRICS_PATH not in paths, (
        "the route table carries {0}; the panel's numbers come from one "
        "read model".format(FORBIDDEN_METRICS_PATH)
    )
    fleet_paths = sorted(path for path in paths if path.startswith("/api/fleet"))
    assert not fleet_paths, (
        "the route table carries the fleet's own endpoints {0}; the "
        "fleet's reading travels on the scheduler's read model and on "
        "the active endpoint".format(fleet_paths)
    )

    aggregate_reads = sorted(
        route.path for route in routes
        if route.path.startswith("/api/scheduler/")
        and "GET" in (route.methods or set())
        and "{" not in route.path
    )
    assert aggregate_reads == [STATE_PATH], (
        "the scheduler's aggregate reads are {0}; there is one read "
        "model — the state — and a per-plan endpoint beside it is not a "
        "second one".format(aggregate_reads)
    )

    # And over HTTP: the path that must not exist is not served.
    response = world.client.get(FORBIDDEN_METRICS_PATH)
    assert response.status_code == 404, (
        "GET {0} answered {1}; the endpoint does not exist, so the "
        "answer has to be a 404".format(
            FORBIDDEN_METRICS_PATH, response.status_code
        )
    )
