"""Where the verification round is RIGHT NOW — so a stuck round can be seen.

The 2026-12-17 incident: a verification round's worker exited at 13:48:44,
the progress view was last written at 14:00:45, and the next state change
came at 15:07:16 — **66.5 minutes** with no database write, no log line, no
ledger event and no file change.  The thread was parked on a line nobody
had named, and the watchdog could not say so: the parent's waiter claim
(``server._verification_waiters``) told it that "the parent is waiting for
this round", so it stayed quiet **by design**.

So the system could see *that* a round was in flight and could see *that*
the worker was gone, but it could not see *where the parent was*.  That is
the gap this module closes.

The round's own code says where it is.  Every step calls
:func:`mark_stage` before it does the thing it is about to do, and the
mark answers three questions:

* **what** — the stage name (``waiting_worker_exit``, ``applying_verdicts``,
  …), a vocabulary that says which step of the round this is;
* **when** — ``since`` (a float epoch) and ``at`` (a UTC ISO stamp): the
  moment this step was entered;
* **who** — ``pid``: the process the step belongs to.

The mark lands in two places at once:

* a **sidecar file** next to the plan (``<plan_dir>/.verification_round_stage.json``),
  written atomically — a temporary file in the same directory, then
  ``os.replace`` — so a reader never sees half a record;
* an **in-memory registry** (``_ACTIVE``), which is what the stall check
  walks.

The sidecar is what an operator reads after the fact; the registry is what
the watchdog can ask about *while* the round is in flight.

The stall check (:func:`check_stalled_rounds`) is asked on every heartbeat
tick.  A stage that has been sitting in the registry for longer than
:data:`STAGE_STALL_SECONDS` is a stage the round never left — and the
answer is not a guess: the check dumps **every thread's** stack to
``<plan_dir>/logs/verification_stage_stuck_<YYYYmmdd_HHMMSS>.txt`` with
:func:`faulthandler.dump_traceback`, so the line the round is parked on is
in the file.

Two rules this module keeps, because a visibility aid that can break the
thing it watches is worse than no aid at all:

* **it never raises.**  Every entry point swallows its own failures and
  logs them at debug/warning level.  A sidecar that cannot be written must
  not stop a verification round;
* **it judges nothing.**  Nothing here decides whether a round passed,
  failed or may be reaped.  The stage registry is a witness, not a judge —
  the watchdog's ladder, the waiter claim and the round's own verdict are
  untouched by this module.
"""

from __future__ import annotations

import faulthandler
import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

logger = logging.getLogger(__name__)


#: The sidecar's file name, written **inside** the plan's own directory.
#:
#: It is a dotfile on purpose: the plan directory is read by tools that
#: list it, and a stage record is bookkeeping, not a plan artefact.
STAGE_FILENAME = ".verification_round_stage.json"


#: How long a stage may sit in the registry before it is called stuck.
#:
#: Fifteen minutes is deliberately longer than any step in the round that
#: is *supposed* to take that long: the worker itself is waited for with
#: a budget, and the per-verdict marks refresh the clock for every single
#: verdict.  A stage that sits here for longer than this is a stage
#: nobody came back from.
STAGE_STALL_SECONDS = 900.0


#: The environment variable that overrides :data:`STAGE_STALL_SECONDS`.
#:
#: The threshold is an operational knob: a machine whose rounds are
#: legitimately slower than the default needs to be able to say so
#: without a code change.
STAGE_STALL_SECONDS_ENV = "PDT_VERIFICATION_STAGE_STALL_SECONDS"


#: The stages that are *supposed* to take a long time.
#:
#: ``waiting_open_decisions`` is the round asking a human a question and
#: waiting for the answer.  That wait can last hours, it is not a stall,
#: and a warning about it every thirty seconds would be noise that trains
#: the reader to ignore the warning.
EXEMPT_STAGES: FrozenSet[str] = frozenset({"waiting_open_decisions"})


