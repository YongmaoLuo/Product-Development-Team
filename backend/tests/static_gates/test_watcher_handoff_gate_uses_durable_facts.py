"""Static gate: the watcher hand-off must be gated on durable facts.

Background (2026-11-03)
-----------------------
``backend/routes/execution.py``'s executor watcher used to gate the whole
completion branch -- the auto-verification hand-off included -- on

    if state["status"] == "running":

``state["status"]`` is an *in-memory* field that any other writer may
flip while the executor subprocess is still alive (``stop_execution``
writes ``"stopped"``).  On 2026-11-03 the status drifted while the
executor was running, the subprocess then exited 0, and the hand-off was
silently skipped: no log line, no verification round, the plan just
stopped.

The fix re-based the hand-off on facts that survive a status drift --
``rc == 0`` AND ``pending_or_unstarted == 0`` AND no quota marker -- and
added a structured ``auto_verification_skipped`` log for the paths that
deliberately do *not* hand off.

Why this is a *static* gate
---------------------------
The behavioural suite (``tests/unit/test_auto_verification_handoff_*.py``)
proves the new behaviour works.  It cannot prove the *old* gate is gone:
the old condition and the new one can coexist in the source and the
behavioural suite stays green, because the new condition happens to be
true in every case the suite drives.  The regression this gate prevents
is a *source* regression -- somebody re-introducing
``state["status"] == "running"`` as the guard around the hand-off call.

So this gate reads the AST and asks three structural questions:

1. the auto-verification call still exists at all;
2. every call site is guarded by at least one ``ast.If`` (it is never a
   bare, unconditional call);
3. **no** enclosing ``ast.If`` tests the mutable-status literal
   ``state["status"] == "running"`` -- the exact condition that caused
   the 2026-11-03 incident.

And it checks that the ``auto_verification_skipped`` log key is still in
the source: the skip log is the only trace an operator gets for a plan
that stopped without a verification round, so deleting it is a silent
regression of the same incident's second half.

The fifth check is the behavioural half of the same contract
-------------------------------------------------------------
The four above read the source.  The fifth drives the watcher: it
starts a real executor, holds the log housekeeping open, and asks
whether the run learns its executor's exit status while the log is
still being finished -- because a run whose process is gone but whose
verdict is not published yet is a run the watchdog reads as dead.  That
window is the one the watcher opens when it publishes the exit status
too late, and no source scan can see it: the source says "publish the
exit status when ``wait()`` returns", and ``wait()`` returns when the
*log* is complete, not when the child is reaped.

The gate follows the code, not the file path
---------------------------------------------
``tests.app_source.find_def`` locates the module that owns
``start_execution`` -- today ``backend/routes/execution.py`` -- so the
gate keeps working if the watcher is split out of ``routes/`` later.
The module is then scanned whole; every ``_run_auto_verification_loop``
call in it is collected, together with its ancestor chain.
"""

from __future__ import annotations

import ast
import json
import sys
import threading
import time
from pathlib import Path

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(_BACKEND_DIR))

from tests.app_source import find_def  # noqa: E402


#: The watcher whose completion branch owns the hand-off.
_WATCHER = "start_execution"

#: The hand-off call itself.
_LOOP = "_run_auto_verification_loop"

#: The mutable in-memory status literal that caused the 2026-11-03
#: incident.  Compared against ``ast.unparse(i.test)`` with the quotes
#: normalised, so ``'running'`` and ``"running"`` both match.
_BANNED_TEST = 'state["status"] == "running"'

#: The structured key that records a *deliberate* skip.
_SKIP_LOG_KEY = "auto_verification_skipped"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _is_loop_call(node: ast.AST) -> bool:
    """Is ``node`` a call of ``_run_auto_verification_loop``?

    Both spellings count: the attribute form the watcher uses
    (``_server._run_auto_verification_loop(...)``) and a bare name.
    """
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr == _LOOP
    if isinstance(func, ast.Name):
        return func.id == _LOOP
    return False


