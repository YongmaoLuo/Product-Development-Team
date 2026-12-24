"""The scheduler page's acceptance, end to end: five facts the operator reads.

What this case is for
---------------------
The sibling cases in this directory each proved **one** local contract:
the card is folded by default, the phase is a label and a raw value, the
detail carries the server's own summary, the creation steps are not on
the scheduler page.  Every one of them read its own slice of the page.

This case reads the **whole** thing the way an operator does, on a real
server, in a real browser, and asks the only question that matters to
the person using the page:

    *does what the screen says match what the server says?*

So the flow is the operator's own: the page is opened, the 调度 button is
pressed, the first card is clicked open, the detail is read, the card is
clicked shut again, and the page is reloaded.  Nothing is stubbed on the
way: there is no ``page.route`` and no monkeypatched backend module.
Every number and every word on the screen came from the server this case
started, over the same HTTP the operator uses.

The five facts
--------------
1. the capacity strip's plan count is the server's ``fleet.plan_count``;
2. a card's phase is 「中文标签（原始相位）」 -- a Chinese label and the
   raw phase, side by side;
3. an opened card's detail carries the server's own progress -- the
   percentage and the fraction the plan's ``task_progress`` section
   carries (2026-12-21, repair-13: the card draws the **numbers**, not
   the plan card's own ``progress_view`` sentence);
4. the creation steps are **not** on the scheduler page;
5. the evidence -- the screenshots, the DOM snapshots and the request
   log -- is on disk, and the report says where.

And the flow's last step is checked too: a reload brings every card back
folded, because the open card is a front-end state and a front-end state
does not survive a reload.

Same source, same moment
-------------------------
The read model answers twice: once for the page and once for the case.
The two answers are read from the **same** server, and the numbers are
compared, not assumed.  A page that drew its own number would fail
here; a case that read a cached answer would not.

The port is read, not assumed
-----------------------------
``8765`` is the documented default, and the server is **asked** for it.
It falls back to the next free port when that one is taken -- and on a
developer machine it very often is -- so the port the page is opened on
is the one the server announced, never the one that was requested.

The skip policy
---------------
A machine without a browser that can be driven **skips** the case, and
the skip says out loud that the case is not evidence.  On CI the same
absence is a **failure**.  Both go through the gate the whole directory
shares (``_playwright_gate``).

The evidence
------------
The screenshots, the DOM snapshots, the request log and the report land
in ``backend/tests/e2e/artifacts/plan_scheduler/acceptance/`` and their
paths are printed in the report.  That directory is a runtime artifact
directory -- it is git-ignored, and the case clears the files it owns
before it writes, so a stale screenshot from an earlier run can never be
mistaken for this run's evidence.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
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


# ---------------------------------------------------------------------------
# The paths
# ---------------------------------------------------------------------------

#: ``<repo>/backend`` -- this file lives at
#: ``backend/tests/e2e/plan_scheduler/``.
BACKEND_DIR: Path = Path(__file__).resolve().parents[3]

#: Where the evidence lands.  It is under the tree's own runtime
#: artifact directory, which is git-ignored: the evidence is a by-product
#: of the run, not a source file.
ARTIFACTS_DIR: Path = (
    BACKEND_DIR / "tests" / "e2e" / "artifacts" / "plan_scheduler" / "acceptance"
)

#: The port the server is **asked** for.  The documented default; the
#: server falls back to the next free one, and the case reads the port
#: it announced.
REQUESTED_PORT: int = 8765

#: The phase text the page draws: a Chinese label and the raw phase,
#: side by side -- 「标签（原始相位）」.  The label carries no Latin
#: letters (the label is Chinese), and the raw value is the machine's
#: own identifier.
PHASE_TEXT = re.compile(r"^(?P<label>[^A-Za-z（）]+)（(?P<raw>[a-z_]+)）$")

#: The files this case owns inside the artifacts directory.  They are
#: cleared before the run, so a stale file can never pass for evidence.
ARTIFACT_NAMES: tuple[str, ...] = (
    "scheduler-collapsed.png",
    "scheduler-expanded.png",
    "scheduler-after-refresh.png",
    "dom-collapsed.html",
    "dom-expanded.html",
    "dom-after-refresh.html",
    "network.json",
    "report.json",
    "evidence.txt",
    "server.log",
)

#: What each of them is, in the report.
ARTIFACT_DESCRIPTIONS: tuple[tuple[str, str], ...] = (
    ("scheduler-collapsed.png", "the panel with every card folded"),
    ("scheduler-expanded.png", "the panel with the first card open"),
    ("scheduler-after-refresh.png", "the panel after a reload, every card folded"),
    ("dom-collapsed.html", "the DOM of the folded panel"),
    ("dom-expanded.html", "the DOM of the opened card"),
    ("dom-after-refresh.html", "the DOM after the reload"),
    ("network.json", "every request the page made, with the moment it made it"),
    ("report.json", "the whole reading, as the case read it"),
    ("evidence.txt", "this list"),
    ("server.log", "the server's own log -- the port it said it bound"),
)


# ---------------------------------------------------------------------------
# The driver -- the page, as the operator uses it
# ---------------------------------------------------------------------------

_DRIVER_SOURCE = r'''
"""Drive the scheduler page through the acceptance flow and report what it drew.

