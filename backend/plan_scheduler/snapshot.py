"""backend.plan_scheduler.snapshot — the scheduler's single read model.

One snapshot, read by everybody
-------------------------------
The operator panel, the LUI and the API all have to answer the same
three questions: *what is running*, *what is waiting*, and *why is it
waiting*.  If each of them answered from its own copy of the facts,
the panel and the LUI would disagree, and the operator would have no
way of telling which of the two is telling the truth.

So the facts are read once, in one place, and the answer is assembled
here.  This module **writes nothing**: it takes the state of a tick and
returns the document the panel renders and the LUI reports.  Every
decision it makes is a presentation decision — the order of a list, the
number on a position, the word on a reason — and none of them is a
scheduling decision.

The order is not this module's
------------------------------
The queue comes out sorted by :func:`plan_scheduler.queue.queue_key` —
the same function the admission check sorts by — and the module does
not own a second comparator.  A second comparator would be a second
answer to "who runs next", and the operator's only way of finding out
which answer the scheduler was using would be to watch a plan start in
the wrong order.

The reasons are not this module's either
----------------------------------------
A reason is a label the policy attaches to a decision, and the panel
maps it to a piece of text.  The vocabulary is closed — it is
:data:`plan_scheduler.policy.REASONS` — and a reason outside it is not
rendered as it stands: it falls back to a word the panel knows how to
draw.  The panel is never handed a label it cannot display, and it is
never handed one that means something else.

The phase is passed on as it is
-------------------------------
A phase says what a plan is *doing* — executing, repairing,
verifying — and it is the routing layer's own word: the plan's
``plan_routing.current_phase``, read by the facts and carried on the
row the engine writes into the state.  The snapshot does not know the
phase vocabulary: the machine value is passed on as it is, and the
label beside it is the one table's word — :func:`plan_state.phase_label`
— so a phase cannot be called two different things on two screens.

A row that carries no phase says ``None``.  A state written before the
phase existed is a normal thing to read, and answering "I don't know"
is the right answer to it — raising here would take the whole read
model down over a field that is allowed to be absent.

The cards are one list of the plans that are in play
---------------------------------------------------
The scheduler page used to be three tables: the plans that are
running, the ones that are waiting, and the ones that are over.  The
cards are **one** list — ``plans`` — with a group field, ``span``, on
every row: there is one list, one row shape and one card template, and
one read behind all of them.

The list holds the plans that are **still in play**, and the group each
of them is drawn in comes from the visibility control point
(:func:`plan_visibility.scheduler_span`) — the same place the sidebar
and the detail page ask.  A plan that is over **and done** and older
than the finished window is not drawn in a group of its own: it is not
drawn.  A plan that is over but **not done** — a failed or a stopped
one — is drawn in the attention group, because the operator is the one
who has to deal with it.  A plan that **finished successfully and
recently** is drawn in the finished group, so that the operator can
still see what just worked.  Every row also carries the plan's
``lifecycle``, so a consumer can tell which side of the workflow the
plan is on without deriving it a second time.

A folded card shows four things — the plan's name, what the plan is
doing, how long it has been running, and whether it occupies capacity
— and **all four come out of the same read**.  A card whose phase came
from one read and whose runtime came from another would show two
moments at once, and nothing on the page would say so.

The runtime on a card is the **plan** clock, never the slot clock: the
slot clock starts again from zero whenever the scheduler restarts, and
a card that showed zero for a plan that has been working for half an
hour would tell the operator the plan has just started.

Which plans are in scope
------------------------
A plan belongs to the scheduler's scope when it carries **one** of the
three facts the scheduler already reads — a task, an execution, a
verification — or when it is not still in a creation phase.  Only a
creation phase with none of the three drops out of the page, and the
criterion is a function of those facts and of nothing else.

The scope decides the **cards** and nothing else.  It is a projection:
the plan is still there, the fleet still counts it the way the fleet
counts every plan, and the count the panel draws is the same before
the filter and after it.  A filter that counted as it went would move
the number on the page every time a leftover came and went, and the
operator would have no way of telling that the number had moved.

It never looks at a plan's *name*, because a name does not say whether
a plan has done anything: the leftovers of finished work and the plans
of real work are the same shape, and a filter that could tell them
apart by their names would not know a newly created leftover from a
newly created real plan either.  The trade-off is written into the
rule: **an empty card is cheaper than a hidden plan the scheduler may
be working on**, so everything outside the creation set stays visible.

The creation set is :data:`plan_state.CREATION_PHASES` — the phase
vocabulary's own statement of what "still creating" means, in one
place, so that the question has one answer wherever it is asked.

The shape is closed
-------------------
The document has exactly thirteen keys: ``capacity``, ``queue_length``,
``over_capacity``, ``queue``, ``running``, ``plans``, ``counts``,
``fleet``, ``waiting``, ``parked``, ``framework_fixes``, ``stopping``
and ``generated_at``.  A field that appears without being declared is a
field the panel cannot render and the LUI cannot rely on, so adding one
is a decision and not an accident.  The seven lists are always lists —
an empty scheduler produces seven empty lists, never seven ``null``s,
because ``null`` would be a second answer to "how many are waiting".

The counts are the population
-----------------------------
The ``counts`` block says how many plans there are: the total, how
many of them are still in play, how many are over, and how many sit
in each phase.  It is read off the **whole** set of plan facts,
before the view that draws the cards filters anything out, so it does
not move when a plan ends — the cards say what is in play, and this
says how many plans are there.

The fleet is handed on, not counted here
----------------------------------------
The ``fleet`` block is the fleet's own reading, built once by
:mod:`plan_scheduler.fleet` and put on the state by the engine.  It is
**passed on** here — value by value, every field of it — because a
second count is a second answer to "how many plans are working", and
the panel would have no way of telling which of the two answers the
scheduler was using.

The count the panel draws beside it — ``capacity.used`` — is that
same number: it is **assigned** from the fleet's ``plan_count`` and
computed nowhere else.  The two appear side by side in one document,
so a consumer that reads one and a consumer that reads the other would
otherwise be told two different numbers.

A state that carries no fleet reading — an idle scheduler, a state
written before the fleet existed — gets a reading **built here**, out
of the numbers the state does carry: the capacity, the queue and the
count of working plans.  The reading is a complete one, so the shape
of the document does not depend on whether the scheduler was running:
a caller does not have to branch on "is there anything to show" before
it can read the answer, and a panel that polls an idle scheduler is
not left guessing what an absent number means.  A state that carries
**half** a reading is completed the same way — the fields it does not
name are filled in, and the fields it does name win.

The three numbers the reading carries are the state's own: the count
of working plans is the count of working plans, the load is that same
count — it is the only number there is when there is no per-plan
reading to sum — and the entries are that same count, which is the
lower bound :mod:`plan_scheduler.fleet` documents: a working plan
holds at least one entry.  The reading is built by the fleet module
like every other reading, so the two booleans are decided in the one
place that decides them, and the count is never clamped.

The waiting list is the operator's own answer
---------------------------------------------
The document had six keys until the panel could not show what the
operator was waiting for: the queue's reason column said 「等待人工回
答」 and stopped there — no question, no time left, no way of telling
one waiting plan from another.  The waiting list is that answer
spelled out, and the key set was widened **explicitly** rather than
loosened into a subset: a subset assertion would let the next key in
without anybody deciding to add it.

The waiting row is a closed shape too
-------------------------------------
A waiting row carries exactly eleven keys — the plan, the item, the
kind of wait, the question, the deadline, the time left, whether the
wait can still be pushed out, how many times it has been, the source
the wait was asked under and the pull request it is about.  A twelfth
key would be a field the panel cannot draw, so the row is pinned the
same way the document is.

The last three keys are the **review fields**: the source the
finishing stage asked the question under, the number of the pull
request the question is about and the link to it.  They are passed on
as the record wrote them, and a record that carries none of them
answers the empty source and an unknown pull request — a wait written
before the fields existed is still a row the reader can read.

The time left is counted, not guessed
------------------------------------
``remaining_seconds`` is measured against the **tick's own clock** —
the moment the state carries — and not against the wall clock, so two
reads of the same state say the same thing and the countdown on the
panel does not jump between two reads nobody asked for.  A deadline
that has passed answers zero: the panel counts down, and a countdown
below zero would be showing a time that does not exist.

The terminal summary comes from the report
------------------------------------------
The finishing stage's report — ``postprocess_report.json`` — is the
terminal truth: the panel's terminal area, the failure notification and
the resume entry point all read it.  The summary is that same truth
with three of its fields, so the panel and the report cannot tell the
operator two different stories.

It is a **read**, like the rest of this module: it starts no
subprocess, opens no database and writes nothing.  It is also not a
key of the document above — the summary belongs to the plan entry the
terminal area shows, not to the scheduler's own facts — so it is built
by its own function, :func:`postprocess_summary`, and attached to a
plan entry by :func:`with_postprocess`.

The four new keys were added; the six did not move
---------------------------------------------------
The document used to carry six keys, and the six were a closed
contract pinned by three tests.  ``plans``, ``fleet``, ``waiting`` and
``parked`` were added beside them and not instead of one of them: the
names, the types and the meanings of the other six are unchanged, and
the rows of the queue and of the running line keep their key sets.  A
reader written against the six keys is still reading a document it was
written for — it finds more keys, which is what a backward-compatible
addition looks like.

The ninth key is the framework-fix lane's own column
---------------------------------------------------
The document carries a ninth key: ``framework_fixes``.  It is the
framework-fix lane's own plans — the ones the routing layer says are
``plan_kind="framework_fix"`` — and the four ordinary lists do **not**
name them: a repair plan is in the framework-fix column or in the
ordinary one, never in both.  A panel that showed the same plan twice
would show the operator two different things.

The partition is projected from the lane's own tables — the routing
row, the registry, the attach table and the merge lease.  Those facts
are **read by the layer that owns the connection** and handed over on
the state (``framework_fix_facts``); this module consumes them and
opens nothing itself, so the read model stays a projection of the
state.  Every entry carries the ``display_state`` the framework-fix
lane's own read model projects
(:func:`framework_fix.read_model.project_display_state`), so the panel,
the notification and this document cannot tell the operator three
different stories about one plan.

Every entry carries the state's **label** beside the state too
(``display_label``).  The words are the server's — the lane's own table
for the four states that are not phases, the one phase table for
``blocked_on_framework_fix`` and for the phases a repair plan falls back
to — so the badge on the panel writes down a word instead of the raw
token, and a state nobody knows reads as the server's own fallback word
rather than as an English code.

The key is always there: no repair plan is an **empty list**, not a
missing key.  A caller that walks the column must not have to ask
whether the column exists first.

The parked row is not a queued row
----------------------------------
A parked plan is neither running nor waiting: it holds no slot and it
is in no line, so it is in neither of the two lists above.  Its row
therefore has its own shape — the plan, the side that stopped, the
round, the reason and the phase — and the reason it carries is the
quota layer's own word rather than the queue policy's, because a
parked plan stopped for want of provider capacity and not for want of
a slot.

The tenth key is ``stopping``
------------------------------
A plan that is asked to pause leaves the running line **before** it
comes back: the stop is a request the worker has not answered yet, and
in that gap the plan is in neither the running line nor the queue.  The
``stopping`` list is that gap made visible — one row per command the
scheduler has **accepted and not answered yet**.

The rows come from the **command log**, which the engine reads and
hands over in the state's ``stopping`` key: a command is written the
moment it is taken, with the outcome it has *so far* (``accepted``),
and it is turned into ``applied`` or ``failed`` only once the worker
has answered.  A command that is still ``accepted`` is therefore a
command that is still in flight.

The age is measured against the **tick's own clock**, like the waiting
countdown, so two reads of the same state say the same thing.  A
timestamp that cannot be read answers ``None`` instead of dropping the
row: the operator has to see that the plan is stopping even when the
moment it was taken is unreadable.


The queue row names its plan
----------------------------
A queued plan is a plan, and a row of numbers does not say which one it
is.  The queue row therefore carries the plan's own name and the
facts' answer to "may it start now" — the two the panel needs to show
the plan and to act on it.  A row that carries neither reads as the
empty name and as due: a plan nothing has been scheduled for is due,
because nothing holds it back.

The running row has two clocks
------------------------------
A running plan is measured twice, and the two numbers answer different
questions.  ``elapsed_sec`` is the **slot** clock — the time since the
scheduler took the plan's slot; it is measured against the tick, so it
starts again from zero whenever the scheduler restarts.
``running_sec`` is the **plan** clock — the time since the plan itself
started, measured from ``plan_execution.started_at``.

The eviction rule is applied to the slot clock and to nothing else: a
plan is protected for ``M`` seconds from the moment its slot was
taken, and a rule read off the plan clock would let a scheduler
restart make every long-running plan immediately evictable.  The panel
draws the plan clock — that is what 「已运行」 promises — and reads the
flag the backend decided.

The two flags are the same statement read twice
-----------------------------------------------
``over_capacity`` is true exactly when ``used`` is greater than the
total, and ``evictable`` is true exactly when the plan's **slot** time
has reached ``M``.  Both are computed from the numbers the panel shows
beside them, so a flag can never contradict the number it sits next
to.

The running row names the plan's weight
---------------------------------------
A running plan is not merely present: it is holding a slot, and when
a slot has to be given up the running plans are compared by the
**priority** the caller gave them — the one that stands last in the
line goes first.  The row therefore carries that number, read off the
state as it is.  The queued rows have always carried it, so a panel
that could show the order of the plans *waiting* but not of the plans
*running* was answering half the question.

The number is read, not invented: a row that carries no usable
priority — a slot written before the column existed, a ``NULL``, a
value that is not a number — reads as ``0``, the ordinary weight every
plan without a stated priority stands at.

The capacity says where it came from
-----------------------------------
The scheduler's capacity comes from one of two places: the
configuration file, or the operator's runtime override.  The snapshot
does not decide which one is in charge — the engine does, when it
reads the state — and it only says which one it was, so that the
panel can mark a number the operator set as an override and leave a
number that came from the file alone.

A state that names no source is read as ``config``: the configured
capacity is the ordinary case, and the override is the one that has to
be announced.  A source that *is* named is passed on as it is — the
snapshot does not rewrite a word it does not recognise, because the
layer that wrote it chose that word on purpose.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

from plan_state import CREATION_PHASES, phase_label

# The visibility control point, and the phase classification it asks
# about.
#
# The card read model used to answer "is this plan still in play?" on
# its own, with a phase table of its own.  It does not any more:
# ``plan_visibility`` is where that question is answered now, and
# ``plan_lifecycle`` is where a phase is classified — so the scheduler
# page, the sidebar and the detail page cannot drift apart.
try:  # pragma: no cover - 两条路径等价，取先成功的那条
    from plan_lifecycle import classify, is_active
except ImportError:  # pragma: no cover
    from backend.plan_lifecycle import classify, is_active  # type: ignore

try:  # pragma: no cover - 两条路径等价，取先成功的那条
    from plan_visibility import PlanFacts, scheduler_span
except ImportError:  # pragma: no cover
    from backend.plan_visibility import PlanFacts, scheduler_span  # type: ignore

# The runtime and the capacity words are the progress view's own: the
# card and the detail panel describe the same plan, so they must say
# the same things about it.  The duration formatter is the view's too —
# it is imported under its private name on purpose: a second formatter
# here would be a second answer to "how long has this plan been at
# it", and the two answers would drift the first time one of them is
# edited.
from plan_status import (
    CAPACITY_FREE_LABEL,
    CAPACITY_OCCUPIED_LABEL,
    NEVER_RAN_LABEL,
    CapacityView,
    RuntimeView,
    _format_duration,
)

# The terminal truth of the finishing stage: the report the stage wrote
# is read here, so the panel's terminal area and the report cannot tell
# the operator two different stories.
from postprocess.report import read_report

from quota_resume import KIND_EXECUTION, QUOTA_PARK_REASON

from config_paths import resolve_plans_dir

try:  # pragma: no cover - 两条路径等价，取先成功的那条
    from framework_fix.read_model import (
        DISPLAY_STATE_LABELS,
        project_display_state,
    )
except ImportError:  # pragma: no cover
    from backend.framework_fix.read_model import (  # type: ignore
        DISPLAY_STATE_LABELS,
        project_display_state,
    )

from .config import DEFAULT_CAPACITY, DEFAULT_MIN_RUNTIME_SECONDS
from .fleet import build_fleet_metrics
from .policy import REASONS
from .queue import FRAMEWORK_FIX_KIND, queue_key

__all__ = [
    "build",
    "framework_fix_view",
    "in_scheduler_scope",
    "postprocess_summary",
    "with_postprocess",
    "CAPACITY_SOURCE_CONFIG",
    "CAPACITY_SOURCE_OVERRIDE",
    "DEFAULT_CAPACITY_SOURCE",
    "FRAMEWORK_FIXES_KEY",
    "KIND_ALL",
    "KIND_FRAMEWORK_FIX",
    "KIND_PLANS",
    "POSTPROCESS_KEYS",
    "STOPPING_KEYS",
    "WAITING_KEYS",
]


#: The reason a queued plan falls back to when the state carries a word
#: the policy does not know.  It is a word from the closed vocabulary,
#: and it says the one thing that is true of every queued plan: it is
#: waiting, and the thing it is waiting for is a slot.
DEFAULT_QUEUE_REASON = "waiting_for_slot"

#: The capacity came from the configuration file — the standing
#: setting, the one that is in charge unless an operator says
#: otherwise.
CAPACITY_SOURCE_CONFIG = "config"

#: The capacity came from the operator's runtime override — the number
#: that is in force right now.
CAPACITY_SOURCE_OVERRIDE = "override"

#: The source a state that names none is read as.  The configured
#: capacity is the ordinary case; the override is the one that has to
#: be announced.
DEFAULT_CAPACITY_SOURCE = CAPACITY_SOURCE_CONFIG

#: The group a card is drawn in: the plans that are working.
SPAN_RUNNING = "running"

#: The group a card is drawn in: the plans that are waiting.
SPAN_QUEUED = "queued"

#: The group a card is drawn in: the plans that did not finish
#: successfully and that the operator has to deal with — a failed or a
#: stopped plan, one whose verification round gave up, one whose
#: post-processing could not finish.
SPAN_ATTENTION = "attention"

#: The group a card is drawn in: the plans that are over.
SPAN_TERMINAL = "terminal"

#: The group a card is drawn in: the plans that **finished successfully
#: and recently**.  The window and the operator's clear are the control
#: point's business — this module only names the answer it gives.
SPAN_FINISHED = "finished"

#: The order the groups come out in — working first, waiting second,
#: the ones that need attention third, and the ones that just finished
#: last.
#: It is the order the operator reads them in, and it is written down
#: here so that the list and the page cannot disagree about it.
#:
#: The third group is the one that needs a decision: the plans that
#: did not finish successfully.  They are drawn after the plans that
#: are getting on with the work — but they are drawn at all, because a
#: plan nobody can see is a plan nobody can deal with.
#:
#: The fourth group is the one that remembers: the plans that finished
#: successfully and are still recent enough to be worth remembering.
#: They are drawn last of all, because work that is still going on —
#: and work that needs a decision — comes first.
#:
#: The fifth name is the one the card read model used to have: the
#: plans that are over.  The order still names it, because the page
#: still knows the word — but no card is drawn in it any more: a plan
#: that is over and done is not in play, and a plan that is not in
#: play has no group — except the two the control point names: the one
#: that did not finish successfully (attention) and the one that
#: finished successfully and recently (finished).  The control point
#: decides that, not this module.
SPAN_ORDER: Tuple[str, ...] = (
    SPAN_RUNNING,
    SPAN_QUEUED,
    SPAN_ATTENTION,
    SPAN_FINISHED,
    SPAN_TERMINAL,
)

#: The waiting row's eleven keys — the shape the panel draws.  A row
#: that carried a twelfth key would be a field the panel cannot render,
#: so the shape is closed here as firmly as the document's own.  The
#: last three are the review fields: the source the wait was asked
#: under and the pull request it is about.
WAITING_KEYS = frozenset(
    {
        "plan_id",
        "item_id",
        "wait_type",
        "question",
        "deadline",
        "remaining_seconds",
        "extendable",
        "extensions_count",
        "source",
        "pr_number",
        "pr_url",
    }
)

#: The stopping row's four keys — the shape the panel draws.  The row
#: names the plan and the action, says when the command was taken and
#: how long ago that was; a fifth key would be a field the panel cannot
#: render.
STOPPING_KEYS = frozenset(
    {
        "plan_id",
        "action",
        "since",
        "age_seconds",
    }
)

#: The terminal summary's three keys — the report's own fields, under
#: the names the panel reads them by.
POSTPROCESS_KEYS = frozenset({"spec_sha256", "terminal_status", "item_verdicts"})

#: The key the framework-fix lane's plans live under.  It is a key of the
#: document beside the four ordinary lists: the panel renders it as its
#: own column, and the ordinary lists do not name the lane's plans.
FRAMEWORK_FIXES_KEY = "framework_fixes"

#: The kinds of plan the API can be asked for.  The vocabulary is
#: closed: a word outside it cannot be answered, so it is a 422 rather
#: than a quiet ``all``.
KIND_ALL = "all"
KIND_PLANS = "plans"
KIND_FRAMEWORK_FIX = "framework_fix"

#: The wait statuses that are **settled**.  A wait that is not pending
#: any more cannot be extended: its deadline is a deadline nobody is
#: watching any more.
SETTLED_WAIT_STATUSES = frozenset({"answered", "terminated", "failed"})

#: The fields that mark a row as a wait record rather than a queued
#: plan.  The engine's own ``waiting`` key means "plans waiting for a
#: slot", and those rows must not be shown as waits.
_WAIT_MARKERS = ("item_id", "wait_type", "question", "deadline", "extensions")


# ---------------------------------------------------------------------------
# Reading the state
# ---------------------------------------------------------------------------


def _field(row: Any, name: str, default: Any = None) -> Any:
    """Read ``name`` out of ``row``, falling back to ``default``.

    A row is read the same way whatever shape it has: a mapping answers
    ``get``, anything else answers ``getattr``.  A value that is present
    but ``NULL`` reads as the default — for the snapshot's purposes an
    unset field and an absent one mean the same thing.
    """
    getter = getattr(row, "get", None)
    if callable(getter):
        value = getter(name, default)
    else:
        value = getattr(row, name, default)
    return default if value is None else value


def _number(value: Any, default: float) -> float:
    """Return ``value`` as a number, or ``default`` when it is not one.

    A number the snapshot cannot read is a number it cannot compare,
    and guessing would be worse than saying "not known": the plan is
    then treated as young, which protects it rather than evicting it.
    """
    if isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _epoch(value: Any) -> Optional[float]:
    """Return ``value`` as epoch seconds, or ``None`` when it is not a time.

    Three shapes are understood — epoch seconds, a ``datetime`` and an
    ISO-8601 string — because the slot table stores its stamp as text
    while the state the tick builds carries a number.  ``None`` means
    "this is not a time I can read", and a moment that cannot be read
    cannot be subtracted from anything.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, datetime):
        moment = value if value.tzinfo is not None else value.replace(
            tzinfo=timezone.utc
        )
        return moment.timestamp()
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    return None


