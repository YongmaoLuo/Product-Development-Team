"""Which agents were interrupted when the server stopped — and where
that answer comes from.

The gap this closes
-------------------
2026-12-29.  The backend recovered two things at boot: the execution
states and the verification states.  Both are answers about **plans**.
Neither is an answer about **agents**.

The plan's session sidecar (``.pdt-sessions.json``) *was* the record of
which conversations were open, but nothing read it at boot: the
question "which agent was interrupted?" only ever surfaced when some
component happened to need its own key again.  And the shutdown
checkpoint (``pause_state.json``) names the **executor's** tasks — the
verification points, the judgment chunks and the repair-content calls
that were in flight are not in it at all (the field was empty in the
field report: ``"interrupted_tasks": []``).

So after a restart the framework had no list.  It had per-component
state and no way to say "these agents were cut off".  This module is
that list.

Three sources, three different facts
------------------------------------
Each source answers a different question, and none of them subsumes
another:

``session_sidecar``
    The sidecar's in-flight section: a dispatch that started and never
    reached its terminal state.  This is the only source that survives
    a **hard kill** (SIGKILL, a crash, a power cut), because the record
    is written before the dispatch goes out.

``pause_checkpoint``
    The shutdown checkpoint's interrupted tasks: the executor's tasks
    that a graceful stop caught in flight.  It names the session each
    task was running under, which is what the executor's own resume
    path needs.

``vp_session_sidecar``
    The sidecar's ``vp:{round}:{vp_id}`` keys.  A verification point's
    attempt record is written before its dispatch and **cleared when
    the attempt ends**, so a key that is still there after a restart
    is an attempt that never finished.  It is listed separately
    because the record's own lifetime is the in-flight signal — there
    is no second record to keep in step with it.

What this module does NOT do
----------------------------
It does not start anything.  The lists it produces say **which** agents
were interrupted and **which session** each was running under; the
resume itself happens along the paths that already exist:

* the executor's tasks are parked by the boot recovery and continue
  when the plan is started again (``routes.execution``);
* the verification point's attempt, the judgment chunk, the
  repair-content call and the generation phases all re-open the
  session their in-flight record names, the next time they are
  entered — which is what the pre-write in ``dispatch_sessions`` made
  possible.

Starting a generation phase on the operator's behalf is deliberately
**not** done here: that would spend model budget and produce
documents nobody asked for, on a plan that may be waiting for a human
review.  The list is the answer; the operator (or the phase's own
entry point) decides what to do with it.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Union

from dispatch_sessions import interrupted_dispatches

logger = logging.getLogger(__name__)

PathLike = Union[str, Path]

#: Where the interrupted-agent list is written for one plan.
#:
#: A file, not only a log line: the log is gone by the time somebody
#: asks, and the answer has to survive another restart.  The leading
#: dot keeps it out of every ``ls``-shaped view of a plan directory,
#: for the same reason the session sidecar has one.
INTERRUPTED_FILENAME = ".pdt-interrupted.json"

#: The sidecar key prefix a verification point's attempt is recorded
#: under.  A key that is still there after a restart is an attempt
#: that never finished — the attempt's record is cleared when the
#: attempt ends.
VP_SESSION_KEY_PREFIX = "vp:"

#: The in-memory copy of the last scan, keyed by plan id.
#:
#: The scan runs once at boot; the copy is what a reader asks when it
#: wants to know what the boot found without re-reading the disk.
_LAST_SCAN: Dict[str, List[Dict[str, Any]]] = {}


def interrupted_path(plan_dir: PathLike) -> Path:
    """Where ``plan_dir``'s interrupted-agent list lives."""
    return Path(plan_dir) / INTERRUPTED_FILENAME


