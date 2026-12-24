"""The scheduler panel's cards: folded by default, opened by a click, and
the read budget proved off the wire.

What this case is for
---------------------
The panel draws every plan the read model knows about as a **card**, and
the card is written folded: ``data-expanded="false"``, the detail out of
sight.  The plan's own progress lines are asked for when the operator
opens the card -- and only then.  At most one card is open at a time:
the panel is an **accordion**, so the read budget does not grow with the
number of cards the operator happened to open.

None of that can be checked by reading the page.  A card that fetches
its detail up front still *looks* folded: the attribute says ``false``,
the detail is not in sight, and the screenshot is exactly what a folded
card should look like.  The only thing that tells the two apart is the
request log -- what the page asked the server for, and when.

So this case drives a **real browser** against a **real server** and
reads the requests off the wire:

* a card that was never opened costs nothing -- the panel opens, the
  panel polls on its own timer, and **no** plan's detail is ever asked
  for;
* opening a card asks for that card's detail, exactly once;
* opening another card folds the first one, and the number of open
  cards never rises above one;
* a reload brings every card back folded, and leaves nothing behind in
  ``localStorage``, in ``sessionStorage`` or in the URL -- the route may
  stay, the fold may not;
* one tick of the panel costs one read of the read model -- and one read
  more when a card is open, never more;
* opening and folding are **reads**: they ask for nothing that writes.

How the requests are counted
----------------------------
The panel redraws itself every five seconds, and an **open** card is
asked for again on every tick -- an open card is a window on what the
plan is doing *now*.  So a whole session's total says nothing on its
own: it depends on how long a card happened to be open, and on when the
timer happened to fire.

What is counted here is therefore a **window**: the requests made
between one click and the next.  The window of the click that opens a
card must hold exactly one detail request -- that one is the click's
own.  The window of the click that folds it again must hold none: the
fold is a front-end state, and it asks the server for nothing.

The panel's own timer is **stopped** for the click windows, and that is
deliberate.  A tick that lands inside a window would add a read of its
own -- and, with a card open, a second detail request -- and the window
would then measure the timer's luck rather than the click.  The timer is
not forgotten: the case waits for it, and proves it is wired, before it
stops it (see :func:`scenario_tick`).  What is measured with the timer
stopped is what a **click** costs; what is measured with the timer
running is what the **tick** costs.

How the case is run
-------------------
The browser is driven by a separate process, the way the sibling
end-to-end cases in this directory drive it: the driver script is
written into the world's own artifacts directory and run by an
interpreter that can import Playwright.  A machine without a Playwright
driver **skips** the case -- a panel that was not driven proves nothing
about the panel, and a case that quietly passes without a browser would
be a green lie.  The skip policy is the one the whole directory shares
(``_playwright_gate``): on CI a browser that cannot be driven is a
**failure**, and anywhere else it is a skip that says out loud the case
is not evidence.

Nothing is left behind either: the world is torn down at the end of the
module, and the browser is closed by the driver whether the flow
finished or raised.  What is kept is the evidence: the screenshots and
the server's log, both under the world's artifacts directory.
"""

from __future__ import annotations

import json
import re
import subprocess
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import pytest

from tests.e2e.plan_scheduler._playwright_gate import (
    browser_failure_or_skip,
    interpreter_or_skip,
)
from tests.e2e.plan_scheduler.scheduler_truth_world import _SchedulerTruthWorld

pytestmark = [pytest.mark.e2e]


# ---------------------------------------------------------------------------
# The paths
# ---------------------------------------------------------------------------

#: The read model the panel polls.  One read per tick.
STATE_PATH: str = "/api/scheduler/state"

#: The plan's own detail -- the **second** read of a tick, and the only
#: read an opened card costs.  The path is matched, not compared: the
#: plan's id is in it, so the request says which plan it is about.
#:
#: It is the scheduler's own detail endpoint, not the plan's status
#: snapshot: the card's detail is read from the endpoint that hands the
#: server's sections to the panel, and a page that asked the status
#: snapshot instead would be building the same facts a second way.
#:
#: 2026-12-21（repair-13）：这个端点是**现在**的那一个
#: （``GET /api/scheduler/plan/<id>/detail``）。老的
#: ``/api/plan/<id>/status`` 是计划详情页的快照，不是调度卡片读细节的
#: 入口 —— 拿它当「卡片的细节请求」，展开时数出来的永远是 0。
DETAIL_PATH = re.compile(r"^/api/scheduler/plan/[^/]+/detail$")