def _entries(state: Any, name: str) -> List[Any]:
    """Return the state's list under ``name``, or an empty list.

    A state that carries nothing is a normal thing to read — an
    idle scheduler has no queue and nothing running — so a missing or
    unreadable list is an empty list and not an error.
    """
    value = _field(state, name, [])
    try:
        return list(value)
    except TypeError:
        return []


def _now_iso() -> str:
    """Return the current moment the way the state database writes it.

    The format is the database's own: UTC, to the second, with the
    ``Z`` the timestamps are stored with.  The snapshot is read by a
    panel and by an LUI, and both have to be able to tell when it was
    made.
    """
    return (
        datetime.fromtimestamp(time.time(), tz=timezone.utc)
        .replace(microsecond=0)
        .strftime("%Y-%m-%dT%H:%M:%SZ")
    )


# ---------------------------------------------------------------------------
# The two lists
# ---------------------------------------------------------------------------


def _phase(row: Any) -> Optional[str]:
    """Return the phase the plan is in, or ``None`` when it has none.

    The phase is the routing layer's word and it is passed on as it
    is — the snapshot does not know the phase vocabulary, and the label
    a human reads is worked out further up.

    A row that carries no phase answers ``None``: a state written
    before the phase existed is a normal thing to read, and "I don't
    know" is the right answer to it.
    """
    return _field(row, "phase", None)