Arguments:
  1. the base url of the running server
  2. the directory the evidence is written into

The page is used the way an operator uses it: the 调度 button is pressed,
the first card is clicked open, it is clicked shut again, and the page is
reloaded.  Nothing is intercepted -- there is no route and no stubbed
response -- so every number and every word on the screen came from the
server this run started.
"""
import json
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

#: The panel's own list of cards.
CARD_SELECTOR = "#scheduler-plan-list .scheduler-plan-card"

#: How long the driver waits after a click, in milliseconds, before it
#: reads the page.  The wait makes the window cover a request the click
#: might have started and not finished.
SETTLE_MS = 800

#: How long the driver waits for the card's detail to arrive.
DETAIL_TIMEOUT_MS = 30000

#: How long the driver waits for the panel to draw its cards.
PANEL_TIMEOUT_MS = 30000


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


#: Everything the page is showing, read off the DOM.
READ_PANEL = """
() => {
    const isVisible = (el) => {
        if (!el) return false;
        const style = window.getComputedStyle(el);
        if (style.display === "none" || style.visibility === "hidden") return false;
        return el.getClientRects().length > 0;
    };
    const readStrip = (selector) => {
        const el = document.querySelector(selector);
        if (!el) return null;
        const pairs = [];
        let label = "";
        for (const child of Array.from(el.children)) {
            if (child.classList.contains("scheduler-capacity-label")) {
                label = (child.textContent || "").trim();
            } else if (child.classList.contains("scheduler-capacity-value")) {
                pairs.push([label, (child.textContent || "").trim()]);
            }
        }
        return {
            selector: selector,
            text: (el.textContent || "").trim(),
            pairs: pairs,
            visible: isVisible(el),
        };
    };
    const cards = [];
    document.querySelectorAll("#scheduler-plan-list .scheduler-plan-card")
        .forEach((card) => {
            const header = card.querySelector(".scheduler-plan-header");
            const strong = header ? header.querySelector("strong") : null;
            const phase = header ? header.querySelector("span:not([data-fact])") : null;
            const detail = card.querySelector(".scheduler-plan-detail");
            const badges = detail
                ? Array.from(detail.querySelectorAll(".exec-badge")).map((badge) => ({
                      cls: badge.className || "",
                      text: (badge.textContent || "").trim(),
                  }))
                : [];
            // The sections the card actually drew, in the order it drew
            // them: each one says what it is through its own kind, so
            // the list is what the server's sections are compared with.
            const sections = detail
                ? Array.from(detail.querySelectorAll("[data-section]")).map(
                      (section) => section.getAttribute("data-section") || ""
                  )
                : [];
            // The progress the card draws: the percentage and the
            // fraction the server's own progress section carried
            // (2026-12-21, repair-13 -- the old progress *badge* is not
            // drawn any more; the numbers are).
            const pct = detail
                ? detail.querySelector(".scheduler-detail-pct")
                : null;
            cards.push({
                plan_id: card.getAttribute("data-plan-id") || "",
                name: strong ? (strong.textContent || "").trim() : "",
                phase_text: phase ? (phase.textContent || "").trim() : "",
                expanded: card.getAttribute("data-expanded") || "",
                detail_text: detail ? (detail.textContent || "").trim() : "",
                detail_visible: isVisible(detail),
                detail_badges: badges,
                detail_sections: sections,
                detail_progress: pct ? (pct.textContent || "").trim() : "",
            });
        });
    const nav = document.querySelector("#steps-nav");
    const steps = nav ? Array.from(nav.querySelectorAll(".step")) : [];
    const empty = document.querySelector("#scheduler-empty");
    const error = document.querySelector("#scheduler-error");
    const view = document.querySelector("#scheduler-view");
    return {
        cards: cards,
        strips: {
            home: readStrip("#scheduler-capacity"),
            view: readStrip("#scheduler-view-capacity"),
        },
        scheduler_view_visible: isVisible(view),
        steps_nav_present: Boolean(nav),
        steps_nav_visible: isVisible(nav),
        steps_nav_step_count: steps.length,
        steps_visible_count: steps.filter(isVisible).length,
        empty_present: Boolean(empty),
        empty_visible: isVisible(empty),
        empty_text: empty ? (empty.textContent || "").trim() : "",
        error_visible: isVisible(error),
        body_text: (document.body ? (document.body.innerText || "") : ""),
    };
}
"""


def read_panel(page):
    """Everything the page is showing, read off the DOM."""
    return page.evaluate(READ_PANEL)


def open_panel(page, base):
    """Open the scheduler panel and wait until it has drawn its cards.

    The operator's way in: the 调度 button is pressed.  The cards are
    waited for, so that what is read is a panel that has drawn them.
    """
    page.goto(base.rstrip("/") + "/", wait_until="load")
    page.click("#btn-open-scheduler")
    page.wait_for_selector("#scheduler-view:not(.hidden)", timeout=PANEL_TIMEOUT_MS)
    page.wait_for_selector(CARD_SELECTOR, timeout=PANEL_TIMEOUT_MS)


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
    """Wait until the card is folded again and its detail is gone."""
    page.wait_for_function(
        """(planId) => {
            const card = document.querySelector(
                '#scheduler-plan-list .scheduler-plan-card[data-plan-id="' + planId + '"]'
            );
            if (!card) return true;
            if (card.getAttribute('data-expanded') === 'true') return false;
            const box = card.querySelector('.scheduler-plan-detail');
            return !(box && (box.textContent || '').trim().length > 0);
        }""",
        arg=plan_id,
        timeout=DETAIL_TIMEOUT_MS,
    )


def shot(page, shots, name):
    """Take a screenshot and say where it went."""
    path = shots / name
    page.screenshot(path=str(path), full_page=True)
    return str(path)


def dump_dom(page, shots, name):
    """Write the page's DOM out and say where it went."""
    path = shots / name
    path.write_text(page.content(), encoding="utf-8")
    return str(path)


