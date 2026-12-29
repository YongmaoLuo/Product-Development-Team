"""Resumable dispatches: pin the session **before** the dispatch, and
mark the dispatch in flight until it finishes.

What this is for
----------------
A dispatch can be cut off in two ways.  The process can be **killed**
(SIGTERM, a crash, a restart) — in which case nothing after the
dispatch ever runs — or the dispatch can **raise** — in which case the
code after it may or may not run.  Both leave the same question
behind: *which conversation was that agent in?*

The three sites that already answered it (the executor's task, the
verification point's attempt, the judgment chunk) all answer it the
same way: the session id is written to the plan's sidecar **before**
the dispatch goes out, because a dispatch that is cut off never
returns, so a write-back after it would never run.  Every other site
answered it the other way round — after the dispatch — or not at all,
and an interrupted agent therefore had to start from nothing.

This module is that "before" pattern, written once.

Two records, two jobs
---------------------
The sidecar carries two sections and they answer different questions:

* ``sessions`` — *which conversation is this plan's?*  A key there
  survives the operation that used it (the PRD refine reads it long
  after the PRD was written), so its presence says nothing about
  whether the work finished.
* ``inflight`` — *was an agent interrupted?*  A record there is
  written before the dispatch and removed when the operation reaches
  its terminal state, so what survives into the next process is
  exactly the work that never finished.

The resume decision reads the **in-flight** record, never the
``sessions`` one.  That is what keeps "generate again" from silently
continuing the previous document's conversation: a completed
generation leaves no in-flight record, so the next one starts a fresh
session, while an interrupted one leaves a record and the next entry
picks the conversation back up.

Nothing here raises
-------------------
A missing plan directory, an unreadable sidecar, a sidecar that cannot
be written — none of them is a reason to lose the work.  Every
failure degrades to "this dispatch runs in a fresh session", which is
what the code did before this module existed.
"""

from __future__ import annotations

import logging
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from coding_tool import JsonSession
from plan_sessions import (
    clear_dispatch_finished,
    load_inflight,
    load_inflight_record,
    load_session_id,
    mark_dispatch_started,
    persist_session,
)

logger = logging.getLogger(__name__)

PathLike = Union[str, Path]