def _reason(row: Any) -> str:
    """Return the reason a queued plan is waiting, from the closed vocabulary.

    A reason the policy did not decide is not passed on: the panel maps
    a reason to a piece of text, and a word it has never heard would
    be rendered as a blank or as the word itself.  The fallback is a
    word from the vocabulary, so the panel is always able to draw what
    it is given.
    """
    value = _field(row, "reason", DEFAULT_QUEUE_REASON)
    if isinstance(value, str) and value in REASONS:
        return value
    return DEFAULT_QUEUE_REASON


def _promote_order(row: Any) -> Optional[int]:
    """Return the promotion number of a queued plan, or ``None``.

    ``None`` means the plan was never promoted, and the panel shows it
    as "not promoted" rather than as a number.
    """
    value = _field(row, "promote_order", None)
    if value is None:
        return None
    return int(_number(value, 0.0))


def _queue_view(state: Any) -> List[Dict[str, Any]]:
    """Return the queue as the panel reads it.

    The rows are sorted by the production comparator — the one the
    admission check uses — and the position of each row is its place in
    that order, counting from one.  The panel does not sort anything
    itself; what it renders is what the scheduler will actually do.

    A row names the plan it is about and says whether that plan may
    start now.  The two are passed on as they are: the name is the
    plan's own, and the flag is the facts' answer, read as due when the
    row does not carry one — a plan nothing has scheduled for is due,
    because nothing holds it back.

    The row also carries the phase — what the plan is doing — as it
    is.  A row without one says ``None`` rather than dropping the
    field, because the field is part of the row's shape and a row
    that sometimes has it and sometimes does not is a shape the panel
    cannot rely on.
    """
    rows = sorted(_entries(state, "queue"), key=queue_key)

    return [
        {
            "position": position,
            "plan_id": str(_field(row, "plan_id", "")),
            "seq": int(_number(_field(row, "seq", 0), 0.0)),
            "priority": int(_number(_field(row, "priority", 0), 0.0)),
            "promote_order": _promote_order(row),
            "due": bool(_field(row, "due", True)),
            "reason": _reason(row),
            "phase": _phase(row),
        }
        for position, row in enumerate(rows, start=1)
    ]


def _started_text(value: Any) -> Optional[str]:
    """Return the plan's own start stamp as it was written, or ``None``.

    The stamp is passed on as it was written — surrounding whitespace
    aside, the snapshot does not rewrite what it cannot read, and a row
    that carries a stamp nobody can parse still shows the operator that
    stamp.  A missing stamp and a blank one both answer ``None`` —
    there is nothing to show.
    """
    if not isinstance(value, str):
        return None
    return value.strip() or None


def _started_epoch(text: Optional[str]) -> Optional[float]:
    """Return the plan's own start time as epoch seconds, or ``None``.

    The stamp is a **naive local time** string: the execution route
    writes it with ``datetime.now().isoformat()``, and the very same
    string is what ``/api/system/active`` reports.  It is read here the
    way it was written — as local time — because a reader that assumed
    UTC would move every plan's start by exactly the offset it guessed,
    and on a machine that is not on UTC the number on the panel would
    be wrong by that much, always, and in the same direction.

    A stamp that carries its own offset is read with that offset: it
    says which zone it is in, so there is nothing to guess.  A stamp
    that cannot be read at all answers ``None`` — the caller then says
    "not known" rather than making a number up.
    """
    if not text:
        return None
    raw = text
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        # A naive stamp is local time — the machine's own zone, which
        # is the zone the writer used.  This is the same rule
        # ``shutdown_checkpoint`` applies to the same stamps.
        try:
            parsed = parsed.astimezone()
        except (OverflowError, OSError, ValueError):
            return None
    try:
        return parsed.timestamp()
    except (OverflowError, OSError, ValueError):
        return None


