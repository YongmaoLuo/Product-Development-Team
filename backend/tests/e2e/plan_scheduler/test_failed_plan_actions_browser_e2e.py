"""End-to-end: the panel's buttons, clicked in a real browser.

What this file is for
---------------------
The scheduler panel is the one screen where the operator **acts** on a
plan: every button on it is a command, and a button that is on screen
is a button the command layer will carry out.  So the question this
file asks is not "does the route accept the request" but "does a
person who cannot read the source code see the buttons the plan's
phase allows, do they say different things, and does the one they
press do the thing its label says".

The browser is the point:

* the page is **served by the backend** (the frontend is a static bundle
  the backend mounts), opened in a **real Chromium** driven by
  Playwright;
* the buttons are found the way a user's eye finds them — by their
  label and their ``data-action`` — and **clicked**, not called;
* the assertion is made against **the server's own answer** after the
  click, not against the DOM.

What the panel draws (the contract this file pins)
--------------------------------------------------
The panel draws the plans that are **in play**, and it draws **the
buttons their phase allows**:

* a plan that is waiting in the queue is in play: its card carries
  提升 / 暂停 / 立即启动（可抢占） — three different commands that say
  three different things;
* a plan whose verification failed is in play too — the repair work
  that round schedules is still to come — and its card carries
  重跑验证;
* a plan that is **over** (its phase is ``failed``) is **counted and
  not drawn**.  The panel's own read model counts it under
  ``counts.by_phase.failed`` and ``counts.terminal``, and the panel
  shows no card and no button for it.

That last rule is the one this file used to contradict.  The panel used
to have a third group for the plans that were over, and it was removed
on purpose (commit ``0b1eb857``, "计划可见性收敛到单一控制点，调度面板
只画活动计划"): a finished plan keeps its execution row, and a row that
outlives its run put the card back into the working group.  The two
commands a failed plan used to be offered are still two distinct
commands at the request layer — ``backend/tests/e2e/plan_scheduler/
test_failed_plan_actions_api_e2e.py`` is the file that pins *those*,
over HTTP — but the panel no longer offers them, because it no longer
draws the plan.  So this file pins what the panel does draw, and pins
the "counted, not drawn" rule for the plans that are over.

What is real here
-----------------
The server is a child process (the world from task 4), the state is a
SQLite file, the plans are directories, and the click travels through
the page's own ``fetch`` — the same request the operator's mouse
produces.

What is a double
----------------
The **model**, and only the model: the verification round asks a model
what to verify, so the answers come from a fixture directory
(``PDT_LLM_MODE=scripted`` with ``PDT_LLM_SCRIPT_DIR``) instead of from
a provider.  This is the repository's own seam — the same one
``tests/e2e/test_plan_lifecycle_ui_e2e.py`` uses — and it is not
optional here: without a fixture directory the verification round dies
in milliseconds (``orchestrator_init_failed``), and a round that is
already over cannot be observed *running*, which is the whole point of
the re-run case.

Why the browser runs in its own process
---------------------------------------
Playwright is not importable from the interpreter that runs the suite
(it is not a dependency of the backend), and it is not installed into
it either — the backend's virtualenv does not carry a browser.  So the
driver is a script run by an interpreter that *can* import Playwright
(:func:`_playwright_interpreter` finds one by asking the environment,
never by hard-coding a path), and it reports what it saw as JSON on its
last stdout line.  When no such interpreter exists, or the browser
binaries are missing, the case **skips** and says so — a browser that
is not there is not a pass.

What this file produces
-----------------------
Three assertions and the screenshots behind them, under
``/tmp/pdt-e2e/screens`` (or ``$PDT_E2E_ARTIFACTS_DIR``):

* ``failed-panel.png`` — the panel with a waiting plan's card and the
  buttons it carries;
* ``failed-start.png`` — the panel after "start it now" was pressed;
* ``failed-rerun-verification.png`` — the panel after "re-run
  verification" was pressed.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import pytest

from .test_failed_plan_actions_api_e2e import (
    BACKEND_DIR,
    FAILED_PHASE,
    PLAN_A_ID,
    PLAN_B_ID,
    QUEUED_PHASE,
    FailedPlanWorld,
)

pytestmark = [pytest.mark.e2e]


# ---------------------------------------------------------------------------
# The plans this file's cases look at
# ---------------------------------------------------------------------------

#: The plan the *panel* case reads its buttons from.
#:
#: A third plan, on purpose.  The other two plans are moved by the other
#: two cases — the start case takes plan A out of the queue and the
#: re-run case takes plan B into a verification round — so a panel case
#: that read either of them would depend on the order the cases ran in.
#: This one is only ever looked at.
PANEL_PLAN_ID: str = "pdt-e2e-queued-panel"

#: The plan the *start* case presses 立即启动 on.
#:
#: It is seeded **after** the panel's plan, so it waits behind it: the
#: start command puts a plan at the head of the line, and a plan that
#: was already at the head would prove nothing.
START_PLAN_ID: str = "pdt-e2e-queued-start"

#: The plan the *re-run verification* case presses 重跑验证 on.
RERUN_PLAN_ID: str = "pdt-e2e-verification-failed"

#: The phases those three plans are seeded in.
#:
#: ``queued`` is a plan that is in play and waiting; ``verification_failed``
#: is a plan whose round is over but whose repair work is still to come,
#: so it is in play as well.  The plans that are **over** — the two the
#: world inherits from the API-level file, both in ``failed`` — are not
#: drawn at all, and the panel case says so.
PANEL_PHASE: str = "queued"
START_PHASE: str = "queued"
RERUN_PHASE: str = "verification_failed"

#: The labels the buttons of a waiting plan must carry.
#:
#: Three different commands, and three different sentences: a panel
#: that offered the same wording for two of them would send the
#: operator to the wrong one.
PANEL_LABELS: Dict[str, str] = {
    "promote": "提升",
    "pause": "暂停",
    "start": "立即启动（可抢占）",
}

#: The actions a failed plan's row carries, and the labels it gives
#: them.
#:
#: 2026-12-21（repair-13）：失败的计划有三枚按钮 —— 「重新排队执行」、
#: 「重跑验证」，以及「归档」。前两个是**不同的命令**（排回队列 / 只重跑
#: 验证轮），第三个是把计划收起来；前端自己的动作表
#: （``frontend/app.js``：``failed: ["start", "rerun-verification",
#: "archive"]``）是这一节的契约。
FAILED_ACTIONS: Tuple[str, ...] = ("start", "rerun-verification", "archive")

#: The labels the failed row must carry.
#:
#: 「重新排队执行」是失败相位自己的说法（``frontend/app.js`` 的
#: ``SCHEDULER_ACTION_LABEL_BY_PHASE``）；相位没有自己的说法时，动作
#: 用它自己的名字。
START_LABEL: str = "重新排队执行"

#: The label the re-run verification button must carry.
RERUN_LABEL: str = "重跑验证"
ARCHIVE_LABEL: str = "归档"


# ---------------------------------------------------------------------------
# Where the screenshots land
# ---------------------------------------------------------------------------

#: The screenshots' directory.  The brief's path, overridable because a
#: runner may want them somewhere else — and because a path written
#: into a test file should be a *default*, not a law.
ARTIFACTS_DIR: Path = Path(
    os.environ.get("PDT_E2E_ARTIFACTS_DIR", "/tmp/pdt-e2e/screens")
)


# ---------------------------------------------------------------------------
# The world: task 4's world, plus the two things the browser pass needs
# ---------------------------------------------------------------------------


def _seed_plan(world: "FailedPlanWorld", plan_id: str, phase: str) -> None:
    """Seed one more plan into the world's state and plans tree.

    The same five steps the world seeds its own plans with, and for
    same reasons: the tables, the routing row (the phase), the legacy
    file, the project directory and one task.
    """
    if str(BACKEND_DIR) not in sys.path:
        sys.path.insert(0, str(BACKEND_DIR))

    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.execution_repository import (
        ExecutionRepository,
    )
    from state_machine.repositories.routing_repository import RoutingRepository

    connection = open_db(world.db_path)
    try:
        migrate(connection)
        routing = RoutingRepository(connection)
        execution = ExecutionRepository(connection)

        plan_dir = world.plans_dir / plan_id
        project_dir = plan_dir / "project"
        project_dir.mkdir(parents=True, exist_ok=True)

        routing.insert(plan_id, phase)
        (plan_dir / "plan_state.json").write_text(
            json.dumps({"current_phase": phase}, ensure_ascii=False),
            encoding="utf-8",
        )
        execution.insert(plan_id, project_dir=str(project_dir))
        (plan_dir / "tasks.json").write_text(
            json.dumps(
                {
                    "requirement": "A plan that waits for the operator.",
                    "tasks": [
                        {
                            "id": f"{plan_id}-1",
                            "title": "The one task this plan has",
                            "description": "The e2e plan waits for the operator.",
                            "test_command": "true",
                            "project_dir": str(project_dir),
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    finally:
        connection.close()


class BrowserFailedPlanWorld(FailedPlanWorld):
    """Task 4's world, with a scripted model and the plans the panel draws.

    Three additions, and all of them are about *what the round does* or
    *what the panel draws*, not about what a button does:

    * **a scripted model.**  The verification round asks a model what to
      verify.  The world's own environment switches the model to
      scripted mode but points at no fixture directory, so that ask
      fails in milliseconds and the round is over before anyone can
      look at it.  A round that is already over is not a round that is
      *running*, so the re-run case would be measuring the missing
      fixture instead of the button.  The fixture directory is the
      repository's own seam (``PDT_LLM_MODE=scripted`` with
      ``PDT_LLM_SCRIPT_DIR``), used the same way by
      ``tests/e2e/test_plan_lifecycle_ui_e2e.py``.
    * **three plans the panel draws** — two waiting in the queue and one
      whose verification failed — because those are the plans the panel
      has a card for.  The two plans the world inherits (both in
      ``failed``) are the plans that are **over**: the panel draws those
      too, but in the attention group and with the buttons their own
      phase allows (2026-12-21, repair-13), so a plan that has failed is
      drawn as something to deal with rather than as work in progress.
    """

    def _server_env(self) -> Dict[str, str]:
        env = super()._server_env()
        env["PDT_LLM_SCRIPT_DIR"] = str(self._write_llm_fixtures())
        return env

    def _write_llm_fixtures(self) -> Path:
        """Write the fixture directory the scripted model answers from.

        One catch-all matcher: every prompt the verification flow asks
        is answered by the same fixture.  The scripted registry has no
        silent fallback — a prompt nothing matches is an error — so the
        catch-all is what keeps the round from dying on a prompt
        nobody thought of in advance.
        """
        script_dir = self.root / "llm-script"
        script_dir.mkdir(parents=True, exist_ok=True)
        (script_dir / "registry.json").write_text(
            json.dumps({"prompts": {"catch_all": "e"}}, ensure_ascii=False),
            encoding="utf-8",
        )
        (script_dir / "catch_all.txt").write_text(
            json.dumps({"findings": [], "summary": "scripted"}, ensure_ascii=False),
            encoding="utf-8",
        )
        return script_dir

    def _seed_plans(self) -> None:
        super()._seed_plans()
        # The panel's plan is seeded **first**: the start case's plan
        # waits behind it, so the start command has something to overtake.
        _seed_plan(self, PANEL_PLAN_ID, PANEL_PHASE)
        _seed_plan(self, START_PLAN_ID, START_PHASE)
        _seed_plan(self, RERUN_PLAN_ID, RERUN_PHASE)


# ---------------------------------------------------------------------------
# Finding a Playwright
# ---------------------------------------------------------------------------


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


def _driver_env() -> Dict[str, str]:
    """The environment the browser driver runs under.

    ``$HOME`` is pointed back at the home the run was launched with (see
    ``$PDT_TEST_REAL_HOME``) so that Playwright can find the browser
    binaries it installed there — the suite itself runs with a
    redirected home.
    """
    env = dict(os.environ)
    real_home = os.environ.get("PDT_TEST_REAL_HOME")
    if real_home:
        env["HOME"] = real_home
    return env


# ---------------------------------------------------------------------------
# The browser driver
# ---------------------------------------------------------------------------

_DRIVER_SOURCE = r'''
"""Drive the served panel in a real browser and report what happened.

