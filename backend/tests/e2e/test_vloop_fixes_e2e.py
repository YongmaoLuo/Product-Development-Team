"""End-to-end acceptance of the seven vLoop framework fixes.

What this file is
-----------------
The last mile of the seven fixes: a suite that starts a **real** backend
process, lets it write to a **real** SQLite database, **restarts** it
with a real ``SIGTERM`` and reads the answers back over HTTP and over a
real browser.

Nothing here is a double.  The server is a separate process; the state
is a file on disk; the executor is a real child process installed
through the product's own ``PDT_EXECUTOR_CMD`` seam; the model is the
product's own ``PDT_LLM_MODE=scripted`` seam, which replaces the
*provider* and nothing else; the quota reading comes from the product's
own ``PDT_QUOTA_FIXTURE`` seam; the browser is Playwright driving the
shipped frontend.  The only thing that is ever replaced is the thing
the seams are for.

The five stories
----------------

``E2E-1`` an unreadable quota reading is not an elapsed wait window,
        and a parked plan's round is restored rather than advanced;
``E2E-2`` a ``SIGTERM`` writes the shutdown checkpoint, the restart
        reconciles the plan back into ``queued`` and the next round is
        the round after the last one;
``E2E-3`` the previous round's conclusions are carried into the current
        round (``reused_from_round``), and a verification point that
        declares no scope is refused **with a readable reason**;
``E2E-4`` eighty-two verification points come back as eighty-two
        verdicts, the four that failed are all there, and the judgment
        merge is complete;
``E2E-5`` the post-repair re-entry does not walk the round counter back
        to one, and the round budget really does run out.

Reused helpers
--------------
``_free_port`` / ``_http_json`` / ``_boot`` / ``_wait_ready`` /
``_teardown`` are loaded **by name** from
``test_execution_status_restart_e2e.py`` (the file that owns them), so
there is one implementation of "how a real backend is booted here"
instead of two that drift apart.  The port is one the kernel picks, and
it is never the operator's ``8000``.

The operator's own ``state.db`` is never touched: every run points
``PDT_STATE_DB_PATH`` at a file under ``tmp_path``, and the fixture
below proves the live file did not move while the run happened.
"""

from __future__ import annotations

import hashlib
import http.server
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

pytestmark = [pytest.mark.e2e]


BACKEND_DIR = Path(__file__).resolve().parents[2]
PROJECT_ROOT = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    # ``PlanState`` and the repositories live under ``backend/``; the E2E
    # tree has no ``__init__.py``, so the import is made against the
    # path rather than against pytest's rootdir juggling.
    sys.path.insert(0, str(BACKEND_DIR))
if str(PROJECT_ROOT) not in sys.path:
    # ``backend.framework.*`` is imported as a package from the project
    # root (``prompts`` reaches for it that way), so the root goes on the
    # path too — the same shape as the other E2E modules.
    sys.path.insert(0, str(PROJECT_ROOT))


# ---------------------------------------------------------------------------
# The mandated helpers, reused by name
# ---------------------------------------------------------------------------


