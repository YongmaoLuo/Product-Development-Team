"""The scheduler over HTTP: one read model, one capacity knob, and four
operator actions.

What this file is
-----------------
``GET /api/scheduler/state`` — the whole scheduler state, in one
document.  The operator panel, the LUI and anything else that wantsto know "what is running, what is waiting, and why is it waiting" read
this one endpoint, so that they cannot disagree with each other.

``GET /api/scheduler/plan/{plan_id}/detail`` — one plan's own progress:
where it is, how many tasks are done, and what is running this moment.
The wording is the Feishu card's own — the panel and the card cannot
disagree about what a plan is doing — and asking for it is a **read**:
it writes nothing.

The plans that are being **finished** — the ones in the finishing stage,
with the phase they are in and the questions they are waiting on — ride
on that same document, under ``finishing_plans``.  They are in no queue
and in no running line, so the read model below cannot name them — a
plan being finished holds no slot and waits for no capacity.

``POST /api/scheduler/plan/{plan_id}/clear`` — one finished plan's
dismissal from the scheduler page: the card goes away, the plan does
not.  It is the smallest write this file has — the phase is not
stamped, nothing is deleted, and the record is one file in the plan's
own directory.  Only a plan that finished may be cleared; a plan that
is running, waiting or asking for a decision is the operator's work,
and clearing it would be a way of losing it.

``POST /api/scheduler/capacity`` — the operator's capacity knob: how
many plans may run at the same time, written while the scheduler runs.

``POST /api/plan/{plan_id}/scheduler/{promote|pause|resume|start}`` —
the four actions an operator can take on a plan.  Each one is a
**command**: it goes into the engine's mailbox, the worker carries it
out between two ticks, and the answer is **the effect the action had** —
not "accepted", and not a promise.  The response body says what happened
(``outcome``), which command did it (``command_id``), and the detail that
says how (``detail``).

``POST /api/scheduler/{plan_id}/waits/{item_id}/{extend|terminate}`` —
the two actions the operator panel offers on a **waiting row**: push the
deadline out, or give up on the wait.  Both change the plan's own
finishing state, and both are carried out through the one lifecycle that
owns a wait — the answer says what the change did to the wait, not that
the change was accepted.

The document is not assembled here
----------------------------------
:func:`plan_scheduler.snapshot.build` assembles the read model, from the
state of one tick, with the same comparator the admission check sorts by.
This module does not sort, does not count, does not decide and does not
read the database: it asks the engine for its snapshot and hands the
answer on.  A second reader would be a second answer to the same
question, and the only way of telling the two apart would be to watch a
plan start in the wrong order.

The finishing plans are the one place that reads a row of its own:
they are not in the engine's read model at all, and their phase lives
in the routing table — the same table the plans listing reads, so the
phase here and the phase in the sidebar are the same fact.  They ride
on the state document rather than on a route of their own: a second
aggregate read would be a second answer to the same question, and the
panel would be looking at two documents that could drift apart.

The same goes for the actions.  The **policy** — what a promotion is,
who may be interrupted, what a start does when the capacity is full —
belongs to the command executor
(:mod:`plan_scheduler.commands`), and this module does not have an
opinion about it.  What this module owns is the **translation**: the
command's own vocabulary of outcomes becomes an HTTP status code and a
document, and the rules of that translation are the same for all four
actions.

The twelve keys
--------------
``capacity``, ``queue_length``, ``over_capacity``, ``queue``,
``running``, ``plans``, ``fleet``, ``waiting``, ``parked``,
``framework_fixes``, ``stopping`` and ``generated_at`` — the document
the panel renders and the LUI reports.  The list lives in
:func:`plan_scheduler.snapshot.build`, which is the only place it is
written down; this module does not repeat it, because a second copy of
the key set is a second thing to keep in step with the first.

The ``plans`` are the cards — one row per plan the scheduler's scope
keeps — and the ``fleet`` is the fleet's own reading, handed on value
by value.  The count the panel draws beside them, ``capacity.used``,
is that same ``plan_count``: it is one number written twice, not two
numbers that happen to agree.

The ``parked`` list is the plans that stopped for want of provider
capacity.  It holds no slot and is in no line, so the panel would not
see those plans at all unless the read model named them — and its rows
carry a phase, so they carry the label of that phase like every other
row does.

The ``framework_fixes`` list is the framework-fix lane's own plans —
the ones the routing layer says are ``plan_kind="framework_fix"``.  The
four ordinary lists do **not** name them: a repair plan is in the
framework-fix column or in the ordinary one, never in both, because a
panel that showed the same plan twice would show the operator two
different things.

The ``kind`` parameter picks the partition the caller is asking for:
``plans`` for the ordinary one, ``framework_fix`` for the lane's own
column, ``all`` for both.  The vocabulary is closed — a word outside it
is a 422, because a word this route cannot answer is a question the
caller has to be told it asked badly, not one it is quietly handed the
whole document for.  The capacity block is the scheduler's own fact and
stays in every answer: a repair plan holds a slot like any other plan.

The ``stopping`` list is the commands the scheduler has accepted and
not answered yet.  A plan that is asked to pause leaves the running
line **before** it comes back, and in that gap it is in neither the
running line nor the queue — so the read model has to name it
somewhere, or the operator cannot tell "the pause worked" from "the
pause was lost".  Its rows are the command log's own, so the phase they
carry is worked out from the command rather than read off the plan.

The route's own published description still says "the six keys": it is
the endpoint's OpenAPI description, and that description is frozen by
the approved baseline (``tests/api/openapi_snapshot.json``).  It is
refreshed when that baseline is re-taken, not here.

The keys the route adds
----------------------
``review_queue`` is the route's own: the snapshot does not carry it,
because the snapshot knows about plans and not about the questions a
person is being waited on.  It is the 「待你审核」 block — the open
decisions and the approval waits, folded into one document with three
fixed groups by :func:`plan_scheduler.review_queue.build_review_queue`.

It is added on every answer, idle or busy: a question that is waiting
is waiting whether the scheduler has anything to run or not, and a
panel that only shows it while the scheduler is busy hides it exactly
when it is the only thing there is.

``finishing_plans`` is the other one: the plans that are being
finished, which the engine's snapshot cannot name because they are in
no queue and in no running line.  It is a list of the read model's own
rows, so the panel reads them the way it reads every other row — out
of the one document it already polls.

What an idle scheduler answers
------------------------------
An empty document: an empty queue, nothing running, no cards,
``used = 0`` and an empty fleet block.  Not a 404 (this route is
registered ahead of the frontend catch-all, so a GET on it is never
answered with a file) and not a 500 — the panel polls this endpoint,
and a panel that breaks when there is nothing to show cannot tell
"nothing is running" from "the scheduler is broken".

The same document is the answer to every way of not having one: no
engine on the app, an engine that raises while reading its state, and
an engine that answers with something that is not a document at all.
Each of those is logged; none of them is a reason to leave the panel
without an answer.

The engine handle
-----------------
``app.state.scheduler_engine`` — the same handle the lifespan hangs
the engine on, and ``None`` while the scheduler is not running.  The
routes read it and nothing else; they never construct an engine and
never start one.  The capacity endpoint writes **through** that engine
— on its store, on its connection — so that the scheduler's facts keep
their one writer and the route opens no database of its own.

The capacity knob
-----------------
``POST /api/scheduler/capacity`` writes the **capacity override** — how
many plans may run at the same time — while the scheduler runs, and
takes it away again on request.  The override is a row in the state
database, and the engine reads that row on every tick, so a number
written here is in force at once and a number removed puts the
configured capacity back.

The answer carries the number that is in force **and the word that
says where it came from** — ``override`` or ``config`` — because a
panel that shows the number without the word cannot tell the
operator's number from the configured one.

Three answers, and what each of them is:

* **200** — the capacity was written, or the configured one was put
  back;
* **400** — the request says something the scheduler cannot run with: a
  capacity that is not a number, a number outside the range, or a
  request that says nothing at all.  The refusal says which of them it
  was;
* **503** — there is no scheduler to write on: the engine is not
  running, or its configuration says the scheduler is switched off.

A number written here is **the** capacity while it is there, and the
engine reads it again on every tick — so the endpoint writes a fact,
not a wish.

The answers the four actions give
---------------------------------
The command's vocabulary is **closed** — the executor's five words and
the engine's two — and each of them is answered with one status:

=============  ======  ====================================================
outcome        status  what it means
=============  ======  ====================================================
``applied``    200     the action was carried out
``started``    200     the action started the plan
``blocked_by_  200     the capacity is full and nobody may be interrupted;
capacity``             the plan waits at the head of the queue
``pending``    202     the command is still in the mailbox
``not_found``  404     there is no such plan
``conflict``   409     the action conflicts with the plan's state
``failed``     500     the command raised
=============  ======  ====================================================

``blocked_by_capacity`` is a 200 and not an error: the caller asked
whether the plan may start now and got an answer, and the answer is
"not yet, and here is why".  A 409 says the plan and the action cannot
be reconciled at all — it is already working, it is in a phase the
action does not apply to — and it carries the **reason**, so that the
panel can say which of the two it was.

``pending`` is the answer to a **bounded** wait: the caller's wait ran
out, but the command is **not** withdrawn — the worker still carries it
out, and the caller can come back for the outcome with the command id
it was given.  That is why every answer, 200 and 202 alike, carries the
command id.

What is outside the vocabulary
------------------------------
The four actions are **fixed paths**, and the vocabulary is closed: an
action outside it has no command and no effect.  A request that matches
no route at all, though, is answered by the frontend's catch-all — whose
answer is a 405, a sentence about the method when the real problem is
the URL.  Two malformed shapes fall through that way: an **empty** plan
id, and one that carries a **path separator** (a traversal), because
the router splits the path before the handler ever sees it.

So there is one more route here, and it only ever **refuses**: an
action outside the four is a 404, and a plan id the router could not
carry is the shared guard's own 400.  It is registered after the four
fixed ones, so the fixed paths stay the only paths that carry out an
action.

The errors are passed through
-----------------------------
The lifecycle answers 400, 404 and 409 in its own words, and those
words come out unchanged: a route that turned any of them into a 500
would take away the difference between "you sent something wrong",
"there is no such plan" and "not now".  The plan id is admitted through
the shared guard (``server._plan_dir``) before anything else happens,
so a malformed id is the guard's own 400 — a bad request, not a missing
plan.

A refusal travels the whole way: the lifecycle raises it, the command
executor recognises it and translates it, the worker writes the command
down as **carried out, action refused**, and the worker hands the
refusal back to the caller **as it came**.  The route reuses the status
and the detail it was given — it does not make a new status out of the
old one, and it does not let a refusal fall through to the 500 that is
reserved for a fault of the scheduler's own.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import tempfile
import threading
import time
from collections.abc import Mapping
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import (
    Any,
    Dict,
    FrozenSet,
    Iterator,
    List,
    Literal,
    NamedTuple,
    Optional,
    Tuple,
)

from fastapi import APIRouter, Body, HTTPException, Request
from fastapi.responses import JSONResponse
from filelock import FileLock, Timeout
from pydantic import BaseModel, Field

from config_paths import resolve_plans_dir, resolve_state_db_path

# The failure review's announcement record.  A plan that failed at the
# end was announced as a decision, and the announcement left a sidecar
# behind: the sidecar says **what** was announced, the decision store
# says **whether it is still waiting**.  The sidecar is read through
# the module that wrote it, so the row the panel draws and the record
# the announcement left behind cannot tell two different stories.
from failure_review import (
    FAILURE_REVIEW_FILENAME,
    FAILURE_REVIEW_SOURCE,
    RETIRED_FAILURE_REVIEW_NOTE,
    REVIEW_FOREIGN,
    REVIEW_MISSING,
    REVIEW_SETTLED,
    REVIEW_STALE,
    build_question,
    failure_review_phases,
    failure_review_stale_plans,
    failure_review_state,
    read_review,
    retire_failure_review,
)
from file_lock_protocol import locks_dir_for_plan

# The human-in-the-loop service — the **module** is imported rather than
# the function, so the attribute is looked up when the queue is read:
# a service that is replaced is seen here, and a service that raises is
# a source that answers empty rather than an endpoint that answers
# nothing.
from hitl import service as _hitl_service
from hitl.store import HitlStore
from plan_scheduler.commands import (
    APPLIED,
    BLOCKED_BY_CAPACITY,
    CONFLICT,
    NOT_FOUND,
    STARTED,
    CommandRejected,
)
from plan_scheduler.capacity import CAPACITY_OVERRIDE_KEY
from plan_scheduler.engine import FAILED, PENDING_ANSWER
from plan_scheduler.review_queue import build_review_queue
from plan_scheduler.snapshot import (
    FRAMEWORK_FIXES_KEY,
    KIND_ALL,
    KIND_FRAMEWORK_FIX,
    KIND_PLANS,
    build,
    postprocess_summary,
)

# The finishing stage's waiting lifecycle.  The registry is the one
# thing that may move a deadline, append an audit entry or give up on
# a wait, and the progress module is the one thing that may write the
# record it keeps.  Both are imported here rather than reached
# through the orchestrator, because an endpoint that changes a wait
# must not go through the stage that *asks* the question.
from postprocess.progress import (
    PROGRESS_FILENAME,
    ProgressError,
    load_progress,
    progress_path,
)
from postprocess.waits import (
    PENDING,
    POSTPROCESS_APPROVAL_SOURCE,
    WAIT_TYPES,
    WaitConflict,
    WaitError,
    WaitRegistry,
)

# The requirement book — the only input the finishing stage judges
# against.  The loader is imported here so that an edit made through
# the panel is judged by the very rules the stage itself applies: a
# book the stage would refuse must not be written back.
from postprocess.spec import SPEC_FILENAME, Spec, SpecError, freeze, load_spec

# The single control point for "is this plan still in play?".  The detail
# endpoint answers with **which contract** the plan's progress is drawn
# under — live while the plan is in play, history once it is not, none
# when there is no plan to speak of — and that answer comes from the
# module that owns the rule.  A second table of the phases here would be
# exactly the drift that module exists to end.
#
# The **module** is imported rather than the function: the attribute is
# looked up when the contract is computed, so a rule that is replaced is
# seen here.
import plan_visibility
from plan_visibility import FINISHED_PHASE, PlanFacts

# The scheduler page's memory of finished work.  The module owns the
# record — the operator's clear — and both this route and the facts
# reader go through it, so the card the page draws and the record the
# clear left behind cannot tell two different stories.
import scheduler_finished

# Late binding into the application module: ``server`` owns the shared
# helpers (notably ``_plan_dir``, the one place a request-supplied plan id
# is allowed to become a path).  The suite monkeypatches them as
# ``server.<name>``.  See ``routes/plan_lifecycle.py`` for the rule.
import server as _server

# Late binding into the plans module: the phase **labels** live in one
# place — ``plan_state.PHASE_LABELS`` — and ``routes.plans._phase_label``
# is the one function that reads it, so the same phase cannot be
# labelled two ways in two endpoints.  The **module** is imported rather
# than the function: the attribute is looked up when the label is
# computed, so a helper that is replaced is seen here.
from routes import plans as _routes_plans

# Late binding into the notifications package: the **progress wording**
# lives in the card's own builder (``notifications.cards``), and the
# plan-detail endpoint hands that wording on rather than growing a
# second phrasing of it.  The **module** is imported rather than the
# function: the attribute is looked up when the lines are built, so a
# builder that is replaced is seen here.
from notifications import cards as _cards

# The state machine's own exceptions.  They are imported here rather than
# from the lifecycle facade because the facade re-exports only one of
# them, and this module needs to tell "there is no such plan" from "the
# row changed under the command".
from state_machine.repositories.routing_repository import (
    ConflictError,
    PlanNotFoundError,
)

logger = logging.getLogger(__name__)

router = APIRouter()


#: The status each outcome of the command vocabulary is answered with.
#:
#: The mapping is closed on purpose: an outcome that is not in it is a
#: word the route has no answer for, and a route that invented an answer
#: for it would be a second vocabulary.
_STATUS_BY_OUTCOME = {
    APPLIED: 200,
    STARTED: 200,
    BLOCKED_BY_CAPACITY: 200,
    PENDING_ANSWER: 202,
    NOT_FOUND: 404,
    CONFLICT: 409,
    FAILED: 500,
}

#: The four actions, as one set.
#:
#: The command vocabulary is **closed**: the four endpoints above are the
#: four ways to act on a plan, and there is no fifth.  The set is
#: written down here because the refusal route below has to recognise
#: the vocabulary to refuse what is outside it — and a refusal that
#: listed the words in prose would be a second place to keep in step
#: with the four routes.
_ACTIONS: FrozenSet[str] = frozenset({"promote", "pause", "resume", "start"})


def _empty_snapshot() -> Dict[str, Any]:
    """The idle scheduler's read model.

    Assembled by the production builder out of an empty state, so the
    idle document has the very same twelve keys as a busy one — a
    caller does not have to branch on "is there anything to show"
    before it can read the answer.  The ``plans`` are an empty list and
    the ``fleet`` an empty block: there is no reading to hand on, and
    the shape of the document does not depend on whether the scheduler
    was running.
    """
    return build({})


#: The three lists of the read model whose rows carry a phase.
#:
#: The parked plans are in it too: a plan parked for quota holds no
#: slot and is in no line, so the panel would not see it at all unless
#: the read model named it.  Its row carries a phase, so it carries
#: the label of that phase like every other row does.
_ROW_LISTS = ("queue", "running", "parked")


#: The phase a plan is in while one of its commands is still in flight.
#:
#: The command log knows what was **asked for**, not what phase a plan
#: is in — so the stopping row the panel draws would carry no phase at
#: all, and a row the panel cannot place is a row it cannot draw.  The
#: phase is therefore worked out from the action, and it is worked out
#: from the commands' own behaviour:
#:
#: * ``pause`` stops the plan: the executor's own words are that the
#:   plan "ends up in ``stopped``", and a stopped plan is the one that
#:   can be resumed;
#: * ``resume`` puts the plan back at the head of the queue — it comes
#:   back *waiting for a slot*, which is the ``queued`` phase;
#: * ``promote`` moves the plan up the line and nothing else, and
#:   ``start`` makes it the next one to run: both leave the plan
#:   waiting for its turn, which is ``queued`` as well.
#:
#: The words are the routing layer's own — they are in ``plan_state``'s
#: vocabulary — and this table is not a second vocabulary: it only says
#: which of those words a given action leads to.
_STOPPING_PHASE_BY_ACTION = {
    "pause": "stopped",
    "resume": "queued",
    "promote": "queued",
    "start": "queued",
}

#: The phase a stopping row carries when its action is not one of the
#: four — a command the route does not know.  The list is the
#: operator's view of the plans that are stopping, so the answer is the
#: phase a stopping plan comes to rest in.
_DEFAULT_STOPPING_PHASE = "stopped"


def _phase_label_for(phase: Any) -> str:
    """Return the label of ``phase`` — the empty string when it has none.

    The label is worked out by ``routes.plans._phase_label``: the one
    function that reads the one table (``plan_state.PHASE_LABELS``), so
    the same phase cannot be labelled two ways in two endpoints.  The
    **module** is what is imported — the function is looked up when the
    label is computed, not bound when this module is imported.

    A row that carries no phase has no label: the answer is the empty
    string, not a missing key and not an exception — a state written
    before the phase existed is a normal thing to read.
    """
    if not phase:
        return ""
    return str(_routes_plans._phase_label(phase))


def _labeled_row(row: Any) -> Any:
    """Return ``row`` with the label of its phase beside the phase.

    A row that is not a document is handed back as it was: the read
    model's rows are documents, and a row that is not one is the
    engine's business, not this module's.
    """
    if not isinstance(row, Mapping):
        return row

    labeled = dict(row)
    labeled["phase_label"] = _phase_label_for(row.get("phase"))
    return labeled


def _stopping_row(row: Any) -> Any:
    """Return a stopping row with the phase the plan is in.

    The read model's stopping rows name the plan, the action, the
    moment the command was taken and how long ago that was.  They carry
    no phase: the command log does not know one, and the route works it
    out from the action instead (see
    :data:`_STOPPING_PHASE_BY_ACTION`).

    A row that already carries a phase keeps it: the phase is the
    routing layer's word, and a caller that knows the plan's real phase
    knows more than this table does.

    A row that is not a document is handed back as it was: the read
    model's rows are documents, and a row that is not one is the
    engine's business, not this module's.
    """
    if not isinstance(row, Mapping):
        return row

    labeled = dict(row)
    if not labeled.get("phase"):
        action = str(labeled.get("action") or "")
        labeled["phase"] = _STOPPING_PHASE_BY_ACTION.get(
            action, _DEFAULT_STOPPING_PHASE
        )
    return labeled


def _with_phase_labels(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Return the read model with a ``phase_label`` on every row.

    The phase itself is passed on exactly as it was read — the label is
    a **supplement** to the phase name, never a replacement for it (see
    ``routes.plans._phase_label``).

    Only the four lists change.  The capacity, the queue length, the
    over-capacity flag and the generation stamp are the read model's
    own, and they are handed back untouched.

    The **stopping** list is the fourth one, and it is handled apart:
    its rows are the command log's, not the line's, so their phase is
    worked out from the command rather than read off the plan — see
    :func:`_stopping_row`.
    """
    labeled = dict(payload)

    for name in _ROW_LISTS:
        rows = payload.get(name)
        if not isinstance(rows, (list, tuple)):
            continue
        labeled[name] = [_labeled_row(row) for row in rows]

    stopping = payload.get("stopping")
    if isinstance(stopping, (list, tuple)):
        labeled["stopping"] = [_stopping_row(row) for row in stopping]

    return labeled