#: The methods a read may use.  Opening a card and folding it again are
#: the operator's business, not the plan's: neither writes.
READ_METHODS = frozenset({"GET", "HEAD"})

#: The methods that write.  A request that used one of them would be a
#: write endpoint, and the panel has no business calling one.
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

#: The panel's own list of cards.
LIST_SELECTOR: str = "#scheduler-plan-list"

#: One card in that list.
CARD_SELECTOR: str = "#scheduler-plan-list .scheduler-plan-card"

#: The card's header -- the click target.  The actions sit beside it,
#: not inside it, so a click on the header is not a click on an action.
HEADER_SELECTOR: str = ".scheduler-plan-header"

#: The card's detail box -- what the open card is filled with.
DETAIL_SELECTOR: str = ".scheduler-plan-detail"


# ---------------------------------------------------------------------------
# The driver -- the panel, as an operator uses it
# ---------------------------------------------------------------------------

_DRIVER_SOURCE = r'''
"""Drive the scheduler panel's cards and report what the page asked for.

Arguments:
  1. the base url of the running server
  2. the scenario to run
  3. the directory the screenshots are written into

The scenarios
-------------
``collapsed``
    Open the panel, leave it alone, and report what it asked for while
    it was doing that.  This is the scenario that shows a folded card
    costs nothing.

``expand``
    Open the first card, then fold it again.  The two windows -- the
    click that opened it and the click that folded it -- are reported
    separately.

``accordion``
    Open the first card, then the second one.  The number of open cards
    is watched by a mutation observer, so the invariant is checked at
    every change and not only at the end.

``refresh``
    Open a card, reload the page, and report what the page came back
    with -- the cards, the storages and the URL.

``tick``
    Wait for the panel's own timer, then stop it, then call the panel's
    tick by hand -- three times with every card folded, and three times
    with one card open.

``nowrite``
    Open a card, open another one, fold the first one again, and report
    every request the interactions caused.

What the report holds
---------------------
Everything the driver read off the page or off the wire, and nothing it
meant to do.  Every request the page made is recorded with the moment
it was made, because *when* a request was made is half of what this
case is about: a detail request that happened before the click is a
different failure from one that happened after it.
"""
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright

#: The read model the panel polls.
STATE_PATH = "/api/scheduler/state"

#: The plan's own detail.
DETAIL_PATH = re.compile(r"^/api/scheduler/plan/[^/]+/detail$")

#: The panel's own list of cards.
LIST_SELECTOR = "#scheduler-plan-list"
CARD_SELECTOR = "#scheduler-plan-list .scheduler-plan-card"
HEADER_SELECTOR = ".scheduler-plan-header"
DETAIL_SELECTOR = ".scheduler-plan-detail"

#: How long the driver waits for the panel's own timer, in
#: milliseconds.  The panel reads the model every five seconds, so six
#: and a half seconds is more than one of its intervals: a page that
#: fetched a detail up front would have shown it by then, and a page
#: that fetched one on every repaint would have shown that too.
NATURAL_WAIT_MS = 6500

#: How long the driver waits after a click, in milliseconds, before it
#: counts the requests the click caused.  The wait makes the window
#: cover a request the click might have started and not finished.
SETTLE_MS = 800

#: How long the driver waits for the card's detail to arrive, in
#: milliseconds.  The detail becomes visible the moment the card is
#: opened; the text arrives with the answer, which is a separate moment.
DETAIL_TIMEOUT_MS = 30000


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


def path_of(entry):
    """The path of a recorded request."""
    return urlparse(entry["url"]).path


def is_detail(entry):
    """Whether a recorded request is a plan's own detail."""
    return bool(DETAIL_PATH.match(path_of(entry)))


def is_state(entry):
    """Whether a recorded request is the read model."""
    return path_of(entry) == STATE_PATH


def open_panel(page, base):
    """Open the scheduler panel and wait until it has drawn its cards.

    The operator's way in: the button is pressed.  The cards are waited
    for, so that what is read is a panel that has drawn them.
    """
    page.goto(base.rstrip("/") + "/", wait_until="load")
    page.click("#btn-open-scheduler")
    page.wait_for_selector("#scheduler-view:not(.hidden)", timeout=30000)
    page.wait_for_selector(CARD_SELECTOR, timeout=30000)


def stop_timer(page):
    """Stop the panel's own refresh timer.

    The timer is proved elsewhere -- the case waits for it and sees it
    fire -- and it is stopped here so that a **window** measures the
    click and not the timer's luck.  A tick that landed inside a window
    would add a read of its own, and with a card open a second detail
    request, and the window would stop being a measurement of the click.
    """
    page.evaluate("() => { if (typeof stopSchedulerPolling === 'function') stopSchedulerPolling(); }")


READ_CARDS = """
() => {
    const isVisible = (el) => {
        if (!el) return false;
        const style = window.getComputedStyle(el);
        if (style.display === "none" || style.visibility === "hidden") return false;
        return el.getClientRects().length > 0;
    };
    const cards = [];
    document.querySelectorAll('#scheduler-plan-list .scheduler-plan-card').forEach((card) => {
        const header = card.querySelector('.scheduler-plan-header');
        const strong = header ? header.querySelector('strong') : null;
        const phase = header ? header.querySelector('span:not([data-fact])') : null;
        const runtime = card.querySelector('[data-fact="runtime"]');
        const capacity = card.querySelector('[data-fact="capacity"]');
        const detail = card.querySelector('.scheduler-plan-detail');
        cards.push({
            plan_id: card.getAttribute('data-plan-id') || '',
            span: card.getAttribute('data-span') || '',
            expanded: card.getAttribute('data-expanded') || '',
            tag: card.tagName,
            name: strong ? (strong.textContent || '').trim() : '',
            name_visible: isVisible(strong),
            phase: phase ? (phase.textContent || '').trim() : '',
            phase_visible: isVisible(phase),
            runtime: runtime ? (runtime.getAttribute('data-value') || '') : null,
            runtime_visible: isVisible(runtime),
            capacity: capacity ? (capacity.getAttribute('data-value') || '') : null,
            capacity_visible: isVisible(capacity),
            detail_text: detail ? (detail.textContent || '').trim() : '',
            detail_visible: isVisible(detail),
        });
    });
    return cards;
}
"""


def read_cards(page):
    """Every card the panel is drawing, and what each of them says."""
    return page.evaluate(READ_CARDS)


READ_LIST_SHAPE = """
() => {
    const list = document.querySelector('#scheduler-plan-list');
    if (!list) return {li_children: 0, child_tags: []};
    const children = Array.from(list.children);
    return {
        li_children: children.filter((child) => child.tagName === 'LI').length,
        child_tags: children.map((child) => child.tagName),
    };
}
"""


def read_list_shape(page):
    """The plan list's own children: how many, and of what kind.

    The list is a list of **cards**, and a card is a list item: the
    order the operator reads is the order the list holds.  So the
    number of list items in it is the number of cards, and nothing
    else is in it.
    """
    return page.evaluate(READ_LIST_SHAPE)


def expanded_count(page):
    """How many cards are open right now."""
    return page.evaluate(
        """() => document.querySelectorAll(
            '#scheduler-plan-list .scheduler-plan-card[data-expanded="true"]'
        ).length"""
    )


WATCH_EXPANDED = """
() => {
    window.__pdtExpandedMax = 0;
    window.__pdtExpandedSamples = [];
    const count = () => document.querySelectorAll(
        '#scheduler-plan-list .scheduler-plan-card[data-expanded="true"]'
    ).length;
    const record = () => {
        const n = count();
        window.__pdtExpandedMax = Math.max(window.__pdtExpandedMax, n);
        window.__pdtExpandedSamples.push(n);
    };
    record();
    const list = document.querySelector('#scheduler-plan-list');
    const observer = new MutationObserver(record);
    observer.observe(list, {
        subtree: true,
        childList: true,
        attributes: true,
        attributeFilter: ['data-expanded'],
    });
    window.__pdtExpandedObserver = observer;
}
"""


def watch_expanded(page):
    """Watch how many cards are open, at every change and not only at the end.

    The accordion's promise is that **at most one** card is open at any
    moment.  Reading the count once, at the end, would only prove it
    was true at the end; the observer records the count at every change
    of the list, so a moment with two open cards cannot slip past.
    """
    page.evaluate(WATCH_EXPANDED)


def read_expanded_watch(page):
    """What the observer saw."""
    return page.evaluate(
        """() => ({
            max: window.__pdtExpandedMax || 0,
            samples: window.__pdtExpandedSamples || [],
        })"""
    )


def click_card(page, plan_id):
    """Click the header of one card.

    The card is looked up by the plan it is about, and the click waits
    for the header to be there: the panel redraws its list every five
    seconds, and a click that lands on a card that is no longer on the
    page would be a click on nothing.
    """
    selector = (
        '#scheduler-plan-list .scheduler-plan-card[data-plan-id="'
        + plan_id
        + '"] .scheduler-plan-header'
    )
    page.locator(selector).click()


def wait_for_open(page, plan_id):
    """Wait until the card is open and its detail has arrived.

    Both are waited for: a card that is open and empty has proved
    nothing, and a card that has text but is not open has not been
    opened at all.
    """
    page.wait_for_function(
        """(planId) => {
            const card = document.querySelector(
                '#scheduler-plan-list .scheduler-plan-card[data-plan-id="' + planId + '"]'
            );
            if (!card) return false;
            if (card.getAttribute('data-expanded') !== 'true') return false;
            const box = card.querySelector('.scheduler-plan-detail');
            return Boolean(box && (box.textContent || '').trim().length > 0);
        }""",
        arg=plan_id,
        timeout=DETAIL_TIMEOUT_MS,
    )


def wait_for_folded(page, plan_id):
    """Wait until the card is folded again."""
    page.wait_for_function(
        """(planId) => {
            const card = document.querySelector(
                '#scheduler-plan-list .scheduler-plan-card[data-plan-id="' + planId + '"]'
            );
            if (!card) return true;
            return card.getAttribute('data-expanded') !== 'true';
        }""",
        arg=plan_id,
        timeout=DETAIL_TIMEOUT_MS,
    )


READ_STORAGE = """
() => ({
    local: Object.keys(window.localStorage),
    local_values: Object.keys(window.localStorage).map(
        (key) => [key, window.localStorage.getItem(key)]
    ),
    session: Object.keys(window.sessionStorage),
    session_values: Object.keys(window.sessionStorage).map(
        (key) => [key, window.sessionStorage.getItem(key)]
    ),
    url: window.location.href,
    search: window.location.search,
    hash: window.location.hash,
})
"""


def read_storage(page):
    """What the page kept, and where it is."""
    return page.evaluate(READ_STORAGE)


def scenario_collapsed(page, base, log, shots):
    """Open the panel and leave it alone."""
    open_panel(page, base)
    cards = read_cards(page)

    # The moment the panel has drawn its cards: the timer is measured
    # from here, so the read the opening itself made is not counted as
    # a tick.
    settled_at = time.time()
    mark = len(log)
    page.wait_for_timeout(NATURAL_WAIT_MS)

    report = {
        "cards": cards,
        "cards_after": read_cards(page),
        "detail_requests": [e for e in log if is_detail(e)],
        "state_requests": [e for e in log if is_state(e)],
        "requests": log,
        "settled_at": settled_at,
    }
    page.screenshot(path=str(shots / "card-interaction-collapsed.png"), full_page=True)
    return report


def scenario_expand(page, base, log, shots):
    """Open one card, then fold it again."""
    open_panel(page, base)
    stop_timer(page)
    cards = read_cards(page)
    plan_id = cards[0]["plan_id"]

    mark = len(log)
    click_card(page, plan_id)
    wait_for_open(page, plan_id)
    opened = read_cards(page)
    open_window = log[mark:]

    mark = len(log)
    click_card(page, plan_id)
    wait_for_folded(page, plan_id)
    page.wait_for_timeout(SETTLE_MS)
    folded = read_cards(page)
    fold_window = log[mark:]

    page.screenshot(path=str(shots / "card-interaction-expanded.png"), full_page=True)
    return {
        "plan_id": plan_id,
        "cards": cards,
        "opened": opened,
        "folded": folded,
        "open_window": open_window,
        "fold_window": fold_window,
        "requests": log,
    }


def scenario_accordion(page, base, log, shots):
    """Open one card, then another one."""
    open_panel(page, base)
    stop_timer(page)
    watch_expanded(page)
    cards = read_cards(page)
    first = cards[0]["plan_id"]
    second = cards[1]["plan_id"]

    click_card(page, first)
    wait_for_open(page, first)
    after_first = read_cards(page)
    count_after_first = expanded_count(page)

    click_card(page, second)
    wait_for_open(page, second)
    after_second = read_cards(page)
    count_after_second = expanded_count(page)

    watch = read_expanded_watch(page)
    page.screenshot(path=str(shots / "card-interaction-accordion.png"), full_page=True)
    return {
        "first": first,
        "second": second,
        "cards": cards,
        "after_first": after_first,
        "after_second": after_second,
        "count_after_first": count_after_first,
        "count_after_second": count_after_second,
        "watch": watch,
        "requests": log,
    }


def scenario_refresh(page, base, log, shots):
    """Open a card, reload the page, and read what came back."""
    open_panel(page, base)
    stop_timer(page)
    cards = read_cards(page)
    plan_id = cards[0]["plan_id"]
    click_card(page, plan_id)
    wait_for_open(page, plan_id)
    before = read_storage(page)
    cards_before = read_cards(page)

    page.reload(wait_until="load")
    page.click("#btn-open-scheduler")
    page.wait_for_selector("#scheduler-view:not(.hidden)", timeout=30000)
    page.wait_for_selector(CARD_SELECTOR, timeout=30000)
    page.wait_for_timeout(SETTLE_MS)

    after = read_storage(page)
    report = {
        "plan_id": plan_id,
        "cards_drawn": cards,
        "cards_before": cards_before,
        "cards_after": read_cards(page),
        "list_shape": read_list_shape(page),
        "storage_before": before,
        "storage_after": after,
        "requests": log,
    }
    page.screenshot(path=str(shots / "card-interaction-refresh.png"), full_page=True)
    return report


def scenario_tick(page, base, log, shots):
    """Wait for the panel's timer, then call the panel's tick by hand."""
    open_panel(page, base)
    cards = read_cards(page)

    # The timer: the panel has to read the model on its own, within
    # seven seconds of having drawn its cards.  This is the evidence
    # that the timer is wired at all.
    settled_at = time.time()
    mark = len(log)
    natural = None
    while time.time() - settled_at < 7.0:
        for entry in log[mark:]:
            if is_state(entry):
                natural = entry
                break
        if natural is not None:
            break
        page.wait_for_timeout(100)
    natural_delay = None
    if natural is not None:
        natural_delay = natural["at"] - settled_at

    # The timer is proved; it is stopped now so that a tick cannot land
    # inside a window and be counted against the click that owns it.
    stop_timer(page)

    # Three ticks with every card folded: one read each, and no plan's
    # detail at all.
    collapsed_ticks = []
    for _ in range(3):
        mark = len(log)
        page.evaluate("() => refreshScheduler()")
        collapsed_ticks.append(log[mark:])

    # Three ticks with one card open: the read model, and the open
    # card's own detail.  Two reads, never three.
    plan_id = cards[0]["plan_id"]
    click_card(page, plan_id)
    wait_for_open(page, plan_id)
    expanded_ticks = []
    for _ in range(3):
        mark = len(log)
        page.evaluate("() => refreshScheduler()")
        expanded_ticks.append(log[mark:])

    return {
        "plan_id": plan_id,
        "cards": cards,
        "natural_tick": natural,
        "natural_delay": natural_delay,
        "collapsed_ticks": collapsed_ticks,
        "expanded_ticks": expanded_ticks,
        "requests": log,
    }


def scenario_nowrite(page, base, log, shots):
    """Open a card, open another one, fold the open one again.

    The third click is on the card that is **open**: the panel is an
    accordion, so clicking a card that is already folded opens it again
    -- and clicking the open one folds it.
    """
    open_panel(page, base)
    stop_timer(page)
    cards = read_cards(page)
    first = cards[0]["plan_id"]
    second = cards[1]["plan_id"]

    mark = len(log)
    click_card(page, first)
    wait_for_open(page, first)
    click_card(page, second)
    wait_for_open(page, second)
    click_card(page, second)
    wait_for_folded(page, second)
    page.wait_for_timeout(SETTLE_MS)
    window = log[mark:]

    page.screenshot(path=str(shots / "card-interaction-nowrite.png"), full_page=True)
    return {
        "first": first,
        "second": second,
        "cards": cards,
        "window": window,
        "requests": log,
    }


SCENARIOS = {
    "collapsed": scenario_collapsed,
    "expand": scenario_expand,
    "accordion": scenario_accordion,
    "refresh": scenario_refresh,
    "tick": scenario_tick,
    "nowrite": scenario_nowrite,
}


base = sys.argv[1]
scenario = sys.argv[2]
shots = Path(sys.argv[3])
shots.mkdir(parents=True, exist_ok=True)

#: Every request the page made, with the moment it was made.
log = []
page_errors = []
unhandled = []

executable = browser_executable()
launch_kwargs = {"executable_path": executable} if executable else {}

with sync_playwright() as driver:
    browser = driver.chromium.launch(**launch_kwargs)
    try:
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        page.on(
            "request",
            lambda request: log.append(
                {
                    "url": request.url,
                    "method": request.method,
                    "at": round(time.time(), 3),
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

        report = SCENARIOS[scenario](page, base, log, shots)
        report["page_errors"] = page_errors
        report["unhandled_rejections"] = page.evaluate(
            "() => window.__pdtUnhandled || []"
        )
        print(json.dumps(report, ensure_ascii=False))
    finally:
        browser.close()
'''