def _load_restart_helpers():
    """Load the sibling E2E file that owns the boot helpers.

    Loading it **by file path** keeps one implementation of "how a real
    backend is booted here".  The module is registered in ``sys.modules``
    before it is executed, because the dataclasses it defines need to be
    findable under their own module name.
    """
    path = Path(__file__).with_name("test_execution_status_restart_e2e.py")
    spec = importlib.util.spec_from_file_location(
        "pdt_vloop_restart_helpers", path
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load the reused helpers from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_R = _load_restart_helpers()

#: The five helpers this suite calls by name.
_free_port = _R._free_port
_http_json = _R._http_json
_boot = _R._boot
_wait_ready = _R._wait_ready
_teardown = _R._teardown
_server_output = _R._server_output

#: The interpreter the backend subprocess runs under.
VENV_PYTHON = _R.VENV_PYTHON

#: The deterministic stand-in executor, installed through the product's
#: own ``PDT_EXECUTOR_CMD`` seam.  It is a real process with a real pid.
EXECUTOR_FIXTURE = _R.EXECUTOR_FIXTURE

#: The port the operator's own backend listens on.  A run must never
#: take it: the operator's backend is not this suite's to disturb.
OPERATOR_PORT = 8000


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _fingerprint(path: Path) -> Optional[Tuple[int, int, str]]:
    """``(size, mtime_ns, sha256)`` of a file, or ``None`` when it is gone."""
    try:
        stat = path.stat()
    except OSError:
        return None
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return None
    return (stat.st_size, stat.st_mtime_ns, digest.hexdigest())


def _operator_state_db() -> Path:
    """The operator's live state database — the file that must not move."""
    from state_machine.db.connection import REAL_STATE_DB

    return Path(REAL_STATE_DB)


@pytest.fixture(autouse=True)
def _the_operator_database_does_not_move():
    """The operator's live ``state.db`` must be untouched by this run.

    Every write in this suite goes to a database under ``tmp_path``: the
    child is told ``PDT_STATE_DB_PATH``, and the child's own connection
    factory refuses the live file outright under a test.  This fixture is
    the other half of that promise — it proves it, rather than trusting
    the argument above it.
    """
    before = _fingerprint(_operator_state_db())
    yield
    after = _fingerprint(_operator_state_db())
    assert before == after, (
        "the operator's live state.db moved while this acceptance run "
        f"happened: before={before!r} after={after!r}"
    )


def _wait_until(
    predicate, timeout: float, interval: float = 0.5, what: str = "condition"
) -> None:
    """Wait for a predicate; fail with a message that says what was waited for."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(interval)
    raise AssertionError(f"the {what} did not happen within {timeout}s")


def _server_log(proc: subprocess.Popen) -> str:
    """The whole of the backend's own output (the tail is not enough)."""
    path = getattr(proc, "_pdt_log_path", None)
    if path is None:
        return ""
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:  # pragma: no cover - the file is ours
        return ""


def _wait_for_log(proc: subprocess.Popen, needle: str, timeout: float = 90.0) -> str:
    """Wait until the backend's own output carries ``needle``."""
    deadline = time.monotonic() + timeout
    seen = ""
    while time.monotonic() < deadline:
        seen = _server_log(proc)
        if needle in seen:
            return seen
        time.sleep(0.5)
    raise AssertionError(
        f"the backend never logged {needle!r} within {timeout}s; "
        f"its output ends with:\n{seen[-6000:]}"
    )


def _open_state_db(work: Path) -> sqlite3.Connection:
    """Open the run's own database, with the production schema on it."""
    from state_machine.db.connection import open as db_open
    from state_machine.db.schema import migrate

    conn = db_open(work / "state.db")
    migrate(conn)
    return conn


def _read_row(work: Path, table: str, plan_id: str, columns: str) -> Optional[tuple]:
    """Read one row of one table of the run's own database."""
    conn = sqlite3.connect(f"file:{work / 'state.db'}?mode=ro", uri=True)
    try:
        return conn.execute(
            f"SELECT {columns} FROM {table} WHERE plan_id = ?", (plan_id,)
        ).fetchone()
    finally:
        conn.close()


def _write_plan_tasks(
    plan_dir: Path, tasks: List[Dict[str, Any]], **extra: Any
) -> None:
    """Write the plan's ``tasks.json`` — the shape the product reads."""
    plan_dir.mkdir(parents=True, exist_ok=True)
    payload: Dict[str, Any] = {"tasks": tasks}
    payload.update(extra)
    (plan_dir / "tasks.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )


def _write_verification_plan(plan_dir: Path, points: List[Dict[str, Any]]) -> None:
    """Write the plan's ``verification_plan.json``."""
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "verification_plan.json").write_text(
        json.dumps({"verification_points": points}, ensure_ascii=False),
        encoding="utf-8",
    )


def _write_scripted_llm(
    script_dir: Path, answers: Dict[str, Dict[str, Any]], match: str
) -> None:
    """Write the scripted model double's registry and its answers.

    The double replaces the **provider** and nothing else: the product
    still builds the prompt, still parses the answer and still runs its
    own judgment.  A prompt nobody registered raises rather than falling
    back to a live provider, so a scenario that wants a real judgment
    says so by registering one.
    """
    script_dir.mkdir(parents=True, exist_ok=True)
    prompts: Dict[str, Any] = {}
    for key, answer in answers.items():
        (script_dir / f"{key}.json").write_text(
            json.dumps(answer, ensure_ascii=False), encoding="utf-8"
        )
        prompts[key] = {"match": match, "file": f"{key}.json"}
    (script_dir / "registry.json").write_text(
        json.dumps({"prompts": prompts}, ensure_ascii=False), encoding="utf-8"
    )


def _write_quota_fixture(path: Path, payload: Dict[str, Any]) -> None:
    """Write the quota reading the product's own probe seam reads."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _capacity_marker(wait_sec: float, at: str) -> str:
    """The capacity marker the product writes when it parks for quota.

    It is the ``tasks.json``'s top-level ``reason_detail`` — a JSON
    string.  The keys are the ones the reader looks for; ``wait_sec`` is
    the hard window the parked plan must wait out.
    """
    return json.dumps(
        {
            "providers": ["deterministic-provider"],
            "needs_manual_topup": False,
            "waited_sec": 1.0,
            "wait_sec": wait_sec,
            "readings": [],
            "at": at,
        },
        ensure_ascii=False,
    )


class _ProbeService:
    """A real HTTP service the ``api_test`` verification points call.

    It is a socket on the loopback interface with a real response — the
    verification point's evidence is the bytes it actually received.
    """

    def __init__(self, body_size: int = 4000) -> None:
        body = b"x" * body_size
        service = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:  # noqa: N802 - the stdlib's name
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: Any) -> None:
                return

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True
        )
        self._thread.start()

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/probe"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def _api_point(
    vp_id: str,
    url: str,
    covers_paths: Optional[List[str]] = None,
    payload_chars: int = 0,
    expected_status: int = 200,
) -> Dict[str, Any]:
    """One ``api_test`` verification point."""
    point: Dict[str, Any] = {
        "id": vp_id,
        "title": f"verification point {vp_id}",
        "verification_method": "api_test",
        "priority": "P0",
        "expected_result": str(expected_status),
        "request": {
            "method": "GET",
            "url": url,
            "timeout_seconds": 30,
        },
        "assertions": [{"name": "the probe answers", "status": expected_status}],
    }
    if covers_paths is not None:
        point["covers_paths"] = list(covers_paths)
    if payload_chars:
        point["request"]["headers"] = {"X-Probe-Payload": "P" * payload_chars}
    return point


def _age_project_sources(project: Path, seconds: float = 3600.0) -> None:
    """Date the project's sources before the service they talk to.

    Every round starts with a freshness preflight: it compares the
    newest source file's mtime with the start time of the process
    holding the port the plan talks to.  A source file *newer* than the
    service is the shape the rule calls stale — "the code was rebuilt,
    the server still runs the old one" — and the preflight then tries to
    restart the service.  The service here is a fixture that starts with
    the run, so the project's sources are dated before it: the shape the
    rule calls fresh.  Nothing is switched off; the fixture is arranged
    the way a healthy project is arranged.
    """
    stamp = time.time() - seconds
    for path in project.rglob("*"):
        if path.is_file() and ".git" not in path.parts:
            os.utime(path, (stamp, stamp))


def _git_commit(repo: Path, message: str) -> str:
    """Commit everything in ``repo`` and return the commit's sha."""
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=False)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.email=e2e@example.invalid",
            "-c",
            "user.name=pdt-e2e",
            "commit",
            "-qm",
            message,
        ],
        check=False,
    )
    result = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=False,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _process_alive(pid: int) -> bool:
    """True when a pid is still a live process."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


# ---------------------------------------------------------------------------
# E2E-1 — an unreadable quota reading is not an elapsed wait window
# ---------------------------------------------------------------------------


def test_e2e_1_quota_unreadable_wait_sec_restores_round_1(tmp_path, monkeypatch):
    """The parked round is restored, and the wait window still holds.

    Three facts, one run:

    * a quota reading the product cannot read is reported as
      ``quota_unreadable`` — it is **not** read as "the wait window has
      elapsed", which would revive a plan that has not waited long
      enough;
    * a plan parked on a round keeps that round: the start resumes round
      one even though the release ledger names round two, because the
      ledger is an audit trail and not a resume source;
    * once the reading comes back, the park whose window *has* elapsed is
      revived and the park whose window has *not* elapsed stays parked.
    """
    from state_machine.repositories.execution_repository import ExecutionRepository
    from state_machine.repositories.routing_repository import RoutingRepository
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    work = tmp_path
    project = work / "project"
    (project / "backend").mkdir(parents=True)
    (project / "backend" / "x.py").write_text("# x\n", encoding="utf-8")

    now = time.time()
    from datetime import datetime, timedelta

    stamp = datetime.fromtimestamp(now).isoformat()
    long_ago = (datetime.fromtimestamp(now) - timedelta(hours=1)).isoformat()

    #: The plan whose window has elapsed — it must come back.
    plan_due = "vloop-e2e-due"
    #: The plan whose window has not elapsed — it must stay parked.
    plan_waiting = "vloop-e2e-waiting"
    #: The plan whose verification round was parked — its round must be
    #: restored, not advanced.
    plan_round = "vloop-e2e-round"

    for plan_id, wait_sec, parked_at in (
        (plan_waiting, 3600.0, stamp),
        (plan_due, 5.0, long_ago),
    ):
        _write_plan_tasks(
            work / "plans" / plan_id,
            [
                {
                    "id": "t1",
                    "title": "the one task",
                    "description": "## 背景\nnothing\n\n## 目标\nsomething",
                    "test_command": "true",
                    "status": "pending",
                }
            ],
            stop_reason="waiting_for_quota",
            reason_detail=_capacity_marker(wait_sec, parked_at),
        )

    round_dir = work / "plans" / plan_round
    _write_plan_tasks(
        round_dir,
        [
            {
                "id": "t1",
                "title": "the one task",
                "description": "## 背景\nnothing\n\n## 目标\nsomething",
                "test_command": "true",
                "status": "completed",
            }
        ],
    )
    _write_verification_plan(
        round_dir,
        [_api_point("VP-001", "http://127.0.0.1:1/probe", ["backend/x.py"])],
    )

    conn = _open_state_db(work)
    try:
        for plan_id in (plan_waiting, plan_due, plan_round):
            RoutingRepository(conn).insert(plan_id, "executing")
            RoutingRepository(conn).try_mark_phase(
                plan_id, ("executing",), "waiting_for_quota"
            )
            ExecutionRepository(conn).update_fields(
                plan_id,
                create_if_missing=True,
                exec_status="waiting_for_quota",
                stop_reason="waiting_for_quota",
                project_dir=str(project),
            )
        # The plan whose round was parked: its execution side is done and
        # its verification round one is still in flight.
        ExecutionRepository(conn).update_fields(
            plan_round, exec_status="completed", project_dir=str(project)
        )
        VerificationRepository(conn).insert(
            plan_round, "running", round=1, max_rounds=3
        )
        conn.execute(
            "UPDATE plan_verification SET executor_state = ? WHERE plan_id = ?",
            (json.dumps({"released_rounds": [{"round": 2}]}), plan_round),
        )
        conn.commit()
    finally:
        conn.close()

    quota = work / "quota.json"
    _write_quota_fixture(quota, {"exhausted": False, "unreadable": True})

    script_dir = work / "llm"
    _write_scripted_llm(
        script_dir,
        {
            "judgment": {
                "overall_status": "PASSED",
                "summary": "the probe answers",
                "verification_results": [
                    {
                        "id": "VP-001",
                        "status": "PASSED",
                        "actual_result": "200",
                        "evidence": "the probe answered 200",
                    }
                ],
                "requirement_deviations": [],
            }
        },
        match="## 验证计划",
    )

    monkeypatch.setenv("PDT_LLM_MODE", "scripted")
    monkeypatch.setenv("PDT_LLM_SCRIPT_DIR", str(script_dir))
    monkeypatch.setenv("PDT_QUOTA_FIXTURE", str(quota))
    monkeypatch.setenv("PDT_E2E_HARNESS", "1")

    port = _free_port()
    assert port != OPERATOR_PORT, "the run must not take the operator's port"
    base = f"http://127.0.0.1:{port}"
    proc = _boot(work, port)
    try:
        _wait_ready(base, proc)

        # The unreadable reading is named as such — not read as an
        # elapsed window.
        _wait_for_log(
            proc,
            f"quota_resume_skipped plan={plan_due} kind=execution "
            "reason=quota_unreadable",
            timeout=60.0,
        )

        # The parked round is restored: the start resumes round one, and
        # the release ledger does not move it to round two.
        status, body = _http_json(
            "POST",
            f"{base}/api/verification/{plan_round}/start",
            {"auto_fix": False, "tool": "claude"},
        )
        assert status == 200, f"the start was refused: {status} {body!r}"
        assert isinstance(body, dict), f"the start answered {body!r}"
        assert body.get("round") == 1, (
            "the parked round must be restored, not advanced "
            f"(got {body.get('round')!r})"
        )
        assert body.get("resumed") is True, (
            f"the restored round must be a resume (got {body.get('resumed')!r})"
        )

        # The reading comes back: the window that elapsed lets the plan
        # go, the window that has not elapsed keeps it parked.
        _write_quota_fixture(quota, {"exhausted": False})
        _wait_for_log(
            proc,
            f"quota_recovered_resume plan={plan_due}",
            timeout=120.0,
        )
        _wait_until(
            lambda: (_read_row(work, "plan_execution", plan_due, "exec_status") or ("",))[0]
            == "running",
            timeout=60.0,
            what="the revived plan's row",
        )
        waiting = _read_row(
            work, "plan_execution", plan_waiting, "exec_status, stop_reason"
        )
        assert waiting is not None, "the parked plan must still have a row"
        assert waiting[0] == "waiting_for_quota", (
            "a plan whose wait window has not elapsed must stay parked "
            f"(got {waiting!r})"
        )
    finally:
        _teardown(proc)


# ---------------------------------------------------------------------------
# E2E-2 — SIGTERM, the checkpoint, the restart, the next round
# ---------------------------------------------------------------------------


def test_e2e_2_sigterm_repair_restart_reconcile_queued_next_round(
    tmp_path, monkeypatch
):
    """A real ``SIGTERM`` parks the plan; the restart puts it back in line.

    The server is stopped the way an operator stops it — a signal, not a
    kill — so it writes its shutdown checkpoint.  The next boot reads
    that checkpoint, reconciles the row into ``stopped`` with the reason
    ``server_shutdown``, and hands the plan back to the queue.  The
    scheduler's own read model then shows the plan waiting, and the
    browser shows it too.
    """
    from state_machine.repositories.execution_repository import ExecutionRepository
    from state_machine.repositories.routing_repository import RoutingRepository
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    work = tmp_path
    project = work / "project"
    (project / "backend").mkdir(parents=True)
    (project / "backend" / "x.py").write_text("# x\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=str(project), check=False)
    _git_commit(project, "the plan's first commit")

    plan_id = "vloop-e2e-shutdown"
    round_plan_id = "vloop-e2e-round"

    tasks = [
        {
            "id": "t1",
            "title": "done",
            "description": "## 背景\nnothing\n\n## 目标\nsomething",
            "files_to_modify": ["backend/x.py"],
            "test_command": "true",
            "status": "completed",
        },
        {
            "id": "t2",
            "title": "in flight",
            "description": "## 背景\nnothing\n\n## 目标\nsomething",
            "files_to_modify": ["backend/x.py"],
            "test_command": "true",
            "status": "in_progress",
        },
        {
            "id": "t3",
            "title": "not started",
            "description": "## 背景\nnothing\n\n## 目标\nsomething",
            "files_to_modify": ["backend/x.py"],
            "test_command": "true",
            "status": "pending",
        },
    ]
    for plan in (plan_id, round_plan_id):
        _write_plan_tasks(work / "plans" / plan, tasks)

    round_dir = work / "plans" / round_plan_id
    _write_verification_plan(
        round_dir,
        [_api_point("VP-001", "http://127.0.0.1:1/probe", ["backend/x.py"])],
    )

    conn = _open_state_db(work)
    try:
        RoutingRepository(conn).insert(plan_id, "queued")
        RoutingRepository(conn).insert(round_plan_id, "verification_failed")
        # The round plan's last round really finished — so the next
        # start is the round after it.
        ExecutionRepository(conn).update_fields(
            round_plan_id,
            create_if_missing=True,
            exec_status="completed",
            project_dir=str(project),
        )
        VerificationRepository(conn).insert(
            round_plan_id, "failed", round=1, max_rounds=3
        )
        conn.commit()
    finally:
        conn.close()

    script_dir = work / "llm"
    _write_scripted_llm(
        script_dir,
        {
            "judgment": {
                "overall_status": "PASSED",
                "summary": "the probe answers",
                "verification_results": [
                    {
                        "id": "VP-001",
                        "status": "PASSED",
                        "actual_result": "200",
                        "evidence": "the probe answered 200",
                    }
                ],
                "requirement_deviations": [],
            }
        },
        match="## 验证计划",
    )

    scheduler_settings = work / "scheduler.yaml"
    scheduler_settings.write_text(
        "scheduler:\n"
        "  enabled: true\n"
        "  dry_run: false\n"
        "  capacity: 0\n"
        "  min_runtime_seconds: 600\n"
        "  tick_seconds: 0.5\n"
        "  command_timeout_seconds: 30\n",
        encoding="utf-8",
    )

    pid_file = work / "executor.pid"
    monkeypatch.setenv("PDT_LLM_MODE", "scripted")
    monkeypatch.setenv("PDT_LLM_SCRIPT_DIR", str(script_dir))
    monkeypatch.setenv("PDT_SCHEDULER_FILE", str(scheduler_settings))
    monkeypatch.setenv("PDT_E2E_PID_FILE", str(pid_file))
    monkeypatch.setenv("PDT_E2E_HARNESS", "1")

    # -- the first life: the plan runs, and the operator stops it ---------
    port = _free_port()
    assert port != OPERATOR_PORT
    base = f"http://127.0.0.1:{port}"
    proc = _boot(work, port)
    try:
        _wait_ready(base, proc)
        status, body = _http_json(
            "POST",
            f"{base}/api/execution/{plan_id}/start",
            {"project_dir": str(project)},
        )
        assert status == 200, f"the start was refused: {status} {body!r}"
        _wait_until(
            lambda: (_read_row(work, "plan_execution", plan_id, "exec_pid") or (None,))[0]
            is not None,
            timeout=30.0,
            what="the executor's pid",
        )
        executor_pid = int(
            (_read_row(work, "plan_execution", plan_id, "exec_pid") or (0,))[0] or 0
        )

        proc.terminate()
        proc.wait(timeout=60)
        assert proc.returncode is not None, "the server must have exited"
    finally:
        _teardown(proc)

    checkpoint = work / "plans" / plan_id / "pause_state.json"
    assert checkpoint.exists(), (
        "a graceful stop must write the shutdown checkpoint; the server's "
        f"output ends with:\n{_server_output(proc)}"
    )
    written = json.loads(checkpoint.read_text(encoding="utf-8"))
    assert written.get("reason") == "server_shutdown", (
        f"the checkpoint must name the shutdown as its reason (got {written!r})"
    )

    # The executor the run started must be gone with the server.
    _wait_until(
        lambda: not _process_alive(executor_pid),
        timeout=30.0,
        what="the executor to go down with the server",
    )

    # -- the second life: the restart reconciles, the queue takes it back -
    port2 = _free_port()
    assert port2 != OPERATOR_PORT
    base2 = f"http://127.0.0.1:{port2}"
    proc2 = _boot(work, port2)
    try:
        _wait_ready(base2, proc2)

        row = _read_row(work, "plan_execution", plan_id, "exec_status, stop_reason")
        assert row is not None, "the plan must still have a row after the restart"
        assert row[0] == "stopped", (
            f"the restart must park the interrupted run (got {row!r})"
        )
        assert row[1] == "server_shutdown", (
            f"the parked run must name the shutdown as its reason (got {row!r})"
        )
        phase = _read_row(work, "plan_routing", plan_id, "current_phase")
        assert phase is not None and phase[0] == "queued", (
            f"the restart must hand the plan back to the queue (got {phase!r})"
        )

        status, body = _http_json("GET", f"{base2}/api/scheduler/state")
        assert status == 200, f"the scheduler's read model was refused: {body!r}"
        assert isinstance(body, dict), f"the scheduler answered {body!r}"
        queued = [
            row
            for row in (body.get("queue") or [])
            if str(row.get("plan_id")) == plan_id
        ]
        assert queued, (
            "the scheduler's queue must hold the plan the shutdown "
            f"parked (queue={body.get('queue')!r})"
        )
        assert queued[0].get("phase") == "queued", (
            f"the queued row must say which phase the plan is in "
            f"(got {queued[0]!r})"
        )

        # The next round is the round after the last one — not round one.
        status, body = _http_json(
            "POST",
            f"{base2}/api/verification/{round_plan_id}/start",
            {"auto_fix": False, "tool": "claude"},
        )
        assert status == 200, f"the round start was refused: {status} {body!r}"
        assert isinstance(body, dict), f"the round start answered {body!r}"
        assert body.get("round") == 2, (
            "the round after the last one is round two (got "
            f"{body.get('round')!r})"
        )

        # And the browser says the same thing the API says.
        driver = _run_scheduler_driver(work, base2, plan_id)
        assert driver["page_errors"] == [], (
            f"the page raised JavaScript errors: {driver['page_errors']!r}"
        )
        rows = driver["rows"]
        assert rows, "the scheduler panel must draw the plan it knows about"
        mine = [row for row in rows if row[0] == plan_id]
        assert mine, (
            f"the scheduler panel must draw the plan {plan_id!r} "
            f"(rows={rows!r})"
        )
        assert "排队中" in mine[0][2], (
            "the panel must show the plan waiting in the queue (got "
            f"{mine[0]!r})"
        )
    finally:
        _teardown(proc2)


#: The browser driver: open the panel, read the rows it draws.
_SCHEDULER_DRIVER = r'''
"""Open the operator's page and read the scheduler panel it draws.