base = sys.argv[1]
shots = Path(sys.argv[2])
shots.mkdir(parents=True, exist_ok=True)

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

        # -- 1. the panel, opened by the operator's own button -----------
        open_panel(page, base)
        collapsed = read_panel(page)
        collapsed_shot = shot(page, shots, "scheduler-collapsed.png")
        collapsed_dom = dump_dom(page, shots, "dom-collapsed.html")

        # -- 2. the first card, opened ------------------------------------
        cards = collapsed["cards"]
        plan_id = cards[0]["plan_id"] if cards else ""
        detail = None
        expanded_shot = ""
        expanded_dom = ""
        if plan_id:
            click_card(page, plan_id)
            wait_for_open(page, plan_id)
            page.wait_for_timeout(SETTLE_MS)
            expanded = read_panel(page)
            detail = expanded["cards"]
            expanded_shot = shot(page, shots, "scheduler-expanded.png")
            expanded_dom = dump_dom(page, shots, "dom-expanded.html")

            # -- 3. the same card, folded again --------------------------
            click_card(page, plan_id)
            wait_for_folded(page, plan_id)
            page.wait_for_timeout(SETTLE_MS)
            folded = read_panel(page)
        else:
            expanded = collapsed
            folded = collapsed

        # -- 4. the page, reloaded ---------------------------------------
        page.reload(wait_until="load")
        page.click("#btn-open-scheduler")
        page.wait_for_selector("#scheduler-view:not(.hidden)", timeout=PANEL_TIMEOUT_MS)
        page.wait_for_selector(CARD_SELECTOR, timeout=PANEL_TIMEOUT_MS)
        page.wait_for_timeout(SETTLE_MS)
        after_refresh = read_panel(page)
        refresh_shot = shot(page, shots, "scheduler-after-refresh.png")
        refresh_dom = dump_dom(page, shots, "dom-after-refresh.html")

        report = {
            "base_url": base,
            "plan_id": plan_id,
            "collapsed": collapsed,
            "expanded": expanded,
            "folded": folded,
            "after_refresh": after_refresh,
            "artifacts": {
                "scheduler-collapsed.png": collapsed_shot,
                "scheduler-expanded.png": expanded_shot,
                "scheduler-after-refresh.png": refresh_shot,
                "dom-collapsed.html": collapsed_dom,
                "dom-expanded.html": expanded_dom,
                "dom-after-refresh.html": refresh_dom,
            },
            "requests": log,
            "page_errors": page_errors,
            "unhandled_rejections": page.evaluate("() => window.__pdtUnhandled || []"),
        }
        (shots / "network.json").write_text(
            json.dumps(log, ensure_ascii=False, indent=2), encoding="utf-8"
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
    server, and a case that booted its own would pay the boot twice for
    a state that has to be the same anyway -- the plans are the same
    plans, and the cards are the same cards.
    """
    root = tmp_path_factory.mktemp("scheduler-truth-acceptance")
    instance = _SchedulerTruthWorld(root)
    # The documented default port is *asked for*.  The server falls back
    # to the next free one when it is taken, and the case reads the port
    # it announced -- so nothing here depends on the port being free.
    instance.requested_port = REQUESTED_PORT
    instance.seed_all()
    instance.start()
    _seed_live_plan_tasks(instance)
    try:
        instance.launch_plans()
        yield instance
    finally:
        _teardown_world(instance, archive=ARTIFACTS_DIR)


def _seed_live_plan_tasks(instance: _SchedulerTruthWorld) -> None:
    """Give the plan that is alive a task list, so it has progress to draw.

    The card the operator opens draws the **server's** numbers -- the
    percentage and the fraction -- and the server has no numbers at all
    for a plan with no tasks.  So the plan that is alive is given a task
    list here: one task the plan has finished and one it is waiting for.

    Without it the case would compare an empty answer with an empty
    screen, and a comparison between two empties cannot fail.
    """
    plan_dir = Path(instance.plans_dir) / LIVE_PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "tasks.json").write_text(
        json.dumps(
            {
                "requirement": "A plan the scheduler truth case opens.",
                "tasks": [
                    {
                        "id": "task-finished",
                        "title": "the task this plan has finished",
                        "description": "Written by the scheduler truth case.",
                        "status": "completed",
                    },
                    {
                        "id": "task-waiting",
                        "title": "the task this plan is waiting for",
                        "description": "Written by the scheduler truth case.",
                        "status": "pending",
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def _teardown_world(
    instance: _SchedulerTruthWorld,
    archive: Optional[Path] = None,
) -> None:
    """Stop the world, archive its log, and take its directory away.

    The world keeps its evidence outside its own directory, so that the
    evidence outlives the world being stopped -- but this case archives
    that evidence into the artifacts directory instead, so the temporary
    copy is a duplicate that only ever grows.  So it is copied across and
    then removed: a directory that is only added to is a leak, and a leak
    fills the disk of the machine that runs the suite every night.
    """
    artifacts_dir = getattr(instance, "artifacts_dir", None)
    try:
        instance.stop()
    finally:
        if artifacts_dir is not None:
            _discard_artifacts_dir(Path(artifacts_dir), archive)


def _discard_artifacts_dir(artifacts_dir: Path, archive: Optional[Path]) -> None:
    """Archive the server's log if asked, then remove the directory.

    Neither half may raise: a teardown that fails must not turn a green
    run red, and the archive is a copy -- the original is still there
    until the directory is removed.
    """
    source = artifacts_dir / "server.log"
    if archive is not None and source.exists():
        try:
            shutil.copyfile(source, Path(archive) / "server.log")
        except OSError:
            pass
    shutil.rmtree(artifacts_dir, ignore_errors=True)


@pytest.fixture(scope="module")
def acceptance(
    world: _SchedulerTruthWorld,
    pytestconfig: pytest.Config,
) -> Dict[str, Any]:
    """The whole acceptance flow, driven once, in one browser.

    The flow is the operator's own, and it is one flow: open the panel,
    read it folded, open the first card, read it open, fold it again,
    reload the page and read it folded once more.  Driving it once and
    reading the recording keeps the five cases honest -- they all look
    at the same screen, the way the operator does.
    """
    payload = _drive(world)
    _report_evidence(pytestconfig, payload)
    return payload


class _EvidenceReporter:
    """The plugin that writes the evidence into the terminal report.

    pytest captures everything a test writes to the terminal -- that is
    what the capture is for -- so a printed path is invisible in the
    report of a **green** run, and a green run is exactly when the
    evidence is worth naming.

    A plugin's ``pytest_terminal_summary`` runs after the capture has
    been let go, so what it writes lands in the report.  The plugin is
    registered by the fixture that produced the evidence, so nothing is
    registered -- and nothing is written -- when the case never ran.
    """

    def __init__(self) -> None:
        self.lines: List[str] = []

    def pytest_terminal_summary(
        self, terminalreporter: Any, exitstatus: Any, config: Any
    ) -> None:
        if not self.lines:
            return
        terminalreporter.write_sep("-", "scheduler truth acceptance: evidence")
        for line in self.lines:
            terminalreporter.write_line(f"[scheduler-truth-acceptance] {line}")


#: The one reporter this module installs.
_EVIDENCE_REPORTER = _EvidenceReporter()


def _report_evidence(
    pytestconfig: pytest.Config,
    payload: Dict[str, Any],
) -> None:
    """Put the evidence paths into the terminal report.

    The paths are also printed by every case, so they are in the test's
    own captured output as well -- where they are readable next to the
    assertion that produced them.
    """
    _EVIDENCE_REPORTER.lines = list(payload.get("evidence", []))
    name = "scheduler-truth-acceptance-evidence"
    if not pytestconfig.pluginmanager.hasplugin(name):
        pytestconfig.pluginmanager.register(_EVIDENCE_REPORTER, name)


# ---------------------------------------------------------------------------
# The driver
# ---------------------------------------------------------------------------


def _drive(world: _SchedulerTruthWorld) -> Dict[str, Any]:
    """Drive the acceptance flow and report what the page drew.

    The report is what the panel drew and what the page asked for, read
    off the page and off the wire by a separate process -- one line of
    JSON, printed by the driver and read back here.
    """
    interpreter = interpreter_or_skip(world._playwright_interpreter())
    ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    for name in ARTIFACT_NAMES:
        stale = ARTIFACTS_DIR / name
        if stale.exists():
            stale.unlink()

    script = world.artifacts_dir / "drive_scheduler_truth_acceptance.py"
    script.write_text(_DRIVER_SOURCE, encoding="utf-8")

    result = subprocess.run(
        [
            interpreter,
            str(script),
            world.base_url,
            str(ARTIFACTS_DIR),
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
        "the page raised an uncaught exception: "
        f"{payload.get('page_errors')!r}"
    )
    assert not payload.get("unhandled_rejections"), (
        "the page left an unhandled rejection behind: "
        f"{payload.get('unhandled_rejections')!r}"
    )

    payload["evidence"] = _write_evidence(payload)
    (ARTIFACTS_DIR / "report.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    _archive_server_log(world)
    return payload


def _archive_server_log(world: _SchedulerTruthWorld) -> None:
    """Copy the server's own log into the evidence directory.

    The log is the record of the port the server **bound**, read out of
    the server's mouth: it says which port was asked for, which one was
    taken and which one was used instead.  It is copied while the server
    is still running, so that the case can read it, and again by the
    teardown once the server has stopped and the log is complete.
    """
    source = world.artifacts_dir / "server.log"
    if not source.exists():
        return
    try:
        shutil.copyfile(source, ARTIFACTS_DIR / "server.log")
    except OSError:
        pass


def _write_evidence(payload: Dict[str, Any]) -> List[str]:
    """Write the evidence index and return the lines that name it.

    The index is written **after** the report, so the report's own path
    is in it: the evidence names the evidence.
    """
    lines: List[str] = []
    for name, description in ARTIFACT_DESCRIPTIONS:
        path = ARTIFACTS_DIR / name
        lines.append(f"{path}  --  {description}")
    text = (
        "The scheduler page's acceptance evidence.\n"
        f"server: {payload.get('base_url')}\n"
        f"plan opened: {payload.get('plan_id')}\n"
        "\n"
        + "\n".join(lines)
        + "\n"
    )
    (ARTIFACTS_DIR / "evidence.txt").write_text(text, encoding="utf-8")
    return lines


# ---------------------------------------------------------------------------
# The helpers
# ---------------------------------------------------------------------------


def _strip_value(pairs: List[Any], label: str) -> Optional[str]:
    """The value the strip draws under *label*.

    The strip is a sequence of labelled values -- 「计划数 已用 2 / 共 0」 --
    so the value is found by its label and not by its position: a strip
    that grows a dimension does not move the others.
    """
    for pair in pairs:
        if len(pair) == 2 and str(pair[0]).strip() == label:
            return str(pair[1]).strip()
    return None


def _plan_rows(state: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """The read model's own rows, by the plan they are about."""
    rows = state.get("plans")
    if not isinstance(rows, list):
        return {}
    return {
        str(row.get("plan_id")): row
        for row in rows
        if isinstance(row, dict) and row.get("plan_id")
    }


def _print_evidence(report: Dict[str, Any]) -> None:
    """Say where the evidence is, in the report."""
    print("[scheduler-truth-acceptance] evidence:")
    for line in report.get("evidence", []):
        print(f"[scheduler-truth-acceptance]   {line}")


# ---------------------------------------------------------------------------
# The cases
# ---------------------------------------------------------------------------


def test_capacity_strip_matches_api_plan_count(
    world: _SchedulerTruthWorld,
    acceptance: Dict[str, Any],
) -> None:
    """The strip's plan count is the server's own plan count.

    The strip is read off the screen -- the labelled pairs it draws --
    and the number is compared with the ``fleet.plan_count`` the server
    answers with.  The two come from the same server, so a page that
    kept its own number would be caught here.

    The count is also checked to be **non-zero**: two readings that both
    say zero are not evidence that they agree, they are evidence that
    nothing was working.
    """
    _print_evidence(acceptance)

    state = world.scheduler_state()
    expected = int(state["fleet"]["plan_count"])
    assert expected > 0, (
        "the fleet is empty: a strip that says zero and an endpoint that "
        "says zero agree without proving they read the same thing"
    )

    collapsed = acceptance["collapsed"]
    for key in ("view", "home"):
        strip = collapsed["strips"][key]
        assert strip is not None, f"the page draws no {key} capacity strip"
        drawn = _strip_value(strip["pairs"], "已用")
        assert drawn is not None, (
            f"the {key} strip draws no 「已用」 number: {strip['text']!r}"
        )
        assert int(drawn) == expected, (
            f"the {key} strip draws {drawn} plans and the server says "
            f"{expected}: {strip['text']!r}"
        )

    # The strip the operator is looking at is the one on the scheduler
    # view; the home page's strip is the same reading drawn twice.
    view_strip = collapsed["strips"]["view"]
    assert view_strip["visible"] is True, (
        "the scheduler view's capacity strip is not on the screen"
    )

    # The panel really drew the plans the strip counts.  The empty state
    # is a statement about a read that SUCCEEDED and found nothing, and
    # this read found plans -- so the words must not be on the screen.
    assert collapsed["empty_visible"] is False, (
        "the panel says 「当前没有计划」 while it is drawing plans"
    )
    assert "当前没有计划" not in collapsed["body_text"], (
        "the empty state's words are on the screen: "
        f"{collapsed['body_text'][:200]!r}"
    )
    assert collapsed["error_visible"] is False, (
        "the panel is showing a failure while it is drawing plans"
    )


def test_card_phase_rendered_as_label_with_raw(
    world: _SchedulerTruthWorld,
    acceptance: Dict[str, Any],
) -> None:
    """Every card's phase is a Chinese label and the raw phase.

    The page shows 「标签（原始相位）」 and never a bare English phase:
    the label carries no Latin letters at all, so a raw value that
    escaped into the label is caught here.  And the text is compared
    with the read model's own row -- the label and the raw phase are the
    server's, so the page is not free to spell them its own way.
    """
    _print_evidence(acceptance)

    state = world.scheduler_state()
    rows = _plan_rows(state)

    cards = acceptance["collapsed"]["cards"]
    assert cards, "the page drew no card at all"

    for card in cards:
        text = str(card["phase_text"])
        matched = PHASE_TEXT.fullmatch(text)
        assert matched is not None, (
            f"the phase text is not 「标签（原始相位）」: {text!r}"
        )
        assert not any(ch.isascii() and ch.isalpha() for ch in matched.group("label")), (
            f"the phase label carries an English word: {text!r}"
        )

        plan_id = str(card["plan_id"])
        row = rows.get(plan_id)
        assert row is not None, (
            f"the page draws a plan the read model does not know: {plan_id!r}"
        )
        expected = "{0}（{1}）".format(
            str(row.get("label") or ""), str(row.get("phase") or "")
        )
        assert text == expected, (
            f"the card draws {text!r} and the server says {expected!r}"
        )


def test_expand_shows_progress_view_summary(
    world: _SchedulerTruthWorld,
    acceptance: Dict[str, Any],
) -> None:
    """The opened card carries the server's own progress wording.

    The detail is read off the screen and compared with the answer the
    plan's own **detail endpoint** gives: the sections it hands over.
    The card draws those sections and nothing else, so what is on the
    screen is the server's own progress -- the same sections, in the
    same order, in the server's wording -- and not a second phrasing
    of it built in the page.

    Neither half of the comparison can pass by accident: the server's
    sentence must not be empty, and the drawn sections must be exactly
    the ones the server sent.

    The card also carries the server's own progress **numbers**: the
    percentage and the fraction out of the plan's ``task_progress``
    section.  The answer is not empty, and the text the card draws is
    not empty either -- so the comparison cannot pass by accident on an
    empty box.

    2026-12-21（repair-13）：面板的卡片读的是**详情端点**，画的是
    百分比与分数（50% (1/2)）；计划卡片自己那句 ``progress_view`` 的
    「1/2 完成」不再被面板画出来，拿它当判据，正确的卡片也会永远对不上。
    """
    _print_evidence(acceptance)

    plan_id = str(acceptance["plan_id"])
    assert plan_id, "the flow opened no card at all"

    status, payload = world.get(f"/api/scheduler/plan/{plan_id}/detail")
    assert status == 200, (
        f"the plan's detail endpoint answered {status}: {payload!r}"
    )
    sections = [
        section
        for section in ((payload or {}).get("sections") or [])
        if isinstance(section, dict)
    ]
    assert sections, (
        "the server's own detail answer carries no section: the comparison "
        f"below would pass on an empty box: {payload!r}"
    )
    kinds = [str(section.get("kind") or "") for section in sections]
    assert kinds, (
        f"the server's sections carry no kind: {sections!r}"
    )

    # The progress the server reports: the percentage and the fraction
    # out of the plan's own ``task_progress`` section.
    progress_section = next(
        (row for row in sections if row.get("kind") == "task_progress"),
        None,
    )
    assert progress_section is not None, (
        "the server reports no progress for this plan: the comparison "
        f"below would pass on an empty box: {sections!r}"
    )
    counts = progress_section.get("counts") or {}
    expected = "{0}% ({1}/{2})".format(
        progress_section.get("percent"),
        counts.get("completed"),
        counts.get("total"),
    )

    expanded = acceptance["expanded"]
    card = next(
        (row for row in expanded["cards"] if str(row["plan_id"]) == plan_id),
        None,
    )
    assert card is not None, (
        f"the opened card {plan_id!r} is not on the page any more"
    )
    assert card["expanded"] == "true", (
        f"the card {plan_id!r} is not open: {card!r}"
    )
    assert card["detail_visible"] is True, (
        f"the detail of {plan_id!r} is not on the screen"
    )

    # -- the card drew the server's sections, and only those --------------

    drawn = [str(kind) for kind in (card.get("detail_sections") or [])]
    assert drawn == kinds, (
        f"the card drew {drawn!r} and the server sent {kinds!r}"
    )

    # -- and the wording inside them is the server's wording --------------

    detail_text = str(card["detail_text"])
    sentences = [
        str(section.get("text") or "")
        for section in sections
        if str(section.get("kind") or "") == "phase"
    ]
    assert sentences, (
        f"the server's detail answer carries no phase section: {sections!r}"
    )
    sentence = sentences[0]
    assert sentence, (
        "the server's own sentence is empty: the comparison below would "
        "pass on an empty box"
    )
    assert sentence in detail_text, (
        f"the detail does not carry the server's sentence {sentence!r}: "
        f"{detail_text!r}"
    )

    # -- and the numbers it draws are the numbers the server reports ------

    assert expected in detail_text, (
        f"the detail does not carry the server's progress {expected!r}: "
        f"{detail_text!r}"
    )

    drawn_progress = str(card["detail_progress"])
    assert drawn_progress, (
        "the detail draws no progress of its own: " f"{card!r}"
    )
    assert drawn_progress == expected, (
        f"the card draws {drawn_progress!r} and the server says {expected!r}"
    )


def test_steps_nav_absent_on_scheduler(
    world: _SchedulerTruthWorld,
    acceptance: Dict[str, Any],
) -> None:
    """The creation steps are not on the scheduler page.

    The step indicator belongs to the creation views; the scheduler view
    is not one of them, so the indicator is hidden and **none** of its
    steps is on the screen.

    The indicator is measured by what is *visible*, not by what the
    document carries: the steps are built once and kept, and hiding a
    container does not empty it.  So the case asks three things -- the
    indicator is there, it is not visible, and no step of it is
    visible -- so the two answers above are not vacuous.
    """
    _print_evidence(acceptance)

    collapsed = acceptance["collapsed"]
    assert collapsed["scheduler_view_visible"] is True, (
        "the scheduler view was not opened"
    )
    assert collapsed["steps_nav_present"] is True, (
        "the page carries no step indicator at all: the answers below "
        "would say nothing about the scheduler view"
    )
    assert collapsed["steps_nav_visible"] is False, (
        "the creation steps are drawn on the scheduler view"
    )
    assert collapsed["steps_visible_count"] == 0, (
        f"{collapsed['steps_visible_count']} creation steps are on the screen"
    )
    assert collapsed["steps_nav_step_count"] > 0, (
        "the indicator carries no step at all: the answers above say "
        "nothing about the scheduler view"
    )


def test_refresh_resets_to_collapsed(
    world: _SchedulerTruthWorld,
    acceptance: Dict[str, Any],
) -> None:
    """A reload brings every card back folded.

    The card that was open is a front-end state, and a front-end state
    does not survive a reload: the operator comes back to the panel and
    has to open the card again to look at it.  So the page is reloaded,
    the panel is opened again, and every card has to be folded.

    The case also asks for the card to be **there**: a panel that came
    back empty would pass a "nothing is open" check without proving the
    panel drew anything at all.
    """
    _print_evidence(acceptance)

    after = acceptance["after_refresh"]
    cards = after["cards"]
    assert cards, "the panel drew no card after the reload"

    for card in cards:
        assert card["expanded"] != "true", (
            f"the card {card['plan_id']!r} is still open after the reload"
        )
        assert not card["detail_text"], (
            f"the card {card['plan_id']!r} still carries a detail after the "
            f"reload: {card['detail_text']!r}"
        )
        assert card["detail_visible"] is False, (
            f"the detail of {card['plan_id']!r} is on the screen after the "
            "reload"
        )


def test_artifacts_archived(
    world: _SchedulerTruthWorld,
    acceptance: Dict[str, Any],
) -> None:
    """The evidence is on disk, and the report says where.

    A screenshot that is not there is not evidence, and a report that
    does not name the file is not a report.  So the files are checked
    for existence **and** for size, the screenshots are checked for the
    PNG's own signature, and the paths are printed.
    """
    _print_evidence(acceptance)

    assert ARTIFACTS_DIR.is_dir(), (
        f"the evidence directory is not there: {ARTIFACTS_DIR}"
    )

    for name in ARTIFACT_NAMES:
        path = ARTIFACTS_DIR / name
        assert path.exists(), f"the evidence file is missing: {path}"
        assert path.stat().st_size > 0, f"the evidence file is empty: {path}"

    for name in (
        "scheduler-collapsed.png",
        "scheduler-expanded.png",
        "scheduler-after-refresh.png",
    ):
        path = ARTIFACTS_DIR / name
        assert path.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n", (
            f"the screenshot is not a PNG: {path}"
        )

    # The flow itself is in the evidence: the page was opened, a card was
    # opened, and the page came back folded after the reload.
    assert acceptance["plan_id"], "the flow opened no card"
    assert acceptance["collapsed"]["cards"], "the flow drew no card"
    assert acceptance["expanded"]["cards"], "the flow read no card"
    assert acceptance["requests"], "the page made no request at all"

    report = json.loads(
        (ARTIFACTS_DIR / "report.json").read_text(encoding="utf-8")
    )
    # The port the page was opened on is the one the server **announced**
    # -- not the one that was asked for.  The two differ whenever the
    # requested port was taken, which is the normal case on a developer
    # machine, so a case that wrote the requested port down would be
    # naming a port nobody listened on.
    announced = f"http://127.0.0.1:{world.port}"
    assert report.get("base_url") == announced, (
        "the report names a different port than the one the server "
        f"announced: {report.get('base_url')!r} against {announced!r}"
    )
    health, _ = world.get("/health")
    assert health == 200, (
        f"the server does not answer on the port the page was opened on: "
        f"{announced} answered {health}"
    )

    # The server's own log is archived too.  It is the record of the port
    # the server **bound**, read out of the server's mouth rather than out
    # of the case's own belief -- and it is the one line that says the
    # requested port was taken and another one was used.
    log = (ARTIFACTS_DIR / "server.log").read_text(encoding="utf-8")
    assert f"127.0.0.1:{world.port}" in log, (
        "the server's own log does not name the port the server bound: "
        f"{world.port}"
    )


def test_teardown_removes_the_temp_artifacts_dir(tmp_path: Path) -> None:
    """The teardown takes the temporary directory with it.

    The world keeps its evidence outside its own directory, so that the
    evidence outlives the world being stopped -- but a directory that is
    only ever added to is a leak, and a leak fills the disk of the
    machine that runs the suite every night.  So the teardown stops the
    world and then removes the directory this run created.
    """
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    (artifacts / "server.log").write_text("the server's log", encoding="utf-8")

    stopped: List[bool] = []

    class _World:
        """The world, as far as the teardown is concerned."""

        def __init__(self) -> None:
            self.artifacts_dir = artifacts

        def stop(self) -> None:
            stopped.append(True)

    _teardown_world(_World())

    assert stopped == [True], "the teardown did not stop the world"
    assert not artifacts.exists(), (
        f"the teardown left the temporary directory behind: {artifacts}"
    )