def _apply_kind(document: Dict[str, Any], kind: str) -> Dict[str, Any]:
    """Answer one partition of the read model.

    ``plans`` — the ordinary partition, and an empty framework-fix
    partition.  ``framework_fix`` — the framework-fix partition, and an
    empty ordinary one.  ``all`` — both, which is what the panel that
    draws one screen for everything asks for.

    The capacity block is the scheduler's own fact and stays in every
    answer: a repair plan holds a slot like any other plan, and the
    operator looking at the repair column still has to know how much of
    the scheduler is in use.

    The ordinary partition is the queue, the running line, the parked
    plans, the cards and the waits: a repair plan is in the lane's
    column or in the ordinary one, never in both.
    """
    answer = dict(document)

    if kind == KIND_PLANS:
        answer[FRAMEWORK_FIXES_KEY] = []
        return answer

    if kind == KIND_FRAMEWORK_FIX:
        for name in _ROW_LISTS + ("waiting", "plans"):
            answer[name] = []
        answer["queue_length"] = 0
        return answer

    return answer


# ---------------------------------------------------------------------------
# The read model's cache
# ---------------------------------------------------------------------------
#
# The panel polls this endpoint every five seconds, and every poll used
# to rebuild the whole read model from scratch: the engine's snapshot
# walks the plan table, reads every live plan's verification progress (a
# SQLite connection and a ``migrate()`` each), parses the process ledger
# and globs the refiner's log directory.  On 2026-12-18 one snapshot took
# longer than the poll period, so the polls piled up: 37 worker threads
# were inside ``get_scheduler_state`` at the same moment, each computing
# **the same** document, and the 40-token thread pool they all wanted was
# full — so ``/health`` could not be answered either, and the process
# looked dead for an hour and three quarters.
#
# Two things are wrong with that, and the cache below answers both.
#
# **The same question was answered over and over.**  The read model is a
# function of the state, and the state does not change between two polls
# five seconds apart.  So the document is kept for
# :data:`SCHEDULER_STATE_CACHE_TTL_SECONDS` seconds and handed out again.
# Five seconds is the panel's own poll period (``SCHEDULER_POLL_MS`` in
# ``frontend/app.js``): a document that is at most one poll period old is
# a document the panel could not have told apart from a fresh one,
# because the page cannot draw a document it has not been sent.
#
# **The same question was answered over and over *at the same moment*.**
# When the cached document has gone stale, exactly one request rebuilds
# it and the others are handed the **old** document without waiting for
# the new one — a stale-while-revalidate answer.  A request that arrives
# while the rebuild is running waits for it only when there is **nothing
# to hand out** (the cold start), and it is then handed the document that
# rebuild produced rather than starting a second one.
#
# **How fresh a document is, is decided by the clock alone.**  A cached
# entry also carries the fingerprint of the state it was built from, and
# that fingerprint used to decide whether the document was handed out at
# all: a document whose fingerprint had moved on was thrown away, and
# the request that found it rebuilt the read model **in its own thread**
# before it could answer.  That was the wrong question.  The state
# database is one for the whole installation and it moves every second
# while a verification round is running — so the fingerprint moved for
# **every** plan, and every poll of every tab rebuilt the read model
# synchronously.  On 2026-12-26, six tabs polling every five seconds
# were six rebuilds at once, each holding a token of the 40-token thread
# pool, and the plan's status, the plan's detail and even ``/health``
# queued behind them: the detail page took tens of seconds to open.
#
# The write-after-read guarantee does **not** need the fingerprint.  Every
# write path calls :func:`invalidate_scheduler_state_cache`, which empties
# the cache and bumps its generation — so the read that follows a write
# finds **no** entry, takes the cold path, and is answered by a rebuild
# that reads the state *after* the write.  The write is visible in the
# very next read because the cache was dropped, not because a fingerprint
# moved.
#
# What the cache does **not** do: it does not change what the endpoint
# answers.  The document is the same document, with the same keys and
# the same values, and it is computed by the same code
# (:func:`_compute_scheduler_state`).


#: How long a cached read model stays fresh, in seconds.
#:
#: Five seconds — the panel's own poll period.  The page redraws itself
#: every five seconds, so a document that is at most five seconds old is
#: one the panel would have drawn anyway: the page cannot show a document
#: it was not sent.
SCHEDULER_STATE_CACHE_TTL_SECONDS: float = 5.0


#: How long a request waits for the rebuild that is already running.
#:
#: Only the **cold start** waits — a request that arrives when there is
#: no document to hand out waits for the one rebuild in flight.  The
#: bound is a safety net, not a policy: a rebuild that runs longer than
#: this is taken over by the waiting request rather than left to hang.
SCHEDULER_STATE_REBUILD_WAIT_SECONDS: float = 30.0


#: How long a rebuild may take before it is worth a warning.
#:
#: A rebuild that takes a second is already slow enough for the panel
#: to feel it, and the number is what says so on a machine that is
#: under load.  The rebuild is logged at info level below it.
SCHEDULER_STATE_REBUILD_WARN_SECONDS: float = 1.0


def _now() -> float:
    """The clock the cache reads.

    A function of its own, so that the age of a cached document is a
    fact about one place — and so that a test can move the clock
    without waiting for it.
    """
    return time.monotonic()


class _SchedulerStateCacheEntry:
    """One cached read model: the document, when it was made, and whose it is.

    The application and the engine are kept **by identity**, not by their
    addresses alone: an address can be handed to a new object once the
    old one is gone, and a document that belonged to a dead engine must
    never be served to the engine that replaced it.

    The **fingerprint** is the state the document was built from.  It is
    read *after* the document was built, so it is the state the document
    describes.  It is a **record** and not a gate: it does not decide
    whether the document is handed out (see
    :func:`_scheduler_state_document`), because the fingerprint of the
    state database moves every second while a verification round runs.
    """

    __slots__ = ("app", "document", "engine", "fingerprint", "stamp")

    def __init__(
        self,
        stamp: float,
        document: Dict[str, Any],
        app: Any,
        engine: Any,
        fingerprint: Tuple[Any, ...],
    ) -> None:
        self.stamp = stamp
        self.document = document
        self.app = app
        self.engine = engine
        self.fingerprint = fingerprint

    def belongs_to(self, app: Any, engine: Any) -> bool:
        """Whether this document was made for *app* and *engine*."""
        return self.app is app and self.engine is engine


#: The cache's own lock.  It is held for the bookkeeping only — never
#: while the read model is being computed, which takes seconds.
_SCHEDULER_STATE_CACHE_LOCK = threading.Lock()

#: The cached read models, by ``(app, engine, kind)``.
_SCHEDULER_STATE_CACHE: Dict[Tuple[int, int, str], _SchedulerStateCacheEntry] = {}

#: The rebuilds that are running, by the same key.  The value is the
#: record of the rebuild: what a waiting request waits on, and which
#: state the rebuild was made from.
_SCHEDULER_STATE_REBUILD: Dict[Tuple[int, int, str], "_SchedulerStateRebuild"] = {}

#: Bumped by every invalidation.  A rebuild that was started before the
#: bump must not write its result into the cache afterwards: the cache
#: was emptied on purpose, and a document that arrives late would undo
#: that.
_SCHEDULER_STATE_CACHE_GENERATION = 0


class _SchedulerStateRebuild:
    """One rebuild of the read model: the mark it leaves, and what it saw.

    ``event`` is what a waiting request waits on.  ``generation`` and
    ``fingerprint`` say **which state** the rebuild was made from: a
    request that finds a different state must not take the result of a
    rebuild made from the old one, because that result describes a
    state that is not there any more.

    ``background`` says whether the rebuild runs in a thread of its own
    or in the request that asked for it.
    """

    __slots__ = ("event", "generation", "fingerprint", "background")

    def __init__(
        self,
        generation: int,
        fingerprint: Tuple[Any, ...],
        background: bool = False,
    ) -> None:
        self.event = threading.Event()
        self.generation = generation
        self.fingerprint = fingerprint
        self.background = background


def invalidate_scheduler_state_cache() -> None:
    """Forget every cached read model.

    The write paths call this the moment they know the read model is
    stale — a plan that was promoted, a phase that moved, a decision that
    was answered — so that the next ``GET /api/scheduler/state`` request
    reads the state again instead of handing out the document that was
    made before the write.

    It is also the **test isolation** entry point: a test that puts an
    engine on the application wants the next request to build its own
    read model, not the one the previous test left behind.
    """
    global _SCHEDULER_STATE_CACHE_GENERATION

    with _SCHEDULER_STATE_CACHE_LOCK:
        _SCHEDULER_STATE_CACHE_GENERATION += 1
        _SCHEDULER_STATE_CACHE.clear()


#: The name the test suites reach for.  Same function, same effect: the
#: cached read models are dropped and the next request rebuilds.
reset_scheduler_state_cache = invalidate_scheduler_state_cache


#: The size of a write-ahead log's **header** — the 32 bytes SQLite
#: writes before the first frame.  A log that is no bigger than this
#: carries no frames, and so carries no pending write.
_WAL_HEADER_BYTES = 32


def _state_fingerprint() -> Tuple[Any, ...]:
    """A cheap fingerprint of the state database.

    The read model is a function of the state, and the state lives in the
    **state database**: a plan's phase, its task rows, the open
    decisions, the scheduler's own queue and slots.  So the database is
    fingerprinted, and the fingerprint is **recorded** in the cache
    entry — it says which state the document on hand was built from.

    It is a record and **not** a gate any more: a document is handed out
    on the strength of its **age** alone (see
    :func:`_scheduler_state_document`).  The database is one for the
    whole installation, and it is written to every second while a
    verification round runs — so a fingerprint that gated the cache
    would have rebuilt the read model on every poll of every tab.

    Two numbers per file: when it was last written, and how big it is.
    The database is in WAL mode, so a commit lands in the ``-wal`` file
    and **not** in the database file itself — both are read, and the
    pair changes on every commit.

    The **write-ahead log** is the file that carries the writes, and it
    comes and goes: SQLite deletes it when the last connection closes
    and it has nothing left to checkpoint.  So a log that is missing, or
    that carries no frames, is read as the same thing — *no pending
    writes* — and the two are told apart from a log that does carry
    frames.  Without that, a request that arrived while an empty log
    happened to exist would look like a state that had changed.

    It is a fingerprint and not a version: two commits in the same
    nanosecond would look like one.  A commit appends at least one frame
    to the log, so the size changes as well, and it is the pair that the
    key carries.

    What it does **not** cover: the files the plans own (a failure
    review's sidecar, a requirement book, a terminal report) and the
    per-plan verification progress.  Those are bounded by the TTL and by
    the write paths that drop the cached document.
    """
    try:
        path = resolve_state_db_path()
    except Exception:  # noqa: BLE001 — a path that cannot be resolved cannot change
        return ()
    marks: List[Any] = []
    try:
        status = path.stat()
        marks.append((status.st_mtime_ns, status.st_size))
    except OSError:
        marks.append((0, 0))
    try:
        status = Path(str(path) + "-wal").stat()
        if status.st_size > _WAL_HEADER_BYTES:
            marks.append((status.st_mtime_ns, status.st_size))
        else:
            # A log with no frames carries no pending write: it is the
            # same thing as no log at all.
            marks.append((0, 0))
    except OSError:
        marks.append((0, 0))
    return tuple(marks)


def _scheduler_state_cache_key(
    app: Any, engine: Any, kind: str
) -> Tuple[int, int, str]:
    """The key one read model is cached under.

    The **partition** is part of it — ``all``, ``plans`` and
    ``framework_fix`` are three different documents — and so are the
    application and the engine: two applications, or two engines, must
    never be handed each other's read model.

    The **state** is not part of the key: the key is the *question* — the
    read model of this application and this engine, in this partition —
    and the state the document was built from is recorded in the entry.
    A document that is replaced keeps the key it replaces.
    """
    return (id(app), id(engine), kind)


def _prune_other_engines(
    app_id: int, engine_id: int, kind: str
) -> None:
    """Drop the read models of the engines this application no longer has.

    An application binds one engine at a time, and a test binds a new one
    for every case.  Without this, every engine a test ever installed
    would keep its last read model — and its document — in the cache for
    the life of the process.

    Only the **documents** are dropped.  A rebuild that is running is
    left alone: it is the one request that is already computing the
    answer the next request is waiting for.
    """
    stale = [
        key
        for key in _SCHEDULER_STATE_CACHE
        if key[0] == app_id and key[2] == kind and key[1] != engine_id
    ]
    for key in stale:
        _SCHEDULER_STATE_CACHE.pop(key, None)


def _scheduler_state_document(request: Request, kind: str) -> Dict[str, Any]:
    """The read model: the cached one when it is fresh, a new one when it is not.

    The answers this gives:

    * **fresh** — the cached document is handed out, and nothing is read;
    * **stale** — the cached document is handed out **at once**, and one
      background thread rebuilds it;
    * **cold** — there is no document to hand out, so this request waits
      for the rebuild that is already running and is handed **its**
      result.

    **How fresh the document on hand is, is decided by the clock alone.**
    The cached entry also carries the fingerprint of the state it was
    built from, and that fingerprint does **not** decide whether the
    document is handed out.  It used to, and that was the wrong
    question: the fingerprint of the state database moves every second
    while a verification round is running — the round writes to the
    database, and the database is one for the whole installation, so it
    moves for **every** plan, not only for the one being verified.  A
    cache that dropped its entry whenever the fingerprint moved turned
    every poll into a rebuild, and the request that found the moved
    fingerprint rebuilt the read model **in its own thread**, before it
    could answer.  On 2026-12-26, six tabs polling every five seconds
    were six rebuilds at once, each holding a token of the 40-token
    thread pool: the plan's status, the plan's detail and even
    ``/health`` queued behind them, and the detail page took tens of
    seconds to open.

    **The write-after-read guarantee does not need the fingerprint.**
    Every write path calls :func:`invalidate_scheduler_state_cache`,
    which empties the cache and bumps its generation — so the read that
    follows a write finds **no** entry, takes the cold path, and is
    answered by a rebuild that reads the state *after* the write.  The
    write is visible in the very next read because the cache was
    dropped, not because a fingerprint moved.

    A request that finds a rebuild of an **older generation** running
    does not wait for it: that rebuild was started before an
    invalidation, its document describes the state before the
    invalidation, and the cache was emptied on purpose.  Such a request
    is the leader itself and rebuilds.

    Every caller is handed its **own copy** of the document: the cached
    one is shared by every concurrent request, and a document that one
    request changed would change for all of them.
    """
    app = request.app
    engine = getattr(app.state, "scheduler_engine", None)
    key = _scheduler_state_cache_key(app, engine, kind)

    while True:
        with _SCHEDULER_STATE_CACHE_LOCK:
            entry = _SCHEDULER_STATE_CACHE.get(key)
            if entry is not None and not entry.belongs_to(app, engine):
                entry = None
            if entry is not None:
                age = _now() - entry.stamp
                if age <= SCHEDULER_STATE_CACHE_TTL_SECONDS:
                    return copy.deepcopy(entry.document)
                # The document has gone stale: the old document goes out
                # **now**, and one background thread rebuilds it.  The
                # request does not wait for the rebuild, and it does
                # not hold a token of the thread pool while it waits —
                # the panel polls every five seconds, and a rebuild
                # that takes longer than that would otherwise pile up
                # requests that are all waiting for the same answer.
                #
                # The fingerprint of the state is **not** consulted
                # here: it moves every second while a verification
                # round runs, and a request that rebuilt on every move
                # was the pileup of 2026-12-26 all over again.
                if _SCHEDULER_STATE_REBUILD.get(key) is None:
                    _start_background_rebuild(request, app, engine, kind, key)
                return copy.deepcopy(entry.document)

            rebuild = _SCHEDULER_STATE_REBUILD.get(key)
            if (
                rebuild is not None
                and rebuild.generation == _SCHEDULER_STATE_CACHE_GENERATION
            ):
                # Nothing to hand out, and a rebuild of **this**
                # generation is running: wait for it and take its result.
                waiting = True
            else:
                # This request is the one that rebuilds.  A rebuild left
                # over from before an invalidation is **not** waited
                # for: its document describes the state before the
                # invalidation, and the cache was emptied on purpose.
                waiting = False
                rebuild = _SchedulerStateRebuild(
                    _SCHEDULER_STATE_CACHE_GENERATION, _state_fingerprint()
                )
                _SCHEDULER_STATE_REBUILD[key] = rebuild

        if waiting:
            rebuild.event.wait(timeout=SCHEDULER_STATE_REBUILD_WAIT_SECONDS)
            with _SCHEDULER_STATE_CACHE_LOCK:
                if _SCHEDULER_STATE_REBUILD.get(key) is rebuild:
                    # The rebuild is still running and it has taken
                    # longer than the bound: take it over rather than
                    # wait for it for ever.
                    _SCHEDULER_STATE_REBUILD.pop(key, None)
                    rebuild = _SchedulerStateRebuild(
                        _SCHEDULER_STATE_CACHE_GENERATION,
                        _state_fingerprint(),
                    )
                    _SCHEDULER_STATE_REBUILD[key] = rebuild
                    waiting = False
                else:
                    continue

        document = None
        built = False
        started = time.monotonic()
        try:
            document = _compute_scheduler_state(request, kind)
            built = True
        finally:
            # The rebuild's own mark is cleared **here**, whether the
            # read model was built or not: a mark that outlives a failed
            # rebuild would make every later request wait for a rebuild
            # that is not running.
            _store_scheduler_state_document(
                key, rebuild, document, app, engine, built
            )
            rebuild.event.set()
            _log_rebuild_duration("scheduler state", started, built)

        return copy.deepcopy(document)