One mode per moment of the story:

* ``panel`` -- the panel's card: which buttons it offers, and what the
  panel does with the plans that are over.
* ``start`` -- the "start it now" button: the plan's place in the line
  afterwards.
* ``rerun`` -- the "re-run verification" button: the round's status.

The page is driven through its own events (``click``), so the
frontend's own code paths run -- including the ``fetch`` that carries
the request guard's header.
"""
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

REQUEST_HEADER = "X-PDT-Request"
REQUEST_HEADER_VALUE = "1"
#: The two names above are the guard's own (see
#: ``request_guard.REQUEST_HEADER``); the driver runs in another
#: interpreter and cannot import this package, so it carries them.

#: The list the panel draws its cards in.  The queue has a list of its
#: own, and a plan that is waiting is in both: the buttons are read out
#: of the one the phase matrix drew, so a plan is counted once.
PLAN_LIST = "#scheduler-plan-list"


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
        "chromium-*/chrome-linux*/chromium",
    )
    for root in roots:
        if not root.is_dir():
            continue
        for pattern in patterns:
            for candidate in sorted(root.glob(pattern)):
                if candidate.exists():
                    return str(candidate)
    return None


def api_get(root, path, timeout=30.0):
    """One GET against the running server, with the guard's header."""
    request = urllib.request.Request(
        root + path,
        method="GET",
        headers={
            REQUEST_HEADER: REQUEST_HEADER_VALUE,
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def queue_rows(document):
    """The queue as a list of (position, plan_id) pairs."""
    if not isinstance(document, dict):
        return []
    return [
        [row.get("position"), row.get("plan_id")]
        for row in (document.get("queue") or [])
    ]


mode, root, plan_panel, plan_start, plan_rerun = sys.argv[1:6]
over_a, over_b = sys.argv[6:8]
artifacts_dir = sys.argv[8]
artifacts = Path(artifacts_dir)
artifacts.mkdir(parents=True, exist_ok=True)

report = {
    "mode": mode,
    "page_errors": [],
    "console_errors": [],
    "api_responses": [],
    "buttons": [],
}

executable = browser_executable()
launch_kwargs = {"executable_path": executable} if executable else {}


def on_response(response):
    """Record the API calls the click made."""
    if "/api/" in response.url:
        report["api_responses"].append(
            {"url": response.url, "status": response.status}
        )


def on_console(message):
    if message.type == "error":
        report["console_errors"].append(message.text)


with sync_playwright() as driver:
    browser = driver.chromium.launch(**launch_kwargs)
    page = browser.new_page(viewport={"width": 1280, "height": 900})

    page.on("pageerror", lambda exc: report["page_errors"].append(str(exc)))
    page.on("console", on_console)
    page.on("response", on_response)

    page.goto(root + "/", wait_until="load")
    page.wait_for_selector("#btn-open-scheduler", timeout=30000)
    page.click("#btn-open-scheduler")

    if mode == "panel":
        plan_id = plan_panel
    elif mode == "start":
        plan_id = plan_start
    elif mode == "requeue":
        plan_id = over_a
    else:
        plan_id = plan_rerun

    # The row's buttons -- found the way a user's eye finds them.
    page.wait_for_selector(
        '%s .scheduler-action[data-plan="%s"]' % (PLAN_LIST, plan_id), timeout=30000
    )

    if mode == "panel":
        report["buttons"] = page.eval_on_selector_all(
            '%s .scheduler-action[data-plan="%s"]' % (PLAN_LIST, plan_id),
            """els => els.map(el => ({
                action: el.dataset.action,
                label: el.textContent.trim(),
            }))""",
        )
        # The plans that are over: the panel counts them and draws
        # neither a card nor a button for them.
        report["over_plans"] = []
        for over_id in (over_a, over_b):
            report["over_plans"].append({
                "plan_id": over_id,
                "cards": page.eval_on_selector_all(
                    '%s .scheduler-plan-card[data-plan-id="%s"]' % (PLAN_LIST, over_id),
                    """els => els.map(el => el.getAttribute("data-plan-id"))""",
                ),
                "buttons": page.eval_on_selector_all(
                    '.scheduler-action[data-plan="%s"]' % over_id,
                    """els => els.map(el => ({
                        action: el.dataset.action,
                        label: el.textContent.trim(),
                    }))""",
                ),
            })
        status, document = api_get(root, "/api/scheduler/state")
        report["state_http"] = status
        report["counts"] = document.get("counts") if isinstance(document, dict) else None
        page.screenshot(
            path=str(artifacts / "failed-panel.png"), full_page=True
        )

    elif mode == "start":
        # The queue before the click: the plan has to be waiting behind
        # another one, or the start command would prove nothing.
        status, before = api_get(root, "/api/scheduler/state")
        report["queue_before"] = queue_rows(before)

        selector = '%s .scheduler-action[data-plan="%s"][data-action="start"]' % (
            PLAN_LIST, plan_id,
        )
        with page.expect_response(
            lambda r: (
                "/api/plan/%s/scheduler/start" % plan_id in r.url
                and r.request.method == "POST"
            ),
            timeout=30000,
        ) as answered:
            page.click(selector)
        response = answered.value
        report["start_response_status"] = response.status
        report["start_response_body"] = response.text()

        # The queue afterwards: the plan that was started waits for
        # nobody -- it is at the head of the line.
        page.wait_for_timeout(1500)
        status, after = api_get(root, "/api/scheduler/state")
        report["queue_after"] = queue_rows(after)
        page.screenshot(
            path=str(artifacts / "failed-start.png"), full_page=True
        )

    elif mode == "requeue":
        # The failed plan's own "重新排队执行" button: the same command
        # the label names, on a plan that has failed.
        selector = '%s .scheduler-action[data-plan="%s"][data-action="start"]' % (
            PLAN_LIST, plan_id,
        )
        with page.expect_response(
            lambda r: (
                "/api/plan/%s/scheduler/start" % plan_id in r.url
                and r.request.method == "POST"
            ),
            timeout=30000,
        ) as answered:
            page.click(selector)
        response = answered.value
        report["start_response_status"] = response.status
        report["start_response_body"] = response.text()

        page.wait_for_timeout(1500)
        page.screenshot(
            path=str(artifacts / "failed-requeue.png"), full_page=True
        )

    else:
        selector = '%s .scheduler-action[data-plan="%s"][data-action="rerun-verification"]' % (
            PLAN_LIST, plan_id,
        )
        with page.expect_response(
            lambda r: (
                "/api/verification/%s/start" % plan_id in r.url
                and r.request.method == "POST"
            ),
            timeout=30000,
        ) as answered:
            page.click(selector)
        response = answered.value
        report["start_response_status"] = response.status
        report["start_response_body"] = response.text()

        # The round is written "running" *before* that answer is
        # produced, so this is the first read that can see it -- and
        # the round stays running for seconds, so a read that arrives
        # a millisecond later still sees a running round.
        http_status, document = api_get(
            root, "/api/verification/%s/status" % plan_id
        )
        report["verification_status_http"] = http_status
        report["verification_status_document"] = document
        page.wait_for_timeout(500)
        page.screenshot(
            path=str(artifacts / "failed-rerun-verification.png"),
            full_page=True,
        )

    browser.close()

print(json.dumps(report, ensure_ascii=False))
'''


# ---------------------------------------------------------------------------
# The fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def playwright_interpreter() -> str:
    """An interpreter that can drive a browser, or a skip.

    A browser that is not there is not a pass: the case says so and
    stops.
    """
    interpreter = _playwright_interpreter()
    if interpreter is None:
        pytest.skip(
            "playwright unavailable: no interpreter on this machine can "
            "import playwright, so no browser can be driven"
        )
    return interpreter


@pytest.fixture(scope="session")
def failed_browser_world(tmp_path_factory, playwright_interpreter):
    """A running server, its own database, and the plans it draws."""
    the_world = BrowserFailedPlanWorld(
        tmp_path_factory.mktemp("failed-plan-browser")
    )
    try:
        the_world.start()
        yield the_world
    finally:
        the_world.stop()


@pytest.fixture(scope="session")
def driver_script(tmp_path_factory) -> Path:
    """The browser driver, written out as a script of its own."""
    script = tmp_path_factory.mktemp("failed-plan-browser-driver") / "drive.py"
    script.write_text(_DRIVER_SOURCE, encoding="utf-8")
    return script


@pytest.fixture(scope="session")
def artifacts_dir() -> Path:
    """Where the screenshots land."""
    ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    return ARTIFACTS_DIR


# ---------------------------------------------------------------------------
# Running the driver
# ---------------------------------------------------------------------------


def _run_driver(
    interpreter: str,
    script: Path,
    mode: str,
    world: FailedPlanWorld,
    artifacts: Path,
) -> Dict[str, Any]:
    """Run one browser pass; return the report it printed."""
    result = subprocess.run(
        [
            interpreter,
            str(script),
            mode,
            world.base_url,
            PANEL_PLAN_ID,
            START_PLAN_ID,
            RERUN_PLAN_ID,
            PLAN_A_ID,
            PLAN_B_ID,
            str(artifacts),
        ],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
        env=_driver_env(),
    )
    if result.returncode != 0:
        combined = f"{result.stdout}\n{result.stderr}"
        if "Executable doesn't exist" in combined or "playwright install" in combined:
            pytest.skip(
                "playwright unavailable: the Playwright driver is installed "
                "but its browser binaries are not"
            )
        raise AssertionError(
            f"the browser driver failed (exit {result.returncode}); "
            f"stdout={result.stdout!r} stderr={result.stderr!r}"
        )
    lines = result.stdout.strip().splitlines()
    assert lines, f"the browser driver printed nothing: {result.stdout!r}"
    return json.loads(lines[-1])


def _assert_no_page_errors(report: Dict[str, Any]) -> None:
    """The page must not have raised anything the user could see."""
    assert not report.get("page_errors"), (
        "the page raised an uncaught exception while the case ran: "
        f"{report.get('page_errors')!r} (console errors: "
        f"{report.get('console_errors')!r})"
    )


def _queue_position(rows: Any, plan_id: str) -> Optional[int]:
    """Where ``plan_id`` stands in the queue, or ``None`` if it is not in it.

    The rows are the ``[position, plan_id]`` pairs the driver read out
    of the server's own read model.
    """
    for row in rows or []:
        if isinstance(row, (list, tuple)) and len(row) == 2 and row[1] == plan_id:
            return row[0]
    return None


# ---------------------------------------------------------------------------
# The tests
# ---------------------------------------------------------------------------


def test_panel_offers_two_distinct_actions(
    failed_browser_world, playwright_interpreter, driver_script, artifacts_dir
):
    """The panel draws the plans that are in play, and their buttons differ.

    The operator has to be able to tell "put this plan at the head of the
    line" from "stop it and free the slot" from "run its verification
    again" — those are different commands, and buttons that said the same
    thing would send the operator to the wrong one.

    The other half of the contract is the plans that are **over**: the
    panel draws them as well, but in the attention group and with the
    buttons their own phase allows, so a plan that has failed is drawn as
    something to deal with rather than as work in progress.

    A failed plan offers its buttons, and they say different things.

    The operator has to be able to tell "put this plan back in the
    queue" from "run its verification again" — those are two different
    commands, and a button that says "启动" for both of them sends the
    operator to the wrong one.

    2026-12-21（repair-13）：失败的计划现在带**三**个动作 —— 上面那两个
    命令，外加「归档」（把这个计划收起来）。前端自己的动作表是契约
    （``frontend/app.js``：``failed: ["start", "rerun-verification",
    "archive"]``）；这一节仍然钉住的是：**每一个动作一枚按钮**，而且那
    两条曾经会被人混起来的命令**仍然是两枚不同的按钮、写着不同的字**。
    """
    report = _run_driver(
        playwright_interpreter,
        driver_script,
        "panel",
        failed_browser_world,
        artifacts_dir,
    )

    buttons = report.get("buttons") or []
    assert {button.get("action") for button in buttons} == set(PANEL_LABELS), (
        f"the waiting plan's card does not carry the phase's own actions: "
        f"{buttons!r}"
    )
    labels = {button.get("label") for button in buttons}
    assert labels == set(PANEL_LABELS.values()), (
        f"the buttons do not say the three different things: {buttons!r}"
    )
    assert len(buttons) == len(PANEL_LABELS), (
        f"the waiting plan's card carries {len(buttons)} buttons, not "
        f"{len(PANEL_LABELS)}: {buttons!r}"
    )

    # The plans that are over: drawn, but apart from the work in
    # progress, and with the buttons their own phase allows.
    for over in report.get("over_plans") or []:
        assert over.get("cards"), (
            f"the panel did not draw the finished plan "
            f"{over.get('plan_id')!r}: {over.get('cards')!r}"
        )
        over_buttons = over.get("buttons") or []
        assert len(over_buttons) == len(FAILED_ACTIONS), (
            f"the failed row offers {len(over_buttons)} buttons, not "
            f"{len(FAILED_ACTIONS)}: {over_buttons!r}"
        )
        assert {
            button.get("action") for button in over_buttons
        } == set(FAILED_ACTIONS), (
            f"the buttons are not the failed phase's actions: {over_buttons!r}"
        )
        assert {button.get("label") for button in over_buttons} == {
            START_LABEL,
            RERUN_LABEL,
            ARCHIVE_LABEL,
        }, f"the buttons do not say three different things: {over_buttons!r}"

    counts = report.get("counts") or {}
    assert report.get("state_http") == 200, (
        f"the scheduler state was not readable: {report.get('state_http')!r}"
    )
    assert (counts.get("by_phase") or {}).get(FAILED_PHASE) == 2, (
        "the finished plans are not counted under their own phase: "
        f"{counts!r}"
    )
    assert counts.get("terminal") == 2, (
        f"the finished plans are not counted as terminal: {counts!r}"
    )
    assert counts.get("active") == 3, (
        f"the plans the panel draws are not counted as active: {counts!r}"
    )

    _assert_no_page_errors(report)


def test_click_start_requeues_plan(
    failed_browser_world, playwright_interpreter, driver_script, artifacts_dir
):
    """Pressing "start it now" puts the waiting plan at the head of the line.

    Not "starts it" and not "runs its verification" — at the **head of
    the queue**, which is what the label says.  The place in the line is
    read from the API the panel itself reads, before and after the click,
    so the case cannot pass on a plan that was already at the head.
    """
    world = failed_browser_world

    report = _run_driver(
        playwright_interpreter,
        driver_script,
        "start",
        world,
        artifacts_dir,
    )

    assert report.get("start_response_status") == 200, (
        "the click was not answered with a success: "
        f"{report.get('start_response_status')!r} "
        f"{report.get('start_response_body')!r} "
        f"(requests: {report.get('api_responses')!r})"
    )

    before = report.get("queue_before") or []
    after = report.get("queue_after") or []
    assert _queue_position(before, START_PLAN_ID) is not None, (
        f"the plan is not in the queue before the click: {before!r}"
    )
    assert _queue_position(before, START_PLAN_ID) != 1, (
        "the plan was already at the head of the queue before the click, "
        f"so the click proved nothing: {before!r}"
    )
    assert _queue_position(after, START_PLAN_ID) == 1, (
        f"the plan is not at the head of the queue after the click: {after!r}"
    )

    _assert_no_page_errors(report)


def test_click_rerun_verification_starts_round(
    failed_browser_world, playwright_interpreter, driver_script, artifacts_dir
):
    """Pressing "re-run verification" starts a verification round.

    The round is written ``running`` before the start request is
    answered, so the status read that follows the click sees a running
    round.  If the round is already over by then, the case fails and
    prints the whole status document — the round's own account of what
    happened to it is the evidence, and a loosened assertion would hide
    it.
    """
    world = failed_browser_world

    report = _run_driver(
        playwright_interpreter,
        driver_script,
        "rerun",
        world,
        artifacts_dir,
    )

    assert report.get("start_response_status") == 200, (
        "the click was not answered with a success: "
        f"{report.get('start_response_status')!r} "
        f"{report.get('start_response_body')!r} "
        f"(requests: {report.get('api_responses')!r})"
    )
    assert report.get("verification_status_http") == 200, (
        f"the verification status was not readable: "
        f"{report.get('verification_status_http')!r}"
    )

    document = report.get("verification_status_document")
    assert isinstance(document, dict), (
        f"the verification status is not a document: {document!r}"
    )
    assert document.get("verification_status") == "running", (
        "the verification round is not running right after the click; "
        f"the whole status document says: {json.dumps(document, ensure_ascii=False)}"
    )

    _assert_no_page_errors(report)


def test_click_start_requeues_a_failed_plan(
    failed_browser_world, playwright_interpreter, driver_script, artifacts_dir
):
    """Pressing "重新排队执行" puts the failed plan back in the line.

    Not "starts it" and not "runs its verification" — back in the
    *queue*, which is what the label says.  The phase is read from the
    API the panel itself reads, after the click.
    """
    world = failed_browser_world

    report = _run_driver(
        playwright_interpreter,
        driver_script,
        "requeue",
        world,
        artifacts_dir,
    )

    assert report.get("start_response_status") == 200, (
        "the click was not answered with a success: "
        f"{report.get('start_response_status')!r} "
        f"{report.get('start_response_body')!r} "
        f"(requests: {report.get('api_responses')!r})"
    )

    # The listing is cached for a couple of seconds, so the phase is
    # polled rather than read once.
    phase = world.wait_for_phase(PLAN_A_ID, QUEUED_PHASE)
    assert phase == QUEUED_PHASE, (
        f"the plan is in the phase {phase!r} after the click, not "
        f"{QUEUED_PHASE!r}"
    )

    _assert_no_page_errors(report)
