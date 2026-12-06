"""Who meant this process to die?  A stop-intent ledger, read at the crash.

Why this module exists
----------------------
A crash report can say *how* an executor ended -- ``killed_by='signal'``,
``signal_name='SIGTERM'`` -- and still cannot say **whether anybody
meant it**.  The fields a crash report carries describe the death; none
of them names a sender.  ``source`` in particular is not a sender: it
names *who wrote the report* (``'executor'`` for the guard inside the
dying process, ``'parent'`` for the fallback the parent writes), and an
executor that was SIGTERMed by an operator and one that was SIGTERMed by
somebody at a shell both write ``source='executor'``.

So the framework could not tell "we stopped this on purpose" from "this
was killed behind our back", and every signal death read as ambiguous.

The rule this module encodes
----------------------------
**Only a kill sent through a mechanism PDT designed counts as an
expected stop.**  A signal that arrives with no declaration behind it is
``killed_unexpected`` -- including a manual ``kill`` at the OS layer,
which is exactly the case that must not be laundered into "expected".

The declaration is written **before** the signal goes out, by the code
that is about to send it.  A declaration written afterwards would be a
guess about a process that is already gone.

Why the ledger is *batched*, and why a batch is not consumed whole
-------------------------------------------------------------------
One stop can take down dozens of child processes at once.  If the mark
were a single flag that the first crashing process consumed and deleted,
the other dozens would read as unexpected kills -- the framework would
report a wave of "killed behind our back" for a stop it performed
itself.  So a declaration is a **batch**: it names every pid the sender
is about to signal, and a crashing process marks **only its own pid**
as consumed.  Its siblings in the same batch stay declared until they
die in their own turn.

The batch itself is never deleted by a consumer.  Batches accumulate
(one plan may be stopped several times), and old ones are pruned only
when they are both past :data:`BATCH_RETENTION_SECONDS` **and** fully
consumed -- a batch that still holds an unconsumed pid is evidence that
has not been read yet, and evidence is not garbage-collected on a timer.

Nothing here raises
-------------------
:func:`declare_stop_batch` is called by a caller that is about to signal
processes; a failure to write the ledger must not stop the kill.
:func:`consume_stop_batch` and :func:`classify_executor_death` are called
from a process that is already coming apart.  Every function answers
"no declaration" rather than raising, and "no declaration" classifies as
:data:`DEATH_KILLED_UNEXPECTED` -- the **safe side**: a mislabelled
expected stop hides an incident, a mislabelled unexpected kill costs one
look.
"""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

logger = logging.getLogger(__name__)

__all__ = [
    "DEATH_STOPPED_EXPECTED",
    "DEATH_KILLED_UNEXPECTED",
    "DEATH_STALLED",
    "DEATH_CRASHED",
    "STOP_INTENT_FILENAME",
    "BATCH_RETENTION_SECONDS",
    "stop_intent_path",
    "declare_stop_batch",
    "consume_stop_batch",
    "classify_executor_death",
]

#: A stop was declared for this pid through a PDT mechanism.  Expected.
DEATH_STOPPED_EXPECTED = "stopped_expected"

#: A signal killed it and nobody declared it.  Unexpected -- including an
#: OS-level ``kill`` typed by hand.
DEATH_KILLED_UNEXPECTED = "killed_unexpected"

#: The watchdog judged it stalled and killed it; the declaring batch said
#: ``reason="stalled"``.  Expected, but a stall rather than a stop.
DEATH_STALLED = "stalled"

#: It was not signalled: it exited non-zero, or it left a traceback.
DEATH_CRASHED = "crashed"

#: The file a plan's declarations live in, beside the plan's own state.
STOP_INTENT_FILENAME = "stop_intent.json"

#: How long a fully-consumed batch is kept before it may be pruned.
BATCH_RETENTION_SECONDS = 7 * 24 * 60 * 60

#: The reason a declaring batch carries when the watchdog killed for a
#: stall.  The classifier reads this string; it is not a free-form label.
STALLED_REASON = "stalled"

#: How long a writer waits for the ledger's file lock before giving up.
#: Bounded on purpose: a consumer runs inside a dying process, and a
#: ledger that blocks forever would cost the crash report itself.
_LOCK_TIMEOUT_SECONDS = 2.0

#: How long a writer sleeps between lock attempts.
_LOCK_POLL_SECONDS = 0.02