def _store_scheduler_state_document(
    key: Tuple[int, int, str],
    rebuild: "_SchedulerStateRebuild",
    document: Optional[Dict[str, Any]],
    app: Any,
    engine: Any,
    built: bool,
) -> None:
    """Put a rebuilt read model into the cache — if it is still the one wanted.

    Three things have to hold for the document to be cached, and each of
    them says the same thing: the document must describe the state the
    next reader will ask about.

    * the rebuild must still be **the** rebuild for this key — a newer
      one has taken over, and its document is the newer one;
    * the **generation** must not have moved — the cache was emptied on
      purpose, and a document that arrives late would undo that;
    * the **engine** must still be the application's own — a rebuild
      that finished after the engine was replaced would otherwise evict
      the document the *new* engine made.
    """
    with _SCHEDULER_STATE_CACHE_LOCK:
        if _SCHEDULER_STATE_REBUILD.get(key) is not rebuild:
            return
        _SCHEDULER_STATE_REBUILD.pop(key, None)
        if (
            built
            and document is not None
            and rebuild.generation == _SCHEDULER_STATE_CACHE_GENERATION
            and getattr(app.state, "scheduler_engine", None) is engine
        ):
            _SCHEDULER_STATE_CACHE[key] = _SchedulerStateCacheEntry(
                _now(), document, app, engine, _state_fingerprint(),
            )
            _prune_other_engines(key[0], key[1], kind=key[2])


def _log_rebuild_duration(
    what: str, started: float, built: bool
) -> None:
    """Say how long a rebuild took, and how loudly it failed."""
    elapsed = time.monotonic() - started
    if not built:
        logger.warning(
            "[scheduler] the %s read model could not be rebuilt", what
        )
        return
    if elapsed >= SCHEDULER_STATE_REBUILD_WARN_SECONDS:
        logger.warning(
            "[scheduler] the %s read model took %.1fs to rebuild", what, elapsed
        )
    else:
        logger.info(
            "[scheduler] the %s read model was rebuilt in %.3fs", what, elapsed
        )


def _start_background_rebuild(
    request: Request,
    app: Any,
    engine: Any,
    kind: str,
    key: Tuple[int, int, str],
) -> None:
    """Rebuild the read model in a thread of its own.

    The thread is **not** an anyio worker: the request that found the
    document stale must not wait for the rebuild, and it must not hold
    a token of the thread pool while it waits either.  The thread is a
    daemon, so it is never the reason the process stays alive.

    Only one rebuild runs per key: the mark in
    :data:`_SCHEDULER_STATE_REBUILD` is taken before the thread starts,
    so a second stale request finds the rebuild and does not start
    another one.
    """
    rebuild = _SchedulerStateRebuild(
        _SCHEDULER_STATE_CACHE_GENERATION,
        _state_fingerprint(),
        background=True,
    )
    _SCHEDULER_STATE_REBUILD[key] = rebuild
    thread = threading.Thread(
        target=_background_rebuild,
        args=(request, app, engine, kind, key, rebuild),
        name="scheduler-state-rebuild",
        daemon=True,
    )
    thread.start()


def _background_rebuild(
    request: Request,
    app: Any,
    engine: Any,
    kind: str,
    key: Tuple[int, int, str],
    rebuild: "_SchedulerStateRebuild",
) -> None:
    """The background rebuild: build the read model and put it in the cache.

    A rebuild that fails leaves the cached document alone: the panel
    keeps drawing the document it has, and the next request tries again.
    """
    document = None
    built = False
    started = time.monotonic()
    try:
        document = _compute_scheduler_state(request, kind)
        built = True
    except Exception:  # noqa: BLE001 — a failed rebuild must not kill the thread
        logger.exception(
            "[scheduler] the background rebuild of the read model failed"
        )
    finally:
        _store_scheduler_state_document(
            key, rebuild, document, app, engine, built
        )
        rebuild.event.set()
        _log_rebuild_duration("background scheduler state", started, built)


def _compute_scheduler_state(request: Request, kind: str) -> Dict[str, Any]:
    """Build the read model: the engine's snapshot, the review queue, the finishing plans.

    This is the whole of what ``GET /api/scheduler/state`` answers, and it
    is the expensive part: the engine's snapshot walks the plan table and
    reads every live plan's progress, and the two sections that ride on
    it read the decision store and the routing table.
    """
    hitl_rows = _read_open_decisions()
    failure_reviews = _failure_review_context(hitl_rows)
    document = _scheduler_read_model(request, kind, failure_reviews)
    # The **same** selection both panels use: the queue and the waiting
    # rows are two views of one question, so they are handed one answer.
    document["review_queue"] = _review_queue(
        hitl_rows, failure_reviews.phases, failure_reviews.selection,
    )
    # The finishing plans ride on this document rather than on a route
    # of their own: a second aggregate read would be a second answer
    # to the same question, and the panel would have two documents
    # that could drift apart.
    document["finishing_plans"] = _finishing_plans(request)
    return document


# The description below is the **published** HTTP contract: FastAPI puts
# the handler's docstring into the OpenAPI document, and
# ``tests/api/test_openapi_unchanged.py`` compares that document against a
# committed snapshot and fingerprint.  Rewording it is a change to the
# contract, and it has to be done together with that baseline — not here.
#
# 2026-12-18: the answer is **cached** for
# ``SCHEDULER_STATE_CACHE_TTL_SECONDS`` and only one request rebuilds it
# when it has gone stale — see :func:`_scheduler_state_document`.  The
# answer is the same document either way; the cache only decides who has
# to build it.  That is why the reason for the cache lives here and not in
# the docstring below: the docstring is the published contract.
@router.get("/api/scheduler/state")
def get_scheduler_state(
    request: Request,
    kind: Literal["all", "plans", "framework_fix"] = KIND_ALL,
) -> Dict[str, Any]:
    """Answer with the scheduler's read model.

    The engine's own snapshot: the twelve keys, the queue in the
    production order, the numbers the panel shows beside the flags
    that describe them.

    The ``kind`` parameter picks the partition the caller is asking
    for: ``plans`` for the ordinary one, ``framework_fix`` for the
    framework-fix lane's own column, ``all`` for both.  The vocabulary
    is closed — a word outside it is a 422, because a word this route
    cannot answer is a question the caller must be told it asked
    badly, not one it is quietly handed the whole document for.

    A scheduler that is not running answers the empty document rather
    than an error — the endpoint is what the panel polls, and an
    endpoint that fails when there is nothing to report leaves the
    operator with a broken panel and no way to tell an idle scheduler
    from a broken one.
    """
    return _scheduler_state_document(request, kind)


class _FailureReviewContext(NamedTuple):
    """What both panels judge a failure review by — read **once** per request.

    ``announced``
        The announced reviews, as ``(plan_id, review)`` pairs, read from
        the sidecars.
    ``phases``
        The phase of every plan either panel has to judge.
    ``selection``
        The failure-review questions the two panels show: the
        ``(plan_id, decision_id)`` pairs that are still questions, with
        the text and the stamp of each.

    The two panels are two views of **one** question, so they are given
    one set of facts.  Reading the phases twice would let the two
    panels see two different phases of the same plan (the plan moved in
    between), and filtering twice would let the two panels answer two
    different questions about one decision.
    """

    announced: List[Tuple[str, Dict[str, Any]]]
    phases: Dict[str, Optional[str]]
    selection: Dict[Tuple[str, str], Dict[str, str]]


def _failure_review_context(
    hitl_rows: List[Dict[str, Any]],
) -> _FailureReviewContext:
    """The announced failure reviews, the phases and the selection.

    The two panels are two views of one question, so they are given one
    set of facts: the announced reviews (read from the sidecars), the
    phases of every plan either panel has to judge — the plans that
    announced a review, plus the plans of the failure-review decisions
    that are in the queue — and **the selection** the two panels share.

    The phases are read **once** here, so the two panels cannot see two
    different phases of the same plan, and the database is opened once
    per request rather than once per panel.
    """
    announced = _announced_failure_reviews()
    plan_ids = [plan_id for plan_id, _ in announced]
    for row in hitl_rows:
        if str(row.get("kind") or "") != FAILURE_REVIEW_SOURCE:
            continue
        plan_id = str(row.get("plan_id") or "")
        if plan_id:
            plan_ids.append(plan_id)
    phases = failure_review_phases(plan_ids)
    selection = _failure_review_selection(announced, hitl_rows, phases)
    return _FailureReviewContext(
        announced=announced, phases=phases, selection=selection,
    )


def _scheduler_read_model(
    request: Request,
    kind: str = KIND_ALL,
    failure_reviews: Optional[_FailureReviewContext] = None,
) -> Dict[str, Any]:
    """The engine's read model, with the finishing stage's waits in it.

    The engine's snapshot, labelled and merged with the durable waits —
    and nothing else.  The review queue is a key of its own and is
    added by the route that answers (see :func:`get_scheduler_state`).

    The partition the caller asked for is applied here: the route passes
    its ``kind`` down, and the read model answers that partition — the
    ordinary one, the framework-fix lane's own column, or both.
    """
    engine = getattr(request.app.state, "scheduler_engine", None)

    if engine is None:
        return _state_with_waiting(
            _with_phase_labels(_apply_kind(_empty_snapshot(), kind)),
            failure_reviews,
        )

    try:
        snapshot = engine.snapshot()
    except Exception:
        # A snapshot that cannot be read is still "nothing is running"
        # as far as the panel is concerned — and the panel must keep
        # answering.  The failure is logged rather than swallowed.
        logger.exception("the scheduler's snapshot could not be read")
        return _state_with_waiting(
            _with_phase_labels(_apply_kind(_empty_snapshot(), kind)),
            failure_reviews,
        )

    if not isinstance(snapshot, Mapping):
        # An answer that is not a document is not the read model: the
        # panel reads the twelve keys by name, and a document without them
        # leaves it reading keys that are not there.  The idle document
        # is the one answer this route is allowed to give on its own,
        # so the panel keeps polling and keeps getting the read model.
        logger.warning(
            "the scheduler's snapshot is not a document (%s); "
            "answering the idle read model",
            type(snapshot).__name__,
        )
        return _state_with_waiting(
            _with_phase_labels(_apply_kind(_empty_snapshot(), kind)),
            failure_reviews,
        )

    return _state_with_waiting(
        _with_phase_labels(_apply_kind(dict(snapshot), kind)),
        failure_reviews,
    )


# ---------------------------------------------------------------------------
# The finishing plans
# ---------------------------------------------------------------------------
#
# A plan that has a requirement book enters the finishing stage
# (``post_processing``) and leaves it as ``completed`` — or stays in
# ``postprocess_failed`` when a required item did not pass.  Neither
# phase holds a slot and neither is a run: a plan that is being
# finished is in no queue and in no running line, so the two blocks
# above cannot show it, and an operator cannot see that a plan has
# reached the finishing stage at all.
#
# The phase is read from the **routing table** — the same table the
# plans listing reads (``plan_routing.current_phase``) — and not from
# a scan of the plans directory: the phase is the workflow's own
# answer, and it lives in exactly one place.


#: The phases that mean "this plan is being finished".
FINISHING_PHASES = ("post_processing", "postprocess_failed")

# The **label** of those phases is not said here.  It is read from the
# one table — ``plan_state.PHASE_LABELS``, through
# :func:`_phase_label_for` — like every other label this route
# publishes: the phase code says which stage the plan is in, and the
# table says what that stage is called.  A second table here would be a
# second wording of the same two phases, and it would be the one that
# nobody notices drifting when the server's word changes.


def _finishing_rows(request: Request) -> List[Dict[str, Any]]:
    """The routing rows of the plans that are being finished.

    The rows come from the routing table — the one the plans listing
    reads — so the phase in this answer and the phase in the sidebar
    are the same fact and cannot tell two different stories.

    A routing table that cannot be opened is not a failure of the
    panel: the state document answers with no finishing plans and the
    panel shows its empty state.  The panel polls the state endpoint
    every five seconds, so a refusal here would be a refusal five
    times a minute for as long as the operator sat there watching.
    """
    try:
        sm = _server._open_state_machine(request)
    except Exception:  # noqa: BLE001 — the panel must keep answering
        logger.exception("the state machine could not be opened")
        return []
    try:
        if sm is None:
            return []
        # ``data_dir`` is left out on purpose: the archived section of
        # the listing carries no phase at all (an archived plan is not
        # in the state machine), so it can never be a finishing plan,
        # and scanning the plans tree on every poll would be a cost
        # paid for an answer that cannot change the result.
        rows = sm[1].list_all()
    except Exception:  # noqa: BLE001 — the panel must keep answering
        logger.exception("the routing table could not be read")
        return []
    finally:
        _server._close_state_machine(sm)

    return [
        row
        for row in rows
        if str(row.get("current_phase") or "").strip() in FINISHING_PHASES
    ]


def _finishing_waits(plan_id: str) -> List[Dict[str, Any]]:
    """One plan's pending waiting rows.

    The rows are the panel's own rows — the very ones the waiting
    table draws — so the finishing block and the waiting block cannot
    tell two different stories about what a plan is waiting for.

    A plan whose wait records cannot be read is listed with no waits
    rather than not listed at all: the plan **is** being finished, and
    that is the fact this section is here to answer.
    """
    try:
        return plan_waiting_rows(plan_id)
    except Exception:  # noqa: BLE001 — one bad plan must not 500 the page
        logger.warning(
            "the waiting rows of plan %s could not be read", plan_id
        )
        return []


def _finishing_summary(plan_id: str) -> Optional[Dict[str, Any]]:
    """One plan's terminal summary, or ``None`` when it has none.

    A plan that is still being finished has no terminal report yet —
    that is an ordinary state, not an error — and a report that cannot
    be read is a plan whose verdicts were destroyed, which is also not
    a reason to fail the whole answer.
    """
    try:
        return postprocess_summary(plan_id, plans_dir=resolve_plans_dir())
    except Exception:  # noqa: BLE001 — one bad report must not 500 the page
        logger.warning(
            "the terminal report of plan %s could not be read", plan_id
        )
        return None


def _finishing_plans(request: Request) -> List[Dict[str, Any]]:
    """The plans that are being finished, as the read model's rows.

    The finishing stage is a phase of a plan's life, and it is a phase
    the engine's read model does not carry: a plan being finished holds
    no slot and waits for no capacity, so it is in neither the queue
    nor the running list.  These rows are where those plans are named,
    and each of them carries the two things an operator needs about
    it:

    * the **phase** — its code beside the label the server's one table
      gives it (收尾中 or 收尾失败) — so a plan whose finishing stage
      failed is not mistaken for a plan that is still working;
    * the **waiting rows** — the questions the stage is waiting on,
      with the three operations the waiting table offers.

    They are part of the **state document** rather than a route of
    their own: the panel's numbers all come from one read model, and a
    second aggregate read would be a second answer to the same
    question.

    The rows are a **read**: no subprocess is started, no database is
    opened beyond the routing table they are asked about, and nothing
    is written.  A plan that is not being finished is not in them, and
    no finishing plan at all is an empty list rather than an error —
    the panel polls the state endpoint every few seconds, and an
    answer that fails when there is nothing to report leaves the
    operator with a broken panel and no way to tell an idle stage from
    a broken one.
    """
    plans: List[Dict[str, Any]] = []

    for row in _finishing_rows(request):
        plan_id = str(row.get("plan_id") or "").strip()
        phase = str(row.get("current_phase") or "").strip()
        if not plan_id:
            continue
        plans.append(
            {
                "plan_id": plan_id,
                "phase": phase,
                "phase_label": _phase_label_for(phase),
                "postprocess": _finishing_summary(plan_id),
                "waits": _finishing_waits(plan_id),
                "updated_at": str(row.get("updated_at") or ""),
            }
        )

    return plans


# ---------------------------------------------------------------------------
# The plan detail
# ---------------------------------------------------------------------------