def _collect_chains(node: ast.AST, ancestors: tuple, hits: list) -> None:
    """Collect ``(call, ancestors)`` for every ``_run_auto_verification_loop`` call.

    The walk is recursive and carries the ancestor chain down, so each hit
    knows the ``ast.If`` / ``ast.Try`` / ... nodes it is nested under --
    which is what the "is it guarded?" and "is it guarded by the mutable
    status?" questions need.
    """
    for child in ast.iter_child_nodes(node):
        if _is_loop_call(child):
            hits.append((child, ancestors))
        _collect_chains(child, ancestors + (child,), hits)


def _watcher_module():
    """The production module that owns the executor watcher."""
    found = find_def(_WATCHER)
    return found.path, found.tree


def _hits() -> list:
    """Every auto-verification call site in the watcher module."""
    _path, tree = _watcher_module()
    hits: list = []
    _collect_chains(tree, (), hits)
    return hits


def _if_ancestors(ancestors: tuple) -> list:
    """The ``ast.If`` nodes in an ancestor chain."""
    return [a for a in ancestors if isinstance(a, ast.If)]


def _normalised_test(node: ast.If) -> str:
    """``ast.unparse`` of an ``if`` test with the quotes normalised."""
    return ast.unparse(node.test).replace("'", '"')


# ---------------------------------------------------------------------------
# 1. The call still exists
# ---------------------------------------------------------------------------


def test_auto_verification_call_still_exists():
    """The watcher still calls ``_run_auto_verification_loop`` somewhere.

    A gate that scans a haystack that has gone empty passes vacuously --
    this is the assertion that keeps the other three from doing that.
    """
    hits = _hits()

    assert hits, "自动验证调用不见了"


# ---------------------------------------------------------------------------
# 2. Every call site is guarded by a condition
# ---------------------------------------------------------------------------


def test_every_auto_verification_call_is_guarded_by_a_condition():
    """No auto-verification call may be a bare, unconditional call.

    A call that is not under any ``if`` runs on *every* watcher exit,
    including the ones that must not hand off (a crashed executor, a
    plan with pending work, a quota-parked plan).
    """
    hits = _hits()

    assert hits, "自动验证调用不见了"
    unguarded = [
        call
        for call, ancestors in hits
        if not _if_ancestors(ancestors)
    ]
    assert not unguarded, (
        "an auto-verification call is not guarded by any condition: "
        f"{[ast.unparse(c) for c in unguarded]!r}"
    )


# ---------------------------------------------------------------------------
# 3. No call site is guarded by the mutable-status literal
# ---------------------------------------------------------------------------


def test_no_auto_verification_call_is_guarded_by_the_mutable_status_literal():
    """The guard must not be ``state["status"] == "running"`` any more.

    That literal is an in-memory field another writer may flip while the
    executor subprocess is still alive -- it is what made the 2026-11-03
    hand-off disappear without a trace.
    """
    hits = _hits()

    assert hits, "自动验证调用不见了"
    offenders = [
        (call, node)
        for call, ancestors in hits
        for node in _if_ancestors(ancestors)
        if _normalised_test(node) == _BANNED_TEST
    ]
    assert not offenders, (
        "an auto-verification call is still guarded by the mutable-status "
        f"literal {_BANNED_TEST!r}: "
        f"{[ast.unparse(c) for c, _ in offenders]!r}"
    )


# ---------------------------------------------------------------------------
# 4. The skip log is still there
# ---------------------------------------------------------------------------


def test_skip_log_key_is_still_in_the_source():
    """``auto_verification_skipped`` must stay in the watcher module.

    A skip that leaves no line in the log is indistinguishable from a
    plan that was never started -- the second half of the same incident.
    """
    path, _tree = _watcher_module()
    source = path.read_text(encoding="utf-8")

    assert _SKIP_LOG_KEY in source, (
        f"the {_SKIP_LOG_KEY!r} log key is gone from {path} -- a skipped "
        "hand-off must leave a structured trace"
    )