# ---------------------------------------------------------------------------
# The world
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory):
    """One real world for the whole module: a server, a database, a tree.

    The world is module-scoped on purpose.  Every case reads the same
    server, and a case that booted its own would pay the boot again for
    a state that has to be the same anyway -- the plans are the same
    plans, and the cards are the same cards.
    """
    root = tmp_path_factory.mktemp("scheduler-card-interaction")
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
    """Drive the panel in *scenario* and report what it did.

    The report is what the panel drew and what the page asked for, read
    off the page and off the wire by a separate process -- one line of
    JSON, printed by the driver and read back here.
    """
    interpreter = interpreter_or_skip(world._playwright_interpreter())
    script = world.artifacts_dir / "drive_card_interaction.py"
    script.write_text(_DRIVER_SOURCE, encoding="utf-8")

    result = subprocess.run(
        [
            interpreter,
            str(script),
            f"{world.base_url}/",
            scenario,
            str(world.artifacts_dir),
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
    return payload


def _drive_and_check(world: _SchedulerTruthWorld, scenario: str) -> Dict[str, Any]:
    """Drive the panel in *scenario*, and check the page stayed healthy.

    A page that raised an uncaught exception while it was being driven
    is a page whose behaviour cannot be trusted: the assertions below
    would then be about a page that was already broken.
    """
    report = _drive(world, scenario)
    assert not report.get("page_errors"), (
        f"the page raised an uncaught exception during {scenario!r}: "
        f"{report.get('page_errors')!r}"
    )
    assert not report.get("unhandled_rejections"), (
        f"the page left an unhandled rejection behind during {scenario!r}: "
        f"{report.get('unhandled_rejections')!r}"
    )
    return report


# ---------------------------------------------------------------------------
# The helpers
# ---------------------------------------------------------------------------


def _path(entry: Dict[str, Any]) -> str:
    """The path of a recorded request.

    The driver records the whole URL, so the path has to be taken out
    of it before it can be matched: the query string is dropped by the
    parser, and the scheme, the host and the port go with it.
    """
    return urlparse(str(entry["url"])).path


def _paths(requests: List[Dict[str, Any]]) -> List[str]:
    """The paths of a list of recorded requests."""
    return [_path(entry) for entry in requests]


def _detail_requests(requests: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The requests of a list that asked for a plan's own detail."""
    return [entry for entry in requests if DETAIL_PATH.match(_path(entry))]


def _state_requests(requests: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The requests of a list that asked for the read model."""
    return [entry for entry in requests if _path(entry) == STATE_PATH]


def _open_cards(cards: List[Dict[str, Any]]) -> List[str]:
    """The plans whose cards are open."""
    return [str(card["plan_id"]) for card in cards if card["expanded"] == "true"]


# ---------------------------------------------------------------------------
# The cases
# ---------------------------------------------------------------------------


def test_cards_collapsed_by_default(world: _SchedulerTruthWorld) -> None:
    """Every card is folded, and no plan's detail is ever asked for.

    A folded card shows four things and costs nothing: the plan's name,
    the phase the backend named, how long the plan has been running, and
    whether it holds capacity.  The panel is left alone for more than
    one of its own intervals, and in all that time it never asks for a
    single plan's detail -- a panel that fetched its details up front
    would look exactly the same on the screen.
    """
    report = _drive_and_check(world, "collapsed")
    cards = report["cards"]

    assert len(cards) >= 2, (
        f"the panel drew {len(cards)} card(s); a panel with fewer than two "
        "cards cannot be asked whether opening one folds the other"
    )

    for card in cards:
        where = f"the card of {card['plan_id']!r}"
        assert card["expanded"] == "false", (
            f"{where} was drawn open: {card!r}"
        )
        assert card["detail_visible"] is False, (
            f"the detail of a folded card was on screen: {card!r}"
        )
        assert card["detail_text"] == "", (
            f"a folded card carries a detail: {card!r}"
        )

        # The four things a folded card shows, and shows *visibly*.
        assert card["name_visible"] is True, f"{where} shows no name: {card!r}"
        assert card["name"], f"{where} has an empty name: {card!r}"
        assert card["phase_visible"] is True, f"{where} shows no phase: {card!r}"
        assert card["phase"], f"{where} has an empty phase: {card!r}"
        assert card["runtime_visible"] is True, (
            f"{where} shows no running time: {card!r}"
        )
        assert card["runtime"], f"{where} has no running time: {card!r}"
        assert card["capacity_visible"] is True, f"{where} shows no capacity: {card!r}"
        assert card["capacity"], f"{where} has no capacity: {card!r}"

    details = _detail_requests(report["requests"])
    assert details == [], (
        "the page asked for a plan's detail while every card was folded: "
        f"{_paths(details)!r}"
    )


def test_click_expands_one_detail_request(world: _SchedulerTruthWorld) -> None:
    """Opening a card asks for that card's detail, exactly once.

    The click's window is the measurement: the requests made between the
    click and the answer arriving.  It must hold exactly one detail
    request -- the click's own -- because a card that is opened costs
    one read and not two.

    Folding it again asks for nothing at all: the fold is a front-end
    state, and a click that was only meant to look must not spend a
    request.
    """
    report = _drive_and_check(world, "expand")
    plan_id = report["plan_id"]

    opened = report["opened"]
    mine = [card for card in opened if card["plan_id"] == plan_id]
    assert mine, f"the card of {plan_id!r} is not on the page any more: {opened!r}"
    assert mine[0]["expanded"] == "true", (
        f"the card did not open: {mine[0]!r}"
    )
    assert mine[0]["detail_visible"] is True, (
        f"the open card shows no detail: {mine[0]!r}"
    )
    assert mine[0]["detail_text"], (
        f"the open card carries no detail: {mine[0]!r}"
    )

    # -- and the click was what asked for it -------------------------------

    details = _detail_requests(report["open_window"])
    assert len(details) == 1, (
        f"opening the card cost {len(details)} detail requests, not one: "
        f"{_paths(details)!r}"
    )
    assert plan_id in details[0]["url"], (
        "the detail request was not about the card that was opened: "
        f"{details[0]['url']!r}"
    )

    # -- and folding it again asks for nothing -----------------------------

    folded = report["folded"]
    mine = [card for card in folded if card["plan_id"] == plan_id]
    assert mine, f"the card of {plan_id!r} is not on the page any more: {folded!r}"
    assert mine[0]["expanded"] == "false", (
        f"the card did not fold again: {mine[0]!r}"
    )
    assert mine[0]["detail_visible"] is False, (
        f"the folded card still shows a detail: {mine[0]!r}"
    )

    assert report["fold_window"] == [], (
        "folding the card asked for something: "
        f"{_paths(report['fold_window'])!r}"
    )


def test_accordion_switches_and_collapses_previous(
    world: _SchedulerTruthWorld,
) -> None:
    """Opening another card folds the first one, and never more than one.

    The invariant is checked at **every** change of the list, not only
    at the end: a panel that showed two open cards for a moment would
    pass an end-of-flow reading and fail the observer.
    """
    report = _drive_and_check(world, "accordion")
    first = report["first"]
    second = report["second"]

    assert first != second, (
        f"the panel drew one card twice: {first!r}"
    )

    after_first = report["after_first"]
    assert _open_cards(after_first) == [first], (
        "opening the first card did not open exactly that card: "
        f"{_open_cards(after_first)!r}"
    )

    after_second = report["after_second"]
    assert _open_cards(after_second) == [second], (
        "opening the second card did not fold the first one: "
        f"{_open_cards(after_second)!r}"
    )
    assert report["count_after_first"] == 1, (
        f"{report['count_after_first']} cards were open after the first click"
    )
    assert report["count_after_second"] == 1, (
        f"{report['count_after_second']} cards were open after the second click"
    )

    watch = report["watch"]
    assert watch["max"] <= 1, (
        f"{watch['max']} cards were open at the same time at some point: "
        f"{watch['samples']!r}"
    )


def test_refresh_resets_to_collapsed(world: _SchedulerTruthWorld) -> None:
    """A reload brings every card back folded, and keeps nothing.

    An open card shows what the plan was doing a moment ago.  A page
    that came back with a restored card would show that moment as if it
    were now -- so the state is **not** persisted: not in
    ``localStorage``, not in ``sessionStorage``, and not in the URL.

    The URL is not blank, and it does not have to be: a static route
    such as ``#/scheduler`` is how the operator comes back to the
    panel.  What it must not carry is the **fold** -- no plan id, no
    card's number, no expansion marker.

    The cards are read while the page is up, so this is also where the
    list's shape is judged: the plan list is a list of cards, and a
    card is a list item.
    """
    report = _drive_and_check(world, "refresh")
    plan_id = report["plan_id"]

    storage = report["storage_after"]
    assert storage["local"] == [], (
        "the page kept something in localStorage across a reload: "
        f"{storage['local_values']!r}"
    )
    assert storage["session"] == [], (
        "the page kept something in sessionStorage across a reload: "
        f"{storage['session_values']!r}"
    )
    assert storage["search"] == "", (
        f"the URL carries a query string across a reload: {storage['search']!r}"
    )
    fragment = storage["hash"]
    assert plan_id not in fragment, (
        f"the URL fragment names the plan that was open: {fragment!r}"
    )
    assert "expanded" not in fragment.lower(), (
        f"the URL carries an expansion marker across a reload: {fragment!r}"
    )
    assert plan_id not in storage["url"], (
        f"the URL names the plan that was open: {storage['url']!r}"
    )

    cards = report["cards_after"]
    assert cards, "the panel drew no card at all after the reload"
    for card in cards:
        assert card["tag"] == "LI", (
            f"the card of {card['plan_id']!r} is a <{card['tag']}>, not a "
            "<li>. The panel draws an ordered list of cards, and a card "
            "that is not a list item is not in the list."
        )
        assert card["expanded"] == "false", (
            f"the card of {card['plan_id']!r} came back open: {card!r}"
        )
        assert card["detail_visible"] is False, (
            f"the detail of the card of {card['plan_id']!r} was on screen "
            f"after the reload: {card!r}"
        )
        assert card["detail_text"] == "", (
            f"the card of {card['plan_id']!r} came back with a detail: {card!r}"
        )

    shape = report["list_shape"]
    assert shape["li_children"] == len(cards), (
        f"the plan list holds {shape['li_children']} list items and "
        f"{len(cards)} cards; its children are {shape['child_tags']!r}. "
        "Every card in the list is a list item, and the list holds "
        "nothing else."
    )


def test_tick_request_budget(world: _SchedulerTruthWorld) -> None:
    """One tick costs one read -- and one read more when a card is open.

    The panel's own timer is proved first: the panel reads the model on
    its own, within seven seconds of having drawn its cards.  Then the
    timer is stopped, and the tick is called by hand -- three times with
    every card folded, and three times with one card open -- so that the
    measurement is the tick's own cost and not the timer's luck.
    """
    report = _drive_and_check(world, "tick")

    # -- the timer is wired ------------------------------------------------

    assert report["natural_tick"] is not None, (
        "the panel did not read the read model on its own within seven "
        f"seconds; it asked for {_paths(report['requests'])!r}"
    )
    delay = report["natural_delay"]
    assert delay is not None and delay <= 7.0, (
        f"the panel's own tick came {delay!r}s after it drew its cards"
    )

    # -- a tick with every card folded --------------------------------------

    collapsed = report["collapsed_ticks"]
    assert len(collapsed) == 3, f"only {len(collapsed)} folded ticks were measured"
    for index, window in enumerate(collapsed):
        states = _state_requests(window)
        details = _detail_requests(window)
        assert len(states) == 1, (
            f"the folded tick #{index + 1} read the read model "
            f"{len(states)} times, not once: {_paths(window)!r}"
        )
        assert details == [], (
            f"the folded tick #{index + 1} asked for a plan's detail: "
            f"{_paths(details)!r}"
        )

    # -- a tick with one card open ------------------------------------------

    expanded = report["expanded_ticks"]
    assert len(expanded) == 3, f"only {len(expanded)} open ticks were measured"
    for index, window in enumerate(expanded):
        states = _state_requests(window)
        details = _detail_requests(window)
        assert len(states) == 1, (
            f"the open tick #{index + 1} read the read model "
            f"{len(states)} times, not once: {_paths(window)!r}"
        )
        assert len(details) <= 1, (
            f"the open tick #{index + 1} asked for {len(details)} plans' "
            f"details: {_paths(details)!r}"
        )
        assert len(window) <= 2, (
            f"the open tick #{index + 1} cost {len(window)} requests, more "
            f"than the two it is allowed: {_paths(window)!r}"
        )


def test_interaction_issues_no_write_requests(
    world: _SchedulerTruthWorld,
) -> None:
    """Opening and folding a card are reads, and nothing else.

    Folding and opening are a **front-end** state: the card says which
    it is with ``data-expanded`` and nothing else changes.  A fold that
    wrote to the server would be a second writer of the plan's state.
    """
    report = _drive_and_check(world, "nowrite")
    window = report["window"]

    assert window, (
        "the interactions asked for nothing at all, so the request log "
        "proves nothing: the case has to open a card and fold it again"
    )

    for entry in window:
        method = str(entry["method"]).upper()
        assert method in READ_METHODS, (
            f"the interaction used {method!r}, which is not a read: "
            f"{entry['url']!r}"
        )

    for entry in report["requests"]:
        method = str(entry["method"]).upper()
        assert method not in WRITE_METHODS, (
            f"the page used {method!r} on {entry['url']!r}; the panel's "
            "reads never write"
        )