#: The answer a plan that is not there is given.
#:
#: The detail endpoint has one refusal of its own, and it says what it
#: is about in the panel's own words: the plan is not there.  The
#: wording is this route's — the plans route's own 404 body carries
#: diagnostics about the instance that answered, and those are about
#: **its** question, not about this one.
_PLAN_NOT_FOUND_DETAIL = "plan not found"


def _stamp_text(value: Any) -> str:
    """The stamp ``value`` carries, as text — ``""`` when it carries none.

    Only a string is a stamp: a number, a ``None`` and a boolean are
    not times, and reading one as a time would produce a duration
    nobody can explain.
    """
    if not isinstance(value, str):
        return ""
    return value.strip()


def _parse_stamp(value: str) -> Optional[datetime]:
    """The moment ``value`` names, in UTC — ``None`` when it names none.

    A **naive** stamp is read as UTC, because that is what the producer
    writes (``datetime.utcnow().isoformat()``): mixing it with a local
    clock does not fail, it silently answers a wrong number — a run of
    ten minutes reads as two hours on a UTC+8 machine, and an operator
    reading that has every reason to conclude the plan is stuck.

    A trailing ``Z`` is spelled out as an offset, so the answer is the
    same on every interpreter this code runs on.
    """
    text = (value or "").strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment


def _detail_running_sec(payload: Any) -> Optional[int]:
    """How long the plan's run has been going, in seconds.

    ``None`` when the run's age is unknown: "the run's age is unknown"
    and "the run's age is zero" are different statements, and only the
    first one is true when the run never started.

    **The number is the plan clock the panel's phase row shows.**
    2026-12-29: the status header said 「2m 4s」 (the execution block's
    own duration) while the phase row beside it said 「已运行 1 小时 19
    分」 — two clocks for one plan on one card, and the operator could
    not tell which one was wrong.  The plan status payload already
    carries the server's plan clock (``progress_view.runtime``: measured
    from the plan's own start, frozen when the plan ends), so this reads
    **that** number: the header and the row are then the same reading,
    not two measurements a moment apart.

    A payload that carries no view keeps the older reading — the
    execution block's own stamps, and the summary's block when the
    first one carries none (the status carries the run's stamps in two
    places, and the one that has them wins).

    A run that has not ended yet is measured against the current time.
    A duration that comes out negative (a stamp from the future, or a
    clock that moved backwards) is clamped to zero: a negative number
    of seconds is not a fact about a run.
    """
    if not isinstance(payload, Mapping):
        return None

    # The payload's own plan clock wins — and it wins **whole**: a view
    # that says the plan never ran answers ``None``, which is a
    # different statement from "it ran for zero seconds".
    view = payload.get("progress_view")
    runtime = view.get("runtime") if isinstance(view, Mapping) else None
    if isinstance(runtime, Mapping):
        elapsed = runtime.get("elapsed_sec")
        if not isinstance(elapsed, int) or isinstance(elapsed, bool):
            return None
        return elapsed if elapsed > 0 else 0

    blocks: List[Mapping] = []
    execution = payload.get("execution")
    if isinstance(execution, Mapping):
        blocks.append(execution)
    summary = payload.get("summary")
    if isinstance(summary, Mapping):
        nested = summary.get("execution")
        if isinstance(nested, Mapping):
            blocks.append(nested)

    started_at = ""
    ended_at = ""
    for block in blocks:
        if not started_at:
            started_at = _stamp_text(block.get("started_at"))
        if not ended_at:
            ended_at = _stamp_text(block.get("ended_at"))

    if not started_at:
        return None

    start = _parse_stamp(started_at)
    if start is None:
        return None

    if ended_at:
        end = _parse_stamp(ended_at)
        if end is None:
            return None
    else:
        end = datetime.now(timezone.utc)

    seconds = int((end - start).total_seconds())
    return seconds if seconds > 0 else 0


#: The title the failure review's section carries in the detail view.
_FAILURE_REVIEW_TITLE = "失败分析"


# ---------------------------------------------------------------------------
# The plan detail's cache
# ---------------------------------------------------------------------------
#
# The detail view is polled every five seconds — the panel redraws the
# expanded card as often as it redraws the list — and every poll used to
# rebuild the whole answer: the plan's status (which reads the routing
# row, the verification progress and the plan's own files) and the card's
# own wording.  On 2026-12-19 that was 7.5 seconds per poll, which is
# longer than the poll period, so the polls piled up.
#
# The cache below keeps the answer for a few seconds.  The rules are the
# ones the read model's cache follows:
#
# * **fresh** — the answer is handed out and nothing is read;
# * **stale** — the answer is handed out **at once** and a thread of its
#   own rebuilds it;
# * **cold** — there is no answer at all, and the request that arrives
#   builds one itself.
#
# **How fresh the answer is, is decided by the clock alone.**  The answer
# also carries the fingerprint of what it was built from, and that
# fingerprint does **not** decide whether the answer is handed out: it
# used to, and that was the wrong question.  The fingerprint covers the
# state database, which is one for the whole installation and is written
# to every second while a verification round runs — so every poll of
# every open card rebuilt the answer **synchronously** (7.5 seconds on
# 2026-12-19), and the rebuilds piled up on the thread pool exactly like
# the read model's did (2026-12-26).
#
# The key carries the plan's **directory** as well as its id: two
# callers may name the same plan id in two different directories (the
# tests do), and they must never be handed each other's answer.

#: How long a plan's detail answer stays fresh, in seconds.
#:
#: Five seconds — the panel's own poll period.  A document that is at
#: most one poll period old is one the panel could not have told apart
#: from a fresh one.
SCHEDULER_PLAN_DETAIL_CACHE_TTL_SECONDS: float = 5.0

#: The cached detail answers, by the plan's id and its directory.
_PLAN_DETAIL_CACHE: Dict[str, Tuple[float, Any, Tuple[Any, ...]]] = {}

#: The rebuilds that are running, by the same key.
_PLAN_DETAIL_REBUILD: Dict[str, threading.Event] = {}

#: The lock that guards the detail cache's bookkeeping.
_PLAN_DETAIL_LOCK = threading.Lock()


def _plan_detail_cache_key(plan_id: str) -> str:
    """The key one plan's detail answer is cached under."""
    try:
        directory = str(_server._plan_dir(plan_id))
    except Exception:  # noqa: BLE001 — a malformed id is refused by the route
        directory = ""
    return "{0}::{1}".format(plan_id, directory)


def _plan_detail_fingerprint(plan_id: str) -> Tuple[Any, ...]:
    """A cheap fingerprint of what the detail answer is made of.

    The **state database** is the state the routing row and the
    verification progress live in, and the **plan's own directory** is
    where its files live — the failure review's sidecar among them.

    It is a **record** of what the answer on hand was built from, and it
    is **not** a gate: the answer is handed out on the strength of its
    **age** alone (see :func:`_scheduler_plan_detail_document`).  The
    state database moves every second while a verification round runs,
    and a fingerprint that gated the cache would have rebuilt the answer
    on every poll.

    What it does **not** cover: the content of a file that is rewritten
    in place (the directory's own timestamp does not move when a file
    inside it is written).  Those are bounded by the TTL.
    """
    marks: List[Any] = list(_state_fingerprint())
    try:
        plan_dir = _server._plan_dir(plan_id)
    except Exception:  # noqa: BLE001 — a malformed id is refused by the route
        return tuple(marks)
    for path in (
        plan_dir,
        plan_dir / FAILURE_REVIEW_FILENAME,
        plan_dir / "tasks.json",
    ):
        try:
            status = path.stat()
            marks.append((status.st_mtime_ns, status.st_size))
        except OSError:
            marks.append((0, 0))
    return tuple(marks)


def invalidate_plan_detail_cache() -> None:
    """Forget every cached detail answer."""
    with _PLAN_DETAIL_LOCK:
        _PLAN_DETAIL_CACHE.clear()


def _background_plan_detail_rebuild(
    plan_id: str,
    key: str,
    event: threading.Event,
) -> None:
    """Rebuild one plan's detail answer in a thread of its own.

    The answer is put in the cache **whatever moved on while it was
    being built**.  It used to be put there only when the fingerprint
    was still the same — and the fingerprint covers the state database,
    which is written to every second while a verification round runs.
    So the rule threw away every answer built during a round: the card
    froze on the answer it had, and every poll started another rebuild
    that was thrown away in turn.  Freshness is the **age** of the
    answer now (see :func:`_scheduler_plan_detail_document`), the same
    way the read model's cache works.

    The rebuild's own mark is cleared **here**, whether the answer was
    built or not: a mark that outlives a failed rebuild would keep every
    later request from starting a new one, and the answer on hand would
    go stale for good.
    """
    document = None
    built = False
    try:
        document = _build_scheduler_plan_detail(plan_id)
        built = True
    except Exception:  # noqa: BLE001 — a failed rebuild keeps the old answer
        logger.exception(
            "[scheduler] the background rebuild of the detail of plan=%s "
            "failed", plan_id,
        )
    finally:
        with _PLAN_DETAIL_LOCK:
            if _PLAN_DETAIL_REBUILD.get(key) is event:
                _PLAN_DETAIL_REBUILD.pop(key, None)
                if built and document is not None:
                    _PLAN_DETAIL_CACHE[key] = (
                        _now(), document, _plan_detail_fingerprint(plan_id),
                    )
        event.set()


def _scheduler_plan_detail_document(plan_id: str) -> Any:
    """The detail answer: the cached one when it is fresh, a new one when not.

    **How fresh the answer is, is decided by the clock alone.**  The
    answer also carries the fingerprint of what it was built from, and
    that fingerprint does **not** decide whether the answer is handed
    out.  It used to, and that was the wrong question: the fingerprint
    covers the state database, which is one for the whole installation
    and is written to every second while a verification round runs.  So
    every poll of every open card found a moved fingerprint and rebuilt
    the answer **in the request itself** — 7.5 seconds on 2026-12-19,
    and a rebuild that outlasts the poll period piles up.

    So the answer is handed out while it is within the TTL, and it is
    rebuilt behind the request once it has gone stale.  A **cold**
    cache — no answer at all, which is the start of the process — is the
    only case that rebuilds in the request itself.
    """
    key = _plan_detail_cache_key(plan_id)
    with _PLAN_DETAIL_LOCK:
        entry = _PLAN_DETAIL_CACHE.get(key)
        if entry is not None:
            stamp, document, entry_fingerprint = entry
            age = _now() - stamp
            if age <= SCHEDULER_PLAN_DETAIL_CACHE_TTL_SECONDS:
                return copy.deepcopy(document)
            # The answer has gone stale: it goes out **now**, and one
            # thread of its own rebuilds it.  The request does not wait,
            # and it does not hold a token of the thread pool while it
            # waits.  The fingerprint of the plan's own state is **not**
            # consulted here: it moves every second while a
            # verification round runs, and rebuilding on every move was
            # the pileup this cache exists to prevent.
            if _PLAN_DETAIL_REBUILD.get(key) is None:
                event = threading.Event()
                _PLAN_DETAIL_REBUILD[key] = event
                thread = threading.Thread(
                    target=_background_plan_detail_rebuild,
                    args=(plan_id, key, event),
                    name="scheduler-detail-rebuild",
                    daemon=True,
                )
                thread.start()
            return copy.deepcopy(document)

    document = _build_scheduler_plan_detail(plan_id)
    with _PLAN_DETAIL_LOCK:
        _PLAN_DETAIL_CACHE[key] = (
            _now(), document, _plan_detail_fingerprint(plan_id),
        )
    return document

#: The four fields the failure review hands on — the same four the
#: read-only failure-review endpoint hands on, so the detail view and
#: that endpoint cannot tell two different stories about one failure.
_FAILURE_REVIEW_FIELDS = ("decision_id", "problem", "suggestion", "created_at")


def _failure_review_payload(plan_id: str) -> Optional[Dict[str, Any]]:
    """The plan's failure review — the announcement's own record.

    A plan that failed at the end was announced as a **decision**, and
    the announcement left a sidecar behind: it says what went wrong and
    what should happen about it.  The sidecar is read through the
    module that wrote it (:func:`failure_review.read_review`), so the
    detail view and the announcement cannot tell two different stories
    about the same failure.

    ``None`` means "there is nothing to show": no sidecar, a sidecar
    that does not parse, one missing a field — or a review that is
    **not a question any more**.  A retired review is settled, so it is
    not asked and not answerable; showing it on the detail page would
    hand the operator a ``decision_id`` they can answer and a question
    about a failure the plan has already left behind.  The judgement is
    the **same** one the two panels make
    (:func:`failure_review.failure_review_state`), so the detail view
    and the panels cannot disagree about one question.

    Nothing here raises — a broken record must not take the whole
    detail down with it.
    """
    try:
        plan_dir = _server._plan_dir(plan_id)
        review = read_review(plan_dir)
    except Exception:  # noqa: BLE001 — a broken record is not a failure.
        logger.warning(
            "the failure review of plan %s could not be read",
            plan_id,
            exc_info=True,
        )
        return None

    if review is None:
        return None

    decision_id = str(review.get("decision_id") or "")
    state = failure_review_state(plan_id, decision_id)
    if state in (
        REVIEW_SETTLED,
        REVIEW_STALE,
        REVIEW_MISSING,
        REVIEW_FOREIGN,
    ):
        # The question is not asked any more (settled), or it is
        # about a state the plan has left (stale), or there is no
        # such question (missing), or it is somebody else's question
        # (foreign).  Either way it must not be handed out as
        # something to answer.
        return None

    # ``read_review`` only answers with a record that carries all four
    # fields, so the reads below cannot fail on a missing key.  A field
    # that is not text is reported as no text at all: the panel draws
    # what is there, and it does not draw a repr.
    payload: Dict[str, Any] = {}
    for field in _FAILURE_REVIEW_FIELDS:
        value = review.get(field)
        payload[field] = value if isinstance(value, str) else ""
    return payload


def _failure_review_section(review: Dict[str, Any]) -> Dict[str, Any]:
    """The failure review as a section of the detail view.

    The section carries the **same paragraph** the announcement wrote —
    the problem and the suggestion, in the announcement's own words.
    There is no second phrasing of it: a panel that showed a different
    sentence would be answering a question nobody asked.
    """
    return {
        "kind": "failure_review",
        "title": _FAILURE_REVIEW_TITLE,
        "problem": review.get("problem", ""),
        "suggestion": review.get("suggestion", ""),
    }


def _detail_contract_facts(
    payload: Mapping[str, Any],
    phase: str,
) -> PlanFacts:
    """The facts the detail page's **contract** is decided from.

    The facts are read out of the answer this route already assembes — the
    status payload's own phase, the verification row's status, and the
    execution section's verdict and stop reason — so the contract cannot
    disagree with the progress it is drawn next to.  A field the answer
    does not carry takes :class:`plan_visibility.PlanFacts`'s own default:
    a fact nobody knows is a fact nobody has a reason to act on.

    The facts are **handed over** as they are.  The control point
    normalises them (a missing verdict is no verdict, and a phase that is
    not a string is not a phase), so this door does not have to.
    """
    execution = payload.get("execution")
    execution = execution if isinstance(execution, Mapping) else {}
    return PlanFacts(
        phase=phase,
        has_verification=bool(payload.get("verification_status")),
        exec_status=str(execution.get("execution_status") or ""),
        stop_reason=str(
            execution.get("stop_reason")
            or execution.get("execution_stop_reason")
            or ""
        ),
        archived_flag=bool(payload.get("archived")),
        has_execution=bool(execution),
    )


# The description below is the **published** HTTP contract: FastAPI puts
# the handler's docstring into the OpenAPI document, and
# ``tests/api/test_openapi_unchanged.py`` compares that document against a
# committed snapshot and fingerprint.  Rewording it is a change to the
# contract, and it has to be done together with that baseline — not here.
#
# 2026-12-19: the answer is **cached** for
# ``SCHEDULER_PLAN_DETAIL_CACHE_TTL_SECONDS`` — the panel polls this
# endpoint every five seconds, and every poll used to rebuild the whole
# answer (7.5 seconds on 2026-12-19), which is longer than the poll
# period itself.  The cache decides who has to build the answer; it does
# not change what the answer says.  That is why the reason for the cache
# lives here and not in the docstring below: the docstring is the
# published contract.
@router.get("/api/scheduler/plan/{plan_id}/detail")
def get_scheduler_plan_detail(plan_id: str) -> Any:
    """Answer with one plan's progress — the card's own wording.

    The scheduler's read model says **which** plans are queued and
    which are running.  When the operator opens one of them, the panel
    asks a second question — "what is this plan doing right now?" — and
    that answer already exists: it is the Feishu progress card's body,
    the same three sections (where the plan is, how the tasks are
    counted, what is running this moment), worded by the same builders.

    So this endpoint grows no second phrasing of it.  It asks the plan's
    status for where the plan is, asks the card's builder
    (``cards.build_progress_lines``) for the wording, and hands both on.
    A panel and a card that read the same lines cannot disagree about
    what a plan is doing.

    It is a **read**, and it reads one thing only: the routing row's
    phase is the same before the call and after it.  A detail endpoint
    that stamped a phase would be a second writer of the plan's state.

    The answer carries the plan's **detail contract** as well:
    ``detail_contract`` is ``live`` while the plan is in play,
    ``history`` once it is not, and ``none`` when there is no plan to
    speak of.  It is the one control point's answer
    (``plan_visibility.detail_contract``), taken over the facts this
    response already carries — so the panel that draws the progress and
    the listing that decides what is in play cannot disagree about the
    same plan.

    Two refusals, and they are told apart:

    * a **malformed** id is a bad request — the shared guard's own 400,
      left alone;
    * a plan that is **not there** is a 404 that says so.

    A refusal of the third kind — this instance may not say whether the
    plan exists — travels on unchanged: it is the plans route's answer
    about **its** data plane, and re-wording it here would replace a
    true statement with a vaguer one.
    """
    # The id is admitted through the shared guard: ``_plan_dir`` is the
    # one place a request-supplied id may become a path, and it refuses
    # a traversal with 400.  That answer is the guard's own and it is
    # left alone — a malformed id is a bad request, not a missing plan.
    _server._plan_dir(plan_id)

    return _scheduler_plan_detail_document(plan_id)


