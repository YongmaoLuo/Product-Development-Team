"""The scheduler page's memory of finished work — and the operator's word
that it is no longer needed.

Why this module exists
----------------------
A plan that finished successfully used to leave the scheduler page the
moment it finished.  The page drew the plans that are working, the
plans that are waiting and the plans that need the operator, and a plan
that had done its work was in none of them.  That is the right answer
for a work queue and the wrong answer for a page whose job is also to
answer 「what just worked?」 — an operator running several plans at once
loses track of the ones that already finished, and has to go looking
for them somewhere else.

So the page draws the plans that **finished successfully and recently**
as well.  That rule does not live here: it lives in
:mod:`plan_visibility`, which is the one place that decides what the
scheduler page shows.  This module owns the only **durable** fact that
group needs beyond the plan's own state — the operator's word that a
finished plan is no longer worth remembering on the page.

What a clear does — and what it does not do
-------------------------------------------
The clear is a **UI dismissal**, and it is the smallest one the
repository can write:

* the plan's **phase** is not touched.  A plan that completed is still a
  plan that completed, and the fact that it ever completed is not
  erased.  (The workflow forbids archiving a completed plan for exactly
  this reason — see ``plan_state._ARCHIVE_EXCLUDED_SOURCES`` — and this
  module does not go around that rule by another road.)
* **no data is deleted.**  The plan's directory, its tasks, its reports
  and its history are exactly where they were.
* the plan does **not** leave the sidebar or the plan listing.  Only the
  scheduler page forgets it.
* the clear is **one way**.  There is no restore button, so the record
  this module writes is the whole of it.

Why a file, and not a row
--------------------------
The record is a **per-plan sidecar** — one JSON document in the plan's
own directory — and that is the repository's existing convention for
per-plan state (``pause_state.json``, ``pause_intent.json``,
``verification_round_scope.json``, ``resume-verdicts.json`` and the
rest).  It was chosen over the two tables the state database already
has, and both were rejected for a reason:

* ``scheduler_command`` is documented as a log that is *never read back
  to make a decision* — the decision lives in the queue and the slots.
  Reading it back here would contradict that, and the table would grow
  a row per clear for no other purpose;
* ``scheduler_setting`` is the scheduler's own **knobs** — one row per
  key, one value per key — and a per-plan dismissal flag is not a knob.
  A namespace of per-plan keys under it would turn a settings table
  into a second database.

The file also keeps the change off the database entirely: the schema is
pinned by its own gates, and a UI dismissal is not a change to the
workflow's state, so it has no business adding a column.

Degradation is the default
--------------------------
Every read here answers ``False`` rather than raising:

* no record (the plan was never cleared) → ``False``;
* a torn, non-JSON or otherwise unreadable record → ``False``, logged;
* a record written by a newer schema version → ``False``, because the
  safe direction there is "show the plan again" rather than "hide it
  forever".

``False`` means the same thing in all three cases — *nobody cleared
this plan that this code can believe* — and the safe direction is the
recoverable one: the plan reappears on the page and the operator can
clear it again.  The opposite mistake would hide a plan for good,
because the clear is one way and there is no restore button.

Writes go through :func:`utils.atomic_io.atomic_write_json`, so a
clear interrupted by a kill leaves either no record or the whole record
— never half of one.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple, Union

from config_paths import resolve_plans_dir
from utils.atomic_io import atomic_write_json

logger = logging.getLogger(__name__)

PathLike = Union[str, Path]


#: Name of the per-plan file that records the operator's clear.
#:
#: It is a new name and not one of the retired state files, so it is not
#: a read path the state-machine migration closed — this is the
#: scheduler page's own record, written and read only through this
#: module.
SCHEDULER_CLEARED_FILENAME = "scheduler_cleared.json"

#: Bumped only on an incompatible change to the document shape.  A
#: record written by a newer PDT is treated as unreadable by an older
#: one, which costs a card on the page rather than a plan that is gone
#: for good.
_SCHEMA_VERSION = 1


# ---------------------------------------------------------------------------
# Where the record lives
# ---------------------------------------------------------------------------


def _checked_plan_id(plan_id: Any) -> str:
    """The plan id, checked before it becomes a path.

    A plan id names a plan; it does not name a place.  A word carrying a
    separator would let a caller write outside the plans tree, so it is
    refused here rather than trusted further down.

    Raises:
        ValueError: the id is empty or names a path.
    """
    text = str(plan_id or "").strip()
    if not text:
        raise ValueError("a scheduler clear needs a plan id")
    if text in (".", "..") or "/" in text or "\\" in text or os.sep in text:
        raise ValueError(
            "a plan id may not name a path: {0!r}".format(plan_id)
        )
    return text


def _plans_root(root: Optional[PathLike] = None) -> Path:
    """The plans root the records live under.

    The root is resolved on **every** call and never cached:
    ``PDT_PLANS_DIR`` is the harness's escape hatch, and a resolver that
    answered once would answer with the tree that was current when the
    module was imported.
    """
    if root is not None:
        return Path(root)
    return resolve_plans_dir()


def _plan_dir_candidates(root: Path, plan_id: str) -> Tuple[Path, Path]:
    """The two places this plan's directory may be.

    The root may be the plans tree itself or a repository root that
    holds one, so both are tried — in that order, because the first is
    where a plan of this tree really lives.  It is the same pair the
    scheduler's facts reader uses, so a plan's record lands in the very
    directory the rest of the backend reads.
    """
    return (root / plan_id, root / "plans" / plan_id)


def _plan_dir_of(plan_id: str, root: Optional[PathLike] = None) -> Path:
    """The plan's own directory under the plans root."""
    candidates = _plan_dir_candidates(_plans_root(root), plan_id)
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return candidates[0]