#: The live stages, by plan id.
#:
#: One entry per plan: the round is one thing at a time, so the newest
#: mark replaces the previous one.  The registry is what the stall check
#: walks — the file is the evidence, the registry is the live view.
_ACTIVE: Dict[str, Dict[str, Any]] = {}


#: The stalls that were already reported, keyed by ``(plan_id, stage, since)``.
#:
#: The heartbeat ticks every thirty seconds and a stuck round does not
#: move: without this the same stall would be warned about and dumped
#: over and over, and the second dump would bury the first.
_REPORTED: Dict[Tuple[str, str, float], str] = {}


#: The lock that guards both registries above.
_LOCK = threading.Lock()


#: How many reported stalls are remembered.  Each entry is a few dozen
#: bytes; the cap keeps a long-lived server from growing the dict for
#: ever.  The oldest entries go first — a stale stall is the one that
#: matters least.
_REPORTED_LIMIT = 512


def _utc_now_iso() -> str:
    """The current time as a UTC ISO-8601 string."""
    return datetime.now(timezone.utc).isoformat()


def stall_threshold() -> float:
    """The stall threshold in seconds, honouring the environment override.

    The override is read on **every** call rather than at import time: a
    server that is restarted with a different environment must not need a
    code change to pick it up, and a malformed value must fall back to
    the default rather than disable the check.
    """
    raw = os.environ.get(STAGE_STALL_SECONDS_ENV, "")
    if raw:
        try:
            value = float(raw)
        except (TypeError, ValueError):
            value = 0.0
        if value > 0:
            return value
    return float(STAGE_STALL_SECONDS)


#: The keys the sidecar carries on disk.
#:
#: The contract names six keys and the sidecar carries exactly those:
#: a reader that has to guess which key holds the stage is a reader that
#: cannot answer the question during an incident.  ``plan_dir`` is NOT
#: one of them — the sidecar lives in the plan directory, so the path is
#: implied by where the file is, and the in-memory record is what the
#: stall check reads the path from.
SIDECAR_KEYS = ("plan_id", "stage", "since", "at", "pid", "details")


def _build_record(
    plan_id: Any,
    stage: Any,
    details: Dict[str, Any],
    plan_dir: Any = None,
) -> Dict[str, Any]:
    """The record a mark produces.

    The keys on disk are exactly the six the sidecar's contract names:
    ``plan_id``, ``stage``, ``since``, ``at``, ``pid`` and ``details``.
    The in-memory copy carries one more key — ``plan_dir`` — because the
    stall check has to know where to write the stack dump, and the
    registry is the only thing that holds it.
    """
    return {
        "plan_id": str(plan_id),
        "stage": str(stage),
        "since": time.time(),
        "at": _utc_now_iso(),
        "pid": os.getpid(),
        "details": dict(details or {}),
        "plan_dir": str(plan_dir) if plan_dir is not None else "",
    }


def _sidecar_path(plan_dir: Any) -> Optional[Path]:
    """The sidecar's path — or ``None`` when there is no plan directory."""
    if plan_dir is None:
        return None
    try:
        text = str(plan_dir)
    except Exception:  # noqa: BLE001 — an unusable path says nothing
        return None
    if not text:
        return None
    return Path(text) / STAGE_FILENAME