def open_dispatch_session(
    plan_dir: PathLike,
    *,
    key: str,
    kind: str,
    resume_from: Optional[str] = None,
    pinned_id: Optional[str] = None,
    anchor: Optional[str] = None,
) -> JsonSession:
    """The session one dispatch owns: resumed, or pinned — and recorded.

    Three stages, in the order they are consulted:

    1. **the in-flight record** — a dispatch for ``key`` started and
       never finished, so the session it was running under is re-opened
       (``stage="resumed"``).  This is the stage that makes an
       interrupted agent pick up where it was cut off instead of
       starting over.
    2. **the persistent record** (``resume_from``) — a conversation
       that is *meant* to span operations (the repair-content calls
       are one conversation for the whole plan, round after round).
       Re-opened (``stage="resumed"``) and re-marked in flight, so an
       interruption of *this* operation is still visible.
    3. **nothing recorded** — the id is **pinned** and written into the
       in-flight record **before** the dispatch, so the process that
       comes next finds it.

    A pinned id is a *fresh* uuid rather than a derived one on
    purpose: the plan's session id space is shared by a conversation
    that is meant to continue (stage 2) and by one that is not (this
    stage).  A derived id would make the second generation of a
    document land in the first generation's conversation, which is
    exactly the cross-session bleed this module exists to prevent.

    ``pinned_id`` overrides that default for the one case that wants a
    derived id: a step whose id is derived from the plan and the step
    on purpose, so that two processes that both start it for the same
    plan land in the same session (the repair-content step).  That is a
    per-step decision, not the default, and it is passed in rather
    than derived here so that this module does not have to know which
    steps want it.

    ``anchor`` is the one line that says what the session is FOR.  It
    rides with the handle rather than with the prompt because a
    dispatch that continues a session (a provider switched, a rate
    limit was waited out) sends "carry on" instead of the question —
    and that cue names no task.  See
    :data:`coding_tool.JsonSession.resume_anchor`.

    Nothing here raises.  A missing sidecar, an unreadable one or a
    sidecar that cannot be written costs the *record* of the id, never
    the dispatch.
    """
    recorded: Optional[Dict[str, Any]] = None
    try:
        recorded = load_inflight_record(plan_dir, key)
    except Exception as exc:  # noqa: BLE001 — a bad record is not a bad dispatch
        logger.warning(
            "dispatch_session_inflight_read_failed: the in-flight record "
            "for %s could not be read (%s); this dispatch runs in a "
            "fresh session", key, type(exc).__name__,
        )
        recorded = None

    if recorded:
        session_id = recorded.get("session_id")
        if isinstance(session_id, str) and session_id.strip():
            # The record names the session the interrupted dispatch was
            # really in: re-open it rather than paying for the whole
            # context again.
            return JsonSession(
                session_id=session_id.strip(),
                stage="resumed",
                resume_anchor=anchor,
            )

    if resume_from:
        persistent: Optional[str] = None
        try:
            persistent = load_session_id(plan_dir, resume_from)
        except Exception as exc:  # noqa: BLE001 — a bad record is not a bad dispatch
            logger.warning(
                "dispatch_session_persistent_read_failed: the session id "
                "for %s could not be read (%s); this dispatch runs in a "
                "fresh session", resume_from, type(exc).__name__,
            )
            persistent = None
        if persistent:
            # A conversation that is meant to span operations.  It is
            # re-marked in flight so that an interruption of *this*
            # operation is still visible to the next process.
            _mark(plan_dir, key, persistent, kind)
            return JsonSession(
                session_id=persistent,
                stage="resumed",
                resume_anchor=anchor,
            )

    pinned = str(pinned_id) if pinned_id else str(uuid.uuid4())
    _mark(plan_dir, key, pinned, kind)
    return JsonSession(
        pinned_session_id=pinned,
        stage="pinned",
        resume_anchor=anchor,
    )


def record_dispatch_session(
    plan_dir: PathLike,
    key: str,
    session: Optional[JsonSession],
    *,
    record_key: Optional[str] = None,
) -> None:
    """Write back the session the dispatch **actually** used.

    Two writes, and the second one is the point:

    1. the live id goes into the ``sessions`` section (under
       ``record_key``) — that is the id a later operation has to
       re-open, because a provider fallback may have switched it and
       the id that answered is the id that is worth resuming;
    2. the live id goes into the **in-flight record** as well.  The
       record was written with the id the dispatch was *going to* run
       under; once the dispatch has answered, the id it really ran
       under is the one a later process has to resume.  A record that
       names a session nobody used is worse than no record at all.

    Called between the dispatches of an operation that asks more than
    once, and by :func:`finish_dispatch` at the end.

    Never raises: the record of a running dispatch is not worth losing
    an operation over.
    """
    live = getattr(session, "session_id", None)
    if not live:
        # The dispatch never got far enough to name a session; the id
        # already recorded is still the best answer.
        return
    if record_key:
        try:
            persist_session(plan_dir, record_key, session)
        except Exception as exc:  # noqa: BLE001 — persistence is an optimisation
            logger.warning(
                "dispatch_session_persist_failed: the session id for %s "
                "could not be recorded (%s); a later operation starts a "
                "fresh session", record_key, type(exc).__name__,
            )
    try:
        existing = load_inflight_record(plan_dir, key) or {}
        mark_dispatch_started(
            plan_dir, key,
            session_id=str(live),
            kind=str(existing.get("kind") or ""),
            started_at=str(existing.get("started_at") or "") or None,
        )
    except Exception as exc:  # noqa: BLE001 — a bad record is not a bad dispatch
        logger.warning(
            "dispatch_session_inflight_refresh_failed: the in-flight "
            "record for %s could not be refreshed (%s)", key,
            type(exc).__name__,
        )