def _completed_epoch(value: Any) -> Optional[float]:
    """Return the plan's completion time as epoch seconds, or ``None``.

    The stamp is the routing row's own last-save stamp, and it is read
    the way it was written: a stamp that carries its own offset is read
    with that offset, and a **naive** stamp is read as **local time** —
    the machine's own zone, which is the zone the writer used.  That is
    the rule :func:`_started_epoch` applies to the very same stamps,
    and a reader that assumed UTC would move every finished plan by
    exactly the offset it guessed.

    A stamp that cannot be read answers ``None``: the caller then says
    "not known", and a plan whose completion time nobody knows is not
    drawn — the conservative direction, because a plan that finished
    long ago is the one the finished group must not dig out.
    """
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        try:
            parsed = parsed.astimezone()
        except (OverflowError, OSError, ValueError):
            return None
    try:
        return parsed.timestamp()
    except (OverflowError, OSError, ValueError):
        return None


def _running_view(state: Any, now: float, min_runtime: float) -> List[Dict[str, Any]]:
    """Return the running plans as the panel reads them.

    The elapsed time is measured against the moment the state carries —
    the tick's own clock — and not against the wall clock, so two reads
    of the same state say the same thing.  The flag beside it is the
    threshold applied to that very number, which is what makes the two
    impossible to contradict each other.

    A slot whose moment cannot be read is treated as young: it is
    protected rather than evicted, because a plan that is wrongly
    interrupted is worse than a plan that is wrongly protected.

    The row carries a second clock as well — the time since the plan
    itself started — and the two are not two readings of the same fact.
    ``elapsed_sec`` is the **slot** clock: it is measured from the
    moment the slot was acquired, so it starts again from zero
    whenever the scheduler restarts.  ``running_sec`` is the **plan**
    clock: it is measured from ``plan_execution.started_at``, so it
    keeps counting across a restart and says how long the plan has
    really been at it.  The eviction rule is applied to the slot clock
    and to nothing else — a plan is protected for ``M`` seconds from
    the moment its slot was taken, and a rule read off the plan clock
    would let a scheduler restart make every long-running plan
    immediately evictable.

    The row carries the plan's **priority** as well: the weight the
    caller gave it, which is what the eviction rule compares the
    running plans by.  It is read as it is — the sign is kept, and a
    row that carries no usable number reads as ``0``.

    The row carries the phase as well — what the plan is doing, in the
    routing layer's own words — and a row without one says ``None``.
    The phase is what tells the panel that "running" is not one thing
    but several: a plan executing and a plan repairing both hold a
    slot, and the operator has to be able to tell them apart.

    """
    view: List[Dict[str, Any]] = []

    for row in _entries(state, "running"):
        acquired = _epoch(_field(row, "acquired_at", None))
        elapsed = 0 if acquired is None else int(max(0.0, now - acquired))
        # The plan's own clock — measured from the start stamp, not
        # from the slot.  A stamp that cannot be read leaves the plan
        # clock unknown (``None``) rather than borrowing the slot
        # clock's number: the panel falls back to it on its own, and a
        # reader here that quietly filled the gap would be reporting a
        # plan's age in a unit it does not have.
        started_at = _started_text(_field(row, "started_at", None))
        started = _started_epoch(started_at)
        running = None if started is None else int(max(0.0, now - started))
        view.append(
            {
                "plan_id": str(_field(row, "plan_id", "")),
                "acquired_at": acquired,
                "elapsed_sec": elapsed,
                "running_sec": running,
                "started_at": started_at,
                # The eviction rule reads the **slot** clock, never the
                # plan clock: the protection is measured from the
                # moment the slot was acquired.
                "evictable": elapsed >= min_runtime,
                "workspace": _field(row, "workspace", None),
                # The weight the caller gave the plan — the number the
                # eviction rule compares the running plans by.  Read as
                # it is; a row without a usable one reads as ``0``,
                # the ordinary weight.
                "priority": int(_number(_field(row, "priority", 0), 0.0)),
                # What the plan is doing, in the routing layer's own
                # words — a row without one says ``None``.
                "phase": _phase(row),
            }
        )

    return view


def _parked_view(state: Any) -> List[Dict[str, Any]]:
    """Return the parked plans as the panel reads them.

    A parked plan is neither running nor waiting: it holds no slot, so
    the running line does not name it, and it is in no line, so the
    queue does not name it either.  It stopped for want of provider
    capacity, and it is the one plan an operator has to be able to see
    — it will start again by itself once the window opens.

    The row says which plan it is (``plan_id``), which side of it
    stopped (``kind`` — execution or verification), which verification
    round it stopped in (``round``), why it stopped (``reason``) and
    what it is doing (``phase``).

    The **reason** is passed on as it is, and it is deliberately not
    read through the queue's own fallback: ``waiting_for_quota`` is
    not in the queue policy's closed vocabulary, and mapping it there
    would tell the operator that a plan parked for quota is waiting for
    a *slot* — a different fact, and a wrong one.  The phase travels
    as it is too, for the same reason the other rows' phases do: a
    label is the routing layer's business.

    A field the row does not carry answers its default.  The defaults
    come from the quota layer, which owns that vocabulary: a park has
    exactly one reason — the plan is waiting for quota — so a row that
    names none is read as that one, and the word is the quota layer's
    own constant rather than a second spelling of it here.  A row
    that names no kind is read as the execution side, which is the side
    the facts report first when a plan is parked on both.  The round
    is zero and the phase is ``None``.

    The order is the one the state carries: the facts hand the parked
    plans over in plan-id order, and the snapshot owns no second
    ordering of its own for plans that are not competing for a slot.
    """
    return [
        {
            "plan_id": str(_field(row, "plan_id", "")),
            "kind": str(_field(row, "kind", KIND_EXECUTION)),
            "round": int(_number(_field(row, "round", 0), 0.0)),
            "reason": str(_field(row, "reason", QUOTA_PARK_REASON)),
            "phase": _phase(row),
        }
        for row in _entries(state, "parked")
    ]


# ---------------------------------------------------------------------------
# The cards
# ---------------------------------------------------------------------------


def _card_phase(row: Any) -> str:
    """Return the phase the card shows, as the routing layer wrote it.

    The value is passed on as it is: the card carries the phase
    **beside** its label, so a consumer may branch on the machine value
    and render the Chinese one.  A row without a phase answers the
    empty string — the card's phase is a string, always, and a missing
    one is "no phase", not a ``None`` every consumer has to
    special-case.
    """
    value = _field(row, "phase", None)
    return value if isinstance(value, str) else ""