# ---------------------------------------------------------------------------
# 5. The exit status is published when it is known
# ---------------------------------------------------------------------------
#
# The other half of the same contract, and the half that is behavioural.
#
# The three gates above read the source and ask whether the hand-off is
# guarded on facts that survive a drift.  This one drives the watcher and
# asks whether the run ever *learns* the fact it is waiting for.
#
# The window
# ----------
# ``_BoundedLogPopen.wait()`` reaps the child first and only then does
# the log housekeeping: join the pump (bounded at five seconds -- a
# descendant that inherited the pipe keeps it open for all of it) and
# stop the guardian.  The run's parent used to publish "the exit status
# is known" *after* ``wait()`` returned -- that is, after the
# housekeeping.
#
# The v11 contract assumed the opposite: its own comment says
# ``process.wait()`` "returns the instant the executor exits".  It does
# not -- the override makes it return when the *log* is complete.  So
# for the length of the housekeeping the run still said ``running``
# while its process was already gone, and that is exactly what the
# executor watchdog reads as "the executor died": it probes the pid,
# the pid is gone, it fires ``_mark_failed_dead``.
#
# The judgement was wrong twice over.  The run had not died -- it had
# exited.  And the verdict was on its way -- the parent was about to
# write it.  The judge's placeholder cost the run its pid (the crash
# branch takes the pid with it) and forced the routing phase to
# ``failed``, and the settled progress payload then answered "no
# executor ever ran" for a run that had run.
#
# The contract
# ------------
# The exit status is published when it becomes knowable -- at the reap --
# so the watchdog stands down while the log is still being finished.


def _make_watch_state_db(tmp_path: Path) -> Path:
    """A hermetic ``state.db`` for the watcher run."""
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate

    db_path = tmp_path / "state.db"
    conn = open_db(db_path)
    migrate(conn)
    conn.close()
    return db_path


def _seed_watch_plan(db_path: Path, plan_id: str, project_dir: Path) -> None:
    """Insert the routing / execution rows a start needs."""
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate

    from tests.fixtures.authority_harness import insert_plan_routing_row

    conn = open_db(db_path)
    try:
        migrate(conn)
        insert_plan_routing_row(
            conn,
            plan_id,
            replace=True,
            substage=None,
            current_phase="queued",
            version=0,
            completed_phases="[]",
            review_rounds="{}",
            flags="{}",
            verification=json.dumps(
                {
                    "status": "pending",
                    "round": 0,
                    "max_rounds": 3,
                    "stop_reason": None,
                }
            ),
            last_updated="2026-12-16T00:00:00",
            updated_at="2026-12-16T00:00:00Z",
        )
        conn.execute(
            "INSERT OR REPLACE INTO plan_execution "
            "(plan_id, attempt_count, project_dir, stop_reason, task_progress, "
            " next_run_at, card_state, flags, exec_pid, exec_status, "
            " started_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                plan_id, 0, str(project_dir), None,
                json.dumps({"tasks": {}}),
                None, "{}", "{}", None, "not_started", None,
                "2026-12-16T00:00:00",
            ),
        )
        conn.commit()
    finally:
        conn.close()


