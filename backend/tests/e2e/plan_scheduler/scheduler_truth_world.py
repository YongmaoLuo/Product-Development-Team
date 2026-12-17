"""The world the scheduler page's end-to-end case reads.

What this module is
-------------------
One world: a **real** server process, a **real** SQLite file, **real**
plan directories and a **real** browser.  Nothing in here is a double,
and nothing in here replaces a part of the application:

* the server is a child process started through ``backend/server.py``'s
  own ``__main__`` entry -- the port backoff, the request guard's own
  self-check and the lifespan all run for real;
* the state is a SQLite file under the case's own directory, and the
  plans are directories under the case's own plans root;
* the executor is a child process -- the deterministic executor this
  suite installs through the production seam ``PDT_EXECUTOR_CMD``;
* the page is a real browser (Playwright and Chromium), driven the way
  an operator drives it: the button is pressed and the screen is read.

What is deliberately *not* here
-------------------------------
The main flow does **not** intercept a request (``page.route``) and does
**not** monkeypatch a backend module.  The scheduler's settings are
named through the production seam ``PDT_SCHEDULER_FILE`` -- the file
the server reads them from -- rather than by replacing a function in the
running application.  Every number and every word on the screen came
from the server this module started, over the same HTTP the operator
uses.

The plans
---------
Seven plans, and each of them is there for one reason:

* the six **residuals** -- plans that left files behind and carry no
  task, no execution and no verification.  The page must not draw them;
* the plan that is **alive** -- its executor is the test process itself,
  so the fleet is never empty and the two endpoints are never compared
  over an idle machine;
* the plan that is **verifying** -- a round that is running, with a
  fresh heartbeat;
* the plan that has **tasks and has never run** -- it waits in the
  line, and the page must draw it;
* the plan the **batch endpoint** starts -- it runs outside the
  scheduler's own line.

The two plans that need an order
--------------------------------
Two of the plans cannot be written before the server is up:

* the **alive** plan carries a *running* execution row.  A row like that
  is parked by the server's own recovery pass when the pid in it is not
  the server's own -- so it is written **after** the boot, when the
  recovery has already run;
* the plan the batch endpoint starts carries a **pause checkpoint** and
  the batch record that names it, because that is the pair the global
  start reads.

The teardown
------------
The server is killed by **process group** (``SIGKILL``), the executors
it started are killed by the groups they lead, the browser is closed by
the driver that opened it, and the case's own directory is removed.
What is left behind is the evidence: the server's log and the
screenshot, both under the artifacts directory.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

#: ``<repo>/backend`` -- this file lives at ``backend/tests/e2e/plan_scheduler/``.
BACKEND_DIR: Path = Path(__file__).resolve().parents[3]

#: ``<repo>`` -- the checkout the server is booted from.
REPO_ROOT: Path = BACKEND_DIR.parent

if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from tests.e2e.plan_scheduler._playwright_gate import (  # noqa: E402
    browser_failure_or_skip,
    interpreter_or_skip,
)
from tests.fixtures.scheduler_truth import (  # noqa: E402
    RESIDUAL_KINDS,
    make_plan,
    make_residual,
)

#: The executor this world installs through ``PDT_EXECUTOR_CMD``.
EXECUTOR_PATH: Path = Path(__file__).resolve().parent / "deterministic_executor.py"

#: The interpreter the server and the executor run on: the project's own
#: virtualenv when there is one, the interpreter running pytest
#: otherwise -- a checkout without a virtualenv must still boot a server
#: rather than fail before it starts.
_VENV_PYTHON: Path = BACKEND_DIR / ".venv" / "bin" / "python3"
VENV_PYTHON: Path = _VENV_PYTHON if _VENV_PYTHON.exists() else Path(sys.executable)

#: The header every ``/api/*`` request must carry.
REQUEST_HEADER: str = "X-PDT-Request"
REQUEST_HEADER_VALUE: str = "1"

#: The port the server is asked for.  The server falls back to the next
#: free port when this one is taken, and says which port it ended up
#: on -- the world reads that line rather than assuming.
PREFERRED_PORT: int = 8766

#: The plan that is alive for the whole case.
LIVE_PLAN_ID: str = "pdt-td-exec-live"

#: The plan whose verification round is running.
VERIFY_PLAN_ID: str = "pdt-td-verify-direct"

#: The plan that has tasks and has never run.
TASKS_ONLY_PLAN_ID: str = "pdt-td-tasks-only"

#: The plan the batch endpoint starts.
START_ALL_PLAN_ID: str = "pdt-td-exec-startall"

#: The six leftovers, one per shape the operator's own tree carries.
RESIDUAL_PLAN_IDS: Tuple[str, ...] = tuple(
    f"pdt-td-res-{kind}" for kind in RESIDUAL_KINDS
)

#: How long the scheduler waits between two ticks.  Short, so the case
#: does not spend its life waiting for the scheduler to notice
#: something.
TICK_SECONDS: float = 1.0

#: How long a young run is protected from being interrupted.  An hour:
#: every run in this case is young, so nothing is ever converged.
MIN_RUNTIME_SECONDS: int = 3600

#: How many plans may run at the same time.  **Zero**: the scheduler is
#: on, so the read model is real, but it never admits a plan of its
#: own -- which is what makes "the plan the batch endpoint started" a
#: plan the scheduler never claimed.
CAPACITY: int = 0

#: The line the server prints when it knows which port it listens on.
PORT_LINE = re.compile(r"\[backend server\] Starting uvicorn on ([0-9.]+):(\d+)")


# ---------------------------------------------------------------------------
# The browser driver -- the page, as an operator uses it
# ---------------------------------------------------------------------------

_DRIVER_SOURCE = r'''
"""Drive the scheduler page and report what it drew.