def cleared_path(plan_id: str, *, root: Optional[PathLike] = None) -> Path:
    """Where the record of this plan's clear lives."""
    return _plan_dir_of(_checked_plan_id(plan_id), root) / SCHEDULER_CLEARED_FILENAME


# ---------------------------------------------------------------------------
# Reading the record
# ---------------------------------------------------------------------------


def _stamp_of(clock: Optional[Callable[[], float]] = None) -> str:
    """The moment the clear was written, as an aware UTC stamp.

    The clock is a parameter so that a case can move time by hand; the
    real clock is what the running backend uses.
    """
    if clock is None:
        return datetime.now(tz=timezone.utc).isoformat()
    try:
        moment = float(clock())
    except (TypeError, ValueError):
        return datetime.now(tz=timezone.utc).isoformat()
    try:
        return datetime.fromtimestamp(moment, tz=timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return datetime.now(tz=timezone.utc).isoformat()


def is_cleared(plan_id: str, *, root: Optional[PathLike] = None) -> bool:
    """Has the operator cleared this plan from the scheduler page?

    The answer is ``False`` for a plan nobody cleared, and ``False``
    for a record this code cannot believe — a torn file, a file that is
    not a JSON object, or a file written by a newer schema version.
    Both are the recoverable direction: the card comes back, and the
    operator can press the button again.

    The read never raises.  A plan whose record cannot be read is a
    plan the page shows, not a page that stops answering.
    """
    try:
        path = cleared_path(plan_id, root=root)
    except ValueError:
        return False

    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False
    except OSError as exc:
        logger.warning(
            "scheduler_cleared_unreadable: the clear record of the plan %s "
            "could not be read (%s: %s); the plan stays on the page",
            plan_id, type(exc).__name__, exc,
        )
        return False

    try:
        document = json.loads(raw)
    except ValueError:
        logger.warning(
            "scheduler_cleared_corrupt: the clear record of the plan %s is "
            "not readable JSON; the plan stays on the page",
            plan_id,
        )
        return False

    if not isinstance(document, dict):
        return False

    if document.get("version") != _SCHEMA_VERSION:
        # A record written by a newer PDT.  The safe direction is to
        # show the plan again, not to hide it for good.
        return False

    return True


# ---------------------------------------------------------------------------
# Writing the record
# ---------------------------------------------------------------------------


def clear_plan(
    plan_id: str,
    *,
    root: Optional[PathLike] = None,
    clock: Optional[Callable[[], float]] = None,
) -> Dict[str, Any]:
    """Record that the operator cleared this plan from the scheduler page.

    The write is **idempotent**: clearing a plan that is already cleared
    writes the same record again and says the same thing.  There is no
    restore path, so there is nothing for a second press to undo.

    The plan's own state is not touched — no phase is stamped, nothing is
    deleted.  This writes one file in the plan's own directory and
    nothing else.

    Args:
        plan_id: the plan the operator cleared.
        root: the plans root to write under.  The configured one when
            omitted.
        clock: the source of "now", in epoch seconds.

    Returns:
        ``{"plan_id": ..., "cleared": ...}`` — ``cleared`` is whether
        the record landed.

    Raises:
        ValueError: the plan id names a path rather than a plan.
    """
    plan = _checked_plan_id(plan_id)
    path = cleared_path(plan, root=root)
    document: Dict[str, Any] = {
        "version": _SCHEMA_VERSION,
        "plan_id": plan,
        "cleared_at": _stamp_of(clock),
    }

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(path, document, logger=logger, reraise=True)
    except OSError as exc:
        logger.warning(
            "scheduler_cleared_unwritable: the clear record of the plan %s "
            "could not be written (%s: %s); the plan stays on the page",
            plan, type(exc).__name__, exc,
        )
        return {"plan_id": plan, "cleared": False}

    return {"plan_id": plan, "cleared": True}
