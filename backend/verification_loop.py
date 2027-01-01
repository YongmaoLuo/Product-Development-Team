"""Background verification machinery — the half that owns no route.

Everything here is driven by a thread rather than a request:

  * ``_lazy_check_*`` — the 30s watchdog ticks the ``HeartbeatMonitor`` in
    ``server.py`` fires for execution, verification and sub-agents;
  * the orphan reconcilers that run at startup;
  * :func:`_run_auto_verification_loop` and its repair subprocess plumbing,
    which is what turns a failed round into a repaired one.

It was extracted from ``server.py`` on 2026-09-25. See ``routes/phases.py``
for the late-binding rule that governs every extracted module.
"""

from __future__ import annotations

from typing import (
    TYPE_CHECKING,
    Callable,
    Dict,
    Iterable,
    List,
    Optional,
    Set,
    Tuple,
    Any,
)
from collections import deque
from collections.abc import Mapping
from pathlib import Path
from datetime import datetime, timezone
from dataclasses import dataclass
import json
import os
import re
import signal
import sqlite3
import subprocess
import threading
import time
import uuid

if TYPE_CHECKING:  # pragma: no cover - a typing-only import
    # 2026-11-13: the return annotation of ``_repair_batch_stop_reason``
    # names ``RepairOutcome``.  The class lives in
    # ``verification.repair_outcome``, and importing it at module level
    # would close the ``server`` -> ``verification`` cycle that the
    # lazy import inside ``_repair_batch_stop_reason`` exists to avoid
    # (see the comment there).  The module has
    # ``from __future__ import annotations``, so the annotation is never
    # evaluated at runtime and the name only has to exist for the
    # checker.
    from verification.repair_outcome import RepairOutcome

# 2026-10-29: the base-drift check's own vocabulary.  The round the
# check blocked carries ``stop_reason`` = the check's event name for the
# ``conflicts`` status, so the loop recognises that round by the same
# word the event log uses.  The module is stdlib-only and has no
# import-time side effects, so a top-level import carries no cycle
# risk.
import base_drift
# 2026-11-01: the round-scoped process ledger.  A coding tool's
# subprocess is reachable only through the tool, so the ledger — which
# remembers which tools belong to which round — is what puts a judged
# dead round's own processes within reach of the cleanup.  Stdlib-only
# and without import-time side effects, so a top-level import carries no
# cycle risk.
import round_process_ledger
# 2026-11-01: the durable ledger of the processes a plan owns.  A kill
# that is not recorded is a kill nobody can audit, so the cleanup writes
# the signals it sent into this ledger — the pid, the signal and the
# round they belonged to.  Stdlib-only and without import-time side
# effects, so a top-level import carries no cycle risk.
import process_ledger
# 2026-11-01: the durable mark of a round that was declared dead.  A
# round that was written off must not act afterwards — not write the
# plan's terminal state, not move its phase, not push a card.  The mark
# is the round's own token, and this module is what answers "was this
# round declared dead?".  Stdlib-only and without import-time side
# effects, so a top-level import carries no cycle risk.
import zombie_rounds
# 2026-11-20: the plan-level stop record.  The repair executor is
# spawned by this module directly, so it never passes through the
# dispatch channel that the stop watches — the stop has to be
# consulted here, at the place that would otherwise spawn anyway.
# ``stop_state`` imports nothing from ``server`` / this module (stdlib
# only), so a top-level import carries no cycle risk.
import stop_state
# Late binding into the application module: ``server`` owns the shared
# helpers, request models and module globals, and the suite monkeypatches
# them as ``server.<name>``. Reaching them through the module object —
# rather than importing them by value — is what keeps those patches
# effective. ``server`` seeds ``sys.modules['server']`` before importing
# this module (see the wiring at the bottom of server.py).
import server as _server
# 2026-11-11: the phase vocabulary's compatibility shim.  A
# ``plan_routing`` row written before 2026-10-22 still carries the
# historical ``verification_rerunning`` value, and the READ path maps it
# onto the phase that replaced it (``verification_repairing``).  Every
# decision that reads a phase has to normalize it FIRST — a comparison
# against the literal string misses the historical value, and a plan
# parked at that phase is then closed while it is legally continuing.
# ``plan_state`` imports nothing from ``server`` / this module, so a
# top-level import carries no cycle risk.
import plan_state
# 2026-11-15: the reader that knows which plans are parked for quota.
# The DECISION ("does this row say the plan is parked?") lives in
# ``quota_resume`` so that the heartbeat's sweep, the scheduler's facts
# and this module's death latch cannot drift apart on what "parked"
# means.  The module is stdlib-only with no import-time side effects,
# so a top-level import carries no cycle risk.
import quota_resume
# 2026-12-17: the round's stage registry.  It is stdlib-only with no
# import-time side effects, so a top-level import carries no cycle risk —
# and the stage marks have to be visible to the heartbeat's stall check,
# which lives in another module of the same process.
import verification_round_stage
# 2027-01-01: the verification round budget's single control point.  The
# budget is DERIVED from how many verification points the plan has
# (``max(4, ceil(0.75 x n_vps))``) instead of being the fixed 4 — the
# fixed 4 covered only 44% of the plans in the historical sample.  The
# module is a leaf (json / pathlib / typing only, no ``server`` import),
# so a top-level import carries no cycle risk.
import verification_round_budget
# 2026-12-30: the cross-round infra retry ledger, and the failure class
# it is about.  The ledger is the book of "how many times has the
# environment eaten this point"; the ``retry_more`` answer a human gives
# (or the clock gives on their behalf) has to reach it, or the answer is
# an answer to nobody.  Both modules are stdlib-only with no import-time
# side effects, so a top-level import carries no cycle risk.
from verification.infra_retry import InfraRetryLedger
from verification.failure_triage import INFRA
# 2026-10-22: the type a cancelled round raises. Dependency-free (stdlib
# only), so a top-level import carries no cycle risk — and the auto-loop
# has to be able to name it in an ``except`` clause, which a lazy
# import inside a hot path could not do cheaply.
from verification_cancel import VerificationCancelled
# 2026-10-23: the single ``project_dir`` validator, shared with the
# start-execution route (see ``backend/project_dir_guard.py``). A
# ``project_dir`` that is not an existing directory is a configuration
# error, and this dispatch must say so *before* it stamps the plan
# ``executing`` and spawns a subprocess that can only fail.
from project_dir_guard import ProjectDirInvalidError, validate_project_dir
# 2026-11-02: the parked-for-capacity phase.  A repair round that ran
# out of provider quota is parked under this word — the SAME word the
# main execution path parks under (``routes.execution``), so the two
# paths cannot drift apart on what "parked" means.  ``plan_status`` is
# stdlib-only with no import-time side effects, so a top-level import
# carries no cycle risk.
from plan_status import QUOTA_WAIT_PHASE
# 2026-12-20: the reason a run the SERVER took down is written under.
# It is the one word ``routes.execution._is_a_shutdown_parked_run``
# recognises, and the startup reconcile needs that word on the row to
# put an interrupted plan back into the waiting set instead of
# stranding it in a phase nobody owns.  ``shutdown_checkpoint`` is a
# leaf module (stdlib + ``pause_state``) and imports nothing from
# here, so a top-level import carries no cycle risk.
from shutdown_checkpoint import SHUTDOWN_STOP_REASON
# 2026-12-12: the typed quota-exhaustion signal.  Imported from its own
# home (``capacity_wait``) rather than through ``coding_tool``'s
# re-exports, so the type this module catches is provably the type the
# wait raises.  ``capacity_wait`` is a leaf module (stdlib +
# ``dynamic_provider_concurrency`` + ``provider_order``) and imports
# nothing from here, so a top-level import carries no cycle risk.
from capacity_wait import QuotaWaitExhausted
# 2026-11-14: the optional finishing stage (收尾阶段).  The gate that
# decides whether a passed plan enters it is ONE predicate
# (``has_postprocess_spec``), and the phase it writes is owned by the
# package that owns the stage (``postprocess.state``).  Both modules
# import nothing from ``server`` / this module, so a top-level import
# carries no cycle risk.
from postprocess.spec import has_postprocess_spec
from postprocess.state import POSTPROCESS_FAILED, POST_PROCESSING

# The human-in-the-loop side of a verification round.  Imported by value
# — ``expire_due`` in particular — so that the deadline sweep this
# module runs can be replaced by a test without reaching into
# ``hitl.service`` behind its back.
from config_paths import resolve_state_db_path
from hitl.models import Decision, DecisionMode, DecisionStatus
from hitl.service import expire_due, list_decisions
from hitl.store import HitlStore
from hitl.waiter import wait_for_decision

# 2026-11-20 (VP-013): the round's **service preflight** lives in
# :mod:`verification_worker`, and this module imports it.
#
# The gate asks whether the round's services may be used at all, and the
# answer is only knowable inside the round that runs them — the services
# come up inside the round.  Since the round may now run in a **child
# process** (the delegated round), the gate has to live in a module both
# processes can import: the parent installs it on the agent it built, the
# child installs it on the agent it built, and there is only ONE gate.
#
# The names are imported under the old private spellings so that the
# callers in this module — and the tests that reach for them — keep
# working unchanged.
from verification_worker import (  # noqa: F401
    SERVICE_PREFLIGHT_ERROR_KIND,
    ensure_service_ready_for_preflight as _ensure_service_ready_for_preflight,
    epoch_unresolved_error_kind as _epoch_unresolved_error_kind,
    install_round_service_preflight as _install_round_service_preflight,
    probe_service_for_preflight as _probe_service_for_preflight,
    reensure_preflight_service as _reensure_preflight_service,
    round_instance_epoch as _round_instance_epoch,
    run_service_preflight as _run_service_preflight,
)


class VerificationInterruptedByShutdown(VerificationCancelled):
    """The round was interrupted by the server's own shutdown.

    2026-12-23 (the content-hub incident).  The server was SIGTERM'd
    while a verification round was in flight; the worker died with it,
    and the writer that judged the dead worker wrote a **crash** verdict
    (``failed`` / ``post_repair_verification_crashed``) on a round the
    server had simply taken down with it.

    An interruption is not a crash, and the two resume differently: a
    crash is a verdict about the product, while an interruption is work
    that is still owed.  So the round that the shutdown ended raises
    THIS type — a :class:`VerificationCancelled`, because every layer
    above a cancellation already knows what an interruption means (no
    terminal record, no repair tasks, no retry), and its own type,
    because the layers that have to choose between "the operator
    stopped this" and "the server went down" cannot tell them apart
    from the parent class alone.
    """

    def __init__(self, plan_id: str, message: Optional[str] = None):
        super().__init__(plan_id, message)
        self.reason = "server_shutdown"


#: The wall-clock cap for ONE verification LLM query (2026-11-01).
#:
#: The heartbeat (task 8) makes a waiting dispatch VISIBLE — one
#: ``coding_query_progress`` line per interval — but visible is not
#: bounded: a dispatch could keep a healthy heartbeat for hours and the
#: operator watching the log would see nothing wrong.  This is the
#: ceiling that ends it: a query that outstays the cap has its process
#: group killed and fails with ``HardTimeoutError``, the class the
#: verification layer routes into auto-split / auto-refine.
#:
#: The number is not arbitrary.  It sits ABOVE the 900 s silence
#: threshold (a dispatch that keeps printing is not silent, and killing
#: it would kill a healthy call) and BELOW the 3600 s watchdog hard
#: cap (otherwise the outer watchdog would fire first and this cap
#: would be decoration).
#:
#: 2026-11-10: the cap and its resolver LIVE in ``coding_tool`` now,
#: and they are re-exported here so that
#: ``import verification_loop.VERIFICATION_LLM_QUERY_CAP_SECONDS``
#: keeps working.  The cap is applied by the tool itself, at
#: construction time, when the scene is ``verification`` — so every
#: way of building a verification tool inherits it, and no call site
#: has to remember to set it.
from coding_tool import (  # noqa: F401
    VERIFICATION_LLM_QUERY_CAP_SECONDS,
    VERIFICATION_LLM_QUERY_CAP_ENV,
)


def _verification_event_logger(plan_dir: Path):
    """The plan's existing structured logger, for the verification coding tool.

    ``create_coding_tool`` takes its logger as an argument and the
    verification call sites never passed one, so ``ClaudeCodingTool.logger``
    was ``None`` for every dispatch the verification path made. Every
    provider-routing event is emitted under ``if self.logger:``, so the whole
    set — the slot queue, the park wait, the closed-window probe, the
    all-pools-exhausted warning, and ``provider_selected`` (the only one
    carrying ``in_flight`` / ``fleet_in_flight``) — was silently dropped on
    exactly the path that needed it. The queue itself still worked; it was
    the record of it that was missing.

    This is not a new logger. It is :func:`execution_logger.get_logger`, the
    same factory the generation phases call, returning the same
    ``ExecutionLogger`` writing the same ``<plans_dir>/<plan_id>/execution.log``
    that ``agent.py`` and ``VerificationAgent`` already write to — so a
    verification dispatch event lands in the log the operator already reads
    for that plan, with no second sink to reconcile.

    ``None`` is a supported answer and means "exactly what happens today":
    the dispatch runs and emits nothing. The ``ExecutionLogger`` constructor
    creates the plan directory, so an unwritable plans directory would
    otherwise turn a logging aid into a dispatch failure. That is why the
    construction is guarded, and why a failure degrades to ``None`` rather
    than propagating.
    """
    try:
        from execution_logger import get_logger

        return get_logger(plan_id=plan_dir.name)
    except Exception:  # noqa: BLE001 — logging must never break a dispatch
        return None


def _count_unfinished_tasks(
    plan_id: str,
    tasks_file: Path,
    *,
    strict: bool = False,
) -> Dict[str, int]:
    """Cross-check tasks.json against the runtime task_progress overlay.

    Returns counts of tasks whose status cannot be treated as terminal
    success — these are the tasks the executor must still run before
    the plan can advance to the verification round.

    Categories (mutually exclusive):

      * ``pending_or_unstarted`` — task id is in ``tasks.json`` but the
        runtime overlay has no entry for it (never started), or its
        entry's status is ``pending`` / ``in_progress`` /
        ``breakdown_in_progress``. The executor must still resolve
        these tasks.
      * ``failed`` — runtime overlay has ``status="failed"``. These
        are blocker candidates: their downstream tasks are
        perpetually not-ready under the current ``is_dependency_ready``
        contract, so they explain why the executor would otherwise
        exit 0 with leftover pending work.
      * ``total`` — total task ids present in ``tasks.json``.

    The function is defensive: any I/O failure (missing file,
    corrupted JSON, missing SQLite column) returns zeros so the
    caller can still make progress. A ``total == 0`` result means
    "could not read tasks.json" and the caller should treat that as
    "no unfinished tasks detected" — a plan with no readable tasks
    has nothing to fail to run.

    ``strict=True`` turns "could not look" into an exception instead of
    a zero count.  The default (degrade to zeros) is right for a caller
    that only asks "is there unfinished work?" — but it is wrong for a
    caller that has to *classify* what the batch did: "looked and found
    nothing" and "could not look" are different verdicts, and only the
    first one supports a claim.
    """
    out = {"total": 0, "pending_or_unstarted": 0, "failed": 0}

    # Static task ids from tasks.json, plus each row's on-disk status.
    # ``save_tasks`` strips runtime fields, so the status of a row that was
    # never mirrored into the overlay is only readable here.
    static_ids: set[str] = set()
    static_status: Dict[str, str] = {}
    try:
        data = json.loads(tasks_file.read_text())
        tasks = data if isinstance(data, list) else data.get("tasks", [])
        for t in tasks:
            if isinstance(t, dict) and t.get("id"):
                tid = str(t["id"])
                static_ids.add(tid)
                static_status[tid] = str(t.get("status") or "").lower()
    except Exception:
        if strict:
            raise
        return out
    out["total"] = len(static_ids)
    if not static_ids:
        return out

    # Runtime overlay from SQLite plan_execution.task_progress.tasks.
    runtime: Dict[str, Dict[str, Any]] = {}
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
    except Exception:
        if strict:
            raise
        # State machine not on disk yet — treat every static task as
        # pending (matches the pre-#3.8 behaviour).
        runtime = {}

    TERMINAL_SUCCESS = {"completed", "skipped"}
    # 2026-10-16: statuses that are RESOLVED but not successful. A
    # split parent now stays in ``tasks.json`` with ``status="superseded"``
    # (its work moved to its children) and a revoked task carries
    # ``"voided"``. Neither is unfinished work, and counting either as
    # ``pending_or_unstarted`` would report a plan that can never finish:
    # the executor would not re-run them (both are terminal for the
    # dispatcher) yet this counter would keep reporting leftover work, so
    # the plan would never advance to its verification round. They join
    # ``failed`` as "not going to run again, and the executor must not sit
    # on them" — but unlike ``failed`` they are not blocker candidates,
    # because ``is_dependency_ready`` follows the superseded pointer and
    # the void cascade has already taken the voided subtree.
    TERMINAL_RESOLVED = {"superseded", "voided"}
    for tid in static_ids:
        entry = runtime.get(tid) if isinstance(runtime.get(tid), dict) else None
        if entry is None:
            # Never written to runtime overlay — the executor never
            # picked this task up.
            #
            # 2026-10-16: a row whose on-disk STATUS says it is resolved
            # is not "never picked up" even when the overlay has no entry.
            # A split parent recorded ``superseded`` can be absent from
            # the overlay, and counting it as unstarted is the same
            # permanent stall (the dispatcher will not re-run it, so no
            # dispatch can ever clear the count).
            if static_status.get(tid, "") in TERMINAL_RESOLVED:
                continue
            out["pending_or_unstarted"] += 1
            continue
        status = entry.get("status")
        if status in TERMINAL_SUCCESS:
            continue
        if status in TERMINAL_RESOLVED:
            continue
        if status == "failed":
            out["failed"] += 1
        else:
            # pending / in_progress / breakdown_in_progress / unknown
            out["pending_or_unstarted"] += 1

    # Overlay-only FAILURES (2026-09-14).
    #
    # A task the runtime recorded as ``failed`` but which is no longer
    # present in ``tasks.json`` used to be invisible here — the loop
    # above only ever looks *outward* from ``static_ids``. That is how a
    # plan gets closed as finished with live failures on the books: its
    # ``tasks.json`` is rewritten
    # by a later refiner pass (every entry ``completed``)
    # while the overlay still carries rows the pass no longer knows
    # about, as
    # ``failed``. ``failed`` comes back 0, the dead-end disambiguation
    # reads that as "no unfinished work", and the chain is terminated
    # over real failures.
    #
    # A bare "count every overlay-only row" would be wrong in the other
    # direction: the refiner legitimately supersedes tasks, and
    # ``test_stale_runtime_row_for_removed_task_ignored`` pins that a
    # removed task must not retroactively block the plan. The
    # distinction that matters is *why* the id left ``tasks.json``:
    #
    #   * it was BROKEN DOWN — ``tasks.json`` carries children named
    #     ``<id>-*``, so the work was redistributed and the parent's
    #     stale failure is not unfinished work (``40-1`` →
    #     ``40-1-1`` / ``40-1-2`` / ``40-1-3``).
    #   * it just vanished — nothing in ``tasks.json`` accounts for it,
    #     so a recorded failure is work the plan still owes (``R1-5``,
    #     whose only definition lives on in
    #     ``verification_tasks_round_1.json``).
    #
    # Only the second shape counts. Non-failed overlay-only rows stay
    # ignored, exactly as before.
    for tid, entry in runtime.items():
        if tid in static_ids or not isinstance(entry, dict):
            continue
        if entry.get("status") != "failed":
            continue
        if any(sid.startswith(f"{tid}-") for sid in static_ids):
            continue  # superseded by its breakdown children
        out["failed"] += 1
    return out


def _repair_batch_counts(plan_id: str, tasks_file: Path) -> Optional[Dict[str, int]]:
    """The pending / failed counts of a finished repair batch.

    ``None`` means "could not look": the runtime overlay is missing,
    corrupt, or its rows cannot be decoded.  "Looked and found
    nothing" and "could not look" are different verdicts, and only the
    first one supports a claim about what the batch did — so the count
    is read *strictly* here (the shared helper degrades to zeros by
    default, which is right for a caller that only asks "is there
    unfinished work?").

    Never raises: an unreadable overlay must not take the repair round
    down with it.
    """
    try:
        return _count_unfinished_tasks(plan_id, tasks_file, strict=True)
    except Exception:  # noqa: BLE001 — the round must survive this
        _server.logger.exception(
            "[repair_async] could not read the task rows plan=%s", plan_id,
        )
        return None


def _repair_batch_stop_reason(
    plan_id: str,
    tasks_file: Path,
    returncode: Optional[int],
    round_n: Optional[int] = None,
) -> Tuple[Optional[str], int, Optional["RepairOutcome"], Optional[str]]:
    """What a finished repair batch ended as.

    Returns ``(stop_reason, pending, outcome, death)``: the reason
    string the caller records, the number of repair tasks still
    queued, the :class:`verification.repair_outcome.RepairOutcome`
    itself — so the caller can record the outcome's own flags
    (``repair_failed`` / ``should_continue``) next to the reason
    instead of re-deriving them from the string — and the death, when
    the executor was killed by a signal.

    ``outcome`` is ``None`` when no classified verdict could be
    produced at all (the rows could not be read).  ``death`` is
    ``None`` when the executor did not die by a signal.  The two are
    reported side by side because they are facts about two different
    things: the DEATH is about the PROCESS, the ending is about the
    BATCH.  Neither may overwrite the other.

    2026-11-01: ONE classifier for the whole batch.  The repair path
    used to make TWO independent judgements — "the executor exited
    non-zero" and "the executor exited 0 but repair tasks are still
    queued" — and each wrote its own reason string.  The two facts are
    independent, so neither string could be read as the other: a caller
    could not tell "there is still work to run" (retry) from "the gate
    is red and re-running buys nothing" (stop).  The two need opposite
    responses.

    2026-11-26: the DEATH is not a third judgement either.  It used to
    be spelled over the outcome's reason, which collapsed the four
    outcomes into one — and the reader that asks "is there work left?"
    (the bounded redispatch) keys off the ``repair_batch_not_drained:``
    spelling, so a death written over it meant a pending repair task
    ended the verification chain instead of being the reason to run the
    next round.  The death is now a value of its own, recorded by the
    caller in its own field; the reason stays the table's.

    :func:`verification.repair_outcome.classify_repair_outcome` splits
    the batch into four outcomes, and this helper is the one place that
    maps them onto the state the rest of the backend reads:

    * ``(None, 0, <drained>, None)`` — the batch DRAINED: exit code 0,
      nothing queued, nothing failed.  The round completed.
    * ``("repair_batch_not_drained:<n>_pending", n, <pending>, <death>)``
      — work was LEFT.
    * ``("repair_task_failed", 0, <repair_failed>, <death>)`` — a
      repair task itself broke.
    * ``("repair_gate_red", 0, <gate_red>, None)`` — the executor
      exited non-zero and no repair task failed: the code is still
      wrong.  A **signal** death (a negative return code) is the one
      case where the reason names the death instead —
      ``("repair_signal:15", 0, <gate_red>, "repair_signal:15")`` —
      because ``gate_red`` claims the batch ran, and a killing cannot
      support that claim.  See :func:`_repair_stop_reason`.
    * ``("repair_non_zero_exit", 0, None, <death>)`` — the rows could
      not be read, so no classified verdict is supportable.  The
      unclassified reason is the honest answer; it never raises.  The
      count here is **unknown, not zero**: ``0`` means "no pending
      count could be produced", and the log line above says why.
    """
    # A return code that is not an int means the executor was killed
    # before it could report one — that is NOT a clean exit, and the
    # classifier has to be told so.
    rc = returncode if isinstance(returncode, int) else -1
    # The DEATH is a fact about the PROCESS, not about the batch: only
    # a signal death has one to report, and it is reported BESIDE the
    # outcome, never on top of it.
    death = _repair_stop_reason(rc) if rc < 0 else None

    counts = _repair_batch_counts(plan_id, tasks_file)
    if counts is None:
        _server.logger.error(
            "[repair_async] repair batch verdict unavailable plan=%s "
            "rc=%s — falling back to the unclassified reason",
            plan_id, returncode,
        )
        return "repair_non_zero_exit", 0, None, death

    # Imported lazily: ``verification`` pulls in the whole phase
    # package, and ``server`` imports this module — a module-level
    # import would close that cycle.
    from verification.repair_outcome import classify_repair_outcome

    pending = int(counts.get("pending_or_unstarted", 0) or 0)
    failed = int(counts.get("failed", 0) or 0)
    outcome = classify_repair_outcome(
        rc,
        pending_count=pending,
        failed_task_count=failed,
    )

    if outcome.kind == "pending_remains":
        _server.logger.warning(
            "[repair_async] executor exited %s but %d repair task(s) never "
            "reached a terminal success state plan=%s round=%s — the batch "
            "did not drain",
            rc, pending, plan_id, round_n,
        )
    elif outcome.kind != "drained":
        _server.logger.warning(
            "[repair_async] repair batch ended as %s plan=%s round=%s "
            "rc=%s stop_reason=%s",
            outcome.kind, plan_id, round_n, rc, outcome.stop_reason,
        )

    stop_reason = outcome.stop_reason
    if outcome.kind == "gate_red" and rc < 0:
        # 2026-11-19 (base side, merged in): a **signal** death is a fact
        # the four kinds cannot carry.  The kinds say what happened to the
        # BATCH; "the executor was SIGTERMed" happened to the PROCESS, and
        # ``gate_red`` claims the batch ran and the code is still wrong —
        # a claim a killing cannot support.  So the reason names the
        # death instead (see :func:`_repair_stop_reason`).
        #
        # Only the DESCRIPTION changes.  The verdict — the kind, the
        # flags, the count — is still the classifier's, and the status is
        # still ``failed`` either way.  A work fact always outranks the
        # death: ``pending_remains`` and ``repair_failed`` keep their own
        # reasons, because the readers that ask "is there work left?"
        # key off those spellings, and a killing would hide them.
        stop_reason = death
        _server.logger.warning(
            "[repair_async] repair executor was killed by a signal "
            "plan=%s round=%s rc=%s stop_reason=%s",
            plan_id, round_n, rc, stop_reason,
        )

    return stop_reason, pending, outcome, death


def _are_all_unfinished_blocked_by_failed_upstream(
    plan_id: str,
    unfinished_ids: List[str],
    tasks_file: Path,
) -> bool:
    """Return True iff every unfinished task is blocked by a failed upstream.

    2026-09-11 plan v9 (Bug 2): distinguishes two executor-gave-up
    scenarios:

    (a) ``_all_blocked == True`` — all remaining work is permanently
        blocked because some upstream task failed (tasks deferred by
        an ``upstream_failed:<id>`` verdict). These
        tasks will NEVER succeed; the correct state-machine response
        is "partial completion" → mark them ``skipped`` and enter
        auto-verification on the completed subset.

    (b) ``_all_blocked == False`` — at least one unfinished task has
        no failed upstream (it just wasn't run). This IS a real
        failure; preserve the legacy ``state["status"] = "failed"``
        + ``transition_to("failed")`` behaviour so the operator
        gets a clean signal.

    Algorithm: for each unfinished task id, look up its
    ``depends_on`` list in ``tasks.json``. If any upstream is in the
    runtime overlay with status ``failed``, that task is "blocked".
    If all upstreams are non-failed (completed / pending /
    in_progress / absent / skipped), the task is "genuinely
    unfinished".

    The function is read-only against disk + SQLite; no side effects.
    Returns True only when ALL unfinished tasks are blocked.
    Returns False if any task has no failed upstream, or if
    ``tasks.json`` cannot be parsed (defensive).
    """
    if not unfinished_ids:
        return False
    try:
        data = json.loads(tasks_file.read_text())
    except Exception:
        return False
    tasks = data if isinstance(data, list) else data.get("tasks", [])
    by_id = {
        str(t.get("id")): t
        for t in tasks
        if isinstance(t, dict) and t.get("id") is not None
    }

    # Load the runtime overlay once to check upstream status. We
    # don't need this if no unfinished task has any deps — short
    # circuit when by_id is empty.
    if not by_id:
        # No disk tasks — every unfinished id is an orphan; treat
        # as "no failed upstream" (default → not blocked). Orphans
        # don't have ``depends_on`` on disk so we cannot prove they
        # are blocked; the conservative choice is "fail" rather than
        # silently mark them skipped.
        return False

    runtime: Dict[str, Dict[str, Any]] = {}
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
    except Exception:
        # State machine unavailable — cannot prove blocked; default
        # to "not blocked" so the legacy failed path runs.
        return False

    # Recursive closure — for each unfinished id, walk its
    # ``depends_on`` chain. If any ANCESTOR has ``status == "failed"``
    # in the runtime overlay (or has a failed ancestor of its own),
    # the task is "transitively blocked by failed upstream".
    def _has_failed_ancestor(task_id: str, _seen: set) -> bool:
        """True iff some ancestor of ``task_id`` has ``status ==
        "failed"`` (transitively)."""
        if task_id in _seen:
            return False  # cycle guard
        _seen.add(task_id)
        task = by_id.get(task_id)
        if task is None:
            # Orphan — no static deps on disk, can't trace ancestry.
            return False
        for dep in task.get("depends_on") or []:
            dep_entry = runtime.get(dep)
            if dep_entry is not None:
                dep_status = (dep_entry.get("status") or "").lower()
                if dep_status == "failed":
                    return True
                # 2026-10-16: ``voided`` joins the terminal-not-failed
                # set. A voided ancestor is not a *failure* — nothing
                # failed; the premise was revoked and the cascade has
                # already taken its subtree — so it must not be reported
                # as a blocker. ``superseded`` was already here for the
                # same reason, and the walk stops at either because
                # neither verdict propagates further down.
                if dep_status in ("completed", "skipped", "superseded", "voided"):
                    # Terminal non-failed: walk further to see if a
                    # deeper ancestor failed. This handles cases
                    # like 11-5-1 → [11-4 completed] → [11-2 failed]
                    # where 11-4 is completed but its ancestor 11-2
                    # is the real blocker.
                    if _has_failed_ancestor(dep, _seen):
                        return True
                    continue
                # Dep is in runtime but pending / in_progress /
                # unknown — not a failed blocker. Stop walking this
                # branch (we can't conclude "blocked by failed" via
                # this path; the task is "genuinely unfinished").
                continue
            # Dep not in runtime — fall back to disk ancestry walk.
            if _has_failed_ancestor(dep, _seen):
                return True
        return False

    for tid in unfinished_ids:
        if not _has_failed_ancestor(tid, _seen=set()):
            return False
    return True


def _mark_task_skipped(
    plan_id: str,
    task_id: str,
    reason: str,
) -> bool:
    """CAS ``plan_tasks`` row to ``status='skipped'`` with a reason.

    2026-09-11 plan v9 (Bug 2): used by the partial-completion
    branch to mark blocked-by-failed-upstream tasks as ``skipped``
    so verification knows to exclude them from its scope.

    The write is best-effort. Returns True on successful CAS,
    False on any error (caller decides whether to log). The
    in-memory ``plan_execution.task_progress`` mirror is the
    authoritative view for the current process; the SQLite
    ``plan_tasks`` row is what survives across restarts.

    Idempotent: if the row is already terminal (completed / failed
    / skipped / superseded), the call is a no-op (no version bump).
    """
    try:
        from state_machine.db.connection import open as open_db
        from state_machine.db.schema import migrate
        from state_machine.repositories.plan_task_repository import (
            PlanTaskRepository,
        )
        conn = open_db(_server._state_db_path())
        try:
            migrate(conn)
            repo = PlanTaskRepository(conn)
            current = repo.load_all(plan_id) or {}
            entry = current.get(task_id)
            if entry is not None:
                existing = (entry.get("status") or "").lower()
                if existing in {"completed", "failed", "skipped", "superseded"}:
                    # Already terminal — don't bump version. This
                    # keeps the partial-completion branch idempotent
                    # so a retry of the same executor doesn't keep
                    # re-writing the same row.
                    return False
            try:
                current_version = repo.get_version(plan_id, task_id)
            except Exception:
                current_version = 0
            repo.update_task(
                plan_id=plan_id,
                task_id=task_id,
                fields={
                    "status": "skipped",
                    "failure_reason": reason,
                    "end_ts": datetime.utcnow().isoformat(),
                },
                expected_version=current_version,
            )
            conn.commit()
            return True
        finally:
            conn.close()
    except Exception as exc:
        # Best-effort: skipped marking is non-fatal; the card will
        # still surface the partial-completion reason via
        # state["stop_reason"]. Log so operator can spot if this
        # keeps failing.
        print(
            f"[mark_task_skipped] failed for plan={plan_id!r} "
            f"task={task_id!r}: {type(exc).__name__}: {exc}",
            file=__import__("sys").stderr,
        )
        return False


def _supersede_prior_round_repairs(
    plan_id: str, round_number: int, vp_ids: Iterable[str],
) -> List[str]:
    """Retire earlier rounds' pending repair tasks for the same VPs.

    2026-10-11 (approved as 4c). A repair batch is regenerated every
    round for the VPs that are still failing. Without this, round N's
    row and round N+1's row for ``VP-007`` both sit in ``plan_tasks``
    as ``pending``, and ``_get_pending_repair_tasks`` — the executor's
    queue — returns both. Over several rounds that piles the same fix up
    once per round for every VP still failing, so most of the queue is
    a re-queue of work already queued.

    Scope is deliberately narrow — same ``failed_vp_id``, strictly
    earlier round, still ``pending``. A repair for a *different* VP is
    untouched even in the same round, and a row that already ran
    (``completed`` / ``failed``) keeps its history. We are not
    retiring "old repair work", we are retiring duplicates of work
    that is about to be re-queued.

    Why ``skipped`` is the right terminal status here (and only here):

    ``skipped`` is a terminal *success* status under
    ``agent.is_dependency_ready`` — it unlocks downstream. That is why
    it must never be used for a task blocked behind a failed upstream
    (the partial-completion branch in ``routes/execution.py`` does that
    wrongly and must not be copied; the repair path deliberately does
    not mark those at all). It IS safe here because the superseded row
    should stop existing: its whole purpose was "VP-007 gets fixed".
    Anything downstream of it is waiting on *that fact*, and the round N+1
    row we just assembled is the thing that will actually deliver it.
    Marking the duplicate ``skipped`` therefore blocks nothing real and
    removes a row that would otherwise re-run the identical fix.

    Returns the list of task ids retired (empty on any failure).
    """
    targets = {str(v) for v in (vp_ids or ()) if v}
    if not targets:
        return []
    try:
        from state_machine.db.connection import open as open_db
        from state_machine.db.schema import migrate
        from state_machine.repositories.plan_task_repository import (
            PlanTaskRepository,
        )
        conn = open_db(_server._state_db_path())
    except Exception:
        return []
    retired: List[str] = []
    try:
        try:
            migrate(conn)
        except Exception:
            return []
        repo = PlanTaskRepository(conn)
        rows = conn.execute(
            "SELECT task_id, failed_vp_id, round, status FROM plan_tasks "
            "WHERE plan_id = ?",
            (plan_id,),
        ).fetchall()
        for task_id, failed_vp_id, row_round, status in rows:
            if failed_vp_id not in targets:
                continue
            if str(status or "").lower() != "pending":
                continue
            # Only retire rows from a STRICTLY EARLIER round. Rows in
            # this round (or a later one, which should not exist yet)
            # are left alone.
            try:
                if row_round is None or int(row_round) >= int(round_number):
                    continue
            except (TypeError, ValueError):
                continue
            if _mark_task_skipped(
                plan_id, str(task_id),
                reason=f"superseded_by_round_{round_number}",
            ):
                retired.append(str(task_id))
                _server.logger.info(
                    "[repair_supersede] retired %s (vp=%s round=%s) — "
                    "superseded by round %s",
                    task_id, failed_vp_id, row_round, round_number,
                )
        return retired
    except Exception:
        _server.logger.exception(
            "[repair_supersede] failed plan=%s round=%s", plan_id, round_number,
        )
        return []
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _read_verification_record(plan_id: str) -> Optional[Dict[str, Any]]:
    """The plan's own ``plan_verification`` row, as the repository reads it.

    The row is the plan's own record of its verification round: the
    status the round ended (or is still in), the round it had reached,
    and the stamp the round started at.  It is the fact the startup
    recovery needs and the fact the shutdown check compares against.

    Returns ``None`` when the store has no row for ``plan_id``, or when
    the row could not be read — both mean "this plan has no verification
    row to answer with".
    """
    try:
        from state_machine.db.connection import open as open_db
        from state_machine.db.schema import migrate
        from state_machine.repositories.verification_repository import (
            VerificationRepository,
        )
    except ImportError:
        return None
    # 2026-09-23: every exit path must close the connection. This
    # helper is called once per plan directory by
    # :func:`_recover_verification_states` at startup, and none of the
    # four `return` statements below used to close it — so a single
    # boot leaked one SQLite handle (two file descriptors: the database
    # and its WAL) per plan under ``plans/``. The survivors were held
    # for the lifetime of the process by reference cycles that only the
    # cyclic GC ever collected, which is why the count landed between
    # "all of them" and "none of them" and drifted as the GC ran.
    #
    # Its sibling :func:`_recover_execution_states` already does the
    # right thing: open once for the whole scan and reuse. This helper
    # keeps opening per plan because the caller's loop is the natural
    # place for the ``None`` short-circuit, so the fix here is to make
    # the open/close symmetric instead.
    #
    # Regression test: tests/unit/test_recovery_closes_its_connections.py
    conn = None
    try:
        try:
            conn = open_db(_server._state_db_path())
            migrate(conn)
        except (sqlite3.OperationalError, PermissionError, OSError):
            return None
        try:
            repo = VerificationRepository(conn)
            record = repo.current(plan_id)
        except sqlite3.OperationalError:
            return None
    finally:
        if conn is not None:
            conn.close()
    if record is None:
        return None
    return record


def _verification_row_facts(record: Dict[str, Any]) -> Dict[str, Any]:
    """The round's own facts, read off a ``plan_verification`` row.

    One shape for both readers below, so a caller that has the row's
    facts does not care which reader produced them.
    """
    return {
        "verification_status": record.get("verification_status"),
        "verification_round": record.get("round"),
        "verification_max_rounds": record.get("max_rounds"),
        "results": record.get("results"),
        "started_at": record.get("started_at"),
        "updated_at": record.get("updated_at"),
        "verification_stop_reason": record.get("verification_stop_reason"),
    }


def _load_verification_runtime_state(plan_id: str) -> Optional[Dict[str, Any]]:
    """Load persisted verification runtime state from the state-machine repo.

    Returns ``None`` when the state-machine store has no record for
    ``plan_id`` (caller should treat the plan as having no
    in-progress verification).

    2026-12-23: this reader is still gated on the optional
    ``runtime_state`` column, and that gate is what it has always been
    for — it answers "is there an in-memory round to rebuild?".  It is
    NOT the reader for "what does the plan's own row say?": that is
    :func:`_load_verification_row_state`, and the two must not be
    collapsed into one (see the note there).
    """
    record = _read_verification_record(plan_id)
    if record is None:
        return None
    runtime = record.get("runtime_state")
    if not runtime:
        return None
    return _verification_row_facts(record)


def _load_verification_row_state(plan_id: str) -> Optional[Dict[str, Any]]:
    """The plan's own verification row — whatever ``runtime_state`` says.

    2026-12-23 (the content-hub incident).  The startup recovery scan
    used to read the plan's row through
    :func:`_load_verification_runtime_state`, and that reader answers
    ``None`` for every plan whose ``runtime_state`` column is NULL —
    which, in production, is **every** plan: nothing on the normal
    verification path writes that column (only the quota park does).
    So the scan never saw a single plan, and the two recoveries it
    carries (the 2026-10-29 shutdown requeue and the 2026-11-13
    "failed" + fresh-checkpoint recovery) had never run once in
    production.

    The gate belongs to the *runtime state* reader, not to the row:
    "the row exists" and "the row carries a runtime state" are two
    different questions, and only the second one is about rebuilding an
    in-memory round.  This reader answers the first one, so a caller
    that needs the row's status and start stamp (the shutdown check
    needs both) can ask for them without going through a column that
    nothing writes.
    """
    record = _read_verification_record(plan_id)
    if record is None:
        return None
    return _verification_row_facts(record)


def _init_verification_state(
    plan_id: str,
    max_rounds: int,
    saved_state: Optional[Dict[str, Any]] = None,
) -> None:
    """Build ``_verification_state[plan_id]`` in-memory, optionally seeded from disk.

    Single source of truth for the initial-state shape. Both the
    manual ``/start`` endpoint and the auto-verification trigger use
    this helper so the two paths can't drift (e.g. one adding a new
    field and the other forgetting). Callers that want to resume from
    disk pass the loaded ``saved_state``; callers that want a fresh
    start pass ``None``.

    The orchestrator + thread keys are always set to ``None`` — they
    are populated by ``_run`` after the helper returns, never at
    initialisation time.

    Callers should pass the new ``max_rounds`` from the request
    (manual start) or its equivalent (auto-verify) so resume + fresh
    paths can override the saved value consistently.
    """
    if saved_state is not None:
        # Resume path — inherit round / started_at / results, but
        # override the request-controllable bits (plan_id,
        # max_rounds, thread/orchestrator handles).
        _server._verification_legacy_state[plan_id] = {
            **saved_state,
            "plan_id": plan_id,
            "verification_max_rounds": max_rounds,
            "orchestrator": None,
            "thread": None,
            "updated_at": datetime.now().isoformat(),
        }
    else:
        # Fresh start — every field is set from the request /
        # current time. ``verification_round`` starts at 0 and the
        # orchestrator increments it as rounds complete. ``thread``
        # and ``orchestrator`` are always initialised to ``None``
        # so the recovery filter (``if state.get("thread")``) and
        # the lazy check both work uniformly across fresh + resume
        # paths.
        _server._verification_legacy_state[plan_id] = {
            "plan_id": plan_id,
            "verification_status": "running",
            "verification_round": 0,
            "verification_max_rounds": max_rounds,
            "results": {"pytest_summary": "", "llm_findings": "", "performance_metrics": {}},
            "repair_tasks": [],
            "started_at": datetime.now().isoformat(),
            "updated_at": datetime.now().isoformat(),
            "orchestrator": None,
            "thread": None,
            "stop_reason": None,
        }


#: The plan phases the startup recovery is allowed to requeue.
#:
#: 2026-12-24 (the terminal-state incident): the recovery used to requeue
#: on the strength of the ``plan_verification`` row alone -- "the row says
#: running/failed and the shutdown checkpoint is fresh" -- and never looked
#: at the plan's own phase.  A plan that had ALREADY been closed (phase
#: ``completed``, its finishing stage done and merged) kept a ``running``
#: row from an interrupted round, and every boot dragged it back to
#: ``queued``: the scheduler picked it up, a verification round ran on a
#: finished plan, and the plan never stopped being restarted.
#:
#: The phase is the authority on "is this plan still work in flight?", so
#: the requeue is allowed ONLY for the phases that mean exactly that:
#:
#: * ``verification_running`` -- a round was in flight;
#: * ``verification_repairing`` -- the repair half of the loop was;
#: * ``verification_rerunning`` -- the RETIRED spelling of
#:   ``verification_repairing`` (removed from the vocabulary on 2026-10-22).
#:   The read path normalises it (see ``plan_state.LEGACY_PHASE_ALIASES``),
#:   so a live row never carries it -- it is listed here so a stand-in that
#:   hands back the raw value still lands on the right side of the gate;
#: * ``queued`` -- the plan is already waiting, so there is nothing to
#:   repair (the requeue happened on an earlier boot).
#:
#: Everything else is refused, and the refusal is FAIL CLOSED: a phase
#: that cannot be read, or one nobody recognises, is treated as "not
#: requeueable".  A terminal phase (``completed`` / ``failed`` / ``stopped``
#: / ``archived``) is a plan that is done, parked on purpose, or put away
#: -- none of them is work waiting to be picked up, and requeueing them is
#: how a finished plan gets resurrected.
#:
#: 2026-12-27: ``executing`` was **considered** and **left out** on
#: purpose.  A plan has ONE phase, so an execution started while its
#: verification round was in flight moves the phase to ``executing`` —
#: and a plan in that phase at the moment of the shutdown is the case
#: that was looked at.  It does not belong in this list because the
#: **execution** side owns it: ``routes.execution._recover_execution_states``
#: already parks an interrupted run as phase ``queued`` — "the phase the
#: scheduler waits on" — so the plan is picked up again without this
#: list, and two lists requeueing the same plan would start it twice.
#: The whitelist is a pinned contract
#: (``tests/unit/test_terminal_plan_guards.py``), and the case it
#: excludes is covered elsewhere.
_VERIFICATION_RECOVERY_REQUEUE_PHASES = frozenset({
    "verification_running",
    "verification_repairing",
    "verification_rerunning",
    "queued",
})


def _plan_current_phase(plan_dir: Path) -> Optional[str]:
    """The plan's current phase, or ``None`` when it cannot be read.

    The phase is read from the plan's own routing row (the same
    ``PlanState`` the phase writes go to), so the reader and the writer
    cannot disagree about which phase the plan is on.

    ``None`` means "unknown": the read raised, the object does not know
    how to answer, or it answered with something that is not a phase
    name.  Every caller treats ``None`` as "do not act" -- the direction
    that cannot resurrect a plan.
    """
    try:
        state = _server.PlanState(plan_dir)
        read_phase = getattr(state, "get_current_phase", None)
        if not callable(read_phase):
            return None
        phase = read_phase()
    except Exception:  # noqa: BLE001 -- an unreadable phase is "unknown"
        _server.logger.exception(
            "[verification_recovery] the plan's phase could not be read "
            "plan=%s", getattr(plan_dir, "name", plan_dir),
        )
        return None
    if not isinstance(phase, str) or not phase.strip():
        return None
    # A phase nobody recognises is the same answer as a phase that could
    # not be read: neither is evidence that the plan is work in flight.
    # (A retired spelling that the read path may still hand back -- e.g.
    # ``verification_rerunning`` -- is a known phase under its alias.)
    if (
        phase not in plan_state.VALID_PHASES
        and phase not in plan_state.LEGACY_PHASE_ALIASES
    ):
        return None
    return phase


def _requeue_shutdown_interrupted_verification(plan_id: str, plan_dir: Path) -> bool:
    """Put a plan whose verification the shutdown interrupted back in the queue.

    The plan's phase is what the scheduler reads, so a plan the server
    took down with it -- still parked at ``verification_running`` (or
    ``verification_repairing``) -- is invisible to the scheduler and to
    every operator looking at the plan list.  Moving it to ``queued``
    says "this is work that is waiting to be picked up again", which is
    what it is: the round is not lost, it is waiting.

    **The plan's phase decides whether the requeue happens at all**
    (2026-12-24).  The evidence the caller brings -- a ``running`` /
    ``failed`` row and a fresh shutdown checkpoint -- says the server
    went down under a round; it says NOTHING about whether the plan is
    still work.  A plan that has already been closed sits on the very
    same evidence (a stale ``running`` row from an interrupted round
    plus a checkpoint that is still fresh), and requeueing it is how a
    finished plan comes back to life on every boot.  So the phase is
    read first and only the phases in
    :data:`_VERIFICATION_RECOVERY_REQUEUE_PHASES` are requeued; a
    terminal phase (or a phase nobody can read) is skipped with a
    warning.

    The phase is moved with ``force_set_phase`` because the transition
    tables do not know about this edge (the plan is coming *back* from
    a verification phase, not moving forward inside it) and because a
    plan that crashed mid-round has to be recoverable at all.

    The ``plan_verification`` row is deliberately NOT touched: it is the
    record of the round, and the round is still there -- the checkpoint
    is what a resume reads to pick it up again.

    A failure to write the phase is logged and swallowed: one plan that
    cannot be requeued must not cost every other plan its recovery.

    **The write happens once.**  The startup reconciliation runs at
    EVERY boot, and a plan the server took down is requeued again by
    every boot until it is picked up.  A second write is not free: it
    appends the phase to the plan's completed history (so the plan's own
    history would say it was queued twice) and it re-stamps the routing
    row (so the row's version moves for nothing).  A plan that is
    ALREADY waiting has nothing to repair, so the second call writes
    nothing at all.

    Returns:
        ``True`` when the plan is (now) waiting in the queue -- either
        because this call put it there or because it was already there.
        ``False`` when the requeue was skipped: the plan is not in a
        phase the recovery may requeue.
    """
    try:
        state = _server.PlanState(plan_dir)
        # The phase is read from the SAME object the write goes to, so
        # the reader and the writer cannot be two different views of the
        # plan.  A phase that cannot be read is NOT "already queued" and
        # it is NOT "safe to requeue" either: the gate fails closed and
        # the plan is left alone.
        read_phase = getattr(state, "get_current_phase", None)
        phase = read_phase() if callable(read_phase) else None
        if not isinstance(phase, str) or phase not in _VERIFICATION_RECOVERY_REQUEUE_PHASES:
            _server.logger.warning(
                "[verification_recovery] skipped requeue plan=%s phase=%s -- "
                "the plan is not in a phase the recovery may requeue",
                plan_id, phase,
            )
            return False
        # The plan really is work in flight (or already queued): only now
        # is the in-memory marker allowed to say "resumed from shutdown".
        # A skipped (terminal / unreadable) plan must not get it.
        entry = _server._legacy_round_record(plan_id)
        if isinstance(entry, dict):
            entry["resumed_from_shutdown"] = True
        if phase == "queued":
            # Already in the waiting set: the requeue already happened.
            return True
        state.force_set_phase("queued")
        return True
    except Exception:
        _server.logger.exception(
            "[verification_recovery] requeue failed plan=%s", plan_id)
        return False


#: The verification statuses the shutdown path stamps a checkpoint for
#: (``server._VERIFICATION_IN_FLIGHT_STATUSES``: ``running``) PLUS the
#: terminal status a second verdict writer leaves behind when the
#: shutdown interrupts the round (2026-11-13, VP-027).
#:
#: The second word is not an in-flight status: the checkpoint was
#: written while the round WAS in flight, and the writer that was
#: racing the shutdown stamped ``failed`` over it afterwards.  The
#: checkpoint still proves the round was interrupted, so the plan goes
#: back to the queue rather than staying failed.
#:
#: 2026-12-23: ``repairing`` and ``rerunning`` are gone.  They were
#: the legacy in-flight words of an earlier design, but nothing writes
#: them into ``verification_status`` any more, and the persisted
#: column's CLOSED vocabulary
#: (``state_machine.repositories.verification_repository._VERIFICATION_STATUSES``)
#: does not contain them -- so at boot, where the status is read off
#: the ROW, they could never match.  They were dead words in a live
#: set, and the set now says only what the row can actually carry.
_VERIFICATION_SHUTDOWN_REQUEUE_STATUSES = frozenset({"running", "failed"})


def _verification_run_started_at(plan_id: str) -> Optional[str]:
    """The start stamp of the verification run that owns ``plan_id`` now.

    The shutdown checkpoint is evidence for a run that was still going
    when the server went down, and "still going" is decided by
    comparing the checkpoint's ``paused_at`` with the run's own start
    stamp.  The stamp lives in the in-memory entry while the round is
    alive, and in the ``plan_verification`` row once it is not, so both
    are read — the row is the fallback for a writer that outlived the
    process that started the round.

    ``None`` when neither place has one: the checkpoint then cannot be
    proven fresh, and the caller must treat the round as crashed rather
    than as interrupted (the conservative direction -- see
    :func:`shutdown_checkpoint.is_shutdown_interrupted`).

    2026-12-23: the row is read through
    :func:`_load_verification_row_state` -- the reader that does not
    depend on the optional ``runtime_state`` column.  The runtime-state
    reader answered ``None`` for every plan whose column is NULL, so
    the freshness of a checkpoint could never be proven in production
    and the write-time guard
    (:func:`_refuse_shutdown_interrupted_terminal`) never fired.  The
    runtime-state reader is still tried first, so a caller that
    replaced it keeps its answer.
    """
    state = _server._verification_state.get(plan_id)
    if isinstance(state, dict):
        started_at = state.get("started_at")
        if started_at:
            return started_at
    try:
        record = _server._load_verification_runtime_state(plan_id)
    except Exception:  # noqa: BLE001 -- an unreadable record is "unknown"
        _server.logger.exception(
            "[verification_shutdown] the run's start stamp could not be "
            "read plan=%s", plan_id,
        )
        record = None
    if not isinstance(record, dict):
        try:
            record = _load_verification_row_state(plan_id)
        except Exception:  # noqa: BLE001 -- an unreadable row is "unknown"
            _server.logger.exception(
                "[verification_shutdown] the run's start stamp could not be "
                "read from the plan's own row plan=%s", plan_id,
            )
            record = None
    if isinstance(record, dict):
        return record.get("started_at")
    return None


#: The verification row's spellings of "the round stopped and carries
#: no verdict of its own".
#:
#: Both spellings are listed for the same reason as
#: :data:`_TERMINAL_FAILURE_STATUSES`: the phase vocabulary says
#: ``verification_loop_stopped`` while the column itself says
#: ``loop_stopped``.  A round that is still in flight (``running``),
#: that was parked for the quota (``waiting_for_quota``) or that
#: carries a verdict of its own (``passed`` / ``failed``) is NOT in
#: this set -- those rounds say something else, and the two answers
#: lead to different recovery paths.
_VERIFICATION_SHUTDOWN_PARKED_STATUSES = frozenset({
    "loop_stopped",
    "verification_loop_stopped",
})


def _verification_row_shutdown_interrupted(row: Any) -> bool:
    """Did the server's own shutdown stop this round? -- the row's verdict.

    The row is the *other* shape of the same evidence the checkpoint
    carries, and it is the shape the execution side reads off its own
    row (``routes.execution._is_a_shutdown_parked_run``: ``stopped``
    together with ``server_shutdown``).  Both sides of ONE event must
    agree about which runs the server took down, so the two predicates
    answer the same question in the two vocabularies the two tables
    speak:

    * the execution row says ``exec_status='stopped'``;
    * the verification row says ``verification_status='loop_stopped'``.

    The reason word is the SAME word on both sides
    (:data:`shutdown_checkpoint.SHUTDOWN_STOP_REASON`), so the two
    cannot disagree about *why* a run was parked -- only about which
    status word their own column spells "stopped" in.

    The judgement is one-sided, exactly like the checkpoint one: it
    says yes only to a park it can PROVE.  A round somebody stopped on
    purpose, a round parked for the quota, a round that is still in
    flight and a round that carries a verdict of its own are all "no"
    -- and "no" is the direction that treats the work as crashed, which
    is the conservative answer.

    A malformed row is "no" as well, never a crash: this runs on the
    write path, where an exception would cost the plan its verdict.
    """
    if not isinstance(row, Mapping):
        return False
    status = row.get("verification_status")
    if status not in _VERIFICATION_SHUTDOWN_PARKED_STATUSES:
        return False
    reason = row.get("stop_reason")
    if reason is None:
        # The column's own name for the same field; the runtime
        # snapshot spells it ``stop_reason``, the table spells it
        # ``verification_stop_reason``.
        reason = row.get("verification_stop_reason")
    return str(reason or "") == SHUTDOWN_STOP_REASON


def _verification_shutdown_interrupted(
    plan_id: str | Mapping[str, Any], plan_dir: Optional[Path] = None,
) -> bool:
    """Was this verification round interrupted by the server going down?

    Two shapes of evidence, one question:

    * the ROW's own verdict -- ``_verification_row_shutdown_interrupted``
      answers it off the row's status and stop reason;
    * the CHECKPOINT on disk -- what the shutdown path writes for every
      plan that was still in flight (``backend/shutdown_checkpoint.py``).

    The checkpoint is one-sided too: it says yes only to a shutdown it
    can PROVE -- the right kind, the shutdown reason, and a checkpoint
    that is not older than the run's start stamp.  "Cannot prove it"
    means "the work died", which is the other recovery path, so an
    unreadable checkpoint answers False.

    Never raises: this runs on the write path, where an exception would
    cost the plan its verdict.
    """
    if isinstance(plan_id, Mapping):
        # The row's own verdict -- no disk read, no plan id.
        return _verification_row_shutdown_interrupted(plan_id)

    from shutdown_checkpoint import is_shutdown_interrupted

    if plan_dir is None:
        try:
            plan_dir = _server._plan_dir(plan_id)
        except Exception:  # noqa: BLE001 -- a bad plan id names no round
            return False
    try:
        return bool(is_shutdown_interrupted(
            plan_dir,
            kind="verification",
            run_started_at=_verification_run_started_at(plan_id),
        ))
    except Exception:  # noqa: BLE001 -- an unreadable checkpoint is no proof
        _server.logger.exception(
            "[verification_shutdown] the checkpoint could not be read "
            "plan=%s; treating the round as crashed",
            plan_id,
        )
        return False


def _verification_shutdown_evidence(
    plan_id: str, plan_dir: Optional[Path] = None,
) -> bool:
    """Did the server's own shutdown end this round?

    2026-12-23 (the content-hub incident).  Two answers, and either one
    is enough:

    * the IN-PROCESS mark the shutdown left on the plan's own
      verification record
      (``server._mark_verification_shutdown_interrupted``) — it is on
      the record from the moment the shutdown flag goes up, and it is
      what a writer that judges a dead worker reads;
    * the CHECKPOINT on disk — the same evidence the next boot reads,
      and the only one that outlives this process.

    Both are answers about **this plan**.  The process-level flag
    ("is this server going down?") is deliberately NOT one of them: it
    says the server is going away, not that *this* plan was among the
    work it took down, so a round that really crashed while some OTHER
    plan's shutdown was tearing down would be excused by it — and a
    crash verdict that depends on an unrelated plan's teardown is not a
    verdict at all.

    Never raises: this runs on the write path, where an exception would
    cost the plan its verdict.
    """
    try:
        if _server._verification_shutdown_interrupted(plan_id):
            return True
    except Exception:  # noqa: BLE001 -- an unreadable mark is no proof
        _server.logger.exception(
            "[verification_shutdown] the in-process shutdown mark could "
            "not be read plan=%s", plan_id,
        )
    # The checkpoint is a file read; the run's start stamp behind it is a
    # database read.  The file is looked at first, so a round that
    # crashed on its own — the common case on this path — costs a file
    # read and not a database one.
    try:
        if plan_dir is None:
            plan_dir = _server._plan_dir(plan_id)
    except Exception:  # noqa: BLE001 -- a bad plan id names no round
        plan_dir = None
    if plan_dir is not None and _has_shutdown_checkpoint(plan_dir):
        try:
            if _verification_shutdown_interrupted(plan_id, plan_dir):
                return True
        except Exception:  # noqa: BLE001 -- an unreadable checkpoint is no proof
            _server.logger.exception(
                "[verification_shutdown] the shutdown evidence could not be "
                "read plan=%s", plan_id,
            )
    return False


def _refuse_shutdown_interrupted_terminal(plan_id: str, status: str) -> bool:
    """Refuse a terminal verdict the shutdown has already invalidated.

    2026-11-13 (VP-027): the server went down under this round, and a
    writer that was still running stamped ``failed`` over it.  That
    failure is not the round's verdict -- the round was INTERRUPTED --
    and writing it says the round failed when it never finished.  The
    same commit then carries two opposite verdicts: the real one from
    the round that was running, and this one from the writer that was
    racing the shutdown.

    One round has one verdict, so the write is refused and the plan
    goes back to the queue instead -- the round is verified again, and
    the round that is still running owns the outcome.

    Only the FAILURE verdict is refused.  A round that finished before
    the server went down has a verdict worth keeping, and a pass that
    is thrown away is a real result lost.

    Returns True when the write was refused (the caller must return
    without writing), False when the verdict may land.
    """
    if status == "passed":
        return False
    try:
        plan_dir = _server._plan_dir(plan_id)
    except Exception:  # noqa: BLE001 -- a bad plan id names no round
        return False
    if not _verification_shutdown_interrupted(plan_id, plan_dir):
        return False
    _server.logger.warning(
        "[verification_terminal] REFUSED plan=%s status=%s -- the server "
        "went down under this round; the plan goes back to the queue "
        "instead of being failed",
        plan_id, status,
    )
    _requeue_shutdown_interrupted_verification(plan_id, plan_dir)
    return True


def _clear_shutdown_interrupted_terminal(plan_id: str) -> None:
    """Take the erroneous terminal verdict off a shutdown-interrupted round.

    A second verdict writer stamped ``failed`` on a round the shutdown
    had already interrupted.  The plan goes back to ``queued`` (the
    requeue), and the verdict it carries has to go with it:

    * the row is put back to ``pending`` -- the state a plan waits in
      before a round starts -- so no reader believes the round failed;
    * the terminal envelope (``results``) is dropped with it, because
      ``repair_stale_terminal_state`` re-derives the status from that
      envelope on every read and would put the ``failed`` straight
      back;
    * the ``plan_routing.verification`` mirror is **not** touched.  The
      column was retired as a state source by arch decision point 3
      (2026-11-04): it carries the frozen baseline and nothing else,
      and its one and only writer is
      ``RoutingRepository.write_verification_baseline``.  This path used
      to reset the column's ``status`` / ``stop_reason`` lifecycle keys
      -- exactly the two keys the column no longer carries -- so
      writing it here both resurrected a second answer to "what is this
      plan's verdict?" and would have overwritten the frozen baseline.

    Best-effort: a plan whose row cannot be written back is still
    requeued, and a failure here must not cost the rest of the recovery
    its sweep.
    """
    try:
        from state_machine.db.connection import open as _open_db
        from state_machine.db.schema import migrate as _migrate

        conn = _open_db(_server._state_db_path())
        try:
            _migrate(conn)
            now = datetime.now().isoformat()
            # The row is only cleared while it STILL says "failed": a
            # verdict a legitimate writer landed in the meantime is not
            # this helper's to take back.
            conn.execute(
                "UPDATE plan_verification SET verification_status = 'pending', "
                "verification_stop_reason = NULL, results = NULL, "
                "updated_at = ? WHERE plan_id = ? "
                "AND verification_status = 'failed'",
                (now, plan_id),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        _server.logger.exception(
            "[verification_shutdown] the erroneous terminal could not be "
            "cleared plan=%s", plan_id,
        )


def _has_shutdown_checkpoint(plan_dir: Path) -> bool:
    """Does this plan carry a checkpoint the shutdown could have written?

    The cheap half of the shutdown question: the checkpoint's own
    ``reason`` and ``kind``.  Whether it is FRESH — whether its
    ``paused_at`` is not older than the run it claims to have ended —
    is the other half, and that one needs the run's start stamp, so it
    is answered by
    :func:`shutdown_checkpoint.is_shutdown_interrupted` with the row's
    facts in hand.

    This half answers "no" for a checkpoint somebody wrote on purpose
    (``user_requested``) and for one that belongs to the execution
    side (``kind="execution"``): neither says the server went down
    under a verification round.

    **Except when the file says it covers both** (2026-12-27).  There
    is one checkpoint file per plan and it carries a single ``kind``,
    so a plan whose shutdown took down an execution *and* a
    verification round can only name one of them there.  The file also
    carries ``kinds`` — every kind it really covers — and a file that
    lists the verification kind **does** say that the server went down
    under a verification round.  Without that, the plan looked to this
    scan like a plan the shutdown never touched: it was not recovered,
    the scheduler never admitted it, and the round that was in flight
    had to be started by a person.

    Never raises: this runs on the recovery path, where an exception
    would cost every plan its recovery.
    """
    from pause_state import read_pause_checkpoint

    try:
        checkpoint = read_pause_checkpoint(plan_dir)
    except Exception:  # noqa: BLE001 — an unreadable checkpoint is no proof
        return False
    if not isinstance(checkpoint, dict):
        return False
    if checkpoint.get("reason") != SHUTDOWN_STOP_REASON:
        return False
    if checkpoint.get("kind") == "verification":
        return True
    covered = checkpoint.get("kinds")
    if isinstance(covered, (list, tuple)):
        return "verification" in [str(item) for item in covered]
    return False


def _recover_verification_states(plans_dir: Path) -> None:
    """Restore ``_verification_state[plan_id]`` from disk on startup.

    Only plans with ``verification_status == "running"`` are loaded
    (a terminal-state file is left on disk for audit but the
    in-memory entry is intentionally left empty so the API reflects
    the real state, not stale disk artifacts).

    2026-10-29: a plan whose verification was interrupted by the
    server going down is put back in the queue instead.  The shutdown
    path writes a checkpoint for every plan that was still in flight
    (``backend/shutdown_checkpoint.py``) and the writer covers the one
    in-flight status -- ``running``
    (the same word as ``server._VERIFICATION_IN_FLIGHT_STATUSES``)
    -- so the reader has to cover the same one.  Without this a plan
    whose round was interrupted stayed at ``verification_running`` for
    ever: the scheduler never saw it, and nothing could pick it up.

    The checkpoint is the *evidence* that the server went down under
    this work -- as opposed to the work having died -- so it is only
    honoured when it is fresh (see
    :func:`shutdown_checkpoint.is_shutdown_interrupted`).  A plan with
    no checkpoint, or with one from an earlier run, keeps the recovery
    it had before: its phase stays where it is, and only a ``running``
    round is loaded into memory.

    2026-12-23 (the content-hub incident): the scan used to read the
    plan's own row through :func:`_load_verification_runtime_state`,
    and that reader answers ``None`` for every plan whose
    ``runtime_state`` column is NULL -- which, in production, is every
    plan (nothing on the normal verification path writes that column).
    So the scan skipped every plan and neither recovery above had ever
    run in production: a round the server took down with it kept the
    crash terminal the racing writer had stamped on it.

    The two questions are now separate:

    * "does this plan have an in-memory round to rebuild?" is answered
      by the runtime-state reader, and it keeps its gate.  A plan with
      no runtime state is not loaded into memory -- that is the
      behaviour this scan has always had, and a plan whose row says
      ``running`` while its phase says ``executing`` must not suddenly
      appear as a live verification because of this fix;
    * "what does the plan's own row say?" is answered by
      :func:`_load_verification_row_state`, which does not depend on
      the optional column.  The shutdown decision needs exactly that:
      the row's status and the stamp the round started at.

    The row is read a second time only for a plan that carries a
    shutdown checkpoint -- the checkpoint is the only reason to look,
    and the scan's per-plan connection budget
    (``tests/unit/test_recovery_closes_its_connections.py``) is
    measured over a tree of empty plan directories.

    2026-12-24 (the terminal-state incident): **the plan's phase
    decides whether this scan touches the plan at all.**  The scan used
    to read the row and the checkpoint and nothing else, so a plan that
    had already been closed -- phase ``completed``, its finishing stage
    done and merged -- but still carried a ``running`` row from a round
    that was interrupted days earlier was treated as a crashed round on
    every single boot: it was requeued, the scheduler picked it up, and
    a verification round ran on a plan that was already merged.

    Two writes are now gated on the phase:

    * the requeue (:func:`_requeue_shutdown_interrupted_verification`),
      which only moves a plan that is still work -- the phases in
      :data:`_VERIFICATION_RECOVERY_REQUEUE_PHASES`;
    * the recovered in-memory entry, which says "this round died, start
      it again".  A plan whose phase is terminal does not get one: it is
      not a crashed round, and the ``/start`` endpoint reads that marker
      to admit a second round on it.

    A phase that cannot be read is treated as "unknown" and the plan is
    left alone -- the gate fails closed, because the cost of a wrong
    "requeue" is a finished plan running again, and the cost of a wrong
    "skip" is one plan that waits for an operator.
    """
    if not plans_dir.exists():
        return
    from shutdown_checkpoint import is_shutdown_interrupted

    for plan_dir in plans_dir.iterdir():
        if not plan_dir.is_dir():
            continue
        runtime = _server._load_verification_runtime_state(plan_dir.name)
        data = runtime
        if data is None:
            # No runtime state: there is no in-memory round to rebuild.
            # The row may still say the shutdown interrupted this plan,
            # though, and that question does not need the runtime state
            # -- it needs the row's own status and start stamp.
            if not _has_shutdown_checkpoint(plan_dir):
                continue
            data = _load_verification_row_state(plan_dir.name)
            if data is None:
                continue
        status = data.get("verification_status")
        # The same word the writer side stamps a checkpoint for,
        # plus the terminal a SECOND verdict writer can leave behind
        # when the shutdown interrupts the round (2026-11-13, VP-027):
        # the checkpoint was written while the round was in flight, and
        # the writer that was racing the shutdown stamped "failed" over
        # it afterwards.  A status outside them says nothing about a
        # verification round that was in flight, so it is not a
        # shutdown candidate.
        shutdown_interrupted = (
            status in _VERIFICATION_SHUTDOWN_REQUEUE_STATUSES
            and is_shutdown_interrupted(
                plan_dir,
                kind="verification",
                run_started_at=data.get("started_at"),
            )
        )
        if shutdown_interrupted:
            # 2026-12-24 (the terminal-state incident): the requeue is
            # allowed only for a plan that is still work -- see
            # :func:`_requeue_shutdown_interrupted_verification`.  The
            # helper answers "is the plan in the queue now?", and the
            # erroneous terminal is only taken back when the answer is
            # yes: a plan that was NOT requeued keeps its row exactly as
            # it is (clearing it would leave a closed plan with a
            # ``pending`` row -- a second shape of the same split-brain).
            if _requeue_shutdown_interrupted_verification(plan_dir.name, plan_dir):
                if status == "failed":
                    # The erroneous terminal has to go WITH the requeue: a
                    # row that still says "failed" is what the next boot
                    # re-matches (the checkpoint is still fresh), so the
                    # plan would be requeued again and again, for ever.
                    _clear_shutdown_interrupted_terminal(plan_dir.name)
            if status != "running":
                # A non-running round never had an in-memory entry, so
                # the requeue is the whole recovery action for it.
                continue
        elif runtime is None:
            # No runtime state and no shutdown evidence: there is no
            # in-memory round to rebuild.  This is the behaviour this
            # scan has always had for such a plan, and it stays.
            continue
        if status != "running":
            continue
        # 2026-12-24 (the terminal-state incident): a plan whose phase is
        # TERMINAL is not a crashed round waiting to be resumed -- it is a
        # plan that is done (or put away, or parked on purpose).  Loading
        # its ``running`` row as a RECOVERED verification says "this round
        # died, start it again", and that is exactly the sentence the
        # ``/start`` endpoint reads to admit a second round on a finished
        # plan.  The row stays where it is; the plan is left alone.
        #
        # A phase that cannot be read is treated the same way (fail
        # closed): an unknown phase is not evidence that the plan is
        # still work.
        _recovery_phase = _plan_current_phase(plan_dir)
        if _recovery_phase is None or _recovery_phase in plan_state.TERMINAL_PHASES:
            _server.logger.warning(
                "[verification_recovery] skipped recovery plan=%s phase=%s -- "
                "the plan is not in a phase that owns a running verification",
                plan_dir.name, _recovery_phase,
            )
            continue
        # In-memory state always carries the orchestrator + thread
        # keys (the start handler creates them), but a recovered plan
        # has neither yet — set to None so the lazy check (which
        # inspects ``state.get("thread")``) skips the dead-thread
        # branch until the user re-calls ``/start``.
        _server._verification_legacy_state[plan_dir.name] = {
            **data,
            # 2026-09-14: drop repair_tasks from the INTERRUPTED
            # cycle. The card renders ``_verification_state[*]
            # ["repair_tasks"]`` under the CURRENT round; carrying
            # the old cycle's list into the new run made the card
            # show the previous run's round-4 repair tasks on the
            # new round-1 verification card (cross-round bleed).
            # The round-close handler repopulates the list for the
            # current round; pending RP-* work is NOT lost — the
            # auto-loop reads it from plan_tasks via
            # ``_get_pending_repair_tasks``.
            "repair_tasks": [],
            "orchestrator": None,
            "thread": None,
            # 2026-10-20: mark the entry as RECOVERED. The persisted
            # state says "running", but the process that was running
            # it is gone — this entry was rebuilt from disk at
            # startup. Without the marker the ``/start`` endpoint's
            # "already running" guard reads the status alone and
            # answers 409 forever, so a plan whose backend was killed
            # mid-round could never be started again.
            #
            # The marker is in-memory only: it is never persisted, and
            # the start handler drops it as soon as the round it
            # authorised owns a live thread — from then on the thread
            # itself is the guard.
            "recovered": True,
        }
        if shutdown_interrupted:
            # The requeue above ran before this entry existed, so the
            # helper had no entry to mark. The marker is set here, on
            # the one construction the recovery has always had: it says
            # "this round was resumed after the server went down", which
            # is not the same thing as "this round was recovered from
            # disk because it crashed".
            _server._verification_legacy_state[plan_dir.name]["resumed_from_shutdown"] = True
        _server.logger.info(
            "Recovered verification runtime state for plan %s (round=%s, status=%s)",
            plan_dir.name, data.get("verification_round"), data.get("verification_status"),
        )


# ---------------------------------------------------------------------------
# Divergent verification verdicts (2026-11-11)
# ---------------------------------------------------------------------------
#
# A verification round can reach its verdict and still leave the plan's own
# row saying ``running``:
#
#   * the auto-loop stamps the round's verdict into the in-memory
#     ``_verification_state`` (``verification_status =
#     "verification_failed"``) while the plan's ``plan_verification`` row
#     keeps the ``running`` value stamped at round start;
#   * the watchdog's death mark writes its side-channel snapshot
#     (``.verification_runtime.json``) and the process dies before the
#     terminal write lands.
#
# Either way the two disagree — and the disagreement is SILENT.  The
# watchdog's detection ladder only inspects plans whose memory says
# ``running``, so it never revisits the plan; the startup sweep only
# converges rows whose ``verification_status`` is ALREADY terminal, so it
# never converges this one either.  The plan hangs at "verifying" for
# ever, and nothing in the log says why.
#
# The reconciliation below closes the gap.  It writes the terminal state
# the round ALREADY decided on, and nothing else: no death sequence, no
# orphan kill, no zombie mark, no lease touch.  A round that reached a
# verdict owns none of those — they belong to a round that was judged
# DEAD, and this one was not.

#: The ``verification_status`` values that mean a round has already
#: reached a verdict, whatever the plan's own row says.
#:
#: ``verification_failed`` is the orchestrator's own spelling for a
#: failed round (see ``backend/verification/orchestrator.py``), and
#: ``failed`` is the spelling the watchdog's death mark writes.  Both
#: mean the same thing: the round is over, and the plan's row is the
#: only thing that does not know it yet.
_VERIFICATION_DIVERGENT_MEMORY_STATUSES = frozenset(
    {"verification_failed", "failed"}
)

#: The reason a round that recorded none gets.  An empty reason would
#: write an empty ``stop_reason`` into the row and leave the operator
#: with nothing to go on; this names what the write was.
_DIVERGENT_FALLBACK_STOP_REASON = "verification_round_verdict_unrecorded"


def _read_plan_verification_status(plan_id: str) -> Optional[str]:
    """The plan's own ``plan_verification.verification_status``, as it is
    on disk right now.

    ``None`` means "there is no row, or the row could not be read" — the
    caller must then treat the plan's verdict as UNKNOWN and leave the
    plan alone rather than guess at it.

    Deliberately NO ``migrate()`` here, for the same reason
    :func:`_reconcile_orphaned_verification_stages` does not migrate: a
    reader must not upgrade a legacy / hand-rolled schema it happens to
    open.  A table that is not there raises, and the raise is swallowed
    into ``None``.
    """
    row = _read_plan_verification_row(plan_id)
    if row is None:
        return None
    return row.get("verification_status")


def _read_plan_verification_row(
    plan_id: str,
) -> Optional[Dict[str, Any]]:
    """The plan's own ``plan_verification`` row: its status and its round.

    ``None`` means "there is no row, or the row could not be read" — the
    caller must then treat the plan's verdict as UNKNOWN and leave the
    plan alone rather than guess at it.

    Deliberately NO ``migrate()`` here, for the same reason
    :func:`_reconcile_orphaned_verification_stages` does not migrate: a
    reader must not upgrade a legacy / hand-rolled schema it happens to
    open.  A table that is not there raises, and the raise is swallowed
    into ``None``.
    """
    try:
        db_path = Path(_server._state_db_path())
    except Exception:  # noqa: BLE001 — an unreadable path is "no answer"
        return None
    if not db_path.exists():
        return None
    conn = None
    try:
        from state_machine.db.connection import open as open_db
        conn = open_db(db_path)
        row = conn.execute(
            "SELECT verification_status, round FROM plan_verification "
            "WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
    except Exception:  # noqa: BLE001 — a failed read is "no answer"
        _server.logger.exception(
            "[verification_divergence] the plan's verification row could "
            "not be read plan=%s", plan_id,
        )
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    if row is None:
        return None
    return {"verification_status": row[0], "round": row[1]}


def _read_plan_current_phase(plan_id: str) -> Optional[str]:
    """The plan's own ``plan_routing.current_phase``, as it is on disk.

    ``None`` means "there is no row, or the row could not be read" —
    the caller must then treat the plan's phase as UNKNOWN and leave
    the plan's own gates in charge rather than guess at it.

    Deliberately NO ``migrate()`` here, for the same reason
    :func:`_read_plan_verification_row` does not migrate: a reader must
    not upgrade a legacy / hand-rolled schema it happens to open.  A
    table that is not there raises, and the raise is swallowed into
    ``None``.

    The read path is the one the startup sweep already uses
    (:func:`_reconcile_orphaned_verification_stages`): the same table,
    the same column, the same no-migrate rule.
    """
    try:
        db_path = Path(_server._state_db_path())
    except Exception:  # noqa: BLE001 — an unreadable path is "no answer"
        return None
    if not db_path.exists():
        return None
    conn = None
    try:
        from state_machine.db.connection import open as open_db
        conn = open_db(db_path)
        row = conn.execute(
            "SELECT current_phase FROM plan_routing WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
    except Exception:  # noqa: BLE001 — a failed read is "no answer"
        _server.logger.exception(
            "[verification_divergence] the plan's current phase could not be "
            "read plan=%s", plan_id,
        )
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    if row is None:
        return None
    return row[0]


def _read_plan_applied_cursor(plan_id: str) -> Optional[int]:
    """The plan's own ``plan_routing.last_applied_seq``, as it is on disk.

    The cursor is where the plan's facts had reached when the last
    ending landed.  It is what a **restarted** backend resumes the fact
    pump from: without it, a round that starts after a restart re-applies
    every fact the plan has already applied, and a verdict applied twice
    is a verdict written twice.

    This is the ONE reader of that cursor on the routing side: every
    caller that needs to know where the facts got to comes through here,
    so there is one spelling of the query and one spelling of "unknown".

    ``None`` means **unknown** — the row is not there, the table is not
    there, the value is NULL or is not a number, the database is not
    there, or the read raised.  It is NOT ``0``: ``0`` is a REAL cursor
    (the plan has not applied a single fact yet), and the two mean
    opposite things.

    Why a failed read may not be folded into ``0``:

    :func:`state_authority.finish_stage` treats a sequence number that
    is not greater than the stored cursor as a **replay** — it returns
    ``ok`` and writes NOTHING, not even the phase's ending (the guard
    is ``state_authority.py``: ``if seq is not None and int(seq) <=
    last_applied_seq``).  A caller that folded "unknown" into ``0``
    would believe no fact had been applied, offer a sequence number the
    plan has ALREADY applied, and have the whole ending swallowed by
    that guard — silently, with a successful answer.  So unknown stays
    unknown, and the caller leaves the ending's sequence number out
    rather than guess one.

    Deliberately NO ``migrate()`` here, for the same reason
    :func:`_read_plan_current_phase` does not migrate: a reader must
    not upgrade a legacy / hand-rolled schema it happens to open.  A
    table that is not there raises, and the raise is swallowed into
    ``None``.
    """
    try:
        db_path = Path(_server._state_db_path())
    except Exception:  # noqa: BLE001 — an unreadable path is "no answer"
        return None
    if not db_path.exists():
        return None
    conn = None
    try:
        from state_machine.db.connection import open as open_db
        conn = open_db(db_path)
        row = conn.execute(
            "SELECT last_applied_seq FROM plan_routing WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
    except Exception:  # noqa: BLE001 — a failed read is "no answer"
        _server.logger.exception(
            "[verification_cursor] the plan's applied cursor could not be "
            "read plan=%s", plan_id,
        )
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    if row is None:
        return None
    value = row[0]
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _read_runtime_snapshot_file(
    plan_id: str,
) -> Optional[Dict[str, Any]]:
    """The verdict the last round wrote down, as it survived a restart.

    This is the side-channel snapshot the failed-round mark writes
    (:func:`_mark_verification_failed_dead`), kept at
    ``plans/{id}/.verification_runtime.json``.  It is the only trace a
    round that died between its mark and its terminal write leaves
    behind, which is exactly the shape this reconciliation exists for.

    ``None`` means "no snapshot": the file is missing, unreadable or
    unparseable.
    """
    try:
        plan_dir = _server._plan_dir(plan_id)
        path = plan_dir / ".verification_runtime.json"
        if path.exists():
            with open(path, "r", encoding="utf-8") as handle:
                loaded = json.load(handle)
            if isinstance(loaded, dict):
                return loaded
    except Exception:  # noqa: BLE001 — an unreadable snapshot is "none"
        _server.logger.exception(
            "[verification_divergence] the runtime snapshot could not be "
            "read plan=%s", plan_id,
        )
    return None


def _divergent_stop_reason(snapshot: Dict[str, Any]) -> str:
    """The reason the round recorded, or a named placeholder."""
    for key in ("stop_reason", "verification_stop_reason"):
        value = snapshot.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return _DIVERGENT_FALLBACK_STOP_REASON


def _snapshot_belongs_to_an_earlier_round(
    snapshot: Dict[str, Any], row: Optional[Dict[str, Any]],
) -> bool:
    """True iff the snapshot was written by a round the plan has left.

    The side-channel snapshot is NOT cleared when a new round starts —
    it is the last verdict the plan ever wrote down, and it stays on
    disk.  So a snapshot from round 1 next to a row that says "round 2
    is running" is not a divergence: it is an old verdict, and closing
    the plan on it would fail a round that has only just begun.

    The round NUMBER is what tells them apart: the snapshot carries the
    round it belonged to, and the row carries the round that is live.
    A snapshot without a round number cannot be placed, and is left to
    the other gates.
    """
    if not row:
        return False
    snapshot_round = snapshot.get("verification_round")
    row_round = row.get("round")
    if not isinstance(snapshot_round, int) or not isinstance(row_round, int):
        return False
    return snapshot_round < row_round


def _divergence_thread_is_gone(state: Optional[Dict[str, Any]]) -> bool:
    """True iff the round's own thread is not running any more.

    A missing thread counts as "not running" (a recovered entry never
    had one).  A thread that cannot answer is treated as ALIVE — the
    conservative direction: a round we cannot see may still be working,
    and closing the plan under it is the worse mistake.
    """
    if not state:
        return True
    thread = state.get("thread")
    if thread is None:
        return True
    try:
        return not thread.is_alive()
    except AttributeError:
        return False


def _divergence_gates_pass(
    plan_id: str, state: Optional[Dict[str, Any]],
) -> bool:
    """The gates every divergence convergence has to pass.

    Four of them, and each one stands for a way the plan could still be
    alive:

    * the round's own thread must be gone — a live thread means the
      round is still working, and it owns the plan until it says
      otherwise;
    * no background execution may be outstanding for the plan.
      ``_plan_execution_in_flight`` is the ONE answer in the process to
      that question (the hand-off criterion the detection ladder already
      uses), and a repair execution in flight owns the plan right now;
    * the plan's own row must still say ``running``.  A row that already
      carries a terminal verdict must not be written again: the write
      would fire a SECOND ``plan_closed`` for a plan that is already
      closed;
    * the plan's own PHASE must not say that the chain is legally
      continuing.  ``verification_repairing`` is the user-gated pause
      between rounds: the round finished, its repair tasks wait for the
      user, and the plan is mid-way through its chain — so the first
      three gates are ALL true for it (no next round has started, hence
      no thread and no background execution, and the previous round's
      ``running`` row is exactly what is on disk).  Converging such a
      plan writes off a plan that is still going.

      ``queued`` is the other one (2026-12-27).  A plan in the queue is
      a plan whose round the server's shutdown interrupted and whose
      recovery put it back in the queue: its row still says ``running``
      (the requeue deliberately leaves the round's own record alone),
      its thread is gone and nothing of it is executing — so the first
      three gates all pass — and the verdict that "converging" it would
      write is REFUSED by the very same shutdown evidence that put it
      in the queue.  The refusal requeues it again, the row still says
      ``running`` the next tick, and the whole thing repeats every 30
      seconds: an empty loop that converges nothing and writes nothing.
      A plan that is waiting in the queue has no verdict to converge —
      the queue owns it now.

    The phase is read LAST on purpose: a candidate the first three
    gates already rejected must not cost an extra database read, and the
    existing negative controls have to keep behaving exactly as they
    did before this gate existed.

    The phase is NORMALIZED before it is compared — a row written
    before 2026-10-22 still carries the historical value
    ``verification_rerunning``, which the read path maps onto
    ``verification_repairing`` (see
    :func:`plan_state.normalize_phase`).  Comparing against the literal
    string would miss it and close a legally continuing plan.
    """
    if not _divergence_thread_is_gone(state):
        return False
    try:
        in_flight = bool(_server._plan_execution_in_flight(plan_id))
    except Exception:  # noqa: BLE001 — a failed read is not "in flight"
        in_flight = False
        _server.logger.exception(
            "[verification_divergence] the in-flight execution record could "
            "not be read — treating the plan as free plan=%s", plan_id,
        )
    if in_flight:
        return False
    if _read_plan_verification_status(plan_id) != "running":
        return False
    try:
        phase = _read_plan_current_phase(plan_id)
    except Exception:  # noqa: BLE001 — a failed read is not "continuing"
        phase = None
        _server.logger.exception(
            "[verification_divergence] the plan's current phase could not be "
            "read — treating the plan as not repairing plan=%s", plan_id,
        )
    if phase is not None and plan_state.normalize_phase(phase) in (
        "verification_repairing",
        "queued",
    ):
        return False
    return True


def _reconcile_divergent_verdict(
    plan_id: str, state: Dict[str, Any],
) -> bool:
    """Converge a plan whose round has a verdict and whose row does not.

    Returns True when the plan was converged (one terminal write), False
    when it was left alone.

    The write is the verdict the round already decided on, with the
    reason the round recorded.  It is NOT a death: the round finished,
    so there is nothing to kill, no lease to take and no round to
    invalidate — and saying otherwise would take the plan's processes
    and its lease away from a round that had already let go of them.
    """
    if state.get("verification_status") not in (
        _VERIFICATION_DIVERGENT_MEMORY_STATUSES
    ):
        return False
    if not _divergence_gates_pass(plan_id, state):
        return False
    reason = _divergent_stop_reason(state)
    _server.logger.warning(
        "[verification_divergence] plan=%s status=%s — the round's verdict "
        "never reached the row; converging to failed reason=%s",
        plan_id, state.get("verification_status"), reason,
    )
    try:
        _server._persist_verification_terminal(
            plan_id, "failed", reason, chain_ending=True,
        )
    except Exception:  # noqa: BLE001 — a failed write is retried next tick
        _server.logger.exception(
            "[verification_divergence] the terminal write failed plan=%s",
            plan_id,
        )
        return False
    # The plan's own memory settles on the terminal verdict: a divergent
    # memory is exactly what kept the watchdog from ever looking at the
    # plan again.
    state["verification_status"] = "failed"
    state["stop_reason"] = reason
    return True


def _reconcile_divergent_at_startup(plan_id: str) -> bool:
    """Converge a plan whose round left a verdict behind on disk.

    The startup sweep converges rows whose ``verification_status`` is
    ALREADY terminal.  A row that says ``running`` while the round's own
    snapshot says otherwise is the shape this handles: the round reached
    its verdict, the row never heard about it, and the restart took the
    round's memory with it.  Without this the plan is invisible to both
    the watchdog (no in-memory entry) and the sweep (no terminal row) —
    it hangs at "verifying" for ever.

    Returns True when the plan was converged, False when it was left
    alone.

    Two places can hold the round's verdict, and both are read here —
    the first one that carries a verdict wins:

    * ``plans/{id}/.verification_runtime.json`` — the side-channel
      snapshot the failed-round mark writes.  It is the decisive one:
      it is the only trace a round that died between its mark and its
      terminal write leaves behind, which is exactly the shape this
      reconciliation exists for.
    * the state machine's own runtime record, read through
      :func:`_load_verification_runtime_state` — the same reader the
      startup recovery uses.  Its ``verification_status`` is the ROW's
      own status, so on its own it can never carry a verdict the row
      lacks; it is read so that both readers see the same runtime
      state, and so that a runtime record which one day does carry a
      verdict is picked up without another change here.
    """
    snapshot = _read_runtime_snapshot_file(plan_id)
    if not isinstance(snapshot, dict):
        try:
            record = _server._load_verification_runtime_state(plan_id)
        except Exception:  # noqa: BLE001 — an unreadable record is "none"
            _server.logger.exception(
                "[startup_reconcile] the runtime record could not be read "
                "plan=%s", plan_id,
            )
            record = None
        if not isinstance(record, dict):
            return False
        snapshot = record
    if snapshot.get("verification_status") not in (
        _VERIFICATION_DIVERGENT_MEMORY_STATUSES
    ):
        return False
    if snapshot.get("verification_status") not in (
        _VERIFICATION_DIVERGENT_MEMORY_STATUSES
    ):
        return False
    row = _read_plan_verification_row(plan_id)
    if _snapshot_belongs_to_an_earlier_round(snapshot, row):
        # The snapshot is an OLD round's verdict: the plan has moved on
        # since, and the row says the current round is running.  Closing
        # the plan on the old verdict would fail a round that has only
        # just begun.
        return False
    state = _server._legacy_round_record(plan_id)
    if not _divergence_gates_pass(plan_id, state):
        return False
    reason = _divergent_stop_reason(snapshot)
    _server.logger.warning(
        "[startup_reconcile] plan=%s stranded at the verification stage "
        "with a recorded verdict=%s — converging to failed reason=%s",
        plan_id, snapshot.get("verification_status"), reason,
    )
    try:
        _server._persist_verification_terminal(
            plan_id, "failed", reason, chain_ending=True,
        )
    except Exception:  # noqa: BLE001 — a failed write is not a convergence
        _server.logger.exception(
            "[startup_reconcile] the terminal write failed plan=%s", plan_id,
        )
        return False
    # Drop any in-memory entry recovered from the runtime state file so
    # /status cannot report "running" for a plan whose chain has ended.
    _server._verification_legacy_state.pop(plan_id, None)
    return True


def _reconcile_orphaned_verification_stages() -> None:
    """CAS routing rows stranded at ``verification_running`` whose
    ``plan_verification`` row is already terminal (2026-09-13 飞书卡片
    split-brain fix).

    Root cause: :func:`_lazy_check_verification` only inspects plans
    present in the in-memory ``_verification_state`` dict.  A plan
    whose verification thread died *across a server restart* leaves
    ``plan_routing.current_phase = 'verification_running'`` on disk with
    ``plan_verification.verification_status`` already terminal.  The
    in-memory dict is empty for it after the restart, so the watchdog
    can never see it again — and every notifier startup sweep
    (``plan_dir_resolver.list_active_plan_ids``) keeps re-pushing the
    plan's failed card (the "卡片一直处于失败状态" report).

    The reconciliation runs once at startup, right after
    :func:`_recover_verification_states`: for every routing row still
    at ``verification_running`` whose
    verification row is terminal (``passed`` / ``failed`` /
    ``loop_stopped``), re-emit :func:`_persist_verification_terminal`
    with ``chain_ending=True``.  That helper is idempotent by
    construction — its step-2 CAS no-ops once the stage has left the
    verification set, and step 1 re-records the same terminal status.

    ``verification_repairing`` is deliberately NOT swept *in general*:
    it is a user-gated pause between rounds, where a terminal
    ``verification_status`` from the *previous* round is expected,
    not orphaned.  The ONE exception (2026-09-14)
    is a dead-ended repairing row — ``verification_stop_reason ==
    'no_repair_tasks'`` — where the repair list is empty and the
    user gate has nothing to confirm.  Those rows are disambiguated
    exactly like the runtime dead end: unfinished execution tasks →
    roll back to ``ready`` (operator resumes explicitly);
    otherwise → chain-ending terminal.  Without this, a plan that
    dead-ended before this fix shipped strands on
    ``verification_repairing`` forever (the 2026-09-04 plan parked
    there with an empty repair list).
    """
    db_path = Path(_server._state_db_path())
    if not db_path.exists():
        return
    from state_machine.db.connection import open as open_db

    try:
        conn = open_db(db_path)
    except Exception as exc:
        _server.logger.warning("[startup_reconcile] open state.db failed: %s", exc)
        return
    try:
        # Deliberately NO ``migrate()`` here: the reconciler must not
        # upgrade a legacy / hand-rolled schema it happens to open
        # (test fixtures and older installs create plan_routing
        # without the workflow-state column — migrating it in place
        # would add NOT NULL columns and break their inserts; red at
        # tests/test_state_from_db.py 2026-09-14).  If the columns /
        # tables the sweep needs are absent, there is simply nothing
        # to reconcile.
        #
        # 2026-09-17 (schema v5): the probe is ``current_phase``, the
        # surviving workflow-state column. Both a v4 database (which
        # has ``stage`` AND ``current_phase``) and a v5 one pass it,
        # which is what we want — the sweep reads ``current_phase``,
        # and ``stage``'s presence or absence is irrelevant to it.
        routing_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(plan_routing)")
        }
        if "current_phase" not in routing_cols:
            return
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        if "plan_verification" not in tables:
            return
        rows = conn.execute(
            "SELECT r.plan_id, v.verification_status, "
            "       v.verification_stop_reason "
            "FROM plan_routing r "
            "JOIN plan_verification v ON v.plan_id = r.plan_id "
            # 2026-10-22: ``verification_rerunning`` left the phase
            # vocabulary (it was a dead state). A row that still holds
            # that historical value reads as ``verification_repairing``
            # — the user-gated phase, which this sweep deliberately
            # does NOT touch.
            "WHERE r.current_phase IN ('verification_running')"
        ).fetchall()
        # Dead-ended user-gated rows: verification_repairing with a
        # no_repair_tasks stop reason has an empty repair list and no
        # confirmation to wait for.
        #
        # 2026-09-14 (live-data correction): the stop reason is NOT
        # reliably in the ``verification_stop_reason`` column — an
        # earlier plan's row has it NULL and carries
        # ``no_repair_tasks`` only inside the ``results`` JSON payload
        # (``{"status": "failed", "stop_reason": "no_repair_tasks",
        # "recorded_by": "_persist_verification_terminal"}``), which is
        # also what the /status endpoint surfaces.  Select the
        # candidates and resolve the reason in Python so the sweep
        # matches the real on-disk shape instead of only the tidy one.
        _verif_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(plan_verification)")
        }
        _has_results_col = "results" in _verif_cols
        _dead_select = (
            "SELECT r.plan_id, v.verification_status, "
            "       v.verification_stop_reason, v.results "
            if _has_results_col
            else "SELECT r.plan_id, v.verification_status, "
                 "       v.verification_stop_reason, NULL "
        )
        dead_rows = conn.execute(
            _dead_select
            + "FROM plan_routing r "
            "JOIN plan_verification v ON v.plan_id = r.plan_id "
            "WHERE r.current_phase = 'verification_repairing'"
        ).fetchall()
        # A repairing row is only dead-ended when nothing is queued for
        # the user to confirm: any pending / in-progress repair task
        # means the gate is doing its job and must be left alone.  The
        # repair-task predicate mirrors ``_get_pending_repair_tasks`` —
        # the canonical ``task_group`` prefix plus both id formats
        # (legacy ``RP-<n>`` and post-v9 ``R<round>-<i>``) — and adds
        # ``in_progress`` so a repair actually being executed by a
        # surviving executor subprocess also keeps the gate intact.
        dead_plan_ids = {r[0] for r in dead_rows}
        pending_repair_plans: set = set()
        if dead_plan_ids and "plan_tasks" in tables:
            pending_repair_plans = {
                row[0]
                for row in conn.execute(
                    "SELECT DISTINCT plan_id FROM plan_tasks "
                    "WHERE status IN ('pending', 'in_progress') "
                    "  AND (task_group LIKE 'repair%' "
                    "       OR task_id LIKE 'RP-%' "
                    "       OR task_id GLOB 'R[0-9]*')"
                )
            }
    except Exception as exc:
        _server.logger.warning("[startup_reconcile] sweep query failed: %s", exc)
        return
    finally:
        try:
            conn.close()
        except Exception:
            pass

    for plan_id, v_status, v_reason, v_results in dead_rows:
        if v_status not in {"failed", "loop_stopped"}:
            continue
        # Resolve the stop reason: the dedicated column first, then the
        # ``results`` JSON payload (the shape the live dashboard reads).
        reason = v_reason
        if not reason and v_results:
            try:
                reason = (json.loads(v_results) or {}).get("stop_reason")
            except (TypeError, ValueError):
                reason = None
        if reason != "no_repair_tasks":
            continue
        if plan_id in pending_repair_plans:
            # Something IS queued for the user to confirm — leave the
            # gate alone.
            continue
        _server.logger.warning(
            "[startup_reconcile] plan=%s dead-ended at "
            "verification_repairing (stop_reason=%s) — disambiguating",
            plan_id, reason,
        )
        _dead_end_terminal(plan_id, reason)
        _server._verification_legacy_state.pop(plan_id, None)

    for plan_id, v_status, v_reason in rows:
        if v_status not in {"passed", "failed", "loop_stopped"}:
            if v_status == "running" and _reconcile_divergent_at_startup(
                plan_id,
            ):
                # The round's verdict WAS decided and only the row missed
                # it — the convergence above closed the gap.
                continue
            # Genuinely still running — leave it to the watchdog.
            continue
        reason = v_reason or "startup_reconciliation_orphaned_stage"
        _server.logger.warning(
            "[startup_reconcile] plan=%s stranded at verification stage "
            "with terminal verification_status=%s stop_reason=%s — "
            "re-emitting terminal persistence",
            plan_id, v_status, reason,
        )
        _server._persist_verification_terminal(plan_id, v_status, reason, chain_ending=True)
        # Drop any in-memory entry recovered from the legacy runtime
        # state file so /status cannot report "running" for a plan
        # whose chain has already ended.
        _server._verification_legacy_state.pop(plan_id, None)


#: How many task ids one ``[task_sweep]`` warning line names before it
#: truncates. A plan with a wide fan-out of simultaneously interrupted
#: tasks would otherwise turn a single warning into an unbounded line.
_TASK_SWEEP_LOG_ID_LIMIT = 10


def _reap_orphaned_in_progress_tasks(plan_id: str) -> int:
    """Return a dead plan's orphaned ``in_progress`` tasks to ``pending``.

    Who owns an ``in_progress`` row: the executor subprocess writes it
    right before it dispatches a task. The caller has already
    established that precisely that process is gone — either from the
    boot-time liveness probe in ``_recover_execution_states`` or from
    the runtime watchdog's ``_lazy_check_execution``. So every
    ``status='in_progress'`` row still standing for this plan is
    residue from a run that no longer has an owner.

    Nothing reclaims that residue on its own: no later pass revisits
    ``plan_tasks``, and the progress surfaces read the row directly, so
    the plan keeps reporting "currently running ``<task>``" for as
    long as the row stands, with no process executing anything behind
    it.

    Why ``pending`` rather than ``failed``: the two are the same thing
    to the scheduler. ``agent._TERMINAL_TASK_STATUSES`` excludes only
    ``completed`` / ``failed`` / ``skipped`` / ``superseded``, and
    keeps ``in_progress`` in the DAG as a crash-recovery point — so
    ``_load_tasks`` treats ``pending`` and ``in_progress`` alike and
    this transition changes no scheduling behaviour at all. The only
    thing that changes is whether the plan still claims to be running
    a task.

    ``failed`` would be the opposite of what happened. The task was
    interrupted, never judged, and ``failed`` is terminal: it
    permanently blocks every downstream task on a verdict nothing ever
    reached.

    Only ``in_progress`` rows are touched. Terminal rows
    (``completed`` / ``failed`` / ``skipped`` / ``superseded``) carry
    real verdicts and rows already ``pending`` have nothing to reclaim;
    both are left exactly as they are.

    Idempotent: a second call finds no ``in_progress`` rows and is a
    no-op.

    Never raises. This is the cleanup half of a crash-recovery funnel,
    and a funnel that cannot fail must not be handed a way to fail —
    the caller still owes the remaining recovery side effects.
    Connection handling mirrors ``_get_pending_repair_tasks``: opened,
    migrated, and closed on every path.
    """
    orphans: List[str] = []
    try:
        from state_machine.db.connection import open as open_db
        from state_machine.db.schema import migrate
        from state_machine.repositories.plan_task_repository import (
            PlanTaskRepository,
        )

        conn = open_db(_server._state_db_path())
        try:
            migrate(conn)
            repo = PlanTaskRepository(conn)
            orphans = sorted(
                task_id
                for task_id, entry in repo.load_all(plan_id).items()
                if (entry or {}).get("status") == "in_progress"
            )
            for task_id in orphans:
                repo.update_task(plan_id, task_id, {"status": "pending"})
        finally:
            conn.close()
    except Exception:
        # A plan whose state DB is unreadable, or one carrying a task
        # id this repository rejects, must not stop the rest of
        # recovery. Whatever was not reaped stays for the next pass.
        _server.logger.warning(
            "[task_sweep] plan=%s orphaned in_progress task sweep failed",
            plan_id, exc_info=True,
        )
        return 0

    if not orphans:
        return 0
    listed = ", ".join(orphans[:_TASK_SWEEP_LOG_ID_LIMIT])
    if len(orphans) > _TASK_SWEEP_LOG_ID_LIMIT:
        listed += f", +{len(orphans) - _TASK_SWEEP_LOG_ID_LIMIT} more"
    _server.logger.warning(
        "[task_sweep] plan=%s reaped %d orphaned in_progress task(s): %s",
        plan_id, len(orphans), listed,
    )
    return len(orphans)


#: The verification-loop statuses that mean "the loop still owns this
#: plan" — the crash adjudication must not stamp a terminal workflow
#: phase over them.
#:
#: ``pending`` / ``running`` are the obvious ones: a round is queued or
#: in flight.  ``loop_stopped`` belongs here because it is a verdict
#: about the *round*, not about the *plan*: the loop reached its stop
#: reason (max rounds reached, the same failure again, …) and the plan
#: still has the repair queue and the operator's next move in front of
#: it.  What the gate asks is not "did the round reach a verdict" but
#: "is there still a verification loop this plan belongs to" — and a
#: stopped loop still is.
_DEAD_PHASE_OPEN_VERIFICATION_STATUSES = frozenset(
    {"pending", "running", "loop_stopped"}
)

#: The verification-loop statuses that mean the loop reached its
#: verdict.  Only these let the crash adjudication stamp the workflow's
#: terminal phase: there is nothing left for the plan to wait for, so
#: the crash verdict is the only verdict the plan is left with.
_DEAD_PHASE_CLOSED_VERIFICATION_STATUSES = frozenset({"passed", "failed"})


def _read_verification_row_for_dead_phase(
    plan_id: str,
) -> Tuple[str, Optional[str]]:
    """The plan's own ``plan_verification`` row, for the crash gate.

    Returns a ``(verdict, status)`` pair:

    * ``("absent", None)`` — the plan has no verification row at all;
    * ``("known", status)`` — the row was read; ``status`` is its
      ``verification_status`` (possibly ``None`` when the column is
      empty);
    * ``("unreadable", None)`` — the row could not be read.

    The three are kept apart on purpose.  A reader that answers
    ``None`` for both "no row" and "cannot read" makes the caller
    guess, and the two mean opposite things here: "no row" says this
    plan never ran a verification loop (the crash verdict stands),
    while "cannot read" says we do not know — and an unknown must
    never be turned into a verdict.

    Read through the repository (the same way
    :func:`_release_unverified_round` writes) rather than through raw
    SQL, so the row shape — and the status spelling — is the
    repository's.
    """
    conn = None
    try:
        from state_machine.db.connection import open as _open_db
        from state_machine.db.schema import migrate as _migrate
        from state_machine.repositories.verification_repository import (
            VerificationRepository as _VerifRepo,
        )

        conn = _open_db(_server._state_db_path())
        _migrate(conn)
        row = _VerifRepo(conn).current(plan_id)
    except Exception:  # noqa: BLE001 — a failed read is "no answer"
        return ("unreadable", None)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001 — a closed handle is a closed handle
                pass
    if row is None:
        return ("absent", None)
    return ("known", row.get("verification_status"))


def _dead_phase_may_be_stamped(plan_id: str) -> bool:
    """May the crash adjudication stamp the workflow's terminal phase?

    The death of an executor is a verdict about the *execution*.  It is
    not automatically a verdict about the *plan*: a plan whose
    verification loop is still open has not concluded anything, and
    writing ``failed`` over it parks the plan in a terminal phase that
    nothing picks up again — the loop is still running, and the plan
    says it is over.

    So the phase write is ANDed with this gate:

    * no verification row — the plan never ran a verification loop, so
      the crash verdict is the only verdict there is: stamp it;
    * ``passed`` / ``failed`` — the loop reached its verdict: stamp it;
    * ``pending`` / ``running`` / ``loop_stopped`` — the loop is still
      open: keep the phase the plan has, and say so in the log;
    * a row that cannot be read, or a status outside the vocabulary —
      UNKNOWN: keep the phase and say so.  An unknown is not a verdict,
      and neither the old value nor an old conclusion may stand in for
      one.
    """
    verdict, status = _read_verification_row_for_dead_phase(plan_id)
    if verdict == "absent":
        return True
    if verdict == "unreadable":
        _server.logger.warning(
            "[watchdog] plan=%s the verification row could not be read — "
            "the crash verdict does not stamp the terminal phase (the "
            "verification state is unknown, and an unknown is not a "
            "verdict)",
            plan_id,
        )
        return False
    normalized = "" if status is None else str(status).strip()
    if normalized in _DEAD_PHASE_CLOSED_VERIFICATION_STATUSES:
        return True
    if normalized in _DEAD_PHASE_OPEN_VERIFICATION_STATUSES:
        _server.logger.warning(
            "[watchdog] plan=%s verification_status=%s — the verification "
            "loop is still open, so the crash verdict does not stamp the "
            "terminal phase 'failed'",
            plan_id, normalized,
        )
        return False
    _server.logger.warning(
        "[watchdog] plan=%s verification_status=%r is not a known "
        "verification status — the crash verdict does not stamp the "
        "terminal phase (the verification state is unknown, and an "
        "unknown is not a verdict)",
        plan_id, status,
    )
    return False


def _mark_failed_dead(plan_id: str) -> None:
    """Mark an execution as failed because its process is gone.

    Idempotent: only acts if status is still 'running'; only transitions
    plan_state when the current phase is not already terminal. Once the
    idempotency gate has admitted this call, the owning process is
    known to be gone, so the plan's orphaned ``in_progress`` task rows
    are handed back to the scheduler too (see
    :func:`_reap_orphaned_in_progress_tasks`).

    The terminal phase write is ANDed with a second gate: the plan's
    own verification row decides whether the workflow phase may be
    stamped at all (see :func:`_dead_phase_may_be_stamped`).  A plan
    whose verification loop is still open keeps the phase it has — the
    crash is a verdict about the execution, not about the plan.

    The verdict is written to the row, not only to memory.  The process
    that notices the crash is the next one to go away, and after a
    restart the row is all that is left: a row that carries only
    ``exec_status='failed'`` comes back as a failure with no reason
    (``stop_reason`` NULL), and a row that carries nothing comes back
    as ``running`` — a crash that reads as something else entirely.
    """
    from datetime import datetime
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.execution_repository import (
        ExecutionRepository,
        PlanNotFoundError as ExecPlanNotFoundError,
    )

    if _server._shutdown_interrupted(plan_id):
        # The server is on its way out and this process is one of the
        # ones it is taking down.  A crash verdict here would overwrite
        # the shutdown checkpoint — which says "interrupted", not
        # "broken" — with "failed", and a plan in a terminal phase is
        # never picked up again.  The next boot parks the plan from the
        # checkpoint that is already on disk.
        _server.logger.info(
            "[watchdog] server is shutting down; plan=%s is left for the "
            "restart to park",
            plan_id,
        )
        return

    lock = _server._execution_locks.setdefault(plan_id, threading.Lock())
    with lock:
        state = _server._execution_state.get(plan_id)
        if not state or state.get("status") != "running":
            return
        state["status"] = "failed"
        state["stop_reason"] = "process_died_unexpectedly"
        state["ended_at"] = datetime.now().isoformat()
        # The premise of this whole function is that the executor is
        # gone.  A pid left in the in-memory state belongs to a dead
        # process, and every "is this execution alive?" reader believes
        # a pid means alive — the same ghost the row-level
        # terminal-status rule forbids (accident B, 2026-10-23).
        state["pid"] = None

    try:
        persist_conn = open_db(_server._state_db_path())
        try:
            migrate(persist_conn)
            # The whole verdict goes to the row: the status, the reason
            # and the (now meaningless) pid.  ``update_status`` alone
            # wrote the status and left ``stop_reason`` NULL, so the
            # restart that follows this crash read back "failed, and
            # nobody knows why" — the crash had lost the one field
            # that distinguishes it from any other failure.
            ExecutionRepository(persist_conn).update_fields(
                plan_id,
                exec_status="failed",
                stop_reason="process_died_unexpectedly",
                # The executor is gone; a pid left on a row that says
                # ``failed`` reads as a live execution to every reader.
                exec_pid=None,
            )
        finally:
            persist_conn.close()
    except ExecPlanNotFoundError:
        pass

    # Past this point the idempotency gate has already admitted the
    # call, so the owner is gone and its ``in_progress`` rows are
    # residue. Reap them before the terminal phase write so the plan
    # stops claiming a current task even if the phase write fails.
    _reap_orphaned_in_progress_tasks(plan_id)

    plan_dir = _server._plan_dir(plan_id)
    if plan_dir.exists():
        ps = None
        current_phase = None
        try:
            ps = _server.PlanState(plan_dir)
            current_phase = ps.get_current_phase()
        except Exception:
            pass
        if ps is not None and current_phase not in _server._TERMINAL_PHASES:
            # 2026-11-15 (VP-030): the phase write is ANDed with the
            # verification gate.  A dead executor is a verdict about the
            # execution; a plan whose verification loop is still open has
            # concluded nothing, so the crash verdict must not stamp a
            # terminal phase over it.  The gate is called OUTSIDE the
            # blanket ``except`` on purpose: its warning about an
            # unreadable (unknown) verification row has to be visible,
            # not swallowed by the recovery path.
            if _dead_phase_may_be_stamped(plan_id):
                try:
                    # Recovery context: override normal transition rules.
                    # A plan may be in 'ready' if the server crashed between
                    # writing execution.json and transitioning to 'executing'.
                    ps.force_set_phase("failed")
                except Exception:
                    pass


def _legacy_round_record(plan_id: str) -> Optional[dict]:
    """The legacy in-process round's own record — where it lives.

    The legacy record lives in the **legacy table**: the handle table
    holds handle records and nothing else, and a round's facts are not
    handle fields.

    A record in the handle table that carries **no process** is not a
    handle record, though — it is a legacy record that landed in the
    wrong table (an older writer, a restored process, a caller that
    still files the round where the round used to live).  The ladder
    still has to be able to read it: a round nobody watches is a round
    nobody can conclude, and a conclusion nobody can write down is a
    round that hangs on for ever.

    A handle record — one with a process — is never returned here: it
    has no status, no round and no thread, and the delegated path
    answers for it with the process.

    The ladder itself lives in :mod:`server`, next to the two tables it
    walks — one implementation, so the readers cannot drift apart.
    """
    return _server._legacy_round_record(plan_id)


def _mark_verification_failed_dead(
    plan_id: str, stop_reason: Optional[str] = None,
) -> None:
    """Mark a verification as failed, and record WHY it was declared dead.

    Mirrors ``_mark_failed_dead`` but for the verification thread. The
    ``_verification_state`` in-memory dict is updated immediately so
    subsequent /api/verification/{id}/status calls return the real state.
    The plan_state transition is best-effort (the daemon thread may have
    died before the transition could run).

    2026-11-02: ``stop_reason`` is the reason the watchdog ACTUALLY
    fired for.  It used to be hard-wired to
    ``verification_thread_died_unexpectedly``, so a round that was
    declared dead because its log went silent — or because its results
    file went stale — was written down as a *thread* death.  The
    record lied, and the plan's own DB row (``_persist_verification_terminal``
    was handed the real reason) disagreed with it.

    The fallback is the thread-death reason: a caller that passes no
    reason is the thread-death path, and its behaviour must not change.

    2026-11-11: the latch used to demand ``running`` and refuse
    every other in-memory state.  A round whose verdict was already
    in memory (``verification_failed`` — the orchestrator's spelling —
    or ``failed`` — the death mark's own) was therefore never marked:
    the side-channel snapshot was not written and the plan's own row
    stayed at ``running`` for ever, with nothing saying why.  Both
    spellings mean the round is over, so both are accepted now.  A
    state that already carries the death mark's own spelling
    (``failed``) keeps the record it has — the reason that was
    detected is the reason on record — while the side-channel
    snapshot is still written.
    """
    from datetime import datetime

    # A caller that names no reason (or names an empty one) is the
    # thread-death path — keep the reason it has always recorded.
    effective_reason = (
        stop_reason.strip() if isinstance(stop_reason, str) else ""
    ) or "verification_thread_died_unexpectedly"

    lock = _server._verification_locks.setdefault(plan_id, threading.Lock())
    with lock:
        state = _legacy_round_record(plan_id)
        if not state:
            return
        status = state.get("verification_status")
        # 2026-11-11: a memory that already reached a verdict is
        # ACCEPTED here.  The old latch demanded ``running`` and
        # refused everything else, so a round whose verdict was
        # already in memory (``verification_failed`` — the
        # orchestrator's spelling — or ``failed`` — the death mark's
        # own) never got its death terminal state: the side-channel
        # snapshot was not written and the plan's own row stayed at
        # ``running`` for ever.  A round that reached a verdict is
        # finished, not running, and the row is what hangs the plan.
        if status not in ({"running"} | _VERIFICATION_DIVERGENT_MEMORY_STATUSES):
            return
        if status != "failed":
            # ``failed`` is the death mark's OWN spelling: the verdict
            # it wrote is on record already, and rewriting that record
            # would replace the reason that was detected with a later
            # one.  So an already-terminal state is left exactly as it
            # is — only the side-channel snapshot below is written.
            state["verification_status"] = "failed"
            state["stop_reason"] = effective_reason
            state["updated_at"] = datetime.now().isoformat()
            state["ended_at"] = state["updated_at"]
        # 2026-07-19 / 2026-08-25: capture a side-channel snapshot of
        # the in-memory state for persistence. We must write it
        # *outside* this ``with`` block — any helper that re-acquires
        # the same non-reentrant ``_verification_locks[plan_id]``
        # would deadlock if the same thread already held it. The
        # snapshot is taken here so we don't lose the updated
        # ``verification_status``/``stop_reason``/``ended_at`` if the
        # post-lock code raises.
        in_memory_state_snapshot = dict(state)

    # Persist the side-channel snapshot so a server restart (and the
    # next ``POST /api/verification/{id}/start`` call) sees the
    # failure rather than resurrecting the stale "running" verdict.
    plan_dir = _server._plan_dir(plan_id)
    if plan_dir.exists():
        try:
            runtime_path = plan_dir / ".verification_runtime.json"
            runtime_path.write_text(
                json.dumps(in_memory_state_snapshot, default=str),
                encoding="utf-8",
            )
        except Exception:
            _server.logger.exception(
                "verification_runtime_persist_failed plan_id=%s", plan_id,
            )
        # NOTE: do NOT call ``_persist_verification_terminal`` here.
        # ``_lazy_check_verification`` (the only caller) already invokes
        # it on the line after this function returns. Calling it twice
        # would (a) double the ``_persist_verification_terminal`` count
        # which the watchdog dedup test (``TestWatchdogDedup``) asserts
        # is exactly 1 per episode and (b) double-fire
        # ``KIND_PLAN_CLOSED`` on the state bus. The original
        # ``ps.transition_to("verification_failed")`` is preserved as a
        # best-effort plan-level marker; the routing CAS lives in
        # ``_persist_verification_terminal`` step 2 below.
        try:
            ps = _server.PlanState(plan_dir)
            if not ps.get_current_phase().startswith("verification_"):
                ps.transition_to("verification_failed")
        except Exception:
            pass


def _lazy_check_execution(plan_id: str) -> None:
    """Probe a single running execution via os.kill(pid, 0).

    - ProcessLookupError → mark failed (process_died_unexpectedly)
    - PermissionError    → process exists but isn't ours; treat as alive
    - Success            → alive; no state change
    - No PID but running → check tasks.json for progress; if stale, mark failed

    While the server is shutting down the probe stands down: the pid it
    is about to find missing is one the shutdown itself killed, and the
    verdict that would follow ("the executor crashed") overwrites the
    shutdown checkpoint with a terminal phase.  The stand-down is
    per plan — a plan the shutdown never touched is still probed, and a
    crash there is still a crash.
    """
    if _server._shutdown_interrupted(plan_id):
        return
    state = _server._execution_state.get(plan_id)
    if not state or state.get("status") != "running":
        return
    pid = state.get("pid")
    if not pid:
        # No PID but status is running — likely recovered from incomplete execution.json
        # Check if there's been any recent progress in tasks.json
        project_dir = _server._get_project_dir(plan_id)
        if project_dir:
            tasks_file = project_dir / "tasks.json"
            if tasks_file.exists():
                try:
                    import time
                    mtime = tasks_file.stat().st_mtime
                    if time.time() - mtime > 300:  # No update in 5 minutes
                        _server._mark_failed_dead(plan_id)
                except OSError:
                    pass
        return
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        # 2026-09-11 plan v11 (watchdog race fix):
        # ``_run`` 协程 sets ``executor_finished_cleanly=True`` as
        # soon as ``process.wait()`` returns, before mutating
        # ``state["status"]``. If the PID is gone but that flag is
        # set, the success path is already in flight (writing
        # ``state["status"]="completed"`` + DB persistence +
        # ``_run_auto_verification_loop``). Firing
        # ``_mark_failed_dead`` here would race the success path
        # and leave the state machine at ``failed`` even
        # though the executor returned 0. Yield to the success
        # path and return; the watchdog will see the updated
        # ``status`` on its next tick (or the success path will
        # transition ``plan_routing.current_phase`` to ``completed``
        # which ``_lazy_check_execution`` checks on entry).
        if state.get("executor_finished_cleanly"):
            return
        _server._mark_failed_dead(plan_id)
    except PermissionError:
        pass


def _normalized_vp_token(vp_id: str) -> str:
    """Filesystem/process token for a VP id: ``VP-023`` → ``vp_023``.

    The verification sub-agent prompt convention tee's progress to
    ``/tmp/vp_<id>_progress.log`` and the agents that background their
    pytest keep the lowercased underscore form in junit/tee paths, so
    both /tmp artifact globs and ``pgrep -f`` patterns use this token.
    """
    return re.sub(r"-", "_", str(vp_id)).lower()


def _vp_artifact_processes(vp_id: str) -> List[int]:
    """PIDs whose cmdline references this VP's own /tmp tee/junit artifacts.

    ``pgrep -f`` pattern is ``/tmp/.*<vp_token>`` — deliberately narrow:
    the VP id alone (``VP-023`` / ``vp_023``) is common enough to match
    unrelated processes (an editor buffer, a grep), while a path under
    /tmp carrying the VP token is written by the verification sub-agent's
    own tee/junit convention and nothing else on this machine.

    Returns ``[]`` on any failure (pgrep missing, timeout, no match).
    """
    token = _normalized_vp_token(vp_id)
    try:
        out = subprocess.run(
            ["pgrep", "-f", f"/tmp/.*{token}"],
            capture_output=True, text=True, timeout=10,
        )
    except Exception:
        return []
    pids: List[int] = []
    for pid_str in out.stdout.split():
        try:
            pids.append(int(pid_str))
        except ValueError:
            continue
    return pids


# ---------------------------------------------------------------------------
# The coding-query heartbeat (2026-11-02)
# ---------------------------------------------------------------------------
#
# A dispatch that waits on a provider writes one heartbeat line per
# interval into the plan's ``execution.log`` — see
# ``coding_tool._QueryProgressReporter``.  Before this, the watchdog
# could not read that line, so a round that was *waiting* (busy, healthy,
# and simply slow) was indistinguishable from a round that was *wedged*.
# Both look like silence, and silence is the only thing the watchdog had.
#
# The line renders with the bracket prefix every other query event uses,
# so it is found with a plain substring search over the tail of the log.
# No format-specific parsing: a log that grows a new event type does not
# break the reader, and a reader that has to understand the whole log
# format to find one heartbeat is a reader that will one day read it
# wrong.
#
# The stale record below is the other half of the feature.  The heartbeat
# answers "is the round alive?"; the record answers "what did the
# watchdog see when it decided the round was stale?" — which is the
# question an operator asks afterwards, and the one that separates
# "healthy but slow" from "really dead".

#: The rendered prefix of a heartbeat line.
_CODING_QUERY_PROGRESS_MARKER = "[CODING_QUERY_PROGRESS]"

#: How many bytes of ``execution.log`` are read looking for the last
#: heartbeat.  A heartbeat is written every few seconds while a dispatch
#: waits, so the newest one is always in the tail; the bound keeps the
#: probe cheap on a multi-megabyte log.
_HEARTBEAT_SCAN_BYTES = 256 * 1024

#: The recent stale judgements, oldest first.  Bounded so a long-running
#: backend does not grow without limit.  Each entry is the evidence
#: record for one staleness decision — see
#: :func:`_verification_stale_event`.
_VERIFICATION_STALE_EVENTS: deque = deque(maxlen=200)


def _log_entry_epoch(raw_line: bytes) -> Optional[float]:
    """The epoch seconds a log line was written, or ``None``.

    The line is a JSON entry whose ``ts`` the writer stamped with
    ``datetime.utcnow().isoformat()`` — a NAIVE stamp that means UTC
    (the convention ``execution_logger`` writes and
    ``execution_log_tail`` documents and parses).  Reading it as local
    time would move every heartbeat by the machine's offset, which on a
    UTC+8 box turns a 60-second-old heartbeat into one that is eight
    hours in the future.

    Returns ``None`` for a line that carries no readable stamp.  The
    caller then falls back to the file's own mtime.
    """
    try:
        entry = json.loads(raw_line.decode("utf-8", errors="replace"))
    except (ValueError, TypeError):
        return None
    if not isinstance(entry, dict):
        return None
    raw_ts = entry.get("ts")
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        return None
    try:
        moment = datetime.fromisoformat(raw_ts.strip())
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    try:
        return moment.timestamp()
    except (OverflowError, OSError, ValueError):
        return None


def _last_coding_query_progress_age(plan_id: str) -> Optional[float]:
    """Seconds since the last coding-query heartbeat, or ``None``.

    ``None`` means "no heartbeat could be found" — which is NOT the same
    as "the heartbeat is old".  The first means nothing was writing; the
    second means something WAS writing and then stopped.  That
    difference is the whole point of the evidence, so the two answers
    stay apart instead of collapsing into one number.

    The age is measured from the heartbeat line's own stamp.  When that
    stamp cannot be read, the log file's mtime is used instead — which
    is the same instant in the common case where the heartbeat is the
    last line of the log, and a slight over-estimate otherwise (other
    events may have written to the file since).

    Never raises: a plan whose log is missing, unreadable or
    unparsable is a plan WITHOUT a heartbeat, not an exception in the
    watchdog.
    """
    try:
        log_path = _server._plan_dir(plan_id) / "execution.log"
    except Exception:
        return None

    try:
        with open(log_path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - _HEARTBEAT_SCAN_BYTES))
            blob = handle.read()
    except OSError:
        return None
    except Exception:
        return None

    marker = _CODING_QUERY_PROGRESS_MARKER.encode("utf-8")
    index = blob.rfind(marker)
    if index < 0:
        return None

    # Take the whole line the marker sits in: the stamp is at the
    # FRONT of the entry, so a line cut short by the tail window may
    # still carry the marker while losing its stamp.
    line_start = blob.rfind(b"\n", 0, index) + 1
    line_end = blob.find(b"\n", index)
    if line_end < 0:
        line_end = len(blob)
    raw_line = blob[line_start:line_end]

    written_at = _log_entry_epoch(raw_line)
    if written_at is None:
        try:
            written_at = log_path.stat().st_mtime
        except OSError:
            return None
    return max(0.0, time.time() - written_at)


def _verification_stale_event(
    plan_id: str,
    file_pattern: str,
    age_sec: float,
    reason: str,
    heartbeat_age_sec: Optional[float],
    threshold_sec: float,
) -> Dict[str, Any]:
    """The evidence record for one stale judgement.

    The three heartbeat fields are what separate "healthy but slow"
    from "really dead":

    * ``heartbeat_seen`` — was there a pulse at all?
    * ``last_heartbeat_age_sec`` — how old was it, really?  ``None``
      when there was no heartbeat to measure.
    * ``threshold_sec`` — the budget the judgement was made against, so
      an old record is still readable after the threshold is retuned.
    """
    return {
        "event": "verification_stale",
        "plan_id": plan_id,
        "file": file_pattern,
        "age_sec": round(float(age_sec), 1),
        "reason": reason,
        "threshold_sec": float(threshold_sec),
        "heartbeat_seen": heartbeat_age_sec is not None,
        "last_heartbeat_age_sec": (
            round(float(heartbeat_age_sec), 1)
            if heartbeat_age_sec is not None else None
        ),
    }


def _verification_liveness_probe(
    plan_id: str, running_vp_ids: List[str],
) -> Tuple[bool, str]:
    """Triage probe: is a VP that looks log-stale actually making progress?

    Signals (any one → alive):

      1. a **live process** whose cmdline references the VP's /tmp
         artifacts — strongest evidence, and the only signal that
         survives a legitimately quiet phase (e.g. ``docker compose up``
         blocking for minutes without writing to the tee file);
      2. a ``/tmp`` artifact (tee'd pytest progress, junit xml, agent
         logs) touched within the freshness window;
      3. a ``sub_agent_registry`` handle for this plan whose
         ``last_progress_ts`` — or whose tool's ``_last_output_ts``
         (streaming stdout) — is fresh;
      4. a **coding-query heartbeat** in the plan's ``execution.log``
         (see :func:`_last_coding_query_progress_age`) — the pulse a
         dispatch writes while it waits on a provider.  It is the only
         signal that can tell "the round is waiting" from "the round is
         wedged", because a waiting round writes nothing else.

    The freshness window is ``min(staleness threshold, 900s)``: "recent
    output" must mean recently, not "since the last stale check" — with
    a 3600s threshold in ``.env``, using the threshold would call a tee
    file last touched 59 minutes ago fresh.

    The heartbeat is judged against the staleness threshold itself, not
    against that window.  The heartbeat is written every few seconds
    while a dispatch waits, so "the last heartbeat is younger than the
    watchdog's own budget" is exactly the question the watchdog is
    asking — and it is the same budget that decides whether the rest of
    the round is stale, so the two answers stay comparable.

    Returns ``(alive, detail)``. Never raises — a probe failure is
    treated as "no signal" so the watchdog errs toward its hard cap.
    """
    now = time.time()
    fresh_window = min(_server.VERIFICATION_WATCHDOG_STALENESS_SECONDS, 900.0)
    for vp_id in running_vp_ids:
        pids = _server._vp_artifact_processes(vp_id)
        if pids:
            return True, f"live process {pids[0]} references {vp_id} /tmp artifacts"
        token = _normalized_vp_token(vp_id)
        try:
            for path in _server._VP_TMP_ROOT.glob(f"*{token}*"):
                try:
                    if now - path.stat().st_mtime < fresh_window:
                        return True, f"/tmp artifact {path.name} fresh"
                except OSError:
                    continue
        except Exception:
            pass
    try:
        for handle in _server.sub_agent_registry.all_handles(plan_id):
            try:
                if now - handle.last_progress_ts < fresh_window:
                    return True, f"registry handle {handle.vp_id} progress fresh"
                scoped_tool = getattr(handle, "scoped_tool", None)
                last_output = (
                    getattr(scoped_tool, "_last_output_ts", None)
                    if scoped_tool is not None else None
                )
                if last_output is not None and (
                    time.monotonic() - last_output
                ) < fresh_window:
                    return True, f"registry handle {handle.vp_id} streaming"
            except Exception:
                continue
    except Exception:
        pass
    # 2026-11-02: the coding-query heartbeat.  Checked last so the
    # stronger signals keep their say, and because a round that has a
    # live process or a streaming handle does not need the heartbeat to
    # prove it is alive.
    heartbeat_age = _last_coding_query_progress_age(plan_id)
    if heartbeat_age is not None:
        if heartbeat_age < _server.VERIFICATION_WATCHDOG_STALENESS_SECONDS:
            return True, f"coding_query_progress:{int(heartbeat_age)}s"
    return False, "no fresh liveness signal"


def _kill_orphaned_vp_processes(running_vp_ids: List[str]) -> List[int]:
    """Kill disowned (PPID-1) pytest/bash orphans the registry can't see.

    Uses :func:`_vp_artifact_processes` for the match (see its docstring
    for why the pattern is the /tmp artifact path and not a bare VP id).
    Killed pids are returned for the audit breadcrumb; never raises.
    """
    killed: List[int] = []
    for vp_id in running_vp_ids:
        for pid in _server._vp_artifact_processes(vp_id):
            try:
                os.kill(pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                continue
            except Exception:
                continue
            # Brief grace, then SIGKILL escalation.
            for _ in range(10):
                try:
                    os.kill(pid, 0)
                except (ProcessLookupError, PermissionError):
                    break
                time.sleep(0.5)
            else:
                try:
                    os.kill(pid, signal.SIGKILL)
                except Exception:
                    pass
            killed.append(pid)
    return killed


def _cleanup_dead_verification_processes(
    plan_id: str, running_vp_ids: List[str], round_token: str = "",
) -> None:
    """Kill everything left behind by a truly-dead verification.

    Four populations:

      1. Registered sub-agent handles (the LLM tool subprocess) —
         SIGTERM→SIGKILL via the existing ``_kill_sub_agent_process``
         escalation, then unregister so the 30s tick doesn't refire;
      2. Orphaned background pytest/bash (PPID 1, disowned by the
         agent after the Bash 10-min timeout taught it to background
         long runs) — matched by their /tmp artifact cmdline;
      3. The round's own coding-tool subprocesses — the
         ``coding_query_*`` child the **orchestrator** spawned, which is
         neither a registry handle nor a ``/tmp`` orphan and therefore
         was in neither population above;
      4. (2026-12-30) The processes the plan's **ledger** records under
         this round's token — the round's worker and the verification
         points it dispatched.  They live in another **process**, so the
         three populations above could not reach them: the worker's own
         registry is the only thing that knows about the points it
         started, and that memory dies with the worker.  The token is
         what names them, and it names this round and no other.

    2026-09-14: flagging a verification dead WITHOUT
    killing its processes leaves zombies burning CPU forever (the
    VP-023 pytest orphan outlived its own stale flag by >1h). Kill
    first, then persist the terminal state.

    2026-11-01: population 3 is what kept an LLM call alive for 1h46m
    after the plan that made it had been written off as failed.  It is
    killed first, because it is the population that keeps *spending*
    while the round is being judged dead.

    The scope is the **round**, not the plan: the rounds of one plan
    share one plan directory, so a kill aimed at "the plan" would take
    the next round's processes with it.  ``round_token`` names the round
    to kill.  An empty token names no round — the other two populations
    are then cleaned up exactly as they always were and nothing else is
    touched.
    """
    # 3. The round's own coding-tool subprocesses.
    _kill_round_processes(plan_id, round_token)
    # 1. Registered sub-agent handles.
    try:
        for handle in list(_server.sub_agent_registry.all_handles(plan_id)):
            try:
                _server._kill_sub_agent_process(handle)
            except Exception:
                _server.logger.exception(
                    "[verification_watchdog] sub-agent kill failed "
                    "plan=%s vp=%s", plan_id, getattr(handle, "vp_id", "?"),
                )
            try:
                _server.sub_agent_registry.unregister(plan_id, handle)
            except Exception:
                pass
    except Exception:
        _server.logger.exception(
            "[verification_watchdog] registry cleanup failed plan=%s",
            plan_id,
        )
    # 2. Orphaned background pytest/bash.
    try:
        killed = _server._kill_orphaned_vp_processes(running_vp_ids)
        if killed:
            _server.logger.warning(
                "[verification_watchdog] killed orphaned vp processes "
                "plan=%s pids=%s", plan_id, killed,
            )
    except Exception:
        _server.logger.exception(
            "[verification_watchdog] orphan sweep failed plan=%s", plan_id,
        )
    # 4. This round's own recorded processes — the worker and the
    # sub-agents it dispatched in **its own** process.
    #
    # 2026-12-30 (the kill-leftovers incident): the three populations
    # above are all in **this** process.  The round's worker is a child
    # process, and the VP sub-agents it dispatched are registered in the
    # worker's own registry — the server's registry cannot see them, and
    # the in-memory round ledger does not hold them either.  So the
    # death sequence killed the round's coding-tool children, the
    # server's own sub-agent handles and the ``/tmp`` orphans, and the
    # round itself kept running: in the incident the worker ran for
    # another seventeen minutes after the round had been written off,
    # and its sub-agents outlived even that.
    #
    # The ledger is what names them.  A record carries the round's token
    # (see ``sub_agent_registry.round_token_of_this_process``), and the
    # token is the round's own identity — the same one the lease, the
    # zombie mark and the executor's command line carry.  So the round
    # can be swept by the round, and only the round: another round's
    # processes and another plan's processes name other tokens (or no
    # token at all) and are not touched.
    try:
        reaped = _kill_round_ledger_processes(plan_id, round_token)
        if reaped:
            _server.logger.warning(
                "[verification_watchdog] killed the dead round's own "
                "processes plan=%s round=%s pids=%s",
                plan_id, round_token, reaped,
            )
    except Exception:
        _server.logger.exception(
            "[verification_watchdog] the dead round's own processes could "
            "not be swept plan=%s round=%s", plan_id, round_token,
        )


def _kill_round_ledger_processes(plan_id: str, round_token: str) -> List[int]:
    """Kill the processes this round's token names in the plan's ledger.

    2026-12-30 (the kill-leftovers incident).  The round's worker is a
    child process and its verification points are grandchildren; the
    server can only reach them through the ledger, because the
    registry that knows about them lives in the **worker's** memory.

    So the ledger is the evidence: a record carries the round's token,
    and a token names a round.  The sweep is aimed at that token and at
    nothing else — another round's processes and another plan's
    processes carry other tokens (or none), and a record with no token
    belongs to nobody's round, so a round-scoped sweep never touches it.

    An unnamed round (``round_token=""``) kills nothing: a kill that
    cannot be aimed cannot be scoped either.

    The reaper itself does the killing — it checks every pid against
    the kernel before it signals, so a recycled pid is reported rather
    than killed — and it collects the tree: a verification point's
    helper processes are descendants of the round's own processes, and
    they die with them.

    Never raises: a kill that fails is a process that survives, and the
    round is being written off either way.

    Returns the pids that were collected.
    """
    token = _round_token_of(round_token)
    if not token:
        return []
    try:
        plan_dir = _server._plan_dir(plan_id)
    except Exception:
        _server.logger.exception(
            "[verification_watchdog] could not resolve the plan dir for "
            "the round sweep plan=%s round=%s", plan_id, token,
        )
        return []
    try:
        import process_reaper

        outcome = process_reaper.reap_plan(
            plan_dir, plan_id,
            reason=_ROUND_KILL_REASON,
            tokens=[token],
        )
    except Exception:
        _server.logger.exception(
            "[verification_watchdog] the round sweep failed plan=%s "
            "round=%s", plan_id, token,
        )
        return []
    return [int(pid) for pid in getattr(outcome, "reaped", [])]


#: The reason recorded for a kill aimed at a judged-dead round.
_ROUND_KILL_REASON = "verification_judged_dead"


def _kill_round_processes(
    plan_id: str, round_token: str,
) -> List[Dict[str, Any]]:
    """Kill the round's own coding-tool subprocesses, and record it.

    The coding tool's ``Popen`` lives in ``tool._current_process`` and
    is reachable only through the tool, so the round-scoped process
    ledger — which remembers which tools belong to which round — is what
    puts the round's processes within reach.  The kill itself is
    :func:`round_process_ledger.kill_round`, whose scope is the round:
    another round's processes and another plan's processes are not
    touched.

    An unnamed round (``round_token=""``) kills nothing: a kill that
    cannot be aimed cannot be scoped either.

    Never raises.  A kill that fails is a process that survives, and the
    round is being written off either way — the failure is recorded and
    the judgement carries on.

    Returns the events, one per signal sent.
    """
    token = _round_token_of(round_token)
    if not token:
        return []
    try:
        plan_dir = _server._plan_dir(plan_id)
    except Exception:
        # The ledger is keyed by the plan directory, so a plan whose
        # directory cannot be resolved cannot be aimed at.
        _server.logger.exception(
            "[verification_watchdog] could not resolve the plan dir for "
            "the round kill plan=%s round=%s", plan_id, token,
        )
        return []
    try:
        events = round_process_ledger.kill_round(
            plan_dir, token,
            reason=_ROUND_KILL_REASON,
            plan_id=plan_id,
            logger=_server.logger,
        )
    except Exception:
        _server.logger.exception(
            "[verification_watchdog] round kill failed plan=%s round=%s",
            plan_id, token,
        )
        return []
    for event in events:
        _record_round_kill_event(plan_dir, plan_id, token, event)
    if events:
        _server.logger.warning(
            "[verification_watchdog] killed round processes plan=%s "
            "round=%s events=%s", plan_id, token, events,
        )
    return events


def _record_round_kill_event(
    plan_dir: Path, plan_id: str, round_token: str, event: Dict[str, Any],
) -> None:
    """Write one round kill into the plan's durable process ledger.

    The ledger is the record of what the plan's processes did, and a
    signal that was sent is part of that story.  Three fields make the
    entry readable afterwards: *which* round, *which* pid, and *which*
    signal.

    The event is terminal: the process it names is gone, and a ledger
    that still reported it as alive would have the reaper chase a pid
    that no longer exists.

    A plan directory that has since been deleted is left alone: writing
    the ledger would recreate the directory, and a plan the operator
    removed must not come back as an empty one.
    """
    try:
        if not Path(plan_dir).exists():
            return
        process_ledger.record_event(
            plan_dir, "killed",
            terminal=True,
            pid=event.get("pid"),
            signal=event.get("signal"),
            round_token=event.get("round_token") or round_token,
            reason=event.get("reason") or _ROUND_KILL_REASON,
            plan_id=plan_id,
        )
    except Exception:
        _server.logger.exception(
            "[verification_watchdog] could not record the round kill "
            "plan=%s round=%s pid=%s", plan_id, round_token,
            event.get("pid"),
        )


# ---------------------------------------------------------------------------
# HITL deadlines
# ---------------------------------------------------------------------------
#
# 2026-10-22: a verification round that asks a human a question has to
# live with the answer not coming, and the two kinds of question end
# differently.
#
# An ``auto`` question carries a default answer, so when its deadline
# passes the default becomes the answer and the round carries on.
# ``hitl.service.expire_due`` owns that transition; the tick below is
# what decides *when*.
#
# A ``strict`` question has no substitute for a human, so its default
# answer must never be used — not even when the deadline passes.  What
# happens instead is that the round *stops*: the question becomes
# ``paused`` (still answerable), and the plan gets a
# ``pause_state.json`` naming it, so the resume path can find the
# question again instead of guessing which one it was.
#
# The verification tick is the only thing that runs while a round is
# blocked on a human, so it is where both deadlines are noticed.

#: The reason a pause checkpoint carries when a strict question ran out
#: of time without anybody answering it.
HITL_STRICT_TIMEOUT_REASON = "hitl_strict_timeout"


def _hitl_now() -> datetime:
    """The clock the HITL deadlines are read against.

    A function of its own, so a test can inject a clock instead of
    sleeping through one: a deadline is seconds wide, and a test that
    has to wait for it is a test that flakes.  Production reads the
    wall clock.
    """
    return datetime.now(timezone.utc)


def _expire_hitl_decisions(now: datetime) -> int:
    """Resolve the ``auto`` questions whose deadline has passed.

    ``hitl.service.expire_due`` knows *how* an overdue question
    resolves — an ``auto`` question nobody answered ends ``defaulted``,
    with its stored default as the answer; a ``strict`` one is not
    touched at all.  This knows *when*: the verification tick is a
    periodic entry, and a round that is waiting for a human must not
    keep waiting on a question that already has an answer.

    A failure here is logged and swallowed.  The sweep writes to a
    database another thread may be writing to, and a watchdog that died
    on its first expiry would leave every later question waiting
    forever — silently, because the tick's caller swallows what the
    tick raises.

    Returns how many questions the sweep resolved.
    """
    try:
        return expire_due(now=now)
    except Exception as exc:  # noqa: BLE001 — a failed sweep must not end the tick
        _server.logger.exception(
            "[verification_watchdog] hitl expiry sweep failed: %s", exc,
        )
        return 0


def _sweep_round_deadlines(plan_id: str) -> Optional[str]:
    """The round's human deadlines — the clock, not a verdict.

    Two things happen here, and neither of them says anything about
    whether the round's process is alive:

    * the ``auto`` questions whose deadline passed end themselves
      (:func:`_expire_hitl_decisions`);
    * the ``strict`` questions whose deadline passed pause the round
      (:func:`_handle_hitl_strict_timeout`), which also writes the
      plan's pause checkpoint.

    2026-11-14 (process facts first): this lives in a function of its
    own because the watchdog now has two callers — the legacy ladder
    (a thread, no exit status to read) and the parent-side watcher
    (a child process, ``poll()`` answers).  Both of them have to keep
    sweeping the round's human deadlines: a fact about liveness does
    not stop a person from being slow.

    Returns the id of the overdue strict question that paused the
    round, or ``None`` when nothing was overdue.
    """
    now = _hitl_now()
    _expire_hitl_decisions(now)
    return _handle_hitl_strict_timeout(plan_id, now)


def _handle_hitl_strict_timeout(plan_id: str, now: datetime) -> Optional[str]:
    """Pause the strict questions whose deadline passed; record the pause.

    A ``strict`` question is one the backend may not answer in a
    human's place.  When its deadline passes there is nothing to fall
    back to, so the question cannot end by itself — and it must not be
    ended by its default option either.  What *can* happen is that the
    round stops waiting:

      * the question becomes ``paused`` — it is still open, and a later
        answer is taken (``hitl.service.answer_decision`` moves a
        paused row to ``answered``);
      * the plan gets a ``pause_state.json`` naming that question, so
        the resume path can find it again.

    Every overdue strict question of the plan that is the round's own
    is paused, and the checkpoint names the oldest of them: the pause is
    the round's, and the round was waiting on the question that ran out
    of time first.

    Only the questions the *executor* did not ask are the round's
    — a question the execution side asked is the executor's, and the
    executor's own gate is what holds its work up (see
    :func:`_overdue_strict_decisions`).

    Returns the id of the question that caused the pause, or ``None``
    when nothing was overdue.
    """
    try:
        with HitlStore(resolve_state_db_path()) as store:
            overdue = _overdue_strict_decisions(store, plan_id, now)
            paused = [
                decision.decision_id
                for decision in overdue
                if store.mark_paused(
                    decision.decision_id, note=HITL_STRICT_TIMEOUT_REASON
                )
            ]
    except Exception as exc:  # noqa: BLE001 — a failed sweep must not end the tick
        _server.logger.exception(
            "[verification_watchdog] strict timeout handling failed plan=%s: %s",
            plan_id, exc,
        )
        return None

    if not paused:
        return None

    cause = paused[0]
    _write_hitl_pause_checkpoint(plan_id, cause)
    return cause


def _overdue_strict_decisions(
    store: HitlStore, plan_id: str, now: datetime
) -> List[Decision]:
    """The plan's pending strict questions whose deadline has passed.

    Only ``pending`` rows are considered: a question that has already
    been answered, defaulted or paused is settled, and a settled
    question is nobody's business any more.

    Only questions the *executor* did not ask are considered, for
    the same reason :func:`_open_verification_decisions` waits on
    the verification side's and no others: a question the execution
    side asked belongs to the executor, and the executor's own gate
    (``hitl.service.blocked_task_ids``) is what holds that work up.
    Pausing such a question here would take it out of the ``pending``
    list the operator's to-do reads — the plan would sit on a problem
    nobody can see any more — and the checkpoint written beside it
    would name a question this round never asked about.

    The two sides are the architecture's own (``verification |
    execution``).  A question the executor asked carries
    :data:`EXECUTOR_DECISION_SOURCE`; every other question is the
    round's — the verification side's own questions, and the questions
    asked through the generic route that nobody claimed (the route
    records its own source for a decision *nobody else claimed*).  The
    architecture has no third side, and a question nobody claimed is a
    question the round is answerable for: the plan's strict-expiry
    rule — a ``pause_state.json`` of kind ``verification`` naming the
    question — is what happens to it.
    """
    return [
        decision
        for decision in list_decisions(
            plan_id, DecisionStatus.PENDING.value, store=store
        )
        if decision.source != EXECUTOR_DECISION_SOURCE
        and decision.mode == DecisionMode.STRICT.value
        and _deadline_has_passed(decision, now)
    ]


def _deadline_has_passed(decision: Decision, now: datetime) -> bool:
    """True when the question's deadline has arrived by ``now``.

    The deadline is the *end* of the waiting window, so the window is
    half-open: before it the question is still open, at it the answer
    is late.  A question with no deadline never expires — it waits for
    a human for as long as it takes.
    """
    raw = decision.deadline_at
    if not raw:
        return False
    text = str(raw).strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        deadline = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        # A deadline that cannot be read is a deadline that cannot be
        # compared, and an undecidable deadline is not an expired one:
        # the question waits rather than resolving itself on a guess.
        return False
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=timezone.utc)
    else:
        deadline = deadline.astimezone(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)
    return deadline <= now


def _write_hitl_pause_checkpoint(plan_id: str, decision_id: str) -> None:
    """Record the strict timeout in the plan's pause checkpoint.

    ``pause_state.write_pause_checkpoint`` owns the document's shape;
    this decides what goes into it.  Three fields carry the meaning:
    the kind (``verification`` — the pause happened on the
    verification side), the reason (``hitl_strict_timeout``) and the
    question that caused it, so the resume path can find that question
    again instead of guessing which one it was.

    The interrupted round is recorded too, so a later start resumes
    *that* round rather than starting a new one.
    """
    from pause_state import write_pause_checkpoint

    plan_dir = _server._plan_dir(plan_id)
    project_dir: Optional[str] = None
    try:
        resolved = _server._get_project_dir(plan_id)
        project_dir = str(resolved) if resolved else None
    except Exception as exc:  # noqa: BLE001 — a checkpoint without a dir is still one
        _server.logger.exception(
            "[verification_watchdog] project dir lookup failed plan=%s: %s",
            plan_id, exc,
        )

    state = _server._legacy_round_record(plan_id) or {}
    round_n = state.get("verification_round")
    write_pause_checkpoint(
        plan_dir,
        kind="verification",
        project_dir=project_dir,
        reason=HITL_STRICT_TIMEOUT_REASON,
        interrupted_tasks=[],
        unfinished_tasks=[],
        verification_round=round_n if isinstance(round_n, int) else None,
        decision_id=decision_id,
    )


# ---------------------------------------------------------------------------
# Waiting for a human
# ---------------------------------------------------------------------------
#
# 2026-10-23: a round that asks a human a question has to WAIT for the
# answer — and while it waits it has to look alive.
#
# Two facts made the wait impossible before this:
#
# * ``hitl.waiter`` existed and worked, but nothing called it.  A
#   question asked of a human was asked and then forgotten: the round
#   walked past it and carried on as if nobody had been asked.
# * The watchdog judges a round that produces nothing for 900 seconds to
#   be dead (``VERIFICATION_WATCHDOG_STALENESS_SECONDS``).  A round
#   blocked on a human produces nothing *by definition* — it is
#   waiting, not working — so an unwatched wait is a wait the watchdog
#   kills.
#
# The wait therefore does two things at once: it blocks the round until
# the question is settled, and it beats every 60 seconds so the block is
# visible to the watchdog.  The beat is written in the two places that
# mean "alive": the decision's own ``heartbeat_at`` (the row says the
# question is being waited for) and the round's registry handle (the
# ``hitl_wait`` stage the liveness probe reads).

#: The decision source a verification round waits on.
VERIFICATION_DECISION_SOURCE = "verification"

#: The decision source the *executor* asks its questions from.
#:
#: The architecture names the two sides a question can be asked from —
#: ``verification | execution`` — and this is the other one.  It lives
#: next to :data:`VERIFICATION_DECISION_SOURCE` on purpose: the two are
#: one vocabulary, not two, and the code that has to tell the sides
#: apart should not have to look them up in two places.
EXECUTOR_DECISION_SOURCE = "execution"

#: The registry stage a round carries while it waits for a human.
#:
#: The stage is what the liveness probe reads: a handle whose
#: ``last_progress_ts`` is fresh says "this plan is doing something",
#: and ``hitl_wait`` says *what* it is doing — waiting for a human,
#: rather than working.
HITL_WAIT_STAGE = "hitl_wait"

#: The registry identity of the handle a wait registers.
#:
#: A wait is not a verification point, so it does not borrow a VP's
#: identity: ``register_sub_agent`` reuses a handle with the same
#: ``(vp_id, attempt)`` and would reset a live sub-agent's stage and
#: drop the tool reference the watchdog needs in order to kill it.  A
#: wait gets an identity of its own instead.
HITL_WAIT_VP_ID = "hitl-wait"

#: How often the wait re-reads the question.
HITL_WAIT_POLL_INTERVAL = 2.0

#: How much waiting passes between two heartbeats.
#:
#: 60 seconds sits well inside the 900-second window the watchdog
#: judges a silent round by, so one missed beat is not a missed window.
HITL_WAIT_HEARTBEAT_INTERVAL = 60.0

#: The status a round rests in while it waits for a human.
#:
#: Not ``running``: a round that is waiting is not a round the watchdog
#: should judge.  Not a terminal status either: the *round* is over,
#: the *plan* is not — the plan is waiting for an answer.
HITL_WAIT_VERIFICATION_STATUS = "paused"

#: The states a question is still *open* in.
#:
#: ``pending`` is a question nobody has answered yet; ``paused`` is a
#: question nobody answered *and* that the backend may not answer in a
#: human's place.  Both are open: both may still be answered, and a
#: round that walks past either of them is a round that forgot it had
#: asked.
_HITL_OPEN_STATUSES = (DecisionStatus.PENDING.value, DecisionStatus.PAUSED.value)


def _open_verification_decisions(
    store: HitlStore, plan_id: str, round_number: Optional[int]
) -> List[Decision]:
    """The plan's open verification questions, oldest first.

    "Open" is the same pair of states the heartbeat is written over:
    ``pending`` and ``paused``.  A paused question is not a settled
    one — it is a question nobody answered yet, which a human may still
    answer — so the round must not walk past it either.

    Only questions the *verification* side asked are waited on: a
    question the execution side asked belongs to the executor, and the
    executor's own gate (``hitl.service.blocked_task_ids``) is what
    holds that work up.

    A question with no round attached is waited on whatever round is
    running.  It says something about the plan rather than about one
    round, and the round that is running is the one that has to hear
    the answer.
    """
    return [
        decision
        for decision in list_decisions(plan_id, None, store=store)
        if decision.source == VERIFICATION_DECISION_SOURCE
        and decision.status in _HITL_OPEN_STATUSES
        and (
            round_number is None
            or decision.round is None
            or decision.round == round_number
        )
    ]


def _wait_for_open_verification_decisions(
    plan_id: str,
    round_number: Optional[int] = None,
    *,
    poll_interval: float = HITL_WAIT_POLL_INTERVAL,
    heartbeat_interval: float = HITL_WAIT_HEARTBEAT_INTERVAL,
) -> Optional[Decision]:
    """Wait for the plan's open verification questions.

    The questions are waited for one at a time, oldest first: they are
    asked in order, and a human answers them in order.

    Returns the question that stopped the round, or ``None`` when the
    round may carry on.  Only a **paused** question stops it: that is a
    question nobody answered and that nobody may answer in a human's
    place, so the round waits for a human and the plan waits with it.
    A question that was answered, or that fell back to its default, is
    a question the round has its answer to; a question that was
    ``unroutable`` is one nobody was ever asked, and it blocks nothing.

    The wait itself ends on any of the settled states — including
    ``unroutable`` — and on the deadline.
    """
    with HitlStore(resolve_state_db_path()) as store:
        for decision in _open_verification_decisions(
            store, plan_id, round_number
        ):
            settled = _wait_for_one_verification_decision(
                plan_id,
                decision,
                store,
                poll_interval=poll_interval,
                heartbeat_interval=heartbeat_interval,
            )
            if settled.status == DecisionStatus.PAUSED.value:
                return settled
    return None


# ---------------------------------------------------------------------------
# The ``retry_more`` answer has to reach the ledger (2026-12-30)
# ---------------------------------------------------------------------------
#
# The infra terminal question offers three ways out
# (``verification.repair_coverage.INFRA_TERMINAL_OPTIONS``): try the
# point again (``retry_more``), stop asking about it (``skip_this_vp``)
# and leave it for now (``defer``).  ``retry_more`` is also the option
# the question falls back to when nobody answers — so on a plan nobody
# is watching, every infra terminal turns itself into "try it again".
#
# That answer used to go **nowhere**.  The options and the default were
# defined in one place and read in no other: nothing looked at the
# settled decisions, so the cross-round ledger stayed exhausted, the
# next round re-marked the same points, asked the same questions and
# got the same default.  The loop went round after round asking a
# question whose answer it had already been given.
#
# So the answer is applied to the ledger here: a settled ``retry_more``
# for a point gives that point its budget back, and the next round
# tries it as if the budget had never been spent.


#: The shape of a round's own log file name:
#: ``verification_<round>_<YYYYMMDD>_<HHMMSS>.log``.
_INFRA_ROUND_LOG_RE = re.compile(
    r"^verification_(\d+)_(\d{8})_(\d{6})\.log$"
)

#: The decision states that count as "settled": somebody answered, or
#: the clock fell back to the default.  Both are answers — the second
#: one was given on a human's behalf by the question's own default.
_SETTLED_DECISION_STATUSES = frozenset({"answered", "defaulted"})


def _infra_round_started_at(
    plan_dir: Any, round_number: Any
) -> Optional[datetime]:
    """When **this occurrence** of this round started — aware, or ``None``.

    The round number is not an identity: it can be handed back and
    reused, so two different attempts of "round 3" share a number.  A
    decision is therefore only this round's when it was written **after
    this round started** — the same rule the terminal-decision check
    uses (:meth:`verification.orchestrator.VerificationOrchestrator.
    _round_instance_started_at`).

    The anchor is the round's **own log file**:
    ``logs/verification_<round>_<date>_<time>.log``.  It is written by
    the round itself, when the round opens, and it is not deleted when
    the round ends (only rounds older than the last three are
    archived), so it survives a restart of the backend — which a
    timestamp kept in memory would not.

    The name carries **local** time (the writer stamped it with
    ``datetime.now()``); a naive stamp is read as local time here so
    that it can be compared with the UTC-aware ``created_at`` of a
    decision.  When two attempts of the same round number have left a
    log behind, the **newest** one is this attempt's.

    Args:
        plan_dir: The plan's directory.
        round_number: The round whose start is wanted.

    Returns:
        An aware datetime, or ``None`` when the anchor cannot be
        found.  ``None`` means "this round's start is unknown", and the
        caller keeps its conservative behaviour rather than guessing.
    """
    try:
        number = int(round_number)
    except (TypeError, ValueError):
        return None
    try:
        logs_dir = Path(plan_dir) / "logs"
        newest: Optional[str] = None
        for path in logs_dir.glob("verification_{0}_*.log".format(number)):
            match = _INFRA_ROUND_LOG_RE.match(path.name)
            if match is None:
                continue
            stamp = match.group(2) + match.group(3)
            if newest is None or stamp > newest:
                newest = stamp
    except Exception:  # noqa: BLE001 — an unreadable plan dir is "unknown"
        return None
    if newest is None:
        return None
    try:
        naive = datetime.strptime(newest, "%Y%m%d%H%M%S")
    except ValueError:
        return None
    try:
        # A naive stamp is local time; ``astimezone`` attaches the
        # machine's own zone, which is what makes it comparable with
        # the UTC-aware stamp of a decision.
        return naive.astimezone()
    except (OverflowError, OSError, ValueError):
        return None


def _apply_infra_retry_more_answers(
    plan_id: str,
    plan_dir: Any,
    round_number: int,
    *,
    ledger_factory=InfraRetryLedger,
) -> List[str]:
    """Apply this round's settled ``retry_more`` answers to the ledger.

    A decision counts when it is

    * a **verification** decision about a point (``source``),
    * about an **environment** failure (``failure_class == "infra"``),
    * about **this round** (``round``),
    * **settled** — answered, or fallen back to its default,
    * answered with **``retry_more``**, and
    * written **after this round started** — a decision left behind by
      an earlier attempt that happened to use the same round number is
      not this round's answer, and must not clear a fresh ledger.

    The other two answers change nothing: ``skip_this_vp`` and
    ``defer`` are about the *question*, not about the budget, and the
    budget is the ledger's business.

    Each matching point has its attempts removed from the cross-round
    ledger, so the next round tries it with a fresh budget and a fresh
    set of providers to avoid.

    **This never raises into the loop.**  A decision store that cannot
    be read, a ledger that cannot be written, a plan directory that has
    gone away — none of them may take a round down over a bookkeeping
    step; the round carries on as if the answer had not been applied,
    and the reason is logged.

    Args:
        plan_id: The plan whose decisions are read.
        plan_dir: The plan's directory — the ledger lives in it.
        round_number: The round whose answers are applied.
        ledger_factory: How the ledger is built.  Injectable so a test
            can supply its own.

    Returns:
        The ids of the points whose budget was given back.
    """
    cleared: List[str] = []
    try:
        started_at = _infra_round_started_at(plan_dir, round_number)
        if started_at is None:
            _server.logger.warning(
                "[verification_loop] the infra retry answers of round %s "
                "were not applied — this round's own log file is not there "
                "to say when the round started (plan=%s)",
                round_number, plan_id,
            )
            return []
        decisions = list_decisions(plan_id)
    except Exception as exc:  # noqa: BLE001 — a broken store is no answer
        _server.logger.warning(
            "[verification_loop] the infra retry answers of round %s could "
            "not be read plan=%s: %s", round_number, plan_id, exc,
        )
        return []

    ledger = None
    for decision in decisions:
        try:
            if str(getattr(decision, "source", "") or "") != (
                VERIFICATION_DECISION_SOURCE
            ):
                continue
            if str(getattr(decision, "failure_class", "") or "") != INFRA:
                continue
            try:
                if int(getattr(decision, "round", 0) or 0) != int(round_number):
                    continue
            except (TypeError, ValueError):
                continue
            if str(getattr(decision, "status", "") or "") not in (
                _SETTLED_DECISION_STATUSES
            ):
                continue
            if str(getattr(decision, "answer", "") or "") != "retry_more":
                continue
            vp_id = str(getattr(decision, "vp_id", "") or "")
            if not vp_id:
                continue
            created_at = _parse_decision_timestamp(
                getattr(decision, "created_at", None)
            )
            if created_at is None:
                # A decision whose own stamp cannot be read cannot be
                # placed in time — so it cannot be shown to be this
                # round's.  Keep the conservative behaviour.
                continue
            if created_at < started_at:
                # Written before this round started: it belongs to an
                # earlier attempt that shared the round number.
                continue
            if ledger is None:
                ledger = ledger_factory(plan_dir)
            if ledger.reset(vp_id):
                cleared.append(vp_id)
        except Exception as exc:  # noqa: BLE001 — one bad row is not a bad round
            _server.logger.warning(
                "[verification_loop] an infra retry answer could not be "
                "applied plan=%s round=%s: %s", plan_id, round_number, exc,
            )
            continue
    if cleared:
        _server.logger.info(
            "[verification_loop] round %s gave the infra budget back to: %s "
            "(plan=%s)", round_number, ", ".join(cleared), plan_id,
        )
    return cleared


def _parse_decision_timestamp(value: Any) -> Optional[datetime]:
    """An ISO-8601 stamp as an aware datetime — ``None`` when unreadable.

    Two spellings are in use and both are accepted: ``...Z`` and
    ``...+00:00``.  A stamp with no zone is read as UTC — every stamp
    this repository writes is UTC.
    """
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        if raw.endswith(("Z", "z")):
            raw = raw[:-1] + "+00:00"
        try:
            moment = datetime.fromisoformat(raw)
        except ValueError:
            return None
    else:
        return None
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment


def _wait_for_one_verification_decision(
    plan_id: str,
    decision: Decision,
    store: HitlStore,
    *,
    poll_interval: float,
    heartbeat_interval: float,
) -> Decision:
    """Wait for one question, and beat while waiting.

    The handle is registered for the duration of the wait and
    unregistered when the wait ends: a handle that outlives its wait is
    a handle the watchdog will one day kill, and one the liveness probe
    will one day read as a live sub-agent.
    """
    handle = _server.sub_agent_registry.register_sub_agent(
        plan_id, HITL_WAIT_VP_ID, 1,
    )
    try:
        _mark_hitl_wait_progress(plan_id, handle)
        return wait_for_decision(
            decision.decision_id,
            store=store,
            on_heartbeat=lambda: _mark_hitl_wait_progress(plan_id, handle),
            poll_interval=poll_interval,
            heartbeat_interval=heartbeat_interval,
        )
    finally:
        _server.sub_agent_registry.unregister(plan_id, handle)


def _mark_hitl_wait_progress(plan_id: str, handle) -> None:
    """Say "the round is alive" where the watchdog looks for it.

    ``mark_progress`` refreshes the handle's ``last_progress_ts`` and
    carries the stage.  It is a no-op for a handle that is no longer
    registered, so a wait whose handle was cleaned up underneath it
    does not raise — it simply stops being visible.
    """
    try:
        _server.sub_agent_registry.mark_progress(
            plan_id, handle, stage=HITL_WAIT_STAGE
        )
    except Exception:  # noqa: BLE001 — a beat that fails is not a wait that fails
        _server.logger.exception(
            "[hitl_wait] the progress mark failed plan=%s", plan_id,
        )


def _pause_verification_for_human(
    plan_id: str, decision: Decision, round_number: Optional[int]
) -> None:
    """Rest the round on the question that is waiting for a human.

    The *round* stops; the *plan* does not.  Three things say so:

    * the **in-memory status** becomes ``paused``, so the watchdog stops
      watching a round that is not running.  A round that returned with
      its status still ``running`` is a round whose thread is dead, and
      the watchdog reads that as a dead round and fails the plan;
    * the **phase** returns to ``verification`` — the same resting
      phase the operator's stop uses — so the loop's fallback does not
      stamp the plan ``completed`` while it waits for an answer;
    * the **routing row** follows the phase, for the same reason the
      stop path moves it.

    The pause checkpoint itself is *not* written here: the watchdog
    tick owns that document, and it writes the moment it pauses the
    question — which is what names the question the round was waiting
    for.
    """
    _server.logger.warning(
        "[hitl_wait] round %s stopped — waiting for a human plan=%s "
        "decision=%s status=%s",
        round_number, plan_id, decision.decision_id, decision.status,
    )

    state = _server._legacy_round_record(plan_id)
    if state:
        state["verification_status"] = HITL_WAIT_VERIFICATION_STATUS
        state["stop_reason"] = f"hitl_wait:{decision.status}"
        state["updated_at"] = datetime.now().isoformat()

    try:
        _server.PlanState(_server._plan_dir(plan_id)).transition_to(
            "verification"
        )
    except Exception:  # noqa: BLE001 — a phase that cannot move is not a reason to crash
        _server.logger.exception(
            "[hitl_wait] the phase could not be moved to 'verification' "
            "plan=%s", plan_id,
        )

    try:
        from state_machine.db.connection import open as _open_db_pause
        from state_machine.db.schema import migrate as _migrate_pause
        from state_machine.repositories.routing_repository import (
            RoutingRepository as _RoutingRepoPause,
        )

        conn = _open_db_pause(_server._state_db_path())
        try:
            _migrate_pause(conn)
            _RoutingRepoPause(conn).try_mark_phase(
                plan_id,
                (
                    "verification_running",
                    "verification_rerunning",
                    "verification_repairing",
                ),
                "verification",
            )
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — the routing row is a mirror, not the truth
        _server.logger.exception(
            "[hitl_wait] the routing phase could not be moved to "
            "'verification' plan=%s", plan_id,
        )


#: The actor recorded when the watchdog takes a dead round's plan away.
#:
#: "Who did this" is not decoration: a release that takes the plan away
#: from a round by hand, and a mark that writes a round off, both have
#: to be answerable afterwards.
_WATCHDOG_ACTOR = "verification_watchdog"


def _workflow_lease_holder_token(plan_dir: Optional[Path]) -> str:
    """The token the plan's workflow lease is held under, or ``""``.

    The lease file is the only place the holder's own name is written
    down, so it is the only place the watchdog can learn it.  A lease
    that is missing, unreadable, or carries no token names no holder:
    there is then nothing to release, and the caller is told so rather
    than being handed a token it would have to guess.
    """
    if plan_dir is None:
        return ""
    try:
        holder = _read_verification_workflow_lease(
            _verification_workflow_lease_path(plan_dir),
        )
    except Exception:  # noqa: BLE001 — an unreadable lease names no holder
        _server.logger.exception(
            "[verification_watchdog] the workflow lease could not be read "
            "plan=%s", plan_dir,
        )
        return ""
    return str((holder or {}).get("round_token") or "").strip()


def _force_release_dead_round_lease(
    plan_id: str,
    plan_dir: Optional[Path],
    round_token: str,
    stop_reason: str,
) -> bool:
    """Take the dead round's workflow lease away — if it is really its lease.

    The lease is the plan's "one round at a time" lock, and it is
    released by exactly one thing: the holder's own ``release()``, which
    acts only on a file that still carries ITS OWN token.  A round that
    was killed never runs that ``release()``, so the lease outlives it
    and the next round of the plan is refused with ``round_conflict``
    for as long as the file is there.

    Three cases, and only one of them releases anything:

    * the lease file carries **this round's** token → it is released by
      force, with the actor and the reason written down;
    * the lease file carries **another round's** token → it is left
      exactly as it is.  Somebody else's lease is not this watchdog's
      to take: a round that took the plan over while this one was being
      judged dead is the LIVE round now, and displacing it would be a
      second — and worse — split-brain;
    * there is **no lease** (missing, unreadable, or carrying no token)
      → there is nothing to release, and the plan is already free.

    Never raises: a lease that cannot be taken away must not cost the
    plan its terminal state.
    """
    if plan_dir is None:
        _server.logger.warning(
            "[verification_watchdog] no plan dir — the workflow lease was "
            "not released plan=%s", plan_id,
        )
        return False

    holder_token = _workflow_lease_holder_token(plan_dir)
    if not holder_token:
        _server.logger.warning(
            "[verification_watchdog] no lease holder token — the workflow "
            "lease was not released plan=%s round=%s", plan_id, round_token,
        )
        return False

    if holder_token != round_token:
        _server.logger.warning(
            "[verification_watchdog] the workflow lease belongs to another "
            "round — it was not released plan=%s round=%s holder=%s",
            plan_id, round_token, holder_token,
        )
        return False

    try:
        released = force_release_verification_workflow_lease(
            plan_dir,
            expected_token=holder_token,
            actor=_WATCHDOG_ACTOR,
            reason=stop_reason,
            # The holder was just cleaned up: it is not going to give the
            # plan back by itself, and the heartbeat thread that runs
            # this must not stall for the wait the force release offers
            # by default.
            wait_seconds=0.0,
        )
    except Exception:  # noqa: BLE001 — a lease that stays is not a verdict
        _server.logger.exception(
            "[verification_watchdog] the workflow lease could not be "
            "released plan=%s round=%s", plan_id, round_token,
        )
        return False
    return bool(released)


def _run_verification_death_sequence(
    plan_id: str,
    stop_reason: str,
    running_vp_ids: List[str],
    round_token: str,
) -> Dict[str, Any]:
    """Stop the round that was just judged dead, and give the plan back.

    Writing the terminal state is not the same as the round being dead.
    A round judged dead while it is still running goes on running: its
    LLM call returns, its code carries on, and it spends the plan's
    money long after the plan was written off.  On 2026-10-31 that is
    what kept an LLM call alive for 1h46m after the plan that made it
    had already been stamped ``failed`` — "declared dead" and "still
    running" side by side, for an hour and three quarters.

    So the judgement comes with three acts, in this order:

    1. **cleanup** — kill what the round left behind: its own
       coding-tool child, the registered sub-agent handles and the
       disowned ``pytest`` orphans.  The scope is the ROUND, named by
       its token: the rounds of one plan share one plan directory, so
       "the plan" would take the next round's processes with it.
    2. **force release** — hand the plan's workflow lease back.  A lease
       is released by its holder's own ``release()``, so a killed round
       never gives it back, and the next round of the plan is refused
       with ``round_conflict`` for as long as the file is there.  The
       lease is only taken away when it really is this round's lease.
    3. **invalidate** — write the durable mark.  The round may still be
       running (its LLM call is in flight), and the mark is what tells
       it, when it wakes up, that it has been written off: it may not
       take the plan's lease again, and it may not write a terminal
       state for a plan that has moved past it.

    Every step is best-effort and every step is logged.  A cleanup that
    fails, a lease that cannot be read, a mark that cannot be written:
    none of them may stop the terminal state from being written.  The
    plan has to learn that its round died, whatever else went wrong.

    Returns a record of what was done — for the log and for the tests.
    """
    record: Dict[str, Any] = {
        "round_token": round_token,
        "stop_reason": stop_reason,
        "cleaned": False,
        "lease_released": False,
        "invalidated": False,
    }

    try:
        plan_dir: Optional[Path] = _server._plan_dir(plan_id)
    except Exception:  # noqa: BLE001 — a plan without a directory is rare
        _server.logger.exception(
            "[verification_watchdog] the plan dir could not be resolved "
            "plan=%s", plan_id,
        )
        plan_dir = None

    # 1. The cleanup, scoped to the round by its token.
    try:
        _server._cleanup_dead_verification_processes(
            plan_id, list(running_vp_ids), round_token=round_token,
        )
        record["cleaned"] = True
    except Exception:  # noqa: BLE001 — a kill that failed is not a verdict
        _server.logger.exception(
            "[verification_watchdog] the dead round's processes could not "
            "be cleaned up plan=%s round=%s", plan_id, round_token,
        )

    # 2. The lease — this round's lease, and only this round's lease.
    record["lease_released"] = _force_release_dead_round_lease(
        plan_id, plan_dir, round_token, stop_reason,
    )

    # 3. The mark.
    if not round_token:
        _server.logger.warning(
            "[verification_watchdog] the dead round has no token — there is "
            "nothing to invalidate plan=%s stop_reason=%s",
            plan_id, stop_reason,
        )
    elif plan_dir is None:
        _server.logger.warning(
            "[verification_watchdog] the dead round has no plan dir — there "
            "is nothing to invalidate plan=%s round=%s", plan_id, round_token,
        )
    else:
        try:
            zombie_rounds.invalidate(
                plan_dir, round_token,
                reason=stop_reason, actor=_WATCHDOG_ACTOR,
            )
            record["invalidated"] = True
        except Exception:  # noqa: BLE001 — the mark is bookkeeping
            _server.logger.exception(
                "[verification_watchdog] the dead round could not be "
                "invalidated plan=%s round=%s", plan_id, round_token,
            )

    _server.logger.warning(
        "[verification_watchdog] death sequence plan=%s round=%s "
        "stop_reason=%s cleaned=%s lease_released=%s invalidated=%s",
        plan_id, round_token, stop_reason,
        record["cleaned"], record["lease_released"], record["invalidated"],
    )
    return record


#: The event the dispatch writes into ``execution.log`` once per interval
#: while it waits on a provider (2026-11-01).
#:
#: It is a HEARTBEAT, not progress.  It says "the query is still in
#: flight" and nothing more: a round whose only evidence is this
#: heartbeat has not been seen to make progress — it has only been seen
#: to be waiting.  So the heartbeat may not keep such a round alive
#: forever (2026-11-11).
_PROGRESS_HEARTBEAT_EVENT = "coding_query_progress"

#: How much of the tail of ``execution.log`` is read at a time.  The
#: watchdog wants the log's LAST lines, and a plan's execution log runs
#: to megabytes over a long round — reading it whole on every tick
#: would cost the server more than the watchdog's verdict is worth.
_EXECUTION_LOG_TAIL_CHUNK_BYTES = 256 * 1024

#: The files the round writes its progress to.  The newest mtime among
#: them is the round's last real ACTIVITY — the moment a progress
#: heartbeat's span is measured from (see ``_execution_log_anchor``).
#:
#: 2026-11-11: the round's OWN files joined the anchor.  A long coding
#: query writes nothing but its heartbeat while it waits, and that
#: heartbeat's span used to be measured from the round's own start: a
#: round that had been running for two hours was therefore measured as
#: "no activity for two hours" the moment it had nothing but a
#: heartbeat, its heartbeat was discounted for sitting outside the hard
#: ceiling, and a healthy round was written off while its query was
#: still in flight.  The round's own log says when it last really did
#: something, and that is the moment the heartbeat must be measured
#: from.  The ceiling itself is untouched: past it the heartbeat still
#: stops renewing the round's life.
_ROUND_ACTIVITY_GLOBS: Tuple[str, ...] = (
    "logs/verification_*.log",
    "logs/vp_attempts/*.log",
    "logs/repair_*.log",
    "verification_execution_results.json",
)


def _execution_log_entry_ts(entry: Dict[str, Any]) -> Optional[float]:
    """The epoch an ``execution.log`` entry carries, or ``None``.

    The logger writes ``datetime.utcnow().isoformat()`` — a NAIVE UTC
    stamp — so a stamp without a zone is read as UTC.  Reading it as
    local time would move every timestamp by the machine's offset (this
    one runs at UTC+8), and the watchdog would then measure the age of
    the wrong moment.
    """
    raw = entry.get("ts")
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def _iter_execution_log_lines_backwards(path: Path) -> Iterable[str]:
    """The lines of ``path``, NEWEST first.

    The log is appended to and never rewritten, so its last lines are
    the ones that were written last — and they are the only ones the
    watchdog needs.  Reading from the end keeps the cost of the verdict
    proportional to the tail rather than to the size of the log.
    """
    try:
        handle = open(path, "rb")
    except OSError:
        return
    with handle:
        try:
            handle.seek(0, os.SEEK_END)
        except OSError:
            return
        position = handle.tell()
        remainder = b""
        while position > 0:
            read_size = min(_EXECUTION_LOG_TAIL_CHUNK_BYTES, position)
            position -= read_size
            handle.seek(position)
            try:
                remainder = handle.read(read_size) + remainder
            except OSError:
                return
            pieces = remainder.split(b"\n")
            # The first piece may be a partial line: it belongs to the
            # chunk before this one, so it is carried over.
            remainder = pieces[0]
            for raw_line in reversed(pieces[1:]):
                yield raw_line.decode("utf-8", errors="replace")
        if remainder:
            yield remainder.decode("utf-8", errors="replace")


def _execution_log_liveness_ts(
    plan_dir: Path,
    round_started_ts: Optional[float],
) -> Tuple[Optional[float], Optional[float]]:
    """The two timestamps ``execution.log`` carries about the round.

    Returns ``(last_non_progress_ts, last_progress_ts)`` — the epoch of
    the newest line that is NOT a progress heartbeat, and the epoch of
    the newest progress heartbeat.  Either may be ``None``.

    The log is read from the back and the walk stops as soon as both
    kinds have been seen: the newest line of each kind is the one that
    was written last, and a log with a hundred thousand lines must not
    cost the watchdog a tick to read.

    ``round_started_ts`` is the round's own start.  It does NOT filter
    the lines — a line says what it says, and the caller decides what
    to make of it.  It is the anchor's fallback (the point a
    heartbeat's span is measured from when the log carries no real
    event of its own), and it is taken here so that the anchor chain
    lives in one place.

    A log that is missing, empty, or made of lines that cannot be read
    reports nothing, and the caller falls back to the evidence it used
    before this function existed.
    """
    last_non_progress_ts: Optional[float] = None
    last_progress_ts: Optional[float] = None
    for raw_line in _iter_execution_log_lines_backwards(
        plan_dir / "execution.log",
    ):
        line = raw_line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        ts = _execution_log_entry_ts(entry)
        if ts is None:
            continue
        if entry.get("event") == _PROGRESS_HEARTBEAT_EVENT:
            if last_progress_ts is None:
                last_progress_ts = ts
        elif last_non_progress_ts is None:
            last_non_progress_ts = ts
        if last_non_progress_ts is not None and last_progress_ts is not None:
            break
    return (last_non_progress_ts, last_progress_ts)


def _round_activity_ts(plan_dir: Path) -> Optional[float]:
    """The moment the round last really did something.

    The newest mtime among the files the round writes its progress to
    (``_ROUND_ACTIVITY_GLOBS``): its own round log, the per-VP attempt
    logs, the repair round's log and the execution results.  ``None``
    when the round has written none of them — the anchor then falls
    back to the round's own start.

    This is the round's own account of its activity, and it is measured
    BEFORE the watchdog's staleness ladder reads the same files, so the
    heartbeat is measured against it (see ``_execution_log_anchor``).
    """
    mtimes = [
        mtime for mtime in (
            _server._latest_mtime(plan_dir, pattern)
            for pattern in _ROUND_ACTIVITY_GLOBS
        ) if mtime is not None
    ]
    return max(mtimes) if mtimes else None


def _execution_log_anchor(
    last_non_progress_ts: Optional[float],
    activity_ts: Optional[float],
    round_started_ts: Optional[float],
) -> float:
    """The point a progress heartbeat's span is measured from.

    The round's last REAL activity: the newest of the round's last
    non-progress event in ``execution.log``, the moment the round last
    wrote one of its own files (``activity_ts``) and the round's own
    start.  The round's start is the FLOOR rather than the sole
    fallback: a round that has begun has done something, and an event
    left in ``execution.log`` by an earlier round says nothing about
    this one.

    With none of them, now — which lets the heartbeat count for as
    long as it lasts: nothing is known about the round, so nothing may
    be concluded against it.
    """
    candidates = [
        ts for ts in (last_non_progress_ts, activity_ts, round_started_ts)
        if ts is not None
    ]
    if candidates:
        return max(candidates)
    return time.time()


def _execution_log_evidence_ts(
    plan_dir: Path,
    round_started_ts: Optional[float],
) -> Optional[float]:
    """The moment ``execution.log`` last proved that the round was alive.

    ``None`` when the log says nothing at all (missing, unreadable) —
    the caller then decides on its other evidence, exactly as it did
    before this function existed.

    The file's mtime is the moment the file was last written, and a
    write is evidence — UNLESS the last write was the progress
    heartbeat.  The heartbeat writes the file every 60 s for as long as
    the dispatch is in flight, and a dispatch waiting on a provider is
    in flight for hours, so an mtime that a heartbeat refreshed says
    "the request is still in flight" and nothing about whether the
    ROUND is going anywhere.  On 2026-11-09 that is exactly what a
    48274 s round looked like: alive, because its heartbeat kept
    touching the file, and stuck, because nothing else ever did.

    So the heartbeat is MEASURED rather than trusted: it counts as
    evidence only while it is within the hard ceiling of the round's
    last real activity.  Past the ceiling it stops renewing the
    round's life, and the round falls back on the age it had when it
    last really did something.

    2026-11-11: that ceiling is measured from the round's last real
    ACTIVITY, not from the round's start alone — the newest of the
    round's last non-progress event in ``execution.log``, the newest of
    the files the round writes to (``_round_activity_ts``) and the
    round's own start.  Measuring it from the start alone condemned
    healthy rounds: a round that had been running for two hours and had
    written its own log 33 minutes earlier was measured as "nothing at
    all for two hours", its heartbeat was discounted for sitting
    outside the hard ceiling, and the round was written off while its
    query was still in flight.  The ceiling is untouched: past the
    round's last real activity the heartbeat still stops renewing the
    round's life.
    """
    last_non_progress_ts, last_progress_ts = _execution_log_liveness_ts(
        plan_dir, round_started_ts,
    )
    try:
        mtime: Optional[float] = (plan_dir / "execution.log").stat().st_mtime
    except OSError:
        mtime = None

    # Did the LAST write come from a heartbeat?  The newer of the two
    # timestamps is the newer write, so the heartbeat wrote last when it
    # is the newer of the two (or when it is the only one there is).
    heartbeat_wrote_last = (
        last_progress_ts is not None
        and (
            last_non_progress_ts is None
            or last_progress_ts >= last_non_progress_ts
        )
    )

    evidence: Optional[float] = None
    if mtime is not None and not heartbeat_wrote_last:
        # The last write was a real event: the file's mtime is that
        # event's write, and it is evidence as it always was.
        evidence = mtime
    if last_progress_ts is not None:
        anchor = _execution_log_anchor(
            last_non_progress_ts,
            _round_activity_ts(plan_dir),
            round_started_ts,
        )
        if last_progress_ts - anchor <= _server.VERIFICATION_HARD_STALE_SECONDS:
            evidence = (
                last_progress_ts if evidence is None
                else max(evidence, last_progress_ts)
            )
        elif evidence is None:
            # The heartbeat is outside the ceiling: it no longer renews
            # the round's life, and the round is as old as the last
            # thing it really did.
            evidence = anchor
    return evidence


# ---------------------------------------------------------------------------
# The round's own exit status (2026-11-13, process facts first)
# ---------------------------------------------------------------------------
#
# A verification round runs in a child process (see
# ``verification_worker.py``), so the round's death is not something to
# be inferred — it is something the kernel knows and the parent can
# read: ``waitpid`` / ``Popen.poll()`` give the exit code, and a child
# the kernel killed gives the signal that killed it.
#
# The two inferences the watchdog used to make — "the heartbeat expired"
# and "the log went quiet" — are still here, but they are **fallbacks**:
# they are consulted only while the child has not said anything.  A
# child that has exited has already said how the round ended, and that
# is a fact; a quiet log is a guess about a process nobody has asked.


@dataclass(frozen=True)
class WorkerExitFact:
    """What the round's own process said when it ended.

    Attributes:
        exit_code: The code the parent reads: the child's own code, or
            ``128 + signal`` for a child the kernel killed.
        signal: The signal that killed it, or ``None`` when it exited
            on its own.
        stop_reason: The reason the round is over, or ``None`` when the
            round ended **normally** — a round that reached a verdict is
            not a death, and the watchdog must not write one over it.
    """

    exit_code: int
    signal: Optional[int]
    stop_reason: Optional[str]


def _worker_exit_fact(returncode: int) -> WorkerExitFact:
    """Read one child's raw status into a fact.

    The conventions are the ones :mod:`executor_runtime` writes to the
    ledger: a child the kernel killed reports a **negative** status
    (``-15`` for SIGTERM) and the ledger's code for it is ``128 +
    signal``; a child that exited on its own reports its own code and
    no signal.
    """
    raw = int(returncode)
    if raw < 0:
        killed_by = -raw
        return WorkerExitFact(
            exit_code=128 + killed_by,
            signal=killed_by,
            stop_reason="verification_worker_killed",
        )
    return WorkerExitFact(
        exit_code=raw,
        signal=None,
        stop_reason=(None if raw == 0 else "verification_worker_failed"),
    )


def _verification_process_fact(plan_id: str) -> Optional[WorkerExitFact]:
    """The round's own exit status — or ``None`` while it lives.

    ``None`` means the child has not exited: there is no fact to read,
    and the watchdog has to fall back on what it can infer.  A child
    that exited **normally** (``0``) produces a fact with no stop
    reason: the round reached a verdict, and the verdict is not a
    death.
    """
    handle = _server._verification_handle(plan_id)
    if not isinstance(handle, dict):
        return None
    process = handle.get("process")
    if process is None:
        return None
    try:
        code = process.poll()
    except Exception:  # noqa: BLE001 — a poll that fails says nothing
        return None
    if code is None:
        return None
    return _worker_exit_fact(int(code))


def _verification_death_reason(
    process_fact: Optional[WorkerExitFact],
    *,
    thread_dead: bool = False,
    stale_reason: Optional[str] = None,
) -> Optional[str]:
    """The reason the round is over — the process fact first.

    The order **is** the constraint:

    1. the child's own exit status — a fact;
    2. the thread's death — an inference, but an immediate one;
    3. the log's / results' silence — an inference, and a time-windowed
       one.

    A fact beats an inference, and an inference is only ever reached
    while the child has not said anything.  A round whose worker exited
    with code 7 is a failed round, not a stale-log round, and the
    verdict has to say which one it was.
    """
    if process_fact is not None and process_fact.stop_reason:
        return process_fact.stop_reason
    if thread_dead:
        return "verification_thread_died_unexpectedly"
    if stale_reason:
        return stale_reason
    return None


def _reap_delegated_round(plan_id: str, state: Any) -> None:
    """Conclude a delegated round — if its child has said anything.

    A delegated round's record is a handle record: a process, a token,
    a generation and a start time.  There is no thread to ask and no
    status string to read, so the watchdog's question is exactly one:
    **has the child exited?**

    - It has not → nothing may be concluded.  A quiet log is an
      inference, and an inference must not end a round that is still
      running.
    - It has → the exit status is the fact, and the parent's
      :func:`routes.verification.reap_verification_round` writes the
      ending from it (the child's facts first, then the authoritative
      terminal, then the authority's generation retirement).

    The import is late on purpose: ``routes.verification`` imports
    this module, so a module-level import would be a cycle.
    """
    try:
        from routes import verification as _routes_verification
    except Exception:  # noqa: BLE001 — without the parent half we cannot end
        _server.logger.exception(
            "[verification] the delegated round's parent half is missing "
            "plan=%s", plan_id,
        )
        return
    try:
        outcome = _routes_verification.reap_verification_round(plan_id, state)
    except Exception:  # noqa: BLE001 — a failed reap must not kill the tick
        _server.logger.exception(
            "[verification] the delegated round could not be concluded "
            "plan=%s", plan_id,
        )
        return
    if outcome is None:
        # The child is still running: it has said nothing yet.
        return
    _server.logger.info(
        "[verification] delegated round concluded from the child's exit "
        "plan=%s status=%s exit_code=%s",
        plan_id, outcome.get("status"), outcome.get("exit_code"),
    )

def _plan_parked_for_quota(plan_id: str) -> bool:
    """Is this plan parked because of quota?

    A parked plan is WAITING, not dead.  On 2026-11-15 a repair
    execution that ran out of capacity was parked under
    ``waiting_for_quota``, and twenty-one seconds later the verification
    watchdog wrote ``verification_thread_died_unexpectedly`` onto the
    plan.  The reason was structural: the death latch asked whether an
    execution was IN FLIGHT for this plan, and a parked execution is not
    in flight — its status is not ``running`` and it has no process — so
    the hand-off branch was skipped and the ended thread was read as a
    death.  A park is not a failure (arch decision R1), and the latch
    has to be able to tell the two apart.

    So the latch asks THIS question, and it asks it of the two places
    the park is written down:

    * the executor's own in-memory record (``_execution_state``), which
      says ``waiting_for_quota`` from the moment the park happens;
    * the durable ``plan_execution`` row, which says the same thing
      after a restart, read through the shared reader
      (:func:`quota_resume.plan_parked`) that owns the decision of what
      a parked row is.

    Either answer is enough.  The in-memory one is asked first because
    it is free, and the durable one is asked second because it is the
    truth — a plan parked before the process restarted has no in-memory
    record at all, and a plan parked in this process may not have
    reached the database yet.

    Args:
        plan_id: the plan to ask about.

    Returns:
        Whether the plan is parked because of quota.

    Raises:
        Whatever the durable read raises.  That decision is the
        caller's: the death latch treats an unreadable park as "not
        parked", because a doubt must never become a licence to leave a
        dead round running.
    """
    record = _server._execution_state.get(plan_id)
    if isinstance(record, dict):
        status = str(record.get("status") or "").strip().lower()
        if status == QUOTA_WAIT_PHASE:
            return True

    from state_machine.db.connection import open as open_db

    conn = open_db(_server._state_db_path())
    try:
        return bool(quota_resume.plan_parked(conn, plan_id))
    finally:
        conn.close()


def _round_start_anchor(state: dict) -> Optional[float]:
    """The moment THIS round began — the anchor for everything the
    watchdog measures about it.

    2026-12-30 (the 12:08 incident).  The watchdog used to measure a
    round's silence against **the plan directory**: the newest mtime
    among the files the plan ever wrote.  A plan directory is shared by
    every round the plan ever ran, so the moment a new round begins the
    newest file in it is the PREVIOUS round's log — and a round that had
    been running for 82 s was condemned on the strength of a log file
    63 hours old (``age=229149.9s``, ``verification_log_stale``).

    The anchor is the round's own start, and it is read from the same
    field the startup-grace guard already reads
    (``started_at_ts``, with the ISO ``started_at`` as its fallback), so
    there is ONE answer to "when did this round begin" and the grace
    guard and the staleness ladder cannot disagree about it.

    ``None`` when the record carries no usable start stamp: a legacy
    record without ``started_at`` keeps the old behaviour (the grace
    guard is skipped), and the staleness ladder — which only runs past
    the grace guard — never sees ``None`` either.
    """
    started_at_ts = state.get("started_at_ts")
    if started_at_ts is None:
        # Legacy state dict without the cached epoch float — derive it
        # lazily from the ISO timestamp. Missing / malformed → skip
        # this check entirely (better to under-protect than to crash
        # on a clock string we don't recognise).
        iso_started = state.get("started_at")
        if iso_started:
            try:
                started_at_ts = datetime.fromisoformat(iso_started).timestamp()
            except ValueError:
                started_at_ts = None
            if started_at_ts is not None:
                state["started_at_ts"] = started_at_ts
    return started_at_ts


def _lazy_check_verification(plan_id: str) -> None:
    """Probe a single running verification by inspecting its background thread
    AND the freshness of its log / results files.

    Detection ladder (any one match → ``stop_reason`` set → CAS to
    ``failed`` via ``_persist_verification_terminal``):

    - ``thread.is_alive()`` returns ``False`` →
      ``stop_reason = "verification_thread_died_unexpectedly"``
    - ``plans/{id}/logs/verification_*.log`` mtime older than
      ``VERIFICATION_WATCHDOG_STALENESS_SECONDS`` →
      ``stop_reason = "verification_log_stale"``
    - ``plans/{id}/verification_execution_results.json`` mtime older than
      ``VERIFICATION_WATCHDOG_STALENESS_SECONDS`` →
      ``stop_reason = "verification_results_stale"``

    2026-11-02: every staleness judgement is recorded with the
    heartbeat evidence that goes with it — whether a coding-query
    heartbeat was seen, how old it was, and the threshold the
    judgement was made against (see
    :func:`_verification_stale_event` and
    ``_VERIFICATION_STALE_EVENTS``).  A round that was waiting on a
    provider and one that was wedged look identical to a watchdog that
    only sees silence; the record is what tells them apart afterwards.

    2026-09-06:
    The previous implementation only flipped the in-memory state via
    ``_mark_verification_failed_dead`` and never advanced
    ``plan_routing.current_phase`` out of ``verification_*``. A plan whose
    orchestrator thread died silently (or got stuck waiting on a
    subprocess that the thread itself didn't own) would stay at
    ``verification_running`` forever, Feishu cards would render
    "still verifying" while the actual work was long dead. The fix is
    twofold: (1) widen the detection ladder to include log/results
    staleness — ``thread.is_alive()`` is unreliable for threads blocked
    on I/O; (2) call ``_persist_verification_terminal`` (which does the
    SQL CAS on ``plan_routing.current_phase`` and fires
    ``KIND_PLAN_CLOSED``) so the stuck plan transitions to ``failed``
    automatically.
    The original in-memory side effect is preserved for back-compat.

    Dedup: a per-plan "last action" timestamp in ``_WATCHDOG_STATS``
    prevents the lazy check (which runs every ``HEARTBEAT_INTERVAL``
    ticks) from firing the same ``_persist_verification_terminal``
    twice in quick succession. The CAS itself is already idempotent
    (``_persist_verification_terminal`` swallows ``ConflictError``),
    but the dedup also prevents the watchdog from emitting duplicate
    ``KIND_PLAN_CLOSED`` events on the state bus — duplicate events
    would each trigger a Feishu card rebuild and push.

    2026-09-07 observability: the lazy check now logs its entry,
    every detection-ladder probe result, and the final CAS action
    with the stop_reason. These are the canonical "what did the
    watchdog see" breadcrumbs for post-mortems on plans that look
    stuck at ``verification_running`` — operators should be able to
    grep ``[verification_watchdog]`` in server.log and reconstruct
    the detection decision per tick.

    2026-10-22: the tick now also owns the plan's human-in-the-loop
    deadlines, and it does so **before** the detection ladder, in this
    order:

    * the expiry sweep (``hitl.service.expire_due``) resolves the
      ``auto`` questions whose deadline has passed — a round waiting
      for a human must not keep waiting on a question that already has
      an answer;
    * a ``strict`` question whose deadline passed is *paused* rather
      than answered (see :func:`_handle_hitl_strict_timeout`).  There
      is no default answer the backend may use in a human's place, so
      the round stops here: the plan's phase does not advance, and the
      pause is recorded in ``pause_state.json`` so the round can be
      resumed once a human answers.  The question has to be the round's
      own for that: a question the *executor* asked is left ``pending``
      and keeps the executor's gate holding its task and the tasks
      downstream of it.

    Both are best-effort: a failure is logged and the tick carries on.

    2026-11-01: a verdict is not a death.  When the ladder fires, the
    round is not merely *written off* — it is **stopped**, and the plan
    is given back: the round's own processes are killed, the plan's
    workflow lease is released, and the round is marked invalid so that
    it cannot come back for either.  That is the death sequence
    (:func:`_run_verification_death_sequence`), and it runs for EVERY
    stop reason — not only for the hard-cap branch.  The order is
    cleanup → force release → invalidate → the terminal write, and the
    terminal write names no round: the watchdog is the thing that
    DECLARES the death, so the mark it has just written must not
    refuse its own verdict.

    2026-11-15: and a park is not a death either.  The thread-death
    branch asks two questions before it declares a round dead — "is a
    repair execution still in flight?" (the hand-off) and "is this plan
    parked for quota?" — and a plan that is WAITING for capacity answers
    the second one.  It has to: a parked execution is not in flight, so
    without the second question a parked plan fell through the hand-off
    branch and was written off (2026-11-15 09:12, a plan parked at
    09:12 and dead 21 seconds later).  The staleness rungs and the
    death sequence are unchanged.
    """
    paused_decision_id = _sweep_round_deadlines(plan_id)

    # 2026-11-20 (process facts first): a DELEGATED round's record is a
    # handle record, and it lives in the handle table.  There is no
    # status string to read and no thread to ask, so the whole ladder
    # below is replaced by one question: has the child exited?  Its
    # answer is the fact the ending is written from.
    #
    # A child that is still running has said nothing yet, so nothing may
    # be concluded about the round — a quiet log is an inference, and an
    # inference must not end a round that is still going.
    handle_record = _server._verification_state.get(plan_id)
    if isinstance(handle_record, dict) and _server._process_of(handle_record) is not None:
        # 2026-12-16: the parent is waiting for this round and judges it
        # itself.  The watchdog must not conclude it — the ending it would
        # write comes from a report nobody judged, and a measured-but-
        # unjudged round has no verdict to write down.  This is the SAME
        # rule as the watcher guard in ``server._watcher_tick`` (VP-013):
        # the exit fact is the kernel's and is written once, but the
        # ENDING belongs to the parent.
        #
        # The guard was missing here, and the missing guard was the whole
        # defect: the watcher walks the legacy table first and calls this
        # function for every plan in it, so a plan that has BOTH a legacy
        # record (the auto-loop writes one) and a handle record (the
        # delegated round) was reaped from here — before the parent had
        # judged the report it was waiting for.  The parent's own waiter
        # claim was in force the whole time; nothing asked about it.
        if _server._verification_round_is_waited_for(plan_id):
            return
        _reap_delegated_round(plan_id, handle_record)
        return

    # The legacy in-process round: a thread has no exit status, so the
    # ladder below is the only thing that can say anything about it.
    state = _legacy_round_record(plan_id)
    if not state:
        return
    status = state.get("verification_status")
    if status in _VERIFICATION_DIVERGENT_MEMORY_STATUSES:
        # 2026-11-11: the round already reached its verdict, but the
        # plan's own row may still say "running" (the divergence).  The
        # detection ladder below judges DEAD rounds, and this one is
        # not dead — it is finished.  So the ladder must not run: it
        # would either re-judge a finished round as dead (a second
        # death sequence, a second ``plan_closed``) or miss the verdict
        # entirely.  The reconciliation writes the verdict the round
        # decided on, and the tick ends there.
        _reconcile_divergent_verdict(plan_id, state)
        return
    if status != "running":
        return

    if paused_decision_id is not None:
        # The round is waiting for a human, not dead.  Nothing below
        # this line may fire: the ladder would read the round's
        # silence as a dead round and advance the plan's phase out of
        # verification — which is exactly what a strict timeout must
        # not do.
        _server.logger.warning(
            "[verification_watchdog] strict timeout — the round is paused "
            "plan=%s decision=%s",
            plan_id, paused_decision_id,
        )
        return

    _server.logger.debug(
        "[verification_watchdog] tick plan=%s round=%s status=%s",
        plan_id,
        state.get("verification_round"),
        state.get("verification_status"),
    )

    stop_reason: Optional[str] = None
    # The VPs the ladder found in flight.  They are handed to the death
    # sequence, which kills them together with the rest of what the
    # round left behind.
    running_vp_ids: List[str] = []

    # --- Detection ladder ---
    # 2026-11-13 (process facts first): the FIRST rung is the round's
    # own process.  A round that runs in a child process has an exit
    # status, and that status is a fact — the kernel knows how the
    # round ended and the parent can read it with ``waitpid`` /
    # ``Popen.poll()``.  The rungs below it — the thread's death and
    # the log's silence — are inferences, and an inference is only ever
    # reached while the child has not said anything.
    _process_fact = _verification_process_fact(plan_id)

    # Thread-death is an immediate, unambiguous signal — if the
    # ``thread`` attribute refers to a Python Thread object that has
    # exited (or was never started), the verification cannot make any
    # more forward progress regardless of the grace period below.
    # Apply the grace-period guard only to the staleness checks
    # (which are intrinsically time-windowed signals).
    thread = state.get("thread")
    # Optimistic default: a missing/odd thread object (test doubles, a
    # recovered entry whose thread was never bound) must not be treated
    # as dead — see the AttributeError branch below.
    #
    # 2026-12-27: **a RECOVERED entry is the one exception.**  It is a
    # ghost: the process that was running the round is gone (that is
    # what "recovered" means — the entry was rebuilt from the row on
    # disk), and its ``thread`` was never bound.  The optimistic default
    # therefore said "alive" about a round nobody was running, and the
    # ladder's post-execution branch held the plan for the whole hard
    # cap (3600s) — an hour of "stale hold", every 30 seconds, for a
    # plan whose round was not running at all and was not queued either.
    # The ghost is judged as what it is: a round that is not running.
    #
    # The exception is the one that carries the **shutdown evidence**
    # (``resumed_from_shutdown``): a plan whose round the server's own
    # shutdown took down is waiting for the scheduler, and waiting is
    # not running.  A recovered entry WITHOUT that evidence is a plan
    # that may still be resumed by a person, and it keeps the old
    # behaviour — see the branch below.
    thread_alive = True
    if _process_fact is not None and _process_fact.stop_reason:
        # The child has exited and said how.  That ends the ladder here:
        # the log's silence is a guess about a process nobody asked, and
        # a guess must not overwrite what the kernel said.
        stop_reason = _process_fact.stop_reason
        _server.logger.warning(
            "[verification_watchdog] the round's process exited plan=%s "
            "exit_code=%s signal=%s reason=%s",
            plan_id, _process_fact.exit_code, _process_fact.signal,
            stop_reason,
        )
    elif (
        state.get("recovered") is True
        and thread is None
        and state.get("resumed_from_shutdown") is True
    ):
        # The round this entry names was interrupted by the server's
        # shutdown and rebuilt from the row on disk.  Nothing of it is
        # running.
        #
        # 2026-12-27: the gate is the **shutdown evidence**, and it is
        # what keeps this branch to the case it was written for.  A
        # ``recovered`` entry is not only a shutdown's: the startup
        # scan also rebuilds one from the plan's own side-channel file
        # (``.verification_runtime.json``) when the file says "running"
        # and no checkpoint says the shutdown took the round down.  For
        # that plan the round may still be resumed by a person, and the
        # old behaviour — hold it, and give the operator an hour to
        # start it — is the right one.  Only the plan whose recovery
        # carries ``resumed_from_shutdown`` is known to be waiting for
        # the scheduler, and waiting is not running.
        #
        # A repair execution in flight is the one thing that would make
        # it alive again — the hand-off — and it is asked about first,
        # exactly as the thread-death branch asks.
        try:
            _handed_off = bool(_server._plan_execution_in_flight(plan_id))
        except Exception:  # noqa: BLE001 — a failed read is not a hand-off
            _handed_off = False
            _server.logger.exception(
                "[verification_watchdog] the in-flight execution record "
                "could not be read plan=%s", plan_id,
            )
        if _handed_off:
            _server.logger.info(
                "[verification_watchdog] the recovered round of plan %s is "
                "handed off — a repair execution is still in flight",
                plan_id,
            )
            return
        # 2026-12-27: a park is not a death (arch decision R1, the
        # 2026-11-15 post-mortem), and the thread-death branch below
        # asks the park question before it judges anything.  The
        # recovered round asks it too: a plan that is waiting for a
        # quota window is waiting, not dead — and a plan parked for
        # capacity is not the plan this branch was written for.
        try:
            _parked = _plan_parked_for_quota(plan_id)
        except Exception:  # noqa: BLE001 — an unreadable park is no park
            _parked = False
            _server.logger.exception(
                "[verification_watchdog] the quota park could not be read "
                "— treating the recovered round as not parked plan=%s",
                plan_id,
            )
        if _parked:
            _server.logger.info(
                "[verification_watchdog] the recovered round of plan %s is "
                "parked for quota — not a death", plan_id,
            )
            return
        thread_alive = False
        stop_reason = "verification_round_recovered_not_running"
        _server.logger.warning(
            "[verification_watchdog] the recovered round of plan %s has no "
            "live thread — the round was interrupted by the server's "
            "shutdown; the plan goes back to the queue",
            plan_id,
        )
    elif thread is not None:
        try:
            thread_alive = thread.is_alive()
        except AttributeError:
            # Test doubles / fake thread objects may not implement
            # ``is_alive()``. Treat them as alive so the lazy check
            # doesn't crash or rewrite the state.
            thread_alive = True
        if not thread_alive:
            # 2026-11-10: an ended thread is NOT proof of death.  The
            # verification loop has two exits (see
            # :class:`_VerificationLoopOutcome`): a *terminal* verdict, and
            # a *hand-off* — the loop dispatched a background repair
            # execution (:func:`_run_repair_execution_async`, which spawns
            # and returns immediately) and will resume from its
            # ``on_complete`` callback.  The hand-off ends the thread
            # exactly like a verdict does, so "the thread is gone" cannot
            # tell the two apart.  It used to be read as a death, and a
            # healthy repair round was written off 26 seconds after it
            # started while the repair executor was still running.
            #
            # ``_plan_execution_in_flight`` is the ONE answer in the
            # process to "is a background execution outstanding for this
            # plan" — the same predicate the loop's own hand-off
            # recording uses.  So the ladder asks it BEFORE declaring a
            # death, and the two criteria stay in one place.
            #
            # A failure to read the record is treated as "not a
            # hand-off" — the conservative direction: a real hand-off we
            # failed to see is judged dead (the plan stops, loudly), and
            # a real death is never mistaken for a hand-off (which would
            # leave a dead round holding the plan forever, silently).
            try:
                _handed_off = bool(_server._plan_execution_in_flight(plan_id))
            except Exception:
                _handed_off = False
                _server.logger.exception(
                    "[verification_watchdog] the in-flight execution record "
                    "could not be read — treating the thread end as a death "
                    "plan=%s", plan_id,
                )
            if _handed_off:
                _server.logger.info(
                    "[verification_watchdog] thread ended in a hand-off — "
                    "a repair execution is still in flight plan=%s", plan_id,
                )
                # Not a death: no stop_reason, no death sequence, no
                # lease release, no phase change.  The plan stays as it
                # is and the repair round keeps running.
                return
            # 2026-11-15: a quota park is not a death either.  The
            # hand-off above asks whether an execution is IN FLIGHT, and
            # a parked execution is not in flight — its status is not
            # ``running`` and it has no process.  So a plan parked for
            # capacity fell through that branch and was written off
            # (2026-11-15 09:12: a plan parked at 09:12 was written off
            # 21 seconds later).  The latch asks the park question here
            # instead, where a park is a park.
            #
            # A park that cannot be read is treated as "not a park" —
            # the conservative direction, the same one the hand-off
            # takes above: a real park we failed to see is judged dead
            # (the plan stops, loudly), and a real death is never
            # mistaken for a park (which would leave a dead round
            # holding the plan for ever, silently).
            try:
                _parked = _plan_parked_for_quota(plan_id)
            except Exception:
                _parked = False
                _server.logger.exception(
                    "[verification_watchdog] the quota park could not be "
                    "read — treating the thread end as a death plan=%s",
                    plan_id,
                )
            if _parked:
                _server.logger.info(
                    "[verification_watchdog] thread ended onto a quota park "
                    "- not a death plan=%s", plan_id,
                )
                # Not a death either: the plan is waiting for capacity,
                # and the round resumes when the window reopens.  No
                # stop_reason, no death sequence, no lease release, no
                # phase change.
                return
            stop_reason = "verification_thread_died_unexpectedly"
            _server.logger.warning(
                "[verification_watchdog] thread dead plan=%s", plan_id,
            )
            # 2026-09-14: the orchestrator thread is
            # gone — nothing will collect results or unregister its
            # sub-agent processes. Kill registered LLM subprocesses and
            # orphaned VP pytest/bash NOW instead of leaving zombies
            # (the registry tick would get to them eventually, but the
            # plan is being declared dead this instant).
            #
            # 2026-11-01: the kill itself moved into the death sequence
            # (:func:`_run_verification_death_sequence`), which runs it
            # for EVERY stop reason and in a fixed order — the cleanup
            # has to come before the lease is released and before the
            # round is marked dead.  What is left here is the list of
            # VPs that were in flight, which is what the sequence kills.
            try:
                _dead_running = _server._running_vps_from_activity(
                    _server._read_latest_round_vp_activity(
                        _server._plan_dir(plan_id),
                        # 2026-12-30: only THIS round's log may say which
                        # VPs were in flight.  The plan directory still
                        # holds the previous round's log, and a
                        # ``vp_start`` that round never completed reads
                        # as "a VP is running" long after that round
                        # ended — the cleanup then killed VPs that
                        # belonged to a round which finished days ago.
                        since_ts=_round_start_anchor(state),
                    )
                )
                running_vp_ids = sorted(_dead_running)
            except Exception:
                _server.logger.exception(
                    "[verification_watchdog] the VPs in flight could not be "
                    "read after the thread death plan=%s", plan_id,
                )

    if stop_reason is None and _process_fact is None:
        # The staleness ladder — the FALLBACK.
        #
        # 2026-11-13 (process facts first): this rung is reached only
        # while the round's own process has **not** exited.  A child
        # that has already exited has said how the round ended, and a
        # guess about a quiet log must not overrule that: the round is
        # not "stale", it is over, and the exit code is what says which
        # of the two it was.
        #
        # Grace-period guard (kept from prior behavior): never judge a
        # verification as STALE within ``_VERIFICATION_STARTUP_GRACE_SECONDS``
        # of its ``started_at``. Without this guard, a race between
        # ``POST /api/verification/{id}/start`` and the next 30s heartbeat
        # tick could rewrite a freshly-initialized "running" state to
        # "failed" before the orchestrator has even had a chance to log
        # anything. Thread-death above does NOT honour this guard — see
        # the comment there for why.
        #
        # 2026-12-30: the same stamp is now the ANCHOR of the whole
        # staleness ladder, not only the grace guard's input — see
        # :func:`_round_start_anchor`.  One answer to "when did this
        # round begin", so the grace guard and the ladder below cannot
        # disagree about it.
        started_at_ts = _round_start_anchor(state)

        past_grace = (
            started_at_ts is not None
            and (time.time() - started_at_ts) >= _server._VERIFICATION_STARTUP_GRACE_SECONDS
        )

        if past_grace:
            # Log / results staleness — catches the case where the
            # orchestrator thread is still technically alive but is
            # blocked on a subprocess / lock / network call that's not
            # making forward progress.
            #
            # 2026-09-13: the log-staleness entry is a
            # *set* of globs, not one. A round writes progress to two
            # files and either one is enough to prove forward progress:
            #
            #   logs/verification_*.log  — group / VP lifecycle lines
            #   logs/vp_attempts/*.log   — per-attempt subagent log; the
            #                               ONLY file a long single-VP
            #                               retry touches (VP-034's
            #                               full-suite pytest runs ~15 min
            #                               per attempt, so the
            #                               orchestrator log legitimately
            #                               sits untouched for longer than
            #                               the 900s default threshold).
            #
            # Without the vp_attempts glob a healthy retry was
            # indistinguishable from a hung orchestrator, and the watchdog
            # killed the round with ``verification_log_stale``.
            #
            # 2026-10-14: third glob, ``execution.log``, for the same
            # reason and the same class of bug — a phase that is busy
            # but does not write the file this watchdog reads.
            #
            # Production, a 2026-10-12 plan,
            # round 1: the round log went silent for 52 min and the
            # watchdog killed a healthy round with ``verification_log_stale``
            # at the 45-min hard ceiling, 7 min before the round actually
            # finished. What it was doing during those 52 min is on
            # record in ``execution.log`` and nowhere else — every 300s
            # ``provider_quota_window_wait`` probe, a line the
            # ``_quota_wake_probe_sec`` cadence emits while a dispatch is
            # parked on a closed quota window:
            #
            #   10:30:19  last round-log line (binary_rebuild_attempted)
            #   10:42:03  provider_quota_window_wait_entered  <- execution.log
            #   10:47 / 10:52 / ... / 11:17   one probe line each
            #   11:15:18  watchdog: verification_log_stale, age 2700s = hard cap
            #   11:22:07  provider_quota_window_wait_ended    <- execution.log
            #   11:22:xx  round log resumes (judgment_heartbeat x6)
            #
            # So the round was alive for the whole window and the watchdog
            # was structurally unable to see it: the wait writes
            # ``execution.log`` (``ExecutionLogger._log_file``,
            # ``execution_logger.py``), and this set read neither that nor
            # anything the wait touched. Busy, read as dead — the identical
            # failure the vp_attempts glob fixed one release earlier, one
            # file over.
            #
            # Reading ``execution.log`` rather than special-casing "is this
            # round parked on quota?" is deliberate. The wait ALREADY emits
            # a periodic line; the watchdog simply was not looking at the
            # file it lands in, so there is nothing to invent and no new
            # plumbing to thread in. And it stays honest under a deadlock in
            # a way a "currently waiting" predicate cannot: a predicate
            # would have to be answered by the very thing being supervised
            # (a process-global in ``quota_watchdog``, which has no notion
            # of a plan at all — see ``waiting_dispatches``), so a waiter
            # wedged mid-wait would still report itself as waiting. Here the
            # evidence is a write that stops when the work stops: a
            # wedged round writes nothing new of its own, so a real
            # stall still goes quiet and is still caught — at the 1h hard
            # ceiling instead of the 15-min threshold.
            #
            # 2026-11-11: EXCEPT for the progress heartbeat, which does
            # write ``execution.log`` while the round is wedged — the
            # dispatch writes it once a minute for as long as it is in
            # flight, and a dispatch waiting on a provider is in flight
            # for hours.  So the heartbeat is MEASURED rather than
            # trusted: it counts as evidence only while it is inside the
            # hard ceiling of the round's last real ACTIVITY (see
            # ``_execution_log_evidence_ts``).  Past the ceiling it stops
            # renewing the round's life, and a wedged round is caught by
            # the same ladder that catches everything else.
            #
            # 2026-11-11: and that ACTIVITY is the round's last real
            # activity, not the round's start: the newest of the files
            # the round writes to — the very globs below — plus the
            # round's last non-progress event in ``execution.log``.  It
            # is measured HERE, before the ladder reads those files
            # below, because the heartbeat is measured against it: a
            # round whose own log says it did something 33 minutes ago
            # is not a round that has done nothing for the two hours it
            # has been running.
            plan_dir = _server._plan_dir(plan_id)
            # ``execution.log`` is NOT one of the globs below any more:
            # its mtime is refreshed by that heartbeat, so an mtime a
            # heartbeat touched cannot be read as "the round is going
            # somewhere".  Its liveness is measured instead, and folded
            # into the same group — it is another file the round writes
            # to, and the newest of them is what says how long the round
            # has been quiet.
            _execution_evidence_ts = _execution_log_evidence_ts(
                plan_dir, started_at_ts,
            )
            stale_latest: Optional[float] = None
            for glob_pattern, reason in (
                (
                    (
                        "logs/verification_*.log",
                        "logs/vp_attempts/*.log",
                        # 2026-11-10: a hand-off runs the repair round in
                        # ANOTHER process, and its progress lands in
                        # ``logs/repair_*.log`` — a file this set did not
                        # read.  So during a hand-off the verification log
                        # is legitimately silent and the repair round
                        # healthy, and the watchdog read the silence as a
                        # death.  Same shape as the ``vp_attempts`` glob
                        # above: busy, but written to a file this watchdog
                        # was not looking at.  Nothing new is invented
                        # here — the repair round already writes its own
                        # progress; the watchdog simply has to look at
                        # the same file.
                        "logs/repair_*.log",
                    ),
                    "verification_log_stale",
                ),
                ("verification_execution_results.json", "verification_results_stale"),
            ):
                if reason == "verification_log_stale":
                    # 2026-12-30 (the 12:08 incident): this ladder
                    # measures how long **THIS round** has been silent,
                    # and "the newest file in the plan directory" is not
                    # that.  The plan directory is shared by every round
                    # the plan ever ran, so the moment a round begins the
                    # newest file in it is the PREVIOUS round's log: the
                    # round that had been running for 82 s was condemned
                    # on the strength of a log file 63 hours old
                    # (``age=229149.9s`` → ``verification_log_stale`` →
                    # the death sequence, while its own worker was still
                    # starting up).
                    #
                    # So the evidence set is FLOORED at the round's own
                    # start: only a file this round wrote counts as this
                    # round's output, and a round that has written
                    # nothing yet is measured from its own start — the
                    # silence of a round that began 82 s ago is 82 s of
                    # silence, not 63 hours of it.
                    #
                    # The floor is the round's start, not the newest
                    # file: a file written BEFORE the round began says
                    # nothing about how long this round has been quiet,
                    # and taking the newest of them is exactly what the
                    # incident was.
                    latest = _server._latest_mtime(
                        plan_dir, glob_pattern, not_before=started_at_ts,
                    )
                    if latest is None:
                        # This round has written none of these files
                        # yet: its silence is measured from its own
                        # start.
                        latest = started_at_ts
                    if (
                        _execution_evidence_ts is not None
                        and _execution_evidence_ts >= started_at_ts
                    ):
                        # The heartbeat's evidence counts only while it
                        # is THIS round's: evidence from before the round
                        # began must not pull the age back into the
                        # previous round's timeline.
                        latest = max(latest, _execution_evidence_ts)
                else:
                    # The results file keeps the old semantics: it is the
                    # round's own verdict file, and its own age is what
                    # says whether the round's results are stale.  It is
                    # not floored here — see the same-class scan in
                    # result.md.
                    latest = _server._latest_mtime(plan_dir, glob_pattern)
                if latest is not None and (
                    time.time() - latest
                ) > _server.VERIFICATION_WATCHDOG_STALENESS_SECONDS:
                    age = time.time() - latest
                    # 2026-11-02: the stale judgement carries the
                    # heartbeat evidence.  A round whose heartbeat is
                    # present but old ("healthy but slow, then it
                    # stopped") and a round that never had a pulse
                    # ("really dead") are both stale, and the record
                    # is what tells them apart afterwards.
                    _stale_event = _verification_stale_event(
                        plan_id=plan_id,
                        file_pattern=glob_pattern,
                        age_sec=age,
                        reason=reason,
                        heartbeat_age_sec=_last_coding_query_progress_age(
                            plan_id
                        ),
                        threshold_sec=(
                            _server.VERIFICATION_WATCHDOG_STALENESS_SECONDS
                        ),
                    )
                    _VERIFICATION_STALE_EVENTS.append(_stale_event)
                    _server.logger.warning(
                        "[verification_watchdog] staleness plan=%s "
                        "file=%s age=%.1fs threshold=%s reason=%s "
                        "heartbeat_seen=%s last_heartbeat_age_sec=%s",
                        plan_id, glob_pattern, age,
                        _server.VERIFICATION_WATCHDOG_STALENESS_SECONDS, reason,
                        _stale_event["heartbeat_seen"],
                        _stale_event["last_heartbeat_age_sec"],
                    )
                    stop_reason = reason
                    stale_latest = latest
                    break

            # --- 2026-09-14 triage ---
            # A stale round log is NOT proof of death while a VP is
            # legitimately mid-flight: a full-suite automated_test VP
            # streams progress to /tmp without touching the round log
            # for 18+ minutes (VP-023 was falsely flagged while its
            # pytest was healthy). Probe liveness before concluding:
            #   * fresh signal            → suppress, keep watching;
            #   * no signal, < hard cap   → hold off (agent may not
            #     follow the tee naming convention);
            #   * no signal, >= hard cap  → truly dead: kill leftovers
            #     (registered handles + /tmp-matched orphans), flag.
            # With NO running VP in the newest round log there are two
            # very different situations, distinguished by the thread:
            #   * thread DEAD        → T1 above already fired this tick;
            #   * thread ALIVE       → the round is in a POST-EXECUTION
            #     phase (report judgment)
            #     which runs entirely in-process and writes nothing to
            #     the plan dir. Give it the hard cap before stamping —
            #     this exact case terminalises a round while its
            #     judgment sub-agents are still working, because the
            #     staleness signal has no way to see in-process work.
            #     A deadlock is still caught — at the hard cap instead
            #     of the normal threshold. (``_judgment_heartbeat`` in
            #     ``verification_agent`` is the primary fix: the
            #     judgment phase now keeps the round log fresh, so this
            #     branch is the safety net for rounds that predate it.)
            if stop_reason in (
                "verification_log_stale", "verification_results_stale",
            ):
                # 2026-12-30: "the VPs in flight" is a question about
                # THIS round.  The plan directory still holds the
                # previous round's log, and a ``vp_start`` that round
                # never completed reads as "a VP is running" long after
                # that round ended — so the triage saw eight VPs in
                # flight (production, 2026-12-30 12:09) that belonged
                # to a round which had finished three days earlier, and
                # the "truly dead past hard cap" branch killed them by
                # name.  The floor is the round's own start: a log the
                # current round wrote, or nothing.
                _triage_running = _server._running_vps_from_activity(
                    _server._read_latest_round_vp_activity(
                        plan_dir, since_ts=started_at_ts,
                    )
                )
                _stale_age = (
                    time.time() - stale_latest
                    if stale_latest is not None else 0.0
                )
                if not _triage_running and thread_alive and (
                    _stale_age < _server.VERIFICATION_HARD_STALE_SECONDS
                ):
                    _server.logger.info(
                        "[verification_watchdog] stale hold — no VP in "
                        "flight but thread alive (post-execution phase) "
                        "plan=%s age=%.1fs cap=%.0fs",
                        plan_id, _stale_age,
                        _server.VERIFICATION_HARD_STALE_SECONDS,
                    )
                    return
                if _triage_running:
                    _alive, _detail = _verification_liveness_probe(
                        plan_id, sorted(_triage_running)
                    )
                    if _alive:
                        _server.logger.info(
                            "[verification_watchdog] stale suppressed — "
                            "vp alive plan=%s vps=%s detail=%s",
                            plan_id, sorted(_triage_running), _detail,
                        )
                        return
                    if _stale_age < _server.VERIFICATION_HARD_STALE_SECONDS:
                        _server.logger.info(
                            "[verification_watchdog] stale hold — hard cap "
                            "not reached plan=%s age=%.1fs cap=%.0fs vps=%s",
                            plan_id, _stale_age,
                            _server.VERIFICATION_HARD_STALE_SECONDS,
                            sorted(_triage_running),
                        )
                        return
                    _server.logger.warning(
                        "[verification_watchdog] truly dead past hard cap "
                        "— killing leftovers plan=%s age=%.1fs vps=%s",
                        plan_id, _stale_age, sorted(_triage_running),
                    )
                    # 2026-11-01: the kill itself moved into the death
                    # sequence, which runs it for EVERY stop reason and
                    # in a fixed order.  What is left here is the list of
                    # VPs that were in flight.
                    running_vp_ids = sorted(_triage_running)

    if stop_reason is None:
        return

    # --- Dedup ---
    # If we already acted on this plan within the last 60s, skip. The
    # CAS in ``_persist_verification_terminal`` is itself idempotent
    # (it swallows ConflictError on a re-CAS attempt), but emitting
    # duplicate ``KIND_PLAN_CLOSED`` events would cause duplicate
    # Feishu card pushes — see 2026-09-06 plan rationale.
    per_plan = _server._WATCHDOG_STATS["per_plan_last_action_ts"]
    last_action_ts = per_plan.get(plan_id, 0.0)
    if time.time() - last_action_ts < 60.0:
        _server.logger.debug(
            "[verification_watchdog] dedup-hold plan=%s "
            "last_action_age=%.1fs stop_reason=%s",
            plan_id, time.time() - last_action_ts, stop_reason,
        )
        return

    # --- The death sequence (2026-11-01) ---
    # A verdict is not a death.  Before the plan is told that its round
    # died, the round is actually stopped: its processes are killed, the
    # plan's workflow lease is released, and the round is marked invalid
    # so that it cannot come back for either.  The order is the
    # contract, and it is the order the incident needed — "declared
    # dead" and "still running" must not be able to be true at the same
    # time, even for an hour and three quarters.
    #
    # Every step of the sequence is best-effort: a kill that fails, a
    # lease that cannot be read and a mark that cannot be written are
    # all logged, and none of them may stop the terminal write below.
    _run_verification_death_sequence(
        plan_id, stop_reason, running_vp_ids, _round_token_of_state(plan_id),
    )

    # --- Existing in-memory side effect (kept for back-compat) ---
    # ``_mark_verification_failed_dead`` updates ``_verification_state``
    # in-memory + writes the side-channel ``.verification_runtime.json``
    # file. It's harmless to keep calling here — the plan_routing CAS
    # below is the new behavior this whole function adds.
    #
    # 2026-11-02: the reason the ladder DETECTED is handed over with
    # it.  The mark used to write ``verification_thread_died_unexpectedly``
    # no matter which branch of the ladder fired, so a round declared
    # dead because its log went silent was recorded as a thread death —
    # and the side-channel file the next server start reads back
    # carried the same lie.
    _server._mark_verification_failed_dead(plan_id, stop_reason)

    # --- NEW: advance plan_routing.current_phase out of verification_* ---
    # This is the missing piece. ``_persist_verification_terminal`` does
    # SQL CAS on plan_routing.current_phase (verification_running /
    # rerunning / repairing → failed), updates plan_verification, and via
    # ``VerificationRepository.complete_round`` fires KIND_PLAN_CLOSED
    # on the state bus. The Feishu notifier is already subscribed to
    # that event so the card flips from "still verifying" to "failed"
    # within seconds — no manual intervention needed.
    _server.logger.warning(
        "[verification_watchdog] firing plan=%s stop_reason=%s",
        plan_id, stop_reason,
    )
    try:
        # ``chain_ending=True`` — the watchdog only fires once the
        # verification thread is dead or has stopped writing progress,
        # so there is no live loop left to protect. Passing it
        # explicitly (instead of relying on ``stop_reason`` membership)
        # means a future watchdog stop reason cannot silently leave the
        # plan stuck at ``current_phase='verification_running'``.
        #
        # ``round_token=None`` — the watchdog names NO round.  It is the
        # thing that DECLARES the death, and the mark it has just
        # written would otherwise refuse its own verdict: the plan
        # would never learn that its round died.
        _server._persist_verification_terminal(
            plan_id, "failed", stop_reason, chain_ending=True,
            round_token=None,
        )
        _server._record_watchdog_action(plan_id, stop_reason)
        _server.logger.warning(
            "[verification_watchdog] completed plan=%s", plan_id,
        )
    except Exception:
        _server.logger.exception(
            "[verification_watchdog] _persist_verification_terminal failed for plan=%s",
            plan_id,
        )


def _lazy_check_sub_agents() -> None:
    """Find sub-agents whose ``last_progress_ts`` is stale and force-fail them.

    Called from ``HeartbeatMonitor._check_once`` (30s tick). Mirrors the
    per-thread checks in ``_lazy_check_execution`` / ``_lazy_check_verification``
    but operates on the ``sub_agent_registry`` — keyed by plan_id,
    containing ``SubAgentHandle``s with a ``scoped_tool`` reference the
    watchdog can reach into to kill the underlying ``Popen``.

    Only sub-agents that have a subprocess are in scope. A verification
    point asleep on a closed quota window is filtered out inside
    :meth:`SubAgentRegistry.find_stale`, before this function sees it:
    such a point has no process to kill, no output to read, and no age
    that means anything, and letting it through would both spend the
    kill path on nothing and discard the handle that protects the
    process which does start once the window reopens. A wait that long
    is the provider's schedule, not a stall — the quota watchdog keeps
    probing it without a ceiling (see ``backend/quota_watchdog.py``),
    and this sweep is for the ones it cannot help.

    Threshold is loaded from ``SUB_AGENT_STALE_THRESHOLD_SEC`` env var
    at registry import time (default 1200s). Operators should not tune
    this to *less* than ``HARD_WALL_CLOCK_CAP_SECONDS`` (3600) —
    doing so would race normal slow LLM responses.
    """
    try:
        stale = _server.sub_agent_registry.find_stale(_server.SUB_AGENT_STALE_THRESHOLD_SEC)
    except Exception:
        # Registry read must never crash the heartbeat loop.
        return
    for handle in stale:
        try:
            # Second-chance liveness check — a long-running sub-agent
            # (e.g. pytest verification re-running the suite inside one
            # attempt) only calls ``mark_progress`` at stage transitions,
            # so ``last_progress_ts`` can age past the threshold even
            # while the sub-agent is actively streaming stdout. Read
            # ``scoped_tool._last_output_ts`` (updated on every stdout
            # line) and skip the kill if it's still fresh. Without this,
            # the watchdog killed healthy 12-minute pytest runs at the
            # 20-minute mark.
            #
            # A ``None`` there means the subprocess has produced nothing
            # at all this call. That is either a call that has only just
            # started or a dispatch parked on a quota window — and the
            # parked case is already gone, filtered upstream, because it
            # is the one with no process behind it.
            scoped_tool = getattr(handle, "scoped_tool", None)
            if scoped_tool is not None:
                last_output = getattr(scoped_tool, "_last_output_ts", None)
                if last_output is not None:
                    idle_for = time.monotonic() - last_output
                    if idle_for < _server.SUB_AGENT_STALE_THRESHOLD_SEC:
                        # Sub-agent is still streaming stdout — refresh
                        # last_progress_ts so the next tick doesn't
                        # immediately re-flag this handle.
                        try:
                            _server.sub_agent_registry.mark_progress(
                                handle.plan_id, handle, stage=handle.stage
                            )
                        except Exception:
                            pass
                        continue
            _server._handle_stuck_sub_agent(handle.plan_id, handle)
        except Exception:
            # Single stuck handle must not stop the watchdog.
            _server.logger.exception(
                "sub_agent_watchdog_failed plan_id=%s vp_id=%s",
                handle.plan_id, handle.vp_id,
            )


def _kill_sub_agent_process(handle) -> None:
    """Best-effort SIGTERM → SIGKILL kill of the sub-agent's Popen.

    Mirrors the escalation in ``ClaudeCodingTool._graceful_shutdown``
    (``backend/coding_tool.py:1237``) but reaches directly via the
    ``_current_process`` private attribute — the sub-agent registered
    a *fresh* ``ClaudeCodingTool`` instance (``scoped_tool``) so its
    cleanup path is independent of the parent's lifecycle.

    Never raises — a kill failure is logged but not propagated so the
    watchdog loop can continue to the next handle.
    """
    scoped_tool = getattr(handle, "scoped_tool", None)
    if scoped_tool is None:
        return

    # Acquire the tool's own process lock so we don't race with
    # _graceful_shutdown inside the tool (which sets _current_process
    # to None under the same lock).
    process_lock = getattr(scoped_tool, "_process_lock", None)
    proc = None
    if process_lock is not None:
        try:
            with process_lock:
                proc = scoped_tool._current_process
                scoped_tool._current_process = None
        except Exception:
            proc = getattr(scoped_tool, "_current_process", None)
    else:
        proc = getattr(scoped_tool, "_current_process", None)

    if proc is None:
        return

    try:
        if proc.poll() is not None:
            # Already exited — nothing to kill.
            return
    except Exception:
        # poll() failing means the OS-level handle is broken; skip.
        return

    # Phase 1: SIGTERM, give the Claude wrapper 5s to clean up stdin
    # and exit cleanly. Avoids corrupting JSONL streams the wrapper
    # may be flushing.
    try:
        _server.kill_process_group(proc, sig=signal.SIGTERM, wait_timeout=5.0)
    except Exception:
        pass

    try:
        if proc.poll() is not None:
            return
    except Exception:
        return

    # Phase 2: SIGKILL escalation. Same helper, default sig=SIGKILL.
    try:
        _server.kill_process_group(proc, sig=signal.SIGKILL, wait_timeout=5.0)
    except Exception:
        pass


def _handle_stuck_sub_agent(plan_id: str, handle) -> None:
    """Force a hung sub-agent into the ``failed`` state.

    Steps:
      1. SIGTERM-→SIGKILL the sub-agent's ``Popen``.
      2. Unregister from the registry so we don't refire on next tick.
      3. Write an auditable JSON-line entry to
         ``plans/{id}/logs/vp_attempts/`` so an operator can grep for
         stalled VPs after the fact.
      4. Mark the surrounding verification round as failed with
         ``stop_reason="sub_agent_did_not_progress"``, persisting to
         ``plan_state.json`` so the next API call returns truth.
    """
    # 1) kill
    try:
        _server._kill_sub_agent_process(handle)
    except Exception:
        _server.logger.exception(
            "sub_agent_kill_failed plan_id=%s vp_id=%s",
            plan_id, handle.vp_id,
        )

    # 2) unregister
    try:
        _server.sub_agent_registry.unregister(plan_id, handle)
    except Exception:
        pass

    # 3) audit log entry
    try:
        plan_dir = _server._plan_dir(plan_id)
        attempt_dir = plan_dir / "logs" / "vp_attempts"
        attempt_dir.mkdir(parents=True, exist_ok=True)
        ts_ms = int(time.time() * 1000)
        attempt_log = attempt_dir / f"vp_attempt_{handle.vp_id}_hung_{ts_ms}.log"
        age = handle.age_from_last_progress()
        with open(attempt_log, "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "ts": datetime.now().isoformat(),
                "event": "sub_agent_did_not_progress",
                "data": {
                    "vp_id": handle.vp_id,
                    "attempt": handle.attempt,
                    "stage": handle.stage,
                    "age_from_last_progress": age,
                    "started_at": handle.started_at,
                    "last_progress_ts": handle.last_progress_ts,
                    "threshold_seconds": _server.SUB_AGENT_STALE_THRESHOLD_SEC,
                },
            }, default=str) + "\n")
    except Exception:
        _server.logger.exception(
            "sub_agent_audit_log_failed plan_id=%s vp_id=%s",
            plan_id, handle.vp_id,
        )

    # 4) signal retry to executor — DO NOT abort the round.
    #
    # Old behavior (pre-2026-09-07 plan): flip verification_status=
    # "failed" + transition PlanState + persist .verification_runtime
    # .json. That aborted the whole round, leaving every other VP
    # un-run (one stuck VP took down the entire plan).
    #
    # New behavior: the verification thread is awaiting ``query_json``
    # inside ``_execute_attempt``. The SIGKILL we sent in step 1 will
    # cause ``query_json`` to raise an I/O exception that the existing
    # ``except Exception`` catches. The catch branch reads
    # ``watchdog_kill_count``: 1 → raise ``WatchdogKilledError`` →
    # ``_self_heal_loop`` catches it and retries once with a fresh
    # ``scoped_tool``. If the retry also hangs (count reaches 2)
    # ``_execute_attempt`` returns ``Verdict(verdict="SKIPPED", ...)``
    # which ``_record_result`` routes into ``_skipped_vps``
    # (verification_executor.py:1254-1256). Round continues to the
    # next VP either way.
    with _server.sub_agent_registry._lock:
        handle.watchdog_kill_count += 1
        current_kill_count = handle.watchdog_kill_count

    _server._WATCHDOG_STATS["sub_agent_killed_total"] += 1
    if current_kill_count >= 2:
        _server._WATCHDOG_STATS["sub_agent_skipped_total"] += 1

    _server._record_watchdog_action(plan_id, "sub_agent_kill_signal_sent")
    _server.logger.warning(
        "[sub_agent_watchdog] kill signalled plan=%s vp=%s "
        "attempt=%s kill_count=%s (round continues; executor will "
        "retry or SKIP)",
        plan_id, handle.vp_id, handle.attempt, current_kill_count,
    )


def _repair_stop_reason(exit_code: int) -> str:
    """Say HOW the repair round ended, not just that it ended badly.

    2026-11-09:

    ``repair_non_zero_exit`` said one thing about two different
    events.  A round that exited 3 and a round that was SIGKILLed —
    the OOM killer, a stray ``kill -9``, a container that ran out of
    memory — both wrote the same word, so the record could not tell a
    failure from a killing.  The killing is exactly the case where the
    operator wants to know what happened.

    The reason carries the fact now:

    * a positive code is the code the executor chose:
      ``repair_non_zero_exit:3``;
    * a negative code is the signal that killed it: ``repair_signal:9``.

    The verdict does not change — the status is still ``failed``, and
    what ends the chain is the STATUS, not the reason (see
    :data:`_TERMINAL_VERIFICATION_STATUSES`).  Only the description
    of the verdict is refined, so nothing that keyed off the bare
    spelling has to be found and fixed.
    """
    if exit_code is None:
        # Defensive: a round that ended without a return code has no
        # fact to carry.  The caller only reaches this with a code.
        return "repair_non_zero_exit:unknown"
    if exit_code < 0:
        # A negative return code is a signal, not an exit code.
        return f"repair_signal:{abs(exit_code)}"
    return f"repair_non_zero_exit:{exit_code}"


def _pause_surviving_pids(plan_dir: Path) -> List[int]:
    """The plan's processes that are still alive — a read-only probe.

    A pause is only *honoured* when the work it asked to stop has
    actually stopped.  The stop's kill is best-effort — SIGTERM, then
    SIGKILL, then give up — and the executor's children detach from
    it, so the executor's own exit proves nothing about the rest of the
    plan's tree.

    The answer comes from the plan's own process ledger: the records it
    holds whose pid the kernel still says is alive.  Reading it sends
    no signal and reaps nothing, so asking the question does not
    change what it measures.

    A ledger that cannot be read answers "nothing survives".  The
    conservative direction would be the other way round, but a plan
    whose ledger is unreadable is a plan the reaper cannot act on
    either — and a false survivor would strand the plan in
    ``pause_kill_incomplete`` with nothing running to end it.

    The liveness read is the plain "is this pid still a process"
    question, not an identity check — the same trade-off
    :func:`routes.verification._surviving_vp_ids` makes.  A pid the
    kernel handed to somebody else is therefore possible, and it errs
    towards the *safe* side: the stranger is reported as a survivor,
    so the round is not declared stopped.  The cost of that error is
    that the pause is not honoured (the plan keeps running and the
    warning names the pid) — recoverable, and never a plan that says
    "stopped" while something of it is still running.
    """
    try:
        import process_reaper

        records = process_ledger.live_records(plan_dir)
    except Exception:  # noqa: BLE001 — an unreadable ledger is not a survivor
        return []
    surviving: List[int] = []
    for pid in sorted(records):
        try:
            alive = bool(process_reaper._alive(int(pid)))
        except Exception:  # noqa: BLE001 — "I could not look" is not "it lives"
            alive = False
        if alive:
            surviving.append(int(pid))
    return surviving


def _repair_exit_writer(
    plan_id: str,
    plan_dir: Path,
) -> Callable[[Any, Optional[int], str], None]:
    """Return the one-shot writer for a repair round's exit event.

    Both repair paths — the synchronous :func:`_run_repair_execution`
    and the asynchronous :func:`_run_repair_execution_async` — have to
    close the pid they opened. A pid the backend has stopped tracking
    must not stay live in the ledger: the reaper goes on believing a
    process nobody watches is still running, and goes on collecting it,
    round after round, for a process that ended long ago.

    One writer, one rule, so the two paths cannot drift apart:

    * the first call wins, and every later call is a no-op — the exit
      of a round is written once, not once per branch;
    * the ledger is evidence, not a gate. A read-only plan directory
      or a full disk must not cost the operator the repair round they
      asked for. The failure is logged and the round continues.

    2026-11-09 — the scene of a bad end:

    The ledger says *that* a process ended and with which code; it
    does not say what the round was doing when it died, and it does
    not survive as a readable report.  A repair round that was
    SIGKILLed left the operator with a pid and a code and nothing
    else.  The main execution path already writes the scene down (the
    parent's fallback report — see
    ``routes.execution._finalize_executor_forensics``); the repair
    path did not, and a repair round that died was a round nobody
    could investigate.

    So the writer writes the scene too, once, for a round that ended
    badly:

    * only a *finished* round with a non-zero code has a scene to
      write — a clean exit is not a crash, and a round that blew up
      before it had a return code (``repair_aborted``) has no end to
      describe;
    * the scene is written after the ledger exit, and each of the two
      is guarded on its own: a report that cannot be written must not
      cost the operator the ledger entry, and a ledger that cannot be
      written must not cost the operator the report.
    """
    written = False

    def _write(
        process: Any,
        exit_code: Optional[int],
        detail: str,
    ) -> None:
        nonlocal written
        if written:
            return
        pid = getattr(process, "pid", None) if process is not None else None
        if not pid:
            # No pid means nothing was spawned — there is no process to
            # close, and an exit for it would be a phantom.
            return
        written = True
        try:
            # Imported lazily, not at module level: ``server`` imports
            # this module, so a module-level import of
            # ``routes.execution`` (which ``server`` imports too) would
            # add a second edge to a cycle that already exists — and
            # importing this module first already trips it. The lazy
            # import resolves the name at call time, when both modules
            # are loaded.
            from routes.execution import _ledger_write_exit
            _ledger_write_exit(plan_dir, pid, exit_code, detail=detail)
        except Exception:  # noqa: BLE001 — the ledger must never break a round
            _server.logger.warning(
                "repair_executor_exit_ledger_write_failed plan=%s pid=%s",
                plan_id,
                pid,
                exc_info=True,
            )
        if detail != "repair_finished":
            return
        if exit_code is None or exit_code == 0:
            # Nothing to describe: either the round never produced a
            # return code, or it ended well.  Neither is a crash.
            return
        try:
            from routes.execution import _finalize_executor_forensics
            _finalize_executor_forensics(plan_id, plan_dir, process)
        except Exception:  # noqa: BLE001 — a missing report must not fail a round
            _server.logger.warning(
                "repair_executor_forensics_write_failed plan=%s pid=%s",
                plan_id,
                pid,
                exc_info=True,
            )

    return _write


def _run_repair_execution(plan_id: str, project_dir: Path, tool: Optional[str] = None) -> bool:
    """Run repair task execution via CLI.

    Returns True if execution succeeded, False otherwise.

    2026-09-06:

    Previously this function inlined its own ``subprocess.Popen`` and
    called ``process.wait()`` without draining stdout — every repair
    round that produced >64KB of output (macOS pipe buffer limit)
    blocked the subprocess on its next ``write()`` and the function
    hung forever. The fix is to route the spawn through the shared
    :func:`_spawn_executor_subprocess` helper, which redirects
    stdout to a log file (no pipe capacity limit) instead of
    ``subprocess.PIPE``. The repair path is synchronous — we
    ``wait()`` for the subprocess to finish — but with stdout
    pointed at a file there is no pipe-buffer deadlock risk, so a
    simple blocking wait is safe.

    2026-09-08 (single-writer refactor): the previous
    ``_merge_repair_tasks_into_plan`` step that wrote a sibling
    ``tasks_with_repair_round_<N>.json`` file is REMOVED. The
    orchestrator's :meth:`check_cycle_conditions` now writes each
    repair task to ``state.db`` via
    :meth:`PlanTaskRepository.add_task`; the executor subprocess's
    :meth:`AutonomousAgent._load_tasks` Phase-2 reconcile step
    picks them up as state.db orphans and injects them into the
    DAG. ``tasks.json`` stays the single canonical disk artifact.
    The ``verification_tasks_file`` parameter is gone — the
    ``verification_tasks_round_N.json`` snapshot is no longer read
    by the executor subprocess.

    2026-10-30 (process ledger):

    The repair round is recorded on the process ledger under its own
    role, ``repair_executor``. The reaper reaps by role and in a fixed
    order (children first, parents last), so a repair executor
    recorded as a plain ``executor`` is indistinguishable from the
    plan's main executor — and the ordering that lets the repair round
    be torn down *before* the main executor is lost.

    The exit is written after ``process.wait()``: a process that has
    not ended cannot have exited. The ``finally`` writes it even when
    the round blows up before or during the wait — a pid the backend
    has stopped tracking must not stay live in the ledger, or the
    reaper goes on believing a process nobody watches is still
    running. A ledger that cannot be written never breaks the round:
    the ledger is evidence, not a gate.
    """
    backend_dir = _server._BACKEND_DIR
    plan_dir = _server._plan_dir(plan_id)
    tasks_file = plan_dir / "tasks.json"

    log_path = plan_dir / "logs" / f"repair_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"

    process: Optional[subprocess.Popen] = None
    # One writer for both repair paths — see :func:`_repair_exit_writer`.
    write_exit = _repair_exit_writer(plan_id, plan_dir)

    try:
        # Single shared helper — same drain strategy as
        # start_execution's _run() thread. stdout → log file so
        # pipe-buffer deadlock is impossible regardless of output
        # volume (R1-5's full pytest run was the trigger case).
        #
        # The canonical ``tasks.json`` is passed (no
        # ``--verification-tasks``): repair tasks live in
        # ``state.db`` and the executor reconciles them via
        # ``_load_tasks`` Phase 2.
        #
        # ``role="repair_executor"``: this executor is the plan's
        # child, and the reaper has to be able to say so.
        process, _log = _server._spawn_executor_subprocess(
            plan_id=plan_id,
            backend_dir=backend_dir,
            project_dir=project_dir,
            tasks_file=tasks_file,
            tool=tool,
            extra_args=None,
            log_path=log_path,
            role="repair_executor",
        )
        # Synchronous wait is safe here: the subprocess writes to a
        # log file, not a PIPE, so it never blocks waiting for a
        # reader. This mirrors how a supervisor handles long-running
        # agent subprocesses — see ``cmd.WaitDelay = 3 * time.Second`` for the Go reference.
        returncode = process.wait()
        # The process really has ended — the exit is written here and
        # nowhere earlier.
        write_exit(process, returncode, "repair_finished")
        return returncode == 0
    finally:
        # The exit for a round that died before or during the wait:
        # the pid is not live any more, so the ledger must not say it
        # is. No-op after the normal path already wrote it.
        write_exit(process, None, "repair_aborted")
        # Belt-and-suspenders: if any legacy ``tasks_with_repair_round_*.json``
        # file is still sitting in the plan directory from a pre-2026-09-08
        # run, remove it so it doesn't get picked up by a future read.
        # (The new code path never writes such a file.)
        try:
            for stale in plan_dir.glob("tasks_with_repair_round_*.json"):
                try:
                    stale.unlink()
                    print(f"[Repair] Cleaned up legacy merged tasks file {stale.name}")
                except OSError:
                    pass
        except OSError:
            pass


def _mark_verification_round_running(plan_id: str, round_num: int) -> None:
    """Flip the plan's in-memory verification entry to ``running`` for round N.

    2026-09-15 — both round starters (the auto-loop's ``for round_num``
    body and the post-repair re-entry) left the PREVIOUS round's terminal
    status in ``_verification_state`` until the next terminal write. Since
    ``/api/system/active`` only reports a verification whose status is
    ``running``/``repairing``/``rerunning``, the operator saw
    ``total_active: 0`` — and the card showed the old verdict — for the
    entire duration of round N ≥ 2 while VPs were actively running
    (observed live through round 2). Re-assert the round identity at
    round start: status, round number, cleared stop reason, fresh
    timestamp — and the liveness handle, which the post-repair re-entry
    otherwise left pointing at the previous round's (dead) thread.
    """
    with _server._verification_lock:
        state = _server._verification_legacy_state.setdefault(plan_id, {})
        state["verification_status"] = "running"
        state["verification_round"] = round_num
        state["stop_reason"] = None
        state["updated_at"] = datetime.now().isoformat()
        # 2026-09-15 — rebind the liveness handle to the thread that is
        # about to drive this round. The post-repair re-entry runs
        # ``start_verification_cycle`` synchronously on the repair-watcher
        # thread and never passes through the binding in
        # ``POST /api/verification/{id}/start``, so ``thread`` kept
        # pointing at the round-1 orchestrator thread — dead since round 1
        # ended. ``HeartbeatMonitor`` polls ``thread.is_alive()`` on a 30s
        # tick and treats a dead handle as an immediate, unambiguous
        # signal, so it fired ``verification_thread_died_unexpectedly``
        # seconds after a round started, terminally failing the plan
        # and killing its registered sub-agents while a VP was still
        # running (the round-start log line and the thread-death
        # declaration land within the same few seconds).
        #
        # Both call sites are the thread that drives the round — the
        # auto-loop iterates its rounds on one thread — so rebinding is
        # correct for each and a no-op where the binding already happened.
        state["thread"] = threading.current_thread()


def _round_was_blocked_by_base_drift(
    current_row: Optional[Dict[str, Any]],
) -> bool:
    """Was the round this row describes blocked by a base-drift conflict?

    A round the base-drift check blocked dispatched **nothing**: the
    branch had drifted away from its base, merging the base back left
    conflicts, and the round therefore has no verdict — nobody ever
    looked at the product.  Such a round is not a failed round, it is a
    round that did not happen, and it must not be charged to the plan's
    round budget.

    The block is recognised from either of the two places the reason
    reaches the row:

      * the ``verification_stop_reason`` column, which is where the
        repository writes it (see ``mark_round_blocked``);
      * the ``results`` envelope the round itself wrote down, which
        carries the same ``stop_reason`` word.

    Both are consulted because the two are written by different call
    sites: a row that carries only one of them is still a blocked row,
    and treating it as an ordinary finished round would spend the
    plan's budget on a round that never ran.

    Everything else — no row, no reason, another reason — is not a
    base-drift block.  In particular a round that really ran and ended
    with a verdict (``max_rounds_reached``,
    ``same_failure_repeated_after_max_attempts``, ...) is NOT blocked
    and keeps advancing as before.
    """
    if not current_row:
        return False

    reason = str(current_row.get("verification_stop_reason") or "")
    if reason == BASE_DRIFT_CONFLICTS_STOP_REASON:
        return True

    # The envelope may still be raw JSON on the row (the repository
    # decodes it, a row read straight out of SQLite does not).
    envelope = current_row.get("results")
    if isinstance(envelope, str):
        try:
            envelope = json.loads(envelope)
        except (TypeError, ValueError):
            return False
    if not isinstance(envelope, dict):
        return False
    return (
        str(envelope.get("stop_reason") or "")
        == BASE_DRIFT_CONFLICTS_STOP_REASON
    )


def _plan_next_round(
    current_row: Optional[Dict[str, Any]],
) -> Tuple[int, int, bool]:
    """Decide the next verification round against the plan's IMMUTABLE cap.

    Returns ``(next_round, max_rounds, exhausted)``.

    2026-09-15: ``max_rounds`` is the budget the plan was
    set up with and nothing may raise it. The post-repair re-entry used to
    do ``min(max_rounds + 1, 10)`` on every pass — "so the chain has one
    more iteration of headroom" — which meant the cap never actually
    bound: ``next_round`` was computed as ``round + 1`` while the cap grew
    in lockstep, so a plan whose rounds kept failing could never reach
    ``max_rounds_reached`` — and the two stores end up disagreeing about
    how many rounds ran, because ``plan_state.json`` and ``state.db``
    record the number at different moments. The cap must not be raised on
    every iteration.

    Extracted from the ``_on_repair_complete`` closure so the decision is
    reachable from tests — the closure itself needs a whole running
    verification loop to exercise.

    Scope -- read this before reusing the function:

    _plan_next_round answers "which round comes after a round that REALLY
    finished": for such a round it returns current.round + 1.  The one
    exception is a round that was BLOCKED before it dispatched anything
    (a base-drift conflict): that round has no verdict at all, so it is
    re-run under the SAME number and does not spend the plan's budget.
    A blocked round therefore reuses its number, and is never exhausted
    by the reuse — it has not run yet.

    It is NOT the resume decision. POST /api/verification/{id}/start
    asks _resolve_start_round instead, which returns the interrupted
    round itself when the plan carries a pause checkpoint or a running /
    loop_stopped row. The two are deliberately separate: a finished
    round advances, an interrupted round does not, and a blocked round
    is re-run in place.
    """
    if not current_row:
        # No row yet: the plan starts at round 1 against the default cap.
        return 1, _server.DEFAULT_MAX_VERIFICATION_ROUNDS, False
    max_rounds = int(
        current_row.get("max_rounds") or _server.DEFAULT_MAX_VERIFICATION_ROUNDS
    )
    current_round = int(current_row.get("round") or 0)
    if _round_was_blocked_by_base_drift(current_row):
        # 2026-11-13 — the round was blocked by the base-drift check
        # before it dispatched a single verification point, so nobody
        # ever looked at the product and the round spent no budget.
        # Re-run it under the number it was blocked at: the verdict,
        # the report and the repair tasks of the eventual real round
        # then all carry the number the plan was on.
        #
        # ``max(1, ...)`` because round 0 means "no round has run yet"
        # everywhere else in this codebase — a blocked row numbered 0
        # re-runs as round 1.
        next_round = max(1, current_round)
        return next_round, max_rounds, next_round > max_rounds
    next_round = current_round + 1
    return next_round, max_rounds, next_round > max_rounds


def _bind_verification_state_conn(plan_id: str, conn: Any) -> None:
    """Install ``conn`` as the plan's state.db handle, closing any previous.

    2026-09-15 — the post-repair re-entry used to do::

        _vc, _, repo = _open_verification_state()
        _vc.close()          # ← kills the repo handed to the new round

    and every write through that repository then raised
    ``ProgrammingError: Cannot operate on a closed database`` (observed
    live across all of round 2 on a production plan): per-VP progress froze
    and the plan vanished from /api/system/active while it was running.
    Binding instead of closing keeps the round writable; at most one
    handle per plan is live at a time.
    """
    with _server._verification_lock:
        slot = _server._verification_legacy_state.setdefault(plan_id, {})
        prev = slot.get("_state_db_conn")
        if prev is not None and prev is not conn:
            try:
                prev.close()
            except Exception:
                pass
        slot["_state_db_conn"] = conn


def _release_verification_state_conn(plan_id: str) -> None:
    """Pop and close the plan's slot-bound state.db connection.

    2026-09-15 — the post-repair re-entry (``_on_repair_complete``) binds
    its own connection into ``_verification_state[plan_id]`` so the
    repository it hands to the new round stays writable (see the fix
    comment there). On the repair-subprocess path the callback runs the
    whole round on the watcher thread, which is not the thread that
    normally owns the slot — so release the handle explicitly once the
    callback returns. Idempotent: popping an absent/already-closed
    handle is a no-op.
    """
    state = _server._legacy_round_record(plan_id)
    if not state:
        return
    conn = state.pop("_state_db_conn", None)
    if conn is None:
        return
    try:
        conn.close()
    except Exception:
        pass


def _write_project_dir_rejection(plan_dir: Path, exc: "ProjectDirInvalidError") -> None:
    """Append the refused ``project_dir`` to the plan's execution log.

    The dispatch is rejected before anything observable happens, which
    makes the log the only place the operator can learn *which*
    directory was refused — the plan id alone does not say, and the
    refusal itself never reaches the executor's own (never-written)
    log file.

    The line carries the path verbatim, because the path is the whole
    content of the error: a resolved path would hide the difference
    between "the operator typed a typo" and "the worktree was deleted
    under us".

    Failures to write are swallowed: a log line is a diagnostic, and
    losing it must not turn a clean rejection into a crash.
    """
    try:
        logs_dir = plan_dir / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        with (logs_dir / "execution_start.log").open("a", encoding="utf-8") as handle:
            handle.write(
                f"{datetime.now().isoformat()} project_dir rejected: "
                f"{exc.project_dir} ({exc.reason})\n"
            )
    except Exception:
        _server.logger.exception(
            "[repair_async] could not write project_dir rejection log plan=%s",
            plan_dir.name,
        )


def _run_repair_execution_async(
    plan_id: str,
    project_dir: Path,
    tool: Optional[str] = None,
    on_complete: Optional[Callable[[int], None]] = None,
    outcome: "Optional[_VerificationLoopOutcome]" = None,
    scene: Optional[str] = None,
) -> dict:
    """Spawn executor subprocess for repair tasks; return immediately.

    Returns ``{"status": "started", "pid": <pid>}`` synchronously. The
    subprocess runs in background; ``on_complete`` fires once on
    subprocess exit (success or failure). On spawn failure,
    ``on_complete(-1)`` fires before this function returns.

    2026-10-31: ``scene`` names the provider-routing scene the executor
    subprocess runs under.  The executor is a CHILD PROCESS, so it shares
    no Python state with this dispatcher: the scene has to cross the
    process boundary as an environment variable
    (``PDT_EXECUTOR_SCENE``), which is what
    ``agent._executor_scene_from_env()`` reads back when it builds the
    coding tool.  A scene that stops here is a scene the executor never
    hears about.  ``None`` (the default) adds no variable at all, so an
    ordinary product-code repair keeps the provider chain it always had.

    2026-10-23: a ``project_dir`` that is not an existing directory is
    refused BEFORE the phase is stamped and the subprocess is spawned,
    and the refusal returns
    ``{"status": "failed", "reason": "project_dir_invalid"}``. Nothing
    runs in that case, so the plan must not be left looking like it did
    — see the comment at the validation site below.

    2026-09-23: ``outcome`` is how the caller's
    :class:`_VerificationLoopOutcome` learns that the auto-verification
    loop is ending in a **hand-off** rather than a terminal verdict. The
    recording lives here, on both exits, rather than at the call sites:
    the dispatch is what creates the ambiguity, and
    ``test_repair_generation_failure_handling`` pins the call sites'
    shape (``return`` immediately after the call) for a reason worth
    keeping.

    2026-11-20: a plan that is being **stopped** gets no repair
    executor.  This dispatch is spawned by the auto-loop directly, so
    it never passed through the dispatch channel the stop watches — and
    a dispatch the stop cannot see is a dispatch the stop cannot kill:
    the operator asks for the plan to stop and the round answers by
    starting a fresh subprocess for that very plan.  The gate reads the
    plan-level stop record (:mod:`stop_state`) and refuses, raising
    :class:`verification_cancel.VerificationCancelled` — the type the
    auto-loop already treats as "the operator stopped this" rather than
    "this broke", so no terminal verdict is written down.  See the gate
    itself below for where it sits and what it leaves behind.
    """
    # 2026-11-20 — the spawn gate, and it is **fail-closed**.
    #
    # The order is the whole point.  The gate sits BEFORE every
    # observable effect of this dispatch: before the ``project_dir``
    # validation (which writes a failure record), before the
    # ``_execution_state`` seeding (which the watchdog reads as "this
    # plan is running"), before the phase stamp, and before the spawn.
    # A refused dispatch therefore leaves NO trace at all — no
    # execution record, no phase, no subprocess.  A gate that ran after
    # the seeding would hand the watchdog an entry for a process that
    # was never started, which is the same ghost state the
    # ``project_dir`` check below exists to prevent.
    #
    # The refusal is raised, not returned: the caller of this dispatch
    # is the auto-loop, and its ``except VerificationCancelled`` arm
    # records no terminal verdict, so a plan the operator stopped on
    # purpose is not written down as a failed one.
    #
    # A dispatch with no plan is not a plan's work and is not gated:
    # ``stop_state`` refuses to register an empty plan id at all, so
    # there is nothing for the gate to find.
    if plan_id and stop_state.is_stopping(plan_id):
        _server.logger.warning(
            "[repair_async] plan is stopping — not spawning the repair "
            "executor plan=%s", plan_id,
        )
        raise VerificationCancelled(
            plan_id,
            f"verification cancelled for plan {plan_id!r} while spawning "
            "the repair executor",
        )

    backend_dir = _server._BACKEND_DIR
    plan_dir = _server._plan_dir(plan_id)
    tasks_file = plan_dir / "tasks.json"
    log_path = plan_dir / "logs" / f"repair_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"

    # 2026-11-13: the early exit.  The repair is the round's work, and
    # a round that was overtaken must not start one: the executor it
    # would spawn would work on a plan that has moved on, and its
    # ending would land on a plan that is not its own.
    #
    # The question is asked of the DATABASE — the generation the round
    # holds against the generation the row holds — and not of the file
    # marker.  The marker can only see what somebody remembered to
    # write into it, and the round nobody noticed dying is exactly the
    # round whose marker was never written.  The marker is a redundant
    # guard; the row is the decider.
    #
    # It comes FIRST, before the phase is stamped and before the
    # subprocess is spawned: a repair that will not run must not leave
    # the plan looking like it did.
    if _repair_generation_is_stale(plan_id):
        _server.logger.warning(
            "[repair_async] REFUSED plan=%s — the round that asked for "
            "the repair is no longer the one in charge of the plan; no "
            "repair was started",
            plan_id,
        )
        if outcome is not None:
            # 2026-12-16: a refused dispatch is NOT a terminal exit.
            #
            # This run dispatched nothing and concluded nothing: the round
            # that asked for the repair has been overtaken, so the plan
            # belongs to a newer generation now.  A TERMINAL outcome would
            # let the caller promote the plan's ``executing`` phase to
            # ``completed`` — a plan stamped done while its verification
            # was ``failed`` and its repair tasks were still pending (a
            # production plan, 2026-12-16).
            #
            # ``refused`` is the word this class already has for "this run
            # dispatched nothing and ended" — see the round-lease refusal
            # in :func:`_run_auto_verification_loop`, which is the same
            # shape: another live round owns the plan, so this one ends
            # without a verdict and without touching the phase.
            outcome.refused = True
        return {
            "status": "skipped",
            "reason": "stale_generation",
        }

    # 2026-10-23: refuse an unusable working directory BEFORE anything
    # observable happens. The order matters: ``force_set_phase("executing")``
    # writes the phase the operator and the watchdog read, and the spawn
    # starts a subprocess whose own failure is invisible from here. So a
    # ``project_dir`` that is gone (a deleted worktree, a typo) used to
    # leave the plan stamped ``executing`` with nothing running — the
    # ghost state this check exists to prevent.
    #
    # The validation is the shared one (``project_dir_guard``), so the
    # repair path and the start-execution route cannot drift apart.
    try:
        project_dir = validate_project_dir(project_dir)
    except ProjectDirInvalidError as exc:
        _server.logger.error(
            "[repair_async] project_dir rejected plan=%s: %s", plan_id, exc)
        with _server._execution_state_lock:
            _state = _server._execution_state.setdefault(plan_id, {})
            _state.update({
                'status': 'failed',
                'stop_reason': 'project_dir_invalid',
                'project_dir': exc.project_dir,
                'ended_at': datetime.now().isoformat(),
            })
        _write_project_dir_rejection(plan_dir, exc)
        if on_complete is not None:
            try:
                on_complete(-1)
            except Exception:
                _server.logger.exception(
                    "[repair_async] on_complete(-1) crashed plan=%s", plan_id)
        return {'status': 'failed', 'reason': 'project_dir_invalid'}

    # Seed ``_execution_state`` BEFORE spawning so the watchdog sees the
    # new pid from the very first heartbeat tick. Without this, a 30s
    # window opens where ``_execution_state`` has no entry for plan_id
    # and the lazy check returns no-op.
    state: dict = {}
    with _server._execution_state_lock:
        state = _server._execution_state.setdefault(plan_id, {
            "logs": [],
            "project_dir": str(project_dir),
            "started_at": datetime.now().isoformat(),
            "ended_at": None,
            "stop_reason": None,
            "sync_targets": None,
        })
        state["status"] = "running"
        state["pid"] = None
        state["log_path"] = str(log_path)
        state["started_at"] = datetime.now().isoformat()
        state["ended_at"] = None
        state["stop_reason"] = None
        # The death of THIS round: it is written by the failed-round
        # branch when the executor was killed by a signal, and it is
        # reset here so a previous round's death cannot be read as this
        # one's (the state dict is keyed by plan_id and survives across
        # rounds).
        state["repair_death"] = None
        state["process"] = None
        # ``_source`` distinguishes repair subprocess from main execution
        # subprocess in watchdog / status / card rendering paths. Both
        # share ``_execution_state`` but the lifecycle and callback
        # semantics are different.
        state["_source"] = "repair_execution"
        state["_on_complete"] = on_complete

    # Mirror the main-execution path's plan_state transition. ``force_set_phase``
    # bypasses the legal-transition guard because the executor subprocess
    # has its own ``start_execution`` flow which will re-assert the phase.
    try:
        _server.PlanState(plan_dir).force_set_phase("executing")
    except Exception:
        _server.logger.exception("[repair_async] force_set_phase(executing) failed plan=%s", plan_id)

    # Spawn the subprocess. Same helper as main execution, so the
    # stdout→log-file redirect + no-PIPE-buffer deadlock fix from
    # plan 2026-09-06 carries over.
    #
    # ``role="repair_executor"``: this executor is the plan's child,
    # and the reaper has to be able to say so. It reaps by role and in
    # a fixed order (children first, parents last), so a repair
    # executor recorded as a plain ``executor`` is indistinguishable
    # from the plan's main executor — and the ordering that lets the
    # repair round be torn down *before* the main executor is lost.
    # This is the path production actually runs: the synchronous
    # :func:`_run_repair_execution` has no production caller.
    #
    # ``extra_env`` carries the scene (see the docstring): the executor is
    # a child process, so the environment is the only channel that reaches
    # it.  ``None`` means "no scene" — the helper adds nothing then, and
    # the ordinary repair dispatch is unchanged.
    extra_env = {"PDT_EXECUTOR_SCENE": scene} if scene else None
    try:
        process, _log = _server._spawn_executor_subprocess(
            plan_id=plan_id,
            backend_dir=backend_dir,
            project_dir=project_dir,
            tasks_file=tasks_file,
            tool=tool,
            extra_args=None,
            log_path=log_path,
            role="repair_executor",
            extra_env=extra_env,
        )
    except OSError as exc:
        # Spawn failed — mirror main execution's failure path.
        _server.logger.exception("[repair_async] spawn failed plan=%s: %s", plan_id, exc)
        state["status"] = "failed"
        state["stop_reason"] = "repair_spawn_failed"
        state["ended_at"] = datetime.now().isoformat()
        # Persist failure to plan_execution so /status endpoint sees it.
        try:
            from state_machine.db.connection import open as _open_db
            from state_machine.db.schema import migrate as _migrate
            from state_machine.repositories.execution_repository import (
                ExecutionRepository as _ExecRepo,
                PlanNotFoundError as _PlanNotFoundError,
            )
            _persist_conn = _open_db(_server._state_db_path())
            try:
                _migrate(_persist_conn)
                _ExecRepo(_persist_conn).update_status(plan_id, "failed")
            finally:
                _persist_conn.close()
        except _PlanNotFoundError:
            pass
        except Exception:
            _server.logger.exception(
                "[repair_async] update_status to plan_execution failed plan=%s",
                plan_id,
            )
        # Fire on_complete(-1) so the verification loop knows spawn
        # failed; the callback decides whether to retry / record_terminal.
        if on_complete is not None:
            try:
                on_complete(-1)
            except Exception:
                _server.logger.exception("[repair_async] on_complete(-1) crashed plan=%s", plan_id)
        # No subprocess of ours is running — but ``on_complete(-1)`` ran
        # inline above and may itself have re-entered the chain and
        # dispatched one, so ask the live record rather than assuming.
        if outcome is not None:
            outcome.handed_off = _server._plan_execution_in_flight(plan_id)
        return {"status": "failed", "pid": None}

    with _server._execution_state_lock:
        state["pid"] = process.pid
        state["process"] = process

    # Persist the new pid to state.db.plan_execution so the /status
    # endpoint (which reads from ExecutionRepository) reflects the
    # running subprocess.
    try:
        from state_machine.db.connection import open as _open_db
        from state_machine.db.schema import migrate as _migrate
        from state_machine.repositories.execution_repository import (
            ExecutionRepository as _ExecRepo,
            PlanNotFoundError as _PlanNotFoundError,
        )
        _persist_conn = _open_db(_server._state_db_path())
        try:
            _migrate(_persist_conn)
            _ExecRepo(_persist_conn).update_fields(
                plan_id,
                project_dir=str(project_dir),
                exec_pid=process.pid,
                exec_status="running",
                # 2026-12-20 (arch decision 2 — the stop-reason
                # lifecycle): a run that STARTS says nothing about why
                # the PREVIOUS run ended.  The stale reason — the
                # ``server_shutdown`` of the run the server took down,
                # or a ``waiting_for_quota`` — would otherwise stay on
                # the row for the whole of this run and be read as this
                # run's verdict: the row answers "why did this run
                # stop?" with the previous run's answer.
                #
                # The clear belongs HERE, in the same write that stamps
                # ``running``: ``update_status`` cannot express it
                # (``stop_reason=None`` leaves the column exactly as it
                # found it), so a caller that wants a clean row has to
                # say so explicitly, and the one write that says "this
                # run has started" is this one.
                stop_reason=None,
            )
        finally:
            _persist_conn.close()
    except _PlanNotFoundError:
        pass
    except Exception:
        _server.logger.exception(
            "[repair_async] update_fields to plan_execution failed plan=%s",
            plan_id,
        )

    # One writer for both repair paths — see :func:`_repair_exit_writer`.
    # The exit is written from the background thread, because the exit
    # happens there: this function returns while the subprocess is
    # still running.
    write_exit = _repair_exit_writer(plan_id, plan_dir)

    def _run() -> None:
        # Set when the server's own shutdown ended this round.  A round
        # the shutdown ended has no verdict of its own: the verdict is
        # the next boot's, and everything that would write one -- the
        # exit verdict below and the re-entry callback after it --
        # stands down together.
        interrupted_by_shutdown = False
        # 2026-11-20 (arch decision R1): the pause's two verdicts.
        # ``_pause_honoured`` says the pause took and the round ends as
        # ``stopped``; ``_pause_kill_incomplete`` says the kill did not
        # land, so the plan is still running and the round does not end.
        _pause_honoured = False
        _pause_kill_incomplete = False
        try:
            # ``process.wait()`` is safe — stdout/stderr redirected to
            # log file (no PIPE-buffer deadlock). The verification
            # watchdog is unaware of this thread, but the executor
            # watchdog (``_lazy_check_execution``) IS — it sees the
            # updated ``_execution_state[plan_id].pid`` and will fire
            # ``_mark_failed_dead`` if the subprocess crashes.
            process.wait()
            # The process really has ended — the exit is written here
            # and nowhere earlier. Without it the pid stays in the
            # live set of the ledger forever, and the reaper goes on
            # collecting a process that ended long ago.
            write_exit(process, process.returncode, "repair_finished")
            with _server._execution_state_lock:
                # 2026-10-23: the "finished cleanly" flag is the executor
                # watchdog's yield signal — ``_lazy_check_execution``
                # early-returns instead of firing ``_mark_failed_dead``
                # when it is set. It therefore has to mean "the
                # subprocess exited 0", nothing else. Writing it
                # unconditionally (as this path used to) told the
                # watchdog to stand down over a crashed executor, so a
                # non-zero exit was never accounted for by anything.
                #
                # The return code itself is recorded unconditionally.
                state["executor_returncode"] = process.returncode
                # 2026-09-11 plan v11: set the watchdog-friendly
                # "finished cleanly" flag BEFORE any subsequent state
                # mutation, mirroring the main execution path's fix
                # for the same race window.  Explicit True or False, not
                # "leave it alone": the state dict is keyed by plan_id and
                # survives across rounds, so a previous round's ``True``
                # would otherwise linger here and keep the watchdog
                # yielding over this crash.
                state["executor_finished_cleanly"] = (
                    process.returncode == 0
                )
                # ------------------------------------------------------------
                # 2026-11-01: ONE verdict for the whole batch.
                #
                # A 0 return code means "the subprocess did not crash",
                # nothing more.  The repair path used to read it as "the
                # repair round is done", which is false whenever the
                # executor bailed out early: ``agent.py`` hits
                # ``No schedulable micro-layer found`` and just
                # ``break``s — no exception, no non-zero exit.  That
                # wrote ``exec_status='completed'`` with
                # ``stop_reason IS NULL`` for a round whose repair
                # tasks were still ``pending`` and would never run.
                #
                # So the runtime overlay is cross-checked the same way
                # the main execution path does (``routes/execution.py``
                # → ``_count_unfinished_tasks``) and BOTH exits — the
                # zero one and the non-zero one — are judged by ONE
                # classifier
                # (:func:`verification.repair_outcome.classify_repair_outcome`,
                # reached through :func:`_repair_batch_stop_reason`).
                # The outcome it produces is what lands in the state:
                # work was LEFT (``repair_batch_not_drained``), a repair
                # task broke (``repair_task_failed``), or the gate is
                # still red (``repair_gate_red``).
                #
                # There is no second judgement here that could disagree
                # with it, so the four outcomes cannot overwrite each
                # other: the old "pending > 0 writes one reason, rc != 0
                # writes another" pair of branches is gone, and what is
                # left only READS the outcome.
                #
                # A killing is not a judgement either — it is a fact
                # about the PROCESS — so it is recorded in its own field
                # (``repair_death``) instead of being spelled over the
                # outcome's reason.  Spelling it there used to hide the
                # work fact the redispatch reads.
                #
                # Accounting only. The unfinished rows stay exactly
                # as they are (``pending`` / ``in_progress`` /
                # ``failed``) — they genuinely did not run and are
                # genuinely not entitled to run behind a failed
                # upstream.
                #
                # In particular this does NOT mark them ``skipped``.
                # The main path's ``partial_completion`` branch does,
                # and copying that here would be a real weakening of
                # the dependency contract: ``skipped`` is a terminal
                # SUCCESS status that unlocks downstream under
                # ``agent.is_dependency_ready``, so labelling a task
                # "blocked behind a failed upstream" as skipped would
                # let its downstream start without the upstream's
                # output. Only the status and stop_reason are written.
                # ------------------------------------------------------------
                #
                # 2026-11-19 (base side, merged in): a round the server's
                # own shutdown ended has NO verdict of its own.  The
                # verdict is the next boot's, and everything that would
                # write one — the exit verdict below and the re-entry
                # callback after it — stands down together.
                if (
                    process.returncode != 0
                    and _server._shutdown_interrupted(plan_id)
                ):
                    # The server is on its way out and it is what killed
                    # the repair executor.  A "repair_non_zero_exit"
                    # verdict would say the repair crashed, and it would
                    # overwrite the shutdown checkpoint with a terminal
                    # phase; the next boot parks the plan from the
                    # checkpoint instead.
                    #
                    # No verdict is written: the run did not end, the
                    # server did.  The record keeps saying "running",
                    # and the checkpoint on disk is what the next boot
                    # parks the plan from.
                    _server.logger.info(
                        "[repair_async] server is shutting down; plan=%s "
                        "is left for the restart to park",
                        plan_id,
                    )
                    # The re-entry callback stands down with the verdict.
                    # It is not a verdict writer: it starts a *fresh*
                    # verification round and writes the plan's phase
                    # (``begin_verification``).  During a shutdown that
                    # is new work on a server that is going away, and the
                    # phase it writes contradicts the checkpoint the next
                    # boot parks the plan from.  The round is the next
                    # boot's to start.
                    #
                    # 2026-12-20 (arch decision 2 — the stop-reason
                    # lifecycle): the ROW has to carry the park too.
                    # A shutdown-parked run has ONE shape, and it is a
                    # PAIR: ``exec_status='stopped'`` TOGETHER WITH
                    # ``stop_reason='server_shutdown'``
                    # (``routes.execution._is_a_shutdown_parked_run``).
                    # The status alone is not recognised, and neither is
                    # the reason alone — so a row that says "running"
                    # (which is what this arm used to leave behind)
                    # cannot be recognised as a park at all, and the
                    # startup reconcile leaves the plan stranded in a
                    # phase nobody owns.
                    state["status"] = "stopped"
                    state["stop_reason"] = SHUTDOWN_STOP_REASON
                    interrupted_by_shutdown = True
                else:
                    # ------------------------------------------------------------------
                    # 2026-11-25 (base merge origin/main@a0b28e74 — the
                    # scheduler pause UX): TWO verdicts live here, and BOTH
                    # of them are kept.
                    #
                    # base side (2026-11-20): the PAUSE.  A pause that was ASKED
                    # FOR is not a failure: the exit code cannot tell the two
                    # apart — the SIGTERM the pause's own kill sends looks
                    # exactly like a crash — so the intent on disk is what
                    # decides it.  The intent is READ, never assumed: a torn or
                    # reasonless file reads as no intent (see
                    # :func:`pause_state.read_pause_intent`), so a damaged file
                    # cannot turn a crash into a pause.
                    #
                    # branch side: the CLASSIFIER.  The batch's ending is ONE
                    # verdict, produced by :func:`_repair_batch_stop_reason`:
                    # the work facts (work LEFT / a repair task broke) outrank
                    # the exit code, and a quota-starved round is PARKED, not
                    # failed.
                    #
                    # The pause check comes FIRST: it answers "was this round
                    # PAUSED?", and a pause is neither a crash nor a batch
                    # verdict — it is the operator's own stop.  Only a round
                    # that is NOT a pause is judged by the classifier.
                    #
                    # The check only applies to a round that did NOT end
                    # cleanly (exit code 0).  base's pause branch sat in the
                    # ``else`` of ``if returncode == 0``, so a round the
                    # executor finished on its own is the classifier's to
                    # judge, and a pause intent left on disk is not re-read as
                    # a verdict about it.
                    #
                    # ``executor_finished_cleanly`` needs nothing here: it is
                    # written above as ``process.returncode == 0``, which is
                    # exactly base's explicit ``False`` for this branch.
                    # ------------------------------------------------------------------
                    from pause_state import read_pause_intent

                    _pause_intent = (
                        read_pause_intent(plan_dir)
                        if process.returncode != 0
                        else None
                    )
                    if _pause_intent is not None:
                        _surviving = _pause_surviving_pids(plan_dir)
                        if _surviving:
                            # The kill did not land: the plan is still
                            # running, so it is NOT stopped and its phase
                            # stays where it is.  The reason says why — a
                            # pause was requested and the pause did not take.
                            _pause_kill_incomplete = True
                            state["stop_reason"] = (
                                BASE_DRIFT_PAUSE_KILL_INCOMPLETE_REASON
                            )
                            _server.logger.warning(
                                "pause_kill_incomplete plan=%s pids=%s",
                                plan_id, _surviving,
                            )
                        else:
                            # The tree is gone: the pause is honoured and the
                            # round ends as ``stopped`` — the status a resume
                            # can pick up.  The intent is cleared once that
                            # status is on disk.
                            state["status"] = "stopped"
                            state["stop_reason"] = "paused"
                            _pause_honoured = True
                        # A paused round is not a batch verdict: it neither
                        # failed a repair task nor left work behind.  Both
                        # flags are written EXPLICITLY — the state dict is
                        # keyed by plan_id and survives across rounds, so a
                        # previous round's ``True`` would otherwise linger
                        # here and be read as this round's verdict.
                        state["repair_failed"] = False
                        state["should_continue"] = False
                    else:
                        (
                            _stop_reason, _pending, _outcome, _death,
                        ) = _repair_batch_stop_reason(
                            plan_id, tasks_file, process.returncode,
                            state.get("round"),
                        )
                        if _outcome is None:
                            # The rows could not be read, so no classified
                            # verdict is supportable — and no positive claim is
                            # made about the batch either: it neither failed a
                            # repair task nor left work behind, because nobody
                            # could tell.
                            state["repair_failed"] = False
                            state["should_continue"] = False
                        else:
                            # The outcome's own flags travel with the reason:
                            # ``repair_failed`` says a repair task ITSELF broke,
                            # ``should_continue`` says work was LEFT — the reason
                            # to run the NEXT round, not to stop the chain.
                            state["repair_failed"] = _outcome.repair_failed
                            state["should_continue"] = _outcome.should_continue
                        if _stop_reason is None:
                            # The batch DRAINED: exit code 0, nothing queued,
                            # nothing failed.  The round completed.
                            state["status"] = "completed"
                            state["stop_reason"] = None
                            state["repair_unfinished_tasks"] = 0
                        elif _pending > 0 and _repair_parked_for_quota(tasks_file):
                            # 2026-11-02: the executor parked the plan for
                            # quota — every provider ran out of capacity — and
                            # exited 0.  The leftover repair tasks are not
                            # "work that failed to happen": nobody COULD run
                            # them.  Recording that as a failure told the
                            # operator their plan was broken when the only
                            # thing that had happened was that the providers
                            # ran dry, so the round is PARKED instead, under
                            # the same word the main execution path parks
                            # under (``plan_status.QUOTA_WAIT_PHASE``).
                            #
                            # The marker is the executor's OWN decision about
                            # THIS round — it clears a stale one at the start of
                            # every run — so it is evidence, not a leftover.
                            #
                            # Accounting only, exactly like the failure branch
                            # below: the unfinished rows stay as they are
                            # (``pending`` / ``in_progress`` / ``failed``) and
                            # are NOT marked ``skipped``.  ``skipped`` is a
                            # terminal SUCCESS status that unlocks downstream
                            # under ``agent.is_dependency_ready``, so it would
                            # let a downstream task start without the
                            # upstream's output.
                            state["status"] = QUOTA_WAIT_PHASE
                            state["stop_reason"] = QUOTA_WAIT_PHASE
                            state["repair_unfinished_tasks"] = _pending
                            # 2026-11-15 (arch decision R1 — 停放态原样保留):
                            # the EXECUTION side is parked above; the
                            # VERIFICATION side is parked here.  Without it
                            # the ``plan_verification`` row keeps saying
                            # ``running`` and no snapshot is written, so the
                            # round this plan stopped at is unknowable and
                            # the resume has no round to pick up.
                            _park_verification_round_for_quota(
                                plan_id, int(state.get("round") or 0),
                            )
                            _server.logger.warning(
                                "[repair_async] executor exited %s with %d repair "
                                "task(s) still pending because every provider ran out "
                                "of quota plan=%s round=%s — parking the plan, not "
                                "failing it",
                                process.returncode, _pending, plan_id,
                                state.get("round"),
                            )
                        else:
                            # Work was left, a repair task broke, or the gate is
                            # still red — the classifier's verdict, verbatim.
                            state["status"] = "failed"
                            # The OUTCOME is the classification table's, word
                            # for word: the kind, the flags and the pending
                            # count say what happened to the BATCH (work
                            # left, a repair task broke, the gate is red).
                            #
                            # The DEATH is a fact about the PROCESS, so it
                            # is recorded in its own field instead of being
                            # spelled over the outcome's reason.  It used to
                            # be spelled over it, and that hid the one fact
                            # the chain acts on: the redispatch that asks
                            # "is there work left?" reads the
                            # ``repair_batch_not_drained:`` spelling, so a
                            # death written there turned a pending repair
                            # task into the end of the verification chain
                            # instead of the reason to run the next round.
                            #
                            # Both facts are kept, and neither is allowed to
                            # overwrite the other: the reason says what the
                            # batch did, the death says what killed the
                            # executor.
                            state["stop_reason"] = _stop_reason
                            state["repair_death"] = _death
                            state["repair_unfinished_tasks"] = _pending
                # A parked round is not over — ``ended_at`` stays None so
                # the readers that ask "did this run end?" are not told
                # it did.  Every other outcome (completed, failed) ends
                # the round.  A pause whose kill did not land is not
                # over either: the plan is still running.
                state["ended_at"] = (
                    None
                    if (
                        state["status"] == QUOTA_WAIT_PHASE
                        or _pause_kill_incomplete
                    )
                    else datetime.now().isoformat()
                )

            # Persist terminal status to plan_execution.
            _status_written = False
            try:
                from state_machine.db.connection import open as _open_db
                from state_machine.db.schema import migrate as _migrate
                from state_machine.repositories.execution_repository import (
                    ExecutionRepository as _ExecRepo,
                    PlanNotFoundError as _PlanNotFoundError,
                )
                _persist_conn = _open_db(_server._state_db_path())
                try:
                    _migrate(_persist_conn)
                    _ExecRepo(_persist_conn).update_status(
                        plan_id,
                        state["status"],
                        # 2026-12-20 (arch decision 2): the reason lands
                        # WITH the status.  The shutdown park is
                        # recognised by the PAIR (status, reason), so a
                        # status without its reason is not a park — and
                        # the reason is known here and nowhere else: the
                        # round's own verdict put it in the state.
                        #
                        # This mirrors the main execution path's watcher
                        # (``routes/execution.py``), which writes its
                        # verdict the same way.  A row that kept the
                        # reason of whatever wrote it last (the startup
                        # reconcile's) answered "why did this run stop?"
                        # with a stale explanation.
                        stop_reason=state.get("stop_reason"),
                    )
                    _status_written = True
                finally:
                    _persist_conn.close()
            except _PlanNotFoundError:
                pass
            except Exception:
                _server.logger.exception(
                    "[repair_async] update_status to plan_execution failed plan=%s",
                    plan_id,
                )

            # The pause's intent is cleared only once the status it
            # claims is on disk.  Clearing it first would leave a round
            # that says "stopped" with nothing on disk to show that a
            # pause was ever asked for; a write that FAILED would leave
            # a round that never landed with its intent gone — and the
            # next round would find no evidence of the pause at all and
            # write the crash back as a failure.
            if _pause_honoured and _status_written:
                from pause_state import clear_pause_intent

                clear_pause_intent(plan_dir)

            # Fire on_complete callback. The callback runs in this
            # background thread (NOT the FastAPI request thread).
            # It will route through ``_on_repair_complete`` which
            # bumps max_rounds, CASes routing stage, and invokes a
            # fresh ``start_verification_cycle`` to re-confirm VPs.
            #
            # A round the shutdown ended does not fire it: the next
            # boot owns the round that follows this one.
            cb = state.get("_on_complete")
            if cb is not None and not interrupted_by_shutdown:
                try:
                    cb(process.returncode)
                except Exception as _cb_exc:
                    # 2026-12-12 — the same rule as everywhere else: a
                    # quota exhaustion parks the round, it is not a
                    # crash.  The callback handles it itself in the
                    # normal case, so reaching this arm means the signal
                    # came from somewhere the callback did not own —
                    # and the answer is still the park, not a log line.
                    if isinstance(_cb_exc, QuotaWaitExhausted):
                        _park_round_for_quota_exhaustion(
                            plan_id, 0, _cb_exc,
                        )
                    else:
                        _server.logger.exception(
                            "[repair_async] on_complete callback crashed plan=%s rc=%d",
                            plan_id,
                            process.returncode,
                        )
                finally:
                    # 2026-09-15: the callback runs the whole next
                    # verification round synchronously on THIS thread and
                    # binds its own state.db connection into
                    # ``_verification_state[plan_id]`` (see the
                    # re-entry block in ``_on_repair_complete``). Nothing
                    # else closes it on this path — the auto-loop thread
                    # that normally owns the slot has already returned —
                    # so release it here once the round is done.
                    _release_verification_state_conn(plan_id)
        except Exception:
            _server.logger.exception("[repair_async] background wait crashed plan=%s", plan_id)
            if _server._shutdown_interrupted(plan_id):
                # The same rule as the exit above.  A crash the shutdown
                # caused is not a crash verdict, and the re-entry
                # callback stands down with it: the plan is left for the
                # restart to park from the checkpoint.
                interrupted_by_shutdown = True
                _server.logger.info(
                    "[repair_async] server is shutting down; plan=%s "
                    "is left for the restart to park",
                    plan_id,
                )
            else:
                with _server._execution_state_lock:
                    state["status"] = "failed"
                    state["stop_reason"] = "process_died_unexpectedly"
                    state["ended_at"] = datetime.now().isoformat()
            cb = state.get("_on_complete")
            if cb is not None and not interrupted_by_shutdown:
                try:
                    cb(-1)
                except Exception as _cb_exc:
                    # 2026-12-12 — the same rule as the arm above: a
                    # quota exhaustion parks the round, it is not a crash.
                    if isinstance(_cb_exc, QuotaWaitExhausted):
                        _park_round_for_quota_exhaustion(
                            plan_id, 0, _cb_exc,
                        )
                    else:
                        _server.logger.exception(
                            "[repair_async] on_complete(-1) crashed plan=%s",
                            plan_id,
                        )
        finally:
            # The exit for a round that died before or during the wait:
            # the pid is not live any more, so the ledger must not say
            # it is. No-op after the normal path already wrote it.
            write_exit(process, None, "repair_aborted")

    # Usage-registry attribution: bind plan_id for every LLM call the
    # repair async path makes (repair generation + verification round).
    threading.Thread(
        target=_server._run_in_plan_ctx, args=(plan_id, _run), daemon=True
    ).start()
    if outcome is not None:
        outcome.handed_off = _server._plan_execution_in_flight(plan_id)
    return {"status": "started", "pid": process.pid}


#: 2026-10-23 (accident B — the repair path's ghost state): the
#: verification STATUSES that mean "this verdict ends the chain".
#:
#: 2026-09-20 (post-mortem) reached the conclusion for the convergence
#: reasons — what ends the chain is the VERDICT (the status); the stop
#: reason only DESCRIBES it.  It was never applied to the repair path,
#: so ``repair_non_zero_exit`` and the segmented
#: ``repair_batch_not_drained:<reason>:<n>_pending`` — neither of which
#: can be enumerated in a fixed reason set — left the plan parked at
#: ``current_phase='executing'`` forever: the repair round was over
#: while the plan still looked like it was running.
#:
#: A caller that is mid-loop (the executor subprocess is still
#: in-flight) says so explicitly with ``chain_ending=False``; the
#: status alone must not end the chain behind the executor's back.
_TERMINAL_VERIFICATION_STATUSES = frozenset({"passed", "failed", "loop_stopped"})


#: 2026-11-13: the verdict a repair callback writes when it refuses to
#: start its round because ANOTHER live round already holds the plan's
#: service-owner role.
#:
#: It is a chain-ending reason in its own right: the refused round
#: dispatched nothing, and the plan is left with no round of its own —
#: so a caller that ever reported it with a non-terminal status must
#: not leave the plan parked in the verification family, looking as
#: though a round were still running behind it.
#:
#: It lives here, next to the other terminal vocabularies, because
#: ``server.VERIFICATION_TERMINAL_STOP_REASONS`` is the recorder's
#: COMPATIBILITY set — it still ends the chain for a caller that
#: reports a non-terminal status carrying a terminal reason, and this
#: reason is one of them.
SERVICE_OWNER_CLAIM_REFUSED_STOP_REASON = "service_owner_claim_refused"

#: 2026-11-22: the verdict for a round that had failures and produced no
#: repair task at all.
#:
#: An empty repair queue means two very different things: "there is
#: nothing to repair" (the round passed, or everything was already
#: repaired) and "there were failures, and nobody turned them into a
#: task".  The second one used to be answered by routing the plan back
#: to ``executing`` — where the executor finds no work, exits, and hands
#: the chain straight back to verification.  A silent loop that never
#: converges and never says why.
#:
#: So this verdict ends the chain and hands the plan to a human: the
#: failures are real, the framework could not turn them into work, and
#: only an operator can say what should happen to them.
FAILURES_WITHOUT_REPAIR_TASKS_STOP_REASON = "failures_without_repair_tasks"

#: The stop reasons this module adds to the recorder's chain-ending
#: set.  See :data:`SERVICE_OWNER_CLAIM_REFUSED_STOP_REASON`.
_ROUND_INSTANCE_TERMINAL_STOP_REASONS = frozenset(
    {SERVICE_OWNER_CLAIM_REFUSED_STOP_REASON},
)


def _terminal_write_ends_the_chain(
    status: str,
    stop_reason: str,
    chain_ending: Optional[bool] = None,
) -> bool:
    """Whether a terminal write ends the verification chain.

    2026-11-13: extracted from :func:`_persist_verification_terminal`
    so the rule can be asked on its own.  It decides two things that
    must not drift apart — whether the routing phase is moved out of
    the verification family, and whether the plan is closed — so it
    is stated once, here, and both the recorder and its tests read
    it from here.

    The rule:

      * an explicit ``chain_ending`` wins — the caller knows whether
        the executor subprocess is still in flight, and nothing here
        may overrule it;
      * otherwise the STATUS decides: ``passed`` / ``failed`` /
        ``loop_stopped`` end the chain (the stop reason only
        DESCRIBES the verdict);
      * and a stop reason that ends a chain in its own right ends it
        too, even when the status does not say so.
    """
    if chain_ending is not None:
        return chain_ending
    return (
        status in _TERMINAL_VERIFICATION_STATUSES
        or stop_reason in _server.VERIFICATION_TERMINAL_STOP_REASONS
        or stop_reason in _ROUND_INSTANCE_TERMINAL_STOP_REASONS
    )


def _round_is_invalidated(plan_id: str, round_token: Any) -> bool:
    """Has ``round_token`` been declared dead for this plan's round?

    The mark is the round's own token, written by the watchdog into the
    plan directory (see :mod:`zombie_rounds`).  A round that was
    declared dead has been written off: the plan has moved past it, and
    whatever the round does next is not the plan's business any more.

    ``False`` in every case that is not an explicit "yes":

    * no token — the callers that predate the round token (and the
      watchdog itself, which is the thing that DECLARES the death and
      therefore has to be able to write the terminal state) name no
      round;
    * a token that was never declared dead;
    * a plan whose marker file cannot be read — the same degradation
      :mod:`zombie_rounds` itself promises.  A damaged bookkeeping file
      must not be the reason a live round cannot record its verdict.

    The lookup is therefore best-effort in both directions: it raises
    rather than deciding, and a failure is logged and answered "live".
    """
    token = _round_token_of(round_token)
    if not token:
        return False
    try:
        plan_dir = _server._plan_dir(plan_id)
    except Exception:  # noqa: BLE001 — a bad plan id names no round
        return False
    try:
        return bool(zombie_rounds.is_invalidated(plan_dir, token))
    except Exception:  # noqa: BLE001 — a broken marker is not a verdict
        _server.logger.warning(
            "[verification_terminal] could not read the zombie-round "
            "marker for plan=%s round=%s; treating the round as live",
            plan_id, token, exc_info=True,
        )
        return False


def _mint_round_generation(
    plan_id: str,
    round_token: str,
    *,
    role: str = "verification",
) -> Optional[int]:
    """Mint the generation this round owns the plan with.

    A round that has the plan is the round that may write the plan's
    ending.  The generation says so in the row itself: the round's own
    token becomes the row's ``executor_token`` and the round's number
    becomes the row's ``executor_epoch`` — and the number only ever
    goes up.

    So when the NEXT round takes over, the row names a generation this
    round does not have, and this round's late verdict is refused
    instead of landing on a plan that has moved on.

    ``None`` when the generation could not be minted: the round then
    runs unguarded, which is the behaviour every writer had before the
    generation existed.  A round that cannot be guarded must still be
    able to work.
    """
    token = _round_token_of(round_token)
    if not token:
        return None
    try:
        import state_authority as _state_authority

        handle = _state_authority.start_stage(
            plan_id, role=role, token=token,
        )
    except Exception:  # noqa: BLE001 — an unguarded round still works
        _server.logger.exception(
            "[verification_loop] could not mint the generation for "
            "plan=%s round=%s; the round runs unguarded",
            plan_id, token,
        )
        return None
    _server.logger.info(
        "[verification_loop] the round owns the plan plan=%s round=%s "
        "generation=%s",
        plan_id, token, handle.epoch,
    )
    return handle.epoch


def _terminal_epoch(
    plan_id: str,
    round_token: Optional[str],
    epoch: Optional[int] = None,
) -> Optional[int]:
    """The generation this terminal write belongs to.

    The writer that was given the generation says so, and its word is
    the word.  The writer that kept only the round's token asks the
    authority which generation that token was minted with — and the
    answer is the generation the token belongs to, NOT the generation
    that happens to be current: asking the row "which generation is
    this?" would answer "the current one" every time, which is the
    question that must not be asked.

    ``None`` means "this write names no generation": the callers that
    predate the token (the watchdog's own write, the startup
    reconciliation re-emitting a verdict that was already decided) are
    not guarded, and their behaviour is unchanged.
    """
    if epoch is not None:
        return int(epoch)
    token = _round_token_of(round_token)
    if not token:
        return None
    try:
        import state_authority as _state_authority

        return _state_authority.stage_epoch_for(plan_id, token)
    except Exception:  # noqa: BLE001 — a broken lookup names no generation
        _server.logger.warning(
            "[verification_terminal] could not resolve the generation of "
            "round=%s plan=%s; the write is not a guarded one",
            token, plan_id, exc_info=True,
        )
        return None


def _repair_generation_is_stale(plan_id: str) -> bool:
    """Has the round that asked for this repair been overtaken?

    The repair is the round's work: the round is the one that owns the
    plan, and the repair inherits that ownership.  So the repair's
    generation IS the round's generation, and the question the repair
    asks before it acts is the question the round's own terminal write
    asks: "is the generation I hold still the one the row names?".

    The answer comes from the DATABASE.  The file marker
    (:mod:`zombie_rounds`) can only see what somebody remembered to
    write into it, and the round nobody noticed dying is exactly the
    round whose marker was never written — so the marker is a
    redundant guard and the row is the decider.

    ``False`` when the round names no generation at all: a round that
    never had one cannot be late for one.
    """
    epoch = _terminal_epoch(plan_id, _round_token_of_state(plan_id))
    if epoch is None:
        return False
    try:
        import state_authority as _state_authority

        result = _state_authority.check_generation(
            plan_id,
            epoch,
            role="repair",
            db_path=_server._state_db_path(),
        )
    except Exception:  # noqa: BLE001 — a broken lookup names no generation
        _server.logger.warning(
            "[repair_async] could not read the generation of plan=%s; the "
            "repair is not a guarded one",
            plan_id,
            exc_info=True,
        )
        return False
    return not result.ok


#: How many times the phase CAS is attempted before it gives up.
#:
#: The CAS is a read followed by a write, and the write carries the
#: reading it was made against.  A row that changed in between — a
#: metadata write, which moves the version and nothing else — is read
#: again and the CAS is attempted once more, because the predicate is
#: what this method promises to enforce.
_CAS_ATTEMPTS = 5


def _cas_verification_phase(
    plan_id: str,
    expected_phases: tuple,
    target: str,
    *,
    epoch: Optional[int] = None,
) -> bool:
    """Move the plan's phase out of the verification family — if it is still ours.

    Two questions, asked together and answered together, inside the
    transaction that performs the write:

    * the phase predicate — "the plan is where the caller expects it";
    * the generation — "the caller is still the one allowed to move it".

    The first is the repository's CAS.  The second is what the
    repository's CAS cannot say: a phase predicate that still holds
    says nothing about whether the writer that holds it is the one that
    is still in charge.  A round that was overtaken leaves the plan in
    the verification family, so the predicate holds and the write would
    land — unless the generation is part of the check.

    The write goes through the state authority, which owns the phase
    column, the version and the phase history, so "the phase moved" and
    "the history was recorded" land in one transaction.

    Returns True when the phase moved.  False when it did not: the
    plan was not where the caller expected, the caller's generation was
    no longer current, or the write could not be made.  A refusal is
    not an error here — the terminal write has four steps and they are
    all best-effort.
    """
    try:
        import state_authority as _state_authority
        from notifications.state_events import KIND_PLAN_PHASE_CHANGED
        from state_machine.db.connection import open as _open_db
        from state_machine.db.schema import migrate as _migrate

        conn = _open_db(_server._state_db_path())
        try:
            _migrate(conn)
            db_path = _state_authority.db_path_of(conn)
            for _attempt in range(_CAS_ATTEMPTS):
                row = conn.execute(
                    "SELECT current_phase, version FROM plan_routing "
                    "WHERE plan_id = ?",
                    (plan_id,),
                ).fetchone()
                if row is None:
                    return False
                current_phase, current_version = row[0], int(row[1])
                if current_phase not in expected_phases:
                    # The plan is not where the caller expected it to be:
                    # somebody else already moved it.  Nothing to do.
                    return False
                result = _state_authority.apply(
                    plan_id,
                    _state_authority.Expectation(
                        phase=current_phase,
                        version=current_version,
                        epoch=epoch,
                    ),
                    _state_authority.Transition(
                        target_phase=target,
                        table_writes={"plan_routing": {"substage": None}},
                        # The routing row is a MIRROR of a decision the
                        # workflow made elsewhere: the edge tables are not
                        # consulted, because this write is not the
                        # workflow taking a step.
                        enforce_transition=False,
                        event={
                            "kind": KIND_PLAN_PHASE_CHANGED,
                            "phase": target,
                            "previous_phase": current_phase,
                            "substage": None,
                        },
                        reason="verification_loop._cas_verification_phase",
                    ),
                    _state_authority.Actor(role="verification_loop"),
                    db_path=db_path,
                )
                if result.ok:
                    return True
                if result.code == _state_authority.ReasonCode.VERSION_CONFLICT:
                    # Somebody wrote the row between the read and the
                    # write: read it again and try once more.
                    continue
                # STALE_EPOCH, STATE_NOT_ALLOWED, anything else: the
                # phase does not move.
                return False
            return False
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001 — the phase write is best-effort
        _server.logger.exception(
            "[verification_terminal] the phase CAS failed plan=%s target=%s",
            plan_id, target,
        )
        return False


# ---------------------------------------------------------------------------
# The terminal checkpoint — what a plan that stopped with work unfinished
# leaves behind
# ---------------------------------------------------------------------------
#
# 2026-12-08.  Three of the four ways a plan stops leave a pause
# checkpoint behind: the operator's ``stop``
# (``routes.execution._stop_running_execution``), the server going down
# (``shutdown_checkpoint.write_shutdown_checkpoints``) and a strict
# HITL question running out of time
# (``_write_hitl_pause_checkpoint``).  The fourth way — the
# verification loop ENDING, with the plan routed to ``failed`` — left
# nothing: a plan that stopped that way had a directory that said
# nothing about where it stopped.  No round, no interrupted tasks, no
# unfinished ones.  A plan that walked that path on 2026-12-08 had no
# ``pause_state.json`` at all.
#
# This is that checkpoint.  It is the same document the other three
# write — ``pause_state.write_pause_checkpoint`` owns the shape — and
# it takes its two task lists from the same helper the operator's stop
# uses (``routes.execution._stop_interruption``), so a resume reads the
# same shape whatever stopped the plan.
#
# The reason is a word of its own:
#
# * ``server_shutdown``  — the server took this work away;
# * ``hitl_strict_timeout`` — a human did not answer in time;
# * ``user_requested``  — somebody pressed stop;
# * ``verification_terminal`` — the verification loop ended and the
#   plan's work is not done.
#
# A NEW word, on purpose.  ``shutdown_checkpoint.is_shutdown_interrupted``
# tells "the server went down under this plan" from "the work died"
# BY THE REASON, so a terminal that borrowed the shutdown word would
# make a failed plan look like a crash — and the two want different
# recoveries.  The predicate is one-sided: it says yes only to the
# reason it can prove, and a word it does not know is a plan that
# "died", which is the conservative direction.
#
# WHICH terminals get one is decided by
# :func:`_terminal_needs_pause_checkpoint`: the ones where the plan
# STOPPED with work unfinished.  A plan that PASSED gets none — there
# is nothing left to resume, and a checkpoint there would send the
# next start looking for a round to resume that is already finished.


#: The reason a pause checkpoint carries when the verification loop
#: ended with the plan's work unfinished.
#:
#: Its own word on purpose — see the section comment above.
VERIFICATION_TERMINAL_STOP_REASON = "verification_terminal"

#: The terminal statuses that mean "the plan stopped; the work is not
#: done".  Both spellings of each word are listed, because the
#: orchestrator names its failure ``verification_failed`` and the
#: phase vocabulary names the stopped loop ``verification_loop_stopped``,
#: while the column itself speaks ``failed`` / ``loop_stopped``.
_TERMINAL_FAILURE_STATUSES = frozenset({
    "failed",
    "verification_failed",
    "loop_stopped",
    "verification_loop_stopped",
})

#: The terminal statuses that mean "the plan is done".  A checkpoint
#: here would be a resume point for work nobody owes.
_TERMINAL_SUCCESS_STATUSES = frozenset({
    "passed",
    "verification_passed",
})

#: The plans this process has already written a terminal checkpoint
#: for.
#:
#: Module state on purpose, and the same shape as
#: ``shutdown_checkpoint._WRITTEN_PLAN_IDS``: one plan is stamped once
#: per process, so a second terminal write for the same plan cannot
#: overwrite the first checkpoint's ``paused_at`` with a later one.
_TERMINAL_CHECKPOINT_PLAN_IDS: Set[str] = set()


def reset_terminal_checkpoint_state() -> None:
    """Forget which plans this process has already stamped.

    The seam that lets a test — or a process that genuinely wants to
    stamp again — start from scratch.  The twin of
    ``shutdown_checkpoint.reset_shutdown_checkpoint_state``.
    """
    _TERMINAL_CHECKPOINT_PLAN_IDS.clear()


def _terminal_needs_pause_checkpoint(status: str, sqlite_status: str) -> bool:
    """Does this terminal write leave a plan that still owes work?

    The rule, stated once so the writer and the tests that pin it
    cannot drift apart:

    * a PASS (``passed`` / ``verification_passed``) owes nothing.  The
      plan is done; a checkpoint there would send the next start
      looking for a round to resume that is already finished.
    * a FAILURE (``failed`` / ``verification_failed`` / ``loop_stopped``
      / ``verification_loop_stopped``) owes work: the plan stopped
      with the job half done, and that is exactly what the checkpoint
      is for.
    * a spelling nobody knows falls back to the column's own word
      (``sqlite_status``) — the verdict the plan is actually routed
      to.

    The CHAIN is a separate question and is not asked here: a mid-loop
    terminal (``chain_ending=False``) leaves the plan running, so the
    caller must not even call this.
    """
    raw = (status or "").strip().lower()
    if raw in _TERMINAL_SUCCESS_STATUSES:
        return False
    if raw in _TERMINAL_FAILURE_STATUSES:
        return True
    return (sqlite_status or "").strip().lower() in {"failed", "loop_stopped"}


def _terminal_checkpoint_round(plan_id: str) -> Optional[int]:
    """The round this terminal write belongs to, or ``None``.

    Two sources, in this order:

    * the durable row (``plan_verification.round``) — the authority the
      resume path itself uses when it decides which round to pick up;
    * the in-process round record — the legacy ladder's own number.

    ``None`` when neither knows: an unknown round is written as
    ``null``, never guessed.
    """
    try:
        from state_machine.db.connection import open as open_db
        from state_machine.db.schema import migrate
        from state_machine.repositories.verification_repository import (
            VerificationRepository,
        )

        conn = open_db(_server._state_db_path())
        try:
            migrate(conn)
            record = VerificationRepository(conn).current(plan_id) or {}
        finally:
            conn.close()
        value = record.get("round")
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    except Exception:  # noqa: BLE001 — an unknown round is not a missing checkpoint
        _server.logger.exception(
            "[verification_terminal] the round of plan %s could not be read "
            "from the state store", plan_id,
        )
    try:
        record = _server._legacy_round_record(plan_id) or {}
        value = record.get("verification_round")
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    except Exception:  # noqa: BLE001 — same
        _server.logger.exception(
            "[verification_terminal] the round of plan %s could not be read "
            "from the in-process record", plan_id,
        )
    return None


def _write_terminal_pause_checkpoint(
    plan_id: str, *, status: str, sqlite_status: str,
) -> None:
    """Leave the plan a record of where the verification loop stopped.

    The document is the one ``pause_state.write_pause_checkpoint``
    owns; this decides what goes into it:

    * the kind (``verification`` — the half that ended is the
      verification half);
    * the reason (:data:`VERIFICATION_TERMINAL_STOP_REASON`);
    * the round the terminal belongs to;
    * the interrupted / unfinished tasks, from the same
      ``routes.execution._stop_interruption`` the operator's stop uses,
      so the two paths describe an interruption the same way.

    The project directory is the one the plan really has:
    ``_server._get_project_dir`` answers it, and a plan that has none
    records ``null`` rather than an invented path.

    **Never raises.**  This runs on the terminal path, where an
    exception would cost the plan its verdict — the same rule
    ``shutdown_checkpoint`` keeps for the same reason.  A failure here
    is logged and the terminal write carries on.

    **Once per plan per process.**  A second terminal write for the
    same plan does not stamp a second checkpoint, so the first
    checkpoint's ``paused_at`` cannot be overwritten by a later one.
    """
    if not _terminal_needs_pause_checkpoint(status, sqlite_status):
        return
    if plan_id in _TERMINAL_CHECKPOINT_PLAN_IDS:
        return

    try:
        from pause_state import write_pause_checkpoint
        # Imported lazily and on purpose, the same way
        # ``shutdown_checkpoint`` imports it: ``routes.execution`` imports
        # ``server``, and ``server`` is what imports THIS module — a
        # module-level import would close the cycle and make the import
        # order decide whether the backend starts at all.
        from routes.execution import _stop_interruption

        plan_dir = _server._plan_dir(plan_id)
        # ``hard_killed=False`` is passed explicitly because the keyword
        # is mandatory: this terminal did not kill a process tree, and
        # the two are different resume strategies.
        interrupted, unfinished = _stop_interruption(
            plan_id, plan_dir, hard_killed=False,
        )

        project_dir: Optional[str] = None
        try:
            resolved = _server._get_project_dir(plan_id)
            project_dir = str(resolved) if resolved else None
        except Exception:  # noqa: BLE001 — a checkpoint without a dir is still one
            _server.logger.exception(
                "[verification_terminal] the project dir of plan %s could not "
                "be resolved; the checkpoint records none", plan_id,
            )

        write_pause_checkpoint(
            plan_dir,
            kind="verification",
            project_dir=project_dir,
            reason=VERIFICATION_TERMINAL_STOP_REASON,
            interrupted_tasks=list(interrupted or []),
            unfinished_tasks=list(unfinished or []),
            verification_round=_terminal_checkpoint_round(plan_id),
        )
    except Exception:  # noqa: BLE001 — the verdict must not die for a file
        _server.logger.exception(
            "[verification_terminal] the pause checkpoint of plan %s could not "
            "be written", plan_id,
        )
        return

    _TERMINAL_CHECKPOINT_PLAN_IDS.add(plan_id)


def _persist_verification_terminal(
    plan_id: str,
    status: str,
    stop_reason: str,
    *,
    chain_ending: Optional[bool] = None,
    round_token: Optional[str] = None,
    epoch: Optional[int] = None,
    phase_target: Optional[str] = None,
    publish_closed: bool = True,
) -> None:
    """Top-level helper: persist a terminal verification outcome
    to both ``plan_verification.verification_status`` (SQLite) AND
    ``plan_routing.current_phase`` so the public /status endpoint stops
    forcing "running" on the API response.

    ``round_token`` names the round this write belongs to (2026-11-01).
    When that round was declared dead — the watchdog wrote it off while
    it was still running — the write is REFUSED: the function returns
    without touching ``plan_verification``, without moving
    ``plan_routing.current_phase`` and without firing
    ``KIND_PLAN_CLOSED``.  A round that was written off must not be able
    to close the plan, move its phase or push a second card for it.

    ``round_token=None`` (the default) means "this write names no
    round": the watchdog's own write, and every caller that predates
    the token, are unaffected.

    ``chain_ending`` overrides the "does this terminal write end the
    chain?" decision. Callers that know *by construction* that the chain
    is over (the watchdog: it only fires once the verification thread is
    dead or has stopped writing progress) pass ``True`` so a future
    addition to the stop-reason vocabulary cannot silently regress into
    a split-brain state. Callers that know the opposite — the executor
    subprocess is still mid-flight — pass ``False``; that explicit flag
    is the mid-loop guard. Leave it ``None`` to keep the default: the
    STATUS decides (see ``_TERMINAL_VERIFICATION_STATUSES``), with the
    stop-reason set kept for compatibility only (see
    ``VERIFICATION_TERMINAL_STOP_REASONS``).

    Status mapping (consistent with the inline
    ``_record_terminal`` closure in
    ``_run_auto_verification_loop``):

    * ``stop_reason`` in ``VERIFICATION_CONVERGENCE_STOP_REASONS`` →
      ``sqlite_status = "loop_stopped"`` (the auto-loop bailed
      because the same VP failed twice — successful termination
      of the auto-loop, not a per-VP failure). The test used to be
      equality against the bare spelling of the reason, so the
      ``_after_max_attempts`` variant fell through to ``"failed"``;
      see the set's definition for the full post-mortem.
    * ``status in {"passed", "failed", "loop_stopped"}`` → pass
      through unchanged.
    * anything else → ``"failed"`` (defensive default).

    Routing phase transitions (CAS ``plan_routing.current_phase`` from
    one of {``verification_running``, ``verification_repairing``}):

    * ``sqlite_status == "passed"`` → ``"completed"``
    * everything else → ``"failed"`` (re-startable from this state;
      ``/start`` accepts ``"failed"`` in its source-phases set per
      ``_EXECUTION_START_SOURCE_PHASES``).

    The function is **best-effort** — every step is wrapped in
    its own try/except so a failure on one path cannot prevent
    the other. Operators can recover manually via /stop and
    /reset_rounds if a step is persistently failing.

    2026-11-01: a round that was declared dead does not get here at
    all — the refusal below returns before the first write.
    """
    # 2026-11-01: the refusal.  A round the watchdog declared dead may
    # still be running: its LLM call returns, its code carries on, and
    # it reaches this function to write the verdict it was going to
    # write anyway.  The plan has already moved past that round, so
    # the write is not the plan's to accept — it would overwrite the
    # plan's real state with a dead round's opinion, move the phase
    # out of the verification family, and push a SECOND "plan closed"
    # card for a plan that was already closed.
    #
    # The check comes FIRST, before the entry log and before any write,
    # so a refused terminal leaves no trace at all: no
    # ``plan_verification`` verdict, no ``plan_routing`` phase change,
    # no ``KIND_PLAN_CLOSED``.
    if _round_is_invalidated(plan_id, round_token):
        _server.logger.warning(
            "[verification_terminal] REFUSED plan=%s status=%s "
            "stop_reason=%s round=%s — the round was declared dead; its "
            "verdict is not the plan's to accept",
            plan_id, status, stop_reason, round_token,
        )
        return

    # 2026-11-13: the DECISIVE guard.  The marker above is a file: it
    # can only see what somebody remembered to write into it, and the
    # round that was overtaken without anybody writing a marker -- the
    # round nobody noticed dying -- is exactly the case it cannot see.
    #
    # The database can.  The row names the generation that is in charge
    # of the plan, and a verdict that arrives after its generation was
    # superseded is not the plan's to accept: the phase it wants
    # belongs to a round that is over.
    #
    # The generation is carried, not looked up: the writer holds the
    # generation it was given, and the row is asked "is that still
    # yours?".  Asking the row "which generation is this?" instead
    # would answer "the current one" every time, which is the question
    # that must not be asked.
    #
    # The check comes before the entry log and before ANY of the four
    # writes below, so a refused verdict leaves no trace at all -- not
    # even the ``plan_verification`` verdict, which is the part of the
    # fact that would survive longest.
    #
    # 2026-11-28: the check above is a QUESTION, asked earlier.  It is
    # not the answer, because the plan can be taken over between the
    # question and the write: the next generation starts, the row moves
    # on, and the writer that was told "yes" is now holding a
    # generation that is over.  A question asked in its own transaction
    # answers about the row as it was when it was asked, and the write
    # that follows lands on a row that has moved on since.
    #
    # So the generation has to travel WITH the write: step 1 hands it
    # to the repository, and the repository compares it with the row
    # inside the transaction that performs the write.  The comparison
    # that decides is the one that happens at the moment of the write;
    # the check above only avoids the work of a write that was already
    # doomed when it was asked.
    _resolved_epoch = _terminal_epoch(plan_id, round_token, epoch)
    if _resolved_epoch is not None:
        import state_authority as _state_authority

        _generation = _state_authority.check_generation(
            plan_id,
            _resolved_epoch,
            role="verification",
            db_path=_server._state_db_path(),
        )
        if not _generation.ok:
            _server.logger.warning(
                "[verification_terminal] REFUSED plan=%s status=%s "
                "stop_reason=%s round=%s -- the round's generation is no "
                "longer the current one (epoch=%s); its verdict is not "
                "the plan's to accept",
                plan_id, status, stop_reason, round_token,
                _resolved_epoch,
            )
            return

    # 2026-11-13 (VP-027): the server went down under this round.  A
    # writer that was racing the shutdown must not stamp a failure
    # over it -- the round was interrupted, it did not fail.  The
    # refusal comes before the first write, so nothing lands: no
    # ``plan_verification`` verdict, no ``plan_routing`` phase change,
    # no ``KIND_PLAN_CLOSED``.  The plan goes back to the queue instead.
    if _refuse_shutdown_interrupted_terminal(plan_id, status):
        return

    # 2026-09-07: Top-level entry log — operators need a single
    # identifiable line in server.log to confirm this function was
    # invoked, with caller context (status / stop_reason) for
    # cross-referencing with watchdog triggers. /force_terminal and
    # _lazy_check_verification both route through here; this log
    # lets you tell which caller fired when post-mortem-ing a
    # SIGKILL'd backend.
    _server.logger.info(
        "[verification_terminal] entry plan=%s status=%s stop_reason=%s",
        plan_id, status, stop_reason,
    )

    # ----- 1) Persist ``plan_verification.verification_status`` -----
    # Default; the branch inside the try narrows it to the caller's
    # verdict.
    sqlite_status = "failed"
    try:
        from state_machine.repositories.verification_repository import (
            VerificationRepository as _VerifRepo,
        )
        from state_machine.db.connection import open as _open_db
        from state_machine.db.schema import migrate as _migrate

        if stop_reason in _server.VERIFICATION_CONVERGENCE_STOP_REASONS:
            sqlite_status = "loop_stopped"
        elif status in {"passed", "failed", "loop_stopped"}:
            sqlite_status = status
        else:
            sqlite_status = "failed"

        _conn = _open_db(_server._state_db_path())
        try:
            _migrate(_conn)
            # The generation travels with the write: the repository
            # compares it with the row inside the transaction that
            # performs the write, and refuses the verdict when the
            # round has been overtaken between the pre-check above and
            # this write.  ``None`` -- a write that names no generation
            # -- stays the unguarded write it always was.
            repo = _VerifRepo(_conn, epoch=_resolved_epoch)

            # 2026-09-09 (unified card phase):
            # pre-write self-heal. If a prior partial write left the
            # row with ``results.recorded_by = "_persist_verification_terminal"``
            # but ``verification_status = "pending"`` (audit 2026-09-09),
            # the upcoming ``complete_round`` would write a fresh
            # ``results`` blob carrying the right verdict while
            # leaving the existing ``verification_status`` drift in
            # place if the underlying drift root-cause ever recurs.
            # Repair first so the row is consistent BEFORE we attempt
            # the write.
            try:
                previous = repo.repair_stale_terminal_state(plan_id)
                if previous is not None:
                    _server.logger.info(
                        "[verification_terminal] step1 pre-write repair plan=%s "
                        "previous_status=%s",
                        plan_id, previous,
                    )
            except Exception as repair_exc:
                _server.logger.warning(
                    "[verification_terminal] step1 pre-write repair failed "
                    "plan=%s: %s",
                    plan_id, repair_exc,
                )

            written = repo.complete_round(
                plan_id,
                {
                    "status": sqlite_status,
                    "stop_reason": stop_reason,
                    "recorded_by": "_persist_verification_terminal",
                },
                status=sqlite_status,
                stop_reason=stop_reason,
                publish_closed=publish_closed,
            )
            if written is False:
                # 2026-11-28: the verdict was refused -- the round's
                # generation is no longer the current one.  The whole
                # fact is discarded: the verdict is not written, the
                # routing phase does not move, the plan's phase does not
                # move and nothing is mirrored.  The refusal is already
                # audited by the authority, with the generation the
                # writer carried and the generation that is current.
                _server.logger.warning(
                    "[verification_terminal] REFUSED plan=%s status=%s "
                    "stop_reason=%s round=%s generation=%s -- the round's "
                    "generation is no longer the current one; the verdict "
                    "was discarded",
                    plan_id, sqlite_status, stop_reason, round_token,
                    _resolved_epoch,
                )
                return
            _server.logger.info(
                "[verification_terminal] step1 OK plan=%s sqlite_status=%s",
                plan_id, sqlite_status,
            )
        finally:
            try:
                _conn.close()
            except Exception:
                pass
    except Exception as e:
        # Persistence failure must not bubble — the in-memory
        # state is already updated and the next /status call
        # will return the right value until restart. Log so an
        # operator can spot it.
        _server.logger.exception(
            "[verification_terminal] step1 failed plan=%s: %s",
            plan_id, e,
        )

    # ----- Decide whether this terminal write ends the chain -----
    #
    # 2026-09-12 (state machine closed-loop fix): only CAS to
    # ``terminal_*`` when the chain is ACTUALLY ending. Mid-loop
    # terminations (e.g. ``_record_terminal("failed", "no_repair_tasks")``
    # called by an interim check while the executor subprocess is still
    # mid-flight) must NOT be CAS'd — otherwise the routing layer thinks
    # the plan is finished and the executor's ``transition_to(
    # "verification")`` raises Illegal transition on the next round.
    #
    # "Actually ending" = one of:
    #   - the STATUS is terminal (``passed`` / ``failed`` /
    #     ``loop_stopped``) — see the 2026-09-20 conclusion below
    #   - the caller passed ``chain_ending=True`` explicitly
    #
    # 2026-09-13: the reason set now unions
    # ``VERIFICATION_WATCHDOG_STOP_REASONS``. Previously the watchdog's
    # three stop reasons were missing, so a watchdog-terminated plan was
    # treated as "mid-loop" and BOTH step 2 (routing ``stage``) and step 3
    # (``current_phase``) were skipped — leaving
    # ``stage='verification_running'`` /
    # ``current_phase='verification_running'`` on disk while
    # ``plan_verification.verification_status='failed'``. That is exactly
    # the "飞书卡片说验证失败，本地状态还在跑" split-brain.
    #
    # 2026-10-23 (accident B — the repair path's ghost state): the
    # 2026-09-20 post-mortem reached the conclusion for the convergence
    # reasons — the verdict that ends the chain is the STATUS; the stop
    # reason only DESCRIBES it.  It had not been applied here, so the
    # repair path's ``repair_non_zero_exit`` and the segmented
    # ``repair_batch_not_drained:<reason>:<n>_pending`` (a reason string
    # no fixed set can ever enumerate) left the plan parked at
    # ``current_phase='executing'`` forever: the repair round was over
    # while the plan still looked like it was running.
    #
    # A reason whitelist is a losing game — every new stop reason has to
    # be added to it, and the one that gets forgotten strands the plan.
    # ``VERIFICATION_TERMINAL_STOP_REASONS`` therefore survives for
    # COMPATIBILITY only: it still ends the chain for a caller that
    # reports a non-terminal status carrying a terminal reason.  It is
    # no longer the classifier.
    #
    # The mid-loop guard is now the EXPLICIT ``chain_ending=False``
    # flag: a caller that knows the executor subprocess is still
    # in-flight says so, instead of relying on the absence of a reason
    # from a set that cannot enumerate segmented reasons.
    #
    # Hoisted above step 2 (it used to be computed inside step 2's ``try``,
    # so an import failure there left it unbound for step 3).
    #
    # 2026-11-13: the rule itself lives in
    # :func:`_terminal_write_ends_the_chain`, so the recorder and the
    # tests that pin it cannot drift apart.
    _chain_ending = _terminal_write_ends_the_chain(
        status, stop_reason, chain_ending,
    )

    # The phase this terminal write moves the plan to.  It is
    # derived from the verdict by default (``passed`` →
    # ``completed``, anything else → ``failed``) and can be named
    # explicitly by a caller that owns a different exit — the
    # finishing stage, whose failed branch parks the plan at
    # ``postprocess_failed`` instead of closing it.
    _routing_target = phase_target or (
        "completed" if status == "passed" else "failed"
    )

    # ----- The terminal checkpoint -----
    #
    # 2026-12-08: the plan stopped with work unfinished — leave it a
    # record of where it stopped (the round, the tasks that were in
    # flight, the tasks that never ran).  Before this, a plan that
    # ended here had a directory that said nothing about it.
    #
    # WHERE this sits matters, and it is not a detail:
    #
    # * every refusal path returns BEFORE this point — a round the
    #   watchdog declared dead, a round whose generation was
    #   superseded, and the server-shutdown interruption.  So a
    #   checkpoint is only ever written for a terminal the plan
    #   actually accepted.  In particular the shutdown case never
    #   reaches here: the server's own sweep already wrote that
    #   checkpoint, and a terminal that overwrote it with a different
    #   reason would make the plan look like it had failed rather than
    #   been interrupted.
    # * the chain-ending decision has been made by now, so a MID-LOOP
    #   terminal (the executor subprocess is still in flight — the
    #   plan has NOT stopped) writes nothing.
    # * the write is best-effort: it cannot break the routing CAS
    #   below, so a failed checkpoint costs a record and nothing else.
    if _chain_ending:
        _write_terminal_pause_checkpoint(
            plan_id, status=status, sqlite_status=sqlite_status,
        )

    # ----- 2) Transition ``plan_routing.stage`` out of "verification_*" -----
    try:
        from state_machine.db.connection import open as _open_db2
        from state_machine.db.schema import migrate as _migrate2

        _rconn = _open_db2(_server._state_db_path())
        try:
            _migrate2(_rconn)
            if _chain_ending:
                # 2026-09-17 (schema v5): the ``stage`` / ``current_phase``
                # split used to mean this CAS wrote ``terminal_done`` /
                # ``terminal_failed`` while step 3 below wrote
                # ``completed`` / ``failed`` to the *other* column — two
                # spellings of one decision, in one function, ~50 lines
                # apart. There is one column now, so both steps name the
                # same phase.
                # 2026-11-13: the CAS carries the round's GENERATION,
                # not only the phase predicate.  The predicate says
                # "the plan is where the caller expects it"; the
                # generation says "the caller is still the one allowed
                # to move it".  A round that was overtaken leaves the
                # plan in the verification family, so the predicate
                # alone would let a late verdict through.
                #
                # The target is the one computed above: a caller that owns
                # a different exit (``phase_target``) names it there.
                _moved = _cas_verification_phase(
                    plan_id,
                    (
                        "verification_running",
                        "verification_repairing",
                        # ``executing`` is included so a watchdog that
                        # fires before the auto-verification loop won
                        # its own ``executing → verification`` CAS can
                        # still roll the plan out of the chain. Without
                        # it, ``stage='executing'`` + a terminal
                        # ``verification_status`` is another
                        # split-brain the dashboard cannot resolve.
                        "executing",
                    ),
                    _routing_target,
                    epoch=_resolved_epoch,
                )
                if _moved:
                    _server.logger.info(
                        "[verification_terminal] step2 OK plan=%s "
                        "routing_target=%s",
                        plan_id, _routing_target,
                    )
                else:
                    # The routing row is not in a verification stage
                    # (another writer already advanced it), or this
                    # round's generation is no longer the current one.
                    # Either way the CAS does not land — and the
                    # caller's transition_to is the authoritative path.
                    _server.logger.warning(
                        "[verification_terminal] step2 skipped "
                        "(already advanced, or the generation is no "
                        "longer current) plan=%s target=%s",
                        plan_id, _routing_target,
                    )
            else:
                # Mid-loop terminal call. Skip step 2 so the
                # executor subprocess can still complete the
                # chain. The in-memory + plan_verification write
                # (step 1) is enough for the dashboard.
                _server.logger.info(
                    "[verification_terminal] step2 SKIPPED (mid-loop) "
                    "plan=%s status=%s stop_reason=%s",
                    plan_id, status, stop_reason,
                )
        finally:
            try:
                _rconn.close()
            except Exception:
                pass
    except Exception as e:
        # Routing transition is best-effort. The next /status
        # caller will still see the in-memory + SQLite status
        # even if routing stays at "verification_running";
        # operators can also retry via /stop.
        _server.logger.exception(
            "[verification_terminal] step2 failed plan=%s: %s",
            plan_id, e,
        )

    # ----- Failure review: announce the terminal failure -----
    #
    # 2026-11-19: a plan that really ended in failure has to be
    # announced to a human.  The question "what went wrong, and what
    # should happen next?" becomes a decision on the panel, and the
    # sidecar ``failure_review.json`` is what the read-only consumers
    # read.
    #
    # 2026-11-20: the announcement runs **after** the routing CAS
    # (step 2), not before it.  The shared rule that decides whether
    # this is a terminal failure worth announcing
    # (``failure_review.is_terminal_failure``) reads the plan's phase
    # out of ``plan_routing.current_phase`` — the very row step 2
    # writes.  An announcement that ran before the CAS read
    # ``verification_running`` (or ``verification_repairing``, or
    # ``executing``) and was therefore vetoed every time: the real
    # verification chain produced no sidecar and asked no human
    # anything.  Terminal write first, announcement second.
    #
    # A step 2 that failed outright leaves the phase where it was, so
    # the rule vetoes the announcement there too — and that is the
    # right answer: a terminal that never reached the database is not
    # a terminal the panel can act on.
    #
    # Two conditions, and BOTH are needed:
    #
    #   * ``_chain_ending`` — this write really ended the chain.  A
    #     mid-loop failure (the executor subprocess is still in flight)
    #     is not a terminal outcome: the plan is about to try again,
    #     and asking a human to review a failure the plan may recover
    #     from is noise.
    #   * the STATUS is a failure — ``passed`` has nothing to review.
    #
    # The import is inside the function on purpose.  It keeps
    # ``failure_review`` out of this module's import graph (the frozen
    # surface holds the import graph still too), and it lets a test
    # intercept the call by patching the module attribute.
    # ``announce_failure`` never raises — it is a side path, and a
    # failure to report a failure must not become a second failure —
    # so there is nothing to guard here.
    if _chain_ending and status in {"failed", "loop_stopped"}:
        from failure_review import announce_failure

        announce_failure(plan_id, stop_reason=stop_reason)

    # ----- 3) Confirm the phase + record the terminal in PlanState -----
    #
    # 2026-09-07 fix, revised by the 2026-09-17 schema-v5 collapse.
    # Before v5 this step existed to mirror step 2: step 2 CAS'd the
    # *routing* column (``terminal_failed`` / ``terminal_done``) and
    # ``current_phase`` stayed at whatever the last
    # ``PlanState._save_state_to_sqlite`` wrote (usually
    # ``verification_running``), so ``/api/plan/{id}/summary`` kept
    # reporting a running verification after the watchdog had already
    # terminated it — the "飞书卡片说验证失败，本地状态还在跑"
    # split-brain. The two columns are one column now, so step 2's CAS
    # IS the phase write and this step no longer mirrors anything.
    #
    # What is left here is PlanState bookkeeping the CAS cannot do:
    # appending to ``completed_phases`` and flipping
    # ``verification.status``. It runs ``transition_to`` (which
    # enforces legality) with ``force_set_phase`` as the
    # terminal-re-entry fall-through.
    #
    # It deliberately does NOT re-derive the target from ``status``
    # alone: ``_routing_target`` (computed above, under the same
    # ``_chain_ending`` guard) is the same phase step 2 CAS'd, so the
    # two cannot disagree. Historically this line spelled the phase
    # independently — exactly the redundancy that let them drift.
    #
    # 2026-09-12 (state machine closed-loop fix): mirror
    # step 2's ``_chain_ending`` guard. Mid-loop ``_record_terminal``
    # calls must NOT touch the phase either, because the executor
    # subprocess owns it once it transitions to ``executing`` —
    # overwriting it back to ``completed`` or ``failed`` would race
    # the executor's own writes.
    try:
        from state_machine.repositories.routing_repository import (
            ConflictError as _RoutingConflict,
        )

        if not _chain_ending:
            _server.logger.info(
                "[verification_terminal] step3 SKIPPED (mid-loop) "
                "plan=%s status=%s stop_reason=%s",
                plan_id, status, stop_reason,
            )
        else:
            plan_dir = _server._plan_dir(plan_id)
            if plan_dir.exists():
                ps = _server.PlanState(plan_dir)
                ps.reload()
                # 2026-11-13: the write carries the round's generation,
                # so it is refused when the round is no longer the one in
                # charge.  The phase neither advances nor retreats, and
                # the attempt is audited with both generations.
                ps.executor_epoch = _resolved_epoch
                target = _routing_target
                _phase_written = False
                try:
                    ps.transition_to(target)
                    _phase_written = True
                    _server.logger.info(
                        "[verification_terminal] step3 OK plan=%s "
                        "target=%s (via transition_to)",
                        plan_id, target,
                    )
                except ValueError:
                    # Plan is already in a terminal state — the previous
                    # SQL UPDATE would silently overwrite current_phase
                    # here. force_set_phase makes the intent explicit.
                    ps.force_set_phase(target)
                    _phase_written = True
                except _RoutingConflict as exc:
                    _server.logger.warning(
                        "[verification_terminal] step3 REFUSED plan=%s "
                        "target=%s — the round's generation is no longer "
                        "the current one (%s)",
                        plan_id, target, exc,
                    )
                if _phase_written and target == "completed":
                    # 2026-12-24: step 1 (the row) and step 3 (the
                    # phase) are two writes, and step 1 is
                    # best-effort: a row write that failed left the
                    # row saying ``running`` while this step moved
                    # the plan to ``completed``.  The settle closes
                    # that gap -- and it is a no-op whenever step 1
                    # did land the verdict.  It runs for the forced
                    # write too: both leave the phase at ``completed``.
                    _settle_verification_row_for_completed_phase(
                        plan_id, source="_persist_verification_terminal",
                    )
    except Exception as e:
        _server.logger.exception(
            "[verification_terminal] step3 failed plan=%s: %s",
            plan_id, e,
        )

    # Usage accounting: a verification round just ended, so the plan's
    # session set is final for this round — re-aggregate against CC
    # Switch's ledger. Backgrounded + best-effort (see
    # ``_refresh_usage_report``); a failure here must never change the
    # verification verdict.
    _server._refresh_usage_report(plan_id)


def _count_unfinished_execution_tasks(plan_id: str) -> int:
    """Count ``plan_tasks`` rows the executor would still run
    (``status`` pending / in_progress).

    2026-09-14: used by the auto-verification dead-end disambiguation
    (``no_repair_tasks``) to decide between "roll back to execution"
    and "chain-ending terminal".  Read-only; any error is logged and
    reported as 0 so the caller falls back to the conservative
    chain-ending terminal instead of stranding the plan.
    """
    try:
        from state_machine.db.connection import open as _open_db

        conn = _open_db(_server._state_db_path())
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM plan_tasks "
                "WHERE plan_id = ? AND status IN ('pending', 'in_progress')",
                (plan_id,),
            ).fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — conservative default, see docstring
        _server.logger.exception(
            "[dead_end] unfinished-task count failed plan=%s "
            "(treating as 0)", plan_id,
        )
        return 0


def _rollback_dead_end_to_queued(
    plan_id: str,
    unfinished_count: int,
    stop_reason: str,
    log_tag: str = "dead_end",
) -> bool:
    """Roll a dead-ended verification plan back to ``queued``.

    2026-09-14 when verification terminates with
    ``no_repair_tasks`` the plan must NOT strand on the user-gated
    ``verification_repairing`` phase — that gate only makes sense when
    there are repair tasks to confirm.  If execution work remains
    (``unfinished_count > 0``) the routing phase is CAS'd back to
    ``queued`` (the resumable-execution state ``/start`` accepts,
    server.py start_execution contract), so the operator can resume
    execution with an explicit ``POST /api/execution/{plan_id}/start``.
    We deliberately do NOT auto-start the executor — Ready != Start.

    2026-10-25 (R10): the target used to be spelled ``ready``.  The
    waiting phase is ``queued`` now and ``ready`` is only an INPUT
    alias of it (``backend/phase_vocabulary.py``) — the write path
    must not produce the retired word, so the function is renamed to
    match what it actually writes.

    Returns True when the rollback CAS was applied; False when the row
    was already advanced by another writer (conflict) or any error
    occurred — in both cases the caller must leave the phase alone.
    """
    try:
        from state_machine.db.connection import open as _open_db
        from state_machine.db.schema import migrate as _migrate
        from state_machine.repositories.routing_repository import (
            ConflictError as _RoutingConflict,
            PlanNotFoundError as _RoutingNotFound,
            RoutingRepository as _RoutingRepo,
        )

        conn = _open_db(_server._state_db_path())
        try:
            _migrate(conn)
            _RoutingRepo(conn).try_mark_phase(
                plan_id,
                (
                    "verification_running",
                    "verification_repairing",
                ),
                "queued",
            )
        finally:
            conn.close()
    except (_RoutingConflict, _RoutingNotFound):
        _server.logger.warning(
            f"[{log_tag}] rollback skipped (stage already advanced) "
            "plan=%s", plan_id,
        )
        return False
    except Exception:  # noqa: BLE001
        _server.logger.exception(
            f"[{log_tag}] rollback CAS failed plan=%s", plan_id,
        )
        return False

    # 2026-10-16 (schema v6): the ``update_phase(plan_id, "ready")``
    # mirror that used to live here is GONE, and that is the point of
    # this change.  The routing CAS above already moved the one phase
    # column to ``ready``; the mirror existed only to keep a second
    # copy of that same value in step, and a best-effort copy that is
    # allowed to fail silently cannot be a copy worth keeping.  With
    # ``GET /api/plans`` reading the routing column there is nothing
    # left for it to reconcile.
    #
    # 2026-10-25 (R10): the phase the CAS above writes is spelled
    # ``queued`` now (it was ``ready`` when the 2026-10-16 note was
    # written) — the waiting phase was renamed and ``ready`` is now
    # only an input alias.  The mirror is still gone, and for exactly
    # the same reason.

    _server.logger.warning(
        f"[{log_tag}] plan=%s verification stopped (%s) with %d "
        "unfinished task(s) — rolled back to queued; resume "
        "with POST /api/execution/{plan_id}/start",
        plan_id, stop_reason, unfinished_count,
    )
    return True


def _round_is_pure_split(result: Dict[str, Any]) -> bool:
    """True when a round's only forward work is a set of VP splits.

    2026-09-14 : "如果他没有拆出新的修复任务，那执行状态就
    没有东西可以执行，他就直接跳过，他就会重新进入到验证状态。"

    A round that judged every failed VP "too big, split it" produces
    ``vp_splits`` and no repair tasks. Spawning the executor for that
    would run a subprocess with an empty queue — the split children are
    verified, not implemented — so the chain skips execution entirely
    and re-enters verification. A MIXED round (splits + repair tasks)
    is NOT pure: the executor has real work and runs normally, and the
    children join the next round's verification anyway.
    """
    splits = result.get("vp_splits") or []
    if not isinstance(splits, list) or not splits:
        return False
    repair = result.get("repair_tasks") or []
    return not (isinstance(repair, list) and repair)


def _dead_end_terminal(
    plan_id: str,
    reason: str,
    *,
    chain_ending: bool = True,
    rollback_to_ready: bool = True,
    round_token: Optional[str] = None,
) -> None:
    """Terminate a verification dead-end: roll back to execution when
    work remains, otherwise close the chain.

    2026-09-14 (split-brain follow-up): a
    ``no_repair_tasks`` stop at the auto-loop's final exit is a TRUE
    terminal, not the interim mid-flight event the
    ``VERIFICATION_TERMINAL_STOP_REASONS`` design accounts for.  Two
    legitimate exits:

      * unfinished execution tasks remain  -> keep the failed
        ``plan_verification`` record, roll routing back to ``ready``
        (operator resumes execution explicitly).
      * nothing left to run               -> chain-ending terminal
        (``failed``) so the plan never strands on the user-gated
        ``verification_repairing`` phase with an empty repair list.

    ``chain_ending=False`` (2026-09-17) records the failed/dead-end
    verdict on ``plan_verification`` but does NOT close the chain. The
    auto-loop uses it on the branch that re-enters verification: writing
    a chain-ending terminal and then immediately continuing would stamp
    a terminal the plan is still working, and every later phase
    transition would be re-entering it through the ``force_set_phase``
    fallback.

    2026-11-01: ``round_token`` names the round this verdict belongs
    to.  A round that was declared dead must not record a dead end:
    the plan has already moved past that round, and the verdict would
    overwrite the state of whatever round is running now.

    ``rollback_to_ready=False`` (2026-09-17) suppresses the
    waiting-phase (``queued``) rollback on that same branch. The
    rollback exists so an OPERATOR can resume a parked plan via ``POST
    /api/execution/{plan_id}/start``; but that endpoint's CAS accepts
    ``queued`` and has **no verification-liveness guard**, so
    leaving the row there while the auto-loop runs another verification
    round opens a window where an operator restart spawns an executor
    into a mid-flight verification. A plan that is still being worked on
    must keep its routing row inside the verification family.
    """
    # 2026-11-22: ``failures_without_repair_tasks`` 走的是 "loop_stopped" ——
    # 停下来的原因写在 stop_reason 里（"有失败项，却一条修复任务都没有"），
    # 而这个 reason 只有在「没人把失败变成任务」时才会被写下来。这一行的
    # 状态跟这一族里其它终态一样：不留 "running"，把判决说清楚。
    final_status = "failed" if reason == "no_repair_tasks" else "loop_stopped"
    # 2026-11-01: the refusal comes FIRST, before the verdict and before
    # the rollback below.  Both of those are the plan's business, and the
    # rollback in particular MOVES the routing phase back to ``queued`` —
    # a dead round must not move the plan's phase either, and the two
    # writes further down are guarded separately, so the guard here is
    # what keeps the rollback from happening.
    if _round_is_invalidated(plan_id, round_token):
        _server.logger.warning(
            "[verification_terminal] REFUSED plan=%s reason=%s round=%s — "
            "the round was declared dead; it must not record a dead end "
            "nor roll the plan's phase back",
            plan_id, reason, round_token,
        )
        return
    # 2026-10-23 (accident B): this call RECORDS the verdict; whether it
    # also ENDS the chain is decided further down (the rollback branch
    # below, or the explicit ``chain_ending=True`` write at the end).
    # The status-based rule would end the chain right here, so the
    # mid-loop guard has to be said out loud.
    #
    # 2026-11-01: both writes below carry the round's token, so a round
    # that was declared dead records nothing — neither the interim
    # verdict nor the chain-ending one.
    _server._record_verification_terminal(
        plan_id, final_status, reason, chain_ending=False,
        round_token=round_token,
    )
    unfinished = _count_unfinished_execution_tasks(plan_id)
    if unfinished > 0:
        if rollback_to_ready:
            _rollback_dead_end_to_queued(plan_id, unfinished, reason)
        else:
            _server.logger.warning(
                "[dead_end] plan=%s has %d unfinished execution task(s); "
                "NOT rolling routing back to queued — the auto-loop "
                "re-enters verification, and queued is a phase "
                "/execution/start would CAS away underneath it",
                plan_id, unfinished,
            )
        return
    if not chain_ending:
        return
    _server._persist_verification_terminal(
        plan_id, final_status, reason, chain_ending=True,
        round_token=round_token,
    )


# ---------------------------------------------------------------------------
# 2026-12-05 — the two dead ends that used to ask nobody
# ---------------------------------------------------------------------------
#
# Both branches below end a round with real failures and no repair work, and
# both used to write a verdict and stop there: the operator was told the
# plan stopped, but was never asked anything. The 4-VP incident ran the
# whole way through — repair generation failed, the loop retried, the
# subprocess died, the plan failed — without a single decision reaching
# anybody.
#
# Both go through the orchestrator's ``_ask_a_human_about``, which is the
# only writer of ``plan_decisions`` and the only path that pushes a
# question out; no notification code is added here.


def _ask_human_about_unusable_repair(
    orch: Any, plan_dir: Path, round_num: int, result: Dict[str, Any],
    report: Any = None,
) -> str:
    """Ask a human about a repair generation that ANSWERED with nothing usable.

    2026-12-05. ``repair_generation_error_kind == "empty_parse"`` means the
    model replied and the reply held no task the assembler could use — as
    opposed to ``call_failed``, where the call itself broke and another
    round may well succeed. Only the former asks: a retry re-asks the same
    question and gets the same answer, so without a human the round budget
    is spent on a loop that cannot converge.

    Fail-open, like every other question in this module: a decision that
    cannot be created is logged and the loop carries on with the behaviour
    it had (retry the round). It is never silent, and it never takes the
    round down.

    Returns:
        The decision id, or ``""`` when no question was asked.
    """
    from verification.orchestrator import (
        REPAIR_UNUSABLE_DEFAULT_OPTION,
        REPAIR_UNUSABLE_OPTIONS,
        REPAIR_UNUSABLE_QUESTION_FAMILY,
    )

    asker = getattr(orch, "_ask_a_human_about", None)
    if not callable(asker):
        _server.logger.warning(
            "[repair-hitl] round %s: no _ask_a_human_about on the "
            "orchestrator — the unusable-repair question was NOT asked",
            round_num,
        )
        return ""

    failed_ids = sorted(_round_failed_vp_ids(orch, report) or ())
    detail = (
        f"the failed verification points are {', '.join(failed_ids)}"
        if failed_ids
        else "the list of failed verification points could not be read"
    )
    # No raw-reply path is named: ``generate_repair_contents`` does not
    # persist the model's reply anywhere, so there is no file to point the
    # operator at. Naming one that does not exist would send them looking
    # for evidence that was never written.
    question = (
        f"round {round_num}: repair-task generation returned a reply that "
        f"could not be turned into any repair task, while failures were "
        f"pending — {detail}. The model answered, so retrying asks it the "
        f"same question and is unlikely to change the outcome. What should "
        f"happen to this round?"
    )
    try:
        return str(asker(
            None,
            None,
            round_num,
            question=question,
            options=list(REPAIR_UNUSABLE_OPTIONS),
            default_option=REPAIR_UNUSABLE_DEFAULT_OPTION,
            vp_id=None,
            check_open_question=False,
            # 2026-12-22 — this question and the orchestrator's content
            # question and the dead-end question are four views of ONE
            # repair-generation event.  The family guard keeps the event
            # to one question: while that question is open, this one is
            # not asked again.
            question_family=REPAIR_UNUSABLE_QUESTION_FAMILY,
            audit_event="verification_repair_unusable_decision_failed",
        ) or "")
    except Exception:  # noqa: BLE001 — a question is not a verdict
        _server.logger.exception(
            "[repair-hitl] round %s: could not ask about the unusable "
            "repair generation — the round continues as before",
            round_num,
        )
        return ""


def _ask_human_about_dead_end_without_repair(
    orch: Any, plan_dir: Path, round_num: int, failure_text: str,
) -> str:
    """Ask a human about a round that failed and produced no repair task.

    2026-12-05. :data:`FAILURES_WITHOUT_REPAIR_TASKS_STOP_REASON` has
    always documented this verdict as "handed to a human", but the branch
    only wrote ``loop_stopped`` — the human was named in a docstring and
    never asked. This asks.

    Fail-open in the same way as
    :func:`_ask_human_about_unusable_repair`: the terminal write that
    follows is not disturbed by a question that could not be created.

    Returns:
        The decision id, or ``""`` when no question was asked.
    """
    from verification.orchestrator import (
        REPAIR_UNUSABLE_DEFAULT_OPTION,
        REPAIR_UNUSABLE_OPTIONS,
        REPAIR_UNUSABLE_QUESTION_FAMILY,
    )

    asker = getattr(orch, "_ask_a_human_about", None)
    if not callable(asker):
        _server.logger.warning(
            "[repair-hitl] round %s: no _ask_a_human_about on the "
            "orchestrator — the dead-end question was NOT asked",
            round_num,
        )
        return ""

    question = (
        f"round {round_num}: this round has failed verification points but "
        f"no repair task was produced for any of them ({failure_text}). "
        f"Nothing will be repaired unless someone says what should happen. "
        f"What should happen to this round?"
    )
    try:
        return str(asker(
            None,
            None,
            round_num,
            question=question,
            options=list(REPAIR_UNUSABLE_OPTIONS),
            # The chain ends on this branch, so the default names the
            # outcome the code actually produces when nobody replies:
            # the plan stops and waits for an operator.
            default_option="terminate_plan",
            vp_id=None,
            check_open_question=False,
            # 2026-12-22 — one event, one question.  This branch, the
            # orchestrator's content question and the loop's
            # unusable-repair question are three views of the same
            # repair-generation event, so the event reaches a human once.
            # The event still reaches a human: this question is asked
            # whenever no question of the family is open yet.
            question_family=REPAIR_UNUSABLE_QUESTION_FAMILY,
            audit_event="verification_dead_end_decision_failed",
        ) or "")
    except Exception:  # noqa: BLE001 — a question is not a verdict
        _server.logger.exception(
            "[repair-hitl] round %s: could not ask about the dead end — "
            "the terminal write proceeds as before",
            round_num,
        )
        return ""


def _ask_human_about_repair_budget_exhausted(
    plan_dir: Path, max_rounds: int, error: str, kind: Optional[str] = None,
    round_number: Optional[int] = None,
) -> str:
    """Ask a human when the round budget ran out on a failing generator.

    2026-12-05. The loop's tail is reached with no orchestrator in hand —
    it belongs to a round that is over — so this calls
    :func:`hitl.service.create_decision` directly. That is the same
    function the orchestrator's ``_ask_a_human_about`` calls and the only
    writer of ``plan_decisions``, so the question lands in the same table
    and reaches the operator through the same outlet. No notification code
    is added here.

    2026-12-22 — **one event, one question.**  This tail is the fourth
    view of the same repair-generation event the other three ask points
    are views of, and it is the one that fires **after** them: by the
    time the budget is spent, the round has already asked. So this
    question is asked only when the family has no open question yet.

    The question also carries the **round** the failed generation
    belonged to (``round_number``).  The tail runs after the loop is over
    and does not know a round of its own, so the round is the one the
    failing generation happened in — that is what makes "the same round"
    a fact rather than a guess, and it is what lets the family's guard
    recognise the earlier question as the same event.

    Fail-open: a decision that cannot be created is logged and the
    terminal write proceeds. It is never swallowed silently.

    Returns:
        The decision id, or ``""`` when no question was asked.
    """
    from hitl.models import DecisionRequest
    from hitl.service import create_decision
    from verification.orchestrator import (
        REPAIR_UNUSABLE_DEFAULT_OPTION,
        REPAIR_UNUSABLE_OPTIONS,
        VERIFICATION_DECISION_SOURCE,
        has_open_repair_generation_question,
    )

    plan_id = Path(plan_dir).name
    if has_open_repair_generation_question(plan_id, round_number):
        _server.logger.info(
            "[repair-hitl] plan=%s: the repair-generation question for "
            "round %s is still open — the budget tail does not ask again",
            plan_id, round_number,
        )
        return ""

    shape = (
        "the model answered with a reply that could not be turned into a "
        "repair task"
        if kind == "empty_parse"
        else "the repair-generation call itself failed"
    )
    question = (
        f"the verification loop spent its whole round budget ({max_rounds} "
        f"round(s)) retrying repair generation, and stopped without ever "
        f"producing a repair task: {shape}. Last error: {error}. What "
        f"should happen to this plan?"
    )
    request = DecisionRequest(
        plan_id=plan_id,
        source=VERIFICATION_DECISION_SOURCE,
        round=round_number,
        question=question,
        options=list(REPAIR_UNUSABLE_OPTIONS),
        default_option=REPAIR_UNUSABLE_DEFAULT_OPTION,
    )
    try:
        decision = create_decision(request, plan_dir)
    except Exception:  # noqa: BLE001 — a question is not a verdict
        _server.logger.exception(
            "[repair-hitl] could not ask about the exhausted repair "
            "budget for plan=%s — the terminal write proceeds as before",
            plan_id,
        )
        return ""
    return str(getattr(decision, "decision_id", "") or "")


#: 轮次事件日志里「这一批修复与失败点毫无交集」的事件名。
EVENT_REPAIR_MISSES_FAILED_VPS = "repair_misses_failed_vps"


#: 2026-12-31 —— 连续「这一批修复与失败的验证点**毫无交集**」的计数器。
#:
#: 它住在 ``executor_state`` 里 —— 那个 blob 跨轮次边界活着，所以计数在下一
#: 轮还在（:func:`_base_drift_empty_repair_count` 是同一份做法）。
REPAIR_NO_INTERSECTION_KEY = "repair_no_intersection_streak"

#: 连续第几次「毫无交集」就要停下来问人。
#:
#: 一次可以是手滑（改错了地方）；两次是**打偏**：自动修复连着两批都改不到
#: 失败点负责的那一片，再自动试第三次只是烧钱 —— 那时要一个人说「接下来
#: 怎么办」。
REPAIR_NO_INTERSECTION_HITL_THRESHOLD = 2

#: 停链时用的 stop reason —— 「修复整批与失败点毫无交集，停下来问人」。
REPAIR_MISSES_FAILED_VPS_STOP_REASON = "repair_misses_failed_vps"

#: 这个问题给操作员的三个出路。
#:
#: ``retry_repair``（再来一次修复）是默认：多半是修复模型挑错了文件。
REPAIR_MISSES_FAILED_VPS_OPTIONS = (
    "retry_repair",
    "accept_failure",
    "defer",
)

#: 默认出路。
REPAIR_MISSES_FAILED_VPS_DEFAULT_OPTION = "retry_repair"


def _repair_no_intersection_count(plan_id: str) -> int:
    """连续「这一批修复与失败的验证点毫无交集」的次数。

    读不出来就是 ``0``：那个方向是安全的 —— 读不出来的计数必须**不**被读成
    「已经放弃过」，于是这一轮照常问一次，而不是直接跳过问人。
    """
    try:
        conn, _routing, verif = _server._open_verification_state()
        try:
            row = verif.current(plan_id) or {}
        finally:
            if conn is not None:
                conn.close()
    except Exception:  # noqa: BLE001 — a lost counter is not a block
        return 0
    state = row.get("executor_state")
    if not isinstance(state, Mapping):
        return 0
    try:
        return max(0, int(state.get(REPAIR_NO_INTERSECTION_KEY) or 0))
    except (TypeError, ValueError):
        return 0


def _record_repair_no_intersection(plan_id: str, count: int) -> None:
    """写回那个计数器（best-effort —— 写不进去不是一轮的失败）。

    与 :func:`_record_base_drift_empty_repair` 同一份做法：只碰 ``executor_state``
    里的**一个**键，不改轮次状态、不改停止理由、不改信封。
    """
    try:
        conn, _routing, verif = _server._open_verification_state()
        try:
            verif.merge_executor_state(
                plan_id, REPAIR_NO_INTERSECTION_KEY, int(count),
            )
        finally:
            if conn is not None:
                conn.close()
    except Exception:  # noqa: BLE001 — a lost counter never blocks
        _server.logger.exception(
            "[repair-scope] the no-intersection counter could not be written "
            "plan=%s", plan_id,
        )


def _read_plan_report(plan_dir: Path) -> Optional[Dict[str, Any]]:
    """盘上的 ``verification_report.json`` —— **上一份报告**。

    盘上那份是**源**（见 :func:`verification_loop._read_plan_report` 的调用方
    注释）：父侧写的报告就落在这里，修复生成读它，判定也读它。

    读不出来（没有 / 坏了）→ ``None``：答不出「上一轮失败了哪些点」，
    那就不做这个检查（安全的一侧是照常走验证轮）。
    """
    path = Path(plan_dir) / "verification_report.json"
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    try:
        report = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return report if isinstance(report, dict) else None


def _plan_covers_by_vp(plan_dir: Path) -> Dict[str, List[str]]:
    """计划**声明**的范围 —— ``{vp_id: 路径}``。

    盘上的机器计划有两种形状：``verification_points``（LLM 生成的那一份）
    与 ``vps``（执行器 schema）。两种都读。

    读不出来就是读不到：没有计划文件 → 没有声明的范围。
    """
    covers_by_vp: Dict[str, List[str]] = {}
    plan_path = Path(plan_dir) / "verification_plan.json"
    try:
        plan_data = json.loads(plan_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, TypeError):
        plan_data = {}
    points: List[Any] = []
    if isinstance(plan_data, dict):
        raw_points = plan_data.get("verification_points")
        if isinstance(raw_points, list):
            points = raw_points
        elif isinstance(plan_data.get("vps"), list):
            points = plan_data.get("vps") or []
    for vp in points:
        if not isinstance(vp, dict):
            continue
        vp_id = str(vp.get("id") or "").strip()
        raw_covers = vp.get("covers_paths")
        if not vp_id or not isinstance(raw_covers, (list, tuple)):
            continue
        paths = [
            str(item).strip() for item in raw_covers
            if isinstance(item, str) and item.strip()
        ]
        if paths:
            covers_by_vp.setdefault(vp_id, []).extend(paths)
    return covers_by_vp


def _failed_vp_coverage(
    plan_dir: Path,
    project_dir: Optional[Path] = None,
) -> Tuple[Dict[str, Tuple[str, ...]], Set[str]]:
    """每个失败验证点负责的那一片 —— ``(范围, 范围不可知的失败点)``。

    返回**两样东西**，因为「这条失败点负责哪一片」有两种答法：

    * **范围** —— ``{vp_id: 路径}``：声明的 ``covers_paths`` ∪ 报告里
      引用到的路径（按树里的真实存在性裁决）；
    * **范围不可知的失败点** —— ``{vp_id}``：既没有声明的范围，又从
      证据里提不出任何仓库文件。

    两个来源，取**并集**（与执行器那一份同一口径，见
    :meth:`verification_executor.VerificationExecutor._verdict_scope_paths`）：

    * **计划声明的** ``covers_paths``；
    * **报告里那条失败引用到的** 路径（``actual_result`` / ``evidence`` 里的
      仓库相对路径，按树里的真实存在性裁决）。

    **「哪些点失败了」走既有那一份读法**：
    :func:`verification.verification_report_reader.extract_failed_vps_from_report`。
    不自己读 ``verification_results``：那一轮开工时
    ``snapshot_round_results`` + ``clear_round_results`` 会把顶层的
    ``verification_results`` **搬进** ``rounds[N-1].results`` 并清空顶层 ——
    只读顶层的那一份读法，恰好在「上一轮有失败、这一轮还没写回顶层」这个
    窗口里读到**零个失败点**，于是这个检查永远答「没有失败点 → 没有打偏」
    （2026-09-12 同一个坑在这个代码库里已经踩过一次：读者与编排器对同一份
    报告给出两个答案，修复路径跟着那个「什么都没看见」的走）。既有那一份读
    法把顶层与 ``rounds[-1].results`` **并起来**读，还把「需求偏离」算成
    失败 —— 与修复路径看到的失败集合是同一个集合。

    **范围不可知的那条不许被静默丢掉**（2026-12-31 review 打回）：丢掉它，
    「与**所有**失败点都无交集」就变成了「与**知道范围的那几条**无交集」——
    报告里有一条「范围不可知」+ 一条「有范围且与改动无交集」时，那条不可知
    的失败点整个消失，判据答「打偏了」，于是验证轮被跳过、链可能被送去问人。
    可它**根本不可知**：答不出「改到的这条路径是不是它负责的」，就不该说
    「它没被改到」。所以它单独被记下来，由调用方按「答不出来 → 照常验证」
    处理。
    """
    from verification.verification_report_reader import (
        extract_failed_vps_from_report,
    )
    from verification_round_scope import evidence_paths

    covers_by_vp = _plan_covers_by_vp(plan_dir)
    report_path = Path(plan_dir) / "verification_report.json"
    plan_path = Path(plan_dir) / "verification_plan.json"
    try:
        failed_entries = extract_failed_vps_from_report(
            report_path, plan_path,
        )
    except Exception:  # noqa: BLE001 — 读不出来 = 没有可知的失败点
        return {}, set()

    coverage: Dict[str, Tuple[str, ...]] = {}
    scope_unknown: Set[str] = set()
    for entry in failed_entries:
        if not isinstance(entry, dict):
            continue
        vp_id = str(entry.get("id") or "").strip()
        if not vp_id:
            continue
        paths = list(covers_by_vp.get(vp_id, []))
        paths.extend(evidence_paths(
            entry.get("actual_result"),
            entry.get("evidence"),
            project_root=project_dir,
        ))
        merged = list(dict.fromkeys(paths))
        if merged:
            coverage[vp_id] = tuple(merged)
        else:
            # 这条失败点**没有可知的范围** —— 记下来，不许悄悄丢掉。
            scope_unknown.add(vp_id)
    return coverage, scope_unknown


def _repair_batch_misses_failed_vps(
    plan_dir: Path,
    project_dir: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """这一批修复改的东西，与失败的验证点**毫无交集**吗？

    返回 ``None`` = 有交集（或**答不出来**）→ 正常走验证轮；
    返回一份 dict = 毫无交集 → 这一轮验证**跑了也是白跑**（那些失败点一个
    都没被碰过，再跑一遍只会得到同样的失败）。

    判据（两份事实，缺一不可）：

    * **改动集** = 上一次验证的 HEAD → 现在的 HEAD（``git diff --name-only``
      ∪ 工作区的脏文件）。上一次验证的 HEAD 来自轮次作用域记录（那一轮
      实例记着的 commit）—— 那是那一轮**真的站到过**的树。
    * **失败点负责的那一片** = 上一份报告里 ``status == FAILED`` 的那些
      验证点，各自的范围（声明的 ∪ 报告里引用到的）。

    交集为空 → 毫无交集。

    **答不出来的一律当作有交集**（正常走验证轮）：读不到上一轮的 HEAD、读
    不到现在的 HEAD、读不到变更集、上一份报告读不出来 —— 都不是"没改到"，
    是"不知道改了什么"。安全的一侧是照常验证。

    **还有一种"答不出来"：某个失败点的范围不可知**（既没声明范围，又从
    证据里提不出任何仓库文件）。那种点**不能被算成"没被改到"** —— 问不出
    「改到的这条路径是不是它负责的」，就不该说「它没被改到」。所以只要
    **有任意一条**失败点的范围不可知，这里就返回 ``None``（照常验证），
    而不是拿「知道范围的那几条」去比 —— 那会把「不可知」悄悄变成
    「没被碰过」，于是验证轮被跳过、链被送去问人，而依据是一个没人能验的
    前提（2026-12-31 review 打回）。
    """
    if project_dir is None:
        return None
    report = _read_plan_report(plan_dir)
    if not report:
        return None
    coverage, scope_unknown = _failed_vp_coverage(
        plan_dir, project_dir=project_dir,
    )
    if scope_unknown:
        # 有失败点的范围**不可知** → 答不出"打偏了没有" → 照常验证。
        _server.logger.info(
            "[repair-scope] the scope of the failing point(s) %s is not "
            "knowable — the repair batch is not judged as having missed "
            "them; the verification round runs as usual",
            ", ".join(sorted(scope_unknown)),
        )
        return None
    if not coverage:
        # 没有失败点 → 没有"打偏"可言。
        return None

    from verification_round_scope import (
        current_head_sha,
        load_round_instances,
        scope_change_set,
        scope_intersects_changes,
    )

    instances = load_round_instances(plan_dir)
    baseline = ""
    for instance in sorted(instances):
        record = instances.get(instance)
        if not isinstance(record, Mapping):
            continue
        head = str(record.get("head_sha") or "").strip()
        if head:
            baseline = head
    if not baseline:
        return None
    current_head = current_head_sha(project_dir)
    if not current_head:
        return None
    try:
        changed = scope_change_set(project_dir, baseline, current_head)
    except Exception:  # noqa: BLE001 — 读不出来 = 不知道改了什么
        return None
    if changed is None:
        return None
    scope: List[str] = []
    for paths in coverage.values():
        scope.extend(paths)
    scope = list(dict.fromkeys(scope))
    if not scope:
        return None
    if scope_intersects_changes(scope, changed):
        return None
    return {
        "changed": list(changed),
        "failed_vp_ids": sorted(coverage),
        "scope": scope,
        "baseline_head_sha": baseline,
        "current_head_sha": current_head,
    }


def _last_verification_round_number(plan_id: str) -> int:
    """上一次验证的轮次号（读不出来就是 0）。"""
    try:
        conn, _routing, verif = _server._open_verification_state()
        try:
            row = verif.current(plan_id) or {}
        finally:
            if conn is not None:
                conn.close()
    except Exception:  # noqa: BLE001 — a lost round number is not a block
        return 0
    try:
        return max(0, int(row.get("round") or 0))
    except (TypeError, ValueError):
        return 0


def _regenerate_and_dispatch_repair(
    plan_id: str,
    plan_dir: Path,
    project_dir: Path,
    tool: Optional[str] = None,
    on_complete: Optional[Callable[[int], None]] = None,
) -> bool:
    """回到「生成修复任务」的流程 —— 用**现有的**入口，不自己重造。

    入口是 :meth:`VerificationOrchestrator.check_cycle_conditions`：这个仓库
    里唯一一处「读报告 → 生成修复任务 → 落库」的地方。给它**上一份报告**
    （盘上的 ``verification_report.json`` 是源），它就会为同一批失败的验证点
    **重新**生成修复任务 —— 生成器这一次看得见上一批修复的结果
    （``load_repair_outcomes``），于是它知道上一批为什么没打中。

    **「同一个失败重复了几轮」的计数不许动。** 那个计数回答的是「这个失败
    **连续几轮**出现过」，而这里没有新的一轮 —— 同一份报告被**再判一次**，
    那一轮仍然只发生过一次。

    **按住的方式是「不让它动」，不是「动完再改回去」。**
    ``check_cycle_conditions`` 在**自己内部**先把计数推一格，紧接着就问
    「有没有哪个失败点到顶了」（``_stuck_failure_keys``，阈值 3）—— 到顶就
    跑一次分诊、写终止判词、返回空的 ``repair_tasks``。所以「调用返回之后
    再把计数改回去」**来不及**：到顶的那一刻已经过去了，链在**第一次**这种
    重判上就被分诊/停链/HITL 掉了，而用户要的是「第一次回修复生成，连续
    第二次才问人」。

    于是这里把 ``advance_failure_counters=False`` 递给那个入口：计数与它
    读的那道门闸**一起**不动（门闸读的就是这份计数，计数不动，门闸自然也
    不响）。其余的（每个 VP 的失败反馈历史、指纹对）**照旧更新** ——
    生成器要看得见上一批修复做了什么，那正是它要的。

    返回 True = 新的修复任务已经生成并交给执行器；False = 没有任务可生成
    （调用方据此收链并问人）。
    """
    report = _read_plan_report(plan_dir)
    if not report:
        return False
    try:
        coding_tool = _server.create_coding_tool(
            tool, cwd=str(project_dir), scene="verification",
            logger=_verification_event_logger(plan_dir),
        )
        orch = _server.VerificationOrchestrator(
            plan_dir, project_dir, coding_tool=coding_tool,
        )
        result = orch.check_cycle_conditions(
            report,
            round_number=_last_verification_round_number(plan_id),
            # 同轮重判 —— 计数与那道门闸都不许动（理由见上面）。
            advance_failure_counters=False,
        )
    except Exception:  # noqa: BLE001 — 生成不出来不是一轮的失败
        _server.logger.exception(
            "[repair-scope] the repair tasks could not be regenerated "
            "plan=%s", plan_id,
        )
        return False
    tasks = result.get("repair_tasks") or []
    if not tasks:
        _server.logger.warning(
            "[repair-scope] the repair generation produced no task for the "
            "failing point(s) plan=%s — the chain stops and asks",
            plan_id,
        )
        return False
    _server.logger.info(
        "[Auto-Verification] going back to repair generation plan=%s — "
        "%d new repair task(s) for the point(s) the last batch missed",
        plan_id, len(tasks),
    )
    _server._run_repair_execution_async(
        plan_id, project_dir, tool=tool, on_complete=on_complete,
    )
    return True


def _ask_human_about_repair_misses_failed_vps(
    plan_id: str,
    plan_dir: Path,
    miss: Mapping[str, Any],
    streak: int,
) -> str:
    """连续两批修复都打偏了 —— 问人。

    与 :func:`_ask_human_about_repair_budget_exhausted` **同一份做法**：直接
    调 :func:`hitl.service.create_decision`（``plan_decisions`` 的唯一写入口，
    编排器的 ``_ask_a_human_about`` 调的就是它），所以问题落在同一张表里、
    走同一个出口。不新造通知通道。

    Fail-open：问不出来就记日志，终局照写 —— 问题本身不是裁决。

    返回决策 id；没问出来时是 ``""``。
    """
    from hitl.models import DecisionRequest
    from hitl.service import create_decision
    from verification.orchestrator import VERIFICATION_DECISION_SOURCE

    failed = ", ".join(str(vp) for vp in miss.get("failed_vp_ids") or [])
    changed = ", ".join(str(p) for p in (miss.get("changed") or [])[:10])
    question = (
        f"the repair batch changed nothing that the failing verification "
        f"point(s) are responsible for — {streak} batch(es) in a row missed "
        f"them entirely. Failing point(s): {failed or '(unknown)'}. The "
        f"batch changed: {changed or '(nothing)'}. The automatic repair is "
        f"not landing on the right code. What should happen to this plan?"
    )
    request = DecisionRequest(
        plan_id=plan_id,
        source=VERIFICATION_DECISION_SOURCE,
        question=question,
        options=list(REPAIR_MISSES_FAILED_VPS_OPTIONS),
        default_option=REPAIR_MISSES_FAILED_VPS_DEFAULT_OPTION,
    )
    try:
        decision = create_decision(request, plan_dir)
    except Exception:  # noqa: BLE001 — a question is not a verdict
        _server.logger.exception(
            "[repair-scope] could not ask about the repair that missed the "
            "failing points for plan=%s — the terminal write proceeds",
            plan_id,
        )
        return ""
    return str(getattr(decision, "decision_id", "") or "")


def _alert_repair_misses_failed_vps(
    plan_id: str,
    plan_dir: Path,
    miss: Mapping[str, Any],
    streak: int,
) -> None:
    """记一条**明确的**告警：这一批修复与失败点毫无交集。

    两处出口，都是现成的：

    * ``logger.error`` —— 读日志的人第一眼看见的就是它；
    * 计划自己的执行日志（``_verification_event_logger``）—— 与
      binary-freshness 同一套出口，事件名
      :data:`EVENT_REPAIR_MISSES_FAILED_VPS`。

    **出口的形状**是 :class:`execution_logger.ExecutionLogger` 的形状 ——
    ``error(event, message, data=...)``。它**不是**一个可调用对象：拿它当
    函数调（``logger(a, b, c)``）会抛 ``TypeError``，而 ``callable()`` 对它
    答 ``False`` —— 一次「先问它能不能调，不能调就算了」的守卫会把这条告警
    **静悄悄地丢掉**：线上没有这条事件，只有 ``logger.error`` 那一行。
    （这正是本文件里第一版的写法：单测的替身是个普通函数，替身能调，线上
    的不能调 —— 测试绿着，告警没落盘。）所以这里走它**自己的**方法。
    """
    failed = ", ".join(str(vp) for vp in miss.get("failed_vp_ids") or [])
    changed = ", ".join(str(p) for p in (miss.get("changed") or [])[:20])
    _server.logger.error(
        "[Auto-Verification] the repair batch changed nothing the failing "
        "verification point(s) are responsible for (streak=%d) plan=%s: "
        "failing=%s changed=%s — not starting a verification round; going "
        "back to repair generation",
        streak, plan_id, failed or "(unknown)", changed or "(nothing)",
    )
    plan_logger = _verification_event_logger(plan_dir)
    if plan_logger is None:
        return
    try:
        plan_logger.error(
            EVENT_REPAIR_MISSES_FAILED_VPS,
            "the repair batch changed nothing the failing verification "
            "point(s) are responsible for — the verification round was not "
            "started and the loop went back to repair generation",
            data={
                "plan_id": plan_id,
                "streak": streak,
                "failed_vp_ids": list(miss.get("failed_vp_ids") or []),
                "changed": list(miss.get("changed") or []),
                "baseline_head_sha": miss.get("baseline_head_sha", ""),
                "current_head_sha": miss.get("current_head_sha", ""),
            },
        )
    except Exception:  # noqa: BLE001 — the log never blocks a round
        _server.logger.warning(
            "[repair-scope] the alert event could not be written plan=%s",
            plan_id, exc_info=True,
        )


#: 2026-10-11 — independent protection counter for the undrained-repair
#: stop. Deliberately separate from ``DEFAULT_MAX_VERIFICATION_ROUNDS``
#: (which bounds verification rounds) and from
#: ``_MAX_CONSECUTIVE_SAME_FAILURE_ROUNDS`` (which bounds repeats of the
#: same VP failure). This one bounds "the post-repair callback kept
#: refusing to re-verify" — the degenerate shape where repair never
#: converges and the chain would otherwise be re-dispatched forever.
_MAX_REPAIR_NOT_DRAINED_GUARDS = 3

#: 2026-11-01 — the prefix of the stop reason that means "the repair
#: batch did not drain": work was LEFT behind.
#:
#: 2026-11-01 (task 8): this used to be indistinguishable from a
#: verdict.  The post-repair callback saw any stop reason plus a
#: non-empty queue and wrote ``loop_stopped`` — so ONE pending task
#: killed the whole verification round.  But "there is still work" is
#: not a verdict: it is the reason to run the NEXT round.  The repair
#: path now classifies its own ending (see
#: :func:`verification.repair_outcome.classify_repair_outcome`), and the
#: only reason that speaks about draining is this one.  Everything else
#: (``repair_gate_red`` / ``repair_task_failed``) talks about the CODE,
#: not about the queue.
#:
#: The terminal literal of this family is ``repair_never_drained`` —
#: written only when the bounded redispatch below gives up.
_REPAIR_NOT_DRAINED_REASON_PREFIX = "repair_batch_not_drained:"

#: 2026-11-01 — the terminal stop reason of the undrained family: the
#: batch never drained, not even after the bounded redispatch gave it
#: every chance.  Written ONCE, when the guard trips.
_REPAIR_NEVER_DRAINED_REASON_PREFIX = "repair_never_drained:"


def _is_repair_not_drained_reason(stop_reason: Optional[str]) -> bool:
    """True when the stop reason says the repair batch did not drain.

    "Did not drain" means work was LEFT behind — the batch has to be
    run again.  It is not a verdict about the code, so it is never
    written as a terminal verdict: the post-repair callback re-dispatches
    the executor instead (see :func:`_make_repair_on_complete`).

    The check is on the PREFIX, not on equality: the reason carries
    the pending count (``repair_batch_not_drained:1_pending``) and the
    undrained family is segmented, so it can never be enumerated in a
    fixed set.
    """
    return isinstance(stop_reason, str) and stop_reason.startswith(
        _REPAIR_NOT_DRAINED_REASON_PREFIX,
    )


#: 2026-10-13 — how many times a ``failed`` repair task may be revived
#: before it is abandoned for good.
#:
#: Before this, ``_get_pending_repair_tasks`` accepted ``status ==
#: 'pending'`` only, so a repair task that had failed once was dead
#: forever: nothing re-queued it, nothing counted it, nothing said so.
#: A ``repair-*`` row can reach ``failed`` without ever having run — a
#: provider chain pointed at a model that does not exist kills the first
#: attempt inside the provider, before a single tool call — and the work
#: is then buried with no counter and no log line anywhere.
#:
#: The cap is a per-row ``attempt`` budget, deliberately NOT the round
#: budget: ``_MAX_CONSECUTIVE_SAME_FAILURE_ROUNDS`` bounds repeats of a
#: failure *set* and is reset when the set changes, so a single VP that
#: never converges while others flip in and out is not bounded by it.
#: Three revivals is enough for a real defect to see a second and third
#: try; past that the failure is structural, not transient.
_MAX_REPAIR_REVIVAL_ATTEMPTS = 3

#: ``{plan_id: consecutive_undrained_repair_stops}``. Module-level rather
#: than per-closure so a re-dispatched loop that rebuilds its own
#: callback still shares the count.
_repair_not_drained_guard: Dict[str, int] = {}


def _repair_path_stop_reason(plan_id: str) -> Optional[str]:
    """The stop reason the repair execution path recorded, or ``None``.

    Returns a non-``None`` value only when the in-memory execution
    record says the *repair* subprocess ran and the ``returncode == 0``
    branch decided it had unfinished tasks. A main execution run, or a
    record with no verdict yet, yields ``None`` so the caller falls
    through to its normal behaviour.
    """
    try:
        with _server._execution_state_lock:
            state = _server._execution_state.get(plan_id) or {}
            if state.get("_source") != "repair_execution":
                return None
            reason = state.get("stop_reason")
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(reason, str):
        return None
    return reason or None


def _park_repair_for_quota(plan_id: str) -> bool:
    """Park a quota-starved repair round under ``waiting_for_quota``.

    The repair executor parks the plan when every provider ran out of
    capacity: it writes ``stop_reason="waiting_for_quota"`` into the top
    level of ``tasks.json`` and exits 0.  The marker is the same one the
    main execution path parks under, so this reuses the main path's
    disposition verbatim (``routes.execution._enter_quota_wait``) rather
    than growing a second, repair-only spelling of "parked".

    Returns ``True`` when the plan carries the park, and the caller MUST
    return immediately — a parked round is not a failed round, so nothing
    terminal may be written for it.  ``False`` means "no park" (no
    marker, or the park itself failed) and the caller keeps its normal
    disposition.

    Idempotent: the plan is already parked when the PHASE ON DISK
    already says ``waiting_for_quota``, so the park is not written a
    second time.  The phase is written exactly once per park, and
    whoever owns that write must be the only one to do it.

    The idempotence check reads DISK, not the in-memory execution
    state, and that distinction is the whole point: the runner writes
    ``state["status"] = QUOTA_WAIT_PHASE`` into
    ``_execution_state[plan_id]`` BEFORE it calls this function (see
    the repair-async exit path).  Trusting that field would make this
    guard return ``True`` on the very FIRST park — the "already
    parked" evidence would be the caller's own in-memory decision,
    made moments earlier and never persisted.  The park would then live
    only in memory: the phase on disk would stay ``executing``,
    ``stop_reason`` would stay NULL, no
    ``execution_waiting_for_quota`` event would be written, and the
    plan could never be started again (``executing`` is not outside
    the 409 whitelist).  Disk is the only witness that a park actually
    happened.

    Why the park can fail: the marker lives in ``tasks.json``, and the
    plan directory is not guaranteed to still be there (the plan was
    deleted, the tree moved) or to still carry the marker (something
    rewrote the file).  A park that could not happen must not look like
    a park that did — hence ``False`` rather than an exception.
    """
    try:
        plan_dir = _server._plan_dir(plan_id)
        tasks_file = plan_dir / "tasks.json"
        # The idempotence check must read what was PERSISTED, not the
        # caller's in-memory decision: the runner writes
        # ``state["status"] = QUOTA_WAIT_PHASE`` *before* it calls here,
        # so trusting that field makes this guard return True on the
        # very first park and the phase is never persisted at all.
        # Disk is the only witness that the park actually happened.
        try:
            persisted_phase = _server.PlanState(plan_dir).get_current_phase()
        except Exception:  # noqa: BLE001 — unreadable means "not parked yet"
            persisted_phase = None
        if persisted_phase == QUOTA_WAIT_PHASE:
            # Already parked — the phase is written once.
            return True
        with _server._execution_state_lock:
            state = _server._execution_state.setdefault(plan_id, {})
        # Imported lazily, not at module level: ``server`` imports this
        # module, so a module-level import of ``routes.execution`` (which
        # ``server`` imports too) would add a second edge to a cycle that
        # already exists.  The lazy import resolves the name at call
        # time, when both modules are loaded.
        from routes.execution import _enter_quota_wait
        return bool(_enter_quota_wait(plan_id, plan_dir, state, tasks_file))
    except Exception:  # noqa: BLE001 — a park that cannot happen is not a park
        return False


def _repair_parked_for_quota(tasks_file: Path) -> bool:
    """Has this repair run parked itself for quota?

    When every provider runs out of capacity the executor parks the plan
    instead of failing it: it writes ``stop_reason="waiting_for_quota"``
    into the top level of ``tasks.json`` and exits with rc=0.  The main
    execution path reads that marker through
    ``routes.execution._quota_wait_detail``; the repair path had no
    reader at all, so a repair round that was parked for quota looked
    exactly like a repair round that really had nothing left to do.

    This is the repair path's only marker reader.  It answers "is this
    parked?", never "why" — the detail is the server side's business
    (see ``routes.execution._quota_wait_detail``).

    ``False`` is the answer for everything that is not a marker: no file,
    an unreadable file, broken JSON, no ``stop_reason``, or a different
    ``stop_reason``.  A marker whose ``reason_detail`` is missing or not
    JSON still counts — the detail is normalised to an empty dict, but
    the marker itself stands.
    """
    try:
        # Imported lazily, not at module level: ``server`` imports this
        # module, so a module-level import of ``routes.execution`` (which
        # ``server`` imports too) would add a second edge to a cycle that
        # already exists. The lazy import resolves the name at call time,
        # when both modules are loaded.
        from routes.execution import _quota_wait_detail
        return _quota_wait_detail(tasks_file) is not None
    except Exception:  # noqa: BLE001 — an unreadable plan is not a marker
        return False


def _move_plan_to_quota_wait(plan_id: str) -> bool:
    """Move the plan's routing phase to ``waiting_for_quota``.

    2026-12-12 (review round 2, finding 1 — BLOCKING).  The park's third
    fact: the plan's OWN phase row.  Without it the parked round is a
    round nobody can resume — the whole argument is at the call site
    (:func:`_park_verification_round_for_quota`).

    The move is the state machine's, not this module's:

    * ``PlanState.transition_to`` walks a declared edge.  The executor's
      own park sits on ``executing``, which HAS an edge into
      ``waiting_for_quota``, so it needs nothing else;
    * the verification half has no such edge out of
      ``verification_running`` / ``verification`` /
      ``verification_repairing``, so the walk raises and the phase is
      FORCED — the same fallback the executor's own park uses when the
      edge is missing (``routes/execution._enter_quota_wait``), and the
      same one :meth:`plan_state.PlanState.force_set_phase` exists for.

    Best-effort: a phase that cannot be written is logged and stepped
    over.  The park's other two facts (the row and the snapshot) still
    land, and the row is what the sweep reads.

    Returns:
        Whether the phase now says ``waiting_for_quota``.
    """
    try:
        plan_dir = _server._plan_dir(plan_id)
    except Exception:  # noqa: BLE001 — a plan without a directory has no row
        return False
    if plan_dir is None or not plan_dir.exists():
        return False
    try:
        _server.PlanState(plan_dir).transition_to(QUOTA_WAIT_PHASE)
        return True
    except ValueError:
        # No declared edge into the wait phase from where this plan is.
        # The force is what makes the road exist — and it is said out
        # loud, because it bypasses the transition table.
        try:
            _server.PlanState(plan_dir).force_set_phase(QUOTA_WAIT_PHASE)
        except Exception:  # noqa: BLE001 — the status row is the truth
            _server.logger.exception(
                "[verification_park] the routing phase could not be moved "
                "into %s plan=%s", QUOTA_WAIT_PHASE, plan_id,
            )
            return False
        _server.logger.warning(
            "[verification_park] the plan had no legal edge into %s — the "
            "routing phase was forced plan=%s", QUOTA_WAIT_PHASE, plan_id,
        )
        return True
    except Exception:  # noqa: BLE001 — the status row is the truth
        _server.logger.exception(
            "[verification_park] the routing phase could not be moved into "
            "%s plan=%s", QUOTA_WAIT_PHASE, plan_id,
        )
        return False


def _quota_wait_seconds(value: Any) -> float:
    """A quota wait, as a number of seconds that can be trusted.

    The mirror of the executor's own normalisation
    (``agent._quota_wait_seconds``): a wait nobody can read is no wait
    at all, and a negative wait is a mistake, not "a very long time".

    The number still has to be WRITTEN.  A marker that raises is a
    round that crashes instead of parking, and the crash happens on the
    one path whose whole job is to stop the round gently — so a
    malformed number becomes a plain ``0.0`` and the park goes on.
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


def _quota_wait_is_measured(value: Any) -> bool:
    """Was the wait actually measured?

    The park writes zero for the wait in two different situations: the
    provider really said "no wait", and nobody managed to read a wait
    at all.  The park records which of the two it was, because they are
    not the same fact.  A measured zero is a window that has already
    run out; a wait nobody read is a wait of *unknown* length, and an
    unknown length is not a length of zero — the reader keeps such a
    plan parked until the window is measured again.

    The mirror of the reader's own judgement
    (``quota_resume._wait_is_readable``): a word where a number
    belonged, a negative number, a NaN and a missing value are all
    waits nobody measured.
    """
    if value is None or isinstance(value, bool):
        return False
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return False
    if seconds != seconds:  # NaN is the only number unequal to itself
        return False
    return seconds >= 0.0


def _quota_reading_unreadable(reading: Any) -> bool:
    """Could this provider's meter not be read?

    The same two signals the sweep reads
    (``quota_resume._entry_unreadable``): the ``unreadable`` flag and
    the ``unreadable`` shape.  A reading that carries one of them says
    nothing at all about the budget behind it.
    """
    if not isinstance(reading, dict):
        return bool(getattr(reading, "unreadable", False))
    if reading.get("unreadable"):
        return True
    shape = reading.get("shape")
    return isinstance(shape, str) and shape.strip().lower() == "unreadable"


def _quota_signal_unreadable(exc: BaseException) -> bool:
    """Could not the meter be read AT ALL?

    Two sources say the same thing, and each of them says it on its
    own: the signal's own ``unreadable`` flag, and the reading rows.  A
    row whose meter could not be read says nothing about the budget
    behind it, so a park whose EVERY reading says that is a park
    waiting for a MEASUREMENT, not for a window.

    An empty answer is not "unreadable": a signal that carries no
    readings at all says nothing about the meter, and a verdict
    invented out of a silence is the mistake this rule exists to
    prevent.
    """
    if bool(getattr(exc, "unreadable", False)):
        return True
    readings = [
        row for row in (getattr(exc, "readings", None) or [])
        if isinstance(row, dict)
    ]
    if not readings:
        return False
    return all(_quota_reading_unreadable(row) for row in readings)


def _quota_park_detail(exc: BaseException) -> Dict[str, Any]:
    """The park's metadata, read off the exhaustion signal.

    Four facts, and the evidence each of them rests on:

      * ``wait_sec`` — how long the wait is.  It is the floor under the
        earliest recovery time: the round may not be woken before the
        window runs out.
      * ``wait_known`` — whether that wait was measured at all.  The
        number cannot say: zero is both "the provider asked for no
        wait" and "nobody managed to read a wait", and only the first
        of the two may revive a round.
      * ``at`` — when the round parked.  The wait counts from here.
      * ``quota_unreadable`` — whether the meter could be read at all.
        An unreadable meter says nothing about when it will come back,
        so the wait it causes has NO upper bound.

    The rest is what each provider's meter said, kept so that an
    operator reading the park hours later can see WHO ran dry.  Only
    the rows that are plain mappings are kept: the metadata is
    persisted as JSON, and a value JSON cannot hold is a value the park
    cannot write down.
    """
    readings = [
        row for row in (getattr(exc, "readings", None) or [])
        if isinstance(row, dict)
    ]
    kind = getattr(exc, "kind", None)
    raw_wait = getattr(exc, "wait_sec", None)
    return {
        "wait_sec": _quota_wait_seconds(raw_wait),
        # Whether the wait was measured at all.  The number alone
        # cannot say: zero is both "the provider asked for no wait" and
        # "nobody managed to read a wait", and only the first of the
        # two may revive a round.
        "wait_known": _quota_wait_is_measured(raw_wait),
        "at": datetime.now().isoformat(),
        "quota_unreadable": _quota_signal_unreadable(exc),
        "kind": str(kind) if kind else None,
        "waited_sec": _quota_wait_seconds(getattr(exc, "waited_sec", 0.0)),
        "providers": list(getattr(exc, "providers", None) or []),
        "readings": readings,
    }


def _quota_park_reason(detail: Dict[str, Any]) -> str:
    """The reason the parked round carries.

    A park whose meter could not be read says so, in words a reader can
    act on: the wait it causes has no upper bound, because an
    unreadable meter says nothing about when it will come back.  The
    reason is the only place the row says this in plain text — the
    metadata says it as a flag, and a flag is not something an operator
    reads.

    The word ``waiting_for_quota`` stays in front, because the readers
    that ask "is this a park?" look for it: a park that answered a
    different question would read as a failure to them.
    """
    if detail.get("quota_unreadable"):
        return f"{QUOTA_WAIT_PHASE}:{quota_resume.UNREADABLE_REASON}"
    return QUOTA_WAIT_PHASE


def _park_verification_round_for_quota(
    plan_id: str,
    round_n: int,
    detail: Optional[Dict[str, Any]] = None,
    reason: str = QUOTA_WAIT_PHASE,
) -> None:
    """Park the verification round that ran out of provider quota.

    2026-11-15 (arch decision R1 — 停放态原样保留): the repair path
    parks the EXECUTION side of a quota-starved round — the repair
    async exit writes ``state["status"] = QUOTA_WAIT_PHASE`` and the
    plan's phase moves to ``waiting_for_quota``.  The VERIFICATION side
    was left saying nothing: the ``plan_verification`` row kept
    ``running`` and the side-channel snapshot was never written, so two
    things were unknowable — *which* round the plan stopped at, and
    *that* it had stopped at all.  The resume had no round to pick up
    and the operator had no status to read.

    This writes that side:

      * ``plan_verification.verification_status`` becomes
        ``waiting_for_quota`` and ``verification_stop_reason`` records
        why the round parked (via the repository's non-terminal
        ``mark_parked`` — parking is not a verdict, so no ``plan_closed``
        is published);
      * the round number is left AS IT IS — the round resumes in place
        under the same number, and its verdicts and results are not
        touched;
      * the side-channel snapshot ``plans/{id}/.verification_runtime.json``
        carries the same status, in the SAME file and under the SAME
        field names the death mark already writes (:func:
        `_mark_verification_failed_dead`) — the park does not invent a
        second format;
      * the in-memory round's facts are parked too, so ``/status`` stops
        reporting a live round that is not running.  Those facts live in
        the FACT container (``server._verification_legacy_state``) — the
        handle table (``server._verification_state``) holds handle
        records and nothing else;
      * the plan's OWN routing phase moves to ``waiting_for_quota``
        (2026-12-12, review round 2 finding 1).  This is what makes the
        round resumable: ``routes/verification.start_verification`` admits
        a plan whose routing phase is ``waiting_for_quota`` and refuses
        everything else, so a row that says "parked" while the phase still
        says ``verification_running`` is a round every resume answers 409
        ``STATE_NOT_ALLOWED`` to — before the window is even consulted,
        and a restart does not help, because the phase is on disk.

    2026-12-13 (review round 3, finding 4).  **The phase move is
    conditional on the park having HAPPENED.**  The row is written first
    and then READ BACK, because ``mark_parked`` refuses silently — a row
    that already reached a terminal status keeps it (the operator's own
    ``loop_stopped``), and a missing row raises.  When the row is not
    parked, the routing phase stays where it is.

    2026-12-13 (review round 4 — CI 红修复).  **A park that was
    REFUSED and a park that could not be RECORDED are two different
    things, and only the first one writes nothing.**

    * REFUSED — the row was read and it kept a terminal status (the
      operator's own ``loop_stopped``).  The operator stopped the round;
      the round is not waiting for quota, and every trace of it has to
      say so: the row, the phase, the in-memory state and the snapshot
      are all left exactly as they are.
    * NOT RECORDED — there is no row to park (``KeyError``) or the
      database could not be read or written at all.  The round DID stop
      because the providers ran dry, and that is a fact this process can
      still carry: the in-memory record and the side-channel snapshot are
      this process's own files, not the database's.  So they are written
      (best-effort, as they have always been — see "Best-effort
      throughout" below), and the durable row stays as it is.

    What stays conditional either way is the PHASE: a phase that says
    ``waiting_for_quota`` is a promise of a resume, and the resume path
    only reads rows that are parked
    (``quota_resume.select_parked_plans``).  A phase that promises a
    resume the row cannot back is a promise that cannot be kept, so the
    phase moves only when the row really stopped there.

    Why that matters: the phase is on disk, the row is on disk, and the
    resume path only looks at rows that are parked
    (``quota_resume.select_parked_plans``).  A plan whose phase says
    ``waiting_for_quota`` while its row says ``loop_stopped`` promises a
    resume that can never come — the sweep skips it every tick and the
    plan is stuck for good, in a phase that reads like a wait.  Keeping
    the operator's terminal state everywhere is the honest answer: the
    round was stopped, and stopping is not waiting.

    The round number: the plan's own row is the authority on which
    round the plan is on, so the snapshot mirrors the row.  The caller
    (``round_n``) is the fallback for a row that could not be read, and
    ``0`` means "nobody said" — a round is never invented out of a
    number nobody handed over.

    Idempotent: a round that is already parked is not written a second
    time.  The park can be reached from more than one place (the repair
    exit and the auto-loop's own park), and the second arrival has to
    change nothing.

    Best-effort throughout: this runs on the repair path's exit, in the
    middle of the repair bookkeeping.  A database that cannot be written
    is logged and stepped over — never raised into the exit, which would
    turn "the providers ran dry" into "the repair crashed".

    2026-12-20 (vloop fixes, task 7).  **The park carries its
    METADATA.**  A park that only says "waiting for quota" cannot say
    how long the wait is (``wait_sec``), since when (``at``), or
    whether the meter could be read at all (``quota_unreadable``) — and
    the third one is the difference between "waited five minutes" and
    "waits for a measurement that never came", which has no upper
    bound at all.

    The metadata goes to the three places that already carry the park:

      * the row, under ``runtime_state``'s ``quota_park`` key (the
        repository's ``mark_parked`` writes it);
      * the in-memory record, under the same key;
      * the side-channel snapshot, under the same key.

    One key, three places: a reader that has to know three names to
    find one fact is reading three facts.  A park with no metadata to
    write (the repair exit parks without ever seeing a quota signal)
    parks exactly as before — the metadata is OPTIONAL, and a park
    without one is still a park.
    """
    try:
        caller_round = int(round_n)
    except (TypeError, ValueError):
        caller_round = 0
    if caller_round < 0:
        caller_round = 0

    # --- 1. the plan's own row -------------------------------------------
    # The row is read as well as written: it says which round the plan
    # is on (the snapshot has to mirror it), and it says whether the
    # round is ALREADY parked (in which case it is not written again).
    row_round: Optional[int] = None
    row_parked = False
    # 2026-12-13 (review round 3, finding 4).  The park is a FACT, and the
    # fact has to be READ BACK after the write — ``mark_parked`` returns
    # nothing and refuses SILENTLY.  It refuses in two ways, and neither
    # raises:
    #
    #   * the row already reached a terminal status (``loop_stopped`` —
    #     the operator's own stop) is not overwritten; the attempt is
    #     only logged (``verification_park_refused``);
    #   * ``_update`` refuses a write from a superseded generation and
    #     returns ``False``, which ``mark_parked`` does not look at.
    #
    # A missing row DOES raise (``KeyError``), and the outer arm below
    # steps over it.
    #
    # So "the call did not raise" is NOT "the row is parked".  The only
    # thing that knows is the row itself, read back after the write.
    parked = False
    # 2026-12-13 (review round 4 — CI 红修复).  A park that was REFUSED
    # and a park that could not be RECORDED are two different things, and
    # the difference decides what this function writes:
    #
    #   * REFUSED — the row was read and it kept a terminal status (the
    #     operator's own ``loop_stopped``).  The operator stopped the
    #     round, so nothing is written: not the phase, not the in-memory
    #     state, not the snapshot.  The round is not waiting for quota.
    #   * NOT RECORDED — there is no row to park (``KeyError``) or the
    #     database could not be read or written at all.  The round DID
    #     stop because the providers ran dry, and the in-memory record
    #     and the side-channel snapshot are this process's own files, not
    #     the database's: they still carry that fact, and they are what
    #     keeps the death latch from writing a parked round off (a park
    #     is not a death — 2026-11-15).
    #
    # The PHASE moves only when the park HAPPENED either way (below).
    refused = False
    # The key the metadata lives under.  It is the repository's to say
    # (it is the one that writes the row), and it is read here from the
    # same module — a second copy of the string would be a second place
    # to change it.  ``None`` means the state machine could not be
    # imported at all, and then there is no row to write the metadata
    # to either.
    park_key: Optional[str] = None
    try:
        from state_machine.db.connection import open as open_db
        from state_machine.db.schema import migrate
        from state_machine.repositories.verification_repository import (
            QUOTA_PARK_DETAIL_KEY,
            VerificationRepository,
        )

        park_key = QUOTA_PARK_DETAIL_KEY
        conn = open_db(_server._state_db_path())
        try:
            migrate(conn)
            repo = VerificationRepository(conn)
            row = repo.current(plan_id)
            if row is not None:
                row_parked = row.get("verification_status") == QUOTA_WAIT_PHASE
                if isinstance(row.get("round"), int):
                    row_round = row["round"]
            if row_parked:
                # Already parked: the row IS the park fact, and the phase
                # move below is what makes the parked round resumable.
                parked = True
            else:
                try:
                    repo.mark_parked(plan_id, reason=reason, detail=detail)
                except KeyError:
                    _server.logger.warning(
                        "[verification_park] the plan has no verification row "
                        "— there is nothing to park plan=%s round=%s",
                        plan_id, caller_round,
                    )
                else:
                    # The fact, read back.
                    after = repo.current(plan_id)
                    parked = (
                        isinstance(after, dict)
                        and after.get("verification_status") == QUOTA_WAIT_PHASE
                    )
                    if not parked:
                        refused = True
                        _server.logger.warning(
                            "[verification_park] the verification row "
                            "refused the park (it already reached a terminal "
                            "status) — the round keeps that status plan=%s "
                            "round=%s status=%s",
                            plan_id, caller_round,
                            (after or {}).get("verification_status"),
                        )
        finally:
            conn.close()
    except Exception:
        _server.logger.exception(
            "[verification_park] the verification row could not be parked "
            "plan=%s round=%s",
            plan_id, caller_round,
        )

    if refused:
        # 2026-12-13 (review round 3, finding 4).  The row was REFUSED the
        # park — the operator's stop won.  Then NOTHING else is written
        # either: moving the routing phase into ``waiting_for_quota`` would
        # make the plan say two things at once (the row says "stopped", the
        # phase says "waiting for quota"), and the resume path filters
        # terminal rows out (``quota_resume.select_parked_plans``), so such
        # a plan is never resumed — it is parked forever, in a phase that
        # promises a resume that cannot come.
        #
        # So the terminal status already on the row is left exactly as it
        # is — row, phase, in-memory state and snapshot — and the log says
        # why nothing was parked.
        _server.logger.warning(
            "[verification_park] the verification round was NOT parked — "
            "its terminal status is kept and the routing phase is left "
            "where it is plan=%s round=%s",
            plan_id, caller_round,
        )
        return

    if not parked:
        # 2026-12-13 (review round 4 — CI 红修复).  The park could not be
        # RECORDED — there is no row to park (``KeyError``) or the database
        # could not be read or written.  The round still stopped because the
        # providers ran dry, and that fact is carried by this process's own
        # files (the in-memory record and the side-channel snapshot), so
        # those are still written below — best-effort, as they always were.
        #
        # The PHASE is not moved: it is a promise of a resume, and the
        # resume path only reads rows that are parked.  A phase that
        # promises a resume the row cannot back is a promise that cannot
        # be kept, so it stays where it is.
        _server.logger.warning(
            "[verification_park] the park could not be RECORDED — the "
            "routing phase is left where it is, and the round's facts are "
            "parked in memory and in the side-channel snapshot plan=%s "
            "round=%s",
            plan_id, caller_round,
        )

    # The round the plan is on: the row first (it is the authority and
    # it is left untouched by the park), the caller second, and 0 for
    # "nobody said" — never a number invented out of thin air.
    effective_round = row_round if row_round is not None else caller_round

    # --- 2. the routing phase ------------------------------------------
    # 2026-12-12 (review round 2, finding 1 — BLOCKING).  The row says
    # "parked", but the plan's OWN phase row is what the resume path
    # reads: ``routes/verification.start_verification`` admits a plan
    # whose routing phase is ``waiting_for_quota`` and refuses
    # everything else, and ``verification_running`` is admitted only
    # when the round that owned it is PROVABLY gone.
    #
    # So a parked round whose routing row still said ``verification_running``
    # was a round nobody could resume: every resume answered 409
    # ``STATE_NOT_ALLOWED`` — before the window was even consulted — and
    # a restart did not help, because the phase is on disk.  The plan was
    # stuck for good, and the sweep turned every tick into a no-op.
    #
    # The move goes through the STATE MACHINE, on the same path the
    # executor's own park takes (``routes/execution._enter_quota_wait``):
    # ``PlanState.transition_to`` first and the forced write when the
    # phase has no declared edge into the wait phase — which is the case
    # for the verification half (``executing`` has one, ``verification_*``
    # does not).  No hand-written SQL: the routing row is the routing
    # repository's to write, and its writer owns the version.
    #
    # 2026-12-13 (review round 3, finding 4): the move is CONDITIONAL on
    # the park having happened — a row that did not stop at
    # ``waiting_for_quota`` cannot back the resume the phase promises.
    if parked:
        _move_plan_to_quota_wait(plan_id)

    # --- 3. the in-memory state and the side-channel snapshot -------------
    now = datetime.now().isoformat()
    lock = _server._verification_locks.setdefault(plan_id, threading.Lock())
    with lock:
        # 2026-11-26 (VP-013): the parked round's readable facts belong
        # to the FACT container.  ``_verification_state`` is the handle
        # table — a process, a role, a generation, a token and a plan
        # directory — and the record in it is what the stop path uses to
        # kill the round's executor.  A status string written there turns
        # the table into a second home for the facts, and the two homes
        # then disagree: the handle says "running" while the fact says
        # "parked", or the other way round.
        state = _server._verification_legacy_state.get(plan_id)
        if not isinstance(state, dict):
            state = {}
            _server._verification_legacy_state[plan_id] = state
        # A record in the handle table WITHOUT a process is not a handle
        # record: it is the legacy in-process round's own record, filed
        # in the wrong table (that is what ``server._legacy_round_record``
        # reads first).  It is migrated here — the fact container is
        # where that record belongs, and leaving it behind would leave
        # the two halves of one round saying different things.
        stray = _server._verification_state.get(plan_id)
        if isinstance(stray, dict) and _server._process_of(stray) is None:
            state.update(stray)
            _server._verification_state.pop(plan_id, None)
        state["verification_status"] = QUOTA_WAIT_PHASE
        state["stop_reason"] = reason
        # The park's own metadata, under the same key the row carries
        # it under: how long the wait is, since when, and whether the
        # meter could be read at all.  A park without metadata (the
        # repair exit never saw a quota signal) parks exactly as
        # before — the key is simply not written.
        if detail and park_key:
            state[park_key] = detail
        # A parked round is NOT over: it has work left and it resumes
        # under the same number.  No end time, no verdict.
        state["ended_at"] = None
        state["updated_at"] = now
        if effective_round > 0:
            state["verification_round"] = effective_round
        # The snapshot is taken here so the parked values below cannot be
        # lost if the write below raises.
        snapshot = dict(state)

    snapshot["verification_status"] = QUOTA_WAIT_PHASE
    snapshot["stop_reason"] = reason
    if detail and park_key:
        snapshot[park_key] = detail
    snapshot["ended_at"] = None
    snapshot["updated_at"] = now
    if effective_round > 0:
        snapshot["verification_round"] = effective_round
    else:
        snapshot.setdefault("verification_round", 0)

    # The side-channel snapshot is the death mark's file, under the same
    # field names — a restarted server reads it to learn what the round
    # did, and a park that leaves no snapshot behind is a park nobody
    # can see.
    try:
        plan_dir = _server._plan_dir(plan_id)
    except Exception:
        plan_dir = None
    if plan_dir is not None and plan_dir.exists():
        runtime_path = plan_dir / ".verification_runtime.json"
        if not _runtime_snapshot_already_parked(runtime_path, effective_round):
            try:
                runtime_path.write_text(
                    json.dumps(snapshot, default=str),
                    encoding="utf-8",
                )
            except Exception:
                _server.logger.exception(
                    "[verification_park] the runtime snapshot could not be "
                    "written plan=%s round=%s",
                    plan_id, caller_round,
                )

    _server.logger.info(
        "[verification_park] the verification round is parked plan=%s "
        "round=%s status=%s",
        plan_id, caller_round, QUOTA_WAIT_PHASE,
    )


def _park_round_for_quota_exhaustion(
    plan_id: str, round_n: int, exc: BaseException,
) -> None:
    """Park the verification round that ran out of provider quota.

    2026-12-12.  ONE rule, ONE implementation.

    A provider chain that ran out of budget is not a crash and not a
    failed round: it is a round that stops here and comes back.  The
    executor's own answer to the same refusal is the ``waiting_for_quota``
    marker (see ``agent._stop_reason_for_quota_wait``); the verification
    side's answer is the same word, written into the verification row by
    :func:`_park_verification_round_for_quota`.  The round and the
    verdicts it already collected are left exactly as they are, so the
    resume picks the round up in place
    (:func:`quota_resume.resume_verification`).

    Every place that would otherwise write a CRASH verdict asks this
    question first.  A crash verdict is a statement about the round, and
    a round that stopped because the providers ran dry has produced no
    statement about the product at all — writing one is what turned a
    five-hour window into a failed plan.

    Args:
        plan_id: The plan whose round parked.
        round_n: The round that parked.  ``0`` means "nobody said" — the
            plan's own row is the authority and supplies the real number.
        exc: The typed exhaustion signal.  It carries the kind of the
            wait and how long the window says is coming, and both are
            written down here so an operator can tell "waited five
            minutes" from "waited until the window rolls".

    2026-12-20 (vloop fixes, task 7): the signal is also where the
    park's METADATA comes from.  It is read off the signal here and
    handed to the park, so the row, the in-memory record and the
    snapshot all carry the same three facts — how long the wait is,
    since when, and whether the meter could be read at all.
    """
    detail = _quota_park_detail(exc)
    reason = _quota_park_reason(detail)
    _park_verification_round_for_quota(
        plan_id, round_n, detail=detail, reason=reason,
    )
    _server.logger.warning(
        "[verification_quota_wait] the verification round is parked for "
        "quota plan=%s round=%s reason=%s kind=%s wait_sec=%s "
        "quota_unreadable=%s providers=%s readings=%s",
        plan_id,
        round_n,
        reason,
        detail["kind"] or "unknown",
        detail["wait_sec"],
        detail["quota_unreadable"],
        detail["providers"],
        # What each provider's meter said when the wait ran out.  The
        # verdict says the chain ran dry; the readings say WHO was dry
        # — the question an operator asks when the park is explained
        # hours later.
        json.dumps(detail["readings"], ensure_ascii=False, default=str),
    )


def _runtime_snapshot_already_parked(
    runtime_path: Path, round_n: int,
) -> bool:
    """Does the side-channel snapshot already carry this park?

    The park can be reached twice (the repair exit and the auto-loop's
    own park), and the second arrival has to write nothing again.  A
    snapshot that already says "parked" for the same round is left
    exactly as it is; one that says something else — an older round, or
    a verdict — is stale and gets rewritten.
    """
    try:
        if not runtime_path.exists():
            return False
        existing = json.loads(runtime_path.read_text(encoding="utf-8"))
    except Exception:
        # An unreadable snapshot is not "already parked" — the park
        # writes what it has to write.
        return False
    if not isinstance(existing, dict):
        return False
    return (
        existing.get("verification_status") == QUOTA_WAIT_PHASE
        and existing.get("verification_round") == round_n
    )


def _bump_repair_not_drained_guard(plan_id: str) -> int:
    """Increment and return the consecutive undrained-repair count."""
    hits = int(_repair_not_drained_guard.get(plan_id, 0)) + 1
    _repair_not_drained_guard[plan_id] = hits
    return hits


def _clear_repair_not_drained_guard(plan_id: str) -> None:
    """Reset the guard once the repair batch actually drained."""
    _repair_not_drained_guard.pop(plan_id, None)


def _repair_generation_failed(
    plan_id: str, error: str, *, round_token: Optional[str] = None,
) -> None:
    """Record a repair-task generation FAILURE without closing the chain.

    ``result["repair_generation_error"]`` means the generator broke
    while failures were pending — the LLM call raised (provider outage,
    hard timeout) or replied with nothing usable. The verification run
    therefore produced no verdict about *what to fix*, which is NOT the
    same as "there is nothing to fix".

    The chain must not be closed in that case. We record the failure on
    ``plan_verification`` for visibility and pass
    ``chain_ending=False``, so the routing stage is not advanced by it.

    2026-10-23 (accident B): "the reason is absent from the stop-reason
    set" used to be what kept the stage put — the chain-ending decision
    was made from the reason.  It is now made from the STATUS, so a
    terminal status ends the chain unless the caller says otherwise.
    This call site is such a caller: the auto-loop retries the round,
    so the chain is demonstrably NOT over.

    Why this exists: ``generate_repair_contents`` used to swallow its
    own LLM exception and return ``[]``. The auto-loop then read the
    empty list as ``no_repair_tasks`` and terminalised — ending an
    earlier plan with three failed VPs (VP-021 / VP-034 /
    VP-036) and zero repair work, with nothing in the terminal record
    saying why.

    2026-09-17 — this no longer rolls the routing stage back to
    ``tasks_ready``, because the auto-loop now RETRIES the round instead
    of parking ( "生成失败也是要重试的，给一个重试的
    机会，跟任何的任务一样").

    The rollback had to go with it. ``tasks_ready`` is a stage
    ``POST /api/execution/{plan_id}/start`` will happily CAS to
    ``executing``, and that endpoint has no verification-liveness guard —
    so leaving the row there while the loop runs another verification
    round opened a window where an operator restart could spawn an
    executor into a plan whose verification was mid-flight. Recording
    the failure without moving the stage keeps the row inside the
    verification family, which is where the plan actually is.

    Recovery is unaffected: if the process dies mid-retry,
    ``_recover_verification_states`` restores the running round; if the
    round budget runs out, the auto-loop's tail writes a proper
    ``max_rounds_reached`` terminal.

    2026-11-01: ``round_token`` names the round this failure belongs
    to.  A round that was declared dead records nothing — not on
    ``plan_verification``, and not as a "the plan failed" card.  The
    default (``None``) keeps the callers that name no round — the
    watchdog's own bookkeeping — behaving as before.
    """
    reason = "repair_generation_failed"
    _server.logger.warning(
        "[repair_generation_failed] plan=%s repair-task generation failed "
        "(%s) — recorded; the auto-loop retries in the next round",
        plan_id, error,
    )
    _server._record_verification_terminal(
        plan_id, "failed", reason, chain_ending=False,
        round_token=round_token,
    )


#: The module-level failure recorder under a second name.
#:
#: 2026-11-01: the auto-loop binds a round-scoped recorder under the
#: name ``_repair_generation_failed`` (see
#: ``_run_auto_verification_loop_inner``) so the write can carry the
#: round's token.  A local name shadows the module-level one, so the
#: loop needs a name for the implementation that its own binding does
#: not hide.
_record_repair_generation_failed = _repair_generation_failed


def _round_failed_vp_ids(orch: Any, report: Any) -> set:
    """The VP ids THIS round's verdict failed, straight from the orchestrator.

    2026-10-13. The revival criterion in :func:`_get_pending_repair_tasks`
    needs the round's failure set, and it has to be the orchestrator's own
    notion of "failed" — ``_extract_failed_ids`` already knows about the
    ``timeout`` / ``SPLIT`` / ``hard_timeout`` statuses and about the
    ``rounds[-1].results`` fallback that the top-level
    ``verification_results`` list needs once a round has been snapshotted
    and cleared. Re-deriving any of that here would be a second, drifting
    definition of "failed".

    So this is a pass-through, not a new reader: it calls the orchestrator
    method the auto-loop already called two lines earlier
    (``check_cycle_conditions`` computes the same set), and degrades to
    ``None`` — revival off — if the orchestrator or the report is absent.
    Nothing here reads disk, which is the point: the round's verdict is a
    value the loop is already holding.

    2026-12-15 (the void-VP false failure). The set asked for is now the
    orchestrator's **live** failure set (``_live_failed_ids``) — the raw
    one minus the criteria the plan voided (retired, or never defined).
    The raw reading counted a retired criterion's stale verdict as this
    round's failure, so the loop reported "1 个失败项（VP-027）" for a
    round in which every point the plan asks for passed, and asked the
    operator a question about a failure nobody could repair.

    The orchestrator without that method (a stand-in, an older shape) is
    asked for the raw set instead — the loop does not define "failed" on
    its own either way.
    """
    extractor = getattr(orch, "_live_failed_ids", None)
    if not callable(extractor):
        extractor = getattr(orch, "_extract_failed_ids", None)
    if not callable(extractor) or not isinstance(report, dict):
        return None
    try:
        return set(extractor(report) or ())
    except Exception:  # noqa: BLE001 — a revival criterion must not
        _server.logger.exception(  # abort a round that is otherwise fine
            "[repair_task_revive] could not extract failed ids plan-wide "
            "— revival disabled for this round",
        )
        return None


def _round_failure_summary(
    orch: Any, report: Any, result: Dict[str, Any],
) -> Tuple[bool, str]:
    """本轮到底有没有失败项，以及这些失败项叫什么。

    空的修复队列有两种完全不同的含义：「没什么要修的」（本轮过了，或者
    该修的都修完了）和「有失败，却没人把它变成一条任务」。第二种以前
    被当成第一种处理，于是计划静默地空转。

    这里只信本轮自己的判决：判据层给出的失败点集合
    （``_extract_failed_ids``，也就是 orchestrator 自己的「失败」定义），
    以及 —— 判据层给不出集合时 —— orchestrator 自报的 ``status``。
    自己在这里重新定义一遍「失败」，只会多出一个会漂移的定义。

    Args:
        orch: 本轮的 orchestrator。
        report: 本轮的验证报告。
        result: orchestrator 的返回值。

    Returns:
        ``(本轮确实有失败项, 这些失败项的描述)``。
    """
    failed_ids = _round_failed_vp_ids(orch, report)
    if failed_ids is None:
        # 判据层给不出失败集合（orchestrator 不是它自己 / 报告不是
        # 字典）—— 退回到 orchestrator 自报的判决。
        has_failures = str(result.get("status") or "") in (
            "verification_failed", "failed",
        )
        return has_failures, (
            "有失败项（判据层给不出失败清单）" if has_failures else "0 个失败项"
        )
    if not failed_ids:
        return False, "0 个失败项"
    return True, "%d 个失败项（%s）" % (
        len(failed_ids), ", ".join(sorted(failed_ids)),
    )


def _reconcile_failure_history(plan_id: str) -> Dict[str, Any]:
    """对账这个计划的失败记录，把"判据层已经判掉"的记录标记出来。

    2026-10-25（VP-031）。一个没有定义的验证点（不在
    ``verification_plan.json`` 里）会在
    ``verification_failure_history.json`` 里留下一条记录，而那条记录
    每轮都从文件里原样回来 —— 于是同一个 id 每轮都变成一条修复任务，
    而交付物那边没有任何东西可修。

    对账把这类记录标上 ``superseded_by``：**原记录保留**（审计不丢 ——
    它确实发生过，操作者要看的正是"这里有个没有定义的验证点"），但它
    不再进入失败集合。

    幂等：已经标记过的记录不再被报告一次，跑两遍结论一样。

    Returns:
        对账的摘要（``superseded`` / ``live`` / ``plan_known``），
        出错时是空 dict —— 对账失败绝不能把一轮验证带跑。
    """
    try:
        from verification import failure_history as _fh

        summary = _fh.reconcile_history(_server._plan_dir(plan_id))
    except Exception:  # noqa: BLE001 — 对账失败不是一轮失败
        _server.logger.exception(
            "[verification_reconcile] failure-history reconciliation failed "
            "plan=%s — the round continues with the records as they are",
            plan_id,
        )
        return {}

    superseded = summary.get("superseded") or []
    if superseded:
        _server.logger.info(
            "[verification_reconcile] %s failure record(s) reconciled away "
            "plan=%s — they stay in the file for the audit but no longer "
            "count as failures: %s",
            len(superseded),
            plan_id,
            ", ".join(
                f"{item.get('id')}(round {item.get('round')}, "
                f"{item.get('failure_class')})"
                for item in superseded
            ),
        )
    return summary


def _split_parent_ids(all_tasks: Dict[str, Dict[str, Any]]) -> set:
    """Ids in ``all_tasks`` that the breakdown flow has split into children.

    A breakdown writes ``f"{parent}-{n}"`` children and, depending on the
    run, either deletes the parent's row (``refiner_structure`` 2026-10-05)
    or leaves it at ``failed`` beside children that already ran. Both
    shapes are in the live database right now: one repair task has its
    row removed with its three children present, another still carries
    its own row at ``failed`` beside its children, and a third nests
    three deep (a repair task, one child, and four more of those).

    Either way the parent's *work* lives in the children. Re-queueing the
    parent would run the same fix a second time, so the caller uses this
    set to keep them out of the executor queue.

    Pure function over the rows already read; no extra query.

    **What the id-shape heuristic cannot see (2026-10-16).** This used to
    carry the claim "``{parent}-1`` is only ever a child id — no id in
    either scheme ends in a bare numeric segment that is not a breakdown
    ordinal". That claim is FALSE and this note replaces it rather than
    defending it.

    The parse is ``rpartition("-")`` + ``suffix.isdigit()``. It recovers
    the parent correctly only when the last segment really is the
    breakdown ordinal. It has no other evidence to go on: it never looks
    at ``depends_on``, which for breakdown children is usually empty in
    the live database anyway (129 of 436 rows carry a non-empty
    ``depends_on``, and breakdown children are not among them). So a last
    segment that is a bare number for any OTHER reason is read as a
    breakdown ordinal, and a parent that does not exist is manufactured.

    ``repair-r1-01`` is the live example. ``rpartition("-")`` gives
    ``("repair-r1", "01")``: the function concludes ``repair-r1`` was
    split, when ``repair-r1`` is a bare ROUND number that never exists as
    a task id. ``repair-r1`` / ``repair-r2`` / ``repair-r3`` /
    ``repair-r4`` are exactly such ghosts — read-only audit of the live
    ``state.db`` (436 rows, 5 plans, 309 distinct ids) finds 268 ids
    ending in a bare numeric segment producing 49 distinct phantom
    parents, 22 of which name a task that does not exist at all.

    **Why it is harmless today.** A phantom parent is inert unless it
    collides with a REAL task id, because the only consumer is
    ``if tid in split_parents`` over ids already read from the table. The
    audit found 27 phantom names that are also real ids, and every one of
    them is a genuine breakdown parent (they have real id-shaped children
    of their own). The bare-round shapes — the ones that would need an id
    scheme nobody uses — do not occur.

    **What would make it bite.** Any id scheme whose last segment is a
    bare integer that is NOT a breakdown ordinal, for a task id that also
    exists: a round-scoped task named ``repair-r1``, a bare ``R6`` or
    ``RP``, or a ``task_group`` value ever becoming a task id. Then
    :func:`_get_pending_repair_tasks` would classify that task as already
    split and DROP it from revival via ``repair_task_skipped_split_into_children``
    — a ``failed`` repair task whose verification point is still failing
    would silently never be offered again, while the log line reads like a
    routine breakdown decision.

    The real fix is not a smarter regex: ``depends_on`` should be written
    by the breakdown flow so the parent is known rather than inferred
    from spelling. That is a change to the breakdown writer and its
    existing rows, not to this reader, and it is deliberately NOT made
    here — this is a comment fix plus a test that pins the trap, and
    :func:`test_repair_r1_with_breakdown_child_is_silently_dropped`
    documents it as standing, not as fixed.
    """
    parents: set = set()
    for tid in all_tasks:
        if not isinstance(tid, str) or "-" not in tid:
            continue
        parent, _, suffix = tid.rpartition("-")
        if parent and suffix.isdigit():
            parents.add(parent)
    return parents


def _revive_failed_repair_task(
    plan_id: str, tid: str, entry: Dict[str, Any],
) -> bool:
    """Re-queue one ``failed`` repair task whose VP failed again.

    Returns ``True`` when the row was revived and MUST be returned by the
    caller as queued work, ``False`` when it is abandoned (at the attempt
    cap, or already split into children) — both of which are logged, never
    skipped in silence.

    2026-10-13. Three rules, each of which closes a hole the naive
    ``status == 'pending'`` filter left open:

    * **Attempt cap.** ``attempt`` is bumped and written to
      ``plan_tasks`` on every revival; a row already at
      :data:`_MAX_REPAIR_REVIVAL_ATTEMPTS` is abandoned with a
      ``repair_task_abandoned_max_attempts`` event carrying the last
      ``failure_reason``. The column was dead until now — nothing wrote
      it (``SubTask`` has no ``attempt`` field, so
      ``AutonomousAgent._persist_task_status``'s
      ``getattr(task, "attempt", None)`` was always ``None``) and all 322
      rows in the live database read ``NULL``.

    * **Split parent.** A task the breakdown flow already split has
      ``f"{tid}-{n}"`` children whose work IS this task's work. Reviving
      the parent would execute the same fix twice.

    * **Status reset.** ``status`` goes back to ``pending``, not just the
      counter. ``failed`` is in ``agent._TERMINAL_TASK_STATUSES``, so a
      row left at ``failed`` is classified terminal by the executor's
      ``_load_tasks`` Phase-2 orphan reconcile and marked ``superseded``
      without ever being scheduled — the revival would count and then do
      nothing. Flipping the status is also what makes this idempotent: the
      auto-loop calls this helper more than once per round verdict
      (``_pending`` then ``_pending_db``), and after the first call the row
      is ``pending``, so ``attempt`` advances exactly once per revival.

    ``failure_reason`` is deliberately left in place — the executor feeds
    it into the next attempt's prompt
    (``AutonomousAgent._build_prior_failure_block``), which is the whole
    point of retrying a failure rather than replaying it blind.
    """
    attempt = entry.get("attempt")
    try:
        attempt = int(attempt) if attempt is not None else 0
    except (TypeError, ValueError):
        attempt = 0
    if attempt >= _MAX_REPAIR_REVIVAL_ATTEMPTS:
        _server.logger.warning(
            "[repair_task_abandoned_max_attempts] plan=%s task=%s "
            "vp=%s attempt=%s max_attempts=%s — repair task [%s] failed "
            "and its VP is still failing, but it has already been revived "
            "%s time(s); abandoning it. It will NOT be re-queued from "
            "this row. last_failure_reason=%s",
            plan_id, tid, entry.get("failed_vp_id"), attempt,
            _MAX_REPAIR_REVIVAL_ATTEMPTS, tid, attempt,
            (entry.get("failure_reason") or "")[:500],
        )
        return False
    new_attempt = attempt + 1
    try:
        from state_machine.db.connection import open as _open_db
        from state_machine.db.schema import migrate as _migrate
        from state_machine.repositories.plan_task_repository import (
            PlanTaskRepository as _PlanTaskRepo,
        )
        conn = _open_db(_server._state_db_path())
        try:
            _migrate(conn)
            _PlanTaskRepo(conn).update_task(
                plan_id, tid,
                {"status": "pending", "attempt": new_attempt},
            )
        finally:
            conn.close()
    except Exception:
        # A revival whose counter could not be persisted is not safe to
        # hand on: the row would go back to ``pending`` in this process's
        # view but stay ``failed`` on disk, and the executor would
        # classify it terminal. Report it loudly and leave the row alone.
        _server.logger.exception(
            "[repair_task_revive_failed] could not revive plan=%s task=%s "
            "attempt=%s — left as-is",
            plan_id, tid, new_attempt,
        )
        return False
    entry["status"] = "pending"
    entry["attempt"] = new_attempt
    _server.logger.warning(
        "[repair_task_revived] plan=%s task=%s vp=%s attempt=%s "
        "max_attempts=%s — repair task [%s] had failed and its VP is "
        "still failing; re-queued as attempt %s/%s. "
        "last_failure_reason=%s",
        plan_id, tid, entry.get("failed_vp_id"), new_attempt,
        _MAX_REPAIR_REVIVAL_ATTEMPTS, tid, new_attempt,
        _MAX_REPAIR_REVIVAL_ATTEMPTS,
        (entry.get("failure_reason") or "")[:500],
    )
    return True


def _is_repair_task_id(tid: str, task_group: Optional[str]) -> bool:
    """Is this task id one of the repair round's tasks?

    2026-09-12 plan v2: accept BOTH the legacy ``RP-<n>`` id format
    (pre-v9) AND the post-v9 ``R<round>-<i>`` id format. The two
    share the ``task_group`` prefix ``repair`` (and its
    ``repair-round-<N>`` variants) so we match on ``task_group``
    rather than the literal ``RP-`` prefix — which would otherwise
    silently drop R6-1 / R6-2 from the executor queue.
    See also [[ac-repair-task-persistence-2026-09-12]] for the
    parallel ``_TERMINAL_REPAIR_TASK_GROUP_PREFIX`` guard in the
    refiner at agent.py:5940.

    2026-10-23: the id shape that ``RepairTaskAssembler`` actually
    produces is LOWERCASE ``repair-r<round>-<seq>`` (``repair-r1-01``)
    and its breakdown children (``repair-r1-06-1``) — and those rows
    carry NO ``task_group``. The old predicate matched neither branch:
    ``"repair-r3-01-1"`` does not start with ``"RP-"`` nor with
    ``"R"`` (it starts with a lowercase ``r``), and its ``task_group``
    is NULL. So the "has the repair batch drained?" guard
    (:func:`_get_pending_repair_tasks`) always saw an empty list and
    never noticed a queued repair task.

    The comparison is case-insensitive so the real shape and the
    legacy ``RP-`` shape are both recognised. The predicate stays
    NARROW on purpose: a task id is a repair task when it carries a
    known repair prefix — never merely because it contains the word
    "repair" somewhere.
    """
    if not isinstance(tid, str) or not tid:
        return False
    tid_l = tid.lower()
    if tid_l.startswith("repair-") or tid_l.startswith("rp-"):
        # The real assembler shape (``repair-r3-01-1``) and the legacy
        # ``RP-<n>`` shape, case-insensitively.
        return True
    # The legacy post-v9 ``R<round>-<i>`` shape. The parentheses spell
    # out the precedence: ``and`` binds tighter than ``or``, so this
    # reads ``RP-*`` OR (``R*`` AND ``contains a dash``).
    if tid.startswith("RP-") or (tid.startswith("R") and "-" in tid):
        return True
    # Defensive fallback: even if id has an unusual prefix, the
    # orchestrator-stamped ``task_group`` is the authoritative
    # marker — ``repair*`` indicates a repair task.
    return bool(task_group) and task_group.startswith("repair")


def _get_pending_repair_tasks(
    plan_id: str,
    failed_vp_ids: Optional[Iterable[str]] = None,
) -> List[Dict[str, Any]]:
    """Return the repair tasks the executor must run, from ``state.db``.

    2026-09-12: regardless of whether the latest
    ``check_cycle_conditions`` produced new repair_tasks, the executor
    MUST pick up any RP-* tasks that are already pending from previous
    rounds and run them. The auto-loop previously only looked at
    ``result["repair_tasks"]`` returned by the orchestrator, which is
    empty when the orchestrator hit ``same_failure_repeated`` — leaving
    pending RP-* tasks orphaned forever and breaking the iteration
    chain.

    This helper reads ``state.db.plan_tasks`` directly and filters for
    repair-shaped ids (see :func:`_is_repair_task_id` above). Empty list
    on DB error so the caller can fall back to the orchestrator's
    ``repair_tasks`` payload.

    Parameters
    ----------
    plan_id:
        The plan whose ``plan_tasks`` rows are the queue.
    failed_vp_ids:
        The verification-point ids THIS round's verdict found failing —
        ``VerificationOrchestrator._extract_failed_ids(report)`` at the
        call sites that have a report, and ``None`` everywhere else.

        It is the sole criterion for reviving a ``failed`` row
        (2026-10-13). A repair task that failed is re-queued when — and
        only when — the VP it was written for is still in this round's
        failure set: the work was never done, so it has to be offered
        again. Pass ``None`` and the revival branch is inert, which is
        what the read-only probes want (the operator-facing reset in
        ``routes/verification.py`` and the undrained-repair guard in
        ``_on_repair_complete``, neither of which has a round verdict in
        hand).

        Rows whose ``failed_vp_id`` is NULL are never revived — there is
        no VP to test them against. The rule is unchanged by
        ``refiner_structure.inherit_failed_vp`` (2026-10-13): a breakdown
        child now inherits the VP of the repair task it was split from,
        so it can be revived at all. What still reads NULL is every child
        written before that change, and nothing backfills those — so this
        exclusion is the load-bearing rule for them, not a formality.
    """
    try:
        from state_machine.db.connection import open as _open_db
        from state_machine.db.schema import migrate as _migrate
        from state_machine.repositories.plan_task_repository import (
            PlanTaskRepository as _PlanTaskRepo,
        )
        conn = _open_db(_server._state_db_path())
    except Exception:
        return []
    try:
        try:
            _migrate(conn)
        except Exception:
            conn.close()
            return []
        try:
            # Direct SQL query (rather than ``load_all``) to avoid any
            # ORM-level filtering. The helper only needs a small set
            # of columns and ``status`` is on the runtime mirror
            # (not in ``ALLOWED_STATIC_TASK_FIELDS``) — direct SQL
            # keeps the read path free of any field-filtering gotchas.
            cur = conn.execute(
                "SELECT task_id, title, description, task_group, "
                "test_command, failed_vp_id, round, status, attempt, "
                "breakdown_count, failure_reason "
                "FROM plan_tasks WHERE plan_id = ?",
                (plan_id,),
            )
            all_tasks: Dict[str, Dict[str, Any]] = {}
            for row in cur.fetchall():
                tid = row[0]
                all_tasks[tid] = {
                    "title": row[1] or "",
                    "description": row[2] or "",
                    "task_group": row[3],
                    "test_command": row[4],
                    "failed_vp_id": row[5],
                    "round": row[6],
                    "status": row[7],
                    "attempt": row[8],
                    "breakdown_count": row[9],
                    "failure_reason": row[10],
                }
        finally:
            conn.close()
    except Exception:
        return []
    # An empty / omitted failure set disables revival entirely: "this VP
    # is still failing" must be a fact, not a default.
    round_failures: set = set(failed_vp_ids) if failed_vp_ids else set()
    split_parents = _split_parent_ids(all_tasks)
    pending: List[Dict[str, Any]] = []
    for tid, entry in all_tasks.items():
        if not isinstance(entry, dict):
            continue
        if not _is_repair_task_id(tid, entry.get("task_group")):
            continue
        status = entry.get("status")
        if status != "pending":
            if status != "failed" or not round_failures:
                continue
            vp_id = entry.get("failed_vp_id")
            if not vp_id or vp_id not in round_failures:
                continue
            if tid in split_parents:
                _server.logger.warning(
                    "[repair_task_skipped_split_into_children] plan=%s "
                    "task=%s vp=%s attempt=%s children=%s — repair task "
                    "[%s] is failed but the breakdown flow already split "
                    "it; its work is in those children, so the parent is "
                    "not re-queued",
                    plan_id, tid, vp_id, entry.get("attempt"),
                    sorted(k for k in all_tasks if k.startswith(tid + "-")),
                    tid,
                )
                continue
            if not _revive_failed_repair_task(plan_id, tid, entry):
                continue
        pending.append({
            "id": tid,
            "title": entry.get("title") or "",
            "description": entry.get("description") or "",
            "failed_vp_id": entry.get("failed_vp_id"),
            "round": entry.get("round"),
            "task_group": entry.get("task_group"),
            "test_command": entry.get("test_command"),
        })
    return pending


def _start_postprocess(
    plan_id: str,
    on_failure: Optional[Callable[[BaseException], None]] = None,
) -> None:
    """Hand the plan over to the finishing stage (收尾阶段).

    2026-11-14: the ONE entry point the gate branch calls (architecture
    decision point 1).  It is **module level** because it is the seam of
    this subsystem: a test injects it, production runs the default.

    The default imports the finishing subsystem **lazily** — the
    verification loop is the verification sub-machine and must not drag
    the finishing subsystem into import time; the finishing subsystem
    reaches back into ``server``, so an import-time edge would close a
    cycle.

    The stage runs on a **background thread**: it performs outward
    actions (open a PR, push) and may have to wait for a human, and the
    caller is the verification chain's own thread — blocking it there
    would stall the chain.  The thread has the shape the other
    background threads here have (daemon + plan context binding), and
    the stage's own progress file is what a later run resumes from.

    ``on_failure`` is the seam for a caller that has **claimed** the plan
    for this stage and needs the claim back if the stage never got off
    the ground.  The failure it reports is the one that happens in the
    stage's own thread — the lazy imports, ``load_spec`` / ``freeze``,
    the orchestrator's construction — and it happens **after** this
    function has returned: the thread body is where the finishing
    subsystem is touched, and a broken subsystem must not rewrite the
    verification round's verdict.  So a caller that took a claim cannot
    see that failure from its own ``try``/``except`` around this call;
    without a callback the failure is logged and nothing else happens.

    The callback is **optional** and the default is ``None``: with no
    callback this function behaves exactly as it did before it took one
    (the gate branch below calls it with one argument, and that path is
    unchanged).  The callback is called **after** the crash is logged and
    it is called with the exception itself; a callback that raises is
    logged and swallowed, because the crash it is reporting is the fact
    that matters and a broken give-back must not hide it.

    2026-12-13 (eighth review round): the callback is called **only**
    when the stage never took the plan over.  A stage that had already
    taken over and then crashed has its own truth — the settle wrote the
    phase the report says, and a give-back would undo it — so the
    callback is not called there at all.  The thread body itself is
    shared with the resume path: see
    :func:`_spawn_postprocess_thread`.

    Args:
        plan_id: The plan the stage runs for.
        on_failure: Called with the exception when the stage's thread
            dies **before** the stage took the plan over.  ``None`` (the
            default) means "nobody is holding a claim": the failure is
            logged and the stage's own exit is the only thing that
            happens.
    """
    _spawn_postprocess_thread(plan_id, resume=False, on_failure=on_failure)


def resume_postprocess(
    plan_id: str,
    on_failure: Optional[Callable[[BaseException], None]] = None,
) -> None:
    """Continue the finishing stage (收尾阶段) for a parked plan.

    The shape of this function is the shape of :func:`_start_postprocess`
    — the same imports, the same orchestrator, the same background
    thread, the same terminal exit.  There is exactly ONE difference:
    ``orchestrator.resume()`` instead of ``orchestrator.start()``.

    Why the difference matters, in one sentence: ``resume()`` repeats
    only the items the progress file records as **unfinished or failed**
    — an item whose outward action already succeeded is not done again,
    because doing it again would repeat that action — while ``start()``
    recomputes the **first round** from scratch.

    The stage runs on a **daemon thread** for the same reason it does
    in ``_start_postprocess``: it performs outward actions (open a PR,
    push) and may have to wait for a human, so it must not block the
    caller (the verification chain's thread, or an HTTP request thread).

    Nothing here triggers a resume on its own: the only caller is the
    route a human calls explicitly.  A5 forbids repeating an action
    behind a human's back.

    2026-12-13 (eighth review round): ``on_failure`` is the same seam
    :func:`_start_postprocess` has, and the thread body is the **same**
    one (see :func:`_spawn_postprocess_thread`): a stage that dies
    before it took the plan over tells the caller, and the caller — the
    resume route — parks the plan again and records the failed attempt
    against the retry budget.

    Args:
        plan_id: The plan the stage continues for.
        on_failure: Called with the exception when the stage's thread
            dies **before** the stage took the plan over.
    """
    _spawn_postprocess_thread(plan_id, resume=True, on_failure=on_failure)


#: The synthetic verification-point id the finishing stage's own audit
#: records carry.  The events are about the **plan**, not about one
#: verification point — the audit writer's own contract says a
#: plan-level event uses a synthetic id (see
#: ``verification_persistence.write_audit_event``).
_POSTPROCESS_AUDIT_VP_ID = "plan-postprocess-stage"


def _write_postprocess_crash_audit(
    plan_dir: Any,
    plan_id: str,
    error: BaseException,
    *,
    settle_error: Optional[BaseException] = None,
    took_over: bool = False,
) -> bool:
    """Write the stage's own crash into the plan's durable audit trail.

    The crash is a fact about the plan, and the trail is where the plan
    keeps its facts.  It says **which** failure happened — the stage's
    own, never the settle's — and, when the settle failed too, it says
    so as well: the settle's failure is a **second** fact, and it must
    not replace the first one.

    Args:
        plan_dir: The plan's own directory — where the trail lives.
        plan_id: The plan the stage ran for.
        error: The stage's own failure.
        settle_error: The failure of the settle that followed it, when
            the settle failed too.
        took_over: Whether the stage had taken the plan over when it
            crashed.  A stage that crashed before it took over never
            ran an item; a stage that crashed after it did may have
            done outward work already, and the trail must not read as
            though nothing happened.

    Returns:
        ``True`` when the record reached the disk.
    """
    from verification_persistence import write_audit_event

    payload: Dict[str, Any] = {
        "plan_id": plan_id,
        "error": str(error),
        "error_type": type(error).__name__,
        "took_the_plan_over": bool(took_over),
    }
    if settle_error is not None:
        payload["settle_error"] = str(settle_error)
        payload["settle_error_type"] = type(settle_error).__name__
    try:
        written = write_audit_event(
            plan_dir,
            _POSTPROCESS_AUDIT_VP_ID,
            "postprocess_stage_crashed",
            payload,
        )
    except Exception:  # noqa: BLE001 — an unwritable trail is not a crash
        _server.logger.exception(
            "[postprocess] plan=%s could not write the crash record",
            plan_id,
        )
        return False
    if not written:
        _server.logger.error(
            "[postprocess] plan=%s could not write the crash record", plan_id,
        )
    return bool(written)


def _spawn_postprocess_thread(
    plan_id: str,
    *,
    resume: bool,
    on_failure: Optional[Callable[[BaseException], None]] = None,
) -> None:
    """The finishing stage's thread — a start or a resume — with ONE seam.

    2026-12-13 (eighth review round): the start and the resume paths
    have the **same** thread body.  They always did; what was missing
    was the **failure** seam, and it was missing from both: a thread
    body that dies early leaves the plan parked at ``post_processing``
    with nothing running behind it, and a plan in that state has no way
    back — every retry is a 409 that says "it is already running", and
    the resume route refuses it too.

    The seam is one callback, and it is called under one condition:
    **the stage never took the plan over**.  From the moment the
    orchestrator is built and the round is about to run, the stage has
    the plan: it may already have done outward work (a push, a pull
    request), and a give-back would be a lie — the plan would go back to
    a phase that says "nothing outward happened", and the next run would
    repeat the outward actions.  So a failure from there on is the
    **stage's** failure: the settle writes the phase the report says,
    the plan is parked if the report says nothing, and the crash is
    written into the plan's own audit trail.

    A failure **before** that point — a lazy import that failed, a
    requirement book that cannot be loaded, an orchestrator that cannot
    be built — is the caller's business: the caller may be holding a
    claim, and the claim has to go back.

    The settle never replaces the stage's own failure.  It runs in its
    own ``try``/``except``: a settle that fails is a **second** fact,
    and the crash it was settling after is the first one.  The crash is
    what propagates, what is logged, and what the audit trail carries;
    the settle's failure is carried beside it.

    Args:
        plan_id: The plan the stage runs for.
        resume: ``True`` for the resume path (``orchestrator.resume()``),
            ``False`` for the start path (``orchestrator.start()``).
        on_failure: Called with the stage's own failure when the stage
            never took the plan over.  ``None`` means "nobody is holding
            a claim": the failure is logged and nothing else happens.
    """

    def _run() -> None:
        plan_dir: Any = None
        took_over = False
        try:
            # The imports live here, not in the function body: a broken
            # finishing subsystem must not rewrite the verification
            # round's verdict — the round PASSED, and the finishing stage
            # is a stage of its own.
            from postprocess.conflict_resolve import MergeConflictResolver
            from postprocess.executor import CommandRunner
            from postprocess.orchestrator import PostProcessOrchestrator
            from postprocess.spec import freeze, load_spec

            plan_dir = _server._plan_dir(plan_id)
            frozen = freeze(load_spec(plan_dir))
            # The commands of the book run in the plan's project — the
            # repository the plan was executed in.  A plan that has no
            # project has no repository to act on; the plan directory is
            # then the workspace, and the command says so itself.
            workspace = _server._get_project_dir(plan_id) or plan_dir
            orchestrator = PostProcessOrchestrator(
                plan_id,
                plan_dir=plan_dir,
                executor=CommandRunner(
                    frozen,
                    workspace=workspace,
                    # A real conflict on the upstream merge is resolved in
                    # place, under a bounded brief, and verified against
                    # git's own state before the item may pass.
                    conflict_resolver=MergeConflictResolver(
                        plan_id=plan_id, plan_dir=plan_dir
                    ),
                ),
                sink=_postprocess_notification_sink(plan_dir),
            )
            # From here the stage HAS the plan: the book is loaded, the
            # executor is built, the round is about to run.  A failure
            # from here on is the stage's own failure, and it must never
            # be reported as "the stage never started".
            took_over = True
            try:
                # ``resume()`` continues what the files on disk say is
                # unfinished (or failed); ``start()`` would recompute
                # the first round.
                result = (
                    orchestrator.resume() if resume else orchestrator.start()
                )
            except BaseException as exc:
                # The stage crashed.  The settle still runs — the plan's
                # phase follows the report — and it must not replace
                # the crash: the crash is the fact, the settle's own
                # failure is a second one.
                settle_error = _settle_postprocess_phase_quietly(
                    plan_id, plan_dir, None, crashed=exc,
                )
                _write_postprocess_crash_audit(
                    plan_dir, plan_id, exc,
                    settle_error=settle_error,
                    took_over=True,
                )
                raise
            # The stage owns the terminal exit: whatever it decided, the
            # plan's phase follows the report it wrote — even when its
            # failure notification could not be delivered, which is a
            # failure of the delivery and not of the stage's verdict.
            _settle_postprocess_phase_quietly(plan_id, plan_dir, result)
        except Exception as exc:  # noqa: BLE001 — the stage's own failure
            _server.logger.exception(
                "[postprocess] the finishing stage crashed plan=%s", plan_id
            )
            if took_over:
                # The stage had the plan.  The claim is NOT given back:
                # the plan may have done outward work already, and the
                # phase the settle wrote is the truth about it.  The
                # crash is on the record (the audit trail above).
                return
            if on_failure is not None:
                # Somebody is holding a claim for this stage and has to be
                # told that the stage never started.  The callback is
                # called **after** the crash is on the record, and a
                # callback that raises is logged and swallowed: the crash
                # is the fact that matters, and a broken give-back must
                # not hide it.
                try:
                    on_failure(exc)
                except Exception:  # noqa: BLE001 — a failed give-back is not the crash
                    _server.logger.exception(
                        "[postprocess] plan=%s could not hand the finishing "
                        "stage's failure back to the caller",
                        plan_id,
                    )

    threading.Thread(
        target=_server._run_in_plan_ctx, args=(plan_id, _run), daemon=True
    ).start()


def _settle_postprocess_phase_quietly(
    plan_id: str,
    plan_dir: Any,
    run_result: Any = None,
    *,
    crashed: Optional[BaseException] = None,
) -> Optional[BaseException]:
    """Settle the plan's phase — and never let the settle hide the crash.

    The settle is the stage's own terminal exit.  It runs **after** the
    stage crashed, and a settle that fails in turn (a database that
    cannot be written, a report that cannot be read) must not replace
    the crash: the crash is the fact the caller has to hear about, and
    the settle's failure is a second fact that travels beside it.

    Returns:
        The settle's own failure when it failed, ``None`` otherwise.
    """
    try:
        _settle_postprocess_phase(plan_id, plan_dir, run_result, crashed=crashed)
    except Exception as exc:  # noqa: BLE001 — handed to the caller
        _server.logger.exception(
            "[postprocess] plan=%s could not settle its phase", plan_id,
        )
        return exc
    return None



def _postprocess_notification_sink(plan_dir: Any) -> Any:
    """The channel a finishing-stage failure travels — the plan's own route.

    The finishing stage grows no channel of its own: the failure
    notification goes the way the plan already wired — the destinations
    ``hitl_config.json`` names, delivered by the existing hook
    dispatcher.  One route, one delivery, and the audit line the
    notifier writes means exactly what it says: "this was delivered".

    A plan with no deliverable destination is a plan nobody can be told
    about, so the delivery fails loudly instead of dropping the failure
    on the floor — and the notifier writes no audit line, because a
    line means "delivered".

    Args:
        plan_dir: The plan's directory — the file that names the route.

    Returns:
        A sink the notifier can deliver through: a callable taking the
        three-part payload.
    """

    def _sink(payload: Dict[str, Any]) -> None:
        from hooks.dispatcher import dispatch
        from postprocess.notify import NOTIFICATION_KIND

        report = dispatch(NOTIFICATION_KIND, payload, plan_dir)
        if report.delivered == 0:
            raise RuntimeError(
                f"the plan in {plan_dir} has no deliverable notification "
                "channel: the failure notification was delivered to nobody"
            )

    return _sink


def _settle_postprocess_phase(
    plan_id: str,
    plan_dir: Any,
    run_result: Any = None,
    *,
    crashed: Optional[BaseException] = None,
) -> None:
    """The finishing stage's terminal exit — the plan's phase follows the report.

    The gate hands the plan to the finishing stage and writes nothing
    else: the stage owns the terminal exit, so the phase that says
    "this plan is done" (or "this plan is parked, waiting for a human")
    is written **here**, from the report the stage wrote.

    * every required item passed → ``completed``: the plan really is
      finished, so the terminal record is written exactly as the
      no-requirement-book path writes it — the verdict ``passed`` and
      the plan's closing announcement;
    * a required item failed → ``postprocess_failed``: the plan is
      **parked**, not closed — a human decides whether to resume it —
      so the verdict is recorded (``failed``) without announcing the
      plan closed;
    * the stage is suspended (an item waits for a human) → nothing is
      written at all: the phase stays ``post_processing``, which is
      where a stage that has not finished belongs.

    When ``run_result`` is given it is **this run's** answer and it wins
    over the report on disk: the report file may still hold the verdict
    of an earlier, failed run, and reading it back would park a plan
    that this run merely suspended.  A ``terminal_status`` of ``None``
    in it means "the stage is suspended, waiting for a human" — nothing
    at all is written in that case, not even a failure.

    ``crashed`` says the stage **crashed** — it is the stage's own
    failure, and it is not a suspension: a stage that is waiting for a
    human is still running, while a stage that crashed is not.  So a
    crash that leaves the report saying nothing parks the plan
    (``postprocess_failed``) instead of leaving it at
    ``post_processing``: a plan parked there with nothing running
    behind it has no way back — every retry is a 409 that says "it is
    already running", and the resume route refuses it too.  A parked
    plan, on the other hand, waits for a human, and the resume route
    reconciles the progress file against the report and repeats only
    what is unfinished.

    Args:
        plan_id: The plan the stage ran for.
        plan_dir: The plan's directory — where the report lives.
        run_result: The mapping the stage returned, when there is one.
            ``None`` means "read the report from disk", which is the
            path taken when the stage crashed before it could return.
        crashed: The stage's own failure, when the stage crashed.
    """
    from postprocess.report import (
        TERMINAL_STATUS_COMPLETED,
        TERMINAL_STATUS_FAILED,
        read_report,
    )

    if isinstance(run_result, Mapping):
        terminal = run_result.get("terminal_status")
    else:
        try:
            report = read_report(plan_id, plans_dir=Path(plan_dir).parent)
        except Exception:  # noqa: BLE001 — a damaged report is not a verdict
            _server.logger.exception(
                "[postprocess] cannot read the report of plan=%s", plan_id,
            )
            if crashed is None:
                return
            report = None
        terminal = (report or {}).get("terminal_status")
    if terminal == TERMINAL_STATUS_COMPLETED:
        _server._record_verification_terminal(plan_id, "passed", None)
        # 2026-12-24: the finishing stage's own terminal exit.  The row
        # write above is best-effort and the phase write that follows it
        # is not: if the row write failed, the plan would land at
        # ``completed`` with a row that still says ``running``.  The
        # settle closes that gap.
        _settle_verification_row_for_completed_phase(
            plan_id, source="_settle_postprocess_phase",
        )
        return
    if terminal != TERMINAL_STATUS_FAILED:
        if crashed is None:
            # The stage is suspended, waiting for a human: it is still
            # running, and the phase stays where a stage that has not
            # finished belongs.
            return
        # The stage CRASHED and the report says nothing.  A plan left
        # at ``post_processing`` with nothing running behind it has no
        # way back, so the crash parks it — a human decides what to do
        # with it, and the resume route reconciles the progress file
        # against the report and repeats only what is unfinished.
        terminal = TERMINAL_STATUS_FAILED
    _server._record_verification_terminal(
        plan_id,
        "failed",
        TERMINAL_STATUS_FAILED,
        phase_target=POSTPROCESS_FAILED,
        publish_closed=False,
    )
    # 2026-11-23: the plan is PARKED at ``postprocess_failed`` — the
    # routing CAS inside ``_record_verification_terminal`` expects the
    # row to still be in a verification phase, so it does NOT fire a
    # phase event here (the row reads ``post_processing`` already).
    # Without this publish the card froze on its last wording for good.
    try:
        from notifications.state_events import (
            KIND_PLAN_PHASE_CHANGED,
            publish_safe,
        )
        publish_safe(
            KIND_PLAN_PHASE_CHANGED,
            plan_id,
            phase=POSTPROCESS_FAILED,
            previous_phase=POST_PROCESSING,
        )
    except Exception:  # noqa: BLE001 — a notification failure is not a stage failure
        _server.logger.warning(
            "[postprocess] plan=%s could not publish the phase change to %s",
            plan_id, POSTPROCESS_FAILED, exc_info=True,
        )


def _give_back_postprocess_phase(plan_id: str, target_phase: str) -> bool:
    """Put the plan's phase back — the finishing stage never took it over.

    The finishing stage's thread died before it took the plan over (a
    lazy import that failed, a requirement book that cannot be loaded).
    The plan is parked at ``post_processing`` with nothing running
    behind it, and that is a dead end: every retry is a 409 that says
    "it is already running", and the resume route refuses it too.

    So the phase goes back to where it came from.  The write is a
    compare-and-set: it moves the plan only while the row still says
    ``post_processing``, so a plan whose phase the stage itself has
    already settled (``postprocess_failed``) is left alone — the
    stage's own conclusion is the truth about it.

    The phase **history** is not touched: the plan did not really go
    anywhere, and a transient phase recorded as "a phase the plan has
    been through" is a lie the card would tell the operator (「✅ 收尾
    成功」 on a plan whose finishing stage never ran).

    Args:
        plan_id: The plan the phase belongs to.
        target_phase: The phase the plan goes back to.

    Returns:
        ``True`` when the phase really went back.
    """
    from postprocess.state import POST_PROCESSING
    from state_machine.db.connection import open as _open_db
    from state_machine.db.schema import migrate as _migrate
    from state_machine.repositories.routing_repository import RoutingRepository

    try:
        conn = _open_db(_server._state_db_path())
    except Exception:  # noqa: BLE001 — no state, no give-back
        _server.logger.exception(
            "[postprocess] plan=%s could not open the state database to "
            "give the finishing stage's phase back",
            plan_id,
        )
        return False
    try:
        _migrate(conn)
        moved = RoutingRepository(conn).try_mark_phase(
            plan_id,
            (POST_PROCESSING,),
            target_phase,
            # The plan did not really go anywhere — the history stays.
            keep_history=True,
        )
    except Exception:  # noqa: BLE001 — a refused give-back is not a crash
        _server.logger.exception(
            "[postprocess] plan=%s could not give the finishing stage's "
            "phase back",
            plan_id,
        )
        return False
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001 — a closed handle is not a failure
            pass
    if moved and target_phase == "completed":
        # 2026-12-24: this path writes the PHASE and nothing else -- the
        # round's row is not touched by the give-back, so a row that
        # still says ``running`` stays ``running`` on a plan that now
        # says ``completed``.  The settle closes that gap.
        _settle_verification_row_for_completed_phase(
            plan_id, source="_give_back_postprocess_phase",
        )
    return bool(moved)


def _postprocess_gate_give_back(plan_id: str) -> Callable[[BaseException], None]:
    """The verification gate's own failure seam, bound to one plan.

    The gate hands the plan to the finishing stage, and the stage's
    thread can die before it takes the plan over (a lazy import that
    failed, a requirement book that cannot be loaded).  Then the plan
    would stay parked at ``post_processing`` with nothing running
    behind it — a dead end every retry and the resume route refuse.

    So the phase goes back to the terminal state the round earned: the
    verification PASSED, and the finishing stage is optional — a plan
    whose book was written later can be started through the operator's
    own route.

    The phase **history** is not touched: the plan did not really go
    anywhere, and a transient phase recorded as "a phase the plan has
    been through" is a lie the card would tell the operator.

    Args:
        plan_id: The plan the gate handed over.

    Returns:
        The callback the stage's thread calls when it dies.
    """

    def _give_back(exc: BaseException) -> None:
        moved = _give_back_postprocess_phase(plan_id, "completed")
        _server.logger.error(
            "[postprocess] plan=%s the finishing stage died before it "
            "started (%s); the phase was %s",
            plan_id, exc,
            "given back" if moved else "NOT given back",
        )

    return _give_back


def _handle_passed_round(
    plan_id: str,
    round_num: int,
    ps: Any,
    *,
    round_token: Optional[str] = None,
    outcome: "Optional[_VerificationLoopOutcome]" = None,
) -> bool:
    """Handle the PASSED branch of the auto-verification loop.

    2026-09-12: extracted from the inline
    ``if status == "passed":`` block in
    ``_run_auto_verification_loop`` so the same logic can be invoked
    when a round passes AND there are no pending RP-* tasks to run.

    Steps:
    1. Advance routing phase from ``verification_running`` to
       ``completed`` so the status
       endpoint reports the round as finished instead of
       ``verification_running`` (audit fix from 2026-08-19).
    2. Force-set phase to ``completed`` (with transition_to fallback)
       so a watchdog that flipped the plan to ``failed`` mid-round
       doesn't strand it. Records ``passed`` terminal.

    2026-09-17 (schema v5): steps 1 and 2 now name the same phase.
    Step 1 used to CAS the routing column to ``terminal_done`` while
    step 2 wrote ``completed`` to the phase column — one decision, two
    spellings, two columns.

    2026-11-01: ``round_token`` names the round this verdict belongs
    to.  A round that was declared dead must not promote the plan to
    ``completed`` — that is the worst direction for a dead round to
    write in, so the refusal sits at the TOP of this function, before
    the routing CAS and before the PlanState write, not only inside
    the terminal write at the bottom.

    2026-11-14 (architecture decision point 1): the finishing gate.
    Between the routing CAS and the phase write there is now ONE
    decision point — ``has_postprocess_spec(plan_dir)``.  A plan that
    declares a requirement book enters ``post_processing`` and the
    finishing stage owns its terminal exit (it is what closes the
    plan, and only when it is really done); a plan that declares
    nothing walks steps 1 and 2 exactly as before, line for line.

    2026-12-01 (基准对齐归验证，收尾只交付不合并): the base-alignment
    gate.  The plan's directory is resolved BEFORE the routing CAS, and
    a plan that declares a requirement book is asked one more question
    first: is the branch still in sync with its base?  If it is not, the
    base is merged in HERE — and the tree that is about to be delivered
    has changed, so the round that just passed says nothing about it:
    the gate starts the next round instead of the finishing stage.  The
    gate sits after the invalidated-round refusal (a dead round may not
    touch the tree) and before the routing CAS (the CAS says "this round
    is over"; the gate has to ask its question before that is written
    down).

    2026-12-12: ``outcome`` is the loop's hand-off record, and the gate
    needs it: the base-alignment gate can dispatch a merge executor, and
    a dispatch that nobody told the loop about is a **terminal** exit
    wearing a hand-off's clothes — the services the merge is about to
    use were reaped underneath it, and the plan's phase was stamped
    ``completed`` while the merge was still running.  The repair
    callback's own copy of this function has no loop outcome to hand
    over (that round already returned), so the parameter is optional.

    2026-12-12 (second review round): the function now says WHICH KIND
    of exit it was, and it says it by RETURNING it.

    A round that passed leaves here in one of three ways, and the
    caller has to tell them apart:

    * **done** — the plan is ``completed``, or it entered the finishing
      stage, which owns the terminal exit from here on;
    * **refused** — the round was declared dead, so it may not write
      anything at all;
    * **handed off** — the base-alignment gate dispatched a merge
      executor, or it started the next round (the tree changed, so the
      verdict was about a tree nobody is going to deliver).

    The third one is why this function has a return value.  The repair
    callback ended its round instance as terminal whenever it returned,
    and a close-gate dispatch is a hand-off: the merge was still going
    to run when the plan's services were taken away from underneath it.
    That is the very defect this PR fixed on the auto-loop path —
    "services reaped underneath the merge" — and the repair callback's
    copy of the gate was the one that still had it.

    So the answer is returned, and the caller derives its terminal flag
    from it: ``_instance_terminal = not handed_off``.

    The finishing stage is NOT a hand-off, and that is deliberate: the
    verification workflow ends there, the finishing stage is a stage of
    its own with its own lifecycle, and it never uses the round's
    services — it runs the requirement book's commands in the plan's
    project.  Reaping there is what both exits have always done, and a
    service the round started must not outlive the workflow that
    started it.

    2026-12-13 (third review round): the "handed off" exit now says
    WHICH KIND it was, and the gate's own answer comes from the round it
    started rather than from a guess.  The close gate starts the next
    round SYNCHRONOUSLY (the tree changed, so the round that just passed
    says nothing about the tree that is about to be delivered), and when
    that round comes back it is either over or it dispatched work of its
    own.  The old code called both of those a hand-off, so a round that
    had already ended left the plan's services running and its phase
    stuck at ``executing``.
    """
    if _round_is_invalidated(plan_id, round_token):
        _server.logger.warning(
            "[verification_terminal] REFUSED plan=%s status=passed "
            "round=%s — the round was declared dead; it must not promote "
            "the plan to 'completed'",
            plan_id, round_token,
        )
        return False
    # 2026-12-01: the plan's directory is resolved before ANY write —
    # the alignment gate below has to run before the routing CAS.
    try:
        plan_dir = _server._plan_dir(plan_id)
    except Exception:  # noqa: BLE001 — a bad id names no requirement book
        plan_dir = None
    # 2026-12-12 (second review round): the hand-off record this gate
    # writes its verdict into.  The auto-loop's copy has the loop's own
    # outcome in scope; the repair callback's copy has none (that round
    # already returned), so a local one stands in — the gate's dispatch
    # writes ITS hand-off into it, and this function reports it back.
    handoff = outcome if outcome is not None else _VerificationLoopOutcome()
    # 2026-12-01: 「这个计划有没有收尾阶段」只问**一次** —— 基准对齐闸门
    # 与收尾阶段是同一个答案（闸门只对有要求书的计划存在），所以这一次
    # 提问的结果两处都用它。
    has_finishing_stage = has_postprocess_spec(plan_dir)
    if has_finishing_stage:
        # 2026-12-01: the base-alignment gate.  It may merge the base
        # into the branch, and a merged tree is a tree nobody has
        # verified yet — so the gate may say "no" to the finishing stage.
        try:
            project_dir = _server._get_project_dir(plan_id)
        except Exception:  # noqa: BLE001 — 拿不到就当没有闸门
            project_dir = None
        tool = None
        try:
            # 2026-12-29: the tool is read from the record the round
            # OWNS (the legacy table), through the ladder — the auto
            # loop wrote it there, and the handle table never held it.
            tool = (_server._legacy_round_record(plan_id) or {}).get(
                "tool"
            )
        except Exception:  # noqa: BLE001 — 工具名拿不到就用缺省的
            tool = None
        if _close_base_alignment_gate(
            plan_id, plan_dir, project_dir, round_num,
            tool=tool, round_token=round_token,
            outcome=handoff,
        ):
            # The gate decided this round's fate.  Did it hand the work
            # over — a merge executor, or the next round — or did it write
            # the round's own terminal (a dirty tree, a failed merge)?
            return bool(handoff.handed_off)
    # The round is about to write its OWN terminal: the plan is done, or
    # it enters the finishing stage.  The base-drift episode this plan
    # was in is over, so the streak of empty repairs ends with it.
    _reset_base_drift_empty_repair_streak(plan_id)
    # 2026-11-13: the promotion carries the round's GENERATION, not
    # only the phase predicate.  A round that was overtaken leaves the
    # plan in the verification family, so the predicate alone would let
    # a late "passed" through — and "passed" is the worst direction for
    # a late fact to write in.
    _epoch = _terminal_epoch(plan_id, round_token)
    # 2026-12-01 (state-authority): the routing CAS goes through the
    # state authority — the single writer that owns the phase column,
    # the version and the phase history — so "the phase moved" and "the
    # history was recorded" land in one transaction.  It carries the
    # round's generation, so a round that was overtaken cannot promote
    # the plan.  A refusal is not an error: the write is best-effort.
    _cas_verification_phase(
        plan_id,
        ("verification_running",),
        "completed",
        epoch=_epoch,
    )
    # 2026-11-13: the promotion carries the round's generation, so a
    # round that was overtaken does not promote the plan.  The PlanState
    # carries it, so the write is checked against the row inside the
    # transaction that performs it.
    _previous_epoch = getattr(ps, "executor_epoch", None)
    try:
        ps.executor_epoch = _epoch
        try:
            # 2026-11-14 (architecture decision point 1): the finishing gate —
            # the ONE decision point of the whole flow.  A plan that declares a
            # requirement book does NOT get ``completed`` here: it enters
            # ``post_processing`` and the finishing stage owns its terminal exit
            # (it is what closes the plan, and it closes it only when it is
            # really done).  A plan that declares nothing walks the old path,
            # line for line.
            #
            # 2026-12-01: ``plan_dir`` is resolved at the TOP of this function
            # (the base-alignment gate needs it before the routing CAS), so it
            # is not resolved again here — and the answer to "does this plan
            # have a finishing stage" was computed there too.
            if has_finishing_stage:
                try:
                    ps.transition_to(POST_PROCESSING)
                except ValueError:
                    ps.force_set_phase(POST_PROCESSING)
                # 2026-11-23: announce the phase change so the card stops saying
                # 「🔄 验证中」 for the whole finishing stage.  The event is
                # published HERE and not inside ``plan_state._transition_to`` on
                # purpose: the generic path would fire an event for EVERY phase
                # change in the system.
                #
                # The publish is best-effort — a broken notifier must never break
                # the finishing stage.
                try:
                    from notifications.state_events import (
                        KIND_PLAN_PHASE_CHANGED,
                        publish_safe,
                    )
                    publish_safe(
                        KIND_PLAN_PHASE_CHANGED,
                        plan_id,
                        phase=POST_PROCESSING,
                        previous_phase="verification_running",
                    )
                except Exception:  # noqa: BLE001 — a notification failure is not a stage failure
                    _server.logger.warning(
                        "[postprocess] plan=%s could not publish the phase change "
                        "to %s", plan_id, POST_PROCESSING, exc_info=True,
                    )
                _server.logger.info(
                    "[postprocess] plan=%s enters the finishing stage (phase=%s)",
                    plan_id, POST_PROCESSING,
                )
                # 2026-12-13 (eighth review round): the gate's own failure
                # seam.  The stage's thread can die before it takes the plan
                # over (a lazy import that failed, a requirement book that
                # cannot be loaded), and then the plan would stay parked at
                # ``post_processing`` with nothing running behind it — a dead
                # end every retry and the resume route refuse.  So the phase
                # goes back to the terminal state the round earned: the
                # verification PASSED, and the finishing stage is optional —
                # a plan whose book was written later can be started through
                # the operator's own route.
                _start_postprocess(
                    plan_id,
                    on_failure=_postprocess_gate_give_back(plan_id),
                )
                # The finishing stage owns the terminal exit from here —
                # the round is over, and it is NOT a hand-off: the stage
                # is a stage of its own and it does not use the round's
                # services.
                return False
            ps.transition_to("completed")
        except ValueError:
            ps.force_set_phase("completed")
    except Exception as exc:  # noqa: BLE001 — a refused write is not a crash
        _server.logger.warning(
            "[verification_terminal] the round could not promote the plan "
            "to 'completed' plan=%s round=%s (%s)",
            plan_id, round_token, exc,
        )
    finally:
        # The generation belongs to THIS write only.  The PlanState is
        # shared with the rest of the loop, and a generation left on it
        # would silently guard the writes that follow.
        ps.executor_epoch = _previous_epoch
    _server._record_verification_terminal(
        plan_id, "passed", None, round_token=round_token,
    )
    # 2026-12-24: the phase and the row are two writes by two writers,
    # and the row write above can be REFUSED (a round that was written
    # off, a generation that was superseded, a shutdown that interrupted
    # the round).  A refused row write with a landed phase write leaves
    # the plan at ``completed`` and its row still saying ``running`` --
    # the shape the startup recovery then mistakes for a crashed round.
    # The settle closes that gap.
    _settle_verification_row_for_completed_phase(
        plan_id, source="_handle_passed_round",
    )
    print(f"[Auto-Verification] Round {round_num}: PASSED")
    return False


def _record_verification_terminal(
    plan_id: str, status: str, stop_reason: Optional[str],
    *, chain_ending: Optional[bool] = None,
    round_token: Optional[str] = None,
    phase_target: Optional[str] = None,
    publish_closed: bool = True,
) -> None:
    """2026-09-11 plan v14: module-level wrapper that updates the
    in-memory ``_verification_state[plan_id]`` AND delegates to
    ``_persist_verification_terminal`` to advance SQLite state.

    Replaces the in-loop ``_record_terminal`` closure so unit tests
    can patch it without re-implementing closure logic. The closure
    in ``_run_auto_verification_loop`` is now a thin wrapper that
    calls this with the bound ``plan_id``.

    Side effects (observable for tests):
      * ``_verification_state[plan_id].verification_status = status``
      * ``_verification_state[plan_id].stop_reason = stop_reason``
      * ``_verification_state[plan_id].ended_at`` set to now
      * SQLite ``plan_verification`` + ``plan_routing`` advanced
        (via ``_persist_verification_terminal``)

    2026-10-23 (accident B): ``chain_ending`` is forwarded verbatim to
    ``_persist_verification_terminal``.  A mid-loop caller (the loop is
    still working and the executor subprocess is still in-flight) passes
    ``False`` — the verdict is recorded, the chain is NOT closed.
    ``None`` (the default) leaves the decision to the status-based rule
    in ``_persist_verification_terminal``.

    2026-11-01: ``round_token`` names the round this verdict belongs
    to, and it is forwarded verbatim to ``_persist_verification_terminal``.
    When that round was declared dead, the write is REFUSED — and the
    refusal happens HERE, before the in-memory state is touched: the
    in-memory ``_verification_state[plan_id]`` is the PLAN's state, and
    a dead round must not stamp its verdict onto it either.
    """
    if _round_is_invalidated(plan_id, round_token):
        _server.logger.warning(
            "[verification_terminal] REFUSED plan=%s status=%s "
            "stop_reason=%s round=%s — the round was declared dead; its "
            "verdict is not the plan's to accept",
            plan_id, status, stop_reason, round_token,
        )
        return

    # 2026-11-13 (VP-027): the server went down under this round.  The
    # refusal happens HERE, before the in-memory state is touched: the
    # in-memory ``_verification_state[plan_id]`` is the PLAN's state,
    # and an interrupted round has no verdict to stamp onto it.
    if _refuse_shutdown_interrupted_terminal(plan_id, status):
        return

    v_state = _server._legacy_round_record(plan_id)
    if v_state:
        v_state["verification_status"] = status
        v_state["stop_reason"] = stop_reason
        v_state["updated_at"] = datetime.now().isoformat()
        v_state["ended_at"] = v_state["updated_at"]

    _server._persist_verification_terminal(
        plan_id, status, stop_reason or "", chain_ending=chain_ending,
        round_token=round_token,
        phase_target=phase_target,
        publish_closed=publish_closed,
    )


#: The verification statuses that END a round.  A row in one of them is
#: a finished round: it carries a verdict, and nothing more is owed.
#:
#: 2026-12-24: the same three words the repository's own
#: ``_TERMINAL_VERIFICATION_STATUSES`` names
#: (``state_machine.repositories.verification_repository``), which is
#: the owner of the closed vocabulary.  They are mirrored here rather
#: than imported at module scope to keep the import graph unchanged; a
#: unit test pins the two equal so the copy cannot drift.
_VERIFICATION_TERMINAL_STATUSES = frozenset({"passed", "failed", "loop_stopped"})


def _credible_verdict_from_row(row: Mapping) -> Optional[str]:
    """The verdict the row already carries, when it carries a credible one.

    A row that is not terminal can still hold the envelope of a verdict
    that was written and whose column write was lost — that is the shape
    ``repair_stale_terminal_state`` exists for.  When the envelope says
    which writer wrote it (``recorded_by ==
    "_persist_verification_terminal"``), the verdict in it is the round's
    own, and it is reported as it is instead of being overwritten with a
    guess.

    ``None`` when the row carries no credible verdict: the caller then
    falls back to the plan-level answer.
    """
    if not isinstance(row, Mapping):
        return None
    results = row.get("results")
    if not isinstance(results, Mapping):
        return None
    if results.get("recorded_by") != "_persist_verification_terminal":
        # An envelope nobody wrote through the terminal writer is not a
        # verdict this helper may report.
        return None
    status = results.get("status")
    if status in _VERIFICATION_TERMINAL_STATUSES:
        return status
    return None


def _settle_verification_row_for_completed_phase(
    plan_id: str, *, source: str,
) -> Optional[str]:
    """A plan that says ``completed`` must not leave its verification row running.

    2026-12-24 (the terminal-state incident).  The plan's phase and the
    ``plan_verification`` row are written by DIFFERENT writers, on
    DIFFERENT moments, and nothing made them agree:

    * the finishing stage's give-back
      (:func:`_give_back_postprocess_phase`) moves the phase to
      ``completed`` and writes NOTHING to the row;
    * the post-loop fallback
      (:func:`_settle_phase_after_verification_loop`) does the same;
    * the terminal write (:func:`_persist_verification_terminal`) writes
      the row in step 1 and the phase in step 3 — and step 1 is
      best-effort, so a failed row write still leaves the phase at
      ``completed``.

    So a plan could end up at ``completed`` with a row that still says
    ``running``.  That row is what the startup recovery reads, so the
    next boot requeued the plan and the scheduler ran another
    verification round on a plan that was already merged.

    This helper closes that gap: when the plan's phase says
    ``completed`` and the row is still open (``running`` / ``pending`` /
    ``not_started``), the row is settled to a terminal verdict.

    Three rules:

    * **The phase is the gate.**  A plan whose verification is really
      running is NOT at ``completed`` — it is at ``verification_running``
      or ``verification_repairing`` — so a round that owns the plan is
      never stamped over.  The phase is read FRESH, right before the
      write, so a plan that was reopened in the meantime is left alone.
    * **The verdict is the plan's own.**  A row that already carries a
      credible verdict keeps it; otherwise the answer is ``passed`` —
      the plan reached ``completed``, which is what a passed round
      earns.  (``failed`` is never invented: a plan that failed is at
      the ``failed`` phase, not at ``completed``.)
    * **The write is idempotent and narrow.**  A row that is already
      terminal is left exactly as it is, and only
      ``verification_status`` is written — the round's results envelope,
      its verdicts and its stop reason are NOT touched.

    The write goes through the repository
    (:meth:`VerificationRepository.set_state`), never through raw SQL:
    the repository owns the closed status vocabulary and the
    transaction.

    Returns:
        The status written, or ``None`` when nothing was written (no
        row, an already-terminal row, a phase that is not
        ``completed``, or a write that failed).
    """
    try:
        plan_dir = _server._plan_dir(plan_id)
    except Exception:  # noqa: BLE001 — a bad plan id names no round
        return None
    phase = _plan_current_phase(plan_dir)
    if phase != "completed":
        # The plan is not a finished plan (or its phase cannot be read):
        # there is nothing to settle, and the row belongs to whoever owns
        # the plan's work.
        return None
    status: Optional[str] = None
    verdict: Optional[str] = None
    try:
        from state_machine.db.connection import open as _open_db
        from state_machine.db.schema import migrate as _migrate
        from state_machine.repositories.verification_repository import (
            VerificationRepository as _VerifRepo,
        )

        conn = _open_db(_server._state_db_path())
        try:
            _migrate(conn)
            repo = _VerifRepo(conn)
            row = repo.current(plan_id)
            if row is None:
                # No row: the plan never had a verification round of its
                # own.  Inventing one would write a round nobody chose.
                return None
            status = row.get("verification_status")
            if status in _VERIFICATION_TERMINAL_STATUSES:
                # Already settled: the idempotent answer.
                return None
            verdict = _credible_verdict_from_row(row) or "passed"
            repo.set_state(plan_id, status=verdict)
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001 — a closed handle is not a failure
                pass
    except Exception:
        _server.logger.exception(
            "[verification_terminal] the completed plan's verification row "
            "could not be settled plan=%s source=%s", plan_id, source,
        )
        return None
    _server.logger.warning(
        "[verification_terminal] plan=%s phase=completed but the "
        "verification row still said %s — settled it to %s (source=%s)",
        plan_id, status, verdict, source,
    )
    return verdict


#: 2026-11-10: the round-verdict vocabulary, and the spellings that
#: mean one of its words.
#:
#: The orchestrator names its own failure verdict ``verification_failed``
#: (see ``backend/verification/orchestrator.py``), and the auto-loop
#: forwards that status verbatim — ``status = result.get("status",
#: "failed")`` — so the recorder was handed a spelling it did not know.
#: The recorder's guard accepted exactly three spellings
#: (``passed`` / ``failed`` / ``loop_stopped``) and returned SILENTLY
#: for anything else, so the round's verdict was dropped with no log
#: line and no write: the row kept the ``running`` value stamped at
#: round start, and every "failed -> dispatch the repairs" round left
#: the plan looking like it was still verifying.
#:
#: The alias maps the orchestrator's spelling onto the one the column
#: already speaks.  It is a table rather than an ``if`` so that the next
#: vocabulary drift is one entry, and so the accepted spellings stay
#: readable in one place.
_ROUND_VERDICT_STATUS_ALIASES = {"verification_failed": "failed"}


def _record_round_verdict_persist(
    plan_id: str,
    round_token: Any,
    status: str,
    stop_reason: Optional[str],
    result: Optional[dict],
    *,
    epoch: Optional[int] = None,
) -> None:
    """Write the round's verdict to ``plan_verification`` and nothing else.

    Module-level (2026-11-10) so the write can be exercised on its own.
    The auto-loop's closure binds ``plan_id`` and ``round_token``, and a
    recorder that can only be reached through the loop cannot be told
    apart from one that never runs.

    Distinct from :func:`_persist_verification_terminal`, which
    additionally advances the plan-level state machine and fires
    ``plan_closed``.  This is the half a REPAIR round needs: the round
    is over and has a verdict, but the plan is not finished — an
    executor is about to run the repairs and another round will follow.
    Firing the terminal path there would publish ``plan_closed`` and
    evict the notifier's in-memory plan state for a plan that is still
    very much running.

    The status is NORMALISED first (see
    :data:`_ROUND_VERDICT_STATUS_ALIASES`): the orchestrator names its
    failure verdict ``verification_failed`` and the column speaks
    ``failed``.  Without the alias the write was dropped, and the round
    left the plan behind.

    Four kinds of status are refused rather than written:

    * ``running`` — a live round's status, not a verdict.  Silent: it
      is not an anomaly.
    * anything else that is not a known verdict — a spelling nobody can
      read.  Loud: a WARNING naming the plan, the status and the round,
      because a typo must not look like a spelling nobody ever
      produced.
    * a round that was declared dead — ``plan_verification`` is the
      PLAN's column, and a round the watchdog wrote off does not get to
      speak for the plan.
    * a round whose GENERATION has been superseded — the round was
      overtaken while it was working, so its verdict is a fact from a
      generation that no longer owns the plan.  This one is decided by
      the DATABASE, inside the transaction that performs the write, and
      it leaves exactly one audit row behind (``STALE_EPOCH``).

    2026-11-26 (VP-014): the generation travels with the write.  The
    round's own token says which generation the round belongs to (see
    :func:`_terminal_epoch`), and the repository compares it with the
    row inside the transaction that performs the write.  The file
    marker stays an early exit — a round somebody declared dead does
    not get to be asked — but it is no longer the decider: every write
    that would otherwise land is decided by the database.

    A round whose generation cannot be resolved is an UNGUARDED write:
    it lands, and the log says so.  It must never be mistaken for a
    guarded one.

    Best-effort, like every other state write here: a failed write
    must not abort a repair round that is otherwise ready to run.  The
    READ path has no fallback for a write that did not land: the
    snapshot reports the ``plan_verification`` row and nothing else, so
    a missed verdict shows up as that row still saying "running".  The
    divergence detector (``plan_status.find_divergences``) reports that
    shape — ``stale_running_verification_during_execution`` — and the
    card header ranks a live execution above a stale running verdict.
    """
    if status == "running":
        # A live round's status, not a verdict.  Nothing to persist and
        # nothing to say about it.
        return

    normalized_status = _ROUND_VERDICT_STATUS_ALIASES.get(status, status)
    if normalized_status not in {"passed", "failed", "loop_stopped"}:
        _server.logger.warning(
            "[verification_terminal] unknown round verdict plan=%s "
            "status=%s round=%s stop_reason=%s",
            plan_id, status, round_token, stop_reason,
        )
        return

    if _round_is_invalidated(plan_id, round_token):
        _server.logger.warning(
            "[verification_terminal] REFUSED plan=%s status=%s "
            "stop_reason=%s round=%s — the round was declared dead; "
            "its verdict is not the plan's to accept",
            plan_id, status, stop_reason, round_token,
        )
        return

    # 2026-11-13 (VP-027): the server went down under this round.  This
    # writer records the ROUND's verdict, so a round the shutdown
    # interrupted must not leave a failure behind either — the plan
    # goes back to the queue instead.
    if _refuse_shutdown_interrupted_terminal(plan_id, normalized_status):
        return

    # The generation this verdict belongs to: the round's own token says
    # which one it is, and the writer that was handed a generation says
    # so directly.
    round_epoch = _terminal_epoch(plan_id, round_token, epoch)
    if round_epoch is None:
        _server.logger.info(
            "[verification_terminal] the round verdict is an UNGUARDED "
            "write plan=%s round=%s — no generation could be resolved, so "
            "nothing could compare it with the row",
            plan_id, round_token,
        )
    try:
        from state_machine.db.connection import open as _open_db
        from state_machine.db.schema import migrate as _migrate
        from state_machine.repositories.verification_repository import (
            VerificationRepository as _VerifRepo,
        )

        conn = _open_db(_server._state_db_path())
        try:
            _migrate(conn)
            # The generation travels with the write: the repository
            # compares it with the row inside the transaction that
            # performs the write, and refuses the verdict when the round
            # has been overtaken.
            written = _VerifRepo(conn, epoch=round_epoch).complete_round(
                plan_id,
                {
                    "status": normalized_status,
                    "stop_reason": stop_reason,
                    "recorded_by": "_record_round_verdict",
                    "results": (result or {}).get("results"),
                },
                status=normalized_status,
                stop_reason=stop_reason,
                # The round is over; the plan is not. Announcing a
                # terminal here would tell every subscriber the plan
                # is closed seconds before an executor starts on it.
                publish_closed=False,
            )
        finally:
            conn.close()
        if written is False:
            _server.logger.warning(
                "[verification_terminal] REFUSED plan=%s status=%s "
                "stop_reason=%s round=%s generation=%s — the round's "
                "generation is no longer the current one; the verdict was "
                "discarded",
                plan_id, normalized_status, stop_reason, round_token,
                round_epoch,
            )
            return
        _server.logger.info(
            "[verification_terminal] round verdict recorded plan=%s "
            "status=%s stop_reason=%s (repair path)",
            plan_id, normalized_status, stop_reason,
        )
    except Exception:
        _server.logger.exception(
            "[verification_terminal] round verdict write failed plan=%s "
            "status=%s", plan_id, status,
        )


# ---------------------------------------------------------------------------
# Per-tree verification results (2026-11-24, task 20)
# ---------------------------------------------------------------------------
def _tree_state(project_dir: Optional[Path]) -> Tuple[str, str, bool]:
    """这一轮验证跑在哪棵树上。

    拿不到指纹 → ``unknown``：绑不上树的结论照样要落，只是它说���清自己是在
    哪棵树上得出的 —— 假装它绑上了更糟。
    """
    if project_dir is None:
        return ("unknown", "", False)
    try:
        from verification.tree_fingerprint import capture_tree_fingerprint
    except ImportError:  # pragma: no cover - 两条路径等价
        from backend.verification.tree_fingerprint import (  # type: ignore
            capture_tree_fingerprint,
        )
    try:
        captured = capture_tree_fingerprint(Path(project_dir))
    except Exception:  # noqa: BLE001 - 指纹拿不到不能吃掉一整轮验证
        return ("unknown", "", False)
    return (
        str(captured["tree_fingerprint"]),
        str(captured["head_commit"]),
        not bool(captured["dirty"]),
    )


def _record_round_tree_results(
    plan_id: str,
    round_no: int,
    project_dir: Optional[Path],
    results: List[Dict[str, Any]],
) -> None:
    """这一轮每个验证点的结论，按树指纹追加到 ``plan_verification_result``。

    **只追加。** 旧行永远不动 —— 「这棵树过了吗」由这棵树的那几行回答，而不是
    由「最后一行」回答（后者会把一次失败抹掉）。

    写不进去只记一条日志，不抛：一次写失败不能把一整轮验证带下去 —— 验证本身
    已经跑完了，读侧的对账会报出差异。

    Module-level, like :func:`_record_round_verdict_persist`: a recorder that
    can only be reached through the loop cannot be told apart from one that
    never runs.
    """
    if not results:
        return
    try:
        from verification_persistence import (
            append_verification_result,
            normalize_result_verdict,
        )
    except ImportError:  # pragma: no cover - 两条路径等价
        from backend.verification_persistence import (  # type: ignore
            append_verification_result,
            normalize_result_verdict,
        )

    tree_fingerprint, base_commit, clean = _tree_state(project_dir)

    for entry in results:
        if not isinstance(entry, dict):
            continue
        vp_id = str(entry.get("id") or entry.get("vp_id") or "")
        if not vp_id:
            continue
        try:
            verdict = normalize_result_verdict(entry.get("status"))
        except ValueError:
            # 认不出来的结论写法 → 「不知道」。不是「通过」：一次没有被证明的
            # 结论不能当成过了。日志说清它是什么。
            verdict = "unknown"
            _server.logger.warning(
                "[verification_result] unknown verdict status plan=%s "
                "vp=%s status=%r — recorded as 'unknown'",
                plan_id, vp_id, entry.get("status"),
            )
        try:
            append_verification_result(
                plan_id=plan_id,
                vp_id=vp_id,
                tree_fingerprint=tree_fingerprint,
                verdict=verdict,
                round_no=round_no,
                base_main_commit=base_commit,
                clean=clean,
                source="verification_loop",
            )
        except Exception:  # noqa: BLE001 - 写结果失败不影响这一轮
            _server.logger.exception(
                "[verification_result] the result row was not written "
                "plan=%s vp=%s round=%s",
                plan_id, vp_id, round_no,
            )


# ---------------------------------------------------------------------------
# The verification-round lease (2026-10-25)
# ---------------------------------------------------------------------------
#
# One plan, one verification round.
#
# The 2026-10-24 acceptance round of the parked plan ran THREE
# overlapping rounds (21:18, 21:42, 21:45).  The 21:42 round emitted no
# ``services_ensured`` event at all and finished its nine ``api_test``
# VPs between 21:53:05 and 21:53:21 — while the 21:45 round's own
# ``services_ensured`` only completed at 21:54:08.  So one round's VPs
# ran against a service that had not been brought up yet, reading a
# fixture another round was rewriting underneath them: two rounds, two
# views of the same plan, and no single authority over either the
# fixture or ``state.db``.  That is why the progress view could not be
# trusted — "the interrupted task is still ``in_progress`` and its two
# downstream tasks are still ``pending``" is only a fact when exactly
# one round is writing.
#
# The lease is that authority.  It is a FILE, not a lock inside one
# process, because the rounds that overlap are not necessarily threads
# of one process: two backend instances (or a backend and a CLI run)
# can drive the same plan.
#
#   * the lock is created with ``O_CREAT | O_EXCL`` — the creation
#     itself is the atomic step, so two runs racing for the same plan
#     cannot both believe they won;
#   * the file records the holder's ``pid``, ``started_at`` and
#     ``heartbeat``, so a reader can tell a live holder from a corpse;
#   * a run that cannot take the lease waits a BOUNDED number of
#     seconds and then ends explicitly, with the reason
#     ``round_already_running``, without dispatching a single VP;
#   * the holder releases the lease in a ``finally``, so every exit
#     path (passed, failed, cancelled, crash) gives the plan back;
#   * a lock whose recorded pid is dead is STALE: it is broken (with a
#     log line) rather than waited on, so a killed round does not lock
#     its plan out forever.

#: The lease file's name inside the plan directory.  It is part of the
#: plan's on-disk contract: an operator who sees it knows a round owns
#: the plan, and — after checking the pid inside it — may delete it to
#: unblock a plan whose round died without releasing.
_VERIFICATION_ROUND_LOCK_FILENAME = "verification_round.lock"

#: How long a run waits for the lease before it gives up.  Bounded on
#: purpose: the alternative — waiting forever — turns a lost round into
#: a hung one, and a hung round holds the plan just as badly.
_VERIFICATION_ROUND_LEASE_WAIT_SECONDS = 30.0

#: How often the waiter re-reads the lock file while it waits.
_VERIFICATION_ROUND_LEASE_POLL_SECONDS = 0.5

#: How often the holder refreshes the recorded heartbeat.
_VERIFICATION_ROUND_LEASE_HEARTBEAT_SECONDS = 10.0

#: A lock file that carries no readable pid — what a holder killed
#: between the ``O_EXCL`` create and the write leaves behind — is only
#: broken once it is this old.  Before that, the holder may simply not
#: have written its record yet.
_VERIFICATION_ROUND_LEASE_UNREADABLE_AFTER_SECONDS = 60.0


def _verification_round_lock_path(plan_dir: Path) -> Path:
    """The path of the plan's verification-round lease file."""
    return Path(plan_dir) / _VERIFICATION_ROUND_LOCK_FILENAME


def _pid_is_alive(pid: int) -> bool:
    """Whether ``pid`` names a process that still exists.

    ``os.kill(pid, 0)`` is the cheapest question there is: it raises
    ``ProcessLookupError`` for a pid the OS has already handed back and
    succeeds for a live one.  ``PermissionError`` means the process
    exists but belongs to somebody else — alive, as far as the lease is
    concerned.
    """
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


def _read_verification_round_lock(path: Path) -> Optional[Dict[str, Any]]:
    """Read the lock file, or ``None`` when it carries no usable record.

    ``None`` covers three cases that mean the same thing to the caller:
    the file is unreadable, it is not JSON, or it is JSON that is not an
    object.  The difference between "absent" and "unusable" matters to
    :func:`_stale_lock_reason`, which is why the caller checks the
    file's existence separately.
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _stale_lock_reason(
    path: Path, holder: Optional[Dict[str, Any]],
) -> Optional[str]:
    """Why the lock at ``path`` is provably stale — ``None`` if it is not.

    Two ways a lock can be stale:

    * the holder's pid is gone.  That process died without running its
      ``finally`` — killed, crashed, or the machine went down — and
      nothing else will ever release the lock;
    * the file carries no pid at all and is old enough that nobody can
      still be writing it.  That is what a holder killed between the
      ``O_EXCL`` create and the write leaves behind.

    A lock whose pid is alive is NOT stale, even if the pid was reused
    by an unrelated process: the lease's contract is "a live process
    holds this", and breaking a live holder's lock is the one failure
    this mechanism must not have.
    """
    if holder is None:
        try:
            age = time.time() - path.stat().st_mtime
        except OSError:
            return None
        if age >= _VERIFICATION_ROUND_LEASE_UNREADABLE_AFTER_SECONDS:
            return "unreadable_lock_older_than_%ds" % int(
                _VERIFICATION_ROUND_LEASE_UNREADABLE_AFTER_SECONDS,
            )
        return None
    raw_pid = holder.get("pid")
    try:
        holder_pid = int(raw_pid)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if holder_pid <= 0:
        return None
    if not _pid_is_alive(holder_pid):
        return "holder_pid_%d_is_dead" % holder_pid
    return None


class _VerificationRoundLease:
    """The exclusive, plan-level lease ONE verification round holds.

    The object is the holder's side of the contract:

    * :meth:`heartbeat` refreshes the recorded liveness stamp;
    * :meth:`release` gives the plan back — and it gives it back ONLY
      if this object still owns the file, so a holder that was already
      displaced never deletes the new holder's lock.
    """

    __slots__ = (
        "plan_dir", "path", "token", "pid", "started_at",
        "_released", "_stop", "_thread",
    )

    def __init__(
        self,
        plan_dir: Path,
        path: Path,
        token: str,
        pid: int,
        started_at: str,
    ) -> None:
        self.plan_dir = Path(plan_dir)
        self.path = Path(path)
        self.token = token
        self.pid = pid
        self.started_at = started_at
        self._released = False
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # -- the record on disk --------------------------------------------
    def _record(self, heartbeat: str) -> Dict[str, Any]:
        return {
            "plan_id": self.plan_dir.name,
            "pid": self.pid,
            "started_at": self.started_at,
            "heartbeat": heartbeat,
            "token": self.token,
        }

    def holder(self) -> Dict[str, Any]:
        """What the lock file says about the holder, right now."""
        return _read_verification_round_lock(self.path) or {}

    def heartbeat(self) -> bool:
        """Refresh the recorded heartbeat.  ``False`` if the lease is gone.

        The write is in place and opens the file WITHOUT ``O_CREAT``:
        a holder that was already released must not be able to
        resurrect the lock it gave back.
        """
        if self._released:
            return False
        current = _read_verification_round_lock(self.path)
        if not current or current.get("token") != self.token:
            return False
        record = self._record(datetime.now().isoformat())
        try:
            fd = os.open(str(self.path), os.O_WRONLY | os.O_TRUNC)
        except OSError:
            return False
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(record, fh)
        except OSError:
            return False
        return True

    def start_heartbeat(
        self, interval: float = _VERIFICATION_ROUND_LEASE_HEARTBEAT_SECONDS,
    ) -> None:
        """Refresh the heartbeat in the background while the round runs."""
        if self._thread is not None:
            return

        def _beat() -> None:
            while not self._stop.wait(max(0.5, float(interval))):
                if not self.heartbeat():
                    return

        thread = threading.Thread(
            target=_beat,
            name=f"verification-round-lease-{self.plan_dir.name}",
            daemon=True,
        )
        self._thread = thread
        thread.start()

    def release(self) -> None:
        """Give the plan back to the next round.

        The heartbeat thread is stopped and joined FIRST: a heartbeat
        that ran after the unlink could recreate the file it just gave
        back, and a resurrected lock is a lock nobody owns.
        """
        self._released = True
        self._stop.set()
        thread = self._thread
        self._thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        current = _read_verification_round_lock(self.path)
        if not current or current.get("token") != self.token:
            # Somebody else's lock (or ours is already gone) — leave it.
            return
        try:
            os.unlink(str(self.path))
        except FileNotFoundError:
            pass
        except OSError as exc:
            _server.logger.warning(
                "[verification_round_lease] could not release %s: %s",
                self.path, exc,
            )


def _acquire_verification_round_lease(
    plan_dir: Path,
    *,
    wait_seconds: float = _VERIFICATION_ROUND_LEASE_WAIT_SECONDS,
    poll_seconds: float = _VERIFICATION_ROUND_LEASE_POLL_SECONDS,
    pid: Optional[int] = None,
) -> Tuple[Optional["_VerificationRoundLease"], Optional[Dict[str, Any]]]:
    """Take the plan's verification-round lease, or say why it could not.

    Returns ``(lease, conflict)``:

    * ``(lease, None)`` — the lease is held.  The caller owns it and
      MUST :meth:`_VerificationRoundLease.release` it;
    * ``(None, None)`` — the lease file could not be created at all
      (unwritable plan directory).  The round proceeds WITHOUT
      exclusivity: the lease guards against overlapping rounds, and a
      plan directory that cannot hold a lock file is a problem the
      round hits anyway.  The failure is logged at ERROR level;
    * ``(None, conflict)`` — another live round holds the plan.
      ``conflict["reason"]`` is ``"round_already_running"`` and the
      conflict carries the holder's pid / start time / heartbeat.

    The wait is bounded: a run that cannot take the lease waits at
    most ``wait_seconds`` and then returns the conflict.  It never
    waits forever — a lost round must not become a hung one.
    """
    plan_dir = Path(plan_dir)
    path = _verification_round_lock_path(plan_dir)
    owner_pid = os.getpid() if pid is None else int(pid)
    deadline = time.monotonic() + max(0.0, float(wait_seconds))

    while True:
        token = uuid.uuid4().hex
        started_at = datetime.now().isoformat()
        record = {
            "plan_id": plan_dir.name,
            "pid": owner_pid,
            "started_at": started_at,
            "heartbeat": started_at,
            "token": token,
        }
        try:
            fd = os.open(
                str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644,
            )
        except FileExistsError:
            holder = _read_verification_round_lock(path)
            stale_reason = _stale_lock_reason(path, holder)
            if stale_reason:
                _server.logger.warning(
                    "[verification_round_lease] breaking stale lock "
                    "plan=%s path=%s reason=%s",
                    plan_dir.name, path, stale_reason,
                )
                try:
                    os.unlink(str(path))
                except OSError:
                    pass
                continue
            if time.monotonic() >= deadline:
                holder = holder or {}
                return None, {
                    "reason": "round_already_running",
                    "plan_id": plan_dir.name,
                    "path": str(path),
                    "holder": holder,
                    "holder_pid": holder.get("pid"),
                    "started_at": holder.get("started_at"),
                    "heartbeat": holder.get("heartbeat"),
                }
            time.sleep(max(0.01, float(poll_seconds)))
            continue
        except OSError as exc:
            _server.logger.error(
                "[verification_round_lease] could not create %s: %s — the "
                "round proceeds without exclusivity", path, exc,
            )
            return None, None
        else:
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(record, fh)
            except OSError as exc:
                _server.logger.error(
                    "[verification_round_lease] could not write %s: %s — "
                    "the round proceeds without exclusivity", path, exc,
                )
                try:
                    os.unlink(str(path))
                except OSError:
                    pass
                return None, None
            lease = _VerificationRoundLease(
                plan_dir, path=path, token=token, pid=owner_pid,
                started_at=started_at,
            )
            lease.start_heartbeat()
            return lease, None


def _record_round_lease_refusal(
    plan_id: str, plan_dir: Path, conflict: Dict[str, Any],
) -> None:
    """Make a refused round visible WITHOUT touching the plan's verdict.

    The run that lost the race must not write a terminal verification
    state: the round that owns the plan is still running, and a
    terminal write from the loser would park the routing row underneath
    the winner — the very cross-round interference this lease exists to
    stop.  So the refusal is recorded where it cannot hurt: the server
    log and the plan's own ``execution.log`` (the same trail the
    ``services_ensured`` event is written to).
    """
    reason = str((conflict or {}).get("reason") or "round_already_running")
    holder_pid = (conflict or {}).get("holder_pid")
    _server.logger.warning(
        "[verification_round_lease] %s plan=%s holder_pid=%s — this run "
        "dispatched no VP", reason, plan_id, holder_pid,
    )
    try:
        plan_logger = _verification_event_logger(plan_dir)
        if plan_logger is not None:
            plan_logger.warning(
                "verification_round_lease",
                f"{reason} — this run dispatched no VP",
                data={
                    "reason": reason,
                    "holder_pid": holder_pid,
                    "path": (conflict or {}).get("path"),
                },
            )
    except Exception:  # noqa: BLE001 — logging must never break a round
        pass


def _record_round_instance_handover(
    orch: Any, plan_id: str, plan_dir: Path,
) -> None:
    """Write the round's own handover into the plan's log.

    A round's address can be taken over while the round is running.
    The round knows it — it looked at the instance on both sides of
    every dispatch — but a reader who only has the round's verdict
    cannot, and the verdict is what the operator reads.

    So the round writes the two snapshots down: the instance that
    served it at the start, and the one serving it now.  The event
    lands in the plan's own ``execution.log``, next to the events the
    operator already reads for this plan, because a fact that only
    lives in the round's internals is a fact the operator cannot check.

    Best-effort: a round that cannot write its record still ran.
    """
    agent = getattr(orch, "verification_agent", None)
    handover = None
    getter = getattr(agent, "round_instance_handover", None)
    if getter is not None:
        try:
            handover = getter()
        except Exception:  # noqa: BLE001 — a record must never break a round
            handover = None
    if not isinstance(handover, dict):
        return
    before = handover.get("before")
    after = handover.get("after")
    if before is None and after is None:
        # The round never reached a service that identifies itself, so
        # there is no instance to have changed hands and nothing to say.
        # "Nobody said" is an answer, and it is not the same as
        # "somebody else said".
        return
    try:
        # The event name is the agent's own, so the two cannot drift.
        # The import is late: ``verification_agent`` is a heavy module
        # and this module is imported by the server's own wiring.
        from verification_agent import ROUND_INSTANCE_HANDOVER_EVENT

        plan_logger = _verification_event_logger(plan_dir)
        if plan_logger is not None:
            plan_logger.warning(
                ROUND_INSTANCE_HANDOVER_EVENT,
                "The instance serving this round's address at the start, "
                "and the one serving it now.",
                data={
                    "before": before,
                    "after": after,
                    "round": getattr(agent, "_current_round", None),
                },
            )
    except Exception:  # noqa: BLE001 — logging must never break a round
        pass


#: 报告里「没有可用范围」的原因所在的字段。
#:
#: 值来自执行器的 ``covers_missing_reasons()``（``verification_executor``），
#: 经执行信封与报告构建链（``verification_agent`` → ``verification_report.
#: json``）走到这一轮的报告里。口径：以 ``covers_missing`` 开头，细节可读
#: （如 ``covers_missing:path_not_found:<path>``）。
COVERS_MISSING_REASONS_FIELD = "covers_missing_reasons"

#: 「没有可用范围」这件事在计划日志里的事件名。
COVERS_MISSING_EVENT = "covers_missing"


def _covers_missing_reasons_of(report: Any) -> Dict[str, str]:
    """这一轮的报告里带的「没有可用范围」的原因表（``vp_id`` → 原因）。

    形状认不出来（不是映射 / 不是字典）→ 空表（当"没有原因"）：畸形输入
    不许把一轮验证带崩。
    """
    if not isinstance(report, Mapping):
        return {}
    raw = report.get(COVERS_MISSING_REASONS_FIELD)
    if not isinstance(raw, Mapping):
        return {}
    reasons: Dict[str, str] = {}
    for vp_id, reason in raw.items():
        text = str(reason or "").strip()
        if not text:
            continue
        reasons[str(vp_id)] = text
    return reasons


def _merge_covers_missing_into_report(
    plan_dir: Path, reasons: Dict[str, str],
) -> bool:
    """把「没有可用范围」的原因并进盘上的报告，并重渲染它的 Markdown 视图。

    盘上的 ``verification_report.json`` 是**源**，``verification-report.md``
    是它的**派生视图** —— 两份由同一条写路径产出（``verification_persistence.
    update_report``）。所以原因要出现在**渲染出的**报告里，就得先在源里。

    正常路径上写报告的那一侧已经带了原因 → 这里什么都不做（既有报告逐
    字节不变）。只有在源里**没有**原因时（降级路径、上一轮留下的报告）才
    补写一次 —— 补的是这一轮刚读到的**事实**，不是猜测。

    返回值：有没有补写。
    """
    report_path = Path(plan_dir) / "verification_report.json"
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(report, dict):
        return False
    existing = report.get(COVERS_MISSING_REASONS_FIELD)
    if isinstance(existing, Mapping) and existing:
        # 源里已经带着原因了（正常路径）—— 不重复写，也不改它。
        return False
    report[COVERS_MISSING_REASONS_FIELD] = dict(reasons)
    try:
        from verification_persistence import VerificationPersistenceManager

        VerificationPersistenceManager(Path(plan_dir)).update_report(report)
    except Exception:  # noqa: BLE001 — 报告补写失败不能把一轮验证带下去
        _server.logger.exception(
            "[verification_covers_missing] the refusal reason was not "
            "written into the report plan=%s", plan_dir.name,
        )
        return False
    return True


def _record_round_covers_missing(
    plan_id: str, plan_dir: Path, report: Any,
) -> Dict[str, str]:
    """这一轮「没有可用范围」的验证点与原因 —— 写进计划侧，并传给报告面。

    2026-12-21（缺陷 3）：拒绝原因此前只落在**执行日志**里 —— 报告构建链
    无人读它，报告看上去一切正常，"这条验证点没有可用范围"这个**计划
    缺陷**在报告里查不到。

    这里是供数链路的最后一环：执行器记下原因 → 执行信封 → 报告 JSON →
    这一轮的报告 → 计划侧的执行日志 + 盘上的报告与它的 Markdown 视图。

    原因还落在**服务器日志**上：计划侧那份只有打开那个目录的人会读，
    服务器那份是运营者平时看的一条 —— 「使问题可见」指的是后者。

    Best-effort：写不进去只记一条日志，不抛 —— 一次写失败不能把一整轮
    验证带下去（那一轮照样有结论）。
    """
    reasons = _covers_missing_reasons_of(report)
    if not reasons:
        return {}
    try:
        plan_logger = _verification_event_logger(plan_dir)
        if plan_logger is not None:
            for vp_id, reason in sorted(reasons.items()):
                plan_logger.warning(
                    COVERS_MISSING_EVENT,
                    "This verification point declares no usable covers_paths "
                    "— its previous verdict was not reused.",
                    data={"vp_id": vp_id, "reason": reason},
                )
    except Exception:  # noqa: BLE001 — 记一笔失败不该带崩这一轮
        _server.logger.exception(
            "[verification_covers_missing] the refusal reason was not "
            "written into the plan log plan=%s", plan_id,
        )
    # 2026-12-21（缺陷 3 · 可见性）：计划侧的执行日志只有**打开那个目录**
    # 的人会读；服务器日志是运营者平时看的那一条。拒绝原因必须落在那里 ——
    # 否则「这条验证点没有可用范围」这条**计划缺陷**在服务器上查不到，问题
    # 就是「不可见」而不是「已记录」。
    #
    # 与计划侧那一条**同源同文**：两处写的是同一个事实（哪条验证点、什么
    # 原因），一处写坏了不影响另一处。
    for vp_id, reason in sorted(reasons.items()):
        try:
            _server.logger.warning(
                "[%s] plan=%s vp_id=%s reason=%s — the verification point "
                "declares no usable covers_paths; its previous verdict was "
                "not reused.",
                COVERS_MISSING_EVENT, plan_id, vp_id, reason,
            )
        except Exception:  # noqa: BLE001 — 记一笔失败不该带崩这一轮
            pass
    _merge_covers_missing_into_report(plan_dir, reasons)
    return reasons


def _log_refused_verification_plan(plan_id: str, exc: BaseException) -> None:
    """一条「计划因为没有范围而没落盘」的服务器日志。

    生成端对缺 ``covers_paths`` 的验证点是 fail closed 的：抛
    ``CoversPathsContractError``（原因 :data:`verification_round_scope.
    COVERS_MISSING_REASON`，逐字 ``covers_missing``），计划**不落盘**。

    那条拒绝过去只被捕获它的那条臂记下一句散文 —— 服务器日志里看不出
    **原因**，也看不出是**哪几条验证点**。这里补一条带原因与验证点 id 的
    服务器日志：同一件事（缺范围 → 拒绝落盘）在运营者平时看的那一层有一行
    可查的记录。

    只记 ``covers_missing`` 这一种原因 —— 别的异常各有各的归属，不在这里
    冒充。记不记得进去都不能把这一轮带崩。

    Args:
        plan_id: 计划 id。
        exc: 这一轮抛出的异常。
    """
    reason = getattr(exc, "reason", None)
    try:
        from verification_round_scope import COVERS_MISSING_REASON
    except Exception:  # noqa: BLE001 — 常量读不出来就不记这一条
        return
    if reason != COVERS_MISSING_REASON:
        return
    vp_ids = [str(vp_id) for vp_id in (getattr(exc, "vp_ids", None) or [])]
    try:
        _server.logger.warning(
            "[%s] plan=%s reason=%s vp_ids=%s — the verification plan was "
            "refused before it was persisted: its verification points "
            "declare no usable covers_paths.",
            COVERS_MISSING_EVENT, plan_id, reason, ",".join(vp_ids) or "-",
        )
    except Exception:  # noqa: BLE001 — 记一笔失败不该带崩这一轮
        pass


def _round_delegation_allowed(plan_dir: Any) -> bool:
    """Whether this round may run in a child process.

    The answer belongs to the routes layer — it owns the executor mode
    and the worker it starts — so it is asked for **there**, at the
    moment of the dispatch, and not remembered here.  A caller (or a
    test) that patches that answer is obeyed, because this call asks
    the patched one.
    """
    from routes import verification as routes_verification

    return bool(routes_verification._round_can_be_delegated(plan_dir))


def _open_round_phase(orch: Any, plan_id: str) -> None:
    """Open the round's phase in the **authoritative** database.

    The child runs the round against its own **copy** of the state
    database — that copy is what keeps the child's writes out of the
    parent's — so the phase the round opens lands in the copy, and the
    row everybody reads never hears of it.  The parent opens the phase
    itself, against the authoritative row, before it hands the round
    over.  Without this the plan would sit in ``verification`` while
    the round runs, and the round's own terminal write — which leaves
    ``verification_running`` — would have no legal road out of it.

    The edges are the orchestrator's own (see
    ``verification/orchestrator.py``): the round walks
    ``verification`` → ``verification_running``, and a plan coming back
    from a terminal phase is put back on ``verification`` first, since
    the terminal phases have no forward edge.

    An orchestrator with no plan state of its own (a test double) has
    no phase to open: the round is then dispatched exactly as it was.
    """
    plan_state = getattr(orch, "plan_state", None)
    if plan_state is None:
        return
    try:
        plan_state.reload()
        current = plan_state.get_current_phase()
        if current in (
            "executing", "ready", "completed", "verification_repairing",
        ):
            plan_state.transition_to("verification")
        if current in (
            "verification_passed",
            "verification_failed",
            "verification_loop_stopped",
            "completed",
            "failed",
            "stopped",
        ):
            plan_state.force_set_phase("verification")
        plan_state.transition_to("verification_running")
    except Exception:
        _server.logger.exception(
            "[verification_loop] could not open the round's phase plan=%s; "
            "the round is not dispatched",
            plan_id,
        )
        raise


def _dispatch_round_in_child(
    plan_id: str,
    plan_dir: Path,
    orch: Any,
    round_number: int,
    *,
    resume: bool,
    force: bool,
    project_dir: Optional[Path],
    tool_type: Optional[str],
    round_token: str,
    runner: Optional[str] = None,
    round_instance: int = 0,
    continue_instance: bool = False,
) -> Any:
    """Run the round in a **child process** and wait for its exit fact.

    The round's *measurement* is the child's work; the *judgment* — does
    the plan repair, does it run again — is the parent's.  So this hands
    the round over, waits for the child's own exit status (the fact),
    and returns the report the child measured.

    A child the operator stopped is **interrupted**, not failed: the
    round never concluded, and a round that never concluded must not be
    written off as a failure.  That is what ``VerificationCancelled``
    says, and the chain already knows it — it ends the round without a
    terminal record.

    ``runner`` names the runner the child drives the round with.  It is
    ``None`` in production — the child's own round runner — and it is
    the seam that lets the delegated path be driven with a REAL child
    process whose round says exactly what the test needs it to say (see
    :func:`verification_worker.resolve_runner`'s
    ``"package.module:callable"`` shape).
    """
    from routes import verification as routes_verification

    token = _round_token_of(round_token)
    epoch = _terminal_epoch(plan_id, token)
    # The phase is opened by the PARENT: the child's own writes land in
    # its copy of the state database, not in the row everybody reads.
    _open_round_phase(orch, plan_id)
    outcome = routes_verification.run_verification_round_in_child(
        plan_id,
        plan_dir,
        project_dir,
        round_number=round_number,
        tool_type=tool_type,
        force=force,
        resumed=resume,
        token=token,
        epoch=epoch,
        runner=runner,
        round_instance=round_instance,
        continue_instance=continue_instance,
    ) or {}
    status = str(outcome.get("status") or "")
    exit_code = outcome.get("exit_code")
    if status == "round_invalidated":
        # 2026-12-30: the round was written off before it could start.
        # The mark (see :mod:`zombie_rounds`) already says how this round
        # ends, and it also refuses any ending that would replace it —
        # so the chain's job here is to stop, not to judge.  This is the
        # same shape as an interrupted round: the round ended without
        # measuring anything, and a round that measured nothing gets no
        # verdict written for it.
        raise VerificationCancelled(
            f"the verification round of plan {plan_id} was written off "
            f"before it could start (round token {token})"
        )
    if status == "interrupted":
        # 2026-11-20 (VP-013): the operator stopped the plan while the
        # round was running.  The round was interrupted — it is not a
        # failed round, and it must not be recorded as one.
        raise VerificationCancelled(
            f"the verification round of plan {plan_id} was interrupted by "
            f"the operator stop (worker exit code {exit_code})"
        )
    if status == "interrupted_by_shutdown":
        # 2026-12-23: the SERVER's own shutdown killed the worker.  The
        # round was interrupted, not crashed — it said nothing about the
        # product, and the crash verdict below would be a terminal
        # answer about a round that was merely put down.  The typed
        # signal is its own type so the layers above can tell the
        # server's shutdown from the operator's stop; both are
        # ``VerificationCancelled``, so every arm that already knows
        # what an interruption means keeps meaning it.
        raise VerificationInterruptedByShutdown(
            plan_id,
            f"the verification round of plan {plan_id} was interrupted by "
            f"the server's shutdown (worker exit code {exit_code})",
        )
    if status == "quota_exhausted":
        # 2026-12-12: the child stopped because the provider chain ran
        # out of budget.  The typed signal has to CROSS the process
        # boundary as itself — the child cannot raise an exception in
        # the parent, so it says so with its exit code and its fact,
        # and the parent rebuilds the signal here.
        #
        # Without this the child's exit was read as "failed", the
        # ``RuntimeError`` below was raised, and the ``isinstance``
        # arms that park the round never matched: a five-hour quota
        # window read as a crashed round.
        #
        # The readings come across with it.  They are the part of the
        # answer that says WHICH provider was dry; a parent that
        # rebuilt the verdict without them would park the round with
        # the evidence dropped — and the park line would say "the chain
        # ran dry" with nothing behind it.
        _quota = outcome.get("quota_exhaustion") or {}
        raise QuotaWaitExhausted(
            providers=list(_quota.get("providers") or []),
            waited_sec=float(_quota.get("waited_sec") or 0.0),
            kind=str(_quota.get("wait_kind") or "") or None,
            wait_sec=float(_quota.get("wait_sec") or 0.0),
            readings=list(_quota.get("readings") or []),
        )
    if status == "failed":
        raise RuntimeError(
            f"the verification round of plan {plan_id} failed: the worker "
            f"exited with {exit_code}"
        )
    report = outcome.get("report")
    if report is None:
        raise RuntimeError(
            f"the verification round of plan {plan_id} measured nothing: "
            f"status={status!r} exit_code={exit_code!r}"
        )
    return report


def _dispatch_verification_round(
    plan_id: str,
    plan_dir: Path,
    orch: Any,
    round_number: int,
    *,
    resume: bool,
    force: bool = False,
    wait_seconds: float = _VERIFICATION_ROUND_LEASE_WAIT_SECONDS,
    project_dir: Optional[Path] = None,
    tool_type: Optional[str] = None,
    round_token: str = "",
    continue_instance: bool = False,
    max_rounds: int = 0,
    init_round: bool = False,
) -> Tuple[Optional[Any], Optional[Dict[str, Any]]]:
    """Run ONE verification round while holding the plan's round lease.

    Returns ``(report, conflict)``:

    * ``(report, None)`` — the round was dispatched; ``report`` is the
      orchestrator's round report;
    * ``(None, conflict)`` — another live round owns this plan.
      ``conflict["reason"]`` is ``"round_already_running"`` and **no VP
      was dispatched**: the orchestrator was never called.

    A round the **preflight** refuses is the third answer: it comes back
    as ``(report, None)`` too, with the preflight's own BLOCKED report.
    The report is the round's report — the existing structure, unchanged
    — and the caller judges it the way it judges every other blocked
    round.  What the refusal does **not** do is spend a round number or
    start a worker: the round never began, so it never measured
    anything.

    2026-11-20 (VP-013): the round is **delegated** — it runs in a child
    process — and only the round is delegated.  The chain (the judgment,
    the repair, the next round) stays in this process, because the
    repair execution is the parent's work and a child that judged its
    own round would have to be the chain as well.

    A round that cannot be delegated keeps the in-process round: a plan
    with no verification plan of its own has no round to hand over, and
    a pytest session runs its rounds in-process so its fixtures stay
    fixtures.

    The lease is taken around the dispatch only — the VPs run inside
    ``start_verification_cycle`` — and it is given back in a
    ``finally``, so a round that raises still returns the plan to the
    next one.

    ``wait_seconds`` is how long the run waits for the lease before it
    gives up.  It is a parameter so a caller (and a test) can ask for
    the refusal without waiting out the production window.

    ``continue_instance`` says whether this round **continues** an
    interrupted one.  It is the answer to "is this the same round as the
    one that was cut short?" — and it is the answer that decides whether
    the round keeps the instance it already had (so the conclusions it
    reached before the interruption stay **its own**) or takes a fresh
    one.  It is NOT ``round_num > 1``: a brand new round 2 is a brand new
    round, whatever its number says.

    """
    lease, conflict = _acquire_verification_round_lease(
        plan_dir, wait_seconds=wait_seconds,
    )
    if conflict is not None:
        return None, conflict
    # 这一轮的**轮次实例** —— 它就是这一轮的身份。轮次号会被重置归零，
    # 所以它不能当身份：这里发下来的实例号才是「本轮」与「上一轮」的
    # 分界（轮次作用域记录、裁决的归属、复用判据的来源都按它说）。
    #
    # 发号在**拿到租约之后**：一个被租约拒绝的轮次没有跑过，不该在盘上
    # 留下一个实例 —— 那个实例会变成下一轮的「上一轮」，而它一条结论都没有，
    # 于是真正跑过的那一轮被跳过（复用判据读到空桶）。
    try:
        from verification_round_scope import allocate_round_instance

        round_instance = allocate_round_instance(
            plan_dir, round_number, resume=continue_instance,
        )
    except Exception:  # noqa: BLE001 — 发不出实例号不是致命的
        _server.logger.warning(
            "[verification_loop] the round instance could not be allocated "
            "(plan=%s, round=%s) — the round runs without an instance",
            plan_id, round_number,
        )
        round_instance = 0

    # 2026-12-28（P7）：**轮首预检前移到 loop 的决策点**。
    #
    # 预检原来跑在 worker 里面（验证执行器的轮首），那时候轮次号已经写了、
    # worker 已经起了、"本轮开始"的事实也已经发出去了 —— 预检拒绝的一轮照样
    # 留下了一轮次号、一个 worker 和一条事实，而它一条验证点都没跑。
    #
    # 现在预检在**租约之后**、**轮次号之前**跑：被拒绝的一轮不写轮次号、
    # 不起 worker、不发 round_started。
    #
    # 租约仍然先于预检：两个轮次同时做预检（一个合 base、一个写修复任务）
    # 正是 2026-10-24 那次事故的形状。
    #
    # 预检与轮次号都在 ``try`` 里面：这个 ``try`` 的 ``finally`` 归还租约 ——
    # 被预检拒绝的一轮也持有过租约，它必须把计划还回去。
    try:
        blocked = _run_round_preflight(
            orch, plan_dir, round_instance, round_number,
        )
        if blocked is not None:
            # 预检拒绝的这一轮**没有开始**：没有轮次号、没有 worker、没有事实。
            # 报告是预检写的那一份（既有结构，原样返回），调用方按对待其它被
            # 阻断轮次的方式判它。
            #
            # 它也**不该留下轮次实例**。实例号留在盘上，它就成了下一轮的
            # 「上一轮」—— 而它一条结论都没有：于是复用判据读到的是空桶，
            # 真正跑过的那一轮被挡住（2026-12-29 现场：实例 19 是个空壳，
            # 129 条验证点全都「没有上一轮的结论」）。
            #
            # 回收**只删空壳**：续跑（``resume=True``）拿到的是被中断那一轮
            # 自己的实例，它带着自己的 commit 与结论 —— 那不是空壳，不动它。
            _release_refused_round_instance(plan_dir, round_instance)
            return blocked, None

        # 2026-12-28（P7）：轮次号在**预检放行之后**才写。
        #
        # ``init_round`` 是唯一花掉轮次号的东西，所以它必须排在预检后面 ——
        # 被预检拒绝的一轮不该花掉一轮预算。而它在租约后面：被租约拒绝的一轮
        # 同样没有跑过，同样不该花掉一轮（这是 2026-11-01「归还轮次号」那套
        # 办法的由来，现在连花都不用花了）。
        if init_round:
            try:
                from state_machine.repositories.verification_repository import (
                    VerificationRepository as _VR,
                )
                _, _routing_cl, _verif_cl = _server._open_verification_state()
                try:
                    _verif_cl.init_round(
                        plan_id,
                        round_n=round_number,
                        max_rounds=max_rounds,
                    )
                finally:
                    pass
            except Exception:
                pass

        if _round_delegation_allowed(plan_dir):
            report = _dispatch_round_in_child(
                plan_id, plan_dir, orch, round_number,
                resume=resume,
                force=force,
                project_dir=project_dir,
                tool_type=tool_type,
                round_token=round_token,
                round_instance=round_instance,
                continue_instance=continue_instance,
            )
        else:
            # 2026-10-25 (repair-r1-33): the round gets its service
            # preflight **before** the cycle starts.  The agent calls it
            # right after it has brought the services up, and before the
            # first verification point is dispatched — so a round whose
            # services are not there spends no verification point on a
            # connection refusal.
            _install_round_service_preflight(orch, plan_id, plan_dir)
            report = orch.start_verification_cycle(
                round_number=round_number,
                force=force,
                resume=resume,
                round_instance=round_instance,
            )
    except Exception as exc:  # noqa: BLE001 — 记一笔，原样抛出
        # 生成端对缺 covers 的验证点是 fail closed 的：抛
        # ``CoversPathsContractError``（原因 ``covers_missing``），计划**不
        # 落盘**。那条拒绝过去只被捕获它的那个臂记下一句散文 —— 运营者在
        # 服务器日志里看不出**原因**，也看不出是**哪几条验证点**。这里补一
        # 条带原因与验证点 id 的服务器日志（与
        # :func:`_record_round_covers_missing` 同一种可见性），然后**原样**
        # 抛出：这一轮的失败仍然是这一轮的失败。
        _log_refused_verification_plan(plan_id, exc)
        raise
    finally:
        if lease is not None:
            lease.release()
    # 2026-10-25 (repair-r1-33): a round that was blocked before it
    # dispatched anything is written down **here** — this is the one
    # place every dispatch goes through, so the refusal is recorded
    # exactly once, whichever caller asked for the round.  A record
    # only one caller wrote would leave the other without one.
    _blocked = _service_preflight_blocked_report(report)
    if _blocked is not None:
        _record_service_preflight_blocked(plan_id, plan_dir, _blocked)
    # 2026-10-26: the round's own handover — the instance that served
    # its address at the start, and the one serving it now.  It is
    # written here because this is the one place every dispatch goes
    # through, so the record is made exactly once.
    _record_round_instance_handover(orch, plan_id, plan_dir)
    # 2026-12-21（缺陷 3）：这一轮「没有可用范围」的验证点与原因 ——
    # 写进计划侧的执行日志，并**传给报告面**（供数链路的最后一环）。
    # 没有原因时什么都不做（绝大多数轮次）。
    _record_round_covers_missing(plan_id, plan_dir, report)
    return report, None


def _release_refused_round_instance(plan_dir, round_instance: int) -> bool:
    """Give back the instance number a **refused** round was holding.

    A round the preflight refuses never began: it has no round number,
    no worker and no conclusion.  Its **instance number** is a different
    matter — it was handed out before the preflight ran, because the
    preflight needs an instance to write its marker on.  Left on disk,
    that instance is a **placeholder**: a round number and nothing else.

    The next round then reads the placeholder as "the previous round"
    (the execution-order reading), finds no commit and no conclusion in
    it, and answers "there is no previous round" — so the round that
    really ran is invisible and its conclusions are re-run for nothing.
    That is the 2026-12-29 incident: instance 19 was a placeholder, and
    129 verdicts were re-run behind it.

    **Only a placeholder is released.**  A resumed round
    (``continue_instance=True``) holds the instance the interrupted
    round already had — with its own commit and its own conclusions —
    and a refusal must not erase those.  The record layer decides that:
    it refuses to release anything but an empty record.

    Best effort: a release that cannot land is a warning, never an
    exception, and it never changes what the caller returns.  The
    instance number is not wasted either — the next allocation takes
    ``max + 1`` again and hands the number out once more.
    """
    instance = int(round_instance or 0)
    if instance <= 0:
        return False
    try:
        from verification_round_scope import release_round_instance

        released = release_round_instance(plan_dir, instance)
    except Exception:  # noqa: BLE001 — 收不回来不是致命的
        _server.logger.warning(
            "[verification_loop] the refused round's instance could not be "
            "released (plan=%s, instance=%s) — the placeholder stays on "
            "disk", plan_dir, instance,
        )
        return False
    if released:
        _server.logger.info(
            "[verification_loop] the refused round's placeholder instance was "
            "released (plan=%s, instance=%s)", plan_dir, instance,
        )
    return bool(released)


# ---------------------------------------------------------------------------
# The workflow-level round lease (VP-008, 2026-10-25)
# ---------------------------------------------------------------------------
#
# The lease above guards ONE dispatch — the window in which
# ``start_verification_cycle`` runs the VPs.  It does not guard the
# WORKFLOW: between two dispatches the loop runs its judgment phase,
# writes the round's verdict and may chain into a repair, and a second
# round of the same plan can take the dispatch lease inside that gap.
#
# On 2026-10-24 that is exactly what happened.  Three rounds of one
# plan overlapped (21:18, 21:42, 21:45); the 21:42 round emitted no
# ``services_ensured`` event at all and finished its nine ``api_test``
# VPs between 21:53:05 and 21:53:21, while the 21:45 round's own
# ``services_ensured`` only completed at 21:54:08.  One round's VPs
# therefore ran against a service that was not up yet, reading a
# fixture another round was rewriting underneath them: two rounds, two
# views of the same plan, and no single authority over either the
# fixture or ``state.db``.
#
# The workflow lease is that authority.  It is taken at the ENTRY of
# ``_run_auto_verification_loop`` — before the round's preflight,
# before the services are ensured, before a single VP is dispatched —
# and it is given back when the workflow ends.
#
# Its ``round_token`` is the round's SERVICE OWNER token: the same
# token the ledger stamps on the services the round starts and the
# same token the round's pin (VP-004) carries.  One round, one token,
# one authority over the services it uses.

#: The workflow lease's file inside the plan directory.  It is hidden
#: (dot-prefixed) because it is machinery, not plan content: an
#: operator browsing the plan directory should see the plan's own
#: artefacts, not the lease.  It is DISTINCT from the dispatch-level
#: lock above (``verification_round.lock``): that one guards a single
#: ``start_verification_cycle``, this one guards the whole workflow.
_VERIFICATION_WORKFLOW_LEASE_FILENAME = ".verification_round.lock"

#: How long a run waits for the lease before it gives up.  Zero by
#: default: the loser of the race must not hold its caller.  The plan
#: is being verified by somebody else; this run's job is to say so and
#: end, not to stand in front of the plan for half a minute.
_VERIFICATION_WORKFLOW_LEASE_WAIT_SECONDS = 0.0

#: How often the waiter re-reads the lease file while it waits.
_VERIFICATION_WORKFLOW_LEASE_POLL_SECONDS = 0.25

#: How often the holder refreshes the recorded heartbeat.
_VERIFICATION_WORKFLOW_LEASE_HEARTBEAT_SECONDS = 10.0

#: A lease whose heartbeat is older than this is treated as dead: the
#: holder stopped saying it was alive, so the round behind it is gone
#: (wedged, killed, its thread died) and the next round may take the
#: plan over.  The margin over the heartbeat interval is wide on
#: purpose — a false takeover puts two rounds back on one plan, which
#: is the failure this lease exists to prevent.
_VERIFICATION_WORKFLOW_LEASE_STALE_SECONDS = 120.0

#: How many stale leases one run may break before it gives up and
#: proceeds without exclusivity.  A lease that keeps looking stale and
#: keeps surviving the unlink is being written by somebody else; the
#: run must not spin on it.
_VERIFICATION_WORKFLOW_LEASE_MAX_STALE_BREAKS = 3

#: How long a force release waits for the holder to give the plan back
#: BY ITSELF before the lease file is taken away.  The window is there
#: because the force release kills the round's processes first: a
#: holder that notices it is being killed runs its own ``finally`` and
#: releases the lease gracefully, and a graceful release is always
#: better than a file removed underneath a live round.
_VERIFICATION_WORKFLOW_LEASE_FORCE_RELEASE_WAIT_SECONDS = 30.0

#: The event a force release writes: the lease was taken away from its
#: holder on purpose, by an actor that said who and why.
VERIFICATION_LEASE_FORCE_RELEASE_EVENT = "verification_lease_force_release"

#: The event a REFUSED force release writes: the lease the caller named
#: was not the lease on disk, so nothing was touched.
VERIFICATION_LEASE_FORCE_RELEASE_REFUSED_EVENT = (
    "verification_lease_force_release_refused"
)

#: The event the refused round writes: it lost the race.
ROUND_LEASE_DENIED_EVENT = "round_lease_denied"

#: The event a REFUSED lease acquisition writes: the round that asked
#: for the plan's lease was declared dead, so it does not get one.
VERIFICATION_LEASE_ACQUIRE_REFUSED_EVENT = (
    "verification_lease_acquire_refused"
)

#: Why the lease was not taken: the round was declared dead.  A round
#: that was written off does not come back and take the plan.
ROUND_INVALIDATED_ERROR_KIND = "round_invalidated"

#: The event that marks the round BLOCKED because of the conflict.
#: The same name the verification agent uses for an environment-blocked
#: round: the question a log reader asks is "was this round about the
#: product or about the plumbing", and the answer is a property of the
#: round, not of one verification point.
ROUND_BLOCKED_EVENT = "verification_round_blocked"

#: Why the round was blocked.
ROUND_CONFLICT_ERROR_KIND = "round_conflict"


def _verification_workflow_lease_path(plan_dir: Path) -> Path:
    """The path of the plan's workflow-level round lease."""
    return Path(plan_dir) / _VERIFICATION_WORKFLOW_LEASE_FILENAME


def _read_verification_workflow_lease(
    path: Path,
) -> Optional[Dict[str, Any]]:
    """Read the workflow lease, or ``None`` when it carries no record.

    ``None`` covers three cases that mean the same thing to the caller:
    the file is unreadable, it is not JSON, or it is JSON that is not
    an object.
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _workflow_lease_heartbeat_age(
    holder: Optional[Dict[str, Any]], path: Path,
) -> Optional[float]:
    """How long ago the holder last said it was alive, in seconds.

    The recorded heartbeat is the answer; the file's mtime is the
    fallback for a lease whose record is unreadable — a holder killed
    between the ``O_EXCL`` create and the write leaves exactly that.
    """
    if holder:
        raw = holder.get("heartbeat_at")
        if isinstance(raw, str) and raw:
            try:
                moment = datetime.fromisoformat(raw)
            except ValueError:
                moment = None
            if moment is not None:
                return max(0.0, (datetime.now() - moment).total_seconds())
    try:
        return max(0.0, time.time() - path.stat().st_mtime)
    except OSError:
        return None


def _workflow_lease_stale_reason(
    path: Path, holder: Optional[Dict[str, Any]],
) -> Optional[str]:
    """Why the workflow lease at ``path`` is provably stale — ``None`` if not.

    Two ways a lease can be stale:

    * the holder's pid is gone — the process died without running its
      ``finally``, and nothing else will ever release the lease;
    * the heartbeat went stale — the holder stopped refreshing it, so
      the round behind it is wedged or dead.

    A lease whose pid is alive AND whose heartbeat is fresh is NOT
    stale, even if the pid was reused by an unrelated process: the
    lease's contract is "a live round holds this", and displacing a
    live holder is the one failure this mechanism must not have.
    """
    if holder is None:
        age = _workflow_lease_heartbeat_age(None, path)
        if (
            age is not None
            and age >= _VERIFICATION_WORKFLOW_LEASE_STALE_SECONDS
        ):
            return "unreadable_lease_older_than_%ds" % int(
                _VERIFICATION_WORKFLOW_LEASE_STALE_SECONDS,
            )
        return None
    raw_pid = holder.get("pid")
    try:
        holder_pid = int(raw_pid)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        holder_pid = 0
    if holder_pid > 0 and not _pid_is_alive(holder_pid):
        return "holder_pid_%d_is_dead" % holder_pid
    age = _workflow_lease_heartbeat_age(holder, path)
    if age is not None and age >= _VERIFICATION_WORKFLOW_LEASE_STALE_SECONDS:
        return "heartbeat_stale_for_%ds" % int(age)
    return None


class _VerificationWorkflowLease:
    """The exclusive, plan-level lease ONE verification workflow holds.

    The holder's side of the contract:

    * :meth:`heartbeat` refreshes the recorded liveness stamp;
    * :meth:`release` gives the plan back — and gives it back ONLY if
      this object still owns the file, so a holder that was already
      displaced never deletes the new holder's lease.
    """

    __slots__ = (
        "plan_dir", "path", "round_token", "run_id", "pid", "started_at",
        "_released", "_stop", "_thread",
    )

    def __init__(
        self,
        plan_dir: Path,
        path: Path,
        round_token: str,
        run_id: str,
        pid: int,
        started_at: str,
    ) -> None:
        self.plan_dir = Path(plan_dir)
        self.path = Path(path)
        self.round_token = round_token
        self.run_id = run_id
        self.pid = pid
        self.started_at = started_at
        self._released = False
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # -- the record on disk --------------------------------------------
    def _record(self, heartbeat_at: str) -> Dict[str, Any]:
        return {
            "round_token": self.round_token,
            "run_id": self.run_id,
            "pid": self.pid,
            "started_at": self.started_at,
            "heartbeat_at": heartbeat_at,
        }

    def holder(self) -> Dict[str, Any]:
        """What the lease file says about the holder, right now."""
        return _read_verification_workflow_lease(self.path) or {}

    def heartbeat(self) -> bool:
        """Refresh the recorded heartbeat.  ``False`` if the lease is gone.

        The write opens the file WITHOUT ``O_CREAT``: a holder that
        was already released must not be able to resurrect the lease it
        gave back.
        """
        if self._released:
            return False
        current = _read_verification_workflow_lease(self.path)
        if not current or current.get("round_token") != self.round_token:
            return False
        record = self._record(datetime.now().isoformat())
        try:
            fd = os.open(str(self.path), os.O_WRONLY | os.O_TRUNC)
        except OSError:
            return False
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(record, fh)
        except OSError:
            return False
        return True

    def start_heartbeat(
        self, interval: float = _VERIFICATION_WORKFLOW_LEASE_HEARTBEAT_SECONDS,
    ) -> None:
        """Refresh the heartbeat in the background while the round runs."""
        if self._thread is not None:
            return

        def _beat() -> None:
            while not self._stop.wait(max(0.5, float(interval))):
                if not self.heartbeat():
                    return

        thread = threading.Thread(
            target=_beat,
            name=f"verification-workflow-lease-{self.plan_dir.name}",
            daemon=True,
        )
        self._thread = thread
        thread.start()

    def release(self) -> None:
        """Give the plan back to the next round.

        The heartbeat thread is stopped and joined FIRST: a heartbeat
        that ran after the unlink could recreate the file it just gave
        back, and a resurrected lease is a lease nobody owns.
        """
        self._released = True
        self._stop.set()
        thread = self._thread
        self._thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        current = _read_verification_workflow_lease(self.path)
        if not current or current.get("round_token") != self.round_token:
            # Somebody else's lease (or ours is already gone) — leave it.
            return
        try:
            os.unlink(str(self.path))
        except FileNotFoundError:
            pass
        except OSError as exc:
            _server.logger.warning(
                "[verification_workflow_lease] could not release %s: %s",
                self.path, exc,
            )

    def force_release(
        self,
        *,
        expected_token: Optional[str] = None,
        actor: str = "",
        reason: str = "",
        wait_seconds: float = (
            _VERIFICATION_WORKFLOW_LEASE_FORCE_RELEASE_WAIT_SECONDS
        ),
        cleanup: Optional[Callable] = None,
    ) -> bool:
        """Take the plan back from this lease, on purpose, and say so.

        The lease's own :meth:`release` gives the plan back only when
        this object still owns the file — which is exactly why a round
        that was killed (and never ran its ``finally``) keeps the lease
        for ever, and why the next round of the plan is refused with
        ``round_conflict`` for as long as the file is there.

        This is the explicit way out: the caller names the token it
        believes the lease carries, says WHO is releasing it (``actor``)
        and WHY (``reason``), and gets the release written down in the
        plan's own execution log.  A lease carrying a different token is
        refused and left exactly as it was.

        ``expected_token`` defaults to this lease's own token: "release
        MY lease, but only while the file still carries my token" — so
        a lease that was already taken over is never removed.

        See :func:`force_release_verification_workflow_lease` for the
        full contract.
        """
        released = force_release_verification_workflow_lease(
            self.plan_dir,
            expected_token=(
                self.round_token if expected_token is None else expected_token
            ),
            actor=actor,
            reason=reason,
            wait_seconds=wait_seconds,
            cleanup=cleanup,
        )
        if released:
            # The lease is gone: this object must not keep a heartbeat
            # on a file that is no longer its own.  The heartbeat opens
            # the file WITHOUT ``O_CREAT``, so it cannot resurrect the
            # lease — but it must not keep trying either.
            self._released = True
            self._stop.set()
            thread = self._thread
            self._thread = None
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=2.0)
        return released


def _record_verification_lease_force_release(
    plan_dir: Path,
    event: str,
    message: str,
    data: Dict[str, Any],
) -> None:
    """Write one force-release record into the plan's own execution log.

    The plan's log is where a reader looks to find out what happened to
    the plan's round, so the record of a lease being taken away by hand
    belongs there — next to the round's own events, and in the same
    shape (``event`` + ``data``) as the rest of them.

    A logger that fails must not break the release: by the time the
    record is written the file is already gone, and losing the record
    is bad, losing the release is worse.
    """
    try:
        plan_logger = _verification_event_logger(plan_dir)
        if plan_logger is not None:
            plan_logger.warning(event, message, data=data)
    except Exception:  # noqa: BLE001 — logging must never break a release
        pass


def force_release_verification_workflow_lease(
    plan_dir: Path,
    *,
    expected_token: str,
    actor: str,
    reason: str,
    wait_seconds: float = (
        _VERIFICATION_WORKFLOW_LEASE_FORCE_RELEASE_WAIT_SECONDS
    ),
    cleanup: Optional[Callable] = None,
) -> bool:
    """Take a plan's workflow lease away from its holder, explicitly.

    The lease is released by exactly one thing: the holder's own
    ``release()``, which acts only on a file that still carries ITS
    token.  So a round that was judged dead — killed, wedged, its
    heartbeat thread gone — keeps the lease, and the next round of the
    same plan is refused with ``round_conflict`` for as long as the
    file is there.  The stale-lease rule does not reach it either: a
    lease whose holder is still ALIVE is never stale, and this call
    does not change that.  A live holder is displaced only when
    somebody says so, on purpose, by name.

    The contract:

    * ``expected_token`` IS the gate.  The lease is only removed while
      the file carries this token; a lease carrying a different token
      belongs to a different round (most likely the round that took
      the plan over while this call was waiting) and is left exactly as
      it is.  The refusal is written down as
      ``verification_lease_force_release_refused``.
    * ``actor`` and ``reason`` are recorded in the plan's own execution
      log, together with the pid of the holder that was displaced and
      how long the call waited.  A release that takes the plan away
      from a round by hand has to be answerable afterwards: WHO decided
      it, and on what grounds.
    * ``cleanup`` runs BEFORE the file is removed — it is the caller's
      own kill of the round's processes.  That order is the point: the
      wait that follows is the holder's chance to notice it is being
      killed and give the plan back by itself.  A cleanup that raises
      is recorded and the release carries on: the lease is still the
      one we were asked to release.
    * the wait is BOUNDED (``wait_seconds``).  When it runs out and
      the file still carries the token we were given, the file is
      removed.  If the holder released it by itself in the meantime,
      nothing is unlinked — and the record says so.

    Returns ``True`` when the lease is no longer held afterwards
    (this call removed the file, or the holder gave it back by itself
    while the call was waiting) and ``False`` when it was refused
    (the token did not match) or there was nothing to release (no lease
    file at all).
    """
    plan_dir = Path(plan_dir)
    path = _verification_workflow_lease_path(plan_dir)
    expected = str(expected_token or "")
    actor_name = str(actor or "")
    reason_text = str(reason or "")
    started = time.monotonic()
    deadline = started + max(0.0, float(wait_seconds))
    holder_pid: Optional[int] = None
    cleanup_error: Optional[str] = None

    def _waited() -> float:
        """How long this call has been waiting, in seconds."""
        return max(0.0, time.monotonic() - started)

    def _classify() -> Tuple[str, Optional[Dict[str, Any]]]:
        """What the lease file says right now.

        One of ``missing`` (there is no lease), ``unreadable`` (there
        is a file but it carries no record we can check a token
        against), ``mismatch`` (a lease, but not the one we were named)
        or ``match`` (the lease we were asked to release).
        """
        holder = _read_verification_workflow_lease(path)
        if holder is None:
            if not path.exists():
                return "missing", None
            return "unreadable", None
        if str(holder.get("round_token") or "") != expected:
            return "mismatch", holder
        return "match", holder

    def _refuse(state: str, holder: Optional[Dict[str, Any]]) -> bool:
        """Write the refusal down and leave everything as it was."""
        data = {
            "actor": actor_name,
            "reason": reason_text,
            "expected_round_token": expected,
            "holder_round_token": (holder or {}).get("round_token"),
            "holder_pid": (holder or {}).get("pid"),
            "waited_seconds": round(_waited(), 3),
            "detail": state,
            "path": str(path),
        }
        _record_verification_lease_force_release(
            plan_dir,
            VERIFICATION_LEASE_FORCE_RELEASE_REFUSED_EVENT,
            f"{state} — the workflow lease was not released",
            data,
        )
        _server.logger.warning(
            "[verification_workflow_lease] force release refused plan=%s "
            "path=%s actor=%s reason=%s detail=%s expected=%s holder=%s",
            plan_dir.name, path, actor_name, reason_text, state,
            expected, (holder or {}).get("round_token"),
        )
        return False

    def _record_released(released_by_holder: bool) -> bool:
        """Write the release down."""
        data = {
            "actor": actor_name,
            "reason": reason_text,
            "holder_pid": holder_pid,
            "holder_round_token": expected,
            "waited_seconds": round(_waited(), 3),
            "released_by_holder": bool(released_by_holder),
            "cleanup_error": cleanup_error,
            "path": str(path),
        }
        _record_verification_lease_force_release(
            plan_dir,
            VERIFICATION_LEASE_FORCE_RELEASE_EVENT,
            "the workflow lease was released",
            data,
        )
        _server.logger.warning(
            "[verification_workflow_lease] force release plan=%s path=%s "
            "actor=%s reason=%s holder_pid=%s waited=%.3fs",
            plan_dir.name, path, actor_name, reason_text, holder_pid,
            data["waited_seconds"],
        )
        return True

    state, holder = _classify()
    if state == "missing":
        # Nothing to release: the plan holds no lease.
        return False
    if state != "match":
        return _refuse(state, holder)
    holder_pid = (holder or {}).get("pid")

    # The caller's cleanup runs FIRST.  Killing the round's processes is
    # what gives the holder the chance to give the plan back by itself,
    # so the lease is only taken away if the holder does not let go.
    if cleanup is not None:
        try:
            cleanup()
        except Exception as exc:  # noqa: BLE001 — a failed kill must not
            # cost the plan its lease; it is recorded and the release
            # carries on.
            cleanup_error = f"{type(exc).__name__}: {exc}"
            _server.logger.warning(
                "[verification_workflow_lease] force release cleanup "
                "failed plan=%s path=%s actor=%s: %s",
                plan_dir.name, path, actor_name, cleanup_error,
            )

    # Wait for the holder to let go.  The token is re-checked on every
    # pass: a round that took the plan over in the meantime is the live
    # round now, and its lease is not ours to remove.
    while True:
        state, holder = _classify()
        if state == "missing":
            # The holder released the plan while we waited.
            return _record_released(True)
        if state != "match":
            return _refuse(state, holder)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(_VERIFICATION_WORKFLOW_LEASE_POLL_SECONDS, remaining))

    # The window is over and the lease is still the one we were asked to
    # release: take it away.
    state, holder = _classify()
    if state == "missing":
        return _record_released(True)
    if state != "match":
        return _refuse(state, holder)
    try:
        os.unlink(str(path))
    except FileNotFoundError:
        # Somebody took it away in the meantime.
        return _record_released(True)
    except OSError as exc:
        _server.logger.warning(
            "[verification_workflow_lease] force release could not remove "
            "%s: %s", path, exc,
        )
        return False
    return _record_released(False)


def _round_token_is_invalidated(plan_dir: Path, round_token: str) -> bool:
    """Has this round been declared dead for this plan?

    The mark is the round's own ``round_token``, written by the watchdog
    into the plan directory (see :mod:`zombie_rounds`).  A round that
    was declared dead has been written off: the plan has moved past it,
    and whatever it does next is not the plan's business any more.

    ``False`` in every case that is not an explicit "yes": no token, a
    token that was never declared dead, and a plan whose marker file
    cannot be read.  The last one is the important one: a damaged
    bookkeeping file must never be the reason a live round is locked
    out of the plan.  The lookup is therefore best-effort in both
    directions -- it raises rather than decides, and a failure is
    logged and answered "live".
    """
    token = str(round_token or "").strip()
    if not token:
        return False
    try:
        return bool(zombie_rounds.is_invalidated(plan_dir, token))
    except Exception:  # noqa: BLE001 — a broken marker is not a verdict
        _server.logger.warning(
            "[verification_workflow_lease] could not read the zombie-round "
            "marker for plan=%s round=%s; treating the round as live",
            plan_dir.name, token, exc_info=True,
        )
        return False


def _invalidated_round_mark(
    plan_dir: Path, round_token: str,
) -> Optional[Dict[str, Any]]:
    """The dead round's own record -- why it died, and who said so.

    ``None`` when the record cannot be read or does not belong to this
    round.  It is a BONUS for the log, never a gate: the refusal
    happens whether or not the mark can be read.
    """
    token = str(round_token or "").strip()
    if not token:
        return None
    try:
        mark = zombie_rounds.invalidated_round(plan_dir)
    except Exception:  # noqa: BLE001 — a broken marker is not a verdict
        return None
    if not mark:
        return None
    if str(mark.get("round_token") or "") != token:
        # The most recent mark belongs to another round; this round's
        # own reason is not in the file (or the file no longer holds it).
        return None
    return mark


def _record_verification_lease_acquire_refused(
    plan_dir: Path,
    conflict: Dict[str, Any],
    mark: Optional[Dict[str, Any]] = None,
) -> None:
    """Write the refused acquisition into the plan's own execution log.

    "A round asked for the plan and did not get it" has to be
    answerable afterwards: a round that was written off and comes back
    looks exactly like a round that is still working, from the outside.

    ``mark`` is the dead round's own record (why it was declared dead,
    and by whom) when it can be read -- the answer to "and why was that
    round dead in the first place?".  It is optional: the refusal is
    worth recording even when the mark cannot be read.

    A logger that fails must not break the round: the refusal itself
    has already been decided, and losing the record is worse than
    losing nothing.
    """
    data = dict(conflict)
    if mark:
        data.update({
            "invalidated_reason": mark.get("reason"),
            "invalidated_actor": mark.get("actor"),
            "invalidated_at": mark.get("at"),
        })
    try:
        plan_logger = _verification_event_logger(plan_dir)
        if plan_logger is not None:
            plan_logger.warning(
                VERIFICATION_LEASE_ACQUIRE_REFUSED_EVENT,
                f"{ROUND_INVALIDATED_ERROR_KIND} — this round was declared "
                "dead and does not take the plan's lease",
                data=data,
            )
    except Exception:  # noqa: BLE001 — logging must never break a round
        pass


def _acquire_verification_workflow_lease(
    plan_dir: Path,
    *,
    round_token: str = "",
    run_id: str = "",
    wait_seconds: float = _VERIFICATION_WORKFLOW_LEASE_WAIT_SECONDS,
    poll_seconds: float = _VERIFICATION_WORKFLOW_LEASE_POLL_SECONDS,
    pid: Optional[int] = None,
) -> Tuple[Optional["_VerificationWorkflowLease"], Optional[Dict[str, Any]]]:
    """Take the plan's workflow-level round lease, or say why it could not.

    Returns ``(lease, conflict)``:

    * ``(lease, None)`` — the lease is held.  The caller owns it and
      MUST :meth:`_VerificationWorkflowLease.release` it;
    * ``(None, None)`` — the lease file could not be created at all
      (an unwritable plan directory).  The workflow proceeds WITHOUT
      exclusivity: the lease guards against overlapping rounds, and a
      plan directory that cannot hold a lease file is a problem the
      round hits anyway.  The failure is logged at ERROR level;
    * ``(None, conflict)`` — another live round holds the plan.
      ``conflict["reason"]`` is ``"round_conflict"`` and the conflict
      carries the holder's record;
    * ``(None, conflict)`` — THIS round was declared dead (2026-11-01).
      ``conflict["reason"]`` is ``"round_invalidated"`` and the
      conflict names the round's own token.  A round that was written
      off does not come back and take the plan, and the refusal
      happens BEFORE the lock file is created: the file is never
      created and never touched.  The refusal is written to the plan's
      own execution log as ``verification_lease_acquire_refused``.

    The wait is bounded: a run that cannot take the lease waits at
    most ``wait_seconds`` and then returns the conflict.  It never
    waits forever — a lost round must not become a hung one.
    """
    plan_dir = Path(plan_dir)
    path = _verification_workflow_lease_path(plan_dir)
    owner_pid = os.getpid() if pid is None else int(pid)
    token = str(
        round_token or f"round-{owner_pid}-{uuid.uuid4().hex[:12]}",
    )
    run = str(run_id or plan_dir.name)
    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    stale_breaks = 0

    # 2026-11-01: a round that was declared dead does not get the plan.
    # The check is BEFORE the O_CREAT | O_EXCL below, and it has to be:
    # a refusal that created the lock file and then took it away again
    # would leave a window in which another round sees a holder that is
    # not there, and it would take a live holder's lease with it.  The
    # refusal is about the round's own identity, so it never touches the
    # file at all.
    if _round_token_is_invalidated(plan_dir, token):
        conflict = {
            "reason": ROUND_INVALIDATED_ERROR_KIND,
            "plan_id": plan_dir.name,
            "path": str(path),
            "round_token": token,
            # The pid of the process that ASKED for the lease: the round
            # asking is the round that was written off, so this is the
            # pid an operator has to look at.
            "holder_pid": owner_pid,
            "holder_round_token": token,
            "run_id": run,
        }
        _record_verification_lease_acquire_refused(
            plan_dir, conflict, _invalidated_round_mark(plan_dir, token),
        )
        return None, conflict

    while True:
        started_at = datetime.now().isoformat()
        record = {
            "round_token": token,
            "run_id": run,
            "pid": owner_pid,
            "started_at": started_at,
            "heartbeat_at": started_at,
        }
        try:
            fd = os.open(
                str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644,
            )
        except FileExistsError:
            holder = _read_verification_workflow_lease(path)
            stale_reason = _workflow_lease_stale_reason(path, holder)
            if stale_reason:
                stale_breaks += 1
                _server.logger.warning(
                    "[verification_workflow_lease] breaking stale lease "
                    "plan=%s path=%s reason=%s",
                    plan_dir.name, path, stale_reason,
                )
                if stale_breaks > _VERIFICATION_WORKFLOW_LEASE_MAX_STALE_BREAKS:
                    _server.logger.error(
                        "[verification_workflow_lease] could not take %s — "
                        "the workflow proceeds without exclusivity", path,
                    )
                    return None, None
                try:
                    os.unlink(str(path))
                except OSError:
                    pass
                continue
            if time.monotonic() >= deadline:
                held = holder or {}
                return None, {
                    "reason": ROUND_CONFLICT_ERROR_KIND,
                    "plan_id": plan_dir.name,
                    "path": str(path),
                    "holder": held,
                    "holder_pid": held.get("pid"),
                    "holder_round_token": held.get("round_token"),
                    "holder_run_id": held.get("run_id"),
                    "holder_started_at": held.get("started_at"),
                    "holder_heartbeat_at": held.get("heartbeat_at"),
                }
            time.sleep(max(0.01, float(poll_seconds)))
            continue
        except OSError as exc:
            _server.logger.error(
                "[verification_workflow_lease] could not create %s: %s — "
                "the workflow proceeds without exclusivity", path, exc,
            )
            return None, None
        else:
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(record, fh)
            except OSError as exc:
                _server.logger.error(
                    "[verification_workflow_lease] could not write %s: %s — "
                    "the workflow proceeds without exclusivity", path, exc,
                )
                try:
                    os.unlink(str(path))
                except OSError:
                    pass
                return None, None
            lease = _VerificationWorkflowLease(
                plan_dir, path=path, round_token=token, run_id=run,
                pid=owner_pid, started_at=started_at,
            )
            lease.start_heartbeat()
            return lease, None


def _record_round_lease_denied(
    plan_id: str, plan_dir: Path, conflict: Dict[str, Any],
) -> None:
    """Write the ``round_lease_denied`` event: this run lost the race.

    The event names the holder, because "somebody else is verifying
    this plan" and "the plan is broken" are different problems and an
    operator has to be able to tell them apart.
    """
    reason = str((conflict or {}).get("reason") or ROUND_CONFLICT_ERROR_KIND)
    holder = (conflict or {}).get("holder") or {}
    _server.logger.warning(
        "[verification_workflow_lease] %s plan=%s holder_pid=%s — this run "
        "dispatched no VP", reason, plan_id,
        (conflict or {}).get("holder_pid"),
    )
    try:
        plan_logger = _verification_event_logger(plan_dir)
        if plan_logger is not None:
            plan_logger.warning(
                ROUND_LEASE_DENIED_EVENT,
                f"{reason} — another verification round owns this plan; "
                f"this run dispatched no VP",
                data={
                    "reason": reason,
                    "plan_id": plan_id,
                    "holder": holder,
                    "holder_pid": (conflict or {}).get("holder_pid"),
                    "holder_round_token": (conflict or {}).get(
                        "holder_round_token",
                    ),
                    "path": (conflict or {}).get("path"),
                },
            )
    except Exception:  # noqa: BLE001 — logging must never break a round
        pass


def _mark_round_blocked_by_round_conflict(
    plan_id: str, plan_dir: Path, conflict: Dict[str, Any],
) -> None:
    """Mark the round BLOCKED(round_conflict).

    The round that lost the race measured NOTHING: it ensured no
    service, seeded no fixture and dispatched no VP.  So the round is
    blocked, not failed — there is no verdict to repair against, and a
    failed verdict would send the repair chain after a product that was
    never looked at.

    The mark goes into the plan's own execution log, next to the
    ``round_lease_denied`` event.  It does NOT go into the shared
    in-memory verification state: the round that owns the plan is
    still running, and a loser that overwrote that state would park
    the plan's routing row underneath the winner — the very cross-round
    interference this lease exists to stop.
    """
    holder = (conflict or {}).get("holder") or {}
    reason = (
        "another verification round owns this plan "
        f"(holder pid {(conflict or {}).get('holder_pid')}, "
        f"round token {(conflict or {}).get('holder_round_token')})"
    )
    try:
        plan_logger = _verification_event_logger(plan_dir)
        if plan_logger is not None:
            plan_logger.warning(
                ROUND_BLOCKED_EVENT,
                f"{ROUND_CONFLICT_ERROR_KIND}: {reason}",
                data={
                    "plan_id": plan_id,
                    "status": "BLOCKED",
                    "error_kind": ROUND_CONFLICT_ERROR_KIND,
                    "reason_code": ROUND_CONFLICT_ERROR_KIND,
                    "reason": reason,
                    "holder": holder,
                },
            )
    except Exception:  # noqa: BLE001 — logging must never break a round
        pass


# ---------------------------------------------------------------------------
# The round's service preflight (2026-10-25, repair-r1-33)
# ---------------------------------------------------------------------------
#
# A round whose services are not there does not fail fast: it spends one
# verification point per service the plan names, and every one of them is
# graded on a connection refusal.  The refusal reads as "the project
# answered wrong", the round reports FAILED verdicts, and the repair
# chain goes after a product nobody ever looked at.
#
# So the round asks **before** it dispatches anything whether the
# services it is about to use are actually there.  The question belongs
# here (the loop owns the round); the facts belong to the verification
# agent (it owns the services, their addresses and the identity each
# one is expected to answer with).  The two meet through a hook the
# dispatch installs and the agent calls.
#
# The gate is closed by default: a service that cannot be shown to be
# usable blocks the round.  A round that is blocked has measured
# nothing, so it reports no verdict — a FAILED verdict would be a
# statement about a product that was never asked.

#: The event the blocked round writes: the round's services were not
#: usable, so the round dispatched nothing.
PREFLIGHT_FAILED_EVENT = "preflight_failed"


#: Why the round was blocked by the **binary-freshness** preflight: the
#: working tree was not fresh, so every verification point would have
#: graded stale code.  A round blocked this way dispatched nothing and
#: measured nothing about the deliverable.
#:
#: The word is the agent's own (see
#: ``verification_agent.BINARY_FRESHNESS_PREFLIGHT_ERROR_KIND``): the
#: loop recognises the round by the same word the agent stopped it
#: with.  A near-miss spelling would leave the round unrecognised — and
#: an unrecognised blocked round reads as "the round produced no
#: result", which sends the repair chain after a product nobody ever
#: looked at.
BINARY_FRESHNESS_PREFLIGHT_ERROR_KIND = "binary_freshness_preflight_failed"


def _record_service_preflight_blocked(
    plan_id: str, plan_dir: Path, failure: Dict[str, Any],
) -> None:
    """Write the round's refusal down: the service was not usable.

    The event names the service, the port, the process and the reason
    — the four facts an operator needs to act on the round — and the
    round-blocked mark beside it says what the refusal means: the
    round measured nothing, so it has no verdict about the product.
    """
    failure = failure or {}
    service = str(failure.get("service") or "")
    port = failure.get("port")
    error_kind = str(failure.get("error_kind") or "")
    detail = str(failure.get("detail") or "")
    where = f"the service {service!r}" if service else "the round's services"
    if port:
        where = f"{where} on port {port}"
    reason = f"{where} was not usable: {error_kind or 'unknown reason'}"
    _server.logger.warning(
        "[verification_service_preflight] %s plan=%s — this round "
        "dispatched no VP", reason, plan_id,
    )
    try:
        plan_logger = _verification_event_logger(plan_dir)
        if plan_logger is None:
            return
        plan_logger.warning(
            PREFLIGHT_FAILED_EVENT,
            f"{SERVICE_PREFLIGHT_ERROR_KIND}: {reason} — "
            f"this round dispatched no VP",
            data={
                "plan_id": plan_id,
                "status": "BLOCKED",
                "service": service,
                "port": port,
                "pid": failure.get("pid"),
                "error_kind": error_kind,
                "detail": detail,
                "reason_code": SERVICE_PREFLIGHT_ERROR_KIND,
                "reason": reason,
            },
        )
        plan_logger.warning(
            ROUND_BLOCKED_EVENT,
            f"{SERVICE_PREFLIGHT_ERROR_KIND}: {reason}",
            data={
                "plan_id": plan_id,
                "status": "BLOCKED",
                "error_kind": SERVICE_PREFLIGHT_ERROR_KIND,
                "reason_code": SERVICE_PREFLIGHT_ERROR_KIND,
                "reason": reason,
            },
        )
    except Exception:  # noqa: BLE001 — logging must never break a round
        pass


def _service_preflight_blocked_report(
    report: Any,
) -> Optional[Dict[str, Any]]:
    """The failure a blocked round carries, or ``None``.

    A report whose ``stop_reason`` is ``service_preflight_failed``
    carries the failure the round was blocked with, so the loop can
    write it down and end the round without a verdict.
    """
    if not isinstance(report, dict):
        return None
    if str(report.get("stop_reason") or "") != SERVICE_PREFLIGHT_ERROR_KIND:
        return None
    failure = report.get(SERVICE_PREFLIGHT_ERROR_KIND)
    if not isinstance(failure, dict):
        return {
            "service": "",
            "port": 0,
            "pid": None,
            "error_kind": "",
            "detail": str(report.get("summary") or ""),
        }
    return failure


def _binary_freshness_blocked_report(
    report: Any,
) -> Optional[Dict[str, Any]]:
    """The failure a freshness-blocked round carries, or ``None``.

    A report whose ``stop_reason`` is
    ``binary_freshness_preflight_failed`` carries the failure the round
    was blocked with: the tree was not fresh, so the round dispatched
    nothing and has no verdict to give.  The evidence travels with the
    report — which files were stale, which surface was scanned, what
    the rebuild attempt returned — so the loop can write it down and
    end the round without a verdict.

    Only that one ``stop_reason`` counts.  A round that ran, a round
    blocked by its services, a round blocked by a base-drift conflict:
    none of them is this function's business.

    A payload that is missing or malformed still yields a failure — the
    fallback carries the report's own summary — because a blocked round
    that is *not* recognised is a blocked round that is lost: the loop
    would read the empty verdict as "everything failed" and send the
    repair chain after a deliverable nobody ever looked at.
    """
    if not isinstance(report, dict):
        return None
    if str(report.get("stop_reason") or "") != (
        BINARY_FRESHNESS_PREFLIGHT_ERROR_KIND
    ):
        return None
    failure = report.get(BINARY_FRESHNESS_PREFLIGHT_ERROR_KIND)
    if not isinstance(failure, dict):
        return {"detail": str(report.get("summary") or "")}
    return failure


# ---------------------------------------------------------------------------
# The base-drift hand-off (2026-10-29)
# ---------------------------------------------------------------------------
#
# A round the base-drift check blocked dispatched nothing: the branch
# had drifted away from its base and merging the base back left
# conflicts.  Such a round has no verdict to give — its report is
# empty, and an empty report that reaches ``check_cycle_conditions``
# reads as "everything failed", which sends the repair chain after a
# product nobody ever looked at.
#
# What the loop does with such a round depends on what the check left
# behind:
#
#   * no repair task — the conflict was not turned into work, so the
#     round ends here and says why;
#   * a repair task — the conflict went through the repair channel that
#     already exists, so the round hands the plan to the executor, the
#     way every other repair round does.

#: The ``stop_reason`` a round blocked by a base-drift conflict
#: carries.  It is the base-drift check's own event name for the
#: ``conflicts`` status — the stopped round and the event log say the
#: same word.
BASE_DRIFT_CONFLICTS_STOP_REASON = base_drift.EVENT_BY_STATUS[
    base_drift.STATUS_CONFLICTS
]

#: The base-drift status that blocks a round.
BASE_DRIFT_CONFLICTS_STATUS = base_drift.STATUS_CONFLICTS


def _base_drift_blocked_report(
    report: Any,
) -> Optional[Dict[str, Any]]:
    """The conflict a base-drift-blocked round carries, or ``None``.

    A report whose ``stop_reason`` is ``base_drift_conflicts`` says the
    round never dispatched a verification point: the branch had drifted
    away from its base, and merging the base back left conflicts.  The
    conflict's own evidence travels with the report — which base was
    merged, at which commit, and which files are in conflict — so the
    loop can write it down and end the round without a verdict.

    Only that one ``stop_reason`` counts.  A round that ran, a round
    blocked by its services, a round that simply failed: none of them
    is this function's business.
    """
    if not isinstance(report, dict):
        return None
    if str(report.get("stop_reason") or "") != BASE_DRIFT_CONFLICTS_STOP_REASON:
        return None
    conflicts = report.get("base_drift_conflicts")
    blocked = dict(conflicts) if isinstance(conflicts, dict) else {}
    if not blocked.get("status"):
        blocked["status"] = BASE_DRIFT_CONFLICTS_STATUS
    return blocked


def _base_drift_round_action(report: Any) -> Optional[str]:
    """What the loop does with a base-drift-blocked round.

    ``"stop"`` — the conflict was not turned into a repair task, so the
    round ends here and the reason is written down.  ``"repair"`` — the
    conflict became a task through the repair channel that already
    exists, so the round hands the plan to the executor.  ``None`` —
    this report is not a base-drift report at all.

    A task id that is empty, blank or missing is **no** task: there is
    nothing to repair with, and a repair dispatch with nothing behind
    it would send the executor after an empty queue.
    """
    if _base_drift_blocked_report(report) is None:
        return None
    task_id = (report.get("base_drift_repair_task_id") or "").strip()
    return "repair" if task_id else "stop"


# ---------------------------------------------------------------------------
# The loop's round-start decision point (2026-12-28, P7)
# ---------------------------------------------------------------------------
#
# The round-start preflight — the branch/freshness check that says whether
# the tree under verification is a tree anybody meant to verify — used to
# run **inside the worker**: the loop had already written the round
# number, already started the worker and already said "this round
# started" before anybody asked the question.  A round the preflight
# refuses had therefore already produced a round number, a worker and a
# ``verification_round_started`` fact — noise about a round that never
# measured anything.
#
# The check now runs **here**, at the loop's decision point:
#
#   lease → preflight → blocked? → (allowed) init_round → dispatch
#
# so a refused round costs no round number, no worker and no fact.  The
# check itself is the **shared** entry
# (:func:`verification_agent.run_base_drift_preflight`), and it runs
# **once** per round: the marker it leaves on the round's scope record
# is what tells the executor's entry — in the child process — not to
# run it a second time.

#: The ``stop_reason`` a round blocked by the lineage check carries.
#:
#: It is the same word the blocked report itself carries (see
#: :meth:`verification_agent.Orchestrator._check_round_lineage`), so the
#: report and the loop say the same thing.
LINEAGE_UNRELATED_HISTORY_STOP_REASON = "lineage_unrelated_history"


def _lineage_blocked_report(report: Any) -> Optional[Dict[str, Any]]:
    """The lineage conflict a lineage-blocked round carries, or ``None``.

    A report whose ``stop_reason`` is ``lineage_unrelated_history`` says
    the round never dispatched a verification point: the current HEAD
    and the base share no common ancestor, so the tree under
    verification is not a tree derived from the reviewed base.

    Only that one ``stop_reason`` counts.  A round that ran, a round
    blocked by its services, a round blocked by a base-drift conflict:
    none of them is this function's business.
    """
    if not isinstance(report, dict):
        return None
    if str(report.get("stop_reason") or "") != (
        LINEAGE_UNRELATED_HISTORY_STOP_REASON
    ):
        return None
    conflicts = report.get("lineage_conflicts")
    blocked = dict(conflicts) if isinstance(conflicts, dict) else {}
    if not blocked:
        blocked["reason"] = LINEAGE_UNRELATED_HISTORY_STOP_REASON
    return blocked


def _persist_blocked_preflight_report(
    agent: Any, blocked: Dict[str, Any],
) -> bool:
    """Write the blocked report where the readers of a blocked round look.

    2026-12-28 (F1): the executor's own path writes the report before it
    returns (``persistence.update_report``) — a BLOCKED round nobody can
    read is a round that looks like it never happened, and the reader
    (``failure_review.load_sources``) reads exactly that file.

    The check moved to the loop's decision point, so the loop's side owes
    the same write: without it ``plan_dir/verification_report.json`` (and
    its Markdown view) keep the **previous** round's content, and the
    failure review misreports the round that was actually refused.

    Best-effort: the report is a nicety, the round's refusal is not.
    """
    persistence = getattr(agent, "persistence", None)
    if persistence is None:
        return False
    try:
        persistence.update_report(blocked)
    except Exception as exc:  # noqa: BLE001 — a report is a nicety
        _server.logger.warning(
            "[base_drift] could not write the blocked report: %s", exc,
        )
        return False
    return True


def _run_round_preflight(
    orch: Any, plan_dir: Path, round_instance: int, round_number: int = 0,
) -> Optional[Dict[str, Any]]:
    """The loop's round-start decision point: the preflight.

    Returns the BLOCKED report when the round must not start, and
    ``None`` when it may go on.

    The check runs **here** — after the round lease, before the round
    number is written, before the worker is started — so a round the
    check refuses costs no round number, no worker and no
    ``verification_round_started`` fact.

    The check runs **once**: this is the loop's side of it, and the
    marker it leaves on the round's scope record is what tells the
    executor's entry — in the child process — that the check has
    already run.

    **The marker is claimed BEFORE the check runs** (2026-12-28, F3).
    The marker is the only thing the child can see, so a check that ran
    here without a marker standing would be run a **second** time in the
    child — and the second merge moves the tree under the round's own
    feet (2026-12-27, defect 4).  So this side runs the check only
    when it can say so: no instance, or a marker that cannot be
    written, means the executor's own entry runs the check — once, the
    way it ran before the check moved here.

    An orchestrator with no agent under it (a test double) has no
    check to run: the round is dispatched exactly as it was.
    """
    # The import is late: ``verification_agent`` is a heavy module and
    # the loop must not pay for it at import time.
    from verification_agent import (
        clear_round_preflight_marker,
        mark_round_preflight_done,
    )

    agent = getattr(orch, "verification_agent", None)
    if agent is None:
        return None
    # An agent with no preflight entry has no check to run: the round is
    # dispatched exactly as it was.  (A test double is the usual such
    # agent; the real one always has the entry.)
    entry = getattr(agent, "_run_base_drift_preflight", None)
    if not callable(entry):
        return None
    instance = int(round_instance or 0)
    scope_dir = getattr(agent, "plan_dir", None) or plan_dir
    if instance <= 0:
        # 没有实例号 → 没有地方写标记 → 子进程读不到标记 → 它会**再跑一次**
        # 检查（两次合并 = 2026-12-27 缺陷 4 的形状）。所以这一侧**不跑**：
        # 让执行器按旧路自己跑一次（只跑一次）。
        _server.logger.warning(
            "[verification_loop] the round has no instance — the loop's "
            "preflight is skipped, so the executor's own entry runs the "
            "check exactly once (round=%s)", round_number,
        )
        return None
    # 血统/合并的身份口径与执行器**同一处**：本轮是不是续跑同一轮实例，
    # 问的是实例记录里有没有自己的 head_sha —— 不是轮次号，也不是
    # ``resume``。问的时机也一样：必须在 ``start_verification_round``
    # 写下 head_sha **之前**问。
    #
    # 读不出来（agent 上没有这个口径、或者它抛了）→ **全新一轮**：全新一轮
    # 会 sync，而 sync 出来的树至少是能验的；反过来把全新一轮当成续跑，就
    # 会让它在一棵落后的树上验。安全的一侧。
    continues_instance = False
    _continues = getattr(agent, "_round_continues_existing_instance", None)
    if callable(_continues):
        try:
            continues_instance = bool(_continues(instance))
        except Exception:  # noqa: BLE001 — 读不出来就是「全新一轮」
            continues_instance = False
    agent._current_round_instance = instance
    # The round number the agent is **in**: the conflict's repair task is
    # allocated against it (``next_repair_seq_base``), so it has to be
    # this round's number and not the one the agent carried from an
    # earlier round.
    if round_number:
        agent._current_round = int(round_number)
    agent._base_drift_sync_skipped_this_round = continues_instance
    # **先占标记，再跑检查**：标记是子进程唯一能看到的「这一轮已经查过了」
    # 的凭据。先跑后写，写不进去就等于没跑过 —— 子进程会再跑一次（两次
    # 合并）。标记写不进去 → 这一侧**不跑**检查，交给执行器按旧路跑一次。
    claimed = mark_round_preflight_done(
        scope_dir, instance, merge=not continues_instance,
    )
    if not claimed:
        _server.logger.warning(
            "[verification_loop] the round's preflight marker could not be "
            "written (instance=%s) — the loop's preflight is skipped, so "
            "the executor's own entry runs the check exactly once",
            instance,
        )
        return None
    # The agent's **own** entry into the check — the same one the round
    # uses, so the two sides cannot drift apart.
    try:
        blocked = entry()
    except Exception:
        # 检查自己炸了：标记不能留着 —— 它说的是「查过了」，而这一轮其实
        # 没查成。留着它，后面续跑同一实例的一轮会因此跳过检查。
        clear_round_preflight_marker(scope_dir, instance)
        raise
    if blocked is not None:
        # 这一轮被拒绝了：标记同样要撤掉 —— 它说的是「查过了、这一轮可以
        # 继续」，而这一轮没有继续。留着它，后面续跑同一实例的一轮会因此
        # **跳过**血统自检。
        clear_round_preflight_marker(scope_dir, instance)
        # 被拒绝的报告要落到读者看的那份文件里（与执行器那条路一样）。
        _persist_blocked_preflight_report(agent, blocked)
        return blocked
    # The check ran and the round may go on: the marker says so, so the
    # executor's entry does not run it a second time.
    return None


# ---------------------------------------------------------------------------
# Giving an unmeasured round its number back (2026-11-01)
# ---------------------------------------------------------------------------
#
# The auto-loop writes the round number BEFORE it dispatches the round
# (``init_round(plan_id, round_n=next)``), and ``init_round`` only ever
# moves the counter forward.  Two preflights can block a round after
# that write and before a single verification point is dispatched:
#
#   * the base-drift preflight — the branch drifted away from its base
#     and merging the base back left conflicts (§2);
#   * the service preflight — the round's services were not usable (§3).
#
# Both refusals produce an EMPTY report: the preflight runs before the
# verification plan is even generated, so nothing was measured.  The
# round number was already spent, so the plan burned one of its rounds
# on a turn that never looked at the product.
#
# This is the way back.


def _release_unverified_round(
    plan_id: str, round_num: int, reason: str, report: Any = None,
) -> bool:
    """Hand a round number back — the round never measured anything.

    2026-11-01 (verification convergence, §2 / §3): asks
    :meth:`VerificationRepository.release_round` (task 6) to rewind the
    counter by exactly one and to record WHY in
    ``executor_state["released_rounds"]``, so the audit trail survives
    the rewind instead of vanishing together with the number.

    The caller's responsibility: only call this for a round that
    dispatched NO verification point.  A round that measured something
    has a verdict, and a verdict owns its round number — releasing that
    one would hand back work that was actually done.

    2026-11-15: that responsibility is no longer the caller's alone.
    ``report`` is the round's own report; when the caller hands it
    over, the helper checks it itself: a report that carries a verdict
    about the deliverable (PASSED / FAILED / PARTIAL) means the round
    measured something, and the release is REFUSED — ``False``, and the
    repository is never asked.  The rule is now an invariant of the
    helper instead of a promise the four call sites have to keep.

    Best-effort, like every other state write in this module: a release
    that cannot land (no row, or the row already moved on) is a warning,
    never an exception.  The terminal verdict the blocked round already
    wrote has to stand either way — the release only gives the NUMBER
    back.

    Returns ``True`` when the number went back, ``False`` otherwise.
    """
    # 2026-11-15: the "only a round that measured nothing may be
    # released" rule, enforced here rather than left to the caller.
    if report is not None:
        # The same reader the decision helper uses (see
        # ``_round_release_reason``): the round's own results, or the
        # last round snapshot when the orchestrator moved them there.
        entries = _round_verification_entries(report)
        statuses = {
            str(entry.get("status") or "").upper() for entry in entries
        }
        if statuses & _ROUND_VERDICT_VP_STATUSES:
            _server.logger.warning(
                "[verification_round_release] round %d was NOT released "
                "plan=%s reason=%s — the round measured something "
                "(%s), and a verdict owns its round number",
                round_num, plan_id, reason,
                ", ".join(sorted(statuses & _ROUND_VERDICT_VP_STATUSES)),
            )
            return False

    released = False
    try:
        from state_machine.db.connection import open as _open_db
        from state_machine.db.schema import migrate as _migrate
        from state_machine.repositories.verification_repository import (
            VerificationRepository as _VerifRepo,
        )

        conn = _open_db(_server._state_db_path())
        try:
            _migrate(conn)
            released = bool(
                _VerifRepo(conn).release_round(plan_id, round_num, reason)
            )
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001 — a closed handle is a closed handle
                pass
    except Exception as exc:  # noqa: BLE001 — a release must never break a round
        _server.logger.warning(
            "[verification_round_release] could not release round %d "
            "plan=%s reason=%s: %s",
            round_num, plan_id, reason, exc,
        )
        return False

    if not released:
        _server.logger.warning(
            "[verification_round_release] round %d was NOT released "
            "plan=%s reason=%s — the row is gone, or it already moved on",
            round_num, plan_id, reason,
        )
        return False

    _server.logger.info(
        "[verification_round_release] round %d released plan=%s reason=%s",
        round_num, plan_id, reason,
    )
    # The operator reads the plan's own execution.log; the database row
    # is not where they look for "what happened to round N".
    try:
        from execution_logger import get_logger

        plan_logger = get_logger(plan_id=plan_id)
        if plan_logger is not None:
            plan_logger.info(
                "round_released",
                f"round {round_num} released: {reason}",
                data={
                    "plan_id": plan_id,
                    "round": round_num,
                    "reason": reason,
                },
            )
    except Exception:  # noqa: BLE001 — a log line must never break a round
        pass
    return True


# ---------------------------------------------------------------------------
#
# §3: a round that measured nothing must not consume a round number.
#
# The round number is written BEFORE the round is dispatched, so every
# round a plan runs spends one of its rounds — including the rounds
# that produced no verdict at all.  Two plans were caught doing exactly
# that (§3): both are named ``<plan-id>`` here — their real ids are
# private and do not belong in the source — and both ran a round that
# came out ``overall=SKIPPED`` with nothing measured, so the number was
# eaten anyway.
#
# ``_round_release_reason`` is the decision.  It reads the
# orchestrator's cycle result and the round's report and answers one
# question: did this round measure anything?  ``None`` means "yes" —
# the round keeps its number, because a verdict owns the round it was
# produced in.  A string is the reason the number goes back, and the
# auto-loop hands that string to ``_release_unverified_round`` (above),
# which rewinds the counter and records the reason in
# ``executor_state["released_rounds"]``.

#: A verification point that carries a verdict about the deliverable.
#: Such a point means the round measured something.
_ROUND_VERDICT_VP_STATUSES = frozenset({"PASSED", "FAILED", "PARTIAL"})

#: A verification point that carries no verdict: it was skipped or it
#: was blocked.
_ROUND_UNJUDGED_VP_STATUSES = frozenset({"SKIPPED", "BLOCKED"})


def _round_verification_entries(report: Any) -> List[Dict[str, Any]]:
    """The verification entries of the round that just ran.

    The round's own results live in the report's top-level
    ``verification_results``.  When the orchestrator rebuilt the report
    at end-of-round they may have been moved into the last round
    snapshot instead (``rounds[-1].results``) — the same fallback the
    auto-loop uses when it counts this round's failures.

    An empty list means the round dispatched no verification point (or
    none of them reported) — that is the "0 VP" shape of §3.
    """
    if not isinstance(report, dict):
        return []
    top_level = report.get("verification_results")
    if isinstance(top_level, list) and top_level:
        return [entry for entry in top_level if isinstance(entry, dict)]
    rounds = report.get("rounds")
    if isinstance(rounds, list) and rounds:
        last_round = rounds[-1]
        if isinstance(last_round, dict):
            last_results = last_round.get("results")
            if isinstance(last_results, list) and last_results:
                return [
                    entry for entry in last_results if isinstance(entry, dict)
                ]
    return []


def _round_release_reason(
    result: Dict[str, Any], report: Dict[str, Any],
) -> Optional[str]:
    """Why the round that just ran should hand its number back.

    Returns the release reason, or ``None`` when the round keeps its
    number.

    The checks run in the order of what the round actually did:

    1. a VP that carries a verdict (PASSED / FAILED / PARTIAL) means
       the round measured something — the number stays, whatever the
       overall status says;
    2. ``overall=SKIPPED`` means the round judged nothing — even when
       it carries VP rows, because a skipped or a blocked VP is not a
       verdict;
    3. VP rows that are all skipped or blocked say the same thing
       without an overall status to back it up;
    4. ``environment_blocked`` means the environment took the round out
       before anything was measured.

    The two reasons are not interchangeable: the operator reads them in
    ``executor_state["released_rounds"]`` and has to be able to tell
    "the environment refused this round" from "this round judged
    nothing".
    """
    if not isinstance(result, dict) or not isinstance(report, dict):
        return None

    entries = _round_verification_entries(report)
    statuses = {str(entry.get("status") or "").upper() for entry in entries}

    # 1. A verdict owns the round it was produced in.
    if statuses & _ROUND_VERDICT_VP_STATUSES:
        return None

    # 2. The round's own verdict says it measured nothing.
    overall = str(report.get("overall_status") or "").upper()
    if overall == "SKIPPED":
        return "round_judged_nothing"

    # 3. Every VP was skipped or blocked — no verdict anywhere.
    if statuses and statuses <= _ROUND_UNJUDGED_VP_STATUSES:
        return "round_judged_nothing"

    # 4. The environment took the round out.
    if result.get("environment_blocked") is True:
        return "environment_blocked"

    return None


#: The event a round blocked by a base-drift conflict writes before it
#: hands the plan to the executor.
BASE_DRIFT_ROUND_BLOCKED_EVENT = "base_drift_round_blocked"

#: The status the blocked-round envelope carries.
BASE_DRIFT_ROUND_BLOCKED_STATUS = "base_drift_blocked"

#: Who recorded the blocked-round envelope.  The marker is what tells
#: ``repair_stale_terminal_state`` that this row is NOT a half-written
#: terminal verdict — a blocked round is re-run, not healed.
BASE_DRIFT_ROUND_BLOCK_RECORDER = "_base_drift_round_block"

#: The key the consecutive-empty-repair counter lives under, inside the
#: plan's ``executor_state`` blob.
#:
#: It is in ``executor_state`` rather than in a column of its own because
#: that column is the one that survives a round boundary: the released-round
#: ledger (``released_rounds``) lives there, and so does this counter.
#:
#: 2026-12-12 (the empty-dispatch incident, second pass): the counter used
#: to live in the blocked-round envelope (``plan_verification.results``),
#: and :meth:`VerificationRepository.init_round` clears **that** column on
#: every round.  So every round read the counter back as zero, the bound
#: was never reached, and the guard was a guard in name only.  The counter
#: now lives where ``init_round`` does not reach.
BASE_DRIFT_EMPTY_REPAIRS_KEY = "base_drift_empty_repairs"

#: The verification status a round carries while it is RUNNING.
#:
#: It is the only status the zero-progress guard may count an empty repair
#: in: a round that is parked (the providers ran out of quota) or that
#: already reached a verdict is not a round that ran, so an empty repair
#: is not something it did — and its row is not the guard's to write.
BASE_DRIFT_RUNNING_STATUS = "running"

#: How many consecutive base-drift repairs may drain nothing before the
#: plan is stopped and a human is asked.
#:
#: 2026-12-12 (the empty-dispatch incident): the round was blocked by a
#: base-drift conflict, a merge task was handed to the executor, the
#: executor found an empty queue, reported "All tasks completed!", and
#: exited successfully — ten times over, in a loop, while the plan made
#: no progress at all.  Nothing in the chain could see that, because
#: every individual round looked like a success.
#:
#: Three is enough to tell "the base moved once and the merge needed a
#: second attempt" from "nobody is ever going to merge this": the first
#: two still get a chance, and the third asks a human instead of burning
#: the rest of the budget.
MAX_BASE_DRIFT_EMPTY_REPAIRS = 3

#: The ``stop_reason`` a plan that never got its base merged carries.
#:
#: It is its own word rather than ``base_drift_conflicts`` because the
#: two say different things: ``base_drift_conflicts`` says "the branch
#: is in conflict and there was nothing to repair it with", while this
#: one says "there WAS something to repair it with, and the repair
#: executor never touched it, three times in a row".
BASE_DRIFT_NEVER_PROGRESSED_STOP_REASON = "base_drift_never_progressed"

#: The ``stop_reason`` a pause leaves behind when its kill did NOT land.
#:
#: 2026-12-13 (third review round): the pause sets the cooperative cancel
#: flag FIRST and kills afterwards.  When the kill does not land, the
#: executor goes back to running and the record says so — the plan is
#: STILL running, the work did not stop.  The flag alone would make the
#: guard read that as "the operator stopped this round" and skip the
#: count; the round did run, so its empty repair IS something the round
#: did.  This is the one reason that means "the pause did not take".
BASE_DRIFT_PAUSE_KILL_INCOMPLETE_REASON = "pause_kill_incomplete"


def _base_drift_empty_repair_count(plan_id: str) -> int:
    """How many consecutive base-drift repairs this plan has seen do nothing.

    The count is read out of the plan's ``executor_state`` blob — the
    column that survives a round boundary, so the counter is still there
    when the next round asks.  (It used to live in the blocked-round
    envelope, and ``init_round`` clears that envelope on every round:
    every round read the counter back as zero and the bound it feeds was
    never reached.  See :data:`BASE_DRIFT_EMPTY_REPAIRS_KEY`.)

    A count that cannot be read is ``0``: the guard then behaves as if
    this is the first empty repair, which is the safe direction (a
    missing counter must not be read as "already gave up").
    """
    try:
        conn, _routing, verif = _server._open_verification_state()
        try:
            row = verif.current(plan_id) or {}
        finally:
            if conn is not None:
                conn.close()
    except Exception:  # noqa: BLE001 — a lost counter is not a block
        return 0
    state = row.get("executor_state")
    if not isinstance(state, Mapping):
        return 0
    try:
        return max(0, int(state.get(BASE_DRIFT_EMPTY_REPAIRS_KEY) or 0))
    except (TypeError, ValueError):
        return 0


def _record_base_drift_empty_repair(plan_id: str, count: int) -> None:
    """Write the consecutive-empty-repair counter into ``executor_state``.

    The write touches ONE key of ONE column.  The round's status, its
    stop reason and its envelope are not this counter's business — and
    they used to be: the counter was written through ``mark_round_blocked``,
    which also rewrote the stop reason, so a round parked for quota had
    its park reason rewritten into ``base_drift_conflicts`` by a repair
    that never even ran.

    Best-effort, like every other state write in this module: a counter
    that cannot be written is logged, never raised into the round.

    2026-12-13 (third review round): the write itself answers whether it
    landed (:meth:`VerificationRepository.merge_executor_state` returns
    ``False`` when the plan has no verification row), and that answer was
    thrown away — so a counter that could not be written was a silence:
    the count stayed at zero, the guard never reached its bound, and
    nothing said why.  A ``False`` is now a warning that names the plan,
    the verification point the merge belongs to and the attempt, and it
    still does not block the round.
    """
    landed = False
    try:
        conn, _routing, verif = _server._open_verification_state()
        try:
            landed = bool(verif.merge_executor_state(
                plan_id, BASE_DRIFT_EMPTY_REPAIRS_KEY, int(count),
            ))
        finally:
            if conn is not None:
                conn.close()
    except Exception:  # noqa: BLE001 — a lost counter never blocks
        _server.logger.exception(
            "[base_drift] the empty-repair counter could not be written "
            "plan=%s", plan_id,
        )
        return
    if not landed:
        _server.logger.warning(
            "[base_drift] the empty-repair counter could not be written "
            "(plan=%s, vp=%s, attempt=%s) — the plan has no verification "
            "row, so the count stays where it was and the empty repair "
            "is not counted",
            plan_id, base_drift.BASE_DRIFT_VP_ID, int(count),
        )


def _reset_base_drift_empty_repair_streak(plan_id: str) -> None:
    """End the streak of empty repairs: the base-drift episode is over.

    2026-12-12 (second review round).  The counter counts CONSECUTIVE
    empty repairs, but only the guard's own "the merge was observed to
    advance" reset used to clear it.  A streak that outlived the episode
    it belonged to was a stale number: two empty repairs, then the base
    was aligned by hand (or the plan passed and drifted again later) —
    the next episode's FIRST empty repair landed on three and stopped
    the plan, although the docstring promises the first two chances.

    The streak ends with the episode, and the episode ends in several
    places:

    * the close gate finds the branch in sync with its base — the
      conflict is gone, so there is nothing left to repair;
    * the plan reaches its own terminal (it completed, or it entered
      the finishing stage) — the plan is not in a base-drift episode at
      all any more;
    * the close gate ends the round without a repair (a dirty tree, a
      failed merge, a conflict that became no task) — the episode is
      over, whatever ended it;
    * the guard itself gave up (three empty repairs in a row) — the
      chain stops here, and a plan that is resumed starts a NEW episode.

    2026-12-13 (third review round): only the first two of those ended
    the streak, so a streak could outlive the episode it belonged to and
    the next episode's FIRST empty repair landed on the bound and
    stopped the plan.  Every exit that ends the episode now ends the
    streak with it.

    Both hooks live in this module and both use the counter's own
    storage, so no new cross-module state is introduced.  A streak that
    is already zero is left alone: the write costs a row update and
    there is nothing to clear.
    """
    if _base_drift_empty_repair_count(plan_id) <= 0:
        return
    _record_base_drift_empty_repair(plan_id, 0)


def _base_drift_round_may_be_counted(plan_id: str) -> bool:
    """May this round's empty repair be counted at all?

    The guard asks this question BEFORE it counts, because two of the
    statuses a round can be in are not "a round that ran":

    * ``waiting_for_quota`` — the round parked because every provider
      ran out of quota.  Nothing about the merge was even attempted, so
      an empty repair is not something this round did; and the counter's
      write would land on a row that is not the guard's to change — the
      park reason says why the round stopped, and a counter must not
      rewrite it.
    * a terminal status (``passed`` / ``failed`` / ``loop_stopped``) — the
      round already reached a verdict, and a verdict is not a round that
      may be counted against.

    So: only a ``running`` round may be counted.  Everything else is
    skipped, and the row is not touched.
    """
    try:
        conn, _routing, verif = _server._open_verification_state()
        try:
            row = verif.current(plan_id) or {}
        finally:
            if conn is not None:
                conn.close()
    except Exception:  # noqa: BLE001 — a row that cannot be read is not counted
        return False
    status = str(row.get("verification_status") or "")
    if status != BASE_DRIFT_RUNNING_STATUS:
        _server.logger.warning(
            "[base_drift] the round is not running (plan=%s, status=%s) — the "
            "empty repair is not counted and the row is left alone",
            plan_id, status or "<no row>",
        )
        return False
    if _base_drift_operator_interrupted(plan_id):
        _server.logger.warning(
            "[base_drift] the operator stopped or paused the round "
            "(plan=%s) — an empty repair is not something this round did, "
            "and the row is left alone",
            plan_id,
        )
        return False
    return True


#: The ``stop_reason`` values the OPERATOR's own hands leave on the
#: execution record.
#:
#: ``paused`` / ``pausing`` / ``user_requested`` are the pause and the
#: stop: the work was halted on purpose, and it halted.  The
#: shutdown's own reason is deliberately NOT here — a server that went
#: down is not a person's decision about this plan, and the round it
#: interrupted is a round that ran.  ``pause_kill_incomplete`` is not
#: here either: that pause did not land, so the plan is still running.
_BASE_DRIFT_OPERATOR_STOP_REASONS = frozenset({
    "paused",
    "pausing",
    "user_requested",
})


def _base_drift_operator_interrupted(plan_id: str) -> bool:
    """Did the operator stop or pause this round?

    2026-12-12 (second review round).  A pause is the operator's own
    stop, and it left the round's row saying ``running`` — the pause
    writes no verification status.  The guard read that as "a round that
    ran" and counted an empty repair for it, so three pauses and
    resumes were enough to stop the plan and ask a human about a merge
    the operator had killed on purpose.

    Two witnesses are asked, and both of them have to be checked because
    they answer different halves of the question:

    * the cooperative cancel flag — the verification ``/stop`` path
      flips it and ``/start`` clears it, so it is fresh per round;
    * the execution record's own ``status`` / ``stop_reason`` — the
      pause path writes ``stopped`` / ``paused`` on it.

    The record is reseeded by every repair dispatch BEFORE the executor
    is spawned (``status="running"``, ``stop_reason=None``), so what it
    says here is this round's, and not a previous round's.

    2026-12-13 (third review round).  The EXECUTOR's own terminal state
    decides, and the cancel flag is only the auxiliary witness.  The
    order matters, because the pause path sets the flag FIRST and kills
    afterwards: when the kill does not land, the flag says "stopped"
    while the executor went back to running and the plan is still going.
    The old order believed the flag, so that round was read as "the
    operator stopped it" and its empty repair was NOT counted — the
    guard could not count a round that was still running.

    So the record is read first, and it answers in this order:

    * ``pause_kill_incomplete`` — the pause did not take: the work is
      still running, this round DID run, and an empty repair is
      something this round did.  It is counted;
    * ``stopped`` / ``paused`` with one of the operator's own reasons —
      the work was halted on purpose and it halted: not counted;
    * no terminal state of its own — the cooperative cancel flag answers.
    """
    status = ""
    reason = ""
    try:
        with _server._execution_state_lock:
            state = _server._execution_state.get(plan_id) or {}
            status = str(state.get("status") or "")
            reason = str(state.get("stop_reason") or "")
    except Exception:  # noqa: BLE001 — an unreadable record is not a stop
        status = ""
        reason = ""
    if reason == BASE_DRIFT_PAUSE_KILL_INCOMPLETE_REASON:
        # The kill did not land: the plan is still running, so this round
        # ran, and an empty repair is something this round did.
        return False
    if (
        status in ("stopped", "paused")
        and reason in _BASE_DRIFT_OPERATOR_STOP_REASONS
    ):
        return True
    # The executor has no terminal state of its own — the cooperative
    # cancel flag is the auxiliary witness.
    try:
        import verification_cancel as _vc
        return bool(_vc.is_cancelled(plan_id))
    except Exception:  # noqa: BLE001 — no flag means no flag
        return False


#: The task statuses that mean the executor TOOK the merge task.
#:
#: 2026-12-12: the test used to be "the status is not ``pending``", which
#: counted ``voided`` and ``superseded`` as progress — and the executor
#: never runs those two (their premise was revoked), so a revoked row
#: looked like a merge that happened and cleared the streak.
#:
#: The set below is the statuses that mean "the executor picked this task
#: up": it is running it, it ran it, it lost it, or it decided against it.
#: Everything else means the merge did NOT happen:
#:
#: * ``pending`` — queued, never picked up (the empty dispatch);
#: * ``voided`` / ``superseded`` / ``obsolete`` — the premise was revoked;
#:   the executor will never schedule them again.
_BASE_DRIFT_TASK_TAKEN_STATUSES = frozenset({
    "in_progress",
    "running",
    "breakdown_in_progress",
    "completed",
    "failed",
    "skipped",
})


def _base_drift_merge_progressed(plan_id: str, repair_task_id: str) -> bool:
    """Did the repair executor actually take the base-drift merge task?

    The signal is the **task's own status** after the executor exited,
    not the executor's exit code: an executor that found an empty queue
    exits 0, exactly like one that merged the base and ran the probe.

    * ``pending`` — the task was **never picked up**.  This is the empty
      dispatch.
    * the row is gone, or unreadable — the executor could not see it at
      all.  Same thing.
    * a revoked row (``voided`` / ``superseded`` / ``obsolete``) — the
      executor will never run it, so the merge did not happen either.
    * ``in_progress`` / ``completed`` / ``failed`` / ``skipped`` — the
      executor touched it.  That is progress, whatever its outcome: a
      merge that failed is a merge that ran, and the retry bound is what
      governs it.
    """
    try:
        from verification_agent import base_drift_merge_task_status
    except Exception:  # noqa: BLE001 — no reader means no claim
        return False
    try:
        status = base_drift_merge_task_status(plan_id, repair_task_id)
    except Exception:  # noqa: BLE001 — a failed read is not a claim
        return False
    if status is None:
        return False
    return status in _BASE_DRIFT_TASK_TAKEN_STATUSES


def _base_drift_zero_progress_guard(
    plan_id: str,
    repair_task_id: str,
    on_complete: Callable[[int], None],
    *,
    stop: Callable[[], None],
) -> Callable[[int], None]:
    """Wrap the repair callback: an empty merge must not open the next round.

    2026-12-12 (the empty-dispatch incident).  A round blocked by a
    base-drift conflict hands the plan to the executor; the executor
    drains the queue; the callback re-enters verification; the next round
    finds the same conflict and hands the plan to the executor again.
    Nothing in that chain asks whether the merge **happened** — and the
    answer was "no", every single time, while every round looked like a
    success.

    So the counter lives here: a repair that drained nothing is counted,
    and :data:`MAX_BASE_DRIFT_EMPTY_REPAIRS` of them in a row stop the
    plan (``stop``) instead of opening yet another round.

    A repair that DID drain something resets the count: the counter
    counts *consecutive* empty repairs, not empty repairs in total.

    The guard never swallows the callback it wraps — unless it stops the
    plan, which is the whole point.

    The count is taken over a round that was RUNNING.  A round that
    parked for quota did not run at all, so it is not counted, and the
    row is not written (see :func:`_base_drift_round_may_be_counted`).
    """
    def _guarded(returncode: int) -> None:
        if not _base_drift_round_may_be_counted(plan_id):
            # The round is not running — it is parked, or it already
            # reached a verdict.  An empty repair is not something this
            # round did, and the counter's write would land on a row
            # that is not the guard's to change.  The chain continues
            # exactly as it would have without the guard.
            on_complete(returncode)
            return
        progressed = _base_drift_merge_progressed(plan_id, repair_task_id)
        if progressed:
            # 2026-12-13 (third review round): the streak ends here — but
            # only if there IS one.  Writing the zero unconditionally took
            # a BEGIN IMMEDIATE and moved ``updated_at`` on every round
            # that made progress, for a counter that was already zero.
            # :func:`_reset_base_drift_empty_repair_streak` reads first
            # and writes only when there is something to clear.
            _reset_base_drift_empty_repair_streak(plan_id)
            on_complete(returncode)
            return
        count = _base_drift_empty_repair_count(plan_id) + 1
        _record_base_drift_empty_repair(plan_id, count)
        if count >= MAX_BASE_DRIFT_EMPTY_REPAIRS:
            _server.logger.error(
                "[base_drift] the merge task %r was not picked up %d times "
                "in a row (plan=%s) — the base is not going to be merged by "
                "retrying; stopping",
                repair_task_id, count, plan_id,
            )
            stop()
            return
        _server.logger.warning(
            "[base_drift] the merge task %r was not picked up (plan=%s, "
            "attempt %d of %d) — the round continues",
            repair_task_id, plan_id, count, MAX_BASE_DRIFT_EMPTY_REPAIRS,
        )
        on_complete(returncode)

    return _guarded


def _ask_human_about_base_drift_never_progressed(
    plan_dir: Path, plan_id: str, count: int, repair_task_id: str,
) -> str:
    """Ask a human about a base-drift merge that never ran.

    The plan's branch is in conflict with its base, the merge task was
    written, and the repair executor did not pick it up — three times in
    a row.  Retrying is not going to merge anything: something outside
    this loop has to decide what happens next.

    The answers are this scenario's own (:data:`BASE_DRIFT_NEVER_PROGRESSED_OPTIONS`),
    not the unusable-repair ones: the repair was never generated here, the
    merge task was written and nobody took it, so "retry the generation" is
    not on the table — and offering it made the recorded answer of an
    expired question a lie about what the code does.

    Fail-open in the same way as the other two HITL exits in this
    module: the terminal write that follows is not disturbed by a
    question that could not be created.  The imports live INSIDE the
    try for the same reason — a module that cannot be imported must not
    take the verdict down with it.

    Returns:
        The decision id, or ``""`` when no question was asked.
    """
    question = (
        f"the branch is in conflict with its base and the merge task "
        f"({repair_task_id}) was never picked up by the repair executor — "
        f"{count} times in a row. Retrying has stopped; the base has to be "
        f"reconciled by hand. What should happen to this plan?"
    )
    try:
        from hitl.models import DecisionRequest
        from hitl.service import create_decision
        from verification.orchestrator import (
            BASE_DRIFT_NEVER_PROGRESSED_DEFAULT_OPTION,
            BASE_DRIFT_NEVER_PROGRESSED_OPTIONS,
            VERIFICATION_DECISION_SOURCE,
        )

        request = DecisionRequest(
            plan_id=str(plan_id),
            source=VERIFICATION_DECISION_SOURCE,
            question=question,
            options=list(BASE_DRIFT_NEVER_PROGRESSED_OPTIONS),
            default_option=BASE_DRIFT_NEVER_PROGRESSED_DEFAULT_OPTION,
        )
        decision = create_decision(request, plan_dir)
        return str(getattr(decision, "decision_id", "") or "")
    except Exception:  # noqa: BLE001 — a question is not a verdict
        _server.logger.exception(
            "[base_drift] could not ask about the base-drift merge that "
            "never ran (plan=%s) — the terminal write proceeds as before",
            plan_id,
        )
        return ""


def _stop_base_drift_never_progressed(
    plan_id: str,
    plan_dir: Any,
    repair_task_id: str,
    round_token: Any = None,
) -> None:
    """Stop a plan whose base-drift merge never ran — and say why.

    The two writes are independent, and both are best-effort: the
    question goes to a human, and the verdict goes to the plan's state.
    A question that could not be created must not swallow the verdict,
    and a verdict that could not be written must not swallow the
    question.

    Each of the two is in its OWN try, for the same reason: the ask
    reaches into three other modules, and any of them may raise on a
    broken installation.  A raise there must not cost the plan its
    verdict — a plan that stopped without a verdict is a plan parked in
    ``blocked`` with nobody to pick it up.

    2026-12-13 (third review round): the streak of empty repairs ends
    HERE, before the chain stops.  The counter counts CONSECUTIVE empty
    repairs, and this is where the episode ends: a plan that is asked
    about and then resumed starts a NEW episode, which is owed the same
    first chances as any other.  Leaving the counter at the bound meant
    the resumed plan's FIRST empty repair stopped it again — the plan
    could never make progress even after a human had reconciled the
    base.
    """
    # The count is read BEFORE the streak is cleared: it is the number
    # the human is asked about ("... N times in a row"), and clearing
    # first would ask about zero.
    count = _base_drift_empty_repair_count(plan_id)
    _reset_base_drift_empty_repair_streak(plan_id)
    try:
        _ask_human_about_base_drift_never_progressed(
            plan_dir, plan_id, count, repair_task_id,
        )
    except Exception:  # noqa: BLE001 — a question is not a verdict
        _server.logger.exception(
            "[base_drift] the question about the merge that never ran "
            "could not be asked (plan=%s) — the terminal write proceeds",
            plan_id,
        )
    try:
        _record_verification_terminal(
            plan_id, "loop_stopped", BASE_DRIFT_NEVER_PROGRESSED_STOP_REASON,
            round_token=_round_token_of(round_token) or None,
        )
    except Exception:  # noqa: BLE001 — a lost verdict never raises back
        _server.logger.exception(
            "[base_drift] the terminal write for the merge that never ran "
            "failed (plan=%s)", plan_id,
        )


def _record_base_drift_round_block(
    plan_id: str,
    round_token: Any,
    blocked: Any,
    *,
    repair_task_id: str = "",
) -> None:
    """Write down that the round was blocked by a base-drift conflict.

    2026-11-13: the two hand-off points — the repair callback
    (:func:`_make_repair_on_complete`) and the auto-loop's own round —
    dispatched the base merge and returned, and the round row said
    **nothing**.  The next round therefore had no evidence that the
    previous one was blocked, and the round counter was bumped for a
    round that never ran.

    Two things are written, and they are independent:

    * the round row (``plan_verification``) — the stop reason
      ``base_drift_conflicts`` and an envelope naming the repair task
      the conflict became.  The row keeps its status and its round
      number: the round is *blocked*, not finished, and it is re-run
      under the SAME number (see ``mark_round_blocked`` and
      :func:`_plan_next_round`);
    * one audit event in the plan's own ``execution.log`` — the
      conflict's evidence, so an operator can read what blocked the
      round without opening the database.

    Both writes are best-effort.  An audit write that fails must not
    take the hand-off down with it: the merge is what unblocks the
    plan, and a plan whose audit trail has a hole is a smaller problem
    than a plan whose merge never ran.

    Args:
        plan_id: The plan whose round was blocked.
        round_token: The round's token — the event names it so the
            reader can tell which round the block belongs to.
        blocked: The conflict's own evidence (the blocked report).  It
            travels with the event; the row carries the reason.
        repair_task_id: The repair task the conflict became, when it
            became one.
    """
    envelope = {
        "status": BASE_DRIFT_ROUND_BLOCKED_STATUS,
        "stop_reason": BASE_DRIFT_CONFLICTS_STOP_REASON,
        "base_drift_repair_task_id": str(repair_task_id or ""),
        "recorded_by": BASE_DRIFT_ROUND_BLOCK_RECORDER,
    }
    evidence = dict(blocked) if isinstance(blocked, dict) else {}

    # 1) The round row.  ``mark_round_blocked`` keeps the round's
    #    status and its number — the round is blocked, not finished.
    try:
        conn, _routing_repo, verif_repo = _server._open_verification_state()
        try:
            verif_repo.mark_round_blocked(
                plan_id,
                reason=BASE_DRIFT_CONFLICTS_STOP_REASON,
                results=envelope,
            )
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001 — a lost handle is enough
                pass
    except Exception as exc:  # noqa: BLE001 — the audit write never blocks
        try:
            _server.logger.warning(
                "[base_drift] the blocked-round row did not land "
                "(plan=%s): %s", plan_id, exc,
            )
        except Exception:  # noqa: BLE001 — even the warning must not raise
            pass

    # 2) The audit event, in the plan's own execution log.  A plan
    #    whose directory is not there has no log to write to, and
    #    creating one would invent a plan — so the event is skipped and
    #    the row above still stands.
    try:
        plan_dir = _server._plan_dir(plan_id)
    except Exception:  # noqa: BLE001 — a bad plan id names no directory
        plan_dir = None
    if plan_dir is None or not Path(plan_dir).is_dir():
        return
    try:
        plan_logger = _verification_event_logger(Path(plan_dir))
        if plan_logger is not None:
            plan_logger.warning(
                BASE_DRIFT_ROUND_BLOCKED_EVENT,
                f"{BASE_DRIFT_CONFLICTS_STOP_REASON}: the round was blocked "
                f"by a base-drift conflict",
                data={
                    "plan_id": plan_id,
                    "status": BASE_DRIFT_ROUND_BLOCKED_STATUS,
                    "stop_reason": BASE_DRIFT_CONFLICTS_STOP_REASON,
                    "error_kind": BASE_DRIFT_CONFLICTS_STOP_REASON,
                    "reason_code": BASE_DRIFT_CONFLICTS_STOP_REASON,
                    "base_drift_repair_task_id": envelope[
                        "base_drift_repair_task_id"
                    ],
                    "round_token": _round_token_of(round_token),
                    "base_drift": evidence,
                },
            )
    except Exception as exc:  # noqa: BLE001 — the audit write never blocks
        try:
            _server.logger.warning(
                "[base_drift] the blocked-round event did not land "
                "(plan=%s): %s", plan_id, exc,
            )
        except Exception:  # noqa: BLE001 — even the warning must not raise
            pass


# ---------------------------------------------------------------------------
# The close gate — the base is aligned at the END of the verification
# ---------------------------------------------------------------------------
#
# 2026-12-01（基准对齐归验证，收尾只交付不合并）。事故的形状：验证在
# 分支树 A 上全绿，收尾阶段才把上游合进来，交付出去的树 B 从来没有被
# 验证过 —— B 上的门禁是红的。
#
# 所以「合入上游」这件事被搬到了**验证收口**：验证通过之后先看一眼分支
# 与上游是否一致，不一致就在这里合，**然后重新验证**。只有「基准与上游
# 一致 + 验证通过」这一对事实同时成立，收尾阶段才被允许开始；而收尾阶段
# 自己**不再执行任何 merge**（见 ``postprocess/executor.py``）。
#
# 闸门的位置有讲究：它在「本轮已作废」的检查**之后**、任何 routing CAS /
# 相位写入**之前**。合入上游会改树 —— 一个已经作废的轮次没有资格改这棵树
# （那是别的轮次的地盘），而一次 CAS / 相位写入会把「这一轮结束了」这件事
# 写死在案：闸门要在「结束」被写下来之前问出「树是不是对齐了」。
#
# 闸门**只对声明了要求书的计划生效**（``has_postprocess_spec``）：没有
# 要求书的计划没有收尾阶段，也就没什么可交付的树 —— 它们的行为一个字都
# 没变。

#: 收口闸门合并了上游时写下的审计事件名。
BASE_DRIFT_CLOSE_MERGED_EVENT = "verification_close_base_merged"

#: 收口闸门启动的那一轮的理由 —— 这一轮是**因为基准对齐**才跑的。
BASE_DRIFT_REVERIFY_REASON = "base_drift_reverify"

#: 工作树不干净时收不了口：基准没法合进去，交付的树也不是被验证过的那棵。
BASE_DRIFT_DIRTY_TREE_STOP_REASON = "base_drift_dirty_tree"

#: 基准对齐这件事自己失败了（git 叫不动、ref 读不出来……）。
BASE_DRIFT_FAILED_STOP_REASON = "base_drift_failed"

#: 轮次预算用完了 —— 这一轮对齐用的轮次占的是正常的轮次预算。
BASE_DRIFT_REVERIFY_EXHAUSTED_STOP_REASON = (
    "base_drift_reverify_max_rounds_reached"
)


def _base_drift_payload(report: Any) -> Dict[str, Any]:
    """基准漂移报告的 JSON 形态 —— 事件与证据都用它。

    报告自己的 ``to_dict`` 是它的契约；一个替身（测试里的假报告）没有
    契约，就按字段一个一个读出来。
    """
    to_dict = getattr(report, "to_dict", None)
    if callable(to_dict):
        try:
            data = to_dict()
        except Exception:  # noqa: BLE001 — 坏报告不是致命的
            data = None
        if isinstance(data, dict):
            return dict(data)
    if isinstance(report, Mapping):
        return dict(report)
    return {"status": str(getattr(report, "status", "") or "")}


def _record_base_drift_close_merge(
    plan_id: str,
    plan_dir: Any,
    report: Any,
    round_token: Any,
) -> None:
    """写下「收口闸门合并了上游」这件事。

    合并前后的两个 HEAD sha 与基准 sha 都在事件里：合了上游这件事会改
    树，而这一轮验证的结论是关于**合之前**那棵树的 —— 读事件的人要能
    自己看见「树变了」这个事实。

    写事件永远不阻塞：审计写不进去是一条洞，不是把计划带下去的理由。
    """
    payload = _base_drift_payload(report)
    try:
        directory = Path(plan_dir)
    except (TypeError, ValueError):
        return
    if not directory.is_dir():
        return
    try:
        plan_logger = _verification_event_logger(directory)
        if plan_logger is None:
            return
        plan_logger.warning(
            BASE_DRIFT_CLOSE_MERGED_EVENT,
            "the close gate merged the base into the branch — the round "
            "has to run again on the merged tree",
            data={
                "plan_id": plan_id,
                "status": str(payload.get("status") or ""),
                "base_ref": str(payload.get("base_ref") or ""),
                "base_sha": str(payload.get("base_sha") or ""),
                "head_before": str(payload.get("head_before") or ""),
                "head_after": str(payload.get("head_after") or ""),
                "merge_commit": str(payload.get("merge_commit") or ""),
                "behind": payload.get("behind"),
                "ahead": payload.get("ahead"),
                "round_token": _round_token_of(round_token),
                "base_drift": payload,
            },
        )
    except Exception as exc:  # noqa: BLE001 — 审计写不进去不阻塞收口
        try:
            _server.logger.warning(
                "[base_drift] the close-gate merge event did not land "
                "(plan=%s): %s", plan_id, exc,
            )
        except Exception:  # noqa: BLE001 — 连这条 warning 都不许抛
            pass


def _verification_round_budget(plan_id: str) -> int:
    """这个计划的轮次预算 —— 它建立时定下的那个上限。

    上限是不可变的（见 :func:`_plan_next_round`）：这一轮对齐用的轮次占
    的是**正常**的轮次预算，所以预算用完了就按现有的语义结束。
    """
    row: Any = None
    try:
        conn, _routing, verif = _server._open_verification_state()
        try:
            row = verif.current(plan_id)
        finally:
            if conn is not None:
                conn.close()
    except Exception:  # noqa: BLE001 — 读不到预算就用缺省值
        row = None
    if isinstance(row, Mapping):
        try:
            value = int(row.get("max_rounds") or 0)
        except (TypeError, ValueError):
            value = 0
        if value > 0:
            return value
    return int(_server.DEFAULT_MAX_VERIFICATION_ROUNDS)


def _ensure_base_drift_repair_task(
    plan_id: str,
    plan_dir: Any,
    project_dir: Any,
    round_number: int,
    report: Any,
) -> str:
    """把冲突变成一条**执行器读得到**的修复任务。

    2026-12-12（base-drift 空派单事故）：这条路的父进程是**权威库**的持有者
    —— 执行器读的就是它（``config_paths.resolve_state_db_path()`` 解析到的
    那一份）。而验证 worker 跑在自己的**沙箱拷贝**里
    （``routes/verification.py`` 的 ``_worker_sandbox_db``）：它写进去的那条
    合并任务落在 ``/var/folders/…/pdt-verification-worker-*/worker-scratch.db``，
    随 worker 一起被丢掉。父进程再拿那条 id 去派执行器，执行器读到的只有
    ``tasks.json`` 里那几十条终态任务，于是「Filtered N terminal tasks」
    「All tasks completed!」退出 0 —— 一轮看起来修过东西、其实什么都没修，
    下一轮再来一次，永远不停。

    所以这条任务由**父进程**写：写进执行器读的那一份库，写完**读回来**确认
    读得到（读不到就不算有任务），把那个 id 交出去。冲突变成任务仍然只有
    一份实现（``verification_agent`` 那一份，连同它的收敛守卫）—— 这里只是
    把它放在有权威库的那一侧调用。

    Returns:
        那条任务的 id；写不进去、或写进去读不回来时是 ``""``。
    """
    try:
        from verification_agent import Orchestrator as _AgentOrchestrator
    except Exception:  # noqa: BLE001 — 拿不到 agent 就先不生成任务
        _server.logger.warning(
            "[base_drift] the verification agent could not be loaded — no "
            "conflict repair task is written (plan=%s)", plan_id,
        )
        return ""

    class _BaseDriftStub:
        """agent 的那个方法要读的属性，仅此而已。

        ``_base_drift_field`` 是 ``Orchestrator`` 上的一个 **staticmethod**，
        替身没有它 —— 少了这一条，agent 走到读任务 id 那一步就抛
        ``AttributeError``，整条路静悄悄地退化成「没有任务」。收口闸门原来
        的替身就少了它（2026-12-12 发现）。
        """

        _base_drift_field = staticmethod(_AgentOrchestrator._base_drift_field)

        def __init__(self) -> None:
            self.plan_dir = Path(plan_dir)
            self.project_dir = project_dir
            self._current_round = int(round_number or 0)

    try:
        task_id = _AgentOrchestrator._persist_base_drift_repair_task(
            _BaseDriftStub(), report,
        )
    except Exception as exc:  # noqa: BLE001 — 丢一条任务不许把轮次带下去
        _server.logger.warning(
            "[base_drift] the conflict repair task could not be written "
            "(plan=%s): %s", plan_id, exc,
        )
        return ""
    return str(task_id or "")


def _start_base_drift_reverify_round(
    plan_id: str,
    plan_dir: Any,
    project_dir: Any,
    round_num: int,
    *,
    tool: Optional[str] = None,
    round_token: Any = None,
    outcome: "Optional[_VerificationLoopOutcome]" = None,
) -> Optional[str]:
    """树变了（上游合进来了）—— 下一轮验证从这里开始。

    2026-12-01：这一轮通过的结论是关于**合之前**那棵树的。树变了，结论
    就不再关于将被交付的那棵树，所以必须**重新验证**一轮。

    下一轮走的是**修复轮启动下一轮的那条路**
    （:func:`_make_repair_on_complete`）：它已经会起一轮新的验证、判它、
    判红就接着走修复链。复用它而不是另写一份，是为了让「再跑一轮」在
    这个代码库里只有一种做法。

    这一轮占**正常**的轮次预算：轮次是 ``round + 1``，预算用完了就按现有
    的语义结束（返回停止原因，由调用方写下终态）。

    2026-12-13（第三轮评审）：这一轮是**同步**跑完的 —— ``on_complete(0)``
    在这条路上就是把下一轮从头跑到它的出口为止。跑完之后只有两种结局：
    下一轮**派了活出去**（合并执行器还在跑 → 这一轮是交出去，不是结束），
    或者下一轮**自己结束了**（它写下终态 → 这一轮真的结束了，该收服务、
    该把相位落定）。

    以前这两种结局在调用方看来是一样的（都被标成 hand-off），于是同步跑完
    的那一支：服务没人收、相位停在 ``executing``。现在下一轮**自己**报告它
    是哪一种（见 :func:`_make_repair_on_complete` 的 ``outcome`` 参数），
    调用方照它说的办。

    Args:
        outcome: 这一轮结束时写「交出去还是结束」的记录。传 ``None`` 的
            调用方拿不到这个信息 —— 它只能知道「下一轮起过了」。

    Returns:
        ``None`` —— 下一轮已经起了；或者一个停止原因（预算用完了）。
    """
    next_round = int(round_num) + 1
    max_rounds = _verification_round_budget(plan_id)
    if next_round > max_rounds:
        _server.logger.warning(
            "[base_drift] the close gate merged the base, but the round "
            "budget is spent (round %d would exceed max_rounds=%d) — "
            "the plan stops plan=%s",
            next_round, max_rounds, plan_id,
        )
        return BASE_DRIFT_REVERIFY_EXHAUSTED_STOP_REASON

    # 这一轮的 dispatch 绑定：理由写明它**为什么**跑 —— 是基准对齐。
    _record_dispatch_bindings(
        plan_dir, plan_id, reason=BASE_DRIFT_REVERIFY_REASON,
    )

    # 让这一行落在轮次行上：修复轮启动下一轮时算的是「当前轮次 + 1」。
    try:
        conn, _routing, verif = _server._open_verification_state()
        try:
            verif.init_round(
                plan_id, round_n=int(round_num), max_rounds=max_rounds,
            )
        finally:
            if conn is not None:
                conn.close()
    except Exception:  # noqa: BLE001 — 写不上就按现有的行算
        pass

    # 2026-12-13（第三轮评审）：``outcome`` 交给下一轮自己填 —— 它跑完
    # 之后只有两种结局（派了活出去 / 自己结束了），由它自己知道，调用方
    # 只照它写的办。
    on_complete = _make_repair_on_complete(
        plan_id, project_dir, tool, round_token=round_token, outcome=outcome,
    )
    on_complete(0)
    return None


def _handle_close_base_drift_conflicts(
    plan_id: str,
    plan_dir: Any,
    project_dir: Any,
    round_num: int,
    report: Any,
    *,
    tool: Optional[str] = None,
    round_token: Any = None,
    outcome: "Optional[_VerificationLoopOutcome]" = None,
) -> None:
    """冲突：走现有的 base-drift 阻塞轮那条路。

    2026-12-01：冲突不是「这一轮失败」，而是「这一轮测的不是 anybody 想
    测的那棵树」。它被写成一条**被阻塞的轮次**（行 + 审计事件），冲突变成
    一条修复任务交给执行器，执行器修完以后再验证一轮 —— 与轮前预检撞上
    冲突时走的是同一条路。

    2026-12-12：``outcome`` 必须一起交出去。这一条路**真的会写任务、真的
    会起执行器**，而调用方（收口闸门）拿着循环的 hand-off 记录：派活的那一
    刻要把 ``handed_off`` 标上，否则外层 finally 会把服务收掉（合并正要
    用那些服务），相位也会被盖成 ``completed`` —— 而合并执行器还在跑。
    """
    def _record_terminal(
        status: str, reason: str, token: Any = None,
    ) -> None:
        """写下终态 —— 与既有的那两处 hand-off 同一个说法。"""
        _server._record_verification_terminal(
            plan_id, status, reason,
            round_token=_round_token_of(token) or round_token,
        )

    payload = _base_drift_payload(report)
    # 2026-12-13（第三轮评审）：收口闸门直接调那一个写任务的实现 ——
    # 旧名（``_persist_close_base_drift_repair_task``）只是它的一层包装，
    # 同一件事有两个名字，读代码的人得先查包装才知道底下是谁。
    task_id = _ensure_base_drift_repair_task(
        plan_id, plan_dir, project_dir, round_num, report,
    )
    # 这一轮的报告 —— 与既有那两处 hand-off 同一个形状：冲突的证据、
    # 停止原因与它变成的那条任务。
    round_report = {
        "stop_reason": BASE_DRIFT_CONFLICTS_STOP_REASON,
        "base_drift_conflicts": payload,
        "base_drift_repair_task_id": task_id,
    }
    blocked = _base_drift_blocked_report(round_report) or dict(payload)
    if _base_drift_round_action(round_report) == "repair":
        # 冲突变成了任务 → 这一轮被阻塞，执行器去修，修完再验证一轮。
        # 阻塞的轮次先写下来：行与审计事件是「这一轮没跑过」的证据，
        # 交出去之前不能没有它们。
        _record_base_drift_round_block(
            plan_id, round_token, blocked, repair_task_id=task_id,
        )
        on_complete = _make_repair_on_complete(
            plan_id, project_dir, tool, round_token=round_token,
        )
        _server._run_repair_execution_async(
            plan_id, project_dir, tool=tool,
            # 2026-12-12 (second review round): the guard belongs here
            # too.  The other two base-drift dispatch sites wrap their
            # callback in it; this one did not, so the close gate's empty
            # dispatch was not counted — and the promise "three empty
            # dispatches in a row stop the plan" did not hold on this
            # entry point.  The count is taken over a round that was
            # RUNNING, and a round the operator stopped or paused is not
            # counted (see :func:`_base_drift_round_may_be_counted`).
            on_complete=_base_drift_zero_progress_guard(
                plan_id, task_id, on_complete,
                stop=lambda: _stop_base_drift_never_progressed(
                    plan_id, plan_dir, task_id,
                    round_token,
                ),
            ),
            # 2026-12-12: 派活就是交出去 —— 循环的 hand-off 记录必须知道
            # 这一次是「交给执行器」而不是「到此为止」，否则外层会把服务收
            # 掉、把相位盖成 completed，而合并执行器还在跑。
            outcome=outcome,
            scene=base_drift.BASE_DRIFT_MERGE_SCENE,
        )
        return
    # 冲突没有变成任务：没有东西可修，这一轮到此为止，并说清为什么。
    # 2026-12-13（第三轮评审）：这一段 base-drift episode 到此结束 ——
    # 连续空修复的计数跟着它一起清零，下一段 episode 从头开始。
    _reset_base_drift_empty_repair_streak(plan_id)
    _server.logger.warning(
        "[base_drift] the close gate found a conflict, but the "
        "conflict became no repair task — stopping plan=%s", plan_id,
    )
    _record_terminal(
        "loop_stopped", BASE_DRIFT_CONFLICTS_STOP_REASON,
        token=round_token,
    )


def _close_base_alignment_gate(
    plan_id: str,
    plan_dir: Any,
    project_dir: Any,
    round_num: int,
    *,
    tool: Optional[str] = None,
    round_token: Any = None,
    outcome: "Optional[_VerificationLoopOutcome]" = None,
) -> bool:
    """验证收口的基准对齐闸门。

    返回 ``True`` 表示**这一轮不许进收尾阶段**（闸门挡住了）；返回
    ``False`` 表示可以照旧往下走。

    分派（按 :func:`base_drift.check_and_merge_base` 的状态）：

    * ``none`` —— 已经一致，继续；
    * ``merged`` —— 刚把上游合进来了，树变了：不许进收尾阶段；写下审计
      事件，然后**开始下一轮验证**（round+1）。预算用完了就按现有语义
      结束（终态 failed，停止原因看得出是基准对齐导致的）；
    * ``conflicts`` —— 走现有的 base-drift 阻塞轮那条路（修复任务 +
      执行器 + 再验证）；
    * ``dirty_tree`` —— 工作树不干净，收不了口：终态 failed，
      停止原因 ``base_drift_dirty_tree``；
    * ``failed`` —— 同上，停止原因 ``base_drift_failed``；
    * ``disabled`` / ``skipped`` —— 核验不了对齐：记一条 WARNING，然后
      继续现有流程（收尾阶段自己也不合并了，所以它交付的仍然是刚才被
      验证过的那棵树）。
    """
    if not project_dir:
        _server.logger.warning(
            "[base_drift] plan=%s has no project directory — the base "
            "alignment could not be checked; the finishing stage goes on",
            plan_id,
        )
        return False

    try:
        report = base_drift.check_and_merge_base(
            project_dir,
            config=base_drift.BaseDriftConfig.from_plan_dir(plan_dir),
        )
    except Exception as exc:  # noqa: BLE001 — 闸门坏了不许把轮次带下去
        _server.logger.warning(
            "[base_drift] the close gate could not check the base "
            "alignment (plan=%s): %s", plan_id, exc,
        )
        return False

    status = str(getattr(report, "status", "") or "")
    if status == base_drift.STATUS_NONE:
        # 2026-12-12 (second review round): the branch is in sync with
        # its base, so the conflict that opened this episode is gone —
        # the streak of empty repairs ends with the episode.
        _reset_base_drift_empty_repair_streak(plan_id)
        return False

    if status == base_drift.STATUS_MERGED:
        _record_base_drift_close_merge(
            plan_id, plan_dir, report, round_token,
        )
        # 2026-12-13（第三轮评审）：下一轮是**同步**跑完的，所以这一段
        # 结束时只有两种结局，由下一轮自己报告（``outcome`` 交给它）：
        #
        # * 它派了活出去（合并执行器还在跑）→ 交出去：外层不能收服务，
        #   相位也不能盖成 completed；
        # * 它自己结束了 → 这一轮真的结束了：服务该收、相位该落定。
        #
        # 以前这里无条件地标 ``handed_off = True``，于是同步跑完的那一支
        # 也被当成「还在跑」：服务没人收，executing 的相位永远落不下来。
        # 下一轮自己的报告才是这个事实的来源 —— 它比外层更清楚自己
        # 派了活没有。
        stop_reason = _start_base_drift_reverify_round(
            plan_id, plan_dir, project_dir, round_num,
            tool=tool, round_token=round_token, outcome=outcome,
        )
        if stop_reason:
            _server._record_verification_terminal(
                plan_id, "failed", stop_reason, round_token=round_token,
            )
        return True

    if status == base_drift.STATUS_CONFLICTS:
        _handle_close_base_drift_conflicts(
            plan_id, plan_dir, project_dir, round_num, report,
            tool=tool, round_token=round_token,
            outcome=outcome,
        )
        return True

    if status == base_drift.STATUS_DIRTY_TREE:
        # 2026-12-13（第三轮评审）：这一段 base-drift episode 到此结束 ——
        # 计数跟着它一起清零，下一段 episode 从头开始。
        _reset_base_drift_empty_repair_streak(plan_id)
        _server.logger.warning(
            "[base_drift] the close gate could not align the base: the "
            "working tree is dirty (plan=%s)", plan_id,
        )
        _server._record_verification_terminal(
            plan_id, "failed", BASE_DRIFT_DIRTY_TREE_STOP_REASON,
            round_token=round_token,
        )
        return True

    if status == base_drift.STATUS_FAILED:
        # 2026-12-13（第三轮评审）：同上一支 —— episode 结束，计数清零。
        _reset_base_drift_empty_repair_streak(plan_id)
        _server.logger.warning(
            "[base_drift] the close gate could not align the base "
            "(plan=%s)", plan_id,
        )
        _server._record_verification_terminal(
            plan_id, "failed", BASE_DRIFT_FAILED_STOP_REASON,
            round_token=round_token,
        )
        return True

    # disabled / skipped（以及任何不认识的状态）：核验不了对齐。
    _server.logger.warning(
        "[base_drift] the base alignment could not be verified "
        "(plan=%s status=%s) — the finishing stage goes on",
        plan_id, status,
    )
    return False


class _VerificationLoopOutcome:
    """Whether the loop ended the workflow or handed it off.

    The verification workflow has two kinds of exit, and before
    2026-09-23 every caller conflated them:

    * **Terminal** — the loop reached a verdict (passed / failed /
      loop_stopped / orchestrator-init failure / exception) and nothing
      will resume it. The plan's services are no longer needed and the
      routing phase on disk is the truth.
    * **Hand-off** — the loop dispatched a background repair execution
      (:func:`_run_repair_execution_async`) and will resume from its
      ``on_complete`` callback. The workflow is still running: the
      repair round needs the plan's services, and the ``executing``
      phase the dispatcher just wrote is the truth rather than a stale
      value to be promoted.

    Conflating them produced two live defects. The plan was stamped
    ``completed`` the moment its repair round *started* — so the Feishu
    card read ``⏸ 暂停（上游阻塞）`` while ``repair-r1-01`` was visibly
    running on the same card (a production plan,
    2026-09-23 18:46) — and ``_reap_managed_services`` tore down the
    dev servers that repair round was about to use.

    The assumption was true when ``_run_repair_execution`` blocked
    inline. It stopped being true in the 2026-09-11 v14 refactor that
    made the dispatch async, and no caller was updated.

    A third exit arrived with the workflow-level round lease
    (2026-10-25, VP-008): **refused**.  Another live round owns the
    plan, so this run dispatched nothing at all and ended.  It is not
    terminal — the plan's verification workflow IS still running, it
    is just not THIS run — and the difference matters: a terminal
    outcome lets the caller promote an ``executing`` plan to
    ``completed``, which would park the plan underneath the round that
    actually owns it.
    """

    __slots__ = ("handed_off", "refused")

    def __init__(self) -> None:
        self.handed_off = False
        self.refused = False

    @property
    def terminal(self) -> bool:
        """True iff no background execution will resume this workflow."""
        return not (self.handed_off or self.refused)


def _record_dispatch_bindings(
    plan_dir: Path, plan_id: str, *, reason: str = "",
) -> None:
    """Write down the addresses this round dispatched its VPs to.

    The last link of the address chain (2026-10-25, repair-r1-25).  The
    ledger says which address a service ended up on; the earlier events
    say how it got there; this says the round actually sent its traffic
    there.  On 2026-10-24 a request went to port 51725 and nothing on
    disk said where that number came from — the whole point of the
    stream is that the question has an answer.

    The round's own ledger is the authority: it is written by the
    project's copy of ``service_manager`` and read here from the same
    plan directory, which is the only state the two share.

    Never raises — a log that cannot be written is not worth losing a
    round over.
    """
    try:
        import service_manager
    except Exception:  # noqa: BLE001 - observability must not break a round
        return
    try:
        ledger = service_manager.read_ledger(Path(plan_dir))
        entries = ledger.get("services")
        if not isinstance(entries, list):
            return
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            port = entry.get("port")
            if not isinstance(port, int):
                continue
            service_manager.record_address_event(
                plan_dir, "dispatch_bound",
                run_id=plan_id or Path(plan_dir).name,
                round_token=str(entry.get("owner_token") or ""),
                old_port=None, new_port=port,
                declared_port=entry.get("declared_port") or port,
                pid=entry.get("pid"),
                boot_id=service_manager.boot_id_of(
                    entry.get("pid"), entry.get("start_epoch"),
                ),
                reason=reason or (
                    f"the round dispatched to service "
                    f"{entry.get('name')!r} on port {port}"
                ),
            )
    except Exception:  # noqa: BLE001 - never break a round over a log
        _server.logger.warning(
            "[service_manager] could not record dispatch bindings for "
            "plan=%s", plan_id, exc_info=True,
        )


# ---------------------------------------------------------------------------
# The round scope — which processes belong to this round (2026-11-01)
# ---------------------------------------------------------------------------
#
# A verification round has a name: the service-owner token the workflow
# lease is taken with.  What it did not have was a *ledger* — a record of
# the coding tools the round created, so that a round judged dead can
# take down the processes those tools started.  Two of the three process
# populations were already covered (the registered VP handles and the
# ``/tmp`` orphans); the third — the orchestrator's own ``coding_query_*``
# child — was not, because a tool is not a registry handle and nothing
# outside the tool knew it existed.
#
# The helpers below are the whole of the wiring, and each of them is
# deliberately unable to break a round: a missing plan directory, an
# empty token or a ledger that raises must not stop a verification.


def _round_token_of(round_token: Any) -> str:
    """The token as a non-empty string, or ``""`` when there is none."""
    try:
        return str(round_token or "").strip()
    except Exception:  # pragma: no cover - a token is a string in practice
        return ""


def _round_token_of_state(plan_id: str) -> str:
    """The running round's token, as the in-memory verification state has it.

    The watchdog keeps no ledger of its own: it reads
    ``_verification_state[plan_id]`` to learn *which* round is running,
    and that is where the token the round was opened with is visible.
    A state that is missing, or that carries no token, names no round —
    and a round that cannot be named is not one the cleanup may kill.
    """
    try:
        state = _server._legacy_round_record(plan_id)
    except Exception:  # pragma: no cover - the state is a plain dict
        return ""
    if not isinstance(state, dict):
        return ""
    return _round_token_of(state.get("round_token"))


def _new_round_instance_token() -> str:
    """A fresh identity for one *instance* of a round.

    A round instance is one run of the loop over one plan.  When the
    repair-complete callback re-enters the verification it needs a name
    of its own: the token it was handed belongs to the loop run that
    has already ended, and a cleanup aimed at the new instance must not
    reach the old one through a shared name.

    So the identity is minted, not derived.  It carries the pid (a
    registry left behind by a crashed backend must be recognisable as
    stale) and a uuid (two live instances must never share a name), and
    it carries **no round number** — an instance is a different
    instance, not the next round.

    Never raises.  A helper that throws, returns an empty string or
    hands back something that is not a string leaves the instance
    unnamed, and an unnamed instance cannot be addressed — so the
    fallback mints the same shape locally instead.
    """
    try:
        import service_manager
        token = service_manager.new_owner_token("verification_loop")
        if isinstance(token, str) and token.strip():
            return token
    except Exception:  # noqa: BLE001 — a name must never fail a round
        pass
    return f"verification_loop-{os.getpid()}-{uuid.uuid4().hex[:12]}"


def _round_instance_is_live(
    plan_dir: Optional[Path], round_token: str,
) -> bool:
    """Whether the round instance named by ``round_token`` is still running.

    The only evidence that an instance is alive is the plan's workflow
    lease: the loop takes that lease for the duration of a round and
    refreshes its heartbeat while it runs.  The registry of service
    owners cannot answer this question — the owner it records is the
    long-lived backend, so a token whose round was already released goes
    on looking alive for ever, and the next round would inherit it.

    The answer is deliberately one-sided: this function never TAKES a
    lease, it only reports on one.  A plan with no lease has no live
    instance, so a missing lease means "the round is over" — which is
    what the caller needs in order to decide whether the next round may
    take the plan over.

    The lease's own staleness rule is the one that counts: a lease whose
    holder died, or whose heartbeat stopped, is not held by a running
    instance.

    Never raises.  A liveness probe that throws would break the very
    cleanup it is used by, so every uncertainty is answered "not alive".
    """
    if plan_dir is None:
        return False
    if not isinstance(round_token, str):
        return False
    token = round_token.strip()
    if not token:
        return False
    try:
        path = _verification_workflow_lease_path(Path(plan_dir))
        holder = _read_verification_workflow_lease(path)
        if not holder:
            # No readable record — no lease, or a lease that names
            # nobody.  Either way no instance holds it.
            return False
        if _round_token_of(holder.get("round_token")) != token:
            # Somebody else's round — this token holds nothing.
            return False
        return _workflow_lease_stale_reason(path, holder) is None
    except Exception:  # noqa: BLE001 — a probe must never raise
        return False


def _claim_round_instance_ownership(
    plan_dir: Optional[Path], round_token: str,
) -> bool:
    """Claim the plan's "current service owner" role for this round.

    ``register_service_owner(current=True)`` overwrites
    ``current_owner`` unconditionally.  That is right for the round
    that starts services and wrong for anybody else, because a round
    that ended without releasing its token leaves a ``current_owner``
    behind — and the next round would inherit it.  The services the
    new round starts would then be stamped with a name that belongs to
    a round that is over.

    So the claim is made conditionally:

      * nobody holds the role → take it;
      * this round already holds it → take it again (idempotent);
      * somebody else holds it AND that owner is still alive — it holds
        a fresh workflow lease — → refuse, with a warning: a running
        round keeps the role;
      * somebody else holds it but is NOT alive — its lease is gone or
        stale, so its round is over → take it over.

    Liveness is judged by the plan's workflow lease
    (:func:`_round_instance_is_live`), NOT by the owner registry: the
    registry's owner is the long-lived backend, so a token whose round
    was released keeps looking alive for ever, and the next round would
    inherit it.

    Returns whether the role is this round's.  Never raises: a registry
    that cannot be read names nobody, and a damaged registry must not
    stop a round from starting.

    A round is named by a token, and only a STRING is a token.  A
    number, a flag, a list, a dict or a blob of bytes names no round:
    stringifying it would hand the role to a name that was never
    minted — and the role is what the services of the next round are
    stamped with.  The same holds for a plan directory that is not
    there: the registry write creates the directory it writes into, so
    a claim aimed at a missing path would bring a plan into being.
    """
    if plan_dir is None:
        return False
    if not isinstance(round_token, str):
        return False
    token = _round_token_of(round_token)
    if not token:
        return False
    try:
        if not Path(plan_dir).exists():
            return False
    except Exception:  # noqa: BLE001 — a claim must never raise
        return False
    registry = _server._service_owner_registry(plan_dir)
    current = _round_token_of(
        registry.get("current_owner") if isinstance(registry, dict) else None
    )
    if current and current != token:
        if _round_instance_is_live(plan_dir, current):
            _server.logger.warning(
                "[verification_loop] the current service owner is still "
                "alive, so the role was not claimed plan=%s owner=%s "
                "round=%s", plan_dir, current, token,
            )
            return False
    _server._register_service_owner(plan_dir, token, current=True)
    # The claim is only worth anything if it took: read the registry
    # back and answer from what it says now, not from what was asked.
    registry = _server._service_owner_registry(plan_dir)
    claimed = _round_token_of(
        registry.get("current_owner") if isinstance(registry, dict) else None
    )
    return claimed == token


def _release_handover_service_owner(
    plan_dir: Optional[Path], previous_token: str,
) -> bool:
    """Release the role the round that handed over still holds.

    2026-11-13: the repair callback is the CONTINUATION of the round
    that scheduled the repair.  That round is over the moment it
    dispatched the executor — its verdict is written and the chain
    continues in the callback — so the ownership it leaves behind is
    stale: the role answers "which round is starting services RIGHT
    NOW", and the round that starts them is the callback's own.

    Without this, the handing-over round's live lease would refuse the
    re-entry's claim (:func:`_claim_round_instance_ownership` refuses
    a live owner), and the repair chain would stop at its first
    re-entry — with ``service_owner_claim_refused``, the plan ending
    right after the repair that was supposed to continue it.

    Only the role that still names ``previous_token`` is released: a
    role that already moved on belongs to somebody else and is left
    alone.  Releasing it while the handing-over round is still
    unwinding is safe — that round releases the same role on its own
    exit, and a release that finds the role already gone does nothing.

    Returns whether a role was released.  Never raises: a stale role
    must not stop a round from starting.
    """
    token = _round_token_of(previous_token)
    if not token or plan_dir is None:
        return False
    try:
        registry = _server._service_owner_registry(plan_dir)
        current = _round_token_of(
            registry.get("current_owner")
            if isinstance(registry, dict) else None
        )
        if current != token:
            # The role already moved on — it is somebody else's.
            return False
        _server._release_service_owner(plan_dir, token)
        return True
    except Exception:  # noqa: BLE001 — a stale role must not stop a round
        _server.logger.warning(
            "[verification_loop] could not release the handing-over "
            "round's service owner plan=%s round=%s",
            plan_dir, token, exc_info=True,
        )
        return False


def _open_round_in_ledger(
    plan_dir: Optional[Path], round_token: str,
) -> None:
    """Open the round in the process ledger.

    Nothing happens without a token or a plan directory: a round that
    cannot be addressed cannot be cleaned up, so an unnameable round is
    not opened at all.
    """
    token = _round_token_of(round_token)
    if not token or plan_dir is None:
        return
    try:
        if not Path(plan_dir).exists():
            return
        round_process_ledger.begin_round(plan_dir, token)
    except Exception:  # noqa: BLE001 — the ledger must not break a round
        _server.logger.warning(
            "[verification_loop] could not open the round in the process "
            "ledger plan=%s round=%s", plan_dir, token, exc_info=True,
        )


def _stamp_round_token(plan_id: str, round_token: str) -> None:
    """Write the round's token onto the in-memory verification state.

    The watchdog holds no ledger of its own: it reads
    ``_verification_state[plan_id]`` to learn *which* round is running,
    and that is where the token has to be visible for the cleanup to
    know what to aim at.
    """
    token = _round_token_of(round_token)
    if not token:
        return
    state = _server._legacy_round_record(plan_id)
    if isinstance(state, dict):
        state["round_token"] = token


def _register_round_tool(
    plan_dir: Optional[Path], round_token: str, tool: Any,
) -> None:
    """Put a coding tool into the round that is running in ``plan_dir``.

    A tool registered outside a round is dropped by the ledger: a
    process that belongs to no round is a process nobody may kill.
    """
    token = _round_token_of(round_token)
    if not token or tool is None or plan_dir is None:
        return
    try:
        if not Path(plan_dir).exists():
            return
        round_process_ledger.register_tool(plan_dir, tool)
    except Exception:  # noqa: BLE001 — the ledger must not break a round
        _server.logger.warning(
            "[verification_loop] could not register the coding tool in "
            "the round plan=%s round=%s", plan_dir, token, exc_info=True,
        )


def _close_round_in_ledger(
    plan_dir: Optional[Path], round_token: str,
) -> None:
    """Close the round: the ledger forgets the tools it owned.

    The tools are dropped, not killed — a round that *finished* has
    already finished with its processes.  A round that has to be cleaned
    up is cleaned up by the kill, not by the close.
    """
    token = _round_token_of(round_token)
    if not token or plan_dir is None:
        return
    try:
        round_process_ledger.end_round(plan_dir, token)
    except Exception:  # noqa: BLE001 — the ledger must not break a round
        _server.logger.warning(
            "[verification_loop] could not close the round in the process "
            "ledger plan=%s round=%s", plan_dir, token, exc_info=True,
        )


def _end_round_instance(
    plan_id: str,
    plan_dir: Optional[Path],
    round_token: str,
    *,
    terminal: bool,
    reason: str = "verification_loop_exit",
) -> None:
    """End one round instance: close it, release it, maybe reap it.

    The verification loop had this sequence inline, and the
    repair-complete callback needs the same one — so it lives here, where
    it can be called and tested on its own.

    The ORDER is the contract:

      1. **close** the round in the process ledger, so the ledger forgets
         the tools this round owned;
      2. **release** the service owner, so the owner registry stops
         saying this round owns anything;
      3. **reap** the services this round started — but only when the
         exit is terminal.

    The reap comes last because it aims at the entries a round owns: by
    the time it fires the round is already closed and released, so a
    newer round that inherited the registry cannot be reached through
    it.  A reap *before* the release found a round that still looked
    like it owned the services it was about to stop.

    ``terminal=False`` is a hand-off: the loop returned while a repair
    execution is still in flight, so the workflow has NOT exited and the
    services the repair round is about to use must stay up.  A hand-off
    closes and releases; it does not reap.

    The pins are deliberately untouched.  A pin is released by the round
    that wrote it, or by its TTL — not by an unrelated exit that happens
    to be closing the same plan.

    Never raises.  This runs on the exit path of a workflow: a cleanup
    that turns a clean shutdown into a crash is worse than a cleanup
    that skipped a step.  Each step is guarded on its own, so a failure
    is logged and the steps after it still run.

    A round is named by a token, and only a STRING is a token.  All
    three steps are aimed at a round *by name*, so a token that is not
    a string names no round and none of them may run: a cleanup aimed
    at "whoever this is" would be aimed at somebody else's round.  The
    same holds for a plan directory that is not there — nothing of that
    round is on disk, and the release would create the directory it
    writes the registry into.
    """
    if plan_dir is None:
        return
    if not isinstance(round_token, str):
        return
    token = _round_token_of(round_token)
    if not token:
        # An instance that cannot be named cannot be closed, released or
        # reaped — and a cleanup aimed at "whoever this is" would be
        # aimed at somebody else's round.
        return
    try:
        if not Path(plan_dir).exists():
            return
    except Exception:  # noqa: BLE001 — the cleanup must never raise
        return
    try:
        _close_round_in_ledger(plan_dir, token)
    except Exception:  # noqa: BLE001 — the cleanup must never raise
        _server.logger.warning(
            "[verification_loop] could not close the round instance "
            "plan=%s round=%s", plan_id, token, exc_info=True,
        )
    try:
        _server._release_service_owner(plan_dir, token)
    except Exception:  # noqa: BLE001 — the cleanup must never raise
        _server.logger.warning(
            "[verification_loop] could not release the service owner "
            "plan=%s round=%s", plan_id, token, exc_info=True,
        )
    if not terminal:
        _server.logger.info(
            "[verification_loop] reap deferred plan=%s round=%s — a repair "
            "execution is still in flight, the workflow has not exited "
            "(reason=%s)", plan_id, token, reason,
        )
        return
    try:
        _server._reap_managed_services(
            plan_id, plan_dir, reason, owner_token=token,
        )
    except Exception:  # noqa: BLE001 — the cleanup must never raise
        _server.logger.warning(
            "[verification_loop] could not reap the managed services "
            "plan=%s round=%s reason=%s", plan_id, token, reason,
            exc_info=True,
        )


def _resolve_auto_start_round(
    plan_id: str, plan_dir: Path,
) -> Tuple[int, bool]:
    """The round the AUTOMATIC verification entry runs, and whether it resumes one.

    2026-12-23 (the content-hub incident, defect 3).  The automatic entry
    (execution finished → verify) used to start at round **1**, always:
    ``_run_auto_verification_loop_inner``'s ``start_round`` defaulted to 1
    and only the manual ``/api/verification/{id}/start`` endpoint ever
    asked :func:`routes.verification._resolve_start_round` which round
    to run.  So a plan whose verification round 3 was interrupted by the
    server's own shutdown came back from the next boot as **round 1**:
    ``init_round(round_n=1)`` overwrote ``plan_verification.round`` (3 →
    1), the reuse judgement then looked at "round 0" and found nothing to
    reuse, and all 42 verification points were dispatched again against a
    tree that had already been verified three times.

    The two entries answer the SAME question — "which round does this
    start run?" — so they must answer it with the SAME judgment.  This
    function is that judgment's reader on the automatic side: it collects
    the two traces the judgment reads (the plan's own row and the pause
    checkpoint) and hands them to
    :func:`routes.verification._resolve_start_round` — the very function
    the manual endpoint uses.  One implementation, two callers: a second
    copy of the rules is a second answer to the same question, and the
    two answers drifted (that drift is the defect).

    The import is late on purpose: ``routes.verification`` imports this
    module back (the same late-import pattern the rest of this module
    uses for the routes layer).

    Never raises: an unreadable row or checkpoint means "no interrupted
    round is proven", and the caller then falls back to the counter.

    Returns ``(round, resumed)``.
    """
    try:
        from routes import verification as routes_verification

        row = _read_verification_record(plan_id)
        checkpoint = routes_verification._read_verification_checkpoint(plan_dir)
        return routes_verification._resolve_start_round(row, checkpoint)
    except Exception:  # noqa: BLE001 — an unreadable trace is no trace
        _server.logger.exception(
            "[verification_loop] the start round of plan %s could not be "
            "resolved", plan_id,
        )
        return 1, False


def _resolve_verification_max_rounds(
    plan_id: str,
    plan_dir: Any,
    max_rounds: Optional[int],
) -> int:
    """The round budget this run uses, derived when the caller named none.

    2027-01-01: the budget used to be the fixed
    ``_server.DEFAULT_MAX_VERIFICATION_ROUNDS`` (4) whenever the caller did
    not name one.  That default covered only 44% of the plans in the
    historical sample — the rest were cut off before they converged — so
    the budget is **derived** from how many verification points the plan
    has (``max(4, ceil(0.75 x n_vps))``, see
    :mod:`verification_round_budget`).

    Three answers, in this order:

    * an explicit ``max_rounds`` is used as given — the caller has
      already made the decision (the manual ``/start`` endpoint derives
      its own budget and hands it over);
    * otherwise the budget is derived from the plan's VP count;
    * when the VP list cannot be read (no ``verification_plan.json`` yet,
      a malformed file) there is nothing to derive from, and the old
      default stands.

    The answer is logged: which budget this plan got, and whether it was
    derived.  A budget nobody can explain is a budget nobody can audit.

    ``plan_dir`` is the plan's own directory — the one that holds
    ``verification_plan.json``.
    """
    if max_rounds is not None:
        resolved = int(max_rounds)
        derived = False
    else:
        derived_budget = None
        try:
            derived_budget = verification_round_budget.derived_max_rounds(
                plan_dir, unresolved_only=False,
            )
        except Exception:  # noqa: BLE001 — 推导不出来就用缺省预算，循环照跑
            _server.logger.exception(
                "[verification-budget] the budget of plan %s could not be "
                "derived", plan_id,
            )
        derived = derived_budget is not None
        resolved = (
            derived_budget
            if derived_budget is not None
            else int(_server.DEFAULT_MAX_VERIFICATION_ROUNDS)
        )
    _server.logger.info(
        "[verification-budget] plan=%s max_rounds=%d (derived=%s)",
        plan_id, resolved, derived,
    )
    return resolved


def _run_auto_verification_loop(plan_id: str, plan_dir: Path, project_dir: Path, max_rounds: Optional[int] = None, tool: Optional[str] = None, start_round: Optional[int] = None, resumed: Optional[bool] = None) -> _VerificationLoopOutcome:
    """Thin lifecycle wrapper around :func:`_run_auto_verification_loop_inner`.

    The inner loop has a dozen ``return`` paths (passed, failed,
    loop_stopped, orchestrator-init failure, exception) and one normal
    fall-through. Reaping in a ``finally`` here covers **all** of them
    without threading a cleanup call through each — and "the workflow
    exited" is exactly the moment the plan's services stop being
    needed.

    2026-09-23: "a dozen return paths" turned out to be thirteen. The
    repair-dispatch paths return while a background execution is still
    running, so ``finally`` must ask the loop *how* it ended rather
    than assume every return is terminal. Callers get the same answer
    back via the returned :class:`_VerificationLoopOutcome` — they used
    to re-derive it from ``PlanState.get_current_phase()``, which is
    how the plan got stamped ``completed`` mid-repair.

    2026-10-24: the loop now owns a *token* for its round. The ledger
    records which round started each service, so this loop's exit reaps
    the services this round started and leaves alone the ones a newer,
    still-running round owns. Before the token existed, one ledger per
    plan directory was enough to make an older round's exit stop the
    newer round's api server 47 seconds after it came up — before that
    round's first api_test asked it for ``/health``. The token is
    registered on entry (so the services this round starts are stamped
    with it) and released before the reap (so the round is over by the
    time its own services are stopped).

    2026-10-25 (VP-008): the loop now takes the plan's WORKFLOW-level
    round lease here, at the entry of the workflow — before the round's
    preflight, before the services are ensured, before a single VP is
    dispatched. On 2026-10-24 three rounds of one plan overlapped
    (21:18, 21:42, 21:45), so one round's VPs ran against a service
    that was not up yet while another round rewrote the fixture
    underneath them. A round that cannot take the lease ends here,
    explicitly: it records ``round_lease_denied``, marks its round
    BLOCKED(round_conflict) and dispatches nothing. The lease's
    ``round_token`` IS this loop's service-owner token, so the lease,
    the ledger and the round's pin (VP-004) all name the same round.

    2026-12-24: ``resumed`` is the caller's "this round is a resume"
    answer, carried into the inner loop (see
    :func:`_run_auto_verification_loop_inner`).  It is what a caller
    that resolved the round itself knows and the entry cannot work out
    on its own.

    2027-01-01: ``max_rounds`` defaults to ``None`` — "the caller named
    no budget".  The budget is then DERIVED from the plan's
    verification-point count by
    :func:`_resolve_verification_max_rounds` (and the derived value is
    handed to the inner loop as an explicit number).  The automatic entry
    in ``routes/execution.py`` names no budget, and it is the entry that
    matters in production: it used to run every plan against the fixed
    4, which covers only 44% of the plans in the historical sample.
    """
    outcome = _VerificationLoopOutcome()
    owner_token = _server._new_service_owner_token("verification_loop")
    # 2026-11-01: the round's name.  The lease, the process ledger and
    # the in-memory state all have to name the SAME round — a kill aimed
    # at "the plan" would take the next round's processes with it — so
    # the token the lease is taken with is the token the ledger is
    # opened with.
    round_token = owner_token or (
        f"verification_loop-{os.getpid()}-{uuid.uuid4().hex[:12]}"
    )
    lease, conflict = _acquire_verification_workflow_lease(
        plan_dir,
        round_token=round_token,
        run_id=plan_id,
    )
    if conflict is not None:
        # Another live round owns this plan. This run ensures nothing,
        # dispatches no VP and touches no state the winner owns.
        _record_round_lease_denied(plan_id, plan_dir, conflict)
        _mark_round_blocked_by_round_conflict(plan_id, plan_dir, conflict)
        outcome.refused = True
        return outcome
    _server._register_service_owner(plan_dir, owner_token, current=True)
    # The round is open from here on: the coding tools the loop creates
    # belong to it, and a round that has to be cleaned up can only be
    # cleaned up if it was opened under a name.
    _open_round_in_ledger(plan_dir, round_token)
    # 2026-11-13: the round's GENERATION.  The round has the plan now,
    # and the row says so: the round's own token becomes the row's
    # ``executor_token`` and the round's number becomes the row's
    # ``executor_epoch``.  The number only ever goes up, so when the
    # NEXT round takes over, the row names a generation this round does
    # not have — and this round's late verdict is refused instead of
    # landing on a plan that has moved on.
    #
    # It is minted under the round's OWN token, so the writer that kept
    # the token (and not the handle) can still say which generation it
    # belongs to.
    _mint_round_generation(plan_id, round_token)
    # 2027-01-01: the budget this round runs with.  A caller that named
    # one keeps it (the manual ``/start`` endpoint derives its own and
    # hands it over); a caller that named none — the automatic entry in
    # ``routes/execution.py`` is the one that matters in production —
    # gets a budget DERIVED from the plan's verification-point count.
    #
    # The budget is resolved HERE, after the lease was taken, so the
    # refusal path above (another live round owns this plan) does not
    # claim a budget for a round that never ran.  The resolved value is
    # handed to the inner loop as an explicit number, so the inner loop
    # derives nothing a second time.
    #
    # It is resolved INSIDE the ``try`` below, so a resolution that dies
    # still closes the round and gives the plan back.
    try:
        resolved_max_rounds = _resolve_verification_max_rounds(
            plan_id, plan_dir, max_rounds,
        )
        _server._run_auto_verification_loop_inner(
            plan_id, plan_dir, project_dir,
            max_rounds=resolved_max_rounds, tool=tool, start_round=start_round,
            outcome=outcome,
            round_token=round_token,
            resumed=resumed,
        )
    finally:
        # The loop closes the round itself; this is the backstop for the
        # paths where it never got that far — a body that was replaced,
        # or a loop that died before its own finally was reached.
        _close_round_in_ledger(plan_dir, round_token)
        _server._release_service_owner(plan_dir, owner_token)
        if lease is not None:
            lease.release()
        if outcome.terminal:
            _server._reap_managed_services(
                plan_id, plan_dir, "verification_loop_exit",
                owner_token=owner_token,
            )
        else:
            _server.logger.info(
                "[service_manager] reap deferred plan=%s — a repair "
                "execution is still in flight, the workflow has not "
                "exited (reason=verification_loop_exit)",
                plan_id,
            )
    return outcome


def _settle_phase_after_verification_loop(
    plan_dir: Path, outcome: _VerificationLoopOutcome,
) -> None:
    """Give a still-``executing`` plan a resting phase after the loop.

    Both callers of :func:`_run_auto_verification_loop` end with the same
    three lines — "if the loop didn't move ``plan_state``, and the plan
    is still ``executing``, call it ``completed``". That fallback exists
    for real cases (a loop that bailed before its terminal write, a
    mocked loop in tests).

    It must NOT fire on a hand-off. The repair dispatcher sets
    ``executing`` microseconds before the loop returns, so the fallback
    used to read "the loop returned, phase is executing, therefore the
    plan is done" and stamp ``completed`` on a plan whose repair round
    had just started.

    Extracted from the two call sites so the distinction is one
    testable decision instead of two copied guards (2026-09-23).

    A ``None`` outcome means the caller did not get one back — the loop
    was stubbed or replaced (several suites monkeypatch
    ``_run_auto_verification_loop`` with a bare ``lambda``). That is not
    a hand-off, and crashing the executor watcher over it would be a
    worse regression than the one this guard fixes, so ``None`` keeps
    the pre-existing "assume it ended" behaviour.

    2026-12-24 (the boot-299 incident): a plan whose verification round
    is **still in flight** must not be stamped ``completed``.  The
    executor that exited here had nothing to do (the round it was
    supposed to continue had been recovered from disk as a ghost), the
    automatic entry therefore skipped, and this fallback — "the loop
    returned, the phase is ``executing``, so the plan is done" — wrote
    ``completed`` onto a plan whose round was waiting to be resumed.

    The loop says so itself: a duplicate start that dispatches nothing
    is a **refusal** (:attr:`_VerificationLoopOutcome.refused`), and a
    refusal is not terminal — so the caller never gets here.  A refusal
    that is not terminal is what keeps the plan from being parked
    underneath the round that actually owns it.
    """
    if outcome is not None and not outcome.terminal:
        return
    ps = _server.PlanState(plan_dir)
    if ps.get_current_phase() == "executing":
        ps.transition_to("completed")
        # 2026-12-24: this fallback writes the PHASE and nothing else.
        # A plan that lands at ``completed`` with a row that still says
        # ``running`` is the shape the startup recovery mistakes for a
        # crashed round — the settle closes that gap.
        _settle_verification_row_for_completed_phase(
            plan_dir.name, source="_settle_phase_after_verification_loop",
        )


# ---------------------------------------------------------------------------
# What a round snapshot has to carry (2026-10-23)
# ---------------------------------------------------------------------------
#
# The intent gate (R4) reports the repair rows it dropped on the round's
# *result* — ``intent_conflicts`` / ``needs_operator_decision``. That
# result lives in memory for the length of one round: neither
# ``verification_repair_tasks.json`` nor the in-memory
# ``_verification_state`` entry ever learned about it, so a conflict was
# gone the moment the round ended, and a server restart erased the only
# trace an operator could have read.
#
# Two helpers, used by BOTH write sites — the repair-resume callback
# (:func:`_make_repair_on_complete`) and the auto-loop
# (:func:`_run_auto_verification_loop_inner`) — so the snapshot cannot
# drift between the two paths that write it.


def _repair_intent_round_fields(result: Any) -> Dict[str, Any]:
    """Extract the intent-gate facts a round snapshot has to carry.

    Returns ``{"intent_conflicts": [...], "summary":
    {"needs_operator_decision": bool}}``.

    Nothing here raises. A result that is not a dict, or one from a round
    that predates the gate, carries no conflicts: the snapshot says so
    explicitly (``[]`` / ``False``) rather than guessing. The flag is
    True when the round reported a conflict — and the result's own
    ``needs_operator_decision`` is honoured as well, so a decision the
    round asked for is never dropped on the way to the file.
    """
    conflicts: List[Dict[str, Any]] = []
    flagged = False
    if isinstance(result, dict):
        raw = result.get("intent_conflicts")
        if isinstance(raw, (list, tuple)):
            # A conflict the gate could not describe is not a conflict
            # an operator can act on — but the ones it could describe
            # are copied, not aliased, so the snapshot cannot change
            # under the writer's feet.
            conflicts = [dict(c) for c in raw if isinstance(c, dict)]
        raw_flag = result.get("needs_operator_decision")
        if raw_flag is None:
            # A snapshot read back as a "result" carries the flag inside
            # ``summary`` — accept that shape too.
            summary = result.get("summary")
            if isinstance(summary, dict):
                raw_flag = summary.get("needs_operator_decision")
        flagged = bool(raw_flag)
    return {
        "intent_conflicts": conflicts,
        "summary": {"needs_operator_decision": bool(conflicts) or flagged},
    }


def _build_repair_round_entry(
    round_number: Any,
    tasks: Any,
    result: Any,
    generated_at: Optional[str] = None,
) -> Dict[str, Any]:
    """Build one round entry for ``verification_repair_tasks.json``.

    The entry is what the round accumulation and the card readers see:
    ``round`` / ``generated_at`` / ``tasks``, plus the intent facts
    (``intent_conflicts`` and the ``summary`` flag). A ``tasks`` value
    that is not a list is dropped — the aggregation walks
    ``entry["tasks"]`` as a list, and a snapshot it cannot read is worse
    than one that admits it has no tasks.
    """
    if not isinstance(tasks, list):
        tasks = []
    entry: Dict[str, Any] = {
        "round": round_number,
        "generated_at": generated_at or datetime.now().isoformat(),
        "tasks": list(tasks),
    }
    entry.update(_repair_intent_round_fields(result))
    return entry


# ---------------------------------------------------------------------------
# The post-repair re-entry (2026-10-11 / 2026-11-01)
# ---------------------------------------------------------------------------
#
# 2026-10-11: the repair path cross-checks the runtime overlay before
# calling a 0 return code a completion (see the
# ``repair_exited_with_unfinished_tasks`` branch).  The post-repair
# callback is the consumer of that fact.  Previously the return code was
# turned into one log line and dropped, and the callback went on to
# ``start_verification_cycle(..., resume=True)`` no matter what — so a
# round whose repair executor bailed out at the first micro-layer was
# immediately followed by a fresh verification of code that was never
# repaired.  Each such round re-measures the same untouched tree, so the
# VP it re-measures is guaranteed to fail again and buy the next one — a
# loop that spends its whole round budget without ever touching the
# defect.
#
# 2026-11-01: WHAT THAT FIRST FIX GOT WRONG.  It read ANY stop reason
# plus a non-empty queue as "the repair never drains" and wrote
# ``loop_stopped`` — so a single pending task killed the whole
# verification round, and the plan's verdict became "the loop stopped"
# instead of "the code is wrong".  One task out of three is not a
# reason to give up: it is the reason to run the remaining work.
#
# The repair path now classifies the ending of the batch itself (see
# :func:`verification.repair_outcome.classify_repair_outcome`), and the
# two situations it can end in need opposite answers:
#
#   * the batch did NOT DRAIN (the reason says
#     ``repair_batch_not_drained:``) and work is still queued → the
#     executor is RE-DISPATCHED, up to
#     :data:`_MAX_REPAIR_NOT_DRAINED_GUARDS` times.  No terminal is
#     written: the chain is still running, and the next callback gets
#     another chance to drain the batch.  Only when that bound trips
#     does the chain stop — with ``loop_stopped`` and a reason of its
#     own (``repair_never_drained:<reason>:<n>x``), which is the ONLY
#     terminal literal of that family.
#   * the batch ended for any other reason (``repair_gate_red`` /
#     ``repair_task_failed``) → that is a verdict about the CODE, not
#     about the queue.  The chain continues with the next verification
#     round, and the guard is not touched: it counts UNDRAINED stops,
#     and a gate-red stop is not one.
#
# The bound is deliberately separate from the round budget: it bounds
# "repair never drains", not "too many verification rounds".
def _make_repair_on_complete(
    plan_id: str,
    project_dir: Path,
    tool: Optional[str] = None,
    round_token: str = "",
    outcome: "Optional[_VerificationLoopOutcome]" = None,
) -> Callable[[int], None]:
    """Build the callback that re-enters verification after a repair.

    2026-10-22: the callback used to be a closure nested inside
    :func:`_run_auto_verification_loop_inner`. It became a factory so
    that the auto-loop and the ``/start`` endpoint's repair-resume path
    share ONE implementation of the post-repair chain — the resume path
    is the same chain, and a second copy of it is a second thing that
    can drift.

    The body below is the closure's body, unchanged: only the binding
    moved. ``_record_terminal`` is the same helper the loop had — it is
    ``_server._record_verification_terminal`` for this plan.

    ``round_token`` names the verification round the re-entered round
    belongs to.  The callback runs *after* the loop that scheduled it
    returned, so that loop's round is closed by then: the round has to
    be opened again here for the tool this callback creates to belong
    to one — a tool that belongs to no round is a tool nobody may kill.
    It is empty when the caller has no round to name (the ``/start``
    resume path), and then nothing is opened and nothing is registered.

    2026-11-13: the re-entry is a round INSTANCE of its own - it
    mints a token, claims the plan's owner role, and releases it
    on every exit path.  The instance mints a token of its own and
    then owns it:

      * **mint** — a fresh UUID.  Never the outer loop's token;
        two live instances must never share a name, and a cleanup
        aimed at one of them must not reach the other.
      * **claim** — the plan's owner role.  REFUSED when a live
        round already holds it: a running round keeps the role,
        and the services it started are its own.
      * **use** — the ledger scope, the state's stamp, the
        preflight's services, the verdict.  All four name the
        SAME instance.
      * **release** — on every exit path, including the exception
        path.
      * **reap** — only when the round really ended.  A hand-off
        (the repair executor is still in flight) releases but
        does NOT reap: the workflow has not exited, and the
        services the next round is about to use must stay up.

    The ORDER is the contract: mint -> claim -> open the ledger
    scope -> stamp the state -> preflight / dispatch.  Claiming
    after the preflight would put the preflight's services back
    into the ownerless state this whole change exists to remove.

    2026-12-13 (third review round): ``outcome`` is the hand-off
    record of the round that is about to be RE-ENTERED.  The re-entered
    round knows one thing the caller cannot know from the outside: whether
    it ENDED (it wrote a verdict) or HANDED OVER (it dispatched a repair
    executor of its own and returned).  The close gate starts this round
    SYNCHRONOUSLY, so the caller's exit happens right after it — and
    before this change the caller had to guess, and guessed "handed over"
    every time: the services of a round that had already ended were never
    reaped and the plan's phase stayed ``executing`` for ever.

    So the round reports its own ending into ``outcome``.  It is optional:
    a caller with no hand-off record to fill (the ``/start`` resume
    path) keeps the old behaviour.
    """

    def _record_terminal(
        status: str, stop_reason: str, token: Optional[str] = None,
    ):
        """Persist a terminal verification outcome for this plan.

        The loop's own ``_record_terminal`` (a closure over the same
        two arguments) does exactly this; it is re-bound here because
        this factory must not reach into the loop's scope.

        2026-11-01: the round's token travels with the write.  It is
        CAPTURED here — when this callback is built — and not read out
        of the in-memory state when the write happens: a newer round
        overwrites that state, and a recorder that read it at write
        time would name the wrong round (and a dead round's verdict
        would land as if the live round had written it).

        2026-11-13: ``token`` names the round INSTANCE the verdict
        belongs to.  It is ``None`` for the verdicts this callback
        writes BEFORE it enters a round of its own — the undrained
        repair guard, the round budget — and those fall back to the
        token the callback was built with: they belong to the round
        that scheduled the repair, not to a round that does not exist
        yet.  Once the callback has entered its own instance, every
        verdict names THAT instance, so a verdict is never filed under
        a round that did not produce it.
        """
        _server._record_verification_terminal(
            plan_id, status, stop_reason,
            round_token=_round_token_of(token) or round_token,
        )

    def _on_repair_complete(returncode: int) -> None:
        """Re-enter verification after repair execution finishes.

        Fires from the background thread spawned by
        :func:`_run_repair_execution_async`. Leaves ``max_rounds``
        alone (it is the plan's immutable budget since 2026-09-15;
        it used to be bumped by 1 per re-entry, which meant the cap
        never bound), stops the chain once the next round would
        exceed it, CASes routing.stage back to ``verification``,
        invokes a fresh ``start_verification_cycle`` with
        ``resume=True`` to skip already-PASSED VPs, then branches on
        the result:
        still failing → another async repair; passed →
        ``_record_terminal("passed", None)``; loop_stopped →
        ``_record_terminal("loop_stopped", stop_reason)``.

        Why a fresh orchestrator instance: ``_previous_failed_ids``
        is checked at the start of every ``check_cycle_conditions``
        call to detect ``same_failure_repeated``. A new
        orchestrator resets that state, which is correct after
        a real executor pass — the prior failures may
        genuinely be fixed and we shouldn't auto-loop-stop on
        the fresh set's first occurrence.

        2026-10-11 / 2026-11-01: a fourth branch, checked first — if the
        repair path recorded an UNDRAINED stop reason
        (``repair_batch_not_drained:``) and repair work is still
        queued, the executor is RE-DISPATCHED instead of starting
        another verification round.  The redispatch is bounded by
        :data:`_MAX_REPAIR_NOT_DRAINED_GUARDS`; only when that bound
        trips does the chain stop (``loop_stopped`` /
        ``repair_never_drained:...``).  The other stop reasons
        (``repair_gate_red`` / ``repair_task_failed``) are verdicts
        about the CODE, not about the queue — they fall through to the
        normal re-entry.  See the module comment above
        :func:`_make_repair_on_complete`.

        2026-11-13: the re-entry is a round INSTANCE of its own; see
        :func:`_make_repair_on_complete`.
        """
        # 2026-11-13 — this callback's round INSTANCE: its own name and
        # lifetime, LOCAL to this invocation (the pure-split branch
        # re-enters this callback, so an enclosing-scope name would be
        # overwritten by the recursive call).  ``_instance_terminal``:
        # did the round really END?  Only an ended round reaps.
        _instance_token = ""
        _instance_plan_dir: Optional[Path] = None
        _instance_terminal = False
        # 2026-12-12: the round this callback is working on.  It is read
        # by the quota arm below, which parks the round, so it has to
        # exist even when the failure happened BEFORE the round number
        # was computed — ``0`` means "nobody said", and the plan's own
        # row is the authority for the round the park keeps.
        _next_round = 0

        # 2026-11-27: a round the watchdog declared dead must not wake
        # up and start work — the zombie-round contract in
        # tests/unit/test_zombie_terminal_refusal.py says every waker
        # asks ``is_invalidated`` first.  ``round_token`` is empty on
        # the ``/start`` resume path, and the check returns False then.
        if _round_is_invalidated(plan_id, round_token):
            _server.logger.warning(
                "[Auto-Verification] repair completion for a round that "
                "was declared dead — not re-entering verification "
                "plan=%s round=%s", plan_id, round_token,
            )
            return

        _server.logger.info(
            "[Auto-Verification] Repair execution finished plan=%s "
            "rc=%d — re-entering verification",
            plan_id, returncode,
        )
        # 2026-09-15: if the operator stopped the
        # plan while this repair was running, do NOT re-enter
        # verification — the chain would restart work the operator
        # explicitly halted (and re-stamp the parked routing row).
        try:
            import verification_cancel as _vc_mod2
            if _vc_mod2.is_cancelled(plan_id):
                _server.logger.warning(
                    "[Auto-Verification] stop requested — not "
                    "re-entering verification plan=%s", plan_id,
                )
                # 2026-12-29 (the hand-off incident): the stop froze the
                # round, but the round's own record still said "running".
                # Nothing was running it — this thread had already ended
                # (the hand-off) — so the record was a lie that outlived
                # the stop: the automatic entry's duplicate guard read it
                # and skipped the round nobody was running, and the
                # watchdog read it and wrote the plan ``failed``.
                #
                # This is a **state convergence**, not a verdict: no
                # terminal write, no re-entry, no failure.  The round is
                # frozen ("pending"), it keeps its number and its
                # verdicts, and the next start resumes it.
                try:
                    _server._converge_stopped_verification_round(
                        plan_id, reason="the operator stopped the plan",
                    )
                except Exception:  # noqa: BLE001 — a convergence is best effort
                    _server.logger.exception(
                        "[Auto-Verification] the stopped round's record could "
                        "not be converged plan=%s", plan_id,
                    )
                return
        except Exception:  # noqa: BLE001
            pass

        # ------------------------------------------------------------------
        # 2026-11-01 — an undrained repair batch is NOT a verdict, it is
        # a piece of work left behind: the executor is re-dispatched
        # (bounded), not the chain stopped.  The full account is in the
        # module comment above :func:`_make_repair_on_complete`.
        #
        # Two signals must agree before the batch is re-dispatched, so a
        # benign bookkeeping hiccup cannot strand a plan: the repair
        # path recorded an UNDRAINED stop reason, AND
        # ``_get_pending_repair_tasks`` still finds queued repair work.
        # ------------------------------------------------------------------
        _repair_stop_reason = _repair_path_stop_reason(plan_id)
        if _repair_stop_reason:
            # 2026-11-02: a repair round PARKED for capacity is not a
            # round that failed to drain — the guard below reads ANY
            # non-empty stop reason that way.  A park is not a terminal
            # verdict, and the undrained guard is not bumped either.
            if _repair_stop_reason == QUOTA_WAIT_PHASE:
                if _park_repair_for_quota(plan_id):
                    _clear_repair_not_drained_guard(plan_id)
                    return
                # The park could not happen — fall through to the
                # guard: a park that did not happen must not look like
                # one that did.
            _still_pending = _get_pending_repair_tasks(plan_id)
            if (
                _still_pending
                and _is_repair_not_drained_reason(_repair_stop_reason)
            ):
                _guard_hits = _bump_repair_not_drained_guard(plan_id)
                if _guard_hits >= _MAX_REPAIR_NOT_DRAINED_GUARDS:
                    # The batch had every chance and still did not
                    # drain.  NOW the chain stops — and it stops with a
                    # reason of its own (``repair_never_drained``), not
                    # with the reason of the batch that never drained.
                    _reason = (
                        f"{_REPAIR_NEVER_DRAINED_REASON_PREFIX}"
                        f"{_repair_stop_reason}:"
                        f"{_guard_hits}x"
                    )
                    _server.logger.error(
                        "[Auto-Verification] repair batch never drained "
                        "— stopping the chain plan=%s: %d repair task(s) "
                        "still pending after %d redispatch(es) "
                        "(repair stop_reason=%s)",
                        plan_id, len(_still_pending), _guard_hits,
                        _repair_stop_reason,
                    )
                    _record_terminal("loop_stopped", _reason)
                    return
                # There is still work to do, so DO IT: the executor is
                # re-dispatched instead of writing a terminal verdict.
                _server.logger.warning(
                    "[Auto-Verification] repair batch did not drain — "
                    "re-dispatching the repair executor plan=%s: %d "
                    "repair task(s) still pending (repair stop_reason=%s, "
                    "guard hit %d/%d)",
                    plan_id, len(_still_pending), _repair_stop_reason,
                    _guard_hits, _MAX_REPAIR_NOT_DRAINED_GUARDS,
                )
                _server._run_repair_execution_async(
                    plan_id, project_dir, tool=tool,
                    on_complete=_on_repair_complete,
                )
                return
            # Either the overlay disagrees with the reason string — the
            # queue is empty after all — or the reason is a verdict
            # about the code (``repair_gate_red`` /
            # ``repair_task_failed``).  Neither is a reason to stop the
            # chain: reset the guard and fall through to the normal
            # re-entry, which verifies the next round.
            _clear_repair_not_drained_guard(plan_id)
        else:
            _clear_repair_not_drained_guard(plan_id)

        # ------------------------------------------------------------------
        # 2026-12-31 —— 这一批修复与失败的验证点**毫无交集**吗？
        #
        # 改了与失败点无关的东西，然后跑一遍验证：那一轮验证只会得到**同样**
        # 的失败（那些点一个都没被碰过）。于是这里**不启动验证轮**：记一条
        # 明确的告警，回到「生成修复任务」的流程 —— 生成器这一次看得见上一
        # 批修复的结果，它知道上一批为什么没打中。
        #
        # 连续两批都打偏 → 停下来问人（自动修复已经两次改不到点子上，再自动
        # 试第三次只是烧钱）。
        #
        # 位置在**轮次实例发出去之前**：这一轮没有验证点要跑，就不该占一个
        # 轮次号，也不该起一个实例（那会让读侧以为这一轮跑过）。
        # ------------------------------------------------------------------
        plan_dir = _server._plan_dir(plan_id)
        _miss = _repair_batch_misses_failed_vps(plan_dir, project_dir)
        if _miss is not None:
            _streak = _repair_no_intersection_count(plan_id) + 1
            _record_repair_no_intersection(plan_id, _streak)
            if _streak >= REPAIR_NO_INTERSECTION_HITL_THRESHOLD:
                _server.logger.error(
                    "[Auto-Verification] the repair batch missed the failing "
                    "verification point(s) %d time(s) in a row plan=%s — "
                    "asking a human and stopping the chain",
                    _streak, plan_id,
                )
                _ask_human_about_repair_misses_failed_vps(
                    plan_id, plan_dir, _miss, _streak,
                )
                _record_terminal(
                    "loop_stopped", REPAIR_MISSES_FAILED_VPS_STOP_REASON,
                )
                return
            _alert_repair_misses_failed_vps(
                plan_id, plan_dir, _miss, _streak,
            )
            _regenerated = _regenerate_and_dispatch_repair(
                plan_id, plan_dir, project_dir,
                tool=tool, on_complete=_on_repair_complete,
            )
            if _regenerated:
                return
            # 没有新的修复任务可生成 —— 这一批打偏了，而模型给不出别的活来。
            # 那就问人（这一轮不算"连续第二次"，但也不能自动继续空转）。
            _ask_human_about_repair_misses_failed_vps(
                plan_id, plan_dir, _miss, _streak,
            )
            _record_terminal(
                "loop_stopped", REPAIR_MISSES_FAILED_VPS_STOP_REASON,
            )
            return
        # 有交集（或答不出来）→ 正常走验证轮，计数清零。
        _record_repair_no_intersection(plan_id, 0)

        try:
            # 2026-09-13: ``open_db`` and ``migrate`` are
            # NOT in scope at the callback's enclosing closure
            # (imports are localised to other helper functions
            # in this file). Import here so the callback
            # doesn't NameError on the very first line that
            # touches the DB.
            from state_machine.db.connection import open as open_db
            from state_machine.db.schema import migrate as _migrate

            # 2026-09-12 (state machine closed-loop fix):
            # ``executing → verification`` is the proper
            # state-machine transition for the post-repair
            # re-entry. ``begin_verification`` (plan_state.py:884+)
            # handles idempotency and bookkeeping.
            #
            # 2026-12-20: the transition is NOT taken here — it is
            # taken ONCE, at the end of this block, naming the next
            # round explicitly (``round_n=_next_round``).
            #
            # It used to be taken HERE, with NO argument, and that
            # ordering was the defect.  ``begin_verification()``
            # without a round writes round 0 into the authoritative
            # ``plan_verification`` row, and the plan is in
            # ``executing`` while its repair runs — a phase that is
            # NOT one of the verification states, so the call is not
            # the no-op the idempotency rule promises: it really
            # wrote.  The row this callback then read (below) was
            # the 0 it had just written, so ``_plan_next_round``
            # answered 1 and EVERY re-entry started at round 1,
            # however many rounds the plan had already spent.  The
            # budget guard below could not trip either: 1 is never
            # above ``max_rounds``.
            #
            # So the round is READ first (below) and the counter is
            # written once, explicitly: the executor completed round
            # N, so the next verification starts at round N+1 — not
            # round 0.  That is the monotonic invariant the round
            # counter is supposed to keep.
            plan_dir = _server._plan_dir(plan_id)

            # 2026-09-15: ``max_rounds`` is the
            # plan's BUDGET and this path must not touch it.
            #
            # It used to do ``min(_cur_max + 1, 10)`` on every
            # re-entry — "so the chain has one more iteration of
            # headroom". The effect was that the cap never bound:
            # ``_next_round`` was computed as ``round + 1`` and the
            # cap grew in lockstep, so a plan whose rounds kept
            # failing could never reach ``max_rounds_reached``. The
            # a production plan showed the fingerprint (``plan_state.json``
            # said 4, ``plan.db`` said 5). The cap must not be
            # raised on every iteration.
            #
            # So: keep the cap exactly as the plan was set up with,
            # and when the next round would exceed it, stop the
            # chain the same way the main loop does. Removing only
            # the bump would have been worse than leaving it — the
            # "still failing → spawn next repair" branch below has
            # no ceiling check of its own, so the chain would have
            # re-entered round N+1 forever.
            _v_conn = open_db(_server._state_db_path())
            try:
                _migrate(_v_conn)
                from state_machine.repositories.verification_repository import (
                    VerificationRepository as _VR2,
                )
                _vr = _VR2(_v_conn)
                _cur = _vr.current(plan_id)
                (
                    _next_round,
                    _new_max,
                    _round_budget_exhausted,
                ) = _plan_next_round(_cur)
                # 2026-12-28（P7，F4）：轮次号**不在这里写**了。
                #
                # 它由派发在**预检放行之后**写（``init_round=True``，见下面
                # 那次 ``_dispatch_verification_round``）—— 与主 loop 走的是
                # 同一条路。这一轮被预检拒绝（base drift / 血统）时，它连
                # worker 都没起、验证点一个没跑，不该花掉一轮预算；以前这里
                # 先写轮次号，被拒绝的一轮就白白花掉一轮，而且没有东西可归还
                # （轮次号已经是当前轮次，归还等于把它减回去，减的是别人）。
            finally:
                _v_conn.close()

            if _round_budget_exhausted:
                _server.logger.warning(
                    "[Auto-Verification] round budget exhausted "
                    "plan=%s — round %d would exceed max_rounds=%d; "
                    "stopping the chain (the cap is immutable "
                    "since 2026-09-15)",
                    plan_id, _next_round, _new_max,
                )
                # The budget is spent, so NO round instance is entered:
                # there is no round to own, and minting one would put
                # a name in the owner registry for a round that never
                # ran.  The verdict belongs to the round that
                # scheduled the repair.
                _record_terminal(
                    "loop_stopped", "max_rounds_reached",
                )
                return

            # ------------------------------------------------------------------
            # 2026-11-13 — enter THIS round instance.
            #
            # The order below is the contract:
            #
            #   1. mint the instance's own token;
            #   2. claim the plan's "current service owner" role — a
            #      live round that holds it keeps it, and this round
            #      refuses to start;
            #   3. open the ledger scope under that token;
            #   4. stamp the token onto the in-memory state, so the
            #      watchdog knows which round to clean up;
            #   5. preflight / dispatch.
            #
            # The claim comes BEFORE the preflight on purpose: the
            # services the preflight brings up are recorded under the
            # plan's current owner, and an ownerless service is one
            # nobody may reap.  Claiming afterwards would put them
            # back into the state this whole change exists to remove.
            # ------------------------------------------------------------------
            _instance_token = _new_round_instance_token()
            _instance_plan_dir = plan_dir
            # The round that scheduled this repair handed the plan over
            # to this one, and the ownership it left behind is stale —
            # it must not refuse this round's claim.  See
            # :func:`_release_handover_service_owner`.
            _release_handover_service_owner(plan_dir, round_token)
            if not _claim_round_instance_ownership(
                plan_dir, _instance_token,
            ):
                _server.logger.warning(
                    "[Auto-Verification] repair callback: another live "
                    "round holds the plan's service-owner role — NOT "
                    "starting this round plan=%s round=%s",
                    plan_id, _instance_token,
                )
                # This round started no service, so it reaps nothing;
                # the finally below still releases its name.
                #
                # 2026-12-13 (third review round): the round IS over —
                # the verdict says so — so it ends as terminal.  It did
                # not before: the flag stayed False, the ``finally``
                # below treated the round as a hand-off, and nobody
                # reaped anything.  A plan that could not claim its
                # service-owner role kept its services up for ever and
                # its phase stuck at ``executing``.
                _record_terminal(
                    "failed", SERVICE_OWNER_CLAIM_REFUSED_STOP_REASON,
                    token=_instance_token,
                )
                _instance_terminal = True
                return
            _open_round_in_ledger(plan_dir, _instance_token)
            try:
                _stamp_round_token(plan_id, _instance_token)
            except Exception:  # noqa: BLE001 — the stamp must not stop
                # the round: it only tells the watchdog WHICH round to
                # clean up, and a round that cannot say so is still a
                # round that can be cleaned up by its own exit.
                _server.logger.warning(
                    "[verification_loop] could not stamp the round token "
                    "plan=%s round=%s", plan_id, _instance_token,
                    exc_info=True,
                )

            # 2026-09-12: replace the raw routing CAS
            # (lines 6223-6260 below in the OLD version) with
            # ``begin_verification(round_n=_next_round)`` so
            # the post-repair re-entry goes through the
            # proper state-machine edge
            # ``executing → verification``. ``begin_verification``
            # is a no-op when the plan is already in a
            # ``verification_*`` state (idempotent re-entry),
            # so this is safe even when the executor subprocess
            # raced ahead and CAS'd the phase to
            # ``verification``.
            #
            # 2026-12-20: this is the re-entry's ONLY round write, and
            # it names the round explicitly.  ``_next_round`` was
            # computed from the row this callback read BEFORE anything
            # wrote, so it is the round after the one that really
            # finished — never 0, and never a round the callback
            # invented on its way here.
            if plan_dir.exists():
                ps = _server.PlanState(plan_dir)
                ps.reload()
                ps.begin_verification(round_n=_next_round)

            # Invoke a fresh verification round.
            try:
                # 2026-11-01: the re-entered round opens its own scope in
                # the process ledger.  The loop that scheduled this repair
                # closed its round when it handed the plan over, so the round
                # has to be opened again for the tool this callback creates
                # to belong to one — a tool that belongs to no round is a
                # tool nobody may kill.
                # 2026-11-13: the scope is opened under THIS instance's
                # own token — here and again when the instance was
                # entered above.  The tool this round creates then
                # belongs to the round that is running it, and not to
                # the dead round whose token the callback used to
                # carry.
                _open_round_in_ledger(plan_dir, _instance_token)
                try:
                    _coding_tool = _server.create_coding_tool(
                        tool, cwd=str(project_dir), scene="verification",
                        logger=_verification_event_logger(plan_dir),
                    )
                    # 2026-11-01 — the re-entered round's queries are
                    # capped like every other verification query: a
                    # dispatch that outstays the ceiling is killed and
                    # fails with a HardTimeoutError.
                    # 2026-11-10: the cap now comes from the tool
                    # itself — ``create_coding_tool`` builds a
                    # verification-scene tool, and that tool carries
                    # the ceiling from its own constructor.
                    _register_round_tool(
                        plan_dir, _instance_token, _coding_tool,
                    )
                    _verif_repo = None
                    try:
                        _vc, _vr2, _vv = _server._open_verification_state()
                        _verif_repo = _vv
                        # 2026-09-15 FIX — do NOT close ``_vc`` here.
                        # The repository is BOUND to this connection;
                        # closing it left the freshly-started round
                        # writing through a dead handle (see
                        # ``_bind_verification_state_conn``).
                        _bind_verification_state_conn(plan_id, _vc)
                    except Exception:
                        _verif_repo = None
                    _new_orch = _server.VerificationOrchestrator(
                        plan_dir, project_dir,
                        coding_tool=_coding_tool,
                        verif_repo=_verif_repo,
                    )
                    # 2026-09-15 FIX — flip the in-memory entry to
                    # ``running`` BEFORE the cycle starts. This
                    # callback only wrote the result AFTER the round
                    # finished, so for the entire duration of the
                    # re-entered round the map still held the
                    # PREVIOUS round's terminal status: /api/system/
                    # active reported ``total_active: 0`` and the card
                    # showed the old verdict while VPs were actively
                    # running (observed live through round 2).
                    _mark_verification_round_running(
                        plan_id, _next_round,
                    )
                    _report, _round_conflict = _dispatch_verification_round(
                        plan_id, plan_dir, _new_orch, _next_round,
                        resume=True,
                        project_dir=project_dir,
                        tool_type=tool,
                        round_token=round_token,
                        # 2026-12-28（P7，F4）：轮次号由派发在**预检放行
                        # 之后**写 —— 与主 loop 同一条路。被预检拒绝的一轮
                        # 不写轮次号、不起 worker、不发事实，也不花掉一轮
                        # 预算。
                        max_rounds=_new_max,
                        init_round=True,
                    )
                finally:
                    _close_round_in_ledger(plan_dir, _instance_token)
                if _round_conflict is not None:
                    # 2026-10-25: another live round owns this plan, so
                    # this re-entry dispatched no VP.  The repair chain
                    # stops here; the refusal is recorded in the plan's
                    # execution log and the round that owns the plan
                    # keeps its verdict.
                    _record_round_lease_refusal(
                        plan_id, plan_dir, _round_conflict,
                    )
                    return
                # 2026-10-25 (repair-r1-33): the round's services were
                # not usable, so the round dispatched nothing and
                # measured nothing.  The judgment phase must not run on
                # it — it would read the blocked round as a failure and
                # send the repair chain after a product nobody ever
                # looked at, round after round, until the budget ran
                # out.  The chain ends here; the refusal was written
                # down by the dispatch.
                #
                # 2026-12-13 (third review round): the round IS over —
                # the chain ends here and the dispatch wrote the refusal
                # down — so it ends as terminal.  It did not before: the
                # flag stayed False, the ``finally`` below read the
                # round as a hand-off, and nobody reaped the services it
                # had brought up.  A plan whose services could not be
                # used kept them running and its phase stuck at
                # ``executing``.
                if _service_preflight_blocked_report(_report) is not None:
                    _instance_terminal = True
                    return
                # 2026-11-01: the round was blocked by the
                # binary-freshness preflight — the working tree was not
                # fresh, so every verification point would have graded
                # stale code.  The round dispatched nothing and measured
                # nothing: the judgment phase must not run on it, it
                # would read the blocked round as a failure and send the
                # repair chain after a product nobody ever looked at.
                #
                # This is the SECOND judgment point — the auto-loop's
                # own round is the first — and the blocked round is owed
                # the same treatment here.  The terminal verdict is
                # written down as well: a bare ``return`` would leave
                # this path's stop reason unrecorded.
                if _binary_freshness_blocked_report(_report) is not None:
                    _record_terminal(
                        "loop_stopped", BINARY_FRESHNESS_PREFLIGHT_ERROR_KIND,
                        token=_instance_token,
                    )
                    _instance_terminal = True
                    return
                # 2026-10-30 (VP-012): the round was blocked by the
                # base-drift check — the branch had drifted away from
                # its base and merging the base back left conflicts.
                # The round dispatched nothing, so its report is empty:
                # sending it to ``check_cycle_conditions`` would read
                # the block as a failure and send the repair chain
                # after a product nobody ever looked at.  This is the
                # SECOND judgment point — the auto-loop's own round is
                # the first — and the blocked round is owed the same
                # treatment here.
                _base_drift_blocked = _base_drift_blocked_report(_report)
                if _base_drift_blocked is not None:
                    # 2026-12-12（base-drift 空派单）：这一轮自己写的那条
                    # 任务可能写在 worker 的**沙箱**里 —— 执行器读的是权威库，
                    # 读不到它。权威库在父进程手里，所以父进程自己写一条，
                    # 并且只有写完**读得到**才派活。
                    _repair_task_id = _ensure_base_drift_repair_task(
                        plan_id, plan_dir, project_dir, _next_round,
                        _base_drift_blocked,
                    )
                    _base_drift_report = dict(_report)
                    _base_drift_report["base_drift_repair_task_id"] = (
                        _repair_task_id
                    )
                    if _base_drift_round_action(_base_drift_report) == "repair":
                        # The conflict went through the repair channel
                        # that already exists, so the round hands the
                        # plan to the executor the way every other
                        # repair round does.  The callback is the one
                        # that is running — this scope has no loop
                        # outcome to hand over, and a second callback
                        # would be a second post-repair chain.
                        #
                        # The work is a BASE MERGE, not a product-code
                        # fix, so the executor runs under the merge's own
                        # provider-routing scene.  The scene reaches the
                        # child process through the environment.
                        #
                        # The blocked round is written down FIRST: the
                        # row and the audit event are the evidence that
                        # this round never ran, and the hand-off must
                        # not leave the plan without them.
                        _record_base_drift_round_block(
                            plan_id,
                            round_token,
                            _base_drift_blocked,
                            repair_task_id=_repair_task_id,
                        )
                        _server._run_repair_execution_async(
                            plan_id, project_dir, tool=tool,
                            on_complete=_base_drift_zero_progress_guard(
                                plan_id, _repair_task_id,
                                _on_repair_complete,
                                stop=lambda: _stop_base_drift_never_progressed(
                                    plan_id, plan_dir, _repair_task_id,
                                    _instance_token,
                                ),
                            ),
                            scene=base_drift.BASE_DRIFT_MERGE_SCENE,
                        )
                        return
                    # No repair task behind the conflict: there is
                    # nothing to repair with, so the round ends here
                    # and says why.
                    _server.logger.warning(
                        "[Auto-Verification] repair callback: round "
                        "blocked by base drift — no repair task to run; "
                        "stopping plan=%s",
                        plan_id,
                    )
                    _record_terminal(
                        "loop_stopped", BASE_DRIFT_CONFLICTS_STOP_REASON,
                        token=_instance_token,
                    )
                    _instance_terminal = True
                    return
                # 2026-12-28（P7）：这一轮被**血统自检**拒绝（血统自检现在跑
                # 在 loop 的决策点，也就是预检里）。这一轮根本没有开始：没有
                # 轮次号、没有 worker、没有验证点 —— 判定段不能跑，轮次号也
                # 没有花掉过、没有东西要归还。
                _lineage_blocked = _lineage_blocked_report(_report)
                if _lineage_blocked is not None:
                    _server.logger.warning(
                        "[Auto-Verification] repair callback: round blocked "
                        "by lineage — the tree under verification does not "
                        "descend from the base; stopping plan=%s",
                        plan_id,
                    )
                    _record_terminal(
                        "loop_stopped", LINEAGE_UNRELATED_HISTORY_STOP_REASON,
                        token=_instance_token,
                    )
                    _instance_terminal = True
                    return
                # The round has run against the addresses the ledger
                # names — write them down (2026-10-25, repair-r1-25).
                _record_dispatch_bindings(
                    plan_dir, plan_id,
                    reason=(
                        f"round {_next_round} dispatched to the addresses "
                        f"its services were bound to"
                    ),
                )
                _result = _new_orch.check_cycle_conditions(
                    _report, round_number=_next_round,
                )

                # Persist the result into the in-memory
                # ``_verification_state`` so /progress reads
                # it. This runs on a background thread, not
                # the FastAPI request thread, so we use the
                # lock-protected dict mutation path.
                with _server._verification_lock:
                    _v_state = _server._verification_legacy_state.setdefault(
                        plan_id, {},
                    )
                    _v_state["verification_round"] = _next_round
                    _v_state["verification_status"] = _result.get(
                        "status", "running",
                    )
                    _v_state["repair_tasks"] = _result.get(
                        "repair_tasks", [],
                    )
                    _v_state["stop_reason"] = _result.get(
                        "stop_reason",
                    )
                    # 2026-09-14: keep the split record on the
                    # in-memory state too — the card reads
                    # ``vp_splits`` from the progress payload.
                    _v_state["vp_splits"] = (
                        _result.get("vp_splits") or []
                    )
                    # 2026-10-23: the intent gate's verdict belongs on
                    # the state as well — a conflict that only lives in
                    # the round's result is gone once the round ends.
                    _intent_fields = _repair_intent_round_fields(
                        _result,
                    )
                    _v_state["intent_conflicts"] = (
                        _intent_fields["intent_conflicts"]
                    )
                    _v_state["needs_operator_decision"] = (
                        _intent_fields["summary"][
                            "needs_operator_decision"
                        ]
                    )
                    _v_state["updated_at"] = (
                        datetime.now().isoformat()
                    )

                # Persist repair_tasks.json to disk so the
                # next server restart sees the new round /
                # status. Mirrors the
                # _run_auto_verification_loop body at
                # server.py:5516.
                try:
                    _rt_payload = _result.get(
                        "repair_tasks", [],
                    ) or []
                    if not isinstance(_rt_payload, list):
                        _rt_payload = []
                    # 2026-10-23: the round entry is built by the same
                    # helper the auto-loop uses, so the intent facts
                    # (conflicts + the operator-decision flag) land on
                    # the snapshot no matter which path wrote it.
                    _rt_entry = _build_repair_round_entry(
                        _next_round, _rt_payload, _result,
                    )
                    _rt_path = (
                        _server._plan_dir(plan_id)
                        / "verification_repair_tasks.json"
                    )
                    _rt_path.parent.mkdir(
                        parents=True, exist_ok=True,
                    )
                    with _rt_path.open(
                        "w", encoding="utf-8",
                    ) as _rtf:
                        json.dump(
                            {
                                "plan_id": plan_id,
                                **_rt_entry,
                            },
                            _rtf,
                            ensure_ascii=False,
                            indent=2,
                        )
                except Exception:
                    _server.logger.exception(
                        "[repair_async] repair_tasks.json write "
                        "failed plan=%s",
                        plan_id,
                    )

                # Branch on result.
                # 2026-09-12: also check DB for pending
                # RP-* tasks — same  as the
                # main loop fix. If executor produced new
                # tasks OR DB has pending tasks from prior
                # rounds, run the executor.
                _new_repair = _result.get("repair_tasks") or []
                _pending_in_db = _get_pending_repair_tasks(
                    plan_id,
                    _round_failed_vp_ids(_new_orch, _report),
                )
                if _pending_in_db and not _new_repair:
                    _server.logger.info(
                        "[Auto-Verification] Post-repair round "
                        "%d: orchestrator returned %d new tasks "
                        "but %d pending in DB — running DB queue",
                        _next_round, len(_new_repair),
                        len(_pending_in_db),
                    )
                    _new_repair = _pending_in_db

                # 2026-12-24 — a repair-task generation FAILURE is not
                # convergence, and this callback used to read it as one.
                #
                # The main loop checks ``repair_generation_error`` BEFORE
                # it reads an empty repair list as "nothing to repair".
                # This callback did not, so a generation failure (the LLM
                # call died, or it replied with nothing usable) fell
                # through to the "no repair tasks" dead end below: the
                # plan was routed to ``executing``, the executor found
                # nothing to run, the chain came back here, and the round
                # budget ran out with a verdict that named the budget
                # instead of the fault.
                #
                # The ORDER is the main loop's own: the DB's pending RP-*
                # tasks are merged into ``_new_repair`` FIRST, so a queue
                # that still holds repair work is drained rather than
                # retried.  Only a round that ends with no repair work at
                # all, that carries a generation error, and that is not a
                # pure VP split takes this branch — a split round has an
                # empty repair list for an entirely different reason, and
                # its children still need a round.
                _gen_error = _result.get("repair_generation_error")
                if (
                    not _new_repair
                    and _gen_error
                    and not _round_is_pure_split(_result)
                ):
                    _server.logger.warning(
                        "[Auto-Verification] Post-repair round %d: "
                        "repair-task generation FAILED (not a "
                        "convergence) — retrying the round instead of "
                        "routing to executing plan=%s",
                        _next_round, plan_id,
                    )
                    # The round's own record says why the round ended.
                    _gen_state = _server._legacy_round_record(plan_id)
                    if _gen_state:
                        _gen_state["stop_reason"] = (
                            "repair_generation_failed"
                        )
                        _gen_state["repair_generation_error"] = _gen_error
                        _gen_state["updated_at"] = (
                            datetime.now().isoformat()
                        )
                    # The main loop's rule for the same event: a
                    # generation failure that was an ANSWER, not a
                    # fault, needs a human now — retrying asks the model
                    # the same question and gets the same answer.  Only
                    # ``empty_parse`` asks; a ``call_failed`` round
                    # (timeout / outage / empty reply) is transient and
                    # keeps today's behaviour.
                    if (
                        _result.get("repair_generation_error_kind")
                        == "empty_parse"
                    ):
                        _ask_human_about_unusable_repair(
                            _new_orch, plan_dir, _next_round,
                            _result, _report,
                        )
                    # Recorded, not terminal: the chain is still working
                    # this plan, so the routing row stays where it is.
                    _repair_generation_failed(
                        plan_id, _gen_error,
                        round_token=_instance_token,
                    )
                    if _next_round >= _new_max:
                        # The budget is spent.  Ask before the terminal
                        # write, so the operator is handed a decision
                        # rather than a closed plan.
                        _ask_human_about_repair_budget_exhausted(
                            plan_dir, _new_max, _gen_error,
                            _result.get("repair_generation_error_kind"),
                            _next_round,
                        )
                        _record_terminal(
                            "loop_stopped", "max_rounds_reached",
                            token=_instance_token,
                        )
                        _instance_terminal = True
                        return
                    # Retry: re-enter verification for the next round.
                    # The re-entry resumes (resume=True re-runs only the
                    # failed VPs) and the generation is attempted again;
                    # the round budget bounds the retries.
                    return _on_repair_complete(0)

                if _new_repair:
                    _server.logger.info(
                        "[Auto-Verification] Post-repair round %d "
                        "still failing plan=%s — spawning next "
                        "repair",
                        _next_round, plan_id,
                    )
                    # 2026-10-22: the operator stopped the plan while
                    # this round was running. The repair tasks are
                    # already written, but dispatching the executor now
                    # would restart work the operator explicitly halted
                    # — the same reason the round-boundary check above
                    # skips the judgment / repair chain.
                    import verification_cancel as _vc_dispatch
                    if _vc_dispatch.is_cancelled(plan_id):
                        _server.logger.warning(
                            "[Auto-Verification] stop requested — not "
                            "dispatching repair plan=%s", plan_id,
                        )
                        return
                    _server._run_repair_execution_async(
                        plan_id, project_dir, tool=tool,
                        on_complete=_on_repair_complete,
                    )
                elif _result.get("status") == "passed":
                    # 2026-11-19: this exit used to write the terminal
                    # itself, which BYPASSED the finishing gate: a plan
                    # that declares a requirement book was closed as
                    # ``completed`` right here and the finishing stage
                    # never started.  The passed exit now goes through the
                    # ONE decision point (:func:`_handle_passed_round`),
                    # so both exits from a passed round agree.
                    _handed_off = _handle_passed_round(
                        plan_id,
                        _next_round,
                        _server.PlanState(_server._plan_dir(plan_id)),
                        round_token=_instance_token,
                    )
                    # 2026-12-12 (second review round): the gate says
                    # whether the work went somewhere else.  A close-gate
                    # dispatch IS a hand-off — the merge executor is still
                    # going to run — and this callback's ``finally`` reaps
                    # the plan's services when the round ends as
                    # terminal.  That is the "services reaped underneath
                    # the merge" defect, on this path: the merge was
                    # about to use the very services the reap took away.
                    _instance_terminal = not _handed_off
                elif _result.get("status") == "loop_stopped":
                    _record_terminal(
                        "loop_stopped",
                        _result.get("stop_reason"),
                        token=_instance_token,
                    )
                    _instance_terminal = True
                elif _round_is_pure_split(_result):
                    # 2026-09-14: this round's only
                    # forward work is a VP split — nothing for the
                    # executor to do, so chain straight into the next
                    # verification round, which runs the children.
                    # Guarded by the round cap so a
                    # split→verify→split chain cannot recurse forever.
                    if _next_round >= _new_max:
                        _server.logger.warning(
                            "[Auto-Verification] pure split at the "
                            "round cap (%d/%d) — stopping; split "
                            "children were not verified",
                            _next_round, _new_max,
                        )
                        _record_terminal(
                            "loop_stopped", "max_rounds_reached",
                            token=_instance_token,
                        )
                        _instance_terminal = True
                    else:
                        _server.logger.warning(
                            "[Auto-Verification] Post-repair round %d "
                            "is a pure split — re-entering "
                            "verification without executing",
                            _next_round,
                        )
                        _on_repair_complete(0)
                else:
                    # 2026-11-22（与主循环对齐）：本轮确实有失败项、却一条
                    # 修复任务都没有 —— 这不是「没什么要修的」，而是「有失败
                    # 却没人把它变成任务」。
                    #
                    # 以前这两种情况走的是同一条路：回到 ``executing``，让
                    # 执行器去排空剩下的工作。执行器发现没活可干，退出来，
                    # 链子又回到验证 —— 一个静默的空转闭环：计划永远不收敛，
                    # 也永远不说为什么。主循环早已把这两件事分开，这里跟上。
                    _has_failures, _failure_text = _round_failure_summary(
                        _new_orch, _report, _result,
                    )
                    if _has_failures:
                        # orchestrator 自己给的 stop_reason（比如
                        # ``same_failure_repeated_after_max_attempts``）比
                        # 这条通用理由具体，但它只写进日志：写进行上的那个
                        # 理由是「有失败、却没人把它们变成任务」—— 这才是
                        # 操作者要回答的问题。
                        _own_reason = _result.get("stop_reason")
                        _server.logger.warning(
                            "[Auto-Verification] Post-repair round %d: "
                            "%s、0 条修复任务 —— 交给人工裁定"
                            "（orchestrator 自己给的 stop_reason：%s）",
                            _next_round, _failure_text,
                            _own_reason or "（没有）",
                        )
                        _ask_human_about_dead_end_without_repair(
                            _new_orch, plan_dir, _next_round,
                            _failure_text,
                        )
                        _dead_end_terminal(
                            plan_id,
                            FAILURES_WITHOUT_REPAIR_TASKS_STOP_REASON,
                            # 这是一条**终态**：链条到此为止，等人来裁。
                            # 继续回 executing 只会再空转一圈。
                            chain_ending=True,
                            # 不回滚到 queued：计划停在 verification
                            # 这一族里，等着被重启或被人工接手。
                            rollback_to_ready=False,
                            round_token=_instance_token,
                        )
                        _instance_terminal = True
                        return
                    # 没有失败项 —— 「没什么要修的」，走排空路由（下面）。
                    #
                    # 2026-09-17 — same treatment as
                    # the main loop's dead end: "原本就已经跳到了
                    # taskready，你直接去跳到那个 executing 状态…
                    # 如果发现没有任务，那不就跳转到 verification
                    # 吗？"
                    #
                    # An empty repair queue is not convergence, it is
                    # "go drain whatever execution work remains". The
                    # round already left the plan in
                    # ``verification_repairing``, so this is the
                    # declared ``verification_repairing → executing``
                    # edge. The executor decides whether there is
                    # work; finding none just exits and hands the
                    # chain back here.
                    #
                    # The round budget still bounds this: the guard
                    # at the top of this callback stops the recursion
                    # once ``_next_round`` would exceed the cap.
                    _dead_end_terminal(
                        plan_id,
                        _result.get("stop_reason")
                        or "no_repair_tasks",
                        chain_ending=False,
                        rollback_to_ready=False,
                        round_token=_instance_token,
                    )
                    _server.logger.warning(
                        "[Auto-Verification] Post-repair round %d: no "
                        "repair tasks — routing to executing to drain "
                        "remaining work plan=%s",
                        _next_round, plan_id,
                    )
                    # 2026-10-22: the operator stopped the plan — do
                    # not route it to ``executing`` and do not dispatch
                    # the executor. The check sits BEFORE the routing
                    # call so the plan is not moved into a phase that
                    # says "work is about to run".
                    import verification_cancel as _vc_dispatch
                    if _vc_dispatch.is_cancelled(plan_id):
                        _server.logger.warning(
                            "[Auto-Verification] stop requested — not "
                            "dispatching repair plan=%s", plan_id,
                        )
                        return
                    try:
                        _new_orch.confirm_repair_and_rerun()
                    except Exception:  # noqa: BLE001
                        _server.logger.exception(
                            "[Auto-Verification] could not route the "
                            "post-repair dead end to executing "
                            "plan=%s — stopping", plan_id,
                        )
                        _record_terminal(
                            "failed", "post_repair_reroute_failed",
                            token=_instance_token,
                        )
                        _instance_terminal = True
                    else:
                        _server._run_repair_execution_async(
                            plan_id, project_dir, tool=tool,
                            on_complete=_on_repair_complete,
                        )
            except Exception as _exc:
                # 2026-12-12 — a provider chain that ran out of budget is
                # NOT a crash.  It is the round stopping and coming back,
                # and the round is parked under the SAME word the
                # execution side parks under.  Recording
                # ``post_repair_verification_crashed`` here is what
                # turned a five-hour quota window into a failed plan:
                # the crash verdict says something about the round, and
                # this round never said anything about the product.
                #
                # A round number of 0 means "nobody said" — the plan's
                # own row is the authority for the round the park keeps.
                if isinstance(_exc, QuotaWaitExhausted):
                    _park_round_for_quota_exhaustion(
                        plan_id, _next_round, _exc,
                    )
                    # 2026-12-12 (review round 2, finding 6): a parked
                    # round is a round that ENDED — it is waiting for the
                    # window, not working.  The instance's exit below
                    # reaps the services only when the round really
                    # ended, and a park is such an end: the services
                    # this instance started have no user for the whole
                    # quota window, and the resume brings its own.
                    #
                    # Without this the instance released its name but
                    # kept its services, and the plan's dev servers sat
                    # there for the whole window — the "services stay
                    # resident" half of the finding.
                    _instance_terminal = True
                    return
                # 2026-12-23 — an INTERRUPTED round is not a crashed
                # one, and this arm used to write the crash verdict for
                # both interruptions the round can end in:
                #
                # * the operator stopped the plan
                #   (``VerificationCancelled``);
                # * the SERVER's own shutdown killed the worker
                #   (``VerificationInterruptedByShutdown``, and the
                #   shutdown evidence itself).
                #
                # A crash verdict says something about the product —
                # "this round broke" — and a round that was merely put
                # down said nothing about the product at all.  Writing
                # ``failed`` / ``post_repair_verification_crashed`` for
                # one of them is a terminal answer to a question nobody
                # asked, and it costs the plan the round: the next
                # boot's recovery scan finds a fresh shutdown checkpoint
                # and a row that says "failed", and has to take the
                # verdict back again.
                #
                # So no verdict is written here.  The round stays
                # unfinished, the checkpoint the shutdown left behind
                # stays the evidence, and the next boot's recovery scan
                # owns what happens to the plan.
                if isinstance(_exc, VerificationCancelled) or (
                    _verification_shutdown_evidence(plan_id)
                ):
                    _server.logger.warning(
                        "[repair_async] the post-repair round was "
                        "INTERRUPTED, not crashed plan=%s (%s) — no crash "
                        "verdict is written; the shutdown checkpoint and "
                        "the next boot own the round",
                        plan_id, type(_exc).__name__,
                    )
                    return
                _server.logger.exception(
                    "[repair_async] post-repair verification "
                    "crashed plan=%s",
                    plan_id,
                )
                _record_terminal(
                    "failed", "post_repair_verification_crashed",
                    token=_instance_token,
                )
        except Exception as _outer_exc:
            # 2026-12-12 — the same rule at the outer arm: a quota
            # exhaustion parks the round, it does not record a crash.
            if isinstance(_outer_exc, QuotaWaitExhausted):
                _park_round_for_quota_exhaustion(
                    plan_id, _next_round, _outer_exc,
                )
                # 2026-12-12 (review round 2, finding 6): the park ends
                # the round — see the arm above for the whole argument.
                _instance_terminal = True
                return
            # 2026-12-23 — the same rule as the inner arm: an
            # interrupted round gets no crash verdict.  The outer arm
            # is the one that catches what the inner arm let through,
            # so it has to ask the same question.
            if isinstance(_outer_exc, VerificationCancelled) or (
                _verification_shutdown_evidence(plan_id)
            ):
                _server.logger.warning(
                    "[repair_async] the post-repair callback was "
                    "INTERRUPTED, not crashed plan=%s (%s) — no crash "
                    "verdict is written",
                    plan_id, type(_outer_exc).__name__,
                )
                return
            _server.logger.exception(
                "[repair_async] _on_repair_complete crashed "
                "plan=%s",
                plan_id,
            )
            try:
                _record_terminal(
                    "failed", "repair_callback_crashed",
                    token=_instance_token,
                )
            except Exception:
                pass
        finally:
            # 2026-11-13 — this instance's own exit.
            #
            # The instance releases its name on EVERY path — the
            # terminal ones, the hand-off, the exception.  A name
            # left in the owner registry is a role nobody can take
            # over: the next round would find an owner it may not
            # displace, and the services of a round that is over would
            # stay recorded under it.
            #
            # It reaps only when the round really ENDED.  A hand-off
            # (the repair executor is still in flight) and an
            # exception leave the services running: the workflow has
            # not exited, and the next round is about to use them.
            #
            # 2026-12-13 (third review round): the same fact is
            # reported to the caller, because the caller is about to
            # make the very decision this flag makes — reap or not,
            # settle the phase or not.  A round that ended says so
            # (``handed_off`` stays False); a round that dispatched
            # work of its own says so too (the flag is raised).
            # Only ever RAISED here: a hand-off that already happened
            # is not withdrawn by a later exit.
            if outcome is not None and not _instance_terminal:
                outcome.handed_off = True
            if _instance_token and _instance_plan_dir is not None:
                _end_round_instance(
                    plan_id, _instance_plan_dir, _instance_token,
                    terminal=_instance_terminal,
                    reason="repair_round_instance_exit",
                )
    return _on_repair_complete


#: What the record of a round says about the round — the answers the
#: automatic entry's duplicate-start guard distinguishes.
_AUTO_ROUND_GHOST = "ghost"
_AUTO_ROUND_LIVE = "live"
_AUTO_ROUND_HANDOFF = "handoff"
_AUTO_ROUND_PARKED = "parked"
_AUTO_ROUND_DEAD = "dead"


def _classify_existing_auto_round(
    plan_id: str, existing: Dict[str, Any],
) -> str:
    """What the record of the round this start would duplicate REALLY is.

    The duplicate-start guard used to ask one question — "does the record
    say ``running``?" — and the answer was a **copy of an older moment**.
    A record says ``running`` for as long as nobody changes it, so a
    round whose thread ended (a hand-off that finished, a round the
    operator stopped, a round whose repair executor was killed) still
    says ``running``.  The guard then skipped the round nobody was
    running, and the plan sat there with nothing running it (the
    2026-12-29 hand-off incident).

    So the guard asks a **live fact** instead, and the answers come from
    the handles — the same handles the watchdog's death ladder reads, so
    the two cannot disagree about the same plan:

    * ``_AUTO_ROUND_GHOST`` — a recovered record with no thread: the
      round was rebuilt from disk after the process that ran it died, and
      nobody is running it.  (2026-12-24, the boot-299 incident.)
    * ``_AUTO_ROUND_LIVE`` — the round's thread is alive, or it has not
      bound one yet, or its thread cannot be asked.  A live round owns
      the plan and the start is refused.
    * ``_AUTO_ROUND_HANDOFF`` — the round's thread is gone, but a repair
      execution is still in flight: the round handed the plan over and
      is not over.  It is not dead either — a second round on top of it
      would run the same plan twice.
    * ``_AUTO_ROUND_PARKED`` — the round is waiting for a quota window.
      Waiting is not dead, and a parked round must not be started a
      second time.
    * ``_AUTO_ROUND_DEAD`` — the round's thread is gone, nothing of it
      is in flight and it is not parked: **nobody is running this
      round**.  This is the case the status string cannot express.

    The hand-off is asked first and the park second, exactly as the
    watchdog's ladder asks them, and a read that fails is read the way
    the ladder reads it: a failed in-flight read is not a hand-off, and a
    failed park read is not a park.  The ladder judges such a round dead
    and writes the plan ``failed``; if this guard called it live, the two
    would contradict each other within seconds — the guard would refuse
    the start and the watchdog would write the failure.
    """
    if existing.get("recovered") is True and existing.get("thread") is None:
        return _AUTO_ROUND_GHOST
    if _server._legacy_round_blocks_a_second_start(existing):
        return _AUTO_ROUND_LIVE
    try:
        if _server._plan_execution_in_flight(plan_id):
            return _AUTO_ROUND_HANDOFF
    except Exception:  # noqa: BLE001 — a failed read is not a hand-off
        _server.logger.exception(
            "[verification_loop] the in-flight execution record could not "
            "be read plan=%s — the round is judged dead", plan_id,
        )
    try:
        if _plan_parked_for_quota(plan_id):
            return _AUTO_ROUND_PARKED
    except Exception:  # noqa: BLE001 — an unreadable park is no park
        _server.logger.exception(
            "[verification_loop] the quota park could not be read plan=%s "
            "— the round is judged dead", plan_id,
        )
    return _AUTO_ROUND_DEAD


def _demote_stale_round_to_pending(
    existing: Dict[str, Any], plan_id: str, why: str,
) -> None:
    """A round nobody is running does not own the plan — say "pending".

    The demotion is the manual route's, word for word
    (``routes.verification``'s ``/start``): the round this start is
    about to run IS the running one, so the field that says "running" is
    the one that lies.  ``pending`` is the repo's one word for "this
    round is not running, and the next start picks it up".

    What is cleared: the leftovers of the round that is over
    (``repair_tasks`` / ``stop_reason`` / ``repair_generation_error``) —
    a card that renders them would show the previous cycle's work as
    this cycle's.  What is KEPT: the round number and the results —
    that record IS the round the next start resumes, and its verdicts
    are its own.
    """
    existing["verification_status"] = "pending"
    existing["repair_tasks"] = []
    existing.pop("stop_reason", None)
    existing.pop("repair_generation_error", None)
    _server.logger.info(
        "[verification_loop] the round of plan %s is %s — it is resumed "
        "instead of skipping the duplicate auto-start", plan_id, why,
    )


def _run_auto_verification_loop_inner(plan_id: str, plan_dir: Path, project_dir: Path, max_rounds: Optional[int] = None, tool: Optional[str] = None, start_round: Optional[int] = None, outcome: Optional[_VerificationLoopOutcome] = None, round_token: str = "", resumed: Optional[bool] = None):
    """Run verification loop automatically after execution completes.

    Handles the full verification-repair-retry cycle without user intervention:
    1. Run verification agent
    2. If passed -> transition to completed
    3. If failed -> generate repair tasks, re-execute, re-verify (up to max_rounds)
    4. If max rounds reached or same failure repeated -> transition to failed

    Mirrors the manual ``POST /api/verification/{plan_id}/start`` path by
    registering the run in ``_verification_state`` so that
    ``GET /api/verification/{plan_id}/status`` and ``HeartbeatMonitor`` can
    observe it and prevent duplicate auto-starts.

    ``max_rounds`` defaults to ``None`` (2027-01-01) — "no budget was
    named".  The budget is then DERIVED from the plan's verification-point
    count by :func:`_resolve_verification_max_rounds`.  The wrapper
    (:func:`_run_auto_verification_loop`) resolves it first and hands the
    number over, so this entry only derives for a caller that reaches the
    loop body directly — which is why the resolution is here as well and
    not only in the wrapper.

    ``start_round`` lets callers (typically the manual ``/start`` endpoint)
    enter the loop at a round other than 1 — e.g. ``start_round=2`` will
    skip Round 1's cycle and go straight to Round 2.

    ``start_round=None`` (the default) means "the entry did not choose a
    round": the round is then resolved from the plan's own row and its
    pause checkpoint by :func:`_resolve_auto_start_round` — the SAME
    judgment the manual ``/start`` endpoint uses
    (:func:`routes.verification._resolve_start_round`).  That is the
    2026-12-23 fix (defect 3): the automatic entry used to start at
    round 1 no matter what, so a round the server's own shutdown had
    interrupted came back as "round 1" — its number overwritten
    (``init_round(round_n=1)``), its verdicts ignored, and all of its
    verification points dispatched again.  All other loop invariants
    (``init_round`` idempotency, ``same_failure_repeated`` tracking,
    ``_persist_verification_terminal`` delegation) are unchanged.

    ``resumed`` is the CALLER's answer to "is this round a resume?" —
    it is passed when the caller resolved the round itself (the manual
    ``/start`` endpoint, which asks
    :func:`routes.verification._resolve_start_round` and gets both the
    round and that answer).  ``None`` means "the entry did not choose":
    the entry then resolves the round AND the answer together, as it
    always did.  See the 2026-12-24 note in the body: without it an
    interrupted **round 1** was dispatched as a fresh round and
    re-answered the verification points it had already answered.

    ``outcome`` is the wrapper's hand-off record (2026-09-23). The two
    repair-dispatch exits below set ``handed_off`` on it; every other
    exit leaves it alone, which is what makes "returned" and "finished"
    distinguishable. Direct calls may omit it — the loop then behaves
    exactly as before this parameter existed.

    ``round_token`` names the round this run is (2026-11-01). It is the
    same token the workflow lease was taken with, and it is what the
    process ledger is opened under: the coding tools this loop creates
    are registered into that round, so a round judged dead can take down
    the processes it started — including the orchestrator's own
    ``coding_query_*`` child, which no handle outside the tool could
    reach. The token is also written onto ``_verification_state``, which
    is where the watchdog reads it to learn which round to clean up.

    It defaults to ``""``, and an empty token opens no round: a round
    that cannot be addressed is a round nobody can clean up, so the
    older callers that pass nothing keep their old behaviour.
    """
    from datetime import datetime

    # 2027-01-01: the budget this loop runs with.  ``None`` means the
    # caller named none — the automatic entry in ``routes/execution.py``
    # is exactly that caller, and it is the entry that matters in
    # production.  The budget is then derived from the plan's
    # verification-point count; a caller that named one keeps it.
    #
    # The wrapper resolves this too and hands the number over, so the two
    # entry points cannot disagree about the budget — and this line is
    # what covers a caller that reaches the loop body directly.
    max_rounds = _resolve_verification_max_rounds(
        plan_id, plan_dir, max_rounds,
    )

    if outcome is None:
        outcome = _VerificationLoopOutcome()

    # 2026-12-23 (defect 3, the content-hub incident): the automatic entry
    # resolves its round with the SAME judgment the manual ``/start``
    # endpoint uses (:func:`routes.verification._resolve_start_round`).
    #
    # It used to start at round 1 no matter what, so a round the server's
    # own shutdown had interrupted came back as "round 1": the number was
    # overwritten (``init_round(round_n=1)``), the round's own verdicts
    # were ignored, and every verification point was dispatched again.
    #
    # An explicit ``start_round`` still wins — that is what the manual
    # endpoint passes, and it has already made the decision with the same
    # judgment.  Only "the entry did not choose" (``None``) is resolved
    # here, so there is exactly ONE place that decides.
    resumed_round = False
    if start_round is None:
        start_round, resumed_round = _resolve_auto_start_round(plan_id, plan_dir)
    elif resumed is not None:
        # 2026-12-24 (the content-hub incident): the caller resolved the
        # round ITSELF — the manual ``/start`` endpoint asks
        # ``routes.verification._resolve_start_round`` and knows both the
        # round and whether that round is an interrupted one being
        # resumed.  It used to hand over the round NUMBER only, so this
        # entry's own answer ("is this round a resume?") came out False
        # and the round was dispatched as a FRESH one
        # (``resume=(round_num > 1) or resumed_round``): an interrupted
        # **round 1** was re-run from scratch, and the verification points
        # it had already answered were dispatched all over again.
        #
        # The entry that resolved the round is the one that knows, so its
        # answer is taken as given — the same judgment the manual
        # endpoint made, carried across the seam instead of dropped at
        # it.
        resumed_round = bool(resumed)
    if start_round is None or start_round <= 0:
        # A round number is a positive integer; anything else means the
        # judgment could not name one, and the first round is the safe
        # answer (a fresh plan starts there anyway).
        start_round = 1
    _server.logger.info(
        "[verification_loop] the automatic entry runs round %s "
        "plan=%s (resumed=%s)", start_round, plan_id, resumed_round,
    )

    print(f"[Auto-Verification] Starting verification loop for {plan_id} (max_rounds={max_rounds}, tool={tool})")

    # Register in-memory state so the status API and HeartbeatMonitor can
    # observe the run. Use the same global lock as the manual start endpoint.
    with _server._verification_lock:
        existing = _server._legacy_round_record(plan_id)
        if existing and existing.get("verification_status") == "running":
            # 2026-12-24 (the boot-299 incident): a RECOVERED entry is a
            # **ghost** — the process that was running the round is gone,
            # and the entry says "running" only because the row it was
            # rebuilt from said so.  The manual route has demoted such an
            # entry to "pending" since 2026-10-20 (``routes.verification``:
            # ``_fresh_vs["verification_status"] = "pending"``); the
            # automatic route did not.  So the ghost kept this guard shut,
            # the round nobody was running never started, and the plan sat
            # there with nothing running it (2026-12-24: five plans'
            # interrupted rounds skipped, four of them re-verified from
            # scratch afterwards).
            #
            # The demotion is the manual route's, word for word: the round
            # this start is about to run IS the running one, so the field
            # that says "running" is the one that lies.  A LIVE round (a
            # real thread, no ``recovered`` marker) still skips — that
            # guard is the duplicate-start guard and it stays.
            if existing.get("recovered") is True and existing.get("thread") is None:
                # The 2026-12-24 ghost: a RECOVERED entry with no thread.
                # The demotion is the manual route's, word for word.
                _demote_stale_round_to_pending(
                    existing, plan_id,
                    "a ghost (recovered, no live thread)",
                )
                _server.logger.info(
                    "[verification_loop] the recovered round of plan %s is a "
                    "ghost (recovered, no live thread) — resuming it instead "
                    "of skipping the duplicate auto-start",
                    plan_id,
                )
            elif _classify_existing_auto_round(plan_id, existing) == _AUTO_ROUND_DEAD:
                # 2026-12-29 (the hand-off incident): the record says
                # "running", but its thread is GONE and nothing of the
                # round is in flight — no repair execution is running and
                # the plan is not parked for quota.  So nobody is running
                # this round, and the status string is the only thing
                # that says otherwise.
                #
                # The guard used to read that string and skip, and the
                # round nobody was running never ran: the plan sat there
                # with nothing running it, and the watchdog — which asks
                # the very same question with the very same handles —
                # wrote the plan ``failed`` a minute later
                # (``verification_thread_died_unexpectedly``).
                #
                # A round nobody is running is resumed, exactly as the
                # ghost is: the record is demoted to "pending" (the
                # round number and its verdicts are kept) and the round
                # this start is about to run IS the round that was
                # interrupted.
                _demote_stale_round_to_pending(
                    existing, plan_id,
                    "its thread is gone and nothing of it is in flight",
                )
            else:
                # A live round (or a hand-off, or a parked round) owns the
                # plan and this run dispatched nothing: that is a
                # **refusal**, not an ending
                # (:class:`_VerificationLoopOutcome`).  The plan's
                # verification workflow is still running — it is just not
                # THIS run — so the caller must not promote the plan to
                # ``completed`` and park it underneath the round that
                # actually owns it (2026-12-24: the boot-299 incident —
                # an empty executor's exit stamped ``completed`` on a
                # plan whose interrupted round was waiting to be
                # resumed).
                if outcome is not None:
                    outcome.refused = True
                print(f"[Auto-Verification] Verification already running for {plan_id}, skipping duplicate auto-start")
                return
        else:
            _init_verification_state(plan_id, max_rounds)

    # 2026-12-01: the tool this run uses is written onto the state, so
    # the round the close gate starts (the base was merged in, so the
    # round has to run again) uses the SAME tool as the round it
    # follows.
    #
    # 2026-12-29: the write goes onto the record this loop OWNS — the
    # legacy table's — not onto the handle table.  The auto loop's round
    # lives in the legacy table (``_init_verification_state`` puts it
    # there), so a write aimed at the handle table landed on nothing:
    # the tool was lost, and the close gate — which read it back from
    # the same wrong place — ran the next round with the default tool
    # instead of the tool of the round it follows.  The reader is the
    # ladder (``_legacy_round_record``), so it finds the record in
    # whichever table it was filed in.
    try:
        with _server._verification_lock:
            _v_state = _server._legacy_round_record(plan_id)
            if isinstance(_v_state, dict):
                _v_state["tool"] = tool
    except Exception:  # noqa: BLE001 — 工具名写不上就用缺省的
        pass

    # 2026-11-01: open the round and name it.  The ledger round is what
    # the coding tools below are registered into, and the state's copy
    # of the token is what the watchdog reads to learn WHICH round to
    # clean up.  Both happen after ``_init_verification_state`` — the
    # init replaces the state entry, so a token stamped before it would
    # be stamped onto a dict that no longer exists.
    _open_round_in_ledger(plan_dir, round_token)
    _stamp_round_token(plan_id, round_token)

    # Materialise the plan state BEFORE the routing CAS below.
    #
    # The CAS operates on the ``plan_routing`` row, and that row comes
    # into existence through the PlanState write path (the INSERT arm
    # of ``RoutingRepository.write_plan_state``).  A plan that only
    # has a legacy ``plan_state.json`` — an imported plan — has no
    # routing row until a PlanState writes one, and the CAS would then
    # find nothing to move (``PlanNotFoundError``) and the phase
    # history would go unmaintained.
    #
    # The history itself is NOT maintained here: the CAS below owns it
    # and writes ``completed_phases`` in the SAME statement that moves
    # the phase.  This call only makes the row exist.
    #
    # 2026-11-11: constructing a ``PlanState`` no longer creates the
    # row (that was an accidental write, and every read-only use of
    # ``PlanState`` paid for it).  The need for the row is real and is
    # stated here, so it is asked for explicitly.
    _server.PlanState(plan_dir).ensure_row()

    # 2026-09-11 plan v9 (Bug 2 fix): CAS ``plan_routing.current_phase``
    # from ``executing`` (or ``queued`` for the partial-completion
    # edge case) into ``verification``. Without this CAS the routing
    # layer keeps reporting ``current_phase=executing`` even after the
    # verification round has begun, confusing downstream consumers
    # (the status endpoint forces ``status=running`` whenever
    # ``route.current_phase == "verification_running"`` or
    # ``route.current_phase == "executing"``). The CAS is best-effort:
    # ``ConflictError`` means another writer already advanced the
    # routing row, which is fine — we keep going.
    #
    # 2026-10-25 (R10): the source set follows the phase rename —
    # ``queued`` replaces ``ready``.  A plan rolled back by
    # ``_rollback_dead_end_to_queued`` now sits on ``queued``, and the
    # verification start has to accept it or the plan would be unable
    # to enter verification and would strand there.
    try:
        from state_machine.db.connection import open as _open_db_routing
        from state_machine.db.schema import migrate as _migrate_routing
        from state_machine.repositories.routing_repository import (
            ConflictError as _RoutingConflictError,
            RoutingRepository,
        )
        _rc = _open_db_routing(_server._state_db_path())
        try:
            _migrate_routing(_rc)
            RoutingRepository(_rc).try_mark_phase(
                plan_id,
                ("executing", "queued"),
                "verification",
            )
        except _RoutingConflictError:
            # Another writer already advanced — fine. The
            # verification loop doesn't depend on this CAS
            # succeeding; ``plan_state`` (transition_to) is the
            # authoritative layer.
            pass
        finally:
            _rc.close()
    except Exception:
        # Routing layer hiccups must NOT block the verification
        # loop. Log to stderr so operators can spot persistent
        # routing-layer issues.
        import sys as _sys_routing
        print(
            f"[_run_auto_verification_loop] routing CAS failed for "
            f"plan={plan_id!r} (continuing without CAS)",
            file=_sys_routing.stderr,
        )

    ps = _server.PlanState(plan_dir)
    ps.set_verification_max_rounds(max_rounds)
    previous_failed_ids = None

    # Register the current thread so HeartbeatMonitor can detect silent deaths.
    current_thread = threading.current_thread()
    v_state = _server._legacy_round_record(plan_id)
    if v_state:
        v_state["thread"] = current_thread

    def _record_terminal(status: str, stop_reason: str):
        """Update the in-memory _verification_state, then call the
        top-level ``_persist_verification_terminal`` helper to
        advance the plan-level state machine (SQLite
        ``plan_verification`` + ``plan_routing``).

        2026-08-25 audit: the previous implementation only updated
        the in-memory ``_verification_state`` dict. The
        ``plan_verification.verification_status`` SQLite column
        stayed at "running" indefinitely, AND the
        ``plan_routing.current_phase`` column stayed at
        "verification_running" — and the public /status endpoint
        (``_verification_status_from_db``) hard-forces the API
        response to "running" whenever ``route.stage ==
        "verification_running"`` (server.py:4984-4985). So a
        plan whose auto-loop exited could *never* be observed
        as terminal via /status until routing was also advanced
        out. A round can run every VP and write its report, while
        ``verification_status`` and ``route.stage`` never
        advance out of "running" until both rows are fixed by hand. This helper closes that gap by delegating
        to ``_persist_verification_terminal`` (a top-level helper
        kept testable in isolation).

        2026-09-11 plan v14: thin wrapper around the module-level
        ``_record_verification_terminal`` so unit tests can patch
        / mock it without re-implementing closure logic.

        2026-11-01: the round's token travels with the write.  It is
        CAPTURED here — when this loop started — and not read out of
        the in-memory state when the write happens: a newer round
        overwrites that state, and a recorder that read it at write
        time would name the wrong round (and a dead round's verdict
        would land as if the live round had written it).
        """
        _server._record_verification_terminal(
            plan_id, status, stop_reason, round_token=round_token,
        )

    def _repair_generation_failed(plan_id: str, error: str) -> None:
        """This round's failure recorder (2026-11-01).

        The module-level recorder of the same name cannot know which
        round is speaking: it is called by name, with the plan and the
        error and nothing else.  This local one is bound to the round
        the loop IS running, so a round that was declared dead records
        nothing — the same refusal the terminal recorder above makes.

        The name is deliberately the module-level one: the call site is
        pinned by an existing regression test
        (``test_repair_generation_failure_handling.py``), which reads
        this source text.  The module-level implementation therefore
        also lives under a second name
        (``_record_repair_generation_failed``) — a local name shadows
        the module-level one, so the loop needs a name for the
        implementation that its own binding does not hide.
        """
        _record_repair_generation_failed(
            plan_id, error, round_token=round_token,
        )

    def _record_round_verdict(
        status: str, stop_reason: Optional[str], result: Optional[dict],
    ) -> None:
        """Write the round's verdict to ``plan_verification`` and nothing else.

        Distinct from :func:`_record_terminal`, which additionally advances
        the plan-level state machine and fires ``plan_closed``. This is the
        half a REPAIR round needs: the round is over and has a verdict, but
        the plan is not finished — an executor is about to run the repairs
        and another round will follow. Firing the terminal path there would
        publish ``plan_closed`` and evict the notifier's in-memory plan
        state for a plan that is still very much running.

        What it fixes: the repair exits returned to the executor without
        writing any terminal status, so
        ``plan_verification.verification_status`` kept the ``running``
        value stamped at round start. ``/api/plan/{id}/status`` sources its
        top-level ``verification_status`` from that column, and the card
        header is a pure function of the snapshot — so the header reads
        "🔄 验证中" above a body correctly naming the running repair task,
        for the entire round. A repair round is long, so the card spends
        the whole of it contradicting its own body.

        Best-effort, like every other state write here: a failed write
        must not abort a repair round that is otherwise ready to run. The
        READ path has no fallback for a write that did not land: the
        snapshot reports the ``plan_verification`` row and nothing else,
        so a missed verdict shows up as that row still saying "running".
        The divergence detector (``plan_status.find_divergences``)
        reports that shape — ``stale_running_verification_during_execution``
        — and the card header ranks a live execution above a stale
        running verdict.

        2026-11-01: a round that was declared dead does not write its
        verdict either.  ``plan_verification.verification_status`` is the
        PLAN's column — a dead round's opinion about it is exactly the
        split-brain this file exists to prevent, and the plan may already
        have a live round writing to the same row.  The round's token is
        the one captured by this loop (the enclosing ``round_token``),
        not the one the in-memory state happens to carry.

        2026-11-10: the body moved to the module-level
        :func:`_record_round_verdict_persist`, and this closure became a
        one-line delegation.  The recorder used to accept exactly three
        spellings and return SILENTLY for anything else — but the
        orchestrator names its failure verdict ``verification_failed``,
        so every "failed -> dispatch the repairs" round had its verdict
        dropped: no write, no log line, and the row kept the ``running``
        value stamped at round start.  The alias that fixes it lives with
        the implementation, next to the write it guards.
        """
        _record_round_verdict_persist(
            plan_id, round_token, status, stop_reason, result,
        )

    # Create the orchestrator ONCE so its _previous_failed_ids state
    # persists across rounds — otherwise same_failure_repeated detection
    # (which closes the loop after two identical failed VPs) never fires
    # because the state is reset every iteration.
    #
    # 2026-10-25 (VP-031): 对账在**建 orchestrator 之前**跑一次 ——
    # orchestrator 在构造时读失败历史，所以它读到的必须是已经对过账的
    # 视图：判据层判掉的记录（没有定义的验证点、被取消的尝试）不该再
    # 进它的失败集合。
    _reconcile_failure_history(plan_id)
    # 2026-11-01: the round scope.  The coding tools this loop creates
    # belong to the round the ledger knows, and the round is closed
    # when the loop is done with it — including when the loop raises,
    # which is why the close is a ``finally`` and not a line at the end
    # of the body.  The inner ``try`` is the loop's own orchestrator-init
    # guard; the outer one is the round scope.
    try:
        try:
            coding_tool = _server.create_coding_tool(
                tool, cwd=str(project_dir), scene="verification",
                logger=_verification_event_logger(plan_dir),
            )
            # 2026-11-01 — the ceiling for one verification LLM query.
            # The heartbeat says "still here"; this says "and not past
            # this".  A dispatch that outstays it has its process group
            # killed and fails with a HardTimeoutError.
            # 2026-11-10: the cap is the tool's own construction-time
            # default now — there is no second place that has to
            # remember to set it, so there is no way to lose it.
            # 2026-11-01: the tool is the orchestrator's own, and its
            # ``coding_query_*`` child is the one process the old cleanup
            # could not reach — a tool is not a registry handle, so
            # nothing outside the tool knew the process existed.  The
            # round is what puts it within reach of the kill.
            _register_round_tool(plan_dir, round_token, coding_tool)
            # Wire the SQLite VerificationRepository so the agent can
            # persist Phase 1 execution envelopes to
            # ``plan_verification.execution_results`` (task #3.5).
            verif_repo = None
            try:
                from state_machine.repositories.verification_repository import (
                    VerificationRepository,
                )
                _, _, verif_repo = _server._open_verification_state()
            except Exception:  # noqa: BLE001
                verif_repo = None
            orch = _server.VerificationOrchestrator(
                plan_dir, project_dir, coding_tool=coding_tool,
                verif_repo=verif_repo,
            )
            v_state = _server._legacy_round_record(plan_id)
            if v_state:
                v_state["orchestrator"] = orch
        except Exception as e:
            print(f"[Auto-Verification] Failed to create orchestrator: {e}")
            _record_terminal("failed", f"orchestrator_init_failed: {e}")
            return

        # 2026-12-05 — why the LAST round's repair generation failed, when
        # it did. Read at the budget-exhausted tail below: a plan that
        # spent its whole round budget retrying a generator that kept
        # answering with nothing usable must not stop without asking
        # anybody, which is the shape the 4-VP incident ended in.
        _last_repair_generation_error: Optional[str] = None
        _last_repair_generation_kind: Optional[str] = None
        # 2026-12-22 — the round that failing generation happened in.
        # The budget-exhausted tail runs after the loop is over and does
        # not know a round of its own, so the round is remembered here:
        # it is what makes "the same event" a fact rather than a guess,
        # and it is what lets the question about this event recognise the
        # earlier question about the same event as the same one.
        _last_repair_generation_round: Optional[int] = None

        for round_num in range(start_round, max_rounds + 1):
            print(f"[Auto-Verification] Round {round_num}/{max_rounds}")
            # 2026-09-15: never start another round once the
            # operator has stopped the plan — the stop may land during a
            # repair execution, between rounds.
            try:
                import verification_cancel as _vc_mod
                if _vc_mod.is_cancelled(plan_id):
                    _server.logger.warning(
                        "[Auto-Verification] stop requested before round %d "
                        "plan=%s — exiting the auto-loop", round_num, plan_id,
                    )

                    return
            except Exception:  # noqa: BLE001
                pass
            v_state = _server._legacy_round_record(plan_id)
            if v_state:
                # 2026-09-15: re-assert ``running`` (and the round number /
                # fresh timestamp) at round start — the previous round's
                # terminal status otherwise lingered for the whole of round
                # N ≥ 2, so /api/system/active reported zero verifications
                # and the card showed the old verdict. See
                # ``_mark_verification_round_running``.
                _mark_verification_round_running(plan_id, round_num)
                # 2026-09-14: the previous round's stop_reason / split
                # records are RESIDUAL the moment a new round begins — a
                # "verification_log_stale" left over from round N-1 made
                # /status claim round N was failed while it was healthy
                # (observed on a production plan: the status API surfaced the
                # round-2 watchdog stamp all through round 3). Clear them
                # at round start, like the recovered-state scrub does.
                v_state.pop("vp_splits", None)
            # 2026-08-19 audit: the auto-loop never called
            # ``verification.init_round`` so the ``plan_verification.round``
            # column stayed at the ``/start`` value forever. The status
            # endpoint then reported ``round=1`` for round 2 regardless of
            # how many rounds actually ran. Persist the round to the
            # authoritative SQLite store before each cycle.
            #
            # 2026-12-28（P7）：这一段**搬进派发**了 —— 轮次号在**预检放行
            # 之后**才写（见 ``_dispatch_verification_round``）。被预检拒绝的
            # 一轮不该花掉一轮预算：``init_round`` 是唯一花掉轮次号的东西，
            # 所以它必须排在预检后面。
            try:
                # 2026-08-25: pass ``resume=True`` for round > 1 so the
                # executor reuses the verdict cache (already-PASSED
                # VPs are filtered out by ``BaseExecutor.run``'s
                # ``completed_set`` check) instead of re-running every
                # VP from scratch. Round 1 still starts with a clean
                # slate (resume=False) so a freshly-edited
                # ``verification_plan.json`` always gets re-evaluated
                # from scratch.
                #
                # Pre-2026-08-25 behaviour: every round passed
                # ``resume=False``, which triggered
                # ``_clear_verification_state_files`` and re-ran all
                # 28 VPs each round even though only 1 VP actually
                # failed. Round 2 burned ~5 minutes and ~600k tokens
                # re-running 20 already-passed VPs before the user
                # noticed.
                #
                # 2026-10-25: the dispatch now goes through the plan's
                # verification-round lease, so two rounds of the same plan
                # cannot overlap (see the lease section above).  The lease
                # is taken BEFORE the round's preflight — the preflight is
                # what starts the services and seeds the fixture, and two
                # rounds doing that at once is what produced the 2026-10-24
                # incident.
                #
                # 2026-12-23 (defect 3): a round that is a RESUME hands its
                # own verdicts back to itself, whatever its number is.
                # ``round_num > 1`` used to be the whole rule, so an
                # interrupted **round 1** was resumed as if it were a fresh
                # round: its sidecar was cleared and its own conclusions
                # were not handed over, so it re-ran every verification
                # point it had already answered.  ``resumed_round`` is the
                # entry's own answer to "is this round a resume?" — and the
                # entry that resolved it is the one that knows.
                report, _round_conflict = _dispatch_verification_round(
                    plan_id, plan_dir, orch, round_num,
                    resume=(round_num > 1) or resumed_round,
                    # 2026-12-25: 「这一轮是不是**续跑**同一轮实例」由
                    # ``resumed_round`` 回答，**不是**由轮次号回答。``round_num
                    # > 1`` 把一个全新的第 2 轮也说成续跑 —— 于是父侧把「本轮
                    # 自己的结论」按轮次号交出去，旧周期同轮号的那份被当成本
                    # 轮已判的结论（本该重跑的验证点因此不被派发）。
                    # 只有**第一个**轮次可能是续跑的那一轮。
                    continue_instance=bool(resumed_round)
                    and round_num == start_round,
                    project_dir=project_dir,
                    tool_type=tool,
                    round_token=round_token,
                    # 2026-12-28（P7）：轮次号由派发在**预检放行之后**写。
                    max_rounds=max_rounds,
                    init_round=True,
                )
                if _round_conflict is not None:
                    # 2026-10-25: another live round owns this plan.  The
                    # lease refused us BEFORE the preflight, so no service
                    # was started, no fixture was rewritten and no VP was
                    # dispatched.  The run ends here, explicitly, and the
                    # refusal is recorded in the plan's execution log — the
                    # round that owns the plan keeps its verdict.
                    _record_round_lease_refusal(
                        plan_id, plan_dir, _round_conflict,
                    )
                    return
                # 2026-12-17: 这一段（轮次派发之后的判定段）也开始打点。
                #
                # 轮次本身（``run_verification_round_in_child``）的打点回答的是
                # 「卡在轮次里」；这一段回答的是「卡在轮次之后」—— 派发回来了，
                # 但父线程没有走完后面的判定。两段合起来才是这一轮的全程。
                verification_round_stage.mark_stage(
                    plan_dir, plan_id, "post_dispatch_checks",
                    round_number=round_num,
                )
                # 2026-10-25 (repair-r1-33): the round's services were not
                # usable, so the round dispatched nothing and measured
                # nothing.  There is no verdict to repair against, and the
                # judgment phase must not run: it would read the blocked
                # round as a failure and send the repair chain after a
                # product nobody ever looked at.  The refusal itself was
                # written down by the dispatch.
                _preflight_blocked = _service_preflight_blocked_report(report)
                if _preflight_blocked is not None:
                    _record_terminal(
                        "loop_stopped", SERVICE_PREFLIGHT_ERROR_KIND,
                    )
                    # 2026-11-15: the round dispatched nothing, so its
                    # number goes back — AFTER the terminal write, so the
                    # verdict the operator reads still stands.
                    _release_unverified_round(
                        plan_id, round_num, SERVICE_PREFLIGHT_ERROR_KIND,
                        report=report,
                    )
                    return
                # 2026-11-01: the round was blocked by the binary-freshness
                # preflight — the working tree was not fresh, so every
                # verification point would have graded stale code.  The
                # round dispatched nothing and measured nothing: there is no
                # verdict to judge and no verdict to repair against.  The
                # judgment phase must not run on it — it would read the
                # blocked round as a failure and send the repair chain after
                # a product nobody ever looked at.
                #
                # The round is NOT charged to the plan's round budget: the
                # terminal write keeps the round the plan was in, so a
                # restart resumes THIS round instead of starting the next
                # one (see ``routes.verification._resolve_start_round``).
                if _binary_freshness_blocked_report(report) is not None:
                    _record_terminal(
                        "loop_stopped", BINARY_FRESHNESS_PREFLIGHT_ERROR_KIND,
                    )
                    return
                # 2026-10-29: the round was blocked by the base-drift check
                # — the branch had drifted away from its base and merging
                # the base back left conflicts.  The round dispatched
                # nothing, so its report is empty: sending it to
                # ``check_cycle_conditions`` would read the block as a
                # failure and send the repair chain after a product nobody
                # ever looked at.
                _base_drift_blocked = _base_drift_blocked_report(report)
                if _base_drift_blocked is not None:
                    # 2026-12-12（base-drift 空派单）：这一轮自己写的那条
                    # 任务可能写在 worker 的**沙箱**里 —— 执行器读的是权威库，
                    # 读不到它。权威库在父进程手里，所以父进程自己写一条，
                    # 并且只有写完**读得到**才派活。
                    _repair_task_id = _ensure_base_drift_repair_task(
                        plan_id, plan_dir, project_dir, round_num,
                        _base_drift_blocked,
                    )
                    _base_drift_report = dict(report)
                    _base_drift_report["base_drift_repair_task_id"] = (
                        _repair_task_id
                    )
                    if _base_drift_round_action(_base_drift_report) == "repair":
                        # The conflict went through the repair channel that
                        # already exists, so the round hands the plan to the
                        # executor the way every other repair round does.
                        # The callback is built HERE: the loop's own
                        # ``_on_repair_complete`` is bound further down,
                        # and this branch runs first.
                        #
                        # The work is a BASE MERGE, not a product-code fix,
                        # so the executor runs under the merge's own
                        # provider-routing scene.  The scene reaches the
                        # child process through the environment.
                        #
                        # The blocked round is written down FIRST: the
                        # row and the audit event are the evidence that
                        # this round never ran, and the hand-off must
                        # not leave the plan without them.
                        _record_base_drift_round_block(
                            plan_id,
                            round_token,
                            _base_drift_blocked,
                            repair_task_id=_repair_task_id,
                        )
                        # 2026-11-15: the round dispatched nothing, so its
                        # number goes back.  The release lands AFTER the
                        # blocked-round row (that row is the evidence that
                        # the round never ran) and BEFORE the hand-off to
                        # the executor, so the round the merge comes back
                        # to is computed without this number in it.
                        _release_unverified_round(
                            plan_id, round_num,
                            BASE_DRIFT_CONFLICTS_STOP_REASON,
                            report=report,
                        )
                        _base_drift_on_complete = _make_repair_on_complete(
                            plan_id, project_dir, tool,
                            round_token=round_token,
                        )
                        _server._run_repair_execution_async(
                            plan_id, project_dir, tool=tool,
                            on_complete=_base_drift_zero_progress_guard(
                                plan_id, _repair_task_id,
                                _base_drift_on_complete,
                                stop=lambda: _stop_base_drift_never_progressed(
                                    plan_id, plan_dir, _repair_task_id,
                                    round_token,
                                ),
                            ),
                            outcome=outcome,
                            scene=base_drift.BASE_DRIFT_MERGE_SCENE,
                        )
                        return
                    # No repair task behind the conflict: there is nothing
                    # to repair with, so the round ends here and says why.
                    _server.logger.warning(
                        "[Auto-Verification] Round %d blocked by base drift "
                        "— no repair task the executor could read; stopping "
                        "plan=%s",
                        round_num, plan_id,
                    )
                    _record_terminal(
                        "loop_stopped", BASE_DRIFT_CONFLICTS_STOP_REASON,
                    )
                    # 2026-11-15: the round dispatched nothing, so its
                    # number goes back — AFTER the terminal write, so the
                    # verdict the operator reads still stands.
                    _release_unverified_round(
                        plan_id, round_num,
                        BASE_DRIFT_CONFLICTS_STOP_REASON,
                        report=report,
                    )
                    return
                # 2026-12-28（P7）：这一轮被**血统自检**拒绝 —— 当前 HEAD 与
                # 基线没有共同祖先，验的不是 anybody 打算验的那棵树。
                #
                # 血统自检现在跑在 loop 的决策点（预检里），所以这一轮**根本没
                # 开始**：没有轮次号、没有 worker、没有验证点。它没有结论，所以
                # 判定段不能跑 —— 跑了会把一个没人看过的产品当成失败送去修复。
                #
                # 轮次号也不归还：这一轮没有花掉过轮次号（``init_round`` 在
                # 预检放行之后才跑），没有东西要归还。
                _lineage_blocked = _lineage_blocked_report(report)
                if _lineage_blocked is not None:
                    _server.logger.warning(
                        "[Auto-Verification] Round %d blocked by lineage "
                        "— the tree under verification does not descend "
                        "from the base; stopping plan=%s",
                        round_num, plan_id,
                    )
                    _record_terminal(
                        "loop_stopped", LINEAGE_UNRELATED_HISTORY_STOP_REASON,
                    )
                    return
                # The round has run against the addresses the ledger names —
                # write them down (2026-10-25, repair-r1-25).
                _record_dispatch_bindings(
                    plan_dir, plan_id,
                    reason=(
                        f"round {round_num} dispatched to the addresses its "
                        f"services were bound to"
                    ),
                )

                # 2026-09-15: the operator stopped this plan
                # while the round was running. The stop handler already killed
                # the in-flight sub-agents and parked the routing row; do NOT
                # run the judgment / repair chain — that used to re-stamp the
                # stage the operator had just parked and re-block ``/start``.
                try:
                    import verification_cancel
                    _stopped = verification_cancel.is_cancelled(plan_id)
                except Exception:  # noqa: BLE001
                    _stopped = False
                if _stopped:
                    _server.logger.warning(
                        "[Auto-Verification] Round %d aborted by operator "
                        "stop plan=%s — skipping judgment and repair",
                        round_num, plan_id,
                    )
                    return

                # 2026-10-23: a question the round asked a human is a
                # question the round WAITS for.  The judgment below must not
                # run while a question is still open: the answer is what the
                # judgment is waiting for.  The wait beats every 60 seconds
                # so the watchdog can see that a round blocked on a human is
                # waiting and not dead.
                #
                # 2026-12-17: ``waiting_open_decisions`` 是**豁免**阶段 ——
                # 等人本来就是这个阶段该做的事，报「卡住」只会训练读者忽略告警。
                verification_round_stage.mark_stage(
                    plan_dir, plan_id, "waiting_open_decisions",
                    round_number=round_num,
                )
                blocked = _wait_for_open_verification_decisions(
                    plan_id, round_num,
                )
                verification_round_stage.mark_stage(
                    plan_dir, plan_id, "open_decisions_settled",
                    blocked=blocked is not None,
                )
                if blocked is not None:
                    # Nobody answered, and nobody may answer in a human's
                    # place: the round stops here and the plan waits for the
                    # answer.  The watchdog tick owns the pause checkpoint.
                    _pause_verification_for_human(plan_id, blocked, round_num)
                    return

                # 2026-12-30: 本轮问出来的问题已经有答案了 —— 把答案用出去。
                #
                # ``retry_more``（「再试一轮」）是 infra 终态给出的三个出路之一，
                # 也是没人回答时的默认答案。它的意思是「这个点再来一次」，
                # 而「再来一次」在账本上就是**把预算还回去**。
                #
                # 在这之前这个答案**没有消费者**：选项与默认值只写在
                # ``verification.repair_coverage`` 里，其它地方没有人读它们。
                # 于是账本永远是「用完」的，下一轮又把同样的点标成终态、问同样
                # 的问题、拿到同样的默认答案 —— 一轮接一轮地问一个已经答过的
                # 问题。
                #
                # 它跑在**对账之前**：账本被清空是一次事实，对账读的是失败历史
                # （不是账本），两者互不相干；但先落账本，后面的读者看到的就是
                # 已经还过预算的状态。
                _apply_infra_retry_more_answers(
                    plan_id, plan_dir, round_num,
                )

                # 2026-10-25 (VP-031): 生成修复任务**之前**对一次账。
                #
                # 这一步把上一轮落下的失败记录按判据层重新判一遍：判为
                # criterion_defect / infra 的记录被标上 ``superseded_by``，
                # 原记录留在文件里（审计不丢），但不再进入失败集合 —— 同一个
                # id 的旧记录不得每轮重新出现。幂等，跑几遍结论一样。
                verification_round_stage.mark_stage(
                    plan_dir, plan_id, "reconciling_failure_history",
                )
                _reconcile_failure_history(plan_id)
                verification_round_stage.mark_stage(
                    plan_dir, plan_id, "failure_history_reconciled",
                )

                verification_round_stage.mark_stage(
                    plan_dir, plan_id, "check_cycle_conditions",
                    round_number=round_num,
                )
                result = orch.check_cycle_conditions(report, round_number=round_num)
                verification_round_stage.mark_stage(
                    plan_dir, plan_id, "cycle_conditions_judged",
                    round_number=round_num,
                )

                status = result.get("status", "failed")

                # 2026-09-12: when the orchestrator
                # rebuilds the report at end-of-round, ``snapshot_round_results``
                # may have already moved the previous round's results into
                # ``rounds[-1].results``. ``report.get("verification_results")``
                # can therefore be empty even when ``result["repair_tasks"]``
                # is non-empty (or vice versa). Count failed/passed across
                # BOTH the top-level field AND the last round snapshot so
                # the v_state summary text reflects what actually happened.
                results_lists = []
                top_level_results = report.get("verification_results", [])
                if top_level_results:
                    results_lists.append(top_level_results)
                rounds_field = report.get("rounds") or []
                if (
                    not top_level_results
                    and isinstance(rounds_field, list)
                    and rounds_field
                ):
                    last_round = rounds_field[-1] if isinstance(rounds_field[-1], dict) else {}
                    last_results = last_round.get("results") or []
                    if isinstance(last_results, list) and last_results:
                        results_lists.append(last_results)
                round_results: List[Dict[str, Any]] = [
                    r
                    for results_list in results_lists
                    for r in results_list
                    if isinstance(r, dict)
                ]
                failed: List[Dict[str, Any]] = []
                passed: List[Dict[str, Any]] = []
                for r in round_results:
                    if r.get("status") == "FAILED":
                        failed.append(r)
                    elif r.get("status") == "PASSED":
                        passed.append(r)
                # 2026-11-24 (task 20): 这一轮每个验证点的结论按树指纹**追加**
                # 到 ``plan_verification_result``。只追加 —— 旧行永远不动，
                # 「这棵树过了吗」由这棵树的那几行回答，而不是由「最后一行」回答
                # （后者会把一次失败抹掉）。
                _record_round_tree_results(
                    plan_id, round_num, project_dir, round_results,
                )
                v_state = _server._legacy_round_record(plan_id)
                if v_state:
                    v_state["verification_status"] = status
                    v_state["verification_round"] = round_num
                    v_state["repair_tasks"] = result.get("repair_tasks", [])
                    v_state["stop_reason"] = result.get("stop_reason")
                    v_state["updated_at"] = datetime.now().isoformat()
                    v_state["results"] = {
                        "pytest_summary": f"{len(passed)} passed, {len(failed)} failed",
                        "llm_findings": report.get("summary", ""),
                        "performance_metrics": {},
                    }
                    v_state["execution_profile"] = report.get("execution_profile", {})
                    # 2026-10-23: the intent gate's verdict belongs on the
                    # state as well — a conflict that only lives in the
                    # round's result is gone once the round ends.
                    _intent_fields = _repair_intent_round_fields(result)
                    v_state["intent_conflicts"] = (
                        _intent_fields["intent_conflicts"]
                    )
                    v_state["needs_operator_decision"] = (
                        _intent_fields["summary"]["needs_operator_decision"]
                    )

                # 2026-09-11 plan v12 (cards.py repair_tasks 持久化):
                # The orchestrator's ``result["repair_tasks"]`` only lives
                # in ``_verification_state[plan_id]`` (in-memory). When the
                # server restarts, the in-memory dict is lost and the Feishu
                # card loses all repair-task visibility. Persist to
                # ``plans/{id}/verification_repair_tasks.json`` immediately
                # so the card builder can read it via the new
                # ``_build_verification_progress`` repair_tasks field,
                # regardless of server uptime.
                #
                # 2026-09-12 (RP-* persistence bug fix):
                # ROUND-WISE ACCUMULATION (schema v2). Previously the file
                # was overwritten each round — when round N had zero
                # repair_tasks (e.g. all VPs passed), round N-1's RP-*
                # rows vanished from disk and Feishu cards lost track of
                # in-flight repair work. The new schema keeps a list of
                # rounds and the readers aggregate across all rounds,
                # deduping by task_id and preferring the latest copy.
                # Legacy v1 single-round files (plan_id/round/tasks) are
                # auto-migrated to v2 on first write so old plans pick
                # up the new behaviour without an explicit migration.
                try:
                    _rt_payload = result.get("repair_tasks", [])
                    if not isinstance(_rt_payload, list):
                        _rt_payload = []
                    _rt_path = _server._plan_dir(plan_id) / "verification_repair_tasks.json"
                    _rt_path.parent.mkdir(parents=True, exist_ok=True)
                    # Read existing file (legacy v1 or v2). Migrate v1 → v2
                    # by wrapping the previous ``tasks`` list as a single
                    # round entry.
                    _existing_rounds: List[Dict[str, Any]] = []
                    if _rt_path.exists():
                        try:
                            with _rt_path.open("r", encoding="utf-8") as _rtf_read:
                                _rt_existing = json.load(_rtf_read)
                            if isinstance(_rt_existing, dict):
                                # v2 schema — keep all prior rounds, but
                                # drop any round entry whose ``round`` is
                                # == ``round_num`` (we are about to write a
                                # fresh entry for the same round; previous
                                # copy is stale).
                                for entry in (_rt_existing.get("rounds") or []):
                                    if not isinstance(entry, dict):
                                        continue
                                    if entry.get("round") == round_num:
                                        continue
                                    _existing_rounds.append(entry)
                                # v1 legacy: ``{round, tasks, generated_at}``
                                # at top level. Wrap as a single round entry.
                                if not _existing_rounds and (
                                    _rt_existing.get("round") is not None
                                    or _rt_existing.get("tasks") is not None
                                ):
                                    _legacy_round = _rt_existing.get("round")
                                    _legacy_tasks = _rt_existing.get("tasks")
                                    if (
                                        _legacy_round is not None
                                        and isinstance(_legacy_tasks, list)
                                        and _legacy_round != round_num
                                    ):
                                        # 2026-10-23: the legacy file is
                                        # itself a round snapshot — it may
                                        # already carry the intent facts, so
                                        # it is read through the same helper
                                        # instead of being rebuilt by hand.
                                        # Otherwise a conflict recorded by
                                        # the repair-resume path would be
                                        # dropped by the very migration that
                                        # is supposed to preserve it.
                                        _existing_rounds.append(
                                            _build_repair_round_entry(
                                                _legacy_round,
                                                _legacy_tasks,
                                                _rt_existing,
                                                generated_at=_rt_existing.get(
                                                    "generated_at"
                                                ),
                                            )
                                        )
                        except Exception:
                            # Corrupt or unreadable existing file — start
                            # fresh rather than crashing the round write.
                            _existing_rounds = []
                    _new_round_entry = _build_repair_round_entry(
                        round_num, _rt_payload, result,
                    )
                    _existing_rounds.append(_new_round_entry)
                    with _rt_path.open("w", encoding="utf-8") as _rtf:
                        json.dump(
                            {
                                "plan_id": plan_id,
                                "schema_version": 2,
                                "rounds": _existing_rounds,
                            },
                            _rtf,
                            ensure_ascii=False,
                            indent=2,
                        )
                except Exception:
                    # Persistence is best-effort; in-memory state still
                    # carries the live copy. The card builder will fall
                    # back to in-memory if the file is missing.
                    _server.logger.exception(
                        "[verification_repair_tasks_persist] failed plan=%s",
                        plan_id,
                    )

                if status == "passed":
                    # 2026-09-12: even when the round PASSED, there
                    # may be pending RP-* tasks from an earlier round that
                    # the orchestrator's ``same_failure_repeated`` branch
                    # (now bounded by ``_MAX_CONSECUTIVE_SAME_FAILURE_ROUNDS``)
                    # orphaned. run pending RP-* tasks regardless of the
                    # current round's outcome — only treat as PASSED when
                    # both verification AND the executor queue are clear.
                    _pending = _get_pending_repair_tasks(
                        plan_id, _round_failed_vp_ids(orch, report),
                    )
                    if _pending:
                        _server.logger.info(
                            "[Auto-Verification] Round %d PASSED but %d "
                            "pending RP-* tasks remain — running executor first",
                            round_num, len(_pending),
                        )
                        repair_tasks = _pending
                        # 2026-09-12 plan v3 (closed-loop fix): the
                        # orchestrator returned ``status="passed"`` because
                        # the round's verdicts were all PASSED, but the
                        # overall chain has not converged — pending RP-*
                        # tasks are still in the executor queue. The state
                        # machine vocabulary must reflect this: the plan
                        # is in a non-terminal repair state, NOT in
                        # ``verification_passed``. ``confirm_repair_and_rerun``
                        # calls ``start_repair_execution`` which requires
                        # ``current_phase == 'verification_repairing'``;
                        # ``verification_passed`` is a terminal stage with
                        # no forward edges.
                        #
                        # Override the status so this function takes the
                        # repair exit below. The override does NOT make the
                        # orchestrator's ``verification_failed`` →
                        # ``start_verification_repair`` path run: the
                        # orchestrator already returned from
                        # ``check_cycle_conditions`` before this point.
                        # The plan's phase is established by
                        # :meth:`confirm_repair_and_rerun` →
                        # ``ensure_verification_repairing``, which forces the
                        # terminal ``verification_passed`` phase back into
                        # ``verification_repairing`` (loudly) before the
                        # repair execution starts.
                        # The same override applies to the
                        # ``same_failure_repeated`` branch below.
                        result = dict(result)
                        result["status"] = "failed"
                        result["stop_reason"] = "pending_repair_tasks"
                        status = "failed"
                    else:
                        # No pending RP-* tasks — handle the PASSED case
                        # via the helper (transition + record terminal).
                        _handle_passed_round(
                            plan_id, round_num, ps, round_token=round_token,
                            outcome=outcome,
                        )
                        return

                # Failure path
                stop_reason = result.get("stop_reason")
                # 2026-09-20 (post-mortem): key this off the orchestrator's
                # own ``status``, NOT off a spelling of ``stop_reason``.
                #
                # ``check_cycle_conditions`` returns ``status="loop_stopped"``
                # from exactly one place — its same-failure convergence branch —
                # and it writes that field and ``stop_reason`` in the same
                # return literal, so the two cannot drift apart. The equality
                # test this replaces compared against ``same_failure_repeated``,
                # a spelling the orchestrator stopped emitting on 2026-09-12
                # when the consecutive-rounds counter renamed it to
                # ``same_failure_repeated_after_max_attempts``. The guard never
                # matched, so the verdict was ignored: the round fell through
                # to the empty-repair-queue exit, which routes to ``executing``
                # (an edge that does not exist from ``verification_loop_stopped``)
                # and blew up inside ``confirm_repair_and_rerun`` — the blanket
                # ``except`` then started another full round. Observed live on
                # that run: rounds 3 and 4 both logged the convergence verdict and
                # the loop ran round 4 anyway, ending on ``max_rounds_reached``.
                # See ``VERIFICATION_CONVERGENCE_STOP_REASONS``.
                #
                # This is also what the post-repair callback
                # (``_on_repair_complete``) already does. The two exits must
                # agree, or the same verdict terminates a plan on one path and
                # starts another round on the other.
                #
                # Close the round in ``plan_verification`` before branching.
                # Every TERMINAL exit below goes through
                # ``_record_terminal`` → ``_persist_verification_terminal`` →
                # ``VerificationRepository.complete_round``, which writes the
                # verdict to ``plan_verification``. The REPAIR exits return
                # straight to the executor without doing that, so the row
                # keeps the ``running`` value written at round start while
                # ``plan_routing`` has already recorded the terminal verdict.
                # Since ``/api/plan/{id}/status`` takes its top-level
                # ``verification_status`` from that row, the card header then
                # reads "🔄 验证中" above a body naming the running repair
                # task, for the whole round.
                #
                # Written here rather than at each exit so a future exit added
                # below cannot repeat the omission.
                _record_round_verdict(status, stop_reason, result)
                if status == "loop_stopped":
                    # 2026-09-12: even when the loop has converged, there
                    # may be pending RP-* tasks from earlier rounds that should
                    # still be executed. pending RP-* tasks must run regardless
                    # of what ``check_cycle_conditions`` returns.
                    _pending = _get_pending_repair_tasks(
                        plan_id, _round_failed_vp_ids(orch, report),
                    )
                    if _pending:
                        _server.logger.warning(
                            "[Auto-Verification] Round %d: loop converged "
                            "(%s) but %d pending RP-* tasks — running them "
                            "before terminating",
                            round_num, stop_reason, len(_pending),
                        )
                        repair_tasks = _pending
                        # Skip the terminal branch — fall through to the
                        # executor-spawn path.
                        pass
                    else:
                        print(
                            f"[Auto-Verification] Round {round_num}: "
                            f"converged ({stop_reason}) — stopping"
                        )
                        # 2026-09-07: removed ``ps.transition_to("failed")``
                        # here — when the orchestrator has already advanced
                        # the plan to ``verification_loop_stopped`` (see
                        # orchestrator.check_cycle_conditions), this transition
                        # raises ``Illegal transition`` and the blanket
                        # ``except Exception`` swallowed it, leaving the plan
                        # stranded. ``_record_terminal`` now delegates to
                        # ``_persist_verification_terminal`` step 3 which
                        # calls ``transition_to("failed")`` with a
                        # ``force_set_phase`` fallback for the terminal-re-entry
                        # case.
                        #
                        # ``loop_stopped`` (not ``failed``) is the honest status
                        # for this exit and matches the post-repair path at
                        # ``_on_repair_complete``; ``_persist_verification_terminal``
                        # maps either spelling of a convergence reason to
                        # ``loop_stopped`` anyway, so the two exits agree by
                        # construction.
                        _record_terminal("loop_stopped", stop_reason)
                        # 2026-11-15: the loop is done, and the round it
                        # just ran may have measured nothing at all.  The
                        # decision belongs to the other helper
                        # (``_round_release_reason``): ``None`` means the
                        # round measured something and keeps its number,
                        # a string is the reason the number goes back.
                        # The release lands AFTER the terminal write, so
                        # the verdict the operator reads still stands.
                        _release_reason = _round_release_reason(result, report)
                        if _release_reason is not None:
                            _release_unverified_round(
                                plan_id, round_num, _release_reason,
                                report=report,
                            )
                        return
                if stop_reason == "max_rounds_reached":
                    # 2026-08-25 audit: previous code logged "Per user
                    # max_rounds is no longer a stopping
                    # condition" and kept iterating. That decision was
                    # never recorded in the docs and contradicts the
                    # ``/start`` handler's ceiling check (server.py:5242)
                    # which refuses to start a round above ``max_rounds``.
                    # Honour the cap here: transition to failed with
                    # stop_reason="max_rounds_reached" and return. The
                    # card shows the user how many rounds ran; if they
                    # want to keep going they have to call
                    # ``/reset_rounds`` explicitly (which now refuses
                    # to set ``new_max_rounds`` above the original cap).
                    print(
                        f"[Auto-Verification] Round {round_num}: max_rounds_reached — "
                        f"stopping (cap {max_rounds} reached)"
                    )
                    # Same fix as same_failure_repeated above — the
                    # plan is likely already in ``verification_loop_stopped``
                    # at this point and the direct ``ps.transition_to("failed")``
                    # raised ``Illegal transition``. Delegate to
                    # ``_record_terminal``.
                    _record_terminal("loop_stopped", "max_rounds_reached")
                    return

                # Generate repair tasks and auto-confirm for re-execution.
                #
                # 2026-09-12: prefer pending RP-* tasks from
                # state.db over the orchestrator's
                # ``result["repair_tasks"]`` payload. The user's
                # if the executor queue has pending RP-*
                # tasks (from any prior round), the executor MUST run
                # them — the orchestrator's "empty repair_tasks" payload
                # (which happens when same_failure_repeated fires) does
                # NOT mean "no work to do"; it means "no new tasks to
                # generate". The actual executor work is whatever's still
                # pending in the DB.
                _pending_db = _get_pending_repair_tasks(
                    plan_id, _round_failed_vp_ids(orch, report),
                )
                if _pending_db:
                    _server.logger.info(
                        "[Auto-Verification] Round %d: %d pending RP-* "
                        "tasks in state.db — using them instead of "
                        "orchestrator's empty payload",
                        round_num, len(_pending_db),
                    )
                    repair_tasks = _pending_db
                else:
                    repair_tasks = result.get("repair_tasks") or []
                    if not isinstance(repair_tasks, list):
                        repair_tasks = []
                # 2026-09-14: a round whose only forward work
                # is a VP split must NOT run the execution phase — the split
                # children are *verified*, not implemented, so the executor
                # queue is genuinely empty. Computed BEFORE the dead-end
                # branch so an empty repair list caused by splitting is not
                # mistaken for "the chain converged" (which would terminalise
                # the plan with the children never verified).
                _pure_split = _round_is_pure_split(result)
                # 2026-09-11 plan v14 (repair→execution→verification
                # auto-chain): define the callback that chains the next
                # verification round after the executor subprocess exits.
                # The previous behaviour was synchronous
                # ``_run_repair_execution`` inside the auto-loop thread
                # followed by ``for round_num`` iteration — that path
                # silently dropped the post-repair re-verification on
                # ``max_rounds`` exhaustion. The new flow schedules a
                # fresh ``start_verification_cycle`` here, then chains
                # another repair if the cycle still fails, or records
                # terminal if it passes / loops out.
                # 2026-10-22: the callback is a module-level factory now
                # (``_make_repair_on_complete``) so the ``/start`` repair
                # resume path and the auto-loop run the SAME
                # implementation. The body is unchanged — only the binding
                # moved.
                _on_repair_complete = _make_repair_on_complete(
                    plan_id, project_dir, tool,
                    round_token=round_token,
                )

                if not repair_tasks and not _pure_split:
                    # 2026-09-14 — check for a generation FAILURE before
                    # treating the empty list as convergence. Both cases
                    # arrive here with ``repair_tasks == []``; only one of
                    # them means "nothing to repair".
                    _gen_error = result.get("repair_generation_error")
                    if _gen_error:
                        print(
                            f"[Auto-Verification] Round {round_num}: repair-task "
                            f"generation FAILED (not a convergence) — retrying in "
                            f"the next round instead of parking"
                        )
                        _gen_state = _server._legacy_round_record(plan_id)
                        if _gen_state:
                            _gen_state["stop_reason"] = "repair_generation_failed"
                            _gen_state["repair_generation_error"] = _gen_error
                            _gen_state["updated_at"] = datetime.now().isoformat()
                        # 2026-12-05 — a generation failure that was an
                        # ANSWER, not a fault, needs a human now. Retrying
                        # asks the model the same question and gets the same
                        # answer, so the round budget would be spent on a
                        # loop that cannot converge — and the plan would end
                        # without a single decision ever reaching anybody.
                        #
                        # Only ``empty_parse`` asks: a ``call_failed`` round
                        # (timeout / outage / empty reply) is transient and
                        # keeps today's behaviour exactly.
                        #
                        # Placed BEFORE ``_repair_generation_failed`` because
                        # the statement after that call is pinned to
                        # ``continue`` by
                        # ``test_generation_failure_retries_instead_of_parking``.
                        if result.get("repair_generation_error_kind") == "empty_parse":
                            _ask_human_about_unusable_repair(
                                orch, plan_dir, round_num, result, report,
                            )
                        # Remembered for the budget-exhausted tail below.
                        _last_repair_generation_error = _gen_error
                        _last_repair_generation_kind = result.get(
                            "repair_generation_error_kind"
                        )
                        _last_repair_generation_round = round_num
                        _repair_generation_failed(plan_id, _gen_error)
                        # 2026-09-17: "生成失败也是要重试的，
                        # 给一个重试的机会，跟任何的任务一样". A generation
                        # failure is a TRANSIENT fault (provider outage, hard
                        # timeout, an empty reply), so the loop must retry it
                        # like any other task rather than hand the plan back to
                        # the operator. ``continue`` advances ``round_num`` and
                        # re-runs the cycle, which re-attempts generation; the
                        # ``max_rounds`` budget bounds the retries.
                        #
                        # ``_repair_generation_failed`` still runs first so the
                        # failure is recorded on ``plan_verification``. It does
                        # NOT move the routing row — the loop is still working
                        # this plan, so the row stays inside the verification
                        # family (see its docstring).
                        continue

                    # 2026-11-22: 本轮确实有失败项、却一条修复任务都没有
                    # —— 这不是「没什么要修的」，而是「有失败却没人去修」。
                    #
                    # 以前这两种情况走的是同一条路：回到 ``executing``，
                    # 让执行器去排空剩下的工作。执行器发现没活可干，退出来，
                    # 链子又回到验证 —— 一个静默的空转闭环：计划永远不收敛，
                    # 也永远不说为什么。实测过一次：VP 判 FAILED，修复队列
                    # 空的，needs_operator_decision 也是 false —— 于是没有
                    # 人被叫醒，也没有任何东西被修。
                    #
                    # 所以这里把两种情况分开：确实有失败项的，交给人工裁定。
                    _has_failures, _failure_text = _round_failure_summary(
                        orch, report, result,
                    )
                    if _has_failures:
                        # orchestrator 自己给的 stop_reason（比如
                        # ``same_failure_repeated_after_max_attempts``）比这条
                        # 通用理由具体，但它只写进日志：写进行上的那个理由是
                        # 「有失败、却没人把它们变成任务」—— 这才是操作者要
                        # 回答的问题。
                        _own_reason = result.get("stop_reason")
                        _server.logger.warning(
                            "[Auto-Verification] Round %d: %s、0 条修复任务"
                            " —— 交给人工裁定（orchestrator 自己给的 stop_reason"
                            "：%s）",
                            round_num, _failure_text,
                            _own_reason or "（没有）",
                        )
                        # 2026-12-05 — the constant's docstring has always
                        # said this verdict is handed to a human, but the
                        # code only ever wrote ``loop_stopped`` and asked
                        # nobody. This round has real failures and zero
                        # repair tasks; the operator is the only one who can
                        # say what happens to them, so ask.
                        _ask_human_about_dead_end_without_repair(
                            orch, plan_dir, round_num, _failure_text,
                        )
                        _dead_end_terminal(
                            plan_id,
                            FAILURES_WITHOUT_REPAIR_TASKS_STOP_REASON,
                            # 这是一条**终态**：链条到此为止，等人来裁。
                            # 继续回 executing 只会再空转一圈。
                            chain_ending=True,
                            # 不回滚到 queued：计划停在 verification
                            # 这一族里，等着被重启或被人工接手。
                            rollback_to_ready=False,
                            round_token=round_token,
                        )
                        return

                    # 2026-09-12: even when both the orchestrator
                    # payload AND the DB queue are empty, we still need
                    # to surface a meaningful stop_reason. The chain is meant
                    # to keep running, but if there's nothing
                    # left to run, the chain has truly converged.
                    # Surface ``stop_reason`` from the orchestrator
                    # result (e.g. ``same_failure_repeated_after_max_attempts``
                    # after the 2026-09-12 fix) instead of the generic
                    # ``no_repair_tasks`` so operators see why.
                    _real_stop_reason = (
                        result.get("stop_reason") or "no_repair_tasks"
                    )
                    print(
                        f"[Auto-Verification] Round {round_num}: No "
                        f"repair tasks in orchestrator payload or DB "
                        f"({_real_stop_reason}) — re-entering verification"
                    )
                    # 2026-09-14 at this final exit the
                    # dead end must disambiguate — roll back to ready
                    # when execution work remains, else close the chain.
                    # Previously `_record_terminal(..., "no_repair_tasks")`
                    # stayed non-chain-ending (the reason is deliberately
                    # absent from VERIFICATION_TERMINAL_STOP_REASONS because
                    # it also fires as an interim event mid-flight), so the
                    # routing stage was never advanced and the plan stranded
                    # on the user-gated verification_repairing stage with an
                    # empty repair list.
                    _dead_end_terminal(
                        plan_id, _real_stop_reason,
                        chain_ending=False,
                        # Not parking, not chaining-off: the very next thing
                        # this round does is route to ``executing`` (below), so
                        # the row must stay inside the verification family —
                        # ``tasks_ready`` is a stage ``/execution/start`` CASes
                        # to ``executing`` with no verification-liveness guard.
                        rollback_to_ready=False,
                        round_token=round_token,
                    )
                    # 2026-09-17: "原本就已经跳到了 taskready，
                    # 你直接去跳到那个 executing 状态，它不就会去调度任务去
                    # 执行吗？如果发现没有任务，那不就跳转到 verification 吗？"
                    #
                    # So an empty repair queue is not a convergence verdict — it
                    # is the signal to go RUN whatever execution work remains.
                    # ``check_cycle_conditions`` has already put the plan in
                    # ``verification_repairing`` on the ordinary failure
                    # branch (``_safe_phase_call`` runs before any repair
                    # content is generated). On the other exits (a round that
                    # ended ``verification_passed`` / ``verification_failed``
                    # with repair tasks still pending) the phase is
                    # established by ``ensure_verification_repairing``
                    # instead. Either way
                    # ``verification_repairing → executing`` is a declared edge,
                    # so this is a normal transition rather than a forced state
                    # write.
                    #
                    # Whether there is actually work is the EXECUTOR's question,
                    # not ours — if it finds nothing it exits immediately and
                    # ``_on_repair_complete`` hands the chain straight back to
                    # verification. Keeping that decision in one place is what
                    # makes the loop closed: executing always flows to
                    # verification, and only the round budget or a repeated
                    # failure set can end the chain.
                    print(
                        f"[Auto-Verification] Round {round_num}: no repair tasks — "
                        f"routing to executing so the executor can drain any "
                        f"remaining work, then back to verification"
                    )
                    # 2026-10-22: the operator stopped the plan — do not
                    # route it to ``executing`` and do not dispatch the
                    # executor. The check sits BEFORE the routing call so
                    # the plan is not moved into a phase that says "work is
                    # about to run".
                    import verification_cancel as _vc_dispatch
                    if _vc_dispatch.is_cancelled(plan_id):
                        _server.logger.warning(
                            "[Auto-Verification] stop requested — not "
                            "dispatching repair plan=%s", plan_id,
                        )
                        return
                    try:
                        orch.confirm_repair_and_rerun()
                    except Exception as _reroute_exc:  # noqa: BLE001
                        # The transition needs the plan in ``verification_repairing``.
                        # If a watchdog stamp or an operator stop moved it, do not
                        # strand the round: fall back to another verification
                        # round, which re-derives the state from scratch.
                        _server.logger.exception(
                            "[Auto-Verification] could not route the dead end to "
                            "executing plan=%s — re-entering verification instead",
                            plan_id,
                        )
                        continue
                    _server._run_repair_execution_async(
                        plan_id, project_dir, tool=tool,
                        on_complete=_on_repair_complete,
                        outcome=outcome,
                    )
                    return

                if _pending_db:
                    print(
                        f"[Auto-Verification] Round {round_num}: Running "
                        f"{len(repair_tasks)} pending RP-* tasks from DB"
                    )
                else:
                    print(f"[Auto-Verification] Round {round_num}: Generated {len(repair_tasks)} repair tasks, re-executing...")

                # Auto-confirm repair and run re-execution via CLI
                #
                # 2026-10-22: the operator stopped the plan — do not route
                # it to ``executing`` and do not dispatch the executor. The
                # check sits BEFORE the routing call so the plan is not
                # moved into a phase that says "work is about to run".
                import verification_cancel as _vc_dispatch
                if _vc_dispatch.is_cancelled(plan_id):
                    _server.logger.warning(
                        "[Auto-Verification] stop requested — not "
                        "dispatching repair plan=%s", plan_id,
                    )
                    return
                orch.confirm_repair_and_rerun()

                # 2026-09-08: single-writer refactor. The previous
                # code wrote ``verification_tasks_round_<N>.json`` and
                # passed it to ``_run_repair_execution`` which merged it
                # with ``tasks.json`` into ``tasks_with_repair_round_<N>.json``.
                # That second writer violated the
                # ``tasks.json`` read-only invariant post-plan-generation.
                # The orchestrator's :meth:`check_cycle_conditions` now
                # writes each repair task straight to ``state.db`` via
                # :meth:`PlanTaskRepository.add_task`; the executor's
                # ``_load_tasks`` Phase 2 reconciles them. No on-disk
                # snapshot is needed — spawn the executor subprocess
                # against canonical ``tasks.json`` only.
                #
                # 2026-09-11 plan v14: replace synchronous ``_run_repair_execution``
                # (which ``process.wait()``ed inside the auto-loop thread for
                # 5+ minutes, racing the verification watchdog) with
                # ``_run_repair_execution_async`` — spawn + return
                # immediately, chain the next verification round through the
                # ``on_complete`` callback that fires when the subprocess
                # exits. The closing ``return`` exits the auto-loop thread
                # (the chain resumes from the callback, not from
                # ``for round_num``).
                #
                # 2026-09-17 — ``_on_repair_complete`` used to be defined
                # HERE, just above this dispatch, with a comment claiming the
                # name "is only bound once execution reaches it". That was
                # true of its position, not of its dependencies: its closure
                # vars are ``plan_id`` / ``tool`` / ``project_dir`` /
                # ``_record_terminal``, all bound before the ``for`` loop. It
                # now lives above the dead-end branch so that branch can
                # dispatch the executor too (see the comment there).
                # 2026-09-14 — pure-split round: skip the
                # execution phase entirely and re-enter verification, which
                # now runs the split children. The callback is invoked with a
                # synthetic rc=0 because no subprocess ran; its body only
                # reloads state, bumps the round and launches the next
                # verification cycle. ``_on_repair_complete`` must be the
                # nested def above (the name is only bound once execution
                # reaches it — hence this dispatch living here, after it).
                if _pure_split:
                    _split_ids = [
                        s.get("vp_id") for s in (result.get("vp_splits") or [])
                        if isinstance(s, dict)
                    ]
                    _server.logger.warning(
                        "[Auto-Verification] Round %d: pure split (%s) — "
                        "skipping the execution phase, re-entering verification",
                        round_num, ", ".join(str(i) for i in _split_ids),
                    )
                    _split_state = _server._legacy_round_record(plan_id)
                    if _split_state is not None:
                        _split_state["vp_splits"] = result.get("vp_splits") or []
                        _split_state["stop_reason"] = "vp_split_no_repair_tasks"
                        _split_state["updated_at"] = datetime.now().isoformat()
                    try:
                        _on_repair_complete(0)
                    except Exception as _split_exc:
                        # 2026-12-23 — an interrupted chain is not a
                        # crashed one (same rule as the post-repair arm
                        # below): the server's own shutdown ending the
                        # round must not leave a crash verdict behind.
                        if isinstance(_split_exc, VerificationCancelled) or (
                            _verification_shutdown_evidence(plan_id)
                        ):
                            _server.logger.warning(
                                "[Auto-Verification] the pure-split chain "
                                "was INTERRUPTED, not crashed plan=%s (%s) — "
                                "no crash verdict is written",
                                plan_id, type(_split_exc).__name__,
                            )
                            return
                        _server.logger.exception(
                            "[Auto-Verification] pure-split chain crashed "
                            "plan=%s", plan_id,
                        )
                        _record_terminal("failed", "vp_split_chain_crashed")
                    # 2026-09-23: this exit has no subprocess of its own to
                    # report from — ``_on_repair_complete(0)`` ran inline, so
                    # by the time it returns the nested chain has either
                    # settled (nothing in flight, reap as usual) or dispatched
                    # a repair of its own (still in flight, defer).
                    outcome.handed_off = _server._plan_execution_in_flight(plan_id)
                    return

                _server._run_repair_execution_async(
                    plan_id, project_dir, tool=tool,
                    on_complete=_on_repair_complete,
                    outcome=outcome,
                )
                return
            except VerificationCancelled as cancelled:
                # 2026-10-22 — the operator stopped this plan while the
                # round was judging / generating repair tasks.
                #
                # This is NOT a failed round, so it must not be recorded as
                # one. The arm below would call ``_record_terminal
                # ("failed", …)``, which advances the plan to
                # ``verification_failed`` — a terminal verdict on a round
                # the operator paused on purpose, and the exact thing the
                # 2026-09-15 rework was about ("the verification thread
                # kept going … re-stamping the stage the operator had just
                # parked").
                #
                # So: no terminal record, no failure record, no repair
                # tasks, no retry. The phase is left exactly where the
                # stop left it — the stop route parks a verification-half
                # stop at ``verification`` ("the round is paused, not
                # finished"), and a stop during the repair executor at
                # ``verification_repairing``. Moving it from here would
                # fight that CAS, which this module is not allowed to do
                # (``routes/verification.py`` owns the stop's target
                # phase).
                #
                # What the operator gets from ``/start`` is the ordinary
                # path: the round is picked up again, and the repair
                # generation re-opens the session the stopped round was
                # using (see ``repair_generator.repair_content_session``),
                # so the interrupted work is not paid for twice.
                _server.logger.warning(
                    "[Auto-Verification] Round %d cancelled by the operator "
                    "stop plan=%s — no terminal record, no repair tasks",
                    round_num, plan_id,
                )
                print(
                    f"[Auto-Verification] Round {round_num}: cancelled by the "
                    f"operator stop — {cancelled}"
                )
                return
            except Exception as e:
                # 2026-12-12 — the same rule as the post-repair arm: a
                # provider chain that ran out of budget parks the round
                # and comes back to it.  It is not a failed round, and
                # ``_record_terminal("failed", ...)`` says the round
                # produced a verdict about the product — which this one
                # never did.
                if isinstance(e, QuotaWaitExhausted):
                    _park_round_for_quota_exhaustion(
                        plan_id, round_num, e,
                    )
                    # 2026-12-12 (review round 2, finding 6): a parked
                    # round is a round that ENDED — it is waiting for the
                    # window, not working — so its services are reaped
                    # here, at the park, instead of depending on what the
                    # loop's outcome happens to say when the wrapper's
                    # ``finally`` gets there.
                    #
                    # The wrapper's reap is the backstop; this is the
                    # statement of intent, and it is what keeps the
                    # services from staying resident for the whole quota
                    # window when the outcome says "handed off" (a
                    # repair dispatch that set ``handed_off`` before it
                    # raised).  The resume brings its own services.
                    _end_round_instance(
                        plan_id, plan_dir, round_token,
                        terminal=True,
                        reason="verification_quota_park",
                    )
                    return
                print(f"[Auto-Verification] Round {round_num}: Exception - {e}")
                import traceback
                traceback.print_exc()
                # 2026-12-23 — an INTERRUPTED round is not a crashed one.
                # The server's own shutdown ends a round the same way the
                # operator's stop does: the round said nothing about the
                # product, so a crash verdict about it is a terminal answer
                # to a question nobody asked.  The same rule as the
                # post-repair arm above.
                if isinstance(e, VerificationCancelled) or (
                    _verification_shutdown_evidence(plan_id)
                ):
                    _server.logger.warning(
                        "[Auto-Verification] Round %d was INTERRUPTED, not "
                        "crashed plan=%s (%s) — no crash verdict is written",
                        round_num, plan_id, type(e).__name__,
                    )
                    return
                # 2026-09-07: removed the inline ``ps.transition_to``
                # calls — when the orchestrator already advanced the plan
                # to ``verification_failed`` / ``verification_repairing``
                # before the exception, ``transition_to("verification_failed")``
                # raised ``Illegal transition`` and the
                # ``except ValueError as ve`` swallowed it without any
                # further state update. ``_record_terminal`` routes
                # through ``_persist_verification_terminal`` which
                # internally uses ``transition_to`` + ``force_set_phase``
                # for terminal re-entry, so the plan always settles.
                _record_terminal("failed", str(e))
                return
    finally:
        _close_round_in_ledger(plan_dir, round_token)
        # 2026-12-17: 这一轮到此为止 —— 计划离开「活跃阶段」注册表。
        #
        # 不清的话，最后一个打点的阶段会永远留在注册表里，age 一直涨，
        # 看门狗会在一轮**正常结束**之后报一次「卡住」并 dump 一份毫无意义的
        # 线程栈。sidecar 留在磁盘上当证物（``clear_stage`` 只清内存）。
        verification_round_stage.clear_stage(plan_id)

    # 2026-09-17 — REACHABLE, and no longer a "safety net".
    #
    # The stale comment here claimed the loop "only exits via explicit
    # return". That was true when every branch returned; the two
    # dead-end branches now ``continue`` so the plan re-enters
    # verification instead of parking, which means exhausting
    # ``range(start_round, max_rounds + 1)`` is a normal outcome.
    #
    # The reason is ``max_rounds_reached``, not ``exited_loop_unexpectedly``:
    # the plan did exactly what it was allowed to do and then ran out of
    # budget. Reporting it as an unexpected exit sent operators chasing a
    # control-flow bug that does not exist.
    _server.logger.warning(
        "[Auto-Verification] round budget exhausted plan=%s "
        "(start_round=%d max_rounds=%d) — stopping",
        plan_id, start_round, max_rounds,
    )
    # 2026-12-05 — the budget ran out. If the rounds were spent retrying a
    # repair generation that kept failing, the plan is about to stop
    # without a single question having reached anybody — the exact end
    # state of the 4-VP incident. Ask before the terminal write, so the
    # operator is handed a decision rather than a closed plan.
    if _last_repair_generation_error:
        _ask_human_about_repair_budget_exhausted(
            plan_dir, max_rounds,
            _last_repair_generation_error, _last_repair_generation_kind,
            # 2026-12-22 — the round the failing generation happened in.
            # The tail runs after the loop is over, so this is the only
            # way it knows which event it is about.
            _last_repair_generation_round,
        )
    # 2026-12-17: 这条尾巴上**不需要**再清一次活跃阶段。
    #
    # 上面那个 ``finally``（函数级的 try/finally，try 在 16036 行、finally 在
    # 17207 行）已经清过了：for 循环跑完后控制流离开 try 块时会先走 finally，
    # 然后才执行这段 budget tail。所以这条尾巴上的第二次 clear 是多余的 ——
    # 而且它会顶掉这条尾巴**最后一句话**的位置，那句话有两条既有测试按源码
    # 钉着（``test_auto_loop_asks_before_the_budget_tail`` 与
    # ``test_the_loop_tail_reports_a_budget_stop_not_an_impossible_exit``）。
    _record_terminal("loop_stopped", "max_rounds_reached")