def _write_atomic(plan_dir: Any, record: Dict[str, Any]) -> None:
    """Write the sidecar atomically: temp file in the same directory, then
    ``os.replace``.

    The replace is what makes the write atomic, so a reader either sees
    the previous record or the new one — never a truncated file.  The
    temporary file carries the writer's pid and thread id so two writers
    cannot collide on the same name.
    """
    target = _sidecar_path(plan_dir)
    if target is None:
        return
    temporary = target.with_name(
        "{0}.{1}.{2}.tmp".format(
            target.name, os.getpid(), threading.get_ident()
        )
    )
    payload = json.dumps(
        {key: record.get(key) for key in SIDECAR_KEYS},
        ensure_ascii=False, indent=2, sort_keys=True,
    )
    try:
        with open(temporary, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
        os.replace(temporary, target)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def mark_stage(
    plan_dir: Any,
    plan_id: Any,
    stage: Any,
    clear: bool = False,
    **details: Any,
) -> None:
    """Record where the round is right now.

    ``mark_stage(plan_dir, plan_id, "waiting_worker_exit")`` says: this
    plan's round has entered the "wait for the worker's exit" step, as of
    now.  The extra keyword arguments land in ``details`` and are part of
    the record — the worker pid, the epoch, the exit code, the index of
    the verdict being applied.

    ``clear=True`` means **the live stage is over**: the plan leaves the
    in-memory registry and the sidecar is removed.  The default
    (``clear=False``) writes the sidecar and refreshes the registry
    entry, which is also what restarts the stall clock.

    This function **never raises.**  A sidecar that cannot be written is
    logged and forgotten: the round it describes is more important than
    the record of it.
    """
    try:
        record = _build_record(plan_id, stage, details, plan_dir)
    except Exception:  # noqa: BLE001 — a record that cannot be built is skipped
        logger.debug(
            "[verification_stage] the stage record could not be built "
            "plan=%s stage=%s", plan_id, stage, exc_info=True,
        )
        return

    try:
        with _LOCK:
            if clear:
                _ACTIVE.pop(str(plan_id), None)
            else:
                _ACTIVE[str(plan_id)] = record
    except Exception:  # noqa: BLE001 — the registry is best-effort
        logger.debug(
            "[verification_stage] the stage registry could not be updated "
            "plan=%s stage=%s", plan_id, stage, exc_info=True,
        )

    if clear:
        _remove_sidecar(plan_dir)
        return

    try:
        _write_atomic(plan_dir, record)
    except Exception:  # noqa: BLE001 — a missing sidecar is not a crash
        logger.debug(
            "[verification_stage] the stage sidecar could not be written "
            "plan=%s stage=%s", plan_id, stage, exc_info=True,
        )


def _remove_sidecar(plan_dir: Any) -> None:
    """Remove the sidecar, if it is there.  Never raises."""
    target = _sidecar_path(plan_dir)
    if target is None:
        return
    try:
        os.unlink(target)
    except FileNotFoundError:
        return
    except Exception:  # noqa: BLE001 — a sidecar that stays is not a crash
        logger.debug(
            "[verification_stage] the stage sidecar could not be removed "
            "path=%s", target, exc_info=True,
        )


def read_stage(plan_dir: Any) -> Optional[Dict[str, Any]]:
    """The stage record on disk — or ``None``.

    ``None`` means "there is no readable record": no sidecar, an
    unreadable sidecar, or a sidecar that is not a JSON object.  It does
    NOT mean "the round is fine" — it means nobody can say.
    """
    target = _sidecar_path(plan_dir)
    if target is None:
        return None
    try:
        raw = target.read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001 — an unreadable sidecar is no record
        return None
    try:
        data = json.loads(raw)
    except Exception:  # noqa: BLE001 — a broken sidecar is no record
        return None
    if not isinstance(data, dict):
        return None
    return data


def clear_stage(plan_id: Any) -> None:
    """Forget the plan's live stage.

    The in-memory registry entry goes; the sidecar **stays**, because the
    sidecar is the last evidence of where the round was when it ended.
    A round that ended normally leaves a record of its final stage, and
    an operator reading the plan directory afterwards sees it.
    """
    try:
        with _LOCK:
            _ACTIVE.pop(str(plan_id), None)
    except Exception:  # noqa: BLE001 — forgetting is best-effort
        logger.debug(
            "[verification_stage] the stage registry could not be cleared "
            "plan=%s", plan_id, exc_info=True,
        )


def active_stages() -> Dict[str, Dict[str, Any]]:
    """A snapshot of the live stages, by plan id."""
    try:
        with _LOCK:
            return {key: dict(value) for key, value in _ACTIVE.items()}
    except Exception:  # noqa: BLE001 — a snapshot that fails is empty
        return {}


def _report_once(plan_id: str, stage: str, since: float) -> bool:
    """Whether this stall has not been reported yet.

    The key is ``(plan_id, stage, since)``: the same stage of the same
    plan, entered at the same moment.  A stage that is re-marked (a new
    ``since``) is a new stall and is reported again — which is exactly
    what the per-verdict marks need.
    """
    key = (str(plan_id), str(stage), float(since))
    with _LOCK:
        if key in _REPORTED:
            return False
        _REPORTED[key] = str(stage)
        if len(_REPORTED) > _REPORTED_LIMIT:
            for stale in list(_REPORTED.keys())[: len(_REPORTED) - _REPORTED_LIMIT]:
                _REPORTED.pop(stale, None)
        return True


def _dump_threads(plan_id: str, record: Dict[str, Any]) -> Optional[str]:
    """Dump **every** thread's stack next to the plan, and return the path.

    The header is the stage record itself, so the file says what was
    stuck and then shows where.  ``faulthandler.dump_traceback`` writes to
    the file's descriptor, so the Python-level writes are flushed before
    it runs — otherwise the header would be overwritten by the dump.
    """
    plan_dir = str(record.get("plan_dir") or "")
    if not plan_dir:
        return None
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    directory = Path(plan_dir) / "logs"
    target = directory / "verification_stage_stuck_{0}.txt".format(stamp)
    header = json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True)
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with open(target, "w", encoding="utf-8") as handle:
            handle.write(header)
            handle.write("\n\n")
            handle.flush()
            faulthandler.dump_traceback(file=handle, all_threads=True)
            handle.flush()
    except Exception:  # noqa: BLE001 — a missing dump is not a crash
        logger.exception(
            "[verification_watchdog] the thread stacks could not be dumped "
            "plan=%s stage=%s", plan_id, record.get("stage"),
        )
        return None
    return str(target)