def test_the_watchdog_does_not_read_a_finished_run_as_a_dead_run(
    tmp_path, monkeypatch
):
    """A run whose process is gone but whose verdict is not out is alive.

    The executor is a real child, and the log housekeeping is held open
    on purpose: that is the window the bug lives in, and holding it open
    makes the assertion about it deterministic instead of a race that
    only shows up under load.
    """
    # ``server`` first: it seeds ``sys.modules['server']`` and then wires
    # the ``routes`` package, and ``routes.execution`` late-binds back
    # into it.
    import server
    from bounded_log import RotatingLogSink
    from routes.execution import _BoundedLogPopen

    plan_id = "watcher-exit-status-plan"
    plans_dir = tmp_path / "plans"
    plan_dir = plans_dir / plan_id
    plan_dir.mkdir(parents=True)
    (plan_dir / "tasks.json").write_text(
        json.dumps({"tasks": [{"id": "1", "title": "t", "depends_on": []}]}),
        encoding="utf-8",
    )
    project_dir = tmp_path / "project"
    project_dir.mkdir()

    db_path = _make_watch_state_db(tmp_path)
    _seed_watch_plan(db_path, plan_id, project_dir)

    monkeypatch.setenv("PDT_PLANS_DIR", str(plans_dir))
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(db_path))
    monkeypatch.setattr(server, "PLANS_DIR", plans_dir)
    monkeypatch.setattr(server, "_state_db_path", lambda *a, **k: db_path)
    monkeypatch.setattr(
        server, "_reject_if_placeholder_prd", lambda *a, **k: None,
    )
    monkeypatch.setattr(
        "state_machine.db.archive_scan.classify_plan",
        lambda *a, **k: "active",
    )
    monkeypatch.setattr(server, "_refresh_usage_report", lambda *a, **k: None)
    monkeypatch.setattr(
        server,
        "_count_unfinished_tasks",
        lambda *a, **k: {
            "total": 0,
            "pending_or_unstarted": 0,
            "failed": 0,
            "unfinished_ids": [],
        },
    )
    monkeypatch.setattr(
        server, "_run_auto_verification_loop", lambda *a, **k: None,
    )
    monkeypatch.setattr(
        server, "_settle_phase_after_verification_loop", lambda *a, **k: None,
    )

    class _FakePlanState:
        """Stands in for ``server.PlanState`` -- the name the route uses."""

        def __init__(self, plan_dir_arg):
            self.plan_dir = plan_dir_arg

        def reload(self):
            pass

        def transition_to(self, phase):
            pass

        def force_set_phase(self, phase):
            pass

    monkeypatch.setattr(server, "PlanState", _FakePlanState)

    housekeeping_started = threading.Event()
    housekeeping_release = threading.Event()

    class _SlowLogProcess(_BoundedLogPopen):
        """The real bounded-log process, with a slow log housekeeping.

        The child is really started and really reaped -- only the log
        finishing is held open, which is the part the bug is about.
        """

        def _start_guardian(self, log_sink):
            # No guardian: this test is about the parent's own timing,
            # and the guardian is a helper process that would only add
            # noise.
            return None

        def _join_pump(self):
            housekeeping_started.set()
            housekeeping_release.wait(timeout=60)

        def _stop_guardian(self):
            pass

    log_path = plan_dir / "executor.log"

    def _spawn(**_kwargs):
        sink = RotatingLogSink(log_path)
        return _SlowLogProcess([sys.executable, "-c", "pass"], log_sink=sink), log_path

    monkeypatch.setattr(server, "_spawn_executor_subprocess", _spawn)

    captured: list = []
    monkeypatch.setattr(
        server, "_run_in_plan_ctx", lambda plan_id_arg, fn: captured.append(fn),
    )

    server._execution_state.pop(plan_id, None)
    watcher_error: list = []

    def _run_watcher() -> None:
        try:
            captured[0]()
        except BaseException as exc:  # noqa: BLE001 - reported, not hidden
            watcher_error.append(exc)

    try:
        server.start_execution(
            plan_id,
            server.StartExecutionRequest(project_dir=str(project_dir)),
        )
        deadline = time.monotonic() + 10.0
        while not captured and time.monotonic() < deadline:
            time.sleep(0.01)
        assert captured, "the execution watcher never handed over"

        thread = threading.Thread(target=_run_watcher, daemon=True)
        thread.start()
        try:
            assert housekeeping_started.wait(timeout=60), (
                "the run never reached the log housekeeping -- the executor "
                "was never reaped, so there is no window to judge"
            )
            state = server._execution_state[plan_id]

            # The watchdog's own probe, at the moment the watchdog would
            # run: the process is gone and the run has not published its
            # verdict yet.
            server._lazy_check_execution(plan_id)

            assert state.get("status") == "running", (
                "the watchdog judged a run whose exit status was already "
                f"known to be dead: status={state.get('status')!r} "
                f"stop_reason={state.get('stop_reason')!r}"
            )
            assert state.get("pid") is not None, (
                "the watchdog took the pid of a run that had exited -- a "
                "settled run then answers 'no executor ever ran'"
            )
            assert state.get("executor_finished_cleanly") is True, (
                "the run never learned its executor's exit status: it is "
                "published only after the log housekeeping, so the whole "
                "housekeeping reads as 'the process died'"
            )
        finally:
            housekeeping_release.set()
            thread.join(timeout=60)
    finally:
        server._execution_state.pop(plan_id, None)

    assert not watcher_error, (
        f"the watcher raised: {watcher_error[0]!r}"
    )