def stop_intent_path(plan_dir: Any) -> Path:
    """Return the path of ``plan_dir``'s stop-intent ledger."""
    return Path(plan_dir) / STOP_INTENT_FILENAME


# ---------------------------------------------------------------------------
# reading and writing the ledger
# ---------------------------------------------------------------------------


def _empty_document() -> Dict[str, Any]:
    """The shape of a ledger that has never been written."""
    return {"version": 1, "batches": []}


def _coerce_pid(value: Any) -> Optional[int]:
    """Return ``value`` as a pid, or ``None`` when it is not one.

    A pid in JSON may come back as a string (a hand-edited ledger) or as
    a float.  Anything that is not an integer is not a pid, and a pid
    that cannot be read is a pid that declares nothing.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str):
        try:
            number = int(value.strip())
        except (TypeError, ValueError):
            return None
        return number if number > 0 else None
    if isinstance(value, float):
        try:
            number = int(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return number if number > 0 else None
    return None


def _read_document(plan_dir: Any) -> Dict[str, Any]:
    """Read the ledger, tolerating every way it can fail to be a ledger.

    A missing file, an unreadable file, a file that is not JSON, and JSON
    that is not the expected shape all answer "no declarations".  The
    caller then classifies a signal death as unexpected, which is the
    safe side: this function never invents a declaration.
    """
    try:
        path = stop_intent_path(plan_dir)
        raw = path.read_text(encoding="utf-8")
    except (OSError, ValueError, TypeError):
        return _empty_document()

    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return _empty_document()

    if not isinstance(parsed, dict):
        return _empty_document()

    batches = parsed.get("batches")
    if not isinstance(batches, list):
        return _empty_document()

    document = _empty_document()
    for entry in batches:
        if isinstance(entry, dict):
            document["batches"].append(entry)
    return document


def _normalise_batch(entry: Any) -> Optional[Dict[str, Any]]:
    """Return ``entry`` as a batch with the fields the reader needs.

    ``None`` means the entry is not a batch at all and is skipped.
    """
    if not isinstance(entry, dict):
        return None
    batch_id = entry.get("batch_id")
    if not isinstance(batch_id, str) or not batch_id:
        return None

    declared: Dict[str, bool] = {}
    raw_pids = entry.get("pids")
    if isinstance(raw_pids, dict):
        items: Iterable[Any] = raw_pids.items()
    elif isinstance(raw_pids, list):
        # A list is the older, flat shape: every pid in it is
        # unconsumed.  Read it rather than discarding a real declaration.
        items = [(item, False) for item in raw_pids]
    else:
        items = ()

    for raw_pid, raw_consumed in items:
        pid = _coerce_pid(raw_pid)
        if pid is None:
            continue
        declared[str(pid)] = bool(raw_consumed is True)

    reason = entry.get("reason")
    requested_by = entry.get("requested_by")
    return {
        "batch_id": batch_id,
        "reason": reason if isinstance(reason, str) else "",
        "requested_by": requested_by if isinstance(requested_by, str) else "",
        "declared_at": entry.get("declared_at"),
        "pids": declared,
    }


def _batches(document: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The normalised batches of ``document``, in declaration order."""
    normalised: List[Dict[str, Any]] = []
    for entry in document.get("batches") or []:
        batch = _normalise_batch(entry)
        if batch is not None:
            normalised.append(batch)
    return normalised


def _batch_is_fully_consumed(batch: Dict[str, Any]) -> bool:
    """True when no pid in ``batch`` is still waiting to be consumed."""
    pids = batch.get("pids") or {}
    if not pids:
        # An empty batch declares nothing and can never be consumed.
        return True
    return all(consumed is True for consumed in pids.values())


def _declared_at_seconds(batch: Dict[str, Any]) -> Optional[float]:
    """``batch``'s declaration time as epoch seconds, or ``None``."""
    raw = batch.get("declared_at")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    return None


def _prune(batches: List[Dict[str, Any]], now: float) -> List[Dict[str, Any]]:
    """Drop batches that are both old and fully consumed.

    A batch that still names an unconsumed pid is kept whatever its age:
    that pid may still be alive, and its crash report has not been
    written yet.
    """
    kept: List[Dict[str, Any]] = []
    for batch in batches:
        if not _batch_is_fully_consumed(batch):
            kept.append(batch)
            continue
        declared_at = _declared_at_seconds(batch)
        if declared_at is None:
            # No usable timestamp: keep it.  Deleting evidence because its
            # clock could not be read is not pruning, it is loss.
            kept.append(batch)
            continue
        if now - declared_at < BATCH_RETENTION_SECONDS:
            kept.append(batch)
    return kept