def finish_dispatch(
    plan_dir: PathLike,
    key: str,
    session: Optional[JsonSession],
    *,
    record_key: Optional[str] = None,
) -> None:
    """The dispatch reached its terminal state: record it, and stop.

    Two writes, in this order:

    1. the session id the dispatch **actually** used is written to the
       ``sessions`` section (under ``record_key``, defaulting to
       ``key``).  That id is the one a later operation has to re-open
       — a provider fallback may have switched it, and the id that
       answered is the id that is worth resuming.
    2. the in-flight record is removed.  The operation is over, so it
       must not look interrupted to the next process.

    Only call this when the operation **succeeded**.  An operation
    that raised leaves its in-flight record behind on purpose: the
    next entry into that operation resumes the same conversation
    instead of starting over.

    Never raises: the record of a finished dispatch is not worth losing
    an operation over.
    """
    if record_key:
        try:
            persist_session(plan_dir, record_key, session)
        except Exception as exc:  # noqa: BLE001 — persistence is an optimisation
            logger.warning(
                "dispatch_session_persist_failed: the session id for %s "
                "could not be recorded (%s); a later operation starts a "
                "fresh session", record_key, type(exc).__name__,
            )
    try:
        clear_dispatch_finished(plan_dir, key)
    except Exception as exc:  # noqa: BLE001 — a bad record is not a bad dispatch
        logger.warning(
            "dispatch_session_inflight_clear_failed: the in-flight record "
            "for %s could not be cleared (%s); a later process may believe "
            "this dispatch was interrupted", key, type(exc).__name__,
        )


def mark_dispatch_running(
    plan_dir: PathLike,
    key: str,
    session: Optional[JsonSession],
    *,
    kind: str = "",
) -> None:
    """Mark a dispatch in flight for a handle the **caller** owns.

    :func:`open_dispatch_session` hands out a handle it also records;
    this is for the callers that bring their own (the fast lane's
    import hands over the conversation its revision will continue in).
    Those dispatches are in flight too, so an interruption of one has
    to be visible to the next process — and it is only visible if the
    record names the session it was running under.

    A handle with no id yet is not marked: there is nothing a later
    process could resume, and a record without an id would say
    "interrupted" without saying what to continue.
    """
    live = (
        getattr(session, "session_id", None)
        or getattr(session, "pinned_session_id", None)
    )
    if not live:
        return
    _mark(plan_dir, key, str(live), kind)


def interrupted_dispatches(plan_dir: PathLike) -> List[Dict[str, Any]]:
    """Every dispatch of ``plan_dir`` that was in flight when the
    process stopped.

    Each entry is ``{"key", "kind", "session_id", "started_at"}``.  An
    empty list means "nothing was in flight" — which is the answer for
    a plan that was never interrupted.
    """
    entries: List[Dict[str, Any]] = []
    try:
        records = load_inflight(plan_dir)
    except Exception:  # noqa: BLE001 — an unreadable sidecar lists nothing
        return entries
    for key, record in sorted(records.items()):
        if not isinstance(record, dict):
            continue
        entries.append({
            "key": str(key),
            "kind": str(record.get("kind") or ""),
            "session_id": str(record.get("session_id") or ""),
            "started_at": str(record.get("started_at") or ""),
        })
    return entries


def _mark(
    plan_dir: PathLike, key: str, session_id: str, kind: str,
) -> None:
    """Write the in-flight record, swallowing every failure."""
    try:
        mark_dispatch_started(
            plan_dir, key, session_id=session_id, kind=kind,
        )
    except Exception as exc:  # noqa: BLE001 — a bad record is not a bad dispatch
        logger.warning(
            "dispatch_session_inflight_write_failed: the in-flight record "
            "for %s could not be written (%s); the dispatch still runs, "
            "but a later process will not find it here",
            key, type(exc).__name__,
        )
