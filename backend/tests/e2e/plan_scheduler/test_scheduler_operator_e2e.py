"""End-to-end: the operator's panel, the four actions, and a ``kill -9``.

What this file is for
---------------------
Every other test of the native scheduler proves **one layer**: the
store writes a row, the command executor carries out an action, the
snapshot builder assembles the read model, the routes turn an outcome
into a status.  Each of those layers can be green while the *product*
is broken — the panel can show an order the admission check does not
use, a restart can drop the line, an action can be unreachable from the
page, and the executor that runs the plans can be something other than
the one the operator believes is running.

This file asks the question the product asks: can the acceptance
criteria hold **at the same time**, in one run, against something that
is really running?

The eight phases
----------------
``test_operator_full_flow`` walks them in order:

1. **the import** — a plan's artifacts and its phase in the state
   machine are what the scheduler consumes;
2. **the enqueue** — the scheduler puts the waiting plans into the
   line, and the line is the scheduler's own;
3. **the backfill** — a plan that was waiting without a line joins the
   tail, in the order the plan facts give;
4. **the promotion** — a promotion moves a plan to the front of the
   line and takes no slot;
5. **the pause** — a parked plan stops waiting and its line is gone;
6. **the resume** — a parked plan comes back **at the front**;
7. **the refused start** — a start that may interrupt nobody is
   refused with ``blocked_by_capacity``, and nobody is evicted;
8. **the restart** — a ``kill -9`` loses neither the line nor the
   running plans: the line is used as it stands, and the running plans
   are adopted and timed from the moment of the restart.

``test_panel_and_api_parity`` asks the panel and the API the same
question and compares the answers field by field.
``test_queue_survives_kill9`` is the restart on its own: row by row,
before and after.
``test_seam_selfcheck`` is the question every other phase rests on: is
the process the scheduler recorded really the stand-in this suite
installed?

How the four actions are issued
-------------------------------
The panel draws a waiting plan's buttons in its **queue** card: a
promotion and a start.  It draws a pause for a plan that holds a slot,
and it draws no resume at all.

The promotion and the start are therefore **pressed** — the queue
card's own ``.scheduler-action`` button, watched on its way out, so the
report can say that the request really carried the guard's header.
The pause and the resume are **issued** as commands: the same endpoint
the button would have called, the same header, the same server — what
is missing is the button, not the product.  The report says which of
the two each action was, so the two are never confused for one another.

What is real here
-----------------
Everything but the executor, and the executor is replaced through the
named production seam (``PDT_EXECUTOR_CMD``) rather than through a
double — the gate in ``backend/tests/static_gates/`` says so, and this
file obeys it:

* the server is a **process** (a child ``uvicorn``, killed by pid and
  by process group);
* the state is a **SQLite file** on disk;
* the plans are **directories**;
* the executor is a **child process** with a pid the operating system
  knows, running in a process group of its own;
* the page is a **real browser** (Playwright, when a driver is
  installed), clicking the buttons an operator clicks.

The test never writes a scheduler row.  Every row the scheduler's
tables carry was written by the scheduler; the test only reads them.

When the browser cannot be driven, this file does not decide what that
is worth: the judgment belongs to ``_playwright_gate``, which fails the
run on CI and skips it anywhere else — 面板未被驱动，不能作为证据.

Two things the environment cannot give the test
-----------------------------------------------
**The import lane needs a model.**  ``POST /api/plan/import`` writes a
plan with a model behind it, and an end-to-end case cannot call a
model.  What the scheduler consumes is a *pair* — the plan's artifacts
on disk, and the plan's phase in the state machine — and this file
writes that pair the way the import lane writes it: the artifacts the
import lane writes, the bootstrap insert the state machine itself
performs for a plan that has just entered it (through the production
repository, not through the test's own SQL), and the state machine's
own transition to ``queued``.

The import lane also puts the new plan into the line itself.  That
write is not made here: a line the test wrote would be a fact the test
made up, and the whole point of the enqueue and backfill phases is
that the line is the **scheduler's** own.  The line in this case is
therefore the one the scheduler's reconciliation builds, which is the
path a plan that was waiting without a line takes — and the backfill
phase asserts that it did so in the order the plan facts give.

**The settings file is the backend's own.**  The scheduler reads the
``scheduler:`` section of ``backend/config.yaml``, and the path it
reads is a seam the server exposes for exactly this purpose
(``server._scheduler_settings_path`` — the seam the repository's own
integration cases use).  The server this file boots is pointed at a
settings file of its own, so the case can say what the scheduler is
told without touching the repository's file.  The seam is *named*, not
replaced: no component of the application is swapped for a double.
The numbers in that file are the ones this case is about — the
scheduler on, not a dry run, four plans at a time, a young run
protected for ten minutes, a half-second tick — because the
repository's own file leaves the scheduler switched off.

The seam self-check
-------------------
The first thing every phase rests on is that the executor really is
the fixture: the pid the scheduler recorded must be a live process
whose command line names ``deterministic_executor.py`` and does not
name ``cli.py``.  When that check fails the run is worthless, so it
fails **loudly and in every phase** — not only in the case that owns
the check.

A note on where the pid comes from
----------------------------------
The brief for this case named ``execution.json``; that file is gone.
The pid the production spawn records lives in the state database
(``plan_execution.exec_pid``), and that is where this file reads it
from: the record the *scheduler* keeps, not a side file the test
writes.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pytest

from tests import _readiness
from tests.e2e.plan_scheduler._playwright_gate import (
    browser_failure_or_skip,
    interpreter_or_skip,
)

pytestmark = [pytest.mark.e2e]


# ---------------------------------------------------------------------------
# The paths
# ---------------------------------------------------------------------------

#: ``<repo>/backend`` — this file lives at ``backend/tests/e2e/plan_scheduler/``.
BACKEND_DIR: Path = Path(__file__).resolve().parents[3]

#: ``<repo>`` — the checkout the server is booted from.
REPO_ROOT: Path = BACKEND_DIR.parent

#: The stand-in executor this suite installs through ``PDT_EXECUTOR_CMD``.
EXECUTOR_FIXTURE: Path = (
    BACKEND_DIR / "tests" / "e2e" / "fixtures" / "deterministic_executor.py"
)

#: The scratch root the case uses, and where the evidence is kept.
#:
#: The path is the one the case was told to use; it is not a path into
#: anybody's home directory, and nothing in the repository depends on
#: it — the screenshots are evidence, not an input.
E2E_ROOT: Path = Path(os.environ.get("PDT_E2E_ROOT", "/tmp/pdt-e2e"))

#: Where the panel's screenshots are written.
SCREEN_DIR: Path = E2E_ROOT / "screens"

#: The interpreter the server and the executor run on.  The project's own
#: virtualenv when there is one, the interpreter running pytest otherwise
#: — a checkout without a virtualenv must still boot a server rather
#: than fail before it starts.
_VENV_PYTHON: Path = BACKEND_DIR / ".venv" / "bin" / "python3"
VENV_PYTHON: Path = _VENV_PYTHON if _VENV_PYTHON.exists() else Path(sys.executable)


# ---------------------------------------------------------------------------
# The numbers this case runs against
# ---------------------------------------------------------------------------

#: The plans the case imports.  Six plans against a capacity of four
#: leaves two waiting — which is what makes the line, the promotion and
#: the refused start observable at all.
PLAN_IDS: Tuple[str, ...] = tuple("pdt-e2e-{0}".format(n) for n in range(1, 7))

#: How many plans may run at the same time.
CAPACITY: int = 4

#: How long a young run is protected from being interrupted.  Long
#: enough that every run in this case is young: the refused start is
#: refused because *nobody* may be interrupted, not because one
#: particular plan was chosen.
MIN_RUNTIME_SECONDS: int = 600

#: How long one tick waits.  Short, so the case does not spend its
#: life waiting for the scheduler to notice something.
TICK_SECONDS: float = 0.5

#: The header every ``/api/*`` request must carry.
REQUEST_HEADER: str = "X-PDT-Request"
REQUEST_HEADER_VALUE: str = "1"

#: The read model's own endpoint.  The panel polls it, and the case
#: reads it through the same session; the driver the case runs imports
#: it from here, so that there is one spelling of the endpoint and not
#: two.
STATE_PATH: str = "/api/scheduler/state"

#: The state machine's phase a plan waits in.
QUEUED_PHASE: str = "queued"

#: The phase a parked plan is in.
STOPPED_PHASE: str = "stopped"

#: The phase a working plan is in.
EXECUTING_PHASE: str = "executing"

#: The outcome a refused start is answered with.  This is the server's
#: own word; the panel writes it down as :data:`BLOCKED_OUTCOME_TEXT`.
BLOCKED_BY_CAPACITY: str = "blocked_by_capacity"

#: The outcome a carried-out action is answered with.
APPLIED: str = "applied"

#: What the panel writes in the action box after a carried-out
#: promotion: the panel speaks in sentences, so the box reads
#: 「已提升顺序」 rather than the server's ``applied``.
PROMOTE_OUTCOME_TEXT: str = "已提升顺序"

#: What the panel writes in the action box after a start refused by a
#: full capacity: the server's ``blocked_by_capacity``, in the panel's
#: own words.
BLOCKED_OUTCOME_TEXT: str = "名额已满，排队等待"


# ---------------------------------------------------------------------------
# The launcher — the server, pointed at a settings file of its own
# ---------------------------------------------------------------------------

_LAUNCHER_SOURCE = r'''
"""Boot the backend with the scheduler's settings file pointed elsewhere.

The scheduler reads the ``scheduler:`` section of the backend's own
``config.yaml``.  The path it reads is a seam the server exposes
(``server._scheduler_settings_path``), so this run points it at a file
of its own: the case can then say what the scheduler is told without
touching the repository's configuration.

Nothing is replaced.  The seam is *named*, exactly the way the
repository's own integration cases name it.
"""
import sys
from pathlib import Path

backend_dir = Path(sys.argv[1])
settings_path = Path(sys.argv[2])
port = int(sys.argv[3])

sys.path.insert(0, str(backend_dir))
sys.path.insert(0, str(backend_dir.parent))

import server

server._scheduler_settings_path = lambda: settings_path

import uvicorn

uvicorn.run(server.app, host="127.0.0.1", port=port, log_level="warning")
'''


# ---------------------------------------------------------------------------
# The browser driver — the panel, as an operator uses it
# ---------------------------------------------------------------------------

_PANEL_DRIVER_SOURCE = r'''
"""Drive the operator panel and report what it did.

Arguments:
  1. the base url of the running server
  2. a JSON list of steps: ``[{"action": ..., "plan": ..., ...}, ...]``
  3. the directory the screenshots are written into
  4. ``"1"`` when the panel has to be waited for until it draws the
     read model it was fed, ``"0"`` when it does not

A step names an action and a plan, and says how the action is
issued:

* ``"via": "panel"`` (the default) — the button the panel drew is
  pressed.  A waiting plan's buttons are drawn in its own card, in
  that card's own actions row, so the button that is pressed is the
  card's own ``.scheduler-action`` button;
* ``"via": "api"`` — the command is issued as a command.  Two of the
  four actions have no button to press: the panel draws a promotion
  and a start for a waiting plan, and a pause for a plan that holds a
  slot, and it draws no resume at all.  Such a command goes to the
  endpoint the button would have called, with the request guard's
  header, on the same session — only the button is missing.

Every step reads the panel back afterwards: what the action box says,
what the panel draws of the line, what is running, and what the read
model says — the panel draws every plan as a card and says which
group it is in, and the order of the line is the read model's own
statement about it.

The requests the panel's buttons issue are intercepted on the way out,
so the report can say whether they carried the request guard's header.
The commands the case issues itself are recorded the same way, with
the headers the request really carried.  The read model is read
through the same session as well, at the same moment, so the panel and
the API can be compared without the clock moving between the two
reads.  The moment the model behind the panel was made is reported
too, as ``panel_generated_at``: two readings taken at two moments may
differ by the time between them, and the case needs to know that time
to say whether they really do.  ``read_gap_seconds`` is that time — the
distance between the two moments the two models were made — and
``client_read_gap_seconds`` is the distance the client travelled
between the two reads.

The two readings are taken one after the other with nothing costly in
between: the screenshot of the scheduler view is taken **after** both,
because a screenshot is evidence and not an input.  A screenshot in
between would move the clock between the two readings — and the case's
own tolerance is computed from that clock.

The read model the **panel** was fed is recorded as well: the last
answer the server gave the panel's own poll.  The panel draws what it
read at its last poll, so the rows on the screen belong to that model
and to no other; a comparison against a model read at another moment
compares two answers to two different questions.

Everything the case reads off the page is read at one moment, after
the panel has drawn that model.  The panel draws the capacity widgets,
the line and the running plans in one pass, out of one read model, so
a widget read before the panel has drawn anything reads the panel's
first frame — and the first frame of a page whose read failed is the
empty read model, which says nothing is running.

The read model is sampled on **both** sides of the panel's own reading
as well: once before the panel reads and once after it, so the panel's
drawing is bracketed by two readings of the same server and the window
between them is measured rather than assumed.
"""
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from playwright.sync_api import Error, sync_playwright

#: The case's own panel rules.  They are imported rather than copied:
#: there is one definition of what the panel means, and the driver
#: reads the panel and waits by it.
sys.path.insert(0, os.environ["PDT_CASE_BACKEND_DIR"])
from tests.e2e.plan_scheduler.test_scheduler_operator_e2e import (
    CARD_SELECTOR,
    QUEUE_CARD_SELECTOR,
    RUNNING_CARD_SELECTOR,
    STATE_PATH,
    _wait_for_panel_parity,
    read_cards,
    read_queue,
    read_running,
    served_state,
)

GUARD_HEADER = "x-pdt-request"
GUARD_VALUE = "1"


def stamp_seconds(text):
    """The moment a stamp names, in seconds since the epoch.

    The stamps read here are the **models' own** — UTC, to the second.
    (The panel *draws* the moment in the reader's own timezone, so its
    drawing is not one of these; the model the panel was fed carries the
    same moment in the form a stamp can be read in.)  A stamp that
    cannot be read is no stamp, and says nothing.
    """
    raw = str(text or "").strip()
    if not raw or raw == "—":
        return None
    try:
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def model_gap_seconds(panel_stamp, api_stamp):
    """How far apart the two readings were made.

    The panel's answer was drawn from a model the server made at one
    moment; the read model's answer was made at another.  The two
    stamps are those two moments, so their distance is how far apart
    the readings were — and how far apart the two answers may be,
    because a clock that moved in between moves the number it counts.
    """
    panel_made = stamp_seconds(panel_stamp)
    api_made = stamp_seconds(api_stamp)
    if panel_made is None or api_made is None:
        return None
    return abs(api_made - panel_made)


def browser_executable():
    """A Chromium already installed under the Playwright cache.

    Playwright resolves the browser it launches from its own cache; a
    driver whose expected revision is not the one installed cannot
    launch anything.  The binaries that *are* installed are found here
    instead — nothing is downloaded, and nothing is hard-coded: the
    cache lives under the home the run was launched with.
    """
    home = Path.home()
    roots = [
        home / "Library" / "Caches" / "ms-playwright",
        home / ".cache" / "ms-playwright",
    ]
    patterns = (
        "chromium_headless_shell-*/chrome-headless-shell-*/chrome-headless-shell",
        "chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell",
        "chromium-*/chrome-mac*/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
        "chromium-*/chrome-linux*/chrome",
    )
    for root in roots:
        if not root.is_dir():
            continue
        for pattern in patterns:
            for candidate in sorted(root.glob(pattern)):
                if candidate.exists():
                    return str(candidate)
    return None


def read_capacity(page, prefix):
    """The capacity widget's numbers."""
    return {
        "used": page.inner_text(prefix + "-used").strip(),
        "total": page.inner_text(prefix + "-total").strip(),
        "queue": page.inner_text(prefix + "-queue").strip(),
        "over": page.inner_text(prefix + "-over").strip(),
        "over_visible": page.is_visible(prefix + "-over"),
    }