def check_stalled_rounds(
    now: Optional[float] = None,
    threshold: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """Report the rounds whose stage has not moved for too long.

    For every live stage:

    * the age is ``now - since`` — how long the round has been in this
      step;
    * an **exempt** stage (a stage that is supposed to wait for a human)
      is skipped;
    * a stage that is at least ``threshold`` seconds old and has not been
      reported yet is **warned about** and its **thread stacks are
      dumped** next to the plan.

    The same ``(plan_id, stage, since)`` is only reported once: the
    heartbeat runs every thirty seconds and a stuck round does not move,
    so without that the same dump would be rewritten over and over.

    Returns the records that were reported, so a caller (or a test) can
    see what this call found.
    """
    moment = time.time() if now is None else float(now)
    limit = stall_threshold() if threshold is None else float(threshold)
    try:
        snapshot = active_stages()
    except Exception:  # noqa: BLE001 — a failed snapshot sees nothing
        snapshot = {}

    stalled: List[Dict[str, Any]] = []
    for plan_id, record in snapshot.items():
        try:
            stage = str(record.get("stage") or "")
            since = float(record.get("since") or 0.0)
        except Exception:  # noqa: BLE001 — a broken record is skipped
            continue
        if stage in EXEMPT_STAGES:
            continue
        age = moment - since
        if age < limit:
            continue
        if not _report_once(plan_id, stage, since):
            continue
        logger.warning(
            "[verification_watchdog] round stage stuck plan=%s stage=%s "
            "age=%.0fs since=%s details=%s",
            plan_id, stage, age, since,
            record.get("details") or {},
        )
        dump_path = _dump_threads(plan_id, record)
        if dump_path:
            logger.warning(
                "[verification_watchdog] the thread stacks were dumped plan=%s "
                "stage=%s path=%s", plan_id, stage, dump_path,
            )
        reported = dict(record)
        reported["age_seconds"] = age
        reported["dump_path"] = dump_path
        stalled.append(reported)
    return stalled