def _build_scheduler_plan_detail(plan_id: str) -> Any:
    """Build one plan's detail answer — the card's own wording.

    The body of the route, with the cache around it.  It is a **read**,
    and it reads one thing only: the routing row's phase is the same
    before the call and after it.  A detail endpoint that stamped a
    phase would be a second writer of the plan's state.
    """
    status = _routes_plans.get_plan_status(plan_id)

    if isinstance(status, JSONResponse):
        # The plans route refused.  A 404 becomes this route's own
        # answer; anything else travels on as it came.
        if status.status_code == 404:
            raise HTTPException(404, _PLAN_NOT_FOUND_DETAIL)
        return status

    payload = dict(status) if isinstance(status, Mapping) else {}

    phase = str(payload.get("current_phase") or payload.get("phase") or "")
    phase_label = _phase_label_for(phase)
    running_sec = _detail_running_sec(payload)

    # The answer carries the card's facts in **both** shapes: the
    # ``lines`` a renderer prints, and the ``sections`` a panel draws
    # (a status header with a colour and an elapsed time, a phase
    # banner, a progress bar, the running tasks).  Both are the card's
    # own builders' output, so the panel and the card cannot disagree
    # about the same plan.
    #
    # The phase's label is passed to the sections' builder **explicitly**
    # (:func:`_phase_label_for`, the shared table's): the builder's own
    # table spells some phases differently, and a response that carried
    # one spelling at the top level and another in the status section
    # would make the panel guess which one to draw.
    #
    # The route's docstring is the published HTTP contract's (the
    # OpenAPI baseline freezes it), so the new keys are described here.
    #
    # The **failure review** is one of them: a plan that failed at the
    # end was announced to a human, and the announcement left a record
    # of what went wrong and what should happen about it.  The detail
    # view shows **that same paragraph** (R5) — the record is read
    # through the module that wrote it, and it is handed on in a
    # section of its own, **first**, because it is the one thing the
    # operator has to act on.  The sections that were there are still
    # there, in the card's own order, below it.
    #
    # The **detail contract** is the other one: the answer says **which
    # contract** the plan's progress is drawn under — ``live`` while the
    # plan is in play, ``history`` once it is not, and ``none`` when there
    # is no plan to speak of.  It is decided by the one control point that
    # owns the rule (``plan_visibility.detail_contract``), over the facts
    # this answer already carries, so the panel and the listing cannot
    # disagree about whether a plan is still in play.  A panel that drew
    # a finished plan as if it were running would be showing a plan that
    # is over as a plan that is not.
    sections = _cards.build_progress_sections(
        payload, running_sec, phase_label,
    )
    failure_review = _failure_review_payload(plan_id)
    if failure_review is not None:
        sections = [_failure_review_section(failure_review), *sections]

    detail_contract = plan_visibility.detail_contract(
        _detail_contract_facts(payload, phase),
    )

    return {
        "plan_id": plan_id,
        "phase": phase,
        "phase_label": phase_label,
        "running_sec": running_sec,
        "sections": sections,
        "lines": _cards.build_progress_lines(payload)["lines"],
        # ``None`` when the plan has no review to show — the key is
        # always there, so a caller never has to guess between "no such
        # key" and "no review for this plan".
        "failure_review": failure_review,
        # The contract the progress above is drawn under: ``live``,
        # ``history`` or ``none``.  The key is always there, and the
        # value comes from the control point that owns the rule.
        "detail_contract": detail_contract,
    }


# ---------------------------------------------------------------------------
# The clear
# ---------------------------------------------------------------------------


def _routing_row(
    request: Request, plan_id: str
) -> Optional[Dict[str, Any]]:
    """Return this plan's routing row, or ``None`` when there is none.

    The row comes from the routing table — the one the plans listing
    reads — so the phase this answer is about and the phase in the
    sidebar are the same fact.

    ``None`` means there is no such plan.  A routing table that cannot
    be opened is a different answer, and it is a **503**: a plan the
    operator cannot clear because the database is down is not a plan
    that does not exist.
    """
    try:
        sm = _server._open_state_machine(request)
    except Exception:  # noqa: BLE001 — the panel must keep answering
        logger.exception("the state machine could not be opened")
        raise HTTPException(503, {"error": "scheduler_unavailable"})
    try:
        if sm is None:
            raise HTTPException(503, {"error": "scheduler_unavailable"})
        return sm[1].find(plan_id)
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001 — the panel must keep answering
        logger.exception(
            "the routing row of the plan %s could not be read", plan_id
        )
        raise HTTPException(503, {"error": "scheduler_unavailable"})
    finally:
        _server._close_state_machine(sm)


@router.post("/api/scheduler/plan/{plan_id}/clear")
def clear_finished_plan(plan_id: str, request: Request) -> JSONResponse:
    """Clear one finished plan from the scheduler page — and nothing else.

    The clear is a **UI dismissal**, and it is the smallest one this
    backend can write.  The plan's phase is not stamped, nothing is
    deleted, and the plan does not leave the sidebar or the plan
    listing: only the scheduler page forgets it.  The plan's own
    history — that it completed, what it produced, when — is still
    exactly where it was.

    The record is a **file** in the plan's own directory, written
    atomically, so it survives a refresh and a restart of the backend.
    There is no restore button and no undo: the clear is one way.

    Only a plan that **finished** may be cleared.  A plan that is
    running, waiting or asking for a decision is the operator's work,
    and clearing it would be a way of losing it — so that is a 409,
    not a quiet success.

    The answers:

    * **200** — the plan is cleared (clearing one that already was is
      the same answer);
    * **404** — there is no such plan;
    * **409** — the plan is not one that finished;
    * **503** — the routing table cannot be read, so the phase cannot
      be known;
    * **500** — the record could not be written, so the plan is still
      on the page.
    """
    # The id is admitted through the shared guard: ``_plan_dir`` is the
    # one place a request-supplied id may become a path, and it refuses
    # a traversal with 400.  That answer is the guard's own and it is
    # left alone — a malformed id is a bad request, not a missing plan.
    _server._plan_dir(plan_id)

    row = _routing_row(request, plan_id)
    if row is None:
        return JSONResponse(
            status_code=404,
            content={
                "error": "not_found",
                "detail": "there is no such plan: {0!r}".format(plan_id),
            },
        )

    phase = str(row.get("current_phase") or "").strip()
    if phase != FINISHED_PHASE:
        return JSONResponse(
            status_code=409,
            content={
                "error": "conflict",
                "detail": (
                    "only a plan that finished can be cleared from the "
                    "scheduler page; this plan is {0!r}"
                ).format(phase),
            },
        )

    written = scheduler_finished.clear_plan(plan_id, root=_server.PLANS_DIR)
    if not written.get("cleared"):
        return JSONResponse(
            status_code=500,
            content={
                "error": "clear_failed",
                "detail": (
                    "the clear of the plan {0!r} could not be written; the "
                    "plan is still on the scheduler page"
                ).format(plan_id),
            },
        )

    # The card list is part of the read model, so the cached read model
    # is stale the moment the record is written: the next request must
    # see the page without that card, not the page from before the
    # clear.
    invalidate_scheduler_state_cache()

    return JSONResponse(
        status_code=200,
        content={"plan_id": plan_id, "cleared": True},
    )


# ---------------------------------------------------------------------------
# The capacity knob
# ---------------------------------------------------------------------------


#: The lowest and the highest capacity the endpoint accepts.
#:
#: A capacity is a number of plans the machine may run at the same
#: time: it has to be a whole number, and it has to be inside the
#: range.  The range is written down here — once — so that the endpoint
#: and the panel cannot drift apart about what may be asked for, and so
#: that the refusal can quote it.
_CAPACITY_MIN = 1
_CAPACITY_MAX = 64


class CapacityRequest(BaseModel):
    """The request body of ``POST /api/scheduler/capacity``.

    Two fields, two meanings:

    * ``total`` — the capacity the operator asks for: a whole number
      between 1 and 64, or ``None`` to put the configured one back;
    * ``reset`` — put the configured capacity back.

    ``total`` is typed ``Any`` and not ``int`` **on purpose**: a model
    that typed it as an integer would quietly turn ``"5"`` into ``5``
    and ``true`` into ``1`` before the route ever saw them — and
    neither is the number that was asked for.  The model here only
    **takes the request in**; whether the number is one the scheduler
    may run with is the route's answer to give, and it gives it with a
    400 that says what was wrong.
    """

    total: Any = Field(
        default=None,
        json_schema_extra={
            "type": ["integer", "null"],
            "minimum": _CAPACITY_MIN,
            "maximum": _CAPACITY_MAX,
            "description": (
                "how many plans may run at the same time; null puts the "
                "configured capacity back"
            ),
        },
    )
    reset: bool = Field(
        default=False,
        description="put the configured capacity back",
    )


def _scheduler_engine(request: Request) -> Any:
    """The engine the request is about — or a refusal.

    The handle is the one the lifespan hangs the engine on, and it is
    ``None`` while the scheduler is not running.  An engine whose
    configuration says the scheduler is switched off is refused the same
    way: nothing is running that could enforce a capacity, so a number
    written on it would be a number nobody keeps.
    """
    engine = getattr(request.app.state, "scheduler_engine", None)
    if engine is None:
        raise HTTPException(503, {"error": "scheduler_unavailable"})

    config = getattr(engine, "_config", None)
    if not bool(getattr(config, "enabled", True)):
        raise HTTPException(503, {"error": "scheduler_unavailable"})

    return engine


def _requested_total(body: CapacityRequest) -> Optional[int]:
    """The number that was asked for — or ``None`` to reset.

    Three questions, in this order:

    * a number was sent → it is the capacity, and it has to be one the
      scheduler may run with;
    * ``total`` was sent as ``null``, or ``reset`` was asked for → put
      the configured capacity back;
    * nothing was said → the request says nothing, and is refused.

    A number wins over ``reset``: a number was asked for, and one
    number is more specific than "put it back".
    """
    if "total" in body.model_fields_set and body.total is not None:
        value = body.total
        # ``bool`` is an ``int`` in Python, so ``true`` would otherwise
        # slip through as the capacity ``1`` — a number nobody wrote.
        if isinstance(value, bool) or not isinstance(value, int):
            raise HTTPException(
                400,
                "total must be a whole number between "
                f"{_CAPACITY_MIN} and {_CAPACITY_MAX}",
            )
        if value < _CAPACITY_MIN or value > _CAPACITY_MAX:
            raise HTTPException(
                400,
                "total must be between "
                f"{_CAPACITY_MIN} and {_CAPACITY_MAX} (got {value})",
            )
        return value

    if body.reset or "total" in body.model_fields_set:
        return None

    raise HTTPException(
        400,
        "the request must carry a total, or reset: true",
    )


def _write_capacity(engine: Any, total: Optional[int]) -> None:
    """Write the operator's capacity — or take it away again.

    The override is a **row in the state database**, and the engine
    reads that row on every tick: a number written here is in force at
    once, and a number removed puts the configured capacity back.

    The row is written through the engine's own store, on the engine's
    own connection.  The route opens no database of its own: there is
    one connection on the state database, and the scheduler's facts
    keep their one writer.
    """
    store = getattr(engine, "_store", None)
    conn = getattr(engine, "_conn", None)
    if store is None or conn is None:
        # An engine that cannot be written on is an engine the capacity
        # cannot be written on either.
        raise HTTPException(503, {"error": "scheduler_unavailable"})

    if total is None:
        store.delete_setting(conn, CAPACITY_OVERRIDE_KEY)
    else:
        store.set_setting(conn, CAPACITY_OVERRIDE_KEY, str(total))


def _capacity_in_force(engine: Any) -> Dict[str, Any]:
    """The capacity that is in force right now, and where it came from.

    Read from the engine's own reader — the one that fills the read
    model's ``capacity`` and its ``source`` — so that the number and
    the word always agree with each other, and so that the answer to
    this call and the answer to ``GET /api/scheduler/state`` cannot
    disagree.
    """
    total, source = engine._capacity_and_source()
    return {"total": total, "source": source}


@router.post("/api/scheduler/capacity")
def set_capacity(body: CapacityRequest, request: Request) -> JSONResponse:
    """Set the capacity the scheduler runs with — or put it back.

    The number the operator writes is the capacity **while it is
    there**: the engine reads the override again on every tick, so it
    takes effect at once and needs no restart.

    The answer says which number is in force and where it came from —
    ``override`` for the operator's number, ``config`` for the
    configured one — so a caller never has to guess whether the number
    it sees is the one it wrote.
    """
    engine = _scheduler_engine(request)
    total = _requested_total(body)

    _write_capacity(engine, total)
    # The capacity is part of the read model, so the cached read model is
    # stale the moment this number is written: the next request must see
    # the capacity that is in force now, not the one from before the
    # write.
    invalidate_scheduler_state_cache()

    return JSONResponse(
        status_code=200, content={"capacity": _capacity_in_force(engine)}
    )


# ---------------------------------------------------------------------------
# The four actions
# ---------------------------------------------------------------------------


def _detail_marked(detail: Any, marker: str) -> str:
    """The detail with a marker put in front of it.

    The engine's own detail is kept — it says what the engine knows —
    and the marker says what the answer does **not** have.  A marker
    that is already in the detail is not put in twice.
    """
    text = "" if detail is None else str(detail)
    if marker in text:
        return text
    return "{0}: {1}".format(marker, text) if text else marker


def _body(
    outcome: str,
    command_id: Optional[int],
    detail: Any,
    *,
    action: Optional[str] = None,
    plan_id: Optional[str] = None,
) -> Dict[str, Any]:
    """The document one action is answered with.

    Three keys are always there — what happened, which command did it,
    and how — and two are added when they say something: a conflict
    carries the **reason**, and a command that is still in the mailbox
    carries the **status** that says so.

    The status of a **pause** says more than the other actions' does,
    because the pause is the action the operator waits on.  A pause
    whose command was carried out is answered ``paused``; a pause that
    timed out **with its command recorded** is answered ``stopping`` —
    the worker is carrying the command out and the read model's
    stopping list names the plan, so the panel can draw that row at
    once instead of waiting for the command to be answered.

    A pause that timed out **without** a command row has nothing to
    point at: there is no stopping row to wait for, so the answer stays
    ``pending`` and its detail carries ``command_not_recorded``.  The
    other actions keep their own ``pending`` answer — they are not
    stops, and "on its way" is all they have ever said.
    """
    body: Dict[str, Any] = {
        "outcome": outcome,
        "command_id": command_id,
        "detail": detail,
    }
    if outcome == CONFLICT:
        body["reason"] = detail
    if outcome == PENDING_ANSWER:
        if action == "pause" and command_id is not None:
            body["status"] = "stopping"
            body["plan_id"] = plan_id
        else:
            body["status"] = "pending"
            if action == "pause":
                body["detail"] = _detail_marked(detail, "command_not_recorded")
    elif outcome == APPLIED and action == "pause":
        body["status"] = "paused"
    return body


def _answer(
    status: int,
    outcome: str,
    command_id: Optional[int],
    detail: Any,
    *,
    action: Optional[str] = None,
    plan_id: Optional[str] = None,
) -> JSONResponse:
    """One action's answer: the status, and the document that goes with it."""
    return JSONResponse(
        status_code=status,
        content=_body(outcome, command_id, detail, action=action, plan_id=plan_id),
    )


def _answer_rejection(rejection: Any, command_id: Optional[int]) -> JSONResponse:
    """Answer with the refusal the lifecycle gave, unchanged.

    A refusal carries a status the command's own vocabulary has no word
    for — a 400, a 404, a 409 — so it is not one of the five outcomes:
    it is the **lifecycle's** answer, and it comes back the way it went
    out.  The status is the status, the detail is the detail, and the
    answer is never a 500: a refusal is not a fault of the scheduler.

    Args:
        rejection: the refusal the scheduler carried back.
        command_id: the id of the command's record, when it has one.

    Returns:
        The answer the refusal deserves.

    :raises fastapi.HTTPException: the lifecycle's own HTTP error, when
        that is what the refusal was.  It is handed back as it came, so
        the body is the body the lifecycle's own error would have had.
    """
    status = int(getattr(rejection, "status_code", 409) or 409)
    detail = getattr(rejection, "detail", None)
    cause = getattr(rejection, "cause", None)
    if isinstance(cause, HTTPException):
        # The lifecycle's own HTTP error: it is not re-worded, it is
        # the very exception the lifecycle raised.
        raise cause
    if status == 404:
        return _answer(404, NOT_FOUND, command_id, detail or "no_such_plan")
    return _answer(status, CONFLICT, command_id, detail or "conflict")


def _run_action(request: Request, plan_id: str, action: str) -> JSONResponse:
    """Carry one action out and answer with the effect it had.

    The action is a **command**: it goes into the engine's mailbox and
    the worker carries it out, so the answer is what happened rather
    than what was requested.  The route's own work is the translation —
    the outcome becomes a status, and the status is the one the
    vocabulary says it is.

    The wait for that answer is **bounded**, so this call is bounded
    too: a command the scheduler has not answered yet comes back as a
    202, and the answer says what the command's own state is — for a
    pause, that is ``stopping`` (see :func:`_body`), so the operator
    is not left waiting on a page that has nothing to show.

    The plan id has already been admitted through the shared guard by
    the route that calls this: the guard is stated in **each** route's
    own body, so that the rule "a route that takes a plan id admits it
    through the guard" can be checked by reading the route — and not by
    following a call into a helper.

    :raises fastapi.HTTPException: the 503 for a scheduler that is not
        running.  It is the answer of the thing that raised it.
    """
    engine = getattr(request.app.state, "scheduler_engine", None)
    if engine is None or not engine.enabled:
        # The scheduler is switched off, or it could not be started.
        # There is no command to make, so there is no outcome to
        # report: what the caller gets is the reason there is none.
        #
        # A scheduler that is switched off still has its worker thread —
        # the switch is read on every tick, so it can be turned on
        # without a restart — but it carries out nothing, and an action
        # it carries out nothing with is an action it refuses.
        raise HTTPException(
            503,
            {
                "error": "scheduler_unavailable",
                "detail": "the scheduler is not running",
            },
        )

    try:
        result = engine.submit_command(action, plan_id)
    except HTTPException:
        # The lifecycle's own 400 / 404 / 409, unchanged: the caller
        # needs the difference between "you sent something wrong",
        # "there is no such plan" and "not now".
        raise
    except PlanNotFoundError:
        return _answer(404, NOT_FOUND, None, "no_such_plan")
    except ConflictError as exc:
        # The row changed under the command.  The reason is the
        # lifecycle's own, so it is carried on rather than replaced by
        # a word of the route's own.
        return _answer(
            409, CONFLICT, None, getattr(exc, "reason", None) or "conflict"
        )
    except CommandRejected as rejection:
        # The refusal in the scheduler's own translated form: the status
        # and the detail are the lifecycle's, and they are reused as
        # they came.
        return _answer_rejection(rejection, None)

    outcome = getattr(result, "outcome", None)
    command_id = getattr(result, "command_id", None)
    detail = getattr(result, "detail", None)

    # The command has been carried out, so the read model is stale: the
    # queue, the running line and the parked list it draws are the ones
    # this action just changed.  The cached read model is dropped so the
    # next request reads the state again.
    invalidate_scheduler_state_cache()

    status = _STATUS_BY_OUTCOME.get(outcome)
    if status is None:
        # A word the route has no answer for.  It is a bug in the
        # engine, not a mistake of the caller, so it is logged and
        # answered as the failure it is — never as a success.
        logger.error(
            "the scheduler answered the %s command for %s with an unknown "
            "outcome %r",
            action,
            plan_id,
            outcome,
        )
        return _answer(500, FAILED, command_id, "unknown outcome: {0!r}".format(outcome))

    return _answer(
        status, outcome, command_id, detail, action=action, plan_id=plan_id
    )