def _card_plan_name(row: Any, plan_id: str) -> str:
    """Return the name the card shows for a plan.

    The facts carry no title today, so the name is the plan's own id:
    a card without a name is a card the operator cannot pick out of a
    list of ids.  A row that does carry a title passes it on.

    Only the row is read.  The name is not looked up anywhere else and
    the snapshot does not open a database connection — a name read from
    somewhere else would be a second read of the same plan, and the two
    reads could disagree.
    """
    for key in ("plan_name", "title"):
        value = _field(row, key, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return plan_id


def _occupied_plan_ids(state: Any) -> Set[str]:
    """Return the plans that hold compute right now.

    This is the set the capacity number is counted from: the number the
    panel draws beside the cards (``capacity.used``) is the size of the
    fleet's plan count, and the fleet's count is the size of the live
    plan set — the plans that hold compute, by the facts' own answer
    unioned with the processes' own.

    The card's ``occupied`` flag says whether **this** plan is one of
    them, so the flag and the number are read out of the same set and
    cannot disagree: a plan that is not in it holds nothing, and says
    so.

    A state that carries no live plan set — an idle scheduler, a state
    written before the set existed — falls back to the running line,
    which is what the capacity number itself falls back to.
    """
    live = _field(state, "live_plan_ids", None)
    if isinstance(live, (list, tuple, set, frozenset)):
        return {
            cleaned
            for cleaned in (str(plan_id).strip() for plan_id in live)
            if cleaned
        }
    return {
        cleaned
        for cleaned in (
            str(_field(row, "plan_id", "")).strip()
            for row in _entries(state, "running")
        )
        if cleaned
    }


def _verification_running_of(row: Any) -> Optional[bool]:
    """Return the fact the facts reader wrote about the round.

    Three answers, and only three: ``True`` (the round is running),
    ``False`` (the round is over) and ``None`` (nobody knows).  A row
    that carries anything else says nothing about the round, so it is
    read as "not known" — and a plan nobody can read about is grouped
    the way it was before the fact existed.
    """
    value = _field(row, "verification_running", None)
    if isinstance(value, bool):
        return value
    return None


def _verification_stopped_of(row: Any) -> bool:
    """Return the fact the facts reader wrote about the loop's stop.

    One answer: ``True`` when the row says the verification **loop** was
    stopped — by the operator, or because it gave up — and ``False``
    otherwise, including for a row that says nothing about it.  A row
    that carries something that is not a yes-or-no answer says nothing
    about the loop, so it is read as "not stopped" — and a plan nobody
    can read about is grouped the way it was before the fact existed.
    """
    return bool(_field(row, "verification_stopped", False))


def _visibility_facts(row: Any, phase: str, now: Optional[float] = None) -> PlanFacts:
    """Return the plan's facts, as the visibility control point reads them.

    The facts are gathered here — out of the row the reader wrote, and
    out of the phase the card shows — and handed to
    :func:`plan_visibility.scheduler_span` as a **value**.  The control
    point reads nothing else: no clock, no database, no plan name, so
    the answer cannot depend on when it was asked.

    Only the facts this read model actually has are gathered: the
    phase, the two sides a plan may hold, the archived flag when the
    row carries one, the state of the plan's verification round and
    whether its loop was stopped, and — for a plan that finished — when
    it finished and whether the operator has cleared it.  A field that
    is not there reads as absent — which is what the control point
    already treats as "not known".

    The moment the question is asked is handed over as a fact too
    (``now``), because the finished window is measured against it: the
    control point reads no clock, and the state this read model is
    built from carries the moment every card is described by.
    """
    return PlanFacts(
        phase=phase,
        has_verification=bool(_field(row, "has_verification", False)),
        has_execution=bool(_field(row, "has_execution", False)),
        verification_running=_verification_running_of(row),
        verification_stopped=_verification_stopped_of(row),
        archived_flag=bool(_field(row, "archived_flag", False)),
        completed_at=_completed_epoch(_field(row, "completed_at", None)),
        cleared=bool(_field(row, "cleared", False)),
        now=now,
    )


def _card_span(row: Any, phase: str, now: Optional[float] = None) -> str:
    """Return the group the card is drawn in.

    The group comes from the **visibility control point** — the one
    place that answers "is this plan still in play, and if it is, is it
    working, waiting, does it need a decision, or did it just finish?"
    — and this function only names that answer in the vocabulary the
    scheduler page draws in.

    The control point has the groups: the plans that are working (the
    ones that hold a side, or whose phase says they are executing), the
    plans that are waiting, the plans that did not finish successfully
    and need the operator to deal with them, and the plans that
    finished successfully and are still recent enough to be worth
    remembering.

    The answer is still a **string** here, because that is the contract
    this function has always had: a caller that asks about a plan that
    is not in play reads ``terminal`` rather than ``None``, and the card
    list drops those plans before a card is ever built for them.
    """
    return scheduler_span(_visibility_facts(row, phase, now)) or SPAN_TERMINAL


def _plan_clock_start(value: Any) -> Optional[float]:
    """Return the plan's own start as epoch seconds, or ``None``.

    A stamp that carries its own offset is read with that offset; a
    naive stamp is read as local time, because that is the zone the
    writer used — the same rule the rest of this module applies to
    the very same stamps.  A start that cannot be read answers
    ``None``: the caller then says "not known" rather than making a
    number up.
    """
    if isinstance(value, str):
        return _started_epoch(_started_text(value))
    return _epoch(value)


def _card_runtime(
    row: Any,
    plan_id: str,
    now: float,
    plan_starts: Mapping[str, str],
) -> Dict[str, Any]:
    """Return the card's runtime — the **plan** clock.

    The plan clock counts from the plan's own start
    (``plan_execution.started_at``), so it keeps counting across a
    scheduler restart.  The slot clock — the time since the scheduler
    took the plan's slot — is not read here at all: a restart resets
    it to zero, and a card that showed zero for a plan that has been
    working for half an hour would tell the operator the plan has just
    started.

    The start is read from the facts row, and from the ledger's row
    for the same plan when the facts row does not repeat it — the two
    carry the very same stamp, and the ledger's row is the one place
    the plans that are working are named.

    ``has_run`` answers "has this plan ever run", and it is answered
    by the **presence of the plan clock** — never by the value of a
    duration.  A plan that never ran has no start, so it has no
    elapsed time either: ``elapsed_sec`` is ``None`` and the label is
    the dash.  Zero is a legal reading of "started less than a second
    ago", and a sentinel that collides with a real reading is a
    sentinel that makes consumers guess.
    """
    started = _plan_clock_start(_field(row, "started_at", None))
    if started is None:
        started = _plan_clock_start(plan_starts.get(plan_id))

    if started is None:
        return RuntimeView(
            elapsed_sec=None,
            label=NEVER_RAN_LABEL,
            has_run=False,
        ).to_dict()

    elapsed = int(max(0.0, now - started))
    return RuntimeView(
        elapsed_sec=elapsed,
        label=_format_duration(elapsed),
        has_run=True,
    ).to_dict()


def _card_capacity(row: Any, occupied_ids: Set[str]) -> Dict[str, Any]:
    """Return the card's capacity occupancy.

    A plan occupies capacity when it **holds compute right now** — when
    it is one of the plans the capacity ledger counts (see
    :func:`_occupied_plan_ids`).  The number the panel draws beside the
    cards is the size of that very set, so the flag and the number are
    read out of one set and cannot disagree.

    A plan that used to hold a side — an execution row, a verification
    row — and holds nothing now is **free**: the rows outlive the work
    they were written for.  A plan that was stopped, or whose
    verification round gave up, holds nothing, and saying 「占用」 beside
    it was a claim about a slot it does not hold.
    """
    plan_id = str(_field(row, "plan_id", "")).strip()
    occupied = bool(plan_id) and plan_id in occupied_ids
    return CapacityView(
        occupied=occupied,
        label=CAPACITY_OCCUPIED_LABEL if occupied else CAPACITY_FREE_LABEL,
    ).to_dict()


def _card_row(
    row: Any,
    now: float,
    plan_starts: Mapping[str, str],
    occupied_ids: Set[str],
) -> Dict[str, Any]:
    """Return one card row, as the panel draws it.

    The row carries the four things a folded card shows — the plan's
    name, its phase, how long it has been running and whether it
    occupies capacity — and it carries the group the card is drawn in.
    Every one of them comes out of the same read, so the card cannot
    show two moments at once.

    The **eighth** key is the plan's lifecycle — ``active`` or
    ``terminal`` — taken from the classification the control point
    already used.  It is on the row so that a consumer does not have to
    derive it a second time, and derive it differently.

    The keys are the eight the contract declares.  A field that appears
    without being declared is a field the panel cannot render, and a
    field that is declared and never filled is a field every consumer
    has to special-case.
    """
    plan_id = str(_field(row, "plan_id", ""))
    phase = _card_phase(row)

    return {
        "plan_id": plan_id,
        "plan_name": _card_plan_name(row, plan_id),
        "span": _card_span(row, phase, now),
        "phase": phase,
        "label": phase_label(phase),
        "runtime": _card_runtime(row, plan_id, now, plan_starts),
        "capacity": _card_capacity(row, occupied_ids),
        "lifecycle": classify(phase).value,
    }


def _plan_starts(state: Any) -> Dict[str, str]:
    """Return the plan's own start for every plan the ledger holds.

    The ledger's row carries the plan's start for the plans that are
    working — the very same stamp the facts carry — and it is read
    here so that a plan whose facts row does not repeat the stamp
    still knows how long it has been at it.
    """
    starts: Dict[str, str] = {}
    for row in _entries(state, "running"):
        plan_id = str(_field(row, "plan_id", ""))
        started = _field(row, "started_at", None)
        if plan_id and isinstance(started, str) and started.strip():
            starts[plan_id] = started
    return starts


def _plans_view(state: Any, now: float) -> List[Dict[str, Any]]:
    """Return the cards, in the order the panel draws them.

    The facts travel on the state the panel's request reads, so the
    cards are described by the same moment as the rest of the read
    model.  A state that carries no facts carries no cards: an idle
    scheduler is a normal thing to look at, not an error.

    Two filters decide what becomes a card, and they answer two
    different questions:

    * the scheduler's **scope** — the leftovers of finished work drop
      out of the page, and the plans that did something stay.  The
      scope is the one named criterion, read from the facts
      themselves; nothing here knows a plan by its name;
    * the **span** — a plan that is not in play is not drawn.  A plan
      that is over keeps its execution row, and a plan the fast lane
      refused to import keeps one too, so the row alone would keep
      both of them on the page: a finished plan drawn beside the
      working ones, and a plan that will never run drawn as work in
      progress.  The control point says which plans are in play, and
      the ones it does not name are not drawn.  The two it names that
      are not in play are the plan that did not finish successfully: it
      is drawn in the attention group, because the operator is the one
      who has to deal with it; and the plan that finished successfully
      and recently, which is drawn in the finished group so that the
      operator can still see what just worked.

    The filter decides the cards and nothing else: the fleet reading
    and the count beside it are the same before the filter and after
    it, because neither of them is computed here.

    The list comes out grouped — working first, waiting second, the
    ones that need attention third and the ones that just finished
    last — and the order inside a group is the order the facts were
    read in, which is the plan id order.
    The grouping is a **stable** sort, so the plans of one group keep
    the order they came in.

    The cards' **occupancy** is read out of the state as well: it is
    the set of plans that hold compute right now, which is the very set
    the capacity number beside them is counted from.  The card and the
    number are therefore the same reading of one set, and a card cannot
    claim a slot the number does not count.
    """
    plan_starts = _plan_starts(state)
    occupied_ids = _occupied_plan_ids(state)
    rows = [
        _card_row(row, now, plan_starts, occupied_ids)
        for row in _entries(state, "plan_facts")
        if in_scheduler_scope(row)
        and scheduler_span(_visibility_facts(row, _card_phase(row), now))
        is not None
    ]
    rows.sort(key=lambda card: SPAN_ORDER.index(card["span"]))
    return rows


def _counts_view(state: Any) -> Dict[str, Any]:
    """Return the population the cards are a view of.

    The cards are a **projection**: the plans that are in play, and
    only those.  A reader that asked "how many plans are there" of the
    cards would be asking the wrong question of the right answer — the
    number of plans in play is not the number of plans, and it falls
    every time a plan finishes, without anything having happened.

    So the population is counted here, off the **whole** facts, before
    any filter runs: every plan the facts carry is counted, the ones
    that are over and the ones that never did anything included.  The
    cards and the counts are then two readings of the same facts, and
    they cannot disagree about how many plans exist — only about which
    of them are drawn.

    ``active`` is decided by :func:`plan_lifecycle.is_active`, the one
    place a phase is classified, so the count and the card cannot
    disagree about whether a plan is still in play.  ``terminal`` is
    what is left over — the total minus the active ones — because a
    plan that is neither in play nor over is a plan that is over.

    ``by_phase`` files the plans under the phase they name.  A plan
    that names none — no phase at all, or a phase that is not a word —
    is still a plan and is still counted in the total, but there is no
    phase to file it under, so it is not in ``by_phase``.

    The classifier is asked once per **distinct** phase rather than
    once per plan: the warning it writes for a word nobody knows is a
    reminder, and a reminder repeated for every plan that carries the
    word is noise.
    """
    entries = _entries(state, "plan_facts")

    by_phase: Dict[str, int] = {}
    judged: Dict[Optional[str], bool] = {}
    active = 0

    for entry in entries:
        raw = _field(entry, "phase", None)
        # A phase that is not a word is not a phase; it is read as the
        # absence of one, which is what the lifecycle reads too.
        phase = raw if isinstance(raw, str) else None

        if phase is not None and phase.strip():
            by_phase[phase] = by_phase.get(phase, 0) + 1

        if phase not in judged:
            judged[phase] = is_active(phase)
        if judged[phase]:
            active += 1

    total = len(entries)
    return {
        "total": total,
        "active": active,
        "terminal": total - active,
        "by_phase": by_phase,
    }


def _state_used(state: Any) -> int:
    """Return the number of working plans the state itself carries.

    The state's own count is the number of plans that are working — the
    facts and the process unioned, one plan counted once.  A state that
    names no count is read as the number of running rows, which is the
    count it can be read off without being told.
    """
    running = len(_entries(state, "running"))
    return int(_number(_field(state, "used", running), float(running)))


def _fleet_view(
    state: Any,
    *,
    total: int,
    queue: int,
    now: float,
) -> Dict[str, Any]:
    """Return the fleet's reading, as the state carries it.

    The reading is built once, by :mod:`plan_scheduler.fleet`, and put
    on the state by the engine.  It is **passed on** here — every field
    of it, value by value — because a second count is a second answer
    to "how many plans are working", and the panel would have no way
    of telling which of the two answers the scheduler was using.

    A state that carries **no** fleet reading — an idle scheduler, a
    state written before the fleet existed, a caller that asked the
    read model for a state of its own — gets a reading **built here**
    instead, out of the numbers the state does carry: the capacity,
    the queue and the count of working plans.  The reading is a
    complete one — every field the panel reads is there — so the shape
    of the document does not depend on whether the scheduler was
    running, and a panel that polls an idle scheduler is not left
    guessing what an absent number means.

    A state that carries **half** a reading — a fleet that names the
    plan count and nothing else, the shape a state written by an
    older engine has — is completed the same way: the fields it does
    not name are the ones the reading built here stands in for, and a
    field that is named but **empty** is a hole rather than a reading.
    What the state does name wins, value by value, so a complete
    reading still comes back untouched.

    The three numbers the reading carries are the state's own: the
    count of working plans is the count of working plans, the load is
    that same count (it is the only number there is when there is no
    per-plan reading to sum) and the entries are that same count too —
    which is the lower bound :mod:`plan_scheduler.fleet` documents: a
    working plan holds at least one entry.

    The reading is built by :func:`plan_scheduler.fleet.build_fleet_metrics`
    like every other reading, so ``over_capacity`` and ``high_load``
    are decided in the one place that decides them, and the count is
    never clamped: seven plans against six slots is seven.
    """
    fleet = _field(state, "fleet", None)
    has_reading = isinstance(fleet, Mapping) and "plan_count" in fleet

    # The count the reading stands at.  A state that carries a reading
    # of its own says how many plans are working; a state that carries
    # none says it in its own numbers.
    plan_count: Optional[int] = None
    if has_reading:
        named = fleet.get("plan_count")
        if named is not None:
            plan_count = int(_number(named, 0.0))
    if plan_count is None:
        plan_count = _state_used(state)

    metrics = build_fleet_metrics(
        live_ids=(),
        count=plan_count,
        ledger_used=int(_number(_field(state, "ledger_used", 0), 0.0)),
        capacity=total,
        queue=queue,
        agent_load=plan_count,
        active_entries=plan_count,
        now=datetime.fromtimestamp(float(now), tz=timezone.utc),
    )
    reading = metrics.to_dict()

    if has_reading:
        # The state's own reading wins, field by field: it is the
        # reading the engine built, and it is handed on value by value.
        # The fields it does not name are the ones the reading above
        # filled in, and a field that is named but **empty** is a hole
        # rather than a reading — the filled-in value stands there.
        for key, value in fleet.items():
            if value is not None:
                reading[key] = value
    return reading


# ---------------------------------------------------------------------------
# Which plans are in scope
# ---------------------------------------------------------------------------


def in_scheduler_scope(facts: Mapping[str, Any]) -> bool:
    """Return whether a plan's facts put it in the scheduler's scope.

    The criterion is **data facts, and only data facts**: a plan is in
    scope when it carries a task, an execution or a verification — any
    one of the three is enough — or when its phase is not a creation
    phase.  A creation phase with none of the three is the shape of a
    leftover: a plan that never got past its own first phase and never
    did anything, and it is the only shape that drops out of the page.

    The three facts are an **"or"**, and each clause is load-bearing:

    * ``task_count`` — a plan whose tasks were generated but which has
      not started yet carries no execution row and no verification row.
      Dropping this clause hides exactly the plans the scheduler is
      about to pick up, and a hidden real plan is worse than a leftover
      card.
    * ``has_execution`` — a plan that is executing is a plan the
      scheduler is working on.
    * ``has_verification`` — a plan that is verifying is holding a slot
      too, and is just as much the scheduler's business.

    A task counts whatever its status is.  The question is "did this
    plan ever generate work", not "how much work is left", so a voided
    or a failed task counts the same as a completed one.

    Outside the creation set nothing is hidden: ``queued`` is the
    scheduler's inbox, ``waiting_for_quota`` and the execution and
    verification phases are what the scheduler is working on,
    ``verification_plan_review`` is a decision the operator owes, and
    the terminal phases are the operator's history.  A phase nobody
    knows is kept as well — the conservative direction, since the
    vocabulary may grow a word this function has not heard of, and an
    empty card is cheaper than a hidden plan.

    A field that is not there reads as zero or False, and a phase that
    is not there reads as a phase nobody knows: a facts row that is
    missing something is not an error, and the answer is still an
    answer.

    Args:
        facts: the facts of one plan, as the reader writes them — the
            ``phase``, the ``task_count``, the ``has_execution`` and the
            ``has_verification``.  Every one of them may be absent.

    Returns:
        Whether the plan belongs to the scheduler's scope.  It is a pure
        function of the facts: no clock, no database, no plan name.
    """
    phase = _field(facts, "phase", None)
    task_count = _number(_field(facts, "task_count", 0), 0.0)
    has_execution = bool(_field(facts, "has_execution", False))
    has_verification = bool(_field(facts, "has_verification", False))

    # Any one of the three facts puts the plan in scope.
    if task_count > 0 or has_execution or has_verification:
        return True

    # A phase that is not a name is not a creation phase.
    if not isinstance(phase, str):
        return True

    # Everything outside the creation set stays visible.
    return phase not in CREATION_PHASES


# ---------------------------------------------------------------------------
# The waiting list
# ---------------------------------------------------------------------------


def _is_wait_record(row: Any) -> bool:
    """Whether a row is a wait record rather than a queued plan.

    The engine's own ``waiting`` key means "the plans that are waiting
    for a slot", and those rows carry a plan, a priority and a
    sequence — none of the fields a wait carries.  A row that names an
    item, a kind of wait, a question, a deadline or a set of
    extensions is a wait, whatever list it was found in.
    """
    return any(_field(row, marker, None) is not None for marker in _WAIT_MARKERS)


def _wait_rows(state: Any) -> List[Any]:
    """The finishing stage's waits, as the state carries them.

    The waits are read from ``waits`` — the key that says what they
    are.  A state that lists them under ``waiting`` is read as well,
    but only the rows that are wait records: the engine's ``waiting``
    key means something else entirely, and showing its queued plans in
    the panel's waiting block would be a second answer to "what is
    waiting".
    """
    rows = list(_entries(state, "waits"))

    for row in _entries(state, "waiting"):
        if _is_wait_record(row) and row not in rows:
            rows.append(row)

    return rows


def _deadline_text(value: Any) -> Optional[str]:
    """The wait's deadline as the text the panel shows.

    The stamp is passed on as it was written — the registry writes it
    in ISO-8601 — and a stamp that is not text at all is read as
    "unknown" rather than guessed at.
    """
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, datetime):
        return value.isoformat()
    return None


