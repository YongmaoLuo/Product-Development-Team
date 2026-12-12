"""端到端验收：真浏览器打开真页面，四条可见性回归一起验。

背景
----
本计划要证明的四件事都在**页面看得见的那一层**：

1. 侧边栏不漏 ``archived`` / ``import_failed`` 的计划；
2. 调度页只画 ``active`` 的计划（卡片是投影，``counts`` 是总体）；
3. 详情页画出四段（``status`` / ``phase`` / ``task_progress`` /
   ``in_progress``），而且这四段来自**详情接口**，不是页面自己重算的；
4. 调度页的**深链**（``#/scheduler``）在整页加载时自己把面板打开 ——
   不用点任何按钮，页面起来时该看见的就是调度页。

机制层各自证明过；机制层证明不了的是**用户看得见的那一环**，这次走的就是
这一环。

真在哪
------
* 后端是**子进程**（``backend.server``），状态是真的 SQLite 文件，计划是真的目录；
* 调度读模型是真的：调度器被打开（``PDT_SCHEDULER_FILE`` 里 ``enabled: true``），
  ``dry_run`` 让它不真起执行器；
* 页面由**同一个进程**发出去，所以「后端活着」与「页面能用」是同一件事；
* 浏览器是**真 Chromium**，走的是**真用户输入**（点按钮、点卡片）；
* 深链那条走的是**整页加载**：地址在页面自己的启动之前就带着，页面必须
  自己认出它 —— 在已经打开的页面里改 hash 不会重跑启动，那样写等于没验。

不许 skip
----------
种子写不进去、端口被占、浏览器跑起来发现页面是错的 —— 都是**失败**
（并把 server 的 stderr 尾巴打出来），不是 skip：一条 skip 的退出码是 0，
和「验证通过」没法区分。浏览器**装不上**是另一回事，走仓库统一的闸门
（``tests/e2e/plan_scheduler/_playwright_gate.py``）：CI 里失败，本地 skip，
并说清楚「本用例不是证据」。

产物
----
* 截图 ``<tmp>/ui-visibility-e2e.png``（按钮入口）与
  ``<tmp>/ui-visibility-deep-link.png``（深链入口）
* 浏览器报告（JSON；失败时随断言信息一起打出来）
"""

from __future__ import annotations

import importlib.util
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

pytestmark = [pytest.mark.e2e]

BACKEND_DIR = Path(__file__).resolve().parents[2]
PROJECT_ROOT = BACKEND_DIR.parent

if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from tests.e2e.plan_scheduler._playwright_gate import (  # noqa: E402
    browser_failure_or_skip,
    interpreter_or_skip,
)
from tests.fixtures.authority_harness import (  # noqa: E402
    insert_plan_routing_row,
)

#: The plan that is alive for the whole journey: it is the one the
#: sidebar may show and the one the scheduler may draw.
ACTIVE_PLAN = "p-active"

#: The plan that finished and was archived.  It carries a **passed**
#: verification row on purpose: a plan whose verification passed is a
#: plan the workflow would normally still list, so hiding it is the
#: visibility rule's job and not the phase's accident.
ARCHIVED_PLAN = "p-archived"

#: The plan that never made it out of the import.  Its execution row
#: exists but says nothing: the plan never ran.
IMPORT_FAILED_PLAN = "p-import-failed"

#: The four sections the detail endpoint owes the open card, in the order
#: the page has to draw them.
EXPECTED_SECTIONS = ["status", "phase", "task_progress", "in_progress"]

#: The scheduler panel's own address -- the one view an operator can come
#: back to by URL.  The page has to open this address and keep it.
SCHEDULER_HASH = "#/scheduler"

#: The env var the hermetic environment keeps the real home in.  The
#: browser driver has to run under it: Playwright finds its browsers
#: under ``$HOME``, and the hermetic environment points ``$HOME`` at a
#: throwaway directory.
REAL_HOME_ENV = "PDT_TEST_REAL_HOME"