def scan_interrupted_agents(plans_dir: PathLike) -> List[Dict[str, Any]]:
    """Every agent that was in flight when the last process stopped.

    Each entry is::

        {
            "plan_id":   "<the plan's directory name>",
            "kind":      "prd_generation" | "executor_task" | "vp_attempt",
            "key":       "prd" | "task:7" | "vp:1:VP-015",
            "session_id": "…",
            "started_at": "…",
            "source":    "session_sidecar" | "pause_checkpoint" | "vp_session_sidecar",
        }

    Never raises: a plan directory that cannot be read is a plan with
    no interrupted agents, which is the answer for a plan that was not
    interrupted.
    """
    entries: List[Dict[str, Any]] = []
    root = Path(plans_dir)
    try:
        plan_dirs = sorted(
            path for path in root.iterdir() if path.is_dir()
        )
    except OSError:
        return entries

    for plan_dir in plan_dirs:
        entries.extend(scan_plan_interrupted_agents(plan_dir))
    return entries


def scan_plan_interrupted_agents(plan_dir: PathLike) -> List[Dict[str, Any]]:
    """One plan's interrupted agents, read from the state as it is now.

    This is the live answer; :func:`scan_interrupted_agents` is the
    same question asked of every plan at once.  A reader that wants
    the answer *now* — an operator asking why an agent is not moving —
    wants this one, not the snapshot the boot took.
    """
    plan_dir = Path(plan_dir)
    plan_id = plan_dir.name
    entries: List[Dict[str, Any]] = []

    for record in interrupted_dispatches(plan_dir):
        entries.append({
            "plan_id": plan_id,
            "kind": record.get("kind") or "dispatch",
            "key": record.get("key"),
            "session_id": record.get("session_id"),
            "started_at": record.get("started_at"),
            "source": "session_sidecar",
        })

    entries.extend(_vp_attempts(plan_id, plan_dir))
    entries.extend(_executor_tasks(plan_id, plan_dir))
    return entries