def _remaining_seconds(deadline: Optional[str], now: float) -> int:
    """How much time is left on a wait, in whole seconds.

    The countdown is measured against the tick's own clock, so two
    reads of the same state say the same thing.  A deadline that has
    passed answers **zero** and never a negative number: the panel
    counts down, and a countdown below zero would be showing a time
    that does not exist.

    A deadline that cannot be read answers zero as well.  The wait is
    then not known to have time left, and the number the panel shows
    is the one the wait's own record can support.
    """
    moment = _epoch(deadline)
    if moment is None:
        return 0
    return int(max(0.0, moment - now))


def _extendable(row: Any) -> bool:
    """Whether the wait's deadline can still be pushed out.

    A wait is extendable exactly while it is **pending** — the same
    rule the extend action itself applies.  A record that carries no
    status is read as a live wait: the registry always writes one, and
    a record without one is not a settled wait.
    """
    status = _field(row, "status", None)
    if not isinstance(status, str) or not status.strip():
        return True
    return status.strip().lower() not in SETTLED_WAIT_STATUSES


def _extensions_count(row: Any) -> int:
    """How many times the wait's deadline has been pushed out."""
    value = _field(row, "extensions", [])
    try:
        return len(list(value))
    except TypeError:
        return 0


def _waiting_view(state: Any, now: float) -> List[Dict[str, Any]]:
    """The finishing stage's waits, as the panel reads them.

    One row per wait, in the order the state listed them.  The row
    names the plan and the item, passes on the kind of wait and the
    question as they were written, and answers the two things the
    operator asks of a countdown: how long is left, and can it still be
    pushed out.

    The kind of wait is passed on as the record wrote it.  The registry
    refuses to create a wait with a kind outside its two-word
    vocabulary, so the record the panel is handed is already a word it
    knows — and a hand-made record that names something else is shown
    as it is, because the read model does not rewrite a word it cannot
    vouch for.

    The last three keys are the **review fields** — the source the
    wait was asked under and the pull request it is about.  They are
    passed on as the record wrote them, and a record that carries none
    of them answers the empty source and an unknown pull request: a
    wait written before the fields existed is still a row the reader
    can read.
    """
    view: List[Dict[str, Any]] = []

    for row in _wait_rows(state):
        deadline = _deadline_text(_field(row, "deadline", None))
        view.append(
            {
                "plan_id": str(_field(row, "plan_id", "")),
                "item_id": str(_field(row, "item_id", "")),
                "wait_type": str(_field(row, "wait_type", "")),
                "question": str(_field(row, "question", "")),
                "deadline": deadline,
                "remaining_seconds": _remaining_seconds(deadline, now),
                "extendable": _extendable(row),
                "extensions_count": _extensions_count(row),
                "source": str(_field(row, "source", "")),
                "pr_number": _field(row, "pr_number", None),
                "pr_url": _field(row, "pr_url", None),
            }
        )

    return view


