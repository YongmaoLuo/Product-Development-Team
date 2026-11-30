"""The scheduler panel's three states, end to end.

What this module is about
-------------------------
「没有计划」 and 「没读到计划」 are two different facts, and an operator
who reads the first one when the second one happened believes every
plan has finished.  So the panel has three states and they are
mutually exclusive:

* the **empty** state -- the read succeeded and it carried no plan;
* the **error** state -- the read failed and there is nothing to keep;
* the **stale** state -- the read failed and the panel still holds the
  last good frame.

What is real here
-----------------
* the server is a **child process** started through ``backend/server.py``'s
  own ``__main__`` entry -- the port backoff, the request guard's own
  self-check and the lifespan all run for real;
* the state is a **real SQLite file** under the case's own directory,
  and the plans are **real directories** under the case's own plans
  root;
* the empty state is reached over a **real empty database**: the world
  for that case seeds nothing at all, so the server's own answer
  carries no plan;
* the page is a **real browser** (Playwright + Chromium), driven the way
  an operator drives it: the button is pressed and the screen is read.

What ``page.route`` is used for, and what it is not
---------------------------------------------------
A failure has to be *made*: a server that is really broken is not
something a case can arrange for itself without taking the whole
application down.  So ``page.route`` answers **one** request with a
500 -- the read model -- and it does that only in the scenarios whose
whole point is a failure.

Every other read is a **real** one: the request goes to the server this
module started, over the same HTTP the operator uses, and the answer
the page draws came out of that server.  The cases prove it: every
scenario reports the answers the page got for ``/api/scheduler/state``,
and the cases that are about the happy path assert that a **200** is
among them.

The skip policy is the scheduler directory's one: a browser that cannot
be driven is a **failure** in CI (``CI`` or ``PDT_REQUIRE_PLAYWRIGHT=1``)
and a **skip** anywhere else, and the skip says out loud that the case
is not evidence.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from tests.e2e.plan_scheduler._playwright_gate import (
    browser_failure_or_skip,
    interpreter_or_skip,
)
from tests.e2e.plan_scheduler.scheduler_truth_world import (
    LIVE_PLAN_ID,
    _SchedulerTruthWorld,
)

pytestmark = [pytest.mark.e2e]


#: The read model the panel polls.
STATE_PATH: str = "/api/scheduler/state"

#: The words the empty state says.  The panel says 「当前没有计划」 and
#: nothing else about it; a panel that says anything else is not the
#: empty state.
EMPTY_TEXT: str = "当前没有计划"

#: The words the stale banner says.  It names the failure and the
#: moment of the last good frame.
STALE_TEXT: str = "数据更新失败"

#: The moment of the last good frame, as a time of day: ``hh:mm:ss``.
CLOCK_TEXT = re.compile(r"\b\d{2}:\d{2}:\d{2}\b")


# ---------------------------------------------------------------------------
# The driver -- the panel, as an operator uses it
# ---------------------------------------------------------------------------

_DRIVER_SOURCE = r'''
"""Drive the scheduler panel through its three states and report what it drew.

Arguments:
  1. the base url of the running server
  2. the scenario to run
  3. the directory the screenshots are written into
  4. the reason the injected failure carries

The scenarios
-------------
``empty``
    Open the panel against a server that has no plans at all.  Nothing
    is intercepted: the read is a **real** one and the server's own
    answer is what the page draws.

``first_failure``
    The panel's **first** read is made to fail.  The request is
    answered with a 500 by the browser itself, before it ever reaches
    the server -- the only thing ``page.route`` is used for in this
    module.

``refresh_failure``
    The first read succeeds -- a real one, from the real server -- and
    the **next** one is made to fail.  The panel holds a frame by then,
    so a failure has to keep it.

``empty_refresh_failure``
    The first read succeeds and carries **no** plan -- a real one, from
    the real empty server -- and the next one is made to fail.  The
    panel holds no frame by then, so the failure has to be drawn as the
    error state.  Then the operator presses the retry and the read
    behind that button is a **real** one.

``retry``
    The first read is made to fail, the operator presses the retry
    button, and the read behind that button is a **real** one.