def _write_document(plan_dir: Any, document: Dict[str, Any]) -> bool:
    """Write the ledger atomically.  ``False`` means it was not written."""
    try:
        from utils.atomic_io import atomic_write_json

        path = stop_intent_path(plan_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(path, document, reraise=True)
        return True
    except Exception:  # noqa: BLE001 — a ledger is not worth a crash
        return False


class _LedgerLock:
    """An advisory lock around the ledger's read-modify-write.

    Two stops can be declared at once, and two processes of one batch can
    crash at once.  ``fcntl`` is used when the platform has it; where it
    does not, the lock degrades to a no-op rather than to a failure --
    the worst case is a lost update, and the safe side (a missing
    declaration) is what a lost update produces.
    """

    def __init__(self, plan_dir: Any) -> None:
        self._path = Path(plan_dir) / (STOP_INTENT_FILENAME + ".lock")
        self._handle = None

    def __enter__(self) -> "_LedgerLock":
        try:
            import fcntl
        except Exception:  # noqa: BLE001 — no fcntl, no lock
            return self

        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._handle = open(self._path, "a+", encoding="utf-8")
        except Exception:  # noqa: BLE001 — an unopenable lock is no lock
            self._handle = None
            return self

        deadline = time.monotonic() + _LOCK_TIMEOUT_SECONDS
        while True:
            try:
                fcntl.flock(self._handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError:
                if time.monotonic() >= deadline:
                    return self
                time.sleep(_LOCK_POLL_SECONDS)

    def __exit__(self, *_exc: Any) -> bool:
        handle = self._handle
        self._handle = None
        if handle is None:
            return False
        try:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except Exception:  # noqa: BLE001 — unlocking must never raise
            pass
        try:
            handle.close()
        except Exception:  # noqa: BLE001
            pass
        return False


# ---------------------------------------------------------------------------
# the public surface
# ---------------------------------------------------------------------------


def declare_stop_batch(
    plan_dir: Any,
    pids: Any,
    *,
    reason: str,
    requested_by: str,
) -> str:
    """Declare that ``pids`` are about to be signalled on purpose.

    Call this **before** the signal goes out.  The batch is appended to
    the plan's ledger -- earlier batches are never overwritten -- and its
    id is returned so the caller can name it in its own audit trail.

    ``reason`` says why the kill happens; the classifier reads it, and
    :data:`STALLED_REASON` is what makes a death ``stalled`` rather than
    ``stopped_expected``.  ``requested_by`` names the sender, so a reader
    can tell an operator's stop from the watchdog's.

    **Never raises.**  The caller is on its way to killing processes; a
    ledger that cannot be written is a warning, not a reason to stand
    down.  The batch id is still returned, so a caller that records it
    has something to record.
    """
    batch_id = uuid.uuid4().hex
    declared: Dict[str, bool] = {}
    try:
        for raw_pid in list(pids or []):
            pid = _coerce_pid(raw_pid)
            if pid is None:
                continue
            declared[str(pid)] = False
    except TypeError:
        # ``pids`` was not iterable.  An empty batch declares nothing,
        # which is the safe side.
        declared = {}

    entry = {
        "batch_id": batch_id,
        "reason": str(reason or ""),
        "requested_by": str(requested_by or ""),
        "declared_at": time.time(),
        "pids": declared,
    }

    try:
        with _LedgerLock(plan_dir):
            document = _read_document(plan_dir)
            batches = _batches(document)
            batches.append(entry)
            document["batches"] = _prune(batches, time.time())
            if not _write_document(plan_dir, document):
                logger.warning(
                    "[stop_intent] could not write the stop declaration "
                    "plan_dir=%s batch=%s reason=%s requested_by=%s; "
                    "the kill proceeds and the death will read as "
                    "unexpected",
                    plan_dir, batch_id, entry["reason"], entry["requested_by"],
                )
    except Exception:  # noqa: BLE001 — a kill must never be blocked here
        logger.warning(
            "[stop_intent] declaring a stop batch failed plan_dir=%s "
            "batch=%s; the kill proceeds",
            plan_dir, batch_id, exc_info=True,
        )

    return batch_id


def consume_stop_batch(plan_dir: Any, batch_id: str, pid: Any) -> bool:
    """Mark **this pid alone** as consumed in ``batch_id``.

    The batch is left in place and every other pid in it keeps its
    declaration: a stop that takes down thirty children must not become
    "unexpected" for the twenty-nine that die after the first one.

    Idempotent -- a pid already consumed answers ``False`` on the second
    call, so a process that trips two crash triggers does not consume
    twice.

    Returns whether this call hit a declaration that was still
    unconsumed.  ``False`` covers every other case: no ledger, no such
    batch, no such pid in the batch, a pid already consumed, or a write
    that failed.
    """
    wanted = _coerce_pid(pid)
    if wanted is None or not isinstance(batch_id, str) or not batch_id:
        return False

    try:
        with _LedgerLock(plan_dir):
            document = _read_document(plan_dir)
            batches = _batches(document)
            hit = False
            changed = False
            for batch in batches:
                if batch["batch_id"] != batch_id:
                    continue
                key = str(wanted)
                if key not in batch["pids"]:
                    continue
                if batch["pids"][key] is True:
                    # Already consumed by an earlier trigger of the same
                    # death.  Not a second hit.
                    continue
                batch["pids"][key] = True
                hit = True
                changed = True
                break

            if not changed:
                return False

            document["batches"] = batches
            if not _write_document(plan_dir, document):
                logger.warning(
                    "[stop_intent] could not record the consumption "
                    "plan_dir=%s batch=%s pid=%s",
                    plan_dir, batch_id, wanted,
                )
                return False
            return hit
    except Exception:  # noqa: BLE001 — a dying process must not raise here
        logger.warning(
            "[stop_intent] consuming a stop batch failed plan_dir=%s "
            "batch=%s pid=%s",
            plan_dir, batch_id, wanted, exc_info=True,
        )
        return False


def _find_declaring_batch(
    batches: List[Dict[str, Any]], pid: int,
) -> Optional[Dict[str, Any]]:
    """The oldest batch that declares ``pid`` and has not consumed it."""
    key = str(pid)
    for batch in batches:
        if batch["pids"].get(key) is False:
            return batch
    return None


def classify_executor_death(
    plan_dir: Any,
    pid: Any,
    *,
    signal: Any = None,  # noqa: A002 — the report's own field name
    exit_code: Any = None,
    has_traceback: bool = False,
    killed_by: Any = None,
) -> str:
    """Name the kind of death ``pid`` died, from the facts and the ledger.

    The three rules, in order:

    1. ``killed_by == "signal"`` **and** some batch declares this pid
       and has not consumed it -- the declaration is consumed first, and
       the answer is :data:`DEATH_STALLED` when that batch's ``reason``
       is ``"stalled"`, otherwise :data:`DEATH_STOPPED_EXPECTED`.
    2. ``killed_by == "signal"`` and no batch declares this pid --
       :data:`DEATH_KILLED_UNEXPECTED`.
    3. Not signalled, and ``exit_code`` is non-zero or a traceback was
       left -- :data:`DEATH_CRASHED`.

    A ledger that cannot be read, is not JSON, or does not name this pid
    is "no declaration", which is rule 2.  So is a pid that is not a pid.
    A death that fits none of the three rules -- no signal, no non-zero
    exit, no traceback -- is reported as
    :data:`DEATH_KILLED_UNEXPECTED` rather than guessed at.

    **Never raises.**
    """
    try:
        signalled = isinstance(killed_by, str) and killed_by == "signal"

        if signalled:
            wanted = _coerce_pid(pid)
            if wanted is not None:
                batches = _batches(_read_document(plan_dir))
                batch = _find_declaring_batch(batches, wanted)
                if batch is not None:
                    # Consume first: the answer below must be the one
                    # this declaration earns, and a second trigger of the
                    # same death must not be able to claim it again.
                    consume_stop_batch(plan_dir, batch["batch_id"], wanted)
                    if batch.get("reason") == STALLED_REASON:
                        return DEATH_STALLED
                    return DEATH_STOPPED_EXPECTED
            return DEATH_KILLED_UNEXPECTED

        try:
            code = int(exit_code) if exit_code is not None else None
        except (TypeError, ValueError):
            code = None
        if (code is not None and code != 0) or bool(has_traceback):
            return DEATH_CRASHED

        return DEATH_KILLED_UNEXPECTED
    except Exception:  # noqa: BLE001 — a classifier must never raise
        logger.warning(
            "[stop_intent] classifying a death failed plan_dir=%s pid=%s",
            plan_dir, pid, exc_info=True,
        )
        return DEATH_KILLED_UNEXPECTED