# ---------------------------------------------------------------------------
# The framework-fix partition
# ---------------------------------------------------------------------------


def _json_object(value: Any) -> Dict[str, Any]:
    """Read a JSON column as an object.

    Anything that is not an object — a column that was never written, a
    column that holds a list, a column that holds broken JSON — is an
    empty object.  A field that cannot be read is "not known", and
    guessing a shape for it would be a second answer to whatever it
    was supposed to say.
    """
    if isinstance(value, Mapping):
        return dict(value)
    if not isinstance(value, str) or not value.strip():
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return dict(parsed) if isinstance(parsed, dict) else {}


def _plan_title(plan_id: str) -> str:
    """The plan's own title — the one line it says what it is.

    The repair plan writes its requirement into ``tasks.json`` when it
    is created.  A plan whose file cannot be read has no title: an
    empty string is a title the panel can show as "no title", and a
    made-up one would be worse.
    """
    try:
        path = resolve_plans_dir() / plan_id / "tasks.json"
        document = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — a missing title is not an error
        return ""
    if not isinstance(document, dict):
        return ""
    requirement = document.get("requirement")
    return str(requirement).strip() if requirement else ""


def _signature_summary(key: Mapping[str, Any]) -> str:
    """The signature of a defect, in the words the panel shows.

    The signature is the fingerprint's key: the error class, the first
    error line and the framework files the fix will touch.  The summary
    is the first two of them and the names of the files — one line,
    because a column that wraps is a column nobody reads.
    """
    klass = str(key.get("error_class") or "").strip()
    line = str(key.get("first_error_line") or "").strip()
    head = f"{klass}: {line}" if klass and line else (klass or line)

    raw = key.get("framework_files")
    if isinstance(raw, str):
        raw = [raw]
    files = [str(item).strip() for item in raw or [] if str(item).strip()]
    if not files:
        return head

    shown = ", ".join(files[:3])
    if len(files) > 3:
        shown = f"{shown} +{len(files) - 3}"
    return f"{head} [{shown}]"


def _display_label(state: Optional[str]) -> str:
    """The Chinese word of the state a framework-fix entry is in.

    The words are the server's, and two vocabularies stand behind one
    cell:

    * the lane's own four states — their words live in
      ``framework_fix.read_model.DISPLAY_STATE_LABELS``;
    * ``blocked_on_framework_fix`` — which is also a **phase**, so its
      word is the one the one phase table gives
      (``plan_state.PHASE_LABELS``, read through ``phase_label()``);
    * and a phase itself — a repair plan that is simply running has no
      lane state of its own, so the column falls back to the plan's own
      phase, and that phase is labelled by the same one table.

    A state nobody knows reads 「未知阶段」 — the server's own fallback
    word.  The raw token is **not** a label: it stays in the badge's
    CSS class, where the operator cannot read it as text.
    """
    word = DISPLAY_STATE_LABELS.get(state) if state else None
    if word:
        return word
    return phase_label(state)


def _partition_entry(
    plan: Mapping[str, Any], facts: Mapping[str, Any]
) -> Dict[str, Any]:
    """One entry of the framework-fix partition.

    The fields are the ones the panel and the notification both show
    (架构决策点 6): the plan and its title, the kind, where the defect
    came from, the signature in one line, the state it displays, the
    two attach counts and the PR link.

    The state is the framework-fix lane's own projection — the same
    function the notification reads — and it falls back to the plan's
    own phase when there is no special state to show.  A repair plan
    that is simply running has a state too: its phase.

    The entry carries the state's **label** beside the state itself:
    the words are the server's, so the panel writes them down instead
    of making them up — and a state nobody knows reads as a word, not
    as the raw token.
    """
    plan_id = str(plan.get("plan_id") or "")
    block = plan.get("block")
    block = dict(block) if isinstance(block, Mapping) else {}

    registry = facts.get("registry") or {}
    registry_row = registry.get(plan_id) or {}
    fingerprint = str(
        registry_row.get("fingerprint") or block.get("fingerprint") or ""
    )
    repo = str(registry_row.get("repo") or block.get("repo") or "")

    # The counts are the attach table's own — the live ones, and only
    # the live ones.  The generator's snapshot of them is the count of
    # the moment the plan was created: it is not a fallback, because it
    # stays where it is after an attachment is exhausted, and a read
    # model that answered it would say a number the table does not
    # support.
    counts = (facts.get("attaches") or {}).get(fingerprint) or {}
    blocked = int(counts.get("blocked", 0) or 0)
    registered = int(counts.get("registered", 0) or 0)

    # Where the defect came from: the plan that hit it and the round it
    # hit it in.  The hit table knows the round; the routing block
    # knows the plan.
    hit = (facts.get("hits") or {}).get(fingerprint) or {}
    source_plan_id = str(
        block.get("source_plan_id") or hit.get("plan_id") or ""
    )
    source_round = int(hit.get("round") or block.get("source_round") or 0)

    # The PR link is this plan's own: the merge slot of a repository
    # belongs to the plan that holds it, and a plan that waits for the
    # slot has no PR yet.
    lease = (facts.get("leases") or {}).get(repo) or {}
    pr_url = None
    if str(lease.get("fix_plan_id") or "") == plan_id:
        pr_url = lease.get("pr_url") or None

    display_state = project_display_state(
        {
            "current_phase": plan.get("current_phase"),
            "framework_fix": block,
        },
        registry_row or None,
    )
    if not display_state:
        display_state = str(plan.get("current_phase") or "") or None

    return {
        "plan_id": plan_id,
        "title": _plan_title(plan_id),
        "kind": FRAMEWORK_FIX_KIND,
        "source": {"plan_id": source_plan_id, "round": source_round},
        "signature_summary": _signature_summary(
            _json_object(registry_row.get("key_json"))
        ),
        "display_state": display_state,
        "display_label": _display_label(display_state),
        "attach_blocked_count": blocked,
        "attach_registered_count": registered,
        "pr_url": pr_url,
        "created_at": str(
            block.get("created_at") or registry_row.get("created_at") or ""
        ),
    }


def framework_fix_view(state: Any) -> List[Dict[str, Any]]:
    """The framework-fix partition — the lane's own plans, as the panel reads them.

    Args:
        state: the state of one tick.  The lane's facts are read from
            it, under ``framework_fix_facts``: the read model consumes
            the facts it is given and opens nothing itself.  A state
            that carries none is an empty partition.

    Returns:
        One entry per framework-fix plan, in plan-id order.  No repair
        plan is an **empty list**, not a missing key: a caller that
        walks the column must not have to ask whether the column is
        there first.
    """
    facts = _field(state, "framework_fix_facts", None)
    if not isinstance(facts, Mapping):
        facts = {}

    entries = [
        _partition_entry(plan, facts)
        for plan in (facts.get("plans") or [])
        if isinstance(plan, Mapping)
    ]
    return sorted(entries, key=lambda entry: str(entry.get("plan_id") or ""))


# The stopping list
# ---------------------------------------------------------------------------


def _since_text(value: Any) -> Optional[str]:
    """The moment the command was taken, as the text the panel shows.

    The stamp is passed on as it was written — the command log writes it
    in ISO-8601 — and a stamp that is not text at all is read as
    "unknown" rather than guessed at.
    """
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, datetime):
        return value.isoformat()
    return None