What the report holds
---------------------
What the page draws, read off the page: which of the three states is on
the screen, what the error says, how old the last good frame is, and
which plans the panel draws.  Every answer the page got is recorded
too, so a case can tell a real read from a made one.
"""
import json
import sys
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright

#: The base url of the running server.
base = sys.argv[1]

#: The scenario to run.
scenario = sys.argv[2]

#: The directory the screenshots are written into.
shots = Path(sys.argv[3])
shots.mkdir(parents=True, exist_ok=True)

#: The reason the injected failure carries.  The error state has to
#: show the **reason** the read failed -- a panel that only says
#: 「读取失败」 leaves the operator guessing -- so the reason is a
#: word the case can look for.  It arrives as an argument, so the
#: string the driver writes into the 500 and the string the case looks
#: for on the screen are one string.
INJECTED_DETAIL = sys.argv[4]

#: The read model the panel polls.
STATE_PATH = "/api/scheduler/state"

#: The pattern the failure is injected through.
STATE_GLOB = "**/api/scheduler/state"

#: The three states, each its own element.
EMPTY_SELECTOR = "#scheduler-empty"
ERROR_SELECTOR = "#scheduler-error"
STALE_SELECTOR = "#scheduler-stale-banner"

#: The panel's one list of cards, and the cards in it.
CARD_SELECTOR = "#scheduler-plan-list .scheduler-plan-card"

#: The error state's way out of it.
RETRY_SELECTOR = "#scheduler-error-retry"


def browser_executable():
    """A Chromium already installed under the Playwright cache.

    Playwright resolves the browser it launches from its own cache; a
    driver whose expected revision is not the one installed cannot
    launch anything.  The binaries that *are* installed are found here
    instead -- nothing is downloaded, and nothing is hard-coded: the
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


def fail_state(route):
    """Answer the read model with a 500.

    The failure is made here, in the browser, on purpose: a server
    that is really broken is not something a case can arrange for
    itself.  The body carries a **detail**, because that is what the
    panel's own API client reads and shows -- an error state with no
    reason in it is not the state this case is about.
    """
    route.fulfill(
        status=500,
        content_type="application/json",
        body=json.dumps({"detail": INJECTED_DETAIL}, ensure_ascii=False),
    )


def stop_timer(page):
    """Stop the panel's own refresh timer.

    The timer is proved elsewhere -- the card interaction suite waits
    for it and sees it fire.  It is stopped here so that a **window**
    measures the case's own action and not the timer's luck: a tick
    that landed inside the window would be a read nobody asked for.
    """
    page.evaluate(
        "() => { if (typeof stopSchedulerPolling === 'function') stopSchedulerPolling(); }"
    )


def open_panel(page, base):
    """Open the scheduler panel the operator's way: the button is pressed."""
    page.goto(base.rstrip("/") + "/", wait_until="load")
    page.click("#btn-open-scheduler")
    page.wait_for_selector("#scheduler-view:not(.hidden)", timeout=30000)


READ_PAGE = """
() => {
    const visible = (sel) => {
        const el = document.querySelector(sel);
        if (!el) return false;
        const style = window.getComputedStyle(el);
        if (style.display === "none" || style.visibility === "hidden") return false;
        return el.getClientRects().length > 0;
    };
    const text = (sel) => {
        const el = document.querySelector(sel);
        return el ? (el.textContent || "").trim() : "";
    };
    const cardIds = Array.from(
        document.querySelectorAll("#scheduler-plan-list .scheduler-plan-card")
    ).map((card) => card.getAttribute("data-plan-id") || "");
    return {
        empty_visible: visible("#scheduler-empty"),
        error_visible: visible("#scheduler-error"),
        stale_visible: visible("#scheduler-stale-banner"),
        list_visible: visible("#scheduler-plan-list"),
        retry_visible: visible("#scheduler-error-retry"),
        empty_text: text("#scheduler-empty"),
        error_reason: text("#scheduler-error-reason"),
        stale_text: text("#scheduler-stale-banner"),
        stale_time: text("#scheduler-stale-time"),
        stale_reason: text("#scheduler-stale-reason"),
        card_ids: cardIds,
    };
}
"""


def shot(page, shots, name):
    """Write the screenshot the case keeps as its evidence."""
    shots.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(shots / name), full_page=True)


def scenario_empty(page, base, shots):
    """Open the panel against a server that has no plan at all.

    Nothing is intercepted here: the read is a real one, and the empty
    state is drawn from the server's own answer.
    """
    open_panel(page, base)
    page.wait_for_selector(EMPTY_SELECTOR, state="visible", timeout=30000)
    page.wait_for_timeout(500)
    report = page.evaluate(READ_PAGE)
    shot(page, shots, "empty-state.png")
    return report