@router.post("/api/plan/{plan_id}/scheduler/promote")
def promote_plan(plan_id: str, request: Request) -> JSONResponse:
    """Move a plan ahead in the queue — and nothing else.

    A promotion is a change of order: it evicts nobody and it takes no
    slot, so a plan that is already working cannot be promoted — it is
    not waiting in the queue, and there is no order to move it in.  That
    is a conflict.
    """
    # The id is admitted through the shared guard: ``_plan_dir`` is the
    # one place a request-supplied id may become a path, and it refuses
    # a traversal with 400.  That answer is the guard's own and it is
    # left alone — a malformed id is a bad request, not a missing plan.
    _server._plan_dir(plan_id)
    return _run_action(request, plan_id, "promote")


@router.post("/api/plan/{plan_id}/scheduler/pause")
def pause_plan(plan_id: str, request: Request) -> JSONResponse:
    """Park a plan: stop it, and let it give its slot back.

    A working plan is stopped through the lifecycle's existing stop
    path, and a waiting one is taken out of the queue and parked.  In
    both cases the plan ends up in ``stopped`` and it stops holding
    compute.
    """
    # The id is admitted through the shared guard: ``_plan_dir`` is the
    # one place a request-supplied id may become a path, and it refuses
    # a traversal with 400.  That answer is the guard's own and it is
    # left alone — a malformed id is a bad request, not a missing plan.
    _server._plan_dir(plan_id)
    return _run_action(request, plan_id, "pause")


@router.post("/api/plan/{plan_id}/scheduler/resume")
def resume_plan(plan_id: str, request: Request) -> JSONResponse:
    """Put a stopped plan back at the head of the queue.

    A resume is a **wait**, not a take: the plan comes back first, it
    waits for a slot, and it interrupts nobody.
    """
    # The id is admitted through the shared guard: ``_plan_dir`` is the
    # one place a request-supplied id may become a path, and it refuses
    # a traversal with 400.  That answer is the guard's own and it is
    # left alone — a malformed id is a bad request, not a missing plan.
    _server._plan_dir(plan_id)
    return _run_action(request, plan_id, "resume")


@router.post("/api/plan/{plan_id}/scheduler/start")
def start_plan(plan_id: str, request: Request) -> JSONResponse:
    """Make a plan the next one to run.

    A start is the **only** action that may interrupt somebody, and it
    does so only when the capacity is full and there is a victim the
    rules allow.  With no such victim the plan waits at the head of the
    queue and the answer is ``blocked_by_capacity``.
    """
    # The id is admitted through the shared guard: ``_plan_dir`` is the
    # one place a request-supplied id may become a path, and it refuses
    # a traversal with 400.  That answer is the guard's own and it is
    # left alone — a malformed id is a bad request, not a missing plan.
    _server._plan_dir(plan_id)
    return _run_action(request, plan_id, "start")


# ---------------------------------------------------------------------------
# The refusal
# ---------------------------------------------------------------------------


@router.post("/api/plan/{plan_id:path}/scheduler/{action:path}")
def scheduler_action_outside_the_vocabulary(
    plan_id: str, action: str
) -> JSONResponse:
    """Refuse what the four fixed endpoints cannot answer.

    The four actions are **fixed paths**, and nothing outside them runs:
    the vocabulary is closed, so an action that is not one of the four
    has no command, no plan and no effect — it is refused with a 404
    that says exactly that.

    This route exists because the four fixed endpoints **cannot match**
    every malformed request, and a request that matches no route at all
    is answered by the frontend's catch-all — whose answer is a 405
    ("this method is not allowed here"), a sentence about the *method*
    when the real problem is the *URL*.  Two shapes fall through:

    * an **empty** plan id — ``/api/plan//scheduler/promote``.  The
      router's ``{plan_id}`` needs at least one character, so the
      segment is simply not there;
    * a plan id that carries a **path separator** — a traversal such as
      ``../../etc/passwd``.  The router splits the path on ``/`` before
      the handler ever sees it, so such an id arrives as *several*
      segments and the fixed route stops matching.

    Both are refusals, and both are answered here:

    * an action **outside** the closed four → 404: there is no such
      endpoint, and nothing is executed;
    * an action **inside** it, with a plan id the router could not
      carry → the shared guard's own 400, unchanged.  The guard is
      ``server._plan_dir``, the one place a request-supplied id may
      become a path, and it refuses an empty id and an id with a
      separator alike.

    The route is registered **after** the four fixed ones, so a request
    that one of them matches is answered by that one: the four fixed
    paths stay the only paths that carry out an action.
    """
    if action not in _ACTIONS:
        return JSONResponse(
            status_code=404,
            content={
                "error": "no_such_action",
                "detail": (
                    "the scheduler knows four actions — promote, pause, "
                    "resume and start — and this is not one of them"
                ),
            },
        )

    # The action is one of the four, so the request is addressed to the
    # scheduler — but no fixed route matched it, which means the plan id
    # is one the router could not carry (empty, or holding a separator).
    # The shared guard answers that, in its own words: a malformed id
    # is a bad request, not a missing plan.
    _server._plan_dir(plan_id)

    # Unreachable in practice: a plan id the fixed route could not
    # match is refused by the guard above.  It is answered rather than
    # left open, so that a future change to the guard cannot turn this
    # into a route that falls through to something else.
    return JSONResponse(
        status_code=404,
        content={
            "error": "no_such_action",
            "detail": "the scheduler knows four actions, and this is not one of them",
        },
    )


# ---------------------------------------------------------------------------
# The wait actions
# ---------------------------------------------------------------------------
#
# The finishing stage's waits are the panel's "waiting" rows, and every
# row carries two actions: **extend** the deadline, or **terminate** the
# wait.  Both are changes to a plan's own state, and both are made
# through the one lifecycle that owns a wait
# (:class:`postprocess.waits.WaitRegistry`) — this module does not move
# a deadline by itself, and it keeps no second copy of a wait anywhere.
#
# Where a wait lives
# ------------------
# In the plan's own progress file, under the waiting item's ``wait``
# field (architecture decision point 5).  A week-long wait outlives the
# process that created it, so the endpoint reads the durable record and
# puts it back into a registry before it may change one of them.
#
# The answers
# ----------
# * **200** — the change was carried out;
# * **400** — the item id is not a name: it carries a path separator, or
#   it is a traversal;
# * **404** — there is no such waiting item;
# * **409** — the wait is not pending any more, or the change is being
#   made right now by somebody else;
# * **422** — the number of seconds asked for is not a number of
#   seconds.
#
# The 403 is not on that list on purpose: the request guard is
# middleware over every ``/api/`` path, so a request without the
# header, a request from a foreign origin and a request with a forged
# host are refused before this code runs at all.


#: The longest extension one request may ask for, in seconds.
#:
#: Thirty days.  A wait is due in a week, so an extension is normally an
#: hour or a day; thirty days is the point where "push the deadline out"
#: stops being an extension and becomes a new wait — and a request that
#: asks for a year is a request that does not know what it is asking
#: for.
_MAX_EXTEND_SECONDS: int = 30 * 24 * 60 * 60

#: Who the audit entry names.
#:
#: There is no identity to read: the API is loopback-only and every
#: request carries the guard header, so the operator at the keyboard is
#: the operator.  The audit entry says so, because an audit row that
#: says nobody did it is worse than no audit row.
_WAIT_OPERATOR: str = "operator"

#: How long a request waits for the lock that serialises the changes to
#: one plan's waits.
_WAIT_LOCK_TIMEOUT: float = 10.0


class ExtendWaitRequest(BaseModel):
    """The body of ``POST /api/scheduler/{plan_id}/waits/{item_id}/extend``.

    The number of seconds is declared ``Any`` on purpose.  A typed
    ``int`` would let pydantic *coerce* ``"3600"`` into ``3600``, and a
    request that says ``"3600"`` is not a request that says a number of
    seconds — it is a request that says a string, and the answer to it
    is a refusal, not a guess.  The capacity knob above declares its
    number the same way, for the same reason.
    """

    seconds: Any


class _RebuiltRegistry(WaitRegistry):
    """A registry put back together from the records on disk.

    The registry owns the wait lifecycle: it is the only thing that may
    move a deadline, append an audit entry or give up on a wait.  It
    keeps its waits in memory, though, and a wait outlives the process
    that created it — a week-long wait does.  So the endpoint has to put
    the durable records back into a registry before it may change one of
    them.

    ``_persist`` is overridden so the rebuild itself writes nothing: the
    records are already on disk, and writing them again would be a
    second history of the same wait.  Once the rebuild is over the
    registry writes as it always does — that is the whole point of it.
    """

    def __init__(self, plan_id: str, **kwargs: Any) -> None:
        super().__init__(plan_id, **kwargs)
        self.rebuilt: Dict[str, Any] = {}
        self._rebuilding = True

    def _persist(self, wait: Any) -> None:
        """Keep the wait while rebuilding, write it afterwards."""
        if self._rebuilding:
            self.rebuilt[wait.item_id] = wait
            return
        super()._persist(wait)

    def finish_rebuild(self) -> None:
        """The records are back in place: from here on, changes are written."""
        self._rebuilding = False

    def set_deadline(
        self,
        item_id: str,
        deadline: datetime,
        *,
        operator: str,
    ) -> Dict[str, Any]:
        """Put one wait's deadline where the adjustment puts it.

        The registry's own verb for a deadline is ``extend_deadline``,
        which **adds** to it — and adding is not what a dynamic
        adjustment is.  The panel states how much time is left, and
        the deadline becomes that: a wait that is due in a week may be
        cut to two days, or pushed out to a month.  So the deadline is
        **set** here, and the change is written down in the same audit
        shape an extension leaves behind — who changed it, when, and
        what it was before and after.  An audit row that said nothing
        about a deadline that moved would be worse than no audit row.

        Args:
            item_id: The item the wait belongs to.
            deadline: The moment the wait is now due.
            operator: Who asked for the change — the audit entry names
                them.

        Returns:
            The wait record, carrying the new deadline.

        Raises:
            WaitError: When the wait is unknown, or the operator is not
                named.
            WaitConflict: When the wait is not pending any more.
        """
        wait = self._require(item_id)
        if wait.status != PENDING:
            raise WaitConflict(
                f"等待条目 {item_id} 当前状态为 {wait.status}，"
                "只有 pending 可以调整截止时间"
            )

        who = self._checked_operator(operator, item_id)
        previous = wait.deadline
        wait.deadline = deadline
        wait.extensions.append(
            {
                "operator": who,
                "when": self._now().isoformat(),
                "from": previous.isoformat(),
                "to": deadline.isoformat(),
            }
        )
        self._persist(wait)
        return wait.to_record()


def _checked_item_id(item_id: str) -> str:
    """The item id as a name, or a refusal.

    An item id names a row of the plan's own progress file, so it is a
    **name** and not a path: a separator or a ``..`` in it is refused
    with a 400 rather than answered with whatever it points at.  The
    rule is the one the requirement book itself applies to an item id
    (:mod:`postprocess.spec`).
    """
    if not isinstance(item_id, str) or not item_id.strip():
        raise HTTPException(
            400, {"error": "invalid_item_id", "detail": "the item id is empty"}
        )
    if "/" in item_id or "\\" in item_id or ".." in item_id:
        raise HTTPException(
            400,
            {
                "error": "invalid_item_id",
                "detail": (
                    "the item id names a row of the plan's progress file; "
                    "it may not carry a path separator or '..'"
                ),
            },
        )
    return item_id


def _checked_seconds(seconds: Any) -> int:
    """The number of seconds one extension may ask for.

    A refusal (422) rather than a guess.  A negative number, a
    fraction, a string, a boolean and a number too large to be an
    extension are five different mistakes, and none of them may be
    rounded into an answer: an extension that was not asked for is a
    wait that is longer than the operator agreed to.
    """
    if isinstance(seconds, bool) or not isinstance(seconds, int):
        raise HTTPException(
            422,
            {
                "error": "invalid_seconds",
                "detail": (
                    f"the number of seconds must be a whole number, got "
                    f"{seconds!r}"
                ),
            },
        )
    if seconds <= 0:
        raise HTTPException(
            422,
            {
                "error": "invalid_seconds",
                "detail": (
                    f"the number of seconds must be positive, got {seconds}"
                ),
            },
        )
    if seconds > _MAX_EXTEND_SECONDS:
        raise HTTPException(
            422,
            {
                "error": "invalid_seconds",
                "detail": (
                    f"the number of seconds must not be more than "
                    f"{_MAX_EXTEND_SECONDS}, got {seconds}"
                ),
            },
        )
    return seconds


def _wait_records(plan_id: str) -> Dict[str, Dict[str, Any]]:
    """Every wait record of one plan, as the progress file holds them.

    The records live in the plan's own progress file, under each item's
    ``wait`` field — the durable place the finishing stage keeps them.

    Raises:
        HTTPException: 500 when the file cannot be read as a progress
            file.  A damaged file is reported, never read as an empty
            plan: an empty plan means "nothing is waiting", and the
            panel would then show a plan with nothing wrong with it.
    """
    try:
        progress = load_progress(plan_id)
    except ProgressError as exc:
        raise HTTPException(
            500,
            {"error": "progress_unreadable", "detail": str(exc)},
        ) from exc

    records: Dict[str, Dict[str, Any]] = {}
    items = progress.get("items")
    if not isinstance(items, Mapping):
        return records
    for item_id, item in items.items():
        if not isinstance(item, Mapping):
            continue
        record = item.get("wait")
        if isinstance(record, Mapping):
            records[str(item_id)] = dict(record)
    return records


def _status_of(record: Mapping[str, Any]) -> str:
    """The status a wait record carries.

    A record without a status is read as a live wait: the registry
    always writes one, and a record without one is not a settled wait.
    """
    status = record.get("status")
    if not isinstance(status, str) or not status.strip():
        return PENDING
    return status.strip()


def _registry_of(
    plan_id: str,
    records: Mapping[str, Mapping[str, Any]],
    *,
    store: Any = None,
) -> _RebuiltRegistry:
    """The registry of one plan, rebuilt from its durable records.

    A record the lifecycle cannot speak about — a kind of wait outside
    its two-word vocabulary, a deadline that is not a moment — is left
    out: the endpoint then answers "there is no such waiting item",
    which is true of a record the lifecycle does not know.
    """
    registry = _RebuiltRegistry(plan_id, store=store)

    for item_id, record in records.items():
        wait_type = record.get("wait_type")
        if wait_type not in WAIT_TYPES:
            continue
        deadline = record.get("deadline")
        if not isinstance(deadline, str):
            continue
        try:
            moment = datetime.fromisoformat(deadline)
        except ValueError:
            continue
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)

        registry.create_wait(
            {"id": item_id, "wait": {"type": wait_type}},
            question=str(record.get("question") or ""),
        )
        wait = registry.rebuilt.get(item_id)
        if wait is None:
            continue
        wait.deadline = moment
        wait.extensions = [
            dict(entry)
            for entry in (record.get("extensions") or [])
            if isinstance(entry, Mapping)
        ]
        wait.status = _status_of(record)

    registry.finish_rebuild()
    return registry


@contextmanager
def _wait_lock(plan_id: str) -> Iterator[None]:
    """The lock that serialises the changes to one plan's waits.

    The read-modify-write of a deadline is not atomic: the deadline is
    read, moved and written back, and two requests doing that at the
    same time would both read the same deadline — one of the two
    extensions would be lost, and the audit would name an extension the
    deadline does not carry.

    The lock lives in the plan's own ``locks/`` directory, which is
    where the repository's lock protocol puts a plan's runtime state.
    """
    plan_dir = progress_path(plan_id).parent
    locks_dir = locks_dir_for_plan(plan_dir)
    try:
        locks_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise HTTPException(
            500,
            {"error": "lock_unavailable", "detail": str(exc)},
        ) from exc

    lock = FileLock(
        str(locks_dir / "postprocess_waits.lock"), timeout=_WAIT_LOCK_TIMEOUT
    )
    try:
        lock.acquire()
    except Timeout as exc:
        raise HTTPException(
            409,
            {
                "error": "wait_busy",
                "detail": (
                    "another change to this plan's waits is being made right "
                    "now; try again once it is done"
                ),
            },
        ) from exc
    try:
        yield
    finally:
        lock.release()


@contextmanager
def _hitl_store() -> Iterator[Any]:
    """The HITL store, opened for this call and closed after it.

    A terminated wait settles its question: a question that stayed open
    after the operator gave up on it would still accept an answer, and
    that answer would land as if it were asked for.

    A store that cannot be opened is a warning and not a refusal: the
    operator asked to give up on a wait, and that must happen even if
    the question it asked cannot be settled right now.
    """
    try:
        store = HitlStore(resolve_state_db_path())
    except Exception:  # noqa: BLE001 — the wait is terminated either way
        logger.warning(
            "the HITL store could not be opened; the wait's question is "
            "left open",
            exc_info=True,
        )
        yield None
        return
    try:
        yield store
    finally:
        store.close()