def _stopping_view(rows: Any, now: float) -> List[Dict[str, Any]]:
    """The commands that were accepted and have not been answered yet.

    One row per open command, in the order the rows were given.  The
    row names the plan and the action, says when the command was taken
    and how long ago that was.

    The age is measured against the **tick's own clock** — the moment
    the state carries — so two reads of the same state say the same
    thing, exactly like the waiting countdown.

    A timestamp that cannot be read costs the row its age and nothing
    else: the answer is ``None`` and the row is still there.  Dropping
    it would hide the very thing the row exists to show — that the
    plan is stopping.
    """
    view: List[Dict[str, Any]] = []

    for row in rows or []:
        taken = _field(row, "created_at", None)
        moment = _epoch(taken)
        view.append(
            {
                "plan_id": str(_field(row, "plan_id", "")),
                "action": str(_field(row, "action", "")),
                "since": _since_text(taken),
                "age_seconds": None if moment is None else float(now - moment),
            }
        )

    return view


def _open_command_rows(state: Any) -> List[Any]:
    """The open commands the state carries.

    They are read from the state's ``stopping`` key — the name the
    document gives them — and from ``open_commands``, the name the
    store's own reader gives them.  A state that carries neither is an
    empty list: nothing has been accepted and left unanswered, which is
    the ordinary case.
    """
    for name in ("stopping", "open_commands"):
        rows = _entries(state, name)
        if rows:
            return rows
    return []


# ---------------------------------------------------------------------------
# The snapshot
# ---------------------------------------------------------------------------


def build(state: Any) -> Dict[str, Any]:
    """Assemble the scheduler's read model from the state of one tick.

    Args:
        state: the state of a tick — the capacity, where the capacity
            came from, how many plans hold a slot, the moment the tick
            read, the runtime a plan is protected for, the queued plans,
            the running ones, the plan facts, the framework-fix lane's
            facts and the fleet's reading.  A state that carries nothing
            at all is read as an idle scheduler rather than as an error.

    Returns:
        The document the panel renders and the LUI reports.  Its keys
        are exactly ``capacity``, ``queue_length``, ``over_capacity``,
        ``queue``, ``running``, ``plans``, ``counts``, ``fleet``,
        ``waiting``, ``parked``, ``framework_fixes``, ``stopping`` and
        ``generated_at``.  The capacity block carries the number, its
        source and the number of plans waiting — ``total``, ``used``,
        ``source`` and ``queue``; the waiting list carries one row per
        wait, with the question and the time left on it, the parked list
        carries the plans stopped for want of provider capacity, and the
        stopping list carries the commands that were accepted and have
        not been answered yet.

        The ``counts`` block carries the population the cards are a
        view of: every plan the facts carry, counted before the view
        filters anything out — ``total``, ``active``, ``terminal`` and
        ``by_phase``.

        The framework-fix lane's own plans are in their own column and
        in **no** other one: a repair plan is either in the
        framework-fix partition or in the ordinary lists — the queue,
        the running one, the cards and the two lists below — never in
        both.
    """
    total = int(
        _number(_field(state, "capacity", DEFAULT_CAPACITY), DEFAULT_CAPACITY)
    )

    # Where the number came from — the override or the configuration.
    # A state that names no source is read as the configured capacity,
    # and a source that is named is passed on as it is.
    source = _field(state, "capacity_source", DEFAULT_CAPACITY_SOURCE)
    now = _number(_field(state, "now", time.time()), time.time())
    min_runtime = _number(
        _field(state, "min_runtime_seconds", DEFAULT_MIN_RUNTIME_SECONDS),
        DEFAULT_MIN_RUNTIME_SECONDS,
    )

    # The framework-fix lane's own column — read first, because the
    # ordinary lists are filtered by it.
    partition = framework_fix_view(state)
    fix_ids = {str(entry.get("plan_id") or "") for entry in partition}

    # The queue is read **once**: the document's own ``queue`` rows,
    # the ``queue_length`` beside them and the number of plans waiting
    # inside the capacity block are three names for one reading, and
    # three counts of the same queue would be three answers to "how
    # many are waiting".  The lane's own plans are not in it — they
    # are in their own column and in no other one.
    queue = [
        row for row in _queue_view(state) if row["plan_id"] not in fix_ids
    ]
    running = [
        row
        for row in _running_view(state, now, min_runtime)
        if row["plan_id"] not in fix_ids
    ]
    parked = [
        row for row in _parked_view(state) if row["plan_id"] not in fix_ids
    ]
    waiting = [
        row for row in _waiting_view(state, now) if row["plan_id"] not in fix_ids
    ]

    # The fleet's reading, passed on as it is.  It is the only place
    # the number of working plans comes from, so the count the panel
    # draws beside it is **that** number and not another one.  The
    # capacity and the queue are read **before** it, so a reading
    # built here — for a state that carries none — is built out of
    # the very numbers the rest of the document carries.
    fleet = _fleet_view(state, total=total, queue=len(queue), now=now)

    # The used count is the fleet's plan count — assigned, not
    # recomputed.  The two numbers appear side by side in one
    # document, so a consumer that reads one and a consumer that reads
    # the other must not be told two different things.
    #
    # A state that carries no fleet reading — an idle scheduler, a
    # state written before the fleet existed — falls back to the count
    # the state itself carries.
    fleet_count = _field(fleet, "plan_count", None)
    if fleet_count is None:
        used = _state_used(state)
    else:
        used = int(_number(fleet_count, 0.0))

    return {
        "capacity": {
            "total": total,
            "used": used,
            "source": source,
            # The plans waiting for a slot — read off the queue view
            # above, so this number and ``queue_length`` are the same
            # number and not two counts of the same queue.
            "queue": len(queue),
        },
        "queue_length": len(queue),
        "over_capacity": used > total,
        "queue": queue,
        "running": running,
        # The cards — one row per plan, grouped by ``span``.  They are
        # built out of the same state as the rest of the document, so
        # the four things a folded card shows all come from this one
        # read.  The lane's own plans are not among them: they are in
        # their own column and in no other one.
        "plans": [
            row
            for row in _plans_view(state, now)
            if row["plan_id"] not in fix_ids
        ],
        # The population the cards above are a view of — every plan,
        # counted before the view dropped anything.  It does not move
        # with the cards: a plan that ended is still a plan.
        "counts": _counts_view(state),
        # The fleet's reading, handed on value by value.
        "fleet": fleet,
        # The finishing stage's waits — one row per wait, with the
        # question and the time left on it.
        "waiting": waiting,
        # The plans parked for quota — the facts' answer.  A state that
        # names none is an empty list: nothing parked is a normal thing
        # to look at, and a list is an answer a caller can walk.
        "parked": parked,
        # The framework-fix lane's own plans — the panel's other column.
        # The key is always there: no repair plan is an empty list,
        # not a missing key.
        FRAMEWORK_FIXES_KEY: partition,
        # The plans that are stopping — the commands the scheduler has
        # accepted and not answered yet.  A state that names none is an
        # empty list: nothing is stopping is a normal thing to look at.
        "stopping": _stopping_view(_open_command_rows(state), now),
        "generated_at": _now_iso(),
    }


# ---------------------------------------------------------------------------
# The terminal summary
# ---------------------------------------------------------------------------


def postprocess_summary(
    plan_id: str,
    *,
    plans_dir: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """The terminal summary of a plan: what the finishing stage decided.

    The summary is three of the terminal report's own fields — the
    fingerprint of the requirement book the verdicts were judged
    against, the stage's terminal status and the items' verdicts.  It
    is read straight out of ``postprocess_report.json``, so the panel's
    terminal area and the report cannot tell the operator two different
    stories.

    Args:
        plan_id: The plan the summary belongs to.
        plans_dir: The plans root.  Defaults to the report module's own
            default, which honours the ``PDT_PLANS_DIR`` escape hatch.

    Returns:
        The summary — ``spec_sha256``, ``terminal_status`` and
        ``item_verdicts`` — or ``None`` when the plan has no report,
        which means it never reached the finishing stage.  "No report"
        is an ordinary state, not an error.

    This is a **read**: it starts no subprocess, opens no database and
    writes nothing.
    """
    report = read_report(plan_id, plans_dir)
    if report is None:
        return None

    return {
        "spec_sha256": report["spec_sha256"],
        "terminal_status": report["terminal_status"],
        "item_verdicts": list(report["items"]),
    }


def with_postprocess(
    entry: Mapping[str, Any],
    *,
    plans_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """The plan entry, carrying the terminal summary when the plan has one.

    The terminal plan area shows plan entries that already exist, and
    the summary is added to the entry rather than kept beside it: the
    panel reads one entry per plan, and a summary that lived somewhere
    else would be a second place to look for the same answer.

    Args:
        entry: The plan entry as the caller already has it.
        plans_dir: The plans root — see :func:`postprocess_summary`.

    Returns:
        A copy of the entry.  When the plan has a terminal report, the
        copy carries a ``postprocess`` key with the summary; when it has
        none, the entry is handed back unchanged — a plan that never
        reached the finishing stage has no terminal result to show.
    """
    plan_id = str(_field(entry, "plan_id", "") or _field(entry, "id", "") or "")
    result = dict(entry)

    if not plan_id:
        return result

    summary = postprocess_summary(plan_id, plans_dir=plans_dir)
    if summary is not None:
        result["postprocess"] = summary

    return result