def scenario_first_failure(page, base, shots):
    """The panel's very first read is made to fail.

    The route is registered before the panel is opened, so the read
    that opens the panel is the one that fails.
    """
    page.route(STATE_GLOB, fail_state)
    open_panel(page, base)
    page.wait_for_selector(ERROR_SELECTOR, state="visible", timeout=30000)
    page.wait_for_timeout(500)
    report = page.evaluate(READ_PAGE)
    shot(page, shots, "first-failure.png")
    return report


def scenario_refresh_failure(page, base, shots):
    """The first read succeeds and the next one fails.

    The frame the first read drew is kept: a failure that has a frame
    to keep says so with a banner, and does not throw the frame away.
    """
    open_panel(page, base)
    page.wait_for_selector(CARD_SELECTOR, timeout=30000)
    before = page.evaluate(READ_PAGE)
    stop_timer(page)
    page.route(STATE_GLOB, fail_state)
    page.click("#btn-refresh-scheduler")
    page.wait_for_selector(STALE_SELECTOR, state="visible", timeout=30000)
    page.wait_for_timeout(500)
    after = page.evaluate(READ_PAGE)
    shot(page, shots, "refresh-failure.png")
    return {"before": before, "after": after}


def scenario_retry(page, base, shots):
    """The first read fails, the operator retries, and the retry works.

    The retry's read is a **real** one: the route is taken off before
    the button is pressed, so the request behind the button goes to the
    server this run started.
    """
    page.route(STATE_GLOB, fail_state)
    open_panel(page, base)
    page.wait_for_selector(ERROR_SELECTOR, state="visible", timeout=30000)
    before = page.evaluate(READ_PAGE)
    stop_timer(page)
    page.unroute(STATE_GLOB)
    page.click(RETRY_SELECTOR)
    page.wait_for_selector(ERROR_SELECTOR, state="hidden", timeout=30000)
    page.wait_for_selector(CARD_SELECTOR, timeout=30000)
    page.wait_for_timeout(500)
    after = page.evaluate(READ_PAGE)
    shot(page, shots, "retry-recovered.png")
    return {"before": before, "after": after}


def scenario_empty_refresh_failure(page, base, shots):
    """The read succeeds and carries no plan; the next read fails.

    This is the case a memory of 「the last good read」 gets wrong: the
    first read **succeeded**, so a panel that remembers only that would
    treat the failure as one that has a frame to keep.  There is no
    frame: the read that succeeded drew no card at all.  So the failure
    has to be drawn as the error state -- the reason and a retry -- and
    the empty state has to go off the screen.

    Then the operator presses the retry, and the read behind that
    button is a **real** one: the injected failure is taken off before
    the button is pressed.
    """
    open_panel(page, base)
    page.wait_for_selector(EMPTY_SELECTOR, state="visible", timeout=30000)
    before = page.evaluate(READ_PAGE)
    stop_timer(page)
    page.route(STATE_GLOB, fail_state)
    page.click("#btn-refresh-scheduler")
    page.wait_for_selector(ERROR_SELECTOR, state="visible", timeout=30000)
    page.wait_for_timeout(500)
    after = page.evaluate(READ_PAGE)
    shot(page, shots, "empty-refresh-failure.png")
    page.unroute(STATE_GLOB)
    page.click(RETRY_SELECTOR)
    page.wait_for_selector(ERROR_SELECTOR, state="hidden", timeout=30000)
    page.wait_for_selector(EMPTY_SELECTOR, state="visible", timeout=30000)
    page.wait_for_timeout(500)
    recovered = page.evaluate(READ_PAGE)
    shot(page, shots, "empty-refresh-failure-recovered.png")
    return {"before": before, "after": after, "recovered": recovered}


SCENARIOS = {
    "empty": scenario_empty,
    "first_failure": scenario_first_failure,
    "refresh_failure": scenario_refresh_failure,
    "retry": scenario_retry,
    "empty_refresh_failure": scenario_empty_refresh_failure,
}


#: Every answer the page got, with the path it answered.
responses = []
page_errors = []
unhandled = []

executable = browser_executable()
launch_kwargs = {"executable_path": executable} if executable else {}