def outcome_text(page):
    """What the action box says."""
    return page.inner_text("#scheduler-action-outcome").strip()


def queue_plan_ids(page):
    """The plans the line holds, as the panel draws them.

    The panel draws every waiting plan as a card of the waiting group,
    so the plans it draws are the plans it says are waiting.  The
    order of the line is not drawn: the panel's cards are drawn in the
    order the read model gives its plans, and the line's order is the
    read model's own statement about the line.
    """
    return [row["plan_id"] for row in read_queue(page)]


def read_model(page):
    """The read model, read through the session the panel reads it with.

    The panel draws one read model; the case reads the same endpoint
    through the same session, so that the two readings are of the same
    server and of the same session.  What the panel draws and what the
    model says are two answers to one question, and the case compares
    them.
    """
    return page.request.get(
        url.rstrip("/") + STATE_PATH,
        headers={GUARD_HEADER: GUARD_VALUE},
    ).json()


def expectation_met(page, step, api_outcome):
    """Whether the step's expectation holds on the panel, right now.

    A step the panel drove is judged by what the panel says — the
    action box is the panel's own answer, and it is read again on
    every turn of the waiting loop, because the box is written when
    the command's answer reaches the page.  A step that was issued as
    a command has no such box: the answer came back from the server,
    and that answer is what the step is judged by.

    The place in the line is the read model's own statement about the
    line: the panel draws every waiting plan as a card and says which
    group it is in, and it does not draw the order of the line.  So
    the expectations about the head of the line are read from the read
    model, and the expectation about a plan leaving the line is read
    from the panel — a plan that left the line is no longer drawn as
    a card of the waiting group.
    """
    if "expect_outcome" in step:
        outcome = api_outcome if step.get("via") == "api" else outcome_text(page)
        if outcome != step["expect_outcome"]:
            return False
    if "expect_queue_head_seq" in step:
        line = read_model(page).get("queue") or []
        if not line or str(line[0].get("seq")) != str(step["expect_queue_head_seq"]):
            return False
    if "expect_queue_head_plan" in step:
        line = read_model(page).get("queue") or []
        if not line:
            return False
        if str(line[0].get("plan_id")) != str(step["expect_queue_head_plan"]):
            return False
    if "expect_queue_absent" in step:
        if str(step["expect_queue_absent"]) in queue_plan_ids(page):
            return False
    return True


def settle(page, step, api_outcome="", timeout=30.0):
    """Wait until the panel has stopped changing and the step's expectation holds.

    The panel reloads the read model and the listing after every
    command, so "the click is over" and "the panel shows the result" are
    two different moments.  The panel is watched until it draws the same
    thing twice in a row *and* the expectation holds.

    The panel is asked to read its model again on every turn of the
    loop: the listing it reads is served from a short-lived cache, so
    the panel's own reload may hand it the answer from before the
    command.  Opening the view again is what the operator does when the
    panel does not move.

    The waiting is done with the browser's own clock rather than with
    ``time.sleep``: the synchronous Playwright driver only hands its
    events to the page while the page is being asked something, so a
    plain sleep would leave the browser's answers (the network events)
    undelivered.
    """
    deadline = time.time() + timeout
    previous = None
    while time.time() < deadline:
        page.click("#btn-open-scheduler", timeout=30000)
        current = json.dumps(
            {"queue": read_queue(page), "running": read_running(page)},
            sort_keys=True,
            ensure_ascii=False,
        )
        if current == previous and expectation_met(page, step, api_outcome):
            return
        previous = current
        page.wait_for_timeout(400)
    raise AssertionError(
        "the panel never showed what the step expected: "
        + json.dumps(
            {
                "step": step,
                "outcome": outcome_text(page),
                "queue": read_queue(page),
                "running": read_running(page),
            },
            ensure_ascii=False,
        )
    )


url = sys.argv[1]
steps = json.loads(sys.argv[2])
screens = Path(sys.argv[3])
screens.mkdir(parents=True, exist_ok=True)

#: Whether the panel has to be waited for until it draws the read
#: model it was fed.
parity = sys.argv[4] == "1"

executable = browser_executable()
launch_kwargs = {"executable_path": executable} if executable else {}

seen = []
answered = []
api_actions = []

#: The read models the **panel** was fed: every answer the server gave
#: the panel's own poll, with the moment it arrived.  The panel draws
#: what it read at its last poll, so the last entry is the model the
#: rows on the screen were drawn from.
served_states = []

#: Who issued the request that is on its way out right now: the panel's
#: own button, or the command the case issues itself.  The route
#: handler reads it, so every request is labelled by whoever sent it.
issued_by = {"source": "panel"}


def is_action(url):
    """Whether the URL is one of the four actions' URLs."""
    return "/api/plan/" in url and "/scheduler/" in url


def is_state(url):
    """Whether the URL is the read model's own URL.

    The read model the panel polls and the case reads is at
    /api/scheduler/state, and the URL is matched by its ending, so a
    query string or a trailing slash does not hide it: the panel's
    poll and the case's own read go to the same endpoint, and only the
    path says which one it is.
    """
    return url.split("?")[0].rstrip("/").endswith(STATE_PATH)


def detail_text(detail):
    """One detail, in the words a reader reads."""
    if detail is None:
        return ""
    if isinstance(detail, str):
        return detail
    return json.dumps(detail, ensure_ascii=False)


def press_queue_button(page, action, plan):
    """Press the button the card of *plan* draws.

    The panel draws a waiting plan's buttons in its own card, in the
    card's own actions row: a promotion and a start.  The button is
    waited for, pressed, and the request it made is watched on its way
    out — the intercepted request is the proof that the button was
    really pressed, and the answer that comes back is the proof that
    the command was carried out.
    """
    selector = (
        "{0} .scheduler-row-actions button.scheduler-action"
        "[data-action='{1}'][data-plan='{2}']"
    ).format(QUEUE_CARD_SELECTOR, action, plan)
    page.wait_for_selector(selector, timeout=30000)
    before = len(seen)
    before_answered = len(answered)
    page.click(selector, timeout=30000)
    # The command left the browser: the intercepted request is the
    # proof that the button was really pressed.  Then the answer came
    # back: until it has, the panel is still showing the state the
    # command has not changed yet.
    deadline = time.time() + 30
    while len(seen) == before and time.time() < deadline:
        page.wait_for_timeout(50)
    if len(seen) == before:
        raise AssertionError(
            "the button was pressed but no request left the browser: " + selector
        )
    deadline = time.time() + 30
    while len(answered) == before_answered and time.time() < deadline:
        page.wait_for_timeout(50)
    if len(answered) == before_answered:
        raise AssertionError(
            "the request left the browser but no answer came back: " + selector
        )
    return selector


def issue_command(page, base_url, action, plan):
    """Issue one command the panel draws no button for.

    The command goes to the endpoint the button would have called, on
    the same session and with the request guard's header — what is
    missing is the button, not the product.

    It is sent **from the page**, so it is a request of the browser
    like any other: it is intercepted on its way out, the headers it
    really carried are read off the intercepted request, and the report
    can say about it what it says about the requests the buttons made.
    """
    path = base_url.rstrip("/") + "/api/plan/{0}/scheduler/{1}".format(plan, action)
    before = len(seen)
    before_answered = len(answered)
    issued_by["source"] = "command"
    try:
        answer = page.evaluate(
            """async (arg) => {
                   const response = await fetch(arg.path, {
                       method: "POST",
                       headers: {[arg.header]: arg.value},
                   });
                   const text = await response.text();
                   let body = {};
                   try { body = JSON.parse(text); } catch (err) { body = {raw: text}; }
                   return {status: response.status, body: body};
               }""",
            {"path": path, "header": GUARD_HEADER, "value": GUARD_VALUE},
        )
    finally:
        issued_by["source"] = "panel"

    # The command left the browser: the intercepted request is the
    # proof that it was really sent.  Then the answer came back.
    deadline = time.time() + 30
    while len(seen) == before and time.time() < deadline:
        page.wait_for_timeout(50)
    if len(seen) == before:
        raise AssertionError(
            "the command was issued but no request left the browser: " + path
        )
    deadline = time.time() + 30
    while len(answered) == before_answered and time.time() < deadline:
        page.wait_for_timeout(50)
    if len(answered) == before_answered:
        raise AssertionError(
            "the request left the browser but no answer came back: " + path
        )

    request = seen[-1]
    body = answer.get("body") or {}
    api_actions.append({
        "url": request["url"],
        "method": request["method"],
        "guard": request["guard"],
        "status": answer.get("status"),
        "outcome": str(body.get("outcome") or ""),
    })
    return body


with sync_playwright() as driver:
    browser = driver.chromium.launch(**launch_kwargs)
    page = browser.new_page()

    def record(route, request):
        seen.append({
            "url": request.url,
            "method": request.method,
            "guard": request.headers.get(GUARD_HEADER),
            "source": issued_by["source"],
        })
        route.continue_()

    def answered_request(response):
        if is_action(response.url):
            answered.append(response.url)
        if is_state(response.url):
            # The read model the panel was fed: the body the server
            # answered the panel's own poll with.  A body that cannot be
            # read is skipped rather than fatal — one unreadable answer
            # must not stop the collection.
            try:
                served_states.append({
                    "at": time.time(),
                    "body": response.json(),
                })
            except (Error, ValueError):
                pass

    page.on("response", answered_request)
    page.route("**/api/plan/*/scheduler/*", record)

    page.goto(url, wait_until="load")
    page.wait_for_selector("#app", timeout=30000)
    page.wait_for_timeout(1000)

    # The home page first: the screenshot is the evidence of the page
    # the operator opens.  The widgets on it are read further down,
    # together with the rest of the panel -- a widget read before the
    # panel has drawn anything reads the panel's first frame, and the
    # first frame says nothing.
    page.screenshot(path=str(screens / "home.png"), full_page=True)

    # Then the scheduler view, the way the operator opens it.
    page.click("#btn-open-scheduler")
    page.wait_for_selector("#scheduler-view:not(.hidden)", timeout=30000)

    # The read model is sampled *around* the panel's own reading, so the
    # two readings are bracketed: the panel drew its durations at some
    # moment between the two samples, and the window between them is
    # the whole of the uncertainty there is.  The first sample is taken
    # as soon as the view is open, because the panel's first drawing is
    # the freshest one it will ever show for this view.
    api_before_at = time.time()
    api_state_before = page.request.get(
        url.rstrip("/") + "/api/scheduler/state",
        headers={GUARD_HEADER: GUARD_VALUE},
    ).json()

    page.wait_for_timeout(1000)

    # The moment the model behind the panel was made.  The panel draws
    # it, and the model it was fed carries the very same moment — in
    # UTC, which is the form a stamp can be read in (see the note on
    # the moment below).
    read_started = time.monotonic()

    if parity:
        # The panel is given the time to draw the read model it was
        # fed: the rows on the screen have to belong to that model
        # before they are compared with it.
        running, panel_state = _wait_for_panel_parity(page, served_states)
        # The panel has just drawn that model, so the stamp it carries
        # now is that model's own moment.
        panel_drawn = page.inner_text("#scheduler-view-generated-at").strip()
    else:
        # The moment the model behind the panel was made is read
        # **before** the rows: the stamp is never newer than the rows
        # it goes with.
        panel_drawn = page.inner_text("#scheduler-view-generated-at").strip()
        # The number of the answers the server gave the panel is counted
        # **before** the panel is read: an answer that lands during the
        # reading was never fed to the panel, so it is not among the
        # answers the drawing on the screen was drawn from.
        served_count = len(served_states)
        running = read_running(page)
        # The read model the panel was fed: the last answer the server
        # gave the panel's own poll before the panel was read.  The
        # panel draws what it read at its last poll, so this is the
        # model the rows above were drawn from.
        panel_state = served_state(served_states[:served_count], time.time())

    # The moment, in the form a stamp can be read in.
    #
    # The panel **draws** the moment in the reader's own timezone — the
    # server writes UTC and the operator reads their own clock — so the
    # text on the panel is a local reading and not a stamp this driver
    # could parse.  The moment is therefore taken from the model the
    # panel was fed: it carries the very stamp the panel drew, in UTC.
    # What the panel shows is kept beside it as the evidence of what
    # the operator actually reads.
    panel_stamp = (panel_state or {}).get("generated_at") or panel_drawn

    # The capacity widgets and the line, read now.  The panel draws
    # them in one pass, out of one read model, so reading them here
    # reads the same drawing the running plans above came from.
    home = read_capacity(page, "#scheduler-capacity")
    view = read_capacity(page, "#scheduler-view-capacity")
    queue = read_queue(page)
    cards = read_cards(page, CARD_SELECTOR)
    panel_read_at = time.time()

    # The read model, read through the same session, straight after the
    # panel was read: the two readings are one moment apart, because
    # nothing that costs time comes between them — except what a case
    # asks for on purpose.
    #
    # A case may hold the two readings apart on purpose, to ask what a
    # slow host does to the comparison.  The number of seconds comes
    # from the environment; it is a seam for the case, not a knob an
    # operator has.
    held_apart = float(os.environ.get("PDT_PANEL_READ_GAP_SECONDS", "0") or 0)
    if held_apart > 0:
        time.sleep(held_apart)
    api_state = page.request.get(
        url.rstrip("/") + STATE_PATH,
        headers={GUARD_HEADER: GUARD_VALUE},
    ).json()
    api_read_at = time.time()

    # How far apart the two readings are: the interval in which the
    # clock may have moved between them.
    read_gap = round(api_read_at - panel_read_at, 3)

    # How far the client travelled between the two reads, and how far
    # apart the two *models* were: the second is the answer that
    # counts, because the panel may be drawing a model that is older
    # than the read that fetched it.
    client_gap = time.monotonic() - read_started
    model_gap = model_gap_seconds(panel_stamp, api_state.get("generated_at"))

    # The read model is sampled **again**, on the far side of the
    # panel's own reading: the sample taken before the panel was read
    # and this one bracket the panel's drawing, and the window between
    # the two is the whole of the uncertainty there is.
    api_after_at = time.time()
    api_state_after = page.request.get(
        url.rstrip("/") + "/api/scheduler/state",
        headers={GUARD_HEADER: GUARD_VALUE},
    ).json()

    # The screenshot is evidence and not an input, so it is taken after
    # both readings rather than between them.
    page.screenshot(path=str(screens / "scheduler.png"), full_page=True)

    observations = []
    for step in steps:
        action = step["action"]
        plan = step["plan"]
        via = step.get("via", "panel")
        started = time.time()
        if via == "api":
            # The panel draws no button for this one, so the command is
            # issued — on the same session, with the same header.
            body = issue_command(page, url, action, plan)
            api_outcome = str(body.get("outcome") or "")
            detail = detail_text(body.get("detail"))
        else:
            press_queue_button(page, action, plan)
            api_outcome = ""
            detail = ""
        # The panel reads its model again when the view is opened, and
        # the listing it reads is served from a short-lived cache — so
        # the view is opened again to see what the command produced.
        settle(page, step, api_outcome)
        if via == "api":
            outcome = api_outcome
        else:
            outcome = outcome_text(page)
            detail = page.inner_text("#scheduler-action-detail").strip()
        observations.append({
            "action": action,
            "plan": plan,
            "via": via,
            "outcome": outcome,
            "detail": detail,
            "capacity": read_capacity(page, "#scheduler-view-capacity"),
            "queue": read_queue(page),
            "running": read_running(page),
            "cards": read_cards(page, CARD_SELECTOR),
            "model": read_model(page),
            "seconds": round(time.time() - started, 2),
        })
        page.screenshot(path=str(screens / ("step-" + action + ".png")), full_page=True)

    print(json.dumps({
        "home": home,
        "view": view,
        "queue": queue,
        "running": running,
        "cards": cards,
        "api": api_state,
        "panel_generated_at": panel_stamp,
        "panel_generated_at_drawn": panel_drawn,
        "api_generated_at": api_state.get("generated_at"),
        "read_gap_seconds": model_gap,
        "client_read_gap_seconds": client_gap,
        "api_before": api_state_before,
        "api_after": api_state_after,
        "api_window_sec": round(api_after_at - api_before_at, 3),
        "panel_state": panel_state,
        "read_gap": read_gap,
        "steps": observations,
        "requests": [entry for entry in seen if entry["source"] == "panel"],
        "api_actions": api_actions,
    }, ensure_ascii=False))
    browser.close()