def plan_waiting_rows(plan_id: str) -> List[Dict[str, Any]]:
    """The panel's waiting rows for one plan.

    The rows are built by the production read model
    (:func:`plan_scheduler.snapshot.build`) out of the plan's own
    durable wait records — the records the panel's ``waiting[]`` list is
    built from — so the row and the record cannot tell two different
    stories.

    Only the waits that are still **pending** are listed.  A wait that
    was answered or given up on is not waiting any more, and a row for
    it would say "this is waiting" about something that is over.
    """
    rows = [
        {**record, "plan_id": plan_id}
        for record in _wait_records(plan_id).values()
        if _status_of(record) == PENDING
    ]
    snapshot = build({"waits": rows})
    return list(snapshot["waiting"])


# ---------------------------------------------------------------------------
# The waiting rows in the read model
# ---------------------------------------------------------------------------
#
# The engine's snapshot answers "which plans are queued for a slot".
# The panel's waiting block answers a different question — "what is the
# finishing stage waiting for" — and the answer lives in the durable
# wait records of the plans themselves.  These three helpers put that
# answer into the read model the panel polls, so the panel reads one
# document and does not go looking for a second one.


def _plans_with_progress() -> List[str]:
    """The plans that carry a finishing-stage progress file.

    The plans root is read the way every other reader of it reads it —
    through :func:`config_paths.resolve_plans_dir` — so the panel and
    the stage always look at the same tree.

    A directory that does not hold a progress file is not a plan the
    finishing stage knows about: it is left out rather than read and
    found empty.

    A plans root that is not there at all is not a failure either.  The
    panel polls this endpoint every few seconds, so a warning (and the
    traceback that comes with it) per poll would fill the log with a
    fact nobody asked for -- and would keep the process's captured log
    records growing for as long as the panel is open.
    """
    root = resolve_plans_dir()
    if not root.is_dir():
        return []
    try:
        entries = sorted(root.iterdir())
    except OSError:
        logger.warning("the plans root could not be read", exc_info=True)
        return []

    plan_ids: List[str] = []
    for entry in entries:
        if not entry.is_dir():
            continue
        if not (entry / PROGRESS_FILENAME).is_file():
            continue
        plan_ids.append(entry.name)
    return plan_ids


def _pending_waiting_rows() -> List[Dict[str, Any]]:
    """Every plan's pending waiting rows, as the panel reads them.

    The rows come from :func:`plan_waiting_rows` — the production read
    model over the durable wait records — so the row and the record
    cannot tell two different stories.

    A plan whose progress file cannot be read is left out and reported:
    the panel must keep answering, and a plan it cannot read is not a
    plan it may claim is waiting.
    """
    rows: List[Dict[str, Any]] = []
    for plan_id in _plans_with_progress():
        try:
            rows.extend(plan_waiting_rows(plan_id))
        except (HTTPException, ValueError):
            logger.warning(
                "the waiting rows of plan %s could not be read",
                plan_id,
                exc_info=True,
            )
            continue
    return rows


#: The kind of wait a failure review is.
#:
#: The finishing stage's own waits name their kind in a two-word
#: vocabulary of their own; a failure review is not one of them — it
#: is a question about a plan that already failed.  The panel tells the
#: two apart by this word, so it is written down once, here.
_FAILURE_REVIEW_WAIT_TYPE = "failure_review"


def _failure_review_question(review: Mapping[str, Any]) -> str:
    """The question a failure review asked, as the row carries it.

    The sidecar holds the question as it was asked.  A record that does
    not hold it is asked for again from the two fields it does hold —
    the problem and the suggestion — so the row never shows a question
    that is not there.
    """
    question = review.get("question")
    if isinstance(question, str) and question.strip():
        return question
    return build_question(
        str(review.get("problem") or ""),
        str(review.get("suggestion") or ""),
    )


def _announced_failure_reviews() -> List[Tuple[str, Dict[str, Any]]]:
    """The announced failure reviews, as ``(plan_id, review)`` pairs.

    The sidecar is what :func:`failure_review.announce_failure` leaves
    behind.  A plans root that is not there, a directory that is not a
    plan and a sidecar that cannot be read are all "nothing is
    announced" rather than an error: the panel polls this endpoint
    every few seconds, and a source that fails is a source that
    answers empty.
    """
    root = resolve_plans_dir()
    if not root.is_dir():
        return []
    try:
        entries = sorted(root.iterdir())
    except OSError:
        logger.warning("the plans root could not be read", exc_info=True)
        return []

    announced: List[Tuple[str, Dict[str, Any]]] = []
    for entry in entries:
        try:
            if not entry.is_dir():
                continue
            review = read_review(entry)
        except Exception:  # noqa: BLE001 — a broken record is not a failure.
            logger.warning(
                "the failure review of plan %s could not be read",
                entry.name,
                exc_info=True,
            )
            continue
        if review is None:
            continue
        announced.append((entry.name, review))
    return announced


def _settle_stale_failure_review(
    store: Any, decision_id: str, plan_id: str
) -> bool:
    """Retire one failure-review question whose plan left the failure phases.

    The retirement is **pending-only** and it checks that the decision
    belongs to ``plan_id`` — both rules live in
    :func:`failure_review.retire_failure_review`, so the two panels
    cannot retire a question differently.

    Two things are therefore **not** written on a steady-state poll:
    a question that was already retired or answered is left alone, and
    a question that belongs to another plan is left alone.  The write
    lock is only taken when there is something to settle.

    **The answer says whether the question was settled.**  A settlement
    that failed — the database was busy, the disk was full — leaves the
    question pending, and a pending question is still a question: the
    caller must keep showing it, because hiding it would hide the very
    problem the operator still has to see.  The failure is logged, and
    the row stays.
    """
    retired = retire_failure_review(
        decision_id, plan_id=plan_id, store=store,
        # The note is the **one** note a retired failure review is
        # settled with.  There used to be a second copy of it in this
        # module: two copies of the same sentence are two answers to
        # "why was this question retired", and only one of them was
        # the one the module that writes the settlement uses.
        note=RETIRED_FAILURE_REVIEW_NOTE,
    )
    if retired:
        logger.info(
            "the stale failure-review decision %s of plan %s was retired",
            decision_id,
            plan_id,
        )
        return True
    logger.warning(
        "the stale failure-review decision %s of plan %s could not be "
        "settled; it stays pending and stays visible",
        decision_id,
        plan_id,
    )
    return False


def _failure_review_selection(
    announced: List[Tuple[str, Dict[str, Any]]],
    hitl_rows: List[Dict[str, Any]],
    phases: Dict[str, Optional[str]],
) -> Dict[Tuple[str, str], Dict[str, str]]:
    """The failure-review questions the two panels show — **one** set.

    「等待中」 and 「待你审核」 are two views of **one** question, so they
    must show **the same** questions.  They used to pick them from two
    different places: the waiting rows came from the **sidecars** (one
    decision per plan — the one the announcement named) and the review
    queue came from **every open failure-review decision**.  A plan with
    two pending failure reviews therefore had one on one panel and two
    on the other: a question the operator sees in one place and not in
    the other is a question nobody can rely on.

    So the selection is computed **once**, here, and both panels take
    it.  The candidates are the **union** of the two sources:

    * the decisions the sidecars name — the announcement's own record;
    * the open failure-review decisions — the questions a plan actually
      asked.

    The union, and not the intersection, because the orphan is a real
    question: a plan that failed twice (two rounds, two decisions)
    leaves the older decision pending, and it holds the plan's schedule
    shut behind it (``hitl_pending``).  Hiding it from both panels would
    leave a question nobody can see and nobody can answer.

    A candidate is **kept** when it is still a question of this plan:

    * ``waiting`` — the question is pending and the plan is still in a
      failure phase: it is shown;
    * ``unknown`` — the state could not be read: the doubt resolves
      towards keeping the question;
    * ``stale`` — the plan has left the failure phases: the question is
      retired on the way out, and it is shown only if the retirement
      failed (a pending question is still a question).

    A candidate is **dropped** when it is not a question of this plan:
    it is settled (answered, retired, defaulted), it is **missing** (the
    sidecar names a row the store does not hold — there is no question
    to show), or it is **foreign** (the decision belongs to another
    plan — a copied sidecar must not put a row on this plan's panel,
    and the row could never be answered from here).

    Parameters
    ----------
    announced:
        The announced reviews, as ``(plan_id, review)`` pairs.
    hitl_rows:
        The open HITL decisions, as the queue reads them.
    phases:
        The phases of the plans, already read for this request.

    Returns
    -------
    dict
        ``(plan_id, decision_id)`` → the row's own fields (``question``
        and ``created_at``).
    """
    candidates: Dict[Tuple[str, str], Dict[str, str]] = {}
    for row in hitl_rows:
        if str(row.get("kind") or "") != FAILURE_REVIEW_SOURCE:
            continue
        plan_id = str(row.get("plan_id") or "")
        decision_id = str(row.get("decision_id") or "")
        if not plan_id or not decision_id:
            continue
        candidates[(plan_id, decision_id)] = {
            "question": str(row.get("question") or ""),
            "created_at": str(row.get("created_at") or ""),
        }
    for plan_id, review in announced:
        decision_id = str(review.get("decision_id") or "")
        if not plan_id or not decision_id:
            continue
        candidates.setdefault(
            (plan_id, decision_id),
            {
                "question": _failure_review_question(review),
                "created_at": str(review.get("created_at") or ""),
            },
        )
    if not candidates:
        return {}

    plan_ids = sorted({plan_id for plan_id, _ in candidates})
    stale = failure_review_stale_plans(plan_ids, phases=phases)

    selected: Dict[Tuple[str, str], Dict[str, str]] = {}
    with _hitl_store() as store:
        if store is None:
            # The store could not be opened, so the state of every
            # question is unknown.  Unknown is not a reason to hide a
            # question: the doubt resolves towards keeping them all.
            return dict(candidates)
        for (plan_id, decision_id), fields in candidates.items():
            state = failure_review_state(
                plan_id, decision_id, stale=stale, store=store,
            )
            if state in (REVIEW_MISSING, REVIEW_FOREIGN, REVIEW_SETTLED):
                # No question, somebody else's question, or a question
                # that is not asked any more: none of them is a row.
                continue
            if state == REVIEW_STALE:
                # The plan has left the failure phases: the question is
                # about a state the plan is no longer in.  Retire it and
                # do not list it — but only if the retirement worked.
                if _settle_stale_failure_review(store, decision_id, plan_id):
                    continue
            selected[(plan_id, decision_id)] = fields
    return selected


def _failure_review_waiting_rows(
    announced: Optional[List[Tuple[str, Dict[str, Any]]]] = None,
    phases: Optional[Dict[str, Optional[str]]] = None,
    selection: Optional[Dict[Tuple[str, str], Dict[str, str]]] = None,
) -> List[Dict[str, Any]]:
    """The failures that are still waiting for a human.

    A plan that failed at the end was announced as a **decision**
    (:func:`failure_review.announce_failure`): the announcement left a
    sidecar behind, and the decision sits in the store waiting for an
    answer.  This turns the two into the read model's waiting rows, so
    the panel finds the question the same way it finds every other
    waiting item.

    **The rows are the shared selection.**  「等待中」 and 「待你审核」
    are two views of one question, so they show **the same** questions:
    the selection is computed once (:func:`_failure_review_selection`)
    and handed to both.  The waiting rows used to come from the
    sidecars alone — one decision per plan — while the review queue
    came from every open failure-review decision; a plan with two
    pending failure reviews therefore had one row on one panel and two
    on the other.

    Only the decisions that are still **pending** are listed.  A
    decision that has been answered is not waiting any more, and a row
    for it would say "this is waiting" about something that is over.

    **A failure review counts only while the plan is still in a
    failure.**  The question is about a plan that failed; once the plan
    has left the failure-shaped terminal phases — it is running again,
    it finished, it is in the finishing stage — the question is about a
    state the plan is no longer in, and it must not keep a row on the
    panel.  The phases that count are
    :data:`failure_review.FAILURE_TERMINAL_PHASES`, and the judgement
    is made by :func:`failure_review.failure_review_stale_plans` —
    the **same** judgement the 「待你审核」 queue makes, so the two
    panels cannot disagree about one question.

    A stale question is **retired** on the way out: it is settled, which
    says the question is no longer asked and nobody waits for it any
    more.

    **A question is hidden only once it is settled.**  When the
    settlement fails — the database is busy, the disk is full — the
    question is still pending, and a pending question is still a
    question: hiding it would hide the very problem the operator still
    has to see, and the plan would not even be held behind it any more.
    So a settlement that failed keeps the row.

    The row is not a countdown: a failure review has no deadline to
    push out, so the row carries none and says it is not extendable
    rather than inviting the operator to try.

    Nothing here raises.  The panel polls this endpoint every few
    seconds, so a plans root that is not there, a sidecar that cannot
    be read and a store that cannot be opened are all answered with
    "nothing is waiting" rather than with an error.

    Parameters
    ----------
    announced:
        The announced reviews, when the caller has already read them.
        ``None`` means "read them here".
    phases:
        The phases of the plans, when the caller has already read them.
        ``None`` means "read them here" — the panel reads them **once**
        per request and hands the same map to both readers, so the two
        panels cannot see two different phases of the same plan.
    selection:
        The questions the two panels share, when the caller has already
        computed them.  ``None`` means "compute them here" — and then
        this panel and the review queue would each compute their own,
        so a caller that wants the two panels to agree must hand the
        same selection to both.
    """
    if announced is None:
        announced = _announced_failure_reviews()
    if phases is None:
        phases = failure_review_phases([plan_id for plan_id, _ in announced])
    if selection is None:
        selection = _failure_review_selection(
            announced, _read_open_decisions(), phases,
        )

    rows: List[Dict[str, Any]] = []
    for (plan_id, decision_id), fields in sorted(selection.items()):
        rows.append(
            {
                "plan_id": plan_id,
                "item_id": decision_id,
                "wait_type": _FAILURE_REVIEW_WAIT_TYPE,
                "question": fields.get("question", ""),
                "created_at": fields.get("created_at", ""),
                "deadline": None,
                "remaining_seconds": None,
                "extendable": False,
                "extensions_count": 0,
            }
        )
    return rows


def _state_with_waiting(
    snapshot: Mapping[str, Any],
    failure_reviews: Optional[_FailureReviewContext] = None,
) -> Dict[str, Any]:
    """The read model with the finishing stage's waits in it.

    The rows the engine already carries are kept: they are the same
    rows, read from the engine's own state, and a row that is in both
    places is one row.  A row is identified by its plan and its item —
    the pair the panel draws the row under and the pair the three
    actions address.

    **A plans tree that cannot be walked costs the operator the waiting
    rows, not the panel.**  The same read feeds the review queue, and
    the panel polls this endpoint every few seconds: a source that
    fails is a source that answers empty, so the endpoint keeps
    answering and the operator keeps a panel to look at.

    Parameters
    ----------
    snapshot:
        The engine's own read model.
    failure_reviews:
        The announced failure reviews, the phases of the plans both
        panels judge and the selection they share, when the caller has
        already read them.  The panel reads them **once** per request
        and hands the same map to both readers, so the two panels cannot
        see two different phases of the same plan, cannot show two
        different sets of questions — and the database is opened once,
        not twice.
    """
    document = dict(snapshot)
    rows: List[Dict[str, Any]] = [
        dict(row)
        for row in (document.get("waiting") or [])
        if isinstance(row, Mapping)
    ]
    known = {(str(row.get("plan_id")), str(row.get("item_id"))) for row in rows}

    try:
        waiting_rows = _pending_waiting_rows()
    except Exception:
        logger.exception("the pending waiting rows could not be read")
        waiting_rows = []

    for row in waiting_rows:
        key = (str(row.get("plan_id")), str(row.get("item_id")))
        if key in known:
            continue
        known.add(key)
        rows.append(row)

    # The failure reviews are merged the same way: a question that is
    # already on the panel is one question, however many records
    # mention it.
    announced = phases = selection = None
    if failure_reviews is not None:
        announced = failure_reviews.announced
        phases = failure_reviews.phases
        selection = failure_reviews.selection
    for row in _failure_review_waiting_rows(announced, phases, selection):
        key = (str(row.get("plan_id")), str(row.get("item_id")))
        if key in known:
            continue
        known.add(key)
        rows.append(row)

    document["waiting"] = rows
    return document


# ---------------------------------------------------------------------------
# The review queue
# ---------------------------------------------------------------------------
#
# The operator has one question to answer — *what is waiting for me* —
# and the things that make them wait come from two places: the
# decisions a plan asked a human, and the approvals the finishing stage
# is holding.  The panel wants one block, so the two are folded into
# one document by ``plan_scheduler.review_queue.build_review_queue``,
# which is where the grouping and the de-duplication live.


def _approval_wait_rows() -> List[Dict[str, Any]]:
    """The pending waits that are approvals.

    Only the waits the finishing stage asked under
    ``postprocess_approval`` are approvals.  An ordinary human wait is
    not one: the review block answers "what is waiting for **you** to
    decide", and a wait held for another reason cannot be decided
    there.

    The rows are the panel's own waiting rows, so the row and the
    durable record cannot tell two different stories.
    """
    return [
        row
        for row in _pending_waiting_rows()
        if row.get("source") == POSTPROCESS_APPROVAL_SOURCE
    ]


def _drop_stale_failure_reviews(
    hitl_rows: List[Dict[str, Any]],
    phases: Optional[Dict[str, Optional[str]]] = None,
    selection: Optional[Dict[Tuple[str, str], Dict[str, str]]] = None,
) -> List[Dict[str, Any]]:
    """The rows the 「待你审核」 queue keeps.

    The waiting rows and this list are two views of **one** question,
    so they are filtered by **one** rule — and by one **selection**:
    the set :func:`_failure_review_selection` computes.  Two panels that
    judged the questions separately would drift, and the operator would
    see the same review on one panel and not on the other — which is
    worse than seeing it on neither.

    **Only a pending failure review is in the queue.**  A retired one is
    not waiting for anybody: a retired failure review is one whose plan
    has left the failure phases, so the question is no longer asked.  A
    retired question that stayed in the queue would show the operator a
    question about a failure that is not the current one — and answering
    it would resume a plan that is not the one that failed.  The two
    panels therefore share **one** selection set: the same pending-only
    rule, and the same staleness rule.

    A stale question is retired on the way out — it is settled, which
    says the question is no longer asked and nobody waits for it any
    more.  The transition is pending-only, so the second panel to reach
    it finds it settled and writes nothing.

    **A question is dropped only once it is settled.**  When the
    settlement fails, the question is still pending, and a pending
    question is still a question: dropping it would hide the very
    problem the operator still has to see, and the plan would not even
    be held behind it any more.  So a settlement that failed keeps the
    row.

    Parameters
    ----------
    hitl_rows:
        The open HITL decisions, as the queue reads them.
    phases:
        The phases of the plans, when the caller has already read them.
        ``None`` means "read them here".
    selection:
        The questions the two panels share, when the caller has already
        computed them.  ``None`` means "compute them here".

    Returns
    -------
    list of dict
        The rows the queue keeps: every row that is not a failure
        review, plus the failure reviews that are in the shared
        selection — the ones that are still **pending** and whose plan is
        still in a failure.
    """
    candidates = [
        row
        for row in hitl_rows
        if str(row.get("kind") or "") == FAILURE_REVIEW_SOURCE
    ]
    if not candidates:
        return hitl_rows

    if selection is None:
        context = _failure_review_context(hitl_rows)
        selection = _failure_review_selection(
            context.announced,
            hitl_rows,
            phases if phases is not None else context.phases,
        )

    keep = set(selection)
    return [
        row
        for row in hitl_rows
        if str(row.get("kind") or "") != FAILURE_REVIEW_SOURCE
        or (str(row.get("plan_id") or ""), str(row.get("decision_id") or "")) in keep
    ]