with sync_playwright() as driver:
    browser = driver.chromium.launch(**launch_kwargs)
    try:
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        page.on(
            "response",
            lambda response: responses.append(
                {
                    "path": urlparse(response.url).path,
                    "status": response.status,
                }
            ),
        )
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        page.add_init_script("""
            window.__pdtUnhandled = [];
            window.addEventListener('unhandledrejection', function (event) {
                const reason = event.reason;
                const text = (reason && (reason.stack || reason.message)) || String(reason);
                window.__pdtUnhandled.push(text);
            });
        """)
        report = SCENARIOS[scenario](page, base, shots)
        report["page_errors"] = page_errors
        report["unhandled_rejections"] = page.evaluate(
            "() => window.__pdtUnhandled || []"
        )
        report["responses"] = responses
        print(json.dumps(report, ensure_ascii=False))
    finally:
        browser.close()
'''


#: The reason the injected failure carries.  The driver writes it into
#: the 500 it answers with, and the case looks for it on the screen --
#: the driver is handed this very string, so the two cannot drift.
INJECTED_DETAIL: str = "注入的读取失败：读模型读不出来"


# ---------------------------------------------------------------------------
# The worlds
# ---------------------------------------------------------------------------


class _EmptyWorld(_SchedulerTruthWorld):
    """A world with nothing in it: an empty database and an empty tree.

    The base world seeds a plan that stays alive for the whole case,
    so that the fleet's plan count is never zero.  **This** world wants
    the opposite: the panel has to be shown a read that really carries
    no plan, and a plan that is alive would make that read carry one.

    So the seeding of the alive plan is the one thing this world does
    not do.  Everything else -- the real server, the real database, the
    real plans root -- is the base world's own.
    """

    def _seed_live_plan(self) -> None:
        """Seed nothing: an empty database is the whole point of this world."""


@pytest.fixture(scope="module")
def empty_world(tmp_path_factory: pytest.TempPathFactory):
    """A real server over a real, **empty** database.

    The database is not emptied after the fact and it is not mocked: it
    never holds a plan, so the server's own answer carries no plan and
    the empty state the panel draws is drawn from that answer.
    """
    root = tmp_path_factory.mktemp("scheduler-empty-state")
    instance = _EmptyWorld(root)
    instance.start()
    try:
        yield instance
    finally:
        instance.stop()


@pytest.fixture(scope="module")
def populated_world(tmp_path_factory: pytest.TempPathFactory):
    """A real server over a real database that holds real plans.

    This is the world the stale state is proved in: a failure has to
    keep a frame, and there has to be a frame to keep.
    """
    root = tmp_path_factory.mktemp("scheduler-states-populated")
    instance = _SchedulerTruthWorld(root)
    instance.seed_all()
    instance.start()
    try:
        yield instance
    finally:
        instance.stop()


# ---------------------------------------------------------------------------
# The driver
# ---------------------------------------------------------------------------


def _drive(world: _SchedulerTruthWorld, scenario: str) -> Dict[str, Any]:
    """Drive the panel in *scenario* and report what it drew.

    The report is what the panel drew and what the page got, read off
    the page and off the wire by a separate process -- one line of
    JSON, printed by the driver and read back here.
    """
    interpreter = interpreter_or_skip(world._playwright_interpreter())
    script = world.artifacts_dir / "drive_scheduler_states.py"
    script.write_text(_DRIVER_SOURCE, encoding="utf-8")

    result = subprocess.run(
        [
            interpreter,
            str(script),
            f"{world.base_url}/",
            scenario,
            str(world.artifacts_dir / "shots"),
            INJECTED_DETAIL,
        ],
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
        env=world._driver_env(),
    )
    combined = f"{result.stdout}\n{result.stderr}"
    browser_failure_or_skip(combined, result.returncode)

    payload: Optional[Dict[str, Any]] = None
    for line in reversed((result.stdout or "").strip().splitlines()):
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
            break
        except ValueError:
            continue
    assert payload is not None, (
        "the browser driver printed no JSON payload; "
        f"stdout={result.stdout!r} stderr={result.stderr!r}"
    )
    assert not payload.get("page_errors"), (
        f"the page raised an uncaught exception during {scenario!r}: "
        f"{payload.get('page_errors')!r}"
    )
    assert not payload.get("unhandled_rejections"), (
        f"the page left an unhandled rejection behind during {scenario!r}: "
        f"{payload.get('unhandled_rejections')!r}"
    )
    return payload


def _state_answers(report: Dict[str, Any]) -> List[int]:
    """The statuses the page got for the read model.

    A **real** read is a 200 the server answered; an **injected** one
    is the 500 the browser made up.  The two are told apart by the
    status alone, which is what makes the statuses evidence rather
    than decoration.
    """
    return [
        int(entry.get("status"))
        for entry in report.get("responses", [])
        if entry.get("path") == STATE_PATH
    ]


# ---------------------------------------------------------------------------
# The cases
# ---------------------------------------------------------------------------


def test_empty_database_shows_empty_state(empty_world: _SchedulerTruthWorld) -> None:
    """A real empty database is drawn as the empty state.

    The server's own answer is checked first: the read model carries
    no plan, and it carries it over real HTTP from the server this
    case started.  Then the page is opened, and what it draws is read
    off the screen.

    Three things have to hold at once, and each of them rules out one
    wrong answer:

    * the empty state is on the screen and says 「当前没有计划」 -- so
      the panel is not sitting on a blank page and calling it a fact;
    * the error state and the stale banner are **not** on the screen --
      so the panel is not showing a failure that did not happen, and
      not showing a frame it does not have;
    * no card is drawn and the list itself is not on the screen -- so
      the empty state is not a row of grey boxes, which would read as
      「the plans are coming」.

    The read was a real one: the page got a 200 from the server.
    """
    status, payload = empty_world.get("/api/scheduler/state")
    assert status == 200, (
        f"the read model answered {status}: {payload!r}"
    )
    assert payload.get("plans") == [], (
        "the database is not empty: the read model carries plans, so the "
        f"empty state would be a lie: {payload.get('plans')!r}"
    )

    report = _drive(empty_world, "empty")
    state = report

    assert state["empty_visible"] is True, (
        "the empty state is not on the screen: the panel drew neither the "
        "empty state nor an error"
    )
    assert EMPTY_TEXT in state["empty_text"], (
        f"the empty state does not say 「{EMPTY_TEXT}」: {state['empty_text']!r}"
    )
    assert state["error_visible"] is False, (
        "the error state is on the screen although the read succeeded"
    )
    assert state["stale_visible"] is False, (
        "the stale banner is on the screen although the read succeeded"
    )
    assert state["card_ids"] == [], (
        f"the empty state drew cards: {state['card_ids']!r}"
    )
    assert state["list_visible"] is False, (
        "the card list is on the screen although there is no card in it: "
        "the empty state must not render a skeleton"
    )

    answers = _state_answers(report)
    assert 200 in answers, (
        f"the page never got a real read model: {answers!r}"
    )


def test_first_load_failure_shows_error_not_empty(
    empty_world: _SchedulerTruthWorld,
) -> None:
    """A first read that fails is drawn as the error state.

    The world is the **empty** one on purpose: the server's own answer
    carries no plan, so the empty state would be the right thing to
    draw -- if the read had succeeded.  It did not, and the panel has
    to say so.  The panel that answers 「当前没有计划」 to a failed read
    is the most dangerous quiet failure there is: the operator reads it
    as "every plan has finished".

    So the error state has to be on the screen, it has to say **why**
    the read failed, and it has to offer the way out of it.  And the
    empty state has to stay off the screen -- this is the assertion
    that the panel tells the two apart.

    The pair with ``test_empty_database_shows_empty_state`` is what
    makes the distinction a fact rather than a claim: the same world,
    the same server, the same panel -- and the empty state appears in
    one case and not in the other.  The only thing that differs is
    whether the read was answered.
    """
    report = _drive(empty_world, "first_failure")
    state = report

    assert state["error_visible"] is True, (
        "the error state is not on the screen: a failed read was drawn as "
        "something else"
    )
    assert state["empty_visible"] is False, (
        "the empty state is on the screen although the read failed: "
        "「没有计划」 and 「没读到计划」 are two different facts"
    )
    assert state["stale_visible"] is False, (
        "the stale banner is on the screen although there is no frame to "
        "keep: the panel has never had a good read"
    )
    assert state["retry_visible"] is True, (
        "the error state offers no way out of it: the operator cannot ask "
        "for another read"
    )
    assert INJECTED_DETAIL in state["error_reason"], (
        "the error state does not say why the read failed: "
        f"{state['error_reason']!r}"
    )
    assert state["card_ids"] == [], (
        f"a failed read drew cards: {state['card_ids']!r}"
    )

    answers = _state_answers(report)
    assert 500 in answers, (
        f"the failure was never injected: {answers!r}"
    )
    assert 200 not in answers, (
        "the panel got a good read model as well: the case is not about a "
        f"first read that fails: {answers!r}"
    )


def test_refresh_failure_keeps_last_content(
    populated_world: _SchedulerTruthWorld,
) -> None:
    """A read that fails *after* a good one keeps what the good one drew.

    The world holds real plans, so there is a frame to keep.  The first
    read is a **real** one -- the page asked the server and the server
    answered -- and the panel drew the cards that answer carried.  Then
    the next read is made to fail, and the panel has to keep those
    cards: the frame is the last thing the server said about the
    fleet, and it is worth more than an error that replaced it.  The
    operator may be looking at a plan that is running right now.

    So the stale banner is on the screen, it names the failure and the
    moment of the last good read, and the cards are still the cards
    that were there before.  The empty state must not appear: a frame
    that is on the screen is not an empty database.
    """
    report = _drive(populated_world, "refresh_failure")
    before = report["before"]
    after = report["after"]

    assert before["card_ids"], (
        "the panel drew no card before the failure: there is no frame to "
        "keep, so the case is not about a frame being kept"
    )
    assert before["empty_visible"] is False, (
        "the empty state was on the screen although the world holds plans"
    )

    assert after["stale_visible"] is True, (
        "the stale banner is not on the screen: a failure after a good "
        "read left the operator with nothing that says what happened"
    )
    assert STALE_TEXT in after["stale_text"], (
        f"the stale banner does not name the failure: {after['stale_text']!r}"
    )
    assert CLOCK_TEXT.search(after["stale_time"]), (
        "the stale banner does not say when the last good read landed: "
        f"{after['stale_time']!r}"
    )
    assert after["card_ids"] == before["card_ids"], (
        "the failure threw the cards away: "
        f"{before['card_ids']!r} became {after['card_ids']!r}"
    )
    assert after["error_visible"] is False, (
        "the error state is on the screen although the panel holds a frame: "
        "the error state says 「I know nothing」 and the panel knows something"
    )
    assert after["empty_visible"] is False, (
        "the empty state is on the screen although the panel holds a frame"
    )

    answers = _state_answers(report)
    assert 200 in answers and 500 in answers, (
        f"the case did not see a good read and a failed one: {answers!r}"
    )


def test_retry_recovers(populated_world: _SchedulerTruthWorld) -> None:
    """The retry button reads again, and a good read takes the error away.

    The first read is made to fail, so the panel opens on the error
    state with nothing to show.  The operator presses 「重试」 -- the
    button the error state carries -- and the read behind it is a
    **real** one: the injected failure is taken off before the button
    is pressed, so the request goes to the server this run started.

    The panel has to come back: the error state goes off the screen,
    the stale banner stays off, and the content is drawn again.  A
    banner that outlived the failure would be a lie of its own.
    """
    report = _drive(populated_world, "retry")
    before = report["before"]
    after = report["after"]

    assert before["error_visible"] is True, (
        "the error state was not on the screen before the retry: "
        "the case is not about a retry that recovers"
    )
    assert before["card_ids"] == [], (
        f"there were cards before the retry: {before['card_ids']!r}"
    )

    assert after["error_visible"] is False, (
        "the error state is still on the screen after a read that worked: "
        "the failure outlived the read that ended it"
    )
    assert after["stale_visible"] is False, (
        "the stale banner is on the screen after a read that worked"
    )
    assert after["empty_visible"] is False, (
        "the empty state is on the screen although the world holds plans"
    )
    assert after["card_ids"], (
        "the content was not drawn again after the retry"
    )
    assert LIVE_PLAN_ID in after["card_ids"], (
        f"the plan that is alive is not among the drawn cards: "
        f"{after['card_ids']!r}"
    )

    answers = _state_answers(report)
    assert 500 in answers, (
        f"the failure was never injected: {answers!r}"
    )
    assert 200 in answers, (
        "the retry never got a real read model: the request behind the "
        f"button did not reach the server: {answers!r}"
    )
    assert answers.index(200) > answers.index(500), (
        "the good read came before the failure: the retry did not read "
        f"again: {answers!r}"
    )


@pytest.fixture(scope="module")
def empty_refresh_report(empty_world: _SchedulerTruthWorld) -> Dict[str, Any]:
    """The panel's own reading of the empty-then-failed-refresh case.

    The browser is driven **once**: the case is one story — an empty
    read, a failed refresh, and the retry behind the button — and the
    two checks below read two moments of that one story.  Driving it
    twice would prove the same thing twice over, at the price of a
    second browser.
    """
    return _drive(empty_world, "empty_refresh_failure")


def test_empty_then_failed_refresh_shows_the_error_state(
    empty_refresh_report: Dict[str, Any],
) -> None:
    """A refresh that fails after an **empty** read is drawn as the error state.

    The world is the **empty** one, so the first read succeeds and
    carries no plan: the panel shows 「当前没有计划」 and draws no card.
    Then the operator presses 刷新 and that read is made to fail.

    This is the case a memory of 「the last good read」 gets wrong.  The
    first read *did* succeed — and a panel that remembers only that
    would treat the failure as one that has a frame to keep, hang the
    stale banner over a list that has never held anything, and leave
    the operator with a banner about a frame the panel never had.  The
    empty state would stay on the screen too, next to it.

    So the failure has to be drawn as the **error** state: the reason
    has to be there, the retry has to be there, and the empty state has
    to go off the screen — the two are different facts about different
    reads, and they are two different elements.
    """
    before = empty_refresh_report["before"]
    after = empty_refresh_report["after"]

    # The first read succeeded and carried no plan.
    assert before["empty_visible"] is True, (
        "the empty state is not on the screen: the case is not about a "
        "failure that follows an empty read"
    )
    assert before["card_ids"] == [], (
        f"the empty state drew cards: {before['card_ids']!r}"
    )
    assert before["error_visible"] is False, (
        "the error state is on the screen although the read succeeded"
    )

    # The refresh failed, and the panel holds no frame: the error state.
    assert after["error_visible"] is True, (
        "the error state is not on the screen: a failed read was drawn as "
        "something else. A read that succeeded and carried no plan drew no "
        "card, so the failure after it has nothing to keep — the stale "
        "banner is a banner about a frame the panel never had."
    )
    assert after["empty_visible"] is False, (
        "the empty state is on the screen although the read failed: "
        "「没有计划」 and 「没读到计划」 are two different facts"
    )
    assert after["stale_visible"] is False, (
        "the stale banner is on the screen although there is no frame to "
        "keep: the panel has never drawn a card"
    )
    assert after["retry_visible"] is True, (
        "the error state offers no way out of it: the operator cannot ask "
        "for another read"
    )
    assert INJECTED_DETAIL in after["error_reason"], (
        "the error state does not say why the read failed: "
        f"{after['error_reason']!r}"
    )
    assert after["card_ids"] == [], (
        f"a failed read drew cards: {after['card_ids']!r}"
    )

    answers = _state_answers(empty_refresh_report)
    assert 500 in answers, (
        f"the failure was never injected: {answers!r}"
    )


def test_error_retry_returns_to_the_empty_state(
    empty_refresh_report: Dict[str, Any],
) -> None:
    """The retry behind the error state reads again, and the empty state comes back.

    The retry's read is a **real** one: the injected failure is taken
    off before the button is pressed, so the request behind the button
    goes to the server this run started.  The read that worked carried
    no plan, so what comes back is the empty state — not a card, and
    not a failure that outlived the read that ended it.
    """
    recovered = empty_refresh_report["recovered"]

    assert recovered["error_visible"] is False, (
        "the error state is still on the screen after a read that worked: "
        "the failure outlived the read that ended it"
    )
    assert recovered["stale_visible"] is False, (
        "the stale banner is on the screen after a read that worked"
    )
    assert recovered["empty_visible"] is True, (
        "the empty state did not come back after the read that worked: the "
        "panel is stuck on a failure that is over"
    )
    assert EMPTY_TEXT in recovered["empty_text"], (
        f"the empty state does not say 「{EMPTY_TEXT}」 after the retry: "
        f"{recovered['empty_text']!r}"
    )
    assert recovered["card_ids"] == [], (
        f"the recovered state drew cards: {recovered['card_ids']!r}"
    )

    answers = _state_answers(empty_refresh_report)
    assert answers[-1] == 200, (
        "the retry never got a real read model: the last answer for the "
        f"read model is {answers[-1]!r}: {answers!r}"
    )