One question: what does the panel show about the plan this run is
about?  The panel is a *scheduler* surface, so the scheduler's own
queue is what it draws — the row's phase is the plan's phase, read
from the routing table the product reads it from.
"""
import json
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright


def browser_executable():
    """A Chromium already installed under the Playwright cache."""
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


url, plan_id, artifacts_dir = sys.argv[1:4]

executable = browser_executable()
launch_kwargs = {"executable_path": executable} if executable else {}

report = {"rows": [], "page_errors": [], "console_errors": []}

with sync_playwright() as driver:
    browser = driver.chromium.launch(**launch_kwargs)
    page = browser.new_page(viewport={"width": 1280, "height": 900})

    def on_page_error(exc):
        report["page_errors"].append(str(exc))

    def on_console(message):
        if message.type == "error":
            report["console_errors"].append(message.text)

    page.on("pageerror", on_page_error)
    page.on("console", on_console)

    page.goto(url, wait_until="load")
    page.wait_for_selector("#app", timeout=30000)
    page.wait_for_timeout(500)
    page.click("#btn-open-scheduler")
    page.wait_for_selector("#scheduler-plan-list", state="attached", timeout=30000)
    page.wait_for_selector(
        '#scheduler-plan-list .scheduler-plan-card[data-plan-id="%s"]' % plan_id,
        timeout=30000,
    )
    page.wait_for_timeout(500)
    report["rows"] = page.evaluate(
        """() => Array.from(
              document.querySelectorAll('#scheduler-plan-list .scheduler-plan-card')
           ).map(card => {
              const header = card.querySelector('.scheduler-plan-header');
              const phase = header ? header.querySelector('span:not([data-fact])') : null;
              return [
                (card.dataset.planId || '').trim(),
                (card.dataset.span || '').trim(),
                phase ? (phase.innerText || '').trim() : '',
              ];
           })"""
    )
    page.screenshot(
        path=str(Path(artifacts_dir) / "scheduler-panel.png"), full_page=True
    )

print(json.dumps(report, ensure_ascii=False))
'''


def _driver_env() -> Dict[str, str]:
    """The environment the browser driver runs under.

    ``$HOME`` is pointed back at the home the run was launched with
    (``PDT_TEST_REAL_HOME``), because that is where Playwright's browser
    binaries live — the test run itself runs under a redirected home.
    """
    env = dict(os.environ)
    real_home = os.environ.get("PDT_TEST_REAL_HOME")
    if real_home:
        env["HOME"] = real_home
    return env


def _run_scheduler_driver(
    work: Path, base_url: str, plan_id: str
) -> Dict[str, Any]:
    """Run the browser driver against a running backend; return its report.

    A machine without Playwright's browser binaries cannot answer the
    browser question; that is a *skip*, the way the repository's own
    browser cases treat it.  Every other failure is a failure.
    """
    artifacts = work / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    script = work / "scheduler_driver.py"
    script.write_text(_SCHEDULER_DRIVER, encoding="utf-8")
    result = subprocess.run(
        [
            str(VENV_PYTHON),
            "-u",
            str(script),
            f"{base_url}/",
            plan_id,
            str(artifacts),
        ],
        cwd=str(BACKEND_DIR),
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
        env=_driver_env(),
    )
    if result.returncode != 0:
        combined = f"{result.stdout}\n{result.stderr}"
        if "Executable doesn't exist" in combined or "playwright install" in combined:
            pytest.skip(
                "the Playwright driver is installed but its browser binaries "
                "are not; the API read model carries this scenario's "
                "assertions on this machine"
            )
        raise AssertionError(
            "the browser driver failed:\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
    return json.loads(result.stdout.strip().splitlines()[-1])


# ---------------------------------------------------------------------------
# E2E-3 — the previous round's conclusions are carried over
# ---------------------------------------------------------------------------


def test_e2e_3_cross_round_reuse_and_covers_fail_closed(tmp_path, monkeypatch):
    """A previous round's verdict is reused; a scopeless one is refused.

    Two verification points, two different fates, one round:

    * the first one declares the slice of the tree it is about, the
      tree did not move in that slice, so its verdict from the previous
      round is carried into this one — stamped with **this** round and
      marked with the round it came from;
    * the second one declares no scope at all, so the reuse is refused
      **with a reason a reader can see** — the refusal is not allowed to
      look like an ordinary re-run.
    """
    from state_machine.repositories.execution_repository import ExecutionRepository
    from state_machine.repositories.routing_repository import RoutingRepository
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )
    from verification_agent import Orchestrator
    from verification_executor import (
        DEFINITION_FINGERPRINT_FIELD,
        definition_fingerprint_for_vp,
    )
    from verification_round_scope import record_round_scope

    work = tmp_path
    project = work / "project"
    (project / "src").mkdir(parents=True)
    (project / "src" / "a.py").write_text("# a\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=str(project), check=False)
    first_sha = _git_commit(project, "the slice the point is about")
    (project / "src" / "other.py").write_text("# other\n", encoding="utf-8")
    _git_commit(project, "a change outside the slice")
    _age_project_sources(project)

    plan_id = "vloop-e2e-reuse"
    plan_dir = work / "plans" / plan_id
    _write_plan_tasks(
        plan_dir,
        [
            {
                "id": "t1",
                "title": "the one task",
                "description": "## 背景\nnothing\n\n## 目标\nsomething",
                "test_command": "true",
                "status": "completed",
            }
        ],
    )

    service = _ProbeService(body_size=200)
    try:
        points = [
            _api_point("VP-001", service.url, ["src/a.py"]),
            # No scope at all: nothing in the plan, the disk plan or
            # the previous round's verdict says what this one is
            # about.
            _api_point("VP-002", service.url),
        ]
        _write_verification_plan(plan_dir, points)

        # A conclusion is only valid for the definition it was earned
        # under.  The product fingerprints a point in the **executor**
        # schema (that is the shape the executor sees), so the previous
        # round's conclusions are stamped with the product's own
        # fingerprints — a conclusion stamped with anything else is a
        # shape, and the resume path re-runs a shape.
        executor_items = Orchestrator._convert_plan_to_executor_schema(
            {"verification_points": points}
        )["vps"]
        fingerprints = {
            str(item.get("id")): definition_fingerprint_for_vp(item)
            for item in executor_items
        }

        previous = [
            {
                "vp_id": "VP-001",
                "status": "PASSED",
                "round": 1,
                "covers_paths": ["src/a.py"],
                "actual_result": "200",
                "evidence": "the probe answered 200",
                DEFINITION_FINGERPRINT_FIELD: fingerprints["VP-001"],
            },
            {
                "vp_id": "VP-002",
                "status": "PASSED",
                "round": 1,
                "actual_result": "200",
                "evidence": "the probe answered 200",
                DEFINITION_FINGERPRINT_FIELD: fingerprints["VP-002"],
            },
        ]

        conn = _open_state_db(work)
        try:
            routing = RoutingRepository(conn)
            routing.insert(plan_id, "verification_failed")
            # The plan's history: the execution side really finished,
            # so the routing row says so.
            routing.write_plan_state(
                plan_id,
                phase="verification_failed",
                completed_phases=["execution"],
                review_rounds={},
                flags={},
                last_updated=None,
            )
            ExecutionRepository(conn).update_fields(
                plan_id,
                create_if_missing=True,
                exec_status="completed",
                project_dir=str(project),
            )
            VerificationRepository(conn).insert(
                plan_id,
                "failed",
                round=1,
                max_rounds=3,
                verdicts=previous,
            )
            conn.commit()
        finally:
            conn.close()

        # The previous round's scope: the head it ran under.  The round
        # that follows reads it to know what changed since.
        record_round_scope(
            plan_dir,
            1,
            head_sha=first_sha,
            prev_head_sha="0" * 40,
            changed=(),
        )

        script_dir = work / "llm"
        _write_scripted_llm(
            script_dir,
            {
                "judgment": {
                    "overall_status": "PASSED",
                    "summary": "the probe answers",
                    "verification_results": [
                        {
                            "id": "VP-001",
                            "status": "PASSED",
                            "actual_result": "200",
                            "evidence": "the probe answered 200",
                        },
                        {
                            "id": "VP-002",
                            "status": "PASSED",
                            "actual_result": "200",
                            "evidence": "the probe answered 200",
                        },
                    ],
                    "requirement_deviations": [],
                }
            },
            match="## 验证计划",
        )

        monkeypatch.setenv("PDT_LLM_MODE", "scripted")
        monkeypatch.setenv("PDT_LLM_SCRIPT_DIR", str(script_dir))
        monkeypatch.setenv("PDT_E2E_HARNESS", "1")

        port = _free_port()
        assert port != OPERATOR_PORT
        base = f"http://127.0.0.1:{port}"
        proc = _boot(work, port)
        try:
            _wait_ready(base, proc)
            status, body = _http_json(
                "POST",
                f"{base}/api/verification/{plan_id}/start",
                {"auto_fix": False, "tool": "claude"},
            )
            assert status == 200, f"the start was refused: {status} {body!r}"
            assert isinstance(body, dict), f"the start answered {body!r}"
            assert body.get("round") == 2, (
                "the round after the failed one is round two (got "
                f"{body.get('round')!r})"
            )

            _wait_for_log(
                proc,
                "covers_missing",
                timeout=120.0,
            )
            log = _server_log(proc)
            assert "VP-002" in log.split("covers_missing", 1)[1][:400], (
                "the refusal must name the verification point that has no "
                f"scope:\n{log[-6000:]}"
            )

            _wait_until(
                lambda: _execution_envelope(work, plan_id) is not None,
                timeout=180.0,
                what="the round's execution envelope",
            )
            envelope = _execution_envelope(work, plan_id)
            assert envelope is not None
            entries = {
                str(entry.get("id")): entry
                for entry in (envelope.get("execution_results") or [])
                if isinstance(entry, dict)
            }
            assert "VP-001" in entries, (
                "the point whose scope was declared must be in the round's "
                f"results (got {sorted(entries)})"
            )
            reused = entries["VP-001"]
            assert int(reused.get("reused_from_round") or 0) == 1, (
                "the carried-over verdict must say which round it came "
                f"from (got {reused!r})"
            )
            assert "VP-002" in entries, (
                "the point without a scope must still be asked (got "
                f"{sorted(entries)})"
            )
            assert not entries["VP-002"].get("reused_from_round"), (
                "a point without a scope must not be carried over (got "
                f"{entries['VP-002']!r})"
            )
        finally:
            _teardown(proc)
    finally:
        service.close()


def _execution_envelope(work: Path, plan_id: str) -> Optional[Dict[str, Any]]:
    """The round's execution envelope — the ledger of what was asked."""
    conn = sqlite3.connect(f"file:{work / 'state.db'}?mode=ro", uri=True)
    try:
        row = conn.execute(
            "SELECT execution_results FROM plan_verification WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
    finally:
        conn.close()
    if not row or not row[0]:
        return None
    try:
        envelope = json.loads(row[0])
    except ValueError:
        return None
    return envelope if isinstance(envelope, dict) else None


# ---------------------------------------------------------------------------
# E2E-4 — eighty-two judgments, four of them failed
# ---------------------------------------------------------------------------


def test_e2e_4_judgment_82_results_4_failed_complete(tmp_path, monkeypatch):
    """Eighty-two points come back as eighty-two verdicts.

    The judgment is too big for one prompt, so it is **split** — and a
    split that dropped an entry would lose a verdict silently.  The
    merge is complete: every point is named exactly once, and the four
    that failed are all there with their failures.
    """
    from state_machine.repositories.execution_repository import ExecutionRepository
    from state_machine.repositories.routing_repository import RoutingRepository
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    work = tmp_path
    project = work / "project"
    project.mkdir(parents=True)

    plan_id = "vloop-e2e-judgment"
    plan_dir = work / "plans" / plan_id
    _write_plan_tasks(
        plan_dir,
        [
            {
                "id": "t1",
                "title": "the one task",
                "description": "## 背景\nnothing\n\n## 目标\nsomething",
                "test_command": "true",
                "status": "completed",
            }
        ],
    )

    total = 82
    failed_tail = 4
    service = _ProbeService(body_size=4000)
    try:
        points = [
            _api_point(
                f"VP-{index:03d}",
                service.url,
                ["src/a.py"],
                payload_chars=3500,
                expected_status=599 if index > total - failed_tail else 200,
            )
            for index in range(1, total + 1)
        ]
        _write_verification_plan(plan_dir, points)

        results = [
            {
                "id": f"VP-{index:03d}",
                "status": "FAILED" if index > total - failed_tail else "PASSED",
                "actual_result": "the probe answered",
                "evidence": "the probe answered",
            }
            for index in range(1, total + 1)
        ]
        script_dir = work / "llm"
        _write_scripted_llm(
            script_dir,
            {
                "judgment": {
                    "overall_status": "FAILED",
                    "summary": "four of the eighty-two failed",
                    "verification_results": results,
                    "requirement_deviations": [],
                }
            },
            match="## 验证计划",
        )

        conn = _open_state_db(work)
        try:
            RoutingRepository(conn).insert(plan_id, "verification")
            ExecutionRepository(conn).update_fields(
                plan_id,
                create_if_missing=True,
                exec_status="completed",
                project_dir=str(project),
            )
            VerificationRepository(conn).insert(
                plan_id, "running", round=1, max_rounds=3
            )
            conn.commit()
        finally:
            conn.close()

        monkeypatch.setenv("PDT_LLM_MODE", "scripted")
        monkeypatch.setenv("PDT_LLM_SCRIPT_DIR", str(script_dir))
        monkeypatch.setenv("PDT_VERIFICATION_EXECUTOR", "subprocess")
        monkeypatch.setenv("PDT_E2E_HARNESS", "1")

        port = _free_port()
        assert port != OPERATOR_PORT
        base = f"http://127.0.0.1:{port}"
        proc = _boot(work, port)
        try:
            _wait_ready(base, proc)
            status, body = _http_json(
                "POST",
                f"{base}/api/verification/{plan_id}/start",
                {"auto_fix": False, "tool": "claude"},
            )
            assert status == 200, f"the start was refused: {status} {body!r}"

            report_path = plan_dir / "verification_report.json"
            _wait_until(
                lambda: report_path.exists(),
                timeout=240.0,
                what="the verification report",
            )
            report = json.loads(report_path.read_text(encoding="utf-8"))
            results_in_report = report.get("verification_results") or []
            assert len(results_in_report) == total, (
                f"the report must carry all {total} verdicts (got "
                f"{len(results_in_report)})"
            )
            named = [entry.get("id") for entry in results_in_report]
            assert sorted(named) == sorted(
                f"VP-{index:03d}" for index in range(1, total + 1)
            ), "every verification point must be named exactly once"
            failed = [
                entry.get("id")
                for entry in results_in_report
                if entry.get("status") == "FAILED"
            ]
            assert failed == [
                f"VP-{index:03d}" for index in range(total - failed_tail + 1, total + 1)
            ], f"the four failures must all be there (got {failed!r})"

            merge = report.get("judgment_merge") or {}
            assert merge.get("merge_result") == "complete", (
                f"the merge must be complete (got {merge!r})"
            )
            assert int(merge.get("verdict_count") or 0) == total, (
                f"the merge must carry all {total} verdicts (got {merge!r})"
            )
            assert int(merge.get("expected_count") or 0) == total, (
                f"the merge must have expected all {total} verdicts (got {merge!r})"
            )
            assert int(merge.get("actual_count") or 0) == total, (
                f"the merge must have produced all {total} verdicts (got {merge!r})"
            )
            assert list(merge.get("missing_ids") or []) == [], (
                f"no verification point may go missing (got {merge!r})"
            )
            assert list(merge.get("duplicate_ids") or []) == [], (
                f"no verification point may be named twice (got {merge!r})"
            )
            assert list(merge.get("unknown_ids") or []) == [], (
                f"no unknown verification point may be named (got {merge!r})"
            )
            assert int(merge.get("batch_count") or 0) >= 2, (
                "the judgment was too big for one prompt, so it must have "
                f"been split (got {merge!r})"
            )
        finally:
            _teardown(proc)
    finally:
        service.close()


# ---------------------------------------------------------------------------
# E2E-5 — the post-repair re-entry and the round budget
# ---------------------------------------------------------------------------


def test_e2e_5_repair_reentry_round_budget_exhaustion(tmp_path, monkeypatch):
    """The repair re-entry does not walk the round counter back, and the
    budget really does run out.

    Two plans, one shape — a plan parked in the repair half of the loop,
    with a round behind it that really finished:

    * the first one has budget left, so the re-entry after the repair
      starts the round **after** the one the repair produced — never
      round one, however many rounds the plan has already spent;
    * the second one's budget is spent, so the re-entry stops the chain
      and mints **no** round of its own: the row keeps the round the
      repair produced.

    The repair itself is a **process**: the deterministic executor that
    the boot helper installs, with a real pid and a real exit code.  It
    is given a deadline so that it finishes on its own — the chain only
    continues when the repair really ended.
    """
    from state_machine.repositories.execution_repository import ExecutionRepository
    from state_machine.repositories.routing_repository import RoutingRepository
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    work = tmp_path
    project = work / "project"
    (project / "backend").mkdir(parents=True)
    (project / "backend" / "x.py").write_text("# x\n", encoding="utf-8")
    # The tree is older than the service it is about, so the round's
    # freshness preflight finds the service fresh and leaves it alone.
    _age_project_sources(project)

    plan_with_budget = "vloop-e2e-reentry"
    plan_without_budget = "vloop-e2e-spent"

    for plan_id in (plan_with_budget, plan_without_budget):
        plan_dir = work / "plans" / plan_id
        _write_plan_tasks(
            plan_dir,
            [
                {
                    "id": "t1",
                    "title": "the one task",
                    "description": "## 背景\nnothing\n\n## 目标\nsomething",
                    "files_to_modify": ["backend/x.py"],
                    "test_command": "true",
                    "status": "pending",
                }
            ],
        )

    service = _ProbeService(body_size=200)
    try:
        for plan_id in (plan_with_budget, plan_without_budget):
            _write_verification_plan(
                work / "plans" / plan_id,
                [_api_point("VP-001", service.url, ["backend/x.py"])],
            )

        conn = _open_state_db(work)
        try:
            for plan_id, max_rounds in (
                (plan_with_budget, 3),
                (plan_without_budget, 1),
            ):
                RoutingRepository(conn).insert(plan_id, "verification_repairing")
                ExecutionRepository(conn).update_fields(
                    plan_id,
                    create_if_missing=True,
                    exec_status="completed",
                    project_dir=str(project),
                )
                VerificationRepository(conn).insert(
                    plan_id, "failed", round=1, max_rounds=max_rounds
                )
            conn.commit()
        finally:
            conn.close()

        script_dir = work / "llm"
        _write_scripted_llm(
            script_dir,
            {
                "judgment": {
                    "overall_status": "PASSED",
                    "summary": "the probe answers",
                    "verification_results": [
                        {
                            "id": "VP-001",
                            "status": "PASSED",
                            "actual_result": "200",
                            "evidence": "the probe answered 200",
                        }
                    ],
                    "requirement_deviations": [],
                }
            },
            match="## 验证计划",
        )

        monkeypatch.setenv("PDT_LLM_MODE", "scripted")
        monkeypatch.setenv("PDT_LLM_SCRIPT_DIR", str(script_dir))
        # The repair executor is the deterministic one the boot helper
        # installs; it is given a deadline so that it ends by itself.
        # The chain continues when the repair really ended, and a
        # stand-in that never returned would leave it waiting forever.
        monkeypatch.setenv("PDT_E2E_EXIT_AFTER", "1")
        monkeypatch.setenv("PDT_E2E_HARNESS", "1")

        port = _free_port()
        assert port != OPERATOR_PORT
        base = f"http://127.0.0.1:{port}"
        proc = _boot(work, port)
        try:
            _wait_ready(base, proc)

            # -- the plan whose budget is spent --------------------------
            status, body = _http_json(
                "POST",
                f"{base}/api/verification/{plan_without_budget}/start",
                {"auto_fix": False, "tool": "claude"},
            )
            assert status == 200, f"the start was refused: {status} {body!r}"
            assert body.get("mode") == "repair_resume", (
                "the plan parked in the repair half of the loop is resumed, "
                f"not re-verified (got {body!r})"
            )
            repair_round = int(body.get("round") or 0)
            assert repair_round == 2, (
                "the repair runs under the round after the one that "
                f"finished (got {repair_round!r})"
            )
            _wait_for_log(
                proc,
                "round budget exhausted",
                timeout=120.0,
            )
            spent = _read_row(
                work,
                "plan_verification",
                plan_without_budget,
                "round, max_rounds, verification_status, verification_stop_reason",
            )
            assert spent is not None, "the plan must still have a row"
            assert spent[2] == "loop_stopped", (
                "a spent budget must stop the chain (got "
                f"{spent!r})"
            )
            assert spent[3] == "max_rounds_reached", (
                "the chain must say why it stopped (got "
                f"{spent!r})"
            )
            assert int(spent[0]) == repair_round, (
                "a spent budget mints no round of its own — the row keeps "
                f"the round the repair produced (got {spent!r})"
            )

            # -- the plan whose budget is left ---------------------------
            status, body = _http_json(
                "POST",
                f"{base}/api/verification/{plan_with_budget}/start",
                {"auto_fix": False, "tool": "claude"},
            )
            assert status == 200, f"the start was refused: {status} {body!r}"
            assert body.get("mode") == "repair_resume", (
                "the plan parked in the repair half of the loop is resumed, "
                f"not re-verified (got {body!r})"
            )
            repair_round = int(body.get("round") or 0)
            assert repair_round == 2, (
                "the repair runs under the round after the one that "
                f"finished (got {repair_round!r})"
            )

            def _re_entered_round() -> Optional[tuple]:
                return _read_row(
                    work,
                    "plan_verification",
                    plan_with_budget,
                    "round, max_rounds, verification_status",
                )

            _wait_until(
                lambda: bool(
                    _re_entered_round()
                    and int(_re_entered_round()[0]) > repair_round
                ),
                timeout=180.0,
                what="the re-entered round",
            )
            row = _re_entered_round()
            assert row is not None
            assert int(row[0]) == repair_round + 1, (
                "the re-entry must run the round after the one the repair "
                f"produced, and never round one (got {row!r})"
            )
            assert int(row[0]) != 1, (
                "the re-entry walked the round counter back to one "
                f"(got {row!r})"
            )
            assert int(row[1]) == 3, (
                "the budget is the plan's own and must not be raised by the "
                f"re-entry (got {row!r})"
            )
        finally:
            _teardown(proc)
    finally:
        service.close()