def _read_open_decisions() -> List[Dict[str, Any]]:
    """The open HITL decisions, or an empty list.

    **A source that cannot be read is an empty source.**  The panel
    polls this endpoint every five seconds: a decision store that is
    momentarily unreadable must cost the operator the *decisions*, not
    the panel.  The failure is logged rather than swallowed.
    """
    try:
        return list(_hitl_service.list_open_decisions() or [])
    except Exception:
        logger.exception("the open HITL decisions could not be read")
        return []


def _review_queue(
    hitl_rows: Optional[List[Dict[str, Any]]] = None,
    phases: Optional[Dict[str, Optional[str]]] = None,
    selection: Optional[Dict[Tuple[str, str], Dict[str, str]]] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """The 「待你审核」 queue: what is waiting for the operator's answer.

    Two sources, folded into one document with three fixed groups by
    :func:`plan_scheduler.review_queue.build_review_queue`:

    * the open HITL decisions — a question a plan asked a human and
      has not been answered;
    * the approval waits — the approvals the finishing stage is
      holding.  The wait speaks for the approval decision as well (the
      wait carries the pull request, the link and the item), so the
      decision side gives it up; see ``build_review_queue``.

    **A source that cannot be read is an empty source.**  The panel
    polls this endpoint every five seconds: a decision store that is
    momentarily unreadable must cost the operator the *decisions*, not
    the panel.  The failure is logged rather than swallowed, the failed
    source answers empty, and the other source carries on.

    Parameters
    ----------
    hitl_rows:
        The open HITL decisions, when the caller has already read them.
        ``None`` means "read them here".
    phases:
        The phases of the plans, when the caller has already read them.
        ``None`` means "read them here" — the panel reads the phases
        **once** per request and hands the same map to both readers, so
        the two panels cannot disagree about one question.
    selection:
        The questions the two panels share, when the caller has already
        computed them.  ``None`` means "compute them here".
    """
    if hitl_rows is None:
        hitl_rows = _read_open_decisions()
    hitl_rows = _drop_stale_failure_reviews(hitl_rows, phases, selection)

    wait_rows: List[Dict[str, Any]] = []
    try:
        wait_rows = _approval_wait_rows()
    except Exception:
        logger.exception("the approval waits could not be read")
        wait_rows = []

    return build_review_queue(hitl_rows=hitl_rows, wait_rows=wait_rows)


def _row_of(plan_id: str, item_id: str) -> Optional[Dict[str, Any]]:
    """The panel's row for one waiting item, or ``None``."""
    for row in plan_waiting_rows(plan_id):
        if row.get("item_id") == item_id:
            return row
    return None


@router.post("/api/scheduler/{plan_id}/waits/{item_id:path}/extend")
def extend_wait(plan_id: str, item_id: str, body: ExtendWaitRequest) -> JSONResponse:
    """Push one waiting item's deadline out.

    The extension is the operator saying "this may take longer", and the
    answer says how much longer: the seconds that are left, and how many
    times the deadline has been pushed out.  Both are read out of the
    panel's own row, so the answer and the panel cannot disagree.

    A wait that is over cannot be extended.  That is a 409 and not a
    404: the item is known, and the wait is simply not pending any
    more.
    """
    # The id is admitted through the shared guard: ``_plan_dir`` is the
    # one place a request-supplied id may become a path, and it refuses
    # a traversal with 400.  That answer is the guard's own and it is
    # left alone — a malformed id is a bad request, not a missing plan.
    _server._plan_dir(plan_id)

    seconds = _checked_seconds(body.seconds)
    item = _checked_item_id(item_id)

    with _wait_lock(plan_id):
        records = _wait_records(plan_id)
        record = records.get(item)
        if record is None:
            raise HTTPException(
                404,
                {
                    "error": "no_such_wait",
                    "detail": f"there is no waiting item {item!r} in this plan",
                },
            )
        if _status_of(record) != PENDING:
            raise HTTPException(
                409,
                {
                    "error": "wait_not_pending",
                    "detail": (
                        f"the wait {item!r} is {record.get('status')!r}, and "
                        "only a pending wait can be extended"
                    ),
                },
            )

        registry = _registry_of(plan_id, records)
        registry.extend_deadline(item, seconds, operator=_WAIT_OPERATOR)

    # The wait's deadline is one of the waiting rows the read model
    # carries, so the cached read model is stale now.
    invalidate_scheduler_state_cache()

    row = _row_of(plan_id, item)
    if row is None:
        # Unreachable in practice: the wait was pending a moment ago and
        # an extension does not settle it.  It is answered rather than
        # left open, so that a future change cannot turn this into a
        # route that answers 200 without an answer in it.
        raise HTTPException(
            500,
            {
                "error": "wait_row_missing",
                "detail": f"the wait {item!r} has no row in the read model",
            },
        )

    return JSONResponse(
        status_code=200,
        content={
            "plan_id": row["plan_id"],
            "item_id": row["item_id"],
            "remaining_seconds": row["remaining_seconds"],
            "extensions_count": row["extensions_count"],
        },
    )


@router.post("/api/scheduler/{plan_id}/waits/{item_id:path}/terminate")
def terminate_wait(plan_id: str, item_id: str) -> JSONResponse:
    """Give up on one waiting item.

    The wait is over: it leaves the panel's waiting list, the question
    it asked is settled, and an answer that arrives afterwards is
    refused rather than accepted.

    A wait that is over cannot be given up on twice.  That is a 409: the
    operator changed their mind, and the endpoint does not — a second
    termination would leave two of them in the audit for one wait.
    """
    # The id is admitted through the shared guard: ``_plan_dir`` is the
    # one place a request-supplied id may become a path, and it refuses
    # a traversal with 400.  That answer is the guard's own and it is
    # left alone — a malformed id is a bad request, not a missing plan.
    _server._plan_dir(plan_id)

    item = _checked_item_id(item_id)

    with _wait_lock(plan_id):
        records = _wait_records(plan_id)
        record = records.get(item)
        if record is None:
            raise HTTPException(
                404,
                {
                    "error": "no_such_wait",
                    "detail": f"there is no waiting item {item!r} in this plan",
                },
            )
        if _status_of(record) != PENDING:
            raise HTTPException(
                409,
                {
                    "error": "wait_not_pending",
                    "detail": (
                        f"the wait {item!r} is {record.get('status')!r}, and "
                        "only a pending wait can be terminated"
                    ),
                },
            )

        with _hitl_store() as store:
            registry = _registry_of(plan_id, records, store=store)
            registry.terminate(item, operator=_WAIT_OPERATOR)

    # The wait is gone from the panel's waiting list, so the cached read
    # model is stale now.
    invalidate_scheduler_state_cache()

    return JSONResponse(
        status_code=200,
        content={
            "plan_id": plan_id,
            "item_id": item,
            "status": "terminated",
        },
    )


# ---------------------------------------------------------------------------
# The requirement book, and the deadline the panel adjusts
# ---------------------------------------------------------------------------
#
# The finishing stage judges a plan against a **requirement book** —
# ``plans/{id}/postprocess.json`` — and the operator panel needs two
# ways into it: read the book and write it back, and put a waiting
# item's deadline where the operator says it should be.
#
# The book is written by one file and one file only
# -------------------------------------------------
# The plan's own directory holds more than the book: the progress file
# of a round that is running, the free-form companion, the plan's own
# tasks.  Every one of them belongs to somebody else, and the
# architecture gives the book exactly one file (decision point 3).  A
# write that reached past that file would change the criteria of a
# round that is already running — so the write-back is limited to
# ``postprocess.json``, and a book the loader would refuse is not
# written at all.
#
# An edit during a round belongs to the next round
# -------------------------------------------------
# The stage freezes the book when it starts: this round's criteria are
# the book as it stood at that moment, and the fingerprint the progress
# file carries does not move because a file next to it changed.  The
# next freeze reads the new content.
#
# The deadline
# ------------
# The deadline is **one field**, and the panel has two verbs for it:
# ``extend`` pushes it out, and the adjustment below puts it where the
# operator says it should be.  Both write the same field of the same
# durable record, both are refused for a wait that is not pending any
# more (409), and both refuse a number of seconds that is not a number
# of seconds (422).
#
# Why the plan id is carried whole
# --------------------------------
# The routes below take the plan id as a **path** segment, so that a
# malformed id reaches the handler and is refused by the shared guard
# with its own 400 — a bad request, not a missing endpoint.  A route
# that could not carry the id would answer 404, and "there is no such
# endpoint" is the wrong sentence for "that is not a plan id".


#: The longest remaining time one adjustment may ask for, in seconds.
#:
#: The same thirty days an extension is capped at.  A wait is due in a
#: week, so an adjustment is normally an hour or a day; thirty days is
#: the point where "give this wait more time" stops being an adjustment
#: and becomes a new wait.
_MAX_REMAINING_SECONDS: int = _MAX_EXTEND_SECONDS


class SetDeadlineRequest(BaseModel):
    """The body of ``PATCH /api/scheduler/{plan_id}/waits/{item_id}/deadline``.

    The number of seconds is declared ``Any`` on purpose, for the same
    reason the extension's is: a typed ``int`` would let pydantic
    *coerce* ``"3600"`` into ``3600``, and a request that says
    ``"3600"`` is not a request that says a number of seconds — it is a
    request that says a string, and the answer to it is a refusal, not
    a guess.
    """

    remaining_seconds: Any


def _checked_remaining_seconds(value: Any) -> int:
    """The number of seconds one adjustment may ask for.

    A refusal (422) rather than a guess.  A negative number, a
    fraction, a string, a boolean and a number too large to be a wait
    are five different mistakes, and none of them may be rounded into
    an answer: a deadline that was not asked for is a wait that lasts
    longer than the operator agreed to.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise HTTPException(
            422,
            {
                "error": "invalid_remaining_seconds",
                "detail": (
                    f"the number of seconds must be a whole number, got "
                    f"{value!r}"
                ),
            },
        )
    if value <= 0:
        raise HTTPException(
            422,
            {
                "error": "invalid_remaining_seconds",
                "detail": (
                    f"the number of seconds must be positive, got {value}"
                ),
            },
        )
    if value > _MAX_REMAINING_SECONDS:
        raise HTTPException(
            422,
            {
                "error": "invalid_remaining_seconds",
                "detail": (
                    f"the number of seconds must not be more than "
                    f"{_MAX_REMAINING_SECONDS}, got {value}"
                ),
            },
        )
    return value


def _checked_spec(document: Any) -> Spec:
    """The requirement book as it stands, or a refusal.

    The book is judged by the loader the finishing stage itself reads
    (:func:`postprocess.spec.load_spec`), so an edit the stage would
    refuse is refused here too — and the refusal is the loader's own
    message, which names the entry that is wrong.  A book has many
    entries and the loader rejects exactly one of them at a time, so
    "the book is illegal" would tell the author nothing.

    The candidate is loaded from a **temporary directory**, so a book
    that is refused never reaches the plan's own file: the file on
    disk is still the book the running round froze.

    Args:
        document: The book as the request carried it.

    Returns:
        The loaded book — its entries, validated.

    Raises:
        HTTPException: 422 when the document is not a legal
            requirement book.
    """
    with tempfile.TemporaryDirectory(prefix="pdt-spec-check-") as scratch:
        candidate = Path(scratch) / SPEC_FILENAME
        candidate.write_text(
            json.dumps(document, ensure_ascii=False), encoding="utf-8"
        )
        try:
            return load_spec(scratch)
        except SpecError as exc:
            raise HTTPException(
                422,
                {"error": "invalid_spec", "detail": str(exc)},
            ) from exc


def _write_spec(path: Path, document: Any) -> None:
    """Write the requirement book, atomically.

    The book goes to a temporary file **in the plan's own directory**
    and is then renamed over the target with ``os.replace``.  Two
    things follow from that, and both are the point: a reader sees
    either the previous book or the new one — never half of one — and
    a write that fails leaves the previous book in place, complete and
    parseable.

    Args:
        path: The book's own path.
        document: The book, as it is to be written.
    """
    payload = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)

    handle_fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f"{path.name}.", suffix=".tmp"
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(handle_fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        # The rename never happened: the previous book is untouched.
        # The temporary file is best-effort cleanup — its absence must
        # not mask the failure that got us here.
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


@router.get("/api/scheduler/{plan_id:path}/postprocess-spec")
def get_postprocess_spec(plan_id: str) -> JSONResponse:
    """Show one plan's requirement book.

    The book is shown **as it is**: the editor is how an illegal book
    gets fixed, so the answer is the file's own content — not a
    prettified copy of it, and not the criteria the loader happens to
    understand.  A plan with no book answers 404: there is nothing to
    show, and that is not a failure of the server.
    """
    path = _server._plan_dir(plan_id) / SPEC_FILENAME

    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise HTTPException(
            404,
            {
                "error": "no_such_spec",
                "detail": f"the plan {plan_id!r} has no requirement book",
            },
        ) from None
    except (OSError, UnicodeDecodeError) as exc:
        raise HTTPException(
            500,
            {"error": "spec_unreadable", "detail": str(exc)},
        ) from exc

    try:
        document = json.loads(raw)
    except ValueError as exc:
        raise HTTPException(
            500,
            {
                "error": "spec_unreadable",
                "detail": f"the requirement book is not valid JSON: {exc}",
            },
        ) from exc

    return JSONResponse(status_code=200, content=document)


@router.put("/api/scheduler/{plan_id:path}/postprocess-spec")
def put_postprocess_spec(plan_id: str, body: Any = Body(...)) -> JSONResponse:
    """Write one plan's requirement book back.

    The book is judged by the loader the finishing stage itself uses, so
    an edit the stage would refuse is refused here — and a refused edit
    writes nothing, which leaves the book on disk exactly as the
    running round froze it.

    The write is limited to **one file**: ``postprocess.json``.  The
    progress file of a running round, the free-form companion and the
    plan's own tasks are none of this endpoint's business, and the
    write-back does not touch them.

    The answer carries the fingerprint of the book that was written —
    the version the **next** round will freeze.  It says nothing about
    the round that is running: that one kept the criteria it started
    with.
    """
    plan_path = _server._plan_dir(plan_id)

    spec = _checked_spec(body)
    _write_spec(plan_path / SPEC_FILENAME, body)

    # The book is what the finishing stage judges the plan against, and
    # the finishing stage's own summary rides on the read model — so the
    # cached read model is stale now.
    invalidate_scheduler_state_cache()

    frozen = freeze(spec)
    return JSONResponse(
        status_code=200,
        content={
            "plan_id": plan_id,
            "spec_sha256": frozen.spec_sha256,
            "items": len(frozen.spec.items),
        },
    )


@router.patch("/api/scheduler/{plan_id:path}/waits/{item_id:path}/deadline")
def set_wait_deadline(
    plan_id: str, item_id: str, body: SetDeadlineRequest
) -> JSONResponse:
    """Put one waiting item's deadline where the operator says.

    The extension pushes the deadline **out**; this puts it where the
    operator says it should be — a wait that is due in a week may be cut
    to two days, or pushed out to a month.  Both are the same field of
    the same durable record, so the second one starts from what the
    first one wrote.

    The answer says the deadline that was written down and how much
    time is left on it, measured from the moment the deadline was set.

    A wait that is over cannot have its deadline moved.  That is a 409
    and not a 404: the item is known, and the wait is simply not
    pending any more.
    """
    # The id is admitted through the shared guard: ``_plan_dir`` is the
    # one place a request-supplied id may become a path, and it refuses
    # a traversal with 400.  That answer is the guard's own and it is
    # left alone — a malformed id is a bad request, not a missing plan.
    _server._plan_dir(plan_id)

    seconds = _checked_remaining_seconds(body.remaining_seconds)
    item = _checked_item_id(item_id)

    with _wait_lock(plan_id):
        records = _wait_records(plan_id)
        registry = _registry_of(plan_id, records)
        # The registry is the lifecycle's own view of the plan, and it
        # leaves out a record it cannot speak about — a kind of wait
        # outside its vocabulary, a deadline that is not a moment.  Such
        # a record is not a waiting item, so it is answered the way an
        # item that was never created is answered.
        try:
            record = registry.get(item)
        except WaitError:
            raise HTTPException(
                404,
                {
                    "error": "no_such_wait",
                    "detail": f"there is no waiting item {item!r} in this plan",
                },
            ) from None
        if record["status"] != PENDING:
            raise HTTPException(
                409,
                {
                    "error": "wait_not_pending",
                    "detail": (
                        f"the wait {item!r} is {record['status']!r}, and "
                        "only a pending wait can have its deadline moved"
                    ),
                },
            )

        # One moment, one deadline: the time left on the answer is the
        # number of seconds that were asked for, not a second reading
        # of a clock that has moved on since.
        now = datetime.now(timezone.utc)
        deadline = now + timedelta(seconds=seconds)
        registry.set_deadline(item, deadline, operator=_WAIT_OPERATOR)

    # The deadline is one of the waiting rows the read model carries, so
    # the cached read model is stale now.
    invalidate_scheduler_state_cache()

    return JSONResponse(
        status_code=200,
        content={
            "item_id": item,
            "deadline": deadline.isoformat(),
            "remaining_seconds": seconds,
        },
    )