'''


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _free_port() -> int:
    """Bind to an ephemeral loopback port and return its number."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _port_is_free(port: int) -> bool:
    """Whether the port can be bound again.

    The check binds the way a *server* binds — with ``SO_REUSEADDR`` —
    because that is the question being asked.  A plain bind would answer
    "no" for a port whose connections are still in ``TIME_WAIT``, which
    says nothing about whether anything is still listening on it.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def _utcnow_iso() -> str:
    """Now, the way the state database writes timestamps."""
    return (
        datetime.now(tz=timezone.utc)
        .replace(microsecond=0)
        .strftime("%Y-%m-%dT%H:%M:%SZ")
    )


def _rows(db_path: Path, sql: str, params: Sequence[Any] = ()) -> List[Dict[str, Any]]:
    """Read rows out of the state database.

    The case only ever *reads* the scheduler's tables: a row the test
    wrote itself would be a fact the test made up, and a scheduler that
    reads a made-up row has demonstrated nothing.
    """
    connection = sqlite3.connect(str(db_path))
    connection.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in connection.execute(sql, tuple(params)).fetchall()]
    finally:
        connection.close()


def _group_members(pgid: int) -> List[int]:
    """The pids of every process in the process group *pgid*.

    Read from the process table rather than from anything a process
    said about itself: the group is a real group, and the membership is
    taken from where the operating system keeps it.
    """
    listing = subprocess.run(
        ["ps", "-A", "-o", "pid=,pgid="],
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    members: List[int] = []
    for line in listing.splitlines():
        fields = line.split()
        if len(fields) != 2:
            continue
        pid, group = int(fields[0]), int(fields[1])
        if group == pgid:
            members.append(pid)
    return members


def _process_command(pid: int) -> str:
    """The command line of the process *pid*, or the empty string.

    The two ``w`` options are load-bearing: ``ps`` cuts the command
    column down to the width of the screen it believes it is writing to
    — eighty columns when it cannot find one — and the stand-in's
    command line is longer than that, so a cut line ends halfway through
    the file name.  The cut command is not a wrong answer, it is a
    partial one, and a partial command line is read as "this is not the
    process I installed".  ``-ww`` turns the cutting off.
    """
    result = subprocess.run(
        ["ps", "-ww", "-o", "command=", "-p", str(pid)],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout.strip()


def _process_pgid(pid: int) -> Optional[int]:
    """The process group *pid* belongs to, or ``None``."""
    result = subprocess.run(
        ["ps", "-o", "pgid=", "-p", str(pid)],
        capture_output=True,
        text=True,
        check=False,
    )
    fields = result.stdout.split()
    if not fields:
        return None
    try:
        return int(fields[0])
    except ValueError:
        return None


def _driver_env() -> Dict[str, str]:
    """The environment the browser driver runs under.

    ``$HOME`` is pointed back at the home the run was launched with (the
    hermetic environment redirects it), so that Playwright finds the
    browser binaries it installed there.

    ``PDT_CASE_BACKEND_DIR`` is where the case's own module lives: the
    driver runs the case's panel rules rather than a copy of them, so
    there is one definition of what the panel means.
    """
    env = dict(os.environ)
    real_home = os.environ.get("PDT_TEST_REAL_HOME")
    if real_home:
        env["HOME"] = real_home
    env["PDT_CASE_BACKEND_DIR"] = str(BACKEND_DIR)
    return env


def _playwright_interpreter() -> Optional[str]:
    """An interpreter that can import ``playwright``, or ``None``.

    Two candidates, in order: the interpreter running pytest, and the
    interpreter behind a ``playwright`` command on ``PATH`` — the
    command is a Python entry point, so its shebang names an
    interpreter that has the package installed.  Nothing is hard-coded:
    both are read out of the environment.
    """
    candidates = [sys.executable]

    command = shutil.which("playwright")
    if command:
        try:
            first_line = Path(command).read_text(
                encoding="utf-8", errors="replace"
            ).splitlines()[0]
        except (OSError, IndexError):
            first_line = ""
        if first_line.startswith("#!"):
            parts = shlex.split(first_line[2:].strip())
            interpreter = ""
            if parts:
                if os.path.basename(parts[0]) == "env" and len(parts) > 1:
                    interpreter = parts[1]
                else:
                    interpreter = parts[0]
            if "python" in interpreter:
                candidates.append(interpreter)

    for candidate in candidates:
        try:
            probe = subprocess.run(
                [candidate, "-c", "import playwright.sync_api"],
                capture_output=True,
                timeout=60,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if probe.returncode == 0:
            return candidate
    return None


def _http(
    base_url: str,
    path: str,
    *,
    method: str = "GET",
    body: Optional[bytes] = None,
    timeout: float = 30.0,
) -> Tuple[int, Any]:
    """One HTTP request against the running server; return ``(status, body)``.

    Every request carries the guard's header — the same header the
    frontend's own API client carries, and the one the server refuses to
    answer without.
    """
    request = urllib.request.Request(
        f"{base_url}{path}",
        data=body,
        method=method,
        headers={
            REQUEST_HEADER: REQUEST_HEADER_VALUE,
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = response.status
            payload = response.read()
    except urllib.error.HTTPError as exc:
        status = exc.code
        payload = exc.read() if exc.fp else b""
    try:
        return status, json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return status, payload


def _phase_of(world: "_World", plan_id: str) -> str:
    """The phase the state machine holds for one plan.

    The panel does not draw a phase any more — the two tables that
    remain are the queue and the running plans, and neither of them
    carries one — so the phase is read where it is written: the state
    machine's own routing table.
    """
    for row in world.routing_rows():
        if str(row["plan_id"]) == plan_id:
            return str(row["current_phase"])
    return ""


#: How many seconds each unit of a duration stands for.
_DURATION_UNITS = {"h": 3600, "m": 60, "s": 1}

#: The units the panel writes its durations in, in the panel's own
#: words: 「5 秒」, 「30 分 30 秒」, 「1 小时 12 分」.
_DURATION_WORDS = {"小时": "h", "分": "m", "秒": "s"}

#: A duration as the panel writes it: a number and a unit, in the
#: panel's words or in the short form.
_DURATION_PATTERN = re.compile(r"(\d+)\s*(小时|分|秒|h|m|s)")


def _duration_seconds(text: str) -> Tuple[Optional[int], int]:
    """The panel's duration text, in seconds, and the slack it left out.

    The panel draws how long a plan has been running as a duration —
    「5 秒」, 「30 分 30 秒」, 「1 小时 12 分」 — and the read model
    carries a number of seconds.  The two are the same fact, so
    comparing them needs the text turned back into seconds.  The short
    form (``45s``, ``1m 3s``) is read as well: it is the same fact
    written in letters, and a text that is not a duration at all — the
    dash the panel draws for a plan that never ran — is no duration.

    The drawing leaves out what it does not show: an hour and a half is
    drawn as 「1 小时 12 分」, and the seconds are gone.  The second
    number this returns is how many seconds the drawing may have left
    out — the comparison may be that much off and still be right.
    """
    raw = str(text).strip()
    matches = list(_DURATION_PATTERN.finditer(raw))
    if not matches:
        return None, 0
    # Every character of the drawing has to be part of a duration: a
    # duration with something else in it is not a duration.
    drawn = "".join(match.group(0) for match in matches)
    if drawn.replace(" ", "") != raw.replace(" ", ""):
        return None, 0
    total = 0
    units = set()
    for match in matches:
        unit = _DURATION_WORDS.get(match.group(2), match.group(2))
        total += int(match.group(1)) * _DURATION_UNITS[unit]
        units.add(unit)
    slack = 0
    if "s" not in units:
        slack = 59 if "m" in units else 3599
    return total, slack


def _panel_clock(carried: Dict[str, Any]) -> int:
    """The clock the panel draws for a running row, in seconds.

    The panel draws the **plan** clock — ``running_sec``, the time
    since the plan itself started — and falls back to the **slot**
    clock — ``elapsed_sec``, the time since the slot was acquired —
    when the plan clock is missing.  The two are not two readings of
    the same fact: the slot clock starts again at zero whenever the
    scheduler restarts, and the plan clock does not.  The comparison
    has to be made against the same number the panel chose: the slot
    clock is a different fact, and the distance between the two facts
    is not the distance between the two readings.

    The fallback is nullish, and it has to be: a plan that started a
    moment ago has a plan clock of ``0``, and a falsy test would throw
    that number away and read the slot clock instead.

    This is the same rule the panel itself applies
    (``frontend/app.js``: ``item.running_sec ?? item.elapsed_sec``),
    so the comparison reads the clock the panel drew.
    """
    running = carried.get("running_sec")
    if running is None:
        running = carried.get("elapsed_sec")
    return int(running or 0)


def _elapsed_bound(report: Dict[str, Any]) -> float:
    """How far apart the two readings' durations may be, in seconds.

    The bound is the distance between the two moments the two models
    were made — the driver reports it — and two seconds more for the
    rounding on both sides: the stamps are written to the second and
    the durations are whole seconds.  Two seconds is the floor: on a
    box that answers at once, that is what the two readings may differ
    by.
    """
    gap = float(report.get("read_gap_seconds") or 0.0)
    return max(2.0, gap + 2.0)
def _clock_readings(row: Dict[str, Any]) -> List[int]:
    """The clocks a running row carries, in seconds.

    A running plan is measured twice: ``running_sec`` is the plan's own
    clock — how long the plan has been at it — and ``elapsed_sec`` is
    the slot's clock — how long the slot has been held.  The panel draws
    the plan's clock and falls back to the slot's clock for a listing
    that carries no plan clock, so the case cannot tell which of the
    two the panel drew; both are read here, and the panel's number has
    to fit between them either way.

    This is the **interval** reading of the same row: ``_panel_clock``
    answers "which clock did the panel draw", this one answers "which
    clocks could it have drawn".  The comparison needs both: the first
    to hold the panel to the clock it chose, the second to keep the
    assertion honest about a listing that carries no plan clock.

    A row that carries no plan clock is described in full as well, so a
    bound can be taken from either of the two clocks it carries.
    """
    values: List[int] = []
    for name in ("running_sec", "elapsed_sec"):
        value = row.get(name)
        if value is not None:
            values.append(int(value))
    return values


# ---------------------------------------------------------------------------
# The panel's own readers: the cards it draws, and the models it was fed
# ---------------------------------------------------------------------------


#: The panel's one list, and the card it draws in it.
#:
#: The panel used to draw three blocks — the queue, the running plans
#: and the terminal plans — and every one of them a table.  It draws
#: one list now: every plan the scheduler knows about is one card in
#: it, and the card says which group it belongs to through its own
#: ``data-span`` attribute.
PLAN_LIST_SELECTOR: str = "#scheduler-plan-list"

#: The card the panel draws in that list.
CARD_SELECTOR: str = "#scheduler-plan-list .scheduler-plan-card"

#: The groups the cards are drawn in.  The group is the card's
#: own attribute, so a card is found by the group it says it is in:
#: what works, what waits, and what needs the operator.
QUEUE_CARD_SELECTOR: str = (
    '#scheduler-plan-list .scheduler-plan-card[data-span="queued"]'
)
RUNNING_CARD_SELECTOR: str = (
    '#scheduler-plan-list .scheduler-plan-card[data-span="running"]'
)
ATTENTION_CARD_SELECTOR: str = (
    '#scheduler-plan-list .scheduler-plan-card[data-span="attention"]'
)


def read_cards(page: Any, selector: str) -> List[Dict[str, Any]]:
    """The cards the panel draws, read in one go.

    The panel redraws its cards whenever it reads the model again, so a
    card that was located a moment ago may be gone by the time it is
    read.  Reading them all in one evaluation avoids that race: what is
    read is what is on the page at that moment.

    A card is read as what the card itself says:

    * the plan it is about — the card's own ``data-plan-id``;
    * the group it is drawn in — the card's own ``data-span``;
    * the phase — the header's own span, which the panel writes as
      「the label（the raw phase）」;
    * the facts it carries — every ``data-fact`` attribute the
      renderer gave it, read by its own name;
    * the buttons it offers — every action in the card's own actions
      row.
    """
    return page.eval_on_selector_all(
        selector,
        """cards => cards.map(card => {
               const facts = {};
               card.querySelectorAll('[data-fact]').forEach(node => {
                   facts[node.dataset.fact] = (node.dataset.value || '').trim();
               });
               const header = card.querySelector('.scheduler-plan-header');
               const phase = header
                   ? header.querySelector('span:not([data-fact])')
                   : null;
               const actions = Array.from(
                   card.querySelectorAll(
                       '.scheduler-row-actions button.scheduler-action'
                   )
               ).map(button => (button.dataset.action || '').trim());
               return {
                   plan_id: (card.dataset.planId || '').trim(),
                   span: (card.dataset.span || '').trim(),
                   phase_text: phase ? (phase.innerText || '').trim() : '',
                   facts: facts,
                   actions: actions,
               };
           })""",
    )


def read_queue(page: Any) -> List[Dict[str, Any]]:
    """The line, as the panel draws it.

    The panel draws the waiting plans as **cards** — one card per
    plan, in its one list — and the cards are what is read here.  A
    card carries the plan it is about, the group it is drawn in, the
    phase and the facts the panel draws; the place in the line is not
    drawn any more, and the read model is where it is written.
    """
    return read_cards(page, QUEUE_CARD_SELECTOR)


def read_running(page: Any) -> List[Dict[str, Any]]:
    """The running plans, as the panel draws them.

    The panel draws them as cards too, in the same list: a card per
    plan, with the group it is in in its own ``data-span``.  The
    duration the panel draws for a running plan is the card's own
    ``runtime`` fact — the **plan** clock, in the panel's words.
    """
    return read_cards(page, RUNNING_CARD_SELECTOR)


def phase_text(carried: Dict[str, Any]) -> str:
    """The phase text the panel draws for a plan.

    The panel writes the phase as 「the label（the raw phase）」 — the
    label the server sent, and the raw phase in brackets — and a plan
    without a raw phase reads as the label alone.  This is the panel's
    own wording, written down here so that the card and the read model
    are compared in the words the card is written in.
    """
    raw = str(carried.get("phase") or "").strip()
    label = str(carried.get("label") or "").strip() or "未知阶段"
    return f"{label}（{raw}）" if raw else label


#: How the panel writes a phase on a card: the label the server gave,
#: and the raw phase in brackets.  The label is the server's own word,
#: so it is Chinese; the raw phase is the machine's, so it is lower case
#: letters and an underscore.  A card that writes a phase any other way
#: is not writing a phase the panel is allowed to write.
PHASE_TEXT_PATTERN: re.Pattern = re.compile(r"^[^A-Za-z（）]+（[a-z_]+）$")


def card_for(
    cards: List[Dict[str, Any]], plan_id: str
) -> Optional[Dict[str, Any]]:
    """The card of *plan_id*, or ``None`` when the panel draws no card for it.

    The panel draws every plan it knows about as one card, and the
    card says which plan it is about through its own ``data-plan-id``.
    A plan the panel draws no card for is a plan the operator cannot
    see — and that is a fact the case asks about, so it is answered
    with ``None`` rather than with an empty card.
    """
    for card in cards:
        if str(card.get("plan_id")) == str(plan_id):
            return card
    return None


def served_state(
    states: List[Dict[str, Any]], moment: float
) -> Optional[Dict[str, Any]]:
    """The read model the panel was fed by *moment*, or ``None``.

    The panel is fed a model every few seconds and draws the one it
    was fed last; the model that was fed before the panel was read is
    the one its rows were drawn from.  A panel that was never fed one
    has no model, and ``None`` says exactly that rather than a number.
    """
    chosen = None
    for entry in states:
        if entry["at"] <= moment:
            chosen = entry
    return None if chosen is None else chosen["body"]


# ---------------------------------------------------------------------------
# The panel's contract: the clock it draws, and how close two readings of
# that clock have to be
# ---------------------------------------------------------------------------

#: How often the operator's panel re-reads the read model.  The panel
#: draws what it read at its last poll, so a reading of the panel may
#: be this old by the time it is compared with a reading of the API.
#:
#: The number is the panel's own: ``SCHEDULER_POLL_MS = 5000`` in
#: ``frontend/app.js:2429``.
PANEL_POLL_SECONDS: float = 5.0


def _panel_clock_seconds(row: Dict[str, Any]) -> Optional[int]:
    """The clock the panel draws for one running plan, in seconds.

    The panel draws ``item.running_sec ?? item.elapsed_sec``
    (``frontend/app.js:2223``) — the **plan** clock when the read model
    carries one, and the **slot** clock only when it does not.

    The operator's panel is what decides what a row shows, so a
    comparison with the read model has to ask the question the panel
    asked.  Asking the read model for ``elapsed_sec`` alone compares two
    different clocks, and the two do not have to agree: the plan clock
    keeps counting across a scheduler restart, while the slot clock
    starts again from zero.

    ``??`` is not ``||``: a plan clock of **zero** is a number the panel
    draws, so zero is returned rather than treated as missing.
    """
    running = row.get("running_sec")
    if running is not None:
        return int(running)
    elapsed = row.get("elapsed_sec")
    if elapsed is not None:
        return int(elapsed)
    return None


def _panel_parity_bound(read_gap: float, slack: int = 0) -> float:
    """How far the panel's clock and the read model's may differ.

    Three things add up here:

    * the panel draws the model it read at its last poll, and that poll
      is at most one period old (:data:`PANEL_POLL_SECONDS`);
    * the reading itself takes time — *read_gap* is how long between
      the panel's reading and this comparison's;
    * the clock is counted in whole seconds, so two readings of one
      moment can differ by a second — and *slack* is what the drawing
      left out (an hour and a half is drawn ``1h 30m``).

    A negative gap is not a gap: it is read as no gap at all.
    """
    gap = read_gap if read_gap > 0 else 0.0
    return PANEL_POLL_SECONDS + gap + 1 + slack


def _drawn_plan_id(row: Any) -> str:
    """The plan one drawn row is about.

    A drawn row is either a card the panel drew — a mapping with the
    plan in its own ``data-plan-id`` — or the list of cells the
    running table used to draw, whose first cell was the plan.  Both
    are read here, so that the comparison asks the same question
    whichever shape the panel draws its rows in.
    """
    if isinstance(row, dict):
        return str(row.get("plan_id", ""))
    if isinstance(row, (list, tuple)) and row:
        return str(row[0])
    return ""


def _drawn_evictable(row: Any) -> Optional[str]:
    """Whether the panel says a running plan may be interrupted.

    The card the panel draws does not carry the flag — the panel does
    not draw it any more — so a card answers ``None``: there is
    nothing on the screen to compare, and a comparison with nothing
    would prove nothing.  The row of cells the running table used to
    draw carried it, and it is read when it is there.
    """
    if isinstance(row, dict):
        return None
    if isinstance(row, (list, tuple)) and len(row) > 2:
        return str(row[2])
    return None


def _drawn_duration(row: Any) -> str:
    """The duration one drawn row carries.

    The card carries it in its own ``runtime`` fact — the plan clock,
    in the panel's own words — and the row of cells carried it in its
    second cell.
    """
    if isinstance(row, dict):
        facts = row.get("facts") or {}
        return str(facts.get("runtime", ""))
    if isinstance(row, (list, tuple)) and len(row) > 1:
        return str(row[1])
    return ""


def _panel_rows_match(
    drawn: List[Any], model: List[Dict[str, Any]]
) -> Tuple[bool, str]:
    """Whether the panel's running rows say what the read model says.

    *drawn* is the running plans as the panel draws them — one card
    per plan, in the panel's one list — and *model* is the read model's
    own ``running`` list.

    The duration is compared against the clock the **panel** draws
    (:func:`_panel_clock_seconds`), and not against the slot clock: the
    panel is the one that decided what to show, so it is the one whose
    reading is compared.  The two clocks are told apart by
    :func:`_panel_clock_seconds`; the tolerance that lets two readings
    of one clock differ is :func:`_panel_parity_bound`.

    A drawn row may also be the list of cells the running table used
    to draw; the comparison asks the same question either way, and the
    shape of a row is not the question.

    Returns ``(True, "")`` when the two agree, and ``(False, why)``
    with the reason when they do not.
    """
    if len(drawn) != len(model):
        return False, (
            f"the panel draws {len(drawn)} running plans, the read model "
            f"carries {len(model)}"
        )
    for position, (row, carried) in enumerate(zip(drawn, model)):
        if isinstance(row, (list, tuple)) and len(row) < 3:
            return False, (
                f"the panel's running row {position} has {len(row)} cells, "
                f"which is not a row the panel draws"
            )
        plan_id = str(carried.get("plan_id", ""))
        drawn_id = _drawn_plan_id(row)
        if drawn_id != plan_id:
            return False, (
                f"the panel draws {drawn_id!r} as running, the read model says "
                f"{plan_id!r}"
            )
        evictable = _drawn_evictable(row)
        if evictable is not None:
            expected_evictable = "是" if bool(carried.get("evictable")) else "否"
            if evictable != expected_evictable:
                return False, (
                    f"the panel says {plan_id!r} may be interrupted is "
                    f"{evictable!r}; the read model says "
                    f"evictable={carried.get('evictable')!r}"
                )
        duration = _drawn_duration(row)
        drawn_seconds, slack = _duration_seconds(duration)
        if drawn_seconds is None:
            return False, (
                f"the panel draws {duration!r} for {plan_id!r}, which is not a "
                f"duration"
            )
        clock = _panel_clock_seconds(carried)
        if clock is None:
            return False, (
                f"the read model carries no clock for {plan_id!r}: neither "
                f"running_sec nor elapsed_sec"
            )
        bound = _panel_parity_bound(0.0, slack)
        if abs(drawn_seconds - clock) > bound:
            return False, (
                f"the panel says {plan_id!r} has been running for "
                f"{drawn_seconds}s, the read model says {clock}s"
            )
    return True, ""


def _panel_drew_the_model(
    drawn: List[Any], model_rows: List[Dict[str, Any]]
) -> Tuple[bool, str]:
    """Whether the panel's running rows are the model's rows, second for second.

    The panel draws one read model.  When it has drawn the model it was
    fed, the duration it draws is that model's own clock — not a clock
    read a moment earlier, and not another clock altogether.

    :func:`_panel_rows_match` answers the same question for a drawing
    that may be one poll period old; this one asks for the drawing of
    **this** model, which is what the comparison is about.

    Returns ``(True, "")`` when the two agree, and ``(False, why)``
    with the reason when they do not.
    """
    matched, why = _panel_rows_match(drawn, model_rows)
    if not matched:
        return False, why
    for row, carried in zip(drawn, model_rows):
        drawn_seconds, slack = _duration_seconds(_drawn_duration(row))
        clock = _panel_clock_seconds(carried)
        if drawn_seconds is None or clock is None:
            # _panel_rows_match has already refused a row without a
            # duration or without a clock: there is nothing left to
            # compare here.
            continue
        if abs(drawn_seconds - clock) > slack:
            return False, (
                f"the panel draws {_drawn_plan_id(row)!r} as running for "
                f"{drawn_seconds}s, the read model it was fed says {clock}s"
            )
    return True, ""


def _wait_for_panel_parity(
    page: Any,
    served_states: List[Dict[str, Any]],
    timeout: float = 20.0,
) -> Tuple[List[Any], Dict[str, Any]]:
    """Wait until the panel draws the read model it was fed.

    The panel is fed a model every few seconds and draws the one it
    was fed last, so the rows on the screen may belong to a model that
    is one poll period old — and, in the moment after a poll, to no
    model at all yet.  A comparison is only a comparison of one
    snapshot with itself when the panel has drawn the model it was
    fed, so the case waits for that before it compares anything.

    The models served **before** the panel is read are the ones the
    rows may belong to: a response that arrives while the panel is
    being read must not be taken for the model the panel drew.  The
    count of the served models is taken before the panel is read for
    that reason.

    Returns the rows the panel draws and the read model they were
    drawn from.  When the panel has not drawn that model within
    *timeout* seconds, the wait fails with the reason it did not.
    """
    deadline = time.monotonic() + timeout
    why = "the panel has not been fed a read model yet"
    while True:
        served_count = len(served_states)
        drawn = read_running(page)
        model = served_state(served_states[:served_count], time.time())
        if model is None:
            why = "the panel has not been fed a read model yet"
        else:
            matched, why = _panel_drew_the_model(
                drawn, list(model.get("running") or [])
            )
            if matched:
                return drawn, model
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"the panel did not draw the read model it was fed within "
                f"{timeout:g}s: {why}"
            )
        page.wait_for_timeout(200)


# ---------------------------------------------------------------------------
# The world: a server, a database, a plans tree, and the plans in them
# ---------------------------------------------------------------------------


class _World:
    """One end-to-end world.

    Everything in here is real: the server is a child process, the
    state is a SQLite file, the plans are directories, and the executor
    is a child process with a pid the operating system knows.
    """

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.plans_dir = self.root / "plans"
        self.db_path = self.root / "state.db"
        self.logs_dir = self.root / "logs"
        self.settings_path = self.root / "scheduler-settings.yaml"
        self.launcher_path = self.root / "launch_server.py"
        self.port = _free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.proc: Optional[subprocess.Popen] = None
        self._log_handle: Optional[Any] = None
        #: The order the plans were put in the line in, read from the
        #: plan facts *before* the scheduler ever ran.
        self.backfill_order: List[str] = []
        #: The phase each plan was imported into, read back before the
        #: scheduler ever ran.
        self.imported_phases: Dict[str, str] = {}

        for directory in (self.plans_dir, self.logs_dir):
            directory.mkdir(parents=True, exist_ok=True)

        self._write_settings()
        self._write_launcher()
        self._import_plans()

    # -- the pieces ---------------------------------------------------------

    def _write_settings(self) -> None:
        """Write the settings file the scheduler is told to read.

        The numbers are the ones the case is about: the scheduler is on,
        it changes what it decides (not a dry run), four plans may run
        at once, a young run is protected for ten minutes, and the tick
        is short.
        """
        self.settings_path.write_text(
            "scheduler:\n"
            "  enabled: true\n"
            "  dry_run: false\n"
            "  capacity: {0}\n"
            "  min_runtime_seconds: {1}\n"
            "  tick_seconds: {2}\n"
            "  command_timeout_seconds: 30\n".format(
                CAPACITY, MIN_RUNTIME_SECONDS, TICK_SECONDS
            ),
            encoding="utf-8",
        )

    def _write_launcher(self) -> None:
        """Write the launcher that boots the server on this port."""
        self.launcher_path.write_text(_LAUNCHER_SOURCE, encoding="utf-8")

    def _import_plans(self) -> None:
        """Import the plans: their artifacts, and their place in the machine.

        Two halves, and both are the production ones:

        * the **artifacts** — the plan directory the import lane writes
          (``prd.json``, ``tasks.json``) and the project directory the
          plan works in;
        * the **phase** — the row the state machine holds for a plan
          that has just entered it, written through the repository's own
          bootstrap insert.

        The import lane itself needs a model to write a plan, and this
        case cannot call one.  What the scheduler consumes is the pair
        above, and the pair is what is written here.
        """
        for plan_id in PLAN_IDS:
            plan_dir = self.plans_dir / plan_id
            project_dir = plan_dir / "project"
            project_dir.mkdir(parents=True, exist_ok=True)
            (plan_dir / "prd.json").write_text(
                json.dumps(
                    {
                        "title": plan_id,
                        "overview": "A plan imported by the scheduler e2e case.",
                        "constraints": "",
                        "acceptance": "",
                        "decision_points": [],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (plan_dir / "tasks.json").write_text(
                json.dumps(
                    {
                        "requirement": "A plan imported by the scheduler e2e case.",
                        "tasks": [
                            {
                                "id": f"{plan_id}-1",
                                "title": "The one task this plan has",
                                "description": "The e2e plan waits in the line.",
                                "test_command": "true",
                                "project_dir": str(project_dir),
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

        if str(BACKEND_DIR) not in sys.path:
            sys.path.insert(0, str(BACKEND_DIR))
        from plan_state import PlanState
        from state_machine.db.connection import open as open_db
        from state_machine.db.schema import migrate
        from state_machine.repositories.routing_repository import RoutingRepository

        connection = open_db(self.db_path)
        try:
            migrate(connection)
            routing = RoutingRepository(connection)
            for plan_id in PLAN_IDS:
                routing.insert(plan_id, QUEUED_PHASE)
        finally:
            connection.close()

        # The state machine's own transition, the one the import lane
        # makes right after it has seeded the routing row.
        for plan_id in PLAN_IDS:
            PlanState(self.plans_dir / plan_id).transition_to(QUEUED_PHASE)

        # The order the plans will be put in the line in, read from the
        # plan facts while they are still pristine: the backfill sorts
        # the waiting plans by their own moment and then by their id,
        # and this is that order.
        routing_rows = self.routing_rows()
        self.imported_phases = {
            str(row["plan_id"]): str(row["current_phase"]) for row in routing_rows
        }
        self.backfill_order = [
            str(row["plan_id"])
            for row in sorted(
                routing_rows, key=lambda row: (row["updated_at"], row["plan_id"])
            )
        ]

    # -- the server ---------------------------------------------------------

    def _server_env(self) -> Dict[str, str]:
        """The environment the server is booted with."""
        env = dict(os.environ)
        env.update(
            {
                "PDT_STATE_DB_PATH": str(self.db_path),
                "PDT_PLANS_DIR": str(self.plans_dir),
                # The one substitution this directory is allowed to make:
                # the executor, through the production seam.
                "PDT_EXECUTOR_CMD": "{0} -u {1}".format(
                    shlex.quote(str(VENV_PYTHON)), shlex.quote(str(EXECUTOR_FIXTURE))
                ),
                # The stand-in forks one more process into its own group,
                # so the teardown's claim ("the group goes down with it")
                # is a claim about a group that really has more than one
                # member.
                "PDT_E2E_SPAWN_GRANDCHILD": "1",
                # The provider chain is CC Switch's to serve, and CC Switch
                # is another application: nothing in this repository starts
                # it.  Without this the server's lifespan asks
                # ``127.0.0.1:4000`` for a chain nobody serves, the request
                # is refused, and the child exits before it ever listens —
                # which is what the container CI runner sees, because it has
                # no CC Switch either.  The plans here are run by the
                # deterministic stand-in, so no provider is ever asked for
                # anything and "inherit" is the honest setting: the same
                # answer the sibling end-to-end suites give their servers
                # for the same reason (see
                # ``tests/e2e/test_stop_resume_ui_e2e.py``).
                "PDT_PROVIDER_MODE": "inherit",
                # A capacity file that does not exist = "no rules configured",
                # so the operator's own capacity file is never read.
                "PDT_PROVIDER_CAPACITY_FILE": str(
                    self.root / "absent-provider-capacity.yaml"
                ),
                "PYTHONPATH": os.pathsep.join(
                    [str(REPO_ROOT), str(BACKEND_DIR), env.get("PYTHONPATH", "")]
                ),
            }
        )
        # A stale secret descriptor must never be closed by a process
        # that never owned it — see the sibling end-to-end cases.
        for key in [k for k in env if k.startswith("PDT_SECRET_FD_")]:
            env.pop(key, None)
        return env

    def start(self) -> None:
        """Boot the server and wait until it answers."""
        log_handle = (self.logs_dir / "server.log").open("wb")
        self._log_handle = log_handle
        self.proc = subprocess.Popen(
            [
                str(VENV_PYTHON),
                str(self.launcher_path),
                str(BACKEND_DIR),
                str(self.settings_path),
                str(self.port),
            ],
            cwd=str(BACKEND_DIR),
            env=self._server_env(),
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        self._wait_for_server()

    def _wait_for_server(self, timeout: float = 60.0) -> None:
        """Block until the server answers on ``/health``."""
        deadline = time.monotonic() + timeout
        last = ""
        while time.monotonic() < deadline:
            try:
                status, _ = _http(self.base_url, "/health", timeout=2.0)
                if 200 <= status < 300:
                    return
                last = f"status {status}"
            except (urllib.error.URLError, ConnectionResetError, OSError) as exc:
                last = repr(exc)
            time.sleep(0.2)
        raise AssertionError(
            f"the server on {self.base_url} did not come up within {timeout}s; "
            f"the last answer was {last}"
        )

    def kill9(self) -> None:
        """Kill the server the way a crash kills it: ``SIGKILL``, no cleanup.

        The signal is deliberately brutal.  A shutdown that runs would
        give the scheduler the chance to put its state in order, and the
        question this case asks is what happens when it gets **no**
        chance.
        """
        if self.proc is None:
            return
        try:
            os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        self.proc = None
        self._wait_for_port_free()

    def _wait_for_port_free(self, timeout: float = 30.0) -> None:
        """Wait until the port can be bound again."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if _port_is_free(self.port):
                return
            time.sleep(0.1)
        raise AssertionError(f"port {self.port} was still taken after {timeout}s")

    # -- what the scheduler says -------------------------------------------

    def scheduler_state(self) -> Dict[str, Any]:
        """The read model, as the API answers it."""
        status, payload = _http(self.base_url, "/api/scheduler/state")
        assert status == 200, f"the read model was answered with {status}: {payload!r}"
        assert isinstance(payload, dict), f"the read model is not a document: {payload!r}"
        return payload

    def listing(self) -> List[Dict[str, Any]]:
        """The plans the API lists, terminal ones included."""
        status, payload = _http(self.base_url, "/api/plans?include_terminal=true")
        assert status == 200, f"the listing was answered with {status}: {payload!r}"
        rows = payload if isinstance(payload, list) else payload.get("plans", [])
        return list(rows)

    def queue_rows(self) -> List[Dict[str, Any]]:
        """The line, as the scheduler's own table holds it."""
        return _rows(
            self.db_path,
            "SELECT plan_id, seq, priority, promote_order FROM scheduler_queue "
            "ORDER BY seq",
        )

    def slot_rows(self) -> List[Dict[str, Any]]:
        """The slots, as the scheduler's own table holds them."""
        return _rows(
            self.db_path,
            "SELECT plan_id, acquired_at FROM scheduler_slot ORDER BY plan_id",
        )

    def working_directories(self) -> Dict[str, str]:
        """The directory each plan works in, as the scheduler's own row holds it.

        The row is the execution row, and its ``project_dir`` is the
        directory the plan really works in — the same fact the read
        model's running rows carry as their ``workspace``.
        """
        return {
            str(row["plan_id"]): str(row["project_dir"] or "")
            for row in _rows(
                self.db_path,
                "SELECT plan_id, project_dir FROM plan_execution ORDER BY plan_id",
            )
        }

    def exec_rows(self) -> List[Dict[str, Any]]:
        """The execution rows: the pid the spawn recorded, and its status."""
        return _rows(
            self.db_path,
            "SELECT plan_id, exec_pid, exec_status FROM plan_execution "
            "ORDER BY plan_id",
        )

    def routing_rows(self) -> List[Dict[str, Any]]:
        """The plans' phases, and when they were last written."""
        return _rows(
            self.db_path,
            "SELECT plan_id, current_phase, updated_at FROM plan_routing "
            "ORDER BY plan_id",
        )

    def queue_plan_ids(self) -> List[str]:
        """The line, as the server orders it, with the plan ids on it.

        The read model carries the line in the production order but does
        not name the plans on it; the table does.  The two are joined
        here on the number the line and the table share.
        """
        by_seq = {int(row["seq"]): str(row["plan_id"]) for row in self.queue_rows()}
        order: List[str] = []
        for item in self.scheduler_state()["queue"]:
            plan_id = by_seq.get(int(item["seq"]))
            assert plan_id is not None, (
                f"the line names the number {item['seq']}, which no row holds: "
                f"{self.queue_rows()!r}"
            )
            order.append(plan_id)
        return order

    # -- the panel ----------------------------------------------------------

    def drive(
        self, steps: Sequence[Dict[str, Any]], parity: bool = False
    ) -> Dict[str, Any]:
        """Drive the panel through *steps* and report what it did.

        A step names an action and a plan, and says how the action is
        issued: ``"via": "panel"`` presses the button the panel drew
        (the queue card's own button), and ``"via": "api"`` issues the
        command the panel draws no button for.  Nothing is simulated —
        the browser clicks the panel's own buttons and the report is
        what the panel then shows.

        With *parity* the driver waits until the panel has drawn the
        read model it was fed, and reports that model as
        ``panel_state``: the rows on the screen belong to that model and
        to no other, so they may be compared with it.
        """
        # The one judgment, not one of this file's own: a browser that
        # cannot be driven fails the run on CI and skips it anywhere
        # else, and either way it says the case is not evidence --
        # 面板未被驱动，不能作为证据.
        interpreter = interpreter_or_skip(_playwright_interpreter())

        script = self.root / "drive_panel.py"
        script.write_text(_PANEL_DRIVER_SOURCE, encoding="utf-8")
        result = subprocess.run(
            [
                interpreter,
                str(script),
                f"{self.base_url}/",
                json.dumps(list(steps), ensure_ascii=False),
                str(SCREEN_DIR),
                "1" if parity else "0",
            ],
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
            env=_driver_env(),
        )
        if result.returncode != 0:
            combined = f"{result.stdout}\n{result.stderr}"
            browser_failure_or_skip(combined, result.returncode)
        return json.loads(result.stdout.strip().splitlines()[-1])

    # -- the teardown -------------------------------------------------------

    def teardown(self) -> None:
        """Kill everything this world started, and prove nothing is left.

        The server first, then the executors: an executor whose parent
        is still alive becomes a zombie the moment it is killed, and a
        zombie is a process that is still in the table.

        The server is killed by process group (it was given a session of
        its own), and each executor by the group it leads — the group
        the grandchild is in, so the grandchild goes down with it.
        """
        errors: List[str] = []

        executor_pids = self._exec_pids_from_db()
        groups: Dict[int, str] = {}
        for plan_id, pid in executor_pids.items():
            pgid = _process_pgid(pid)
            if pgid is not None and pgid > 1 and pgid != os.getpgid(0):
                groups[pgid] = plan_id

        if self.proc is not None:
            try:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
            self.proc = None

        for pgid in groups:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        for pid in executor_pids.values():
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass

        # The processes need a moment to leave the table: a killed
        # process is reaped by the system, and a reaped process is gone
        # only after the system has done it.
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if not any(_group_members(pgid) for pgid in groups):
                break
            time.sleep(0.2)

        for pgid, plan_id in groups.items():
            members = _group_members(pgid)
            if members:
                errors.append(
                    f"the executor of {plan_id} left {members} in process "
                    f"group {pgid}"
                )
        for plan_id, pid in executor_pids.items():
            if _process_command(pid):
                errors.append(f"the executor of {plan_id} (pid {pid}) is still alive")

        if self._log_handle is not None:
            try:
                self._log_handle.close()
            except Exception:  # noqa: BLE001 — closing a log must not fail a test
                pass
            self._log_handle = None

        try:
            if not _port_is_free(self.port):
                errors.append(
                    f"port {self.port} was still taken after the teardown"
                )
        except OSError as exc:  # pragma: no cover — the check reports, not raises
            errors.append(f"port {self.port} was still taken after the teardown: {exc}")

        assert not errors, "the teardown left something behind:\n  " + "\n  ".join(errors)

    def _exec_pids_from_db(self) -> Dict[str, int]:
        """The pids the scheduler recorded, read out of the database."""
        if not self.db_path.exists():
            return {}
        pids: Dict[str, int] = {}
        for row in self.exec_rows():
            pid = row.get("exec_pid")
            if pid:
                pids[str(row["plan_id"])] = int(pid)
        return pids


# ---------------------------------------------------------------------------
# The seam: is the process the scheduler recorded really the fixture?
# ---------------------------------------------------------------------------


def _assert_seam(world: _World) -> Dict[str, int]:
    """The seam self-check; return the pid each plan's executor has.

    The scheduler records the pid of the process it spawned, and the
    facts reader trusts that pid: a plan is "working" because the
    process behind it is still there.  So the pid has to be *right*.

    The check is deliberately blunt: the command line must name the
    stand-in this suite installed, and must not name the production
    executor.  A run that fails this has not tested what it claims to
    test, so it fails everywhere and not only here.
    """
    rows = world.exec_rows()
    assert rows, "the scheduler recorded no executor at all"

    pids: Dict[str, int] = {}
    for row in rows:
        plan_id = str(row["plan_id"])
        pid = row.get("exec_pid")
        assert pid, f"{plan_id} has an execution row without a pid: {row!r}"
        pid = int(pid)
        command = _process_command(pid)
        assert command, (
            f"the pid {pid} the scheduler recorded for {plan_id} is not a "
            f"live process; the run it describes is not running"
        )
        assert "deterministic_executor.py" in command, (
            f"the process behind {plan_id} (pid {pid}) is not the stand-in "
            f"this case installed: {command!r}"
        )
        assert "cli.py" not in command, (
            f"the process behind {plan_id} (pid {pid}) is the production "
            f"executor, not the stand-in: {command!r}"
        )
        pids[plan_id] = pid
    return pids


def _wait_for_executors(world: _World, timeout: float = 90.0) -> Dict[str, int]:
    """Wait until every running plan has a recorded executor pid."""
    deadline = time.monotonic() + timeout
    last: List[Dict[str, Any]] = []
    while time.monotonic() < deadline:
        last = world.exec_rows()
        recorded = {
            str(row["plan_id"]): int(row["exec_pid"])
            for row in last
            if row.get("exec_pid")
        }
        if len(recorded) >= CAPACITY:
            return recorded
        time.sleep(0.2)
    raise AssertionError(
        f"the scheduler recorded fewer than {CAPACITY} executor pids within "
        f"{timeout}s; the execution rows were {last!r}"
    )


def _wait_for_settle(world: _World, timeout: Optional[float] = None) -> Dict[str, Any]:
    """Wait until the scheduler has filled the capacity and settled the line.

    Settled means three things at once: the capacity is used, the line
    is short, and the scheduler's own table holds **exactly** the plans
    that are waiting.

    The last one is not the same moment as the others.  The read model
    leaves a plan that is working out of the line at once, because a
    plan that is working is not in a line; the table is reconciled at
    the start of a tick, so the row of a plan that has just started is
    still in the table until the tick **after** the one that started
    it.  A case that reads the table has to wait for that
    reconciliation: otherwise it reads the line in the middle of the
    tick that started the plans, and the table still carries the plans
    that are working.

    The wait is a wall-clock wait, so its budget follows the host's
    load: a fixed number of seconds is a threshold written for one
    machine on one quiet afternoon, and this suite runs a whole
    scheduler's worth of plans through it.
    """
    if timeout is None:
        timeout = _readiness.readiness_budget_seconds(120.0)
    deadline = time.monotonic() + timeout
    state: Dict[str, Any] = {}
    rows: List[Dict[str, Any]] = []
    while time.monotonic() < deadline:
        state = world.scheduler_state()
        rows = world.queue_rows()
        waiting = {
            str(row["plan_id"])
            for row in world.routing_rows()
            if str(row["current_phase"]) == QUEUED_PHASE
        }
        if (
            state.get("capacity", {}).get("used") == CAPACITY
            and state.get("queue_length") == len(PLAN_IDS) - CAPACITY
            and {str(row["plan_id"]) for row in rows} == waiting
        ):
            return state
        time.sleep(0.2)
    raise AssertionError(
        f"the scheduler did not settle within {timeout}s; the last read model "
        f"was {state!r} and the queue table held {rows!r}"
    )


# ---------------------------------------------------------------------------
# The fixture
# ---------------------------------------------------------------------------


@pytest.fixture
def world(tmp_path):
    """A running server, its own database, its own plans, and its plans in them."""
    the_world = _World(tmp_path)
    try:
        the_world.start()
        _wait_for_settle(the_world)
        yield the_world
    finally:
        the_world.teardown()


# ---------------------------------------------------------------------------
# The tests
# ---------------------------------------------------------------------------


def test_seam_selfcheck(world):
    """The pid the scheduler recorded is the stand-in this case installed.

    Everything else in this file rests on this: the facts reader decides
    that a plan is working by probing the pid the spawn recorded, so a
    pid that names the wrong process makes every later observation a
    description of something else.
    """
    pids = _wait_for_executors(world)
    checked = _assert_seam(world)

    assert set(checked) == set(pids), (
        f"the seam check and the recorded pids disagree: {checked!r} vs {pids!r}"
    )
    assert len(checked) == CAPACITY, (
        f"expected {CAPACITY} executors to be running, found {sorted(checked)}"
    )

    # The pid is the *executor's* own, and the executor leads a process
    # group of its own — the group the teardown signals.
    for plan_id, pid in checked.items():
        pgid = _process_pgid(pid)
        assert pgid is not None, f"{plan_id}'s executor (pid {pid}) has no group"
        assert pgid == pid, (
            f"{plan_id}'s executor (pid {pid}) leads the group {pgid} rather "
            f"than being its own leader"
        )


def test_operator_full_flow(world):
    """The eight phases, in order, against one running deployment.

    Every phase is asserted on what the system *did* — the read model,
    the scheduler's own tables, and the panel the operator looks at —
    and never on the server's memory.
    """
    # The case waits for a whole scheduler to settle; on a host that
    # cannot keep time the wait has no deadline to meet, so the case is
    # skipped rather than failed on the machine's answer.
    _readiness.skip_if_host_unmeasurable()

    _assert_seam(world)
    _wait_for_executors(world)

    # -- phase 1: the import ------------------------------------------------
    #
    # The pair the scheduler consumes: the plan's artifacts on disk, and
    # the plan's place in the state machine.
    for plan_id in PLAN_IDS:
        plan_dir = world.plans_dir / plan_id
        assert (plan_dir / "prd.json").is_file(), f"{plan_id} has no prd.json"
        assert (plan_dir / "tasks.json").is_file(), f"{plan_id} has no tasks.json"
        assert (plan_dir / "project").is_dir(), f"{plan_id} has no project directory"

    # Every plan entered the state machine in the phase the import puts
    # a plan in — read back before the scheduler ever ran.
    assert world.imported_phases == {
        plan_id: QUEUED_PHASE for plan_id in PLAN_IDS
    }, f"the plans were imported into {world.imported_phases!r}"

    routing = {
        str(row["plan_id"]): str(row["current_phase"])
        for row in world.routing_rows()
    }
    for plan_id in PLAN_IDS:
        assert plan_id in routing, f"{plan_id} has no row in the state machine"
        assert routing[plan_id] in (QUEUED_PHASE, EXECUTING_PHASE), (
            f"{plan_id} is in the phase {routing[plan_id]!r}, which is neither "
            f"waiting nor working"
        )

    phases = {
        str(row.get("id")): str(row.get("current_phase") or "")
        for row in world.listing()
    }
    for plan_id in PLAN_IDS:
        assert plan_id in phases, f"{plan_id} is not in the listing: {phases!r}"

    # -- phase 2: the enqueue -----------------------------------------------
    #
    # The line is the scheduler's own: these rows were written by the
    # scheduler, because this case never writes them.
    queue_rows = world.queue_rows()
    waiting = [str(row["plan_id"]) for row in queue_rows]
    assert len(waiting) == len(PLAN_IDS) - CAPACITY, (
        f"expected {len(PLAN_IDS) - CAPACITY} plans to be waiting, {waiting!r} are"
    )
    assert set(waiting) == {
        plan_id for plan_id, phase in routing.items() if phase == QUEUED_PHASE
    }, f"the line holds {waiting!r}, which is not the set of waiting plans"
    seqs = [int(row["seq"]) for row in queue_rows]
    assert len(set(seqs)) == len(seqs), f"the line's numbers are not unique: {seqs!r}"
    assert all(seq > 0 for seq in seqs), f"the line's numbers are not positive: {seqs!r}"

    state = world.scheduler_state()
    # The snapshot's capacity carries a source field (the configured
    # capacity or a runtime override), so the comparison takes that
    # field into account -- the shape is still compared for exact
    # equality, so one key too many or too few turns the gate red.
    assert state["capacity"] == {
        "total": CAPACITY,
        "used": CAPACITY,
        "source": "config",
        "queue": len(waiting),
    }, (
        f"the capacity is {state['capacity']!r}"
    )
    assert state["queue_length"] == len(waiting), (
        f"the read model says the line holds {state['queue_length']} plans, "
        f"the table holds {len(waiting)}"
    )
    assert len(world.slot_rows()) == CAPACITY, (
        f"{len(world.slot_rows())} plans hold a slot, {CAPACITY} should"
    )

    # -- phase 3: the backfill ----------------------------------------------
    #
    # A plan that was waiting without a line joins the tail, in the order
    # the plan facts give: the plan's own moment, then its id.  The plans
    # that are still waiting are the tail of that order, and they are in
    # it.
    assert world.backfill_order, "the import recorded no order to backfill in"
    line_order = world.queue_plan_ids()
    assert line_order == world.backfill_order[-len(waiting):], (
        f"the line holds {line_order!r}; the plan facts order the plans "
        f"{world.backfill_order!r}, so the tail should be "
        f"{world.backfill_order[-len(waiting):]!r}"
    )

    # -- phases 4 to 7: the four actions, through the panel -----------------
    #
    # The promotion is applied to the plan at the *back* of the line: a
    # promotion applied to the plan that is already first cannot show
    # that a promotion moves a plan at all.
    head, tail = line_order[0], line_order[1]
    tail_seq = int(
        next(row for row in queue_rows if str(row["plan_id"]) == tail)["seq"]
    )
    head_seq = int(
        next(row for row in queue_rows if str(row["plan_id"]) == head)["seq"]
    )
    before_capacity = world.scheduler_state()["capacity"]

    # The four actions happen in two sessions, in the order the operator
    # pressed them, so each action is judged by what the panel drew
    # right after that action.  The sessions are split where the phase
    # has to be read: the phase the pause parks the plan in is gone by
    # the time the resume has put the plan back, so it is read between
    # the two, from the state machine's own routing table.
    first = world.drive(
        [
            {
                "action": "promote",
                "plan": tail,
                "expect_outcome": PROMOTE_OUTCOME_TEXT,
                "expect_queue_head_seq": tail_seq,
            },
            {
                # The panel draws a pause for a plan that holds a slot;
                # this plan is waiting, so the command is issued rather
                # than pressed.
                "action": "pause",
                "plan": head,
                "via": "api",
                "expect_outcome": APPLIED,
                "expect_queue_absent": head,
            },
        ]
    )
    paused_phase = _phase_of(world, head)
    second = world.drive(
        [
            {
                # Nothing in the panel draws a resume at all, so this
                # command is issued too.
                "action": "resume",
                "plan": head,
                "via": "api",
                "expect_outcome": APPLIED,
                "expect_queue_head_plan": head,
            },
            {
                "action": "start",
                "plan": tail,
                "expect_outcome": BLOCKED_OUTCOME_TEXT,
            },
        ]
    )
    resumed_phase = _phase_of(world, head)

    # -- phase 4: the promotion ---------------------------------------------
    #
    # The scheduler's own tables are read afterwards, for what the four
    # actions together left behind.
    promoted = first["steps"][0]
    assert promoted["outcome"] == PROMOTE_OUTCOME_TEXT, (
        f"the promotion was answered with {promoted['outcome']!r} "
        f"({promoted['detail']!r})"
    )
    # Before the promotion the plan to promote stood second in the line...
    #
    # The panel does not draw the order of the line any more — it draws
    # every waiting plan as a card and says which group the plan is in
    # — so the order is the read model's own statement about the line,
    # and the read model is what the case reads it from.
    before_line = list(first["api"].get("queue") or [])
    assert len(before_line) >= 2, (
        f"the line the read model carries holds {len(before_line)} plans, not "
        f"two: {before_line!r}"
    )
    assert str(before_line[1].get("plan_id")) == tail, (
        f"the read model's second plan in the line is "
        f"{before_line[1].get('plan_id')!r}, not the plan the promotion was "
        f"meant for ({tail!r})"
    )
    assert str(before_line[1].get("seq")) == str(tail_seq), (
        f"the read model's second plan in the line carries the number "
        f"{before_line[1].get('seq')!r}, not the number {tail_seq!r}"
    )
    # ...and after it, it stands first.
    promoted_line = list(promoted["model"].get("queue") or [])
    assert promoted_line, "the read model carries no line after the promotion"
    assert str(promoted_line[0].get("plan_id")) == tail, (
        f"the read model's first plan in the line is "
        f"{promoted_line[0].get('plan_id')!r}, not the promoted plan ({tail!r})"
    )
    assert str(promoted_line[0].get("seq")) == str(tail_seq), (
        f"the read model's first plan in the line carries the number "
        f"{promoted_line[0].get('seq')!r}, not the promoted plan's number "
        f"{tail_seq!r}"
    )
    assert str(promoted_line[0].get("position")) == "1", (
        f"the promoted plan stands at position "
        f"{promoted_line[0].get('position')!r}, not first"
    )
    # The panel draws the promoted plan as a card of the waiting group,
    # and the card says which plan it is about and which phase the plan
    # is in — in the panel's own words.
    promoted_card = card_for(promoted["queue"], tail)
    assert promoted_card is not None, (
        f"the panel draws no card of the waiting group for the promoted plan "
        f"({tail!r}); it draws {promoted['queue']!r}"
    )
    assert promoted_card["span"] == "queued", (
        f"the promoted plan is drawn in the group {promoted_card['span']!r}, "
        f"not the waiting group"
    )
    assert promoted_card["phase_text"] == "排队中（queued）", (
        f"the promoted plan's card reads {promoted_card['phase_text']!r}, not "
        f"the waiting phase in the panel's own words"
    )
    assert PHASE_TEXT_PATTERN.match(promoted_card["phase_text"]), (
        f"the promoted plan's card reads {promoted_card['phase_text']!r}, which "
        f"is not 「the label（the raw phase）」"
    )
    # A promotion moves a plan in the line; it takes no slot.
    assert promoted["capacity"]["used"] == str(before_capacity["used"]), (
        f"the promotion changed the number of running plans: "
        f"{before_capacity['used']} -> {promoted['capacity']['used']}"
    )
    assert promoted["capacity"]["total"] == str(before_capacity["total"]), (
        f"the promotion changed the capacity: {before_capacity['total']} -> "
        f"{promoted['capacity']['total']}"
    )

    # -- phase 5: the pause --------------------------------------------------
    #
    # The paused plan leaves the line: the line is one plan shorter, and
    # the plan's own row is the one that is gone.  The phase is read
    # where it is written — the state machine's own routing table — and
    # the panel says the same thing on the card it draws for the plan.
    paused = first["steps"][1]
    assert paused["outcome"] == APPLIED, (
        f"the pause was answered with {paused['outcome']!r} ({paused['detail']!r})"
    )
    assert paused_phase == STOPPED_PHASE, (
        f"the paused plan is in the phase {paused_phase!r}"
    )
    # The panel draws every plan as one card and says which group the
    # plan is in through the card's own ``data-span``; a paused plan is
    # in the group of the plans that need the operator, and in no other.
    assert card_for(paused["queue"], head) is None, (
        f"the paused plan still holds a place in the line the panel drew: "
        f"{paused['queue']!r}"
    )
    paused_card = card_for(paused["cards"], head)
    assert paused_card is not None, (
        f"the panel draws no card at all for the paused plan ({head!r}); it "
        f"draws {paused['cards']!r}"
    )
    assert paused_card["span"] == "attention", (
        f"the paused plan is drawn in the group {paused_card['span']!r}, not "
        f"the group of the plans that need the operator"
    )
    assert paused_card["phase_text"] == "已停止（stopped）", (
        f"the paused plan's card reads {paused_card['phase_text']!r}, not the "
        f"stopped phase in the panel's own words"
    )
    assert PHASE_TEXT_PATTERN.match(paused_card["phase_text"]), (
        f"the paused plan's card reads {paused_card['phase_text']!r}, which is "
        f"not 「the label（the raw phase）」"
    )
    paused_line = list(paused["model"].get("queue") or [])
    assert len(paused_line) == len(before_line) - 1, (
        f"the line holds {len(paused_line)} plans after the pause, "
        f"{len(before_line) - 1} should"
    )
    assert all(str(row.get("plan_id")) != head for row in paused_line), (
        f"the paused plan still holds a place in the line: {paused_line!r}"
    )
    assert str(head_seq) not in [str(row.get("seq")) for row in paused_line], (
        f"the paused plan still holds the number {head_seq!r} in the line: "
        f"{paused_line!r}"
    )

    # -- phase 6: the resume -------------------------------------------------
    #
    # The resume puts the plan back into the line and moves it to the
    # front.  The number it carries in the line is read from the
    # scheduler's own table, which the refused start did not change: a
    # start that is refused only promotes.
    resumed = second["steps"][0]
    assert resumed["outcome"] == APPLIED, (
        f"the resume was answered with {resumed['outcome']!r} ({resumed['detail']!r})"
    )
    assert resumed_phase == QUEUED_PHASE, (
        f"the resumed plan is in the phase {resumed_phase!r}"
    )
    resumed_row = next(
        row for row in world.queue_rows() if str(row["plan_id"]) == head
    )
    resumed_line = list(resumed["model"].get("queue") or [])
    assert resumed_line, "the read model carries no line after the resume"
    assert str(resumed_line[0].get("plan_id")) == head, (
        f"the read model's first plan in the line is "
        f"{resumed_line[0].get('plan_id')!r}, not the resumed plan ({head!r})"
    )
    assert str(resumed_line[0].get("seq")) == str(resumed_row["seq"]), (
        f"the read model's first plan in the line carries the number "
        f"{resumed_line[0].get('seq')!r}, not the resumed plan's number "
        f"{resumed_row['seq']!r}"
    )
    assert str(resumed_line[0].get("position")) == "1", (
        f"the resumed plan stands at position "
        f"{resumed_line[0].get('position')!r}, not first"
    )
    # The panel draws the resumed plan as a card of the waiting group
    # again, and the card says the plan is waiting.
    resumed_card = card_for(resumed["queue"], head)
    assert resumed_card is not None, (
        f"the panel draws no card of the waiting group for the resumed plan "
        f"({head!r}); it draws {resumed['queue']!r}"
    )
    assert resumed_card["span"] == "queued", (
        f"the resumed plan is drawn in the group {resumed_card['span']!r}, "
        f"not the waiting group"
    )
    assert resumed_card["phase_text"] == "排队中（queued）", (
        f"the resumed plan's card reads {resumed_card['phase_text']!r}, not "
        f"the waiting phase in the panel's own words"
    )

    # -- phase 7: the refused start -----------------------------------------
    #
    # The capacity is full and every run is young, so nobody may be
    # interrupted: the start is refused, and nobody is evicted.
    refused = second["steps"][1]
    assert refused["outcome"] == BLOCKED_OUTCOME_TEXT, (
        f"the start was answered with {refused['outcome']!r} ({refused['detail']!r})"
    )
    assert refused["capacity"]["used"] == str(before_capacity["used"]), (
        f"the refused start changed the number of running plans: "
        f"{before_capacity['used']} -> {refused['capacity']['used']}"
    )
    running_before = [row["plan_id"] for row in resumed["running"]]
    running_after = [row["plan_id"] for row in refused["running"]]
    assert running_before == running_after, (
        f"the refused start changed who is running: {running_before!r} -> "
        f"{running_after!r}"
    )

    # What the four actions together left behind in the scheduler's own
    # tables: both plans are waiting again, the four that were running
    # are still running, and the refused start evicted nobody.
    final_rows = world.queue_rows()
    assert {str(row["plan_id"]) for row in final_rows} == {head, tail}, (
        f"the line holds {final_rows!r}"
    )
    assert len(world.slot_rows()) == CAPACITY, (
        f"{len(world.slot_rows())} plans hold a slot, {CAPACITY} should"
    )
    final_routing = {
        str(row["plan_id"]): str(row["current_phase"]) for row in world.routing_rows()
    }
    assert final_routing[head] == QUEUED_PHASE, (
        f"the resumed plan is in the phase {final_routing[head]!r}"
    )
    after_start = world.scheduler_state()
    assert after_start["capacity"]["used"] == CAPACITY, (
        f"the capacity is {after_start['capacity']!r} after the refused start"
    )
    assert all(
        not row["evictable"] for row in after_start["running"]
    ), "a run that has not had its turn is not evictable"
    # And the flag is the rule the server applies, read off the model's
    # own **slot** clock: a run is protected for the configured number
    # of seconds from the moment its slot was taken.  The card draws no
    # such statement any more — the panel draws the plan's clock and
    # its capacity — so the rule is checked here, where the read model
    # is the subject and not a drawing of it.
    for row in after_start["running"]:
        assert bool(row["evictable"]) == (
            int(row["elapsed_sec"]) >= MIN_RUNTIME_SECONDS
        ), (
            f"the read model says {row['plan_id']!r} may be interrupted is "
            f"{row['evictable']!r}; it has held its slot for "
            f"{row['elapsed_sec']!r}s, and a run is protected for "
            f"{MIN_RUNTIME_SECONDS}s"
        )

    # Every request the panel's buttons issued carried the guard's
    # header — and so did the two commands the case issued itself.
    requests = first["requests"] + second["requests"]
    assert len(requests) == 2, (
        f"the panel issued {len(requests)} action requests, not two: "
        f"{requests!r}"
    )
    for request in requests:
        assert request["method"] == "POST", f"the request was not a POST: {request!r}"
        assert request["guard"] == REQUEST_HEADER_VALUE, (
            f"the request did not carry the guard's header: {request!r}"
        )
    actions = sorted(request["url"].rsplit("/", 1)[-1] for request in requests)
    assert actions == ["promote", "start"], (
        f"the panel issued {actions!r} rather than the two actions it draws "
        f"buttons for"
    )

    # The two actions the panel draws no button for went to the same
    # endpoints, on the same session, with the same header.
    commands = first["api_actions"] + second["api_actions"]
    assert len(commands) == 2, (
        f"the case issued {len(commands)} commands, not two: "
        f"{commands!r}"
    )
    for entry in commands:
        assert entry["method"] == "POST", f"the command was not a POST: {entry!r}"
        assert entry["guard"] == REQUEST_HEADER_VALUE, (
            f"the command did not carry the guard's header: {entry!r}"
        )
        assert entry["status"] == 200, f"the command was refused: {entry!r}"
    issued = sorted(entry["url"].rsplit("/", 1)[-1] for entry in commands)
    assert issued == ["pause", "resume"], (
        f"the case issued {issued!r} rather than the two actions the panel "
        f"draws no button for"
    )
    assert sorted(actions + issued) == ["pause", "promote", "resume", "start"], (
        f"the four actions came out as {sorted(actions + issued)!r}"
    )

    # -- phase 8: the restart -----------------------------------------------
    #
    # The line is used as it stands, and the running plans are adopted
    # and timed from the moment of the restart.
    before_rows = world.queue_rows()
    before_slots = {
        str(row["plan_id"]): str(row["acquired_at"]) for row in world.slot_rows()
    }
    restart_at = _utcnow_iso()
    world.kill9()
    world.start()
    _wait_for_settle(world)
    observed_at = _utcnow_iso()

    # The line is used as it stands: every row, every number, every
    # promotion.
    assert world.queue_rows() == before_rows, (
        f"the line changed across the restart: {before_rows!r} -> "
        f"{world.queue_rows()!r}"
    )
    for row in world.queue_rows():
        plan_id = str(row["plan_id"])
        was = next(
            old for old in before_rows if str(old["plan_id"]) == plan_id
        )
        assert int(row["seq"]) == int(was["seq"]), (
            f"{plan_id}'s number changed across the restart: "
            f"{was['seq']!r} -> {row['seq']!r}"
        )
        assert row["priority"] == was["priority"], (
            f"{plan_id}'s priority changed across the restart: "
            f"{was['priority']!r} -> {row['priority']!r}"
        )
        assert row["promote_order"] == was["promote_order"], (
            f"{plan_id}'s promotion changed across the restart: "
            f"{was['promote_order']!r} -> {row['promote_order']!r}"
        )

    # The running plans are adopted, and their slots are timed from the
    # moment of the restart.
    for row in world.slot_rows():
        plan_id = str(row["plan_id"])
        acquired = str(row["acquired_at"])
        assert acquired != before_slots.get(plan_id), (
            f"{plan_id} kept its old slot moment ({acquired!r}) across the "
            f"restart"
        )
        assert restart_at <= acquired <= observed_at, (
            f"{plan_id}'s slot was taken at {acquired!r}, which is not the "
            f"moment of the restart ({restart_at!r} to {observed_at!r})"
        )


def test_panel_and_api_parity(world):
    """The panel and the read model say the same thing, field by field.

    The panel draws one read model, and the read model is what the API
    answers with.  A panel that draws its own numbers is a second answer
    to the same question, and the operator has no way of telling which
    of the two the scheduler is using.

    The running plans are compared with the read model **the panel was
    fed**: the panel draws the model it read at its last poll, so that
    model is the one its rows belong to.  The read model read through
    the API afterwards is the same clock read a moment later, and how
    far apart two readings of one clock may be is the panel's own poll
    period plus the gap between the two readings.
    """
    _assert_seam(world)
    _wait_for_executors(world)

    # The read model is read on both sides of the drive.  The panel
    # draws a clock, and it drew it at a moment of its own: the panel
    # polls, so the number it draws is the one it read on its last
    # poll, and the driver reads the model again only after the panel
    # is done and its screenshot has been taken.  No single reading of
    # the read model therefore sits at the moment the panel drew its
    # number — but two readings that surround the drive do, and the
    # panel's number lies between them.
    state_before = world.scheduler_state()

    # The panel is waited for until it has drawn the read model it was
    # fed, and that model is reported as ``panel_state``: the rows on
    # the screen belong to that model and to no other, so they may be
    # compared with it.
    report = world.drive([], parity=True)
    state = report["api"]
    state_after = world.scheduler_state()
    assert isinstance(state, dict) and "capacity" in state, (
        f"the API did not answer with a read model: {state!r}"
    )

    # The home page's capacity widget.
    home = report["home"]
    assert home["used"] == str(state["capacity"]["used"]), (
        f"the home widget says {home['used']!r} plans are running; the read "
        f"model says {state['capacity']['used']}"
    )
    assert home["total"] == str(state["capacity"]["total"]), (
        f"the home widget says the capacity is {home['total']!r}; the read "
        f"model says {state['capacity']['total']}"
    )
    assert home["queue"] == str(state["queue_length"]), (
        f"the home widget says the line holds {home['queue']!r} plans; the "
        f"read model says {state['queue_length']}"
    )
    assert bool(home["over"]) == bool(state["over_capacity"]), (
        f"the home widget's over-capacity flag is {home['over']!r}; the read "
        f"model says {state['over_capacity']!r}"
    )
    assert bool(home["over_visible"]) == bool(state["over_capacity"]), (
        f"the home widget's over-capacity flag is shown as {home['over_visible']!r}; "
        f"the read model says {state['over_capacity']!r}"
    )

    # The scheduler view's own capacity widget.
    view = report["view"]
    for field in ("used", "total", "queue"):
        assert view[field] == home[field], (
            f"the two capacity widgets disagree about {field!r}: the home "
            f"says {home[field]!r}, the scheduler view says {view[field]!r}"
        )

    # The cards: one card per plan the read model knows about.  A card
    # says which plan it is about (its own ``data-plan-id``), which
    # group it is drawn in (its own ``data-span``), which phase the plan
    # is in (「the label（the raw phase）」) and the two facts the panel
    # draws for it — the plan's own clock and whether it occupies
    # capacity.
    model_plans = {
        str(row["plan_id"]): row for row in state.get("plans") or []
    }
    drawn_ids = [str(card["plan_id"]) for card in report["cards"]]
    assert len(drawn_ids) == len(set(drawn_ids)), (
        f"the panel draws a plan twice: {drawn_ids!r}"
    )
    assert set(drawn_ids) == set(model_plans), (
        f"the panel draws {sorted(drawn_ids)!r}, the read model carries "
        f"{sorted(model_plans)!r}"
    )
    for card in report["cards"]:
        carried = model_plans[str(card["plan_id"])]
        assert card["span"] == carried["span"], (
            f"the panel draws {card['plan_id']!r} in the group "
            f"{card['span']!r}, the read model says {carried['span']!r}"
        )
        assert card["phase_text"] == phase_text(carried), (
            f"the panel draws {card['plan_id']!r} in the phase "
            f"{card['phase_text']!r}, the read model says "
            f"{phase_text(carried)!r}"
        )
        assert PHASE_TEXT_PATTERN.match(card["phase_text"]), (
            f"the panel draws {card['plan_id']!r} in the phase "
            f"{card['phase_text']!r}, which is not 「the label（the raw "
            f"phase）」"
        )
        assert card["facts"].get("capacity") == carried["capacity"]["label"], (
            f"the panel draws {card['plan_id']!r} with the capacity "
            f"{card['facts'].get('capacity')!r}, the read model says "
            f"{carried['capacity']['label']!r}"
        )

    # The line: the panel draws every waiting plan as a card of the
    # waiting group, so the plans it draws are the plans it says are
    # waiting.  The place in the line is not drawn any more — the panel
    # does not order the cards by it — and the line's own numbers are
    # the read model's own statement about the line.
    panel_queue_ids = {str(card["plan_id"]) for card in report["queue"]}
    model_queue_ids = {str(row["plan_id"]) for row in state.get("queue") or []}
    assert panel_queue_ids == model_queue_ids, (
        f"the panel draws the waiting plans {sorted(panel_queue_ids)!r}, the "
        f"read model carries {sorted(model_queue_ids)!r}"
    )

    # The line's own numbers — the place in the line, the number, the
    # priority and the promotion — are checked against the scheduler's
    # own table: the read model says what the scheduler decided, and
    # the table is where the scheduler decided it.
    table_rows = {int(row["seq"]): row for row in world.queue_rows()}
    for position, carried in enumerate(state.get("queue") or [], start=1):
        assert int(carried["position"]) == position, (
            f"the read model draws the plan at position "
            f"{carried['position']!r}, not at {position}"
        )
        table_row = table_rows.get(int(carried["seq"]))
        assert table_row is not None, (
            f"the line names the number {carried['seq']}, which no row of the "
            f"scheduler's own table holds: {world.queue_rows()!r}"
        )
        assert int(carried["priority"]) == int(table_row["priority"]), (
            f"the read model says the plan {table_row['plan_id']!r} has the "
            f"priority {carried['priority']!r}, the scheduler's own table says "
            f"{table_row['priority']!r}"
        )
        drawn_promotion = carried.get("promote_order")
        table_promotion = table_row["promote_order"]
        assert (
            None if drawn_promotion is None else int(drawn_promotion)
        ) == (
            None if table_promotion is None else int(table_promotion)
        ), (
            f"the read model says the plan {table_row['plan_id']!r} carries "
            f"the promotion {drawn_promotion!r}, the scheduler's own table "
            f"says {table_promotion!r}"
        )

    # The running plans, row by row: the plan, and whether it may be
    # interrupted.  Two comparisons are made, and each of them is made
    # with the model it belongs to.
    #
    # * the rows on the screen belong to the read model **the panel was
    #   fed** — that model and to no other — so the rows are compared
    #   with it, field by field;
    # * the duration the panel draws is a clock, and the two sides do
    #   not read it at the same moment: the panel draws the number it
    #   read on its last poll, and the driver reads the model again
    #   only once the panel is done.  So the panel's number is
    #   compared as what it is — one reading of the clock, taken
    #   somewhere inside the drive — and the two readings that
    #   surround the drive say where "somewhere inside" may be.  A
    #   number that falls between them is the same fact read at two
    #   ends; a number that falls outside them is a panel that drew
    #   something else.
    #
    # The panel draws a duration and the read model carries seconds,
    # so the drawing is turned back into seconds first.
    #
    # Two further rules make the comparison mean something:
    #
    # * it reads the clock the panel draws — the **plan** clock, with
    #   the slot clock as the fallback the panel itself uses.  Reading
    #   the slot clock instead compares two different facts, and the
    #   difference between them is a floor rather than an error;
    # * its tolerance is derived from the **measured** window between
    #   the two samples of the read model that bracket the panel's own
    #   reading.  A constant tolerance only holds on a host that
    #   measures time the way it was written down — which is how a
    #   case that is green on a quiet machine goes red on a busy one.
    #
    # The tolerance is the distance between the two reads, and not a
    # number somebody picked: two readings taken at two moments may
    # differ by the time between them, and a host slow enough to make
    # the panel and the API answer seconds apart must not turn that
    # into a red test.  The bound is the measured gap — see
    # ``_elapsed_bound`` — and the case that holds the two readings
    # apart on purpose is what keeps it honest.
    elapsed_bound = _elapsed_bound(report)
    panel_state = report["panel_state"]
    assert panel_state is not None, (
        "the driver did not report the read model the panel was fed; the "
        "panel's rows cannot be compared with a model that was never "
        "captured"
    )
    # The bracket: the read model sampled on both sides of the panel's
    # own reading, and the window between the two samples.
    window = float(report["api_window_sec"])
    tolerance = window + 1
    before_rows = {
        str(row["plan_id"]): row for row in report["api_before"]["running"]
    }
    after_rows = {
        str(row["plan_id"]): row for row in report["api_after"]["running"]
    }
    served_running = list(panel_state.get("running") or [])
    served_by_id = {
        str(row["plan_id"]): row for row in served_running
    }
    panel_running = report["running"]
    assert len(panel_running) == len(state["running"]), (
        f"the panel draws {len(panel_running)} running plans, the read model "
        f"carries {len(state['running'])}"
    )
    assert len(panel_running) == len(served_running), (
        f"the panel draws {len(panel_running)} running plans, the read model "
        f"it was fed carries {len(served_running)}"
    )

    # The panel's rows are the rows of the model it was fed.
    matched, why = _panel_rows_match(panel_running, served_running)
    assert matched, (
        f"the panel's running rows are not the rows of the read model it "
        f"was fed: {why}"
    )

    # The read model read through the API afterwards carries the same
    # running plans and says the same thing about each of them.  The
    # two are indexed by the plan they are about: the order of the
    # running plans is the scheduler's, and the two sides are not
    # required to agree on it.
    api_running = {
        str(row["plan_id"]): row for row in state.get("running") or []
    }
    assert len(panel_running) == len(api_running), (
        f"the panel draws {len(panel_running)} running plans, the read model "
        f"carries {len(api_running)}"
    )
    declared_workspaces = world.working_directories()
    for drawn in panel_running:
        plan_id = str(drawn["plan_id"])
        carried = api_running.get(plan_id)
        assert carried is not None, (
            f"the panel draws {plan_id!r} as running, the read model does "
            f"not carry it"
        )
        # The card does not draw whether a plan may be interrupted any
        # more — the panel draws the plan's clock and its capacity, and
        # nothing else — so there is no drawing of the flag left to
        # compare with the model.  What there is to compare is the
        # model the panel was fed and the model the API answered with
        # afterwards: the flag is the read model's own statement about
        # the plan, and two readings of it a moment apart have to say
        # the same thing.
        served = served_by_id.get(plan_id)
        assert served is not None, (
            f"the read model the panel was fed carries no running plan "
            f"{plan_id!r}"
        )
        assert bool(carried.get("evictable")) == bool(served.get("evictable")), (
            f"the read model says {plan_id!r} may be interrupted is "
            f"{carried.get('evictable')!r}; the model the panel was fed says "
            f"{served.get('evictable')!r}"
        )
        # The working directory is the read model's own statement too:
        # it is where the plan really works, and the scheduler's own
        # execution row is where that is written down.
        workspace = str(carried.get("workspace") or "")
        declared = str(declared_workspaces.get(plan_id) or "")
        if workspace and declared:
            assert workspace == os.path.normpath(os.path.realpath(declared)), (
                f"the read model says {plan_id!r} works in {workspace!r}; the "
                f"scheduler's own row says {declared!r}"
            )

    # The two readings that surround the drive, indexed the same way.
    before_by_id = {
        str(row["plan_id"]): row for row in state_before.get("running", [])
    }
    after_by_id = {
        str(row["plan_id"]): row for row in state_after.get("running", [])
    }

    for drawn, carried in zip(panel_running, served_running):
        plan_id = str(drawn["plan_id"])
        runtime = str((drawn.get("facts") or {}).get("runtime") or "")
        drawn_elapsed, slack = _duration_seconds(runtime)
        assert drawn_elapsed is not None, (
            f"the panel draws {runtime!r} for {plan_id!r}, which is not a "
            f"duration"
        )
        # And the duration the panel draws is that model's own clock:
        # the panel drew the model, so the two are one reading and not
        # two.  The panel draws a duration and the read model carries
        # seconds, so the drawing is turned back into seconds first;
        # what the drawing leaves out — the seconds of an hour and a
        # half — is the slack.
        expected = _panel_clock_seconds(carried)
        assert expected is not None, (
            f"the read model the panel was fed carries no clock for "
            f"{carried.get('plan_id')!r}: neither running_sec nor elapsed_sec"
        )
        assert abs(drawn_elapsed - expected) <= slack, (
            f"the panel says {plan_id!r} has been running for {drawn_elapsed}s, "
            f"the read model it was fed says {expected}s"
        )

        # The same number has to lie between the two readings that
        # surround the drive: whichever clock the panel drew, its number
        # was read inside the drive, and the clock it was read on only
        # moves forward.
        #
        # The panel draws the **plan** clock — ``running_sec`` — and falls
        # back to the slot clock only when the plan clock is unknown.
        # That is what ``frontend/app.js`` reads, verbatim:
        # ``item.running_sec ?? item.elapsed_sec``.  Comparing the drawn
        # duration against the *slot* clock compares two different
        # quantities: the two differ by the whole time the plan spent
        # waiting for a slot, so the case went red exactly when the
        # scheduler was busy and green exactly when it was not.  The
        # read model carries both clocks; the one the panel drew is the
        # one compared here.
        # The tight bracket: the read model sampled on both sides of the
        # panel's own reading, so the panel's number has to fall between
        # the two samples of the clock the panel draws, within the
        # measured window between them.
        before_value = _panel_clock(before_rows[plan_id])
        after_value = _panel_clock(after_rows[plan_id])
        assert before_value <= after_value, (
            f"the read model's own plan clock for {plan_id!r} went backwards: "
            f"{before_value}s before the panel's drawing and {after_value}s "
            f"after it"
        )
        lower = before_value - tolerance - slack
        upper = after_value + tolerance
        assert lower <= drawn_elapsed <= upper, (
            f"the panel says {plan_id!r} has been running for {drawn_elapsed}s; "
            f"the read model says {before_value}s before the panel's drawing "
            f"and {after_value}s after it, over a sampling window of "
            f"{window}s"
        )
        # The wide bracket: the read model read on both sides of the
        # whole drive.  Whichever clock the panel drew, its number was
        # read inside the drive, and the clock it was read on only moves
        # forward — so the number has to fit between the smallest and the
        # largest of the clocks the two readings carry.
        before_row = before_by_id.get(plan_id)
        after_row = after_by_id.get(plan_id)
        assert before_row is not None and after_row is not None, (
            f"the read model does not carry {plan_id!r} on both sides of the "
            f"drive: before the drive it carried {before_row!r}, after it "
            f"carried {after_row!r}"
        )
        before_clocks = _clock_readings(before_row)
        after_clocks = _clock_readings(after_row)
        assert before_clocks and after_clocks, (
            f"the read model carries no clock for {plan_id!r}: before the "
            f"drive {before_row!r}, after it {after_row!r}"
        )
        # The number the panel drew is one reading of the clock the
        # panel draws, and it was read *inside* the drive: the panel
        # polls, so the number it draws is the one it read on its last
        # poll, and the driver reads the model again only after the
        # panel is done and its screenshot has been taken.  No single
        # reading of the read model therefore sits at the moment the
        # panel drew its number — but two readings that surround the
        # drive do, and the panel's number lies between them.
        before_clock = _panel_clock_seconds(before_row)
        after_clock = _panel_clock_seconds(after_row)
        assert before_clock is not None and after_clock is not None, (
            f"the read model carries no clock the panel could draw for "
            f"{plan_id!r}: before the drive {before_row!r}, after it "
            f"{after_row!r}"
        )
        # The bounds are the smallest and the largest of the numbers the
        # two readings carry of the clock the panel drew: that clock
        # only moves forward, and the panel's number was read inside the
        # drive.  When the two readings disagree about which clock the
        # panel drew — the plan clock appeared or disappeared between
        # them — the bounds widen to every clock the two rows carry: the
        # same fact, compared without pretending to know which clock it
        # was.
        before_is_plan = before_row.get("running_sec") is not None
        after_is_plan = after_row.get("running_sec") is not None
        if before_is_plan == after_is_plan:
            lo = min(before_clock, after_clock)
            hi = max(before_clock, after_clock)
        else:
            lo = min(before_clocks + after_clocks)
            hi = max(before_clocks + after_clocks)
        assert lo - slack <= drawn_elapsed <= hi + slack, (
            f"the panel says {plan_id!r} has been running for {drawn_elapsed}s; "
            f"the read model read {before_clock}s before the drive and "
            f"{after_clock}s after it"
        )

    # The read model read through the API afterwards is the same clock
    # read a moment later.  It may not be behind the model the panel
    # was fed — a clock does not run backwards — and it may not be
    # more than one poll period (plus the gap between the two
    # readings) ahead of it: further apart than that is not one clock
    # read twice, it is two different facts.
    fresh_by_plan = {str(row["plan_id"]): row for row in state["running"]}
    # Two rules say how far apart two readings of one clock may be: the
    # panel's own — one poll period plus the gap between the two
    # readings — and the case's own, the measured distance between the
    # two models the readings were made from (see ``_elapsed_bound``).
    # The larger of the two is the bound: a bound smaller than either of
    # them would refuse a reading the other one allows.
    bound = max(_panel_parity_bound(report["read_gap"], 0), elapsed_bound)
    for carried in served_running:
        plan_id = str(carried.get("plan_id"))
        fresh_row = fresh_by_plan.get(plan_id)
        assert fresh_row is not None, (
            f"the read model read now does not carry {plan_id!r} as running, "
            f"though the model the panel was fed did"
        )
        fresh = _panel_clock_seconds(fresh_row)
        assert fresh is not None, (
            f"the read model read now carries no clock for {plan_id!r}: "
            f"neither running_sec nor elapsed_sec"
        )
        expected = _panel_clock_seconds(carried)
        assert expected is not None, (
            f"the read model the panel was fed carries no clock for "
            f"{plan_id!r}: neither running_sec nor elapsed_sec"
        )
        assert 0 <= fresh - expected <= bound, (
            f"the read model read now says {plan_id!r} has been running for "
            f"{fresh}s, the model the panel was fed says {expected}s: the "
            f"two readings are not within one poll period plus the gap "
            f"between them ({bound:g}s)"
        )

    # The two readings must also be the readings of the same server: the
    # case's own answer has to agree with the one the browser got.
    own = world.scheduler_state()
    assert own["capacity"] == state["capacity"], (
        f"the capacity the browser read is {state['capacity']!r}, the case "
        f"read {own['capacity']!r}"
    )
    assert own["queue_length"] == state["queue_length"], (
        f"the line the browser read holds {state['queue_length']} plans, the "
        f"case read {own['queue_length']}"
    )

    # The evidence: the two screenshots the case was asked to keep.
    for name in ("home.png", "scheduler.png"):
        screenshot = SCREEN_DIR / name
        assert screenshot.is_file(), f"{screenshot} was not written"
        assert screenshot.stat().st_size > 0, f"{screenshot} is empty"


def test_the_panel_and_the_read_model_agree_when_they_are_read_seconds_apart(
    world, monkeypatch,
):
    """Two readings taken seconds apart are still two readings of one server.

    The panel draws how long a running plan has been running, and the
    read model carries the same fact in seconds.  The two are read at
    two moments, so they may differ — but they may not differ by more
    than the time that passed between the two reads.  That is what the
    bound has to be: the gap, and not a number somebody picked on a box
    that answers in a millisecond.

    A host slow enough to make the panel and the API answer seconds
    apart must not turn that into a red test.  The case asks for the
    two readings to be held apart on purpose, so the bound is measured
    against a gap that really happened — and the case fails if the
    driver cannot say how far apart the two readings were, because a
    bound that cannot be measured is a bound somebody guessed.
    """
    monkeypatch.setenv("PDT_PANEL_READ_GAP_SECONDS", "6")
    report = world.drive([])

    panel = {
        str(card["plan_id"]): str((card.get("facts") or {}).get("runtime") or "")
        for card in report["running"]
    }
    assert panel, "the panel drew no running plans"

    differences: Dict[str, Tuple[int, int]] = {}
    for carried in report["api"]["running"]:
        plan_id = str(carried["plan_id"])
        drawn, slack = _duration_seconds(panel[plan_id])
        assert drawn is not None, (
            f"the panel draws {panel[plan_id]!r} for {plan_id!r}, which is "
            f"not a duration"
        )
        differences[plan_id] = (abs(drawn - _panel_clock(carried)), slack)

    assert differences, "the read model carried no running plans"
    for plan_id, (difference, _slack) in differences.items():
        assert difference > 2.0, (
            f"the two readings for {plan_id!r} differ by {difference}s; they "
            f"were not made seconds apart, so this case is not testing what "
            f"it says it is"
        )

    gap = report.get("read_gap_seconds")
    assert gap is not None, (
        "the driver does not report how far apart the two readings were; "
        "the panel and the read model cannot be compared without it"
    )
    client_gap = report.get("client_read_gap_seconds")
    assert client_gap is not None, (
        "the driver does not report how far it travelled between the two "
        "reads; the panel and the read model cannot be compared without it"
    )
    assert client_gap >= 6.0, (
        f"the driver says it travelled {client_gap}s between the two reads; "
        f"the case asked for six"
    )
    assert gap >= 5.0, (
        f"the driver says the two models were made {gap}s apart; the case "
        f"asked for six"
    )
    bound = _elapsed_bound(report)
    assert bound > 2.0, (
        f"the bound is {bound}s, and the two readings were {gap}s apart; a "
        f"bound that does not follow the gap is a number somebody picked"
    )
    for plan_id, (difference, slack) in differences.items():
        assert difference <= bound + slack, (
            f"the panel and the read model differ by {difference}s for "
            f"{plan_id!r}, and the two readings were {gap}s apart"
        )


def test_queue_survives_kill9(world):
    """A ``kill -9`` loses neither the line nor the running plans.

    The line is used as it stands — not renumbered, not reordered — and
    the running plans are adopted, timed from the moment of the restart.
    An adopted plan has not had its turn yet, so it is protected for a
    whole M; carrying an old timestamp over would put it into the
    eviction candidates the moment it was taken over.
    """
    # The case waits for a whole scheduler to settle; on a host that
    # cannot keep time the wait has no deadline to meet, so the case is
    # skipped rather than failed on the machine's answer.
    _readiness.skip_if_host_unmeasurable()

    _assert_seam(world)
    _wait_for_executors(world)

    before_rows = world.queue_rows()
    before_order = world.queue_plan_ids()
    before_slots = {
        str(row["plan_id"]): str(row["acquired_at"]) for row in world.slot_rows()
    }
    assert before_rows, "there was no line to lose"
    assert before_slots, "there was no plan to adopt"

    restart_at = _utcnow_iso()
    world.kill9()
    world.start()
    _wait_for_settle(world)

    after_rows = world.queue_rows()
    assert after_rows == before_rows, (
        f"the line changed across the restart:\n  before {before_rows!r}\n"
        f"  after  {after_rows!r}"
    )
    assert world.queue_plan_ids() == before_order, (
        f"the order of the line changed across the restart: {before_order!r} -> "
        f"{world.queue_plan_ids()!r}"
    )

    after_slots = {
        str(row["plan_id"]): str(row["acquired_at"]) for row in world.slot_rows()
    }
    assert set(after_slots) == set(before_slots), (
        f"the plans holding a slot changed across the restart: "
        f"{sorted(before_slots)} -> {sorted(after_slots)}"
    )
    for plan_id, acquired in after_slots.items():
        assert acquired != before_slots[plan_id], (
            f"{plan_id} kept its old slot moment ({acquired!r}) across the "
            f"restart; an adopted plan is timed from now"
        )
        assert restart_at <= acquired, (
            f"{plan_id}'s slot was taken at {acquired!r}, before the restart "
            f"at {restart_at!r}"
        )
        assert acquired <= _utcnow_iso(), (
            f"{plan_id}'s slot was taken at {acquired!r}, in the future"
        )

    # The adopted plans are still the ones the fixtures are running: the
    # executor of each of them is the same process as before the crash.
    for plan_id in after_slots:
        command = _process_command(_exec_pid(world, plan_id))
        assert "deterministic_executor.py" in command, (
            f"{plan_id}'s executor is not the stand-in after the restart: "
            f"{command!r}"
        )


def _wait_for_readopted(
    world: _World,
    before: Dict[str, int],
    timeout: float = 30.0,
) -> Dict[str, Dict[str, Any]]:
    """Wait until every run that outlived the backend has its row back.

    Args:
        world: the world the case runs in.
        before: the pid each plan's executor had before the restart.
        timeout: how long to wait for the rows to come back.

    Returns:
        The execution rows, keyed by plan id.

    Raises:
        AssertionError: when a run is still not written down in time.
    """
    deadline = time.monotonic() + timeout
    rows: List[Dict[str, Any]] = []
    while time.monotonic() < deadline:
        rows = world.exec_rows()
        by_plan = {str(row["plan_id"]): row for row in rows}
        if all(
            str(by_plan.get(plan_id, {}).get("exec_status") or "") == "running"
            and by_plan.get(plan_id, {}).get("exec_pid")
            for plan_id in before
        ):
            return by_plan
        time.sleep(0.2)
    raise AssertionError(
        f"the runs that outlived the backend were not written back within "
        f"{timeout}s; the execution rows were {rows!r} and the runs that were "
        f"going were {before!r}"
    )


def test_a_run_that_outlived_the_backend_is_kept(world):
    """The executor of a working plan outlives the backend — and so does its row.

    A ``kill -9`` of the backend does not kill the executors it
    spawned: the processes are in groups of their own and they go on.
    The plan's execution row has to say the same thing after the
    restart.

    A row that says the run is over is a row the facts read as "not
    working", and a plan that is not working is a plan whose slot may
    be handed to somebody else — while the work is still going.  The
    plan would then be counted twice: once as running and once as
    waiting.
    """
    _assert_seam(world)
    before = _wait_for_executors(world)

    world.kill9()
    world.start()

    rows = _wait_for_readopted(world, before)

    for plan_id, pid in before.items():
        row = rows[plan_id]
        assert str(row.get("exec_status") or "") == "running", (
            f"{plan_id}'s run was written down as {row.get('exec_status')!r} "
            f"after the restart; the executor (pid {pid}) outlived the backend"
        )
        assert int(row["exec_pid"]) == pid, (
            f"{plan_id}'s row names pid {row['exec_pid']!r} after the "
            f"restart; the run that was going was pid {pid}"
        )
        command = _process_command(pid)
        assert "deterministic_executor.py" in command, (
            f"{plan_id}'s executor is not the stand-in after the restart: "
            f"{command!r}"
        )


def _exec_pid(world: _World, plan_id: str) -> int:
    """The pid the scheduler recorded for *plan_id*."""
    for row in world.exec_rows():
        if str(row["plan_id"]) == plan_id:
            return int(row["exec_pid"])
    raise AssertionError(f"no execution row for {plan_id}")
