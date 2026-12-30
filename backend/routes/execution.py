"""Execution lifecycle: start / status / progress / stop / artifacts.

Extracted from ``server.py`` on 2026-09-25. See ``routes/phases.py`` for the
late-binding rule that governs every module in this package.
"""

from __future__ import annotations

from utils.atomic_io import atomic_write_json
from fastapi import APIRouter, HTTPException, Request

# The deprecation marker for the two endpoints the lifecycle facade
# replaces (see ``backend/deprecation.py``). The header rides on the
# route class; this import brings the class and the log helper.
from deprecation import (
    DeprecatedAPIRoute,
    LIFECYCLE_START_PATH,
    LIFECYCLE_STOP_PATH,
    log_deprecated_endpoint,
)

from typing import Dict, List, NamedTuple, Optional, Set, Tuple, Any, Literal, Union
from fastapi.responses import JSONResponse
from pathlib import Path
from datetime import datetime, timezone
from collections import deque
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import threading
import time

# Late binding into the application module: ``server`` owns the shared
# helpers, request models and module globals, and the suite monkeypatches
# them as ``server.<name>``. Reaching them through the module object —
# rather than importing them by value — is what keeps those patches
# effective. ``server`` seeds ``sys.modules['server']`` before importing
# this module (see the wiring at the bottom of server.py).
import server as _server

# The single place that decides whether a ``project_dir`` is usable.
# Imported by value (it has no state and no late binding to preserve):
# the route below must not have a second opinion about what a working
# directory is.
from project_dir_guard import ProjectDirInvalidError, validate_project_dir

# The process ledger is the durable record of what this backend started.
# ``record_spawn`` / ``record_exit`` are imported by value so the seam
# is explicit and a test can make the write fail on purpose; the
# identity probe reads the kernel's own answer about a pid -- pids are
# recycled, so the number alone does not identify a process, the start
# time does.
from process_identity import CREATE_TIME_TOLERANCE
from process_identity import matches as identity_matches
from process_identity import probe as probe_process_identity
from process_ledger import ProcessRecord
from process_ledger import live_records as ledger_live_records
from process_ledger import record_event as ledger_record_event
from process_ledger import record_exit as ledger_record_exit
from process_ledger import record_spawn as ledger_record_spawn
from scheduler_ownership import scheduler_holds
from process_reaper import DEFAULT_GRACE_SECONDS
from process_reaper import EVENT_IDENTITY_MISMATCH
from process_reaper import reap_plan
from task_status import EXECUTOR_TERMINAL_TASK_STATUSES

# The park's kind is decided ONCE — in the module that owns the
# decision — and written down by the writer that records the park.
# Imported by value for the same reason as the guard above: the
# disposition must not have a second opinion about what kind of park it
# is recording, and a second opinion is exactly how a hard cap ends up
# described as a window that reopens by itself.
from capacity_wait import WAIT_KIND_FIELD, quota_wait_event_data

# The reader for the log file on disk — the disk half of the status
# endpoint's ``logs`` field.  It is reached through its module object
# rather than by value, following the same late-binding rule the
# ``server`` import above follows.
import execution_log_tail

# The reset endpoint's pure logic — which fields a reset writes, what
# it cleared, what a reset request looks like.  It is imported at
# **module level** (not inside the handler) so that the module object
# is reachable as ``routes.execution._task_reset``: a negative control
# has to be able to swap the implementation out from under the route
# and watch the contract tests go red.
import task_reset as _task_reset

# The bounded writer for the plan directory's logs, and the pump that
# feeds it.  Imported by value: neither carries state a late binding
# would have to preserve, and the bound they enforce is read when the
# write happens — so a configuration change takes effect without a
# reload.
from bounded_log import RotatingLogSink, pump_stream_to_sink

# The guardian of the log pipe — the reader that is not the backend, so
# that a backend which dies does not take the executor's reader with it
# (and the executor with it).  See :mod:`log_guardian` for why the pipe
# needs one, and ``_BoundedLogPopen`` for where it is started.
from log_guardian import spawn_guardian

# The read model for "what may this plan's execution status be shown
# as".  It is pure, and it lives in ``plan_status`` — the module that
# owns "one plan, one status" — so the endpoint and the plan listing
# cannot answer differently about the same plan.
from plan_status import normalize_exec_status

# The one rendering point.  The execution answers used to read the
# ``plan_execution`` row and recompute the phase themselves, which made
# a THIRD answer about the plan's state — one that could disagree with
# the plan endpoint's and with the verification endpoint's.  Now every
# outlet renders the same snapshot through this module's
# ``render_status``.
import plan_status  # noqa: E402
# The failure review — the question a human is asked when a run ends in
# a terminal failure.  It is imported at module level and reached through
# its module object, so the route calls ``failure_review.announce_failure``
# and a test can swap the implementation out from under it.  The module
# imports neither ``server`` nor ``routes.*``, so this import cannot
# become a cycle.
import failure_review

# The plan's mode — "production" or "test" — has to reach the executor
# subprocess, which is a *different process* and cannot see the plan's
# flags.  It travels in the environment (``PDT_PLAN_MODE``).
#
# The read goes through the one reader that resolves the mode the same
# way every other reader does, so the subprocess cannot be told a
# different mode than the cost gate and the verification sub-agent see.
# A plan that says nothing reads as ``production``, and says so in the
# log — that warning belongs to the reader, not here.
from plan_state import read_plan_mode

# The reader for "which plans are working right now".  It is the same
# reader the scheduler uses, so the reset endpoint and the scheduler
# cannot answer differently about the same plan: the running set is
# derived from the database (the execution row's status and whether its
# pid is still alive), never from a service process's memory.
from plan_scheduler.facts import PlanFactsReader

# The crash scene.  These are the pure functions that build, write and
# read back the report of a run that ended badly; the route's own job
# is only to decide *when* one is owed and to say so in the plan's
# flags (see ``_finalize_executor_forensics`` below).
from crash_forensics import (
    DERIVE_EVENT_LIMIT,
    build_crash_report,
    describe_exit,
    derive_active_task_id,
    latest_crash_report,
    tail_execution_events,
    write_crash_report,
)

# The route class carries the deprecation marker on the wire: the routes
# declared ``deprecated=True`` answer with a ``Deprecation: true`` header
# (see ``backend/deprecation.py``). The other routes of this router are
# untouched — they behave exactly as they did before.
router = APIRouter(route_class=DeprecatedAPIRoute)


# ---------------------------------------------------------------------------
# The startup reconcile — the recorded pid, checked against the kernel
# ---------------------------------------------------------------------------
#
# ``plan_execution.exec_pid`` is a pid, and pids are recycled.  A row
# that says "the executor of this plan is pid 4242" is true only until
# the kernel hands 4242 to somebody else.  The old recovery asked
# ``os.kill(pid, 0)`` — "is anything running at this number?" — and
# took a yes for an answer, so a recycled pid was adopted as the
# plan's executor and later signalled with it.
#
# The ledger already holds the answer.  Every process this backend
# started was recorded with the start time and the command line the
# kernel reported, and ``process_identity.matches`` compares those
# against what the kernel says now.  Three answers, three consequences:
#
# * **match** — the executor really is ours.  It outlived the backend
#   that started it and nobody is left to own it, so it is reaped
#   (``reap_plan``) and the plan is parked as ``stopped``.  The kill
#   comes first: a half-adopted executor is worse than none.
# * **gone** — the pid names no process any more.  The exit is
#   recorded, the pid is cleared and the plan is parked as
#   ``stopped``.  This is not ``_mark_failed_dead``: the process did
#   not die unexpectedly, the run was interrupted by the restart, and
#   the plan is resumable rather than failed.
# * **mismatch** — the pid is alive but is not the process that was
#   recorded (or the ledger never recorded it at all).  Nothing is
#   signalled: "not known to be ours" is not a licence to kill.  The
#   pid is cleared, the plan is parked as ``stopped`` and the ledger
#   records an ``identity_mismatch`` event.


#: The reason written on a plan the startup reconcile parked.
STARTUP_RECONCILE_REASON = "startup_reconcile"

#: The executor was ours and was reaped.
ACTION_KILLED = "killed"

#: The pid named no process any more.
ACTION_CLEARED = "cleared"

#: The pid was alive but was not the process that was recorded.
ACTION_MISMATCH = "mismatch"

#: There was nothing to reconcile.
ACTION_SKIPPED = "skipped"

#: The executor outlived the backend, and the **scheduler** owns the
#: run: the scheduler adopts it (its own recovery re-times the slot
#: from the moment of the restart), so nothing was signalled.
ACTION_ADOPTED = "adopted"


def _restore_execution_state_from_row(
    plan_id: str, row: Dict[str, Any]
) -> Dict[str, Any]:
    """Put the row's run back into this process's in-memory registry.

    The registry (``server._execution_state``) is one process's view of
    a run; the ``plan_execution`` row is the durable record of it.  The
    registry is empty in every process that did not start the run — a
    fresh boot whose recovery scan has not walked this plan yet, another
    process serving for it, a plan whose directory the scan never saw.

    The registry is also what the liveness rule reads: the watchdog
    (``verification_loop._lazy_check_execution``) judges the in-memory
    status and probes the in-memory pid.  So a row that says
    ``running`` while its process is gone is never probed at all when
    the registry is empty — and the read reports a run that is still
    going, forever.

    Restoring the row here hands it to the standing rule instead of
    inventing a verdict for it.  The shape is the one the boot-time
    scan restores, so a plan restored here and a plan restored at boot
    are judged by the same rule and answer identically.

    The caller decides *whether* to restore: the boot scan restores
    unconditionally (the registry is empty at boot), while a status
    read restores only a gap — this process's own view of a run it is
    executing is more detailed than the row (it holds the process
    handle and the logs), and the row's *verdict* is adopted into that
    view separately.
    """
    status, stop_reason = _execution_verdict(row)
    state = {
        "status": status,
        "started_at": row.get("started_at"),
        # A terminal verdict carries its end time, and the row's own
        # stamp is that time: the row's last write IS the verdict.  So
        # a restored plan answers with the end time the verdict was
        # written with, not with a second derivation of it.
        "ended_at": _verdict_stamp(row),
        "pid": row.get("exec_pid"),
        "stop_reason": stop_reason,
        # Runtime-only, like ``sync_targets``: the row's stamp is the
        # durable copy of it.
        "verdict_persisted_at": _verdict_stamp(row),
        "project_dir": row.get("project_dir"),
        "logs": deque(maxlen=2000),
        "process": None,
    }
    _server._execution_state[plan_id] = state
    return state


def _reconcile_ownerless_executors(plan_dir: Path, plan_id: str) -> List[str]:
    """Sweep the executors the ledger knows about whose owner is gone.

    The plan row names ONE pid.  The ledger knows **every** executor
    this backend started for the plan, and after a backend restart
    the row is often the only one of them that was written down.  A
    survivor the row does not name is still a survivor: it holds the
    plan's resources, and it answers every later start with
    ``already_running``.

    Each one is checked against the record the ledger holds (start
    time, command line) before anything is signalled — a pid that
    cannot be vouched for is reported, not killed, which is the
    ``ACTION_MISMATCH`` rule the row-level reconcile already follows.

    A plan the **scheduler** holds is left alone: its run is adopted
    across a backend restart, and reaping it would take away a run
    the scheduler is about to pick up.
    """
    pids = _ownerless_executor_pids(plan_dir)
    if not pids:
        return []
    if scheduler_holds(plan_id):
        _server.logger.warning(
            "[startup_reconcile] plan=%s has %s ownerless executor(s); the "
            "scheduler holds the run, so nothing was signalled",
            plan_id, len(pids),
        )
        return [ACTION_ADOPTED]

    actions: List[str] = []
    live = ledger_live_records(plan_dir)
    for pid in pids:
        record = live.get(pid)
        identity = probe_process_identity(pid)
        if identity is None:
            # It went away between the scan and now.
            ledger_record_exit(
                plan_dir, pid, "exit",
                detail="process gone at startup reconcile",
            )
            actions.append(ACTION_CLEARED)
            continue
        if record is None or not identity_matches(
            identity,
            create_time=record.create_time,
            cmdline=record.cmdline,
        ):
            ledger_record_event(
                plan_dir,
                EVENT_IDENTITY_MISMATCH,
                terminal=False,
                pid=pid,
                role=record.role if record is not None else "executor",
                plan_id=plan_id,
                reason=STARTUP_RECONCILE_REASON,
            )
            _server.logger.warning(
                "[startup_reconcile] plan=%s executor pid=%s is not the "
                "recorded process; nothing was signalled",
                plan_id, pid,
            )
            actions.append(ACTION_MISMATCH)
            continue
        # The identity matches: this really is our executor, and
        # nobody is left to own it.
        reap_plan(plan_dir, plan_id, reason=STARTUP_RECONCILE_REASON)
        actions.append(ACTION_KILLED)
    return actions


def _recover_execution_states(plans_dir: Path) -> List[Tuple[str, str]]:
    """On startup, scan plan directories and restore execution state.

    - Read the plan_execution row from the state-machine SQLite
      (ExecutionRepository.summary) into _execution_state.
    - For a 'running' row, reconcile the recorded pid against the
      kernel (see :func:`_reconcile_exec_pid`): the identity is
      checked before a signal is sent, and the plan is parked as
      'stopped' whichever way the check comes out.
    - Corrupt / missing row → skip with a log warning.

    Returns one ``(plan_id, action)`` pair per plan that had an
    execution row.  ``action`` is :data:`ACTION_KILLED` (the executor
    was ours and was reaped), :data:`ACTION_CLEARED` (the pid named
    no process any more), :data:`ACTION_MISMATCH` (the pid was alive
    but was not the process we recorded — nothing was signalled) or
    :data:`ACTION_SKIPPED` (there was nothing to reconcile).
    """
    actions: List[Tuple[str, str]] = []
    if not plans_dir.exists():
        return actions
    # Open a single SQLite connection for the lifetime of the
    # recovery scan; the state-machine layer is the canonical source
    # of execution metadata (architecture decision point 5).
    sm = _server._open_state_machine()
    if sm is None:
        # Fresh install — no state.db yet — nothing to recover.
        return actions
    _conn, _routing_repo, execution_repo, _verification_repo, _artifact_repo = sm
    try:
        for plan_dir in plans_dir.iterdir():
            if not plan_dir.is_dir():
                continue
            plan_id = plan_dir.name
            try:
                row = execution_repo.summary(plan_id)
            except Exception:
                _server.logger.warning(
                    "Skipping execution row for plan %s (state-machine read failed)",
                    plan_id,
                    exc_info=True,
                )
                continue
            if row is None:
                continue
            status = row.get("exec_status") or "not_started"
            pid = row.get("exec_pid")
            if status == "running" and pid and not _is_own_pid(pid):
                # The executor outlived the backend.  It is reconciled
                # BEFORE the state is restored: the plan is parked as
                # 'stopped' and is never advertised as running with a
                # pid that nobody owns any more.
                #
                # The reconcile is the ledger's, not the kernel's: the
                # pid is checked against the record the plan's ledger
                # holds (start time, command line) before anything is
                # signalled, so a recycled pid is reported rather than
                # killed.  A plain ``os.kill(pid, 0)`` cannot tell the
                # two apart, which is why this path does not use one.
                action = _reconcile_exec_pid(plan_dir, plan_id, pid)
                if action in (ACTION_SKIPPED, ACTION_ADOPTED):
                    # Nothing to reconcile, or the scheduler owns the
                    # run and adopts it: the row's own verdict is the
                    # answer, and the plan keeps running with the
                    # process it was running with.
                    _restore_execution_state_from_row(plan_id, row)
                elif _shutdown_interrupted_this_run(
                    plan_dir, (row or {}).get("started_at")
                ):
                    # The checkpoint is the evidence that the *server*
                    # went down under this run: the work was interrupted,
                    # not broken.  That is a stronger statement than the
                    # reconcile can make, and it has its own parking —
                    # phase ``queued``, the phase the scheduler waits on
                    # — so the plan is picked up again instead of being
                    # stranded in a terminal phase.
                    #
                    # Without that evidence the run is parked as
                    # ``stopped`` (``_park_reconciled_plan``): the
                    # restart interrupted it, but nothing proves *how*,
                    # so nothing claims that it died unexpectedly.
                    _restore_execution_state_from_row(plan_id, row)
                    _park_shutdown_interrupted(
                        plan_id,
                        plan_dir=plan_dir,
                        execution_repo=execution_repo,
                    )
                else:
                    _park_reconciled_plan(plan_id, plan_dir, row, execution_repo)
                actions.append((plan_id, action))
            else:
                # Nothing to reconcile: the row is not running, it names no
                # pid, or it names this backend's own pid — which is never
                # a plan's executor and must never be signalled.
                #
                # The restore is the shared one: the row's verdict decides
                # the status and the stop reason, so a plan restored at
                # boot and a plan restored by a status read answer
                # identically.
                _restore_execution_state_from_row(plan_id, row)
                if status == "running" and not pid:
                    # A row that claims to be running without a pid: the
                    # pre-existing "dead without a pid" case, which the
                    # legacy marking still answers.  There is no pid to
                    # reconcile, so the reconcile is skipped — but the
                    # claim is still a claim, and it is still answered.
                    _judge_process_dead(plan_id, row)
                elif _shutdown_park_needs_phase(plan_dir, row):
                    # The parking of a run the shutdown interrupted did not
                    # finish: the row says the run was stopped by the
                    # shutdown, but the plan's phase was never written.
                    # The row is not running, so there is no reconcile to
                    # do — and without this the phase stays ``executing``
                    # for ever, and the scheduler never sees the plan
                    # again.  The parking is finished here instead.
                    _park_shutdown_interrupted(
                        plan_id,
                        plan_dir=plan_dir,
                        execution_repo=execution_repo,
                    )
                    # The parking writes the phase on a best-effort basis,
                    # and that write is the one that can be lost: the
                    # thread that parks is the last code to run before
                    # the process goes away, so it can be abandoned
                    # between the phase write and the row write.  The
                    # repair re-reads the phase and puts it back when the
                    # write did not land, so the plan does not have to
                    # wait for a later boot to be visible to the
                    # scheduler again.  A plan that is already
                    # ``queued`` — or that has moved on to a terminal
                    # phase since — is left exactly as it is.
                    _restore_parked_phase(plan_id, plan_dir)
                actions.append((plan_id, ACTION_SKIPPED))
            # The plan row names ONE pid; the ledger knows them all.
            # An executor whose owner is gone is a survivor, and the
            # survivor is swept here — it is not left to answer the
            # next start with "already running".
            for sweep_action in _reconcile_ownerless_executors(
                plan_dir, plan_id
            ):
                actions.append((plan_id, sweep_action))
    finally:
        # 2026-09-23: this connection is opened once for the whole scan
        # and must be released even if the traversal raises. Its sibling
        # _recover_verification_states used to leak one handle per plan;
        # see tests/unit/test_recovery_closes_its_connections.py.
        _server._close_state_machine(sm)
    return actions


def _restore_execution_state(
    plan_id: str,
    row: Dict[str, Any],
    *,
    status: str,
    pid: Optional[int],
    ended_at: Optional[str] = None,
    stop_reason: Optional[str] = None,
) -> None:
    """Put the recovered run state back into ``_execution_state``.

    The handle is ``None`` on purpose: the in-memory handle died with
    the backend process, and the ledger — not this dict — is what says
    which pids the plan still owns.
    """
    _server._execution_state[plan_id] = {
        "status": status,
        "started_at": row.get("started_at"),
        "ended_at": ended_at,
        "pid": pid,
        "stop_reason": (
            stop_reason if stop_reason is not None else row.get("stop_reason")
        ),
        "project_dir": row.get("project_dir"),
        "logs": deque(maxlen=2000),
        "process": None,
    }


def _is_own_pid(pid: Any) -> bool:
    """True when the pid is the backend's own pid.

    The framework never signals itself, and ``process_identity.matches``
    refuses to match our own pid — so a row pointing at it is not an
    executor to reconcile.  It is left alone rather than being declared
    a mismatch on a pid we know is not the plan's.
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    return pid == os.getpid()


def _reconcile_exec_pid(plan_dir: Path, plan_id: str, pid: int) -> str:
    """Check the recorded executor pid against the kernel, and act on it.

    Returns the action taken: :data:`ACTION_KILLED` (the identity
    matched and the process was reaped), :data:`ACTION_CLEARED` (the
    pid named no process) or :data:`ACTION_MISMATCH` (the pid was
    alive but was not the process we recorded — nothing was signalled).
    """
    identity = probe_process_identity(pid)
    if identity is None:
        # The pid names no process.  The run was interrupted by the
        # restart, not killed: record the exit so the ledger stops
        # claiming the process, and hand the plan's orphaned
        # ``in_progress`` task rows back to the scheduler.  That is the
        # same conclusion ``_mark_failed_dead`` reaches — the owner is
        # gone — reached without marking the plan failed.
        ledger_record_exit(
            plan_dir,
            pid,
            "exit",
            detail="process gone at startup reconcile",
        )
        _reap_orphaned_tasks(plan_id)
        return ACTION_CLEARED

    record = ledger_live_records(plan_dir).get(pid)

    # Does the **scheduler** own the run?  A plan the scheduler
    # admitted keeps running across a restart of the backend — the
    # scheduler's own recovery adopts it and re-times its slot from the
    # moment of the restart (``plan_scheduler.engine``'s recovery).
    # Reaping it here would take away a run the scheduler is about to
    # adopt, and the scheduler would never see it again.
    #
    # The question is asked **before** the identity is compared, and
    # that order matters.  An executor the scheduler holds is the
    # scheduler's business whatever its recorded identity says: a
    # mismatch verdict would leave the run neither reaped nor adopted,
    # and the read model would never settle -- the plan would sit in
    # ``running`` for ever, with nothing waiting on it.
    if scheduler_holds(plan_id):
        _server.logger.warning(
            "[startup_reconcile] plan=%s exec_pid=%s is held by the "
            "scheduler; nothing was signalled",
            plan_id,
            pid,
        )
        return ACTION_ADOPTED

    if record is None or not identity_matches(
        identity,
        create_time=record.create_time,
        cmdline=record.cmdline,
    ):
        # The pid is alive but it is not the process that was recorded
        # (or the ledger never recorded it at all).  Send nothing: a
        # pid that cannot be vouched for is not a pid that may be
        # killed.  The mismatch is written to the ledger so the next
        # reader can see why the pid was let go.
        ledger_record_event(
            plan_dir,
            EVENT_IDENTITY_MISMATCH,
            terminal=False,
            pid=pid,
            role=record.role if record is not None else "executor",
            plan_id=plan_id,
            reason=STARTUP_RECONCILE_REASON,
        )
        _server.logger.warning(
            "[startup_reconcile] plan=%s exec_pid=%s is not the recorded "
            "executor; nothing was signalled",
            plan_id,
            pid,
        )
        return ACTION_MISMATCH

    # The identity matches: this really is our executor.  It outlived
    # the backend that started it and nobody is left to own it, so it
    # is reaped by the ledger's own rules — children first, and the
    # identity checked again before every signal.
    reap_plan(plan_dir, plan_id, reason=STARTUP_RECONCILE_REASON)
    return ACTION_KILLED


def _server_went_down_under_this_run(
    plan_dir: Optional[Path],
    *,
    run_started_at: Any = None,
) -> bool:
    """Did the *server* go down under the run that started at *run_started_at*?

    **One predicate, one meaning.**  "Was this run interrupted by the
    server going down?" has exactly one answer, and every writer that
    has to decide what a dead executor means must be given the *same*
    answer — otherwise two writers decide the same question by two
    rules, and the run's verdict depends on which of them ran last.
    That is not a theoretical hazard: the executor watcher sees the
    executor die the moment the shutdown kills the tree, while the
    recovery scan sees it a boot later.  The watcher is the earlier
    writer, so a watcher that does not ask this question turns an
    interrupted run into a failed one before the recovery scan ever
    gets to park it.

    The predicate is one-sided on purpose (see
    :func:`shutdown_checkpoint.is_shutdown_interrupted`): it may only
    say yes to a shutdown it can prove, and "cannot prove it" means
    "the work died", never "the server went down".

    Never raises: this runs on the recovery path, where one plan's
    failure must not cost every other plan its recovery.
    """
    if plan_dir is None:
        return False
    from shutdown_checkpoint import is_shutdown_interrupted

    try:
        return bool(is_shutdown_interrupted(
            plan_dir,
            kind="execution",
            run_started_at=run_started_at,
        ))
    except Exception:  # noqa: BLE001 — an unreadable checkpoint is no evidence
        _server.logger.warning(
            "[shutdown_checkpoint] could not read the shutdown checkpoint "
            "plan=%s", getattr(plan_dir, "name", plan_dir), exc_info=True,
        )
        return False


def _shutdown_interrupted_this_run(
    plan_dir: Path, started_at: Optional[str]
) -> bool:
    """Did the *server* go down under this run?

    The reconcile can say that the executor is gone; it cannot say
    *why*.  The checkpoint the shutdown path leaves behind is the only
    evidence that says "the server went down", and it is the evidence
    the recovery has always asked for before it decides what a dead
    executor means.

    The predicate is one-sided on purpose (see
    :func:`shutdown_checkpoint.is_shutdown_interrupted`): it may only
    say yes to a shutdown it can prove, and "cannot prove it" means
    "park it as stopped", never "the server went down".

    ``started_at`` is the run's own start stamp — the row's for the
    recovery scan, the in-memory run's for the watcher.  It is what
    makes the checkpoint *fresh*: a checkpoint left over from an
    earlier run of the same plan says nothing about this one.

    Never raises: this runs on the recovery path, where one plan's
    failure must not cost every other plan its recovery.
    """
    from shutdown_checkpoint import is_shutdown_interrupted

    try:
        return bool(is_shutdown_interrupted(
            plan_dir,
            kind="execution",
            run_started_at=started_at,
        ))
    except Exception:  # noqa: BLE001 — an unreadable checkpoint is no evidence
        _server.logger.warning(
            "[shutdown_checkpoint] could not read the shutdown checkpoint "
            "plan=%s", plan_dir.name, exc_info=True,
        )
        return False


#: The phases an execution run is in while it is in flight.
#:
#: A run that the shutdown interrupted leaves its plan in one of these
#: phases; the parking writes ``queued`` over them.  A plan in any
#: other phase was not parked mid-run — it had already moved on — and
#: must not be moved back.
_IN_FLIGHT_EXECUTION_PHASES = ("executing", "waiting_for_quota")


def _shutdown_park_needs_phase(plan_dir: Path, row: Dict[str, Any]) -> bool:
    """True when a shutdown parking was cut short and the phase is still owed.

    Parking writes the row first and the plan's phase second, and the
    process that was parking may die in between: the shutdown path is
    the last code to run before the process goes away, and the executor
    it kills is what the watcher is watching.  A plan caught in that
    gap carries a row that says the run was stopped by the shutdown and
    a phase that still says the run is in flight.

    Nothing else will ever move it.  The next boot restores the row's
    verdict and finds a row that is not running — there is no reconcile
    to do, and the phase is never written.  So the recovery finishes
    the parking: the phase becomes ``queued``, the phase the scheduler
    waits on, and the plan is visible to the scheduler again.

    The verdict itself is read by the shared helper
    (:func:`_is_a_shutdown_parked_run`): the row that names the server
    is one shape — ``stopped`` with the reason ``server_shutdown`` —
    and every reader of that shape asks the same question of the same
    row, so the recovery scan and the repair cannot disagree about
    which runs the shutdown parked.

    Never raises: this runs on the recovery path, where one plan's
    failure must not cost every other plan its recovery.
    """
    row = row or {}
    if not _is_a_shutdown_parked_run(row):
        return False
    try:
        phase = _server.PlanState(plan_dir).get_current_phase()
    except Exception:  # noqa: BLE001 — an unreadable phase is no evidence
        _server.logger.warning(
            "[shutdown_checkpoint] could not read the phase of a parked plan "
            "plan=%s", plan_dir.name, exc_info=True,
        )
        return False
    return phase in _IN_FLIGHT_EXECUTION_PHASES


def _park_reconciled_plan(
    plan_id: str,
    plan_dir: Path,
    row: Dict[str, Any],
    execution_repo: Any,
) -> None:
    """Park a reconciled plan as ``stopped``.

    The row loses its pid — a stopped run has no executor — the
    in-memory state says the same thing, and the plan is moved into
    the ``stopped`` phase so that nothing reads it as live.
    """
    try:
        execution_repo.update_fields(
            plan_id,
            create_if_missing=True,
            exec_status="stopped",
            exec_pid=None,
            stop_reason=STARTUP_RECONCILE_REASON,
        )
    except Exception:  # noqa: BLE001 — the state is restored either way
        _server.logger.warning(
            "[startup_reconcile] could not persist the stopped state "
            "plan=%s", plan_id, exc_info=True,
        )
    _restore_execution_state(
        plan_id,
        row,
        status="stopped",
        pid=None,
        ended_at=datetime.now().isoformat(),
        stop_reason=STARTUP_RECONCILE_REASON,
    )
    _park_plan_in_stopped_phase(plan_id, plan_dir, skip_terminal=True)


def _reap_orphaned_tasks(plan_id: str) -> None:
    """Hand a dead plan's orphaned ``in_progress`` task rows back.

    The reclaim itself lives in
    :func:`_reap_orphaned_in_progress_tasks`, and the boot funnel used
    to reach it through ``_mark_failed_dead``.  The reconcile does not
    use that helper — the plan is parked as ``stopped``, not failed —
    so it calls the reclaim directly.  The conclusion is the same one:
    the process that owned those rows is gone.
    """
    try:
        from verification_loop import _reap_orphaned_in_progress_tasks
    except Exception:  # noqa: BLE001 — a missing helper is not a crash
        return
    try:
        _reap_orphaned_in_progress_tasks(plan_id)
    except Exception:  # noqa: BLE001 — the reclaim is best-effort
        _server.logger.warning(
            "[startup_reconcile] could not reclaim the orphaned task rows "
            "plan=%s", plan_id, exc_info=True,
        )


def _adopt_run_project_dir(
    plan_dir: Path, project_dir: Path, tasks_file: Path
) -> Optional[int]:
    """Bind a declared-nothing plan's tasks to this run's ``project_dir``.

    Contract: where work happens is the plan's
    call — ``target_project_dir`` / ``primary_project_dir`` in the PRD or
    interview constraints. When the plan declared none, the framework does
    NOT guess (no filesystem scan, no LLM router, no ``-dev`` sibling
    heuristic — see ``TasksGenerator.validate_workspace``). The path the
    operator passes here is then the only declaration in the system, so the
    run adopts it.

    Why this lives at start rather than at generation: at generation time
    the operator has not stated anything yet. ``start`` is the first and
    only moment the framework learns the working directory for a plan that
    never named one.

    Args:
        plan_dir: ``plans/<id>/`` — where the declaration is read from.
        project_dir: the resolved ``project_dir`` from the request.
        tasks_file: ``plans/<id>/tasks.json``, rewritten in place.

    Returns:
        How many tasks were re-pointed, or ``None`` when the plan DID
        declare a workspace (generation already placed every task, and this
        must not touch them).

    Never raises. This is bookkeeping, and it must not be able to turn a
    startable run into a failed one — every failure mode (unreadable plan
    doc, malformed tasks.json, read-only disk) degrades to "leave the
    tasks alone", which is the pre-existing behaviour.
    """
    try:
        from tasks_generator import declared_workspaces_for_plan

        if declared_workspaces_for_plan(plan_dir):
            return None
        if not tasks_file.exists():
            return None
        with open(tasks_file, "r", encoding="utf-8") as f:
            tasks_data = json.load(f)
        tasks = tasks_data.get("tasks") if isinstance(tasks_data, dict) else None
        if not isinstance(tasks, list):
            return None

        target = str(project_dir)
        changed = 0
        for task in tasks:
            if not isinstance(task, dict) or task.get("project_dir") == target:
                continue
            task["project_dir"] = target
            task["_workspace_reason"] = (
                "adopted from the project_dir this run was started with "
                "(the plan declared no workspace)"
            )
            changed += 1
        if changed:
            # Unique temp name — see ``task_manager.save_tasks``: a
            # fixed ``tasks.json.tmp`` races any concurrent writer.
            atomic_write_json(tasks_file, tasks_data, indent=2, reraise=True)
            _server.logger.info(
                "execution_project_dir_adopted plan=%s dir=%s tasks=%d",
                plan_dir.name, target, changed,
            )
        return changed
    except Exception:  # noqa: BLE001 — bookkeeping must never break a start
        _server.logger.exception(
            "execution_project_dir_adopt_failed plan=%s", plan_dir.name
        )
        return None


# ---------------------------------------------------------------------------
# The process ledger — the durable record of what this backend started
# ---------------------------------------------------------------------------
#
# The in-memory handle to the executor dies with the backend process.
# After a restart nothing knows which pid the plan started, and every one
# of them is an orphan nobody will ever reap. The ledger
# (``backend/process_ledger.py``) is the durable answer: a ``spawn``
# event at the moment the process starts, an ``exit`` event when it ends.
#
# Three rules govern the writing:
#
# * **A ledger failure never blocks an execution.** The ledger is
#   evidence, not a gate. A read-only plan directory or a full disk must
#   not cost the operator the run they asked for — the failure is
#   logged and the work continues.
# * **The identity is read from the kernel, not guessed.** pids are
#   recycled, so the number alone does not identify a process; the start
#   time does. ``process_identity.probe`` supplies it.
# * **The identity recorded is the *settled* one.** A process may
#   rewrite its own ``argv[0]`` a few milliseconds after it starts — on
#   macOS the framework launcher re-executes the interpreter and
#   replaces ``argv[0]`` with the resolved path. A command line read
#   *right after* the spawn is therefore not the command line the
#   kernel gives a moment later, and the strict identity comparison
#   (``process_identity.matches``) then refuses to signal a process
#   this backend started itself. See :func:`_settled_identity`.


#: The roles a spawned executor may carry.
#:
#: A closed set on purpose. The reaper decides what to do with a
#: process by its role — children first, parents last — so a role
#: nobody has agreed on would leave the reaper guessing. The refusal
#: happens *before* the spawn: a role the ledger cannot represent
#: would produce a record the reader skips, and the "a ledger failure
#: never blocks a run" rule would swallow the mistake instead of
#: naming it.
SPAWN_ROLES = ("executor", "repair_executor")


#: How long the settled-identity probe waits between two readings.
#:
#: The ``argv[0]`` rewrite lands a few milliseconds after the spawn
#: (measured at 12-18 ms on macOS with the framework build of CPython
#: 3.11), so the probe looks often enough to catch the rewrite as it
#: lands: a reading per millisecond costs the spawn path about a dozen
#: milliseconds and no more.
#:
#: The interval used to be 50 ms, and that cost was not cosmetic.  The
#: scheduler admits the plans it can in one tick, and every one of them
#: is spawned from its own request: a probe that spent a twentieth of a
#: second on each spawn spread the starts of four plans across a second
#: and a half, so the plan clock each of them runs on no longer ticked
#: together and the scheduler panel never drew the same thing twice in a
#: row.  The probe waits for the rewrite, not for a moment.
SETTLED_IDENTITY_INTERVAL = 0.001

#: How long the settled-identity probe watches a command line that has
#: not moved before it takes the reading it has.
#:
#: The window is the fallback for the platforms where the program does
#: not rewrite its command line at all: there is nothing to wait for,
#: and the first reading is the settled one.  The window is long
#: enough for the rewrite to land on a loaded machine — and the probe
#: does not pay it twice for the same program (see
#: :data:`_UNREWRITTEN_ARGV0`).
SETTLED_IDENTITY_WINDOW = 0.1

#: The programs whose command line was seen to stand still.
#:
#: A launcher that rewrites its ``argv[0]`` does so within a few
#: milliseconds of the spawn, and it does it every time.  A program
#: that keeps its command line never rewrites it.  Once a program has
#: been seen to keep its command line, the probe does not wait for it
#: again: the wait would cost every spawn and buy nothing.
_UNREWRITTEN_ARGV0: Set[str] = set()

def _settled_identity(pid: int, requested_argv0: Optional[str] = None) -> Optional[Any]:
    """The identity of ``pid`` as the kernel still describes it a moment later.

    A process may rewrite its own ``argv[0]`` shortly after it starts —
    on macOS the framework launcher re-executes the interpreter and
    replaces ``argv[0]`` with the resolved path (``process_identity``'s
    module docstring says so). The rewrite lands a few milliseconds
    after the spawn, so the command line read *right after* the spawn
    is not the command line the kernel gives a moment later — and the
    strict identity comparison (``process_identity.matches``) then
    refuses to signal a process this backend started itself. That is
    what made the startup reconcile report a mismatch and leave the
    executor alone, and what made the reaper skip it.

    The reading worth recording is the **settled** one, and there are
    two ways to recognise it:

    * the kernel's ``argv[0]`` no longer names the program that was
      asked for — the rewrite has landed, and the reading is the one
      the kernel gives from now on;
    * the command line has been standing still for
      :data:`SETTLED_IDENTITY_WINDOW` — nothing is rewriting it any
      more, which is the case on every platform where the program does
      not rewrite itself.

    This is the same rule the repository's own identity helpers use —
    see ``_stable_identity`` in
    ``tests/unit/test_process_ownership_positive_controls.py``: the
    recorded one has to be the settled one.

    The wait ends as soon as the rewrite lands, so the cost of the
    settle is the rewrite's own latency and not the window.

    Never raises: the ledger is evidence, not a gate.
    """
    identity = probe_process_identity(pid)
    if identity is None:
        return None
    cmdline = tuple(identity.cmdline or ())
    if not requested_argv0 or not cmdline:
        # There is nothing to compare the reading against: it is the
        # best evidence there is.
        return identity
    if cmdline[0] != requested_argv0:
        # The rewrite has already landed: this is the command line the
        # kernel gives from now on.
        return identity
    if requested_argv0 in _UNREWRITTEN_ARGV0:
        # This program has been seen to keep its command line: there is
        # no rewrite to wait for.
        return identity

    last = identity
    deadline = time.monotonic() + SETTLED_IDENTITY_WINDOW
    while True:
        time.sleep(SETTLED_IDENTITY_INTERVAL)
        probed = probe_process_identity(pid)
        if probed is None:
            # The process is gone.  The last reading is still the best
            # evidence there is, and the record still has to be written.
            break
        last = probed
        cmdline = tuple(probed.cmdline or ())
        if cmdline and cmdline[0] != requested_argv0:
            # The rewrite has landed: this is the command line the
            # kernel gives from now on.
            return probed
        if time.monotonic() >= deadline:
            # The command line has stood still for the whole window:
            # nothing is rewriting it, and this program will not either.
            _UNREWRITTEN_ARGV0.add(requested_argv0)
            break
    return last


def _ledger_write_spawn(
    plan_dir: Path,
    plan_id: str,
    process: subprocess.Popen,
    cmd: List[str],
    role: str,
    cwd: Path,
) -> None:
    """Write the ``spawn`` event for a process this backend just started.

    The record names the pid, the process group the process can be
    killed through, the identity the kernel still gives it (the settled
    one — see :func:`_settled_identity`), and the backend process that
    owns it.

    Never raises: the ledger is evidence, not a gate.
    """
    try:
        pid = int(getattr(process, "pid", 0) or 0)
        identity = (
            _settled_identity(pid, requested_argv0=(cmd[0] if cmd else None))
            if pid > 0
            else None
        )

        if identity is not None:
            # ``start_new_session=True`` makes the child the leader of a
            # process group of its own, so the group to signal is the
            # child's own pid. The probe confirms that rather than the
            # code assuming it.
            pgid = identity.pgid if identity.pgid else pid
            create_time = (
                identity.create_time
                if identity.create_time is not None
                else 0.0
            )
            cmdline = identity.cmdline if identity.cmdline else tuple(cmd)
            cwd_str = identity.cwd or str(cwd)
        else:
            # The kernel could not describe the process — it may have
            # exited already, or neither psutil nor ``ps`` could answer.
            # The spawn still happened, so the record is still written.
            # A zero ``create_time`` means "the start time is unknown",
            # and the identity check refuses to act on an unknown rather
            # than acting on a wrong one.
            pgid = pid
            create_time = 0.0
            cmdline = tuple(cmd)
            cwd_str = str(cwd)

        ledger_record_spawn(
            plan_dir,
            ProcessRecord(
                plan_id=plan_id,
                role=role,
                pid=pid,
                pgid=pgid,
                create_time=create_time,
                cmdline=cmdline,
                cwd=cwd_str,
                owner_pid=os.getpid(),
                owner_role="backend",
            ),
        )
        # The ledger is a file on disk that nobody watches. The log line
        # is what an operator actually sees when they ask "which pid is
        # the executor of this plan?" — and it carries the pgid, which
        # is the value a kill has to aim at.
        _server.logger.info(
            "executor_spawned plan=%s pid=%s pgid=%s role=%s",
            plan_id,
            pid,
            pgid,
            role,
        )
    except Exception:  # noqa: BLE001 — the ledger must never block a spawn
        _server.logger.warning(
            "executor_spawn_ledger_write_failed plan=%s", plan_id, exc_info=True
        )


def _ledger_write_exit(
    plan_dir: Path,
    pid: int,
    exit_code: Optional[int],
    detail: Optional[str] = None,
) -> None:
    """Write the ``exit`` event for a process that has ended.

    Never raises: the ledger is evidence, not a gate.
    """
    try:
        ledger_record_exit(
            plan_dir, pid, "exit", exit_code=exit_code, detail=detail
        )
        _server.logger.info(
            "executor_exited plan=%s pid=%s exit_code=%s",
            plan_dir.name,
            pid,
            exit_code,
        )
    except Exception:  # noqa: BLE001 — the ledger must never break a run
        _server.logger.warning(
            "executor_exit_ledger_write_failed plan_dir=%s pid=%s",
            plan_dir,
            pid,
            exc_info=True,
        )


# ---------------------------------------------------------------------------
# The crash scene — written by the parent, for a run that could not
# ---------------------------------------------------------------------------
#
# A SIGKILLed executor never gets to write anything down: the process is
# gone between one instruction and the next.  ``plan_execution.flags``
# comes back empty, ``logs/executor_*.log`` stops half way through a
# sentence, and the questions that follow ("which task was running?",
# "how long had it been up?", "was it killed or did it fail?") have no
# answer — the answer is not reconstructed from the plan afterwards,
# because the evidence was never written down.
#
# The parent is the one process that outlives the executor, so it is the
# parent that writes the fallback.  Two rules shape it:
#
# * **The executor's own report wins.**  When the executor managed to
#   write one, that report carries what only it knows (the traceback,
#   the stack) and a second file next to it would be a second, poorer
#   answer to the same question.
# * **Nothing here may fail a run.**  The caller has just watched a
#   process die; a report that cannot be written is a missing report,
#   not a second failure.  Every function below answers "I have
#   nothing" rather than raising.

#: The name pattern of a crash report, as written by
#: ``crash_forensics.write_crash_report``.
#:
#: The prefix itself lives in ``crash_forensics``; it is spelled out
#: here because the flags column has to *name* the file it points at,
#: and a report carries no path of its own — a report has to stay
#: readable on a machine that is not the one that wrote it.
_CRASH_REPORT_GLOB = "executor_crash_*.json"


def _crash_report_relpath(plan_dir: Path) -> Optional[str]:
    """The newest crash report under ``plan_dir``, as a plan-relative path.

    The path is relative to the plan directory on purpose: the flags
    column is read by other tools (the plan card, the API, a reader on
    another machine), and a path that starts with ``/Users/...`` means
    nothing to them — and leaks the layout of this machine into a row
    that is shared.

    ``None`` means there is no report to name: no directory, no
    report, or no report that could be read.
    """
    try:
        logs_dir = Path(plan_dir) / "logs"
        candidates = sorted(
            logs_dir.glob(_CRASH_REPORT_GLOB), key=lambda item: item.name
        )
    except (OSError, TypeError, ValueError):
        return None
    for candidate in reversed(candidates):
        try:
            parsed = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(parsed, dict):
            return f"logs/{candidate.name}"
    return None


def _same_pid(left: Any, right: Any) -> bool:
    """Do two pids name the same process?

    The report's pid is a number the executor wrote; the handle's pid
    is a number the parent holds.  They are compared as numbers when
    both can be read as numbers, because a pid that was written as a
    string still names the same process.
    """
    if left is None or right is None:
        return False
    try:
        return int(left) == int(right)
    except (TypeError, ValueError):
        return str(left) == str(right)


def _uptime_seconds(
    started_at: Optional[str], now: datetime
) -> Optional[float]:
    """How long the run had been going when it ended, in seconds.

    ``None`` when the start time is unknown or unreadable: "the run's
    age is unknown" and "the run's age was zero" are different
    statements, and only the first one is true when the start time is
    missing.
    """
    if not started_at:
        return None
    try:
        moment = datetime.fromisoformat(
            str(started_at).replace("Z", "+00:00")
        )
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        # A naive stamp is read as UTC — the convention the log writer
        # uses when it stamps a line.
        moment = moment.replace(tzinfo=timezone.utc)
    try:
        seconds = (now - moment).total_seconds()
    except (TypeError, ValueError):
        return None
    return seconds if seconds > 0 else 0.0


def _persist_crash_flags(
    plan_id: str,
    report: Dict[str, Any],
    *,
    plan_dir: Optional[Path] = None,
) -> None:
    """Record the crash in the plan's ``flags`` column.

    The flags column is the one place a reader of the plan — the card,
    the API, an operator with nothing but SQL — can see that the run
    ended badly and what it looked like when it did.  It was empty
    before this, and it stays empty for every run that has not
    crashed.

    The write is a **merge**, not a replacement: the keys the flags
    already had (``arch_enabled`` and its friends) are kept, and the
    crash is one more key among them.  The reason the run ended is not
    touched — that is the watcher's to write, and this path knows
    nothing about it.

    ``plan_dir`` is where the report was written.  It is optional so
    that the caller can be the one who knows; when it is not given the
    plan's own directory is resolved from the id.

    Nothing here raises.  A flag that could not be written is a
    missing flag, and a missing flag is much better than a second
    failure on the way out of a run that has already died.
    """
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.execution_repository import (
        ExecutionRepository,
        PlanNotFoundError as ExecPlanNotFoundError,
    )

    conn = None
    try:
        conn = open_db(_server._state_db_path())
        migrate(conn)
        repository = ExecutionRepository(conn)
        summary = repository.summary(plan_id) or {}
        existing = summary.get("flags")
        flags = dict(existing) if isinstance(existing, dict) else {}

        directory = plan_dir
        if directory is None:
            try:
                directory = _server._plan_dir(plan_id)
            except Exception:  # noqa: BLE001 — a missing path is not a crash
                directory = None
        relpath = (
            _crash_report_relpath(directory) if directory is not None else None
        )
        if relpath is None:
            # Nothing to name: keep whatever the row already says rather
            # than replacing a known path with nothing.
            previous = flags.get("crash")
            if isinstance(previous, dict):
                relpath = previous.get("report")

        flags["crash"] = {
            "exit_code": report.get("exit_code"),
            "signal": report.get("signal"),
            "signal_name": report.get("signal_name"),
            "killed_by": report.get("killed_by"),
            "report": relpath,
            "crashed_at": report.get("crashed_at"),
        }
        repository.update_flags(plan_id, flags)
    except ExecPlanNotFoundError:
        # No row: there is nothing to write the flags into, and no run
        # to write them for.
        _server.logger.warning(
            "crash_flags_persist_skipped plan=%s reason=plan_not_found",
            plan_id,
        )
    except Exception:  # noqa: BLE001 — a missing flag must not fail a run
        _server.logger.warning(
            "crash_flags_persist_failed plan=%s", plan_id, exc_info=True,
        )
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001 — closing must not raise either
                pass


def _clear_crash_flags(plan_id: str) -> None:
    """Take the previous round's crash out of the plan's ``flags``.

    The crash of a run lives in the plan's ``flags`` column (see
    :func:`_persist_crash_flags`).  Nothing ever took it out again, so
    a plan that crashed in one round and ran in the next carried the
    old crash through the new round — and a reader of the row could
    not tell which round the crash belonged to.

    The boundary between the rounds is the start: the new round takes
    the old crash with it.  Only the ``crash`` key is removed; the
    keys the flags already had (``arch_enabled`` and its friends) are
    kept exactly as they are, and no key is added.

    A round that has nothing to clear writes nothing at all: the
    flags are left alone rather than written back unchanged, which
    would only move the row's ``updated_at`` for no reason.

    Nothing here raises.  A crash that could not be cleared is a
    leftover flag, and a leftover flag is much better than a start
    that fails over it.
    """
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.execution_repository import (
        ExecutionRepository,
        PlanNotFoundError as ExecPlanNotFoundError,
    )

    conn = None
    try:
        conn = open_db(_server._state_db_path())
        migrate(conn)
        repository = ExecutionRepository(conn)
        summary = repository.summary(plan_id) or {}
        existing = summary.get("flags")
        flags = dict(existing) if isinstance(existing, dict) else {}
        if "crash" not in flags:
            # Nothing to clear: do not write.
            return
        flags.pop("crash")
        repository.update_flags(plan_id, flags)
    except ExecPlanNotFoundError:
        # No row: there is nothing to clear the crash from, and no run
        # to clear it for.
        _server.logger.warning(
            "crash_flags_clear_skipped plan=%s reason=plan_not_found",
            plan_id,
        )
    except Exception:  # noqa: BLE001 — a leftover flag must not fail a start
        _server.logger.warning(
            "crash_flags_clear_failed plan=%s", plan_id, exc_info=True,
        )
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001 — closing must not raise either
                pass


def _finalize_executor_forensics(
    plan_id: str,
    plan_dir: Path,
    process: Any,
    *,
    started_at: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Write down the scene of a bad end, if the executor could not.

    ``process`` is the handle the parent holds on the executor: the
    facts only the parent knows — the return code, the pid, the command
    line — are read off it.  ``started_at`` is the moment the run
    began, as the state machine wrote it.

    What happens, in order:

    * **A clean exit writes nothing.**  ``returncode == 0`` is not a
      crash: no file, no flags, nothing said about a run that ended
      well.
    * **The executor's own report is reused.**  If there is already a
      report under the plan directory and it names *this* pid, the
      executor wrote it before it died, and that report — which carries
      the traceback and the stack — is better than anything the parent
      can guess.  No second file is written.
    * **Otherwise the parent writes the fallback.**  The return code is
      turned into a description (a signal is named, not numbered), the
      tail of ``execution.log`` is copied in raw, the task that was
      running is read out of it, and the report says where it came
      from (``source='parent'``).

    A report left over from an earlier run names a different pid and is
    treated as absent — reusing it would answer "what happened to
    *this* run" with the story of the previous one.

    The report is also recorded in the plan's flags, so a reader with
    nothing but the database can find it.

    Nothing here raises.  The caller has just watched a process die.
    """
    try:
        if process is None:
            return None
        returncode = getattr(process, "returncode", None)
        if returncode is None:
            # The process has not been reaped yet: there is no end to
            # describe.
            return None
        if returncode == 0:
            return None

        existing = latest_crash_report(plan_dir)
        if isinstance(existing, dict) and _same_pid(
            existing.get("pid"), getattr(process, "pid", None)
        ):
            report = existing
        else:
            described = describe_exit(returncode)
            last_events = tail_execution_events(plan_dir)
            # The attribution reads a wider window than the report's own
            # twenty-line tail: the task this process was running may
            # have started more than twenty events before the crash, and
            # a tail that no longer reaches the ``task_started`` line
            # cannot name it at all.
            #
            # ``started_at`` is what keeps the answer honest.  The log is
            # shared by every run of the plan, so without a time bound
            # the newest line naming a task is a task an *earlier*
            # process started -- and a crash report that names it has
            # the audit blame a task that finished before this process
            # began (2026-12-27).
            active_task_id = derive_active_task_id(
                tail_execution_events(plan_dir, limit=DERIVE_EVENT_LIMIT),
                started_at=started_at,
            )
            now = datetime.now(timezone.utc)
            report = build_crash_report(
                plan_dir=plan_dir,
                plan_id=plan_id,
                pid=getattr(process, "pid", None),
                argv=list(getattr(process, "args", []) or []),
                started_at=started_at,
                crashed_at=now.isoformat(),
                uptime_seconds=_uptime_seconds(started_at, now),
                last_events=last_events,
                active_task_id=active_task_id,
                # The traceback and the stack are the executor's to
                # write; the parent has neither.
                traceback=None,
                faulthandler=None,
                source="parent",
                exit_code=described.get("exit_code"),
                signal=described.get("signal"),
                signal_name=described.get("signal_name"),
                killed_by=described.get("killed_by"),
            )
            write_crash_report(plan_dir, report)

        _persist_crash_flags(plan_id, report, plan_dir=plan_dir)
        return report
    except Exception:  # noqa: BLE001 — a missing report must not fail a run
        _server.logger.warning(
            "executor_forensics_failed plan=%s", plan_id, exc_info=True,
        )
        return None


#: The environment variable that replaces the executor's command line.
#:
#: It exists so that a deterministic stand-in can be put where the real
#: executor would run — by a test, or by an operator reproducing a run
#: by hand — without editing production code.  It is read at *spawn*
#: time and never at import time: a value frozen when the module was
#: first imported would answer a different question than the one an
#: operator setting it for one run is asking.
_EXECUTOR_CMD_ENV = "PDT_EXECUTOR_CMD"


def _route_startup_crash(
    plan_id: str,
    plan_dir: Path,
    project_dir: Path,
    report: Dict[str, Any],
) -> None:
    """Hand a crash report to the crash-analysis lane.

    The lane answers "was this the framework's fault or the plan's?",
    writes the answer down under the plan's own directory, and routes a
    framework startup crash to the framework-fix lane.

    This route does not decide any of that -- it only makes sure the
    question is asked.  Nothing here raises: a crash has already
    happened, and a second failure while analysing it is worse than an
    analysis that says nothing.  The lane logs its own failures; this
    guard covers the ones it cannot see (an import that does not
    resolve, a helper that was replaced by something that raises).
    """
    try:
        import crash_analysis

        crash_analysis.route_crash(plan_id, plan_dir, project_dir, report)
    except Exception:  # noqa: BLE001 — an analysis must not fail a run
        _server.logger.warning(
            "crash_analysis_route_failed plan=%s", plan_id, exc_info=True,
        )


def _executor_command(
    backend_dir: Path,
    project_dir: Path,
    tasks_file: Path,
    tool: Optional[str],
    extra_args: Optional[List[str]],
) -> List[str]:
    """The command line the executor is started with.

    Two paths, one envelope:

    * **The override** — ``PDT_EXECUTOR_CMD`` names the *whole*
      command.  It is split with :func:`shlex.split` and used verbatim:
      nothing is appended to it.  A stand-in for the executor is given
      the arguments it needs in the value itself, and appending the
      production arguments behind its back would hand it flags it does
      not understand.
    * **The default** — the production command line, unchanged.  A
      value that is unset, empty, or nothing but whitespace means
      "there is no override", and this path builds exactly the list it
      always built — byte for byte, because every existing run depends
      on it.

    A value that cannot be run is not caught here.  The ``OSError``
    from ``Popen`` reaches the caller, which records the run as
    failed; falling back to the real executor would be worse than
    failing, because the caller would then believe a stand-in ran when
    the production body ran instead.

    A value that is not a command line at all — an unclosed quote, say
    — fails the same way: it reaches the caller as an ``OSError``, so
    every spawn call site records the run as failed rather than
    leaving a plan half-started with an executor that never came up.
    """
    override = os.environ.get(_EXECUTOR_CMD_ENV, "")
    if override.strip():
        try:
            return shlex.split(override)
        except ValueError as exc:
            raise OSError(
                f"{_EXECUTOR_CMD_ENV} is not a valid command line: {exc}"
            ) from exc

    cmd = [
        sys.executable, "-u", str(backend_dir / "cli.py"),
        "--recover", "-w", str(project_dir),
        "--tasks-file", str(tasks_file),
    ]
    if tool:
        cmd.extend(["--tool", tool])
    if extra_args:
        cmd.extend(extra_args)
    return cmd


#: How long ``wait()`` waits for the log pump to finish after the child
#: has exited.
#:
#: The pump is a thread reading the child's pipe, and the pipe ends
#: when every process holding its write end closes it — the child, but
#: also anything the child started that inherited the pipe.  A
#: descendant that outlives the run therefore keeps the pump waiting,
#: and the run's own bookkeeping must not wait for it: the join is
#: bounded, and the log keeps whatever arrived.
#:
#: Five seconds is the same bound :mod:`bounded_subprocess` gives a
#: signalled group's pipes.
PUMP_JOIN_TIMEOUT = 5.0


class _LineStream:
    """A text stream whose ``read(n)`` hands back one line at a time.

    A text-mode ``read(n)`` does not return what has arrived — it
    blocks until ``n`` characters are there or the pipe ends.  A pump
    built on it would leave the log empty until the child had written
    64KB, which is the opposite of what the log is for: the status
    page tails it while the run is going.

    The newline is the unit the executor's own output already uses, so
    reading a line at a time costs nothing and keeps the log live.
    """

    def __init__(self, stream: Any) -> None:
        self._stream = stream

    def read(self, size: int = -1) -> str:
        """The next line, or ``""`` once the stream has ended."""
        return self._stream.readline()


#: The stdlib's ``subprocess.Popen``, captured at import time.
#:
#: Python binds a base class when the class statement runs, so a class
#: written as ``class _BoundedLogPopen(subprocess.Popen)`` keeps the
#: class that was there when this module was imported — whatever
#: replaces ``subprocess.Popen`` afterwards does not reach it.  That is
#: the right behaviour for *inheriting* (a stand-in is not a class this
#: could derive from), but it is also why the spawn cannot be the class
#: itself: a stand-in installed later — a test that wants to intercept
#: the spawn, a host that injects its own — would be bypassed, and the
#: executor would really start.  So the snapshot is taken explicitly
#: here, and the module-level :func:`Popen` below decides, at call
#: time, which of the two applies.
_STDLIB_POPEN = subprocess.Popen


class _BoundedLogPopen(_STDLIB_POPEN):
    """A ``Popen`` whose output is pumped into a bounded, rotating log.

    What it is for
    --------------
    The executor's stdout used to be redirected straight into a file in
    the plan directory.  That made the 64KB pipe deadlock impossible —
    and it made the log unbounded, because a file nobody rotates grows
    until the disk says stop.  One long run grew a single
    ``repair_*.log`` past gigabytes.

    Redirecting into a *bounded* writer means the child cannot write
    into the file itself: that writer opens, appends and closes on
    every write, so a rotation cannot leave the child writing into the
    copy it just rotated aside.  The child's bytes therefore have to
    come through a pipe, and somebody has to drain that pipe — which
    is what this class is.

    The contract
    ------------
    * **The pipe is always drained.**  A child blocked writing into a
      pipe nobody reads never finishes, so the pump reads until EOF
      whatever happens to the log.
    * **The pipe is always drained by somebody.**  The pump is this
      process's, and this process can die — a ``kill -9`` of the backend
      closes the pipe's read end, and the executor's next write then
      fails with ``EPIPE``, which kills an executor that writes a
      heartbeat every hundred milliseconds.  So the pipe has a reader
      that is not this process: the :mod:`log_guardian` guardian, which
      holds the read end open and takes the draining over when this
      process is gone.
    * **The pump is joined by ``wait()``.**  When ``wait()`` returns,
      the log holds everything the child wrote: a reader that takes
      the tail gets the tail, not a half-written file.
    * **The join is bounded.**  A descendant that inherited the pipe
      can keep it open after the child is gone; ``wait()`` waits for
      the child, then for the pump, but only for so long.
    * **A timeout is a timeout.**  ``wait(timeout)`` that expires
      raises ``TimeoutExpired`` and does *not* join the pump: the
      child is still running, so its output is still coming.
    * **A spawn that fails leaves nothing open.**  The sink is closed
      and the error is re-raised as it was.
    """

    def __init__(self, *args: Any, log_sink: Any, **kwargs: Any) -> None:
        """Start the child with its output on a pipe, and start the pump.

        ``stdout``, ``stderr`` and the text settings are forced: the
        pump reads text, and both streams go to the same log exactly
        as they went to the same file before.
        """
        kwargs["stdout"] = subprocess.PIPE
        kwargs["stderr"] = subprocess.STDOUT
        kwargs["text"] = True
        kwargs["encoding"] = "utf-8"
        kwargs["errors"] = "replace"
        # The default (-1), not 0: the parent side of the pipe is
        # buffered, so a read hands back what has arrived instead of
        # waiting for a full buffer.
        kwargs["bufsize"] = -1
        try:
            super().__init__(*args, **kwargs)
        except BaseException:
            # The sink was opened before the child was: a spawn that
            # fails must not leave it open, and the error the caller
            # sees must be the one that actually happened.
            try:
                log_sink.close()
            except Exception:
                pass
            raise
        self._log_sink = log_sink
        self._pump_thread = threading.Thread(
            target=self._pump_log,
            name="pdt_log_pump",
            daemon=True,
        )
        self._pump_thread.start()
        self._guardian = self._start_guardian(log_sink)

    def _start_guardian(self, log_sink: Any) -> Any:
        """Start the guardian of the pipe — the reader that outlives us.

        The pipe has one reader: this process.  A backend that is
        killed takes its reader with it, and the executor's next write
        into the pipe fails with ``EPIPE`` — which kills an executor
        that writes a heartbeat every hundred milliseconds.  The
        guardian holds the read end open, so the pipe never breaks, and
        takes the draining over when this process is gone.

        A guardian that cannot be started is not a failure: the run
        goes on exactly as it would have without one.
        """
        try:
            stdout = self.stdout
            fileno = stdout.fileno() if stdout is not None else None
            path = getattr(log_sink, "path", None)
            if fileno is None or path is None:
                return None
            max_bytes = getattr(log_sink, "max_bytes", None)
            return spawn_guardian(
                log_fd=int(fileno),
                log_path=Path(path),
                backend_dir=_server._BACKEND_DIR,
                max_bytes=int(max_bytes) if max_bytes else None,
                child_pid=int(self.pid),
            )
        except Exception:  # noqa: BLE001 - the guardian is a protection, not a gate
            return None

    def _pump_log(self) -> None:
        """Copy the child's output into the sink until the pipe ends."""
        try:
            pump_stream_to_sink(_LineStream(self.stdout), self._log_sink)
        except Exception:  # noqa: BLE001 - the pump must not end the run
            pass
        finally:
            self._close_sink()
            self._release_guardian_reader()

    def _release_guardian_reader(self) -> None:
        """The pump is over: the backend is no longer the reader.

        The guardian takes the pipe over from here — it is the only
        reader left, and a pipe nobody drains is a pipe the executor
        blocks on forever.  The backend's death does the same thing by
        itself (the kernel closes its descriptors); this is the same
        statement for the case where the backend is alive but has
        stopped reading.

        The guardian object is kept: the run still has to be able to
        stop it when it ends.
        """
        guardian = getattr(self, "_guardian", None)
        if guardian is None:
            return
        try:
            guardian.release_reader()
        except Exception:  # noqa: BLE001 - a protection, not a gate
            pass

    def _close_sink(self) -> None:
        """Flush and close the sink — the log is complete once this ends."""
        _close_log_sink(self._log_sink)

    def wait(self, timeout: Optional[float] = None) -> int:
        """Wait for the child, then for the log to be complete."""
        try:
            returncode = super().wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            # The child is still running, so its output is still
            # coming: joining the pump now would wait for a pipe that
            # is still being written to.  The guardian stays too — the
            # child is still writing into the pipe.
            raise
        self._join_pump()
        self._stop_guardian()
        return returncode

    def _stop_guardian(self) -> None:
        """The run is over: the guardian has nothing left to guard.

        The guardian is a helper for the run, not a process of its own
        to keep: it goes away with the run.  Stopping it is best-effort
        — a guardian that cannot be stopped is residue, and it must not
        turn a finished run into a failure.
        """
        guardian = getattr(self, "_guardian", None)
        self._guardian = None
        if guardian is None:
            return
        try:
            guardian.stop()
        except Exception:  # noqa: BLE001 - residue, not a failure
            pass

    def _join_pump(self) -> None:
        """Wait for the pump to finish — but never for ever."""
        self._pump_thread.join(PUMP_JOIN_TIMEOUT)


def _close_log_sink(sink: Any) -> None:
    """Flush and close a log sink — the log is complete once this ends.

    Best-effort: a sink that cannot be closed must not mask the error
    that is being reported — the error the caller cares about is the
    one that actually happened, not the one a cleanup raised.
    """
    for name in ("flush", "close"):
        close = getattr(sink, name, None)
        if close is None:
            continue
        try:
            close()
        except Exception:
            pass


# The executor's spawn, under the name the spawn site uses.
#
# ``_BoundedLogPopen`` *is* a ``subprocess.Popen``; it only adds the
# pump and the bounded writer behind it.  The name keeps the spawn site
# reading like every other ``Popen`` call, and keeps the static gate
# that proves "the executor is started in exactly one place" able to
# find the spawn it looks for — that gate looks the construction up by
# name.
#
# 2026-11-10: the name is a *function* now, not the class itself.  The
# class cannot be the spawn site on its own: it is bound to the
# stdlib's ``Popen`` at import time, so it would start the executor
# even where something had replaced ``subprocess.Popen`` — and the
# replacement is how a test intercepts the spawn.  The function below
# looks the class up at call time instead, and the static gate still
# finds the one construction it looks for by name.
def Popen(*args: Any, log_sink: Any, **kwargs: Any) -> Any:
    """Start the executor, pumping its output into ``log_sink``.

    The lookup of ``subprocess.Popen`` happens here, when the child is
    started — not when this module was imported.  That is what keeps
    the seam effective: a test replaces ``subprocess.Popen`` to
    intercept the spawn, and the replacement has to be the one that is
    used.  A spawn bound to the class at import time would ignore the
    replacement and start the real executor — the quietest way for a
    test to stop testing what it says it tests.

    Two paths, decided by that lookup:

    * **Nobody replaced it** — the production case.  The child is
      started through :class:`_BoundedLogPopen`, so its output goes
      through the bounded, rotating log, and ``wait()`` still joins
      the pump before it returns.
    * **Somebody replaced it** — a test intercepting the spawn, or a
      host injecting its own process class.  The stand-in *is* the
      spawn then: it is called with the arguments the caller gave
      (plus the envelope below), and whatever it returns is the
      process the caller gets.

    The stand-in is handed the envelope the executor has always been
    launched with — its stdout is the log file, its stderr goes to
    the same file, and it is unbuffered.  That envelope is a contract
    rather than an implementation detail: the status route reads the
    log, the stop path signals the process group, and the executor
    resolves its own imports from the working directory.  A stand-in
    handed a different envelope is not being handed the same spawn.

    The error of a spawn that fails is the one that actually happened:
    the stand-in's own exception, unchanged.
    """
    current = subprocess.Popen
    if current is _STDLIB_POPEN:
        return _BoundedLogPopen(*args, log_sink=log_sink, **kwargs)

    # A stand-in is installed: it owns the spawn.  The sink is closed
    # first — the stand-in knows nothing about a bounded writer, and
    # nothing else would close it.
    _close_log_sink(log_sink)

    # The log file is opened for the stand-in's stdout.  It is opened
    # for appending: the live log was truncated when the run started,
    # and truncating it again would throw away what is already there.
    log_file = open(str(log_sink.path), "a", encoding="utf-8")
    try:
        # Line buffering, so a reader that tails the log sees the
        # child's output as it arrives.
        log_file.reconfigure(line_buffering=True)
    except Exception:
        pass

    call_kwargs = dict(kwargs)
    call_kwargs.setdefault("stdout", log_file)
    call_kwargs.setdefault("stderr", subprocess.STDOUT)
    call_kwargs.setdefault("bufsize", 0)
    try:
        return current(*args, **call_kwargs)
    finally:
        # The child has its own copy of the descriptor, so the parent's
        # copy is closed either way — the spawn succeeded, or it
        # raised, and the error the caller sees is the stand-in's own.
        try:
            log_file.close()
        except Exception:
            pass


def _spawn_executor_subprocess(
    plan_id: str,
    backend_dir: Path,
    project_dir: Path,
    tasks_file: Path,
    tool: Optional[str],
    extra_args: Optional[List[str]] = None,
    log_path: Optional[Path] = None,
    extra_env: Optional[Dict[str, str]] = None,
    role: str = "executor",
) -> Tuple[subprocess.Popen, Path]:
    """Spawn ``cli.py --recover`` as a subprocess with stdout drained to
    a log file. Returns ``(process, log_path)``.

    2026-09-06:

    Both ``start_execution`` (server.py:5258) and the previous
    ``_run_repair_execution`` (server.py:4483) called
    ``subprocess.Popen(stdout=subprocess.PIPE, ...)`` and then either
    drained the pipe via a background ``for line in process.stdout``
    loop (start_execution) or NOT at all (_run_repair_execution).
    The drain pattern is the working one — without it the OS pipe
    buffer fills (64KB on macOS) and the subprocess blocks forever
    on its next ``write()``, making ``process.wait()`` hang. R1-5
    (a full ``pytest backend/tests/ -q`` run) was the first task to
    exceed 64KB of stdout, and the repair subprocess hung silently
    for 24 hours until an operator noticed the task_progress row
    was stuck in ``in_progress``.

    A comparable Go implementation uses
    ``cmd.WaitDelay = 3 * time.Second`` plus a parallel read loop
    to ensure the I/O goroutine never blocks longer than the wait.
    The Python equivalent: redirect stdout to a file (no pipe
    capacity limit at all) and append lines as they arrive. The
    subprocess can't deadlock regardless of how much it writes, and
    ``process.wait()`` returns as soon as the child exits.

    Both ``start_execution`` (HTTP request path) and
    ``_run_repair_execution`` (verification auto-loop path) now go
    through this helper so they share one spawn pattern, one
    drain strategy, and one log-file naming convention.

    2026-10-27:

    The command line comes from :func:`_executor_command`, which
    honours the ``PDT_EXECUTOR_CMD`` environment variable: when it is
    set, it names the whole command and replaces the production one
    verbatim (see that function for the full contract).  The override
    changes *what* runs and nothing else — the working directory, the
    session, the log file and the environment below are the same on
    both paths.

    2026-10-31:

    The log is bounded.  Redirecting the child's stdout straight into
    a file made the pipe deadlock impossible, but it also made the log
    unbounded: ``logs/repair_*.log`` and ``logs/executor_*.log`` were
    bare files, and one long run grew one of them past gigabytes.

    The fix cannot be "rotate the file the child writes into": a
    writer that holds its handle open keeps writing into the copy it
    just rotated aside.  So the child's bytes come through a pipe
    again — a pipe that is *drained*, by the pump in
    :class:`_BoundedLogPopen`, into the bounded writer of
    :mod:`bounded_log`.  The deadlock the pipe used to risk is
    prevented the way it is prevented everywhere else: somebody is
    always reading, and a chunk that cannot be written is dropped
    rather than allowed to stop the drain.

    What the callers see does not move: the same ``(process, log_path)``
    pair, the same path, and a log that is complete when ``wait()``
    returns.

    Args:
        plan_id: identifies the plan — used for log file naming and
            the ``PDT_PLAN_ID`` env var that the executor reads.
        backend_dir: path to ``backend/`` (parent of cli.py).
        project_dir: forwarded as ``-w`` to cli.py — made absolute first,
            because the child's working directory is ``backend_dir``.
        tasks_file: forwarded as ``--tasks-file`` to cli.py — made
            absolute first, for the same reason.
        tool: optional ``--tool <claude|...>`` arg.
        extra_args: extra CLI args appended before spawn (e.g.
            ``["--verification-tasks", str(...)]`` from the repair
            path).  Neither is appended to an overridden command.
        log_path: where to write subprocess stdout+stderr. Defaults
            to ``plan_dir/logs/executor_<timestamp>.log`` so the
            existing log rotation convention is preserved. Parent
            directories are created automatically.
        extra_env: extra env vars to merge into the subprocess env
            (PYTHONUNBUFFERED=1, PDT_PLAN_ID and PDT_PLAN_MODE are always
            set; ``extra_env`` is merged last, so it can override the
            mode).
        role: the role the process is recorded under in the process
            ledger. Defaults to ``"executor"``; the reaper decides what
            to do with a process by its role, so a caller that starts a
            different kind of process says so here. Only the roles in
            :data:`SPAWN_ROLES` are accepted — anything else raises
            ``ValueError`` before a process is started.

    Returns:
        ``(process, log_path)`` so the caller can decide whether to
        block on ``process.wait()`` (synchronous repair flow) or
        thread-drain it (HTTP execution flow).

    Raises:
        ValueError: the ``role`` is not one of :data:`SPAWN_ROLES`.
            Raised *before* the spawn, so a refused role never leaves a
            process behind.
    """
    if role not in SPAWN_ROLES:
        raise ValueError(
            "unknown spawn role %r (expected one of: %s)"
            % (role, ", ".join(SPAWN_ROLES))
        )

    plan_dir = _server._plan_dir(plan_id)

    if log_path is None:
        log_dir = plan_dir / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"executor_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"

    # The child's working directory is ``backend_dir`` — the plan's tree
    # is not under it. So every path handed to the child is made
    # absolute *here*, where the backend's own view of it still holds:
    # a relative ``--tasks-file`` would be resolved by the child
    # against ``backend/``, and the executor would look for a plan that
    # is not there, find no tasks, and exit successfully having done
    # nothing (2026-10-31 — the backend read that as "the run
    # finished", and had no process tree to kill).
    tasks_file_arg = Path(tasks_file).expanduser().resolve()
    project_dir_arg = Path(project_dir).expanduser().resolve()

    # The command line is built by the one helper that knows about the
    # ``PDT_EXECUTOR_CMD`` override — the default path it builds is the
    # production command line, unchanged — and the paths handed to it
    # are the absolute ones above.
    cmd = _executor_command(
        backend_dir=backend_dir,
        project_dir=project_dir_arg,
        tasks_file=tasks_file_arg,
        tool=tool,
        extra_args=extra_args,
    )

    env = {**os.environ, "PYTHONUNBUFFERED": "1", "PDT_PLAN_ID": plan_id}
    venv_bin = str(backend_dir / ".venv" / "bin")
    if os.path.isdir(venv_bin):
        env["PATH"] = venv_bin + ":" + env.get("PATH", "")

    # 2026-11-18: the plan's mode travels to the child in the
    # environment.  The child is a different process — it cannot see
    # the plan's flags — so "the plan said test" and "the executor ran
    # as if it were production" must not both be true.  A plan that
    # says nothing reads as ``production`` (the mode that must be safe
    # to assume); the warning for that belongs to ``read_plan_mode``.
    #
    # The read is a *read*: it never writes the plan's state, and it
    # never writes another env key.  A read that fails outright must
    # not cost the plan its execution, so the fallback is the same
    # ``production`` the reader itself would answer — and it is said
    # out loud rather than swallowed.
    try:
        env["PDT_PLAN_MODE"] = read_plan_mode(plan_dir)
    except Exception:  # noqa: BLE001 — a mode is metadata, not a gate
        env["PDT_PLAN_MODE"] = "production"
        _server.logger.warning(
            "executor_plan_mode_read_failed plan=%s", plan_id, exc_info=True
        )

    # ``extra_env`` is merged last, so a caller that knows more about
    # the run than the plan's flag does can override the mode.
    if extra_env:
        env.update(extra_env)

    log_path.parent.mkdir(parents=True, exist_ok=True)

    # The live log exists before the child starts, and starts empty: a
    # reader that asks for the log of a run that has not written
    # anything yet must find a file, not a missing path.  The pump
    # appends to it from here on.
    log_path.write_bytes(b"")

    sink = RotatingLogSink(log_path)

    # stdout/stderr → a pipe the pump drains (not straight into the
    # file) — the child cannot write into a file a rotation would move
    # out from under it, and the drain is what keeps the 64KB
    # pipe-buffer deadlock that hung R1-5 for 24h impossible.  The
    # pump writes line by line, so tail -f still sees output in real
    # time.
    process = Popen(
        cmd,
        log_sink=sink,
        cwd=str(backend_dir),
        env=env,
        start_new_session=True,
    )
    # 2026-10-30: the ledger write comes *after* the spawn. A record may
    # only name a pid that actually exists, so a spawn that failed leaves
    # no record — there is no process to own. ``start_new_session=True``
    # above is what makes the child the leader of its own process group,
    # and that group is what the record's ``pgid`` points at.
    _ledger_write_spawn(plan_dir, plan_id, process, cmd, role, backend_dir)
    return process, log_path


# ---------------------------------------------------------------------------
# The resume point — a paused execution continued
# ---------------------------------------------------------------------------
#
# A stop is a pause: it leaves a checkpoint on disk (see ``pause_state``
# and ``_stop_running_execution``). The start is the other half — the
# one that *continues* the paused work instead of re-running it from
# scratch.
#
# Three things follow from the checkpoint being the record of an
# interruption:
#
# * **The project directory comes from the checkpoint.** The operator
#   stopped a run that was working in a particular tree; a resume that
#   ran somewhere else would continue a task in a directory it was
#   never written for. So the checkpoint wins over the request body,
#   and a start *without* a checkpoint still has to name the directory
#   (the 2026-07-16 audit guard).
# * **Only the tasks that can continue in their session do.** A task
#   the interruption invalidated (``full_rerun``) is re-run whole, and
#   handing the executor its old session id would resume a
#   conversation that can no longer be trusted.
# * **The checkpoint is retired only once the work actually started.**
#   A spawn that failed continued nothing, so the interruption is
#   still the truth about what was interrupted.

#: The variable the executor reads the session mapping under
#: (``agent.RESUME_SESSIONS_ENV``). Spelled out here so the route does
#: not have to import the executor module to name one variable.
_RESUME_SESSIONS_ENV = "PDT_RESUME_SESSIONS"

#: The two ways a checkpointed task can be continued.
_RESUME_SESSION = "session_resume"
_RESUME_FULL_RERUN = "full_rerun"


def _read_execution_checkpoint(plan_dir: Path) -> Optional[Dict[str, Any]]:
    """The plan's pause checkpoint, when it is an *execution* one.

    ``pause_state`` owns the file's shape; this reader only answers the
    question the start endpoint asks: "is there an interrupted execution
    that this start should continue?".

    A checkpoint of another kind — an interrupted *verification* round —
    is not ours. It belongs to a different resume and must survive
    untouched.

    A checkpoint with no ``kind`` at all is treated as an execution one:
    that is the kind the execution stop has always written, and a
    resume that refused to honour it would strand the very plan it was
    written for.
    """
    try:
        from pause_state import read_pause_checkpoint

        checkpoint = read_pause_checkpoint(plan_dir)
    except Exception:  # noqa: BLE001 — an unreadable checkpoint is "no checkpoint"
        return None
    if not isinstance(checkpoint, dict):
        return None
    kind = checkpoint.get("kind")
    if kind and kind != "execution":
        return None
    return checkpoint


def _resume_entry_decision(entry: Dict[str, Any]) -> Dict[str, Any]:
    """How one interrupted task continues, and why.

    A checkpoint written before the ``strategy`` field existed carries
    no strategy: a session id is then the only evidence that there is
    something to re-open, and without one the task runs again from the
    beginning. The same fallback covers the reason, so a decision is
    never reported without one.
    """
    raw_session = entry.get("session_id")
    session_id = (
        raw_session if isinstance(raw_session, str) and raw_session else None
    )

    strategy = entry.get("strategy")
    if strategy not in (_RESUME_SESSION, _RESUME_FULL_RERUN):
        strategy = _RESUME_SESSION if session_id else _RESUME_FULL_RERUN

    reason = entry.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        reason = "session_id_available" if session_id else "no_session_id"

    raw_task_id = entry.get("task_id")
    task_id = str(raw_task_id) if raw_task_id is not None else ""

    return {"task_id": task_id, "strategy": strategy, "reason": reason}


def _resolve_resume_plan(
    checkpoint: Dict[str, Any],
) -> Tuple[str, List[Dict[str, Any]], Dict[str, str]]:
    """The strategy, the per-task plan, and the session mapping.

    Returns ``(resume_strategy, resume_plan, sessions)``:

    * ``resume_strategy`` — ``"session_resume"`` when every interrupted
      task continues in its own session, ``"full_rerun"`` when none of
      them can, ``"mixed"`` when the two are mixed;
    * ``resume_plan`` — one decision per interrupted task: the task id,
      the strategy, and the reason;
    * ``sessions`` — the task id → session id mapping for the tasks
      that continue *in* a session. A ``full_rerun`` task is
      deliberately absent: the executor re-runs it from the beginning,
      and handing it a session id would resume a conversation the
      interruption invalidated.
    """
    plan: List[Dict[str, Any]] = []
    sessions: Dict[str, str] = {}

    for entry in checkpoint.get("interrupted_tasks") or []:
        if not isinstance(entry, dict):
            continue
        decision = _resume_entry_decision(entry)
        plan.append(decision)
        if decision["strategy"] != _RESUME_SESSION:
            continue
        session_id = entry.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            continue
        if decision["task_id"]:
            sessions[decision["task_id"]] = session_id

    strategies = {decision["strategy"] for decision in plan}
    if _RESUME_SESSION in strategies and _RESUME_FULL_RERUN in strategies:
        overall = "mixed"
    elif _RESUME_SESSION in strategies:
        overall = _RESUME_SESSION
    else:
        overall = _RESUME_FULL_RERUN
    return overall, plan, sessions


def _resume_env(sessions: Dict[str, str]) -> Dict[str, str]:
    """The environment the executor needs to continue in its sessions.

    ``PDT_RESUME_SESSIONS`` carries a JSON object of task id → session
    id. Only the tasks that continue *in* a session are in it — see
    :func:`_resolve_resume_plan`.
    """
    return {_RESUME_SESSIONS_ENV: json.dumps(sessions)}


def _consume_execution_checkpoint(plan_dir: Path) -> None:
    """Retire the execution checkpoint this start has honoured.

    Called only *after* the executor has been spawned: a start that
    could not spawn continued nothing, and the resume point must
    survive it — otherwise the interruption is lost and the plan can
    only be re-run from scratch.

    Only an execution checkpoint is consumed. A checkpoint of another
    kind belongs to a different resume and must not be deleted here.
    """
    try:
        from pause_state import consume_pause_checkpoint, read_pause_checkpoint

        checkpoint = read_pause_checkpoint(plan_dir)
        if not isinstance(checkpoint, dict):
            return
        kind = checkpoint.get("kind")
        if kind and kind != "execution":
            return
        consume_pause_checkpoint(plan_dir)
    except Exception:  # noqa: BLE001 — a checkpoint we cannot retire is not fatal
        _server.logger.warning(
            "execution_start: could not consume the execution checkpoint — "
            "it stays on disk and may be consumed again",
        )


#: 2026-10-24 — the marker the executor leaves in the top level of
#: ``tasks.json`` when a run parks because every provider had no
#: capacity left (written by ``agent._stop_reason_for_quota_wait``).
#:
#: A plan carrying this marker has NOT failed: its tasks are still
#: eligible for another dispatch, which is the whole point of the
#: marker.  The disposition for such a run is therefore "parked", not
#: "failed" and not "skipped".
_QUOTA_WAIT_STOP_REASON = "waiting_for_quota"

#: The verdict a process death gets.  It is written to the row, so it
#: is the reason every later reader sees — a restart included.
_CRASH_STOP_REASON = "process_died_unexpectedly"

def _crash_stop_reason(returncode: int) -> str:
    """The reason a run ended, carrying the number that ended it.

    ``non_zero_exit`` and ``process_died_unexpectedly`` are both true
    and both useless: an operator reading the row cannot tell exit 1
    from exit 7, and cannot tell a SIGKILL from a SIGTERM — the two
    crashes that need opposite responses look identical in the column.
    The reason has to carry the fact that ended the run.

    * a positive code is the executor's own exit code —
      ``non_zero_exit:7``;
    * a negative code is a signal death (the kernel reports a signal
      as ``-signum``) — ``signal:9``;
    * a zero carries no number at all, so the reason it always had
      stands: the run died and nobody can say how.

    One place decides the wording, so the watcher and anything that
    reads a row cannot answer the same death differently.
    """
    if returncode > 0:
        return f"non_zero_exit:{returncode}"
    if returncode < 0:
        return f"signal:{abs(returncode)}"
    return _CRASH_STOP_REASON


#: The prefix of the reason a death by signal gets.  A signal death
#: is a crash: the process is gone, and the number that killed it is
#: part of the reason.
_SIGNAL_STOP_REASON_PREFIX = "signal:"


def _is_crash_verdict(stop_reason: Optional[str]) -> bool:
    """Does this reason say the *process* is gone?

    A crash is not a verdict about the run — it is a verdict about the
    process: the executor died, so the pid it left behind belongs to a
    process that no longer exists, and every "is this execution alive?"
    reader believes a pid means alive.  Two reasons say that:

    * the plain crash (``process_died_unexpectedly``) — a death that
      carries no number at all;
    * a death by signal (``signal:9``) — the same death, with the
      signal that caused it named.

    An exit code is NOT one of them.  ``non_zero_exit:7`` is the
    executor's own verdict: the process said so before it exited, so
    the pid stays a fact about the run ("this plan was executed by
    that process").  That is what it was before the reason carried the
    number, and it stays that way.

    The wording of a reason is therefore not free: a reader that
    judges a crash by its spelling has to ask this question, not
    compare against one literal.  A reason that *is* a crash but does
    not match the literal would leave a dead pid on the record, and a
    lost verdict would never be healed.
    """
    if not stop_reason:
        return False
    if stop_reason == _CRASH_STOP_REASON:
        return True
    return stop_reason.startswith(_SIGNAL_STOP_REASON_PREFIX)


#: The execution statuses that mean the run is over.  A run that is
#: over has an end time; a parked run (``waiting_for_quota``) and a
#: live one have not ended yet.  The same set the repository uses to
#: decide that a pid has to go back to NULL.
_TERMINAL_EXEC_STATUSES = frozenset({"completed", "failed", "stopped"})

#: The provenance of a status answer: where the answer was read from.
#: ``state_db`` means it was assembled from the durable
#: ``plan_execution`` row; ``default`` means the library really holds
#: no row for this plan and the answer is the empty default.
#:
#: The field exists because the two answers used to look alike.  A
#: reader that got ``status=not_started`` with every other field null
#: could not tell "this plan never ran" from "this process knows
#: nothing about this plan" — and the second one is what a run that
#: was dying looked like.  The answer now certifies itself.
STATUS_DATA_SOURCE_STATE_DB = "state_db"
STATUS_DATA_SOURCE_DEFAULT = "default"

#: The fields the provenance of a status read carries.
#:
#: The block answers one question — **which database answered, and which
#: row did it find** — and it answers it in facts rather than in a word:
#: the database by path (so a reader knows WHICH file) and by inode (so
#: a reader knows it is not a different file wearing the same name), the
#: moment the read opened it, the row it found (by rowid and by the
#: row's own stamp), and the verdict of the integrity check that ran
#: before the row was trusted.
#:
#: It exists because the answer's own wording cannot say it.  A reader
#: that got ``status=not_started`` with every other field null could
#: not tell "this plan never ran" from "this instance cannot see the
#: plan" — and the second one is what a dying run used to look like.
#: A round that restarts the service inside the round is exactly where
#: the two come apart: two instances can read two different snapshots of
#: the same file and answer the same question differently.
STATUS_SOURCE_FIELDS = (
    "kind",
    "state_db_path",
    "state_db_inode",
    "opened_at",
    "row_updated_at",
    "rowid",
    "integrity",
)

#: The three states the library this instance reads can be in.
#:
#: * ``absent`` — there is no state database at all.  Nothing was ever
#:   recorded by this instance, so the empty answer is the honest one.
#: * ``unreadable`` — there is one and it could not be read.  This
#:   instance cannot confirm anything, so it refuses rather than
#:   answering.
#: * ``readable`` — it was read, and what it holds is what the answer
#:   is made of.
LIBRARY_ABSENT = "absent"
LIBRARY_UNREADABLE = "unreadable"
LIBRARY_READABLE = "readable"

#: The refusal's ``detail``.  It says what happened, not what the plan
#: is: the caller is being told that this instance cannot answer, not
#: that the plan never ran.
STATUS_REFUSAL_DETAIL = "the execution state of this plan could not be read"


class _ExecutionRead(NamedTuple):
    """What one read of the durable state found — and where it read it.

    ``row`` is the plan's ``plan_execution`` row (``None`` when the
    library holds none), ``source`` is the provenance block, ``library``
    is the state of the database the read tried to use, ``known`` says
    whether the library holds a row of its own for this plan, and
    ``populated`` says whether the library holds rows of its own at all.

    ``phase`` is the plan's WORKFLOW phase (``plan_routing.current_phase``),
    read on the same connection and the same snapshot as the row.  It is
    the other half of the answer: the row says how the LAST run ended, the
    phase says where the plan IS.  A reader that shows the row's verdict
    without it re-runs the whole "stale verdict" bug on every request.
    """

    row: Optional[Dict[str, Any]]
    source: Dict[str, Any]
    library: str
    known: bool
    populated: bool
    phase: str = ""

#: The execution statuses that mean the run is over.  A run that is
#: over has an end time; a parked run (``waiting_for_quota``) and a
#: live one have not ended yet.  The same set the repository uses to
#: decide that a pid has to go back to NULL.
_TERMINAL_EXEC_STATUSES = frozenset({"completed", "failed", "stopped"})

#: The provenance of a status answer: where the answer was read from.
#: ``state_db`` means it was assembled from the durable
#: ``plan_execution`` row; ``default`` means the library really holds
#: no row for this plan and the answer is the empty default.
#:
#: The field exists because the two answers used to look alike.  A
#: reader that got ``status=not_started`` with every other field null
#: could not tell "this plan never ran" from "this process knows
#: nothing about this plan" — and the second one is what a run that
#: was dying looked like.  The answer now certifies itself.
STATUS_DATA_SOURCE_STATE_DB = "state_db"
STATUS_DATA_SOURCE_DEFAULT = "default"

#: The fields the provenance of a status read carries.
#:
#: The block answers one question — **which database answered, and which
#: row did it find** — and it answers it in facts rather than in a word:
#: the database by path (so a reader knows WHICH file) and by inode (so
#: a reader knows it is not a different file wearing the same name), the
#: moment the read opened it, the row it found (by rowid and by the
#: row's own stamp), and the verdict of the integrity check that ran
#: before the row was trusted.
#:
#: It exists because the answer's own wording cannot say it.  A reader
#: that got ``status=not_started`` with every other field null could
#: not tell "this plan never ran" from "this instance cannot see the
#: plan" — and the second one is what a dying run used to look like.
#: A round that restarts the service inside the round is exactly where
#: the two come apart: two instances can read two different snapshots of
#: the same file and answer the same question differently.
STATUS_SOURCE_FIELDS = (
    "kind",
    "state_db_path",
    "state_db_inode",
    "opened_at",
    "row_updated_at",
    "rowid",
    "integrity",
)

#: The three states the library this instance reads can be in.
#:
#: * ``absent`` — there is no state database at all.  Nothing was ever
#:   recorded by this instance, so the empty answer is the honest one.
#: * ``unreadable`` — there is one and it could not be read.  This
#:   instance cannot confirm anything, so it refuses rather than
#:   answering.
#: * ``readable`` — it was read, and what it holds is what the answer
#:   is made of.
LIBRARY_ABSENT = "absent"
LIBRARY_UNREADABLE = "unreadable"
LIBRARY_READABLE = "readable"

#: The refusal's ``detail``.  It says what happened, not what the plan
#: is: the caller is being told that this instance cannot answer, not
#: that the plan never ran.
STATUS_REFUSAL_DETAIL = "the execution state of this plan could not be read"


class _ExecutionRead(NamedTuple):
    """What one read of the durable state found — and where it read it.

    ``row`` is the plan's ``plan_execution`` row (``None`` when the
    library holds none), ``source`` is the provenance block, ``library``
    is the state of the database the read tried to use, ``known`` says
    whether the library holds a row of its own for this plan, and
    ``populated`` says whether the library holds rows of its own at all.

    ``phase`` is the plan's WORKFLOW phase (``plan_routing.current_phase``),
    read on the same connection and the same snapshot as the row.  It is
    the other half of the answer: the row says how the LAST run ended, the
    phase says where the plan IS.  A reader that shows the row's verdict
    without it re-runs the whole "stale verdict" bug on every request.
    """

    row: Optional[Dict[str, Any]]
    source: Dict[str, Any]
    library: str
    known: bool
    populated: bool
    phase: str = ""


def _utc_now_iso() -> str:
    """This instant, as an ISO-8601 stamp that carries a timezone."""
    return datetime.now(timezone.utc).isoformat()


def _normalize_started_at(value: Optional[str]) -> Optional[str]:
    """A start time that says which instant it names.

    ``started_at`` was written with ``datetime.now().isoformat()``: a
    naive string that means the *writer's* local time and carries no
    offset.  A reader in another timezone — the AC Scheduler — cannot
    tell which instant such a string names; it reads one as UTC and
    computes an age that is wrong by the writer's offset.  For an
    Asia/Shanghai writer that is eight hours, so a plan that started
    the previous evening reads as ~2386 minutes old and every tick
    reports it STUCK.

    Two kinds of stamp arrive here, and they are read differently:

    * **A naive stamp is local time.**  It was written by
      ``datetime.now()``, so it names the writer's wall clock.  It is
      read as local time and answered with the local offset attached —
      never as UTC, which would silently move the instant by the
      writer's offset and re-create the very bug this fixes.
    * **An aware stamp already says what it means.**  It is kept as it
      is: its offset is the writer's own statement of the instant, and
      rewriting it would move a time the writer was precise about.

    A value that is not a stamp at all — ``None``, an empty string, a
    non-string, a string no parser accepts — is answered unchanged.
    This is a read path: it must never turn an unreadable field into
    an error, and it must never invent a time the run did not have.
    """
    if not value or not isinstance(value, str):
        return value
    text = value.strip()
    if not text:
        return value
    if text.endswith(("Z", "z")):
        # ``fromisoformat`` only learned to read a trailing ``Z`` in
        # 3.11; spelling the offset out keeps the answer the same on
        # every interpreter this code runs on.
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return value
    if parsed.tzinfo is None:
        # A naive stamp is local time, so it is read as local time.
        parsed = parsed.astimezone()
    return parsed.isoformat()


def _quick_check(conn: sqlite3.Connection) -> Optional[str]:
    """The integrity check of the database this read opened.

    ``PRAGMA quick_check`` is the cheap half of SQLite's integrity
    check: it reads every page and verifies the b-trees against each
    other, without the index-consistency pass.  It runs BEFORE the row
    is trusted, because a database whose pages do not agree cannot be
    asked for the truth — and what this read produces is the truth
    about a run.

    ``None`` means the check could not be run at all (an old SQLite, a
    locked file).  The read still answers; the block then says the
    check did not run rather than claiming that it passed.
    """
    try:
        row = conn.execute("PRAGMA quick_check").fetchone()
    except Exception:  # noqa: BLE001 — a check that cannot run is not a crash
        return None
    if not row or row[0] is None:
        return None
    return str(row[0])


def _row_identity(
    conn: sqlite3.Connection, plan_id: str
) -> Tuple[Optional[int], Optional[str]]:
    """The row's own identity: its ``rowid`` and the stamp of its last write.

    Two rows in two snapshots of the same file are told apart by these
    two facts, so they are what the answer carries: "the row you are
    hearing about is *this* row of *this* file, as of *this* write".
    """
    try:
        row = conn.execute(
            "SELECT rowid, updated_at FROM plan_execution WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
    except Exception:  # noqa: BLE001 — an unreadable row is not a crash
        return (None, None)
    if not row:
        return (None, None)
    rowid = int(row[0]) if row[0] is not None else None
    return (rowid, row[1])


def _library_holds_rows(conn: sqlite3.Connection) -> bool:
    """Does this library hold any row of its own?

    An empty library and a library that holds other plans' rows are two
    different things, and the difference decides what may be claimed:

      * **empty** — this instance has never recorded anything.  There is
        nothing here that could have described a run, so there is
        nothing here that contradicts the plan's directory;
      * **populated** — this instance records runs, and it has never
        heard of *this* plan, while the plan's directory is right
        here.  The database and the tree do not describe each other,
        and that is the shape a stale snapshot takes.

    The check asks the database itself, on the same connection the row
    was read from, so the two facts describe one snapshot.
    """
    try:
        row = conn.execute(
            "SELECT EXISTS(SELECT 1 FROM plan_routing) "
            "OR EXISTS(SELECT 1 FROM plan_execution)"
        ).fetchone()
    except Exception:  # noqa: BLE001 — an unreadable library is not a crash
        return False
    return bool(row and row[0])


def _execution_verdict(row: Dict[str, Any]) -> Tuple[str, Optional[str]]:
    """The ``(status, stop_reason)`` a persisted execution row carries.

    One rule, every read path.  The row is the durable record of a run,
    so the row is what a reader must answer from — and two readers must
    not disagree about the same row, or the answer starts to depend on
    which process served the request (the bug this rule closes).

    The row's own ``stop_reason`` wins whenever it carries one.  A row
    that says ``waiting_for_quota`` but carries no reason of its own
    still says *why* it stopped: a quota wait has exactly one reason,
    the capacity wall.  That covers the rows written before the reason
    was persisted alongside the status.
    """
    status = row.get("exec_status") or "not_started"
    stop_reason = row.get("stop_reason")
    if not stop_reason and status == _QUOTA_WAIT_STOP_REASON:
        stop_reason = _QUOTA_WAIT_STOP_REASON
    return status, stop_reason


def _row_has_verdict(row: Optional[Dict[str, Any]]) -> bool:
    """Does this row carry a verdict of its own?

    A verdict is a status that is not "the run is going": a terminal
    one (``completed`` / ``failed`` / ``stopped``) and the parked one
    (``waiting_for_quota``).  A row that says ``running`` — or a row
    that says nothing at all — carries no verdict, and the process
    that owns the run is still the only one who knows what is
    happening to it.
    """
    if not row:
        return False
    status = str(row.get("exec_status") or "").strip()
    if not status or status == "not_started":
        return False
    return status != "running"


def _verdict_stamp(row: Optional[Dict[str, Any]]) -> Optional[str]:
    """When a persisted verdict was written — the row's own stamp.

    ``plan_execution`` has no end-time column of its own.  What it has
    is ``updated_at``: the stamp of the row's last write.  For a
    terminal verdict that write *is* the verdict — the status, the
    reason and the cleared pid all land in it — so the row's stamp
    answers "when did this run end" and "when was this verdict
    persisted" with one answer, and it answers it identically before
    and after a restart.  That is what makes a verdict replayable
    instead of re-derived: a reader that replays the row hands back
    the same end time the writer recorded, rather than a second guess
    at when the run stopped.

    A parked run has not ended: ``waiting_for_quota`` is a pause, and
    reporting the row's stamp as its end time would tell the operator
    a paused run is over.  So only a terminal verdict gets a stamp.
    """
    if not row:
        return None
    if str(row.get("exec_status") or "") not in _TERMINAL_EXEC_STATUSES:
        return None
    return row.get("updated_at")


def _row_pid(row: Dict[str, Any], status: str) -> Optional[int]:
    """The pid the row carries — unless the verdict is over.

    A pid left on a terminal verdict belongs to a process that has
    already exited, and every "is this execution alive?" reader
    believes a pid means alive.  So a row that says the run is over
    reports no pid; the process handle it used to carry is a ghost.

    A run that is still going (``running``) or paused
    (``waiting_for_quota``) keeps its pid: for the parked run the pid
    is the one the executor will be resumed under, and for the live run
    it is the process the operator can look at.
    """
    if status in _TERMINAL_EXEC_STATUSES:
        return None
    return row.get("exec_pid")


def _memory_verdict(plan_id: str) -> Tuple[Optional[str], Optional[str]]:
    """The ``(status, stop_reason)`` this process's memory holds."""
    state = _server._execution_state.get(plan_id)
    if not state:
        return (None, None)
    return (state.get("status"), state.get("stop_reason"))


def _watchdog_may_judge(plan_id: str) -> bool:
    """Whether the watchdog may judge this run's executor dead.

    The watchdog judges liveness with ``os.kill(pid, 0)``, and that
    probe cannot tell a process that has just died from a process that
    is gone: a child that has exited but has not been reaped yet is
    already invisible to it.  So the probe answers "gone" while the
    parent — the thread that holds the handle and is waiting for the
    exit status — is a moment away from learning *how* the executor
    died.

    The parent is the only party that knows the exit status, and the
    exit status is the fact the crash forensics exist to keep ("the
    executor was killed by signal 9", not "the process died
    unexpectedly").  Worse, the parent's own crash branch is skipped
    once the watchdog has judged: it finds the status already settled
    and leaves the vague reason standing.  So the watchdog stands down
    while the handle has not learned the exit status yet — the
    placeholder it would write would overwrite the precise verdict.

    A run with no handle in this process (a run recovered after a
    restart, or one this process never started) is supervised by
    nobody: there the watchdog is the only judge there is, and it
    judges.
    """
    state = _server._execution_state.get(plan_id) or {}
    process = state.get("process")
    if process is None:
        return True
    # ``Popen.returncode`` is set when the parent reaps the child.
    # Until then the parent is still waiting for the exit status.
    return getattr(process, "returncode", None) is not None


def _adopt_row_verdict(plan_id: str, row: Optional[Dict[str, Any]]) -> None:
    """Make this process's memory agree with the row's verdict.

    The row is the truth about a run; the in-memory map is one
    process's view of it.  The two can disagree — another process
    parked the plan on capacity, another process judged a crash — and
    the disagreement is exactly what made the answer depend on which
    process served the request (the bug this rule closes).

    The adoption is not cosmetic.  The watchdog judges liveness from
    the in-memory status, and it must not judge a row that is not
    ``running``: a plan parked on capacity keeps a pid whose process
    is long gone, and judging that pid is how a quota pause gets read
    as a crash.
    """
    if not _row_has_verdict(row):
        return
    state = _server._execution_state.get(plan_id)
    if state is None:
        return
    status, stop_reason = _execution_verdict(row)
    state["status"] = status
    if stop_reason:
        # A row that carries no reason of its own — the executor
        # watcher writes the status alone — must not wipe the reason
        # this process knows.
        state["stop_reason"] = stop_reason
    if status in _TERMINAL_EXEC_STATUSES:
        state["ended_at"] = _verdict_stamp(row)
        # A **crash** is the one terminal verdict that says the process
        # is gone: the pid belongs to a process that no longer exists,
        # and every "is this execution alive?" reader believes a pid
        # means alive.  So the crash takes the pid with it.
        #
        # The other terminal verdicts are the executor's OWN verdict —
        # the run finished, failed or was stopped and the process said
        # so before it exited.  The pid is then a fact about the run
        # ("this plan was executed by that process"), and the run's
        # reader is entitled to it: erasing it made a settled
        # execution answer "no pid", which reads as "no executor ever
        # ran" — a claim about the process boundary that is false.
        # Liveness is answered by ``execution_in_flight`` and by the
        # row's own verdict, not by the presence of a pid.
        #
        # "Is this a crash" is asked of the reason, not of its
        # spelling: a death by signal (``signal:9``) is a crash too,
        # and an exit code (``non_zero_exit:7``) is not.
        if _is_crash_verdict(stop_reason):
            state["pid"] = None
    # Runtime-only, like ``sync_targets``: the row's stamp is the
    # durable copy of it.
    state["verdict_persisted_at"] = _verdict_stamp(row)


def _write_crash_verdict(
    plan_id: str,
    stop_reason: str = _CRASH_STOP_REASON,
) -> Optional[Dict[str, Any]]:
    """Write a process death to the row — the whole verdict, at once.

    The verdict goes to the row through ``ExecutionRepository``: the
    status, the reason and the (now meaningless) pid, in one write.  A
    row that carries only the status comes back after a restart as a
    failure with no reason; a row that carries nothing comes back as
    ``running`` — a crash that reads as something else entirely.

    **Only a row that says ``running`` may be judged.**  A row that
    already carries a verdict is the run's end — terminal, or parked
    on capacity — and a verdict is never re-judged.  That is what
    keeps a quota pause from being read as a crash.

    ``stop_reason`` is the reason the crash is known by.  It defaults
    to the plain crash, but a caller that knows *how* the process died
    (a signal death, say) passes that reason on: healing a lost write
    with vaguer words than the ones that were lost would throw away
    the fact the reason exists to carry.

    Returns the row as it stands after the write, or ``None`` when
    the row was not judged (no row at all, or a row that carries a
    verdict already).
    """
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.execution_repository import (
        ExecutionRepository,
        PlanNotFoundError as ExecPlanNotFoundError,
    )

    row = _persisted_execution_row(plan_id)
    if row is None:
        # No row: there is no run to judge, and a reader must not
        # invent a failure for a plan that never ran.
        return None
    if str(row.get("exec_status") or "") != "running":
        return None
    try:
        persist_conn = open_db(_server._state_db_path())
        try:
            migrate(persist_conn)
            ExecutionRepository(persist_conn).update_fields(
                plan_id,
                exec_status="failed",
                stop_reason=stop_reason,
                # The executor is gone; a pid left on a row that says
                # ``failed`` reads as a live execution to every reader.
                exec_pid=None,
            )
        finally:
            persist_conn.close()
    except ExecPlanNotFoundError:
        return None
    except Exception:  # noqa: BLE001 — a verdict write must not 500 a poll
        _server.logger.exception(
            "[execution_status] could not persist the crash verdict plan=%s",
            plan_id,
        )
        return None
    return _persisted_execution_row(plan_id)


def _park_shutdown_interrupted(
    plan_id: str,
    *,
    plan_dir: Optional[Path] = None,
    execution_repo: Any = None,
) -> None:
    """Park a run the shutdown interrupted: ``stopped``, and phase ``queued``.

    A dead executor is not one thing.  It is one thing when the *work*
    died — the run crashed, the plan is over, and ``failed`` is the
    honest verdict.  It is another thing when the *server* went down
    under a live run: the work was interrupted, not broken, and the
    honest verdict is a parked run that somebody may pick up again.

    Parking means two writes:

    * the row says ``stopped`` with ``stop_reason='server_shutdown'``
      and no pid — the run is over for this process, but it did not
      fail, and a pid left behind would read as a live execution;
    * the plan's phase becomes ``queued`` — the phase the scheduler
      waits on.  ``failed`` is a terminal phase and is in nobody's
      waiting set, so a plan parked as ``failed`` is never resumed;
      ``queued`` is what makes the recovery visible to the scheduler.

    The task rows the dead executor owned are handed back to
    ``pending`` **before** the phase write: a phase write that fails
    must not leave the plan claiming to be running a task whose owner
    is gone.

    The order of the two writes is load-bearing, and it is the
    opposite of the one that reads most naturally.  The **phase goes
    first and the row goes last**: the row is the commit point.

    Parking is two writes, and the writer is a thread of a server that
    is going away — the shutdown does not wait for it, so the thread
    can be abandoned between the two writes.  Which write lands first
    therefore decides what the next boot finds:

    * abandoned **before the row write** → the row still says
      ``running``, and a ``running`` row is exactly what the recovery
      scan already knows how to reconcile: it asks the checkpoint,
      finds the shutdown, and parks the plan for real — phase
      included;
    * the **phase write failed on its own** → the row says ``stopped``
      with the shutdown's reason while the phase still says
      ``executing``.  The phase write is best-effort (a plan that
      cannot be written must not cost every other plan its recovery),
      so this is a hole the ordering alone does not close: the next
      boot repairs the phase by :func:`_restore_parked_phase`.

    The other order — the row first — would leave the row saying
    ``stopped`` and the phase still saying ``executing`` whenever the
    thread was abandoned between the two: a plan that reads as live,
    that the scheduler will never pick up again, and that nothing ever
    repairs — a row that already carries a verdict is skipped by the
    recovery scan, because a verdict is never judged twice.

    Nothing here raises.  This runs on the recovery path, where one
    plan's failure must not cost every other plan its recovery.

    ``plan_dir`` and ``execution_repo`` are the caller's own handles,
    handed over so that the recovery scan does not open a second
    connection to the database it is already reading.  Both are
    optional: the judge that is called from the "running row without a
    pid" path has neither, and opens its own.
    """
    from shutdown_checkpoint import SHUTDOWN_STOP_REASON
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.execution_repository import (
        ExecutionRepository,
    )
    from verification_loop import _reap_orphaned_in_progress_tasks

    state = _server._execution_state.get(plan_id)
    if state:
        state.update(
            status="stopped",
            stop_reason=SHUTDOWN_STOP_REASON,
            # The executor is gone; a pid left in memory belongs to a
            # dead process, and every "is this execution alive?" reader
            # believes a pid means alive.
            pid=None,
            ended_at=datetime.now().isoformat(),
        )

    # The task rows the dead executor owned are residue: they go back
    # to ``pending`` before the phase write, so a failing phase write
    # cannot leave the plan claiming to be running a task whose owner
    # is gone.
    try:
        _reap_orphaned_in_progress_tasks(plan_id)
    except Exception:  # noqa: BLE001 — a failed task write is not a failed park
        _server.logger.exception("park: task write failed plan=%s", plan_id)

    # The phase write is best-effort, and it is not the last word: the
    # row below is the commit point, and it is written whether or not
    # the phase could be written.  A plan whose plan directory cannot
    # even be found gets its row and no phase — the boot repair
    # (:func:`_restore_parked_phase`) puts the phase back.
    try:
        if plan_dir is None:
            plan_dir = _server._plan_dir(plan_id)
    except Exception:  # noqa: BLE001 — an unknown plan dir is not a failed park
        _server.logger.exception("park: plan dir lookup failed plan=%s", plan_id)
        plan_dir = None
    if plan_dir is not None and plan_dir.exists():
        try:
            _server.PlanState(plan_dir).force_set_phase("queued")
        except Exception:  # noqa: BLE001 — a failed phase write is not a failed scan
            _server.logger.exception("park: phase write failed plan=%s", plan_id)

    # The row is the commit point, and it is written LAST — see the
    # docstring for why the order is the other way round from the one
    # that reads most naturally.
    try:
        if execution_repo is not None:
            execution_repo.update_fields(
                plan_id,
                exec_status="stopped",
                stop_reason=SHUTDOWN_STOP_REASON,
                exec_pid=None,
            )
        else:
            conn = open_db(_server._state_db_path())
            try:
                migrate(conn)
                ExecutionRepository(conn).update_fields(
                    plan_id,
                    exec_status="stopped",
                    stop_reason=SHUTDOWN_STOP_REASON,
                    exec_pid=None,
                )
            finally:
                conn.close()
    except Exception:  # noqa: BLE001 — a failed verdict write is not a failed scan
        _server.logger.exception("park: row write failed plan=%s", plan_id)


def _is_a_shutdown_parked_run(row: Optional[Dict[str, Any]]) -> bool:
    """Was this run parked by a server shutdown?

    The verdict is the row's, and this is the one verdict shape that
    names the server: ``stopped`` with the reason ``server_shutdown``.
    A run the operator stopped, a crashed run and a quota-parked run
    all say something else, and none of them may be moved back into the
    waiting set.
    """
    from shutdown_checkpoint import SHUTDOWN_STOP_REASON

    if not row:
        return False
    return (
        str(row.get("exec_status") or "") == "stopped"
        and str(row.get("stop_reason") or "") == SHUTDOWN_STOP_REASON
    )


def _restore_parked_phase(plan_id: str, plan_dir: Path) -> None:
    """Put a shutdown-parked plan back into the waiting set.

    The row says the server went down under the run, so the work was
    interrupted rather than broken — and an interrupted plan belongs in
    the waiting set, in the phase the scheduler picks it up from.  The
    phase write that says so can be missing: the server that wrote the
    row was dying, and the thread that wrote the row could be abandoned
    before it wrote the phase.  A plan that keeps the phase of a live
    run while its run is over is a plan the scheduler never picks up
    again.

    This is a repair, not a judgement: the row's verdict is taken as it
    is — a verdict is never judged twice — and only the phase is moved
    to agree with it.

    Two phases are left alone:

    * ``queued`` — the phase the repair would write; the plan is
      already where it belongs;
    * a terminal phase — a plan that has been *completed* or *failed*
      since the shutdown was parked has moved on, and its row is an
      old verdict rather than the current state.  Re-queueing such a
      plan would resurrect work that is already done.

    The phase is read from the same store it is written to
    (``PlanState``), so the repair cannot disagree with the write that
    follows it.

    Nothing here raises.  This runs on the recovery path, where one
    plan's failure must not cost every other plan its recovery.
    """
    try:
        if not plan_dir.exists():
            # No plan directory: there is no phase to repair, and
            # writing one would invent a state nobody asked for.
            return
        plan_state = _server.PlanState(plan_dir)
        current = plan_state.get_current_phase()
        if current == "queued":
            return
        if current in _server._TERMINAL_PHASES:
            # The plan has moved on since the shutdown was parked; the
            # row's verdict is the older of the two.
            return
        plan_state.force_set_phase("queued")
        _server.logger.warning(
            "[startup_reconcile] plan=%s was parked by a shutdown but its "
            "phase was never moved (was %r); it is queued again",
            plan_id,
            current,
        )
    except Exception:  # noqa: BLE001 — a failed phase write is not a failed scan
        _server.logger.exception(
            "[startup_reconcile] could not restore the parked phase plan=%s",
            plan_id,
        )


def _park_if_shutdown_interrupted(
    plan_id: str, plan_dir: Path, state: Dict[str, Any]
) -> bool:
    """Park the run if the server went down under it.

    Returns whether the run was parked.  ``False`` means "the work
    died", which is the answer every other writer of a terminal verdict
    has to take.

    This is the one place a writer of a terminal verdict asks the
    question first.  A run the server took down is not a failed run: it
    is interrupted work, and its phase belongs back in ``queued`` where
    the scheduler can see it.  Writing ``failed`` instead strands the
    plan — ``failed`` is terminal, and a terminal phase is in nobody's
    waiting set.
    """
    if not _server_went_down_under_this_run(
        plan_dir, run_started_at=state.get("started_at"),
    ):
        return False
    _park_shutdown_interrupted(plan_id, plan_dir=plan_dir)
    return True


def _judge_process_dead(
    plan_id: str, row: Optional[Dict[str, Any]]
) -> bool:
    """Judge a dead process — once, and only on a row that says ``running``.

    The decision to re-judge a run is made on the **row**, not on this
    process's memory: the row is what outlives the process, and a row
    that already carries a verdict — the run is over, or it is parked
    on capacity — is never judged again.  That is what keeps a quota
    pause from being read as a crash, and a crash from being washed
    into a quota pause.

    The verdict is written to the row in full, at the moment it is
    reached: the status, the reason, and the (now meaningless) pid.
    The row's own stamp then becomes the end time, so every later
    reader — the next boot, another process, a poller that never saw
    the run — replays the same verdict instead of re-deriving it.

    A dead executor is not automatically a crash, though.  When the
    shutdown checkpoint says the *server* went down under this run, the
    work was interrupted rather than broken: the plan is parked in
    ``queued`` instead of being failed, so the scheduler can see it
    again.  The checkpoint is the only evidence that may say so — every
    other dead executor stays a crash, unchanged.

    Returns whether the run was judged.
    """
    if not row or str(row.get("exec_status") or "") != "running":
        # No row: there is no run to judge.  A row that already carries
        # a verdict: it is the run's end, and a verdict is never
        # re-judged.
        return False
    state = _server._execution_state.get(plan_id)
    if not state or state.get("status") != "running":
        return False
    # The server went down under this run?  Then it is not a crash.
    if _shutdown_interrupted_this_run(
        _server._plan_dir(plan_id), (row or {}).get("started_at")
    ):
        _park_shutdown_interrupted(plan_id)
        return True
    # The shared helper flips this process's memory, writes the row and
    # syncs the plan state.
    _server._mark_failed_dead(plan_id)
    # The row now carries the verdict; its stamp is the end time, and
    # this process's memory adopts it so the two never disagree.
    _adopt_row_verdict(plan_id, _persisted_execution_row(plan_id))
    return True


def _write_failed_phase(
    plan_dir: Path,
    *,
    force: bool = False,
    epoch: Optional[int] = None,
) -> None:
    """Stamp the plan's terminal phase — ``failed``.

    ``force=True`` overwrites whatever phase the plan is in: a plan that
    was still ``ready`` when the server went down has no legal
    transition into ``failed``, and the run is over either way.
    ``force=False`` asks for the legal transition and accepts that a
    plan already in a terminal phase keeps it — the row stays the
    authority about the run.

    ``epoch`` is the generation the run was given.  When the caller
    knows it, the write carries it (2026-11-13): the phase write is
    guarded, so a run that was overtaken writes nothing — the phase
    neither advances nor retreats.

    The write itself is the ONE phase writer — ``_write_execution_terminal``
    — so the guarded write and the tolerant one are the same write.

    A phase write that fails is not a failed verdict: the memory and
    the row already carry it.
    """
    try:
        _write_execution_terminal(
            plan_dir, plan_dir.name, "failed", epoch=epoch, force=force,
        )
    except ValueError:
        # The plan is already in a terminal phase (e.g. from a previous
        # interrupted run); the execution status is still authoritative
        # through the row.
        pass
    except Exception:  # noqa: BLE001 — a failed phase write is not a failed verdict
        pass


def _write_failed_row(
    plan_id: str,
    stop_reason: Optional[str] = None,
    *,
    create_if_missing: bool = False,
) -> None:
    """Write the terminal failure to the row — the status and the reason.

    The row is the run's durable verdict.  It is written **after** the
    phase write and after this process's memory carries the reason, so a
    reader that has seen ``failed`` can read the reason and the phase
    that belong to it.

    ``stop_reason`` is written either way — the caller's own reason, or
    the explicit absence of one (2026-12-21).  "The caller has no
    reason" means "this run has no reason to report", so the PARK
    reason must not survive onto this verdict; it does not mean "keep
    whatever the last writer left there".  A failure that kept the
    previous run's ``server_shutdown`` reported a shutdown for a run
    that failed for its own reasons, and the row then answered "why
    did this run stop?" with an answer that belonged to a different
    run.

    2026-12-22: the clear is NARROWED by reason.  A caller with no
    reason does not get to erase the reasons that mean something else
    (the startup reconcile's ``startup_reconcile``) — the contract
    ``update_status``'s ``stop_reason=None`` ("leave the column as it
    is") already protects those.  So the shutdown reason is the only
    one taken off the row here, and
    :meth:`ExecutionRepository.clear_stop_reason_if` is the one door
    that says "take this reason off the row, and only this one".

    The clear cannot be said through :meth:`update_status` at all:
    its ``stop_reason=None`` means "leave the column as it is".

    ``create_if_missing=True`` creates the row when there is none — the
    spawn-failure branch runs before the row was ever written, and a
    failed run that leaves no trace in SQLite is a failure nobody can
    read.

    Never raises: a row that cannot be written is a lost fact, not a
    failed verdict.
    """
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.execution_repository import (
        ExecutionRepository,
        PlanNotFoundError as ExecPlanNotFoundError,
    )

    try:
        persist_conn = open_db(_server._state_db_path())
        try:
            migrate(persist_conn)
            repository = ExecutionRepository(persist_conn)
            if stop_reason is not None:
                # The caller HAS a reason: it is this run's own reason
                # and it wins — it replaces whatever the last writer
                # left there.
                if create_if_missing:
                    repository.update_fields(
                        plan_id,
                        create_if_missing=True,
                        exec_status="failed",
                        stop_reason=stop_reason,
                        # The executor never came up, so there is no pid
                        # to keep.  A stale pid left on a row that says
                        # ``failed`` reads as a live execution to every
                        # "is this execution alive?" reader — the same
                        # ghost the terminal-status rule forbids
                        # (accident B, 2026-10-23).
                        exec_pid=None,
                    )
                else:
                    # The status and the reason land together, and the
                    # terminal status takes the pid with it (the
                    # terminal rule lives in ``update_fields``), so the
                    # ghost pid of a dead executor cannot survive on a
                    # failed row.
                    repository.update_status(
                        plan_id,
                        "failed",
                        stop_reason=stop_reason,
                    )
            else:
                # The caller has NO reason to report.  That does not
                # mean "keep whatever the last writer left there" — it
                # means "this run has no reason", so the PARK reason
                # (the server's shutdown) must not survive onto this
                # run's verdict: a row that says ``failed`` with
                # ``server_shutdown`` on it reports a shutdown for a
                # run that failed for its own reasons.
                #
                # It DOES mean "leave the reasons that mean something
                # else alone" — the startup reconcile's
                # ``startup_reconcile`` is not this run's business to
                # erase, and ``update_status``'s "None means leave it"
                # contract says so.  The clear is therefore NARROWED by
                # reason, and ``clear_stop_reason_if`` is the one door
                # that says it.
                from shutdown_checkpoint import SHUTDOWN_STOP_REASON

                repository.clear_stop_reason_if(
                    plan_id,
                    reason=SHUTDOWN_STOP_REASON,
                    create_if_missing=create_if_missing,
                    exec_status="failed",
                )
        finally:
            persist_conn.close()
    except ExecPlanNotFoundError:
        pass


def _mark_failed_with_reason(
    plan_id: str,
    stop_reason: str,
    state: Optional[Dict[str, Any]] = None,
    *,
    epoch: Optional[int] = None,
) -> None:
    """Write the failure verdict with the reason the caller named.

    The crash verdict — ``_mark_failed_dead`` — writes the status, the
    reason and the pid in one go, and the reason it writes is
    ``process_died_unexpectedly``.  A run that ended some other way —
    an executor that exited with a non-zero status — failed for a
    reason of its own, and the reason is what tells the two apart for
    every reader that comes after.

    That helper cannot be the one to write it: it publishes the row's
    status *before* this process's memory can carry the reason, and the
    row's status is the signal a reader polls.  A reader that has just
    seen ``failed`` would then be able to read a memory that still
    says ``process_died_unexpectedly`` — the row and the memory would
    disagree for exactly as long as the write takes, and a reader that
    believes a pid means alive would read the crash's reason off a run
    that never crashed.

    So the verdict is written here, in the order that keeps the readers
    in step.  This process's memory first — the reason is readable
    before anything publishes the status — then the run's residue: the
    task rows the dead executor held, and the plan's terminal phase.
    The row is written last, and it carries the status and the reason
    in one write, so the row never holds one without the other and a
    reader that has seen ``failed`` can read the reason and the phase
    that belong to it.

    The row is written through :meth:`ExecutionRepository.update_status`
    — the writer the run's own persist uses — so the status and the
    reason land in one write, and a terminal status takes the pid with
    it (a pid left on a row that says ``failed`` reads as a live
    execution to every reader).

    **The pid is not cleared in the memory here.**  The verdict says
    the run is over; the pid says whether the *process* is gone, and
    the two are not the same question — an executor that exited with a
    non-zero status is the executor's own verdict, and its pid stays a
    fact about the run.  The reader that adopts the verdict is the one
    that takes the pid of a crashed process away
    (:func:`_adopt_row_verdict`), so the dead pid is cleared by the
    read that publishes the verdict, not by the write that produced it.

    ``state`` is the caller's own record of the run.  The registry is
    one process's view of a run, and it may no longer hold the entry: a
    reader that answered a status poll between the start and the death
    drops it, and a verdict that went through the registry would be
    lost on the floor — the row would stay ``running`` for ever, and an
    execution that had already died would read as one still going.
    """
    from verification_loop import _reap_orphaned_in_progress_tasks

    lock = _server._execution_locks.setdefault(plan_id, threading.Lock())
    with lock:
        if state is None:
            state = _server._execution_state.get(plan_id)
        if not state or state.get("status") != "running":
            # Another writer has judged the run already; a verdict is
            # never written twice.
            return
        state["status"] = "failed"
        state["stop_reason"] = stop_reason
        state["ended_at"] = datetime.now().isoformat()

    # The executor is gone, so the task rows it held are residue: hand
    # them back to the scheduler before the phase write, so a failing
    # phase write cannot leave the plan claiming a current task.
    _reap_orphaned_in_progress_tasks(plan_id)

    plan_dir = _server._plan_dir(plan_id)
    if plan_dir.exists():
        # 2026-11-13: the verdict carries the generation the run was
        # given, so a run that was overtaken writes nothing.
        _write_failed_phase(plan_dir, force=True, epoch=epoch)

    _write_failed_row(plan_id, stop_reason)

    # The run is over: announce the failure to a human.  The
    # announcement is a side path — it never raises, and it comes after
    # the terminal writes (memory, phase, row), so it can neither delay
    # nor change them.
    failure_review.announce_failure(
        plan_id, plan_dir=plan_dir, stop_reason=stop_reason,
    )


def _judge_executor_dead(
    plan_id: str,
    plan_dir: Path,
    stop_reason: str,
    state: Optional[Dict[str, Any]] = None,
    *,
    epoch: Optional[int] = None,
) -> bool:
    """Judge an executor that is gone — through the one verdict writer.

    The watcher used to answer this question on its own: it wrote
    ``failed`` and moved the plan to its terminal phase without ever
    asking the shutdown checkpoint.  A run the *server* interrupted was
    therefore reported as a run that *broke* — and because the verdict
    was already on the row, the next boot's recovery scan had nothing
    left to park.

    Now the question is asked by the one writer that knows how to ask
    it: a checkpoint that proves the server went down parks the run,
    and everything else is a crash that keeps the reason the exit code
    earned it.

    **The verdict is written to the caller's own record of the run.**
    The registry is one process's view of a run, and it may no longer
    hold the entry — a reader that answered a status poll between the
    start and the death drops it — so a verdict that went through the
    registry was lost, and the row stayed ``running`` for ever: an
    execution that had already died read as one that was still going.

    Returns whether the run was judged.
    """
    if state is None:
        state = _server._execution_state.get(plan_id)
    if not state or state.get("status") != "running":
        # Another writer has judged the run already; a verdict is
        # never written twice.
        return False
    # The server went down under this run?  Then it is not a crash:
    # the work was interrupted rather than broken, and the run is
    # parked instead of failed.
    if _shutdown_interrupted_this_run(plan_dir, state.get("started_at")):
        _park_shutdown_interrupted(plan_id, plan_dir=plan_dir)
        return True
    _mark_failed_with_reason(plan_id, stop_reason, state=state, epoch=epoch)
    return True


def _persisted_execution_row(plan_id: str) -> Optional[Dict[str, Any]]:
    """Read the durable ``plan_execution`` row for ``plan_id``.

    The in-memory map is not the whole truth: it lives in the process
    that started the run, so it is empty in every process that did not
    — a fresh boot whose recovery scan has not run yet, or a second
    process answering for a plan the first one is running.  The row is
    what outlives the process, so the row is what a reader falls back
    to.

    Returns ``None`` when there is no row (the plan has never been
    configured for execution) and when the row cannot be read (the state
    machine is not on disk yet, or the read failed).  A failed read is
    answered as "no row" rather than as a 500: a status poll must not
    take the interface down.
    """
    sm = _server._open_state_machine()
    if sm is None:
        # No state.db yet — nothing was ever recorded for this plan.
        return None
    _conn, _routing, execution_repo, _verification, _artifact = sm
    try:
        return execution_repo.summary(plan_id)
    except Exception:  # noqa: BLE001 — a status poll must not 500
        _server.logger.exception(
            "[execution_status] could not read the execution row plan=%s",
            plan_id,
        )
        return None
    finally:
        _server._close_state_machine(sm)


def _read_execution_state(plan_id: str) -> _ExecutionRead:
    """The durable row for ``plan_id`` — and the provenance of that read.

    One read, one answer, and the facts about the read itself.  The row
    is what the answer is made of (the in-memory registry is one
    process's view of a run and goes stale the moment another process
    touches the plan), and the block says WHICH database produced it.

    The three outcomes are told apart, because they are three different
    answers:

      * **a row** — the run is there, and it is what the answer is made
        of;
      * **no row, but the library was read** — the library holds no run
        for this plan, and the block says which library that was;
      * **the library could not be read** — nothing can be confirmed,
        and the caller refuses rather than answering a default.

    The database is opened, checked and read ONCE here: the integrity
    check and the row read share the connection, so they describe one
    snapshot rather than two reads that might straddle a write.  That
    matters inside a round that restarts the service — two reads of
    the same file can land on two different snapshots.
    """
    db_path: Optional[Path] = None
    try:
        db_path = _server._state_db_path()
    except Exception:  # noqa: BLE001 — an unresolvable path is not a crash
        db_path = None
    inode: Optional[int] = None
    if db_path is not None:
        try:
            inode = int(db_path.stat().st_ino)
        except OSError:
            inode = None

    source: Dict[str, Any] = {field: None for field in STATUS_SOURCE_FIELDS}
    source["kind"] = STATUS_DATA_SOURCE_DEFAULT
    source["state_db_path"] = str(db_path) if db_path is not None else None
    source["state_db_inode"] = inode
    source["opened_at"] = _utc_now_iso()

    if db_path is None or not db_path.exists():
        # No database at all: this instance has never recorded a run.
        # The library is empty rather than broken, so the empty answer
        # is the honest one.
        return _ExecutionRead(None, source, LIBRARY_ABSENT, False, False)

    sm = _server._open_state_machine()
    if sm is None:
        # There IS a database and it could not be opened: this instance
        # cannot confirm anything about the plan, and "not started"
        # would be a claim it is not entitled to make.
        source["kind"] = STATUS_DATA_SOURCE_STATE_DB
        return _ExecutionRead(None, source, LIBRARY_UNREADABLE, False, False)

    conn, routing, execution_repo, _verification, _artifact = sm
    try:
        source["integrity"] = _quick_check(conn)
        row = execution_repo.summary(plan_id)
        rowid, updated_at = _row_identity(conn, plan_id)
        source["rowid"] = rowid
        source["row_updated_at"] = updated_at
        if row is not None:
            source["kind"] = STATUS_DATA_SOURCE_STATE_DB
            if source["row_updated_at"] is None:
                source["row_updated_at"] = row.get("updated_at")
        # Does the library hold a row of its own for this plan?  A
        # routing row means the library knows the plan — and a plan the
        # library knows but has no run for genuinely never ran.
        routing_row = routing.current(plan_id)
        known = bool(routing_row)
        # The plan's workflow phase, read on the SAME connection and the
        # SAME snapshot as the execution row.  It is the authority on
        # where the plan IS; the row is the authority on how the last run
        # ended.  A reader that shows the row's verdict alone re-runs the
        # "stale verdict" bug (a completed plan still reporting the
        # failed/stopped verdict of a run interrupted long ago).
        phase = str((routing_row or {}).get("current_phase") or "")
        # And does the library hold rows of its own at all?  An empty
        # library and a library that has never heard of this plan are
        # two different situations, and only the second one is a
        # contradiction.
        populated = _library_holds_rows(conn)
        return _ExecutionRead(
            row, source, LIBRARY_READABLE, known, populated, phase,
        )
    except Exception:  # noqa: BLE001 — a status poll must not 500
        _server.logger.exception(
            "[execution_status] could not read the execution state plan=%s",
            plan_id,
        )
        source["kind"] = STATUS_DATA_SOURCE_STATE_DB
        return _ExecutionRead(None, source, LIBRARY_UNREADABLE, False, False)
    finally:
        _server._close_state_machine(sm)


def _status_refusal_response(
    plan_id: str,
    read: _ExecutionRead,
    reason: str,
) -> JSONResponse:
    """The refusal: ``503``, with the store that could not answer.

    The body carries the same facts a successful answer carries — the
    database by path and by inode, the moment it was opened, the
    integrity check that ran against it — so a reader can see WHICH
    database was asked and go and look at it.
    """
    return JSONResponse(
        status_code=503,
        content={
            "detail": STATUS_REFUSAL_DETAIL,
            "reason": reason,
            "plan_id": plan_id,
            "data_source": STATUS_DATA_SOURCE_STATE_DB,
            "data_source_detail": read.source,
            "plans_dir": str(_server.PLANS_DIR),
            "plan_dir": str(_server._plan_dir(plan_id)),
        },
    )


def _refusal_when_the_run_cannot_be_confirmed(
    plan_id: str,
    read: _ExecutionRead,
) -> Optional[JSONResponse]:
    """The refusal: this instance cannot confirm that the plan never ran.

    "Not started" is a claim about a plan's history, and it is an
    honest claim only when this instance can back it up: the library
    was read, and it holds no run for this plan.

    Four situations, and only the last one is a refusal:

      * **the library holds the plan** — a routing row of its own and
        no execution row: the plan is known to this instance and it has
        never run, so "not started" is true and it is answered;
      * **the plan is not in this instance's tree** — there is no
        directory for it here, so there is nothing here to describe;
      * **the library is empty** — this instance has never recorded
        anything at all, so there is nothing here that could have
        described a run and nothing that contradicts the plan's
        directory.  The empty answer is the honest one;
      * **the library cannot see the plan** — it was read, it is
        intact, it holds rows of its own, and it holds no row for this
        plan at all, while the plan's directory is right there.  The
        database this instance reads does not describe the tree it
        serves: the shape a snapshot takes inside a round that restarts
        the service.  Answering "not started" here would be a claim
        about a run this instance cannot see — and a claim is worse
        than a refusal, because the caller believes it.

    A database that could not be read at all refuses in every case:
    nothing was confirmed, so nothing may be claimed.
    """
    if read.library == LIBRARY_ABSENT:
        # Nothing was ever recorded by this instance: the library is
        # empty, not foreign, and the empty answer is the honest one.
        return None
    if read.library == LIBRARY_UNREADABLE:
        return _status_refusal_response(
            plan_id,
            read,
            "the state database could not be read",
        )
    if read.known:
        # The library holds a row of its own for this plan and no
        # execution row: the plan is known here and it never ran.
        return None
    if not _server._plan_dir(plan_id).exists():
        # The plan is not in this instance's tree: there is nothing
        # here to describe.
        return None
    if not read.populated:
        # The library holds no row of its own: this instance has never
        # recorded a run, so it cannot contradict the plan's directory
        # either.  There is nothing to refuse about.
        return None
    return _status_refusal_response(
        plan_id,
        read,
        "the state database holds no row for a plan in this instance's "
        "tree",
    )


def _wait_seconds(value: Any) -> float:
    """A wait as a non-negative number of seconds.

    A wait nobody can read is no wait at all: a malformed number, a
    negative one and a NaN all say the same thing — nobody recorded a
    wait — and the plan then carries no window, which is how a plan
    parked before the wait existed is read.

    The number is compared, never rounded: a wait of a whole afternoon
    is a wait, and a wait of ``49530`` seconds is not a wait of zero.
    """
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return 0.0
    if seconds != seconds:  # NaN is the only number unequal to itself
        return 0.0
    if seconds < 0.0:
        return 0.0
    return seconds


def _quota_wait_detail(tasks_file: Path) -> Optional[Dict[str, Any]]:
    """Read the ``waiting_for_quota`` marker out of ``tasks.json``.

    ``None`` means "this plan is not parked for quota" — no file, no
    parseable JSON, no ``stop_reason``, or a different ``stop_reason``.
    A marker whose ``reason_detail`` is missing / not JSON / not an
    object yields an empty dict: the marker is still a marker, there is
    just no detail to report.

    A readable detail is normalised to the four fields the marker
    carries (``providers`` / ``needs_manual_topup`` / ``waited_sec`` /
    ``at``) so a consumer never has to guess at a missing key.  The
    wait (``wait_sec``) is normalised the same way, and it is in the
    detail only when the marker carried one: a marker written before
    the wait existed reads exactly as it always did, and the absence
    means "no wait was recorded".

    A marker that spells its kind is handed back as it was written:
    the read side does not get a second opinion about it.  A marker
    that does not spell one is left without one — the kind is decided
    when the park is recorded, and it is decided there from the
    numbers this function returns.
    """
    try:
        raw = Path(tasks_file).read_text(encoding="utf-8")
        data = json.loads(raw)
    except Exception:  # noqa: BLE001 — an unreadable plan is not a marker
        return None
    if not isinstance(data, dict):
        return None
    if data.get("stop_reason") != _QUOTA_WAIT_STOP_REASON:
        return None

    raw_detail = data.get("reason_detail")
    detail: Dict[str, Any] = {}
    if isinstance(raw_detail, str) and raw_detail.strip():
        try:
            parsed = json.loads(raw_detail)
        except Exception:  # noqa: BLE001 — a broken detail is no reason to lose the marker
            parsed = None
        if isinstance(parsed, dict):
            detail = parsed
    elif isinstance(raw_detail, dict):
        detail = raw_detail
    if not detail:
        return {}

    providers = detail.get("providers")
    if isinstance(providers, str):
        providers = [providers]
    elif not isinstance(providers, (list, tuple)):
        providers = []
    try:
        waited = float(detail.get("waited_sec") or 0.0)
    except (TypeError, ValueError):
        waited = 0.0

    normalised: Dict[str, Any] = {
        "providers": list(providers),
        "needs_manual_topup": bool(detail.get("needs_manual_topup", False)),
        "waited_sec": waited,
        "at": str(detail.get("at") or ""),
    }
    if "wait_sec" in detail:
        # The wait is the floor under the revival, so it comes back as
        # a number a deadline can be computed from.  It is in the
        # detail only when the marker carried one — a marker written
        # before the wait existed reads exactly as it always did.
        normalised["wait_sec"] = _wait_seconds(detail.get("wait_sec"))
    kind = detail.get(WAIT_KIND_FIELD)
    if kind:
        # Verbatim: the marker named the kind, so the kind is the
        # marker's to say.  Nothing here re-derives it.
        normalised[WAIT_KIND_FIELD] = str(kind)
    return normalised


def _quota_wait_log(
    plan_id: str,
    event: str,
    message: str,
    data: Optional[Dict[str, Any]] = None,
) -> None:
    """Record one ``waiting_for_quota`` event in the plan's own log.

    The plan's ``execution.log`` is the same file the executor wrote
    ``task_quota_wait_exhausted`` into, so the whole "why did this run
    stop" story ends up in one place the operator (and the watchdog)
    already reads.  There is deliberately no second sink to reconcile.

    Logging must never break the disposition it is describing, so every
    failure here degrades to "nothing was written" — the plan stays
    parked either way.
    """
    payload = dict(data or {})
    try:
        from execution_logger import get_logger

        plan_logger = get_logger(plan_id=plan_id)
        if plan_logger is not None:
            plan_logger.warning(event, message, data=payload)
    except Exception:  # noqa: BLE001 — logging must never break a disposition
        pass


def _enter_quota_wait(
    plan_id: str,
    plan_dir: Path,
    state: Dict[str, Any],
    tasks_file: Path,
) -> bool:
    """Park the plan in ``waiting_for_quota`` — the quota disposition.

    Returns ``True`` when the plan carries the marker, and the caller
    MUST return immediately: no task is failed, no task is skipped, and
    the auto-verification loop must not run.  ``False`` means "no
    marker" and the caller keeps its normal disposition.
    """
    detail = _quota_wait_detail(tasks_file)
    if detail is None:
        return False

    # 1. The in-memory state first: it is what the status endpoint
    #    reads, and it must be right even if every write below fails.
    #    ``ended_at`` stays ``None`` — the run is parked, not over.
    state["status"] = _QUOTA_WAIT_STOP_REASON
    state["stop_reason"] = _QUOTA_WAIT_STOP_REASON
    state["ended_at"] = None

    # 2. Persist the execution status.  Best-effort: the plan is
    #    already parked in memory, and a failed write must NOT turn it
    #    into a failure.
    try:
        from state_machine.db.connection import open as open_db
        from state_machine.db.schema import migrate
        from state_machine.repositories.execution_repository import (
            ExecutionRepository,
            PlanNotFoundError as ExecPlanNotFoundError,
        )
    except Exception as exc:  # noqa: BLE001 — no state-machine, no write
        _quota_wait_log(
            plan_id,
            "execution_quota_wait_persist_failed",
            "Could not persist the waiting_for_quota status — the plan "
            "stays parked in memory.",
            {"error": str(exc)[:300]},
        )
    else:
        try:
            persist_conn = open_db(_server._state_db_path())
            try:
                migrate(persist_conn)
                ExecutionRepository(persist_conn).update_status(
                    plan_id, _QUOTA_WAIT_STOP_REASON,
                )
                # The reason belongs on the row too.  The row is what
                # outlives this process, and a reader that finds it
                # after a restart must be able to say *why* the run
                # stopped — not only that it is parked.  Without it the
                # durable record carries the verdict and drops the
                # reason, and every reader has to re-derive it.
                ExecutionRepository(persist_conn).update_fields(
                    plan_id, stop_reason=_QUOTA_WAIT_STOP_REASON,
                )
            finally:
                persist_conn.close()
        except ExecPlanNotFoundError as exc:
            # No ``plan_execution`` row for this plan: there is nothing
            # to write, which is not a failure of the plan itself.
            _quota_wait_log(
                plan_id,
                "execution_quota_wait_persist_failed",
                "Could not persist the waiting_for_quota status — the plan "
                "stays parked in memory.",
                {"error": str(exc)[:300]},
            )
        except Exception as exc:  # noqa: BLE001 — same contract as above
            _quota_wait_log(
                plan_id,
                "execution_quota_wait_persist_failed",
                "Could not persist the waiting_for_quota status — the plan "
                "stays parked in memory.",
                {"error": str(exc)[:300]},
            )

    # 3. Move the workflow phase.  ``executing → waiting_for_quota`` is
    #    a legal edge; anything else is forced, and the force is said
    #    out loud because it bypasses the transition table.
    #
    #    ``_server.PlanState`` on purpose — the late-bound name is what
    #    the tests patch, and ``from plan_state import PlanState``
    #    would bind the class at import time and defeat them.
    try:
        _server.PlanState(plan_dir).transition_to(_QUOTA_WAIT_STOP_REASON)
    except ValueError:
        try:
            _server.PlanState(plan_dir).force_set_phase(_QUOTA_WAIT_STOP_REASON)
        except Exception as exc:  # noqa: BLE001 — the status row is the truth
            _quota_wait_log(
                plan_id,
                "execution_quota_wait_persist_failed",
                "Could not move the plan into waiting_for_quota — the plan "
                "stays parked in memory.",
                {"error": str(exc)[:300]},
            )
        else:
            _quota_wait_log(
                plan_id,
                "execution_quota_wait_phase_forced",
                "The plan had no legal edge into waiting_for_quota — the "
                "phase was forced.",
                {"phase": _QUOTA_WAIT_STOP_REASON},
            )
    except Exception as exc:  # noqa: BLE001 — the status row is the truth
        _quota_wait_log(
            plan_id,
            "execution_quota_wait_persist_failed",
            "Could not move the plan into waiting_for_quota — the plan "
            "stays parked in memory.",
            {"error": str(exc)[:300]},
        )

    # 4. The event that says why the run stopped — with the kind of the
    #    park written down.
    #
    #    The payload comes from the module that owns the decision, so
    #    the kind and the numbers come from ONE place.  A reader is
    #    never left combining them by hand, and a hard cap can never be
    #    described as a window that reopens by itself.
    #
    #    The wait is added on top of that payload: it is the one field
    #    the payload builder does not own, and it is the field that says
    #    how long the provider's room stays gone.  Only the whitelist
    #    travels — the marker never carries a token, and neither does
    #    this line.
    event_data = quota_wait_event_data(
        providers=detail.get("providers"),
        kind=detail.get(WAIT_KIND_FIELD),
        waited_sec=detail.get("waited_sec", 0.0),
        at=detail.get("at"),
        needs_manual_topup=bool(detail.get("needs_manual_topup", False)),
    )
    wait_sec = detail.get("wait_sec")
    if wait_sec is not None:
        event_data["wait_sec"] = _wait_seconds(wait_sec)
    _quota_wait_log(
        plan_id,
        "execution_waiting_for_quota",
        "The run parked because every provider had no capacity — no task "
        "was failed and no task was skipped.",
        event_data,
    )
    return True


def _record_project_dir_rejection(
    plan_id: str, plan_dir: Path, exc: ProjectDirInvalidError
) -> None:
    """Leave a diagnosable trace of a refused ``project_dir``.

    A refusal that says nothing is indistinguishable from a start that
    never happened: the operator sees a plan that is not running and no
    reason why. Two traces are written, and **both are best-effort** —
    a refusal must never turn into a 500 because the log directory or
    the database happened to be unreachable.

    1. ``<plan_dir>/logs/execution_start.log`` — one appended line
       naming the offending path verbatim, so the reason can be read
       off the plan's own directory without the server's stdout.
    2. The ``plan_execution`` row — ``exec_status='failed'``,
       ``exec_pid=NULL``, ``stop_reason='project_dir_invalid'`` — so
       every consumer that reads the row sees a failed run instead of a
       plan that silently never started. ``create_if_missing=True``
       because a plan whose row was never bootstrapped has no other
       home for this state.

    Args:
        plan_id: The plan whose start was refused.
        plan_dir: ``plans/<id>/`` — where the log line goes.
        exc: The refusal, carrying ``project_dir`` and ``reason``.
    """
    try:
        log_dir = plan_dir / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        with (log_dir / "execution_start.log").open("a", encoding="utf-8") as handle:
            handle.write(
                f"{datetime.now().isoformat()} "
                f"project_dir_invalid plan={plan_id} "
                f"project_dir={exc.project_dir} reason={exc.reason}\n"
            )
    except Exception:  # noqa: BLE001 — a refusal must not become a 500
        _server.logger.exception(
            "execution_start: could not write the project_dir rejection log "
            "plan=%s project_dir=%s",
            plan_id,
            exc.project_dir,
        )

    try:
        from state_machine.db.connection import open as open_db
        from state_machine.db.schema import migrate
        from state_machine.repositories.execution_repository import (
            ExecutionRepository,
        )

        conn = open_db(_server._state_db_path())
        try:
            migrate(conn)
            ExecutionRepository(conn).update_fields(
                plan_id,
                create_if_missing=True,
                project_dir=exc.project_dir,
                exec_status="failed",
                stop_reason="project_dir_invalid",
                exec_pid=None,
            )
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — a refusal must not become a 500
        _server.logger.exception(
            "execution_start: could not persist the project_dir rejection "
            "plan=%s project_dir=%s",
            plan_id,
            exc.project_dir,
        )


# ---------------------------------------------------------------------------
# The single-instance guard — one executor per plan
# ---------------------------------------------------------------------------
#
# ``/start`` used to answer "is this plan already running?" from the
# in-memory handle alone (``server._execution_state``).  That answer
# dies with the backend: after a restart the dict is empty, the plan
# looks idle, and the start spawns a SECOND executor for a plan whose
# first one is still running.  Two executors on one plan is not a slow
# run — it is two runs writing the same task rows, the same git
# worktree and the same log file.
#
# The ledger (``backend/process_ledger.py``) is the durable record of
# what this backend started, so it — not the handle — is what the guard
# reads.  A record counts as *live* only while the kernel still has a
# process at that pid: a record whose process is gone is what a run
# that ended without writing its exit event leaves behind, and
# treating it as a running executor would block every later start of
# that plan for ever.  The reaper draws the same line when it sweeps.
#
# Two ways out:
#
#   * ``?force=true`` — sweep the plan's tree from the ledger first
#     (``reap_plan``) and start only if the sweep was clean.  A sweep
#     that could not take everything down means the plan may still be
#     running, and starting on top of a survivor is the two-executor
#     situation the guard exists to prevent.
#   * no force — the ledger names the pids that are still running.
#
# Either way the answer is a FACT and not a verdict: the route reports
# whether an executor is alive, and the authority decides whether the
# plan may start.  The two questions are asked in that order, and the
# first one — "may this plan start here?" — is not allowed to hide
# behind the second.  A refusal spawns nothing either way.

#: The reason written on the ledger events of a forced start's sweep.
START_FORCE_REAP_REASON = "start_force"

#: The plan-directory member that says "this plan came from the import
#: lane".  The import lane writes the caller's upstream material there
#: verbatim (``fast_lane.store_import_payload``); no other lane writes
#: that file, so its presence is the only evidence of where the plan came
#: from.
#:
#: The name is spelled out here rather than imported because TWO modules
#: carry a copy of the constant (``fast_lane.IMPORT_PAYLOAD_FILENAME``
#: and ``tasks_generator.IMPORT_PAYLOAD_FILENAME``) -- picking one of
#: them would be arbitrary, and the plan directory's member name is a
#: contract between the lane that writes it and the lane that reads it.
IMPORT_PAYLOAD_FILENAME = "import.json"


def _owner_is_alive(record: Any) -> Optional[bool]:
    """Is the process that started this one still running?

    ``True`` — the owner names a live process.  ``False`` — the owner
    is gone.  ``None`` — we cannot tell, and an owner we cannot place
    is treated as an owner that might still be there.

    The owner is the backend that spawned the executor.  When that
    backend is killed (a SIGKILL leaves no chance to write an exit
    event), the executor — detached, in a session of its own —
    survives it, and from then on nothing owns it: it holds the
    plan's resources, and it answers every later start with "already
    running".

    The answer is "the owner pid names a process".  A **recycled** pid
    reads as alive, and that is the safe direction: a survivor we
    cannot prove is a survivor keeps blocking a start, while a live
    executor we wrongly called an orphan would be killed.
    """
    try:
        owner_pid = int(getattr(record, "owner_pid", 0) or 0)
    except (TypeError, ValueError):
        return None
    if owner_pid <= 0:
        # The ledger does not say who started it.  That is not a
        # licence to call it an orphan.
        return None
    if _is_own_pid(owner_pid):
        return True
    try:
        identity = probe_process_identity(owner_pid)
    except Exception:  # noqa: BLE001 - an unchecked owner is not a dead one
        return None
    if identity is None:
        return False
    return True
def _record_still_names_the_process(identity: Any, record: ProcessRecord) -> bool:
    """Whether the process behind a pid is still the one the ledger recorded.

    Pids are recycled: the process that owns a pid now may have nothing
    to do with this plan.  The ledger recorded when the process it
    started began, and the kernel says when the process behind the pid
    began — two start times that differ by more than the tolerance name
    two different processes.  That is the same bound
    ``service_manager._pid_reused`` uses, so the two subsystems agree on
    what "recycled" means.

    The command line is deliberately not part of this question.  A
    process may rewrite its own ``argv[0]`` after it starts — the macOS
    framework launcher re-execs the interpreter — and a command line
    that changed is still the same process: the start time does not
    move when it does.  The command line is what says whether a pid may
    be *signalled*; that is the reaper's question, and the reaper asks
    it before it signals anything.
    """
    if not record.create_time or identity.create_time is None:
        # The record cannot disprove anything: the kernel's answer stands.
        return True
    return (
        abs(float(identity.create_time) - float(record.create_time))
        <= CREATE_TIME_TOLERANCE
    )


def _live_executor_pids(plan_dir: Path) -> List[int]:
    """The pids the ledger says are still running as this plan's executor.

    Only the executor roles count.  A sub-agent or a VP service left
    behind is a leftover, not a second executor: blocking a start on
    one of those would refuse work that has nothing to do with them.

    A record whose pid names no process any more is not live — it is
    the leftover of a run that ended without writing its exit event.
    The kernel is asked, not the record: a pid on its own does not say
    whether the process behind it is still running.

    An executor whose **owner is gone** is not live either.  It
    outlived the backend that started it; nothing is running the plan
    through it, and counting it would answer every later start with
    ``already_running`` while the plan sits idle.  The survivor is
    swept by the startup reconcile — what this function must not do
    is treat it as work in progress.
    A pid that names a process is not the whole answer either: the
    process behind it may be a stranger that inherited the number.  The
    ledger's own record of when the process began is what says so — see
    :func:`_record_still_names_the_process`.  A recycled pid left in
    the ledger would otherwise refuse every start of this plan for good.
    """
    pids: List[int] = []
    for pid, record in sorted(ledger_live_records(plan_dir).items()):
        if record.role not in SPAWN_ROLES:
            continue
        identity = probe_process_identity(pid)
        if identity is None:
            continue
        if not _record_still_names_the_process(identity, record):
            # The pid is alive, but it is not the process this ledger
            # recorded: the pid was recycled.  Refusing a start on it
            # would block the plan on a stranger.
            continue
        if _owner_is_alive(record) is False:
            continue
        pids.append(int(pid))
    return pids


def _ownerless_executor_pids(plan_dir: Path) -> List[int]:
    """The live executor records whose owner is gone.

    These are the survivors: executors that outlived the backend that
    started them.  They are the ones the startup reconcile has to
    sweep, and the ones that must NOT be counted as "already running"
    when the next start asks.

    The kernel is asked twice: once whether the executor is still
    there, and once whether its owner is.  A record that says nothing
    about its owner (``owner_pid`` of zero) is never one of these —
    an owner we cannot place is not an owner we can call dead.
    """
    pids: List[int] = []
    for pid, record in sorted(ledger_live_records(plan_dir).items()):
        if record.role not in SPAWN_ROLES:
            continue
        if probe_process_identity(pid) is None:
            continue
        if _owner_is_alive(record) is not False:
            continue
        pids.append(int(pid))
    return pids


def _reap_survivor_pids(outcome: Any) -> List[int]:
    """The pids a sweep could not take down.

    The survivors are the processes that are still running (a SIGKILL
    that did not land) and the ones the reaper could not even identify
    ("not known to be ours" is not a licence to kill, so they are
    reported instead).  The shape is the stop's: ``(clean, pids)``.
    """
    survivors: List[int] = []
    for entry in list(outcome.failed) + list(outcome.unknown):
        if not isinstance(entry, dict):
            continue
        try:
            survivors.append(int(entry.get("pid")))
        except (TypeError, ValueError):
            continue
    return survivors


def _resolve_reap_grace() -> float:
    """The SIGTERM grace window a sweep gets.

    The same window the stop gets (``PDT_STOP_GRACE_SECONDS``): it is
    one knob for "how long a process has to die on its own", and a
    forced start that used a second rule would be a second rule to
    remember.
    """
    grace = _resolve_stop_grace()
    if grace is None:
        return DEFAULT_GRACE_SECONDS
    return grace


def _start_force_sweep(plan_dir: Path, plan_id: str) -> Tuple[bool, List[int]]:
    """Sweep the plan's tree for a forced start.

    Returns ``(clean, surviving_pids)`` — the same pair the stop
    answers with, so the two endpoints speak one vocabulary.
    """
    try:
        outcome = reap_plan(
            plan_dir,
            plan_id,
            reason=START_FORCE_REAP_REASON,
            grace_seconds=_resolve_reap_grace(),
        )
    except Exception:  # noqa: BLE001 — a failed sweep must not start a second executor
        _server.logger.exception(
            "execution_start: could not sweep the plan's tree plan=%s",
            plan_id,
        )
        # The sweep is what says the tree is dead.  A sweep that did
        # not run says nothing, and "nothing" is not "dead".
        return False, []
    return outcome.clean(), _reap_survivor_pids(outcome)


def _start_executor_liveness(
    plan_id: str, plan_dir: Path, *, force: bool
) -> Tuple[bool, Dict[str, Any]]:
    """Is somebody already working on this plan?  The facts, not a verdict.

    The authority decides whether the plan may start; this only says
    whether an executor is alive.  The two questions are asked in that
    order, and the answer to the first one must not be hidden behind
    the answer to the second one.

    ``force`` is the operator saying "reclaim the plan first": the tree
    is swept from the ledger, and the start continues only if that
    sweep was clean.  A sweep that did NOT come back clean means the
    plan may still be running — "we could not prove it is dead" is not
    "it is dead" — so the answer is "yes, it may be running".
    """
    if force:
        clean, survivors = _start_force_sweep(plan_dir, plan_id)
        if clean:
            return False, {}
        return True, {
            "pids": list(survivors),
            "detail": "the forced sweep did not come back clean",
        }

    live_pids = _live_executor_pids(plan_dir)
    if not live_pids:
        return False, {}
    return True, {"pids": list(live_pids)}


def _mirror_executing_phase(plan_dir: Path) -> None:
    """Mirror the legacy PlanState transition to ``executing``.

    The state-machine row is the source of truth for the phase; the
    JSON mirror keeps the legacy consumers happy.  A plan in a terminal
    phase is forced back to ``queued`` first — the phase a
    re-execution lands in must be one the start whitelist accepts.
    """
    ps = _server.PlanState(plan_dir)
    try:
        ps.transition_to("executing")
    except ValueError:
        current = ps.get_current_phase()
        if current in (
            "completed", "verification_passed", "verification_loop_stopped",
        ):
            # 2026-10-25 (R10): the phase must be ``queued``, the only
            # waiting phase the start whitelist accepts.
            ps.force_set_phase("queued")
            ps.transition_to("executing")
        else:
            raise


def _retire_failure_reviews_after_phase_change(
    plan_id: str,
    previous_phase: Optional[str],
    new_phase: Optional[str],
) -> None:
    """Retire the plan's failure review after its phase write landed.

    The **rule** is not this module's: it lives in
    :func:`failure_review.retire_failure_reviews_on_phase_change` — the
    same rule the plan state's transition machinery, its forced writes
    and the routing repository's compare-and-set all go through.  This
    function is only the wiring for the one path those three cannot
    see: the authority's own phase write.

    **Why the authority's write needs its own wiring.**  The authority
    writes the new phase inside its own transaction, and the legacy
    mirror (:func:`_mirror_executing_phase`) reads the phase **back**:
    by the time the mirror runs, the row already carries the new phase,
    so the mirror's transition is a no-op (``current == phase``) and
    the retirement that rides on the transition never happens.  The
    question about the failure the plan just re-entered would stay
    pending — and a pending question holds the plan's schedule shut
    behind it (``hitl_pending``), so the plan that was just started
    could not be scheduled again.

    So the phase the plan was in is read **before** the write, and the
    retirement runs **after** the write landed.  Same rule, same
    judgement, one more call site.

    The retirement must never fail this start over: a review that
    cannot be retired is a question that stays pending, which is the
    safe direction.
    """
    try:
        failure_review.retire_failure_reviews_on_phase_change(
            plan_id, previous_phase, new_phase,
        )
    except Exception:  # noqa: BLE001 — a review that cannot be retired is not a failure.
        _server.logger.warning(
            "[execution] the failure reviews of plan %s could not be retired",
            plan_id,
            exc_info=True,
        )


# ---------------------------------------------------------------------------
# The generation this turn owns the plan with
# ---------------------------------------------------------------------------
#
# 2026-11-13: a turn that runs the plan's tasks is one executor's turn
# with the plan, and every turn has its own number.  The number is
# what tells a late ending from an on-time one: a run that wakes up
# after the next turn took over carries a number the row has moved
# past, and its ending is discarded.
#
# The number is minted in the transaction that writes the executor's
# identity, so "which turn is current" and "who owns the plan" cannot
# disagree.  See :mod:`state_authority`.


def _write_execution_terminal(
    plan_dir: Path,
    plan_id: str,
    phase: str,
    *,
    epoch: Optional[int],
    force: bool = False,
) -> bool:
    """The run's ending — written only if this run still owns the plan.

    The write carries the generation the run was given, and the row
    says which generation is current.  A run that was overtaken writes
    nothing: its ending belongs to a turn that is over, and the plan
    has moved on since.  The phase neither advances nor retreats.

    ``force=True`` writes the phase even when the plan is in no state
    that has a legal edge into it: a plan that was still ``ready``
    when the server went down has no legal transition into ``failed``,
    and the run is over either way.

    ``False`` when the ending was refused.  The refusal is logged,
    because a run that comes back and finds its ending discarded is
    exactly the thing an operator needs to see.
    """
    from state_machine.repositories.routing_repository import ConflictError

    try:
        ps = _server.PlanState(plan_dir)
        # 2026-11-13: the ending belongs to the generation this run was
        # given.  The PlanState carries it, so the write is checked
        # against the row inside the transaction that performs it.
        ps.executor_epoch = epoch
        if force:
            if ps.get_current_phase() not in _server._TERMINAL_PHASES:
                ps.force_set_phase(phase)
            return True
        ps.transition_to(phase)
    except ConflictError as exc:
        _server.logger.warning(
            "[execution] the run's ending was REFUSED plan=%s phase=%s — "
            "the run's generation is no longer the current one (%s)",
            plan_id,
            phase,
            exc,
        )
        return False
    return True


@router.post("/api/execution/{plan_id}/start", deprecated=True)
def start_execution(
    plan_id: str,
    req: _server.StartExecutionRequest = _server.StartExecutionRequest(),
    force: bool = False,
):
    """Start autonomous task execution as a background subprocess.

    **DEPRECATED (2026-12-08) — use** ``POST /api/plan/{plan_id}/lifecycle/start``.

    This endpoint names the side in its URL, so a caller has to know
    whether it wants the execution side or the verification side before
    it can pick one. The facade says "start this plan" and the backend
    decides — by who is running right now, and by the plan's current
    phase. The endpoint keeps working (external callers still use it);
    it carries a ``Deprecation: true`` header, an OpenAPI ``deprecated``
    flag, and a warning in the log naming the successor.

    Refusal contract:

      0. A start that the plan does not allow is refused with HTTP 409
         and ONE envelope: ``{"error": {"code", "current_phase",
         "version"}}``.  The ``code`` is a member of a closed enum, so
         a caller can branch on it without parsing prose —
         ``STATE_NOT_ALLOWED`` when the plan's phase does not allow
         the start, ``EXECUTOR_RUNNING`` when the phase allows it but
         an executor is already working on the plan.  The two are
         different facts and they get different codes: "somebody is
         running" is not an answer a caller can act on when the truth
         is "this plan may not start here".  Neither refusal spawns
         anything, and neither moves the plan's phase or its version.

    State-machine contract (architecture decision point 3):

      1. Reject archived plans with HTTP 410.
      2. The authority decides, in ONE transaction: it asks the phase
         FIRST (``_EXECUTION_START_SOURCE_PHASES`` — the only
         legitimate states from which ``start`` may succeed) and the
         executor SECOND, and it moves the phase to ``executing`` and
         mints the turn's generation in that same transaction.  A
         concurrent second ``start`` sees ``current_phase`` already at
         ``executing``, which is not a source phase, and is refused
         with ``STATE_NOT_ALLOWED``.
      3. Persist ``project_dir`` and ``exec_pid`` via
         :meth:`ExecutionRepository.update_fields`.  The workflow
         phase is *not* written here — step 2's authority call owns it
         (schema v6: one phase column, one owner).  The transition is
         wrapped in the repository's own
         ``BEGIN IMMEDIATE`` transaction so partial writes are
         impossible.

    Resume contract (architecture decision point 4):

      4. A plan that was *stopped* has a pause checkpoint on disk. The
         start continues it: the checkpoint carries the project
         directory the work was happening in (so the operator does not
         have to repeat it, and the request body cannot redirect it),
         and it says per task whether that task continues in its own
         session or is re-run whole. Only the tasks that continue in a
         session are handed to the executor, through
         ``PDT_RESUME_SESSIONS``. A resumed start answers with
         ``resumed`` / ``resume_strategy`` / ``resume_plan`` on top of
         the four fields every start answers with; a fresh start keeps
         the response it has always published. The checkpoint is
         retired only once the executor has been spawned.
    """
    from datetime import datetime
    from state_machine.db.archive_scan import CUTOFF_2026_08_05, classify_plan
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.execution_repository import (
        ExecutionRepository,
        PlanNotFoundError as ExecPlanNotFoundError,
    )
    # The authority is the single writer of the plan's row: it is the
    # only thing that may say whether this plan may start, and it says
    # it in a code the caller can branch on.
    import state_authority as _state_authority

    # The deprecation warning goes on **first**: a caller that is told the
    # endpoint is on its way out has to be told it even when the start is
    # refused. (The ``Deprecation`` header rides on the route class, so
    # it is on the answer whatever the answer is.)
    log_deprecated_endpoint(
        _server.logger, "POST /api/execution/{plan_id}/start",
        LIFECYCLE_START_PATH, plan_id,
    )

    plan_dir = _server._plan_dir(plan_id)

    # --- The stopping gate ---------------------------------------------
    # A plan that is being stopped cannot be started.  The stop is a
    # process: its own background layer is shutting the plan's work
    # down right now, and a start would race it — a second executor on
    # a plan that is being torn down, and a resume point written from
    # under the running one.
    #
    # The gate is the FIRST thing this endpoint does, on purpose.  A
    # refusal must not touch the plan's work: the single-instance guard
    # below can sweep the plan's tree, and a sweep that races the
    # stop's own shutdown is the very race this gate exists to prevent.
    # It also must not depend on anything the request carries — a start
    # that is refused because of the *plan* is refused the same way
    # whatever the body says.
    #
    # The refusal names the reason.  "conflict" sends the operator to
    # look at the phase; "plan_user_stopping" says a stop is in
    # progress and that the start will work once the stop is over.
    if _plan_is_stopping(plan_id, plan_dir):
        return JSONResponse(
            status_code=409,
            content={"detail": {"error": "plan_user_stopping"}},
        )

    tasks_file = plan_dir / "tasks.json"
    if not tasks_file.exists():
        raise HTTPException(404, "Tasks not found — generate tasks first")

    # VP-006: block execution while the PRD is a placeholder.
    _server._reject_if_placeholder_prd(plan_dir, plan_id)

    # --- Step 1: archived-plan guard (pre-CAS, returns 410) ------------
    if classify_plan(plan_dir, CUTOFF_2026_08_05) == "archived":
        return JSONResponse(
            status_code=410,
            content={"error": "archived"},
        )

    # --- The resume point ---------------------------------------------
    # 2026-10-20: a plan that was stopped has a checkpoint on disk. It
    # is read before anything is written, because it decides two things
    # this start has to get right: where the work continues (the
    # checkpoint's project directory) and which tasks continue *in*
    # their own session (the ones the interruption left usable).
    checkpoint = _read_execution_checkpoint(plan_dir)
    resumed = checkpoint is not None
    resume_strategy = _RESUME_FULL_RERUN
    resume_plan: List[Dict[str, Any]] = []
    resume_sessions: Dict[str, str] = {}
    if resumed:
        (
            resume_strategy,
            resume_plan,
            resume_sessions,
        ) = _resolve_resume_plan(checkpoint)

    # The three resume fields are part of the answer *when there was a
    # resume point to answer about*. A fresh start keeps the response
    # it has always published — the four-key contract the endpoint's
    # own field-contract test pins — and a resumed start adds what it
    # continued and why.
    resume_fields: Dict[str, Any] = (
        {
            "resumed": True,
            "resume_strategy": resume_strategy,
            "resume_plan": resume_plan,
        }
        if resumed
        else {}
    )

    # project_dir is REQUIRED (audit 2026-07-16): the previous
    # default of ``<plan_dir>/project`` silently created empty
    # commits in this repository, because that subdirectory lives
    # inside this git repo while the actual work went elsewhere — the
    # operator's real project working tree. The default + relative-path
    # fallback meant ``{"project_dir": "frontend-app"}`` (or an
    # empty body) would commit into a "ghost" project subdirectory that
    # the executor's git operations then picked up — but the work itself
    # was in a different working tree, so the commits came out empty.
    #
    # Failure-mode audit (2026-07-16): eleven empty ``[task-N]`` commits
    # replayed onto this repo's main branch. All carried the
    # "Files changed: (No files changed)" marker because the
    # frontend code lived in a separate working tree.
    #
    # Fix: refuse the request when ``project_dir`` is missing. The
    # operator must explicitly point at the real project location.
    #
    # 2026-10-20: a *paused* plan is the one case where the operator
    # does not have to say it again. The resume point carries the
    # directory the work was happening in, and it wins over the request
    # body — a resume that ran somewhere else would continue a task in
    # a directory it was never written for. Without a resume point the
    # guard below is unchanged.
    _requested_project_dir = (req.project_dir or "").strip()
    _checkpoint_project_dir = str(
        (checkpoint or {}).get("project_dir") or ""
    ).strip()
    _raw_project_dir = _checkpoint_project_dir or _requested_project_dir
    if not _raw_project_dir:
        raise HTTPException(
            400,
            "project_dir is required. Provide the absolute path to "
            "the project directory where the executor should "
            "checkout / commit. Defaulting to a relative path "
            "silently produces empty commits in the wrong git "
            "repo (audit 2026-07-16)."
        )
    project_dir = Path(_raw_project_dir).expanduser().resolve()

    # Refuse to execute inside the backend/ directory to prevent modifying
    # running service code. Both roots come from ``server``: derived from
    # ``__file__`` here they would point at ``backend/routes/`` instead.
    _self_root = _server._PROJECT_ROOT
    _backend_dir = _server._BACKEND_DIR
    if project_dir == _backend_dir or _backend_dir in project_dir.parents:
        raise HTTPException(
            400,
            f"拒绝在 backend/ 目录内执行（{_backend_dir}）。"
            " 请指定其他目录，避免执行过程修改正在运行的服务代码。",
        )
    # Only ``backend/`` is refused above; the repository root itself is
    # allowed, since a plan may legitimately create new subdirectories
    # there.

    # The directory the executor works in must already exist, and must
    # really be a directory. This used to be
    # ``mkdir(parents=True, exist_ok=True)``, which turned a typo — or a
    # worktree that had been removed — into a silently created empty
    # directory, and the real error only surfaced much later as a
    # confusing "no such file" from inside the subprocess.
    #
    # The check runs BEFORE the routing CAS, so a refused start leaves
    # the plan in the phase it was in (never ``executing``) and never
    # reaches the spawn. ``validate_project_dir`` is the single
    # definition of "usable working directory" (see
    # ``backend/project_dir_guard.py``) — it never creates anything.
    try:
        project_dir = validate_project_dir(project_dir)
    except ProjectDirInvalidError as exc:
        _record_project_dir_rejection(plan_id, plan_dir, exc)
        raise HTTPException(400, str(exc))

    # --- The single transaction entry: the authority decides ---------
    # The plan may start or it may not, and the answer is the
    # authority's to give: it reads the row, it asks the phase FIRST
    # and the executor SECOND, and it does both inside the ONE
    # transaction that moves the phase and mints this turn's
    # generation.  A refusal therefore moves nothing — no phase, no
    # version, no generation — and spawns nothing.
    #
    # The executor's liveness is a FACT the authority is told, not a
    # verdict the route renders.  Asking the ledger first and refusing
    # here is what let "the phase forbids it AND somebody is running"
    # answer "already running", which is not an answer a caller can
    # act on: the plan is not busy, it is forbidden.
    #
    # It runs AFTER the request is known to be well-formed (a start
    # that cannot name a working directory must not kill a running
    # executor on its way to a 400).
    _executor_running, _executor_detail = _start_executor_liveness(
        plan_id, plan_dir, force=force,
    )

    # State is persisted directly in plans/{plan_id}/tasks.json via --tasks-file

    # Per-PRD-DP-1 + arch-DP-7: resolve the effective sync_targets list.
    # ``None`` (or a missing field from old callers) falls back to the
    # Telegram default; ``[]`` is an explicit "no sinks" value and is
    # preserved verbatim.
    effective_sync_targets: List[str] = (
        ["telegram"] if req.sync_targets is None else list(req.sync_targets)
    )

    # --- Step 2: the authority's single transaction entry --------------
    # ONE transaction decides the whole start: the phase (asked FIRST),
    # the executor (asked SECOND), the move to ``executing`` and the
    # minting of this turn's generation.  A refusal writes nothing at
    # all — no phase, no version, no generation — and spawns nothing.
    #
    # The double-start guard (bug 2) is a consequence of the phase
    # check, not a separate rule: the second caller sees
    # ``current_phase='executing'``, which is NOT in the source phases,
    # so the authority refuses it with ``STATE_NOT_ALLOWED``.
    #
    # 2026-11-13: the plan is being executed, so this turn owns it.
    # The row says so, in the row's own words: the turn's number
    # becomes the row's ``executor_epoch``.  The number is what the
    # run's ENDING is checked against — a run that comes back after
    # the next turn took over carries a number the row has moved past,
    # and its ending is discarded instead of landing on a plan that is
    # not its own.  It is minted in the same transaction as the move,
    # because "which turn owns the plan" and "the phase says the plan
    # is executing" cannot be allowed to disagree.
    backend_dir = _server._BACKEND_DIR
    execution_epoch: Optional[int] = None
    # The phase the plan is in **before** the authority's write.  The
    # authority writes the new phase inside its own transaction and the
    # mirror below reads the phase back, so the phase the plan is
    # leaving is only knowable here — and the failure review is about
    # the phase the plan was **in**.
    #
    # It is read through the failure-review module's own reader
    # (:func:`failure_review.failure_review_phases`), which is the same
    # reader the retirement rule's vocabulary comes from: the phase
    # that is compared is the phase that was read.  It is deliberately
    # **not** read through ``server.PlanState`` — the start path's
    # only use of that class is the mirror's transition, and widening
    # the contract every stand-in for it has to model would be a change
    # to the callers, not to the rule.
    previous_phase = failure_review.failure_review_phases(
        [plan_id]
    ).get(plan_id)
    try:
        _handle = _state_authority.start_stage(
            plan_id,
            role="execution",
            target_phase="executing",
            # 2026-09-15: ``queued`` is the phase a
            # queued plan carries — the scheduler starts it from here, so
            # the admission must accept it alongside the manual ``ready``
            # gate and the terminal re-entry phases.
            allowed_source_phases=_server._EXECUTION_START_SOURCE_PHASES,
            # The move is a MIRROR of a decision the workflow made
            # elsewhere (the start may begin from these phases), so the
            # edge tables are not consulted — exactly what the routing
            # CAS has always done.
            enforce_transition=False,
            executor_running=_executor_running,
            executor_detail=_executor_detail,
        )
    except _state_authority.StageRefused as exc:
        _result = exc.result
        if str((_result.detail or {}).get("reason") or "") != (
            "the plan has no routing row"
        ):
            # A refusal the authority made: ONE envelope, ONE code.
            # The code says WHICH fact it was — the phase does not
            # allow this stage, or an executor is already running —
            # and the phase and the version say which state refused.
            return JSONResponse(
                status_code=409,
                content=_state_authority.refusal_body(_result),
            )
        # The plan is unknown to the state-machine (never went through
        # bootstrap).  Fall back to the legacy transition so the
        # executor can still run for legacy plans whose routing row was
        # never inserted.  The turn then runs unguarded, which is what
        # every writer did before the generation existed.
        execution_epoch = None
        _mirror_executing_phase(plan_dir)
    else:
        execution_epoch = int(_handle.epoch)
        _server.logger.info(
            "[execution] the turn owns the plan plan=%s generation=%s",
            plan_id,
            execution_epoch,
        )
        # Mirror the legacy PlanState transition so consumers that
        # still read plan_state.json (and downstream routes that
        # derive status from it) see ``current_phase == 'executing'``.
        # The state-machine row is the source of truth; the JSON mirror
        # keeps the legacy consumers happy.
        _mirror_executing_phase(plan_dir)
        # The authority's write already moved the phase, so the mirror
        # above had nothing to transition **from** — its transition is
        # a no-op, and the retirement that rides on a transition never
        # runs.  The failure review about the failure this start
        # re-entered is settled here instead, on the same shared rule
        # every other phase write uses.
        _retire_failure_reviews_after_phase_change(
            plan_id, previous_phase, "executing",
        )

    # Kill any existing execution for this plan.
    #
    # It happens AFTER the authority admitted the start: a refusal is a
    # refusal and not a stop, and it must not take a running executor
    # with it.
    existing = _server._execution_state.get(plan_id, {})
    proc = existing.get("process")
    if proc and proc.poll() is None:
        _server._kill_process_tree(proc)

    logs: deque = deque(maxlen=2000)
    state = {
        "status": "running",
        "logs": logs,
        "project_dir": str(project_dir),
        "process": None,
        # The start time names an instant, so it has to say which one:
        # a naive local stamp is read as UTC by every reader that is
        # not on this machine's timezone, and the age computed from it
        # is wrong by this machine's offset.  ``_utc_now_iso()`` writes
        # the same instant with its offset attached.
        "started_at": _utc_now_iso(),
        "ended_at": None,
        "pid": None,
        "stop_reason": None,
        "sync_targets": effective_sync_targets,
    }
    _server._execution_state[plan_id] = state

    # --- Step 2b: clear the cooperative cancel flag --------------------
    # 2026-10-23: a stop flips ``verification_cancel`` for this plan
    # (see ``_stop_running_execution``) so that the verification chain
    # does not re-enter behind the operator's back. A start is the
    # operator saying "go again" — so the flag has to go with it.
    #
    # Without this, P1 would be a one-way door: every later start of
    # this plan would be born cancelled, and the verification chain
    # would exit at its first check (verification_loop.py) and never
    # run a round again. The two halves are one contract: the stop
    # sets the flag, the start clears it.
    #
    # It is cleared AFTER the routing CAS (so a rejected start — 409 —
    # does not silently un-cancel a plan that was never restarted) and
    # BEFORE the spawn (so the executor that is about to run is not
    # born cancelled). Mirrors ``routes/verification.py``'s
    # repair-resume path.
    try:
        import verification_cancel
        verification_cancel.clear(plan_id)
    except Exception:  # noqa: BLE001 — a stale flag must not abort the start
        _server.logger.exception(
            "execution_start: could not clear the verification cancel "
            "flag plan=%s", plan_id,
        )

    # Spawn the subprocess synchronously so the pid is known at return time
    # 2026-09-06:
    # Route this through the shared :func:`_spawn_executor_subprocess`
    # helper so ``start_execution`` and ``_run_repair_execution`` share
    # one spawn pattern (stdout → log file, no PIPE-buffer deadlock).
    #
    # 2026-09-22: for a plan that declared no workspace, ``project_dir``
    # (above) is the only declaration in the system — write it onto the
    # tasks before the executor reads them. See ``_adopt_run_project_dir``.
    _adopt_run_project_dir(plan_dir, project_dir, tasks_file)
    try:
        process, log_path = _server._spawn_executor_subprocess(
            plan_id=plan_id,
            backend_dir=backend_dir,
            project_dir=project_dir,
            tasks_file=tasks_file,
            tool=req.tool,
            # Only a resumed plan carries sessions: a fresh start has
            # nothing to continue, and an empty mapping would say so
            # just as well — but passing nothing keeps the fresh
            # executor's environment exactly as it was.
            extra_env=_resume_env(resume_sessions) if resumed else None,
        )
        state["log_path"] = str(log_path)
    except OSError as exc:
        # Process spawn failed (binary missing, exec permission, etc.).
        # The HTTP request should still return 200 — the failure is
        # recorded into execution.json with status='failed' so the
        # caller can poll /api/execution/{id}/status.
        _server.logger.exception(
            "subprocess.Popen failed for plan %s: %s", plan_id, exc
        )
        # The executor never came up: that is a terminal failure.
        #
        # 2026-09-13: the row is written with ``create_if_missing=True``
        # (same rationale as the Step-3 persist below): when spawn fails,
        # Step 3 never ran, so no ``plan_execution`` row exists and the
        # ``update_status`` call used here raised ``ExecPlanNotFoundError``
        # and silently persisted nothing — the failed run left zero trace
        # in SQLite. ``stop_reason`` is persisted too since this branch
        # creates the row fresh.
        state["status"] = "failed"
        state["stop_reason"] = "process_died_unexpectedly"
        state["ended_at"] = datetime.now().isoformat()
        _write_failed_row(
            plan_id, "process_died_unexpectedly", create_if_missing=True,
        )
        # 2026-11-13: the ending carries the turn's generation, so a
        # run that was overtaken writes nothing.
        _write_failed_phase(plan_dir, epoch=execution_epoch)
        # The failure is announced to a human like any other — after the
        # terminal writes, so the announcement can neither delay nor
        # change them.
        failure_review.announce_failure(
            plan_id, plan_dir=plan_dir,
            stop_reason="process_died_unexpectedly",
        )
        # The resume point is deliberately NOT consumed here: nothing was
        # continued, so the interruption is still the truth about what
        # was interrupted.
        return {
            "status": state["status"],
            "pid": None,
            **resume_fields,
        }
    state["process"] = process
    state["pid"] = process.pid

    # 2026-10-20: the executor is up — the resume point has been
    # honoured, so it is retired. A resume is single-shot: without the
    # delete, a restart loop would re-consume the same interruption on
    # every attempt and the plan would never move past it.
    if resumed:
        _consume_execution_checkpoint(plan_dir)

    # NOTE: the immediate "running" persist that used to live here is
    # redundant with the ``update_fields(exec_status="running", exec_pid=...)``
    # call below — that single write covers both fields atomically. The
    # legacy JSON-only fallback (ExecPlanNotFoundError) is handled by
    # the same exception branch.

    # --- Step 3: persist project_dir + exec_pid into plan_execution ----
    # We persist AFTER spawn so exec_pid is the real subprocess pid
    # rather than None.  The write uses ExecutionRepository's own
    # BEGIN IMMEDIATE txn so the read-modify-write is race-free.
    #
    # 2026-09-13: ``create_if_missing=True`` so a plan whose
    # ``plan_execution`` row was never created by the bootstrap
    # (the legacy path tolerated above via RoutingPlanNotFoundError /
    # ExecPlanNotFoundError) still persists its run state. Without
    # this the ExecPlanNotFoundError branch below silently skipped the
    # write, leaving ``exec_pid`` / ``exec_status`` / ``project_dir``
    # in-memory only — a server restart lost them and
    # ``_recover_execution_states`` could not restore the plan. That is
    # the same crash-recovery hole the now-removed ``execution.json``
    # write used to cover, reintroduced when the JSON file was retired.
    try:
        persist_conn = open_db(_server._state_db_path())
        migrate(persist_conn)
        # 2026-12-21: a reason belongs to the run that wrote it, and
        # this write is the one that says "a run has started".  It
        # therefore clears the column in the same breath: a row that
        # keeps the PREVIOUS run's reason (the server's shutdown, say)
        # answers "why did this run stop?" with the previous run's
        # answer, for as long as this run lasts.
        #
        # 2026-12-22: the clear is NARROWED by reason.  The shutdown
        # reason names the PARK state, so it must not survive into a
        # normal round; a reason with a different meaning — the
        # startup reconcile's ``startup_reconcile`` — belongs to a
        # different semantic and is left alone (the contract
        # ``update_status``'s "None means leave it" already protects).
        # ``clear_stop_reason_if`` is the one door that says "take this
        # reason off the row, and only this one".
        from shutdown_checkpoint import SHUTDOWN_STOP_REASON

        ExecutionRepository(persist_conn).clear_stop_reason_if(
            plan_id,
            reason=SHUTDOWN_STOP_REASON,
            create_if_missing=True,
            project_dir=str(project_dir),
            exec_pid=process.pid,
            exec_status="running",
            started_at=state["started_at"],
        )
        persist_conn.close()
    except ExecPlanNotFoundError:
        # Unreachable with create_if_missing=True (the upsert never
        # raises PlanNotFoundError); kept as a defensive no-op so a
        # future re-read does not mistake it for the authoritative path.
        if persist_conn is not None:  # type: ignore[possibly-undefined]
            try:
                persist_conn.close()
            except Exception:
                pass

    # --- Step 4: the new round takes the old crash with it -----------
    # The crash of the previous round lives in the plan's ``flags``
    # column, and nothing took it out again — so a plan that crashed
    # in one round and ran in the next carried the old crash through
    # the new round, and a reader of the row could not tell which
    # round the crash belonged to.  The boundary between the rounds is
    # this start, so this is where the old crash is cleared.
    #
    # It runs *after* the spawn succeeded: a start that never got an
    # executor up did not begin a round, so it must not clear the
    # previous round's crash.
    #
    # Clearing never blocks this start: the helper swallows its own
    # failures, and this guard covers the ones it cannot see (an import
    # that does not resolve, a helper that was replaced by something
    # that raises).  A leftover flag is much better than a start that
    # fails over it — the run is already up.
    try:
        _clear_crash_flags(plan_id)
    except Exception:  # noqa: BLE001 — a leftover flag must not fail a start
        _server.logger.warning(
            "crash_flags_clear_failed plan=%s", plan_id, exc_info=True,
        )

    def _run():
        try:
            # 2026-09-06:
            # stdout/stderr are now redirected to a log file by
            # :func:`_spawn_executor_subprocess` (not PIPE), so the
            # drain loop is unnecessary — the subprocess can write
            # unbounded amounts without blocking. We only wait for
            # it to exit, then read the log file on demand from
            # ``GET /api/execution/{id}/status`` (via state["log_path"]).
            process.wait()
            # 2026-09-11 plan v11 (watchdog race fix):
            # Mark executor as "finished cleanly" IMMEDIATELY after
            # ``process.wait()`` returns, BEFORE any in-memory state
            # mutation (line 5976+). The HeartbeatMonitor's 30s
            # ``_lazy_check_execution`` tick probes the PID via
            # ``os.kill(pid, 0)``; if the subprocess died in the
            # ~30ms window between ``process.wait()`` returning and
            # the success path writing ``state["status"]="completed"``
            # (line 6163), the watchdog fires ``_mark_failed_dead``
            # and races the success path, leaving the state machine
            # stuck at ``terminal_failed`` even though the executor
            # returned 0. Setting the flag here lets the watchdog
            # distinguish "PID gone but success path is processing
            # the result" from "PID gone because executor truly
            # crashed". See ``test_execution_watchdog_race`` for
            # the contract.
            state["executor_finished_cleanly"] = True
            state["executor_returncode"] = process.returncode
            # 2026-10-30: the executor is gone — record the exit before
            # anything else touches the run's state, so the ledger and
            # the database cannot disagree about whether the pid is
            # still running. It is written *after* ``process.wait()``
            # (the process really has ended — an exit for a process that
            # is still running would be a lie) and *before* the status
            # persist further down (so a crash in between leaves an exit
            # on record rather than a pid that still looks live).
            _ledger_write_exit(
                plan_dir,
                process.pid,
                process.returncode,
                detail="executor_finished",
            )
            # 2026-11-08: the executor may have been killed before it
            # could write anything down — a SIGKILL leaves nothing
            # behind, and the questions that follow ("which task was
            # running?", "how long had it been up?") have no answer
            # unless somebody writes it down.  The parent is the one
            # process that outlives the executor, so the parent writes
            # the fallback and records it in the plan's flags.
            #
            # It is written *before* the status branches below: the
            # scene of the death is evidence about the run, and the
            # branches are what decide what the run's status becomes.
            # Nothing here touches ``state["stop_reason"]`` — the
            # reason the run ended is the watcher's to write.
            _crash_report = _finalize_executor_forensics(
                plan_id,
                plan_dir,
                process,
                started_at=state.get("started_at"),
            )
            # A crash that killed the executor before it dispatched
            # anything is a *startup* crash, and the fault may be in the
            # framework's own startup path.  The crash-analysis lane
            # says so and routes it; this route does not decide.
            if _crash_report:
                _route_startup_crash(
                    plan_id, plan_dir, project_dir, _crash_report
                )
            # 2026-11-03: the hand-off used to hang off a *mutable
            # in-memory* status.  ``state["status"]`` is written by
            # other code paths while the executor is still alive
            # (``stop_execution`` writes ``"stopped"``, the pause path
            # writes ``"pausing"``).  On 2026-11-03 the status drifted
            # to ``"stopped"`` while the executor subprocess was still
            # running; the subprocess then exited 0 and the whole
            # completion branch below — the auto-verification hand-off
            # included — was skipped, silently: no log line, no
            # verification round, the plan just stopped.
            #
            # The gate is therefore re-based on facts that survive such
            # a drift:
            #
            #   rc == 0  AND  pending_or_unstarted == 0  AND  no quota marker
            #
            # ``rc`` is the subprocess' own exit code, the pending count
            # is read from the runtime overlay cross-checked against
            # ``tasks.json``, and the quota marker is read from
            # ``tasks.json``'s top-level ``stop_reason``.  None of the
            # three can be flipped by a concurrent writer between the
            # exit and the hand-off.
            #
            # The "status is still running" case keeps its original
            # behaviour verbatim (all three rc branches, including the
            # partial-completion and quota-park dispositions).
            _status_at_exit = state["status"]
            _unfinished_at_exit = None
            _durable_completion = False
            # 2026-11-03: the durable facts above are *stable*.  The
            # executor's exit code is still 0 when the completion
            # branch is entered a second time, the plan still has
            # nothing pending and still carries no quota marker — so
            # every one of them still says "hand off", and a second
            # verification round starts against a plan that has already
            # been handed off.  The material is explicit: the hand-off
            # may happen only once.
            #
            # The one-shot latch lives in the run's own in-memory state
            # (``_execution_state``) — no new database column, no
            # migration.  It is written *before* the hand-off call (so a
            # verification loop that raises cannot be retried into a
            # second round) and read back here (so the second entry
            # skips).
            _already_handed_off = bool(
                state.get("_auto_verification_handoff_started")
            )
            if _status_at_exit != "running" and process.returncode == 0:
                # ``_count_unfinished_tasks`` is defensive: an
                # unreadable ``tasks.json`` yields all zeros, i.e.
                # "nothing detected as unfinished" — so a plan whose
                # task file cannot be read still hands off rather than
                # stranding (documented contract of that function).
                _unfinished_at_exit = _server._count_unfinished_tasks(
                    plan_id, tasks_file
                )
                _durable_completion = (
                    _unfinished_at_exit["pending_or_unstarted"] == 0
                    and _quota_wait_detail(tasks_file) is None
                    and not _already_handed_off
                )
            if _status_at_exit == "running" or _durable_completion:
                if process.returncode == 0:
                    # 2026-08-24: the original code
                    # unconditionally marked the executor "completed"
                    # whenever its subprocess returned 0. That masked
                    # a real failure mode in the executor's
                    # self-scheduling loop: ``agent.run`` exits 0 even
                    # when ``_load_tasks`` filtered every task as
                    # terminal before the executor got to run any of
                    # them, or when the no-schedulable-micro-layer
                    # branch in agent.py:2635 fired with downstream
                    # tasks still pending. The downstream state machine
                    # then proceeded to launch the verification round
                    # against a half-finished plan: tasks that had never
                    # started were reported as "all done" and the round
                    # ran against the completed subset.
                    #
                    # The corrected contract: a 0 return code means
                    # "the subprocess didn't crash". The semantic
                    # completion state must be derived from the
                    # authoritative per-task runtime overlay (SQLite
                    # ``plan_execution.task_progress``) cross-checked
                    # against the static ``tasks.json`` task ids.
                    # Anything that exists in tasks.json but has no
                    # ``status`` field in the runtime overlay is
                    # "never started" and the plan cannot be
                    # considered terminal.
                    unfinished = _server._count_unfinished_tasks(plan_id, tasks_file)
                    if unfinished["pending_or_unstarted"] > 0:
                        # 2026-10-24: the executor parked the plan
                        # because every provider had no capacity left.
                        # The tasks are NOT failed — they are still
                        # eligible for another dispatch — so the
                        # disposition is "waiting_for_quota", not
                        # "failed" and not "blocked → skipped".
                        #
                        # This check comes FIRST, before the
                        # blocked-only branch below: that branch would
                        # skip the downstream tasks and auto-verify the
                        # incomplete subset, and the failed branch
                        # after it would strand every task that is only
                        # waiting for capacity to come back.
                        if _enter_quota_wait(
                            plan_id, plan_dir, state, tasks_file,
                        ):
                            return
                        # 2026-09-11 plan v9 (Bug 2 fix):
                        # Executor gave up with deferred/blocked tasks.
                        # Two sub-cases:
                        #
                        # (a) ALL unfinished tasks are blocked by a
                        #     failed upstream → recover via
                        #     partial-completion: mark the deferred
                        #     tasks ``skipped`` and enter auto-
                        #     verification on the completed subset.
                        #     The previous code went straight to
                        #     ``failed`` here, leaving a plan with most
                        #     of its tasks complete but stuck at
                        #     ``routing.stage='tasks_ready'`` until
                        #     someone unblocked it by hand.
                        #
                        # (b) At least one unfinished task has no
                        #     failed upstream (executor crashed
                        #     before running it, or it's a leaf
                        #     never reached) → this IS a real
                        #     failure; preserve the legacy
                        #     ``state["status"]="failed"`` +
                        #     ``transition_to("failed")`` path.
                        unfinished_ids = unfinished.get(
                            "unfinished_ids", []
                        )
                        # ``_count_unfinished_tasks`` does not
                        # currently return the id list — derive it
                        # here from disk + runtime overlay.
                        if not unfinished_ids:
                            try:
                                _tdata = json.loads(tasks_file.read_text())
                                _ttasks = (
                                    _tdata
                                    if isinstance(_tdata, list)
                                    else _tdata.get("tasks", [])
                                )
                                _static_ids = {
                                    str(t.get("id"))
                                    for t in _ttasks
                                    if isinstance(t, dict) and t.get("id")
                                }
                                try:
                                    # ``open_db`` and ``migrate`` are
                                    # deliberately NOT imported here.
                                    # ``start_execution`` already binds
                                    # them as enclosing-function locals
                                    # (6626-6627) and ``_run`` closes over
                                    # them. Re-importing them inside this
                                    # branch re-binds them as ``_run``
                                    # locals for the *whole* function, so
                                    # every other ``open_db(...)`` /
                                    # ``migrate(...)`` call in ``_run``
                                    # raised UnboundLocalError whenever
                                    # this branch was skipped (i.e. on the
                                    # normal all-tasks-terminal success
                                    # path) — which silently skipped the
                                    # auto-verification hand-off. See
                                    # 2026-09-13.
                                    from state_machine.repositories.plan_task_repository import (  # noqa: E501
                                        PlanTaskRepository,
                                    )
                                    _conn = open_db(_server._state_db_path())
                                    try:
                                        migrate(_conn)
                                        _runtime = (
                                            PlanTaskRepository(_conn)
                                            .load_all(plan_id)
                                            or {}
                                        )
                                    finally:
                                        _conn.close()
                                except Exception:
                                    _runtime = {}
                                _TERMINAL_OK = {"completed", "skipped"}
                                for _tid in _static_ids:
                                    _entry = _runtime.get(_tid)
                                    if _entry is None:
                                        unfinished_ids.append(_tid)
                                        continue
                                    if (
                                        _entry.get("status")
                                        not in _TERMINAL_OK
                                    ):
                                        unfinished_ids.append(_tid)
                            except Exception:
                                pass
                        blocked_only = (
                            _server._are_all_unfinished_blocked_by_failed_upstream(
                                plan_id, unfinished_ids, tasks_file,
                            )
                        )
                        if blocked_only:
                            # (a) — partial-completion path.
                            for tid in unfinished_ids:
                                _server._mark_task_skipped(
                                    plan_id,
                                    tid,
                                    reason="blocked_by_failed_upstream",
                                )
                            state["status"] = "completed"
                            state["stop_reason"] = (
                                f"partial_completion:"
                                f"{len(unfinished_ids)}_blocked_tasks_skipped"
                            )
                            state["ended_at"] = datetime.now().isoformat()
                            try:
                                persist_conn = open_db(_server._state_db_path())
                                try:
                                    migrate(persist_conn)
                                    # 2026-12-21: the run's own reason
                                    # goes on the row with its status —
                                    # a partial completion is not an
                                    # unexplained completion, and the
                                    # row must not keep the last
                                    # writer's reason either.
                                    ExecutionRepository(persist_conn).update_fields(
                                        plan_id,
                                        exec_status="completed",
                                        stop_reason=state["stop_reason"],
                                    )
                                finally:
                                    persist_conn.close()
                            except ExecPlanNotFoundError:
                                pass
                            except Exception:
                                # Best-effort persist — see the twin branch
                                # on the success path below. A failure here
                                # must not skip the auto-verification
                                # hand-off.
                                _server.logger.exception(
                                    "execution_status_persist_failed plan=%s",
                                    plan_id,
                                )
                            # Fall through to the success path —
                            # enter auto-verification on the
                            # completed subset. ``_run_auto_verification_loop``
                            # will CAS ``plan_routing.stage`` to
                            # ``verification`` and call
                            # ``transition_to("completed")`` once
                            # the round finishes.
                            #
                            # 2026-11-03: arm the one-shot latch
                            # *before* the call — a verification loop
                            # that raises must not be retried into a
                            # second round.
                            state["_auto_verification_handoff_started"] = True
                            loop_outcome = _server._run_auto_verification_loop(
                                plan_id,
                                plan_dir,
                                project_dir,
                                tool=req.tool,
                            )
                            # 2026-09-23: only a TERMINAL loop exit may be
                            # promoted to ``completed``. A hand-off — the
                            # loop spawned the repair execution and will
                            # resume from its ``on_complete`` callback —
                            # leaves the plan mid-repair, and the
                            # ``executing`` the dispatcher just wrote is
                            # the truth. Promoting it anyway stamps the
                            # plan ``completed`` while its repair task is
                            # still starting, and makes the card read
                            # "⏸ 暂停（上游阻塞）" with a live ⏳ on it.
                            _server._settle_phase_after_verification_loop(
                                plan_dir, loop_outcome,
                            )
                            return
                        # (b) — truly unfinished → failed
                        # (preserved old behaviour).
                        state["status"] = "failed"
                        state["stop_reason"] = (
                            f"executor_exited_with_unfinished_tasks"
                            f":{unfinished['pending_or_unstarted']}"
                        )
                        state["ended_at"] = datetime.now().isoformat()
                        _write_failed_row(plan_id)
                        # Plan might already be in a terminal phase
                        # (e.g. from a previous interrupted run); the
                        # executor status update is still authoritative
                        # via the DB row.
                        # 2026-11-13: the ending carries the turn's
                        # generation, so a run that was overtaken
                        # writes nothing.
                        _write_failed_phase(plan_dir, epoch=execution_epoch)
                        # A run that exits with unfinished tasks is a
                        # terminal failure: announce it to a human —
                        # after the terminal writes, so the announcement
                        # can neither delay nor change them.
                        failure_review.announce_failure(
                            plan_id, plan_dir=plan_dir,
                            stop_reason=state["stop_reason"],
                        )
                        _server.logger.warning(
                            "executor_exited_0_with_unfinished_tasks plan=%s "
                            "unfinished=%s",
                            plan_id,
                            unfinished,
                        )
                        return
                    state["status"] = "completed"
                    state["stop_reason"] = None
                    state["ended_at"] = datetime.now().isoformat()
                    try:
                        persist_conn = open_db(_server._state_db_path())
                        try:
                            migrate(persist_conn)
                            # 2026-12-21: a run that completed on its
                            # own has no reason to report, so the
                            # column is CLEARED in the same write that
                            # stamps the status.  A row that says
                            # ``completed`` with the previous run's
                            # ``server_shutdown`` on it reports a
                            # shutdown for a run that was never shut
                            # down — and the column would keep saying
                            # so until the next run happened to
                            # overwrite it.
                            #
                            # 2026-12-22: the clear is NARROWED by
                            # reason.  ``update_status`` cannot clear
                            # the column at all (its ``stop_reason=None``
                            # means "leave the column as it is"), and
                            # clearing it UNCONDITIONALLY would break
                            # that same contract for the reasons that
                            # mean something else (the startup
                            # reconcile's ``startup_reconcile``).  So
                            # the shutdown reason — the reason of the
                            # PARK state — is the only one taken off
                            # the row here.
                            from shutdown_checkpoint import SHUTDOWN_STOP_REASON

                            ExecutionRepository(persist_conn).clear_stop_reason_if(
                                plan_id,
                                reason=SHUTDOWN_STOP_REASON,
                                exec_status="completed",
                            )
                        finally:
                            persist_conn.close()
                    except ExecPlanNotFoundError:
                        pass
                    except Exception:
                        # 2026-09-13: this persist is
                        # best-effort, but before this branch existed a
                        # transient SQLite error (e.g. ``database is
                        # locked`` while the plan-card / task-sync poller
                        # held a writer) propagated into the outer
                        # ``except Exception`` at the bottom of ``_run``,
                        # which silently swallowed it *and* skipped the
                        # auto-verification hand-off below. Symptom: the
                        # plan stranded at ``routing.stage='executing'``
                        # with a stale ``plan_execution.exec_status='running'``
                        # and nothing in the server log. The status write
                        # must never decide whether verification runs.
                        _server.logger.exception(
                            "execution_status_persist_failed plan=%s", plan_id
                        )
                    # --- Usage accounting ---
                    # Execution has finished, so the plan's LLM sessions
                    # are complete; re-aggregate them against CC Switch's
                    # ledger now. Backgrounded + best-effort: accounting
                    # must never delay or break the verification hand-off.
                    _server._refresh_usage_report(plan_id)
                    # --- Auto verification loop ---
                    # 2026-09-23: default to "terminal" so this branch keeps
                    # its pre-existing behaviour if the loop raises before
                    # returning an outcome (the exception is logged just
                    # below and the plan still needs a resting phase).
                    loop_outcome = _server._VerificationLoopOutcome()
                    try:
                        # 2026-11-03: arm the one-shot latch *before*
                        # the call — a verification loop that raises
                        # must not be retried into a second round.
                        state["_auto_verification_handoff_started"] = True
                        loop_outcome = _server._run_auto_verification_loop(plan_id, plan_dir, project_dir, tool=req.tool)
                    except Exception:
                        _server.logger.exception(
                            "auto_verification_launch_failed plan=%s", plan_id
                        )
                    # If verification loop didn't transition plan_state (e.g. skipped
                    # or mocked), ensure it reaches a terminal state.
                    # 2026-09-23: but only when the loop really ended. A
                    # hand-off exit leaves a repair execution running, and
                    # ``executing`` is then the truthful phase — see
                    # :class:`_VerificationLoopOutcome`.
                    _server._settle_phase_after_verification_loop(plan_dir, loop_outcome)
                elif _server._shutdown_interrupted(plan_id):
                    # The server is on its way out and it is what killed
                    # the executor: ``rc`` is the SIGTERM the shutdown
                    # sent.  Writing a crash verdict here would say the
                    # executor died on its own, and it would overwrite
                    # the shutdown checkpoint — which says "interrupted",
                    # not "broken" — with a terminal phase.  A plan in a
                    # terminal phase is never picked up again.
                    #
                    # So nothing is written: the exit is recorded (above),
                    # the verdict is left to the next boot, and the plan
                    # is parked from the checkpoint that is already on
                    # disk.
                    _server.logger.info(
                        "[executor_watcher] server is shutting down; "
                        "plan=%s is left for the restart to park",
                        plan_id,
                    )
                elif process.returncode > 0:
                    # The executor died.  Before that is written down as
                    # a failure, the one question that changes the answer
                    # has to be asked: did the *server* go down under this
                    # run?
                    #
                    # The shutdown path kills the executor's tree, so the
                    # watcher sees the executor die with a non-zero code
                    # and used to write "failed" — earlier than the
                    # recovery scan, and more authoritative than it.  The
                    # verdict of an interrupted run is "stopped" with the
                    # phase "queued"; "failed" is terminal, and a
                    # terminal phase is in nobody's waiting set, so the
                    # plan was never resumed.
                    #
                    # The predicate is the shared one (see
                    # :func:`_shutdown_interrupted_this_run`), so this
                    # writer and the recovery scan cannot disagree.
                    #
                    # The executor reported a failure of its own, and
                    # that is the reason the run ends with.  The verdict
                    # is written by the one writer that asks the
                    # shutdown checkpoint first: a run the *server*
                    # interrupted is parked, not failed.  The reason
                    # carries the exit code: ``non_zero_exit`` alone
                    # cannot tell exit 1 from exit 7.
                    _judge_executor_dead(
                        plan_id, plan_dir,
                        _crash_stop_reason(process.returncode),
                        state=state,
                        # 2026-11-13: the verdict carries the turn's
                        # generation, so a run that was overtaken writes
                        # nothing.
                        epoch=execution_epoch,
                    )
                elif _shutdown_interrupted_this_run(
                    plan_dir, state.get("started_at")
                ):
                    # The executor died by a signal, and the shutdown
                    # checkpoint says the *server* went down under this
                    # run: the work was interrupted, not broken.  The
                    # run is parked — ``stopped``, phase ``queued`` —
                    # instead of being failed, because a plan parked as
                    # ``failed`` is in nobody's waiting set and is never
                    # picked up again.
                    #
                    # The checkpoint is written by the shutdown path
                    # *before* the tree is killed, so it is already on
                    # disk by the time the signal reaches the executor.
                    # The watchdog asks the same question when it finds
                    # a dead executor (``_judge_process_dead``): the
                    # plan has to come back the same way whichever of
                    # the two noticed the death first.
                    try:
                        _park_shutdown_interrupted(plan_id, plan_dir=plan_dir)
                    except Exception:  # noqa: BLE001 — a failed park is not a failed run
                        # The run was interrupted, not broken: a park that
                        # could not be written leaves the row as it was,
                        # and the next boot reconciles it from the
                        # checkpoint.  Marking it ``failed`` here would
                        # be a lie about a run that was not broken.
                        _server.logger.exception(
                            "executor_shutdown_park_failed plan=%s", plan_id
                        )
                else:
                    # The executor is gone without saying why — killed by
                    # a signal, or by a shutdown that took the process
                    # tree with it.  The checkpoint tells the two apart,
                    # so the verdict is written by the same writer in
                    # either case.
                    #
                    # A death by signal carries the signal number
                    # (``signal:9``); a death that carries no number at
                    # all keeps the reason it always had.
                    _judge_executor_dead(
                        plan_id, plan_dir,
                        _crash_stop_reason(process.returncode),
                        state=state,
                        # 2026-11-13: the verdict carries the turn's
                        # generation, so a run that was overtaken writes
                        # nothing.
                        epoch=execution_epoch,
                    )
            else:
                # 2026-11-03: the run did NOT hand off to auto-verification
                # — and nothing said so.  The durable-fact gate above can
                # legitimately rule the hand-off out (the executor exited
                # non-zero, work is still pending, the plan is parked for
                # quota), and in every one of those cases the watcher fell
                # through in silence.  The operator was left with a stopped
                # plan and no line in the log saying why — the exact
                # ambiguity the 2026-11-03 incident was diagnosed as.
                #
                # The skip is an *observation*, not a disposition: it writes
                # no state and touches no database row.  It only records
                # which of the durable facts ruled the hand-off out, so the
                # fields on the line are exactly the fields the decision
                # was made on.
                #
                # ``_unfinished_at_exit`` is only computed for a clean exit
                # (a non-zero exit never reaches that read), so on that path
                # the pending count is genuinely unknown — ``None`` is the
                # honest value for it, not ``0``.
                #
                # 2026-11-03: ``already_handed_off`` has the highest
                # priority — it is the reason the hand-off did not
                # happen.  It is only reported when the run was
                # otherwise finished (a clean exit and nothing
                # pending): a run that crashed or that still has work
                # left failed for its own reasons, and mislabelling it
                # as "already handed off" would hide that.
                _skip_pending = (_unfinished_at_exit or {}).get(
                    "pending_or_unstarted", 0
                )
                if (
                    _already_handed_off
                    and process.returncode == 0
                    and _skip_pending == 0
                ):
                    _skip_reason = "already_handed_off"
                elif process.returncode != 0:
                    _skip_reason = "executor_not_clean_exit"
                elif _skip_pending > 0:
                    _skip_reason = "pending_tasks"
                elif _quota_wait_detail(tasks_file) is not None:
                    _skip_reason = "waiting_for_quota"
                else:
                    _skip_reason = "status_not_running"
                _server.logger.warning(
                    "auto_verification_skipped plan=%s reason=%s rc=%s "
                    "pending_or_unstarted=%s status=%s",
                    plan_id,
                    _skip_reason,
                    process.returncode,
                    (_unfinished_at_exit or {}).get("pending_or_unstarted"),
                    _status_at_exit,
                )
            try:
                persist_conn = open_db(_server._state_db_path())
                try:
                    migrate(persist_conn)
                    # The reason the run ended is known here and
                    # nowhere else: the watcher put it in the
                    # in-memory state, and without this the row
                    # kept the reason of whatever wrote it last
                    # (the startup reconcile's).
                    _watcher_reason = state.get("stop_reason")
                    _watcher_status = state.get("status", "running")
                    ExecutionRepository(persist_conn).update_status(
                        plan_id,
                        _watcher_status,
                        stop_reason=_watcher_reason,
                    )
                    if _watcher_reason is None:
                        # 2026-12-22: the watcher ended a run that has
                        # no reason of its own.  The PARK reason (the
                        # server's shutdown) must not stay on this row:
                        # a ``completed`` / ``failed`` row that still
                        # names the shutdown reports a shutdown for a
                        # run that was never shut down.
                        #
                        # The clear is NARROWED by reason — a reason
                        # that means something else (the startup
                        # reconcile's) belongs to another semantic and
                        # is left alone, exactly as ``update_status``'s
                        # "None means leave it" says.
                        from shutdown_checkpoint import SHUTDOWN_STOP_REASON

                        ExecutionRepository(persist_conn).clear_stop_reason_if(
                            plan_id,
                            reason=SHUTDOWN_STOP_REASON,
                        )
                finally:
                    persist_conn.close()
            except ExecPlanNotFoundError:
                pass
        except Exception:
            # Never swallow this silently: an exception raised anywhere in
            # the watcher body used to leave ``plan_execution.exec_status``
            # stale and (when it fired before the auto-verification call)
            # stranded the plan with no trace in the log.
            _server.logger.exception("executor_watcher_crashed plan=%s", plan_id)
            if state["status"] == "running":
                # This writer writes a terminal verdict too, so it asks
                # the same question first (判据-3: every writer of a
                # terminal failure asks the checkpoint).
                if _park_if_shutdown_interrupted(
                    plan_id, plan_dir, state,
                ):
                    return
                state["status"] = "failed"
                state["stop_reason"] = "process_died_unexpectedly"
                state["ended_at"] = datetime.now().isoformat()
                # 2026-11-13: the ending carries the turn's
                # generation, so a run that was overtaken writes
                # nothing.
                _write_failed_phase(plan_dir, epoch=execution_epoch)
                # 2026-11-24（本次合并 origin/main@ed425efd）：两侧在这里写的是
                # **同一个终态写入**，只是一边自己展开、另一边走共享 helper ——
                # base 侧把它抽成了 `_write_failed_row(...)`（顺带把「终态失败要
                # 通知人」那段一并接上），本分支侧把写入改成了带
                # `stop_reason` 的 `update_fields(...)`（行上必须带得上理由）。
                # 两个意图都留下：走 base 的共享 helper，并把本分支要写进行里的
                # 理由作为参数传进去 —— `update_status` 与 `update_fields` 在
                # 终态上等价（都清 `exec_pid`、都写 `exec_status`），所以这一行
                # 既是 base 的重构，也是本分支的判据。
                _write_failed_row(plan_id, "process_died_unexpectedly")
                # The watcher itself crashed: the run is over and the
                # failure is terminal, so it is announced to a human —
                # after the terminal writes, so the announcement can
                # neither delay nor change them.
                failure_review.announce_failure(
                    plan_id, plan_dir=plan_dir,
                    stop_reason="process_died_unexpectedly",
                )

    # Usage-registry attribution: bind plan_id for the watcher thread
    # (auto-verification triggers can call the LLM from here).
    threading.Thread(
        target=_server._run_in_plan_ctx, args=(plan_id, _run), daemon=True
    ).start()
    return {
        "plan_id": plan_id,
        "status": "started",
        "pid": state["pid"],
        "project_dir": str(project_dir),
        # 2026-10-20: what this start did with the resume point. Only a
        # resumed start has a resume point to report; a fresh start
        # keeps the response it has always published.
        **resume_fields,
    }


def _pause_fields(plan_id: str) -> Dict[str, Any]:
    """The pause half of a status answer, read from the checkpoint.

    The in-memory state cannot carry this: ``stop`` writes the
    checkpoint to the plan directory precisely because the process that
    held the in-memory record is the process that goes away. A plan
    paused and then left alone across a restart has no entry in
    ``_execution_state`` at all, so this read is the only way the
    endpoint can still say "paused, and this is when".

    A checkpoint that cannot be read — torn by a crash, written by a
    newer PDT — degrades to "not paused" rather than failing the
    status poll: ``checkpoint_summary`` already answers ``None`` for
    every unusable file, and an operator watching a plan is better
    served by a missing pause than by a 500 on a read-only endpoint.
    """
    from pause_state import checkpoint_summary

    try:
        summary = checkpoint_summary(_server._plan_dir(plan_id))
    except Exception:  # noqa: BLE001 — observability must not 500 a poll
        _server.logger.exception(
            "[execution_status] could not read the pause checkpoint plan=%s",
            plan_id,
        )
        summary = None

    if not summary:
        return {"paused": False, "paused_at": None, "interrupted_task_count": 0}
    return {
        "paused": True,
        "paused_at": summary.get("paused_at"),
        "interrupted_task_count": int(summary.get("interrupted_task_count") or 0),
    }


class _ExecutionStatusResponse(_server.ExecutionStatusResponse):
    """The status answer, plus the provenance of that answer.

    ``data_source`` says where the answer came from: ``state_db`` when
    it was assembled from the durable ``plan_execution`` row, and
    ``default`` when the library really holds no row for this plan and
    the answer is the empty default.

    The field exists because the two answers used to look alike.  A
    reader that got ``status=not_started`` with every other field null
    could not tell "this plan never ran" from "this process knows
    nothing about this plan" — and the second one is what a run that
    was dying looked like.

    ``data_source_detail`` is the same provenance in facts rather than
    in a word: the database by path and by inode, the moment the read
    opened it, the row it found (by rowid and by the row's own stamp)
    and the verdict of the integrity check that ran before the row was
    trusted.  The kind alone is not enough inside a round that restarts
    the service: two instances can read two different snapshots of the
    same file, and a reader that cannot tell the snapshots apart
    cannot tell which run it is being told about.

    Declared as a subclass of the server's own model rather than as an
    edit to it: the server module owns the shared response models, and
    a route-local subclass inherits every field it already had — the
    status vocabulary, the pause fields — without a second place to
    keep them in sync.
    """

    data_source: Literal["state_db", "default"] = STATUS_DATA_SOURCE_DEFAULT
    data_source_detail: Optional[Dict[str, Any]] = None


def _status_logs(plan_id: str, state: Optional[dict], status: str) -> list[str]:
    """The log lines a status answer carries.

    The in-process buffer is the freshest view of the run, so it is
    what the answer is made of whenever it holds anything.  It usually
    holds nothing: the deque is created on start and never written to,
    and the state restored from the row carries an empty one as well —
    so after a restart, in a second process, or for a plan whose
    directory the boot scan never walked, the answer's ``logs`` was
    empty while the run was plainly doing something.

    The activity is on disk: ``plans/{plan_id}/execution.log`` is where
    the execution logger writes every entry.  So a run that says
    ``running`` and holds no in-process line is answered from the tail
    of that file.

    Three rules keep the answer honest:

      * **the disk is read only for a run that says it is going.**  A
        terminal row's answer is the verdict it wrote down; a log tail
        would only add noise to it.
      * **the stamps are the log's own.**  The backfill reports what the
        log says, so a log whose last entry is three hours old is
        reported as three hours old.  A reader that asks "is this run
        still making progress?" has to be able to trust the stamp, and
        a refreshed one would turn a dead run into a live one.
      * **a plan directory outside the plans root is not read.**  The
        plan id is a leaf under the configured root, and a leaf that
        resolves elsewhere belongs to another tree.

    A missing or unreadable log is an empty list, never an error: the
    endpoint renders a card, and a card must still render when the log
    is gone.
    """
    inline = list(state.get("logs", [])) if state else []
    if inline:
        return execution_log_tail.normalize_status_logs(inline)
    if status != "running":
        return []

    plans_dir = Path(_server.PLANS_DIR)
    try:
        plan_dir = _server._plan_dir(plan_id)
    except Exception:  # noqa: BLE001 — observability must not 500 a poll
        return []
    if not _plan_dir_resolves_inside(plans_dir, plan_dir):
        # The leaf points out of this instance's tree: it is another
        # tree's plan, and reading it would answer about a plans root
        # this process was never asked about.
        return []

    return execution_log_tail.read_status_log_tail(
        plan_dir / "execution.log",
        max_lines=execution_log_tail.MAX_TAIL_LINES,
        max_bytes=execution_log_tail.MAX_TAIL_BYTES,
    )


def _execution_snapshot(plan_id: str, conn: Any = None) -> Any:
    """The plan's snapshot, for the execution surface.

    The execution answer says what the RUN did (``status``); the
    envelope says WHICH plan it did it to.  A snapshot that cannot be
    read degrades to the empty one — "I cannot say" is an answer, not a
    failure.

    ``conn`` is the caller's own handle on the state database.  The
    progress endpoint has one already, and the snapshot is read from it
    rather than from a second handle: one open per request, and one
    view of the file.

    The snapshot is read through the reader's door
    (:func:`plan_status.build_plan_status_for_reader`), so a plan that
    holds both branches' artefacts is described the same way every other
    outlet describes it: coexistence is legal, and a legal plan has a
    phase.
    """
    try:
        return plan_status.build_plan_status_for_reader(plan_id, conn=conn)
    except Exception:  # noqa: BLE001 — a status read degrades, it does not fail
        _server.logger.exception(
            "[execution_status] the snapshot of plan=%s could not be read",
            plan_id,
        )
        return plan_status.degraded_status(plan_id)

def _status_answer(plan_id: str, payload: Dict[str, Any]) -> Any:
    """The status answer, with the stopping half when the plan is stopping.

    A plan that is stopping is not a plan with a status: it is a plan on
    its way down.  The answer has to say so — ``status`` is
    ``stopping`` (not ``running``: the work is being taken down; not
    ``stopped``: the stop has not finished), ``stop_scope`` names the
    work that is shutting down, and ``survivors`` names what was still
    running when the reader asked.

    The stopping answer is returned as a raw JSON response, on purpose.
    The published status model constrains ``status`` to a fixed
    vocabulary that has no ``stopping`` in it, and the OpenAPI baseline
    is frozen: a plan that is stopping must be able to say so without
    the published contract of every other plan changing.  A plan that is
    NOT stopping keeps the answer it always published — the same keys,
    the same values, the same model — so a reader never has to wonder
    whether a missing field means "no stop" or "this build does not
    report it".
    """
    record = _plan_stop_record(plan_id)
    if record is None:
        return payload

    answer = dict(payload)
    answer["status"] = "stopping"
    answer["stopping"] = True
    answer["stop_scope"] = str(getattr(record, "scope", "") or "")
    answer["survivors"] = _public_survivors(_execution_stop_survivors(plan_id))
    return JSONResponse(content=answer)


@router.get("/api/execution/{plan_id}/status", response_model=_ExecutionStatusResponse)
def get_execution_status(plan_id: str):
    """Poll execution status and logs.

    Reads flow through the in-memory ``_execution_state`` dict (which
    is restored on startup by :func:`_recover_execution_states` from
    the ExecutionRepository SQLite row).  The legacy direct read of
    ``execution.json`` was removed because writes already flow through
    the repository layer — there is no canonical on-disk JSON to
    read from at this point.

    **The row is the source of the answer; the in-memory map is one
    view of it.**  The map lives in the process that started the run, so
    it is empty in every process that did not: a fresh boot whose
    recovery scan has not run yet, a second process answering for a plan
    the first one is running, a plan whose directory the boot-time scan
    never walked.  Answering "not started" from an empty map turned a
    run that was parked on capacity — or one that was dying — into a
    plan that never ran, and the operator was told the run never
    happened.  So the row is read first and the answer is made of it:
    its ``exec_status``, its ``stop_reason``, its start time, its end
    time and its pid.  Only a plan that has no execution row at all is
    "not started".

    **A row with nothing in the map is restored into it.**  The map is
    also what the liveness rule reads — the watchdog judges the
    in-memory status and probes the in-memory pid — so a row that says
    ``running`` while its process is gone would never be probed at all
    when the map is empty, and the answer would report a run that is
    still going, forever.  Restoring the row (in the very shape the
    boot-time scan restores it) hands it to the standing rule instead
    of inventing a verdict for it: a process that died is ``failed`` /
    ``process_died_unexpectedly``, and never a quota wait.

    **The row is also the truth when the map holds something.**  The
    map is one process's view of a run, and it goes stale the moment
    another process touches the same plan — another process parks the
    plan on capacity, another process judges a crash.  So the row's
    verdict is read first and adopted into the map, and the answer is
    made of the row.  That is also what keeps the watchdog honest: it
    judges liveness from the in-memory status, and it must not judge a
    row that is not ``running``.

    **The answer says where it came from.**  ``data_source`` is
    ``state_db`` when the answer was assembled from the row and
    ``default`` when the library really holds no row and the answer is
    the empty default.  Without it, "this plan never ran" and "this
    process knows nothing about this plan" are the same answer — and
    the second one is what a dying run used to look like.

    **The answer says WHICH database produced it.**  ``data_source``
    names the *kind*; ``data_source_detail`` names the *store*: the
    database by path and by inode, the moment the read opened it, the
    row it found (by rowid and by the row's own stamp) and the verdict
    of the integrity check that ran before the row was trusted.  A
    round that restarts the service inside the round is exactly where
    the kind is not enough: two instances can read two different
    snapshots of the same file, and a reader that cannot tell them
    apart cannot tell which run it is being told about.

    **"Not started" is a claim, and a claim needs a witness.**  The
    empty answer is only made when this instance can back it up: the
    library was read and it holds no run for this plan.  When the
    library could not be read, or when it was read, it holds rows of
    its own, and it holds no row at all for a plan whose directory is
    right here in this instance's tree, the answer is a refusal (503)
    that names the database that could not answer — never a default
    nobody recorded.  See
    :func:`_refusal_when_the_run_cannot_be_confirmed`.

    The read itself never probes a PID on its own: a parked run keeps a
    PID whose process is gone, and judging liveness belongs to
    ``_recover_execution_states`` and ``_lazy_check_execution`` — the
    two places allowed to ask it.

    The pause fields come from the plan directory rather than from
    that state, and are filled in on **every** branch: after a
    restart, the branch a paused plan lands in is ``not_started``,
    which is exactly where the checkpoint has to still be reported.
    """
    _server._validated_plan_id(plan_id)   # uniform contract — see that function

    # The envelope: the identity of the plan this answer is about.  It
    # is rendered from the ONE snapshot every outlet uses, so the
    # execution answer and the plan's own answer cannot be describing
    # two different records.
    rendered = plan_status.render_status(
        _execution_snapshot(plan_id), "execution",
    )

    # The row is the truth about the run; this process's memory is one
    # view of it and can be stale.  Read the row first and adopt its
    # verdict, so that anything acting on the in-memory status — the
    # watchdog judges liveness from it — acts on the row's truth.
    #
    # The read brings the provenance of the read with it, so the answer
    # can name the store it was made of.
    read = _read_execution_state(plan_id)
    row = read.row

    # A row with nothing in this process's registry: the registry is
    # empty after a restart, in another process, and for a plan the
    # boot-time scan never walked (it walks the plans *tree*, so a plan
    # without a directory is invisible to it).
    #
    # The registry is what the liveness rule reads — the watchdog
    # judges the in-memory status and probes the in-memory pid — so a
    # row that says ``running`` while its process is gone would never
    # be probed at all, and the answer would report a run that is still
    # going, forever.  Restoring the row hands it to the standing rule
    # instead of inventing a verdict for it.
    if row is not None and plan_id not in _server._execution_state:
        _restore_execution_state_from_row(plan_id, row)

    _adopt_row_verdict(plan_id, row)

    before = _memory_verdict(plan_id)
    if _watchdog_may_judge(plan_id):
        _server._lazy_check_execution(plan_id)
    if _memory_verdict(plan_id) != before:
        # The watchdog reached a verdict.  The row is where that
        # verdict lives, so the row is re-read: from here on the answer
        # is made of the row, not of a second derivation of it.
        row = _persisted_execution_row(plan_id) or row
        _adopt_row_verdict(plan_id, row)
        # The verdict changed the row, so the provenance is read again:
        # it has to describe the row the answer is made of.
        read = _read_execution_state(plan_id)
        row = read.row or row

    memory_reason = _memory_verdict(plan_id)[1]
    if (
        _is_crash_verdict(memory_reason)
        and str((row or {}).get("exec_status") or "") == "running"
    ):
        # The crash was reached, but the row does not carry it: the
        # write was lost.  A ``running`` row is the only row that may
        # still be judged, so this is the one moment the verdict may be
        # written — and it is written whole.
        #
        # The reason the crash is known by is written back as it was
        # lost: a death by signal says ``signal:9``, and healing the
        # row with vaguer words would throw away the fact the reason
        # exists to carry.
        row = _write_crash_verdict(plan_id, stop_reason=memory_reason) or row
        _adopt_row_verdict(plan_id, row)
        # Same here: the row changed, so the provenance is read again.
        read = _read_execution_state(plan_id)
        row = read.row or row

    source = read.source
    s = _server._execution_state.get(plan_id)
    if row is not None:
        # The row survived the process that wrote it, so the row is
        # what the answer is made of.  A parked run has not ended and
        # carries no end time; a terminal run's end time is the row's
        # own stamp of the verdict, so the replay hands back the same
        # end time the writer recorded.
        #
        # The logs and the sync targets are the runtime half of the
        # answer: they live in this process only, and they are read
        # from the registry when it holds one.
        status, stop_reason = _execution_verdict(row)
        # The row's verdict is the LAST RUN's answer; the phase is the
        # workflow's answer.  A plan that finished carries the verdict of
        # a run that was interrupted long ago, and the row's verdict
        # alone would report that old failure as if it were the plan's
        # outcome.  So the phase is consulted before the verdict is
        # shown — see ``plan_status.normalize_exec_status``.
        status = normalize_exec_status(read.phase, status)
        return _status_answer(plan_id, {
            **rendered,
            "plan_id": plan_id,
            "status": status,
            "logs": _status_logs(plan_id, s, status),
            "project_dir": row.get("project_dir") or "",
            "pid": _row_pid(row, status),
            # The row's start time is normalised on the way out: a row
            # written before the fix holds a naive local stamp, and a
            # reader that cannot tell which instant it names computes
            # a wrong age from it.
            "started_at": _normalize_started_at(row.get("started_at")),
            "ended_at": _verdict_stamp(row),
            "stop_reason": stop_reason,
            "sync_targets": s.get("sync_targets") if s else None,
            "data_source": STATUS_DATA_SOURCE_STATE_DB,
            "data_source_detail": source,
            **_pause_fields(plan_id),
        })
    if s:
        # No row, but this process holds a view of the run: the answer
        # is that view, and it says so — it was not read from the row.
        status = s.get("status", "not_started")
        # The same rule as the row branch above: the workflow's phase
        # outranks the last run's verdict when the phase IS a verdict.
        status = normalize_exec_status(read.phase, status)
        return _status_answer(plan_id, {
            **rendered,
            "plan_id": plan_id,
            "status": status,
            "logs": _status_logs(plan_id, s, status),
            "project_dir": s.get("project_dir", ""),
            "pid": s.get("pid"),
            # Same rule as the row branch above: a start time that
            # names an instant has to say which one.
            "started_at": _normalize_started_at(s.get("started_at")),
            "ended_at": s.get("ended_at"),
            "stop_reason": s.get("stop_reason"),
            "sync_targets": s.get("sync_targets"),
            "data_source": STATUS_DATA_SOURCE_DEFAULT,
            "data_source_detail": source,
            **_pause_fields(plan_id),
        })
    # No execution row at all — and nothing this process holds either.
    # The empty "not started" answer is a CLAIM about the plan's
    # history, so it may only be made when this instance can back it
    # up.  When it cannot, the answer is a refusal that names the
    # database that could not answer — a claim the caller would believe
    # is worse than a refusal it can act on.
    refusal = _refusal_when_the_run_cannot_be_confirmed(plan_id, read)
    if refusal is not None:
        return refusal
    # The library was read and it holds no run for this plan: the plan
    # has never run, and a reader must never be handed a fabricated
    # failure instead.
    return _status_answer(plan_id, {
        **rendered,
        "plan_id": plan_id,
        "status": "not_started",
        "logs": [],
        "project_dir": "",
        "pid": None,
        "started_at": None,
        "ended_at": None,
        "stop_reason": None,
        "sync_targets": None,
        "data_source": STATUS_DATA_SOURCE_DEFAULT,
        "data_source_detail": source,
        **_pause_fields(plan_id),
    })


@router.post("/api/execution/{plan_id}/task_delta")
def apply_execution_task_delta(plan_id: str, req: _server.TaskDeltaRequest):
    """Apply an operator task-list delta (``add`` / ``obsolete``).

    Why this exists: a failed execution task previously had only two
    outcomes — get repaired, or sit on the progress card as a permanent
    red entry. Clearing them would hide the problem; this endpoint adds
    the ability to **void** a task with a recorded reason and **add** a
    replacement, without editing the original.

    Semantics live in ``backend/task_plan_delta.py``; this handler owns
    the I/O (load current tasks, open the state-machine connection).

    ``obsolete`` writes ``status="superseded"`` (already terminal for the
    dispatcher) plus an ``[obsolete] …`` marker in ``failure_reason`` —
    ``plan_tasks`` has no dedicated ``obsolete_reason`` column. The
    authoritative audit record (actor, round, reasons for both actions,
    and everything that was rejected) goes to
    ``plans/{plan_id}/task_delta_log.json``.
    """
    import json as _json

    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.plan_task_repository import (
        PlanTaskRepository,
    )
    from task_plan_delta import (
        apply_task_delta,
        is_obsolete_reason,
        parse_task_delta_payload,
    )

    archived = _server._archived_plan_response(_server._plan_dir(plan_id))
    if archived is not None:
        return archived

    plan_dir = _server._plan_dir(plan_id)
    tasks_file = plan_dir / "tasks.json"
    if not tasks_file.exists():
        raise HTTPException(404, f"tasks.json not found for plan {plan_id!r}")

    try:
        raw = _json.loads(tasks_file.read_text(encoding="utf-8"))
    except (OSError, _json.JSONDecodeError) as exc:
        raise HTTPException(500, f"Failed to read tasks.json: {exc}")
    disk_tasks = raw.get("tasks") if isinstance(raw, dict) else raw
    if not isinstance(disk_tasks, list):
        disk_tasks = []

    conn = open_db(_server._state_db_path())
    try:
        migrate(conn)
        repo = PlanTaskRepository(conn)
        runtime = repo.load_all(plan_id)

        # "Existing" spans both truth sources: the task may be on disk
        # only (never dispatched) or in the DB only (an orphan).
        existing_ids = {
            str(t.get("id")) for t in disk_tasks if isinstance(t, dict)
        } | {str(tid) for tid in runtime}

        already_obsolete = {
            str(tid)
            for tid, row in runtime.items()
            if str(row.get("status") or "") == "superseded"
            or is_obsolete_reason(row.get("failure_reason"))
        }

        delta = parse_task_delta_payload(
            req.model_dump(), existing_ids, already_obsolete,
        )
        if delta.is_empty and not (
            delta.rejected_additions
            or delta.rejected_obsoletes
            or delta.rejected_modifications
        ):
            raise HTTPException(
                400, "task_delta requires a non-empty 'add' or 'obsolete' list"
            )

        summary = apply_task_delta(
            repo=repo,
            plan_id=plan_id,
            plan_dir=plan_dir,
            existing_tasks=disk_tasks,
            delta=delta,
            round_number=int(req.round or 0),
            actor=str(req.actor or "operator"),
        )
    finally:
        conn.close()

    return {
        "plan_id": plan_id,
        **summary,
        "is_empty": delta.is_empty,
    }


# ---------------------------------------------------------------------------
# Reset one task — put a failed task back in the queue
# ---------------------------------------------------------------------------
#
# A failed task used to have exactly two fates: get repaired, or sit on
# the progress card as a permanent red entry.  The operator had no
# supported way of saying "run this one again" — the only door was a
# hand-written ``UPDATE`` against ``state.db``, which left no audit
# record and took no lock.
#
# This endpoint is that door, opened properly.  It writes the task's
# **execution bookkeeping** — ``status`` / ``failure_reason`` /
# ``end_ts`` / ``commit_sha`` / ``attempt``, the five fields
# ``backend/task_reset.py`` names — and leaves the task's
# **specification** byte-identical.  The split is the whole point: the
# specification says what the task is for, and rewriting it would
# break the audit trail; the bookkeeping says what the last run
# produced, and clearing it is exactly what "run it again" means.
#
# It does **not** release the plan.  A plan that failed stays failed
# until somebody moves its phase through
# ``POST /api/plan/{plan_id}/state`` — the response says so in
# ``note``, because a caller who read "the task is pending again" as
# "the plan is running again" would be wrong.
#
# One task at a time, deliberately: a batch reset would need a rule for
# *which* tasks to reset, and that rule is a different decision.  There
# is no ``/tasks/reset`` route.

_NOTE = (
    "Task reset does not change the plan phase. If the plan is still "
    "failed, call POST /api/plan/{plan_id}/state with "
    "current_phase=queued yourself."
)


def _plan_is_running(conn, plan_id: str) -> bool:
    """Whether a live executor holds this plan right now.

    The answer comes from the scheduler's own running set -- the rows
    ``PlanFactsReader.active_plans()`` derives from the database -- and
    from nowhere else.  That reader looks at the execution row's status
    *and* at whether its pid is still alive, so a run whose executor
    died is not "running" any more, and a plan that is only verifying
    is running on the other side.

    The in-memory state of this service process is deliberately not
    consulted: it is empty after a restart, while the execution row in
    the database still says the run is going.  A guard that read the
    memory would answer "no live executor" exactly when there is one,
    and let the reset be overwritten a second later.

    Args:
        conn: the connection to read through -- the one the handler
            already holds open.
        plan_id: the plan to ask about.

    Returns:
        ``True`` when the plan is in the running set, ``False`` when it
        is not.
    """
    facts = PlanFactsReader(conn, _server.PLANS_DIR)
    return any(
        str(row.get("plan_id")) == plan_id for row in facts.active_plans()
    )


@router.post("/api/execution/{plan_id}/tasks/{task_id}/reset")
def reset_task_status(
    plan_id: str,
    task_id: str,
    request: Request,
    req: Optional[_task_reset.TaskResetRequest] = None,
):
    """Put one failed task back in the queue.

    Writes the five bookkeeping fields and nothing else: the task's
    specification (title, description, files to modify, test command,
    dependencies, project dir) is left byte-identical, and the plan's
    phase is left alone — see the note in the response.

    A task row that does not exist is a 404, not an INSERT: the
    repository's write path would happily create a row for a task that
    was never part of this plan, and "reset" must not be a way to add
    tasks.  The same 404 answers a task that belongs to another plan
    (the lookup is keyed on ``(plan_id, task_id)``) and a malformed
    task id (a bad id is a bad request about a task that does not
    exist, not a server fault).

    A task that is already ``pending`` is a no-op: the answer is 200
    with ``noop`` set, and **nothing is written** — not the bookkeeping
    fields, not ``_repo_version``, not ``updated_at``.  Writing the
    same values again would leave a "reset that changed nothing" in the
    audit trail.

    The request body is optional.  ``reason`` says why the operator
    asked for this (it goes to the audit entry this endpoint writes);
    ``force`` is the escape hatch for re-running work that already
    finished.

    Every real write appends one audit entry to
    ``plans/<plan_id>/task_reset_log.json`` — the same append-only
    shape as ``task_delta_log.json``.  The entry says who asked
    (``caller``), what changed (``from_status`` → ``to_status``), why
    (``reason``) and whether the operator forced it (``forced``).
    A no-op and every refusal append nothing: they did not reset
    anything, and a "reset that did not happen" in the audit trail is
    worse than no entry at all.

    A task that is already ``completed`` is refused with **409**
    unless the body says ``force=true``: re-running finished work is
    destructive (it overwrites the conclusion, the commit checkpoint
    and the acceptance trail that task earned), so it takes an explicit
    request.  The refusal is decided before anything is written, so the
    row stays byte-identical.  ``force`` excuses **this** refusal
    only — it does not conjure a missing task into existence (404)
    and it does not turn the pending no-op into a write.

    A task that is being worked on right now -- ``in_progress`` or
    ``breakdown_in_progress`` -- is refused with **409** while its plan
    is running: a live executor writes the task row from its own
    memory, so the reset would be undone a moment later and the
    operator would believe a task was queued when it was not.  That
    refusal reads the scheduler's running set (derived from the
    database), and a task left ``in_progress`` by an executor that died
    is reset normally -- the plan is idle, so the reset is the
    recovery.  ``force`` does not excuse this refusal either: the way
    through it is to stop the plan first.
    """
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.plan_task_repository import (
        PlanTaskRepository, TaskProgressValidationError,
    )

    plan_dir = _server._plan_dir(plan_id)
    if not plan_dir.exists():
        raise HTTPException(404, {"error": "Plan not found"})
    archived = _server._archived_plan_response(plan_dir)
    if archived is not None:
        return archived

    req = req or _task_reset.TaskResetRequest()

    conn = open_db(_server._state_db_path())
    try:
        migrate(conn)
        repo = PlanTaskRepository(conn)
        before = repo.get_task(plan_id, task_id)
        if before is None:
            raise HTTPException(
                404,
                {"error": "Task not found", "plan_id": plan_id,
                 "task_id": task_id},
            )
        # Already queued: a real no-op.  Not "write the same values
        # again" — that would bump ``_repo_version`` and ``updated_at``
        # and leave a "reset that changed nothing" in the audit trail.
        # The whole row has to come back byte-identical, so the answer
        # is built from ``before`` and nothing is written at all.
        current = str(before.get("status") or "")
        if current == "pending":
            return {
                "plan_id": plan_id,
                "task": {"id": task_id, **before},
                # Nothing was cleared, so nothing is reported as
                # cleared: echoing the row back would tell the operator
                # we wiped fields we never touched.
                "cleared": {
                    field: None for field in _task_reset.BOOKKEEPING_FIELDS
                },
                "noop": True,
                "note": _NOTE,
            }
        # Completed work: re-running it is destructive, so it takes an
        # explicit request.  Resetting a *failed* task is recovery — it
        # never finished, so nothing is lost.  Resetting a *completed*
        # one rewrites history: the conclusion it earned, its commit
        # checkpoint and its acceptance trail all get overwritten, and
        # the audit chain grows a hole.  The operator has to say so:
        # ``force=true`` in the body.
        #
        # The refusal writes nothing at all — it is decided before the
        # write path is entered, so the row stays byte-identical
        # (``_repo_version`` and ``updated_at`` included).
        #
        # ``force`` buys exactly this one bypass.  It does not excuse a
        # missing task (404) and it does not turn the pending no-op into
        # a write: those two are not "refusals to re-run", they are
        # "there is nothing to re-run".
        #
        # The body of the refusal is the structured error object under
        # the standard ``detail`` envelope — ``{"detail": {"error",
        # "detail", "plan_id", "task_id"}}`` — and it is returned
        # directly rather than raised, because this endpoint's contract
        # pins that shape (the app's own ``HTTPException`` handler
        # unwraps a dict body that carries an ``error`` key, which would
        # flatten it).
        if current == "completed" and not req.force:
            return JSONResponse(
                status_code=409,
                content={
                    "detail": {
                        "error": "task_already_completed",
                        "detail": (
                            "Re-running completed work is destructive; pass "
                            "force=true in the body to do it deliberately."
                        ),
                        "plan_id": plan_id,
                        "task_id": task_id,
                    }
                },
            )
        # A live executor holds this task.  Resetting it now would be
        # silently undone: the executor writes the task row from its own
        # in-memory state, so the next thing it does puts the status
        # back to what it thinks it is.  The operator would see the
        # reset succeed and the task keep running.
        #
        # This is the same reasoning as the verification reset refusing
        # a live thread: the live holder wins, the reset has to wait.
        #
        # The task status is the half of the condition that says "this
        # task is being worked on right now"; the running plan is the
        # half that says "somebody is alive to overwrite it".  A task
        # left ``in_progress`` by an executor that died is NOT that
        # case -- the plan is idle, so the reset is the recovery, and
        # refusing it would lock the task out forever.
        #
        # ``force`` does not buy a way past this one: ``force`` says
        # "I know re-running finished work is destructive", while this
        # refusal says "you cannot win the race".  The way through is to
        # stop the plan first.
        #
        # Nothing is written: the refusal is decided before the write
        # path is entered, so the row stays byte-identical.
        if (
            current in _EXECUTION_IN_PROGRESS_TASK_STATUSES
            and _plan_is_running(conn, plan_id)
        ):
            return JSONResponse(
                status_code=409,
                content={
                    "detail": {
                        "error": "task_in_progress",
                        "detail": (
                            "A live executor holds this task; it would "
                            "overwrite the reset. Stop the plan first "
                            "(POST /api/execution/{plan_id}/stop), then "
                            "reset."
                        ),
                        "plan_id": plan_id,
                        "task_id": task_id,
                    }
                },
            )
        try:
            repo.update_task(
                plan_id=plan_id,
                task_id=task_id,
                fields=_task_reset.build_reset_fields(),
            )
        except TaskProgressValidationError:
            # A malformed task id is a bad request about a task that
            # does not exist, not a server fault.  The repository's
            # write path is ``INSERT ... ON CONFLICT DO UPDATE``, so
            # this 404 is also what keeps a bad id from conjuring a
            # row into existence.
            raise HTTPException(
                404,
                {"error": "Task not found", "plan_id": plan_id,
                 "task_id": task_id},
            )
        after = repo.get_task(plan_id, task_id) or {}
        # The audit entry.  Only a *real* write gets one: the no-op
        # branch returned before reaching this line, and so did every
        # refusal — they did not reset anything.
        #
        # ``caller`` comes from the ``X-PDT-Caller`` header, and NOT
        # from ``X-PDT-Request``: that one is the CSRF guard, its value
        # is always "1", and using it would file every caller under the
        # same name.  With no header there is no identity to record, so
        # it says "http" — the kind of call, which is honest.
        #
        # The write is not allowed to fail quietly: ``append_reset_log``
        # re-raises, so a reset that cannot be audited surfaces as an
        # error instead of disappearing.
        raw_caller = request.headers.get("X-PDT-Caller") or ""
        caller = raw_caller.strip()[:200] or "http"
        _task_reset.append_reset_log(plan_dir, {
            "task_id": task_id,
            "from_status": current,
            "to_status": "pending",
            "reason": req.reason,
            "caller": caller,
            "forced": bool(req.force),
        })
    finally:
        conn.close()

    return {
        "plan_id": plan_id,
        "task": {"id": task_id, **after},
        "cleared": _task_reset.cleared_payload(before),
        "noop": False,
        "note": _NOTE,
    }


# ---------------------------------------------------------------------------
# stop = pause
# ---------------------------------------------------------------------------
#
# A stop used to be a pure "stop the work" switch: it killed the
# executor subprocess and flipped a flag. Nothing was written down, so
# a stopped plan and a plan that had never run looked exactly the same
# on disk — no record that task 2 was in flight, no record of the
# session id a resume could re-open, and no record of *which kind* of
# interruption happened (a cooperative exit and a hard kill need
# different resume strategies).
#
# A stop is therefore a pause: it leaves a resumable trace behind. The
# four steps below are ordered, and the order is the contract.

#: Task statuses that mean "this task will not run again".
#:
#: 2026-12-12 (second review round): the set is the executor's own, read
#: from :mod:`task_status` — the leaf module the dispatcher reads it
#: from.  This file used to spell its own copy out, and the copy had one
#: extra status in it: ``obsolete``.
#:
#: ``obsolete`` is not a task status at all.  It is the name of the
#: operator's *delta action* (``{"obsolete": [...]}``) and the name of a
#: VP's *retirement reason* (``verification_buckets.RETIRED_OBSOLETE``);
#: the action lands as ``status="voided"`` on the row it retires (see
#: ``task_plan_delta.apply_task_plan_delta``), and ``voided`` is already
#: in the set.  So the extra name could never match a row — it was a
#: second answer to "what is terminal?" that disagreed with the
#: dispatcher's, which is exactly what a shared leaf module is for.
_EXECUTION_TERMINAL_TASK_STATUSES = EXECUTOR_TERMINAL_TASK_STATUSES

#: Task statuses that mean "this task is running right now".
_EXECUTION_IN_PROGRESS_TASK_STATUSES = frozenset({
    "in_progress", "breakdown_in_progress",
})


def _resolve_stop_grace() -> Optional[float]:
    """The SIGTERM grace window this stop gets.

    Read through ``server`` so the deployment's
    ``PDT_STOP_GRACE_SECONDS`` applies — the window is configurable
    (task 3), and a stop that hard-coded it would ignore the
    operator's setting. ``None`` means "let the killer decide", which
    is the same default the killer would have picked.
    """
    resolver = getattr(_server, "_resolve_stop_grace_seconds", None)
    if resolver is None:
        return None
    try:
        return float(resolver(None))
    except Exception:  # noqa: BLE001 — a bad grace must not stop the stop
        return None


def _execution_log_paths(plan_id: str, plan_dir: Path) -> List[Path]:
    """Where the executor's log may live.

    The executor writes it under the *resolved* plans directory
    (``PDT_PLANS_DIR`` wins), while this route resolves the plan
    directory through ``server.PLANS_DIR``. The two are the same in a
    normal deployment, but a deployment that exports only one of them
    would otherwise lose the session bindings — and with them the
    ability to resume a task in its own session.
    """
    candidates = [plan_dir / "execution.log"]
    try:
        from config_paths import resolve_plans_dir

        resolved = resolve_plans_dir() / plan_id / "execution.log"
    except Exception:  # noqa: BLE001 — the primary candidate still works
        resolved = None
    if resolved is not None and resolved not in candidates:
        candidates.append(resolved)
    return candidates


def _execution_task_statuses(plan_id: str, plan_dir: Path) -> Dict[str, str]:
    """Every task of a plan, with the status it last reached.

    Two sources, merged: the static task list on disk (``tasks.json``)
    and the runtime overlay in SQLite (``plan_tasks``). The overlay
    wins — it is what the executor writes to, and what a resume will
    read back.

    A plan whose state store cannot be opened still gets its on-disk
    list: a stop that recorded nothing because the database was busy
    would be a stop that lost the interruption.
    """
    statuses: Dict[str, str] = {}
    order: List[str] = []

    def _remember(task_id: str, status: str) -> None:
        if task_id not in statuses:
            order.append(task_id)
        statuses[task_id] = status

    try:
        data = json.loads((plan_dir / "tasks.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        data = None
    if data is not None:
        tasks = data if isinstance(data, list) else (data.get("tasks") or [])
        for task in tasks:
            if not isinstance(task, dict) or task.get("id") is None:
                continue
            _remember(str(task["id"]), str(task.get("status") or "").lower())

    try:
        from state_machine.db.connection import open as open_db
        from state_machine.db.schema import migrate
        from state_machine.repositories.plan_task_repository import (
            PlanTaskRepository,
        )

        conn = open_db(_server._state_db_path())
        try:
            migrate(conn)
            runtime = PlanTaskRepository(conn).load_all(plan_id) or {}
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — the on-disk list is the fallback
        runtime = {}

    for task_id, row in runtime.items():
        key = str(task_id)
        status = str((row or {}).get("status") or "").lower()
        if key in statuses:
            if status:
                statuses[key] = status
        else:
            _remember(key, status)

    return {task_id: statuses[task_id] for task_id in order}


def _stop_interruption(
    plan_id: str,
    plan_dir: Path,
    *,
    hard_killed: bool,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """The tasks a stop interrupted, and the tasks a resume still owes.

    A task was *interrupted* when it was running when the stop landed
    (``in_progress``), or when it had a session bound in the execution
    log and had not finished — a task that ran in a session and did
    not reach a terminal state is a task with work to resume, even if
    the status it last wrote was not ``in_progress``.

    The strategy says how a resume should treat each one:

    * ``full_rerun`` / ``sigkill_after_grace`` — the tree had to be
      hard-killed, so the conversation may have been cut mid-write
      and the task cannot be trusted to continue in it;
    * ``session_resume`` / ``session_id_available`` — the task ran in
      a session that is still there, so the resume re-opens it;
    * ``full_rerun`` / ``no_session_id`` — nothing to re-open, so the
      task runs again from the beginning.
    """
    from pause_state import collect_task_sessions

    sessions: Dict[str, str] = {}
    for log_path in _execution_log_paths(plan_id, plan_dir):
        sessions.update(collect_task_sessions(log_path))

    statuses = _execution_task_statuses(plan_id, plan_dir)

    interrupted: List[Dict[str, Any]] = []
    unfinished: List[Dict[str, Any]] = []
    for task_id, status in statuses.items():
        finished = status in _EXECUTION_TERMINAL_TASK_STATUSES
        if not finished:
            unfinished.append({"task_id": task_id, "status": status})

        session_id = sessions.get(task_id)
        was_running = status in _EXECUTION_IN_PROGRESS_TASK_STATUSES
        if not (was_running or (session_id and not finished)):
            continue

        if hard_killed:
            strategy, reason = "full_rerun", "sigkill_after_grace"
        elif session_id:
            strategy, reason = "session_resume", "session_id_available"
        else:
            strategy, reason = "full_rerun", "no_session_id"

        interrupted.append({
            "task_id": task_id,
            "status": status,
            "phase": "execution",
            "session_id": session_id,
            # Filled in by ``write_pause_checkpoint`` with the
            # checkpoint's own stamp, so every entry carries the same
            # "when was this caught" answer.
            "paused_at": None,
            "strategy": strategy,
            "reason": reason,
        })

    return interrupted, unfinished


#: The reason written on the ledger events a stop's sweep produces.
STOP_REAP_REASON = "stop"

#: The status a stop answers when the plan's tree is confirmed dead.
STOP_STATUS_STOPPED = "stopped"

#: The status a stop answers when part of the plan's tree survived.
STOP_STATUS_KILL_INCOMPLETE = "kill_incomplete"


def _stop_response(
    *,
    paused: bool,
    paused_at: Optional[str],
    interrupted: int,
    status: str = STOP_STATUS_STOPPED,
    surviving_pids: Optional[List[int]] = None,
    phase_transition_error: Optional[str] = None,
) -> Dict[str, Any]:
    """The answer ``POST /stop`` gives, whichever path it took.

    ``phase_transition_error`` is present ONLY when the plan could not
    be parked in the ``stopped`` phase (2026-10-23). Its presence is
    the signal that the stop did not fully hold: the work was killed,
    but the plan is still sitting in the phase it had before — so the
    chain that reads the phase may still consider it live. The key is
    absent on a clean stop, so the normal four-key contract is
    unchanged.

    ``surviving_pids`` is present when the caller has survivors to
    name — that is, when the stop could not confirm the death. It is
    absent on a clean stop, so the normal four-key contract is
    unchanged there too.
    """
    body: Dict[str, Any] = {
        "status": status,
        "paused": paused,
        "paused_at": paused_at,
        "interrupted_task_count": interrupted,
    }
    if surviving_pids is not None:
        body["surviving_pids"] = list(surviving_pids)
    if phase_transition_error is not None:
        body["phase_transition_error"] = phase_transition_error
    return body


def _park_plan_in_stopped_phase(
    plan_id: str, plan_dir: Path, *, skip_terminal: bool = True
) -> Optional[str]:
    """Move the plan into the ``stopped`` phase; return the failure text.

    Returns ``None`` when the plan is parked (or already was), and the
    ``ValueError`` text when it could not be — the caller puts that
    text in the response body under ``phase_transition_error`` so the
    operator can see that the stop did not hold, instead of the stop
    silently pretending it did.

    ``skip_terminal`` is what the idle path uses: a plan that is
    already in a terminal phase has nothing to park, and forcing
    ``completed → stopped`` would raise a ``ValueError`` that says
    nothing about the stop. The running path does NOT skip — there the
    transition is the stop's own contract, and a refusal is exactly
    the "the stop did not hold" case the response has to report.
    """
    from plan_state import TERMINAL_PHASES

    try:
        ps = _server.PlanState(plan_dir)
        ps.reload()
        if skip_terminal and ps.get_current_phase() in TERMINAL_PHASES:
            return None
        ps.transition_to("stopped")
        return None
    except ValueError as exc:
        _server.logger.error(
            "stop_execution: could not park the plan in the 'stopped' "
            "phase plan=%s: %s", plan_id, exc,
        )
        return str(exc)


#: The reason an operator's stop writes into the stop-intent ledger.
OPERATOR_STOP_REASON = "operator_stop"

#: Who an operator's stop says it is.  Named after the endpoint so a
#: reader of a crash report can go straight to the code that signalled.
OPERATOR_STOP_REQUESTED_BY = "api:/api/execution/{id}/stop"


def _declare_operator_stop(plan_id: str, plan_dir: Path, proc: Any) -> None:
    """Declare, before any signal, that this stop means to kill these pids.

    The pids are the plan's whole live tree as the process ledger knows
    it, plus the in-memory handle's own pid.  One stop takes down dozens
    of processes, and every one of them has to find its own declaration
    when it writes its crash report — so this is a batch, not a flag.

    Nothing here may fail the stop: a ledger that cannot be written
    leaves the deaths reading as unexpected, which is the safe side, and
    the operator still gets the stop they asked for.
    """
    try:
        import process_ledger
        import stop_intent
    except Exception:  # noqa: BLE001 — the stop proceeds without a ledger
        _server.logger.warning(
            "stop_execution: stop_intent unavailable plan=%s", plan_id,
        )
        return

    pids: List[int] = []
    try:
        pids.extend(int(pid) for pid in process_ledger.live_records(plan_dir))
    except Exception:  # noqa: BLE001 — the handle's pid still counts
        _server.logger.warning(
            "stop_execution: could not read the live process ledger "
            "plan=%s", plan_id, exc_info=True,
        )

    try:
        handle_pid = getattr(proc, "pid", None)
        if handle_pid is not None:
            pids.append(int(handle_pid))
    except (TypeError, ValueError):
        pass

    if not pids:
        return

    try:
        stop_intent.declare_stop_batch(
            plan_dir,
            pids,
            reason=OPERATOR_STOP_REASON,
            requested_by=OPERATOR_STOP_REQUESTED_BY,
        )
    except Exception:  # noqa: BLE001 — a declaration is never a blocker
        _server.logger.warning(
            "stop_execution: could not declare the stop intent plan=%s",
            plan_id, exc_info=True,
        )


def _stop_sweep_from_ledger(
    plan_id: str, plan_dir: Path,
) -> Tuple[bool, List[int]]:
    """Sweep the plan's tree from the ledger.

    The ledger knows every process this plan owns — the executor, its
    sub-agents, the VP services — and it knows it even when the
    in-memory handle is gone (a backend restart took the handle with
    it).  The reaper kills them children first and checks every
    identity before it signals, so a recycled pid is reported rather
    than killed.

    Returns ``(clean, surviving_pids)``:

    * ``clean`` is :meth:`process_reaper.ReapOutcome.clean` — False
      when something of this plan is still running, or could not be
      identified well enough to be sure that it is not.
    * ``surviving_pids`` names those leftovers, so the answer can tell
      the operator what is still running.
    """
    grace = _resolve_stop_grace()
    if grace is None:
        grace = DEFAULT_GRACE_SECONDS
    try:
        outcome = reap_plan(
            plan_dir,
            plan_id,
            reason=STOP_REAP_REASON,
            grace_seconds=grace,
        )
    except Exception:  # noqa: BLE001 — a failed sweep must not abort the stop
        _server.logger.exception(
            "stop_execution: could not sweep the plan's tree plan=%s",
            plan_id,
        )
        # The sweep is what says the tree is dead.  A sweep that did
        # not run says nothing, and "nothing" is not "dead".
        return False, []

    survivors: List[int] = []
    for entry in list(outcome.failed) + list(outcome.unknown):
        if not isinstance(entry, dict):
            continue
        try:
            survivors.append(int(entry.get("pid")))
        except (TypeError, ValueError):
            continue
    return outcome.clean(), survivors


def _read_execution_row(plan_id: str) -> Optional[Dict[str, Any]]:
    """The execution row as it is right now; ``None`` when there is none."""
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.execution_repository import (
        ExecutionRepository,
    )

    try:
        conn = open_db(_server._state_db_path())
        try:
            migrate(conn)
            return ExecutionRepository(conn).summary(plan_id)
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — a missing row is not a stop
        return None


def _restore_execution_row(
    plan_id: str,
    previous: Optional[Dict[str, Any]],
    surviving_pids: List[int],
) -> None:
    """Put the execution row back after a stop that did not hold.

    The stop marks the row ``stopped`` *before* it kills anything,
    because the executor's watcher thread and the heartbeat watchdog
    both act on a row that still says ``running``.  When the kill
    turns out to be incomplete that mark is a lie — the plan is still
    running — so the row goes back to what it was, with the pid it
    had.
    """
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.execution_repository import (
        ExecutionRepository,
    )

    status = (previous or {}).get("exec_status")
    pid = (previous or {}).get("exec_pid")
    if not status:
        # The stop created this row; there is no earlier run state to
        # go back to.  What there *is* is a process that is still
        # running, so the row says so.
        status = "running"
        pid = surviving_pids[0] if surviving_pids else None

    fields: Dict[str, Any] = {"exec_status": status}
    if pid is not None:
        fields["exec_pid"] = int(pid)
    try:
        conn = open_db(_server._state_db_path())
        try:
            migrate(conn)
            ExecutionRepository(conn).update_fields(
                plan_id, create_if_missing=True, **fields,
            )
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — the answer matters more
        _server.logger.exception(
            "stop_execution: could not restore the execution row "
            "plan=%s", plan_id,
        )


def _stop_state_without_handle() -> Dict[str, Any]:
    """The in-memory state a stop works on when the plan has none.

    A plan the backend has no record of can still own processes — the
    ledger says so, and the ledger outlives the backend.  The stop
    needs somewhere to write its mark, and it must not invent a run
    that never happened, so this is the smallest record that can carry
    the mark.
    """
    return {
        "status": "running",
        "process": None,
        "logs": deque(maxlen=100),
        "project_dir": None,
        "pid": None,
        "started_at": None,
        "ended_at": None,
        "stop_reason": None,
    }


def _stop_running_execution(
    plan_id: str,
    plan_dir: Path,
    state: Dict[str, Any],
    proc: Any,
    *,
    discard: bool,
) -> Tuple[str, List[int]]:
    """Mark, terminate, checkpoint — and report what is still alive.

    Returns ``(status, surviving_pids)``:

    * ``("stopped", [])`` — every process this plan owns is confirmed
      gone.  The plan is marked stopped, its ``exec_pid`` is cleared
      and the resume point is written.
    * ``("kill_incomplete", [pid, ...])`` — something of this plan
      survived.  The plan is **not** marked stopped, its ``exec_pid``
      is kept, and no resume point is written: the work was not
      paused, it is still running, and a resume point next to a live
      executor would start a second one.
    """
    from datetime import datetime
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.execution_repository import (
        ExecutionRepository,
        PlanNotFoundError as ExecPlanNotFoundError,
    )
    from pause_state import clear_pause_checkpoint

    # --- 0. what the row looked like before the mark ------------------
    # The mark below has to happen BEFORE the kill (step 2) — the
    # executor's watcher thread and the heartbeat watchdog both act on
    # a row that still says "running".  When the kill turns out to be
    # incomplete, that mark is a lie, and this is the row to put back.
    previous_row = _read_execution_row(plan_id)
    previous_status = state.get("status")
    previous_stop_reason = state.get("stop_reason")
    previous_ended_at = state.get("ended_at")

    # --- 1. mark ------------------------------------------------------
    # The plan is marked BEFORE anything is killed. The executor's
    # watcher thread and the heartbeat watchdog both act on
    # ``status == "running"``: if the kill landed first, the executor
    # could wake up, find a process that is gone and stamp the plan
    # ``failed`` — the one outcome a pause must never produce.
    #
    # ``stop_reason`` says ``pausing`` while the pause is in progress:
    # the process is still alive at this point, and the plan is not
    # merely stopped, it is being paused. It becomes
    # ``user_requested`` once the pause has completed.
    state["status"] = "stopped"
    state["stop_reason"] = "pausing"
    state["ended_at"] = datetime.now().isoformat()

    project_dir = state.get("project_dir")
    if not project_dir:
        try:
            resolved = _server._get_project_dir(plan_id)
        except Exception:  # noqa: BLE001 — a lookup failure is not a stop
            resolved = None
        project_dir = str(resolved) if resolved else None

    try:
        persist_conn = open_db(_server._state_db_path())
        try:
            migrate(persist_conn)
            fields: Dict[str, Any] = {
                "exec_status": "stopped",
                # The executor is about to be killed — the pid belongs
                # to a process that will not exist any more.  Leaving
                # it behind makes the row read as a live execution
                # (accident B, 2026-10-23).
                "exec_pid": None,
            }
            if project_dir:
                fields["project_dir"] = str(project_dir)
            ExecutionRepository(persist_conn).update_fields(
                plan_id, create_if_missing=True, **fields
            )
        finally:
            persist_conn.close()
    except ExecPlanNotFoundError:
        pass
    except Exception:  # noqa: BLE001 — the checkpoint matters more
        _server.logger.exception(
            "stop_execution: could not persist the stopped state "
            "plan=%s", plan_id,
        )

    # --- 1b. the cancel flag is NOT requested here --------------------
    # 2026-10-23: killing the executor is NOT enough to stop a plan.
    #
    # The repair executor is killed by step 2 below, and its
    # ``process.wait()`` callback comes back with ``rc=-15`` — which is
    # indistinguishable from a repair run that finished normally.
    # ``_on_repair_complete`` (verification_loop.py) reads that return
    # code as "the repair is done" and re-enters verification:
    # ``begin_verification`` → ``start_verification_cycle`` →
    # ``_run_repair_execution_async`` → a NEW executor subprocess.
    #
    # So without the cancel flag the operator's stop is a no-op for the
    # chain: stop → kill the repair executor → the callback re-enters
    # verification → a new repair round → a new executor. The gate in
    # ``_on_repair_complete`` that was written for exactly this case
    # ("if the operator stopped the plan while this repair was running,
    # do NOT re-enter verification") consults
    # ``verification_cancel.is_cancelled(plan_id)`` — and nothing ever
    # flipped the flag. The gate was right; nothing ever flipped it.
    #
    # 2026-11-21: the flag is requested by the CALLER, on the request
    # thread, and NOT from here.  This half runs on the background stop
    # worker, and a request from here had no ordering guarantee against
    # the resume's ``clear()`` (``start_execution``): a background half
    # that arrived after the clear re-raised the flag on a plan that
    # had already been resumed, and the resumed plan was born
    # cancelled — the verification chain could never run again.  One
    # stop is ONE request for ONE cancel, and the request belongs to
    # the thread that answered the operator:
    #
    #   * the asynchronous path asks for it in
    #     ``_stop_execution_asynchronously`` — on the request thread,
    #     before the shutdown is handed over;
    #   * the synchronous fallback asks for it in ``stop_execution`` —
    #     also on the request thread, before it calls this function.
    #
    # Both ask for it BEFORE the kill, so the flag is already in place
    # when the killed process's callback fires.

    # --- 2. terminate -------------------------------------------------
    # The ledger first: it knows the whole tree — the executor, its
    # sub-agents, the VP services — and it knows it even when the
    # in-memory handle is gone (a backend restart took the handle with
    # it).  The reaper kills children first and checks every identity
    # before it signals.
    #
    # 2026-12-06: the stop intent is declared **before** the first
    # signal goes out, for every pid this stop is about to take down.
    # Without it a crash report could say "SIGTERM" and nothing else:
    # the framework had no way to tell this stop from a kill that
    # arrived from outside it.  The declaration is best-effort — it must
    # never stand between the operator and the stop they asked for.
    _declare_operator_stop(plan_id, plan_dir, proc)

    sweep_clean, survivors = _stop_sweep_from_ledger(plan_id, plan_dir)

    # Then the handle's own process group: the fallback for whatever
    # the ledger never knew about.  Only THIS plan's group — another
    # plan's executor is none of this stop's business.
    #
    # The kill is what proves the handle's process is gone: it waits
    # for the group and escalates to SIGKILL before it returns.  A kill
    # that blew up proves nothing, so the handle's pid counts as a
    # survivor.
    hard_killed = False
    if proc is not None and proc.poll() is None:
        try:
            hard_killed = bool(
                _server._kill_process_tree(
                    proc, grace_seconds=_resolve_stop_grace()
                )
            )
        except Exception:  # noqa: BLE001 — a failed kill is reported
            _server.logger.exception(
                "stop_execution: could not terminate the executor "
                "plan=%s", plan_id,
            )
            try:
                survivors.append(int(proc.pid))
            except (TypeError, ValueError):
                pass

    if not sweep_clean or survivors:
        # --- 2b. the tree did not die ----------------------------------
        # The plan is still running.  Put the row and the in-memory
        # state back: a row that says "stopped" with the pid cleared
        # is the exact lie this endpoint exists to stop telling.
        _restore_execution_row(plan_id, previous_row, survivors)
        state["status"] = previous_status or "running"
        state["stop_reason"] = previous_stop_reason
        state["ended_at"] = previous_ended_at
        _server.logger.error(
            "stop_execution: the plan's tree did not die plan=%s "
            "surviving_pids=%s", plan_id, survivors,
        )
        return STOP_STATUS_KILL_INCOMPLETE, survivors

    # --- 2c. the verification round this stop interrupted --------------
    # 2026-12-29 (the hand-off incident).  The stop above killed the
    # plan's execution tree — and the plan's verification round may have
    # been IN that tree's place: the round's own thread had already
    # ended (it handed the plan to a repair execution) and the repair
    # executor is what this stop just killed.  Nothing of that round was
    # running any more, but its in-memory record still said "running",
    # and that record outlived the stop:
    #
    # * the automatic verification entry read it and SKIPPED the round
    #   nobody was running (the duplicate-start guard), and
    # * the watchdog read it and wrote the plan ``failed``
    #   (``verification_thread_died_unexpectedly``).
    #
    # So the stop converges the record: a round a stop interrupted is
    # frozen ("pending"), it keeps its number and its verdicts, and it is
    # not written off as a failure.  A stop is a pause, not a verdict.
    #
    # This happens only when the tree really died: a stop that could not
    # kill everything did NOT stop the plan, so it must not freeze its
    # round either (that branch returned above).
    interrupted_round: Optional[int] = None
    try:
        converged = _server._converge_stopped_verification_round(
            plan_id, reason="the operator stopped the plan",
        )
    except Exception:  # noqa: BLE001 — the stop must not fail over this
        _server.logger.exception(
            "stop_execution: the stopped verification round's record could "
            "not be converged plan=%s", plan_id,
        )
        converged = None
    if isinstance(converged, dict):
        round_n = converged.get("verification_round")
        if isinstance(round_n, int) and round_n > 0:
            interrupted_round = round_n

    # --- 3. checkpoint ------------------------------------------------
    # Written AFTER the termination completed, so it describes the
    # interruption as it actually ended: a hard kill is a different
    # kind of interruption than a cooperative exit, and the resume
    # strategy follows from it.
    interrupted, unfinished = _stop_interruption(
        plan_id, plan_dir, hard_killed=hard_killed
    )
    if discard:
        # "Throw it away" — the resume point goes with the work.
        clear_pause_checkpoint(plan_dir)
    else:
        _write_execution_pause_checkpoint(
            plan_dir,
            project_dir=project_dir,
            interrupted_tasks=interrupted,
            unfinished_tasks=unfinished,
            verification_round=interrupted_round,
        )

    # --- 4. the pause is over ----------------------------------------
    # The reason for it is no longer "a pause is in progress" but the
    # stop that was asked for.
    state["stop_reason"] = "user_requested"

    # The phase is parked by the caller: parking can fail, and a
    # refusal has to reach the answer as ``phase_transition_error`` —
    # the caller is what builds the answer.
    return STOP_STATUS_STOPPED, []


def _write_execution_pause_checkpoint(
    plan_dir: Path,
    *,
    project_dir: Optional[str],
    interrupted_tasks: Any,
    unfinished_tasks: Any,
    verification_round: Optional[int] = None,
) -> Dict[str, Any]:
    """Write the execution's pause point WITHOUT losing the verification's.

    There is ONE checkpoint file per plan, and the two sides write
    different documents into it: the execution stop writes
    ``kind="execution"``, the verification stop writes
    ``kind="verification"`` plus the round it interrupted and the
    verdicts that round had already reached
    (``routes.verification._write_verification_checkpoint``).

    2026-12-29: the two can land on the same plan.  The lifecycle
    facade's "both" branch stops the verification FIRST and the
    execution SECOND — so the execution's write landed ON TOP of the
    verification's document, and the round number and the verdicts were
    gone.  The verdicts are the round's work: a resume that lost them
    re-asked the verification points the round had already answered,
    which is the whole point of a checkpoint.

    So the execution's write **carries the verification side's content
    forward**: the round number and the verdicts it finds in the
    checkpoint that is already there, and ``kinds`` records that the
    pause covered both kinds of work.

    What is NOT changed:

    * the document's ``kind`` stays ``"execution"`` — the execution is
      what this stop interrupted, and the execution side is what reads
      this file (``_read_execution_checkpoint`` accepts
      ``kind="execution"``); and
    * the plan's ``plan_verification`` row is NOT rewritten.  That row
      is the verification side's own durable trace — it names the round
      that was in flight and holds the verdicts the executor appended as
      it went — and ``routes.verification._resolve_start_round`` reads
      it to resume an interrupted round.  Rewriting it here would make
      the next start run round N+1 and throw the interrupted round's
      verdicts away.

    The verdicts are re-added with a second atomic write, exactly as
    ``routes.verification._write_verification_checkpoint`` does: the
    document's shape belongs to ``pause_state``, and the verdict list is
    verification-specific.
    """
    from pause_state import (
        checkpoint_path,
        read_pause_checkpoint,
        write_pause_checkpoint,
    )
    from utils.atomic_io import atomic_write_json

    preserved_round = verification_round
    preserved_verdicts: List[Dict[str, Any]] = []
    try:
        existing = read_pause_checkpoint(plan_dir)
    except Exception:  # noqa: BLE001 — an unreadable checkpoint is no checkpoint
        existing = None
    if isinstance(existing, dict):
        covered = existing.get("kinds")
        covers_verification = (
            existing.get("kind") == "verification"
            or (isinstance(covered, list) and "verification" in covered)
        )
        if covers_verification:
            if preserved_round is None:
                existing_round = existing.get("verification_round")
                if isinstance(existing_round, int) and existing_round > 0:
                    preserved_round = existing_round
            existing_verdicts = existing.get("verdicts")
            if isinstance(existing_verdicts, list):
                preserved_verdicts = [
                    verdict for verdict in existing_verdicts
                    if isinstance(verdict, dict)
                ]

    checkpoint = write_pause_checkpoint(
        plan_dir,
        kind="execution",
        project_dir=project_dir,
        reason="user_requested",
        interrupted_tasks=interrupted_tasks,
        unfinished_tasks=unfinished_tasks,
        verification_round=preserved_round,
        kinds=(
            ["execution", "verification"]
            if preserved_round is not None or preserved_verdicts
            else None
        ),
    )
    if preserved_verdicts:
        checkpoint["verdicts"] = preserved_verdicts
        atomic_write_json(
            checkpoint_path(plan_dir), checkpoint, logger=_server.logger,
        )
    return checkpoint


def _request_verification_cancel(plan_id: str) -> None:
    """Ask the verification chain to stop — on the request thread.

    2026-11-21. One stop is ONE request for ONE cooperative cancel, and
    the request belongs to the thread that answered the operator: the
    request thread asks for it BEFORE the shutdown is handed over to
    the background worker, and the background half never asks for it
    again.

    The reason is an ordering. The resume clears the flag
    (``start_execution`` → ``verification_cancel.clear``) on the
    request thread, and a cancel asked for by the background half had
    no guarantee against that clear: a half that arrived late re-raised
    the flag on a plan that had already been resumed, and the resumed
    plan was born cancelled — the verification chain could never run
    again.

    The idle path does NOT ask for a cancel: a stop of a plan that is
    not running has no round to cancel, and that semantic is unchanged.
    """
    try:
        import verification_cancel

        verification_cancel.request_cancel(plan_id)
    except Exception:  # noqa: BLE001 — a missing flag must not abort the stop
        _server.logger.exception(
            "stop_execution: could not request the verification cancel "
            "plan=%s", plan_id,
        )


def _stop_routing_snapshot(plan_id: str) -> Tuple[Optional[str], int]:
    """The plan's routing row as the authority sees it: (phase, version).

    A refusal is made against a state, so it has to NAME that state:
    the phase the plan is in, and the version of the row that says so.
    The row is read through the repository — the very row the phase
    moves are made against — and not out of a legacy JSON file: a copy
    of an older moment is not a state a refusal may be made against.
    """
    sm = _server._open_state_machine()
    if sm is None:
        return None, 0
    _conn, routing, _execution, _verification, _artifact = sm
    try:
        row = routing.current(plan_id) or {}
    finally:
        _server._close_state_machine(sm)
    phase = str(row.get("current_phase") or "") or None
    return phase, int(row.get("version") or 0)


def _stop_phase_refusal(plan_id: str) -> JSONResponse:
    """The answer to a stop the phase refused.

    2026-11-28 (VP-015).  A refusal travels in the ONE envelope every
    refusal travels in: ``{"error": {"code", "current_phase",
    "version"}}`` — the code is ``STATE_NOT_ALLOWED`` (the phase is
    what refused, so the phase is what the code says), and the phase
    and the version name the state that refused.

    The RUNNING path keeps its own shape (200 + a prose
    ``phase_transition_error``): there the work WAS killed and only the
    parking failed, which is a partial result and not a refusal.
    """
    import state_authority as _state_authority

    phase, version = _stop_routing_snapshot(plan_id)
    return JSONResponse(
        status_code=409,
        content=_state_authority.refusal_body(
            _state_authority.ApplyResult(
                ok=False,
                code=_state_authority.ReasonCode.STATE_NOT_ALLOWED,
                version=version,
                phase=phase,
            )
        ),
    )


def _stop_idle_execution(
    plan_id: str, plan_dir: Path, *, discard: bool
) -> Union[Dict[str, Any], JSONResponse]:
    """A stop against a plan that is not running.

    Two cases, one answer shape:

    * the plan already has a checkpoint — a previous stop paused it
      and this is a repeat of that stop. The checkpoint on disk IS the
      answer, so it is returned unchanged. Rewriting it would move
      ``paused_at`` and lose the record of when the interruption
      actually happened.
    * there is no checkpoint — nothing was interrupted, so there is
      nothing to pause and nothing to record.

    2026-10-23: the idle path used to leave the phase completely
    alone. A plan sitting in ``verification_repairing`` (or ``ready``,
    or ``queued``) that the operator stopped therefore kept a phase
    that says "live" — the stop did not hold for anything that reads
    the phase. The plan is now parked in ``stopped`` whenever it is
    not already in a terminal phase, on BOTH branches (the one with a
    checkpoint and the one without).

    2026-11-28 (VP-015): a phase that REFUSES the parking refuses the
    STOP.  The idle path kills no work, so there is no partial result
    to report — the answer is the refusal envelope, and the plan is
    left exactly as it was (a refusal writes nothing).
    """
    from pause_state import clear_pause_checkpoint, read_pause_checkpoint

    # Park the phase first: the phase is what the answer is made
    # against, and a phase that refuses the parking refuses the stop.
    phase_transition_error = _park_plan_in_stopped_phase(
        plan_id, plan_dir, skip_terminal=True,
    )
    if phase_transition_error is not None:
        return _stop_phase_refusal(plan_id)

    existing = read_pause_checkpoint(plan_dir)
    if discard:
        clear_pause_checkpoint(plan_dir)
        return _stop_response(paused=False, paused_at=None, interrupted=0)
    if existing is not None:
        return _stop_response(
            paused=True,
            paused_at=existing.get("paused_at"),
            interrupted=len(existing.get("interrupted_tasks") or []),
        )
    return _stop_response(paused=False, paused_at=None, interrupted=0)


# ---------------------------------------------------------------------------
# The plan-level stopping phase
# ---------------------------------------------------------------------------

#: The plan-level phase a stop parks the plan at while the stop is in
#: progress.  ``plan_state`` owns the vocabulary; this is the one name
#: this module writes (arch decision 1 — the execution stop and the
#: verification stop share ONE stopping phase, so a plan that is being
#: stopped says so the same way whoever asks).
_USER_STOPPING_PHASE = "user_stopping"

#: The phases an execution stop may come from.  A stop that arrives
#: from any other phase is not this stop's business, and it keeps the
#: behaviour it always had — the change does not reach sideways into
#: another kind of work.
_EXECUTION_STOP_SOURCE_PHASES = ("executing",)

#: The kind a survivor of the execution scope carries when it is the
#: plan's own executor.  The shared scanner knows the verification
#: sub-agents and the repair executor; the main executor is this
#: route's own business.
_KIND_EXECUTION_EXECUTOR = "execution_executor"

#: The kind the stop's own background worker carries.  It is not a
#: process — its pid is 0 — so the escalation can never signal it.
_KIND_STOP_WORKER = "stop_worker"

#: The environment variable that sets the quiet window.
_STOP_QUIET_ENV = "PDT_STOP_QUIET_SECONDS"


#: The background workers that are shutting a plan's execution down.
#: The plan id is the key; the value is the number of workers that are
#: still running for that plan.  The entry is also what the quiet
#: window watches — while a worker runs, the resume point is not
#: written yet, so the plan is not quiet yet.
#:
#: It is a COUNT and not a single entry because two stops of the same
#: plan can overlap.  The ledger used to keep one event per plan: the
#: second worker overwrote the first one's entry, and the first worker
#: to finish popped the SECOND's entry and set it — so the ledger said
#: "this plan's stop has finished" while a stop was still running.  The
#: quiet judgement believed it, parked the plan in the ``stopped``
#: phase, and let a resume through — while the stop that was still
#: running could go on to change the plan's state.
_stop_workers: Dict[str, int] = {}
_stop_workers_lock = threading.Lock()


def _stop_worker_started(plan_id: str) -> None:
    """Record that this plan's stop has one more background worker running."""
    with _stop_workers_lock:
        _stop_workers[plan_id] = _stop_workers.get(plan_id, 0) + 1


def _stop_worker_running(plan_id: str) -> bool:
    """True while ANY of this plan's stop workers is still running.

    The plan is quiet only when the LAST of its stops is done: a stop
    that is still running keeps the plan from being parked in the
    ``stopped`` phase, and keeps it from being resumed.
    """
    with _stop_workers_lock:
        return _stop_workers.get(plan_id, 0) > 0


def _stop_worker_finished(plan_id: str) -> None:
    """Record that ONE of this plan's stop workers is done.

    The plan's stop is over only when the last worker is done, so this
    decrements the plan's count and leaves the entry in place while
    another worker is still running.
    """
    with _stop_workers_lock:
        remaining = _stop_workers.get(plan_id, 0) - 1
        if remaining > 0:
            _stop_workers[plan_id] = remaining
        else:
            _stop_workers.pop(plan_id, None)


def _resolve_stop_quiet_seconds() -> float:
    """The quiet window this stop waits for before it may park the plan.

    The deployment's ``PDT_STOP_QUIET_SECONDS`` applies — the window is
    the deployment's policy, and a stop that hard-coded it would ignore
    the operator's setting.  A value that is not a number, or a
    negative one, falls back to the supervisor's default: a window that
    is not a window must never shorten the wait to nothing.
    """
    raw = os.environ.get(_STOP_QUIET_ENV)
    if raw is not None and raw.strip():
        try:
            value = float(raw)
        except ValueError:
            value = -1.0
        if value >= 0:
            return value

    import stop_supervisor

    return float(stop_supervisor.DEFAULT_QUIET_SECONDS)


def _execution_plan_phase(plan_id: str, plan_dir: Path) -> str:
    """The phase the plan is in right now.

    Read through ``PlanState`` — the same reader the parking helper
    uses — so the stop and the parking agree on where the plan is.  A
    plan that cannot be read has no phase this stop may act on, and an
    empty string says exactly that.
    """
    try:
        ps = _server.PlanState(plan_dir)
        ps.reload()
        phase = ps.get_current_phase()
    except Exception:  # noqa: BLE001 — an unreadable phase is not a phase
        _server.logger.exception(
            "stop_execution: could not read the plan's phase plan=%s",
            plan_id,
        )
        return ""
    return str(phase or "")


def _plan_stop_record(plan_id: str) -> Optional[Any]:
    """The plan's stop record, or ``None`` when it is not stopping.

    The record is written when a stop closes its gate and cleared when
    the stop's finalize parks the plan.  It is the one piece of state
    that says "a stop is in progress for this plan", and it says *which*
    work is stopping — the scope — which the phase alone does not.
    """
    import stop_state

    try:
        return stop_state.get(plan_id)
    except Exception:  # noqa: BLE001 — an unreadable record is not a stop
        _server.logger.exception(
            "[execution_stopping] could not read the stop record plan=%s",
            plan_id,
        )
        return None


def _plan_is_stopping(plan_id: str, plan_dir: Path) -> bool:
    """True while a stop is in progress for this plan.

    Two pieces of evidence, and both of them are needed:

    * the **stop record** — it names the scope of the stop and it is
      the record the quiet window is judged by;
    * the **durable phase** — the record is process-local, so a
      backend that restarted in the middle of a stop still has to know
      that the plan is stopping.  The phase is what survives the
      restart.
    """
    if _plan_stop_record(plan_id) is not None:
        return True
    return _execution_plan_phase(plan_id, plan_dir) == _USER_STOPPING_PHASE


def _execution_executor_pid(plan_id: str) -> int:
    """The pid of the plan's executor, or 0 when it has none.

    The in-memory handle is the first source — it is the process this
    backend started.  The recorded pid is the second: the handle dies
    with the backend, the pid outlives it.
    """
    state = _server._execution_state.get(plan_id) or {}
    proc = state.get("process")
    if proc is not None:
        try:
            pid = int(getattr(proc, "pid", 0) or 0)
        except (TypeError, ValueError):
            pid = 0
        if pid > 0:
            return pid
    try:
        return int(state.get("pid") or 0)
    except (TypeError, ValueError):
        return 0


def _pid_is_alive(pid: int) -> bool:
    """True when ``pid`` still names a running process.

    The reaper's own predicate — the same one the stop path uses — so
    "alive" means one thing in the process.
    """
    try:
        import process_reaper

        return bool(process_reaper._alive(pid))
    except Exception:  # noqa: BLE001 — an unreadable pid is not a live one
        _server.logger.exception(
            "stop_execution: liveness probe failed pid=%s", pid,
        )
        return False


def _execution_stop_survivors(plan_id: str) -> List[Any]:
    """The live processes this plan's execution still has.

    The shared scanner knows the verification sub-agents and the repair
    executor; the main executor is this route's own business, so it is
    added here.  A stop that could not see the executor would call the
    plan quiet while the executor was still burning tokens.

    The stop's own worker is reported too: while it runs, the resume
    point is not written yet, so the plan is not quiet yet.  It is not a
    process — its pid is 0 — so the escalation can never signal it.
    """
    import verification_quiesce
    from verification_quiesce import Survivor

    try:
        survivors = list(verification_quiesce.scan_plan_processes(plan_id))
    except Exception:  # noqa: BLE001 — a scan that fails is an empty scan
        _server.logger.exception(
            "stop_execution: survivor scan failed plan=%s", plan_id,
        )
        survivors = []

    pid = _execution_executor_pid(plan_id)
    if pid > 0 and _pid_is_alive(pid):
        if not any(getattr(s, "pid", 0) == pid for s in survivors):
            survivors.append(
                Survivor(pid=pid, kind=_KIND_EXECUTION_EXECUTOR, detail=""),
            )

    if _stop_worker_running(plan_id):
        survivors.append(
            Survivor(pid=0, kind=_KIND_STOP_WORKER, detail=""),
        )

    return survivors


def _public_survivors(survivors: List[Any]) -> List[Dict[str, Any]]:
    """The survivors as the answer reports them.

    The stop's own worker is not one of them: it is part of the stop,
    not part of the work the stop is fighting, and its pid is 0.
    """
    return [
        {
            "pid": int(getattr(s, "pid", 0) or 0),
            "kind": str(getattr(s, "kind", "") or ""),
            "detail": str(getattr(s, "detail", "") or ""),
        }
        for s in survivors
        if getattr(s, "kind", "") != _KIND_STOP_WORKER
    ]


def _execution_stopping_answer(
    plan_id: str, *, previous_phase: str, survivors: List[Any],
    discard: bool = False,
) -> Dict[str, Any]:
    """The answer a stop gives while the stop is still in progress.

    ``status`` is ``stopping`` — not ``stopped``: the plan is on its
    way down and the answer says so.  ``survivors`` says what was
    still running when the stop was asked for, and ``previous_phase``
    says which phase the plan came from, so a caller can tell a
    stopped execution from a stopped verification round.

    The pause contract is unchanged: the stop is a pause, and the
    resume point is written by the background layer.  ``paused``
    answers the REQUEST that was made: ``?discard=true`` means the
    work is thrown away instead of paused, so the answer says the
    work was not paused — whether the answer comes from the first
    stop or from a repeated one.
    """
    import stop_state

    public = _public_survivors(survivors)
    return {
        "status": "stopping",
        "plan_id": plan_id,
        "stop_scope": stop_state.SCOPE_EXECUTION,
        "previous_phase": previous_phase,
        "survivors": public,
        "stopped_at": datetime.now().isoformat(),
        "reason": "user_stopped",
        "paused": not discard,
        # Whether the plan still had work running when the stop was
        # asked for.  A stop that is still in progress is a stop of a
        # plan that is still busy — the answer says both.
        "still_running": bool(public),
    }


def _start_execution_stop_supervisor(plan_id: str) -> None:
    """Hand the quiet window to the background supervisor.

    The supervisor owns the wait: it watches the plan's process tree,
    escalates to signals for whatever ignores the cooperative stop, and
    calls the finalize callback with its verdict.  One supervisor per
    plan — the module reuses a running one, so a stop that is asked
    for twice stays one stop.
    """
    import stop_supervisor

    try:
        stop_supervisor.start(
            plan_id,
            finalize=_finalize_execution_stop,
            scan=_execution_stop_survivors,
            quiet_seconds=_resolve_stop_quiet_seconds(),
        )
    except Exception:  # noqa: BLE001 — a stop without a supervisor is still a stop
        _server.logger.exception(
            "stop_execution: could not start the stop supervisor plan=%s",
            plan_id,
        )


def _finalize_execution_stop(plan_id: str) -> None:
    """The background layer's verdict on an execution stop.

    Called by the supervisor once the plan has fallen silent (or once
    the hard limit was reached).  Two cases, and the difference is the
    whole point of the phase:

    * **the plan is quiet** — it is parked in the ``stopped`` phase, the
      services the run started are reaped, the requeue intent (if there
      was one) is delivered, and the stop record is cleared;
    * **the plan is not quiet** — the phase stays ``user_stopping``,
      because a plan that is still working is not a stopped plan, and
      the stop record stays too, because the stop is still in progress.

    The parking is the very helper the synchronous stop used, so the
    phase the stop lands in is the phase the stop always landed in.

    The requeue is delivered **here** and not by the request: the move
    back to ``queued`` must happen after the plan has fallen silent
    (PRD G3 / T3) — a plan that is queued while its processes are still
    alive is a plan that says one thing and is another.
    """
    import stop_state

    survivors = list(getattr(plan_id, "survivors", []) or [])
    plan_id = str(plan_id)

    if survivors:
        _server.logger.warning(
            "stop_execution: the plan is still busy — the phase stays "
            "'%s' plan=%s survivors=%s",
            _USER_STOPPING_PHASE, plan_id, len(survivors),
        )
        if stop_state.requeue_requested(plan_id):
            # 进程还活着 → 不许排队。一个还在跑的计划排进队列等于让第二个
            # 执行器接手同一个计划。意图丢掉：这一轮不交付。
            _server.logger.warning(
                "stop_execution: the plan is still busy — the requeue is "
                "not delivered plan=%s survivors=%s",
                plan_id, len(survivors),
            )
            stop_state.clear_requeue(plan_id)
        return

    plan_dir = _server._plan_dir(plan_id)
    error = _park_plan_in_stopped_phase(plan_id, plan_dir, skip_terminal=True)
    if error is not None:
        _server.logger.error(
            "stop_execution: could not park the plan in the 'stopped' "
            "phase plan=%s: %s", plan_id, error,
        )
        return

    # The services the run started are reaped now and not before: the
    # run owned them, and the run is really over now.
    try:
        _server._reap_managed_services(
            plan_id, plan_dir, "execution_stopped",
        )
    except Exception:  # noqa: BLE001 — the reap never raises by design
        _server.logger.exception(
            "stop_execution: could not reap the managed services "
            "plan=%s", plan_id,
        )

    # The requeue is delivered here: the plan is quiet now, so the move
    # back to the waiting phase is legal ('stopped' → 'queued') and true.
    if stop_state.requeue_requested(plan_id):
        _deliver_requeue_after_stop(plan_id, plan_dir)

    # The stop is over: the record must not gate the next run.
    stop_state.clear(plan_id)


def _deliver_requeue_after_stop(plan_id: str, plan_dir: Path) -> None:
    """Put a stopped plan back into the waiting phase (``queued``).

    The intent was armed by the caller that asked for the requeue
    (``plan_lifecycle_service``); this is where it is paid out — after
    the quiet window, when the plan really fell silent.

    Two writes, and both are needed:

    * the terminal verdict on the execution row is cleared — the listing
      reads **two** verdicts, and a queued plan whose row still says
      ``stopped`` is filtered out of the listing (the card the operator
      asked for never appears);
    * the phase moves ``stopped → queued`` (that edge already exists —
      the state machine's, not a new one).

    The order is deliberate: the **verdict goes first**.  The phase is
    the verdict the listing flips on — a plan at ``stopped`` is terminal
    whatever its row says — so clearing the row first leaves the two
    verdicts consistent at every instant: the plan enters the listing
    exactly when the phase says ``queued``, never a moment before.
    The other order would leave a window in which the phase says
    ``queued`` and the listing still hides the plan.

    The intent is dropped either way: a requeue that was not delivered
    must not be delivered by some later, unrelated stop.
    """
    import stop_state
    from plan_lifecycle_service import PlanLifecycleService

    PlanLifecycleService._clear_terminal_exec_verdict(plan_id)

    try:
        delivered = PlanLifecycleService._requeue_to_queued(plan_dir)
    except Exception:  # noqa: BLE001 — a requeue never breaks the stop
        _server.logger.exception(
            "stop_execution: could not move the plan back to the 'queued' "
            "phase plan=%s", plan_id,
        )
        delivered = False

    if not delivered:
        _server.logger.warning(
            "stop_execution: could not move the plan back to the 'queued' "
            "phase plan=%s; it stays stopped", plan_id,
        )
    stop_state.clear_requeue(plan_id)


def _stop_execution_worker(
    plan_id: str,
    plan_dir: Path,
    state: Dict[str, Any],
    proc: Any,
    *,
    discard: bool,
) -> None:
    """The background half of the stop: kill the tree, write the resume point.

    The phase is NOT flipped here — that is the background layer's
    verdict, made when the plan is really quiet.  A phase that claims
    the work stopped while it is still running is the lie this endpoint
    used to tell.
    """
    try:
        status, survivors = _stop_running_execution(
            plan_id, plan_dir, state, proc, discard=discard,
        )
        if status == STOP_STATUS_KILL_INCOMPLETE:
            _server.logger.error(
                "stop_execution: the plan's tree did not die plan=%s "
                "surviving_pids=%s", plan_id, survivors,
            )
    except Exception:  # noqa: BLE001 — the thread ends either way
        _server.logger.exception(
            "stop_execution: the stop's background worker failed plan=%s",
            plan_id,
        )
    finally:
        _stop_worker_finished(plan_id)


def _start_execution_stop_worker(
    plan_id: str,
    plan_dir: Path,
    state: Dict[str, Any],
    proc: Any,
    *,
    discard: bool,
) -> None:
    """Shut the plan's tree down, off the request thread.

    The kill takes seconds — a SIGTERM grace, then an escalation — and
    the answer has to come back in milliseconds.  So the shutdown runs
    on its own thread, and the request only hands it over.
    """
    _stop_worker_started(plan_id)
    thread = threading.Thread(
        target=_stop_execution_worker,
        args=(plan_id, plan_dir, state, proc),
        kwargs={"discard": discard},
        name=f"execution-stop:{plan_id}",
        daemon=True,
    )
    thread.start()


def _stop_execution_asynchronously(
    plan_id: str,
    plan_dir: Path,
    state: Dict[str, Any],
    proc: Any,
    *,
    discard: bool,
    previous_phase: str,
) -> Optional[Dict[str, Any]]:
    """Close the gate, hand the shutdown over, and answer ``stopping``.

    Returns the answer, or ``None`` when the gate could not be closed —
    another path owns the plan's phase — and the caller then keeps the
    behaviour it always had.
    """
    import stop_state
    import verification_cancel
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.routing_repository import (
        ConflictError,
        PlanNotFoundError,
        RoutingRepository,
    )

    # --- 1. close the gate ---------------------------------------------
    # The routing row is parked at the plan-level stopping phase: from
    # here the plan says "a stop is in progress", and the spawn gate
    # refuses to start new work for it.  The phase is NOT flipped to a
    # stopped phase here — that is the background layer's decision
    # (arch decision 3), made when the plan is really quiet.
    conn = open_db(_server._state_db_path())
    try:
        migrate(conn)
        RoutingRepository(conn).try_mark_phase(
            plan_id, _EXECUTION_STOP_SOURCE_PHASES, _USER_STOPPING_PHASE,
        )
    except (ConflictError, PlanNotFoundError):
        _server.logger.warning(
            "stop_execution: the plan was moved by another path — the "
            "stop does not overwrite it plan=%s", plan_id,
        )
        return None
    except Exception:  # noqa: BLE001 — a failed gate must not 500
        _server.logger.exception(
            "stop_execution: could not park the plan at the stopping "
            "phase plan=%s", plan_id,
        )
        return None
    finally:
        conn.close()

    # --- 2. the stop record -------------------------------------------
    # The record is written once per plan: a second stop returns the
    # FIRST record instead of replacing it, so the dispatch baseline
    # stays the one that was taken when the stop really began.
    try:
        stop_state.begin(
            plan_id,
            stop_state.SCOPE_EXECUTION,
            previous_phase=previous_phase,
            dispatch_baseline=verification_cancel.dispatch_total(plan_id),
        )
    except Exception:  # noqa: BLE001 — the record is not the answer
        _server.logger.exception(
            "stop_execution: could not write the stop record plan=%s",
            plan_id,
        )

    # --- 3. the work that was still running ---------------------------
    # Read BEFORE the shutdown starts, so it describes the plan as it
    # was when the operator pressed stop.
    survivors = _execution_stop_survivors(plan_id)

    # --- 4. the cancel flag -------------------------------------------
    # The flag goes up BEFORE anything is killed: a killed executor
    # fires its callback immediately, and that callback re-enters
    # verification unless the flag is already set.
    #
    # It is asked for HERE, on the request thread, and not by the
    # background half: one stop is one cancel, and the request has to
    # be ordered against the resume's ``clear()``.
    _request_verification_cancel(plan_id)

    # --- 5. the shutdown, off the request thread ----------------------
    _start_execution_stop_worker(
        plan_id, plan_dir, state, proc, discard=discard,
    )

    # --- 6. the background layer owns the quiet window ----------------
    _start_execution_stop_supervisor(plan_id)

    return _execution_stopping_answer(
        plan_id, previous_phase=previous_phase, survivors=survivors,
        discard=discard,
    )


@router.post("/api/execution/{plan_id}/stop", deprecated=True)
def stop_execution(plan_id: str, discard: bool = False):
    """Stop a running execution — and leave a resume point behind.

    **DEPRECATED (2026-12-08) — use** ``POST /api/plan/{plan_id}/lifecycle/stop``.

    This endpoint names the side in its URL, so a caller has to know
    whether it wants the execution side or the verification side before
    it can pick one. The facade says "stop this plan" and the backend
    decides — by who is running right now. The endpoint keeps working
    (external callers still use it); it carries a ``Deprecation: true``
    header, an OpenAPI ``deprecated`` flag, and a warning in the log
    naming the successor.

    A stop is a pause (core contract 1 / 2 / 6): the plan keeps
    whatever it had achieved, and the next start picks it up instead
    of re-running the whole round.

    2026-11-20 — this endpoint used to do its killing on the request
    thread and then answer ``{"status": "stopped"}``: the plan was
    parked in the ``stopped`` phase by the very request that asked
    for the stop, while the executor it had just signalled was still
    running.  The answer and the plan's truth were two different
    things — the same disease the verification stop had (task 9), and
    the same fix applies: **one plan-level stopping phase, shared by
    execution and verification**.

    A stop is a *process*, not an instant, and the process has an
    order:

      1. **Close the gate** — the routing row is CASed to the
         plan-level ``user_stopping`` phase and the stop record is
         written.  From here the plan says "a stop is in progress".
      2. **Shut the work down** — off the request thread.  The kill
         takes seconds (a SIGTERM grace, then an escalation), and the
         answer has to come back in milliseconds.
      3. **Answer ``stopping``** — with the scope, the phase the stop
         came from, and the work that was still running.
      4. **Flip the phase** — only once the plan has really fallen
         silent.  That decision belongs to the background layer, not
         to the request: a phase that claims the work stopped while it
         is still running is the bug this endpoint used to have.

    The shutdown itself keeps the order it always had:

      1. **Mark** — the in-memory state says ``stopped`` /
         ``pausing`` and ``exec_status`` is persisted, *before*
         anything is killed. The executor's watcher thread and the
         heartbeat watchdog both act on ``status == "running"``, so a
         kill that landed first could let the executor stamp the
         plan ``failed`` — the one outcome a pause must never
         produce.
      2. **Terminate** — the plan's whole tree is swept from the
         ledger (children first, every signal preceded by an identity
         check); the handle's own process group is the fallback for
         whatever the ledger never knew about. Another plan's
         executor is never touched.
      3. **Checkpoint** — the resume point is written *after* the
         termination completed, so it describes the interruption as
         it actually ended.

    ``?discard=true`` is the escape hatch: the work is thrown away
    instead of paused, the checkpoint is removed, and the answer says
    ``paused: false``.

    A stop that could not kill everything answers ``kill_incomplete``
    and names the pids that survived — a stop that kills nothing and
    says "stopped" is worse than no stop at all, because the operator
    stops looking.
    """
    from pause_state import read_pause_checkpoint

    # The deprecation warning goes on **first**: a caller that is told the
    # endpoint is on its way out has to be told it even when the stop is
    # refused. (The ``Deprecation`` header rides on the route class, so
    # it is on the answer whatever the answer is.)
    log_deprecated_endpoint(
        _server.logger, "POST /api/execution/{plan_id}/stop",
        LIFECYCLE_STOP_PATH, plan_id,
    )

    # VP-020: an archived plan is read-only — refuse before touching
    # ``_execution_state`` or any SQLite row. This endpoint had no
    # archived guard at all, so a stop against a pre-2026-08-05 plan
    # answered 200 and mutated the row.
    plan_dir = _server._plan_dir(plan_id)
    archived = _server._archived_plan_response(plan_dir)
    if archived is not None:
        return archived

    state = _server._execution_state.get(plan_id)
    proc = state.get("process") if state else None
    proc_alive = bool(proc is not None and proc.poll() is None)
    in_flight = bool(state) and (state.get("status") == "running" or proc_alive)

    # The ledger is the durable answer to "what does this plan still
    # own". The handle is not: it dies with the backend, so after a
    # restart the stop had nothing to kill — and it marked the plan
    # stopped anyway. The ledger only ever *adds* to what the stop
    # knows; it never takes work away from the idle path.
    ledger_live = ledger_live_records(plan_dir)

    # --- the shared stopping phase -------------------------------------
    # One plan-level stopping phase, shared by the execution stop and
    # the verification stop (arch decision 1).  A plan that is already
    # in it is being stopped: this request is the SAME stop, so it
    # answers the same way and does not start a second shutdown.
    phase = _execution_plan_phase(plan_id, plan_dir)
    if phase == _USER_STOPPING_PHASE:
        import stop_state

        record = stop_state.get(plan_id)
        _start_execution_stop_supervisor(plan_id)
        return _execution_stopping_answer(
            plan_id,
            previous_phase=(
                record.previous_phase if record is not None else phase
            ),
            survivors=_execution_stop_survivors(plan_id),
            discard=discard,
        )

    if in_flight or ledger_live:
        if state is None:
            state = _stop_state_without_handle()
        if phase in _EXECUTION_STOP_SOURCE_PHASES:
            answer = _stop_execution_asynchronously(
                plan_id, plan_dir, state, proc,
                discard=discard, previous_phase=phase,
            )
            if answer is not None:
                return answer
        # The cancel belongs to the REQUEST thread, and it is asked for
        # before the kill: a killed executor fires its callback
        # immediately, and that callback re-enters verification unless
        # the flag is already set.  The background half does not ask
        # for it — one stop is one cancel.
        _request_verification_cancel(plan_id)
        status, surviving_pids = _stop_running_execution(
            plan_id, plan_dir, state, proc, discard=discard,
        )
        if status == STOP_STATUS_KILL_INCOMPLETE:
            # The plan is still running: there is no resume point (a
            # resume next to a live executor would start a second one)
            # and the phase is left where it was — a phase that says
            # "stopped" for a plan that is still running is the same
            # lie, one level up.
            response = _stop_response(
                status=status,
                surviving_pids=surviving_pids,
                paused=False, paused_at=None, interrupted=0,
            )
        else:
            # A refusal here is reported, not swallowed (2026-10-23).
            # The plan is killed but not parked, so the phase still
            # says whatever it said before — and a phase that says
            # "verification_*" is read by the chain as "still live".
            phase_transition_error = _park_plan_in_stopped_phase(
                plan_id, plan_dir, skip_terminal=False,
            )
            checkpoint = None
            if not discard:
                checkpoint = read_pause_checkpoint(plan_dir)
            response = _stop_response(
                status=status,
                paused=checkpoint is not None,
                paused_at=(checkpoint or {}).get("paused_at"),
                interrupted=len(
                    (checkpoint or {}).get("interrupted_tasks") or []
                ),
                phase_transition_error=phase_transition_error,
            )
    else:
        response = _stop_idle_execution(plan_id, plan_dir, discard=discard)
        if isinstance(response, JSONResponse):
            # The phase refused the parking, so the stop is refused
            # (409 + the authority's envelope).  The idle path killed
            # no work, so there is nothing to reap and nothing to
            # record: the plan is left exactly as it was.
            return response

    # 2026-09-18 C3: stopping the execution phase is also an exit from
    # the workflow. The execution phase does not itself start declared
    # services (only verification's preflight does), but a plan that
    # was re-executed after a verification cycle can still have a
    # ledger from that cycle, and this is the last exit point that
    # would otherwise leave it behind.
    _server._reap_managed_services(plan_id, plan_dir, "execution_stopped")

    return response


def _serving_instance(db_path: Optional[Path]) -> Dict[str, Any]:
    """The identity of the process that is answering, and of its database.

    A reader that asks a port a question gets an answer, and the answer
    does not say WHO gave it.  That was enough until an instance died
    and another one took its port: the round could not say whether the
    200 it received came from the instance it had configured or from a
    stranger, and it could not say which ``state.db`` the counts came
    from either.  Two answers about "the same" plan then looked alike
    while being about different databases.

    So the answer names itself: the pid, the boot id (minted once per
    process, never changed), the start time, and the database this
    process read — by path AND by inode, because a different file at
    the same path is a different data plane.

    The database named here is the very file the counts were read from,
    so a reader can check the two against each other instead of
    trusting the label.
    """
    try:
        identity = _server._instance_identity(db_path)
    except Exception:  # noqa: BLE001 - an identity block must never 500
        identity = {}
    return {
        "pid": identity.get("pid"),
        "boot_id": identity.get("boot_id"),
        "state_db_path": identity.get("state_db_path"),
        "state_db_inode": identity.get("state_db_inode"),
        "started_at": identity.get("started_at"),
    }


def _execution_in_flight(
    exec_row: Optional[Dict[str, Any]],
    state: Optional[Dict[str, Any]],
) -> bool:
    """Is this plan's execution still running right now?

    Two facts, in this order:

    * **The row says whether the run is supposed to be going.**  A
      parked plan (``waiting_for_quota``) keeps the pid the executor
      will be resumed under, and that pid is gone for as long as the
      park lasts — so a pid on the row is NOT evidence of a live run,
      and a parked plan is not in flight.
    * **The process handle says whether it actually is.**  Only the
      process that started the run holds one; everywhere else the
      row's own word is the last word.

    The pid is deliberately NOT probed here.  Liveness is the
    watchdog's call — ``_recover_execution_states`` at boot and
    ``_lazy_check_execution`` at runtime are the two places allowed to
    ask it — and a third judge would answer the same run differently
    from the first, which is the exact shape of bug this endpoint is
    being fixed for.
    """
    state = state or {}
    row_status = str((exec_row or {}).get("exec_status") or "")
    status = row_status or str(state.get("status") or "")
    if status != "running":
        return False
    proc = state.get("process")
    if proc is not None:
        try:
            return proc.poll() is None
        except Exception:  # noqa: BLE001 - a dead handle is not a live run
            return False
    return state.get("ended_at") is None


@router.get("/api/execution/{plan_id}/progress")
def get_execution_progress(plan_id: str):
    """Real-time task progress.

    Resolution order (architecture decision point 3):

      1. ``plan_execution.task_progress`` (SQLite) — the
         ``ExecutionRepository.progress()`` snapshot is the
         authoritative counts when present.
      2. ``<PLANS_DIR>/<plan_id>/tasks.json`` — legacy fallback for
         plans that haven't yet been migrated to the state-machine
         task_progress write path.  ``cli.py --recover`` writes here
         (via ``--tasks-file``), so we still consult it to derive
         counts when the SQLite column is empty.
      3. ``<project_dir>/tasks.json`` — pre-refactor fallback.

    The ``current`` / ``next`` / ``api_error`` fields are still
    derived from the on-disk tasks.json (the per-task rich
    metadata that ``task_progress`` does not carry).  The
    ``pid`` / ``project_dir`` / ``execution_status`` fields are
    derived from the state-machine row + on-disk ``execution.json``
    mirror, NOT from ``_execution_state`` (no in-memory aggregation).

    2026-10-24 — the 404 gate is "there is no execution record", not
    "there is no project dir".  The gate used to read
    ``_get_project_dir()`` and answer 404 when it came back empty,
    which reported a quota-parked plan as a plan that was never
    started: the parked row exists, but nothing forces that row to
    carry a project directory, so the operator's question ("what is
    still left to do?") was answered with "call /start first" — on a
    plan that was already running and waiting for capacity.

    The ``plan_execution`` row IS the evidence that the plan was
    configured for execution.  Only its ABSENCE may produce the 404,
    and the original wording stays for that case: an operator who
    reads "not configured" can act on it.

    2026-10-26 — **the row is the truth and the registry is a cache.**
    The row (``plan_execution``) is the durable record of the run and
    the per-task rows (``plan_tasks``) are the durable record of the
    work; the in-memory registry (``_execution_state``) is one
    process's view of the row, and it goes stale the moment another
    process touches the plan.  A plan parked on capacity by the process
    that owns the run leaves every OTHER process holding a registry
    that still says "running" — with a pid that has since exited.

    The watchdog (``_lazy_check_execution``) judges the registry's
    status and probes the registry's pid, so a stale "running" made it
    judge a parked plan's dead pid: the pause was rewritten as a crash,
    the row was overwritten with ``failed``, and the interrupted task's
    ``in_progress`` row was reaped back to ``pending``.  The plan then
    reported "nothing is running and two tasks are still pending" for
    work that was merely waiting for capacity.

    So the row's verdict is adopted into the registry BEFORE the
    watchdog runs, the counts are read from the state database this
    process is bound to, and the answer names the instance that
    produced it (``serving_instance``) and whether the run is still in
    flight (``execution_in_flight``).  A reader can then tell this
    answer from another instance's answer about the same plan, and can
    tell a paused run from a dead one.
    """
    project_dir = _server._get_project_dir(plan_id)

    # --- Single state-machine connection ----------------------------------
    # ``execution_repository.summary`` (the row itself),
    # ``plan_task_repository.load_all`` (per-task runtime overlay) and
    # ``execution_repository.progress`` (aggregated ``task_progress``
    # column used as a sanity-check hint) all read from the same
    # SQLite file. We open the connection ONCE and pass the handle
    # to every repository so:
    #
    #   * the WAL / busy_timeout / synchronous PRAGMAs are applied
    #     once per request instead of twice,
    #   * the read-modify-write view is consistent — a writer that
    #     commits between two opens cannot show the overlay and
    #     the aggregated column out-of-order,
    #   * the second ``migrate()`` call (a no-op once the schema is
    #     current but still a DDL round-trip) is gone.
    #
    # The row is read FIRST because the 404 gate below needs it: the
    # gate is about the existence of the record, not about the
    # project dir it happens to carry.
    #
    # The database path is resolved ONCE and used twice: for the read
    # and for the identity block the answer carries.  The two cannot
    # disagree that way — the file named in the answer is the file the
    # counts came from.
    state_db_path: Optional[Path] = None

    runtime: dict = {}
    db_progress: Optional[dict] = None
    exec_row: Optional[dict] = None
    # The snapshot the envelope is rendered from.  Assembled on the
    # connection this request opened; ``None`` when the state database
    # could not be opened at all, and the envelope degrades.
    snapshot: Optional[Any] = None
    # The plan's workflow phase — the authority on where the plan IS,
    # as opposed to the execution row's answer about how the LAST run
    # ended.  Read on the same connection as the row.
    routing_phase: str = ""
    try:
        from state_machine.db.connection import open as open_db
        from state_machine.db.schema import migrate
        from state_machine.repositories.plan_task_repository import (
            PlanTaskRepository,
        )
        from state_machine.repositories.execution_repository import (
            ExecutionRepository,
        )
        from state_machine.repositories.routing_repository import (
            RoutingRepository,
        )

        state_db_path = Path(_server._state_db_path())
        sm_conn = open_db(state_db_path)
        try:
            migrate(sm_conn)
            exec_repo = ExecutionRepository(sm_conn)
            # The ``plan_execution`` row — the record that says this
            # plan was configured for execution at all.
            exec_row = exec_repo.summary(plan_id)
            # The routing row — the workflow's own answer about this
            # plan.  Read here so the status shown below can be
            # reconciled against it (a plan that finished must not keep
            # reporting the verdict of a run that was interrupted long
            # before).
            routing_row = RoutingRepository(sm_conn).current(plan_id)
            routing_phase = str((routing_row or {}).get("current_phase") or "")
            # Per-task runtime overlay (current schema; the fields it
            # carries are listed at ``_RUNTIME_OVERLAY_FIELDS`` below).
            runtime = PlanTaskRepository(sm_conn).load_all(plan_id)
            # Aggregated ``task_progress`` column — the sanity-check
            # hint consumed by the drift log below.
            db_progress = exec_repo.progress(plan_id)

            # The row's verdict is adopted into the registry BEFORE the
            # watchdog runs.  The watchdog judges the registry's status
            # and probes the registry's pid; a registry that still says
            # "running" for a plan that has since parked would make it
            # judge the parked plan's dead pid and read a pause as a
            # crash.  The registry is a cache of the row, so the row
            # overwrites it.
            _adopt_row_verdict(plan_id, exec_row)

            # The watchdog may reach a verdict of its own (a row that
            # says "running" whose process is gone).  It writes that
            # verdict to the row and reaps the orphaned in_progress
            # rows, so the row and the task rows are read again on the
            # SAME connection: the answer must describe the state as
            # it is after the verdict, not as it was before it.
            try:
                before = _memory_verdict(plan_id)
                if _watchdog_may_judge(plan_id):
                    _server._lazy_check_execution(plan_id)
                judged = _memory_verdict(plan_id) != before
            except Exception:  # noqa: BLE001 - a watchdog failure must not 500
                _server.logger.exception(
                    "[execution_progress] watchdog failed plan=%s", plan_id,
                )
                judged = False
            if judged:
                exec_row = exec_repo.summary(plan_id) or exec_row
                runtime = PlanTaskRepository(sm_conn).load_all(plan_id)
                _adopt_row_verdict(plan_id, exec_row)
            # The envelope: the same snapshot every other outlet renders,
            # read HERE — on the connection this request already opened,
            # while it is still open, and after the watchdog has had its
            # say, so the answer describes the state as it is now.  One
            # open per request, one view of the file, one moment.
            snapshot = _execution_snapshot(plan_id, conn=sm_conn)
        finally:
            sm_conn.close()
    except (sqlite3.OperationalError, OSError):
        # State-machine not on disk yet — tasks.json carries the
        # runtime fields directly (legacy / pre-migration plan).
        runtime = {}
        db_progress = None
        exec_row = None

    if not project_dir and exec_row is None:
        raise HTTPException(404, "Execution not configured for this plan — call /api/execution/{plan_id}/start first")

    plan_dir = _server._plan_dir(plan_id)
    plan_tasks_file = plan_dir / "tasks.json"
    # The legacy fallback lives INSIDE the project dir, so it exists
    # only when there is one.  A plan whose row carries no project dir
    # still has its plan-dir task list and its ``plan_tasks`` rows —
    # that is where the counts come from.
    legacy_tasks_file = (project_dir / "tasks.json") if project_dir else None

    # Hot-path optimization B-05: short-circuit candidate files with a
    # single tuple of Path.exists() probes. The previous code did two
    # sequential .exists() calls even on the common single-source
    # layout (only plan_tasks_file present). Single tuple evaluation
    # avoids re-walking the path resolution for the legacy fallback.
    candidates = tuple(
        c for c in (plan_tasks_file, legacy_tasks_file) if c is not None
    )
    tasks_file = next((c for c in candidates if c.exists()), None)

    # 2026-09-06 — also consult the latest ``tasks_with_repair_round_*.json``
    # if one exists, since the executor's repair pipeline (cli.py --recover)
    # writes merged task lists to that filename rather than mutating the
    # original ``tasks.json``. Without this, the per-task progress overlay
    # and the Feishu/Telegram cards show 62/62 "completed" while the plan
    # is actually mid-repair with R1-* tasks queued/in-flight. Pick the
    # highest-numbered round so a round-2 repair supersedes a round-1.
    #
    # 2026-09-08 (single-writer refactor): the new repair pipeline
    # does NOT write ``tasks_with_repair_round_*.json`` files anymore
    # — repair tasks live in state.db (via PlanTaskRepository.add_task)
    # and the executor's :meth:`AutonomousAgent._load_tasks` Phase 2
    # reconciles them on read. For backwards compatibility we still
    # consult any legacy merged file that may exist on disk from a
    # pre-2026-09-08 run; new runs simply don't write such a file.
    # Additionally, after the canonical ``tasks.json`` is loaded we
    # merge in any repair tasks recorded in state.db whose id is NOT
    # in ``tasks.json`` so the API response shape stays consistent
    # (no missing R1-* entries in the progress card).
    repair_tasks_file: Optional[Path] = None
    if plan_dir.exists():
        candidates = sorted(
            plan_dir.glob("tasks_with_repair_round_*.json"),
            key=lambda p: int(
                # filename is ``tasks_with_repair_round_<N>.json``
                p.stem.rsplit("_", 1)[-1]
            ) if p.stem.rsplit("_", 1)[-1].isdigit() else -1,
            reverse=True,
        )
        if candidates:
            repair_tasks_file = candidates[0]

    # The legacy merged file used to WIN unconditionally whenever it
    # existed. That is a split-brain for any plan still running today:
    # the executor reads ``plans/<id>/tasks.json`` (``cli.py
    # --tasks-file``) while this endpoint read the legacy file, so the
    # card and the executor disagreed about the task list.
    #
    # A legacy ``tasks_with_repair_round_3.json`` (the pre-2026-09-08
    # layout) can still carry a repair task that is absent from
    # state.db and from ``tasks.json``, therefore unrunnable — so the
    # progress card shows it as ``pending``
    # forever, while ``R1-5`` (re-queued in ``tasks.json`` on 09-14)
    # was invisible because the legacy file predates it.
    #
    # The legacy path exists for plans whose repair pipeline ran
    # *before* 2026-09-08 (see above) — those plans have no newer
    # ``tasks.json`` to prefer. So decide by mtime: the newer file is
    # the one that reflects the plan's current task list, whichever
    # filename it happens to have. Ties keep ``tasks.json``.
    if repair_tasks_file is not None and tasks_file is not None:
        try:
            use_repair_file = (
                repair_tasks_file.stat().st_mtime > tasks_file.stat().st_mtime
            )
        except OSError:
            use_repair_file = False
        if not use_repair_file:
            _server.logger.debug(
                "progress: preferring %s over legacy %s for plan=%s",
                tasks_file.name, repair_tasks_file.name, plan_id,
            )
            repair_tasks_file = None
    if repair_tasks_file is not None:
        tasks_file = repair_tasks_file

    tasks: list = []
    data: Any = {}
    if tasks_file is not None:
        try:
            data = json.loads(tasks_file.read_text())
            tasks = data if isinstance(data, list) else data.get("tasks", [])
        except Exception as e:
            raise HTTPException(500, f"Failed to read tasks.json: {e}")

    # --- Runtime overlay from plan_execution.task_progress.tasks (task #3.8) -
    # ``tasks.json`` is now static-only; the per-task runtime state
    # (``status`` / ``end_ts`` / ``commit_sha`` / ``attempt`` /
    # ``schedule_ts`` / ``failure_reason``) lives in the
    # ``plan_execution.task_progress`` SQLite column.  We overlay it
    # onto each task dict in place so the API response shape stays
    # identical to the pre-#3.8 contract (frontend gets the same
    # per-task fields it always has).
    _RUNTIME_OVERLAY_FIELDS = (
        "status",
        "end_ts",
        "commit_sha",
        "attempt",
        "schedule_ts",
        "failure_reason",
    )
    # The runtime overlay was read on the single connection opened
    # above (the row, the overlay and the aggregated hint all share it).
    for t in tasks:
        rt = runtime.get(t.get("id")) if isinstance(t, dict) else None
        if not rt:
            continue
        for k in _RUNTIME_OVERLAY_FIELDS:
            if k in rt:
                t[k] = rt[k]

    # 2026-09-10 v4 follow-up: hydrate DB-only orphan rows into
    # ``tasks`` so the executor-progress endpoint / Feishu / Telegram
    # cards can surface in-progress orphans.  Without this, ``tasks``
    # only carries disk rows and an orphan whose status flips to
    # ``in_progress`` would silently disappear from the response
    # (and therefore from "当前任务" / "🔄 正在执行" sections).
    # Same shape as ``get_plan_summary``'s hydrate; non-terminal
    # orphans get a placeholder, terminal orphans are dropped
    # because the dispatcher never re-runs them anyway.
    try:
        _TERMINAL = EXECUTOR_TERMINAL_TASK_STATUSES
        disk_ids = {t.get("id") for t in tasks if isinstance(t, dict)}
        for tid, rt in runtime.items():
            if tid in disk_ids:
                continue
            status = (rt.get("status") or "").lower() or "pending"
            if status in _TERMINAL:
                # 2026-09-11 plan v9 (Bug 1): terminal orphans
                # (failed / completed / skipped) MUST be appended as
                # ``db_orphan_terminal`` placeholders so the per-task
                # counts loop at line 6181+ reflects them. The previous
                # implementation dropped terminal orphans here, which
                # meant a plan with 2 failed orphans showed
                # ``counts.failed=0`` even though the summary endpoint
                # (which has the correct logic at line 4457-4471) showed
                # ``failed=2``. Mirror ``/api/plan/.../summary`` so both
                # endpoints agree on terminal orphan accounting.
                # ``failure_reason`` and ``end_ts`` are copied through so
                # the card builder can render the failure detail.
                # 2026-09-12 plan v14 follow-up: also pull the real
                # title from the runtime overlay so the failure card
                # shows the operator which task failed (not the bare
                # "Task RP-1 (DB-only)" placeholder).
                _orphan_rt_term = runtime.get(tid) or {}
                _real_title_term = (
                    _orphan_rt_term.get("title")
                    or _orphan_rt_term.get("description")
                    or ""
                ).strip()
                tasks.append({
                    "id": tid,
                    "title": _real_title_term or f"Task {tid} (DB-only)",
                    "status": status,
                    "failure_reason": rt.get("failure_reason"),
                    "end_ts": rt.get("end_ts"),
                    "_origin": "db_orphan_terminal",
                })
                continue
            # Non-terminal orphan — surface a placeholder so
            # `current` (in_progress lookup) can find it.
            # 2026-09-12: the previous code hardcoded
            # "Task {tid} (DB-only)" which gave operators no clue
            # which task they were looking at. ``runtime`` is
            # already loaded from PlanTaskRepository above, so
            # prefer the real ``title`` (and ``description``) when
            # available; only fall back to the placeholder when
            # the row has no title (true db_orphan with empty
            # static fields, which shouldn't happen for RP-*
            # bootstrap-injected tasks but might for legacy
            # orphans).
            _orphan_rt = runtime.get(tid) or {}
            _real_title = (
                _orphan_rt.get("title")
                or _orphan_rt.get("description")
                or ""
            ).strip()
            tasks.append({
                "id": tid,
                "title": _real_title or f"Task {tid} (DB-only)",
                "description": (
                    _orphan_rt.get("description")
                    or f"recovered from plan_tasks DB (no static fields "
                       f"on disk; status={status!r}; see plan_tasks row "
                       f"for the real task identity)"
                ),
                "status": status,
                "end_ts": rt.get("end_ts"),
                "_origin": "db_orphan",
            })
    except Exception:
        # Defensive — never let hydrate break the progress endpoint.
        pass

    # --- Counts: prefer SQLite plan_execution.task_progress ----------
    # 2026-09-10 v4 follow-up: re-sync ``total`` after the orphan
    # hydrate step so progress counts reflect disk+DB, not disk only
    # (otherwise an orphan flipping to in_progress would show
    # ``total=63, in_progress=1`` → "118% 超出" again).
    counts = {"total": len(tasks), "completed": 0, "failed": 0, "in_progress": 0, "pending": 0}

    # The SQLite ``task_progress`` column has two on-disk shapes that
    # have shown up over time:
    #
    #   * **Aggregated** (``{"total": N, "completed": N, ...}``) —
    #     legacy schema written by the very first state-machine
    #     migration; lifts counts directly.
    #   * **Per-task** (``{"tasks": {"1-1": {"status": "failed", ...}, ...}}``) —
    #     current schema written by ``task_manager`` runtime overlay
    #     (see lines around 3875 above); the authoritative per-task
    #     ``status`` has already been merged into ``tasks`` via
    #     ``PlanTaskRepository.load_all``, so we can simply count
    #     from ``tasks`` afterwards.
    #
    # The old ``not (isinstance(db_progress, dict) and db_progress)``
    # gate skipped the per-task counting whenever ``db_progress`` was
    # truthy, which meant a current-schema row left ``counts`` at its
    # initialised zeros and the Telegram progress card showed
    # ``进行中 0  待执行 0`` even while a task was actively running.
    # Use ``AGGREGATE_KEYS`` membership to decide instead: if the row
    # is the legacy aggregated shape, trust it; otherwise count from
    # ``tasks`` (which is the per-task source of truth either way).
    AGGREGATE_KEYS = ("total", "completed", "failed", "in_progress", "pending")
    # 2026-08-20 audit: the previous "trust aggregated row OR count from
    # tasks" heuristic was wrong because a stale aggregated row (e.g.
    # {"total": 50, "completed": 0} written before task #3.8) silently
    # won the gate and reported 0 completed for plans that actually had
    # 43 completed tasks in the per-task overlay. The per-task map has
    # ALREADY been merged onto ``tasks`` via PlanTaskRepository.load_all
    # above, so it is always the authoritative source.
    for t in tasks:
        st = t.get("status", "pending")
        if st in counts:
            counts[st] += 1
    # Sanity-check: log a warning if the SQLite aggregated row disagrees
    # with the per-task overlay by more than 5 tasks, so operators can
    # spot stale aggregations early.
    if isinstance(db_progress, dict):
        for key in AGGREGATE_KEYS:
            if key in db_progress and key in counts:
                diff = abs((db_progress.get(key, 0) or 0) - counts[key])
                if diff > 5:
                    print(
                        f"[execution-progress] plan_id={plan_id} "
                        f"counts.{key} drift={diff} "
                        f"(db_progress={db_progress.get(key)} vs "
                        f"per_task={counts[key]})"
                    )

    current = None
    for t in tasks:
        st = t.get("status", "pending")
        if st == "in_progress" and current is None:
            current = {"id": t.get("id"), "title": t.get("title"), "description": t.get("description")}

    # Fallback: if no in_progress task, surface first pending as "next"
    next_task = None
    if current is None:
        for t in tasks:
            if t.get("status", "pending") == "pending":
                next_task = {"id": t.get("id"), "title": t.get("title")}
                break

    s = _server._execution_state.get(plan_id, {})

    # Detect API errors in failed tasks for frontend alerting
    api_error = None
    for t in tasks:
        if t.get("status") == "failed":
            reason = t.get("failure_reason") or ""
            if reason.startswith("[API_ERROR:"):
                import re
                m = re.match(r"\[API_ERROR:([^\]]+)\]\s*(.*)", reason)
                if m:
                    api_error = {"status": m.group(1), "message": m.group(2), "task_id": t.get("id")}
                break

    # Derive execution_status from the state-machine row, the in-memory
    # state, or tasks.json (for resilience after server restart).
    #
    # The row is the FIRST source because it is the only one that can
    # say ``waiting_for_quota``: the counts cannot tell a parked plan
    # from a plan that never started — both look like "pending tasks,
    # nothing running" — and the difference is the whole point of the
    # quota wait.  The row is also the only source that survives a
    # restart, which is exactly when the in-memory state is empty.
    #
    # And it stays the first source when the registry disagrees: the
    # registry is one process's cache of the row, and the row is
    # written by whoever owns the run.  A registry that still says
    # "running" for a plan that has since parked would otherwise make
    # the answer depend on WHICH process served the request — the
    # answer would be "running" on the process that owns the run and
    # "parked" on every other one.
    #
    row_status = (exec_row or {}).get("exec_status") or None
    memory_status = s.get("status") or None
    if row_status and row_status != "not_started":
        execution_status = row_status
    else:
        execution_status = memory_status or row_status
    has_task_progress = counts["completed"] > 0 or counts["failed"] > 0 or counts["in_progress"] > 0
    # If in-memory state is missing or shows "not_started" despite having task progress, derive from tasks.json
    if not execution_status or (execution_status == "not_started" and has_task_progress):
        if counts["in_progress"] > 0:
            execution_status = "running"
        elif counts["pending"] > 0:
            if counts["completed"] > 0 or counts["failed"] > 0:
                execution_status = "running"
            else:
                execution_status = "not_started"
        elif counts["failed"] > 0:
            execution_status = "failed"
        elif counts["completed"] > 0 and counts["total"] > 0:
            execution_status = "completed"
        else:
            execution_status = "not_started"

    # The status shown is reconciled against the WORKFLOW's answer before
    # it leaves this handler: the execution row records the LAST run, and
    # a plan that finished keeps the verdict of a run that was interrupted
    # long before it finished.  Showing that verdict is how a completed
    # plan reads as "failed" on the page.  See
    # ``plan_status.normalize_exec_status``.
    execution_status = normalize_exec_status(routing_phase, execution_status)

    # The plan's outstanding human decisions.  The same block the plan
    # summary carries, so a consumer that polls the progress endpoints
    # reads the same shape it reads from the summary.  Imported here
    # rather than at module scope: ``routes.plans`` reaches back into
    # this module, and a module-level import between the two would be a
    # cycle.
    from routes.plans import _pending_decisions_block

    # The envelope: the same snapshot every other outlet renders.  The
    # frontend polls this endpoint, so a poller that cannot compare its
    # answer with the card's cannot notice that they differ.
    rendered = plan_status.render_status(
        snapshot if snapshot is not None else _execution_snapshot(plan_id),
        "execution",
    )

    return {
        **rendered,
        "plan_id": plan_id,
        "pid": s.get("pid"),
        # A plan whose row carries no project dir reports an empty
        # string, not "None" — the field is a path, and an empty one
        # reads as "there is none" the same way the rest of the API
        # reports a missing project dir.
        "project_dir": str(project_dir) if project_dir else "",
        "execution_status": execution_status,
        "tasks": tasks,
        "current": current,
        "next": next_task,
        "counts": counts,
        # Always present — an empty block means "nothing is
        # outstanding", which is an answer, not a missing key.
        "pending_decisions": _pending_decisions_block(plan_id),
        # What the executor is doing when no task row says. ``current``
        # is derived from ``plan_tasks`` and is None across every window
        # the executor spends on work that is not a task — the refiner
        # rewriting the task list, a layer boundary, the tail after the
        # last task. The card rendered "正在跑 tasks" and then named
        # nothing in those windows; this field is what it names instead.
        # Never raises — a plan with no readable log reports
        # ``{"kind": "unknown"}`` and the card falls back to the bare
        # phase label rather than inventing an activity.
        "current_activity": _current_activity(plan_id, plan_dir),
        "stop_reason": data.get("stop_reason") if isinstance(data, dict) else None,
        "stop_detail": data.get("stop_detail") if isinstance(data, dict) else None,
        "api_error": api_error,
        "started_at": s.get("started_at"),
        "ended_at": s.get("ended_at"),
        "execution_stop_reason": s.get("stop_reason"),
        # Is the run still going?  A parked plan (``waiting_for_quota``)
        # keeps the pid the executor will be resumed under, and that pid
        # is gone for as long as the park lasts — so the answer is
        # "no", and it says so instead of leaving the reader to read a
        # pid as "alive".
        "execution_in_flight": _execution_in_flight(exec_row, s),
        # Who answered.  A reader that cannot say WHICH instance
        # produced this answer cannot compare it with another
        # instance's answer about the same plan — and the database the
        # counts came from is named here, by path AND by inode, so the
        # two can be checked against each other.
        "serving_instance": _serving_instance(state_db_path),
    }


def _current_activity(plan_id: str, plan_dir: Path) -> Dict[str, Any]:
    """``ExecutionLogger.current_activity`` scoped to this plan's dir.

    ``plan_dir`` is already resolved by the caller, so it is passed as
    ``plans_dir/plan_id`` rather than letting the logger re-derive it —
    the endpoint resolves the plan directory through the server's
    configured root, which is the same value the logger would compute
    but without a second lookup that could disagree under a test
    redirect.

    A failure here degrades to ``unknown`` rather than 500-ing the whole
    progress payload: this field is a presentation nicety, and an
    operator asking "how is this plan doing" must still get an answer
    when the log is unreadable.
    """
    try:
        from execution_logger import ExecutionLogger

        return ExecutionLogger.current_activity(plan_id, plan_dir.parent)
    except Exception:
        _server.logger.exception(
            "[execution_progress] current_activity failed plan=%s", plan_id,
        )
        return {"kind": "unknown", "started_at": None, "task_id": None,
                "event": None, "detail": None}


@router.get("/api/execution/{plan_id}/files")
def get_execution_files(plan_id: str):
    """List files currently in the project directory (excludes vcs/build dirs).

    Useful for AI agents to understand the realized system architecture.

    The recursive scan is cached per ``project_dir`` for
    ``_FILES_CACHE_TTL_SECONDS`` (see :data:`_FILES_CACHE`) so repeated
    polls within the TTL do not re-walk the tree. The 404 path is
    checked before the cache read, so a missing project directory is
    never served from a stale entry.
    """
    project_dir = _server._get_project_dir(plan_id)
    if not project_dir or not project_dir.exists():
        raise HTTPException(404, "Project directory not found")

    cached = _server._read_files_cache(project_dir)
    if cached is not None:
        return cached

    entries = []
    for p in project_dir.rglob("*"):
        if any(part in _server._FILES_EXCLUDE_DIRS for part in p.parts):
            continue
        if p.is_file():
            try:
                size = p.stat().st_size
            except Exception:
                size = 0
            entries.append({
                "path": str(p.relative_to(project_dir)),
                "size": size,
            })
    entries.sort(key=lambda e: e["path"])
    result = {"project_dir": str(project_dir), "files": entries, "count": len(entries)}
    _server._write_files_cache(project_dir, result)
    return result


def _plan_dir_resolves_inside(plans_dir: Path, plan_dir: Path) -> bool:
    """True when ``plan_dir`` resolves to a path inside ``plans_dir``.

    Both sides are resolved before they are compared, and the
    *resolution* is what is compared: a plans root that is itself a
    symlink resolves to the same real directory on both sides, and a
    plan directory that is a symlink out of the tree resolves to where
    it really points — which is the directory that would actually be
    read.

    The check is not about the NAME the caller sent (the plan id is
    validated before this) but about the PLACE the name leads to.  A
    plan id is a leaf under the configured root; a leaf that points out
    of the tree belongs to somebody else's tree, and reading it would
    answer about a plans root this process was never asked about.

    A path that cannot even be resolved (a symlink loop, a permission
    error) is not a path this process may read, so it is refused too.
    """
    try:
        root = plans_dir.resolve()
        candidate = plan_dir.resolve()
    except (OSError, RuntimeError):
        return False
    return candidate.is_relative_to(root)


@router.get("/api/execution/{plan_id}/logs")
def get_execution_logs(
    plan_id: str,
    level: Optional[str] = None,
    task_id: Optional[str] = None,
    event: Optional[str] = None,
    limit: int = 100,
    since: Optional[str] = None,
):
    """Query structured execution logs with filters.

    The answer says WHICH tree it read.  A 404 that names only "Plan
    not found" is the same answer for a plan this process does not
    have and for a plan that is in another instance's plans root, and
    the two must not look alike: the first is a fact about the plan,
    the second is a fact about the probe.  So the 404 carries the root
    it searched and the directory it resolved, and the 200 carries the
    file it actually read — which is what lets a reader confirm after
    a round that the evidence came from that round's instance.

    Args:
        level: Minimum log level (DEBUG, INFO, WARNING, ERROR, CRITICAL)
        task_id: Filter by task ID
        event: Filter by event type (e.g., task_failed, refine_completed)
        limit: Maximum entries to return (default 100, max 1000)
        since: ISO timestamp — return entries after this time
    """
    plans_dir = Path(_server.PLANS_DIR)
    plan_dir = _server._plan_dir(plan_id)
    log_path = plan_dir / "execution.log"

    # The plan id is a leaf under the configured root.  A leaf that
    # resolves OUTSIDE that root is another tree's plan, and this
    # process must not answer for it.  Refusing it loudly is the point:
    # a silent read would be evidence about the wrong instance.
    if not _plan_dir_resolves_inside(plans_dir, plan_dir):
        _server.logger.warning(
            "execution logs: refusing a plan directory that resolves "
            "outside the configured plans root — plan=%s plan_dir=%s "
            "plans_dir=%s",
            plan_id,
            plan_dir,
            plans_dir,
        )
        return JSONResponse(
            status_code=400,
            content={
                "error": "plan_path_outside_plans_root",
                "detail": (
                    "Plan directory resolves outside the configured plans "
                    "root; it belongs to another tree."
                ),
                "plans_dir": str(plans_dir),
                "plan_dir": str(plan_dir),
            },
        )

    if not plan_dir.exists():
        return JSONResponse(
            status_code=404,
            content={
                "detail": "Plan not found",
                "plans_dir": str(plans_dir),
                "plan_dir": str(plan_dir),
            },
        )

    limit = min(limit, 1000)
    entries = _server.ExecutionLogger.read_logs(
        plan_id,
        plans_dir=plans_dir,
        level=level,
        task_id=task_id,
        event=event,
        limit=limit,
        since=since,
    )
    return {
        "plan_id": plan_id,
        "entries": entries,
        "logs": entries,
        "total": len(entries),
        "filters": {"level": level, "task_id": task_id, "event": event, "since": since},
        # Which tree answered, and which file in it was read.  Without
        # these, a reader cannot tell this instance's answer from
        # another instance's — the confusion this route exists to end.
        "plans_dir": str(plans_dir),
        "plan_dir": str(plan_dir),
        "log_path": str(log_path),
    }


@router.get("/api/execution/{plan_id}/diagnose")
def diagnose_execution(plan_id: str):
    """AI-friendly diagnostic summary for stuck or failed executions.

    Analyzes execution logs to detect patterns: repeated failures, timeouts,
    refinement loops, stuck duration, etc. Returns actionable suggestions.
    """
    plan_dir = _server._plan_dir(plan_id)
    if not plan_dir.exists():
        raise HTTPException(404, "Plan not found")

    return _server.ExecutionLogger.diagnose(plan_id, plans_dir=_server.PLANS_DIR)