Arguments:
  1. the base url of the running server
  2. the file the screenshot is written into
  3. the plan id that has to be on the page

The page is used the way an operator uses it: the button is pressed and
the screen is read.  Nothing is intercepted -- there is no route and no
stubbed response -- so every number and every word on the screen came
from the server this run started.
"""
import json
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright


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


base_url = sys.argv[1]
screenshot = sys.argv[2]
live_plan_id = sys.argv[3]

#: The phase text of every card, the plan id of every card, and what
#: the page says about the creation steps.
#:
#: The panel draws **one** list: every plan it knows about is one card
#: in ``#scheduler-plan-list``, and the card says which group it is in
#: through its own ``data-span`` attribute.  The groups are the three
#: the server sends — ``running``, ``queued`` and ``attention`` — so
#: the group a card is in is read from the card itself, and the plan it
#: is about from its own ``data-plan-id``.
#:
#: The cards that need the operator — the ones that did not finish
#: successfully — are read as their own rows: a plan id and the phase
#: it is in.  Everything else is a card.
READ_PAGE = """
() => {
    const isVisible = (el) => {
        if (!el) return false;
        const style = window.getComputedStyle(el);
        if (style.display === "none" || style.visibility === "hidden") return false;
        return el.getClientRects().length > 0;
    };
    const readCard = (card) => {
        const header = card.querySelector(".scheduler-plan-header");
        const strong = header ? header.querySelector("strong") : null;
        const phase = header ? header.querySelector("span:not([data-fact])") : null;
        return {
            plan_id: card.getAttribute("data-plan-id") || "",
            plan_text: strong ? (strong.textContent || "").trim() : "",
            phase_text: phase ? (phase.textContent || "").trim() : "",
            span: card.getAttribute("data-span") || "",
        };
    };
    const cards = [];
    const attentionRows = [];
    document.querySelectorAll("#scheduler-plan-list .scheduler-plan-card")
        .forEach((card) => {
            const read = readCard(card);
            if (read.span === "attention") {
                attentionRows.push({
                    plan_id: read.plan_id,
                    phase_text: read.phase_text,
                });
                return;
            }
            read.bucket = read.span;
            cards.push(read);
        });
    const nav = document.querySelector("#steps-nav");
    const steps = nav ? Array.from(nav.querySelectorAll(".step")) : [];
    const view = document.querySelector("#scheduler-view");
    return {
        cards: cards,
        attention_rows: attentionRows,
        scheduler_view_visible: isVisible(view),
        steps_nav_visible: isVisible(nav),
        steps_nav_text: nav ? (nav.textContent || "") : "",
        steps_nav_step_count: steps.length,
        steps_visible_count: steps.filter(isVisible).length,
    };
}
"""

#: The live plan has to be on the page: the read model was read and
#: painted, not merely requested.  It has to be drawn as a **running**
#: card, so the group it is in is part of what is waited for.
WAIT_FOR_LIVE_CARD = """
(planId) => Boolean(document.querySelector(
    '#scheduler-plan-list .scheduler-plan-card[data-plan-id="' + planId + '"]'
    + '[data-span="running"]'
))
"""

page_errors = []
unhandled = []

executable = browser_executable()
launch_kwargs = {"executable_path": executable} if executable else {}

with sync_playwright() as driver:
    browser = driver.chromium.launch(**launch_kwargs)
    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    page.on("pageerror", lambda exc: page_errors.append(str(exc)))
    page.add_init_script("""
        window.__pdtUnhandled = [];
        window.addEventListener('unhandledrejection', function (event) {
            const reason = event.reason;
            const text = (reason && (reason.stack || reason.message)) || String(reason);
            window.__pdtUnhandled.push(text);
        });
    """)
    page.goto(base_url + "/", wait_until="load")
    page.click("#btn-open-scheduler")
    page.wait_for_function(WAIT_FOR_LIVE_CARD, arg=live_plan_id, timeout=30000)
    # The attention rows are a second read; give it a moment to land.
    page.wait_for_timeout(1500)
    payload = page.evaluate(READ_PAGE)
    unhandled = page.evaluate("() => window.__pdtUnhandled || []")
    Path(screenshot).parent.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=screenshot, full_page=True)
    browser.close()

payload["page_errors"] = page_errors
payload["unhandled_rejections"] = unhandled
payload["screenshot"] = screenshot
print(json.dumps(payload, ensure_ascii=False))
'''


# ---------------------------------------------------------------------------
# The world
# ---------------------------------------------------------------------------


class _SchedulerTruthWorld:
    """One world: a server, a database, a tree of plans, a browser.

    The world owns the server process and the executor processes it
    starts, and it takes both down when it is stopped.  Everything else
    it holds is a file.
    """

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.plans_dir = self.root / "plans"
        self.db_path = self.root / "state.db"
        self.project_dir = self.root / "project"
        self.settings_path = self.root / "scheduler.yaml"

        #: The port the server was asked for, and the port it ended up
        #: on.  They differ when the port was taken.
        self.requested_port: int = PREFERRED_PORT
        self.port: int = PREFERRED_PORT
        self.base_url: str = f"http://127.0.0.1:{self.port}"

        #: The server process, while it is alive.
        self.proc: Optional[subprocess.Popen] = None

        #: The answer the batch endpoint gave.
        self.start_all_response: Optional[Dict[str, Any]] = None

        #: The answer the verification endpoint gave for the plan that
        #: is already verifying.
        self.verification_start_status: Optional[int] = None
        self.verification_start_payload: Any = None

        #: The evidence: the server's log and the screenshot.  It lives
        #: outside the world's own directory, because that directory is
        #: removed when the world is stopped.
        self.artifacts_dir: Path = (
            Path(tempfile.gettempdir())
            / "pdt-scheduler-truth-artifacts"
            / f"{self.root.name}-{os.getpid()}"
        )

        self._log_handle: Optional[Any] = None
        self._page_payload: Optional[Dict[str, Any]] = None

        for directory in (self.plans_dir, self.project_dir, self.artifacts_dir):
            directory.mkdir(parents=True, exist_ok=True)

    # -- the data -----------------------------------------------------------

    def seed_all(self) -> None:
        """Write every plan the case reads.

        The six leftovers first: each one is a plan in a creation phase
        with no facts at all, plus the files one shape leaves behind.

        Then the plan that has tasks and has never run, the plan whose
        verification round is running, and the plan the batch endpoint
        starts -- the last one with the pair the global start reads: a
        pause checkpoint and the batch record that names it.
        """
        for kind, plan_id in zip(RESIDUAL_KINDS, RESIDUAL_PLAN_IDS):
            make_plan(
                self.db_path,
                self.plans_dir,
                plan_id,
                phase="interview",
            )
            make_residual(self.plans_dir, plan_id, kind)

        make_plan(
            self.db_path,
            self.plans_dir,
            TASKS_ONLY_PLAN_ID,
            phase="queued",
            tasks=("completed", "voided"),
        )

        make_plan(
            self.db_path,
            self.plans_dir,
            VERIFY_PLAN_ID,
            phase="verification_running",
            verification=True,
        )

        self._seed_start_all_plan()

    def _seed_start_all_plan(self) -> None:
        """Write the plan the batch endpoint is going to start.

        The plan is **stopped**: that is the phase a stop leaves behind,
        and it is one of the phases a start may be issued from.  Its
        task file says two pending tasks -- pending, so the executor's
        exit is read as "the work is not finished" and the plan ends
        where a plan whose work did not finish ends.

        Two more files make the global start find it: the pause
        checkpoint the start reads the working directory from, and the
        batch record that names the plan.  The batch record lives next
        to the state database -- the one directory the backend owns.
        """
        make_plan(
            self.db_path,
            self.plans_dir,
            START_ALL_PLAN_ID,
            phase="stopped",
        )
        plan_dir = self.plans_dir / START_ALL_PLAN_ID
        (plan_dir / "tasks.json").write_text(
            json.dumps(
                {
                    "requirement": "A plan the batch endpoint starts.",
                    "tasks": [
                        {
                            "id": "task-1",
                            "title": "the first task",
                            "description": "The executor writes this row.",
                            "status": "pending",
                        },
                        {
                            "id": "task-2",
                            "title": "the second task",
                            "description": "And this one too.",
                            "status": "pending",
                        },
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        from pause_state import write_pause_checkpoint

        write_pause_checkpoint(
            plan_dir,
            kind="execution",
            project_dir=str(self.project_dir),
            reason="stopped by the scheduler truth case",
        )

        batch_path = self.db_path.parent / "stop_all_batch.json"
        batch_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "written_at": "2026-01-01T00:00:00+00:00",
                    "plan_ids": [START_ALL_PLAN_ID],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    # -- the server ---------------------------------------------------------

    def _write_settings(self) -> None:
        """Write the settings file the scheduler is told to read.

        The scheduler reads the ``scheduler:`` section of a file the
        server names -- ``PDT_SCHEDULER_FILE`` is that seam.  The
        numbers are the ones this case is about: the scheduler is on
        (so the read model is real), it is not a dry run, it may run
        **no** plan at a time (so it never claims a plan of its own),
        a young run is protected for an hour, and the tick is short.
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

    def _server_env(self) -> Dict[str, str]:
        """The environment the server is booted with."""
        env = dict(os.environ)
        env.update(
            {
                "PDT_PORT": str(self.requested_port),
                "PDT_STATE_DB_PATH": str(self.db_path),
                "PDT_PLANS_DIR": str(self.plans_dir),
                # The one substitution this case is allowed to make:
                # the executor, through the production seam.
                "PDT_EXECUTOR_CMD": "{0} -u {1}".format(
                    shlex.quote(str(VENV_PYTHON)), shlex.quote(str(EXECUTOR_PATH))
                ),
                # The scheduler's settings are named through the seam
                # the server reads them from -- not by replacing a
                # function in the running application.
                "PDT_SCHEDULER_FILE": str(self.settings_path),
                # The provider chain is CC Switch's to serve, and CC
                # Switch is another application: nothing in this
                # repository starts it.  Without this the server's
                # lifespan asks 127.0.0.1:4000 for a chain nobody
                # serves, the request is refused, and the child exits
                # before it ever listens.  The plans here are run by
                # the deterministic executor, so no provider is ever
                # asked for anything and "inherit" is the honest
                # setting.
                "PDT_PROVIDER_MODE": "inherit",
                # A capacity file that does not exist means "no rules
                # configured", so the operator's own capacity file is
                # never read.
                "PDT_PROVIDER_CAPACITY_FILE": str(
                    self.root / "absent-provider-capacity.yaml"
                ),
                # The reaper sweeps for processes that outlived their
                # run; in a case whose whole point is a process that
                # outlives nothing, it has nothing to do.
                "PDT_ORPHAN_REAPER": "0",
                "PYTHONUNBUFFERED": "1",
                "PYTHONPATH": os.pathsep.join(
                    [str(REPO_ROOT), str(BACKEND_DIR)]
                    + [part for part in [env.get("PYTHONPATH", "")] if part]
                ),
            }
        )
        # A stale secret descriptor must never be closed by a process
        # that never owned it.
        for key in [k for k in env if k.startswith("PDT_SECRET_FD_")]:
            env.pop(key, None)
        return env

    def start(self) -> None:
        """Boot the server, and seed the plan that needs a booted server.

        The server is started through ``server.py``'s own ``__main__``:
        it picks a port, it prints which port it picked, and it runs its
        own request-guard self-check before it serves anything.

        The alive plan is written **after** the boot.  Its execution row
        says "running", and the server's recovery pass parks a row like
        that when the pid in it is not the server's own -- so a row
        written before the boot would be parked, and a plan that is not
        alive proves nothing.
        """
        self._write_settings()
        log_handle = (self.artifacts_dir / "server.log").open("wb")
        self._log_handle = log_handle
        self.proc = subprocess.Popen(
            [str(VENV_PYTHON), str(BACKEND_DIR / "server.py")],
            cwd=str(BACKEND_DIR),
            env=self._server_env(),
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        self.port = self._read_bound_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._wait_for_server()
        self._seed_live_plan()

    def _seed_live_plan(self) -> None:
        """Write the plan that is alive for the whole case.

        Its executor is the test process itself: the pid in the row is
        this process's, and this process is alive for as long as the
        row claims it is.  So the fleet is never empty, the two
        endpoints are never compared over an idle machine, and no
        process has to be started for the plan to be working.
        """
        make_plan(
            self.db_path,
            self.plans_dir,
            LIVE_PLAN_ID,
            phase="executing",
            execution=True,
        )

    def _read_bound_port(self, timeout: float = 60.0) -> int:
        """Read the port the server says it listens on.

        The server falls back to the next free port when the one it was
        asked for is taken, so the port in the environment is the port
        it was *asked* for and not necessarily the port it *has*.  The
        line it prints is the answer.
        """
        deadline = time.monotonic() + timeout
        log_path = self.artifacts_dir / "server.log"
        while time.monotonic() < deadline:
            text = ""
            try:
                text = log_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                text = ""
            matched = PORT_LINE.search(text)
            if matched:
                return int(matched.group(2))
            if self.proc is not None and self.proc.poll() is not None:
                raise AssertionError(
                    "the server exited before it announced its port; "
                    f"the log says:\n{text}"
                )
            time.sleep(0.1)
        raise AssertionError(
            f"the server did not announce its port within {timeout}s"
        )

    def _wait_for_server(self, timeout: float = 60.0) -> None:
        """Block until the server answers on ``/health``."""
        deadline = time.monotonic() + timeout
        last = ""
        while time.monotonic() < deadline:
            try:
                status, _ = self.get("/health", timeout=2.0)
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

    # -- the plans the case starts -----------------------------------------

    def launch_plans(self) -> None:
        """Start the plans the case reads, through the real endpoints.

        The **batch** first: ``POST /api/system/start_all`` resumes the
        plan the batch record names.  The plan runs outside the
        scheduler's own line -- the scheduler never admitted it -- and
        the case waits until its run is over and its slot is gone.

        The **verification** second: ``POST /api/verification/<id>/start``
        is asked for the plan whose round is already running.  The
        server refuses it -- the round is already running, and a plan
        that is genuinely running must not be re-entered -- and that
        refusal is the proof that the endpoint is live.
        """
        status, payload = self.post("/api/system/start_all")
        assert status == 200, (
            f"the batch start answered {status}: {payload!r}"
        )
        self.start_all_response = payload
        self._wait_until_the_run_is_over(START_ALL_PLAN_ID)

        status, payload = self.post(f"/api/verification/{VERIFY_PLAN_ID}/start")
        self.verification_start_status = status
        self.verification_start_payload = payload

    def _wait_until_the_run_is_over(self, plan_id: str, timeout: float = 90.0) -> None:
        """Wait until the plan's own run is over and it holds no slot.

        Three moments, in order: the executor wrote its rows (the
        executor really ran), the execution row stopped saying
        "running" (the run is over), and the read model agrees -- the
        plan is in neither the running list nor the scheduler's slots.

        The last one is a tick away, not a moment away: the scheduler
        reconciles its slots on its own clock, so the slot of a plan
        that stopped working is given back on the next tick.
        """
        deadline = time.monotonic() + timeout
        rows_seen = False
        run_over = False
        last = ""
        while time.monotonic() < deadline:
            if not rows_seen and self.task_rows(plan_id):
                rows_seen = True
            if rows_seen and self._exec_status(plan_id) not in ("running", ""):
                run_over = True
            if run_over:
                state = self.scheduler_state()
                running = {
                    str(row.get("plan_id")) for row in state.get("running", [])
                }
                if plan_id not in running and plan_id not in self.slot_plan_ids():
                    return
                last = (
                    f"running={sorted(running)} "
                    f"slots={sorted(self.slot_plan_ids())}"
                )
            time.sleep(0.5)
        raise AssertionError(
            f"the run of {plan_id} did not finish within {timeout}s; {last}"
        )

    # -- reading ------------------------------------------------------------

    def get(
        self,
        path: str,
        method: str = "GET",
        body: Optional[bytes] = None,
        timeout: float = 30.0,
    ) -> Tuple[int, Any]:
        """One HTTP request against the running server.

        Every request carries the guard's header -- the same header the
        frontend's own API client carries, and the one the server
        refuses to answer without.
        """
        request = urllib.request.Request(
            f"{self.base_url}{path}",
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

    def post(self, path: str) -> Tuple[int, Any]:
        """One POST against the running server, with no body."""
        return self.get(path, method="POST", body=b"")

    def scheduler_state(self) -> Dict[str, Any]:
        """The scheduler's own read model."""
        status, payload = self.get("/api/scheduler/state")
        assert status == 200, (
            f"the scheduler state endpoint answered {status}: {payload!r}"
        )
        return payload

    def active(self) -> Dict[str, Any]:
        """The workflow's own answer to "how many plans are working"."""
        status, payload = self.get("/api/system/active")
        assert status == 200, (
            f"the active endpoint answered {status}: {payload!r}"
        )
        return payload

    def task_rows(self, plan_id: str) -> List[Dict[str, Any]]:
        """The task rows the database holds for one plan."""
        connection = sqlite3.connect(str(self.db_path))
        try:
            try:
                cursor = connection.execute(
                    "SELECT task_id, status, title FROM plan_tasks "
                    "WHERE plan_id = ? ORDER BY task_id",
                    (plan_id,),
                )
                rows = cursor.fetchall()
            except sqlite3.OperationalError:
                rows = []
        finally:
            connection.close()
        return [
            {"task_id": row[0], "status": row[1], "title": row[2]} for row in rows
        ]

    def _exec_status(self, plan_id: str) -> str:
        """The execution row's own status, or the empty string."""
        connection = sqlite3.connect(str(self.db_path))
        try:
            try:
                cursor = connection.execute(
                    "SELECT exec_status FROM plan_execution WHERE plan_id = ?",
                    (plan_id,),
                )
                row = cursor.fetchone()
            except sqlite3.OperationalError:
                row = None
        finally:
            connection.close()
        return str(row[0]) if row else ""

    def slot_plan_ids(self) -> Set[str]:
        """The plans the scheduler holds a slot for."""
        connection = sqlite3.connect(str(self.db_path))
        try:
            try:
                cursor = connection.execute("SELECT plan_id FROM scheduler_slot")
                return {str(row[0]) for row in cursor.fetchall()}
            except sqlite3.OperationalError:
                return set()
        finally:
            connection.close()

    # -- the page -----------------------------------------------------------

    def open_scheduler_page(self) -> Dict[str, Any]:
        """Open the scheduler page in a real browser and read it.

        The reading is made **once**: the page is the same page for
        every case in the module, and a browser is expensive.  What is
        read is a document -- the cards, the attention rows, and what the
        page says about the creation steps -- and the cases assert on
        it.
        """
        if self._page_payload is not None:
            return self._page_payload

        interpreter = interpreter_or_skip(self._playwright_interpreter())
        driver_script = self.artifacts_dir / "drive_scheduler_page.py"
        driver_script.write_text(_DRIVER_SOURCE, encoding="utf-8")
        screenshot = self.artifacts_dir / "scheduler-page.png"

        result = subprocess.run(
            [
                interpreter,
                str(driver_script),
                self.base_url,
                str(screenshot),
                LIVE_PLAN_ID,
            ],
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
            env=self._driver_env(),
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
        self._page_payload = payload
        return payload

    def _driver_env(self) -> Dict[str, str]:
        """The environment the browser driver runs under.

        ``$HOME`` is pointed back at the home the run was launched with
        (the hermetic environment redirects it), so that Playwright
        finds the browser binaries it installed there.
        """
        env = dict(os.environ)
        real_home = os.environ.get("PDT_TEST_REAL_HOME")
        if real_home:
            env["HOME"] = real_home
        return env

    def _playwright_interpreter(self) -> Optional[str]:
        """An interpreter that can import ``playwright``, or ``None``.

        Two candidates, in order: the interpreter running pytest, and
        the interpreter behind a ``playwright`` command on ``PATH`` --
        the command is a Python entry point, so its shebang names an
        interpreter that has the package installed.  Nothing is
        hard-coded: both are read out of the environment.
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

    # -- the teardown -------------------------------------------------------

    def stop(self) -> None:
        """Kill everything this world started, and remove what it made.

        The server is killed by **process group**: it was given a
        session of its own, so the group is the server's and the signal
        reaches it and everything it started that stayed in the group.
        An executor that outlived the server is killed by its own pid.

        The log handle is closed, and the world's own directory is
        removed.  The artifacts are **kept**: they are the evidence.
        """
        if self.proc is not None:
            try:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
            self.proc = None

        for pid in self._executor_pids():
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass

        if self._log_handle is not None:
            try:
                self._log_handle.close()
            except Exception:  # noqa: BLE001 -- closing a log must not fail a test
                pass
            self._log_handle = None

        shutil.rmtree(self.root, ignore_errors=True)

    def _executor_pids(self) -> List[int]:
        """The pids the database records for the executors it started.

        Two pids are never returned: this process and its parent.  The
        alive plan is executed by *this* process -- that is what keeps
        the fleet from being empty -- so its row names this process's
        own pid, and a teardown that killed every pid in the table
        would kill the case that is tearing down.
        """
        if not self.db_path.exists():
            return []
        connection = sqlite3.connect(str(self.db_path))
        try:
            try:
                cursor = connection.execute(
                    "SELECT exec_pid FROM plan_execution WHERE exec_pid IS NOT NULL"
                )
                rows = cursor.fetchall()
            except sqlite3.OperationalError:
                rows = []
        finally:
            connection.close()
        mine = {os.getpid(), os.getppid()}
        return [int(row[0]) for row in rows if row[0] and int(row[0]) not in mine]