def scan_and_record(
    plans_dir: PathLike,
    *,
    log: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    """Scan, write the list out, log it, and keep it in memory.

    The three outputs are three different audiences: the log is for
    whoever reads the boot output, the file is for whoever asks later
    (and for the next boot, which reads it before the process that
    wrote it is gone), and the in-memory copy is for the readers that
    do not want to touch the disk at all.
    """
    entries = scan_interrupted_agents(plans_dir)
    sink = log if log is not None else logger

    by_plan: Dict[str, List[Dict[str, Any]]] = {}
    for entry in entries:
        by_plan.setdefault(str(entry.get("plan_id") or ""), []).append(entry)
    _LAST_SCAN.clear()
    _LAST_SCAN.update(by_plan)

    for plan_id, rows in sorted(by_plan.items()):
        try:
            _write_interrupted_file(Path(plans_dir) / plan_id, rows)
        except Exception as exc:  # noqa: BLE001 — a list is an optimisation
            sink.warning(
                "[restart_scan] the interrupted-agent list for %s could "
                "not be written (%s)", plan_id, type(exc).__name__,
            )
        for row in rows:
            sink.warning(
                "[restart_scan] interrupted agent: plan=%s kind=%s key=%s "
                "session=%s started_at=%s source=%s",
                plan_id, row.get("kind"), row.get("key"),
                row.get("session_id"), row.get("started_at"),
                row.get("source"),
            )

    _clear_stale_lists(Path(plans_dir), set(by_plan), sink)

    if entries:
        sink.warning(
            "[restart_scan] %d interrupted agent(s) found across %d plan(s)",
            len(entries), len(by_plan),
        )
    else:
        sink.info("[restart_scan] no interrupted agent found")
    return entries


def _clear_stale_lists(
    plans_dir: Path, with_entries: set, sink: Any,
) -> None:
    """Overwrite the lists of the plans that no longer have an entry.

    2026-12-29.  The written list is a **snapshot**, and a snapshot
    that is never refreshed becomes a lie: a plan whose interrupted
    agents have since finished keeps a file that still names them,
    while the live scan (``GET /api/plan/{plan_id}/interrupted-agents``)
    answers "nothing is interrupted".  Two answers to the same question
    that disagree is worse than either of them.

    So a plan whose file exists but whose current answer is empty gets
    an **empty** list written over it.  A plan that never had a file is
    left alone: there is nothing to correct, and writing a file into
    every plan directory on every boot would cost one fsync per plan
    (the operator's tree holds hundreds of them) for a file nobody
    asked for.
    """
    try:
        plan_dirs = [path for path in plans_dir.iterdir() if path.is_dir()]
    except OSError:
        return
    for plan_dir in plan_dirs:
        if plan_dir.name in with_entries:
            continue
        if not interrupted_path(plan_dir).exists():
            continue
        try:
            _write_interrupted_file(plan_dir, [])
        except Exception as exc:  # noqa: BLE001 — a list is an optimisation
            sink.warning(
                "[restart_scan] the stale interrupted-agent list for %s "
                "could not be cleared (%s)", plan_dir.name,
                type(exc).__name__,
            )


def last_scan() -> Dict[str, List[Dict[str, Any]]]:
    """The last scan's per-plan lists, keyed by plan id."""
    return {plan_id: list(rows) for plan_id, rows in _LAST_SCAN.items()}


def interrupted_for_plan(plan_id: str) -> List[Dict[str, Any]]:
    """The interrupted agents of one plan, from the last scan.

    Empty when the last scan found nothing for this plan — which is
    also the answer for a plan that was never interrupted.
    """
    return list(_LAST_SCAN.get(str(plan_id), []))


def _vp_attempts(plan_id: str, plan_dir: Path) -> List[Dict[str, Any]]:
    """The verification point attempts that never finished.

    A verification point's attempt record is written before its
    dispatch and cleared when the attempt ends, so a key that is still
    in the sidecar after a restart is an attempt that was cut off.
    """
    entries: List[Dict[str, Any]] = []
    try:
        from plan_sessions import load_session_id
        from plan_sessions import sessions_path
        import json as _json

        path = sessions_path(plan_dir)
        with open(path, "r", encoding="utf-8") as handle:
            data = _json.load(handle)
    except Exception:  # noqa: BLE001 — no sidecar, no attempts
        return entries
    if not isinstance(data, dict):
        return entries
    sessions = data.get("sessions")
    if not isinstance(sessions, dict):
        return entries
    for key, value in sessions.items():
        if not str(key).startswith(VP_SESSION_KEY_PREFIX):
            continue
        if not isinstance(value, str) or not value.strip():
            continue
        entries.append({
            "plan_id": plan_id,
            "kind": "vp_attempt",
            "key": str(key),
            "session_id": value.strip(),
            "started_at": "",
            "source": "vp_session_sidecar",
        })
    return entries


def _executor_tasks(plan_id: str, plan_dir: Path) -> List[Dict[str, Any]]:
    """The executor tasks a graceful stop caught in flight.

    The shutdown checkpoint names them, together with the session each
    was running under — which is what the executor's own resume path
    needs.  This is a *graceful* stop's record: a hard kill writes no
    checkpoint, so the sidecar's in-flight section is the source that
    covers that case.
    """
    entries: List[Dict[str, Any]] = []
    try:
        from pause_state import read_pause_checkpoint

        checkpoint = read_pause_checkpoint(plan_dir)
    except Exception:  # noqa: BLE001 — no checkpoint, no tasks
        return entries
    if not isinstance(checkpoint, dict):
        return entries
    for task in checkpoint.get("interrupted_tasks") or ():
        if not isinstance(task, dict):
            continue
        entries.append({
            "plan_id": plan_id,
            "kind": "executor_task",
            "key": str(task.get("task_id") or ""),
            "session_id": str(task.get("session_id") or ""),
            "started_at": str(task.get("paused_at") or ""),
            "source": "pause_checkpoint",
        })
    return entries


def _write_interrupted_file(plan_dir: Path, rows: Iterable[Dict[str, Any]]) -> None:
    """Write one plan's interrupted-agent list."""
    from utils.atomic_io import atomic_write_json

    payload = {
        "version": 1,
        "interrupted": list(rows),
    }
    atomic_write_json(
        interrupted_path(plan_dir), payload, logger=logger,
    )


def read_interrupted_file(plan_dir: PathLike) -> List[Dict[str, Any]]:
    """The interrupted-agent list stored for ``plan_dir``, or ``[]``.

    Never raises: an absent, unreadable or wrong-shaped file answers
    "nothing was interrupted", which is the answer for a plan that was
    not interrupted.
    """
    try:
        with open(interrupted_path(plan_dir), "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError, UnicodeDecodeError):
        return []
    if not isinstance(data, dict):
        return []
    rows = data.get("interrupted")
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]