# ---------------------------------------------------------------------------
# The state database
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    """The timestamp the state machine writes, in the format it reads."""
    return (
        datetime.now(tz=timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _open_state_db(db_path: Path):
    """The production state database, opened the way the server opens it."""
    from state_machine.db.connection import open as open_state_db

    return open_state_db(db_path)


def _migrate_state_db(db_path: Path) -> None:
    """Create the tables the production schema owns."""
    from state_machine.db.schema import migrate

    conn = _open_state_db(db_path)
    try:
        migrate(conn)
    finally:
        conn.close()


def _write_plan_dir(plans_dir: Path, plan_id: str) -> Path:
    """One plan's directory: the artefacts the listing reads.

    The listing reads a plan's steps out of its directory, so a plan
    without one is a plan the page cannot draw — and a plan the page
    cannot draw would make every assertion below vacuous.
    """
    plan_dir = plans_dir / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "prd.json").write_text(
        json.dumps(
            {
                "title": plan_id,
                "overview": "seeded",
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
                "requirement": "seeded",
                "tasks": [
                    {
                        "id": f"{plan_id}-1",
                        "title": "the one task",
                        "description": "seeded",
                        "test_command": "true",
                        "project_dir": str(plan_dir),
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return plan_dir


def seed_plan(
    plans_dir: Path,
    db_path: Path,
    plan_id: str,
    phase: str,
    status: Optional[str] = None,
) -> None:
    """One plan: the routing row that says where it is, and its directory.

    ``phase`` is the plan's **workflow phase** — the one column that says
    where the plan is.  ``status`` is the plan's **execution status**:
    when it is given, the plan gets an execution row that says so; when
    it is not, the plan has no execution row of its own yet.

    The routing row is written through the **authority harness** — the
    one door into ``plan_routing``.  A hand-written ``INSERT`` here
    would be a second door, and the shape of the row (which columns
    carry what, who fills ``updated_at``) would be decided twice.
    """
    _write_plan_dir(plans_dir, plan_id)
    conn = _open_state_db(db_path)
    try:
        insert_plan_routing_row(
            conn,
            plan_id,
            replace=True,
            current_phase=phase,
            version=0,
        )
    finally:
        conn.close()
    if status is not None:
        seed_execution(db_path, plan_id, exec_status=status)


def seed_execution(
    db_path: Path,
    plan_id: str,
    exec_status: Optional[str],
    exec_pid: Optional[int] = None,
    attempt_count: int = 1,
    project_dir: Optional[Path] = None,
) -> None:
    """One plan's execution row — the row that says a run happened."""
    stamp = _now_iso()
    conn = _open_state_db(db_path)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO plan_execution "
            "(plan_id, attempt_count, project_dir, exec_status, exec_pid, "
            " started_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            (
                plan_id,
                attempt_count,
                str(project_dir) if project_dir else "",
                exec_status,
                exec_pid,
                stamp,
                stamp,
            ),
        )
    finally:
        conn.close()


def seed_verification(
    db_path: Path,
    plan_id: str,
    verification_status: str,
    round: int,
    max_rounds: int,
) -> None:
    """One plan's verification row — the row that says the checks passed."""
    stamp = _now_iso()
    conn = _open_state_db(db_path)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO plan_verification "
            "(plan_id, verification_status, round, max_rounds, updated_at) "
            "VALUES (?,?,?,?,?)",
            (plan_id, verification_status, round, max_rounds, stamp),
        )
    finally:
        conn.close()


def seed_tasks(db_path: Path, plan_id: str) -> None:
    """The active plan's task rows — what the progress section counts.

    Three rows: one finished, one running, one still to do.  The
    progress section counts them, and the running one is what the
    in-progress section names.
    """
    stamp = _now_iso()
    conn = _open_state_db(db_path)
    try:
        for task_id, status in (
            ("t-1", "completed"),
            ("t-2", "in_progress"),
            ("t-3", "pending"),
        ):
            conn.execute(
                "INSERT OR REPLACE INTO plan_tasks "
                "(plan_id, task_id, status, title, updated_at) VALUES (?,?,?,?,?)",
                (plan_id, task_id, status, f"task {task_id}", stamp),
            )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# The server
# ---------------------------------------------------------------------------


def _free_port() -> int:
    """A port the kernel says is free right now."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _server_env(
    port: int,
    plans_dir: Path,
    db_path: Path,
    settings_path: Path,
) -> Dict[str, str]:
    """The environment the server runs under.

    Every path in it is this case's own: the state database, the plans
    tree and the scheduler settings all live under the case's temporary
    directory, so the server cannot see the developer's own plans and
    cannot write to the developer's own database.
    """
    env = dict(os.environ)
    env.update(
        {
            "PDT_STATE_DB_PATH": str(db_path),
            "PDT_PLANS_DIR": str(plans_dir),
            "PDT_HOST": "127.0.0.1",
            "PDT_PORT": str(port),
            "PDT_ALLOWED_HOSTS": "127.0.0.1",
            "PDT_DEBUG_ROUTES": "1",
            "PDT_PROVIDER_MODE": "inherit",
            "PDT_SCHEDULER_FILE": str(settings_path),
            "PYTHONPATH": f"{BACKEND_DIR}{os.pathsep}{env.get('PYTHONPATH', '')}",
        }
    )
    # The child must not inherit the parent's secret file descriptors.
    for key in list(env):
        if key.startswith("PDT_SECRET_FD_"):
            env.pop(key)
    # ``$HOME`` is pointed back at the home the run was launched with.
    # The hermetic environment points ``$HOME`` at a throwaway directory,
    # and an interpreter's **user** site-packages live under the real
    # home: a child that inherits the throwaway home cannot import the
    # packages the parent imported, and the server dies on its first
    # ``import fastapi`` — a failure that has nothing to do with what
    # this case is about.
    real_home = os.environ.get(REAL_HOME_ENV)
    if real_home:
        env["HOME"] = real_home
    return env


def _http_get(base: str, path: str, timeout: int = 20):
    """One GET against the case's own server, with the request guard."""
    headers = {"Host": "127.0.0.1"}
    if path.startswith("/api/"):
        headers["X-PDT-Request"] = "1"
    request = urllib.request.Request(f"{base}{path}", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8")


def _fail_with_server_log(message: str, log_path: Path) -> None:
    """Fail loudly, with the server's own words attached.

    A failure whose cause is in the server's log is a failure the reader
    can act on; a failure that says only "it did not work" is not.
    """
    tail = ""
    if log_path.exists():
        tail = log_path.read_text(encoding="utf-8", errors="replace")[-4000:]
    pytest.fail(f"{message}\n\n---- server stderr ----\n{tail}")


# ---------------------------------------------------------------------------
# The browser driver
# ---------------------------------------------------------------------------


def _playwright_interpreter() -> Optional[str]:
    """The interpreter that can drive a browser — reused from the sibling.

    The sibling knows how to find one: the interpreter running pytest,
    and the interpreter behind a ``playwright`` command on ``PATH``.  It
    is loaded **by path** rather than imported as a package member: the
    two files are siblings, and the helper is the one place on this
    machine that knows where a browser driver lives.
    """
    path = BACKEND_DIR / "tests" / "e2e" / "test_fastfail_no_ghost_state_ui.py"
    spec = importlib.util.spec_from_file_location("_pdt_fastfail_no_ghost_ui", path)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module._playwright_interpreter()


def _driver_env() -> Dict[str, str]:
    """The environment the browser driver runs under.

    ``$HOME`` is pointed back at the home the run was launched with, so
    that Playwright finds the browser binaries it installed there.
    """
    env = dict(os.environ)
    real_home = os.environ.get(REAL_HOME_ENV)
    if real_home:
        env["HOME"] = real_home
    return env


#: The browser lookup, in the source that both drivers share.
#:
#: It is a **source string** and not a function because each driver runs
#: in a child process under its own interpreter: the child cannot import
#: this module, so the body has to travel with the script.  One copy for
#: both scripts -- the two journeys look for the browser the same way, so
#: the two cannot drift apart.
_BROWSER_EXECUTABLE_SOURCE = r'''
def browser_executable():
    """A Chromium already installed under the Playwright cache.

    Playwright resolves the browser it launches from its own cache, and a
    driver whose expected revision is not the one installed cannot launch
    anything.  The binaries that *are* installed are found here instead --
    nothing is downloaded, and nothing is hard-coded: the cache lives
    under the home the run was launched with.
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
    return None'''


#: The journey, as a script for the browser's own interpreter.
#:
#: It is a script and not a function because the interpreter that can
#: import Playwright need not be the one running pytest: the browser is
#: driven by a child process, and the child prints what it saw.
_DRIVER = (
    r'''
"""Drive the served page and report what the operator sees.

argv: <base_url> <screenshot_path>
"""
import json
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

'''
    + _BROWSER_EXECUTABLE_SOURCE
    + r'''


base_url = sys.argv[1]
screenshot_path = sys.argv[2]

report = {"requests": [], "page_errors": [], "console_errors": []}

with sync_playwright() as driver:
    executable = browser_executable()
    launch_kwargs = {"executable_path": executable} if executable else {}
    browser = driver.chromium.launch(**launch_kwargs)
    page = browser.new_page(viewport={"width": 1440, "height": 1000})

    page.on("request", lambda request: report["requests"].append(request.url))
    page.on("pageerror", lambda exc: report["page_errors"].append(str(exc)))

    def _on_console(message):
        if message.type == "error":
            report["console_errors"].append(message.text)

    page.on("console", _on_console)

    # 1. the operator opens the page
    page.goto(base_url, wait_until="load")
    page.wait_for_selector("#app", timeout=30000)

    # 2. the sidebar paints its rows
    page.wait_for_selector("#sidebar-plans .sidebar-plan-item", timeout=30000)
    report["sidebar_rows"] = page.eval_on_selector_all(
        "#sidebar-plans .sidebar-plan-item", "nodes => nodes.length"
    )
    report["sidebar_plan_ids"] = page.eval_on_selector_all(
        "#sidebar-plans .sidebar-plan-item", "nodes => nodes.map(n => n.dataset.plan)"
    )
    # The empty state and the failure state look the same from the row
    # count alone: both draw no rows.  So the state itself is recorded.
    report["sidebar_empty"] = page.eval_on_selector_all(
        "#sidebar-plans .sidebar-empty", "nodes => nodes.length"
    )

    # 3. the operator opens the scheduler panel
    page.click("#btn-open-scheduler")
    page.wait_for_selector("#scheduler-view:not(.hidden)", timeout=30000)
    page.wait_for_selector(".scheduler-plan-card", timeout=30000)
    report["scheduler_cards"] = page.eval_on_selector_all(
        ".scheduler-plan-card", "nodes => nodes.length"
    )
    report["scheduler_card_ids"] = page.eval_on_selector_all(
        ".scheduler-plan-card", "nodes => nodes.map(n => n.dataset.planId)"
    )
    report["active_span"] = page.get_attribute(
        ".scheduler-plan-card[data-plan-id='p-active']", "data-span"
    )
    report["scheduler_error_visible"] = page.is_visible("#scheduler-error")

    # 4. the read model, read from inside the page: the same answer the
    #    page's own panel is drawn from.
    state = page.evaluate(
        """async () => {
            const res = await fetch('/api/scheduler/state', {
                headers: {'X-PDT-Request': '1'},
            });
            if (!res.ok) return {http_status: res.status, body: null};
            return {http_status: res.status, body: await res.json()};
        }"""
    )
    report["scheduler_state"] = state

    # 5. the operator opens the card
    page.click(".scheduler-plan-card[data-plan-id='p-active'] .scheduler-plan-header")
    page.wait_for_selector(".scheduler-plan-detail [data-section]", timeout=30000)
    report["detail_sections"] = page.eval_on_selector_all(
        ".scheduler-plan-detail [data-section]", "nodes => nodes.map(n => n.dataset.section)"
    )

    # 6. which endpoints the page actually asked for
    report["detail_requested"] = any(
        "/api/scheduler/plan/p-active/detail" in url for url in report["requests"]
    )
    report["status_requested"] = any(
        "/api/plan/p-active/status" in url for url in report["requests"]
    )

    # 7. the picture
    Path(screenshot_path).parent.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=screenshot_path, full_page=True)
    report["screenshot"] = screenshot_path

    browser.close()

print(json.dumps(report, ensure_ascii=False))
'''
)


#: The deep link: the panel's own address, opened cold.
#:
#: It is a **second script** because it is a second journey: the browser
#: is launched again and the page is opened **at** the address, so the
#: page's own start-up runs with the address already in it.  A hash
#: written into the address of a page that is already open would not
#: re-run that start-up, and the case would prove nothing.
_DEEP_LINK_DRIVER = (
    r'''
"""Open the scheduler panel by its own address and report what is on screen.

argv: <deep_link_url> <screenshot_path>
"""
import json
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

'''
    + _BROWSER_EXECUTABLE_SOURCE
    + r'''


deep_link_url = sys.argv[1]
screenshot_path = sys.argv[2]

report = {"requests": [], "page_errors": [], "console_errors": []}

with sync_playwright() as driver:
    executable = browser_executable()
    launch_kwargs = {"executable_path": executable} if executable else {}
    browser = driver.chromium.launch(**launch_kwargs)
    # A page of its own: the journey starts at the address, with no
    # page in front of it that was already on another view.
    page = browser.new_page(viewport={"width": 1440, "height": 1000})

    page.on("request", lambda request: report["requests"].append(request.url))
    page.on("pageerror", lambda exc: report["page_errors"].append(str(exc)))

    def _on_console(message):
        if message.type == "error":
            report["console_errors"].append(message.text)

    page.on("console", _on_console)

    # 1. the whole page is loaded at the deep link
    page.goto(deep_link_url, wait_until="load")
    page.wait_for_selector("#app", timeout=30000)

    # 2. the address the page came up on -- and the one it kept
    report["location_hash"] = page.evaluate("() => window.location.hash")
    report["location_href"] = page.evaluate("() => window.location.href")

    # 3. the view the page came up on
    report["scheduler_view_hidden"] = page.evaluate(
        "() => document.querySelector('#scheduler-view').classList.contains('hidden')"
    )
    report["scheduler_view_class"] = page.get_attribute("#scheduler-view", "class")

    # 4. the cards, once the first read has landed.  They are in the
    #    document whether or not the view is the one on screen, so the
    #    wait is on the card and not on its visibility -- a page that
    #    never opened the panel still has to be asked what it drew.
    page.wait_for_function(
        "() => document.querySelectorAll('.scheduler-plan-card').length > 0",
        timeout=30000,
    )
    report["scheduler_cards"] = page.eval_on_selector_all(
        ".scheduler-plan-card", "nodes => nodes.length"
    )
    report["scheduler_card_ids"] = page.eval_on_selector_all(
        ".scheduler-plan-card", "nodes => nodes.map(n => n.dataset.planId)"
    )
    report["scheduler_card_spans"] = page.eval_on_selector_all(
        ".scheduler-plan-card", "nodes => nodes.map(n => n.dataset.span)"
    )
    report["running_card_ids"] = page.eval_on_selector_all(
        ".scheduler-plan-card[data-span='running']",
        "nodes => nodes.map(n => n.dataset.planId)",
    )
    report["active_span"] = page.get_attribute(
        ".scheduler-plan-card[data-plan-id='p-active']", "data-span"
    )
    report["scheduler_error_visible"] = page.is_visible("#scheduler-error")

    # 5. the open card.  A page that never opened the panel cannot have
    #    its card clicked open, and that is the failure this case is
    #    about -- so the attempt is recorded rather than crashing the
    #    driver, and the case reads the record.
    report["detail_sections"] = []
    report["detail_error"] = None
    try:
        page.click(
            ".scheduler-plan-card[data-plan-id='p-active'] .scheduler-plan-header",
            timeout=10000,
        )
        page.wait_for_selector(".scheduler-plan-detail [data-section]", timeout=15000)
        report["detail_sections"] = page.eval_on_selector_all(
            ".scheduler-plan-detail [data-section]",
            "nodes => nodes.map(n => n.dataset.section)",
        )
    except Exception as exc:
        report["detail_error"] = str(exc)

    # 6. the picture
    Path(screenshot_path).parent.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=screenshot_path, full_page=True)
    report["screenshot"] = screenshot_path

    browser.close()

print(json.dumps(report, ensure_ascii=False))
'''
)


# ---------------------------------------------------------------------------
# The world
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def ui_visibility_world(tmp_path_factory: pytest.TempPathFactory) -> Dict[str, Any]:
    """A real server, a real database, a real plans tree and a real browser.

    The world is module-scoped on purpose: the cases read **one** world,
    and a world that was built once per case would be four chances to be
    flaky rather than one.
    """
    root = tmp_path_factory.mktemp("ui-visibility")
    plans_dir = root / "plans"
    db_path = root / "state.db"
    artifacts = root / "artifacts"
    plans_dir.mkdir(parents=True, exist_ok=True)
    artifacts.mkdir(parents=True, exist_ok=True)
    log_path = artifacts / "server.log"
    screenshot_path = artifacts / "ui-visibility-e2e.png"

    # --- the state the three cases are about -------------------------------
    _migrate_state_db(db_path)
    seed_plan(plans_dir, db_path, plan_id=ACTIVE_PLAN, phase="executing")
    seed_plan(plans_dir, db_path, plan_id=ARCHIVED_PLAN, phase="archived")
    seed_plan(plans_dir, db_path, plan_id=IMPORT_FAILED_PLAN, phase="import_failed")
    # The archived plan finished, and its checks passed.  The passed
    # verification is what makes it a hard case: a plan whose checks
    # passed is a plan the workflow would normally still list.
    seed_execution(
        db_path,
        ARCHIVED_PLAN,
        exec_status="stopped",
        attempt_count=1,
        project_dir=plans_dir / ARCHIVED_PLAN,
    )
    seed_verification(
        db_path, ARCHIVED_PLAN, verification_status="passed", round=3, max_rounds=3
    )
    # The import failed: the plan never ran, so its execution row says
    # nothing at all.
    seed_execution(
        db_path,
        IMPORT_FAILED_PLAN,
        exec_status=None,
        attempt_count=0,
        project_dir=plans_dir / IMPORT_FAILED_PLAN,
    )

    # --- the scheduler's own settings ---------------------------------------
    # The read model is empty unless the scheduler is **bound**, and the
    # scheduler is only bound when it is enabled.  ``dry_run`` keeps it
    # from starting anything: this case is about what the panel draws,
    # not about who runs the plan.
    settings_path = root / "scheduler.yaml"
    settings_path.write_text(
        "scheduler:\n"
        "  enabled: true\n"
        "  dry_run: true\n"
        "  capacity: 4\n"
        "  min_runtime_seconds: 0\n"
        "  tick_seconds: 1\n",
        encoding="utf-8",
    )

    interpreter = interpreter_or_skip(_playwright_interpreter())

    # --- the server ---------------------------------------------------------
    port = _free_port()
    env = _server_env(port, plans_dir, db_path, settings_path)
    log = log_path.open("wb")
    proc = subprocess.Popen(
        [sys.executable, "-m", "backend.server"],
        cwd=str(PROJECT_ROOT),
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.time() + 60
        while time.time() < deadline:
            if proc.poll() is not None:
                _fail_with_server_log(
                    f"the server exited before it answered (exit {proc.returncode})",
                    log_path,
                )
            try:
                status, _ = _http_get(base, "/health", timeout=5)
            except OSError:
                status = 0
            if status == 200:
                break
            time.sleep(0.3)
        else:
            _fail_with_server_log(
                f"the server never answered /health on {base}", log_path
            )

        # --- the active plan's run ------------------------------------------
        # The execution row is written **after** the server is up, and
        # that is not a detail: the server reconciles the execution rows
        # it finds at boot, and a row that claims to be running under a
        # pid it cannot place is parked as stopped.  Writing it after the
        # boot scan leaves the plan running on purpose.
        #
        # The pid it names is the server's own: the server never signals
        # its own pid, so nothing can decide that this run died.
        seed_execution(
            db_path,
            ACTIVE_PLAN,
            exec_status="running",
            exec_pid=proc.pid,
            attempt_count=1,
            project_dir=plans_dir / ACTIVE_PLAN,
        )
        seed_tasks(db_path, ACTIVE_PLAN)

        # The read model has to answer before the page is worth opening:
        # a card that is not there would make every assertion about the
        # card vacuously true.
        deadline = time.time() + 45
        while time.time() < deadline:
            status, body = _http_get(base, "/api/scheduler/state")
            plans: List[Dict[str, Any]] = []
            if status == 200:
                try:
                    plans = json.loads(body).get("plans") or []
                except ValueError:
                    plans = []
            if any(
                row.get("plan_id") == ACTIVE_PLAN and row.get("span") == "running"
                for row in plans
            ):
                break
            time.sleep(0.5)
        else:
            _fail_with_server_log(
                "the active plan never reached the scheduler as a running card",
                log_path,
            )

        # --- the browser ------------------------------------------------------
        script = artifacts / "drive_page.py"
        script.write_text(_DRIVER, encoding="utf-8")
        result = subprocess.run(
            [interpreter, str(script), f"{base}/", str(screenshot_path)],
            capture_output=True,
            text=True,
            timeout=240,
            check=False,
            env=_driver_env(),
        )
        combined = f"{result.stdout}\n{result.stderr}"
        browser_failure_or_skip(combined, result.returncode)
        if result.returncode != 0:
            _fail_with_server_log("the browser driver failed", log_path)

        try:
            report = json.loads(result.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError) as exc:
            _fail_with_server_log(
                f"the browser driver printed no report ({exc}); its output was:\n{combined}",
                log_path,
            )
            raise  # pragma: no cover - _fail_with_server_log always raises

        print(
            "sidebar rows = {rows}; scheduler cards = {cards}; "
            "detail sections = {sections}".format(
                rows=report.get("sidebar_rows"),
                cards=report.get("scheduler_cards"),
                sections=report.get("detail_sections"),
            )
        )
        print(f"screenshot: {screenshot_path}")

        yield {
            "report": report,
            "base_url": base,
            "screenshot": str(screenshot_path),
            "server_log": str(log_path),
        }
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:  # pragma: no cover - the server hung
            proc.kill()
            proc.wait(timeout=10)
        log.close()


@pytest.fixture(scope="module")
def ui_visibility_deep_link_world(
    ui_visibility_world: Dict[str, Any],
) -> Dict[str, Any]:
    """The panel opened by its own address, in a browser of its own.

    The world it stands on is the one the other three cases read: the
    same server, the same database, the same plans.  What is new is the
    way in -- the address, and no click at all.

    The browser is launched again on purpose.  The journey has to start
    at the address with the page's own start-up still ahead of it, and a
    hash written into the address of a page that is already open does
    not run that start-up again: the case would pass without the page
    ever having been asked to open the panel.
    """
    base = ui_visibility_world["base_url"]
    server_log = Path(ui_visibility_world["server_log"])
    artifacts = Path(ui_visibility_world["screenshot"]).parent
    screenshot_path = artifacts / "ui-visibility-deep-link.png"

    interpreter = interpreter_or_skip(_playwright_interpreter())
    script = artifacts / "drive_deep_link.py"
    script.write_text(_DEEP_LINK_DRIVER, encoding="utf-8")
    result = subprocess.run(
        [interpreter, str(script), f"{base}/#/scheduler", str(screenshot_path)],
        capture_output=True,
        text=True,
        timeout=240,
        check=False,
        env=_driver_env(),
    )
    combined = f"{result.stdout}\n{result.stderr}"
    browser_failure_or_skip(combined, result.returncode)
    if result.returncode != 0:
        _fail_with_server_log("the deep-link browser driver failed", server_log)

    try:
        report = json.loads(result.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError) as exc:
        _fail_with_server_log(
            f"the deep-link browser driver printed no report ({exc}); its "
            f"output was:\n{combined}",
            server_log,
        )
        raise  # pragma: no cover - _fail_with_server_log always raises

    print(
        "deep link: view hidden = {hidden}; cards = {cards}; "
        "detail sections = {sections}".format(
            hidden=report.get("scheduler_view_hidden"),
            cards=report.get("scheduler_cards"),
            sections=report.get("detail_sections"),
        )
    )
    print(f"screenshot: {screenshot_path}")

    yield {
        "report": report,
        "base_url": base,
        "screenshot": str(screenshot_path),
        "server_log": str(server_log),
    }


# ---------------------------------------------------------------------------
# The cases
# ---------------------------------------------------------------------------


def test_archived_and_import_failed_are_invisible_end_to_end(
    ui_visibility_world: Dict[str, Any],
) -> None:
    """The sidebar shows the one live plan and neither hidden plan.

    The two hidden plans are the hard ones: the archived plan's checks
    **passed**, and the import-failed plan carries an execution row.  A
    sidebar that shows either of them is showing a plan the operator
    cannot act on.
    """
    report = ui_visibility_world["report"]

    assert report["sidebar_empty"] == 0, (
        "the sidebar drew its empty (or failed) state instead of the plan "
        f"list: {report!r}"
    )
    assert report["sidebar_rows"] == 1, (
        f"the sidebar drew {report['sidebar_rows']} rows; it must draw the "
        f"one live plan and no other: {report['sidebar_plan_ids']!r}"
    )
    assert report["sidebar_plan_ids"] == [ACTIVE_PLAN], (
        "the sidebar drew plans it must not draw: "
        f"{report['sidebar_plan_ids']!r}"
    )
    assert ARCHIVED_PLAN not in report["sidebar_plan_ids"], (
        "the archived plan is in the sidebar"
    )
    assert IMPORT_FAILED_PLAN not in report["sidebar_plan_ids"], (
        "the import-failed plan is in the sidebar"
    )


def test_scheduler_draws_only_active_plans(
    ui_visibility_world: Dict[str, Any],
) -> None:
    """The panel draws one card, and the read model still counts three.

    The count is the point: the cards are a **projection** of the plans
    that are running, and the count is the **population**.  A panel
    that drew three cards would be drawing the population, and a read
    model that counted one would be counting the projection.
    """
    report = ui_visibility_world["report"]

    assert report["scheduler_error_visible"] is False, (
        "the panel drew its error state instead of the cards"
    )
    assert report["scheduler_cards"] == 1, (
        f"the panel drew {report['scheduler_cards']} cards; it must draw "
        f"the one running plan and no other: {report['scheduler_card_ids']!r}"
    )
    assert report["scheduler_card_ids"] == [ACTIVE_PLAN], (
        "the panel drew cards it must not draw: "
        f"{report['scheduler_card_ids']!r}"
    )
    assert IMPORT_FAILED_PLAN not in report["scheduler_card_ids"], (
        "the import-failed plan is on the scheduler panel"
    )
    assert ARCHIVED_PLAN not in report["scheduler_card_ids"], (
        "the archived plan is on the scheduler panel"
    )
    assert report["active_span"] == "running", (
        "the live plan's card does not say it is running: "
        f"span={report['active_span']!r}"
    )

    state = report["scheduler_state"]
    assert state["http_status"] == 200, (
        f"the read model did not answer: {state!r}"
    )
    body = state["body"] or {}
    plans = body.get("plans") or []
    assert len(plans) == 1, (
        f"the read model lists {len(plans)} plans; it must list the one "
        f"running plan and no other: {plans!r}"
    )
    assert plans[0].get("plan_id") == ACTIVE_PLAN, (
        f"the read model lists the wrong plan: {plans!r}"
    )
    assert plans[0].get("lifecycle") == "active", (
        f"the running plan is not classified as active: {plans[0]!r}"
    )
    counts = body.get("counts") or {}
    assert counts.get("total") == 3, (
        "the population is not three: the read model must count every "
        f"plan it knows about, the live one and the two hidden ones: "
        f"{counts!r}"
    )


def test_detail_renders_four_sections_from_detail_endpoint(
    ui_visibility_world: Dict[str, Any],
) -> None:
    """The open card draws four sections, and they came from the detail endpoint.

    The endpoint is the point: the four sections are the server's
    contract, and a page that re-derived them from the read model would
    be a second dialect of the same facts.  The negative half is the
    other end of the same contract: the page must **not** ask for the
    plan's own status snapshot, which is the old path that built the
    same sections a second way.
    """
    report = ui_visibility_world["report"]

    assert report["detail_sections"] == EXPECTED_SECTIONS, (
        "the open card drew the wrong sections: "
        f"{report['detail_sections']!r} instead of {EXPECTED_SECTIONS!r}"
    )
    assert report["detail_requested"] is True, (
        "the page never asked the detail endpoint; the sections it drew "
        "came from somewhere else: "
        f"{report['requests']!r}"
    )
    assert report["status_requested"] is False, (
        "the page asked for the plan's own status snapshot; the detail "
        "endpoint is the one contract for these sections: "
        f"{report['requests']!r}"
    )
    assert report["page_errors"] == [], (
        f"the page raised errors: {report['page_errors']!r}"
    )


def test_deep_link_restores_the_scheduler_panel(
    ui_visibility_deep_link_world: Dict[str, Any],
) -> None:
    """The address opens the panel, on a cold page, with nothing clicked.

    The panel is the one view with an address of its own, so a refresh
    on it has to come back to it -- and the way in has to be the
    **address**: the page is loaded at ``#/scheduler`` from the start,
    with no button pressed and no hash written into a page that is
    already open.

    The rest of the panel is the same panel the button opens, and it is
    checked here the same way: one card, the live plan, running, and
    the open card drawing the four sections.  A panel that opened but
    drew the wrong cards would be a different failure, and it is not
    this case's business -- but a panel that opened and drew nothing
    would pass a "did it open" check, so the cards are asked for too.
    """
    report = ui_visibility_deep_link_world["report"]

    assert report["scheduler_view_hidden"] is False, (
        "the page came up on the plan list instead of the scheduler "
        f"panel; the view's class was {report['scheduler_view_class']!r} "
        f"and the address was {report['location_href']!r}"
    )
    assert report["scheduler_cards"] == 1, (
        f"the panel drew {report['scheduler_cards']} cards; it must draw "
        f"the one running plan and no other: {report['scheduler_card_ids']!r}"
    )
    assert report["scheduler_card_ids"] == [ACTIVE_PLAN], (
        "the panel drew cards it must not draw: "
        f"{report['scheduler_card_ids']!r}"
    )
    assert report["running_card_ids"] == [ACTIVE_PLAN], (
        "the panel drew running cards it must not draw: "
        f"{report['running_card_ids']!r}"
    )
    assert IMPORT_FAILED_PLAN not in report["scheduler_card_ids"], (
        "the import-failed plan is on the scheduler panel"
    )
    assert ARCHIVED_PLAN not in report["scheduler_card_ids"], (
        "the archived plan is on the scheduler panel"
    )
    assert report["active_span"] == "running", (
        "the live plan's card does not say it is running: "
        f"span={report['active_span']!r}"
    )
    assert report["scheduler_error_visible"] is False, (
        "the panel drew its error state instead of the cards"
    )
    assert report["detail_sections"] == EXPECTED_SECTIONS, (
        "the open card drew the wrong sections: "
        f"{report['detail_sections']!r} instead of {EXPECTED_SECTIONS!r} "
        f"(the click itself failed with: {report['detail_error']!r})"
    )
    assert report["location_hash"] == SCHEDULER_HASH, (
        "the address the page came up on was not the address it kept: "
        f"hash={report['location_hash']!r}, href={report['location_href']!r}"
    )
    assert report["page_errors"] == [], (
        f"the page raised errors: {report['page_errors']!r}"
    )
