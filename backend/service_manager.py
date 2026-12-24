"""Plan-service lifecycle owner (2026-09-18, C2 of the service-ownership work).

Why this module exists
-----------------------
C1 (:mod:`service_declaration`) gave the plan a single, authoritative
``services`` block and a way to reference those services by name. This
module is what actually *honours* that declaration: it brings each
declared service up **once** before any VP runs, and records who owns
the resulting process so the round can be unwound later (C3).

The behaviour it replaces is documented in
:mod:`service_freshness` — a regex-scraped port list, a freshness rule
that only asked "was the listener started after the last source edit?",
and a restart agent whose fast path re-exec'd whatever cmdline happened
to hold the port. On 2026-09-18 that combination blessed a ``next
start`` production build on the port a VP wanted for ``next dev``,
because "started 43s after the last edit" says nothing about *which
server flavour* is running.

Ownership rules (the part that matters)
---------------------------------------
A declared port can be held by three kinds of process, and the
response to each is deliberately different:

  1. **Ours, from this round** — recorded in the ledger (C3). Fresh →
     adopt. Stale → restart using the *declared* ``start_cmd`` (which
     is authoritative; the captured cmdline of an old process is not).
  2. **A foreign process whose cmdline matches the declaration** — a
     service the operator already had running. Adopt it if fresh;
     restart it if stale. Either way it is *not* killed unless its
     cmdline matches — see rule 3.
  3. **Our own leftover** (2026-10-25) — a process this plan's ledger
     says we started, or one that runs *our* program out of *our*
     workspace.  It is ours, so it is ours to stop: the **declared**
     port is taken back and this round's copy is started on it, so the
     effective declarations the VPs read stay valid.

     This rule exists because rule 4 alone was not enough.  The
     leftover of an earlier round of the same plan was serving another
     data plane, so every request to it answered "404 Plan not found";
     relocating around it moved *our* copy to a free port while the
     round's effective declarations kept pointing at the declared one —
     the VPs talked to the leftover.  Keeping the port stable is the
     fix; recognising the leftover is what makes it possible.
  4. **A foreign process whose cmdline does NOT match** — **relocate**.
     Nothing is killed (the same safety position
     :mod:`service_restart_agent` takes: "never kill a process you
     cannot positively identify", which is what stops this module from
     re-enacting the 2026-09-07 incident where a restart script murdered
     the backend on :8000) — but refusing outright would let someone
     else's process strand the whole round. So we start our own copy on a
     free port and point every VP at it.

     That last part is the 2026-09-18 decision: a process whose cmdline
     matches the declaration is one we started, so it may be killed;
     anything else is unknown — quite possibly started by someone else —
     and must not be touched. Rule 4 is how the round gets out of its
     way. The shape it exists for: an operator's
     ``next-server`` production build on :3000 while the plan wanted
     ``next dev`` — and the old behaviour blocked every dependent VP.

Matching is by *all* of the declaration's normalised command tokens, so
``npx next dev`` matches ``npm exec next dev`` but not ``next-server``.
See :func:`normalized_command_tokens` for why each normalisation is
there.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import (
    Any,
    Dict,
    Iterator,
    List,
    Mapping,
    MutableMapping,
    Optional,
    Sequence,
    Set,
    Tuple,
    TYPE_CHECKING,
)

from credentials import _FD_ENV_PREFIX as _SECRET_FD_ENV_PREFIX

# The unified process ledger — the same file the executor, the
# sub-agents and the tools write to. Imported flat, like every other
# ``backend/*.py`` sibling, so a project's own copy of this module
# resolves to the harness' ledger rather than to a second one.
import process_ledger
import kill_audit as _kill_audit

# The identity probe — the same reading the executor's spawn record and
# the reaper's own check use. One identity rule, not two: the record
# written here has to be the one the check can match.
from process_identity import executable_identity as _executable_identity
from process_identity import CREATE_TIME_TOLERANCE
from process_identity import probe as probe_process_identity

# The one reaper. The VP services are reaped through it, because the
# question "may I kill this pid?" has exactly one answer and this is
# where it lives: the identity check, the child-before-parent order and
# the escalation are all there, and none of them are repeated here.
from process_reaper import reap_plan
# The data-root instance lock — the one authority on "is this process the
# backend that owns this plans root?".  The sweep gate below asks it, so
# that an importer of this module (a test run, a one-off script) cannot
# signal a tree a live backend owns.
from instance_lock import holds_plans_lock
from scheduler_ownership import scheduler_holds
from service_declaration import SERVICE_HOST, ServiceDeclaration
from service_freshness import (
    DATA_PLANE_PROBE_PATH,
    DATA_PLANE_PROBE_TIMEOUT_SECONDS,
    PROTECTED_PORTS,
    PortProbe,
    http_probe,
    http_probe_url,
    newest_project_source_mtime,
    probe_port,
)

try:  # The reaper's spawn marker.  Optional: the marker is how the
    # reaper recognises a process as ours, never what makes it run, so
    # a missing module degrades to "no marker" and not to a failure.
    import orphan_reaper
except Exception:  # pragma: no cover - the marker is best-effort
    orphan_reaper = None  # type: ignore[assignment]

if TYPE_CHECKING:  # pragma: no cover - the annotation only
    # The tracked seed plans.  The module is **not** imported at
    # runtime: it is loaded from its path (see :func:`_plan_seed_module`),
    # because a flat import of a module that exists only in this tree
    # makes this one fail to load under the framework's loader.
    import plan_seed

logger = logging.getLogger(__name__)

#: The real ``subprocess.Popen``, captured at import time (2026-10-26,
#: repair-r1-47).
#:
#: The watcher polls a **child process**, and it needs the real thing
#: to do that.  A stand-in for one — the fake a test hands to
#: :func:`start_service` — answers ``poll()`` for ever, and a thread
#: that polls it would never end: the backend's own test gate refuses
#: a worker thread that outlives the test that started it.  Capturing
#: the class here keeps the check working even when
#: ``subprocess.Popen`` itself has been replaced, which is exactly what
#: those tests do.
#:
#: The same replacement is why the manager's **probes** go through
#: :func:`_run_probe` rather than through ``subprocess.run``: a recorder
#: installed to watch the service spawn must not also answer the
#: manager's questions about the operating system, and must not
#: overwrite the record of the spawn it came to watch.
_REAL_POPEN = subprocess.Popen

#: The real ``subprocess.run``, captured at import time.
#:
#: Replacing it is how a caller hands a probe a *table* instead of
#: asking the machine for one, and that is a request the probe
#: answers.  It is not the same door as :data:`_REAL_POPEN`: this one
#: hands over the answer, while replacing the ``Popen`` class would
#: take over the observation itself.
#:
#: A fake installed for ``subprocess.run`` is a legitimate seam: it
#: answers the probe with a fixture instead of asking the operating
#: system.  The manager honours such a fake — and uses it *only* when
#: one is installed, so that the probe is otherwise spawned through
#: :data:`_REAL_POPEN` rather than through whatever
#: ``subprocess.Popen`` currently names.
_REAL_RUN = subprocess.run


def _run_probe(
    argv: Sequence[str], timeout: float = 10.0
) -> Optional[Tuple[int, str, str]]:
    """Run a probe command and return ``(returncode, stdout, stderr)``.

    ``None`` means the probe could not be run at all — it is missing, it
    could not be spawned, it timed out.  A probe that ran and failed is
    reported through its return code instead, because "the tool said no"
    and "the tool never ran" mean different things to the caller.

    The probe is spawned through :data:`_REAL_POPEN` rather than through
    the module attribute ``subprocess.Popen``.  ``subprocess.run`` looks
    that attribute up when it spawns, so a test that replaced it in
    order to watch the product's own service spawn would also capture
    the manager's probes — and the probe, running *after* the spawn,
    would overwrite the very record the test came to read.  A probe is
    the product asking the operating system a question; the recorder is
    there to watch the product, not to answer for it.

    A fake installed for ``subprocess.run`` is honoured instead: it is
    the probe's *answer*, and an answer is a legitimate thing to fake.
    The two seams cannot be confused: the fake replaces the whole call,
    the recorder replaces only the spawn.

    A probe never raises, and it says *why* it could not answer: the
    failure is logged at debug level here, because the caller only
    ever sees ``None`` and would otherwise have to guess whether the
    tool was missing, refused, or slow.
    """
    runner = subprocess.run
    if runner is not _REAL_RUN:
        try:
            completed = runner(
                list(argv),
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except Exception as exc:  # noqa: BLE001 - a probe is best-effort
            logger.debug("[service_manager] %s failed: %s", argv, exc)
            return None
        return (
            int(getattr(completed, "returncode", 0) or 0),
            getattr(completed, "stdout", "") or "",
            getattr(completed, "stderr", "") or "",
        )
    try:
        completed = _REAL_POPEN(
            list(argv),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            text=True,
        )
    except Exception as exc:  # noqa: BLE001 - a probe is best-effort
        logger.debug("[service_manager] %s failed: %s", argv, exc)
        return None
    try:
        out, err = completed.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            completed.kill()
        except OSError:  # pragma: no cover - the child is already gone
            pass
        try:
            completed.communicate(timeout=timeout)
        except Exception:  # noqa: BLE001 - pragma: no cover
            pass
        logger.debug("[service_manager] %s timed out", argv)
        return None
    except Exception as exc:  # noqa: BLE001 - a probe is best-effort
        logger.debug("[service_manager] %s failed: %s", argv, exc)
        return None
    return (
        int(getattr(completed, "returncode", 0) or 0),
        out if isinstance(out, str) else "",
        err if isinstance(err, str) else "",
    )


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: Where the round's "who did we start" record lives, relative to the
#: plan directory. C3 reads it on every workflow exit and on backend
#: startup (a crash leaves it behind on purpose — that is the whole
#: point of persisting it).
#:
#: 2026-10-30: this used to name a file of its own — one whole-file
#: dict, written only by this module. It now names the *unified*
#: process ledger, the append-only log every layer of the process tree
#: writes to. One file, one answer to "which pid does this plan own":
#: two ledgers meant two answers, and the sweep that kills orphans
#: only ever knew one of them. The name is kept because callers (and
#: tests) import it; the file it points at is the shared one.
LEDGER_FILENAME = "process_ledger.jsonl"

#: The role a declared service carries in the unified ledger. Every
#: service the backend starts is a VP service, so there is nothing else
#: it could be.
_ROLE_VP_SERVICE = "vp_service"

#: Where the "this plan's verification round is running" heartbeat lives,
#: relative to the plan directory. See :func:`round_is_live`.
ROUND_LIVENESS_FILENAME = "round_liveness.json"

#: How long a heartbeat keeps a plan's round "live" (seconds).
#:
#: Long enough to cover the gap between two VPs of a slow round (the
#: round refreshes it before every VP and during the judgment phase),
#: short enough that a crashed round's services are still collected by a
#: later sweep instead of lingering for the life of the machine.
ROUND_LIVENESS_TTL_SECONDS = 1800

#: Where a ledger entry keeps the lease of the round that owns the
#: service. The lease is the evidence a reaper needs to tell "this
#: service belongs to a round that is still running" from "this
#: service is an orphan" — see :class:`ServiceLease`.
LEASE_KEY = "lease"

#: The event a reaper writes when it leaves a service alone because its
#: lease names a different round than the one being torn down.
#:
#: A round-exit reap may only stop what its own round owns. The event
#: is what makes that decision readable: "the sweep saw it and did not
#: touch it" and "the sweep never saw it" look the same from the
#: outside.
LEASE_OWNER_MISMATCH_EVENT = "lease_owner_mismatch"

#: The event a round writes when it takes over a residual lease whose
#: heartbeat has expired.
#:
#: The round that held the lease is gone, but the ledger entry still
#: says "a round owns this". The new round claims the service and says
#: whose claim it took over — so the ledger never carries an owner that
#: nobody is speaking for.
LEASE_TAKEN_OVER_EVENT = "lease_taken_over"

#: How long a lease keeps its service owned (seconds). The same window
#: as the round heartbeat: a lease that outlives its round would keep
#: an orphan alive for good, and a lease that expires before the round
#: ends would expose a live round's service to the next sweep.
LEASE_TTL_SECONDS = ROUND_LIVENESS_TTL_SECONDS

#: The token an event carries when nothing is known about the round that
#: owned the service. Never the empty string: "we cannot tell who owns
#: it" and "there was no round" are different facts, and only the first
#: one is allowed to be silent about the round.
UNKNOWN_ROUND_TOKEN = "unknown"

#: The reap reasons that mean "this reaper is not the round that owns
#: the services".
#:
#: Two backend processes can share one ``plans/`` directory — the
#: 2026-10-25 incident had the mcode harness running its round from a
#: worktree while the main checkout's backend kept serving :8000. A
#: sweep with one of these reasons may therefore run in a process that
#: has nothing to do with the round whose services it finds in the
#: ledger, and stopping those services takes down a live round's
#: api_test ("connection refused", minutes later, with nothing in
#: between that says why).
#:
#: The rule these reasons trigger is decided **per ledger entry** and it
#: is written down: a service leased by a round whose heartbeat is
#: still fresh is left alone, and the deferral is recorded with the
#: reaper's pid, the lease's owner and the heartbeat's age. Everything
#: else — an expired lease, a lease this process owns, a service with
#: no lease at all — is collected as usual. A sweep that never reaped
#: anything would be a different silent failure: the services would
#: leak.
CROSS_ROUND_REAP_REASONS = frozenset({"server_shutdown", "startup_sweep"})

#: The decision a reap made about one ledger entry.
#:
#: Every decision is written down with one of these, so a reader of the
#: service event log can tell *which* of the possible decisions was
#: taken — not only whether an event is there. The 2026-10-25 log could
#: say that a service *was* stopped, but not which process decided to
#: stop it; and the deferral could be read, but only because it had an
#: event of its own. A decision nobody can classify is a decision nobody
#: can act on.
REAP_DECISION_REAPED = "reaped"
REAP_DECISION_DEFERRED = "deferred_live_round"
REAP_DECISION_OWNER_MISMATCH = "left_alone_owner_mismatch"

#: Where the "which round owns this address" event log lives, relative
#: to the plan directory. One JSON object per line, appended.
SERVICE_EVENTS_FILENAME = "service_address_events.jsonl"

#: The round that is starting services right now, as ambient context.
#:
#: A context variable rather than a parameter on
#: :func:`ensure_services`: the round's identity has to travel from the
#: verification round down to the code that starts the services, and
#: that code is reached from several places whose signatures other code
#: (and the tests) rely on. The context is also per-thread, so two
#: rounds of one plan cannot write into each other's leases.
_ROUND_LEASE_CONTEXT: ContextVar[Optional[Dict[str, Any]]] = ContextVar(
    "pdt_round_lease_context", default=None,
)


@contextmanager
def round_lease_context(
    plan_dir: Optional[Path],
    *,
    round_id: str,
) -> Iterator[Dict[str, Any]]:
    """Name the round that is starting services right now.

    Everything :func:`ensure_services` does inside this block is
    attributed to ``round_id``: the services it starts are leased to
    that round, and the plan-level liveness marker names it as the
    owner.

    Yields the context it installed. Never raises.
    """
    ctx: Dict[str, Any] = {
        "plan_dir": Path(plan_dir) if plan_dir is not None else None,
        "round_id": str(round_id or ""),
    }
    token = _ROUND_LEASE_CONTEXT.set(ctx)
    try:
        yield ctx
    finally:
        _ROUND_LEASE_CONTEXT.reset(token)


def current_round_lease_context() -> Dict[str, Any]:
    """The round context in force right now, or ``{}``.

    A round that is not inside :func:`round_lease_context` starts its
    services without a lease: the services are real, but nobody has
    claimed them, and a sweep cannot tell that they are in use.
    """
    return dict(_ROUND_LEASE_CONTEXT.get() or {})

#: Where the "which round is running" record lives, relative to the
#: plan directory. See the owner-registry section below.
OWNERS_FILENAME = "service_owners.json"

#: Where the "this round is using these services right now" record
#: lives, relative to the plan directory. See the round-pin section
#: below.
ROUND_PINS_FILENAME = ".round_pins.json"

#: Where the "how did this address come about" record lives, relative to
#: the plan directory (2026-10-25, repair-r1-25).  One JSON object per
#: line, appended — the whole chain of address changes under one run is
#: one file read.
ADDRESS_EVENTS_DIRNAME = "logs"
ADDRESS_EVENTS_FILENAME = "service_address_events.jsonl"

#: The event kinds the address stream carries.  A port is *allocated*,
#: the round is *bound* to it, it was *relocated* away from another
#: one, it was *reused* from a listener that was already there, it was
#: *reaped*, and the round *dispatched* to it.
ADDRESS_EVENT_KINDS = (
    "allocated",
    "bound",
    "relocated",
    "reused",
    "reaped",
    "dispatch_bound",
)

#: How long a pin stays valid without being refreshed.  It has to
#: outlast the round that wrote it — a round's VPs may run for an hour
#: — and it is the backstop for a round that died without cleaning up
#: after itself: an unattributed pin is released when it expires.
DEFAULT_ROUND_PIN_TTL_SECONDS = 7200.0

#: Where the "what happened to the process" record lives, relative to
#: the plan directory (2026-10-26, repair-r1-47).  Same shape as the
#: address stream — one JSON object per line, appended — but a
#: different subject: the address stream says **where** the round
#: ended up, this one says **whether the process is still there**.
PROCESS_EVENTS_FILENAME = "service_process_events.jsonl"

#: The event the watcher writes when the process behind a service is
#: gone.  It is the one event the round could not produce before: on
#: 2026-10-26 a service was recorded as ready, was gone two seconds
#: later, and the round said nothing about it until a VP found the port
#: refused two minutes and forty-four seconds later.
PROCESS_EVENT_EXITED = "service_process_exited"

#: Where the "who asked this service to die" record lives, relative to
#: the plan directory (2026-10-26, repair-r1-49).  Same shape as the
#: two streams above — one JSON object per line, appended — and a
#: different question: the process stream says the process is *gone*,
#: this one says *who asked it to go*.
KILL_EVENTS_FILENAME = "service_kill_events.jsonl"

#: The event written when a signal is about to be sent to a service.
#: It is written **before** the signal goes out, so the request is on
#: the record even if the signal is the thing that takes the round's
#: log down with it.
KILL_EVENT_REQUESTED = "service_kill_requested"

#: How often the watcher asks the child process whether it is still
#: there.  Half a second: fast enough that the round learns about a
#: dead service long before a VP runs into the dead port, slow enough
#: that the watcher costs nothing while the service is healthy.
_PROCESS_WATCH_INTERVAL = 0.5

#: Shell noise that carries no identity: operators, redirections,
#: separators. Dropped before matching so ``a && b`` and ``a; b`` and
#: ``a > log 2>&1`` all normalise the same way.
_SHELL_NOISE_RE = re.compile(r"^(&&|\|\||\||;|&|>|>>|<|2>&1|2>|&>)$")

#: Launcher wrappers that are interchangeable spellings of the same
#: thing. ``npx next dev``, ``npm exec next dev`` and ``pnpm exec next
#: dev`` are the same server; the 2026-09-18 leak was literally a
#: declaration saying ``npx`` and a live process saying ``npm exec``.
_WRAPPER_TOKENS = frozenset({
    "npx", "npm", "pnpm", "yarn", "bun", "exec", "run", "dlx", "bunx",
    "nohup", "sudo", "env", "time", "exec",
})

#: Tokens that must never be dropped even though they are common, and
#: tokens that must always be dropped. ``dev`` / ``start`` / ``serve``
#: are *kept* on purpose — they are exactly the words that distinguish
#: ``next dev`` from ``next start`` — the adoption that must fail.
_KEEP_TOKENS = frozenset({"dev", "start", "serve", "server", "watch"})

#: Flags whose value is the next token, so both must be dropped
#: together (``-p 3000``, ``--port 3000``, ``--host 0.0.0.0``).
_VALUE_FLAGS = frozenset({
    "-p", "--port", "-h", "--host", "-w", "--workers",
    "-c", "--config", "--hostname", "--dir", "-H",
})

#: How long the readiness wait sleeps between two probes.
#:
#: The port opens, and the wait notices it on its next probe -- so a
#: part of this interval is spent *noticing a port that is already
#: open*, and that part comes out of the readiness budget the child
#: has to meet.  A tenth of a second keeps the notice cheap; a whole
#: second spent noticing is a second the child cannot buy back.
_READY_POLL_INTERVAL = 0.1

#: How far the readiness wait's wall clock may be widened by the host
#: load.  The bound is a ceiling on the *wait*, never on the promise:
#: the declared timeout is what the service is told it has, and a
#: bound that grows without end turns a service that will never come up
#: into a wait that never ends.
_READY_TIMEOUT_MAX_FACTOR = 3.0

# ---------------------------------------------------------------------------
# What this host can measure
# ---------------------------------------------------------------------------
#
# A wall-clock budget written on an idle machine is a budget written
# for the wrong machine.  The gate that runs this code measures the
# host it runs on (see ``scripts/run_tests.sh``: five short sleeps, the
# median against a threshold) and hands the answer over in the
# environment, so a service that is slow to come up because the host
# is slow is not mistaken for a service that is slow to come up
# because it is broken.
#
# The factor below is the host's answer expressed as a multiplier: 1.0
# means "this host keeps time", 3.9 means "a second here takes four
# seconds".  Every budget in this module is multiplied by it.
#
# The host is **not** measured in-process.  A busy machine stretches
# every sleep it is given — measured on a loaded host: 0.02s of sleep
# taking 0.45s — and a budget that follows the machine's own noise
# is a budget nobody can predict and a suite that never finishes.  The
# measurement is somebody else's job (the gate's), and this module
# only reads the answer.


#: The environment variable that carries the host's timing factor.
#:
#: The gate measures it and exports it to the code it runs.  It is the
#: first source of truth: a measurement beats a guess.
HOST_TIMING_SKEW_ENV = "PDT_HOST_TIMING_SKEW"

#: The environment variable that carries the gate's verdict: can this
#: host measure wall-clock time at all?  ``"0"``, ``"false"`` and
#: ``"no"`` mean "no"; anything else — including an unset variable —
#: means the host did not say otherwise.
HOST_TIMING_MEASURABLE_ENV = "PDT_HOST_TIMING_MEASURABLE"

#: The factor used for a host that says it cannot measure wall-clock
#: and gives no number of its own.  It is deliberately generous: a
#: budget that is too short fails a service that is healthy, and that
#: is the more expensive mistake.
HOST_UNMEASURABLE_SKEW = 8.0

#: The ceiling on the factor.  A budget that grows without bound is a
#: budget that hangs, and a gate that hangs is worse than a gate that
#: fails.
MAX_HOST_TIMING_SKEW = 8.0

#: The factor below which the host is taken to keep time: a host that
#: stretches a sleep by less than this is not the reason a budget ran
#: out.
HOST_TIMING_FLOOR = 1.2


def host_timing_skew(environ: Optional[Mapping[str, str]] = None) -> float:
    """The factor a wall-clock budget has to be multiplied by here.

    Two sources, in the order they are trusted:

    1. the gate's measurement, handed over in the environment — a
       measurement beats a guess;
    2. the gate's verdict — a host that says it cannot measure
       wall-clock at all gets the generous factor.

    A host that says nothing gets ``1.0``: its budgets are the
    declared ones, unchanged.
    """
    env = os.environ if environ is None else environ

    raw = str(env.get(HOST_TIMING_SKEW_ENV, "") or "").strip()
    if raw:
        try:
            measured = float(raw)
        except (TypeError, ValueError):
            measured = 0.0
        if measured > 0:
            if measured < HOST_TIMING_FLOOR:
                # The host keeps time; a stretch this small is not the
                # reason a budget ran out.
                return 1.0
            return max(1.0, min(measured, MAX_HOST_TIMING_SKEW))

    verdict = str(env.get(HOST_TIMING_MEASURABLE_ENV, "") or "").strip().lower()
    if verdict in ("0", "false", "no"):
        return HOST_UNMEASURABLE_SKEW

    return 1.0


def readiness_budget_seconds(
    seconds: float, environ: Optional[Mapping[str, str]] = None,
) -> float:
    """The wall-clock budget for a wait of *seconds* on this host.

    The declared budget is the budget on a host that keeps time; this
    is the budget on *this* one.
    """
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        return 0.0
    if value <= 0:
        return value
    return value * host_timing_skew(environ)


def _scaled_poll_interval() -> float:
    """The readiness poll interval, stretched for this host.

    Capped: a poll that waits longer than the poll interval of a host
    that keeps time buys nothing, because the thing being waited for
    is not going to arrive faster than the host asks.
    """
    return min(_READY_POLL_INTERVAL * host_timing_skew(), _READY_POLL_INTERVAL)

#: Markers that make a log line look like a real failure. Matching is
#: case-sensitive on purpose: a summary line such as ``0 errors`` must
#: not be mistaken for the error that killed the service.
_ERROR_MARKERS = ("Traceback", "Error", "Exception")

#: How many lines before the first error are kept as context.
_ERROR_CONTEXT_LINES = 5

#: Never read more than this many lines while looking for the first
#: error. The scan runs *after* a readiness timeout, so a service that
#: logged hundreds of thousands of lines must not turn a slow failure
#: into a slower one.
_MAX_ERROR_SCAN_LINES = 20_000

#: Upper bound on the excerpt that goes into ``ServiceRuntime.detail``.
_MAX_EXCERPT_CHARS = 1200

#: How many lines of a service's log are read to work out which step of
#: its start-up it stopped on. The lines that say so are the last ones
#: it wrote, so the tail is enough — and a service that logged
#: hundreds of thousands of lines must not turn a slow failure into a
#: slower one.
_STARTUP_PHASE_TAIL_LINES = 40

#: The program used to count a process' open descriptors.
_LSOF_BIN = "lsof"

#: How long the descriptor count may take before it is given up on.
_FD_COUNT_TIMEOUT_SECONDS = 5

#: The endpoint a service publishes its **data plane** on: how many
#: ``plan_routing`` rows the database behind it holds, and — in its
#: ``instance`` block — which process is answering.  The path and the
#: timeout come from :mod:`service_freshness`, so the two probes of the
#: endpoint cannot drift apart.
#:
#: A service can be perfectly alive and still be serving nothing: the
#: 2026-10-24 production round was graded on exactly that.  The port
#: answered, ``/health`` said 200 ``status: ok``, and the database
#: behind it held **zero** routing rows — so every later assertion ran
#: against an empty table and the round reported the project as broken.
#: "The service is running" and "the service is serving the round's
#: data" are two different claims, and only the second one is worth
#: anything to a VP.

#: The verdicts the data-plane probe can reach.
#:
#: ``proved``      — the instance answered 200 and reported routing rows.
#: ``empty``       — the instance answered 200 and reported **no** rows: it
#:                   has a data plane and it is empty.  This is the case
#:                   that has to stop the round.
#: ``broken``      — the instance answered, and what it said is unusable:
#:                   a 503, or a 200 that reports ``status: degraded``
#:                   (the endpoint's own way of saying "I cannot read my
#:                   database").
#: ``unreachable`` — the probe could not reach the endpoint at all.  We
#:                   learned **nothing** about the data plane, and
#:                   nothing is not evidence of anything: a project
#:                   service whose health URL is answered by a proxy,
#:                   and a service that publishes no data plane of its
#:                   own, both land here.  It is recorded, never gated.
#: ``absent``      — the instance does not speak the endpoint at all: it
#:                   has no data plane of its own, so it is never gated on
#:                   one.  Not knowing the data plane is not the same as
#:                   knowing it is wrong.
DATA_PLANE_PROVED = "proved"
DATA_PLANE_EMPTY = "empty"
DATA_PLANE_BROKEN = "broken"
DATA_PLANE_UNREACHABLE = "unreachable"
DATA_PLANE_ABSENT = "absent"


# ---------------------------------------------------------------------------
# Command normalisation + matching
# ---------------------------------------------------------------------------


def normalized_command_tokens(start_cmd: str) -> List[str]:
    """The identity-bearing tokens of a start command.

    Drops, in order: shell noise, environment assignments
    (``FOO=bar``), flags and their values (``-p 3000``), ``cd`` targets,
    ``source``/activate prefixes, and launcher wrappers (``nohup``,
    ``npx``, ``npm exec``…). Keeps everything else, **including**
    ``dev``/``start``/``serve`` — those words are precisely what tells
    ``next dev`` apart from ``next start``.

    The result is used as an "all of these must appear in the listener's
    cmdline" set, so the function must over-keep rather than over-drop:
    one dropped identity token turns a mismatched process into an
    adopted one.
    """
    if not isinstance(start_cmd, str):
        return []
    # Normalise path-ish tokens by their basename later; here we only
    # need a token stream.
    tokens = start_cmd.replace("\n", " ").split()
    kept: List[str] = []
    index = 0
    skip_next = False
    while index < len(tokens):
        raw = tokens[index]
        index += 1
        if skip_next:
            skip_next = False
            continue
        if _SHELL_NOISE_RE.match(raw):
            continue
        if raw in ("source", "."):
            # ``source venv1/bin/activate`` — the whole construct is an
            # environment setup, not an identity.
            skip_next = True
            continue
        if raw == "cd":
            skip_next = True
            continue
        if "=" in raw and not raw.startswith("-"):
            head = raw.split("=", 1)[0]
            if head and re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", head):
                continue  # FOO=bar env assignment
        if raw.startswith("-"):
            if raw in _VALUE_FLAGS:
                skip_next = True
            continue
        if raw.lower() in _WRAPPER_TOKENS and raw.lower() != "run":
            # ``npm run dev`` keeps ``dev``; ``npm exec`` keeps the rest.
            continue
        # Strip surrounding quotes and take the basename of a path so
        # ``venv1/bin/python`` and ``/usr/bin/python3`` both reduce to
        # an interpreter name that substring-matches either spelling.
        token = raw.strip("'\"")
        if "/" in token and not token.startswith("-"):
            token = token.rstrip("/").rsplit("/", 1)[-1]
        if not token:
            continue
        if raw.lower() in _WRAPPER_TOKENS:
            continue
        kept.append(token)
    # ``run``/``exec`` are wrappers only when they are not the whole
    # command; dropping them unconditionally is safe because a real
    # process name ``run`` does not exist in practice.
    return [t for t in kept if t.lower() != "run" or t in _KEEP_TOKENS]


def matches_declaration(decl: ServiceDeclaration, probe: PortProbe) -> bool:
    """True when the process holding ``probe``'s port looks like the
    service ``decl`` describes.

    Requires **every** identity token of the declared ``start_cmd`` to
    appear (case-insensitively, as a substring) in at least one of the
    listener's cmdlines. Substring rather than token equality so
    ``python`` matches ``/path/to/venv1/bin/python``.

    A declaration with no identity tokens at all (a bare binary name)
    matches nothing — better to block with a reason than to adopt a
    stranger.
    """
    tokens = normalized_command_tokens(decl.start_cmd)
    if not tokens:
        return False
    if not probe.listening:
        return False
    haystack = " ".join(probe.cmdlines).lower()
    if not haystack:
        return False
    return all(token.lower() in haystack for token in tokens)


# ---------------------------------------------------------------------------
# Identity of the process that holds a declared port
# ---------------------------------------------------------------------------
#
# A declaration's ``start_cmd`` is a shell line: setup first (activate a
# virtualenv, make a directory, export the data plane the service must
# serve), the program last.  The running process only carries the
# program — the setup is gone from its command line — so requiring the
# *whole* line to match can never succeed against the process that line
# starts.  That is how our own leftover came to look like a stranger,
# and how the round ended up talking to an instance that could not see
# the plan.


#: The operators a start command's segments are separated by.
_SHELL_SEGMENT_RE = re.compile(r"&&|\|\||[;|]")


#: An environment assignment inside a start command — ``export FOO=bar``
#: or a bare ``FOO=bar`` prefix.
#:
#: The value stops at a **shell separator**: ``;``, ``&``, ``|`` and
#: whitespace all end it.  Without that, ``export
#: PDT_STATE_DB_PATH=/tmp/x/state.db;`` parses as the path
#: ``"/tmp/x/state.db;"`` — a name no file has — and every comparison
#: against the path the running instance reports then says "different
#: database" for one and the same file.
_START_CMD_ASSIGNMENT_RE = re.compile(
    r"(?:^|[\s;&|])(?:export\s+)?([A-Z][A-Z0-9_]*)=([^\s;&|]+)"
)


def program_tokens(start_cmd: str) -> List[str]:
    """The identity tokens of the *program* a start command runs.

    The last segment of the line is the program; everything before it is
    setup the running process does not carry.  Matching a holder against
    *these* tokens is what tells "our own service, left over from an
    earlier round" apart from "a stranger that happens to hold the
    port".
    """
    if not isinstance(start_cmd, str):
        return []
    segments = [s for s in _SHELL_SEGMENT_RE.split(start_cmd) if s.strip()]
    if not segments:
        return []
    return normalized_command_tokens(segments[-1])


def matches_service_program(decl: ServiceDeclaration, probe: PortProbe) -> bool:
    """True when the holder of the port runs the program the declaration
    starts.

    Deliberately weaker than :func:`matches_declaration`: the
    declaration may spell setup steps the process does not carry, and
    the setup is exactly what made our own leftover unrecognisable.
    """
    tokens = program_tokens(decl.start_cmd)
    if not tokens:
        return False
    if not probe.listening:
        return False
    haystack = " ".join(probe.cmdlines).lower()
    if not haystack:
        return False
    return all(token.lower() in haystack for token in tokens)


def start_cmd_env(start_cmd: str) -> Dict[str, str]:
    """The environment a start command pins for the service it starts.

    The data plane is spelled in the command line: ``export
    PDT_PLANS_DIR=… && PDT_STATE_DB_PATH=… && exec python -m
    backend.server``.  Those names are what tell two instances of the
    *same* program apart — the one this round needs, and the one an
    earlier round left behind serving a different plan tree.
    """
    if not isinstance(start_cmd, str):
        return {}
    pinned: Dict[str, str] = {}
    for match in _START_CMD_ASSIGNMENT_RE.finditer(start_cmd):
        pinned[match.group(1)] = match.group(2)
    return pinned


def _process_cwd(pid: int) -> Optional[str]:
    """The working directory of *pid*, or ``None`` when unknown.

    ``None`` means "not measurable here", not "somewhere else": lsof may
    be missing, may refuse, or may not know the process any more.
    """
    result = _run_probe(
        [_LSOF_BIN, "-a", "-p", str(pid), "-d", "cwd", "-Fn"],
        timeout=_FD_COUNT_TIMEOUT_SECONDS,
    )
    if result is None:
        logger.debug(
            "[service_manager] cwd probe for %s could not be run", pid,
        )
        return None
    returncode, stdout, _stderr = result
    if returncode != 0:
        return None
    for line in stdout.splitlines():
        field = line.strip()
        if field.startswith("n") and len(field) > 1:
            return field[1:]
    return None


def _path_within(path: str, root: Path) -> bool:
    """True when *path* is *root* or lives inside it."""
    try:
        resolved = Path(path).resolve()
        base = Path(root).resolve()
    except OSError:
        return False
    try:
        resolved.relative_to(base)
    except ValueError:
        return False
    return True


def _plans_tree() -> Path:
    """The plans tree the ledgers live in.

    The env override first (``PDT_PLANS_DIR``), the repository's own
    tree otherwise — the same resolution every other module uses, so
    the ledger this module looks for is the ledger that was written.
    """
    try:
        from config_paths import resolve_plans_dir

        return Path(resolve_plans_dir())
    except Exception:  # noqa: BLE001 - the fallback is the same shape
        return Path(__file__).resolve().parent.parent / "plans"


# ---------------------------------------------------------------------------
# Data plane
# ---------------------------------------------------------------------------
#
# "Something is listening on the port" and "the thing listening is
# serving the round's data" are two different questions, and the round
# used to ask only the first one.  The service manager therefore asks
# the second one too, over the same road a VP's request travels: the
# loopback address, over TCP, carrying the request guard's header.


@dataclass
class DataPlaneEvidence:
    """What the instance answering on a port says about its data.

    ``/health/data`` answers four things: the state of the data plane
    (``status``), how many ``plan_routing`` rows it holds
    (``plan_routing_rows``), and — in its ``instance`` block — which
    process is answering (``boot_id``) and which state database it is
    serving (``state_db_path``).

    The **verdict** is what the round acts on:

      * ``proved`` — the instance is serving a database with routing
        rows.  This is the only verdict that says "yes, this instance
        is serving data".
      * ``empty`` — the instance has a data plane and it is empty.
      * ``broken`` — the instance answered, and what it said is unusable.
      * ``unreachable`` — the probe could not reach the endpoint, so
        nothing is known about the data plane.
      * ``absent`` — the instance does not speak the endpoint at all.
        A project service with no database behind it lands here, and it
        is therefore never gated on a data plane.
    """

    #: The service's own ``status`` field (``ok`` / ``degraded``).
    status: str = ""
    #: ``plan_routing`` rows the instance reported.  ``None`` when it
    #: reported no count at all.
    plan_routing_rows: Optional[int] = None
    #: The boot id of the answering process, when it published one.
    boot_id: str = ""
    #: The state database the instance says it is serving, when it
    #: published one.  This is the **instance's own** answer: the
    #: round has to judge an instance against the database the
    #: instance names, not against the one the prober happens to
    #: have open.  Empty when the instance named none.
    state_db_path: str = ""
    #: The process that answered, when the instance published one.
    #: Together with *pgid* this is what tells "our child is serving"
    #: from "something else is holding our port".
    pid: Optional[int] = None
    #: The process group the answering process runs in.  A process
    #: group is inherited, so a group that is the one we started our
    #: own child in belongs to our child and to nothing else.
    pgid: Optional[int] = None
    #: One of the ``DATA_PLANE_*`` verdicts.
    verdict: str = DATA_PLANE_ABSENT
    #: Why the verdict came out the way it did.
    error: str = ""
    #: How long the readiness wait actually ran, in seconds.
    #:
    #: ``None`` when the observation did not come from this module's own
    #: readiness wait: a caller that answered the readiness question
    #: some other way (a test's stub) leaves no measurement behind, and
    #: a number nobody measured must not be printed as one that was
    #: (2026-11-03, VP-018, L3).
    waited_seconds: Optional[float] = None
    #: True when the readiness wait ended because the child was gone.
    #:
    #: "It died" and "it is slow" are two different failures, and the
    #: second one used to be reported in the words of the first (or
    #: rather, in the words of neither: the declared timeout).
    child_died: bool = False

    @property
    def proved(self) -> bool:
        """Did the instance prove it is serving data?"""
        return self.verdict == DATA_PLANE_PROVED

    @property
    def blocked(self) -> bool:
        """Does this evidence refuse the instance as an address?

        ``absent`` and ``unreachable`` never refuse: a service with no
        data plane of its own is not a service serving the wrong data,
        and a probe that learned nothing is not evidence.
        """
        return self.verdict in (DATA_PLANE_EMPTY, DATA_PLANE_BROKEN)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "plan_routing_rows": self.plan_routing_rows,
            "boot_id": self.boot_id,
            "state_db_path": self.state_db_path,
            "pid": self.pid,
            "pgid": self.pgid,
            "verdict": self.verdict,
            "error": self.error,
        }


# ---------------------------------------------------------------------------
# Runtime record
# ---------------------------------------------------------------------------


@dataclass
class ProcessExit:
    """How the process behind a service ended (2026-10-26, repair-r1-47).

    The facts a reader needs to explain a death: **which** process,
    on **which** port, it ended with **which** outcome, it lived for
    **how long**, and it belonged to **which** round.

    ``returncode`` is what the operating system reports: ``0`` for a
    clean exit, a positive number for an exit code, and a **negative**
    number when the process was killed by a signal (``-15`` is
    SIGTERM).  ``exit_signal`` names the signal in the positive form,
    so a reader does not have to know the convention to ask "was it
    killed?".

    ``started_at`` / ``exited_at`` are epoch seconds — the same clock
    as ``ServiceRuntime.start_epoch``, so the two can be compared
    without a conversion.
    """

    pid: Optional[int] = None
    port: Optional[int] = None
    returncode: Optional[int] = None
    exit_signal: Optional[int] = None
    started_at: float = 0.0
    exited_at: float = 0.0
    uptime_sec: float = 0.0
    #: The round the service belonged to — the same token the address
    #: events carry, so the two streams can be correlated.
    round_token: str = ""
    #: One line saying what the exit was, in words a reader can act on.
    reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "pid": self.pid,
            "port": self.port,
            "returncode": self.returncode,
            "exit_signal": self.exit_signal,
            "started_at": self.started_at,
            "exited_at": self.exited_at,
            "uptime_sec": self.uptime_sec,
            "round_token": self.round_token,
            "reason": self.reason,
        }


@dataclass
class ServiceRuntime:
    """What the round learned about one declared service."""

    name: str
    port: int
    #: The port the *plan* declared. Differs from ``port`` when the round
    #: had to relocate (see :func:`ensure_services` rule 4) — the ledger
    #: records both so an operator can tell "it moved" from "it failed".
    declared_port: Optional[int] = None
    pid: Optional[int] = None
    pgid: Optional[int] = None
    start_epoch: Optional[float] = None
    start_cmd: str = ""
    cwd: str = "."
    log_path: str = ""
    #: "spawned" (this round started it) | "adopted" (a matching
    #: process was already live and fresh) | "ready_foreign" (a
    #: matching foreign process was restarted) | "failed"
    origin: str = "failed"
    ready: bool = False
    reap_on_exit: bool = True
    detail: str = ""
    #: The lease of the round that owns this service, when the round
    #: started it. ``None`` for an adopted service (not ours) and for a
    #: service that never came up.
    lease: Optional[Dict[str, Any]] = None
    #: Which *round* started this service (2026-10-24). The ledger used
    #: to answer "which processes did the backend start for this plan",
    #: which is not the same question: two rounds of one plan share one
    #: plan directory and therefore one ledger, so the older round's
    #: exit-time reap read the newer round's entries out of it and
    #: stopped them. Empty means "nobody claims it" — a ledger written
    #: before this field existed, which is reapable by anyone.
    owner_token: str = ""
    #: True when this round took the **declared** port back from a
    #: leftover of its own (2026-10-25).  The reclaim is what keeps the
    #: effective port stable, so it is recorded rather than left in the
    #: prose of ``detail``: a reader has to be able to tell "we started
    #: this on the declared port" from "we relocated around somebody
    #: else".
    reclaimed: bool = False
    #: Why the reclaim happened — which leftover, which plan, and which
    #: data plane it was serving when it did not serve ours.
    reclaim_reason: str = ""
    #: Which address events this runtime has already written (2026-10-25,
    #: repair-r1-25).  Deliberately **not** part of ``to_dict()``: the
    #: ledger records the address, the event stream records how it came
    #: about, and the two are separate files on purpose.
    address_events: Set[str] = field(
        default_factory=set, repr=False, compare=False,
    )
    #: True when this runtime names **no** address a request may be sent
    #: to (2026-10-25, repair-r1-29).
    #:
    #: ``ready=False`` says "the service did not come up"; ``unusable``
    #: says something stronger: the port this record names is not ours
    #: at all.  A relocation that gave up is the case — its runtime
    #: still carries the *declared* port, and the declared port is held
    #: by somebody else.  A reader that only asks "is it ready?" would
    #: otherwise have an address in its hand.
    unusable: bool = False
    #: Why the runtime is unusable — one line, in the runtime's own
    #: record, so an operator can read the cause without re-running the
    #: round.
    failure_reason: str = ""
    #: The thread that watches the child process (see
    #: :func:`_start_process_watcher`).  It is kept so a stop can wait
    #: for it to end: the watcher ends when the process it watches is
    #: gone, and a stop that returns before that has not finished
    #: stopping the service.  The thread it leaves behind outlives the
    #: round that started it, and writes the exit into whatever the
    #: environment points at by then.
    watcher: Optional[threading.Thread] = field(
        default=None, repr=False, compare=False,
    )
    #: Every port this runtime tried (2026-10-25, repair-r1-29).  A
    #: relocation that failed tries three of them; the address event
    #: stream records every one, so "where did this port come from" is
    #: answerable even for the ports that did not work.
    candidate_ports: List[int] = field(
        default_factory=list, repr=False, compare=False,
    )
    #: What the instance on this port said about its data (2026-10-25).
    #: Recorded for **every** runtime, so the round's log can answer
    #: "it came up — but did it come up serving data?" without anybody
    #: having to guess.  ``None`` when the runtime was never probed
    #: (a caller that built the runtime by hand).
    data_plane: Optional[DataPlaneEvidence] = None
    #: How the process behind this service ended (2026-10-26,
    #: repair-r1-47).  ``None`` while the process is still running.
    #:
    #: It is filled in by the watcher that :func:`start_service` starts
    #: for every service it spawns — the thread that notices the child
    #: is gone.  Before this existed, a service that was recorded as
    #: ready and died two seconds later left the round with a runtime
    #: that still said "ready", still carried the port, and still
    #: answered every question as if the address were good.
    exit: Optional[ProcessExit] = None
    #: True when **this round** stopped the service on purpose
    #: (2026-10-26, repair-r1-47).  A reap is not a crash, and the
    #: watcher has to be able to tell the two apart — otherwise every
    #: service the round cleans up after itself would be reported as a
    #: service that died.
    stopped: bool = False
    #: Set when the watcher that watches this service's process has
    #: **finished** (2026-11-01, repair-r1-01).
    #:
    #: The watcher is a thread of this module, and a thread that outlives
    #: the work that started it is a defect the suite refuses: a worker
    #: still running past the teardown of its test resolves its runtime
    #: paths against a *later* test and writes there.  So the stop path
    #: waits for the watcher to finish before it returns — which is the
    #: same thing as waiting for the service's process to be gone, and
    #: the reason a stop no longer stops at "the port is free": a
    #: service can release its address and still be shutting down
    #: (measured: the port free 0.4-9.4 s after the SIGTERM, the
    #: process gone 1.0-33 s after it).
    #:
    #: ``None`` for a runtime this module did not start — a caller that
    #: built one by hand, or a runtime read back from the ledger.  There
    #: is no watcher for those, so there is nothing to wait for.
    #:
    #: Deliberately **not** part of ``to_dict()``: the ledger records the
    #: service, not the thread that watches it.
    watcher_done: Optional[threading.Event] = field(
        default=None, repr=False, compare=False,
    )

    @property
    def spawned_by_ac(self) -> bool:
        return self.origin == "spawned"

    def to_process_record(
        self, plan_id: str, *, owner_pid: int = 0,
    ) -> "process_ledger.ProcessRecord":
        """This service as a record of the unified process ledger.

        The record has to describe the process the *kernel* knows, not
        the command this module asked for. The spawn goes through a
        wrapper that ``exec``s the shell, and the shell ``exec``s the
        command it was given — so the pid this module recorded belongs
        to the *command*, and a record carrying the wrapper's own argv
        (``/bin/bash -lc <start_cmd>``) fails the identity check later.
        That check is the one that keeps a sweep from killing a
        stranger that inherited the pid, so a record that cannot be
        matched is a process that is never reaped: the port stays held
        and the process stays alive.

        So the identity is read from the kernel — the same probe, and
        the same reading, that the executor's own spawn record uses
        (``routes.execution._ledger_write_spawn``). The declared
        command is only the fallback for the case where the kernel
        cannot describe the process at all; a record that says "the
        start time is unknown" (0.0) is refused by the identity check
        rather than acting on a wrong one.
        """
        pid = int(self.pid or 0)
        identity = probe_process_identity(pid) if pid > 0 else None

        if identity is not None:
            pgid = int(self.pgid or 0) or int(identity.pgid or 0) or pid
            create_time = (
                float(identity.create_time)
                if identity.create_time is not None
                else float(self.start_epoch or 0.0)
            )
            cmdline = (
                tuple(identity.cmdline)
                if identity.cmdline
                else (
                    tuple(_detached_argv(self.start_cmd)[3:])
                    if self.start_cmd else ()
                )
            )
            cwd = identity.cwd or self.cwd
        else:
            # The kernel could not describe the process — it may have
            # exited already, or neither psutil nor ``ps`` could
            # answer. The service still existed, so the record is
            # still written; it just says less.
            pgid = int(self.pgid or 0)
            create_time = float(self.start_epoch or 0.0)
            cmdline = (
                tuple(_detached_argv(self.start_cmd)[3:])
                if self.start_cmd else ()
            )
            cwd = self.cwd

        return process_ledger.ProcessRecord(
            plan_id=plan_id,
            role=_ROLE_VP_SERVICE,
            pid=pid,
            pgid=pgid,
            create_time=create_time,
            cmdline=cmdline,
            cwd=cwd,
            owner_pid=int(owner_pid),
            owner_role="backend",
            # The identity of the executable, written down next to the
            # spelling: the launcher rewrites ``argv[0]`` after the
            # exec, so the spelling alone is not something the live
            # process can be compared against.
            argv0_alias=(
                _executable_identity(cmdline[0]) if cmdline else ""
            ),
        )
    @property
    def dead(self) -> bool:
        """Is the process behind this service gone?

        The answer is not a guess: it is set by the watcher that saw
        the child process exit.  A runtime whose process is gone is not
        an address, whatever its ``ready`` flag still says.
        """
        return self.exit is not None

    @property
    def alive(self) -> bool:
        """Is the process behind this service still running?

        The mirror of :attr:`dead`, and the question a reader asks
        first: "is the thing I am pointing at still there?".  It is
        answered by the watcher that saw the child process exit, so it
        is not a guess — and it is ``False`` for a runtime whose
        process is gone, whatever its ``ready`` flag still says.
        """
        return not self.dead

    @property
    def usable(self) -> bool:
        """May a request be sent to this runtime's port?

        Only a runtime that says the service came up, was not a
        failure, was not explicitly marked unusable, and carries a port
        may be used as an address.  Everything else — including a
        runtime that is merely "not ready yet" — is not an address.

        A runtime whose **process is gone** is not an address either
        (2026-10-26, repair-r1-47): the port it names is either
        refused or held by somebody else, and a round that keeps
        handing it out sends its VPs into a dead end.
        """
        if self.unusable:
            return False
        if self.dead:
            return False
        if not self.ready:
            return False
        if self.origin == "failed":
            return False
        return bool(self.port)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "port": self.port,
            "declared_port": (
                self.declared_port if self.declared_port is not None else self.port
            ),
            "pid": self.pid,
            "pgid": self.pgid,
            "start_epoch": self.start_epoch,
            "start_cmd": self.start_cmd,
            "cwd": self.cwd,
            "log_path": self.log_path,
            "origin": self.origin,
            "ready": self.ready,
            "reap_on_exit": self.reap_on_exit,
            "detail": self.detail,
            LEASE_KEY: self.lease,
            "owner_token": self.owner_token,
            "reclaimed": self.reclaimed,
            "reclaim_reason": self.reclaim_reason,
            "unusable": self.unusable,
            "failure_reason": self.failure_reason,
            "data_plane": (
                self.data_plane.to_dict() if self.data_plane is not None else None
            ),
            # Whether the process behind this service is still there,
            # and — when it is not — how it ended (2026-10-26,
            # repair-r1-47).  The ledger is what a later round reads to
            # decide whether it may reuse this address, so the death
            # has to be in it.
            "dead": self.dead,
            "exit": self.exit.to_dict() if self.exit is not None else None,
        }


@dataclass
class ServiceRuntimeMap:
    """Result of :func:`ensure_services`."""

    runtimes: Dict[str, ServiceRuntime] = field(default_factory=dict)
    duration_seconds: float = 0.0
    #: The token of the round that owns the services of this map
    #: (``<round_id>@<backend_pid>``). Empty when the map was built
    #: without a round — the services are then nobody's.
    lease_owner: str = ""

    @property
    def ready_names(self) -> List[str]:
        return sorted(n for n, r in self.runtimes.items() if r.ready)

    @property
    def unready_ports(self) -> List[int]:
        return sorted(r.port for r in self.runtimes.values() if not r.ready)

    @property
    def blocked_ports(self) -> List[int]:
        """Ports whose VPs must be BLOCKED — every service that is not
        ready, plus every runtime that failed outright."""
        return self.unready_ports

    def enabled(self) -> bool:
        return bool(self.runtimes)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "services": {n: r.to_dict() for n, r in self.runtimes.items()},
            "ready": self.ready_names,
            "unready_ports": self.unready_ports,
            "duration_seconds": round(self.duration_seconds, 2),
            # The round that owns these services. The ``services_ensured``
            # event carries it, so a reader can tell whose services these
            # are without having to reconstruct it from the ledger.
            "lease_owner": self.lease_owner,
            # The data plane of every service, in one place.  This is
            # what the round's ``services_ensured`` event carries: the
            # readiness verdict on its own says "it came up", and this
            # says "it came up **serving data**" — which is the fact
            # the 2026-10-24 round was missing.
            "data_plane": {
                n: (r.data_plane.to_dict() if r.data_plane is not None else None)
                for n, r in sorted(self.runtimes.items())
            },
        }


@dataclass
class ServiceLease:
    """The round's claim on one service.

    Written into the ledger entry of a service when the round starts it,
    and read back by every reaper. The 2026-10-25 reap could not answer
    the only question that mattered — "is a round still using this
    service?" — because the ledger entry named the process but carried
    no owner. This is that owner: ``owner`` names the round and the
    process that holds it (``<round_id>@<backend_pid>``), and the two
    pids let a reader check that the round is still alive.

    A lease is a claim, not a lock: it says "a round started this and
    says it is still here", and it expires on its own so a crashed
    round's services are still collected.

    ``service`` names the service the lease is **on**.  A round that
    declares two services holds two leases: they share the owner (the
    round) and differ in the service, the port and the listener.  A
    lease that does not say which service it is on cannot answer "is
    the process answering the mcode port the one I leased *for
    api-mcode*?" — and that is the question the mcode criterion turns
    on, because the other side of the round (the default claude
    backend) answers ports too.
    """

    owner: str = ""
    service: str = ""
    round_pid: int = 0
    backend_pid: int = 0
    port: int = 0
    listener_pid: Optional[int] = None
    heartbeat_at: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "owner": self.owner,
            "service": self.service,
            "round_pid": self.round_pid,
            "backend_pid": self.backend_pid,
            "port": self.port,
            "listener_pid": self.listener_pid,
            "heartbeat_at": self.heartbeat_at,
        }

    @classmethod
    def from_dict(cls, data: Any) -> Optional["ServiceLease"]:
        """A lease from a ledger entry, or ``None`` when there is none.

        A damaged lease reads as "no lease" rather than raising: the
        question it answers is "whose service is this", and an
        unreadable answer is an unknown answer, not a live one.
        """
        if not isinstance(data, dict):
            return None
        owner = str(data.get("owner") or "")
        if not owner:
            return None
        listener = data.get("listener_pid")
        try:
            return cls(
                owner=owner,
                service=str(data.get("service") or ""),
                round_pid=int(data.get("round_pid") or 0),
                backend_pid=int(data.get("backend_pid") or 0),
                port=int(data.get("port") or 0),
                listener_pid=int(listener) if listener else None,
                heartbeat_at=float(data.get("heartbeat_at") or 0.0),
            )
        except (TypeError, ValueError):
            return None


def make_lease(
    *,
    round_id: str,
    backend_pid: int,
    port: int,
    listener_pid: Optional[int] = None,
    round_pid: Optional[int] = None,
    service: str = "",
) -> ServiceLease:
    """The lease a round takes on a service it just started.

    ``round_id`` names the round; ``backend_pid`` is the process that
    runs it. The owner string carries both, so a reader that only has
    the ledger can still say which round a service belongs to.

    ``service`` names the service the lease is on.  It is what tells
    two leases of the same round apart.
    """
    owner = f"{round_id}@{int(backend_pid)}"
    return ServiceLease(
        owner=owner,
        service=str(service or ""),
        round_pid=int(round_pid or backend_pid),
        backend_pid=int(backend_pid),
        port=int(port),
        listener_pid=listener_pid,
        heartbeat_at=time.time(),
    )


def lease_state(
    lease: Optional[ServiceLease],
    *,
    ttl_seconds: float = LEASE_TTL_SECONDS,
    now: Optional[float] = None,
) -> str:
    """Is the service leased by a round that is still running?

    Three answers, and the middle one is the point:

    * ``"live"`` — the lease is fresh and its owner is alive. The
      service is in use by a running round, and a reaper must leave it
      alone.
    * ``"dead"`` — the lease is stale, or the round that took it is
      gone. The round is over and the service is an orphan.
    * ``"unknown"`` — there is no lease, or it cannot be read. Nobody
      can say who owns the service. It is **not** ``"live"``: the
      absence of a lease is not evidence of a running round, and a
      verdict that cannot tell those apart is a verdict that is always
      true.
    """
    if lease is None:
        return "unknown"
    current = time.time() if now is None else float(now)
    beat = float(lease.heartbeat_at or 0.0)
    if beat <= 0.0:
        return "dead"
    if beat > current:
        # A heartbeat from the future is a clock problem, not a dead
        # round — treat it as live rather than expose a running round's
        # service over a timestamp.
        return "live"
    if current - beat > float(ttl_seconds):
        return "dead"
    owner_pid = lease.backend_pid or lease.round_pid
    if owner_pid and not _pid_alive(int(owner_pid)):
        return "dead"
    return "live"


def lease_owner_pid(lease: Optional[ServiceLease]) -> int:
    """The process a lease names as its owner (``0`` when it names none).

    The owner token is ``<round_id>@<backend_pid>``, so the pid is
    readable from the token itself when the structured field is missing.
    """
    if lease is None:
        return 0
    try:
        pid = int(lease.backend_pid or 0)
    except (TypeError, ValueError):
        pid = 0
    if pid:
        return pid
    tail = str(lease.owner or "").rsplit("@", 1)[-1]
    try:
        return int(tail)
    except (TypeError, ValueError):
        return 0


def lease_is_owned_by(
    lease: Optional[ServiceLease], pid: int,
) -> bool:
    """Is this lease held by the process ``pid``?"""
    if lease is None or not pid:
        return False
    return lease_owner_pid(lease) == int(pid)


def lease_heartbeat_age(
    lease: Optional[ServiceLease], *, now: Optional[float] = None,
) -> Optional[float]:
    """How long ago the lease said "still here", in seconds.

    ``None`` when the lease says nothing: a lease without a heartbeat
    has no age, and "no age" is not "fresh".
    """
    if lease is None:
        return None
    try:
        beat = float(lease.heartbeat_at or 0.0)
    except (TypeError, ValueError):
        return None
    if beat <= 0.0:
        return None
    current = time.time() if now is None else float(now)
    return max(0.0, current - beat)


def lease_heartbeat_is_fresh(
    lease: Optional[ServiceLease],
    *,
    ttl_seconds: float = LEASE_TTL_SECONDS,
    now: Optional[float] = None,
) -> bool:
    """Is the lease's heartbeat still inside its window?

    A heartbeat from the future is a clock problem, not a dead round:
    it counts as fresh.
    """
    age = lease_heartbeat_age(lease, now=now)
    if age is None:
        return False
    return age <= float(ttl_seconds)


def lease_owner_is_alive(lease: Optional[ServiceLease]) -> bool:
    """Is the process the lease names still running?

    A lease whose owner is **provably gone** belongs to a round that is
    over: the heartbeat it left behind is stale news, and the service
    is an orphan a sweep is supposed to collect. A lease that names no
    process at all cannot be checked, so it is not held against it.
    """
    pid = lease_owner_pid(lease)
    if not pid:
        return True
    return _pid_alive(pid)


def lease_is_held_by_a_live_round(lease: Optional[ServiceLease]) -> bool:
    """Is this lease held by a round that is still speaking?

    **The** judgment every reaper makes about a service it does not own,
    in one place. The two cross-round sweeps — ``startup_sweep`` (a
    backend booting) and ``server_shutdown`` (a backend going down) —
    see the same plans directory, so they have to reach the same verdict
    on the same ledger entry; and the round-exit path has to agree with
    them about what "a live round" means. Two copies of the rule drift,
    and a drifted copy is a sweep that eventually takes a live round's
    service down.

    Both halves have to hold. The heartbeat says the round is still
    speaking; the owner being alive says it is still there to be spoken
    for. A lease whose owner is provably gone names a round that ended:
    the service is an orphan then, and collecting it is what stops the
    leak.

    A lease that is not there at all is not a live round — nobody
    claimed the service, so it is an orphan.
    """
    if lease is None:
        return False
    return lease_heartbeat_is_fresh(lease) and lease_owner_is_alive(lease)


# ---------------------------------------------------------------------------
# Process helpers
# ---------------------------------------------------------------------------


def _pid_alive(pid: int) -> bool:
    """Whether *pid* names a live process.

    Signal 0 does the existence check without delivering anything. A
    ``PermissionError`` means the process is there and we are simply not
    allowed to signal it — that is still alive.
    """
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, TypeError, ValueError):
        return False
    return True


def _process_group_of(pid: int) -> Optional[int]:
    """*pid*'s process group, or ``None`` if it cannot be determined.

    ``os.getpgid`` rather than a ``ps`` subprocess. The probe is asked for
    immediately after ``Popen`` returns, and that is a race: the child
    exists as a kernel task but ``ps`` can run before the scheduler has
    made it visible in the process table, so the probe answers with empty
    output and the caller records ``pgid=None``. A ``None`` here is not a
    cosmetic gap — ``stop_service`` reads it to decide whether it may
    signal the group at all, and without it the stop degrades to
    single-pid kills that leave the group behind.

    ``getpgid`` is the same lookup the kernel would do for ``kill``, with
    no subprocess to lose. It is also cheaper, which matters because this
    is on the spawn path. ``pgid <= 1`` is refused for the reason
    ``utils.process._signallable_pgid`` documents: 1 is ``kill(-1)``, a
    broadcast, and 0 is the caller's own group.
    """
    try:
        pgid = os.getpgid(pid)
    except (ProcessLookupError, PermissionError, OSError):
        # The process exited between the spawn and this call, or belongs
        # to another user. Either way there is no group of ours to record.
        return None
    if isinstance(pgid, bool) or not isinstance(pgid, int) or pgid <= 1:
        return None
    return pgid


def _process_groups_table() -> Optional[Dict[int, Tuple[int, int]]]:
    """``pid -> (ppid, pgid)`` for every process the platform reports.

    One read of the whole table, not one call per ancestor.

    The native reader comes first: on Linux it reads ``/proc/<pid>/stat``
    and on macOS it asks ``libproc`` for every pid's ``proc_bsdinfo``.
    Both answer the same question ``ps`` answers, and both answer it
    without starting a process — which matters in a sandbox, where
    ``ps`` may be refused outright and the whole table lost.

    ``ps`` rather than ``os.getpgid`` here, on purpose.  ``os.getpgid``
    is the kernel's own answer and it is the right one on the spawn
    path (see :func:`_process_group_of`), but the ancestors of this
    process are not being spawned by it: they are long-lived, and the
    kernel answers about them one call at a time.  The process table
    answers about all of them at once, and — this is the reason it is
    read here and not one ``getpgid`` at a time — it answers about
    *the caller's own* tree.  A caller that replaced ``os.getpgid`` (to
    describe a child process of its own) has that replacement applied
    to its ancestors as well, so the answer it reads back describes the
    process it asked about rather than the ancestor it needed, and the
    group it then refuses is a group nobody is in.

    **Fail-closed.**  A table that could not be read comes back as
    ``None`` — *not* as an empty table.  The difference is the whole
    point: an empty table says "this machine has no other processes",
    which is never true, and a caller that believed it would refuse
    nothing and signal a group that may hold the caller's own shell.
    ``None`` says "the tree around this stop is unknown", and the
    caller answers that by refusing to signal at all (see
    :func:`kill_service`).
    """
    table = _process_groups_table_native()
    if table is not None:
        return table
    return _process_groups_table_via_ps()


def _process_groups_table_native() -> Optional[Dict[int, Tuple[int, int]]]:
    """The process table read without starting a process, or ``None``.

    Linux reads ``/proc/<pid>/stat``; macOS asks ``libproc``.  Every
    other platform has no reader here and answers ``None`` — which is
    the fail-closed answer, not a gap.
    """
    try:
        if sys.platform.startswith("linux"):
            return _read_proc_table(Path("/proc"))
        if sys.platform == "darwin":
            return _read_libproc_table()
    except Exception:  # pragma: no cover - defensive: never raise
        return None
    return None


def _read_proc_table(root: Path) -> Optional[Dict[int, Tuple[int, int]]]:
    """Read ``pid -> (ppid, pgid)`` out of a ``/proc``-shaped *root*.

    ``/proc/<pid>/stat`` is ``pid (comm) state ppid pgrp ...``.  The
    ``comm`` is the executable name in parentheses and it may contain
    spaces *and* parentheses, so the fields are taken from the **last**
    ``)`` in the line rather than from a split of the whole line.

    One unreadable or unparseable pid costs that pid and nothing else:
    a process that exits between the directory listing and the read
    must not cost the whole table.
    """
    table: Dict[int, Tuple[int, int]] = {}
    try:
        entries = list(root.iterdir())
    except (OSError, ValueError):
        return None
    for entry in entries:
        name = entry.name
        if not name.isdigit():
            continue
        try:
            raw = (entry / "stat").read_text()
        except (OSError, ValueError):
            continue
        close = raw.rfind(")")
        if close < 0:
            continue
        fields = raw[close + 2:].split()
        if len(fields) < 3:
            continue
        try:
            ppid = int(fields[1])
            pgid = int(fields[2])
        except ValueError:
            continue
        table[int(name)] = (ppid, pgid)
    if not table:
        return None
    return table


def _read_libproc_table() -> Optional[Dict[int, Tuple[int, int]]]:
    """Read ``pid -> (ppid, pgid)`` out of macOS's ``libproc``.

    ``proc_listpids`` gives every pid the kernel knows about, and
    ``proc_pidinfo`` with ``PROC_PIDTBSDINFO`` gives the parent pid and
    the process group of each of them.  Both are the kernel's own
    answers, which is what ``ps`` prints — so this reader and the
    ``ps`` reader agree by construction.

    The layout of ``struct proc_bsdinfo`` is fixed by the SDK headers;
    the field order below is theirs and ``sizeof`` must stay at 136.
    """
    try:
        import ctypes

        libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
    except Exception:
        return None

    PROC_ALL_PIDS = 1
    PROC_PIDTBSDINFO = 3

    class _ProcBsdInfo(ctypes.Structure):
        _fields_ = [
            ("pbi_flags", ctypes.c_uint32),
            ("pbi_status", ctypes.c_uint32),
            ("pbi_xstatus", ctypes.c_uint32),
            ("pbi_pid", ctypes.c_uint32),
            ("pbi_ppid", ctypes.c_uint32),
            ("pbi_uid", ctypes.c_uint32),
            ("pbi_gid", ctypes.c_uint32),
            ("pbi_ruid", ctypes.c_uint32),
            ("pbi_rgid", ctypes.c_uint32),
            ("pbi_svuid", ctypes.c_uint32),
            ("pbi_svgid", ctypes.c_uint32),
            ("rfu_1", ctypes.c_uint32),
            ("pbi_comm", ctypes.c_char * 16),
            ("pbi_name", ctypes.c_char * 32),
            ("pbi_nfiles", ctypes.c_uint32),
            ("pbi_pgid", ctypes.c_uint32),
            ("pbi_pjobc", ctypes.c_uint32),
            ("e_tdev", ctypes.c_uint32),
            ("e_tpgid", ctypes.c_uint32),
            ("pbi_nice", ctypes.c_int32),
            ("pbi_start_tvsec", ctypes.c_uint64),
            ("pbi_start_tvusec", ctypes.c_uint64),
        ]

    try:
        needed = libproc.proc_listpids(PROC_ALL_PIDS, 0, None, 0)
        if not needed or needed <= 0:
            return None
        buffer = (ctypes.c_int * (needed // 4 + 64))()
        written = libproc.proc_listpids(
            PROC_ALL_PIDS, 0, ctypes.byref(buffer), ctypes.sizeof(buffer),
        )
        if not written or written <= 0:
            return None
        pids = [p for p in buffer[: written // 4] if p > 0]

        info = _ProcBsdInfo()
        table: Dict[int, Tuple[int, int]] = {}
        for pid in pids:
            got = libproc.proc_pidinfo(
                pid, PROC_PIDTBSDINFO, 0,
                ctypes.byref(info), ctypes.sizeof(info),
            )
            if not got or got <= 0:
                continue
            table[pid] = (int(info.pbi_ppid), int(info.pbi_pgid))
    except Exception:
        return None
    if not table:
        return None
    return table


def _process_groups_table_via_ps() -> Optional[Dict[int, Tuple[int, int]]]:
    """The process table as ``ps`` prints it, or ``None``.

    The fallback for a platform whose native reader did not answer.
    A ``ps`` that cannot be run, times out, or fails as a subprocess
    contributes nothing — and "nothing" here is ``None``, not ``{}``:
    the caller has to be able to tell "the machine is empty" (never
    true) from "the table could not be read".

    A ``ps`` that exits non-zero but still printed something readable
    is parsed all the same: what it printed is the truth about the
    machine, and the exit code only says the output is incomplete.

    The census runs through the **real** ``Popen`` (see
    :data:`_REAL_POPEN`): it is an observation point, and an
    observation point a fixture can replace is not one.
    """
    output = _run(["ps", "-axo", "pid=,ppid=,pgid="], timeout=10)
    if output is None:
        return None
    table: Dict[int, Tuple[int, int]] = {}
    for line in output.splitlines():
        fields = line.split()
        if len(fields) < 3:
            continue
        try:
            pid = int(fields[0])
            ppid = int(fields[1])
            pgid = int(fields[2])
        except ValueError:
            continue
        table[pid] = (ppid, pgid)
    if not table:
        return None
    return table


def _process_tree_available(
    table: Optional[Dict[int, Tuple[int, int]]],
) -> bool:
    """Whether the process tree around this stop could be read.

    ``None`` (the table could not be read) and ``{}`` (nothing to read)
    are both "not available": only a table with at least one entry is
    evidence that the tree is known.
    """
    return bool(table)


#: The "no table was passed" marker for the functions that read the
#: process table.
#:
#: It exists because ``None`` is **not** an omitted argument here: it
#: is the answer "the table was read and could not be read".  Without
#: the marker, an explicit ``None`` would be read as "no table, go and
#: read one", and a stop whose table is unavailable would read the
#: table again — and again — each read costing a ``ps`` fallback that
#: may sit in its timeout.
_PROCESS_TABLE_UNSET = object()


def _ancestor_process_groups(
    max_depth: int = 8,
    table: Any = _PROCESS_TABLE_UNSET,
) -> Set[int]:
    """The process groups that hold one of this process's ancestors.

    A stop must never group-signal a group that holds an ancestor of
    the caller.  The shape that matters is the one the CI hit: the
    caller lives in a group of its own (a service started with
    ``start_new_session=True``), and the group it is asked to stop holds
    the shell that is waiting for the test session.  Signalling that
    group kills the shell, the shell forwards the signal to the child it
    waits for, and the caller dies of a signal it never sent.

    The walk is bounded, and a table that could not be read contributes
    nothing: the caller then knows the tree is unknown and fails
    closed (see :func:`_process_groups_table`).

    *table* is the process table the walk reads.  It is passed in when
    the caller already has one, so that a stop that needs both the
    groups and the pids reads the table once instead of twice.  An
    explicit ``None`` means "already read, and unavailable" — the walk
    then reads nothing and contributes nothing.
    """
    if table is _PROCESS_TABLE_UNSET:
        table = _process_groups_table()
    if not table:
        return set()
    groups: Set[int] = set()
    try:
        pid = int(os.getpid())
    except OSError:
        return groups
    seen: Set[int] = set()
    for _ in range(max_depth):
        entry = table.get(pid)
        if entry is None:
            break
        ppid, pgid = entry
        if pgid > 1:
            groups.add(pgid)
        if ppid <= 1 or ppid in seen:
            break
        seen.add(ppid)
        pid = ppid
    return groups


def _ancestor_pids(
    max_depth: int = 8,
    table: Any = _PROCESS_TABLE_UNSET,
) -> Set[int]:
    """The pids of this process's ancestors.

    The groups above are refused; the pids are the other half of the
    same danger.  A stop that refuses a group falls back to the pids it
    was about, and a pid that has been recycled onto the caller's own
    shell is a signal the caller sends to the process that owns it.

    *table* is the process table the walk reads; an explicit ``None``
    means "already read, and unavailable" (see
    :data:`_PROCESS_TABLE_UNSET`).
    """
    if table is _PROCESS_TABLE_UNSET:
        table = _process_groups_table()
    if not table:
        return set()
    pids: Set[int] = set()
    try:
        pid = int(os.getpid())
    except OSError:
        return pids
    seen: Set[int] = set()
    for _ in range(max_depth):
        entry = table.get(pid)
        if entry is None:
            break
        ppid, _pgid = entry
        if ppid <= 1 or ppid in seen:
            break
        seen.add(ppid)
        pids.add(ppid)
        pid = ppid
    return pids


def _ancestor_walk_sees_the_caller(table: Any) -> bool:
    """Whether the ancestor walk can walk at all.

    The walk starts at the caller and reads the caller's own entry out
    of the table; if the table has no entry for the caller — because
    it could not be read, or because it does not hold this process —
    the walk contributes nothing, and the ancestors are protected only
    by the kernel's own answer about the immediate parent (see
    :func:`_protected_groups`).

    *table* is the process table the walk reads.  ``None`` means
    "already read, and unavailable" (see :data:`_PROCESS_TABLE_UNSET`).
    """
    if not _process_tree_available(table):
        return False
    try:
        own = int(os.getpid())
    except OSError:
        return False
    return own in table


def _protected_groups(
    table: Any = _PROCESS_TABLE_UNSET,
) -> Set[int]:
    """The groups a group-signal must never touch.

    Two of them, and they are the same kind of danger:

    * the caller's own group — that is the caller and everything it
      owns;
    * the group of any of the caller's ancestors — the shell that owns
      the test session, the executor that owns the caller.  Signalling
      that group takes the ancestor with it, and an ancestor that
      forwards a signal to its child takes the caller down too.

    The set is computed per call rather than cached: the tree around a
    stop is short-lived, and a cached answer would be an answer about a
    tree that no longer exists.

    The caller's **immediate parent** is protected when the process
    table could not be read: the kernel knows the parent's group
    without anybody reading a table, and the parent is the process that
    most often forwards a signal to the caller.  This is the one
    ancestor protection that does not depend on the table, and it is
    why a table that could not be read still has *some* protection
    rather than none.

    When the table *could* be read, the ancestor walk below already
    covers the parent — the walk reads the caller's own entry and
    follows its parent — so the kernel is not asked about the same
    tree a second time.  Two questions about one tree can disagree
    (the walk's table and the kernel's live answer), and a stop that
    protects two different answers protects a group nobody is in.

    *table* is the process table the ancestors are read out of.  An
    explicit ``None`` means "already read, and unavailable" (see
    :data:`_PROCESS_TABLE_UNSET`) — the ancestors are then not read
    again.
    """
    if table is _PROCESS_TABLE_UNSET:
        table = _process_groups_table()
    groups: Set[int] = set()
    try:
        own = int(os.getpgrp())
    except OSError:
        own = None
    if own is not None and own > 1:
        groups.add(own)
    if not _ancestor_walk_sees_the_caller(table):
        parent_pgid = _immediate_parent_group()
        if parent_pgid is not None and parent_pgid > 1:
            groups.add(parent_pgid)
    groups |= _ancestor_process_groups(table=table)
    return groups


def _immediate_parent_group() -> Optional[int]:
    """The process group of this process's immediate parent, or ``None``.

    Read from the kernel, so it does not need the process table and it
    is available even when the table could not be read at all.
    """
    try:
        ppid = int(os.getppid())
    except (OSError, ValueError):
        return None
    if ppid <= 1:
        return None
    try:
        return int(os.getpgid(ppid))
    except (OSError, ValueError):
        return None


def _protected_pids(
    table: Any = _PROCESS_TABLE_UNSET,
) -> Set[int]:
    """The pids a stop must never signal: the caller and its ancestors.

    The same two dangers the groups are refused for, seen one pid at a
    time.  A stop that is refused a group falls back to the pids it was
    about, so the pids need the same protection the groups get: the
    caller is never a target of its own stop, and neither is the shell
    that owns it.

    The immediate parent is protected without the process table, for
    the same reason its group is (see :func:`_protected_groups`): the
    kernel knows it without a table.  When the table could be read, the
    ancestor walk already covers the parent, so the fallback is only
    for the tree that could not be read.

    *table* is the process table the ancestors are read out of; an
    explicit ``None`` means "already read, and unavailable" (see
    :data:`_PROCESS_TABLE_UNSET`).
    """
    if table is _PROCESS_TABLE_UNSET:
        table = _process_groups_table()
    pids: Set[int] = set()
    try:
        pids.add(int(os.getpid()))
    except OSError:
        pass
    if not _ancestor_walk_sees_the_caller(table):
        try:
            ppid = int(os.getppid())
        except (OSError, ValueError):
            ppid = 0
        if ppid > 1:
            pids.add(ppid)
    pids |= _ancestor_pids(table=table)
    return pids


#: The program a declared service is started through.
#:
#: It does four things, in this order:
#:
#: 1. Drops the environment variables that name a descriptor. A
#:    descriptor number only means something in the process that
#:    published it, and a child inherits the *variable* without
#:    inheriting the pipe behind it -- so the number names something
#:    else in the child. ``credentials.read_secret_fd`` closes whatever
#:    number it is given, and in the child that number is the event
#:    loop's own selector: the service was dying of ``Bad file
#:    descriptor`` before it was ready. The launcher's own handoff is
#:    untouched by this -- it execs the backend directly, where the
#:    numbers are valid, and that path does not go through here.
#: 2. Names the child's own directory in ``PWD`` (2026-11-02). The
#:    inherited ``PWD`` is the *parent's* directory, and it is inherited
#:    verbatim -- ``bash`` does not repair a relative one -- so a backend
#:    started with ``PWD=.`` hands every service it starts a ``PWD``
#:    that names nothing. A service's ``start_cmd`` routinely builds its
#:    file names from ``$PWD`` ("the executor lives at
#:    ``$PWD/backend/tests/...``"), and those names are resolved against
#:    the child's working directory: a relative ``PWD`` turns
#:    ``<project>/backend/tests/...`` into
#:    ``<project>/backend/./backend/tests/...`` -- a file that is not
#:    there -- and every plan the service was started for dies before it
#:    runs. The wrapper is the last place that knows the child's own
#:    directory for sure, so that is where the child is told what its
#:    ``PWD`` is.
#: 3. Calls ``setsid()``, so the service runs in a session of its own
#:    and outlives the backend that started it.
#: 4. Execs the real command, unchanged.
_DETACHED_WRAPPER_SOURCE = (
    "import os,sys\n"
    "for _name in [k for k in os.environ if k.startswith("
    f"{_SECRET_FD_ENV_PREFIX!r})]:\n"
    "    del os.environ[_name]\n"
    "try:\n"
    "    os.environ['PWD']=os.getcwd()\n"
    "except OSError:\n"
    "    pass\n"
    "os.setsid()\n"
    "os.execvp(sys.argv[1], sys.argv[1:])\n"
)


#: How long the spawn path waits for the child to report that it has
#: made itself a process-group leader.
_DETACHED_PGID_TIMEOUT_SECONDS = 5.0


def _detached_argv(start_cmd: str) -> List[str]:
    """The argv a declared service is started with.

    The command is handed to the wrapper as it stands -- one argv
    element, never re-parsed and never re-quoted -- and the wrapper
    execs it through the same shell the service has always been started
    with, so the command sees the shell it expects.
    """
    return [
        sys.executable or "/usr/bin/python3",
        "-c",
        _DETACHED_WRAPPER_SOURCE,
        "/bin/bash",
        "-lc",
        start_cmd,
    ]


def _detached_pgid_of(pid: int) -> Optional[int]:
    """*pid*'s process group, once the child has made itself a leader.

    The child calls ``setsid()`` itself -- see :func:`_detached_argv` --
    so for a moment after ``Popen`` returns it is still a member of
    *our* group. Recording that group would hand :func:`stop_service` a
    pgid that names the caller's own processes, and signalling it would
    take down the backend that asked for the service. So wait for the
    separation, and record nothing rather than record the caller's
    group.
    """
    deadline = time.monotonic() + readiness_budget_seconds(
        _DETACHED_PGID_TIMEOUT_SECONDS
    )
    while True:
        pgid = _process_group_of(pid)
        if pgid is None:
            # The child is gone; there is no group left to record.
            return None
        if pgid == pid:
            # It leads its own group now, so the separation has happened.
            return pgid
        if time.monotonic() >= deadline:
            # The separation did not happen in time.  The answer is a
            # **failure**, not a fallback: the only group this pid is
            # known to be in is the caller's own, and recording that
            # would hand the next stop a group whose members include
            # the backend that asked for the service.  So nothing is
            # recorded, and the stop that reads it degrades to the
            # individual pids.
            logger.warning(
                "[service_manager] pid=%s did not become a process-group "
                "leader within %.1fs; recording no group",
                pid, _DETACHED_PGID_TIMEOUT_SECONDS,
            )
            return None
        time.sleep(0.01)


def _process_start_epoch(pid: int) -> Optional[float]:
    """When the process started, as ``ps`` reports it.

    Whether two start times mean "the same process" is decided in
    :mod:`process_identity` — one identity rule, and not two — so this
    is only the raw reading.
    """
    raw = _run(["ps", "-p", str(pid), "-o", "lstart="])
    if not raw:
        return None
    from service_freshness import _parse_ps_lstart  # local: private helper

    return _parse_ps_lstart(raw)


def _child_cpu_seconds(pid: int) -> Optional[float]:
    """How much CPU the child has used, in seconds -- or ``None``.

    The question this answers is "was the child busy or stuck".  A
    child that is still importing burns CPU; a child that is blocked on
    something -- a lock, a network read, a queue -- does not.  Both look
    the same from the outside: no output, still running, budget gone.
    They are two different problems, so the failure line has to be able
    to tell them apart, and it cannot do that from the log alone.

    ``ps`` prints the cumulative CPU time as ``[[dd-]hh:]mm:ss.ss``,
    so the parts are folded into seconds from the right.
    """
    raw = _run(["ps", "-p", str(pid), "-o", "time="])
    if not raw:
        return None
    text = raw.strip().split("-")[-1]  # drop a leading "dd-" day count
    total = 0.0
    for part in text.split(":"):
        try:
            total = total * 60 + float(part)
        except ValueError:
            return None
    return total

def _spawn_anchor(pid: int) -> Optional[float]:
    """When the child *actually* started, according to the kernel.

    Our own clock is not that record.  Between the fork and the
    reading the parent can be descheduled — the root-cause report
    caught the anchor five seconds late once, and the identity
    comparison only tolerates two — so a reading of our clock would
    make the stop path call our own service "recycled" and refuse to
    stop it: the port stays held and the next round waits for a
    service that is not coming (2026-11-03, VP-018, L2).

    The kernel knows when the child started, and :mod:`process_identity`
    is the one place that knows how to ask it
    (:func:`process_identity.probe`), so the anchor is taken from there
    and the identity rule stays in one place.  The ``ps`` fallback
    inside that module only resolves the second — still inside the
    tolerance, and still the *kernel's* second rather than ours.

    Our own clock is the fallback for the one case where the kernel
    cannot say: the ``ps`` probe can lose the race against the process
    table and answer with nothing.  That reading is taken **before**
    the probe, so it is the closest to the fork it can be — the child
    cannot have started before the fork, so the earliest reading is
    the least wrong one.  It is not a value the report's L2 has to
    reject: that rule is about an anchor that is *known* to be off
    (five seconds late, behind the group wait), and this one is taken
    at the earliest moment the fork allows.
    """
    fallback = time.time()
    try:
        identity = probe_process_identity(int(pid))
    except Exception as exc:  # noqa: BLE001 - a probe is best-effort
        logger.debug(
            "[service_manager] could not read the anchor of pid=%s: %s", pid, exc
        )
        identity = None
    if identity is not None and identity.create_time is not None:
        return float(identity.create_time)
    return fallback


def _run(argv: Sequence[str], timeout: int = 10) -> Optional[str]:
    """Best-effort subprocess helper; never raises.

    The command is run through the **real** ``Popen``, captured at
    import time (:data:`_REAL_POPEN`).  A census is an observation
    point, and an observation point a fixture can replace is not one:
    the census would vanish from the record of what the run spawned,
    and a census nobody saw is a census that hid a second process.

    ``subprocess.run`` stays the door for a caller that has *replaced*
    it: such a caller is asking for a table rather than for the
    machine, and that request is answered.

    The spawn itself is :func:`_run_probe`, which is what keeps it out
    of the sight of a test that replaced ``subprocess.Popen`` to watch
    the product's own service spawn.
    """
    result = _run_probe(list(argv), timeout=timeout)
    if result is None:
        logger.debug("[service_manager] %s could not be run", argv)
        return None
    _returncode, stdout, _stderr = result
    return stdout.strip()


# ---------------------------------------------------------------------------
# Declared harness + process environment
# ---------------------------------------------------------------------------

#: The environment variable that selects which CLI backend a process
#: runs.  The same name as :data:`harness.registry.HARNESS_ENV_VAR`;
#: spelled out here because this module must not import the harness
#: layer — the service manager runs before any backend is selected, and
#: a plan's declaration is what names the backend, not the registry.
HARNESS_ENV_VAR = "PDT_HARNESS"

#: Any assignment of the harness variable in a declaration's command,
#: whatever the value looks like.  Used to answer "does this
#: declaration say anything about the backend at all", which is a
#: different question from "which backend does it pin".
_HARNESS_ASSIGNMENT_RE = re.compile(
    r"(?:^|[\s;&|])(?:export\s+)?"
    + re.escape(HARNESS_ENV_VAR)
    + r"=(?P<value>[^\s;&|'\"]*)"
)

#: A backend name: what :mod:`harness.registry` accepts.
_HARNESS_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def harness_assignment(decl: ServiceDeclaration) -> Optional[str]:
    """The value the declaration's command assigns to the harness variable.

    ``None`` when the command says nothing about the harness at all —
    the default claude path, which pins none.  The raw text is returned
    rather than a validated name, because "assigned a value this module
    cannot check" and "assigned no value" are different facts and the
    caller has to treat them differently.
    """
    command = str(getattr(decl, "start_cmd", "") or "")
    if not command:
        return None
    value = None
    for match in _HARNESS_ASSIGNMENT_RE.finditer(command):
        value = match.group("value")
    return value


def declared_harness(decl: ServiceDeclaration) -> Optional[str]:
    """The CLI backend the declaration's ``start_cmd`` pins, or ``None``.

    A declaration whose command says ``export PDT_HARNESS=mcode`` is a
    declaration about the **mcode** backend: the service it starts is
    the mcode side of the round, and the process that answers for it has
    to actually run under that harness.  A restart that quietly loses
    the export leaves a process that still answers the service's port —
    a "configured but not actually in effect" service, which has to fail
    loudly rather than pass.

    ``None`` when the command pins no harness, or pins one this module
    cannot read statically (a value that is itself a shell expansion).
    The second case is *not* the same as the first, and
    :func:`harness_assignment` is what tells them apart.
    """
    value = harness_assignment(decl)
    if value is None or not _HARNESS_NAME_RE.match(value):
        return None
    return value


def process_environment(pid: int) -> Optional[Dict[str, str]]:
    """The environment of *pid*, or ``None`` when it cannot be read.

    Linux has ``/proc/<pid>/environ`` — exact, and NUL-separated.  On
    macOS/BSD the environment is not a file: ``ps -E`` appends it to the
    command line, so the command is stripped off first and what is left
    is the environment.  A ``KEY=value`` that belongs to the *command
    line* is therefore not mistaken for an environment entry.

    Never raises.  A process that died between the spawn and the read is
    a fact the caller has to handle, not an exception — and "could not
    read it" is an answer the caller must be able to act on.
    """
    if not pid:
        return None
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return None

    environ_path = Path("/proc") / str(pid) / "environ"
    try:
        if environ_path.exists():
            raw = environ_path.read_bytes()
            env: Dict[str, str] = {}
            for chunk in raw.split(b"\0"):
                text = chunk.decode("utf-8", errors="replace")
                key, sep, value = text.partition("=")
                if sep and key:
                    env[key] = value
            return env or None
    except OSError as exc:
        logger.debug(
            "[service_manager] could not read /proc/%s/environ: %s",
            pid, exc,
        )
        return None

    # macOS/BSD: the environment is appended to the command line.
    listing = _run(["ps", "-ww", "-E", "-p", str(pid)])
    if not listing:
        return None
    line = None
    for candidate in listing.splitlines():
        tokens = candidate.split()
        if tokens and tokens[0] == str(pid):
            line = candidate
            break
    if line is None:
        return None

    command = _run(["ps", "-ww", "-p", str(pid), "-o", "command="])
    env_part = line
    if command and command in line:
        env_part = line.split(command, 1)[1]

    env = {}
    for token in env_part.split():
        key, sep, value = token.partition("=")
        if not sep or not key:
            continue
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", key):
            continue
        env[key] = value
    return env or None
# Kill events — who asked this service to die?
# ---------------------------------------------------------------------------
#
# The 2026-10-26 round brought its api service up at 02:21:49 and
# recorded it as ready.  Two seconds later the service was gone, and the
# only trace of the death was on the **service's** side::
#
#     received SIGTERM pid=43904 verifying_plans=[]
#
# Nothing said *who* sent that signal, and nothing said *why*.  The
# same shape had happened twice before (2026-10-24 at 21:44 and 21:54) —
# three rounds in a row, each losing its service two or three seconds
# after it came up, each finding out from a VP that met a refused
# connection minutes later.
#
# The gap was structural.  The signals were sent from scattered places:
# the round's own reap, the startup sweep, the shutdown sweep, the
# execution-subprocess cleanup.  Each of them was right to send a
# SIGTERM; none of them left a record.  "The service died" had no
# "somebody asked it to" beside it, so the round could not tell a sweep
# from a shutdown from a rival round's reap — it could only see the
# corpse.
#
# So the signals converge on one function — :func:`kill_service` — and
# that function writes the request down **before** the signal goes out.
# The request carries the pid, the port, the caller, the reason, the
# round the service belonged to, and a hint at the call site.  The next
# death of this shape is read out of the round's own event stream
# instead of being reconstructed from timestamps.
#
# Two rules make the stream worth reading:
#
#   * **The request is written before the signal is sent.**  A signal
#     can take the round's log with it; a request written afterwards is
#     a request nobody can trust to describe what happened.
#   * **A broken log never costs a round.**  A failed write is one line
#     on stderr, and the signal goes out anyway: refusing to kill
#     because the log could not be written would trade a recorded death
#     for an unrecorded one.


def kill_events_path(plan_dir: Path) -> Path:
    """Where a plan's kill event stream lives."""
    return Path(plan_dir) / ADDRESS_EVENTS_DIRNAME / KILL_EVENTS_FILENAME


def kill_event_directory(plan_dir: Path) -> Path:
    """The directory a plan's kill event stream lives in."""
    return Path(plan_dir) / ADDRESS_EVENTS_DIRNAME


def record_kill_event(plan_dir: Path, payload: Dict[str, Any]) -> bool:
    """Append one kill request to the plan's stream.

    Never raises.  A failed write costs one line on stderr and returns
    ``False`` — a round must not die because its log could not be
    written, and the signal that follows must not be held back by it.
    """
    return record_kill_event_in(kill_event_directory(plan_dir), payload)


def record_kill_event_in(directory: Path, payload: Dict[str, Any]) -> bool:
    """Append one kill request to the stream in *directory*.

    The directory is the plan's own address-event directory when the
    round that stopped the service named a plan, and the service's own
    log directory when it did not (see
    :func:`_kill_event_fallback_dir`).  Either way the request is
    written down: "there is no kill request" must never be the reason a
    death cannot be explained (2026-11-03, VP-018).

    Never raises, for the same reason :func:`record_kill_event` does.
    """
    path = Path(directory) / KILL_EVENTS_FILENAME
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        with path.open("a", encoding="utf-8") as fp:
            fp.write(line + "\n")
    except (OSError, TypeError, ValueError) as exc:
        print(
            "[service_manager] could not write kill event to "
            f"{path}: {exc}",
            file=sys.stderr,
        )
        return False
    return True


def read_kill_events(plan_dir: Path) -> List[Dict[str, Any]]:
    """Read a plan's kill event stream.

    A line that is not a JSON object is skipped rather than fatal: one
    torn line must not hide the requests around it.
    """
    return read_kill_events_in(kill_event_directory(plan_dir))


def read_kill_events_in(directory: Path) -> List[Dict[str, Any]]:
    """Read the kill event stream in *directory*.

    See :func:`read_kill_events`; this is the same read, with the
    directory named instead of the plan it belongs to.
    """
    path = Path(directory) / KILL_EVENTS_FILENAME
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return []
    events: List[Dict[str, Any]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(payload, dict):
            events.append(payload)
    return events


def _kill_event_fallback_dir(runtime: Any) -> Optional[Path]:
    """Where a kill request goes when the round named no plan.

    The plan directory is where the round's own event stream lives, and
    a caller that stops a service outside a round names no plan — the
    tests do it, and so does anything that stops a service it found
    rather than started.  Those requests used to be dropped on the
    floor, because the plan directory was the only place a request
    could be written to.

    The service's own log directory is the one place the service is
    sure to exist, so the request goes there.  The spawn registry is
    the second choice: it is where this run writes its processes down,
    and a kill request belongs next to the record of what it stopped.
    """
    log_path = str(getattr(runtime, "log_path", "") or "")
    if log_path:
        return Path(log_path).parent
    module = orphan_reaper
    if module is not None:
        try:
            registry = module.spawn_registry_path()
        except Exception:  # noqa: BLE001 - a registry is a nicety
            registry = None
        if registry is not None:
            return Path(registry).parent
    return None


def _kill_stack_hint(depth: int = 5) -> str:
    """A short hint at where a kill was asked for.

    The file **name** only, never the full path: the plan's own log is
    read by people who have no business seeing the operator's home
    directory, and the file name plus the line number is what actually
    identifies the call site.
    """
    frames = traceback.extract_stack()[:-1]
    parts = [
        f"{Path(frame.filename).name}:{frame.lineno} {frame.name}"
        for frame in frames[-depth:]
    ]
    return " <- ".join(parts)


#: "The process group has not been decided yet" — distinct from "the
#: process group is ``None``", which means "there is no group, signal
#: the pids one by one".  The distinction matters: a caller that has
#: already resolved the group (and already found it to be *our* own
#: group, which must never be signalled) has to be able to say so.
_UNSET_PGID = object()


# ---------------------------------------------------------------------------
# The kill audit
# ---------------------------------------------------------------------------
#
# Every ``os.kill`` / ``os.killpg`` this process sends is written down
# before it goes out, so "who sent the signal" is read from disk rather
# than inferred from a ``Terminated`` line.  The recorder lives in
# :mod:`kill_audit` and nowhere else: this module used to carry a copy
# of it, and two copies meant two hooks in any process that imported
# both -- one line per signal written twice, and two caps that drifted
# apart.  Importing the module installs the hook.
_kill_audit.install_kill_audit()
# The identity gate of the stop path (2026-11-03, VP-018)
# ---------------------------------------------------------------------------
#
# A pid is not an identity: the kernel recycles them, and a service that
# died a moment ago hands its number to the next process the kernel
# makes.  On a busy machine that next process is another service that
# has just come up -- and a stop that is one second late kills it, on
# the strength of a record about a different process.
#
# The reaping path has always had an answer to "is this pid still the
# process the ledger recorded?" (``_pid_reused``); the **stop** path
# had none, and the two answers disagreed.  That disagreement is what
# turned one late stop into a service that died two seconds after it
# came up and was reported as "stopped by the round".
#
# The gate below is the stop path's answer, and it is asked through
# :mod:`process_identity` -- one identity rule, not two.
#
# What the gate refuses is a pid it cannot place in time: one the
# kernel has handed to somebody else (the anchor says another start
# time), and one it cannot place **at all**, because the runtime never
# recorded a start time for it.  The report is explicit about the
# second case (2026-11-03, VP-018, L2): when the start time cannot be
# recorded, record ``None`` and let the stop path refuse to signal --
# an answer that is five seconds out is worse than no answer, because
# it looks like an answer.
#
# One case is not a refusal: a pid that names **no live process**
# cannot be a stranger, and the kernel refuses the signal itself.


#: The pid is still the process the runtime recorded.
_STOP_IDENTITY_OK = "ok"

#: The pid is alive, but it started at another time: the kernel has
#: handed the number to somebody else.
_STOP_IDENTITY_RECYCLED = "recycled"

#: The pid is alive and the runtime recorded **no** start time, so the
#: number cannot be placed in time: it is nobody's until proven
#: otherwise (2026-11-03, VP-018, L2).
_STOP_IDENTITY_UNANCHORED = "unanchored"

#: No live process holds the number -- there is nothing to protect.
_STOP_IDENTITY_UNCONFIRMED = "unconfirmed"


def _identity_started_at(
    identity: Any,
    *,
    create_time: Optional[float],
    tolerance: float = CREATE_TIME_TOLERANCE,
) -> bool:
    """True when *identity* is the process that started at *create_time*.

    The start time **is** the identity.  A pid is a number the kernel
    hands out and hands back again; the start time says which life a
    number belonged to.  The rules, in the order they are applied:

    * no identity, no match -- an unreadable pid is never a match;
    * pid 1 and this process never match -- the caller decides whether
      to signal, and these are never the intended target;
    * both sides must have a start time, and they must be within
      *tolerance* seconds -- a pid that has been recycled reports a
      start time from a different life.

    Every check can only **prevent** a match.  There is no reading of
    the arguments that makes a mismatched identity match.

    The stop path is the caller that needs this question answered on
    its own terms: it recorded *when* it spawned the service and never
    wrote down the command line, so the command line cannot be part of
    the answer here.  The probe it reads is the same one the executor's
    spawn record and the reaper's own check use -- one identity rule,
    not two.
    """
    if identity is None:
        return False
    pid = getattr(identity, "pid", None)
    if not isinstance(pid, int) or isinstance(pid, bool):
        return False
    if pid <= 1:
        return False
    if pid == os.getpid():
        return False
    live = getattr(identity, "create_time", None)
    if live is None or create_time is None:
        return False
    try:
        return abs(float(live) - float(create_time)) <= float(tolerance)
    except (TypeError, ValueError):
        return False


def _stop_identity(runtime: Any, pid: int) -> Tuple[str, str]:
    """Is *pid* still the process *runtime* names?

    Returns ``(verdict, detail)``.  The verdict is one of
    :data:`_STOP_IDENTITY_OK`, :data:`_STOP_IDENTITY_RECYCLED`,
    :data:`_STOP_IDENTITY_UNANCHORED` and
    :data:`_STOP_IDENTITY_UNCONFIRMED`; the detail says why, in words
    that can be written into a kill request.

    The comparison is the one :mod:`process_identity` makes: the live
    process' start time against the one the runtime recorded, with the
    same two-second tolerance.  The answer is "recycled" only when the
    two **disagree** -- a number nobody holds is "unconfirmed", which
    is not a reason to kill and not a reason to refuse.

    A runtime with **no** anchor is "unanchored": it never recorded
    when its process started, so it cannot place the number in time
    (2026-11-03, VP-018, L2).  A *live* pid in that state is nobody's
    until proven otherwise, and is refused.
    """
    try:
        anchor = getattr(runtime, "start_epoch", None)
    except Exception:  # pragma: no cover - a runtime is a dataclass
        anchor = None
    try:
        anchor = float(anchor) if anchor is not None else None
    except (TypeError, ValueError):
        anchor = None
    try:
        identity = probe_process_identity(int(pid))
    except Exception:  # noqa: BLE001 - a probe is best-effort
        identity = None
    if identity is None:
        return (
            _STOP_IDENTITY_UNCONFIRMED,
            f"pid {pid} names no live process",
        )
    if anchor is None:
        # No anchor at all (2026-11-03, VP-018, L2): the record cannot
        # say whose process this is, and a live pid that cannot be
        # placed is somebody else's until proven otherwise.
        return (
            _STOP_IDENTITY_UNANCHORED,
            f"no start time was recorded for this service, so pid {pid} "
            f"cannot be placed in time",
        )
    if not _identity_started_at(identity, create_time=float(anchor)):
        live = identity.create_time
        return (
            _STOP_IDENTITY_RECYCLED,
            f"pid {pid} was recycled: it started at {live}, not at "
            f"{float(anchor)}",
        )
    return (
        _STOP_IDENTITY_OK,
        f"pid {pid} is still the process that was started",
    )


def _group_still_ours(runtime: Any, group: Optional[int]) -> Tuple[bool, str]:
    """True when the runtime's own pid still leads *group*.

    A group is a number, and numbers are recycled too: the group the
    service led when it was started may since have been given to a
    different set of processes -- and a group signal reaches every one
    of them.

    So the recorded group is used only while the pid we started still
    leads it, and a group is never **guessed** from whatever process
    happens to be holding the port: that process belongs to whoever
    owns it.

    A group signal reaches every member of the group, so it needs the
    wider proof: the leader must be placeable in time as well.  A
    runtime that never recorded a start time cannot place it, and the
    group is refused (2026-11-03, VP-018, L2).
    """
    if not group:
        return False, "there is no group to check"
    try:
        pid = int(getattr(runtime, "pid", 0) or 0)
    except (TypeError, ValueError):
        return False, "the service names no pid"
    if pid <= 0:
        return False, "the service names no pid"

    verdict, detail = _stop_identity(runtime, pid)
    if verdict == _STOP_IDENTITY_RECYCLED:
        return False, detail
    if verdict == _STOP_IDENTITY_UNANCHORED:
        return False, detail

    identity = probe_process_identity(pid)
    if identity is None:
        return False, f"pid {pid} names no live process"
    if identity.pgid is None:
        return False, f"the group of pid {pid} could not be read"
    if int(identity.pgid) != int(group):
        return False, (
            f"pid {pid} leads group {int(identity.pgid)}, not group "
            f"{int(group)}"
        )
    return True, f"pid {pid} still leads group {int(group)}"


def _pid_in_our_group(
    runtime: Any, pid: int, *,
    protected_groups: Optional[Set[int]] = None,
) -> Tuple[bool, str]:
    """Is *pid* a member of the group the service led?

    A pid that is **not** the one the runtime names is a process that
    was *found on the port* (see the re-probe in :func:`stop_service`).
    Matching the declaration says "the same program", not "ours": two
    suites on one machine declare the same port, the neighbour's service
    wins the bind, and the neighbour's stop then finds the winner and
    signals it — a service killed by somebody else's stop, and the round
    told it lost its own.

    The proof is the **group**: the service led a group of its own, and
    a member of that group is a descendant of ours.  This is the proof
    the reaping path already uses for a port holder
    (:func:`reap_services`, rule 5).

    Without a recorded group there is no proof to offer, and a candidate
    that cannot show one is not signalled: a stranger is worse than an
    orphan.

    One group is never a proof of anything: the caller's own group,
    and the group of any of the caller's ancestors (see
    :func:`_protected_groups`).  Every member of those is something
    the caller owns, the caller included — signalling one takes the
    backend down, and under pytest the whole session with it.  A
    candidate that sits there is refused whatever the recorded group
    says, because the recorded group is not ours to signal either.
    """
    try:
        group = int(getattr(runtime, "pgid", 0) or 0)
    except (TypeError, ValueError):
        group = 0
    if group <= 1:
        return False, "the service recorded no group of its own"
    if protected_groups is None:
        protected_groups = _protected_groups()
    try:
        identity = probe_process_identity(int(pid))
    except Exception:  # noqa: BLE001 - a probe is best-effort
        identity = None
    if identity is None:
        return False, f"pid {pid} names no live process"
    if identity.pgid is None:
        return False, f"the group of pid {pid} could not be read"
    if int(identity.pgid) in protected_groups:
        return False, (
            f"pid {pid} is in group {int(identity.pgid)}, which holds the "
            f"caller; that group is never signalled"
        )
    if int(identity.pgid) != group:
        return False, (
            f"pid {pid} is in group {int(identity.pgid)}, not in the "
            f"service's own group {group}"
        )
    return True, f"pid {pid} is a member of the service's own group {group}"


def kill_service(
    runtime: ServiceRuntime,
    caller: str,
    reason: str,
    round_token: str = "",
    *,
    plan_dir: Optional[Path] = None,
    sig: int = signal.SIGTERM,
    pids: Optional[Sequence[int]] = None,
    pgid: Any = _UNSET_PGID,
    pids_first: bool = False,
    fallback_to_pids: bool = True,
) -> Dict[str, Any]:
    """Signal a service — and write down who asked for it.

    This is the **only** place in the backend that signals a service.
    Every SIGTERM and every SIGKILL aimed at a declared service goes
    through here, so the round's own event stream always carries the
    request that preceded the death.

    The arguments:

    ``runtime``
        The service being signalled.  Its pid and port are what the
        event records.
    ``caller``
        Who is asking — ``"service_manager.reap_services"``,
        ``"server.startup_sweep"``, …  It is a name, not a number,
        because the number is what the reader wants and the name is
        what the reader recognises.
    ``reason``
        Why, in the words of whoever is asking.  This is the field
        that separates "a sweep found an orphan" from "a rival round
        reaped my service".
    ``round_token``
        The round the service belonged to, so the request can be
        correlated with the round's other events.
    ``pids``
        The individual pids to signal.  Defaults to the runtime's own
        pid.  A pid that is **not** the one the runtime names is a
        process that was found on the port, and it is signalled only
        when it is a member of the service's own group; a candidate that
        cannot show that is refused and the refusal is written down
        (2026-11-03, VP-018, L1).
    ``pgid``
        The process group to signal.  By default it is the runtime's
        group, or the group of the first pid.
    ``pids_first``
        Signal the individual pids **before** the group.  The SIGTERM
        path wants the other order — the group covers the whole
        ``npx next dev`` chain in one signal — but the SIGKILL
        escalation wants the recorded pid first: it is the process the
        round actually knows about, and the group is what catches the
        descendants.
    ``fallback_to_pids``
        Whether to signal the individual pids when the group could not
        be signalled.  ``False`` for a caller that has a group it
        trusts and must not fall back to a pid that might belong to
        somebody else.

    The order of operations is the point of the function: **the request
    is written down first, and only then is the signal sent.**  A
    signal can take the round's log with it.

    The answer says whether the process tree could be read
    (``process_tree``: ``"available"`` / ``"unavailable"``) and why a
    group was refused (``refused_reason``: ``""``,
    ``"protected_group"``, ``"process_tree_unavailable"``).

    **Fail-closed.**  When the process tree cannot be read, this
    function signals *nothing* — not the group, and not the individual
    pids either — and says so on the record.  A stop that cannot see
    the tree cannot know what it would be signalling, and the pids are
    no safer than the group: they may be a recycled pid belonging to
    somebody else.

    Never raises.
    """
    if plan_dir is None:
        plan_dir = _ambient_plan_dir()
    if not round_token:
        round_token = _ambient_round_token()

    targets: List[int] = []
    for pid in (pids if pids is not None else ([runtime.pid] if runtime.pid else [])):
        try:
            value = int(pid)
        except (TypeError, ValueError):
            continue
        if value > 1 and value not in targets:
            targets.append(value)

    # The tree around the stop is read once: the groups and the pids
    # that are protected are two views of the same table.
    process_table = _process_groups_table()
    tree_known = _process_tree_available(process_table)

    # Never the caller, and never one of the caller's ancestors.  The
    # group they hold is refused below; the pids are refused here, and
    # they are refused *before* the group is resolved — a refused group
    # degrades to the individual pids, so a pid that survived this
    # filter would be signalled right after the group was let go.
    refused_pids: List[int] = []
    protected_pids = _protected_pids(table=process_table)
    if protected_pids:
        kept: List[int] = []
        for pid in targets:
            if pid in protected_pids:
                refused_pids.append(pid)
            else:
                kept.append(pid)
        targets = kept
    # The refusals, computed **before** the request is written down, so
    # that the record says what was *not* signalled and why (2026-11-03,
    # VP-018).  A request that says "nothing was signalled" without
    # saying why is the same hole as no request at all.
    refused: List[Dict[str, Any]] = []
    signallable: List[int] = []
    # The groups a signal must never reach, read once for this call:
    # the group signal and the candidate checks below ask the same
    # question, and the question is answered by the process table.
    protected_groups = _protected_groups(table=process_table)
    for pid in targets:
        if pid == runtime.pid:
            # The pid the runtime names is checked against the runtime's
            # own anchor: the process behind the number must still be
            # the one that was started (2026-11-03, VP-018, L1).
            verdict, detail = _stop_identity(runtime, pid)
            if verdict == _STOP_IDENTITY_RECYCLED:
                refused.append({
                    "pid": int(pid),
                    "reason": "pid_recycled",
                    "detail": detail,
                })
                continue
            if verdict == _STOP_IDENTITY_UNANCHORED:
                # The runtime recorded **no** start time, so it cannot
                # say whose process this number is now.  A live pid
                # that cannot be placed is somebody else's until
                # proven otherwise, and the record must say that
                # instead of staying silent (2026-11-03, VP-018, L2).
                refused.append({
                    "pid": int(pid),
                    "reason": "no_start_time_recorded",
                    "detail": detail,
                })
                continue
        else:
            # Every other target is a process that was **found on the
            # port** by the re-probe.  A command line says "the same
            # program" and not "ours" -- and a stop that reads it as
            # ours takes the neighbour's service with it
            # (2026-11-03, VP-018, L1).  The proof is the group the
            # service led.
            ours, why = _pid_in_our_group(
                runtime, pid, protected_groups=protected_groups,
            )
            if not ours:
                refused.append({
                    "pid": int(pid),
                    "reason": "not_in_our_group",
                    "detail": why,
                })
                continue
        signallable.append(pid)

    if pgid is _UNSET_PGID:
        group = runtime.pgid
        if group is not None:
            # The recorded group is used only while the pid we started
            # still leads it; a group nobody can confirm is not ours to
            # signal, and it is never **guessed** from whatever process
            # happens to be holding the port.
            ours, why = _group_still_ours(runtime, group)
            if not ours:
                refused.append({
                    "pgid": int(group),
                    "reason": "group_not_ours",
                    "detail": why,
                })
                group = None
    else:
        group = pgid
    try:
        group = int(group) if group is not None else None
    except (TypeError, ValueError):
        group = None
    # Never a group that holds the caller or one of its ancestors:
    # signalling it takes the caller down — or, under pytest, the whole
    # session — and the caller is not the one that sent the signal.  A
    # refused group degrades to the individual pids, which are the
    # processes this call is about, when the caller allows that
    # (``fallback_to_pids``); a caller that does not allow it gets no
    # signal at all, which is its own choice and not this one's.
    #
    # The one exception is an **unknown** tree: when the process table
    # could not be read, the degradation to individual pids is itself
    # unsafe (a pid may be just as unknown as the group was), so
    # nothing is signalled at all.
    refused_pgid: Optional[int] = None
    refused_reason = ""
    if not tree_known:
        # The tree around this stop could not be read, so nothing is
        # known about who is in that group — including whether the
        # caller itself is.  Fail closed: refuse the group outright
        # rather than signal a group that may hold the caller's shell.
        #
        # The reason is recorded even when there is no group to
        # refuse: the event has to be able to say *why* nothing was
        # signalled, and "nothing was signalled because the process
        # tree could not be read" is the answer.
        if group is not None:
            refused_pgid = group
            group = None
        refused_reason = "process_tree_unavailable"
    elif group is not None and group in protected_groups:
        refused_pgid = group
        group = None
        refused_reason = "protected_group"
    if group is not None and group <= 1:
        # 1 is ``kill(-1)``: every process we may signal.  See
        # ``utils.process._signallable_pgid``.
        group = None

    request: Dict[str, Any] = {
        "event": KILL_EVENT_REQUESTED,
        "ts": datetime.now().isoformat(),
        "pid": runtime.pid,
        "port": runtime.port,
        "pgid": group,
        "refused_pgid": refused_pgid,
        "refused_pids": list(refused_pids),
        "process_tree": "available" if tree_known else "unavailable",
        "refused_reason": refused_reason,
        "signal": int(sig),
        "caller": str(caller or ""),
        "reason": str(reason or ""),
        "round_token": str(round_token or ""),
        "stack_hint": _kill_stack_hint(),
        "refused": list(refused),
    }

    # The request goes down **before** the signal goes out.
    recorded = False
    directory = (
        kill_event_directory(Path(plan_dir))
        if plan_dir is not None
        else _kill_event_fallback_dir(runtime)
    )
    if directory is not None:
        recorded = record_kill_event_in(directory, request)
        request["recorded_at"] = str(directory / KILL_EVENTS_FILENAME)

    signalled: List[str] = []
    signalled_pids: List[int] = []
    signalled_group = False

    def _signal_group() -> None:
        nonlocal signalled_group
        if not group or group <= 1:
            return
        try:
            os.killpg(group, sig)
            signalled.append(f"pgid {group} {_signal_name(sig)}")
            signalled_group = True
        except (ProcessLookupError, PermissionError, OSError) as exc:
            logger.debug(
                "[service_manager] killpg %s failed: %s", group, exc,
            )

    def _signal_pids() -> None:
        for pid in signallable:
            try:
                os.kill(pid, sig)
                signalled.append(f"pid {pid} {_signal_name(sig)}")
                signalled_pids.append(pid)
            except (ProcessLookupError, PermissionError, OSError):
                continue

    if not tree_known:
        # Fail closed: an unknown tree means an unknown target, so no
        # signal of any kind goes out — neither the group nor the
        # individual pids.
        fallback_to_pids = False
        signallable = []
        group = None
    elif pids_first:
        _signal_pids()
        _signal_group()
    else:
        _signal_group()
        if not signalled_group and fallback_to_pids:
            _signal_pids()

    # This stop is **ours** (2026-10-26, repair-r1-47) — but only when a
    # signal actually went out.  A stop that refused to signal (the pid
    # was recycled, the group was somebody else's) stopped nothing, and
    # a process that died on its own must not be recorded as "stopped by
    # the round" (2026-11-03, VP-018, L4).
    if signalled:
        runtime.stopped = True

    request["signalled"] = list(signalled)
    request["recorded"] = recorded
    return {
        "event": KILL_EVENT_REQUESTED,
        "pid": runtime.pid,
        "port": runtime.port,
        "pgid": group,
        "refused_pgid": refused_pgid,
        "refused_pids": list(refused_pids),
        "process_tree": "available" if tree_known else "unavailable",
        "refused_reason": refused_reason,
        "signal": int(sig),
        "caller": str(caller or ""),
        "reason": str(reason or ""),
        "round_token": str(round_token or ""),
        "signalled": signalled,
        "pids": signalled_pids,
        "group_signalled": signalled_group,
        "recorded": recorded,
        "refused": list(refused),
    }


def _signal_name(sig: int) -> str:
    """``SIGTERM`` for 15, ``SIGKILL`` for 9 — and something sane otherwise."""
    try:
        return signal.Signals(int(sig)).name
    except (ValueError, TypeError):
        return f"SIG{sig}"


def _ambient_plan_dir() -> Optional[Path]:
    """The plan directory of the round that is running right now, if any."""
    context = _ADDRESS_EVENT_CONTEXT.get() or {}
    raw = context.get("plan_dir")
    return Path(raw) if raw else None


def _ambient_round_token() -> str:
    """The round token of the round that is running right now, if any."""
    context = _ADDRESS_EVENT_CONTEXT.get() or {}
    return str(context.get("round_token") or "")


#: How long a stop waits for the service's watcher to end.
#:
#: The watcher ends when the process it watches is gone, so this is the
#: time a service is given to leave after its port is free.  It is
#: scaled by the host's timing skew (see
#: :func:`readiness_budget_seconds`): a backend that is shutting down
#: on a loaded host takes seconds, and a wait that is shorter than the
#: shutdown only moves the failure to the caller -- the thread the wait
#: was for outlives the round either way.
_WATCHER_WAIT_SECONDS = 10.0

#: How long a stop waits for the watcher to end **after** it escalated
#: to SIGKILL.  A killed process is gone at once; this is only the time
#: the watcher needs to notice and write the exit down.
_WATCHER_SETTLE_SECONDS = 5.0


def _wait_for_watcher(runtime: Any, timeout: Optional[float] = None) -> bool:
    """Wait for the service's watcher to end.

    Returns True when the watcher has ended -- or when there was none to
    wait for -- and False when it was still running when the wait gave
    up.

    The watcher ends when the process it watches is gone.  A stop that
    returns before that has not finished stopping the service, and the
    thread it leaves behind outlives the round that started it: it
    writes the exit into whatever the environment points at by then,
    which is how one round's teardown breaks an unrelated one.

    ``timeout`` is a **declared** budget: it is scaled by the host's
    timing skew, because a shutdown on a loaded host takes seconds and a
    wait that is shorter than the shutdown only moves the failure to the
    caller.  The wait is bounded either way.  A process that refuses to
    leave is a fact the caller has to hear about, not a reason to hang
    the stop.
    """
    watcher = getattr(runtime, "watcher", None)
    if watcher is None:
        return True
    try:
        if not watcher.is_alive():
            return True
    except Exception:  # noqa: BLE001 - a handle that cannot be asked
        return True
    declared = _WATCHER_WAIT_SECONDS if timeout is None else timeout
    try:
        budget = readiness_budget_seconds(declared)
    except (TypeError, ValueError):
        budget = 0.0
    try:
        watcher.join(max(0.0, float(budget)))
    except RuntimeError:  # pragma: no cover - a thread we may not join
        return True
    try:
        return not watcher.is_alive()
    except Exception:  # noqa: BLE001 - a handle that cannot be asked
        return True


def _service_is_gone(runtime: ServiceRuntime) -> bool:
    """Has the service's process actually gone?

    The port is not the process: a service can release its address and
    still be shutting down.  When this module started the service it
    also started the watcher that knows when the process is gone, and
    that watcher is what the stop waits for — it is the thread that
    would otherwise outlive the test that started the service.

    A runtime this module did not start (a caller that built one by
    hand, a runtime read back from the ledger) has no watcher.  For
    those the port is the only evidence there is, and it is what the
    stop has always waited for.
    """
    done = runtime.watcher_done
    if done is None:
        return True
    return done.is_set()


def stop_service(
    runtime: ServiceRuntime,
    decl: Optional[ServiceDeclaration] = None,
    *,
    grace_seconds: float = 10.0,
    caller: str = "service_manager.stop_service",
    reason: str = "",
    round_token: str = "",
    plan_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Stop a service this module (or a previous round) started.

    Signals the **process group** when one is known — an ``npx next
    dev`` chain is three processes (npm exec → node → next-server) and
    killing only the recorded PID leaves the wrapper alive to re-spawn
    or hold the port. Then waits for the service to be **gone** — the
    port released *and* the process finished — and reports it.

    The wait is for the service, not only for its address: a service
    can release its port and still be shutting down (measured: the port
    free 0.4-9.4 s after the SIGTERM, the process gone 1.0-33 s after
    it), and the watcher thread that watches the service is still
    running in that gap.  A stop that returned there would hand the
    next test a thread that is still running (2026-11-01,
    repair-r1-01).  A service that has not gone when the grace is
    over is killed, the way a service that still holds its port is.

    ``caller`` and ``reason`` say **who** is stopping the service and
    **why**; they are written to the plan's kill event stream before
    the signal goes out, so a service that dies is never a mystery
    (2026-10-26, repair-r1-49).  Every caller in this module names
    itself: the reaper says it was the reaper, the startup sweep says
    it was the startup sweep.

    Refuses to touch protected ports. Never raises.

    When a ``plan_dir`` is given the stop is written down in the plan's
    service event log, naming the round the service belonged to. The
    2026-10-25 log recorded the stops that broke the round without
    saying whose services they were; the token is never the empty
    string.
    """
    result: Dict[str, Any] = {
        "name": runtime.name, "port": runtime.port, "killed": [],
        "signalled": [], "port_free": False, "detail": "",
    }
    # Diagnostic (2026-10-24): every stop goes through here, so this line
    # is the one place that names *who* asked for it. A verification round
    # lost its declared service 15s after it became ready and nobody could
    # say which path signalled it; the caller name is what answers that.
    try:
        _caller = sys._getframe(1).f_code.co_name
    except Exception:  # pragma: no cover - diagnostics must not raise
        _caller = "?"
    logger.info(
        "[service_manager] stop_service port=%s name=%s pid=%s pgid=%s caller=%s",
        runtime.port, runtime.name, runtime.pid, runtime.pgid, _caller,
    )
    if runtime.port in PROTECTED_PORTS:
        result["detail"] = (
            f"refusing to stop port {runtime.port}: backend-runtime port"
        )
        return result

    targets: List[int] = []
    if runtime.pid:
        targets.append(runtime.pid)
    # Re-probe: the recorded PID may be gone while a sibling still
    # holds the port (that is exactly the wrapper-survives case).
    #
    # Every process on the port is a **candidate** now (2026-11-03,
    # VP-018).  The candidate set used to be "the holders whose command
    # line matches our declaration", and that filter fails on two
    # platforms that are both ordinary: macOS's framework launcher
    # rewrites the child's ``argv[0]`` to the resolved interpreter
    # path, and ``ps`` truncates the command line at 80 columns on a
    # Linux box without a terminal.  When the filter failed the gate
    # never ran at all — our own leftover was left running with the
    # port still held, and a stranger's refusal was never written
    # down, so the event stream said that nothing had happened.
    #
    # The command line is a **rendering**; the group is the proof, and
    # the proof is applied to every candidate where the verdict is
    # written down (:func:`kill_service`).  So the set is complete
    # here and the verdict is made there.
    if decl is not None:
        probe = probe_port(runtime.port)
        for pid in probe.pids:
            if pid not in targets:
                targets.append(int(pid))

    if not targets:
        result["port_free"] = not probe_port(runtime.port).listening
        result["detail"] = "no process to stop"
        return result

    def _note_stopped(detail: str) -> None:
        """Write the stop down, naming the round it belonged to."""
        if plan_dir is None:
            return
        record_service_event(
            plan_dir, "stopped",
            round_token=round_token,
            name=runtime.name,
            port=runtime.port,
            declared_port=getattr(runtime, "declared_port", None),
            pid=runtime.pid,
            reason=reason or detail,
        )

    # The group this stop may signal is the one the service led, and
    # only while the pid we started still leads it (2026-11-03, VP-018,
    # L1).  It is never **guessed** from whatever process happens to be
    # holding the port: that process belongs to whoever owns it, and a
    # group signal reaches every member of the group.
    pgid = runtime.pgid
    if pgid is None:
        # 2026-10-31: a runtime that recorded no group still has one —
        # the group of the pid **we** started.  It is read from our own
        # pid alone (never from a stranger that merely holds the
        # port), and the ownership check below has the last word on it.
        pgid = (
            _process_group_of(targets[0])
            if runtime.pid and targets[0] == runtime.pid
            else None
        )
    if pgid is not None:
        ours, why = _group_still_ours(runtime, pgid)
        if not ours:
            result["refused"] = [{
                "pgid": int(pgid),
                "reason": "group_not_ours",
                "detail": why,
            }]
            pgid = None
    # Never our own group: that is the caller, and everything it owns.
    # Signalling it would take down the backend — or, under pytest, the
    # whole session, which is a failure with no trace of its cause. A
    # child that has not made itself a group leader yet sits in it.
    own_pgid = os.getpgrp()
    if pgid is not None and pgid == own_pgid:
        pgid = None
    # The signal goes out through the one function that owns it, so the
    # request is on the record before the process hears about it
    # (2026-10-26, repair-r1-49).  It is also the function that marks
    # the stop as **ours** — but only when a signal actually went out
    # (2026-11-03, VP-018, L4): a stop that refused to signal stopped
    # nothing, and a process that died on its own must not be recorded
    # as "stopped by the round".
    outcome = kill_service(
        runtime,
        caller,
        reason or f"stop service {runtime.name!r} on port {runtime.port}",
        round_token,
        plan_dir=plan_dir,
        sig=signal.SIGTERM,
        pids=targets,
        pgid=pgid,
    )
    result["signalled"].extend(outcome["signalled"])
    result.setdefault("refused", []).extend(outcome.get("refused") or [])

    deadline = time.monotonic() + grace_seconds
    while time.monotonic() < deadline:
        if not probe_port(runtime.port).listening:
            result["port_free"] = True
            # The port being free is not the service being gone: a
            # service can let go of its address and still be shutting
            # down (measured: the port free 0.4-9.4 s after the
            # SIGTERM, the process gone 1.0-33 s after it).  A stop
            # that returned in that gap would leave the watcher thread
            # running past the test that started it.
            if _service_is_gone(runtime):
                result["detail"] = "stopped after SIGTERM"
                _note_stopped(result["detail"])
                return result
        time.sleep(0.5)

    # Escalate.  The recorded pid goes first — it is the process the
    # round actually knows about — and the group follows, which is what
    # catches the descendants of an ``npx next dev`` chain.
    escalation = kill_service(
        runtime,
        caller,
        f"{reason or 'stop service'} — SIGKILL escalation",
        round_token,
        plan_dir=plan_dir,
        sig=signal.SIGKILL,
        pids=targets,
        pgid=pgid,
        pids_first=True,
    )
    result["killed"].extend(escalation["pids"])

    # Poll, do not sleep. SIGKILL is asynchronous — `killpg` returning
    # means the signal was delivered, not that the kernel has finished
    # tearing the process down. This branch used to sleep a flat second
    # and then look once, so a runner that was busy when the signal
    # landed reported the port still held after a kill that had in fact
    # worked; on a loaded machine that was a few percent of runs, and
    # always on this path, because it is the only one that does not
    # already wait for the port. The SIGTERM branch above polls, which is
    # why the escalation is the branch that fails.
    deadline = time.monotonic() + max(5.0, grace_seconds)
    while True:
        result["port_free"] = not probe_port(runtime.port).listening
        if (
            result["port_free"] and _service_is_gone(runtime)
        ) or time.monotonic() >= deadline:
            break
        time.sleep(0.1)
    result["detail"] = (
        "stopped after SIGKILL" if result["port_free"]
        else f"port {runtime.port} still held after SIGKILL"
    )
    _note_stopped(result["detail"])
    # The process is gone after a SIGKILL, but the watcher that says so
    # is a thread: it ends a moment later, and the stop waits for it.
    _wait_for_watcher(runtime, _WATCHER_SETTLE_SECONDS)
    return result


# ---------------------------------------------------------------------------
# Starting
# ---------------------------------------------------------------------------


#: How many different ports to try before giving up on a relocation.
#: A readiness failure after a relocation can mean two things, and both are
#: worth one more try: the port we picked was taken between the probe and
#: the service's bind (a TOCTOU race), or the service ignored our rewrite
#: and tried to bind the declared port (which is occupied).
_RELOCATION_ATTEMPTS = 3


def allocate_free_port() -> Optional[int]:
    """An ephemeral port that nothing currently holds on loopback.

    Binding port 0 and reading back what the kernel chose is the only
    race-free way to ask. The port is released immediately, so a
    relocation still has a TOCTOU window — which is why
    :func:`ensure_services` retries with a fresh port when readiness
    fails.
    """
    import socket

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = int(sock.getsockname()[1])
    except OSError as exc:
        logger.warning("[service_manager] could not allocate a port: %s", exc)
        return None
    if port in PROTECTED_PORTS:
        return None
    return port


def rewrite_port(text: Any, old_port: int, new_port: int) -> Any:
    """Replace every standalone ``old_port`` literal in ``text``.

    Whole-number matching only (``(?<!\\d)3000(?!\\d)``), so ``8080`` is
    never rewritten inside ``180801`` or ``80801``. Used on a declared
    ``start_cmd`` / ``health_url`` when relocating a service.
    """
    if not isinstance(text, str) or not text:
        return text
    return re.sub(
        rf"(?<!\d){int(old_port)}(?!\d)", str(int(new_port)), text,
    )


def render_declaration(
    decl: ServiceDeclaration, port: int,
) -> ServiceDeclaration:
    """The declaration as it will actually be run, on ``port``.

    Only the port-bearing fields move: the command, the health URL, and
    the log filename (so two relocations of the same service do not
    interleave in one log).
    """
    if port == decl.port:
        return decl
    return ServiceDeclaration(
        name=decl.name,
        port=port,
        start_cmd=rewrite_port(decl.start_cmd, decl.port, port),
        cwd=decl.cwd,
        health_url=rewrite_port(decl.health_url, decl.port, port),
        ready_timeout_seconds=decl.ready_timeout_seconds,
        log_path=decl.log_path,
        reap_on_exit=decl.reap_on_exit,
    )


def service_env(decl: ServiceDeclaration) -> Dict[str, str]:
    """Environment variables a VP can read for this service.

    ``PDT_SVC_<NAME>_URL`` / ``_PORT`` / ``_HOST``. The name is
    upper-cased with non-alphanumerics folded to ``_``, so
    ``api-server`` becomes ``PDT_SVC_API_SERVER_PORT``.

    Injected into the service process *and* advertised in the VP prompt:
    a VP that reads them can never be pointing at a stale port, which is
    the whole reason relocation is safe to do at all.
    """
    key = re.sub(r"[^A-Za-z0-9]+", "_", decl.name).strip("_").upper()
    return {
        f"PDT_SVC_{key}_URL": decl.url,
        f"PDT_SVC_{key}_PORT": str(decl.port),
        f"PDT_SVC_{key}_HOST": SERVICE_HOST,
    }


def _log_path_for(decl: ServiceDeclaration, project_dir: Path) -> Path:
    if decl.log_path:
        return Path(project_dir) / decl.log_path
    return Path(project_dir) / "tmp" / f"pdt_service_{decl.name}.log"


def _instance_pid(raw: Any) -> Optional[int]:
    """The process (group) number an instance published, if it published one.

    ``None`` for anything that is not a number: a boolean is an ``int``
    in Python and would otherwise be read as process 0 or 1, and a
    string is a number only to somebody who parses it.
    """
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None
    return int(raw)


#: The request-guard header the manager's own readiness probe carries,
#: read once and kept.  ``None`` until the first read.
_GUARD_HEADER: Optional[Tuple[str, str]] = None


def _guard_header() -> Tuple[str, str]:
    """The header the request guard requires, read once and kept.

    The manager's readiness probe travels the same road a VP's request
    travels, so it carries the request guard's header -- and reading
    that header means importing :mod:`request_guard`, which imports
    ``fastapi``.

    That import is not small: measured on a loaded host, **1.2s to
    2.1s** for the ``fastapi`` import alone.  It used to be paid
    *inside* the child's readiness window, because the probe only runs
    once the child is already answering: the child was up and the
    manager was still importing the header its own probe needed, and
    the child's budget was spent on the manager's import.  Reading it
    once, before the child starts, keeps that cost out of the window
    (see :func:`start_service`).

    The answer is kept, so the second read costs nothing at all -- the
    import happens once per process, not once per probe.
    """
    global _GUARD_HEADER
    if _GUARD_HEADER is None:
        try:
            from request_guard import REQUEST_HEADER, REQUEST_HEADER_VALUE
        except Exception:  # pragma: no cover - defensive
            REQUEST_HEADER, REQUEST_HEADER_VALUE = "X-PDT-Request", "1"
        _GUARD_HEADER = (str(REQUEST_HEADER), str(REQUEST_HEADER_VALUE))
    return _GUARD_HEADER


def data_plane_evidence(
    port: int, *, timeout: float = DATA_PLANE_PROBE_TIMEOUT_SECONDS,
) -> DataPlaneEvidence:
    """Ask the instance on *port* which data plane it is serving.

    The request travels the same road a VP's request travels: the
    loopback address, over TCP, carrying the request guard's header.
    Never raises — a probe that fails is *evidence*, not an exception.

    The answer is read as one of five verdicts (see
    :class:`DataPlaneEvidence`): the instance either proves it is
    serving routing rows, proves it is serving **none**, says its own
    data plane is broken, could not be reached at all, or does not
    publish a data plane in the first place.

    This is the **verdict** probe — "is this instance serving usable
    data?".  :func:`service_freshness.probe_data_plane` is the
    **identity** probe — "which instance is that, and is it the one
    the round expects?".  They ask the same endpoint different
    questions, and the round needs both: the verdict decides whether
    the instance may be used as an address at all, the fingerprint says
    whether it is the address the round meant.

    The request travels over a **keep-alive** connection (see
    :func:`service_freshness.http_probe`): a probe must not leave the
    service's own port in ``TIME_WAIT``.  A server that closes first
    leaves that socket on **its** listening port, and the port then
    stops being bindable — the service is stopped, nothing is
    listening on it any more, and a plain ``bind()`` on it still fails
    with ``EADDRINUSE``.
    """
    evidence = DataPlaneEvidence()
    REQUEST_HEADER, REQUEST_HEADER_VALUE = _guard_header()
    try:
        status_code, raw = http_probe(
            SERVICE_HOST, int(port), DATA_PLANE_PROBE_PATH,
            headers={REQUEST_HEADER: REQUEST_HEADER_VALUE},
            timeout=readiness_budget_seconds(timeout),
        )
    except Exception as exc:  # noqa: BLE001 - a probe never raises
        # The endpoint could not be reached.  That is not a verdict on
        # the data plane — it is the absence of one — so the instance
        # is recorded as "unreachable" and never gated on it.
        evidence.verdict = DATA_PLANE_UNREACHABLE
        evidence.error = f"{type(exc).__name__}: {exc}"
        return evidence

    if status_code == 404:
        # The instance does not publish a data plane: it is a project
        # service with no database behind it, and it is therefore never
        # gated on one.
        evidence.verdict = DATA_PLANE_ABSENT
        evidence.error = "the instance does not publish a data plane"
        return evidence
    # Read the fact sheet out of whatever came back — a 503 carries one
    # too, and the operator wants to see *what* the instance said about
    # its own data plane, not only that the probe failed.
    body: Any = None
    try:
        body = json.loads(raw)
    except Exception:  # noqa: BLE001 - a body that is not JSON is not fatal
        body = None
    if isinstance(body, dict):
        evidence.status = str(body.get("status") or "")
        instance = body.get("instance")
        if isinstance(instance, dict):
            evidence.boot_id = str(instance.get("boot_id") or "")
            # The instance names the database it is serving.  Only a
            # string is a name: a null or a number is no name at all,
            # and it leaves the field empty rather than inventing one.
            reported_db = instance.get("state_db_path")
            if isinstance(reported_db, str):
                evidence.state_db_path = reported_db
            # The instance names the process that answered, and the
            # group it runs in.  Only integers are names: a boolean is
            # an int in Python, and a string is not a number at all.
            evidence.pid = _instance_pid(instance.get("pid"))
            evidence.pgid = _instance_pid(instance.get("pgid"))
        rows = body.get("plan_routing_rows")
        if not isinstance(rows, bool) and isinstance(rows, int):
            evidence.plan_routing_rows = int(rows)

    if status_code != 200:
        # The endpoint answered, and what it said is unusable: 503 is
        # how the PDT backend says "I cannot read my database".
        evidence.verdict = DATA_PLANE_BROKEN
        evidence.error = f"HTTP {status_code}"
        return evidence
    if body is None:
        # A 200 this module cannot read is not a data plane it knows
        # how to judge — a catch-all page, a proxy's HTML — so the
        # instance is not gated on one.
        evidence.verdict = DATA_PLANE_ABSENT
        evidence.error = "the answer was not JSON this module can read"
        return evidence
    if not isinstance(body, dict):
        evidence.verdict = DATA_PLANE_ABSENT
        evidence.error = "the data-plane probe did not answer with an object"
        return evidence
    if evidence.status == "degraded":
        # The service says its own data plane is broken.  It answered
        # 200, but it is telling us it cannot read the database.
        evidence.verdict = DATA_PLANE_BROKEN
        evidence.error = "the instance reported a degraded data plane"
        return evidence
    if evidence.plan_routing_rows is None:
        # A 200 that carries no count is not a data plane this module
        # knows how to read, so the instance is not gated on one.
        evidence.verdict = DATA_PLANE_ABSENT
        evidence.error = "the answer carried no plan_routing_rows count"
        return evidence
    if evidence.plan_routing_rows > 0:
        evidence.verdict = DATA_PLANE_PROVED
    else:
        evidence.verdict = DATA_PLANE_EMPTY
        evidence.error = "the instance reported no plan_routing rows"
    return evidence


#: How long a single connect attempt to a declared port may take.
#:
#: A connect to a port on this machine is either refused at once or
#: accepted at once, so this is not a tuning knob -- it is the bound on
#: the one case that would otherwise hang: a listener whose accept
#: queue is wedged.  The bound is one second because the whole point
#: of the connect is that it is *one attempt*: a question that may
#: wait is not the question the readiness loop asks (see
#: :func:`_port_is_answering`).
_PORT_CONNECT_TIMEOUT = 1.0


def _port_is_answering(port: int) -> bool:
    """Is anything accepting connections on *port*?  One attempt.

    The readiness loop asks this question once per round and paces
    itself with :data:`_READY_POLL_INTERVAL` in between, so the
    question has to be cheap.  Asking it through a *wait* — a helper
    that retries for a second before it gives up — costs every round a
    full second, and a child that binds its port in the middle of that
    second is noticed a second late: a second of the readiness budget
    spent on the *detection* of a port that is already open, which is
    a second the child cannot buy back.

    Measured here: **1.15 s** per question on a port nobody listens
    on, against a loop that means to ask every 100 ms.

    The protected ports are refused here for the same reason
    :func:`service_freshness.wait_for_ready` refuses them: the
    backend's own ports are never "ready" for a service to be
    answered on.

    The connect is given this host's budget for :data:`_PORT_CONNECT_TIMEOUT`
    rather than that number outright: the declared budget is the budget
    on a host that keeps time, and this is the budget on *this* one
    (see :func:`readiness_budget_seconds`).  On a host that keeps time
    the two are the same number, and on a host that has admitted it
    runs slow the question is given the same wall-clock room to be
    answered that it would be given there.
    """
    if int(port) in PROTECTED_PORTS:
        return False
    try:
        with socket.create_connection(
            (SERVICE_HOST, int(port)),
            timeout=readiness_budget_seconds(_PORT_CONNECT_TIMEOUT),
        ):
            return True
    except OSError:
        return False


def _service_is_answering(decl: ServiceDeclaration) -> bool:
    """Is the service answering at all — its health URL, or the port?

    A declared ``health_url`` is the stronger signal and is what lets a
    service distinguish "listening" from "serving"; without one the
    module falls back to a TCP accept, which is all there is to ask.

    The health URL is asked over a **keep-alive** connection (see
    :func:`service_freshness.http_probe_url`): asking the question
    must not leave the service's own port in ``TIME_WAIT``.
    """
    if not decl.health_url:
        return _port_is_answering(decl.port)

    try:
        status_code, _body = http_probe_url(
            decl.health_url, timeout=readiness_budget_seconds(3),
        )
        return 200 <= status_code < 400
    except Exception:  # noqa: BLE001 - any failure means "not yet"
        return False


#: The data-plane observation each readiness wait produced, keyed by
#: the port it asked.  The readiness wait is a boolean question ("is it
#: ready?"), but the answer it reached is worth keeping — "it came up"
#: and "it came up serving data" are two different facts, and only the
#: second one is worth anything to a VP.  The observation is published
#: here rather than returned, because the boolean signature of
#: :func:`wait_until_ready` is a seam that the whole test suite stubs;
#: changing it would change what every caller means by "ready".
_DATA_PLANE_OBSERVATIONS: Dict[int, "DataPlaneEvidence"] = {}
_DATA_PLANE_OBSERVATIONS_LOCK = threading.Lock()


def _remember_data_plane(port: int, evidence: DataPlaneEvidence) -> None:
    """Publish what the readiness wait found on *port*."""
    with _DATA_PLANE_OBSERVATIONS_LOCK:
        _DATA_PLANE_OBSERVATIONS[int(port)] = evidence


def _take_data_plane(port: int) -> Optional[DataPlaneEvidence]:
    """Take (and forget) what the readiness wait found on *port*.

    ``None`` when this module's readiness wait did not run — a caller
    that answered the question some other way (a test's stub, a
    different module's copy) leaves no observation behind.
    """
    with _DATA_PLANE_OBSERVATIONS_LOCK:
        return _DATA_PLANE_OBSERVATIONS.pop(int(port), None)


#: The child the readiness wait is waiting for.
#:
#: The wait has to be able to say "it died", and it can only say that
#: if it can see the child.  It cannot be *given* the child:
#: :func:`wait_until_ready` is a seam the whole test suite stubs
#: (``lambda decl, t=None: True``), and a new argument would break
#: every one of those stubs — and with them the meaning of "ready" for
#: every caller.  So the child is **published** for the duration of the
#: wait, and the wait reads it when it is there (2026-11-03, VP-018,
#: L3).
_READINESS_CHILD: ContextVar[Optional[Any]] = ContextVar(
    "readiness_child", default=None,
)


@contextmanager
def _readiness_child(proc: Any):
    """Publish *proc* as the child the readiness wait is waiting for."""
    token = _READINESS_CHILD.set(proc)
    try:
        yield proc
    finally:
        _READINESS_CHILD.reset(token)


def _child_exit_code(child: Any) -> Optional[int]:
    """The child's exit code — or ``None`` while it is still running.

    ``None`` also means "cannot be asked": a fake child without a
    ``poll`` is not evidence of a death.
    """
    poll = getattr(child, "poll", None)
    if poll is None:
        return None
    try:
        code = poll()
    except Exception:  # noqa: BLE001 - a poll never raises in practice
        return None
    return code if isinstance(code, int) else None


def wait_until_ready(
    decl: ServiceDeclaration, timeout_seconds: Optional[float] = None,
) -> bool:
    """Is the service ready — alive **and** serving data?

    The boolean answer to :func:`_wait_ready_with_evidence`, with the
    evidence it reached published for the caller that started the
    service (see :func:`_take_data_plane`).

    ``timeout_seconds`` is a **declared** budget: it is what the
    caller asked for, and it is measured against this host -- once, and
    under a ceiling -- before the wait runs on it (see
    :func:`_readiness_wait_budget_seconds`).
    """
    budget = (
        _readiness_wait_budget_seconds(timeout_seconds)
        if timeout_seconds else None
    )
    ready, evidence = _wait_ready_with_evidence(decl, budget)
    _remember_data_plane(decl.port, evidence)
    return ready


def _expected_routing_rows() -> Optional[int]:
    """How many routing rows the round's own fixture holds.

    ``None`` when the fixture cannot be read: the row count then
    carries no verdict, and an instance is only asked to prove that it
    *has* a readable data plane.
    """
    try:
        from service_freshness import expected_routing_rows

        return expected_routing_rows()
    except Exception:  # noqa: BLE001 - defensive: the probe never raises
        return None


def _data_plane_is_acceptable(
    evidence: DataPlaneEvidence, expected_rows: Optional[int],
    decl: Optional[ServiceDeclaration] = None,
) -> bool:
    """May the round use this instance as an address?

    Four answers, in order:

      * the instance publishes **no** data plane at all — it is a
        project service with no database behind it, and it is never
        gated on one;
      * the data plane could not be **reached** — nothing was learned,
        and nothing is not evidence of anything;
      * the instance publishes a data plane **with** routing rows — it
        is serving data, and that is what the round needs;
      * the instance publishes an **empty** (or broken) data plane — it
        is serving nothing.  That is only acceptable when the database
        it is serving is empty too: a round that has data to serve must
        not be pointed at an instance that has none, because every
        assertion that follows would be graded against an empty table.

    **Which** database decides that last question is the whole point of
    this function (2026-10-27, fact A).  It used to be the round's own
    fixture — a database that has nothing to do with the database *this
    instance* serves.  A service that declares its own database and
    serves it (a copy relocated onto a free port, reading the copy's
    own empty ``state.db``) was therefore refused for ever: the round's
    fixture held rows the copy never had and never would have.

    The judgement is made against the two statements the service made
    about its own data — the database its **declaration** names
    (:func:`declared_state_db_path`) and the database its **answer**
    names (:attr:`DataPlaneEvidence.state_db_path`):

      * the two name **different** databases → refused: the instance is
        serving data the round did not ask for;
      * the two name the **same** database → the rows **that** database
        holds decide.  An empty one is exactly what an empty service
        was declared to serve, and a database with rows that the
        instance reports as empty is refused;
      * only **one** of the two names anything → that one decides;
      * **neither** names anything → the round's own count decides, as
        it did before.

    A database that **is** named but cannot be read at all — it has not
    been created yet, or it is not this process's to open — carries no
    count of its own, and the round's own fixture says nothing about
    the database *this* instance serves.  The instance's own answer is
    then the only fact about that database there is, and it decides
    (2026-11-07, VP-016).
    """
    if evidence.verdict in (DATA_PLANE_ABSENT, DATA_PLANE_UNREACHABLE):
        return True
    if evidence.verdict == DATA_PLANE_BROKEN:
        return False
    if evidence.verdict != DATA_PLANE_EMPTY:
        return True

    declared = declared_state_db_path(decl) if decl is not None else ""
    reported = str(evidence.state_db_path or "").strip()
    same = _same_state_db(declared, reported)
    if same is False:
        # The instance is serving a database its own declaration never
        # named.  That is the wrong data, whatever the round holds.
        return False

    rows: Optional[int] = None
    if same is True:
        # One file, two spellings: the instance's own answer is the
        # one that names a path this process can open.
        rows = _routing_rows_in(reported)
        if rows is None:
            rows = _routing_rows_in(declared)
    elif reported:
        rows = _routing_rows_in(reported)
    elif declared:
        rows = _routing_rows_in(declared)
    if rows is None and (declared or reported):
        # A database **was** named — the one the instance declared, or the
        # one it answered for — but it cannot be read at all: it has not
        # been created yet, or it is not this process's to open.  There is
        # no count of its own to be had, and the round's own fixture says
        # nothing about the database *this* instance serves (2026-10-27,
        # fact A).  The instance's own answer is the only fact about that
        # database there is, and it decides (2026-11-07, VP-016).
        answered = evidence.plan_routing_rows
        if answered is None:
            # The verdict already says "no routing rows"; the count is
            # that same statement in numbers, and it was not published.
            return True
        return answered == 0
    if rows is None:
        # Neither the declaration nor the answer names a database: the
        # round's own fixture is the only fact left, and it is the
        # judgement this module made before.
        return not (expected_rows or 0) > 0
    return rows == 0


#: The prefixes a start command uses to spell "the directory the
#: service runs in".
_DECLARED_DB_CWD_PREFIXES = ("$(pwd)", "${PWD}", "$PWD")


def _normalize_declared_db(raw: str) -> str:
    """The declared database path, in a shape two names can be compared in.

    The declaration usually spells the path relative to the directory
    the service runs in (``$PWD/.pdt/state.db``).  That prefix is
    dropped, and so is the shell quoting around the whole value: what
    is left is the path **inside** the service's own directory — the
    tail the instance's own answer carries.
    """
    text = str(raw or "").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        text = text[1:-1].strip()
    for prefix in _DECLARED_DB_CWD_PREFIXES:
        if text.startswith(prefix):
            text = text[len(prefix):]
            if text.startswith("/"):
                text = text[1:]
            break
    while text.startswith("./"):
        text = text[2:]
    return text


def declared_state_db_path(decl: ServiceDeclaration) -> str:
    """The state database the service's **own declaration** names.

    ``export PDT_STATE_DB_PATH=$PWD/.pdt/state.db`` is the service
    saying, before it starts, which database it is going to serve.
    It is the only statement about the data plane the service made on
    its own account, and it is therefore the statement an instance has
    to be judged against — the round's own fixture says nothing about
    what *this* service serves.

    ``""`` when the declaration names no database: the caller then has
    only the instance's own answer to go by.
    """
    if decl is None:
        return ""
    try:
        raw = start_cmd_env(str(decl.start_cmd or "")).get(
            "PDT_STATE_DB_PATH", "",
        )
    except Exception:  # noqa: BLE001 - a malformed declaration is no name
        return ""
    return _normalize_declared_db(raw)


def _path_parts(path: str) -> List[str]:
    """The path's components, without the noise (``""``, ``"."``)."""
    return [part for part in Path(path).parts if part not in ("", ".")]


def _same_state_db(declared: str, reported: str) -> Optional[bool]:
    """Do the two names point at the same state database?

    ``True`` — the same file.  ``False`` — different files.
    ``None`` — the question cannot be answered, because one of the two
    names is missing.

    Two absolute names are compared by their **real** path: the same
    file reached by two different routes is the same file.  A relative
    name is compared by its **components**: the declaration says
    ``$PWD/.pdt/state.db`` and the instance says
    ``/abs/worktree/.pdt/state.db`` — the same file, spelled two ways,
    and the relative name is the tail of the absolute one.
    """
    left = str(declared or "").strip()
    right = str(reported or "").strip()
    if not left or not right:
        return None
    if os.path.isabs(left) and os.path.isabs(right):
        try:
            return os.path.realpath(left) == os.path.realpath(right)
        except OSError:  # pragma: no cover - defensive
            return None
    left_parts = _path_parts(left)
    right_parts = _path_parts(right)
    if not left_parts or not right_parts:
        return None
    if len(left_parts) <= len(right_parts):
        return right_parts[-len(left_parts):] == left_parts
    return left_parts[-len(right_parts):] == right_parts


def _routing_rows_in(db_path: str) -> Optional[int]:
    """How many ``plan_routing`` rows the database at *db_path* holds.

    Opened **read-only**: the database belongs to a running instance,
    and a probe must not write to it — not even to switch its journal
    mode.  ``None`` when the database cannot be read at all; the caller
    then has no count of its own and falls back to the round's.

    A database with **no** ``plan_routing`` table holds no routing rows
    and says so with ``0`` rather than with "unknown": that is exactly
    what the instance serving it reports.
    """
    text = str(db_path or "").strip()
    if not text:
        return None
    try:
        path = Path(text).expanduser()
        if not path.is_absolute():
            path = Path.cwd() / path
    except Exception:  # noqa: BLE001 - a malformed path is no path
        return None
    try:
        # The operator's live database is off limits to a test run —
        # the same rule the write path enforces (see
        # :func:`state_machine.db.connection.open`).
        from state_machine.db.connection import (
            _refuse_real_state_db_under_pytest,
        )

        _refuse_real_state_db_under_pytest(path)
    except ImportError:
        pass
    except RuntimeError:
        return None
    try:
        conn = sqlite3.connect(
            path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1.0,
        )
    except Exception:  # noqa: BLE001 - an unreadable database is unknown
        return None
    try:
        row = conn.execute("SELECT COUNT(*) FROM plan_routing").fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return 0
        return None
    except Exception:  # noqa: BLE001 - an unreadable database is unknown
        return None
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001 - closing never fails the probe
            pass
    return int(row[0]) if row else None


def wait_until_ready_with_evidence(
    decl: ServiceDeclaration, timeout_seconds: Optional[int] = None,
) -> Tuple[bool, DataPlaneEvidence]:
    """Wait for the service to be ready, and report what it is serving.

    See :func:`_wait_ready_with_evidence`; this is the same wait with
    its evidence handed back instead of published.

    ``timeout_seconds`` is a **declared** budget, and it is measured
    against this host -- once, and under a ceiling -- before the wait
    runs on it (see :func:`_readiness_wait_budget_seconds`).
    """
    budget = (
        _readiness_wait_budget_seconds(timeout_seconds)
        if timeout_seconds else None
    )
    return _wait_ready_with_evidence(decl, budget)


def _ready_load_factor() -> float:
    """The factor the host's load contributes to a readiness deadline.

    ``1.0`` on a host with capacity to spare, the load average over
    the number of cpus on a busier one, and never more than
    :data:`_READY_TIMEOUT_MAX_FACTOR` -- a load that keeps growing must
    not turn the wait into a hang.

    Never raises: a host that cannot report a load average contributes
    nothing.
    """
    try:
        load = os.getloadavg()[0]
    except (OSError, AttributeError):  # pragma: no cover - no load on Windows
        return 1.0
    cpus = os.cpu_count() or 1
    if load <= cpus:
        # The host has capacity to spare: the load adds nothing.
        return 1.0
    return min(load / cpus, _READY_TIMEOUT_MAX_FACTOR)


def _adaptive_ready_timeout(declared: float) -> float:
    """The wall-clock bound for a readiness wait, widened by the host load.

    A declared timeout is a promise made about a machine with nothing
    else running on it.  Under a loaded host the service may be
    answering perfectly well and still miss the wall clock — the poll
    interval alone is a second, and a host that is running eighteen
    workers spends seconds between two polls — and the round then
    reports "not ready" about a service that was one poll away from
    answering.

    So the bound is widened with the load average, and **never**
    shortened: the declared value is the floor the caller asked for.
    The widening is capped (:data:`_READY_TIMEOUT_MAX_FACTOR`) so a
    pathological load cannot turn the wait into a hang.

    Never raises: a host that cannot report a load average keeps the
    declared bound.
    """
    return float(declared) * _ready_load_factor()


def _readiness_budget_ceiling(declared: float) -> float:
    """The upper bound a declared readiness budget may be widened to.

    The ceiling is the one number a readiness wait is not allowed to
    pass, however slow the host it runs on: a declared budget may be
    widened -- that is what :func:`_readiness_wait_budget_seconds`
    does -- but never past :data:`_READY_TIMEOUT_MAX_FACTOR` times
    what the caller declared.

    It is a **named point** of its own, not a number buried in the
    calculation: a bound that only exists inside an expression is a
    bound no review can cite by name, and a second copy of the same
    number is free to drift away from the one in force.  Everything
    that bounds a readiness deadline asks this point.

    Never raises: a declared budget that is not a number contributes
    no ceiling, and a budget that is not positive is not widened at
    all (see :func:`_readiness_wait_budget_seconds`).
    """
    try:
        value = float(declared)
    except (TypeError, ValueError):
        return 0.0
    if value <= 0:
        return value
    return value * _READY_TIMEOUT_MAX_FACTOR


def _readiness_wait_budget_seconds(declared: float) -> float:
    """The one wall-clock budget a readiness wait may run on.

    The caller's declared budget is a **ceiling**, not a suggestion.
    The wait may be widened to meet a slow host -- the host's timing
    skew and the host's load are two reasons for that -- but the two
    are folded into **one** factor here, and this is the only place
    they are applied.

    They used to be applied one after the other, once per layer of the
    readiness path (the wrapper, then the internal waiter), and each
    layer adjusted a number that had already been adjusted: a
    1-second budget was waited out for 24 seconds, and a service that
    answered at 3.2s was reported as ready.  A manager that waits
    longer than the caller allowed has answered a question nobody
    asked.

    The deadline therefore sits between the declared budget and
    :func:`_readiness_budget_ceiling` -- never shorter (the declared
    value is the floor the caller asked for), never longer (the
    ceiling is what keeps a slow host from turning a late service
    into an accepted one).
    """
    try:
        value = float(declared)
    except (TypeError, ValueError):
        return 0.0
    if value <= 0:
        return value
    # The host's load widens a declared budget on its own (see
    # :func:`_adaptive_ready_timeout`, whose factor this is), and the
    # host's timing skew widens it on its own; the two are applied to
    # the **declared** budget together, once, and the product is what
    # the ceiling applies to.
    load_factor = _adaptive_ready_timeout(1.0)
    factor = host_timing_skew() * load_factor
    widened = value * max(1.0, factor)
    ceiling = _readiness_budget_ceiling(value)
    # The declared value is the floor: a widening never shortens it.
    return max(value, min(widened, ceiling))


def _wait_ready_with_evidence(
    decl: ServiceDeclaration, timeout_seconds: Optional[float] = None,
) -> Tuple[bool, DataPlaneEvidence]:
    """Wait for the service to be ready, and report what it is serving.

    Readiness is **two** questions, asked in order:

      1. is the service answering — its declared health URL with 200, or
         the port with a TCP accept?
      2. does the instance publish a data plane, and does that data
         plane hold routing rows?

    The second question is the one that was missing (2026-10-25).  A
    service can answer ``/health`` with 200 and still be serving an
    empty database — the 2026-10-24 production round was graded on
    exactly that: the endpoint answered 200, ``plan_routing_rows`` was
    0, and every later assertion ran against nothing.  "The service is
    up" is not the claim a VP depends on; "the service is serving the
    round's data" is.

    An instance that publishes no data plane at all is **not** gated on
    one — a project service with no database behind it is not a service
    serving the wrong database.  Neither is an instance whose data
    plane could not be reached at all: that is the absence of an
    answer, not a wrong answer.

    The **declaration** goes into the judgement (2026-10-27, fact A).
    A copy relocated onto a free port serves the database it declared
    for itself, and that database is empty where the round's own
    fixture holds rows — so the round's count is not the count that
    says anything about this instance.  The declaration is what the
    service said about its own data before it started, and it is the
    statement the instance has to be judged against.

    A service that answers but proves nothing stays unready and is
    asked again, until the timeout; when the timeout runs out the
    caller fails it exactly as it failed a service that never came up.

    The timeout is a **ceiling**, not a suggestion: a service that
    answers after it has run out did not come up in time, and it is
    failed like any other late service.  The deadline is therefore
    checked at the moment the answer arrives, not only after a failed
    round -- otherwise the wait accepts a service that answered late
    and reports it with a line ("ready within 12s") that says the
    opposite of what happened.

    Returns ``(ready, evidence)``.  The evidence is what the caller
    records, so "it came up" and "it came up serving data" stay two
    separately readable facts.

    ``timeout_seconds`` is the **effective** budget the wait runs on:
    the declared timeout, widened once against this host and capped
    (see :func:`_readiness_wait_budget_seconds`).  ``None`` means "no
    budget was given", and the declaration's own timeout is measured
    here instead — the same way, and the same once.
    """
    timeout = (
        float(timeout_seconds)
        if timeout_seconds is not None
        else _readiness_wait_budget_seconds(decl.ready_timeout_seconds)
    )
    started = time.monotonic()
    # The wall clock is the *bound*, not the verdict: inside it, the
    # verdict is the service's own answer (see the docstring).  The
    # bound is the budget the caller asked for, widened once against
    # this host and capped — it is **not** widened again here: a
    # number that is adjusted once per layer of this path multiplies
    # out into a deadline nobody asked for.
    deadline = started + timeout
    expected_rows = _expected_routing_rows()
    evidence = DataPlaneEvidence()
    # The child, when the wait runs inside :func:`start_service`.  It is
    # the other half of the question (2026-11-03, VP-018, L3): a child
    # that is gone will never answer, so waiting out the rest of the
    # budget only makes the round slower and the failure line less
    # true.
    child = _READINESS_CHILD.get()
    while True:
        if _service_is_answering(decl):
            # The answer is what makes the service ready, so the moment
            # the answer arrived is the moment the service became
            # ready.  If the budget is spent by then, the service came
            # up too late -- and a manager that accepts it anyway has
            # answered a question nobody asked, and says so in a line
            # ("ready within 12s") that states the opposite.
            #
            # The check sits *before* the data-plane probe on purpose.
            # That probe is the slow one, and asking it once the budget
            # is gone buys a verdict nobody asked for.
            #
            # The noticing lag is the child's to pay: the wait asks
            # every :data:`_READY_POLL_INTERVAL`, so a tenth of a
            # second of the budget is spent finding out that a port is
            # already open.  That is what the interval's own note says,
            # and it is the price of asking the question often enough
            # to notice a port at all.
            if time.monotonic() >= deadline:
                return False, evidence
            evidence = data_plane_evidence(decl.port)
            if _data_plane_is_acceptable(evidence, expected_rows, decl):
                evidence.waited_seconds = time.monotonic() - started
                return True, evidence
        if child is not None:
            code = _child_exit_code(child)
            if code is not None:
                # It died.  Say so, and stop waiting for an answer that
                # is never coming.
                evidence.waited_seconds = time.monotonic() - started
                evidence.child_died = True
                return False, evidence
        if time.monotonic() >= deadline:
            evidence.waited_seconds = time.monotonic() - started
            return False, evidence
        time.sleep(_scaled_poll_interval())


def _relocate_service(
    decl: ServiceDeclaration,
    project_dir: Path,
    *,
    foreign_cmdline: str = "",
) -> ServiceRuntime:
    """Start the service on a different, free port — without touching the
    process that currently holds the declared one.

    This is the third ownership rule from the module docstring: a port
    held by a process we cannot positively identify is **not ours to
    kill**, but it is also not a reason to strand the round. The shape it
    exists for: the operator had ``next-server`` (a production
    build) on :3000 while the plan wanted ``next dev`` — and the old
    behaviour was to refuse and block every VP that depended on it.

    The declared ``start_cmd`` / ``health_url`` are rewritten to the new
    port, and ``PDT_SVC_<NAME>_*`` is exported into the child so a VP (or
    the service itself) can discover where it landed.

    Readiness is retried on a **fresh** port, because a failure can mean
    either a TOCTOU race (someone took the port between :func:`allocate_free_port`
    and the service's bind) or a service that ignored our rewrite and
    tried to bind the occupied declared port. Both are worth another port.

    When every attempt has failed the runtime that comes back is
    explicitly **unusable** (2026-10-25, repair-r1-29): the port it
    names is the declared one, and the declared one belongs to somebody
    else.  A downstream reader must not be able to mistake that for an
    address, and every candidate port the relocation tried is recorded
    so the question "where did this port come from" has an answer.
    """
    last_detail = ""
    candidates: List[int] = []
    for attempt in range(1, _RELOCATION_ATTEMPTS + 1):
        port = allocate_free_port()
        if port is None or port == decl.port:
            last_detail = "could not allocate a free port"
            continue

        relocated = render_declaration(decl, port)
        # The round that is starting services right now (2026-10-25,
        # repair-r1-25).  The new port stands in for the declared one,
        # so the context says which port the address came from.
        _ctx = _ADDRESS_EVENT_CONTEXT.get() or {}
        with address_event_context(
            _ctx.get("plan_dir"),
            run_id=str(_ctx.get("run_id") or ""),
            round_token=str(_ctx.get("round_token") or ""),
            declared_port=decl.port,
        ):
            runtime = start_service(relocated, project_dir)
        runtime.declared_port = decl.port
        candidates.append(port)
        if runtime.ready:
            runtime.origin = "spawned"
            runtime.detail = (
                f"port {decl.port} held by a process that does not look "
                f"like service {decl.name!r} ({foreign_cmdline}); left it "
                f"alone and started a copy on port {port} instead "
                f"(attempt {attempt}/{_RELOCATION_ATTEMPTS})"
            )
            runtime.candidate_ports = list(candidates)
            # The address moved: the old one, the new one, and why
            # (2026-10-25, repair-r1-25).
            _emit_address_event(
                runtime, _ctx.get("plan_dir"), "relocated",
                run_id=str(_ctx.get("run_id") or ""),
                round_token=str(_ctx.get("round_token") or ""),
                old_port=decl.port, new_port=port, declared_port=decl.port,
                reason=(
                    f"port {decl.port} was held by a process that does not "
                    f"look like service {decl.name!r} ({foreign_cmdline}); "
                    f"left it alone and started a copy on port {port}"
                ),
            )
            return runtime

        # A failed attempt may still have left a half-started process
        # behind — clean it up before trying another port, or the ledger
        # accumulates orphans.
        if runtime.pid:
            stop_service(
                runtime, relocated, grace_seconds=5.0,
                caller="service_manager._relocate_service",
                reason=(
                    "a half-started service is stopped before the next "
                    "port is tried"
                ),
                round_token=str(_ctx.get("round_token") or ""),
                plan_dir=_ctx.get("plan_dir"),
            )
        last_detail = runtime.detail

    failed = ServiceRuntime(
        name=decl.name, port=decl.port, declared_port=decl.port,
        start_cmd=decl.start_cmd, cwd=decl.cwd,
        reap_on_exit=decl.reap_on_exit,
    )
    failed.origin = "failed"
    tried = ", ".join(str(p) for p in candidates) or "none"
    failed.detail = (
        f"port {decl.port} is held by a process that does not look like "
        f"service {decl.name!r} ({foreign_cmdline}), and relocating failed "
        f"after {_RELOCATION_ATTEMPTS} attempt(s) on port(s) {tried}: "
        f"{last_detail}"
    )
    # 2026-10-25 (repair-r1-29): the failure is **explicit**.  The port
    # this runtime names is the declared one, and the declared one is
    # somebody else's — so it is not an address, and no downstream may
    # fall back to it.
    failed.unusable = True
    failed.failure_reason = failed.detail
    failed.candidate_ports = list(candidates)
    return failed


#: The variable that pins the provider mode.  It is named here, and not
#: only in ``coding_tool``, because the spawn path writes it: a child
#: that is handed the variable answers with a known mode instead of
#: asking the machine.
PROVIDER_MODE_ENV = "PDT_PROVIDER_MODE"

#: The provider mode a **spawned service** is started in.  See
#: :func:`_child_env` for why it is not the manager's own mode.
SERVICE_PROVIDER_MODE = "inherit"

#: The variable that asks a service child to announce the start of its
#: own boot.  See :func:`_child_env` for why the manager asks.
BOOT_TRACE_ENV = "PDT_BOOT_TRACE"


def _child_env(base: Dict[str, str]) -> Dict[str, str]:
    """The environment a service child is started with.

    ``PYTHONUNBUFFERED`` is set, and it is set for one reason: a child's
    stdout is a **file**, not a terminal, so Python buffers it, and the
    buffer is flushed when the process exits.  A child that died on the
    way up never exits, so its log stays empty -- and an empty log says
    nothing about where the child died.  With the buffering off, the
    log is the child's own account of its boot, line by line, while it
    happens.

    The variable is harmless to a service that is not written in
    Python: it is read by the interpreter and by nothing else.

    The provider mode is set too, and it is set to ``inherit``: a
    service is not the manager, and the manager's provider routing is
    not an answer for it.  The mode names the CC Switch instance on
    *this* box, and a service started on a box without that instance
    dies on the way up -- ``server.load_providers`` asks CC Switch for
    the provider chain, gets ``api_unreachable``, and the startup
    aborts, because that contract is explicit: there is no silent YAML
    fallback and no second source to answer instead.  The child then
    never listens, and the manager waits out its whole readiness budget
    before it can say so.

    Every other spawn site in this repo already says ``inherit``
    explicitly for exactly this reason
    (``test_verification_progress_live``, ``test_vp_bucket_progress_e2e``,
    ``test_stop_resume_ui_e2e`` and the rest).  The production spawn
    path was the one that did not, and it is the one that decides
    whether a verification round can start a server at all.

    It is set **explicitly**, because "unset" is not the same answer:
    unset means "ask the machine", and the machine answers with a CC
    Switch that may not be there.  A declaration that does want a fleet
    says so in its own start command (``export
    PDT_PROVIDER_MODE=cc-switch``) -- the variable is set before the
    command runs, so the command's own export wins.

    ``PDT_BOOT_TRACE`` is set for the same reason the buffering is off:
    the log is the manager's only account of the child's boot, and an
    account that starts at "the child had already imported the whole
    application" says nothing about the part where the child was
    spending its time.  A child that announces the import before it
    imports leaves a log whose first line dates the silence that
    follows, and the failure line can then name the step the child
    stopped on instead of deducing it from an empty log.
    """
    env = dict(base)
    env["PYTHONUNBUFFERED"] = "1"
    env[PROVIDER_MODE_ENV] = SERVICE_PROVIDER_MODE
    env[BOOT_TRACE_ENV] = "1"
    return env


def _answering_is_our_own_child(
    evidence: Optional[DataPlaneEvidence], pgid: Optional[int],
) -> bool:
    """Is the instance answering on the port our own child?

    The instance publishes the process group it runs in, and the
    manager knows the group it started the child in.  A process group
    is inherited and is not shared with a stranger: a process that runs
    in the group we started our child in is a member of our child's own
    group, and cannot be something else that took the port in the
    window between choosing it and binding it.

    So when the two agree, the port is provably held by our own child:
    it answered, it is alive, and it is ours.  That is the whole
    question the wait after the readiness probe asks, and it has been
    answered already.
    """
    if evidence is None or not pgid:
        return False
    answered = evidence.pgid
    if not answered:
        return False
    return int(answered) == int(pgid)


def _await_exit(proc: subprocess.Popen, timeout: float) -> tuple:
    """Wait briefly for *proc* to exit. Returns ``(exited, returncode)``.

    Polling once is not enough where this is used. ``start_service``
    spawns ``/bin/bash -lc <start_cmd>``, so when the command inside
    fails — EADDRINUSE, say — the shell has to notice and unwind before
    ``Popen`` can report a code. The readiness probe, meanwhile, returns
    in milliseconds because *something* is already answering on the port.
    Checking straight after it therefore samples the shell mid-teardown
    and reports a dead service as started.

    The wait is short and bounded: the caller is on the start path, and
    the question being asked — "did the thing we just launched die
    immediately?" — is answered by the first tenth of a second in the
    cases that matter. A service that starts cleanly is still running
    when the window closes, which is the answer we want.
    """
    deadline = time.monotonic() + timeout
    while True:
        code = proc.poll()
        if code is not None:
            return True, code
        if time.monotonic() >= deadline:
            return False, None
        time.sleep(0.02)


# ---------------------------------------------------------------------------
# The spawn marker
# ---------------------------------------------------------------------------

#: The marker keys, spelled out here as well as in :mod:`orphan_reaper`.
#:
#: The names are a wire protocol the reaper reads, and they are named
#: here for one reason: the marker **inherited** from a parent has to
#: be removed even when the reaper module itself could not be imported.
#: A marker that names an owner which did not start the service is
#: worse than no marker at all.
_SPAWN_MARKER_KEYS = (
    "PDT_SPAWN_OWNER_PID",
    "PDT_SPAWN_OWNER_START",
    "PDT_SPAWN_KIND",
)

#: The warnings already spoken about the marker, by topic.
#:
#: The marker is best-effort, so a broken one must not turn into a log
#: line for every service a round starts.
_SPAWN_MARKER_WARNED: Set[str] = set()


def _warn_once(topic: str, message: str, *args: Any) -> None:
    """Say *message* the first time *topic* comes up -- and never again."""
    if topic in _SPAWN_MARKER_WARNED:
        return
    _SPAWN_MARKER_WARNED.add(topic)
    logger.warning(message, *args)


def _spawn_marker_keys() -> Tuple[str, ...]:
    """The marker keys the reaper reads.

    The reaper's own names when it is importable -- those are the wire
    protocol -- and the literal names otherwise, so that a marker
    inherited from a parent can still be removed when the module is
    not there.
    """
    module = orphan_reaper
    if module is not None:
        try:
            return (
                module.SPAWN_OWNER_PID,
                module.SPAWN_OWNER_START,
                module.SPAWN_KIND,
            )
        except AttributeError:  # pragma: no cover - defensive
            pass
    return _SPAWN_MARKER_KEYS


def _spawn_marker_env() -> Dict[str, str]:
    """The marker a service child inherits from this process.

    The service is started detached, so it outlives whatever started
    it -- which is exactly the process the reaper has to recognise as
    an orphan later.  The marker says *who* started it
    (``OWNER_PID``), *when that owner started* (``OWNER_START``, which
    is what tells a live owner from a recycled pid) and *what it is*
    (``KIND``).

    The marker is best-effort and never load-bearing: it is how the
    reaper finds a process, not what makes the process run.  A missing
    reaper module, or a probe that could not be read, therefore
    degrades to a warning and to a marker with an unknown owner start
    -- "unknown" is not "different" (see
    :func:`orphan_reaper.process_start_epoch`), so a service whose
    owner start could not be read is one the reaper recognises and
    leaves alone.
    """
    module = orphan_reaper
    if module is None:
        _warn_once(
            "missing-module",
            "[service_manager] orphan_reaper is not importable; services "
            "are started without a spawn marker",
        )
        return {}
    try:
        return dict(module.spawn_tags(module.KIND_SERVICE))
    except Exception as exc:  # noqa: BLE001 - a marker never blocks a spawn
        _warn_once(
            "spawn-tags",
            "[service_manager] could not build the spawn marker (%s); the "
            "service is started with an unknown owner start", exc,
        )
    try:
        return {
            module.SPAWN_OWNER_PID: str(os.getpid()),
            module.SPAWN_OWNER_START: "",
            module.SPAWN_KIND: module.KIND_SERVICE,
        }
    except Exception as exc:  # noqa: BLE001 - defensive
        _warn_once(
            "marker-keys",
            "[service_manager] the spawn marker has no readable keys (%s); "
            "the service is started without one", exc,
        )
        return {}


def _apply_spawn_marker(env: MutableMapping[str, str]) -> None:
    """Stamp *env* with this process's spawn marker.

    The marker is **replaced**, never merged.  A child inherits its
    parent's marker, and a marker that survived a new owner would
    attribute the service to an ancestor that may long since be gone
    -- the owner of a process is the process that actually started it,
    so the marker is stamped at every spawn level.
    """
    for key in _spawn_marker_keys():
        env.pop(key, None)
    env.update(_spawn_marker_env())


def _register_spawned_service(runtime: ServiceRuntime) -> None:
    """Write the service down, so the run that started it can give it back.

    A service is started detached: it calls ``setsid()`` and leads its
    own session, so a watchdog that kills the gate's process group does
    not touch it.  That is what makes a service outlive the run that
    started it -- the CI of 2026-10-31 left a ``backend.server``
    answering ``/health`` a minute after the watchdog had fired -- and
    without a record of it the run has no way to take it back.

    The record is best-effort.  A run that names no registry gets no
    registry, and a service that cannot be written down is a service
    somebody else has to find.
    """
    module = orphan_reaper
    if module is None:
        return
    try:
        module.register_spawned_process(
            runtime.pid,
            pgid=runtime.pgid,
            kind=module.KIND_SERVICE,
            name=runtime.name,
            # When the service started, in the unit an observer reads
            # it in.  The spawn path knows without asking: measuring it
            # by running ``ps`` would create a process the spawn is
            # not allowed to create.
            #
            # The value is handed over rather than derived again here:
            # ``spawn_start_epoch`` renders the spawn clock we already
            # hold in the unit the registry reads it in (whole seconds
            # off that clock, the kernel's own tick count where the
            # kernel can be asked for one), so the two stay comparable.
            start_epoch=module.spawn_start_epoch(
                runtime.pid, spawned_at=runtime.start_epoch,
            ),
        )
    except Exception as exc:  # noqa: BLE001 - a record never blocks a start
        logger.debug(
            "[service_manager] could not write the service down: %s", exc,
        )


def start_service(
    decl: ServiceDeclaration, project_dir: Path,
    *, timeout_seconds: Optional[int] = None,
    preserve_data: bool = False,
    plan_dir: Optional[Path] = None,
) -> ServiceRuntime:
    """Launch one declared service detached and wait for readiness.

    Detached so it outlives this process: the wrapper the service is
    started through calls ``setsid()`` for that — which is also why C3
    exists: a detached process nobody reaps is an orphan.

    ``preserve_data`` is the flag that says **this is a restart inside
    a round**: the start command is rendered without the part that
    re-creates the round's data, and the child is told so through
    :data:`SKIP_SEED_ENV`.  See the "restarting without re-seeding"
    section below for why that is a different thing from starting a
    service for the first time.

    The address this call picks is **written down** where it happened
    (2026-10-25, repair-r1-25) — but only when the round that is
    starting services knows its plan directory.  That knowledge is
    ambient (see :func:`address_event_context`) rather than a
    parameter, because the signature of this function is relied on by
    callers and tests that have no reason to know about the event
    stream.  A round that does not know its plan directory gets no
    event here — the code that records the ledger writes the missing
    one instead.
    """
    runtime = ServiceRuntime(
        name=decl.name, port=decl.port, start_cmd=decl.start_cmd,
        cwd=decl.cwd, reap_on_exit=decl.reap_on_exit,
    )
    if decl.port in PROTECTED_PORTS:
        runtime.detail = (
            f"port {decl.port} is an backend-runtime port; not starting"
        )
        return runtime

    workdir = Path(project_dir) / decl.cwd
    if not workdir.is_dir():
        runtime.detail = f"cwd {decl.cwd!r} does not exist"
        return runtime

    # 2026-10-26: a restart **inside** a round must not re-create the
    # round's data.  The start command is rendered without the part
    # that destroys it, and the child is told which kind of start this
    # is through the environment.
    data_paths: List[str] = []
    start_cmd = decl.start_cmd
    state_db_inode_before: Optional[int] = None
    if preserve_data:
        data_paths = declared_data_paths(decl.start_cmd)
        start_cmd = render_start_cmd_preserving_data(decl.start_cmd, data_paths)
        state_db_inode_before = _state_db_inode(data_paths, workdir)

    log_file = _log_path_for(decl, project_dir)
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        runtime.detail = f"cannot create log dir: {exc}"
        return runtime
    runtime.log_path = str(log_file)

    try:
        env = dict(os.environ)
        env.update(service_env(decl))
        # 服务是一次性 fixture，不做全盘凭据清扫；主 server 不走这条路径。
        env["PDT_DISABLE_TEMP_SWEEP"] = "1"
        # The spawn marker: this service is started detached, so it
        # outlives this process -- which is exactly the process the
        # reaper has to recognise as an orphan later.  The marker
        # replaces any inherited one; the owner is the process that
        # actually started the service.
        _apply_spawn_marker(env)
        # The child's own output has to arrive while the child is
        # running: a log that only appears when the process exits says
        # nothing about a process that never got there.
        env = _child_env(env)
        if preserve_data:
            # A start command that knows the convention can skip its
            # own seed; one that does not is rendered seed-free above.
            # Both are told which kind of start this is.
            env[SKIP_SEED_ENV] = "1"
        # The manager's own readiness probe carries the request guard's
        # header, and reading that header imports ``request_guard`` --
        # which imports ``fastapi``.  Measured on a loaded host that is
        # **1.2s to 2.1s**, and it used to be paid inside the child's
        # readiness window: the probe only runs once the child is
        # already answering, so the child was up and the manager was
        # still importing the header its own probe needed.  The child's
        # budget was spent on the manager's import.  Read it here, so
        # the child's window holds the child's work and nothing else.
        _guard_header()
        # The child's clock starts here, not at the readiness wait: the
        # child is alive from this moment on, and the wait below only
        # starts asking after the pgid separation and the bookkeeping
        # that follows it (0.18s measured on this host).
        spawned_at = time.monotonic()
        with open(log_file, "ab") as log_fp:
            proc = subprocess.Popen(
                _detached_argv(start_cmd),
                cwd=str(workdir),
                env=env,
                stdout=log_fp,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
            )
    except Exception as exc:  # noqa: BLE001 - never abort the round
        runtime.detail = f"spawn failed: {type(exc).__name__}: {exc}"
        return runtime

    runtime.pid = proc.pid
    # The anchor — the moment the service started — is the kernel's own
    # record of it, taken through the one identity rule in
    # :mod:`process_identity` (2026-11-03, VP-018, L2).  It is taken
    # **here**, immediately after the fork, and not after the group wait
    # below: that wait blocks for up to five seconds while the child
    # makes itself a group leader, and an anchor recorded after it
    # would be up to five seconds late.
    #
    # It is *not* a reading of our own clock either.  Our clock says
    # when the parent was scheduled to look, not when the child began;
    # a descheduled parent makes the two differ by however long the
    # child waited for it — five seconds once, which is more than twice
    # the tolerance the identity comparison allows.  An anchor that late
    # makes the stop path call our own service "recycled" and refuse to
    # stop it, so the port stays held and the next round waits for a
    # service that is not coming.  The kernel does not have that
    # failure mode; our clock is only the fallback for when the kernel
    # cannot say.
    runtime.start_epoch = _spawn_anchor(proc.pid)
    runtime.pgid = _detached_pgid_of(proc.pid)
    # The service leads a session of its own, so the run that started
    # it is the only thing that can give it back.  The record is what
    # makes that possible -- and it is written after the clock above,
    # because the record says when the service started.
    #
    # The anchor above is the kernel's own record where the kernel can
    # give one, and our own clock where it cannot: the probe prefers
    # the in-process library and falls back to the system probe, and
    # when neither can say, ``_spawn_anchor`` answers with the clock
    # taken at the earliest moment the fork allows.  It is never
    # "unknown", and that matters twice -- an anchor of ``None``
    # silently disables the PID-reuse guard in ``_pid_reused`` (a
    # recycled pid would then be signalled as if it were still ours),
    # and the anchor must not be read late, because the comparison
    # tolerates two seconds and a parent descheduled right after the
    # fork can make our clock five seconds stale.
    _register_spawned_service(runtime)
    runtime.origin = "spawned"

    # The address is spoken for from here on: say so, before anything
    # can write it into the ledger (2026-10-25, repair-r1-25).
    _ctx = _ADDRESS_EVENT_CONTEXT.get() or {}
    _emit_address_event(
        runtime, _ctx.get("plan_dir"), "allocated",
        run_id=str(_ctx.get("run_id") or ""),
        round_token=str(_ctx.get("round_token") or ""),
        old_port=None, new_port=runtime.port,
        declared_port=(
            _ctx.get("declared_port")
            if _ctx.get("declared_port") is not None else decl.port
        ),
        reason=f"started service {decl.name!r} on port {runtime.port}",
    )

    # And somebody has to watch it (2026-10-26, repair-r1-47).  The
    # readiness wait below asks "is the service answering?" **once**;
    # everything after that used to be a record of a past observation.
    # On 2026-10-26 the api service was recorded as ready at 02:21:49
    # and was gone two seconds later, and the round said nothing until
    # a VP found the port refused two minutes and forty-four seconds
    # later.  The watcher closes that gap: it polls the child, and the
    # moment the child is gone it records the death and marks the
    # runtime dead.
    #
    # It is started here — before the readiness wait, not after it —
    # because a service that dies while the wait is still running must
    # be seen by the same watcher as one that dies afterwards.
    _start_process_watcher(
        runtime, proc,
        plan_dir=_ctx.get("plan_dir"),
        round_token=str(_ctx.get("round_token") or ""),
    )

    def _record_what_the_restart_kept() -> None:
        """Say what the restart kept — or that it kept nothing.

        Called once the child has had its chance to run its seed: the
        question "did the data survive" is only answerable after the
        seed would have run.
        """
        if not preserve_data:
            return
        _record_restart_preservation(
            plan_dir or _ambient_plan_dir(),
            runtime=runtime,
            data_paths=data_paths,
            workdir=workdir,
            before_inode=state_db_inode_before,
            rendered=start_cmd,
        )

    # The budget this call enforces is the budget its report names.
    # The caller may shorten the declaration's own budget, and a
    # report that names the declaration's number instead is a report
    # about a wait that did not happen.
    ready_budget = timeout_seconds or decl.ready_timeout_seconds
    # A stale observation from an earlier wait on this port must not be
    # read as this wait's (2026-11-03, VP-018, L3).
    _take_data_plane(decl.port)
    # The budget is the **child's**, and the child has been spending it
    # since it was forked: the wait below starts asking only after the
    # pgid separation and the bookkeeping around it -- 0.18s measured
    # on this host -- and those are the child's own boot.  So the wait
    # is asked for what is left of the budget rather than for the
    # whole of it.  Otherwise the child is charged for the manager's
    # bookkeeping, and a service that came up inside its declared
    # budget is reported as late.
    spent = time.monotonic() - spawned_at
    # The child is published for the duration of the wait so that the
    # wait can see the death instead of waiting out the rest of the
    # budget for an answer that is never coming (2026-11-03, VP-018,
    # L3).  The wait is still called through the seam the test suite
    # stubs, so a stubbed wait simply does not see a child — and leaves
    # no measurement behind, which is what keeps the failure line
    # honest about what it does and does not know.
    with _readiness_child(proc):
        ready = wait_until_ready(decl, max(0.0, float(ready_budget) - spent))
    # The evidence is recorded on the runtime whatever the verdict is:
    # "it came up" and "it came up serving data" are two different
    # facts, and the round's log has to be able to tell them apart.
    # It is the evidence the readiness decision was actually made on —
    # published by the wait itself, because the boolean signature of
    # ``wait_until_ready`` is a seam the whole test suite stubs.
    evidence = _take_data_plane(decl.port)
    runtime.data_plane = evidence
    # How long the wait actually took, as this module's own wait
    # measured it.  ``None`` when the wait was somebody else's (a
    # stub): a number nobody measured must not be printed as one that
    # was (2026-11-03, VP-018, L3).
    waited_seconds = (
        evidence.waited_seconds if evidence is not None else None
    )
    if ready:
        # "Something answers on this port" is not "our service is up".
        # The two come apart when the port is taken by something else in
        # the window between choosing it and binding it: our child dies
        # with EADDRINUSE, the readiness probe finds the other listener,
        # and the caller is handed `ready=True` for a process that is not
        # serving. That was observed locally with a desktop application
        # holding the port — and the mistake is not harmless downstream,
        # because the ledger then records a pid that never served, and
        # every later reap targets the wrong process.
        #
        # So confirm the holder is ours before claiming readiness.
        #
        # The check has to wait rather than sample once. `proc` is
        # `/bin/bash -lc <start_cmd>`, so a child that dies on
        # EADDRINUSE does not make `proc` exit at the same instant — the
        # shell still has to unwind and exit itself, and on this machine
        # that is the difference between "already dead" and "not yet".
        # Sampling once straight after the readiness probe, which returns
        # in milliseconds, reliably caught the shell before it had exited
        # and reported the dead service as ready.
        #
        # The wait is two seconds, and it is paid by every start that
        # succeeds — the case where the child answered and is serving.
        # The instance that answered publishes the process group it
        # runs in, and a group we started our own child in belongs to
        # our child alone: when the two agree, the port is provably
        # held by our own child, it is alive (it answered), and the
        # question the wait asks has been answered already.  So the
        # wait is skipped then, and two seconds leave every start.
        # A stranger on the port publishes a group of its own, the
        # groups do not match, and the wait still runs.
        # "It answered" means *our* service answered.  The readiness
        # probe cannot tell our child from a stranger that took the
        # port in the window between choosing it and binding it --
        # both of them answer -- so the question is settled by the
        # process group the answering instance publishes, which is the
        # same fact the two-second wait below asks about.
        answered = _answering_is_our_own_child(evidence, runtime.pgid)
        if answered:
            # Our own child answered: the port is provably held by the
            # process we started, it is alive (it answered), and the
            # question the wait asks has been answered already.
            exited, rc = False, None
        else:
            exited, rc = _await_exit(proc, timeout=2.0)
        if exited:
            runtime.ready = False
            runtime.detail = _failure_detail(
                pid=proc.pid,
                pgid=runtime.pgid,
                fds=_fd_count(proc.pid),
                timeout_seconds=ready_budget,
                rc=rc,
                log_file=log_file,
                elapsed_seconds=time.monotonic() - spawned_at,
                waited_seconds=waited_seconds,
                answered=answered,
            )
            _record_what_the_restart_kept()
            return runtime
        runtime.ready = True
        runtime.detail = (
            f"started (pid {proc.pid}); ready within "
            f"{ready_budget}s"
        )
        if evidence is not None and evidence.proved:
            runtime.detail += (
                f"; serving {evidence.plan_routing_rows} plan_routing row(s)"
            )
        _record_what_the_restart_kept()
        return runtime

    # Not ready: report what the log says so the operator gets a
    # diagnosable reason instead of a bare timeout. The tail alone is
    # not enough — a service that fails early drowns its own traceback
    # in interpreter-shutdown noise — so the excerpt of the first
    # error comes first, and the tail after it.
    runtime.detail = _failure_detail(
        pid=proc.pid,
        pgid=runtime.pgid,
        fds=_fd_count(proc.pid),
        timeout_seconds=ready_budget,
        rc=proc.poll(),
        log_file=log_file,
        elapsed_seconds=time.monotonic() - spawned_at,
        waited_seconds=waited_seconds,
    )
    runtime.detail += _data_plane_detail(evidence)
    _record_what_the_restart_kept()
    return runtime


# ---------------------------------------------------------------------------
# Restarting a service without re-seeding it (2026-10-26)
# ---------------------------------------------------------------------------
#
# The incident: the round's api service came up at 02:21:49 and was gone
# two seconds later.  The round brought it back — and the bring-back ran
# the service's **declared** start command again, which is also the
# command that **re-creates the round's fixture** from scratch.  In the
# 2026-10-26 round that command was a program handed to the
# interpreter, and the program wiped the plans tree and the state
# database before writing them again::
#
#     for child in list(plans.iterdir()):
#         shutil.rmtree(child)      # the plans tree
#     stale = base / ("state.db" + suffix)
#     stale.unlink()                # the state database
#
# (A shell-level ``rm -rf .pdt/vp_quota/plans/*`` is the same seed in
# another costume; both are recognised.)
#
# The port came back and the data under it was a *different* dataset: a
# new database file (a new inode), a rewritten execution log, an
# in-progress task reset to pending.  A VP that read the service after
# the restart was reading a world the round had never seen — and the
# operator, asking "why did this VP see an empty plan?", was answered
# by a fixture that had been rebuilt underneath the question.
#
# So the rule is about the round, not about the data:
#
#   * the **first** ensure of a round may seed — it is the one that
#     finds nothing to lose;
#   * a restart **inside** a round may not.  The round is using that
#     data right now, and re-creating it changes the ground under the
#     VPs that are still running.
#
# "Inside a round" is a fact about the **ledger**: the plan's ledger
# says which processes the round started, and the owner registry says
# which rounds are still running.  A ledger entry owned by a round that
# is still alive is a service that round is using right now — so
# bringing it back must not re-create the data under it.
#
# Nothing here changes **when** a service is judged ready, or what the
# data-plane gate says about it.  The only thing that changes is
# whether the round's data is re-created when the service comes back.


#: The environment variable a start command may check to skip its own
#: seed segment.  It is set on every restart that goes through
#: :func:`restart_service_preserving_data`, so a start command that
#: knows the convention can skip its seed without this module having to
#: guess where in the script the seed is.
SKIP_SEED_ENV = "PDT_SVC_SKIP_SEED"

#: Where the "this restart kept the round's data" record lives,
#: relative to the plan directory.  Same shape as the kill events and
#: the process events: one JSON object per line, appended.
RESTART_EVENTS_FILENAME = "service_restart_events.jsonl"

#: The event written when a restart did **not** re-seed: the data the
#: round was using is still there, and the record names the inode that
#: proves it.
RESTART_PRESERVED_DATA_EVENT = "service_restart_preserved_data"

#: The event written when a restart **did** re-seed after all — the
#: rendering could not protect the data, and the round has to be able
#: to see that it happened.
RESTART_RESEEDED_EVENT = "service_restart_reseeded"


#: The shell redirection that opens a heredoc.  A here-string
#: (``<<<``) is not one: it has no body, so there is nothing to keep
#: together with the command that opened it.
_HEREDOC_RE = re.compile(
    r"<<-?\s*(?:'([^']*)'|\"([^\"]*)\"|([A-Za-z_][A-Za-z0-9_]*))"
)

#: The operations that **destroy** files or directories.  A start
#: command that runs one of them over the round's data is re-creating
#: that data, and a restart that does that takes the ground out from
#: under the VPs that are still running.
_DESTRUCTIVE_RE = re.compile(
    r"(?:^|[;&|]\s*|\b(?:then|do|else)\s+)\s*rm\s+"      # rm
    r"|(?:^|[;&|]\s*|\b(?:then|do|else)\s+)\s*rmdir\s+"   # rmdir
    r"|\bunlink\b"                                       # unlink(1)
    r"|\bshutil\.rmtree\b"                              # shutil.rmtree
    r"|\bos\.(?:remove|unlink)\b"                       # os.remove
    r"|\.unlink\(\)"                                    # Path.unlink()
    r"|\.rmdir\(\)"                                     # Path.rmdir()
    r"|\btruncate\b"                                    # truncate(1)
    r"|\bdd\s+[^\n]*\bof="                              # dd of=...
    # A truncating redirect to a **path**.  The target has to carry a
    # slash, so a comparison like ``if n > 1.5`` — which is ordinary
    # code in a seed program — is not mistaken for a destruction.
    r"|(?:^|[;&|]\s*|\s)\s*>\s*[^\s>&|]*/"
    , re.IGNORECASE
)

#: An ``export NAME=VALUE`` line in a start command.
_EXPORT_RE = re.compile(r"^\s*export\s+([A-Za-z_][A-Za-z0-9_]*)=(.*)$")


def _shell_blocks(script: str) -> List[str]:
    """Split a shell script into the commands it runs, in order.

    The split is at **newlines**, because that is where a shell ends a
    command — and because a command's own ``&&`` / ``||`` chain belongs
    to it: ``rm -rf x || exit 1`` is one command, and cutting the
    ``exit 1`` off it would leave a script that stops before it starts.

    A heredoc body belongs to the command that opened it.  That matters
    here more than anywhere else: the seed of a fixture is very often a
    whole program handed to the interpreter, and a script cut in the
    middle of it does not run at all.
    """
    blocks: List[str] = []
    current: List[str] = []
    pending: List[str] = []
    for line in script.splitlines():
        if pending:
            current.append(line)
            if line.strip() == pending[0]:
                pending.pop(0)
                if not pending:
                    # The heredoc is closed: the command that opened it
                    # and its body are one block, and the next line
                    # starts a new one.
                    blocks.append("\n".join(current))
                    current = []
            continue
        stripped = line.strip()
        if not stripped:
            continue
        current.append(line)
        for match in _HEREDOC_RE.finditer(line):
            terminator = match.group(1) or match.group(2) or match.group(3)
            if terminator:
                pending.append(terminator)
        if not pending:
            blocks.append("\n".join(current))
            current = []
    if current:
        blocks.append("\n".join(current))
    return blocks


def _is_destructive(command: str) -> bool:
    """Does this command destroy files or directories?"""
    return bool(_DESTRUCTIVE_RE.search(command))


def declared_data_paths(start_cmd: str) -> List[str]:
    """The paths a start command says it works with.

    A start command names its data in its own environment: the plans
    directory it serves, the state database it reads.  Those exports
    are the only thing in the script that says "this is the data" —
    the seed that destroys the data is usually a program that computes
    the paths itself, and says nothing about them.

    Only values that look like paths are taken (they carry a
    separator); a bare name (``PYTHONPATH=backend``) is a module path,
    not data.
    """
    paths: List[str] = []
    for line in start_cmd.splitlines():
        match = _EXPORT_RE.match(line)
        if not match:
            continue
        value = match.group(2).strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        value = value.strip()
        if not value or "/" not in value:
            continue
        paths.append(value)
    return paths


def _path_components(raw: str) -> List[str]:
    """The pieces a declared path is made of.

    The ``$(pwd)`` prefix is dropped: it says *where* the path is, not
    *what* it is, and the seed that destroys the data usually spells
    the pieces rather than the whole path.
    """
    text = raw.strip()
    for prefix in ("$(pwd)", "${PWD}", "$PWD"):
        if text.startswith(prefix):
            text = text[len(prefix):]
            break
    return [part for part in text.split("/") if part and part != "."]


def _mentions_data(command: str, data_paths: Sequence[str]) -> bool:
    """Does this command touch one of the paths the start command declared?

    The match is by **component**, not by the whole path: the seed is
    usually a program that computes the path itself, so it spells the
    pieces (``".pdt"``, ``"vp_quota"``, ``"plans"``) rather than the
    path.  Every piece of at least one declared path has to appear in
    the command, so a command that merely mentions one word of it — a
    socket cleanup, a temporary file — is not mistaken for the seed.
    """
    for raw in data_paths:
        parts = _path_components(raw)
        if len(parts) < 2:
            continue
        if all(part in command for part in parts):
            return True
    return False


def render_start_cmd_preserving_data(
    start_cmd: str, data_paths: Sequence[str],
) -> str:
    """Render *start_cmd* without the part that re-creates the data.

    The seed is the command that destroys the data the start command
    declared; this drops it and keeps everything else, in order.

    Two commands are left alone on purpose:

      * the **last** command of the script — that is the one that
        starts the service, and a script whose launcher was removed is
        a script that starts nothing;
      * a command that does not destroy anything, whatever it mentions.

    When nothing is dropped the command comes back unchanged: a start
    command that does not seed anything has nothing to preserve, and
    the only thing this module could do about it is break it.
    """
    blocks = _shell_blocks(start_cmd)
    if len(blocks) < 2:
        return start_cmd
    kept: List[str] = []
    dropped = 0
    for index, block in enumerate(blocks):
        is_last = index == len(blocks) - 1
        if (
            not is_last
            and _is_destructive(block)
            and _mentions_data(block, data_paths)
        ):
            dropped += 1
            continue
        kept.append(block)
    if not dropped:
        return start_cmd
    rendered = "\n".join(kept)
    if start_cmd.endswith("\n") and not rendered.endswith("\n"):
        rendered += "\n"
    return rendered


def _resolve_data_path(raw: str, workdir: Path) -> Path:
    """Where a path a start command names actually is.

    The command's own ``$(pwd)`` is the directory it runs in — the
    work directory, not the process's.
    """
    text = raw.strip()
    for prefix in ("$(pwd)", "${PWD}", "$PWD"):
        if text.startswith(prefix):
            rest = text[len(prefix):].lstrip("/")
            return Path(workdir) / rest if rest else Path(workdir)
    candidate = Path(text)
    if candidate.is_absolute():
        return candidate
    return Path(workdir) / candidate


def resolve_declared_data_path(raw: str, workdir: Path) -> Path:
    """Where a path a start command names actually is.

    The public form of :func:`_resolve_data_path`.  A module outside
    this one — the plan seed — has to be able to ask where a declared
    path is, and it has to ask the *same* question this module answers:
    two readings of ``$(pwd)`` would put the seed in a different
    directory than the service serves, which is the one mistake that
    would leave the plan cards missing without anything failing.
    """
    return _resolve_data_path(raw, workdir)


def _state_db_path(
    data_paths: Sequence[str], workdir: Path,
) -> Optional[Path]:
    """Where the state database the start command names actually is."""
    for raw in data_paths:
        resolved = _resolve_data_path(raw, workdir)
        if resolved.name.endswith(".db"):
            return resolved
    return None


def _state_db_inode(
    data_paths: Sequence[str], workdir: Path,
) -> Optional[int]:
    """The inode of the state database the start command names.

    The inode is the fact that says "this is the same database file" —
    the path alone would not: a seed that re-creates the database
    leaves the same path behind with a different file under it.
    """
    path = _state_db_path(data_paths, workdir)
    if path is None:
        return None
    try:
        return int(path.stat().st_ino)
    except OSError:
        return None


def restart_events_path(plan_dir: Path) -> Path:
    """Where a plan's restart event stream lives."""
    return Path(plan_dir) / ADDRESS_EVENTS_DIRNAME / RESTART_EVENTS_FILENAME


def record_restart_event(plan_dir: Path, payload: Dict[str, Any]) -> bool:
    """Append one restart event to the plan's stream.

    Never raises.  A failed write costs one line on stderr and returns
    ``False`` — a round must not die because its log could not be
    written.
    """
    path = restart_events_path(plan_dir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        with path.open("a", encoding="utf-8") as fp:
            fp.write(line + "\n")
    except (OSError, TypeError, ValueError) as exc:
        logger.warning(
            "[service_manager] could not write restart event %s: %s",
            path, exc,
        )
        return False
    return True


def read_restart_events(plan_dir: Path) -> List[Dict[str, Any]]:
    """Read a plan's restart event stream.

    A line that is not a JSON object is skipped rather than fatal: one
    torn line must not hide the events around it.
    """
    path = restart_events_path(plan_dir)
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return []
    events: List[Dict[str, Any]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(payload, dict):
            events.append(payload)
    return events


def _record_restart_preservation(
    plan_dir: Optional[Path],
    runtime: ServiceRuntime,
    *,
    data_paths: Sequence[str],
    workdir: Path,
    before_inode: Optional[int],
    rendered: str,
) -> bool:
    """Say what the restart kept — or that it kept nothing.

    The event is written **after** the child had its chance to run its
    seed: "the data survived" is only answerable once the seed would
    have run.  A restart whose data did not survive is recorded under
    its own name, because a record that says "preserved" for a restart
    that re-seeded would teach the round to ignore the stream.
    """
    if plan_dir is None:
        return False
    after_inode = _state_db_inode(data_paths, workdir)
    # The inode is the proof, so the record says whether there **was**
    # one to compare: a service that declares no state database has
    # nothing to preserve, and saying "preserved" about it without
    # saying so would read like a verified fact.
    verified = before_inode is not None
    preserved = (not verified) or after_inode == before_inode
    payload = {
        "event": (
            RESTART_PRESERVED_DATA_EVENT if preserved
            else RESTART_RESEEDED_EVENT
        ),
        "plan_dir": str(plan_dir),
        "state_db_inode": after_inode,
        "previous_state_db_inode": before_inode,
        "verified_by_inode": verified,
        "service": runtime.name,
        "port": runtime.port,
        "pid": runtime.pid,
        "start_cmd": rendered,
        "at": datetime.now().isoformat(),
    }
    return record_restart_event(plan_dir, payload)


@dataclass
class _LiveServiceOwner:
    """A live round that is using one service right now.

    ``plan_dir`` is where that round's bookkeeping lives; ``entry`` is
    the ledger row that says the round started the service.
    """

    plan_dir: Path
    entry: Dict[str, Any]


def _runtime_from_ledger_entry(entry: Dict[str, Any]) -> ServiceRuntime:
    """The runtime a ledger row describes.

    A ledger row is the record of a service the round started: the
    process, the address, the command.  Rebuilding the runtime from it
    is what lets a restart act on **the service the round had** rather
    than on a fresh, empty description of a service.
    """
    runtime = ServiceRuntime(
        name=str(entry.get("name") or ""),
        port=int(entry.get("port") or 0),
        declared_port=(
            int(entry["declared_port"])
            if isinstance(entry.get("declared_port"), int) else None
        ),
        start_cmd=str(entry.get("start_cmd") or ""),
        cwd=str(entry.get("cwd") or "."),
        log_path=str(entry.get("log_path") or ""),
        origin=str(entry.get("origin") or "spawned"),
        ready=bool(entry.get("ready")),
        owner_token=str(entry.get("owner_token") or ""),
    )
    if isinstance(entry.get("pid"), int):
        runtime.pid = int(entry["pid"])
    if isinstance(entry.get("pgid"), int):
        runtime.pgid = int(entry["pgid"])
    if isinstance(entry.get("start_epoch"), (int, float)):
        # When the service started.  The stop path's identity gate
        # compares the live process' start time with this one, so the
        # anchor has to travel with the row (2026-11-03, VP-018).
        runtime.start_epoch = float(entry["start_epoch"])
    return runtime


def _live_round_using_service(
    decl: ServiceDeclaration, project_dir: Path,
    plan_dir: Optional[Path],
) -> Optional[_LiveServiceOwner]:
    """The live round that is using this service, if there is one.

    ``None`` when no live round owns it — which is the case for the
    **first** ensure of a round, and the only case in which a full seed
    is allowed.

    The evidence is the plan's **ledger** (which processes this plan
    started) together with the **owner registry** (which of those
    rounds are still running).  A ledger entry whose owner is still
    alive is a service that round is using right now.

    The plan directory of the caller, when it knows one, is searched
    first; otherwise the ledgers of the plans tree are — which is what
    the round's own recovery path needs, because that path does not
    know which plan it is recovering.
    """
    candidates: List[Path] = []
    if plan_dir is not None:
        candidates.append(Path(plan_dir))
    else:
        tree = _plans_tree()
        try:
            candidates.extend(
                sorted(p.parent for p in tree.glob(f"*/{LEDGER_FILENAME}"))
            )
        except OSError:
            candidates = []
    for candidate in candidates:
        ledger = read_ledger(candidate)
        entries = ledger.get("services")
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("name") or "") != decl.name:
                continue
            ports: set = set()
            for key in ("port", "declared_port"):
                value = entry.get(key)
                if isinstance(value, int):
                    ports.add(value)
            if decl.port not in ports:
                continue
            workspace = {
                "project_dir": str(ledger.get("project_dir") or ""),
                "cwd": str(entry.get("cwd") or ""),
            }
            if not _evidence_is_our_workspace(workspace, project_dir):
                continue
            owner = str(entry.get("owner_token") or "")
            if owner and _ledger_owner_is_live(candidate, owner):
                return _LiveServiceOwner(
                    plan_dir=candidate, entry=entry,
                )
    return None


def restart_service_preserving_data(
    runtime: ServiceRuntime,
    plan_dir: Path,
    *,
    decl: Optional[ServiceDeclaration] = None,
    project_dir: Optional[Path] = None,
) -> ServiceRuntime:
    """Bring *runtime*'s service back **without** re-creating its data.

    This is the restart a round does for a service that died after the
    preflight — the service that was ready at 02:21:49 and gone two
    seconds later.  The port comes back either way; what must not come
    back with it is a **rebuilt** dataset.

    The start command is rendered without the part that destroys the
    data it declared (see :func:`render_start_cmd_preserving_data`),
    the child is told which kind of start this is through
    :data:`SKIP_SEED_ENV`, and what the restart kept is written to the
    plan's restart event stream.

    The old process is stopped first **only when it is still there**:
    the common case for a round-internal restart is a service that
    already died, and signalling a pid that has since been recycled
    would hit somebody else's process.

    Never raises: a restart that fails is a failed service, and the
    caller decides what to do about it.
    """
    if decl is None:
        decl = ServiceDeclaration(
            name=runtime.name, port=runtime.port,
            start_cmd=runtime.start_cmd, cwd=runtime.cwd,
            log_path=runtime.log_path,
        )
    if project_dir is None:
        recorded = _ledger_project_dir(plan_dir)
        project_dir = Path(recorded) if recorded else Path(runtime.cwd)
    project_dir = Path(project_dir)
    # The old process first: the port has to be free before the new one
    # can take it.  Only when it is *our* process that still holds it.
    if runtime.pid:
        try:
            probe = probe_port(decl.port)
        except Exception:  # noqa: BLE001 - a failed probe is not a verdict
            probe = None
        holders = set(probe.pids or []) if probe is not None else set()
        if probe is not None and probe.listening and runtime.pid in holders:
            stop_service(
                runtime, decl,
                caller="service_manager.restart_service_preserving_data",
                reason=(
                    "the service is being restarted without re-creating "
                    "the data the round is using"
                ),
                plan_dir=plan_dir,
            )
    return start_service(
        decl, project_dir,
        preserve_data=True, plan_dir=Path(plan_dir),
    )


def _data_plane_detail(evidence: Optional[DataPlaneEvidence]) -> str:
    """One line about the data plane, for a service that did not come up.

    A service that answered and served nothing is a different failure
    from a service that never answered, and the operator has to be able
    to tell them apart without opening the log.

    Only an instance that **answered** about its data plane gets a line
    here.  One that could not be reached at all has nothing to say, and
    its absence of an answer is not the reason the service failed.
    """
    if evidence is None or evidence.verdict in (
        DATA_PLANE_PROVED, DATA_PLANE_ABSENT, DATA_PLANE_UNREACHABLE,
    ):
        return ""
    return (
        f"; the data plane was not proved ({evidence.verdict}: "
        f"{evidence.error or 'no plan_routing rows'})"
    )


def _tail(path: Path, lines: int) -> str:
    try:
        content = Path(path).read_text(errors="replace").splitlines()
    except OSError:
        return ""
    return " | ".join(content[-lines:])


def _head_lines(path: Path, limit: int) -> List[str]:
    """The first *limit* lines of *path* (``[]`` when it cannot be read).

    Stops at *limit* instead of reading the whole file: this runs on
    the failure path, where the log may have grown enormous while the
    service was failing.
    """
    lines: List[str] = []
    try:
        with open(path, "r", errors="replace") as fp:
            for line in fp:
                if len(lines) >= limit:
                    break
                lines.append(line.rstrip("\r\n"))
    except OSError:
        return []
    return lines


def _first_error_excerpt(
    lines: list[str], context: int = 5,
) -> Optional[tuple[int, str]]:
    """The first error line in *lines*, together with the lines before it.

    Returns ``(line_number, excerpt)``. ``line_number`` is 1-based —
    the number an operator sees when they open the log — and
    ``excerpt`` is the error line plus up to *context* lines that
    precede it, joined the way the tail is joined.

    ``None`` when no line carries an error marker.
    """
    for index, line in enumerate(lines):
        if not any(marker in line for marker in _ERROR_MARKERS):
            continue
        start = max(0, index - context)
        excerpt = " | ".join(lines[start:index + 1])
        return index + 1, excerpt
    return None


def _truncate(text: str, max_chars: int) -> str:
    """Cap *text* at *max_chars*, saying how much was dropped."""
    if len(text) <= max_chars:
        return text
    keep = max(0, max_chars - 40)
    dropped = len(text) - keep
    marker = f"…[truncated {dropped} chars]"
    # The marker's own length depends on the number it reports, so
    # shrink the kept part until the two fit together.
    while keep > 0 and len(marker) > max_chars - keep:
        keep -= 1
        dropped = len(text) - keep
        marker = f"…[truncated {dropped} chars]"
    if len(marker) > max_chars:
        return text[:max_chars]
    return text[:keep] + marker


def _diagnosable_log(
    path: Path, tail_lines: int = 15, max_chars: int = _MAX_EXCERPT_CHARS,
) -> str:
    """Render a service log as something an operator can act on.

    The tail alone is not enough. A service that dies during startup
    often writes its traceback early and then floods the log with
    interpreter-shutdown noise, so the last fifteen lines show the
    noise and hide the cause — which is how the real failure (an
    ``OSError`` nine lines in) went unreported.

    So the excerpt leads with the first error line and the five lines
    before it, and keeps the tail after it. When the first error is
    already inside the tail window the tail carries it, and the error
    is not said twice.

    The result is capped at *max_chars*; whatever was dropped is
    reported as ``…[truncated N chars]``. A missing or empty log
    gives ``"(empty)"``; the *caller* is the one that says what an
    empty log means.
    """
    head = _head_lines(path, _MAX_ERROR_SCAN_LINES)
    tail = _tail(path, tail_lines)
    if not tail and not any(line.strip() for line in head):
        return "(empty)"

    parts: List[str] = []
    found = _first_error_excerpt(head, _ERROR_CONTEXT_LINES)
    if found is not None:
        line_number, excerpt = found
        error_line = head[line_number - 1].strip()
        # The tail already carries the error — don't say it twice.
        if not error_line or error_line not in tail:
            parts.append(f"first error at line {line_number}: {excerpt}")
    parts.append(f"log tail: {tail or '(empty)'}")
    return _truncate(" | ".join(parts), max_chars)

def _fd_count(pid: int) -> Optional[int]:
    """How many descriptors *pid* holds open, or ``None``.

    ``None`` means "not measurable here", not "zero": ``lsof`` may not
    be installed, may not be permitted to look at that process, or may
    have failed. A caller that turned that into ``0`` would report a
    descriptor exhaustion that was never observed.

    The count is the number of **numbered** descriptors. ``lsof`` also
    reports the current working directory, the executable and the root
    as ``fcwd`` / ``ftxt`` / ``frtd``, which are not descriptors and
    would inflate the count by three.
    """
    result = _run_probe(
        [_LSOF_BIN, "-p", str(pid), "-Fn"],
        timeout=_FD_COUNT_TIMEOUT_SECONDS,
    )
    if result is None:
        # ``lsof`` may be missing, the process may be gone, the call
        # may have been refused.  None of that may break the failure
        # path this probe is there to explain.
        logger.debug(
            "[service_manager] fd count for %s could not be run", pid,
        )
        return None
    returncode, stdout, _stderr = result
    if returncode != 0:
        return None
    count = 0
    for line in stdout.splitlines():
        field = line.strip()
        if field.startswith("f") and field[1:].isdigit():
            count += 1
    return count or None

#: The lines a service prints as it comes up, and what each of them says
#: about the step the service had reached.  The **last** one in the log
#: is the step it was on when it stopped: a service that printed none of
#: them never got past importing its application, and one that printed
#: the last of them has finished starting -- which is a different
#: problem with a different fix.
#:
#: The first entry is the line the backend prints *before* it imports
#: the application (see ``BOOT_TRACE_ENV``).  It is the phase for the
#: slowest part of the boot, and it is a fact rather than a deduction:
#: the child said it was importing and then said nothing else.
_STARTUP_PHASES = (
    (
        "[backend server] importing the application",
        "it was still importing the application",
    ),
    ("Starting uvicorn", "it was starting the server"),
    ("Started server process", "it was starting the server"),
    (
        "Waiting for application startup.",
        "it was inside the startup (the lifespan)",
    ),
    (
        "Application startup complete.",
        "it had finished starting but never answered on the port",
    ),
)


def _startup_phase(path: Path) -> str:
    """Which step of its start-up a service was on when it stopped.

    The answer comes from the service's own log: the lines it prints as
    it comes up say how far it got.  A service that got into its
    startup and stopped there is a different problem from one that
    finished starting and then went quiet, and the reader of the
    failure line is the one who has to tell them apart.

    **Empty** when the log does not say: a service that prints none of
    these lines has told us nothing about the step it was on, and a
    guess would be worse than the silence.  (A log with no lines at all
    is the one case where the step *is* known -- it never reached its
    first line -- and the caller words that one itself.)
    """
    text = _tail(path, _STARTUP_PHASE_TAIL_LINES)
    phase = ""
    for marker, description in _STARTUP_PHASES:
        if marker in text:
            phase = description
    return phase


def _child_state_part(
    pid: int, rc: Optional[int], elapsed_seconds: Optional[float] = None,
) -> str:
    """What the child was doing when the readiness budget ran out.

    "It was still importing the application" used to be the whole
    answer, and it is a guess: a child that is stuck has not reached
    its first line either, and the two need different fixes.  So the
    sentence carries measurements instead -- the CPU the child has
    used, and the wall time it has had.

    Both are needed.  The CPU seconds alone do not say whether the
    child was working: on this host the ``lark_oapi`` import costs
    **35.5s of wall time and 2.3s of CPU**, because it is reading
    thousands of files rather than computing.  A child that spends its
    wall time waiting is a different problem from a child that spends
    it computing, and the reader of the line has to be able to tell
    them apart.
    """
    if rc is not None:
        return f"the child had already exited (rc={rc})"
    cpu = _child_cpu_seconds(pid)
    if cpu is None:
        return (
            "the child was still running and its CPU time could not be "
            "measured, so whether it was working or waiting is not told "
            "here"
        )
    if elapsed_seconds is None:
        return (
            f"the child was still running and had used {cpu:.1f}s of CPU"
        )
    verdict = (
        "computing rather than waiting"
        if cpu >= elapsed_seconds * 0.5
        else "waiting rather than computing"
    )
    return (
        f"the child was still running and had used {cpu:.1f}s of CPU in "
        f"{elapsed_seconds:.1f}s of wall time, so it was {verdict}"
    )

def _exit_signal_phrase(rc: Optional[int]) -> str:
    """The signal that ended the process, in words — or nothing.

    ``rc=-15`` is "killed by SIGTERM"; a shell that reports the death
    the way shells report it (``143``) means the same thing, and
    :func:`exit_signal_of` reads both conventions (2026-11-03, VP-018,
    L3).  The name is what an operator can act on: a number has to be
    looked up, and the lookup is the step that gets skipped.
    """
    number = exit_signal_of(rc)
    if number is None:
        return ""
    try:
        name = signal.Signals(number).name
    except (ValueError, AttributeError, TypeError):
        name = f"SIG{number}"
    return f" (killed by {name})"


def _failure_detail(
    *,
    pid: int,
    pgid: Optional[int],
    fds: Optional[int],
    timeout_seconds: int,
    rc: Optional[int],
    log_file: Path,
    elapsed_seconds: Optional[float] = None,
    waited_seconds: Optional[float] = None,
    answered: bool = False,
) -> str:
    """The one-line diagnosis of a service that did not come up.

    The shape is fixed, because the reader of this line is a human
    with the log open in another window::

        started (pid 24057, pgid 24057, fds 37) died before it was
        ready after 1.9s; rc=-15 (killed by SIGTERM); first error at
        line 9: ...; log tail: ...

    *pid* / *pgid* say which process to look at; *fds* says how many
    descriptors it held when it failed, and is **omitted** when the
    count could not be taken; *rc* is the exit code when the child has
    already exited and ``None`` while it is still running, with the
    signal named when the exit was one.

    The seconds are the ones **actually waited** (2026-11-03, VP-018,
    L3).  The declared budget was what the round hoped for, and a line
    that reports it says "it was still starting" about a process that
    died in the first two seconds — which is how a seven-times-killed
    service was reported as "not ready after 30s".  When no
    measurement is available (the readiness question was answered by
    something other than this module's own wait) the declared budget
    is what is printed, because it is the only number there is.

    "It died", "it never came up" and "it answered and then died" are
    three different failures, and they get three different sentences:
    the last one is not "it never came up" even though both end in a
    service that is not serving.

    "It answered and then died" is said only when the answer came from
    **our own child** -- the instance on the port published our child's
    process group.  A stranger on the port answers the readiness probe
    too, and a line that says "reported ready" about a service that
    never reported anything names a readiness our service never had.
    So the second sentence is the one a stranger gets: the service was
    **not ready** and it died, and every one of those sentences says
    "not ready" -- the one promise this line makes to the reader who
    reads it as "the service is up".

    The log half is :func:`_diagnosable_log` and not a second copy of
    it: the first error line, the five lines before it, then the tail,
    capped at ``_MAX_EXCERPT_CHARS``. Two implementations of "where did
    it first go wrong" would drift apart, and the one that drifted
    would be whichever the reader did not have open.

    An **empty** log is spelled out, because an empty log is a fact
    about where the child died and not a formatting accident: the
    service wrote no output at all, so it never reached its first
    line.  The wording goes *before* the log half, so the log half
    stays the last thing on the line.

    An empty log also says whether the child was **busy or blocked**,
    because the step it stopped on does not tell the reader that: a
    child still importing and a child stuck on something look the same
    from the outside.  The measurement is in
    :func:`_child_state_part`.

    The **step** the child stopped on is spelled out too, because
    "not ready" does not say where the child was: a child that never
    got past its import, one that stopped inside the lifespan and one
    that finished starting and then went quiet are three different
    problems, and the reader of this line is the one who has to tell
    them apart.
    """
    fd_part = f", fds {fds}" if fds is not None else ""
    phase = _startup_phase(log_file)
    if phase:
        # The phase sentence is paid for out of the excerpt's own
        # budget: the whole line stays inside the cap, so a service
        # that flooded its log still produces a line of the same
        # length.
        log_part = _diagnosable_log(
            log_file,
            tail_lines=15,
            max_chars=_MAX_EXCERPT_CHARS - len(phase) - 2,
        )
        log_part = f"{phase}; {log_part}"
    else:
        log_part = _diagnosable_log(log_file, tail_lines=15)
        if log_part == "(empty)":
            log_part = (
                "the service wrote no output at all, so it never reached "
                "its first line and never got past importing the "
                f"application; {_child_state_part(pid, rc, elapsed_seconds)}"
                "; (empty)"
            )
    if waited_seconds is None:
        # Nothing measured the wait: the only number there is the
        # declared one, and the line keeps the shape it always had.
        return (
            f"started (pid {pid}, pgid {pgid}{fd_part}) but not ready after "
            f"{timeout_seconds}s; rc={rc}; "
            f"{log_part}"
        )

    if answered:
        headline = "reported ready and then died"
    elif rc is not None:
        headline = "was not ready and died"
    else:
        headline = "but not ready"
    return (
        f"started (pid {pid}, pgid {pgid}{fd_part}) {headline} after "
        f"{waited_seconds:.1f}s; rc={rc}{_exit_signal_phrase(rc)}; "
        f"{log_part}"
    )




# ---------------------------------------------------------------------------
# Ownership of the process that holds a declared port (2026-10-25)
# ---------------------------------------------------------------------------
#
# Rule 3 of the module docstring: a leftover of our own is ours to stop.
# "Our own" is not a guess — it is answered by evidence, in this order:
#
#   * the **ledger** of a plan in this workspace says we started that
#     exact pid on that exact port;
#   * failing that, the holder runs *our* program out of *our* workspace.
#
# A ledger that names the holder but belongs to another workspace is a
# positive statement that the holder is *not* ours, so the workspace
# fallback does not apply to it.  And a service a **live** round still
# owns is in use, not a leftover — that round may have VPs running
# against it right now.


def _ledger_recorded_listener(
    entry: Dict[str, Any], live_pids: Set[int],
) -> Optional[int]:
    """The listener the ledger's **own** record points at.

    The ledger records the process it spawned, and the port is often
    held by a **descendant** of it: a declaration's ``start_cmd`` is a
    shell line, and the process it starts carries only the program.
    The reap path has always answered that shape (see the group proof
    in :func:`reap_services`); the ensure path asked for the recorded
    pid to be the holder, exactly, and when it was not the answer was
    "not ours" — so the round got out of the way of its own leftover.

    Two proofs, both of them the ledger's own words:

    * the **data plane** the ledger recorded for this service names the
      process that answered on this port, and that is the process
      holding it now;
    * the **process group** the ledger recorded is the group the
      listener is in — a child inherits the group its parent created.

    A command line that "looks like ours" is **not** one of these and
    is not accepted: a process that merely resembles ours is somebody
    else's, and the caller has a weaker shape for that question.
    """
    data_plane = entry.get("data_plane")
    if isinstance(data_plane, dict):
        try:
            recorded_pid = int(data_plane.get("pid"))
        except (TypeError, ValueError):
            recorded_pid = None
        if (
            recorded_pid is not None
            and recorded_pid in live_pids
            and str(data_plane.get("verdict") or "") == DATA_PLANE_PROVED
        ):
            return recorded_pid
    try:
        pgid = int(entry.get("pgid"))
    except (TypeError, ValueError):
        pgid = None
    if pgid is not None and pgid > 1:
        for candidate in sorted(live_pids):
            if _process_group_of(candidate) == pgid:
                return candidate
    return None


def _ledger_holder_evidence(
    plan_dir: Path, decl: ServiceDeclaration, probe: PortProbe,
) -> Optional[Dict[str, Any]]:
    """What a plan's ledger says about the holder of the declared port."""
    ledger = read_ledger(plan_dir)
    entries = ledger.get("services")
    if not isinstance(entries, list):
        return None
    live_pids = {int(p) for p in (probe.pids or []) if isinstance(p, int)}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        ports: set = set()
        for key in ("port", "declared_port"):
            try:
                ports.add(int(entry.get(key)))
            except (TypeError, ValueError):
                continue
        if decl.port not in ports:
            continue
        try:
            pid = int(entry.get("pid"))
        except (TypeError, ValueError):
            continue
        start_epoch: Any = entry.get("start_epoch")
        if pid not in live_pids:
            # The holder is not the process the ledger recorded.  The
            # entry is asked again, on the ledger's own record of who
            # that is (2026-11-20).
            listener = _ledger_recorded_listener(entry, live_pids)
            if listener is None:
                continue
            pid = listener
            # The anchor has to belong to the process that is going to
            # be signalled: the ledger never recorded *this* pid, so the
            # start time is the one measured now, off the live process.
            # The stop path's identity gate compares the two, and a
            # pid it cannot place is refused (2026-11-03, VP-018).
            start_epoch = _process_start_epoch(listener)
            if start_epoch is None:
                # The port-wide reading is the fallback: it is the
                # earliest start among the listeners, so it belongs to
                # the listener only when there is one.
                start_epoch = probe.process_start_epoch
        else:
            if _pid_reused(entry):
                # The number was recycled: the process the ledger recorded is
                # gone and somebody else holds the port now.
                continue
        return {
            "source": "ledger",
            "plan_dir": str(plan_dir),
            # The plan the record belongs to.  The ledger lives in the
            # plan's own directory, so the directory says whose service
            # it is — and it has to say it, because the ownership rules
            # below cannot tell two plans apart without it.  The
            # unified ledger's service view names no plan of its own,
            # and an unattributed record is a record anybody may claim:
            # that is how another plan's live service was taken for our
            # own leftover, stopped, and its port taken back.
            "plan_id": str(ledger.get("plan_id") or Path(plan_dir).name),
            "project_dir": str(ledger.get("project_dir") or ""),
            "pid": pid,
            "pgid": entry.get("pgid"),
            # When the service started (2026-11-03, VP-018).  The stop
            # path's identity gate compares the live process' start
            # time with this one; without it the gate has nothing to
            # compare against and cannot refuse a recycled pid.
            "start_epoch": start_epoch,
            "cwd": str(entry.get("cwd") or ""),
            "start_cmd": str(entry.get("start_cmd") or ""),
            "owner_token": str(entry.get("owner_token") or ""),
        }
    return None


def _ledger_owner_is_live(plan_dir: Path, owner_token: str) -> bool:
    """Whether the round that started the holder is still running."""
    if not owner_token:
        return False
    try:
        return owner_token in set(live_service_owners(plan_dir))
    except Exception:  # noqa: BLE001 - a damaged registry is not a verdict
        return False


def _evidence_is_our_workspace(
    evidence: Dict[str, Any], project_dir: Path,
) -> bool:
    """Whether the evidence ties the holder to this workspace."""
    recorded = str(evidence.get("project_dir") or "")
    if recorded:
        try:
            if Path(recorded).resolve() != Path(project_dir).resolve():
                return False
        except OSError:
            return False
    cwd = str(evidence.get("cwd") or "")
    if cwd:
        cwd_path = Path(cwd)
        if not cwd_path.is_absolute():
            # The ledger records the service's cwd the way the
            # declaration spells it — relative to the project.
            cwd_path = Path(project_dir) / cwd_path
        if not _path_within(str(cwd_path), project_dir):
            return False
    return True


def _led_process_group(pid: int) -> Optional[int]:
    """The group *pid* **leads**, or ``None`` when it leads none.

    A process that is a member of a group it does not lead has no group
    of its own to signal: the group belongs to whoever leads it, and a
    group signal reaches **every** member of it (2026-11-20).
    """
    group = _process_group_of(pid)
    if group is None or group != pid:
        return None
    return group


def _workspace_evidence(
    decl: ServiceDeclaration, project_dir: Path, probe: PortProbe,
) -> Optional[Dict[str, Any]]:
    """The holder runs our own program out of our own workspace.

    That is the shape of a leftover: the same program, started where we
    start ours, holding a port we declared.  It is weaker evidence than
    the ledger — no pid was recorded — so it is only used where the
    alternative is relocating the round away from the port it declared.

    The evidence still has to be **actionable** (2026-11-20).  Two more
    readings make it so, and both are measured off the process that was
    recognised rather than read out of somebody else's record:

    * the **anchor** — when the holder started.  The stop path compares
      the live process' start time with the recorded one, and a runtime
      without an anchor cannot place a live pid in time: the signal is
      refused, and the port stays held by the very leftover the reclaim
      was called for (2026-11-03, VP-018, L2).
    * the **group** — and only when the holder **leads** it.  A group
      the holder merely sits in belongs to somebody else.
    """
    if not matches_service_program(decl, probe):
        return None
    pid: Optional[int] = None
    for candidate in (probe.pids or []):
        if isinstance(candidate, int):
            pid = candidate
            break
    if pid is None:
        return None
    cwd = _process_cwd(pid)
    if not cwd or not _path_within(cwd, project_dir):
        return None
    return {
        "source": "workspace",
        "pid": pid,
        # The group the holder leads, or ``None`` when it leads none:
        # the group is signalled only when the holder is its leader, so
        # a stop can never reach a group this process does not own.
        "pgid": _led_process_group(pid),
        # The anchor: when the holder started, measured now, off the
        # process the probe named.  Without it the stop path has
        # nothing to compare the live process against and refuses the
        # pid (2026-11-03, VP-018, L2).
        "start_epoch": probe.process_start_epoch,
        "cwd": cwd,
        "project_dir": str(project_dir),
        "plan_id": "",
        "start_cmd": "",
        "owner_token": "",
    }


def _holder_is_pinned(
    plan_dir: Path, evidence: Dict[str, Any], decl: ServiceDeclaration,
) -> bool:
    """Whether a live round has pinned the holder of the declared port.

    The reclaim stops our own leftover to take the declared port back.
    A holder a live round is *using* is not a leftover — stopping it is
    how a running round loses its api server between two VPs (2026-10-25).

    The owner token cannot always tell: on 2026-10-24 the plan's api
    service was recorded with an empty token, so the ledger said "nobody
    claims this" and the round that was using it was invisible.  The
    pin names the process, so it is asked as well.
    """
    pid = evidence.get("pid")
    for pin in live_round_pins(plan_dir):
        if not _pin_is_in_use(pin, plan_dir):
            continue
        if pid and _pin_matches_process(pin, pid):
            return True
        pin_port = pin.get("port")
        if pin_port is not None:
            try:
                if int(pin_port) == int(decl.port):
                    return True
            except (TypeError, ValueError):
                continue
    return False


def _live_pin_holding(
    evidence: Dict[str, Any],
    decl: ServiceDeclaration,
    plan_dir: Optional[Path] = None,
) -> Optional[str]:
    """Which plan's live pin holds the holder of the declared port.

    :func:`_holder_is_pinned` asks **one** plan's pin file.  The
    reclaim needs the wider question: a round of **any** plan may be
    using the port right now, not only a round of this plan — the pin
    is how a running round says "this service is mine" (2026-10-25).
    So the plans tree is asked as well.

    The answer is the directory whose pin holds the holder, or ``None``
    when no live round has pinned it.  A pin file that cannot be read
    is **not** a verdict: it reads as "no pins", so a corrupt file can
    never keep a service alive for good.
    """
    candidates: List[Path] = []
    if plan_dir is not None:
        candidates.append(Path(plan_dir))
    try:
        tree = _plans_tree()
        children = sorted(tree.iterdir())
    except Exception:  # noqa: BLE001 - a damaged tree is not a verdict
        children = []
    for child in children:
        try:
            if (child / ROUND_PINS_FILENAME).is_file():
                candidates.append(child)
        except OSError:
            continue
    seen: Set[str] = set()
    for candidate in candidates:
        key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        try:
            if _holder_is_pinned(candidate, evidence, decl):
                return key
        except Exception:  # noqa: BLE001 - a damaged book is not a verdict
            continue
    return None


def _holder_evidence(
    decl: ServiceDeclaration,
    project_dir: Path,
    probe: PortProbe,
    *,
    plan_dir: Optional[Path] = None,
    plan_id: str = "",
) -> Optional[Dict[str, Any]]:
    """Evidence that the holder of the declared port is ours — or ``None``.

    ``None`` means the holder is somebody else's, and the caller
    relocates around it exactly as it did before this rule existed.
    """
    candidates: List[Path] = []
    if plan_dir is not None:
        candidates.append(Path(plan_dir))
    else:
        tree = _plans_tree()
        try:
            candidates.extend(
                sorted(p.parent for p in tree.glob(f"*/{LEDGER_FILENAME}"))
            )
        except OSError:
            candidates = []
    ours: Optional[Dict[str, Any]] = None
    foreign = False
    #: The records that name a process a **live** round owns, keyed by
    #: the pid they name.  They are not leftovers, but they do not
    #: answer the question either — see the loop below.
    in_use: Dict[int, Dict[str, Any]] = {}
    for candidate in candidates:
        evidence = _ledger_holder_evidence(candidate, decl, probe)
        if evidence is None:
            continue
        if _ledger_owner_is_live(candidate, evidence["owner_token"]):
            # A round that is running right now owns that service — any
            # plan's round.  It is **in use**, not a leftover, and this
            # verdict outranks the weaker shape below: a running round's
            # service is never this round's to take, however much it
            # looks like our own leftover.
            #
            # The search does not end here (2026-11-02).  It used to,
            # and the cost was that another plan's live service could
            # hide the record of *this* round's own leftover: the round
            # lost the port it had declared and had to relocate.  The
            # record is remembered instead, and weighed against the
            # record the search ends up with.
            in_use[int(evidence.get("pid") or 0)] = evidence
            continue
        if _holder_is_pinned(candidate, evidence, decl):
            # Same verdict, a stronger witness (2026-10-25): a live
            # round has **pinned** that process.  The pin names the
            # process itself, so it holds even where the owner token
            # was empty — which is what the 2026-10-24 sweep walked
            # straight into.
            in_use[int(evidence.get("pid") or 0)] = evidence
            continue
        if not _evidence_is_our_workspace(evidence, project_dir):
            # Another workspace's process: a positive "not ours".  It
            # outranks the fallback too — we do not touch what we
            # cannot claim.
            foreign = True
            continue
        if plan_id and evidence["plan_id"] and evidence["plan_id"] != plan_id:
            # Not this plan's ledger — it cannot speak for this plan.
            # It does speak for the workspace, though, so the search
            # continues.
            continue
        if ours is None:
            ours = evidence
    if foreign:
        return None
    if ours is not None:
        if int(ours.get("pid") or 0) in in_use:
            # The very process our own ledger names is owned by a live
            # round: it is in use, not a leftover.  That verdict still
            # outranks the rest — but only for *this* process.
            return None
        return ours
    if in_use:
        return None
    return _workspace_evidence(decl, project_dir, probe)


# ---------------------------------------------------------------------------
# Finding this plan's own instances (2026-11-13)
# ---------------------------------------------------------------------------
#
# Rule 3 asks "is the holder of the **declared** port a leftover of
# ours?", and it answers that question at the declared port only
# (:func:`_ledger_holder_evidence`).  After a relocation that is the
# wrong question: the round that had to move its service to a free port
# left its own instance behind on that free port, and the declared port
# says nothing about it.  The leftover keeps the plan's instance lock,
# and every later attempt to start a service is refused with rc=3 — the
# 2026-11-13 incident.
#
# :func:`own_service_instances` answers the *finding* question — this
# plan's own live instances, on whatever port they sit.  It makes no
# placement decision: adopting an instance, reaping a dead one and
# relocating around a stranger are the caller's business.


def _own_int(value: Any) -> Optional[int]:
    """The integer a bookkeeping field names, or ``None``.

    The books are written by another process and are read during an
    incident, so every field is coerced rather than trusted.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if float(value).is_integer() else None
    if isinstance(value, str):
        try:
            return int(value.strip())
        except (TypeError, ValueError):
            return None
    return None


def _own_live_epoch(pid: int) -> Optional[float]:
    """When the live process started, or ``None`` when it is gone.

    ``None`` is the answer to "is this process still there?", and it is
    the answer this module already gives everywhere else: a number
    nobody holds is not evidence of anything.
    """
    try:
        epoch = _process_start_epoch(pid)
    except Exception:  # noqa: BLE001 - a probe is best-effort
        return None
    try:
        return None if epoch is None else float(epoch)
    except (TypeError, ValueError):
        return None


def _own_recorded_epoch(
    raw: Dict[str, Any], source: str,
) -> Optional[float]:
    """The start time the book recorded for a process.

    A pin records it as ``pid@epoch``; a ledger row records it as
    ``start_epoch``.  ``None`` when the book recorded none — the
    comparison against the live process then has nothing to compare,
    and no recycled pid to rule out either.
    """
    if source == "pin":
        boot_id = str(raw.get("boot_id") or "")
        if "@" not in boot_id:
            return None
        try:
            return float(boot_id.split("@", 1)[1])
        except (TypeError, ValueError):
            return None
    value = raw.get("start_epoch")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _own_owner_token(raw: Dict[str, Any], source: str) -> str:
    """The round that owns the instance, as the books record it.

    A pin names the round in ``round_token`` — the very value the
    ledger writes as ``owner_token``, because a round pins the
    services it owns under that token.  A ledger row names it
    outright.
    """
    key = "round_token" if source == "pin" else "owner_token"
    return str(raw.get(key) or "")


def _own_cmdline(
    record: Any, raw: Dict[str, Any], sibling: Optional[Dict[str, Any]],
) -> str:
    """The command line that speaks for a process.

    The live process' own command line is the strongest witness: it is
    what the process is running *right now*.  The command the ledger
    recorded is the fallback — the retired whole-file ledger of an
    older plan carries the command we ran and no process records at
    all, and that command is still a witness.
    """
    if record is not None:
        parts = getattr(record, "cmdline", ()) or ()
        text = " ".join(str(part) for part in parts).strip()
        if text:
            return text
    for book in (raw, sibling):
        if not isinstance(book, dict):
            continue
        text = str(book.get("start_cmd") or "").strip()
        if text:
            return text
    return ""


#: The trailing digits of an identity token are a version, not an identity.
_VERSION_SUFFIX_RE = re.compile(r"\d+$")


def _own_token_present(token: str, haystack: str) -> bool:
    """Whether the command line carries this identity token.

    A version suffix is not part of the identity.  The declaration says
    ``python3`` and the process that runs it is homebrew's ``Python``
    — that is the real instance of 2026-11-13 — so ``python3`` is not a
    substring of its command line.  The stem is what names the
    program; the version is which build of it happens to be installed.
    """
    if not token:
        return False
    if token.lower() in haystack:
        return True
    stem = _VERSION_SUFFIX_RE.sub("", token)
    return bool(stem) and stem != token and stem.lower() in haystack


def _own_runs_our_program(
    decl: ServiceDeclaration, port: int, witness: str,
) -> bool:
    """Whether the command line is our program, on that port.

    The tokens are the identity of the **program** — the last segment of
    the declaration's command — because the setup the shell ran is not
    carried by the process it started.  The declaration is rendered for
    the port the instance actually holds, so a relocated instance is
    compared against the command it was really started with.
    """
    tokens = program_tokens(render_declaration(decl, port).start_cmd)
    if not tokens:
        # Nothing to compare: better to say nothing than to call a
        # stranger ours.
        return False
    haystack = witness.lower()
    if not haystack:
        return False
    return all(_own_token_present(token, haystack) for token in tokens)


def _own_live_records(plan_dir: Path) -> Dict[int, Any]:
    """The live process records of the plan, by pid."""
    try:
        records = process_ledger.live_records(plan_dir) or {}
    except Exception:  # noqa: BLE001 - a damaged ledger is not a verdict
        return {}
    out: Dict[int, Any] = {}
    for pid, record in dict(records).items():
        number = _own_int(pid)
        if number is not None and number > 0:
            out[number] = record
    return out


def _own_ledger_entries(plan_dir: Path) -> List[Dict[str, Any]]:
    """The service rows of the plan's ledger."""
    try:
        ledger = read_ledger(plan_dir)
    except Exception:  # noqa: BLE001 - a damaged ledger is not a verdict
        return []
    entries = ledger.get("services") if isinstance(ledger, dict) else None
    if not isinstance(entries, list):
        return []
    return [entry for entry in entries if isinstance(entry, dict)]


def _own_pins(plan_dir: Path) -> List[Dict[str, Any]]:
    """The pins of the plan's live rounds."""
    try:
        pins = live_round_pins(plan_dir) or []
    except Exception:  # noqa: BLE001 - a damaged pin file is not a verdict
        return []
    return [pin for pin in pins if isinstance(pin, dict)]


def _own_instance(
    raw: Dict[str, Any],
    *,
    source: str,
    decl: ServiceDeclaration,
    declared_port: int,
    records: Dict[int, Any],
    siblings: Dict[int, Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """The instance a bookkeeping record describes — or ``None``.

    ``None`` means the record does not describe one of our live
    instances, and the caller never hears about it.
    """
    name = str(raw.get("name") or "")
    declared = _own_int(raw.get("declared_port"))
    if declared is None:
        declared = _own_int(raw.get("port"))
    if name != decl.name and declared != declared_port:
        # Not about this service at all: another service of the plan, or
        # a record of something else entirely.
        return None
    pid = _own_int(raw.get("pid"))
    if pid is None or pid <= 0:
        return None
    port = _own_int(raw.get("port"))
    if port is None or port <= 0:
        # An instance we cannot address is of no use to the caller.
        return None

    live_epoch = _own_live_epoch(pid)
    if live_epoch is None:
        # The process is gone.  A record of a process that is not there
        # names nothing.
        return None

    recorded_epoch = _own_recorded_epoch(raw, source)
    if recorded_epoch is not None and abs(
        live_epoch - recorded_epoch
    ) > CREATE_TIME_TOLERANCE:
        # The number was recycled: whoever holds it now is somebody
        # else, and our record says nothing about them.
        return None

    cmdline = _own_cmdline(records.get(pid), raw, siblings.get(pid))
    if not cmdline:
        # No witness at all: nothing says this process is ours.
        return None
    if not _own_runs_our_program(decl, port, cmdline):
        # Our program is what makes it ours — the same program, run on
        # the port this instance actually holds.  A stranger that
        # happens to sit there is not ours, whatever the books say.
        return None

    return {
        "name": name or decl.name,
        "pid": pid,
        "port": port,
        "declared_port": (
            declared if declared is not None else declared_port
        ),
        "source": source,
        "start_epoch": (
            recorded_epoch if recorded_epoch is not None else live_epoch
        ),
        "owner_token": _own_owner_token(raw, source),
    }


def own_service_instances(
    plan_dir: Optional[Path],
    decl: ServiceDeclaration,
    project_dir: Path,
    *,
    plan_id: str = "",
) -> List[Dict[str, Any]]:
    """This plan's own **live** service instances, on whatever port they sit.

    Two books of the plan are read: the **pins** of its live rounds and
    its **ledger**.  Both name the processes this plan started, and both
    name the port each of them actually holds — which is not necessarily
    the declared one, because a round that had to relocate moved it.

    A record describes one of our instances when all of the following
    hold:

    * it is about **this** service — its name is the declaration's name,
      or its declared port is the declaration's port;
    * the process it names is **alive** — a record of a process that is
      gone names nothing;
    * it is still **the same process** — the start time the book
      recorded agrees with the live one, so a recycled pid is never
      mistaken for our instance;
    * it runs **our program** — the command line matches the
      declaration as it would be run on that port
      (:func:`render_declaration`).  This is what keeps a stranger out
      of the answer.

    Every answer carries ``name``, ``pid``, ``port``, ``declared_port``,
    ``source`` (``"pin"`` or ``"ledger"``), ``start_epoch`` and
    ``owner_token``.

    Never raises: a book that cannot be read costs the records it
    holds, not the caller's round.  A ``plan_dir`` of ``None`` — a plan
    that does not know its own directory — answers ``[]``.

    ``project_dir`` is part of the signature the callers use, but the
    identity gate here is the **program** a process runs and not the
    directory it runs in: an instance this plan started is ours
    wherever it was started, and whether it may be adopted, reaped or
    worked around is a placement decision this function does not make.
    """
    if plan_dir is None:
        return []
    plan_dir = Path(plan_dir)
    declared_port = _own_int(decl.port)
    if declared_port is None:
        return []

    records = _own_live_records(plan_dir)
    ledger_entries = _own_ledger_entries(plan_dir)
    pins = _own_pins(plan_dir)

    siblings: Dict[int, Dict[str, Any]] = {}
    for entry in ledger_entries:
        pid = _own_int(entry.get("pid"))
        if pid is not None and pid > 0:
            siblings.setdefault(pid, entry)

    books: List[Tuple[str, Dict[str, Any]]] = [("pin", pin) for pin in pins]
    books += [("ledger", entry) for entry in ledger_entries]

    found: Dict[int, Dict[str, Any]] = {}
    for source, raw in books:
        instance = _own_instance(
            raw,
            source=source,
            decl=decl,
            declared_port=declared_port,
            records=records,
            siblings=siblings,
        )
        if instance is None:
            continue
        # The same process in both books is one process.
        found.setdefault(instance["pid"], instance)

    if found:
        logger.debug(
            "[service_manager] plan %s has %d own service instance(s) of "
            "%s: %s", plan_id or plan_dir.name, len(found), decl.name,
            sorted(found),
        )
    return list(found.values())


# ---------------------------------------------------------------------------
# Adopting this plan's own instance (2026-11-13)
# ---------------------------------------------------------------------------
#
# Rule 3 asks "is the holder of the **declared** port a leftover of
# ours?" and answers it at the declared port only.  After a relocation
# the leftover sits on **another** port, and rule 4 — which answers "the
# declared port is held by a process we cannot identify" — used to
# answer it by starting a *second* copy of the service on the same data
# root.  The instance lock refuses exactly that (rc=3), so the round was
# left with a service it could not have.
#
# The answer is to adopt: the instance this plan already started is the
# service the round wants, on a port that works.  Nothing is started and
# nothing is signalled — the round is simply pointed at it.


def _probe_runs_our_program(
    decl: ServiceDeclaration, port: int, probe: PortProbe,
) -> bool:
    """Whether the listener on *port* runs our program, as we run it there.

    Two gates, both about identity:

    * :func:`matches_declaration` compares the **whole** declaration with
      the listener's command line.  It is the strict gate, and it fits a
      declaration whose command *is* the program.
    * :func:`_own_runs_our_program` compares the **program** — the last
      segment of the declaration's command — with the same command line.
      It is the gate that survives a declaration shaped like the ones
      production writes (``source … && export … && exec python3 -m …``),
      where the running process carries the program and none of the
      setup, and an interpreter spelled ``python3`` while the process
      runs ``…/Python``.

    The declaration is rendered for the port the instance **actually**
    holds, so a relocated instance is compared against the command it was
    really started with.
    """
    if matches_declaration(render_declaration(decl, port), probe):
        return True
    return _own_runs_our_program(decl, port, " ".join(probe.cmdlines))


def _own_instance_candidates(
    decl: ServiceDeclaration,
    project_dir: Path,
    *,
    plan_dir: Optional[Path],
    plan_id: str = "",
) -> List[Dict[str, Any]]:
    """This plan's own instances of *decl* — the candidates adoption looks at.

    The books are read **once** and the answer handed to both of the
    questions rule 4 asks: "is one of ours usable?" (the adopter) and
    "is one of ours left over?" (the reaper).  Both are about the same
    list, and reading it twice could give two different answers.

    Never raises: a book that cannot be read costs the records it holds,
    not the caller's round.  A ``plan_dir`` of ``None`` — a plan that
    does not know its own directory — answers ``[]``: without books
    there is nothing of ours left behind, and nothing to sweep.
    """
    if plan_dir is None:
        return []
    try:
        found = own_service_instances(
            plan_dir, decl, Path(project_dir), plan_id=plan_id,
        )
    except Exception:  # noqa: BLE001 - a damaged book is not a verdict
        return []
    return [
        record for record in (found or []) if isinstance(record, dict)
    ]


def _adopt_own_live_instance(
    decl: ServiceDeclaration,
    project_dir: Path,
    *,
    plan_dir: Optional[Path],
    plan_id: str = "",
    candidates: Optional[List[Dict[str, Any]]] = None,
) -> Optional[ServiceRuntime]:
    """Adopt one of **this plan's own** live instances — or ``None``.

    The instance this plan started in an earlier round is not a stranger:
    it is the service the round wants, on a port that works.  So it is
    adopted — the round is pointed at it, no second server is started on
    the same data root, and the process that holds the **declared** port
    is left completely alone.

    The gate is deliberately narrow.  A candidate is adopted only when

    * this plan's own books name it (see :func:`own_service_instances`),
      and the process they name is still alive and still the same one;
    * the port it sits on is **listening right now**;
    * the process answering there runs **our program on that port**
      (see :func:`_probe_runs_our_program`).

    Anything else — no candidate, a port that went away, a command line
    that does not match — answers ``None``, and the caller falls back to
    the rule it would have used anyway.

    ``candidates`` is the list :func:`_own_instance_candidates` read.
    The caller passes it in so that the books are read once: the
    adopter and the reaper then talk about the same residual.  Left
    out, the books are read here.

    Never raises: a failure to find an instance is an answer, not an
    error.
    """
    if plan_dir is None:
        # A plan that does not know its own directory has no books, and
        # no books means nothing to adopt.
        return None
    if candidates is None:
        candidates = _own_instance_candidates(
            decl, project_dir, plan_dir=plan_dir, plan_id=plan_id,
        )

    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        port = _own_int(candidate.get("port"))
        if port is None or port <= 0:
            # An instance we cannot address is of no use to the caller.
            continue
        pid = _own_int(candidate.get("pid"))
        try:
            probe = probe_port(port)
        except Exception:  # noqa: BLE001 - a probe never raises
            continue
        if not probe.listening:
            # The port went away between the books being read and now.
            continue
        if not _probe_runs_our_program(decl, port, probe):
            # Something else is answering there now.
            continue

        rendered = render_declaration(decl, port)
        runtime = ServiceRuntime(
            name=decl.name,
            port=port,
            declared_port=decl.port,
            pid=pid,
            start_cmd=rendered.start_cmd,
            cwd=decl.cwd,
            reap_on_exit=decl.reap_on_exit,
        )
        runtime.origin = "adopted"
        runtime.ready = True
        try:
            runtime.start_epoch = float(candidate.get("start_epoch"))
        except (TypeError, ValueError):
            runtime.start_epoch = probe.process_start_epoch
        runtime.pgid = _process_group_of(pid) if pid else None
        runtime.detail = (
            f"adopted this plan's live instance on port {port}"
        )
        # The address was not allocated by this round — it was already
        # there, and it is this plan's own.  Say so, the way every other
        # address decision is said (2026-10-25, repair-r1-25).
        _ctx = _ADDRESS_EVENT_CONTEXT.get() or {}
        _emit_address_event(
            runtime, plan_dir, "reused",
            run_id=str(_ctx.get("run_id") or "") or str(plan_id or ""),
            round_token=str(_ctx.get("round_token") or ""),
            old_port=None, new_port=port, declared_port=decl.port,
            reason=(
                f"adopted this plan's live instance of service "
                f"{decl.name!r} on port {port}"
            ),
        )
        logger.info(
            "[service_manager] plan %s adopted its own instance of %s on "
            "port %s (pid %s)", plan_id or Path(plan_dir).name, decl.name,
            port, pid,
        )
        return runtime

    return None


def _reap_own_residual(
    decl: ServiceDeclaration,
    plan_dir: Path,
    *,
    plan_id: str = "",
    candidates: Sequence[Dict[str, Any]] = (),
) -> Optional[ReapReport]:
    """Reap this plan's own **dead** residual — through the sanctioned path.

    The residual is not signalled from here.  It is handed to
    :func:`reap_services`, which is the only path that knows which
    processes this plan owns, which of them a live round still needs and
    which ones are strangers.  Its lock file and its pin record are what
    make the next start fail (the instance lock answers rc=3), and they
    go away through the rules that were written for them.

    Two things this is **not**:

    * a way to kill the stranger that holds the declared port — the reap
      *reports* an unidentified holder (:attr:`ReapReport.foreign_ports`)
      and never signals it;
    * a sweep that runs when there is nothing of ours to sweep — the
      caller asks for it only when the books name a candidate.

    A reap that fails is a warning, not a verdict: the round still has
    to get out of the way of the stranger, so the caller carries on and
    relocates.

    Returns the report, or ``None`` when the reap itself failed.
    """
    try:
        report = reap_services(
            plan_dir,
            plan_id=plan_id,
            reason="no adoptable own residual before relocation",
            caller="service_manager._ensure_services",
        )
    except Exception as exc:  # noqa: BLE001 - a failed reap is not a verdict
        logger.warning(
            "[service_manager] reap before relocation failed for plan %s "
            "(service %r): %s",
            plan_id or Path(plan_dir).name, decl.name, exc,
        )
        return None

    foreign = list(getattr(report, "foreign_ports", None) or [])
    if foreign:
        # A holder we could not identify is a stranger: it is reported,
        # never signalled (see :func:`reap_services`).
        logger.warning(
            "[service_manager] reap before relocation left a foreign "
            "holder on port(s) %s for plan %s; they are reported, never "
            "signalled", foreign, plan_id or Path(plan_dir).name,
        )
    summary = (
        report.to_dict() if hasattr(report, "to_dict") else repr(report)
    )
    logger.info(
        "[service_manager] reaped the plan's own residual of service %r "
        "before relocation (candidates=%s): %s",
        decl.name,
        [
            [record.get("pid"), record.get("port")]
            for record in candidates
            if isinstance(record, dict)
        ],
        summary,
    )
    return report


def _reclaim_reason(decl: ServiceDeclaration, evidence: Dict[str, Any]) -> str:
    """Why the declared port was taken back — in one sentence."""
    source = str(evidence.get("source") or "")
    if source == "ledger":
        who = (
            f"plan {evidence.get('plan_id') or '?'}'s ledger records pid "
            f"{evidence.get('pid')} on port {decl.port}"
        )
    else:
        who = (
            f"pid {evidence.get('pid')} runs {decl.name}'s own program out "
            f"of {evidence.get('cwd')}"
        )
    theirs = start_cmd_env(str(evidence.get("start_cmd") or ""))
    ours = start_cmd_env(decl.start_cmd)
    planes: List[str] = []
    for key in ("PDT_PLANS_DIR", "PDT_STATE_DB_PATH"):
        their_value = theirs.get(key)
        our_value = ours.get(key)
        if their_value and our_value and their_value != our_value:
            planes.append(
                f"{key} was {their_value}, this round needs {our_value}"
            )
    reason = f"reclaimed the declared port {decl.port}: {who}"
    if planes:
        reason = f"{reason} ({'; '.join(planes)})"
    return reason


def _reclaim_leftover(
    decl: ServiceDeclaration,
    project_dir: Path,
    evidence: Dict[str, Any],
    *,
    plan_dir: Optional[Path] = None,
) -> Optional[ServiceRuntime]:
    """Stop our own leftover and take the declared port back.

    The point is the **declared** port: this round's copy is started on
    it, so the effective declarations the VPs read stay valid.  A
    relocation would move our copy elsewhere while the declarations kept
    pointing here — the VPs would talk to the leftover, which cannot
    see this plan's fixture.

    ``None`` means the reclaim was **vetoed**: a live round has pinned
    the holder of the declared port, so the holder is not a leftover at
    all and nothing is signalled.  The veto is asked here — at the last
    gate before the signal — so it covers every kind of evidence, not
    only the ones that happen to remember to ask the ledger.  The
    caller then gets out of the way exactly as it does for a holder it
    cannot identify, and the live round keeps the service it is using.
    """
    pinned_by = _live_pin_holding(evidence, decl, plan_dir)
    if pinned_by is not None:
        logger.info(
            "[service_manager] not reclaiming port %s: the live-round pin "
            "in %s says a round is using its holder", decl.port, pinned_by,
        )
        return None
    reason = _reclaim_reason(decl, evidence)
    try:
        pid = int(evidence.get("pid"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        pid = None
    runtime = ServiceRuntime(
        name=decl.name, port=decl.port, start_cmd=decl.start_cmd,
        cwd=decl.cwd, reap_on_exit=decl.reap_on_exit,
    )
    runtime.pid = pid
    try:
        recorded_group = (
            int(evidence["pgid"]) if evidence.get("pgid") is not None else None
        )
    except (TypeError, ValueError):
        recorded_group = None
    # The group is handed to the stop only when the **measured** group
    # of the pid that is going to be signalled is that group (2026-11-20).
    # A number read out of a record may belong to another process by
    # now, and a group signal reaches every member of the group it
    # names.  When the group cannot be read, it is ``None`` — the stop
    # then signals the pid alone, which is the narrowest thing it may
    # do.
    runtime.pgid = None
    if recorded_group is not None and pid is not None:
        measured = _process_group_of(pid)
        if measured is not None and int(measured) == recorded_group:
            runtime.pgid = recorded_group
    # The anchor: when the leftover started.  The ledger recorded it
    # when the service was spawned, and the stop path's identity gate
    # compares the live process' start time with it — without it the
    # gate cannot tell a leftover from a pid the kernel has handed to
    # somebody else (2026-11-03, VP-018).
    try:
        runtime.start_epoch = (
            float(evidence["start_epoch"])
            if evidence.get("start_epoch") is not None else None
        )
    except (TypeError, ValueError):
        runtime.start_epoch = None
    # The group is the one the **ledger** recorded, never one read off
    # the process table: the number in the ledger may belong to a
    # different process by now, and the group that process leads is
    # that process' group, not ours (2026-11-03, VP-018).
    stop_info = stop_service(
        runtime, None, grace_seconds=10.0,
        caller="service_manager._reclaim_leftover",
        reason=reason,
    )
    if not stop_info.get("port_free"):
        runtime.origin = "failed"
        runtime.reclaimed = True
        runtime.reclaim_reason = reason
        runtime.detail = (
            f"{reason}; but the port was not released: "
            f"{stop_info.get('detail')}"
        )
        return runtime
    fresh = start_service(decl, project_dir)
    fresh.declared_port = decl.port
    fresh.reclaimed = True
    fresh.reclaim_reason = reason
    fresh.detail = f"{reason}; {fresh.detail}"
    return fresh


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

#: Where the per-port start locks live, relative to the project the
#: service belongs to.  The lock is per **port**, not per plan: two
#: callers that want to bring up the same port are competing for the
#: same resource, whoever they are.
#:
#: Under ``.pdt/`` because that is where this repository keeps the
#: runtime state a checkout *produces* rather than ships — and a
#: workspace keeps its file locks under ``.pdt/locks/`` (see
#: :mod:`config_paths`).  ``.pdt/`` is gitignored, so a lock file is
#: never something a commit can pick up.
_PORT_LOCK_DIRNAME = ".pdt/service-locks"

#: How long a caller waits for the port lock before it gives up and
#: proceeds without it.  Bounded on purpose — an unbounded wait turns a
#: stuck lock into a stuck round, which is worse than the race the lock
#: exists to prevent.
_PORT_LOCK_TIMEOUT_SECONDS = 300.0


@contextlib.contextmanager
def _port_lock(project_dir: Path, port: int):
    """Serialise the callers that want to bring up *this* port.

    2026-10-24 (repair-r3-16).  ``ensure_services`` is called from the
    round-start preflight **and** from the per-VP recovery, and a round
    runs its VPs concurrently.  Two callers that both find the port free
    both start a service on it: the second one loses the race and exits
    with EADDRINUSE, so the round concludes that the service "cannot
    start" when it very well can.

    The lock is held across the probe **and** the start, so the second
    caller re-probes after the first one finished and finds the service
    the first one started — and adopts it (rule 2 of the ownership
    rules above) instead of starting a second copy on top of it.

    ``flock`` is held per open file description, so two threads of ONE
    process each opening their own descriptor serialise correctly —
    which is the case that matters here, because a round's VPs run on a
    thread pool.

    Never raises: a lock that cannot be created or taken is logged and
    the caller proceeds without it.  The failure mode of *no* lock is
    the one that already existed (two copies fighting over the port);
    the failure mode of a stuck lock would be a stuck round.
    """
    lock_dir = Path(project_dir) / _PORT_LOCK_DIRNAME
    lock_path = lock_dir / f"port-{port}.lock"
    fd = None
    try:
        lock_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o644)
    except OSError as exc:
        logger.warning(
            "[service_manager] could not open the port lock %s: %s; "
            "proceeding without it", lock_path, exc,
        )
        yield
        return
    try:
        deadline = time.monotonic() + _PORT_LOCK_TIMEOUT_SECONDS
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    logger.warning(
                        "[service_manager] gave up waiting for the port "
                        "lock %s after %.0fs; proceeding without it",
                        lock_path, _PORT_LOCK_TIMEOUT_SECONDS,
                    )
                    break
                time.sleep(0.05)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:  # noqa: BLE001 - unlocking a free lock is a no-op
            pass
        os.close(fd)


def ensure_services(
    project_dir: Path,
    declarations: Dict[str, ServiceDeclaration],
    *,
    round_number: int = 0,
    ignore_freshness: bool = False,
    plan_dir: Optional[Path] = None,
    plan_id: str = "",
) -> ServiceRuntimeMap:
    """Bring every declared service to a live, ready state.

    Order per service:

      1. Port free → start it with the declared ``start_cmd``.
      2. Port held by a process matching the declaration → adopt it,
         unless it predates the newest source edit (then restart it
         with the declared command, not the captured one).
      3. Port held by *our own* leftover → reclaim the declared port:
         stop the leftover, start this round's copy on the declared
         port, and record why.  The reclaim is **vetoed** when a live
         round has pinned the holder — of this plan or of any other —
         for then the holder is not a leftover at all, and rule 4 is
         the shape that fits.
      4. Port held by anything else → **get out of the way**: nothing is
         killed.  First this plan's own instance of the very same
         service is looked for on any port: a **live** one is adopted
         (nothing is started), and a **dead** one is reaped through the
         sanctioned path (:func:`reap_services`) before anything new is
         started — its lock file and its pin record are what make the
         next start fail (the instance lock answers rc=3).  Then the
         round relocates: it starts its own copy on a free port and
         points every VP at that.

    Every service **this round started** is leased: the lease names the
    round (``<round_id>@<backend_pid>``) and is written into the plan's
    ledger, so a reaper in another process can tell "a round is using
    this" from "this is an orphan". On 2026-10-25 that distinction was
    missing and a foreign sweep stopped the round's api service two
    minutes after the round had started it.

    A ledger entry left behind by an earlier round carries that round's
    lease. When that lease has expired, this round takes the service
    over — the leftover must not keep claiming an owner that nobody is
    speaking for — and records the take-over
    (``lease_taken_over``: whose claim it took, whose claim it is now).

    The round's identity comes from :func:`round_lease_context` — the
    context the caller wraps this call in. A call made outside such a
    context starts the services without a lease: they are real, but
    nobody has claimed them.
    ``plan_dir`` / ``plan_id`` are what let the round recognise its own
    leftovers: the plan's ledger is the record of the processes this
    plan started.  Without them the ledgers of the plans tree are
    searched instead, so a caller that does not know its plan still
    gets the leftover recognised.

    One service at a time, and **one caller at a time per port**: the
    probe and the start happen under the port's lock, so a second
    caller re-probes instead of racing the first one onto the same
    port.  See :func:`_port_lock` for why that matters.

    Never raises; a failure is a per-service ``ready=False``.
    """
    # The round that is starting the services right now (2026-10-25,
    # repair-r1-25): the address events are stamped with its token and
    # written into its plan directory.  It is ambient context rather
    # than a parameter, because the code that *picks* the address is
    # called from several places whose signatures other code relies on.
    round_token = (
        current_service_owner(Path(plan_dir)) if plan_dir is not None else ""
    )
    with address_event_context(
        plan_dir, run_id=plan_id, round_token=round_token,
    ):
        return _ensure_services(
            project_dir, declarations,
            round_number=round_number,
            ignore_freshness=ignore_freshness,
            plan_dir=plan_dir, plan_id=plan_id,
        )


def _ensure_services(
    project_dir: Path,
    declarations: Dict[str, ServiceDeclaration],
    *,
    round_number: int = 0,
    ignore_freshness: bool = False,
    plan_dir: Optional[Path] = None,
    plan_id: str = "",
) -> ServiceRuntimeMap:
    """The body of :func:`ensure_services`, run inside its context."""
    start = time.monotonic()
    result = ServiceRuntimeMap()
    project_dir = Path(project_dir)
    if not declarations:
        result.duration_seconds = time.monotonic() - start
        return result

    ctx = current_round_lease_context()
    if plan_dir is None:
        plan_dir = ctx.get("plan_dir")
    round_id = str(ctx.get("round_id") or "")
    if round_id:
        result.lease_owner = f"{round_id}@{os.getpid()}"
    round_token = str(
        (_ADDRESS_EVENT_CONTEXT.get() or {}).get("round_token") or ""
    )

    newest_source = newest_project_source_mtime(project_dir)

    for name in sorted(declarations):
        decl = declarations[name]
        runtime = ServiceRuntime(
            name=name, port=decl.port, start_cmd=decl.start_cmd,
            cwd=decl.cwd, reap_on_exit=decl.reap_on_exit,
        )
        if decl.port in PROTECTED_PORTS:
            # Belt-and-braces: the declaration parser already rejects
            # these (they are the backend runtime's own control plane, and
            # the 2026-09-07 incident killed the backend on :8000 this
            # way), but every other function in this area re-checks, so
            # a future caller that bypasses the parser cannot get past
            # here either.
            runtime.detail = (
                f"port {decl.port} is an backend-runtime port; refusing to "
                f"manage service {name!r}"
            )
            result.runtimes[name] = runtime
            continue
        # 2026-10-24 (repair-r3-16, from main): the probe AND the start
        # happen under the port's lock, so a second caller re-probes
        # instead of racing the first one onto the same port.  The
        # branch's own rules (adopt / reclaim our leftover / relocate a
        # foreign holder) run inside that lock, so they see the state
        # the lock leaves behind.
        with _port_lock(project_dir, decl.port):
            try:
                probe = probe_port(decl.port)
            except Exception as exc:  # noqa: BLE001 - probe never raises
                runtime.detail = f"probe failed: {exc}"
                result.runtimes[name] = runtime
                continue

            if probe.listening:
                # 2026-11-20: the identity gate.  A declaration's start
                # command is a **shell line** — activate a virtualenv,
                # export the data plane, seed the fixture, run the program
                # — and the process it starts carries only the program.
                # The whole line can therefore never match that command
                # line, so our own listener looked like a stranger: the
                # round got out of its way instead of restarting it, and
                # the VPs were pointed at the process an earlier round
                # had left behind.
                #
                # The gate that survives is the one the adopt path
                # already uses (:func:`_probe_runs_our_program`): the
                # strict match first, then the program's own tokens.
                runs_our_program = _probe_runs_our_program(
                    decl, decl.port, probe,
                )
                stale = (
                    not ignore_freshness
                    and newest_source is not None
                    and probe.process_start_epoch is not None
                    and probe.process_start_epoch < newest_source
                )
                # A listener is ours to act on when it runs our program
                # and it is **stale** (restart it with the declared
                # command), or when the whole declaration matches it and
                # it is fresh (adopt it).  A fresh listener that merely
                # runs our program may belong to a live round, so it is
                # not adopted — it goes the way every other holder goes.
                if not runs_our_program or not (
                    stale or matches_declaration(decl, probe)
                ):
                    # Rule 3 first: is the holder a leftover of our own?  If
                    # it is, the declared port comes back to us and the
                    # effective declarations stay valid.
                    evidence = _holder_evidence(
                        decl, project_dir, probe,
                        plan_dir=plan_dir, plan_id=plan_id,
                    )
                    if evidence is not None:
                        runtime = _reclaim_leftover(
                            decl, project_dir, evidence, plan_dir=plan_dir,
                        )
                        if runtime is not None:
                            result.runtimes[name] = runtime
                            continue
                        # The reclaim was **vetoed**: a live round has
                        # pinned the holder of the declared port, so it is
                        # not our leftover and the port is not ours to
                        # take.  Rule 4 below is the shape that fits —
                        # we get out of the way — and the round that is
                        # using the service keeps it (2026-11-20).
                    # Rule 4: the port is held by something we cannot identify,
                    # so we neither adopt it nor kill it — **we get out of the
                    # way**. Start our own copy on a free port and point every
                    # VP at that. (2026-09-18 decision: a process whose
                    # cmdline matches the declaration is ours to kill; anything
                    # else is unknown and must not be touched — the round
                    # gets out of its way instead.)
                    #
                    # 2026-11-13: before we get out of the way, check
                    # whether this plan already has a **live instance of
                    # this very service** — on another port, left behind by
                    # a round that had to relocate.  That instance is not a
                    # stranger: it is the service the round wants, and
                    # starting a second copy on the same data root is
                    # refused by the instance lock (rc=3).  So it is
                    # adopted, and nothing is started.
                    #
                    # The books are read once and the answer is used twice:
                    # the adopter asks whether one of ours can be used, and
                    # the reaper asks whether one of ours is left over.
                    candidates = _own_instance_candidates(
                        decl, project_dir,
                        plan_dir=plan_dir, plan_id=plan_id,
                    )
                    adopted = _adopt_own_live_instance(
                        decl, project_dir,
                        plan_dir=plan_dir, plan_id=plan_id,
                        candidates=candidates,
                    )
                    if adopted is not None:
                        result.runtimes[name] = adopted
                        continue
                    # 2026-11-13 (B.1): our own instance exists but cannot
                    # be used — it is dead, or it answers nothing.  Its
                    # lock file and its pin record are still on disk, and
                    # they are what makes the next start fail (the
                    # instance lock answers rc=3).  So it is reaped —
                    # through the sanctioned path, which knows what may be
                    # signalled — **before** the round relocates and
                    # starts a new instance.
                    #
                    # No candidate means no residual: a sweep with nothing
                    # of ours to sweep can only take the services of a live
                    # round with it, so it does not run.
                    if candidates and plan_dir is not None:
                        _reap_own_residual(
                            decl, plan_dir,
                            plan_id=plan_id, candidates=candidates,
                        )
                    foreign = '; '.join(probe.cmdlines) or 'unknown'
                    runtime = _relocate_service(
                        decl, project_dir, foreign_cmdline=foreign,
                    )
                    result.runtimes[name] = runtime
                    continue

                if not stale:
                    runtime.origin = "adopted"
                    runtime.ready = True
                    runtime.pid = probe.pids[0] if probe.pids else None
                    runtime.start_epoch = probe.process_start_epoch
                    runtime.pgid = (
                        _process_group_of(runtime.pid) if runtime.pid else None
                    )
                    runtime.detail = "adopted a live, fresh, matching listener"
                    # The address was not allocated by this round — it was
                    # already there.  Say which, so a reader can tell "we
                    # moved" from "we found it" (2026-10-25, repair-r1-25).
                    _emit_address_event(
                        runtime, plan_dir, "reused",
                        run_id=plan_id, round_token=round_token,
                        old_port=None, new_port=runtime.port,
                        declared_port=decl.port,
                        reason=(
                            f"adopted a live, fresh, matching listener already "
                            f"on port {runtime.port} for service {name!r}"
                        ),
                    )
                    result.runtimes[name] = runtime
                    continue

                # Ours but stale: restart it.  Its command line carries
                # the program we run — the declaration itself, or the
                # program the declaration's last segment runs — so killing
                # it is the identified-process case the safety model
                # allows.  The *declared* command is authoritative: the
                # captured cmdline of an old process is not.
                logger.info(
                    "[service_manager] restarting stale listener port=%s "
                    "pid=%s start_epoch=%s newest_source=%s",
                    decl.port, probe.pids[0] if probe.pids else None,
                    probe.process_start_epoch, newest_source,
                )
                runtime.origin = "ready_foreign"
                runtime.pid = probe.pids[0] if probe.pids else None
                # The probe measured when this listener started, so the
                # identity gate has an anchor to compare the live
                # process against — the group below is then the group
                # of a process we have identified, not a group read
                # off an unidentified holder (2026-11-03, VP-018).
                runtime.start_epoch = probe.process_start_epoch
                runtime.pgid = (
                    _process_group_of(runtime.pid) if runtime.pid else None
                )
                stop_info = stop_service(
                    runtime, decl,
                    caller="service_manager._ensure_services",
                    reason=(
                        f"the listener on port {runtime.port} runs our "
                        f"program but is stale; it is restarted so the "
                        f"round serves the current source"
                    ),
                    round_token=round_token,
                    plan_dir=plan_dir,
                )
                if not stop_info["port_free"]:
                    runtime.ready = False
                    runtime.detail = (
                        f"stale matching listener could not be stopped: "
                        f"{stop_info['detail']}"
                    )
                    result.runtimes[name] = runtime
                    continue
                restarted = start_service(decl, project_dir)
                restarted.origin = "ready_foreign" if restarted.ready else "failed"
                restarted.detail = (
                    f"restarted stale listener (was pid {runtime.pid}); "
                    f"{restarted.detail}"
                )
                result.runtimes[name] = restarted
                continue

            # A restart **inside** a round must not re-create the round's
            # data (2026-10-26).  The port is free, so the service the
            # round started has died and the round is bringing it back —
            # and the command that comes with the declaration is also the
            # command that re-creates the fixture.  Running it here would
            # replace the data the round's VPs are reading with a fresh
            # copy, under their feet.
            #
            # A live round that owns the service is the signal that the
            # data is in use.  With no such round, this is a first start
            # and a full seed is what it needs.
            owner = _live_round_using_service(decl, project_dir, plan_dir)
            if owner is not None:
                runtime = restart_service_preserving_data(
                    _runtime_from_ledger_entry(owner.entry),
                    owner.plan_dir,
                    decl=decl,
                    project_dir=project_dir,
                )
            else:
                runtime = start_service(decl, project_dir)
            result.runtimes[name] = runtime

    # 2026-11-07 (VP-019): the tracked seed plans have to reach the
    # service's own plans root.  Until now the only copy that ever got
    # there was the inline heredoc inside the plan's start command —
    # plan *data*, which the repository does not track — so a clean
    # checkout had no way to make the two CI-contract plan cards appear.
    # The service's own declaration says which seeds it wants and where
    # they belong, so the tracked bytes are materialised here.
    #
    # Three properties this placement buys:
    #
    #   * it happens **after** the service is ready — the start command
    #     removes its own state directory and replays its inline seed
    #     before the service answers, so a seed written earlier would be
    #     deleted again;
    #   * it hangs on the **ensure** path rather than inside
    #     ``start_service``, so a service this round *adopted* — one
    #     that was already running — converges as well;
    #   * a restart inside a round needs no special case: the seed
    #     writes fixed tracked bytes and never overwrites an existing
    #     state row, so the round's data is not rebuilt.
    for name, runtime in result.runtimes.items():
        decl = declarations.get(name)
        if decl is None or not runtime.ready:
            continue
        try:
            _seed_service_plans(decl, project_dir)
        except Exception as exc:  # noqa: BLE001 - a seed never aborts a round
            logger.warning(
                "[service_manager] could not seed the plans of service %r: %s",
                name, exc,
            )

    # 2026-10-25: every runtime now carries the **data plane** it was
    # found on, so the round's log can answer "it came up — but did it
    # come up serving data?".  The services the round started were
    # already asked during the readiness wait; the ones it *adopted*
    # are asked here.
    #
    # 2026-10-27 (fact A): the gate is given the service's **own
    # declaration** as well, so an instance is judged by the database
    # this service said it would serve.  A runtime whose name is not in
    # ``declarations`` (a service that was renamed on the way in, say)
    # gets ``None`` — the judgement it had before.
    expected_rows = _expected_routing_rows()
    for name, runtime in result.runtimes.items():
        if runtime.data_plane is None:
            _record_data_plane(runtime)
        _apply_data_plane_gate(runtime, expected_rows, declarations.get(name))

    # Every service this round started is leased to the round. The lease
    # is written into the ledger, so a reaper in another process can
    # tell "a round is using this" from "this is an orphan".
    for runtime in result.runtimes.values():
        _lease_service(
            runtime,
            plan_dir=plan_dir,
            round_id=round_id,
            project_dir=project_dir,
            round_number=round_number,
        )

    if plan_dir is not None and round_id:
        # The plan-level marker carries the same lease as the ledger, so
        # the two records of "this round owns these services" cannot
        # disagree. A reader that only has the marker still learns whose
        # services they are.
        write_round_liveness(
            plan_dir, round_number=round_number,
            owner=result.lease_owner,
            backend_pid=os.getpid(),
            leases=[r.lease for r in result.runtimes.values() if r.lease],
        )

    result.duration_seconds = time.monotonic() - start
    return result


def _lease_service(
    runtime: ServiceRuntime,
    *,
    plan_dir: Optional[Path],
    round_id: str,
    project_dir: Path,
    round_number: int = 0,
) -> None:
    """Lease one service to the round that just started it.

    Only a service this backend **started** is leased: an adopted
    listener belongs to somebody else, and a service that never came up
    has nothing to protect.

    The lease lands in the plan's ledger, next to the service it
    belongs to, so a reaper in another process can read it without
    having to reconstruct the round from anything else.

    A residual entry from an earlier round may already be there, with
    that round's lease on it. When that lease has expired, this round
    takes the service over — and says so, so the ledger never carries
    an owner that nobody is speaking for.
    """
    if not round_id or plan_dir is None:
        return
    if not runtime.spawned_by_ac or not runtime.pid:
        return
    lease = make_lease(
        round_id=round_id,
        backend_pid=os.getpid(),
        port=runtime.port,
        listener_pid=runtime.pid,
        round_pid=os.getpid(),
        # The lease names the service it is on.  A round that declares
        # two services holds two leases, and only the name says which
        # one is which.
        service=runtime.name,
    )
    runtime.lease = lease.to_dict()
    _record_lease_takeover(plan_dir, runtime, lease)
    record_runtime(
        plan_dir, Path(plan_dir).name, runtime,
        project_dir=project_dir, round_number=round_number,
    )


def _record_lease_takeover(
    plan_dir: Path,
    runtime: ServiceRuntime,
    lease: ServiceLease,
) -> None:
    """Write down that this round took over a residual lease.

    A ledger entry left behind by an earlier round carries that round's
    lease. Once the round that took it is gone — its heartbeat has aged
    out of the window — the entry is a leftover: it says "a round is
    using this" while nobody is using it, and every reader has to
    guess whether it is a live owner or an orphan.

    This round makes the answer explicit: it becomes the owner, and it
    says whose claim it took over and why. A lease whose heartbeat is
    still fresh belongs to a round that is still speaking, so it is not
    this round's to take.
    """
    ledger = read_ledger(plan_dir)
    services = ledger.get("services")
    if not isinstance(services, list):
        return
    for entry in services:
        if not isinstance(entry, dict):
            continue
        if (str(entry.get("name")) != runtime.name
                or entry.get("port") != runtime.port):
            continue
        residual = ServiceLease.from_dict(entry.get(LEASE_KEY))
        if residual is None:
            # No lease on the leftover: there is no claim to take over.
            return
        if residual.owner == lease.owner:
            # Our own claim, left by an earlier round of this process.
            return
        if lease_heartbeat_is_fresh(residual):
            # A round that is still speaking owns that entry. It is not
            # a leftover, and taking it over would steal a live claim.
            logger.info(
                "[service_manager] service %r on port %s is still claimed "
                "by another round (%s); its lease was not taken over",
                runtime.name, runtime.port, residual.owner,
            )
            return
        message = (
            f"service {runtime.name!r} on port {runtime.port} was taken "
            f"over from {residual.owner}: that lease's heartbeat has expired"
        )
        try:
            record_service_event(
                plan_dir, LEASE_TAKEN_OVER_EVENT,
                round_token=lease.owner,
                run_id=Path(plan_dir).name,
                name=runtime.name,
                port=runtime.port,
                declared_port=runtime.declared_port,
                pid=runtime.pid,
                reason="stale",
                details={
                    "from_owner": residual.owner,
                    "to_owner": lease.owner,
                    "detail": message,
                },
            )
        except Exception:  # noqa: BLE001 - an event write never raises
            logger.debug(
                "[service_manager] could not write the take-over event "
                "for %s", runtime.name,
            )
        return


#: The tracked seed module, once it has been looked for.  ``None``
#: means it could not be loaded — the seed is then not written, and the
#: service still starts.
_PLAN_SEED: Any = None

#: Whether the seed module has been looked for already.  The lookup
#: happens once: a module that cannot be loaded does not become
#: loadable later, and every attempt costs a filesystem read and a
#: warning line.
_PLAN_SEED_LOOKED_FOR = False


def _plan_seed_module() -> Any:
    """The tracked seed module — loaded from its path, or ``None``.

    Why it is loaded from its path
    ------------------------------
    The framework loads *this* module from its path as well (see
    ``verification_agent._load_service_manager``): with the harness'
    ``backend/`` on ``sys.path`` and this project's ``backend/`` —
    where ``plan_seed.py`` lives — *not* on it.  A flat
    ``import plan_seed`` therefore resolved to nothing, the whole
    module failed to load, and the framework turned that failure into
    one warning line and a fallback to its own copy of this module: the
    tracked seed never reached the service's plans root, and the wiring
    that was supposed to put it there had never run at all.

    So the seed module is loaded the way this module is: from its
    path, under a name of its own, registered in ``sys.modules`` only
    while it executes.

    Never raises: a seed that cannot be loaded is a seed that is not
    written, not a service that does not start.
    """
    global _PLAN_SEED, _PLAN_SEED_LOOKED_FOR
    if not _PLAN_SEED_LOOKED_FOR:
        _PLAN_SEED_LOOKED_FOR = True
        _PLAN_SEED = _load_plan_seed_by_path()
    return _PLAN_SEED


def _load_plan_seed_by_path() -> Any:
    """Load ``plan_seed.py`` from beside this module — or ``None``."""
    path = Path(__file__).resolve().parent / "plan_seed.py"
    try:
        import hashlib
        import importlib.util

        # A name that is not ``plan_seed``: the flat name belongs to
        # whichever copy is on ``sys.path``, and shadowing it would
        # swap the harness' module for this project's.  The digest
        # keeps two projects apart when both are loaded in one process.
        digest = hashlib.sha1(str(path).encode("utf-8")).hexdigest()[:12]
        module_name = f"pdt_project_plan_seed_{digest}"
        spec = importlib.util.spec_from_file_location(module_name, str(path))
        if spec is None or spec.loader is None:
            raise ImportError(f"no loader for {path}")
        module = importlib.util.module_from_spec(spec)
        # Registered while it executes, so a module that looks itself
        # up by ``__name__`` finds itself; removed again afterwards, so
        # the registry keeps describing the harness' own modules.
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        finally:
            sys.modules.pop(module_name, None)
        return module
    except Exception as exc:  # noqa: BLE001 — a missing seed, not a dead module
        logger.warning(
            "[service_manager] could not load the tracked plan seed (%s); "
            "the plans root is not seeded: %s",
            path, exc,
        )
        return None


def _seed_service_plans(
    decl: ServiceDeclaration, project_dir: Path,
) -> Optional[plan_seed.SeedResult]:
    """Materialise the tracked seed plans into the service's own plans root.

    The CI-contract seed plans are tracked in the repository
    (``backend/tests/fixtures/plans/``), and the service that serves
    them has to serve *those* bytes: the copy the plan's own start
    command writes inline is a re-serialised lookalike, and it lives in
    plan data the repository does not track.

    Only a declaration that **names** the seed ids is seeded, and only
    into the plans root that same declaration names.  A service that
    does not ask for the seed is left exactly as it was — not one byte
    written.

    The readers — how a start command's environment is read and how a
    path it names is resolved — are **this module's own**.  They are
    handed to the seed rather than looked up inside it: a seed that
    imported a service manager would find the harness' copy, which
    knows nothing about this project's declarations.

    Args:
        decl: the service's own declaration.
        project_dir: the project directory the service runs in.

    Returns:
        What was seeded, or ``None`` when this service wants no seed.
    """
    seed_module = _plan_seed_module()
    if seed_module is None:
        return None
    workdir = Path(project_dir) / decl.cwd
    targets = seed_module.seed_targets(
        decl.start_cmd,
        workdir,
        env_reader=start_cmd_env,
        path_resolver=resolve_declared_data_path,
    )
    if not targets.plan_ids:
        return None
    if targets.plans_root is None:
        logger.warning(
            "[service_manager] service %r names the seed plans but names "
            "no plans root; nothing was seeded",
            decl.name,
        )
        return None
    return seed_module.seed_plans(
        targets.plans_root,
        state_db_path=targets.state_db_path,
        write_state=targets.state_db_path is not None,
        plan_ids=targets.plan_ids,
    )


def _record_data_plane(runtime: ServiceRuntime) -> ServiceRuntime:
    """Ask the instance on *runtime*'s port what data it is serving.

    The answer is recorded on the runtime so the round's log carries
    it: "the service came up" and "the service came up serving data"
    are two different facts, and only the second one is worth anything
    to a VP.  Never raises — a probe that fails is evidence, not an
    exception.
    """
    try:
        runtime.data_plane = data_plane_evidence(runtime.port)
    except Exception as exc:  # noqa: BLE001 - a probe never raises
        logger.warning(
            "[service_manager] could not probe the data plane on port %s: %s",
            runtime.port, exc,
        )
    return runtime


def _apply_data_plane_gate(
    runtime: ServiceRuntime, expected_rows: Optional[int],
    decl: Optional[ServiceDeclaration] = None,
) -> None:
    """Refuse a runtime whose instance does not serve usable data.

    The readiness wait already applied this rule to the services the
    round **started**.  This is the same rule for the ones it
    **adopted** — a listener that was already there is exactly where
    the 2026-10-24 incident came from: the port answered 200 and the
    database behind it was empty, so every assertion that followed was
    graded against nothing.

    ``decl`` is the service's own declaration, when the caller has it
    (2026-10-27, fact A): an adopted instance that serves a database
    the declaration never named is serving somebody else's data, and
    the round's own count cannot tell that apart from a service that
    simply has nothing yet.

    A runtime that is not ready is left alone: it already carries a
    reason, and a better one.
    """
    if not runtime.ready or runtime.data_plane is None:
        return
    evidence = runtime.data_plane
    if _data_plane_is_acceptable(evidence, expected_rows, decl):
        return
    runtime.ready = False
    runtime.detail = (
        f"the instance on port {runtime.port} does not serve the round's "
        f"data ({evidence.verdict}: "
        f"{evidence.error or 'no plan_routing rows'})"
    )


# ---------------------------------------------------------------------------
# Owner registry — "which round started this?"
# ---------------------------------------------------------------------------
#
# The ledger answers "which processes did the backend start for this
# plan?". It did NOT answer "which *round* started them", and that gap
# is what let one round's exit kill the next round's services: two
# rounds of one plan share one plan directory, so they share one ledger
# file, so the older round's exit-time reap read the newer round's
# entries out of it and stopped them.
#
# Live (2026-10-24): the plan's api service was ready at 15:44:32 (pid
# 61127) and received SIGTERM at 15:45:19, while its own round's first
# api_test did not run until 15:48:43 — so ``/health`` was refused at
# the TCP layer. The same shape had happened the round before (pid
# 22593: started 14:41:58, killed 14:45:37).
#
# The registry is a file beside the ledger rather than a module-level
# set, because the ledger is written by the *project's* copy of this
# module (see ``verification_agent._load_service_manager``) and reaped
# by the harness' copy. Two module instances, one plan directory — the
# only state they share is the disk.


def new_owner_token(prefix: str = "run") -> str:
    """A token that identifies one *round* of service ownership.

    Unique per call. The pid is part of it so a registry left behind by
    a crashed backend can be recognised as stale (see
    :func:`live_service_owners`) — otherwise the startup sweep would
    treat the dead round's services as live and skip them forever.
    """
    return f"{prefix}-{os.getpid()}-{uuid.uuid4().hex[:12]}"


def owners_path(plan_dir: Path) -> Path:
    return Path(plan_dir) / OWNERS_FILENAME


def read_owners(plan_dir: Path) -> Dict[str, Any]:
    """Read the owner registry. Returns ``{}`` when absent or corrupt —
    a damaged registry must not block a reap sweep.

    "Corrupt" covers every way the file can fail to be a registry this
    module wrote: it may not be there, it may not be JSON, and it may
    not even be decodable — bytes that are not UTF-8 (a latin-1 or
    utf-16 write, a truncated file) are the wreckage of something else
    and cannot name an owner.  All of those answer ``{}``: the reader
    is asked *who owns the role*, not *is this file well-formed*.

    A ``UnicodeDecodeError`` is a ``ValueError``, and so is the
    ``JSONDecodeError`` beside it — so one ``except`` clause covers
    both, and neither escapes to the caller.  Deeply nested JSON is
    the third kind of damage: ``json.loads`` raises ``RecursionError``
    (a ``RuntimeError``) on a payload nested past the interpreter's
    recursion limit, and that is a wrecked file rather than a
    programming error, so it answers ``{}`` too.  It is deliberately
    not ``except Exception``: this function interprets *file damage*,
    and a programming error inside it must still be visible.
    """
    try:
        data = json.loads(owners_path(plan_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_owners(plan_dir: Path, payload: Dict[str, Any]) -> None:
    path = owners_path(plan_dir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_dir():
            # A directory in the registry's place is not a registry
            # this module wrote, and a file cannot replace a directory
            # (``Path.replace`` refuses it) — so it would stay there for
            # ever, and every later claim would read "nobody owns the
            # role" and then fail to take it.  The damage is
            # permanent that way, and a permanent registry that can
            # never be written blocks every round after this one.
            #
            # Only an EMPTY directory is removed (``rmdir`` refuses a
            # directory that holds anything, and the refusal is caught
            # below as a warning): nothing is ever removed recursively,
            # and nothing inside a directory is ever touched.
            path.rmdir()
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        tmp.replace(path)
    except OSError as exc:
        logger.warning(
            "[service_manager] could not write owner registry %s: %s",
            path, exc,
        )


def _owner_entries(plan_dir: Path) -> List[Dict[str, Any]]:
    owners = read_owners(plan_dir).get("owners")
    if not isinstance(owners, list):
        return []
    return [o for o in owners if isinstance(o, dict)]


def register_service_owner(
    plan_dir: Path,
    owner_token: str,
    *,
    current: bool = False,
    pid: Optional[int] = None,
) -> None:
    """Record that ``owner_token`` is running for this plan.

    ``current=True`` marks the round that is *starting services right
    now* — the one whose ledger entries are written with this token.
    Only the round that starts services may claim that role: a caller
    that merely reaps must not steal it, or the next recorded service
    would be stamped with a token its reaper already owns.
    """
    if not owner_token:
        return
    entries = [
        e for e in _owner_entries(plan_dir)
        if str(e.get("token") or "") != owner_token
    ]
    entries.append({
        "token": owner_token,
        "pid": int(pid if pid is not None else os.getpid()),
        "registered_at": datetime.now().isoformat(),
    })
    existing_current = read_owners(plan_dir).get("current_owner")
    _write_owners(plan_dir, {
        "owners": entries,
        "current_owner": owner_token if current else existing_current,
    })


def release_service_owner(plan_dir: Path, owner_token: str) -> None:
    """Deregister ``owner_token``.

    Its ledger entries become reapable by anyone: the round that owned
    them is over, and nobody else will stop them.
    """
    if not owner_token:
        return
    registry = read_owners(plan_dir)
    entries = [
        e for e in _owner_entries(plan_dir)
        if str(e.get("token") or "") != owner_token
    ]
    current = registry.get("current_owner")
    _write_owners(plan_dir, {
        "owners": entries,
        "current_owner": None if current == owner_token else current,
    })


def live_service_owners(plan_dir: Path) -> List[str]:
    """The owner tokens whose owner is still running.

    A registry left behind by a crashed backend names a pid that is
    gone; those tokens are NOT live, so the entries they own are
    reapable. That is what lets the startup sweep clean up after a
    crash instead of skipping the orphans forever.
    """
    live: List[str] = []
    for entry in _owner_entries(plan_dir):
        token = str(entry.get("token") or "")
        if not token:
            continue
        pid = entry.get("pid")
        if isinstance(pid, int) and not _pid_alive(pid):
            continue
        live.append(token)
    return live


def current_service_owner(plan_dir: Path) -> str:
    """The token of the round that is starting services right now.

    ``""`` when there is none, or when the round that claimed it is
    gone. A service recorded without a token belongs to nobody, so
    whoever reaps first may stop it — see :func:`reap_services`, which
    holds those entries back while a round is running.
    """
    token = read_owners(plan_dir).get("current_owner")
    if not isinstance(token, str) or not token:
        return ""
    if token not in live_service_owners(plan_dir):
        return ""
    return token


def release_owners_of_process(
    plan_dir: Path, pid: Optional[int] = None,
) -> List[str]:
    """Deregister the owners this process registered for this plan.

    Returns the tokens that were released. This is the shutdown sweep's
    lever: the process doing the sweeping is going away, so the rounds
    it registered are over — their entries have to become reapable, or
    the backend would exit leaving the services it started holding
    their ports (the C3 promise: no backend-spawned process outlives
    the workflow that spawned it).

    Only the *given* process' owners are released. Another backend
    process running rounds against the same plans tree keeps its
    tokens, and its services stay alive.
    """
    target = int(pid if pid is not None else os.getpid())
    registry = read_owners(plan_dir)
    kept: List[Dict[str, Any]] = []
    released: List[str] = []
    for entry in _owner_entries(plan_dir):
        owner_pid = entry.get("pid")
        if isinstance(owner_pid, int) and owner_pid == target:
            released.append(str(entry.get("token") or ""))
        else:
            kept.append(entry)
    if not released:
        return []
    current = registry.get("current_owner")
    _write_owners(plan_dir, {
        "owners": kept,
        "current_owner": None if current in released else current,
    })
    return released


# ---------------------------------------------------------------------------
# Round pins — "this round is using these services right now"
# ---------------------------------------------------------------------------
#
# The ledger answers "which processes did the backend start for this
# plan?" and the owner registry answers "which *round* started them".
# Both answers are written **after** the services came up, and both are
# keyed on a token, so between them they still left a hole (2026-10-25):
# the plan's api service was started (pid 585, port 58396) and its ledger
# entry came out with ``owner_token: ""`` — the round that started it
# had not registered one — so the next sweep read the entry as an orphan
# and stopped the service three seconds after it became ready, with the
# round's first ``api_test`` still pending.
#
# A **pin** is the same fact written the other way round.  It names the
# processes themselves (pid, process group, boot id, port), it expires
# on its own, and it does not need an owner token to be *effective*: an
# unattributed pin still protects its process until it expires, which is
# exactly the case the owner token could not cover.
#
# The pin file is a sibling of the ledger and of the owner registry, so
# the two module instances (the project's copy of this module and the
# harness' one — see :func:`verification_agent._load_service_manager`)
# share it the same way: through the disk.
#
# The file's shape::
#
#     {
#       "updated_at": "2026-10-25T21:54:08",
#       "pins": [
#         {
#           "name": "api",
#           "pid": 585,
#           "pgid": 585,
#           "boot_id": "585@1750000000",
#           "port": 58396,
#           "declared_port": 18090,
#           "round_token": "run-123-abcdef",
#           "writer_pid": 4242,
#           "created_at": 1750000000.0,
#           "expires_at": 1750007200.0
#         }
#       ]
#     }
#
# ``writer_pid`` is the process that wrote the pin — the round's own
# process.  It is the witness that survives an empty ``round_token``:
# the process is alive, so the service it is using is in use.


def round_pins_path(plan_dir: Path) -> Path:
    """Where a plan's round pins live."""
    return Path(plan_dir) / ROUND_PINS_FILENAME


def read_round_pins(plan_dir: Path) -> List[Dict[str, Any]]:
    """Every pin this plan has, expired ones included.

    A damaged pin file is not a verdict: it reads as "no pins", so a
    corrupt file can never keep a service alive for good.  "Damaged"
    covers a file that is not text at all -- it never raises, because
    the reader is a sweep that runs in another process, and one broken
    file must not take the sweep down with it.
    """
    try:
        data = json.loads(
            round_pins_path(plan_dir).read_text(encoding="utf-8"),
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return []
    pins = data.get("pins") if isinstance(data, dict) else None
    if not isinstance(pins, list):
        return []
    return [pin for pin in pins if isinstance(pin, dict)]


def _write_pins(plan_dir: Path, pins: List[Dict[str, Any]]) -> None:
    """Write the pin file. Never raises — a pin that cannot be written
    costs the protection, not the round."""
    path = round_pins_path(plan_dir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(
                {
                    "updated_at": datetime.now().isoformat(),
                    "pins": list(pins),
                },
                indent=2, ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        tmp.replace(path)
    except OSError as exc:
        logger.warning(
            "[service_manager] could not write round pins %s: %s", path, exc,
        )


def _pin_is_live(pin: Dict[str, Any], *, now: Optional[float] = None) -> bool:
    """Whether a pin has not expired yet.

    A pin without a readable expiry is **not** live: it cannot be
    trusted to end, and a pin that never ends would keep a service
    alive for good.
    """
    moment = time.time() if now is None else now
    try:
        expires_at = float(pin.get("expires_at"))
    except (TypeError, ValueError):
        return False
    return expires_at > moment


def live_round_pins(
    plan_dir: Path, *, now: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """The pins of this plan that have not expired."""
    moment = time.time() if now is None else now
    return [
        pin for pin in read_round_pins(plan_dir)
        if _pin_is_live(pin, now=moment)
    ]


def _pin_boot_id(pid: Any, start_epoch: Any = None) -> str:
    """A process identity that survives PID reuse.

    ``pid@start_epoch`` — the same shape the verification agent binds a
    service with.  A pin that carried only a pid would protect a
    stranger that inherited the number.
    """
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return ""
    epoch = start_epoch
    if epoch is None:
        epoch = _process_start_epoch(pid_int)
    try:
        return f"{pid_int}@{int(float(epoch))}"
    except (TypeError, ValueError):
        return str(pid_int)


def _runtimes_of(runtimes: Any) -> List[ServiceRuntime]:
    """The runtimes a pin call was given, whatever shape they came in."""
    if runtimes is None:
        return []
    if hasattr(runtimes, "runtimes"):
        runtimes = runtimes.runtimes
    if isinstance(runtimes, dict):
        candidates = list(runtimes.values())
    else:
        candidates = list(runtimes)
    return [r for r in candidates if r is not None]


def _keep_the_later_expiry(
    plan_dir: Path, round_token: str, pins: List[Dict[str, Any]],
) -> None:
    """Never shorten a protection that has already been granted.

    A pin is a promise made to **another process**: "this process is
    protected until then".  A round that pins the same process again
    with a **shorter** lifetime must not take part of that promise
    back -- the entry that is already there was written with a longer
    lifetime, and shortening it would end the protection of a service
    that is still in use.

    The expiry only ever moves **forward**.  A shorter lifetime is not
    a ceiling; it is only what an entry gets when it is written for the
    first time.

    The old entry is the one of the **same round** and the **same
    process** -- a pin of another round speaks for another round, and a
    pid alone is not an identity -- so the promise that is kept is the
    promise that was made for this round's process.

    Only the expiry is carried over.  Every other field of the entry is
    what this round knows about the process now.
    """
    token = str(round_token or "")
    later: Dict[Tuple[str, int], float] = {}
    for pin in read_round_pins(plan_dir):
        if str(pin.get("round_token") or "") != token:
            continue
        try:
            pid = int(pin.get("pid"))
        except (TypeError, ValueError):
            continue
        try:
            expires_at = float(pin.get("expires_at"))
        except (TypeError, ValueError):
            continue
        key = (token, pid)
        if expires_at > later.get(key, float("-inf")):
            later[key] = expires_at
    for pin in pins:
        try:
            pid = int(pin.get("pid"))
        except (TypeError, ValueError):
            continue
        old_expires_at = later.get((token, pid))
        if old_expires_at is None:
            continue
        try:
            new_expires_at = float(pin.get("expires_at"))
        except (TypeError, ValueError):
            continue
        if old_expires_at > new_expires_at:
            pin["expires_at"] = old_expires_at


def pin_services_for_round(
    plan_dir: Path,
    round_token: str,
    runtimes: Any,
    ttl_sec: float = DEFAULT_ROUND_PIN_TTL_SECONDS,
) -> Optional[Path]:
    """Pin the services this round is using, so that no reap stops them.

    Why a pin at all (2026-10-25)
    ---------------------------
    The 2026-10-24 round started the plan's api service (pid 585, port
    58396) and three seconds later a sweep stopped it: the ledger entry
    named the process but carried no owner token, so the sweep read the
    entry as an orphan.  The round's first ``api_test`` then found a
    refused connection.

    A pin says the same thing in a way that does not depend on a token:
    it names the processes themselves, and it expires on its own.  So an
    unattributed pin — one written by a round that never registered an
    owner — still protects the service until it expires.

    ``runtimes`` is a :class:`ServiceRuntimeMap` or any iterable of
    :class:`ServiceRuntime`.  Only the services that are **ready** are
    pinned: a service that failed to come up may have left a half-started
    process behind, and that process is an orphan to reap, not an
    instance in use.

    The pins of the other rounds are kept — the rounds of one plan share
    one plan directory — and the pins of *this* round are replaced, so a
    round that starts services again refreshes its own protection
    instead of stacking a second copy of it.

    Refreshing never **shortens** the protection.  A pin is a promise
    made to another process — "this process is protected until then" —
    and a refresh that pulled the expiry backwards would take protection
    back that was already granted, ending the protection of a service
    that is still in use.  The expiry only ever moves forward: a shorter
    lifetime is not a ceiling, it is only what an entry gets when it is
    written for the first time.

    Returns the path of the pin file, or ``None`` when there was nothing
    to pin.  Never raises: a pin that cannot be written costs the
    protection, not the round.
    """
    plan_dir = Path(plan_dir)
    token = str(round_token or "")
    now = time.time()
    try:
        ttl = float(ttl_sec)
    except (TypeError, ValueError):
        ttl = DEFAULT_ROUND_PIN_TTL_SECONDS
    expires_at = now + max(ttl, 0.0)

    pins: List[Dict[str, Any]] = []
    for runtime in _runtimes_of(runtimes):
        pid = getattr(runtime, "pid", None)
        if not pid or not getattr(runtime, "ready", False):
            continue
        port = getattr(runtime, "port", None)
        declared = getattr(runtime, "declared_port", None)
        pins.append({
            "name": str(getattr(runtime, "name", "") or ""),
            "pid": int(pid),
            "pgid": getattr(runtime, "pgid", None),
            "boot_id": _pin_boot_id(
                pid, getattr(runtime, "start_epoch", None),
            ),
            "port": int(port) if isinstance(port, int) else None,
            "declared_port": (
                int(declared) if isinstance(declared, int) else None
            ),
            "round_token": token,
            "writer_pid": os.getpid(),
            "created_at": now,
            "expires_at": expires_at,
        })
    if not pins:
        return None

    kept = [
        pin for pin in read_round_pins(plan_dir)
        if str(pin.get("round_token") or "") != token
        and _pin_is_live(pin, now=now)
    ]
    _keep_the_later_expiry(plan_dir, token, pins)
    _write_pins(plan_dir, kept + pins)
    return round_pins_path(plan_dir)


def unpin_services_for_round(plan_dir: Path, round_token: str) -> int:
    """Drop the pins one round wrote.  Returns how many were dropped.

    The file is removed when the last pin goes, so a plan that is not
    running services leaves nothing behind.
    """
    plan_dir = Path(plan_dir)
    token = str(round_token or "")
    pins = read_round_pins(plan_dir)
    kept = [
        pin for pin in pins
        if str(pin.get("round_token") or "") != token
    ]
    if len(kept) == len(pins):
        return 0
    path = round_pins_path(plan_dir)
    if not kept:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.warning(
                "[service_manager] could not remove round pins %s: %s",
                path, exc,
            )
        return len(pins) - len(kept)
    _write_pins(plan_dir, kept)
    return len(pins) - len(kept)


def _pin_matches_process(pin: Dict[str, Any], pid: Any) -> bool:
    """Whether the pin names this exact process.

    The boot id has to agree as well: a pid alone is not an identity,
    because the number is recycled.  The comparison carries the same
    2-second tolerance the PID-reuse check uses — ``ps -o lstart=`` has
    1-second granularity, and the two readings can straddle a tick.
    """
    try:
        pin_pid = int(pin.get("pid"))
    except (TypeError, ValueError):
        return False
    try:
        wanted = int(pid)
    except (TypeError, ValueError):
        return False
    if pin_pid != wanted:
        return False
    boot_id = str(pin.get("boot_id") or "")
    if "@" not in boot_id:
        return True
    epoch = _process_start_epoch(pin_pid)
    if epoch is None:
        # The process is gone (or ``ps`` is unavailable) — not evidence
        # that the number was recycled.
        return True
    try:
        pinned_epoch = float(boot_id.split("@", 1)[1])
    except (TypeError, ValueError):
        return True
    return abs(float(epoch) - pinned_epoch) <= 2.0


def _pin_covers_entry(
    entry: Dict[str, Any], pins: List[Dict[str, Any]],
) -> Optional[int]:
    """The index of the pin that names the process this ledger entry
    describes, or ``None``.

    Three ways to match, in order of how much they prove: the pid, the
    process group, and the port.  The order is the point: a pin that
    names the entry's **process** is the one that speaks for it, and a
    pin that only shares the port is the weakest witness — it must not
    win over the pin that names the process.

    It matters because the rounds of one plan share one plan directory:
    the pin of the round before is still in the file, and it names a
    process of its own.  Matched by port first, it would shield the
    next round's service, and that service would outlive the round that
    started it.

    The port is compared with the port — the port the process actually
    serves — and not with the *declared* one: a round that had to
    relocate serves somewhere else, and the pin of the round that holds
    the declared port says nothing about it.
    """
    entry_pid = entry.get("pid")
    entry_pgid = entry.get("pgid")
    try:
        entry_port = int(entry.get("port"))
    except (TypeError, ValueError):
        entry_port = None

    for index, pin in enumerate(pins):
        if entry_pid and _pin_matches_process(pin, entry_pid):
            return index
    for index, pin in enumerate(pins):
        pin_pgid = pin.get("pgid")
        if entry_pgid and pin_pgid:
            try:
                if int(entry_pgid) == int(pin_pgid):
                    return index
            except (TypeError, ValueError):
                pass
    if entry_port is not None:
        for index, pin in enumerate(pins):
            pin_port = pin.get("port")
            if pin_port is None:
                continue
            try:
                if int(pin_port) == entry_port:
                    return index
            except (TypeError, ValueError):
                continue
    return None


def _pin_is_releasable(
    pin: Dict[str, Any],
    plan_dir: Path,
    caller_token: str = "",
) -> bool:
    """Whether this reap may act on a pinned process.

    Four cases, and only four:

      * the process the pin names is **gone**.  A pin protects a
        process; when that process is gone there is nothing left to
        protect, and a spent pin must not go on shielding whatever
        lands on the port next.
      * the reaper **is** the round that pinned the service — its own
        exit reap.  The round is over, so the pin goes with it.
      * the round that pinned the service is **gone**: its token is not
        among the live owners any more.  The pin is then a leftover of a
        finished (or crashed) round, and nothing else would ever
        release it.
      * the pin carries **no** round token, and the process that wrote
        it is dead.  An unattributed pin of a live process stays: that
        is the production case — the round was never attributed to
        anybody, and stopping its service is the 2026-10-25 defect.

    An unattributed pin of a *live* process is releasable by nobody: its
    round cannot be identified, so nobody may claim it.  It expires on
    its own instead.
    """
    pin_pid = pin.get("pid")
    if pin_pid is not None:
        try:
            if not _pid_alive(int(pin_pid)):
                return True
        except (TypeError, ValueError):
            pass
    token = str(pin.get("round_token") or "")
    if token:
        if caller_token and token == caller_token:
            return True
        try:
            live = set(live_service_owners(plan_dir))
        except Exception:  # noqa: BLE001 - a damaged registry is not a verdict
            live = set()
        return token not in live
    writer = pin.get("writer_pid")
    try:
        writer_pid = int(writer)
    except (TypeError, ValueError):
        return False
    return not _pid_alive(writer_pid)


def _pin_is_in_use(
    pin: Dict[str, Any], plan_dir: Path, caller_token: str = "",
) -> bool:
    """Whether this pin still protects its process."""
    return not _pin_is_releasable(pin, plan_dir, caller_token)


def _release_pins(
    plan_dir: Path,
    pins: List[Dict[str, Any]],
    released: set,
    caller_token: str = "",
) -> None:
    """Drop the pins this reap may drop.

    A pin goes when the process it names is being stopped, and when the
    round that wrote it is over — the round's own exit reap drops all
    of that round's pins, so a finished round leaves nothing behind.
    """
    keep: List[Dict[str, Any]] = []
    changed = False
    for index, pin in enumerate(pins):
        if index in released:
            changed = True
            continue
        if caller_token and str(pin.get("round_token") or "") == caller_token:
            changed = True
            continue
        keep.append(pin)
    if not changed:
        return
    if not keep:
        # Nothing is pinned any more — the file goes with it, so a plan
        # that is not running services leaves nothing behind.
        try:
            round_pins_path(plan_dir).unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.warning(
                "[service_manager] could not remove round pins %s: %s",
                round_pins_path(plan_dir), exc,
            )
        return
    _write_pins(plan_dir, keep)


# ---------------------------------------------------------------------------
# Address events — "how did this address come about?"
# ---------------------------------------------------------------------------
#
# The ledger records the address a service ended up on.  It does **not**
# record how it got there, and on 2026-10-24 that gap cost a whole
# round: the request went to port 51725, and neither the verification
# log nor the server log said where that number came from.  The declared
# port, the port the round was relocated to and the port it finally used
# each existed for a while, and none of them left a trace — so there was
# no way to tell who rewrote the address and when.
#
# So every address decision is written down as it happens, in one file
# per plan: ``logs/service_address_events.jsonl``.  One JSON object per
# line, appended.  The whole chain under one run is one file read.
#
# Two rules make the file worth reading:
#
#   * **The event is written before the state it describes.**  The
#     ``bound`` event goes to disk before the ledger names the address,
#     so a reader never finds an address in the ledger that the event
#     stream does not explain.
#   * **A broken log never costs a round.**  A failed write is one line
#     on stderr; the round carries on.


def address_events_path(plan_dir: Path) -> Path:
    """Where a plan's address event stream lives."""
    return Path(plan_dir) / ADDRESS_EVENTS_DIRNAME / ADDRESS_EVENTS_FILENAME


#: The round that is starting services right now (2026-10-25,
#: repair-r1-25).  A context variable rather than a parameter: the
#: address events are written by the code that *picks* the address, and
#: that code is reached from several places whose signatures other code
#: (and the tests) rely on.  The context is also per-thread, so two
#: rounds of one plan cannot write into each other's stream.
_ADDRESS_EVENT_CONTEXT: ContextVar[Optional[Dict[str, Any]]] = ContextVar(
    "pdt_service_address_event_context", default=None,
)


@contextmanager
def address_event_context(
    plan_dir: Optional[Path],
    *,
    run_id: str = "",
    round_token: str = "",
    declared_port: Optional[int] = None,
):
    """The round that is starting services right now, as ambient context.

    Yields the context it installed.  ``declared_port`` is the port the
    plan asked for, when it differs from the one the service was
    actually started on — a relocation is the case where it does.
    """
    ctx: Dict[str, Any] = {
        "plan_dir": plan_dir,
        "run_id": str(run_id or ""),
        "round_token": str(round_token or ""),
        "declared_port": declared_port,
    }
    token = _ADDRESS_EVENT_CONTEXT.set(ctx)
    try:
        yield ctx
    finally:
        _ADDRESS_EVENT_CONTEXT.reset(token)


def record_address_event(
    plan_dir: Path,
    event: str,
    *,
    run_id: str = "",
    round_token: str = "",
    old_port: Optional[int] = None,
    new_port: Optional[int] = None,
    declared_port: Optional[int] = None,
    pid: Optional[int] = None,
    boot_id: str = "",
    reason: str = "",
) -> bool:
    """Append one address event to the plan's stream.

    Never raises.  A failed write costs one line on stderr and returns
    ``False`` — a round must not die because its log could not be
    written.
    """
    payload: Dict[str, Any] = {
        "ts": datetime.now().isoformat(),
        "run_id": str(run_id or ""),
        "round_token": str(round_token or ""),
        "event": str(event or ""),
        "old_port": old_port,
        "new_port": new_port,
        "declared_port": declared_port,
        "pid": pid,
        "boot_id": str(boot_id or ""),
        "reason": str(reason or ""),
    }
    path = address_events_path(plan_dir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        with path.open("a", encoding="utf-8") as fp:
            fp.write(line + "\n")
    except (OSError, TypeError, ValueError) as exc:
        print(
            "[service_manager] could not write address event "
            f"{event!r} to {path}: {exc}",
            file=sys.stderr,
        )
        return False
    return True


def read_address_events(plan_dir: Path) -> List[Dict[str, Any]]:
    """Read a plan's address event stream.

    A line that is not a JSON object is skipped rather than fatal: one
    torn line must not hide the events around it.
    """
    path = address_events_path(plan_dir)
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return []
    events: List[Dict[str, Any]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(payload, dict):
            events.append(payload)
    return events


def boot_id_of(pid: Any, start_epoch: Any = None) -> str:
    """A process identity that survives PID reuse (``pid@start_epoch``).

    The public face of :func:`_pin_boot_id`, for callers outside this
    module that have to name a process in the address stream.
    """
    return _pin_boot_id(pid, start_epoch)


def _emit_address_event(
    runtime: Optional[ServiceRuntime],
    plan_dir: Optional[Path],
    event: str,
    *,
    run_id: str = "",
    round_token: str = "",
    old_port: Optional[int] = None,
    new_port: Optional[int] = None,
    declared_port: Optional[int] = None,
    pid: Optional[int] = None,
    boot_id: str = "",
    reason: str = "",
) -> bool:
    """Write one event, and remember that this runtime wrote it.

    The runtime's own set is what keeps the stream free of duplicates:
    the same address is written by the code that allocated it and — when
    the ensure step did not know the plan directory — by the code that
    records the ledger.  The second writer sees the first one's mark
    and stays quiet.

    A runtime is marked only when the write actually happened, so a
    failed write can be retried by whoever writes next.
    """
    if plan_dir is None:
        return False
    if runtime is not None:
        if event in runtime.address_events:
            return True
        if pid is None:
            pid = runtime.pid
        if not boot_id:
            boot_id = _pin_boot_id(runtime.pid, runtime.start_epoch)
    ok = record_address_event(
        plan_dir, event,
        run_id=run_id, round_token=round_token,
        old_port=old_port, new_port=new_port, declared_port=declared_port,
        pid=pid, boot_id=boot_id, reason=reason,
    )
    if ok and runtime is not None:
        runtime.address_events.add(event)
    return ok


def _record_round_address_events(
    plan_dir: Path,
    run_id: str,
    round_token: str,
    runtime_map: ServiceRuntimeMap,
) -> None:
    """Write down every address decision this round made.

    Called **before** the ledger is written: the event stream is the
    record of how the address came about, the ledger is the state that
    came out of it, and the state must never be ahead of the record.

    The events the ensure step already wrote (when it knew the plan
    directory) are not written a second time.
    """
    for name in sorted(runtime_map.runtimes):
        runtime = runtime_map.runtimes[name]
        if runtime is None:
            continue
        port = runtime.port
        declared = (
            runtime.declared_port
            if runtime.declared_port is not None else port
        )
        moved = (
            runtime.declared_port is not None
            and runtime.declared_port != port
        )
        # 2026-10-25 (repair-r1-29): every port the relocation tried is
        # recorded — including the ones that did not work.  A
        # relocation that gave up has no pid and no allocation of its
        # own, so this is the only place its chain exists; without it
        # the candidate ports are the ones nobody can account for.
        for candidate in getattr(runtime, "candidate_ports", None) or []:
            key = f"relocate_attempt:{int(candidate)}"
            if key in runtime.address_events:
                continue
            ok = record_address_event(
                plan_dir, "relocate_attempt",
                run_id=run_id, round_token=round_token,
                old_port=None, new_port=int(candidate),
                declared_port=declared,
                pid=None, boot_id="",
                reason=(
                    f"candidate port {candidate} tried for service {name!r} "
                    f"after the declared port {declared} turned out to be "
                    f"held by a process that is not this service"
                ),
            )
            if ok:
                runtime.address_events.add(key)
        if runtime.origin == "adopted":
            _emit_address_event(
                runtime, plan_dir, "reused",
                run_id=run_id, round_token=round_token,
                old_port=None, new_port=port, declared_port=declared,
                reason=(
                    f"adopted a live listener already on port {port} "
                    f"for service {name!r}"
                ),
            )
            continue
        if not runtime.pid:
            # Nothing was started on this address — a service that
            # refused to start has taken no port, and there is no
            # allocation to record.
            continue
        _emit_address_event(
            runtime, plan_dir, "allocated",
            run_id=run_id, round_token=round_token,
            old_port=None, new_port=port, declared_port=declared,
            reason=f"started service {name!r} on port {port}",
        )
        if moved:
            _emit_address_event(
                runtime, plan_dir, "relocated",
                run_id=run_id, round_token=round_token,
                old_port=runtime.declared_port, new_port=port,
                declared_port=declared,
                reason=(
                    f"service {name!r} was moved off the declared port "
                    f"{runtime.declared_port}"
                ),
            )

    # The bound address is the one the ledger is about to name.
    for name in sorted(runtime_map.runtimes):
        runtime = runtime_map.runtimes[name]
        if runtime is None:
            continue
        if not (runtime.spawned_by_ac and runtime.pid):
            continue
        declared = (
            runtime.declared_port
            if runtime.declared_port is not None else runtime.port
        )
        _emit_address_event(
            runtime, plan_dir, "bound",
            run_id=run_id, round_token=round_token,
            old_port=None, new_port=runtime.port, declared_port=declared,
            reason=(
                f"service {name!r} is bound to port {runtime.port} "
                f"for this round"
            ),
        )


# ---------------------------------------------------------------------------
# Process events — the watcher that notices a service is gone
# ---------------------------------------------------------------------------
#
# The address stream above answers "where did this port come from".
# This stream answers a different question: "is the process behind it
# still there?".
#
# Why it had to be added (2026-10-26, repair-r1-47)
# -----------------------------------------------
# The 2026-10-26 round brought its api service up at 02:21:49 and
# recorded it as ready.  Two seconds later the service logged
# ``shutdown complete`` and was gone.  **Nothing in the round recorded
# it.**  The first thing that noticed was a VP at 02:25:01 finding the
# port refused — two minutes and forty-four seconds after the service
# had actually died.  The round before had the same shape (21:44 and
# 21:54 on 2026-10-24), and the round before that one as well: three
# rounds in a row, and not one event anywhere.
#
# The gap was structural, not accidental.  Nothing in this module
# watched the process it had started.  Readiness was a question asked
# **once**, at start-up; after that the runtime was a record of a past
# observation, and it kept saying "ready" long after the process it
# described had exited.  A round that cannot see the death cannot
# report it, cannot explain it, and cannot ask for the service to be
# brought back.
#
# What the watcher does
# ---------------------
# One light thread per spawned service polls the child process, and
# when the child is gone the round:
#
#   * writes a ``service_process_exited`` event carrying the facts
#     that explain the death (pid, port, return code, signal, how long
#     it lived, which round it belonged to);
#   * marks the runtime **dead**, so it stops being an address the
#     moment it stops being one.
#
# What the watcher deliberately does **not** do is keep the service
# alive.  Nothing here can: the process was killed from outside, and
# the honest answer to "the service died" is "the service died", not a
# promise this module cannot keep.
#
# The watcher ends with the process it watches — one thread per
# service, alive exactly as long as the service is, never a resident
# of the backend.


def process_events_path(plan_dir: Path) -> Path:
    """Where a plan's process event stream lives."""
    return Path(plan_dir) / ADDRESS_EVENTS_DIRNAME / PROCESS_EVENTS_FILENAME


def record_process_event(
    plan_dir: Path,
    event: str,
    *,
    pid: Optional[int] = None,
    port: Optional[int] = None,
    returncode: Optional[int] = None,
    exit_signal: Optional[int] = None,
    started_at: float = 0.0,
    exited_at: float = 0.0,
    uptime_sec: float = 0.0,
    round_token: str = "",
    reason: str = "",
) -> bool:
    """Append one process event to the plan's stream.

    Never raises.  A failed write costs one line on stderr and returns
    ``False`` — a round must not die because its log could not be
    written.  The watcher is called from a thread nobody is waiting
    for, so an exception here would be lost, not reported.
    """
    payload: Dict[str, Any] = {
        "ts": datetime.now().isoformat(),
        "event": str(event or ""),
        "pid": pid,
        "port": port,
        "returncode": returncode,
        "exit_signal": exit_signal,
        "started_at": float(started_at or 0.0),
        "exited_at": float(exited_at or 0.0),
        "uptime_sec": round(float(uptime_sec or 0.0), 3),
        "round_token": str(round_token or ""),
        "reason": str(reason or ""),
    }
    path = process_events_path(plan_dir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        with path.open("a", encoding="utf-8") as fp:
            fp.write(line + "\n")
    except (OSError, TypeError, ValueError) as exc:
        print(
            "[service_manager] could not write process event "
            f"{event!r} to {path}: {exc}",
            file=sys.stderr,
        )
        return False
    return True


def read_process_events(plan_dir: Path) -> List[Dict[str, Any]]:
    """Read a plan's process event stream.

    A line that is not a JSON object is skipped rather than fatal: one
    torn line must not hide the events around it.
    """
    path = process_events_path(plan_dir)
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return []
    events: List[Dict[str, Any]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(payload, dict):
            events.append(payload)
    return events


def exit_signal_of(returncode: Optional[int]) -> Optional[int]:
    """The signal that killed a process, in the positive form.

    ``None`` when the process was not killed by a signal.

    Two conventions are in play, and a service started through
    ``bash -lc`` meets both:

      * the process itself died from the signal — the operating system
        reports a **negative** status, ``-15`` for SIGTERM;
      * the shell that was in charge reported the death the way shells
        report it — as the exit code ``128 + signal``, so ``143`` for
        SIGTERM.

    A reader asking "which signal" should not have to know which of
    the two the shell in front of the service happened to be, so both
    are read as the signal they mean.  The ambiguity is inherent (a
    program that exits with 143 on purpose looks the same), and the
    cost of reading it the other way is a death the log cannot
    explain.
    """
    if returncode is None:
        return None
    try:
        code = int(returncode)
    except (TypeError, ValueError):
        return None
    if code < 0:
        return -code
    if 128 < code < 256:
        return code - 128
    return None


def _describe_exit(returncode: Optional[int], stopped: bool) -> str:
    """One line saying what the exit was, in words."""
    if stopped:
        return "stopped by the round"
    signal_number = exit_signal_of(returncode)
    if signal_number is not None:
        return f"killed by signal {signal_number}"
    if returncode is None:
        return "the process is gone"
    if returncode == 0:
        return "exited with code 0"
    return f"exited with code {returncode}"


def _watch_service_process(
    runtime: ServiceRuntime,
    proc: subprocess.Popen,
    *,
    plan_dir: Optional[Path],
    round_token: str,
    poll_interval: float = _PROCESS_WATCH_INTERVAL,
    done: Optional[threading.Event] = None,
) -> None:
    """Poll *proc* until it exits, then say how it died.

    Runs in its own thread (see :func:`_start_process_watcher`) and
    never raises: a watcher that crashed would take the observation
    with it, and an observation that cannot be recorded is the thing
    this watcher exists to prevent.

    The exit is recorded **and** applied to the runtime.  The recording
    is what a reader of the round's log sees; the application is what
    stops the dead runtime from being handed out as an address.  The
    recording comes first (2026-11-13): a runtime whose ``exit`` is set
    has already been written to the plan's event stream, so a reader
    that waits for the death and then reads the log never finds the
    log empty.

    The recording comes **first**.  A reader that sees the runtime say
    the service is dead must be able to read the event that says how it
    died; the other order leaves a window in which the round announces
    a death that is not on disk yet, and a reader that looks in that
    window sees no death at all.

    *done* is set when the watcher is finished.  The stop path waits on
    it (see :func:`stop_service`), and it is set even when the watcher
    failed: a stop must not wait for something that will not come.
    """
    try:
        while True:
            try:
                code = proc.poll()
            except Exception:  # noqa: BLE001 - a poll never raises in practice
                code = None
            if code is not None:
                break
            time.sleep(poll_interval)

        exited_at = time.time()
        started_at = float(runtime.start_epoch or exited_at)
        exit_signal = exit_signal_of(code)
        exit_info = ProcessExit(
            pid=runtime.pid,
            port=runtime.port,
            returncode=code,
            exit_signal=exit_signal,
            started_at=started_at,
            exited_at=exited_at,
            uptime_sec=max(0.0, exited_at - started_at),
            round_token=round_token,
            reason=_describe_exit(code, runtime.stopped),
        )
        # The runtime is the state machine: the moment the process is
        # gone, the runtime stops saying the service is ready.  Nothing
        # else has to be told — every reader of the runtime sees the
        # same fact.
        runtime.ready = False
        if not runtime.failure_reason:
            runtime.failure_reason = exit_info.reason
        # The death is written down **before** it is published.  The
        # runtime says "this service is gone, and here is why"; the
        # event stream is the durable proof of that.  A reader that
        # has seen the first must be able to read the second -- the
        # other order leaves a window in which the round announces a
        # death it cannot point at, and that window is exactly the
        # silence this watcher exists to end (2026-10-26).
        #
        # The exit is **recorded** before it is **published** (2026-11-13).
        # A reader that waits for ``runtime.exit`` and then reads the
        # plan's event stream must not find an empty stream: the
        # publication used to come first, so a reader could see the
        # death before it was written down.  The append is the slow half
        # (it touches the disk), and the load of a CI runner widens that
        # window from microseconds into milliseconds — wide enough to
        # fall into, which is how a test that was green on a developer
        # machine went red on the runner.
        try:
            if plan_dir is not None:
                record_process_event(
                    plan_dir, PROCESS_EVENT_EXITED,
                    pid=exit_info.pid, port=exit_info.port,
                    returncode=exit_info.returncode, exit_signal=exit_info.exit_signal,
                    started_at=exit_info.started_at, exited_at=exit_info.exited_at,
                    uptime_sec=exit_info.uptime_sec, round_token=exit_info.round_token,
                    reason=exit_info.reason,
                )
        finally:
            # Published last, and published even when the append failed:
            # a death that was never published would keep the runtime
            # looking alive for the rest of the round.  A failed write
            # does not change that -- a round must not keep pretending a
            # dead service is alive because its log could not be written.
            runtime.exit = exit_info
    finally:
        if done is not None:
            done.set()


def _start_process_watcher(
    runtime: ServiceRuntime,
    proc: subprocess.Popen,
    *,
    plan_dir: Optional[Path],
    round_token: str,
) -> Optional[threading.Thread]:
    """Start the thread that watches *proc* for *runtime*.

    The thread is a daemon and it ends with the process it watches, so
    a round that starts twenty services leaves twenty short-lived
    threads behind — not twenty permanent residents of the backend.

    ``None`` when there is nothing to watch: a handle that is not a
    real child process (see :data:`_REAL_POPEN`) has no process behind
    it, and a thread polling it would never end.
    """
    if not isinstance(proc, _REAL_POPEN):
        return None
    # The watcher announces its own end (2026-11-01, repair-r1-01).  The
    # stop path waits for it, so that a stop never returns while the
    # thread that watches the service is still running -- a thread that
    # outlives its test is a defect the suite refuses, and it fails on
    # an unrelated test at an unrelated moment.
    done = threading.Event()
    runtime.watcher_done = done
    thread = threading.Thread(
        target=_watch_service_process,
        args=(runtime, proc),
        kwargs={
            "plan_dir": plan_dir,
            "round_token": round_token,
            "done": done,
        },
        name=f"pdt-service-watch-{runtime.name}-{runtime.pid}",
        daemon=True,
    )
    try:
        thread.start()
    except RuntimeError as exc:  # pragma: no cover - defensive
        logger.warning(
            "[service_manager] could not start the watcher for %s: %s",
            runtime.name, exc,
        )
        # No watcher means no watcher to wait for.
        done.set()
        return None
    # The runtime keeps the handle, so a stop can wait for the watcher to
    # end (see :func:`_wait_for_watcher`).  A watcher nobody can wait for
    # is a thread that outlives the round that started it.
    try:
        runtime.watcher = thread
    except Exception:  # noqa: BLE001 - a runtime that refuses the field
        logger.debug(
            "[service_manager] the runtime of %s kept no watcher handle",
            runtime.name,
        )
    return thread


# ---------------------------------------------------------------------------
# Ledger (written here, acted upon by C3)
# ---------------------------------------------------------------------------


def ledger_path(plan_dir: Path) -> Path:
    """Path of the unified process ledger inside ``plan_dir``.

    Delegated rather than spelled out here, so the two modules cannot
    drift apart and end up writing to different files.
    """
    return process_ledger.ledger_path(plan_dir)


def record_runtimes(
    plan_dir: Path,
    plan_id: str,
    runtime_map: ServiceRuntimeMap,
    *,
    project_dir: Path,
    round_number: int = 0,
    owner_token: str = "",
) -> Optional[Path]:
    """Persist who this round started, so it can be reaped later.

    Only services **this process spawned** are recorded. Adopted
    listeners are deliberately excluded: they were running before AC
    touched them, so the backend must not claim ownership of them and C3 must
    not kill them on exit.

    The record goes into the unified process ledger as one
    ``vp_service`` spawn record per service — the same ledger the
    executor, the sub-agents and the tools write to. The service's own
    details (name, port, log path, the reap opt-out) ride along with
    the record, because the reap needs them and the ledger is the only
    file left to read them from.

    Returns the ledger's path, or ``None`` when there was nothing to
    record — a round that started no service of its own leaves no file
    behind.

    Every entry carries the ``owner_token`` of the round that started
    it (2026-10-24), so a reap can tell "mine" from "a round that is
    still running". When no token is passed, the round that registered
    itself as the current owner of this plan is used — the ledger is
    written by the *project's* copy of this module
    (:func:`verification_agent._load_service_manager`), so the token
    cannot be threaded through every caller; the registry file beside
    the ledger is what the two module instances share.

    Entries another round owns are kept: that owner reaps them when it
    exits. Dropping them here would leave those processes holding their
    ports with nothing left in the ledger to stop them.

    The round also **pins** the services it started (2026-10-25,
    repair-r1-23).  The ledger says *which* processes we started; the
    pin says *that this round is using them right now*, and it does not
    depend on the owner token — which is what was empty on 2026-10-24,
    when a sweep read the plan's api service (pid 585) as an orphan and
    stopped it three seconds after it came up.  The pin is written
    here, right after the ledger, because this is the one place that
    runs immediately after the round's ``ensure`` succeeded and knows
    the plan directory.

    Never raises — a ledger write failure costs the exit-time reap of
    one round, which is strictly better than aborting the round.
    """
    spawned = [
        r for r in runtime_map.runtimes.values()
        if r.spawned_by_ac and r.pid
    ]
    token = owner_token or current_service_owner(plan_dir)
    for runtime in spawned:
        runtime.owner_token = token
    # The address record goes down **before** the ledger (2026-10-25,
    # repair-r1-25).  The ledger says which address the round ended up
    # on; the event stream says how it got there, and the state must
    # never be ahead of the record.  This is also the one place that
    # knows the plan directory in production — the ensure step runs
    # without it — so it is what makes the chain complete there.
    _record_round_address_events(
        plan_dir, plan_id or Path(plan_dir).name, token, runtime_map,
    )
    if not spawned:
        return None
    owner_pid = os.getpid()
    path = ledger_path(plan_dir)
    try:
        for runtime in spawned:
            record = runtime.to_process_record(
                plan_id, owner_pid=owner_pid,
            )
            # ``record_event`` rather than ``record_spawn``: the spawn
            # event carries the service's own details next to the
            # record, and ``record_spawn`` writes the record alone.
            # The event is otherwise the one ``record_spawn`` writes, so
            # the unified fold reads it the same way.
            process_ledger.record_event(
                plan_dir,
                process_ledger.EVENT_SPAWN,
                terminal=False,
                pid=record.pid,
                role=record.role,
                plan_id=plan_id,
                project_dir=str(project_dir),
                round=round_number,
                record=record.to_dict(),
                # The service view this event contributes — the same key
                # the retired whole-file ledger used, so a reader that
                # only knows the old format finds what it needs in the
                # new file.  The entry carries the round's owner token,
                # so a reap can still tell "mine" from "a round that is
                # still running" out of the one ledger.
                services=[runtime.to_dict()],
            )
    except (OSError, ValueError) as exc:
        logger.warning(
            "[service_manager] could not write service ledger %s: %s",
            path, exc,
        )
        return None
    # The round is *using* these services now — pin them, so a sweep
    # that cannot see the round does not stop them mid-verification.
    pin_services_for_round(plan_dir, token, spawned)
    return path


def record_runtime(
    plan_dir: Path,
    plan_id: str,
    runtime: ServiceRuntime,
    *,
    project_dir: Path,
    round_number: int = 0,
) -> Optional[Path]:
    """Add (or replace) ONE runtime in the plan's ledger.

    :func:`record_runtimes` records every service the round started,
    which is right for the round-start preflight — one shot, every
    service — and wrong for a mid-round relaunch: that one would drop
    every other service the round owns, and they would never be
    reaped. This records the one instead: the entry for the same
    (name, port) is replaced, the rest are kept.

    The record goes into the **unified process ledger** as one
    ``vp_service`` spawn event — the same ledger the executor, the
    sub-agents and the tools write to.  One file, one answer to "which
    pid does this plan own": a second ledger would be a second answer,
    and the sweep that collects orphans only ever knew one of them.

    Replacing the entry means the old process is gone: the relaunch
    stopped it before the new one took the port, and the ledger has to
    stop claiming a process that is no longer running.

    Never raises, for the same reason :func:`record_runtimes` never
    raises — a ledger write failure costs the exit-time reap of one
    service.
    """
    if not runtime.pid:
        return None
    plan_dir = Path(plan_dir)
    path = ledger_path(plan_dir)
    try:
        record = runtime.to_process_record(
            plan_id or plan_dir.name, owner_pid=os.getpid(),
        )
        # The entry this one replaces: the same service on the same
        # port.  Its process is gone — the relaunch stopped it — so the
        # ledger is told, rather than going on claiming it.
        for entry in _ledger_service_entries(plan_dir):
            if (str(entry.get("name") or "") != runtime.name
                    or entry.get("port") != runtime.port):
                continue
            old_pid = _entry_pid(entry)
            if old_pid is None or old_pid == runtime.pid:
                continue
            process_ledger.record_exit(
                plan_dir, old_pid,
                detail="the service was replaced by a relaunch",
            )
        process_ledger.record_event(
            plan_dir,
            process_ledger.EVENT_SPAWN,
            terminal=False,
            pid=record.pid,
            role=record.role,
            plan_id=plan_id or plan_dir.name,
            project_dir=str(project_dir),
            round=round_number,
            record=record.to_dict(),
            # The service view this event contributes — the same key
            # the retired whole-file ledger used, so a reader that
            # only knows the old format finds what it needs in the
            # new file.  The entry carries the round's lease, so a
            # reaper can still tell "mine" from "a round that is
            # still running" out of the one ledger.
            services=[runtime.to_dict()],
        )
        return path
    except (OSError, ValueError) as exc:
        logger.warning(
            "[service_manager] could not write service ledger %s: %s",
            path, exc,
        )
        return None


def _ledger_project_dir(plan_dir: Path) -> Optional[str]:
    """The project directory the ledger records for this plan.

    The retired whole-file ledger carried it; the unified ledger
    carries it on every spawn event.  A reader that asks the ledger
    for it gets the same answer in either shape — and the *view*
    (:func:`read_ledger`) stays what it is: the service list, and
    nothing else.
    """
    for candidate in (
        ledger_path(plan_dir),
        process_ledger.legacy_ledger_path(plan_dir),
    ):
        payload = _read_whole_file_ledger(candidate)
        if payload is None:
            continue
        value = payload.get("project_dir")
        if value:
            return str(value)
    recorded: Optional[str] = None
    for event in process_ledger.read_events(plan_dir):
        value = event.get("project_dir")
        if value:
            recorded = str(value)
    return recorded


def _read_whole_file_ledger(path: Path) -> Optional[Dict[str, Any]]:
    """The retired whole-file ledger, if that is what the file holds.

    The ledger used to be one dict written in one go; a plan that still
    has that file — or a ledger that a sweep has rewritten in the old
    shape — reads back as it was written. ``None`` when the file is
    absent, unreadable, or is not that shape.
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    # A ledger *event* is not the retired whole-file ledger, even
    # though it carries a "services" key of its own: the file is read
    # line by line, and a plan whose ledger holds a single record
    # parses as one dict.
    if "event" in payload:
        return None
    if not isinstance(payload.get("services"), list):
        return None
    return payload


def _event_services(event: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The service entries a spawn event contributes to the view."""
    if str(event.get("role") or "") != _ROLE_VP_SERVICE:
        return []
    entries = event.get("services")
    if not isinstance(entries, (list, tuple)):
        return []
    return [dict(entry) for entry in entries if isinstance(entry, dict)]


def _services_from_ledger(plan_dir: Path) -> List[Dict[str, Any]]:
    """The service view rebuilt from the unified process ledger.

    A fold over the ledger's events: a ``vp_service`` spawn puts the
    service in, a later spawn of the same pid replaces it, and the
    event that ends the process' life takes it out. The fold is the
    ledger's own — a service whose process is gone is a service nobody
    has to reap.
    """
    live = process_ledger.live_records(plan_dir)
    services: Dict[int, Dict[str, Any]] = {}
    for event in process_ledger.read_events(plan_dir):
        for entry in _event_services(event):
            try:
                pid = int(entry.get("pid") or 0)
            except (TypeError, ValueError):
                continue
            if pid <= 0:
                continue
            services[pid] = entry
    return [
        entry for pid, entry in services.items() if pid in live
    ]


def _ledger_service_entries(plan_dir: Path) -> List[Dict[str, Any]]:
    """Every service entry the unified ledger knows about.

    The view (:func:`_services_from_ledger`) answers for the services
    that are still running; this one answers for every entry the
    ledger has ever recorded, live or not.  A record that has to
    *replace* an entry needs the old one — including one whose process
    is gone but whose exit was never written.
    """
    entries: Dict[int, Dict[str, Any]] = {}
    for event in process_ledger.read_events(plan_dir):
        for entry in _event_services(event):
            try:
                pid = int(entry.get("pid") or 0)
            except (TypeError, ValueError):
                continue
            if pid <= 0:
                continue
            entries[pid] = entry
    return list(entries.values())


def read_ledger(plan_dir: Path) -> Dict[str, Any]:
    """Read a plan's service ledger, as the view the callers expect.

    The view is **rebuilt** from the unified process ledger rather than
    stored beside it: one file, one truth about who owns which process.
    A plan started before the switch still has the retired whole-file
    ledger on disk, and that file is read too — a backend that cannot
    read it forgets the services it spawned, and they are never reaped.

    Returns ``{}`` when absent or corrupt — a damaged ledger must not
    block a reap sweep.
    """
    view, _source = _read_ledger_view(plan_dir)
    return view


def read_service_lease(
    plan_dir: Path, *, name: str = "", port: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """The lease this plan holds on one service, or ``None``.

    Two records of the same claim: the plan's **ledger** (one entry per
    service) and the plan-level **liveness marker** (the same leases).
    The ledger is read first — it is the record a reaper reads — and
    the marker is the fallback for a round whose ledger was finalised
    while the marker still says what it was leasing.

    ``name`` selects the service and ``port`` selects the address.  Both
    have to agree: a lease is a claim about **one service at one
    address**, and a lease of the same service at another port is a
    different claim (a service that was relocated leaves its old lease
    behind).  A name that matches at another port is therefore **not**
    the lease being asked for — reading it as one would accuse a round
    of losing a service it never held.

    The answer carries the facts a caller needs to check the claim
    against the operating system: the service, the port, the owner,
    the process the round ensured (``listener_pid``), the process group
    that process was started in (``pgid``) and the heartbeat.
    """
    plan_dir = Path(plan_dir)
    wanted = str(name or "").strip().lower()
    try:
        wanted_port = int(port) if port is not None else None
    except (TypeError, ValueError):
        wanted_port = None

    def _found(
        lease: ServiceLease, service: str, pgid: Any, source: str,
    ) -> Dict[str, Any]:
        return {
            "service": service,
            "port": int(lease.port or 0),
            "owner": str(lease.owner or ""),
            "listener_pid": lease.listener_pid,
            "pgid": pgid,
            "heartbeat_at": float(lease.heartbeat_at or 0.0),
            "source": source,
        }

    def _rank(service: str, entry_port: int) -> int:
        """How well a candidate answers the question. Higher is better.

        A lease is a claim about one service **at one address**.  When
        the caller names the address, a candidate at another address is
        not a weaker answer — it is a different claim, and it must not
        be returned: reading it as one would accuse a round of losing
        a service it never held at that address.
        """
        name_ok = (not wanted) or service.strip().lower() == wanted
        if wanted_port is not None:
            if entry_port != wanted_port:
                return 0
            return 2 if name_ok else 1
        return 2 if name_ok else 0

    best: Optional[Dict[str, Any]] = None
    best_rank = 0
    for entry in read_ledger(plan_dir).get("services") or []:
        if not isinstance(entry, dict):
            continue
        lease = ServiceLease.from_dict(entry.get(LEASE_KEY))
        if lease is None:
            continue
        service = str(entry.get("name") or lease.service or "")
        found = _found(lease, service, entry.get("pgid"), "ledger")
        try:
            found["port"] = int(entry.get("port") or found["port"])
        except (TypeError, ValueError):
            pass
        rank = _rank(service, found["port"])
        if rank > best_rank:
            best, best_rank = found, rank
    if best is not None:
        return best

    # The marker keeps its own copy of the leases: the round's last word
    # on what it was using.
    for raw in read_round_liveness(plan_dir).get("leases") or []:
        lease = ServiceLease.from_dict(raw)
        if lease is None:
            continue
        found = _found(lease, str(lease.service or ""), None, "marker")
        rank = _rank(found["service"], found["port"])
        if rank > best_rank:
            best, best_rank = found, rank
    return best


def _lease_address_key(entry: Dict[str, Any]) -> Tuple[str, int]:
    """The address a service entry claims: the service and the port.

    A lease is a claim about **one service at one address**, so the
    address is what says which lease a refresh re-stamps.
    """
    name = str(entry.get("name") or "").strip().lower()
    try:
        port = int(entry.get("port") or 0)
    except (TypeError, ValueError):
        port = 0
    return name, port


def _lease_refresh_target(plan_dir: Path) -> Tuple[Path, str]:
    """Where the refreshed leases are written, and in which shape.

    The unified process ledger is an append-only event log, and it
    stays one.  A whole-file dict written over it destroys the history
    the log exists to keep — and the next append lands on the closing
    brace, so the file stops being readable as *either* shape: the
    plan's services drop out of the ledger's view, and a round that
    still holds its lease is told it lost it (2026-12-16,
    mcode-repair-04b).

    The retired whole-file ledger is the other shape: one dict,
    rewritten whole, in the file that holds it.
    """
    unified = ledger_path(plan_dir)
    if _read_whole_file_ledger(unified) is not None:
        return unified, "whole_file"
    if any(
        event.get("event") == process_ledger.EVENT_SPAWN
        for event in process_ledger.read_log_events(plan_dir)
    ):
        return unified, "events"
    return process_ledger.legacy_ledger_path(plan_dir), "whole_file"


def _ledger_events_with_leases(
    plan_dir: Path,
    leases: Dict[Tuple[str, int], Dict[str, Any]],
) -> str:
    """The unified event log, with the refreshed leases folded back in.

    Every event is written back as it was read — one per line — so the
    file stays the append-only event log it is.  Only the lease of a
    service the refresh re-stamped changes.
    """
    lines = []
    for event in process_ledger.read_log_events(plan_dir):
        entries = event.get("services")
        if isinstance(entries, list):
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                lease = leases.get(_lease_address_key(entry))
                if lease is not None:
                    entry[LEASE_KEY] = dict(lease)
        lines.append(json.dumps(event, ensure_ascii=False, default=str))
    return "\n".join(lines) + "\n"


def refresh_round_leases(plan_dir: Path, *, round_id: str = "") -> int:
    """Refresh the heartbeat of the leases a round holds.

    A lease is a heartbeat, not a timestamp. A round that runs longer
    than :data:`LEASE_TTL_SECONDS` must not have its services read as
    orphans half-way through, so every refresh stamps the leases
    again: the ledger always says how recently the round spoke.

    Only the leases of ``round_id`` are refreshed; an empty
    ``round_id`` refreshes every lease in the ledger.

    The leases are written back into the file the ledger is in, **in
    that file's shape** (:func:`_lease_refresh_target`): the retired
    whole-file dict is rewritten whole, and the unified event log is
    rewritten as events.  The refresh used to write the whole-file dict
    over the event log, which is how a plan's services used to vanish
    from the ledger's view — and how the round was told it had lost a
    lease it still held (2026-12-16, mcode-repair-04b).

    Returns the number of leases refreshed. Never raises.
    """
    plan_dir = Path(plan_dir)
    path, shape = _lease_refresh_target(plan_dir)
    if shape == "events":
        # The event log: the services are the fold over its events.
        services: Any = _services_from_ledger(plan_dir)
        payload: Dict[str, Any] = {}
    else:
        # The retired shape: the file *is* the payload.
        payload = _read_whole_file_ledger(path) or {}
        services = payload.get("services")
    if not isinstance(services, list) or not services:
        return 0
    now = time.time()
    refreshed = 0
    updated: Dict[Tuple[str, int], Dict[str, Any]] = {}
    for entry in services:
        if not isinstance(entry, dict):
            continue
        lease = ServiceLease.from_dict(entry.get(LEASE_KEY))
        if lease is None:
            continue
        if round_id and not lease.owner.startswith(f"{round_id}@"):
            # Somebody else's lease — not this round's to stamp.
            continue
        lease.heartbeat_at = now
        entry[LEASE_KEY] = lease.to_dict()
        updated[_lease_address_key(entry)] = lease.to_dict()
        refreshed += 1
    if not refreshed:
        return 0
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        if shape == "events":
            tmp.write_text(
                _ledger_events_with_leases(plan_dir, updated),
                encoding="utf-8",
            )
        else:
            payload = dict(payload)
            payload["updated_at"] = datetime.now().isoformat()
            tmp.write_text(
                json.dumps(payload, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        tmp.replace(path)
    except OSError as exc:
        logger.warning(
            "[service_manager] could not refresh the leases in %s: %s",
            path, exc,
        )
        return 0
    return refreshed


def refresh_round_liveness(
    plan_dir: Path, *, round_number: int = 0, owner: str = "",
    round_id: str = "",
) -> int:
    """Refresh the round's heartbeat in **every** place it is recorded.

    The round's claim on its services lives in two files, and they are
    two records of the same fact:

      * the ledger (``managed_services.json``) carries one **lease** per
        service — that is the record a reaper in another process reads
        to decide "is this service still in use?";
      * the plan-level marker (``round_liveness.json``) carries the same
        leases plus the round's own heartbeat.

    A refresh that stamps only one of them leaves the other reading as
    stale, and whichever reader consults the stale one concludes the
    round is gone. So both are stamped here, together, with the same
    timestamp.

    Only the leases of ``round_id`` are stamped; an empty ``round_id``
    stamps every lease in the ledger and in the marker.

    Returns the number of **ledger** leases refreshed. Never raises:
    a heartbeat that cannot be written costs the round its protection
    from foreign sweeps, which is strictly better than aborting it.
    """
    plan_dir = Path(plan_dir)
    refreshed = refresh_round_leases(plan_dir, round_id=round_id)
    marker = read_round_liveness(plan_dir)
    leases = marker.get("leases")
    stamped: List[Dict[str, Any]] = []
    if isinstance(leases, list):
        now = time.time()
        for item in leases:
            if not isinstance(item, dict):
                continue
            owner_token = str(item.get("owner") or "")
            if round_id and not owner_token.startswith(f"{round_id}@"):
                # Somebody else's lease — not this round's to stamp.
                stamped.append(dict(item))
                continue
            entry = dict(item)
            entry["heartbeat_at"] = now
            stamped.append(entry)
    write_round_liveness(
        plan_dir,
        round_number=round_number,
        owner=owner or None,
        leases=stamped or None,
    )
    return refreshed


# ---------------------------------------------------------------------------
# Round liveness — "is this plan's verification round still running?"
# ---------------------------------------------------------------------------
#
# 2026-10-25, observed on a private plan: two backend
# processes share one ``plans/`` directory, and the second one's startup
# (or shutdown) sweep reaped the services the first one's *running*
# verification round was using — the api service got SIGTERM 14 seconds
# after the round had started it, and the round's api_test VP failed
# seven minutes later with a bare "connection refused".
#
# Every safety check in :func:`reap_services` passed, and had to: the
# ledger's pid was not recycled, the listener WAS the recorded pid, the
# port was not protected. None of them asks the only question that
# matters here — "is the plan's round still running?" — so the reaper
# had no way to tell "this plan's round is over, clean up" from "this
# plan's round is mid-flight, leave it alone".
#
# The round answers that question by leaving a heartbeat behind. A sweep
# that finds a fresh heartbeat leaves the plan alone; the plan's own
# round-end reap deletes the marker first, so the teardown the round
# asked for still happens; and a crashed round's marker simply expires,
# so the next sweep collects the orphan as before.


def round_liveness_path(plan_dir: Path) -> Path:
    """Where a plan's round-liveness heartbeat lives."""
    return Path(plan_dir) / ROUND_LIVENESS_FILENAME


def write_round_liveness(
    plan_dir: Path, *, round_number: int = 0,
    ttl_seconds: float = ROUND_LIVENESS_TTL_SECONDS,
    owner: Optional[str] = None,
    round_pid: Optional[int] = None,
    backend_pid: Optional[int] = None,
    leases: Optional[List[Dict[str, Any]]] = None,
) -> Optional[Path]:
    """Record that this plan's verification round is running.

    Called by the round's preflight **before** the services start — the
    window between "service is up" and "the round owns it" is exactly
    the window a foreign sweep would use — and again as a heartbeat
    while the round runs. Writing it again is how the round says "still
    here": the file carries the timestamp, so a rewrite is a refresh.

    The marker also carries the round's **lease** — the owner token and
    the leases of the services it owns. A heartbeat refresh does not
    erase them: the refresh says "still here", and a round that
    forgot who it was would leave the marker saying nothing about the
    services it is using.

    Never raises: a marker that cannot be written costs the round its
    protection from foreign sweeps, which is strictly better than
    aborting the round.
    """
    existing = read_round_liveness(plan_dir)
    payload = {
        "plan_id": Path(plan_dir).name,
        "round": int(round_number),
        "heartbeat_at": time.time(),
        "heartbeat_at_iso": datetime.now().isoformat(),
        "pid": os.getpid(),
        "ttl_seconds": float(ttl_seconds),
        # The identity of the round. Kept from the previous write when
        # the caller does not name one — a heartbeat must not make the
        # round anonymous.
        "owner": (
            owner if owner is not None else str(existing.get("owner") or "")
        ),
        "round_pid": (
            int(round_pid) if round_pid is not None
            else int(existing.get("round_pid") or os.getpid())
        ),
        "backend_pid": (
            int(backend_pid) if backend_pid is not None
            else int(existing.get("backend_pid") or os.getpid())
        ),
        "leases": (
            list(leases) if leases is not None
            else list(existing.get("leases") or [])
        ),
    }
    path = round_liveness_path(plan_dir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        tmp.replace(path)
        return path
    except OSError as exc:
        logger.warning(
            "[service_manager] could not write round liveness %s: %s",
            path, exc,
        )
        return None


def read_round_liveness(plan_dir: Path) -> Dict[str, Any]:
    """A plan's round-liveness marker, or ``{}`` when absent/corrupt."""
    try:
        data = json.loads(
            round_liveness_path(plan_dir).read_text(encoding="utf-8"),
        )
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def clear_round_liveness(plan_dir: Path) -> bool:
    """Drop a plan's round-liveness marker. True when one was there."""
    path = round_liveness_path(plan_dir)
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError as exc:
        logger.warning(
            "[service_manager] could not clear round liveness %s: %s",
            path, exc,
        )
        return False


def round_is_live(
    plan_dir: Path, *, ttl_seconds: float = ROUND_LIVENESS_TTL_SECONDS,
    now: Optional[float] = None,
) -> bool:
    """True when this plan's verification round is running.

    A missing, corrupt or expired marker means "not live" — that is the
    orphan case, and the orphan case is the one a sweep has to act on.
    """
    marker = read_round_liveness(plan_dir)
    try:
        beat = float(marker["heartbeat_at"])
    except (KeyError, TypeError, ValueError):
        return False
    try:
        ttl = float(marker.get("ttl_seconds") or ttl_seconds)
    except (TypeError, ValueError):
        ttl = float(ttl_seconds)
    current = time.time() if now is None else float(now)
    age = current - beat
    if age < 0:
        # A heartbeat from the future is a clock problem, not a dead
        # round — treat it as live rather than kill a running round's
        # services over a timestamp.
        return True
    return age <= ttl


# ---------------------------------------------------------------------------
# Service events — "who owned this address, and who stopped it?"
# ---------------------------------------------------------------------------
#
# The 2026-10-25 round's services were stopped by a sweep that could not
# tell whose they were: the log said ``event=reaped`` and
# ``round_token=""``, so the two facts a reader needs — whose service it
# was, and which round was still using it — were both missing.
#
# So every stop and every reap is written down, one JSON object per line,
# in one file per plan: ``logs/service_address_events.jsonl``. Every line
# names the round it belongs to. The token is never the empty string: a
# service nobody can attribute is recorded as ``"unknown"``, which says
# "we could not tell" instead of "there was no round".


def service_events_path(plan_dir: Path) -> Path:
    """Where a plan's service events live."""
    return Path(plan_dir) / "logs" / SERVICE_EVENTS_FILENAME


def record_service_event(
    plan_dir: Path,
    event: str,
    *,
    round_token: str = "",
    run_id: str = "",
    name: str = "",
    port: Optional[int] = None,
    old_port: Optional[int] = None,
    new_port: Optional[int] = None,
    declared_port: Optional[int] = None,
    pid: Optional[int] = None,
    reason: str = "",
    details: Optional[Dict[str, Any]] = None,
) -> Optional[Path]:
    """Append one line to the plan's service event log.

    ``round_token`` names the round the service belonged to. It is never
    the empty string — an unattributable service is recorded as
    ``"unknown"``, because "we could not tell" and "there was no round"
    are different facts and the difference is what the 2026-10-25 log
    lost.

    ``details`` carries the event-specific facts (which reaper deferred
    a service, whose lease it was, how old that lease's heartbeat was).
    They are extra keys on the same line, so a reader can grep for
    them; the keys above stay authoritative — a detail never overwrites
    one of them.

    Never raises: an event that cannot be written costs the evidence,
    not the round.
    """
    payload: Dict[str, Any] = {
        "ts": datetime.now().isoformat(),
        "run_id": str(run_id or Path(plan_dir).name),
        "round_token": str(round_token or UNKNOWN_ROUND_TOKEN),
        "event": str(event),
        "name": str(name or ""),
        "old_port": old_port,
        "new_port": new_port,
        "port": port,
        "declared_port": declared_port,
        "pid": pid,
        "reason": str(reason or ""),
    }
    if isinstance(details, dict):
        for key, value in details.items():
            payload.setdefault(str(key), value)
    path = service_events_path(plan_dir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
        return path
    except OSError as exc:
        logger.warning(
            "[service_manager] could not write service event %s: %s",
            path, exc,
        )
        return None


def read_service_events(plan_dir: Path) -> List[Dict[str, Any]]:
    """Every service event of a plan, oldest first.

    A damaged line is skipped rather than raised: a broken log must not
    hide the events around it.
    """
    events: List[Dict[str, Any]] = []
    try:
        with service_events_path(plan_dir).open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(data, dict):
                    events.append(data)
    except OSError:
        return []
    return events


def last_reap_reason(
    plan_dir: Path, *, name: str = "", port: Optional[int] = None,
) -> str:
    """Why a service was last stopped, as the event log records it.

    The round that lost its service needs to say **why** it went away:
    "the service was taken by another process" and "the service crashed"
    are different faults, and the event log is where the first one is
    written down. The newest ``reaped`` event for that service wins.

    Returns the empty string when the log says nothing — "we do not
    know" is not "nothing happened", so the caller has to be able to
    tell the two apart.
    """
    reason = ""
    for event in read_service_events(plan_dir):
        if str(event.get("event") or "") != "reaped":
            continue
        if name and str(event.get("name") or "") != str(name):
            continue
        if port is not None and event.get("port") != int(port):
            continue
        reason = str(event.get("reason") or "")
    return reason


# ---------------------------------------------------------------------------
# Reaping (C3) — no backend-spawned process outlives the workflow
# ---------------------------------------------------------------------------


@dataclass
class ReapReport:
    """Outcome of one reaping pass over a plan's ledger."""

    plan_id: str = ""
    reason: str = ""
    reaped: List[str] = field(default_factory=list)
    skipped: List[Dict[str, Any]] = field(default_factory=list)
    failed: List[Dict[str, Any]] = field(default_factory=list)
    #: Ports still held by a process we could NOT identify. Reported,
    #: never killed — see the module docstring's ownership rules.
    foreign_ports: List[int] = field(default_factory=list)
    #: Entries a **live** round has pinned were not reaped (2026-10-25).
    #: They are reported here so an operator can see that a sweep left
    #: a service alone on purpose, not because it failed to see it.
    reap_skipped_pinned: List[Dict[str, Any]] = field(default_factory=list)
    ledger_cleared: bool = False

    @property
    def clean(self) -> bool:
        return not self.failed and not self.foreign_ports

    @property
    def deferred(self) -> List[Dict[str, Any]]:
        """The entries this reap left alone for a live round.

        A deferral is a decision, not an absence: it belongs in the
        log, because "the sweep saw it and did not touch it" and "the
        sweep never saw it" look the same from the outside.
        """
        return [
            entry for entry in self.skipped
            if entry.get("reason") == "reap_deferred_live_round"
        ]

    @property
    def mismatched(self) -> List[Dict[str, Any]]:
        """The entries this reap left alone because another round owns
        them.

        Same argument as :attr:`deferred`, one step further: a
        round-exit reap stops what its own round owns, and the services
        it did not own are named here rather than left to be inferred
        from the absence of a ``reaped`` entry.
        """
        return [
            entry for entry in self.skipped
            if entry.get("reason") == "lease_owner_mismatch"
        ]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "reason": self.reason,
            "reaped": list(self.reaped),
            "skipped": list(self.skipped),
            "failed": list(self.failed),
            "foreign_ports": list(self.foreign_ports),
            "reap_skipped_pinned": list(self.reap_skipped_pinned),
            "ledger_cleared": self.ledger_cleared,
        }


#: The roles a VP-service reap covers.
#:
#: A VP service is the only role this module owns: the executor, the
#: sub-agents and the tools belong to the layers that started them.
#: Naming the role keeps a service sweep from taking the executor down
#: with it.
VP_SERVICE_ROLES = (_ROLE_VP_SERVICE,)

#: Event written while a service is held out of a sweep.
#:
#: It is terminal on purpose: the record leaves the live set for the
#: duration of the sweep, so the reaper — which sweeps every live
#: record of the roles it is given — cannot signal it. It is put back
#: right after the sweep, because the process is still running and the
#: ledger has to keep saying so.
_EVENT_HELD = "held"


def _entry_pid(entry: Dict[str, Any]) -> Optional[int]:
    """The pid a service entry names, if it names a usable one."""
    pid = entry.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int):
        return None
    return pid if pid > 0 else None


def _skip_reason(entry: Dict[str, Any]) -> Optional[str]:
    """Why this entry may not be signalled — or ``None`` if it may.

    Each of these can only *prevent* a kill:

    * ``reap_on_exit: false`` — the operator's opt-out.
    * a port the backend itself runs on — those processes are not the
      plan's to kill.
    * an entry without a usable port — there is nothing to act on.
    """
    if not entry.get("reap_on_exit", True):
        return "reap_on_exit=false"
    port = entry.get("port")
    if not isinstance(port, int) or isinstance(port, bool):
        return "ledger entry has no usable port"
    if port in PROTECTED_PORTS:
        return f"port {port} is an backend-runtime port"
    return None


def _reaper_entry(
    entry: Dict[str, Any], names_by_pid: Dict[int, str],
) -> Dict[str, Any]:
    """One of the reaper's process entries, in the report's shape.

    The reaper speaks in pids and roles; the report speaks in service
    names. The name is added when the pid is one of ours, so a reader
    can tell "the service 'web' was skipped" from "some process was
    skipped".
    """
    shaped: Dict[str, Any] = {
        "pid": entry.get("pid"),
        "reason": entry.get("reason"),
    }
    pid = _entry_pid(entry)
    if pid is not None and pid in names_by_pid:
        shaped["name"] = names_by_pid[pid]
    role = entry.get("role")
    if role:
        shaped["role"] = role
    return shaped


def _read_ledger_view(plan_dir: Path) -> Tuple[Dict[str, Any], str]:
    """The service view of a plan, and where it came from.

    Two shapes, and they are reaped by two different rules:

    ``"events"``
        The unified process ledger — the branch's shape.  The reaper
        owns it: it knows the process records, the identity checks and
        the order children die in.
    ``"whole_file"``
        The retired whole-file ledger — main's older shape.  A plan
        started before the switch still has one on disk, and a backend
        that cannot read it forgets the services it spawned.  It carries
        no process records, so the service view is what reaps it.

    The whole-file shape wins when both are on disk, because that is
    the shape the plan was started with.
    """
    plan_dir = Path(plan_dir)
    payload = _read_whole_file_ledger(ledger_path(plan_dir))
    if payload is not None:
        return payload, "whole_file"
    services = _services_from_ledger(plan_dir)
    if services:
        return {"services": services}, "events"
    payload = _read_whole_file_ledger(
        process_ledger.legacy_ledger_path(plan_dir),
    )
    if payload is not None:
        return payload, "whole_file"
    return {}, "events"


def _owner_skip_reason(
    entry: Dict[str, Any],
    *,
    name: str,
    caller_token: str,
    live_owners: Set[str],
) -> Optional[Dict[str, Any]]:
    """Why this entry belongs to a round that is still running.

    The rules that only the *service view* knows (2026-10-24): an entry
    another live round owns is that round's to reap, and an entry nobody
    claims may belong to the round that is running right now.

    Every one of them can only *prevent* a kill.  Returns the report
    entry when the entry may not be signalled, and ``None`` when it may.
    """
    entry_owner = str(entry.get("owner_token") or "")
    if not entry_owner:
        # Nobody claims this entry. While a round is running it may
        # be that round's service (a project whose own
        # ``service_manager`` predates the owner token writes
        # unattributed entries), so it is left alone; with no round
        # running it is an orphan and is reaped.
        if live_owners:
            return {
                "name": name,
                "reason": "unattributed entry while a round is running",
            }
        return None
    if entry_owner != caller_token and entry_owner in live_owners:
        # Another round is running and owns this service. It reaps
        # it when it exits; killing it here is the 2026-10-24 defect.
        return {
            "name": name,
            "reason": "owned by a live run",
            "owner_token": entry_owner,
        }
    return None


def _declaration_from_ledger_entry(entry: Dict[str, Any]) -> Optional[ServiceDeclaration]:
    """Rebuild just enough of a declaration to identify the process.

    The ledger stores the fields a reap needs (port + start_cmd), not
    the whole declaration — the readiness timeout and health URL are
    meaningless once the service is running.
    """
    try:
        return ServiceDeclaration(
            name=str(entry.get("name") or ""),
            port=int(entry.get("port")),
            start_cmd=str(entry.get("start_cmd") or ""),
            cwd=str(entry.get("cwd") or "."),
            log_path=str(entry.get("log_path") or ""),
        )
    except (TypeError, ValueError):
        return None


def _pid_reused(entry: Dict[str, Any]) -> bool:
    """True when the recorded PID now belongs to a different process.

    PIDs are recycled; killing ``entry["pid"]`` without this check can
    murder an unrelated process that inherited the number. Compares the
    recorded ``start_epoch`` against the live one with a 2-second
    tolerance (``ps -o lstart=`` has 1-second granularity and the two
    readings can straddle a tick).
    """
    pid = entry.get("pid")
    recorded = entry.get("start_epoch")
    if not pid or recorded is None:
        return False
    live = _process_start_epoch(int(pid))
    if live is None:
        return False  # process gone, or ps unavailable — not evidence of reuse
    return abs(float(live) - float(recorded)) > 2.0


def _record_service_reaped(
    plan_dir: Path,
    report: "ReapReport",
    entry: Dict[str, Any],
    lease_owner: str,
    *,
    reason: str = "",
    detail: str = "",
) -> None:
    """Write down that a service was reaped, and whose it was.

    The 2026-10-25 log recorded ``event=reaped`` with an empty
    ``round_token``, so a reader could not tell which round's service
    had been stopped — the two facts the investigation needed were both
    missing. The token is the lease's owner (the round that took the
    lease) and it is never empty: a service with no lease is recorded
    as ``"unknown"``.

    The **decision** is recorded too, with the pid of the process that
    made it. The deferral event has carried both since 2026-10-25, and
    this one did not — so the log could say that a service was stopped,
    but not which process decided to stop it. That is the half of the
    record an investigation actually needs: "the sweep saw that service
    and left it alone" and "the sweep never saw it" look the same from
    the outside, and "somebody stopped it" is no better.
    """
    name = str(entry.get("name") or "")
    port = entry.get("port")
    message = f"service {name!r} on port {port} was stopped"
    if reason:
        message = f"{message} (reason={reason})"
    if detail:
        message = f"{message}: {detail}"
    try:
        record_service_event(
            plan_dir, "reaped",
            round_token=lease_owner,
            run_id=report.plan_id,
            name=name,
            port=port if isinstance(port, int) else None,
            old_port=port if isinstance(port, int) else None,
            new_port=None,
            declared_port=entry.get("declared_port"),
            pid=entry.get("pid"),
            reason=message,
            details={
                "reaper_pid": os.getpid(),
                "decision": REAP_DECISION_REAPED,
                # The boot id of the process that was listening: the
                # address event stream records it for every address it
                # hands out, and the reap is the end of that address's
                # life — so the line that says "it was given back" has
                # to name the instance it was given back from.
                "boot_id": _pin_boot_id(
                    entry.get("pid"), entry.get("start_epoch"),
                ),
            },
        )
    except Exception:  # noqa: BLE001 - an event write never raises
        logger.debug(
            "[service_manager] could not write the reap event for %s", name,
        )


def _record_reap_deferred(
    plan_dir: Path,
    report: "ReapReport",
    entry: Dict[str, Any],
    lease: ServiceLease,
    *,
    reason: str = "",
) -> None:
    """Write down that a reap was deferred because another round owns
    the service.

    The 2026-10-25 log could say that a service *was* stopped, but not
    that a sweep *chose not to* stop one — so a reader who saw the
    service die minutes later could not tell whether the sweep had
    decided it was an orphan or had simply never noticed it. This is
    that record: which process deferred it, whose lease it was, how old
    that lease's heartbeat was, and which port was left alone.
    """
    name = str(entry.get("name") or "")
    port = entry.get("port")
    age = lease_heartbeat_age(lease)
    reaper_pid = os.getpid()
    details: Dict[str, Any] = {
        "reaper_pid": reaper_pid,
        "lease_owner": lease.owner,
        "heartbeat_age": round(age, 3) if age is not None else None,
        "port": port if isinstance(port, int) else None,
        "decision": REAP_DECISION_DEFERRED,
    }
    report.skipped.append({
        "name": name,
        "reason": "reap_deferred_live_round",
        **details,
    })
    message = (
        f"service {name!r} on port {port} was left alone: it is leased by "
        f"another round whose heartbeat is "
        f"{details['heartbeat_age']}s old (reaper pid {reaper_pid})"
    )
    if reason:
        message = f"{message} (reason={reason})"
    try:
        record_service_event(
            plan_dir, "reap_deferred_live_round",
            round_token=lease.owner,
            run_id=report.plan_id,
            name=name,
            port=port if isinstance(port, int) else None,
            declared_port=entry.get("declared_port"),
            pid=entry.get("pid"),
            reason=message,
            details=details,
        )
    except Exception:  # noqa: BLE001 - an event write never raises
        logger.debug(
            "[service_manager] could not write the deferral event for %s",
            name,
        )


def _record_lease_owner_mismatch(
    plan_dir: Path,
    report: "ReapReport",
    entry: Dict[str, Any],
    lease: ServiceLease,
    *,
    reason: str = "",
    expected_owner: str = "",
) -> None:
    """Write down that a service was left alone because another round
    owns it.

    The round-exit reap may only stop what its own round owns. A
    service whose lease names a different round is that round's, and
    stopping it is what took the api service down on 2026-10-25 — the
    round's own ``api_test`` then failed minutes later with a bare
    "connection refused", with nothing in between that said why.

    So the decision is written down: the reaper's pid, whose lease it
    was, and whose round the reaper was ending.
    """
    name = str(entry.get("name") or "")
    port = entry.get("port")
    age = lease_heartbeat_age(lease)
    reaper_pid = os.getpid()
    details: Dict[str, Any] = {
        "reaper_pid": reaper_pid,
        "lease_owner": lease.owner,
        "expected_owner": expected_owner,
        "heartbeat_age": round(age, 3) if age is not None else None,
        "port": port if isinstance(port, int) else None,
        "decision": REAP_DECISION_OWNER_MISMATCH,
    }
    report.skipped.append({
        "name": name,
        "reason": "lease_owner_mismatch",
        **details,
    })
    message = (
        f"service {name!r} on port {port} was left alone: its lease names "
        f"another round ({lease.owner}), not the round being ended"
    )
    if expected_owner:
        message = f"{message} (ending {expected_owner})"
    if reason:
        message = f"{message} (reason={reason})"
    try:
        record_service_event(
            plan_dir, LEASE_OWNER_MISMATCH_EVENT,
            round_token=lease.owner,
            run_id=report.plan_id,
            name=name,
            port=port if isinstance(port, int) else None,
            declared_port=entry.get("declared_port"),
            pid=entry.get("pid"),
            reason=message,
            details=details,
        )
    except Exception:  # noqa: BLE001 - an event write never raises
        logger.debug(
            "[service_manager] could not write the owner-mismatch event "
            "for %s", name,
        )
def _record_reap_kill_requests(
    plan_dir: Path,
    entries: Sequence[Dict[str, Any]],
    *,
    caller: str,
    reason: str,
    round_token: str,
) -> None:
    """Write down every service this reap is about to stop.

    The reaper does the signalling; this writes the *request*, in the
    same shape :func:`kill_service` writes it, so a reader of the kill
    event stream cannot tell which path asked — and can always tell
    that something asked.

    One event per service the sweep is going to touch.  An entry the
    sweep decided not to touch (a pin, another round's service, the
    operator's opt-out) is not in the list, so no request is written
    for it.

    Never raises: the event stream is evidence, not a gate.
    """
    for entry in entries:
        try:
            pid = int(entry.get("pid") or 0)
        except (TypeError, ValueError):
            pid = 0
        try:
            port = int(entry.get("port") or 0)
        except (TypeError, ValueError):
            port = 0
        try:
            pgid = int(entry.get("pgid") or 0)
        except (TypeError, ValueError):
            pgid = 0
        record_kill_event(
            Path(plan_dir),
            {
                "event": KILL_EVENT_REQUESTED,
                "ts": datetime.now().isoformat(),
                "pid": pid,
                "port": port,
                "pgid": pgid,
                "signal": int(signal.SIGTERM),
                "caller": str(caller or ""),
                "reason": str(reason or ""),
                "round_token": str(round_token or ""),
                "stack_hint": _kill_stack_hint(),
            },
        )


def reap_services(
    plan_dir: Path,
    plan_id: str = "",
    *,
    reason: str = "",
    grace_seconds: float = 10.0,
    own_round_end: Optional[bool] = None,
    owner: str = "",
    roles: Optional[Sequence[str]] = VP_SERVICE_ROLES,
    owner_token: Optional[str] = None,
    caller: str = "service_manager.reap_services",
) -> ReapReport:
    """Reap what this plan owns.

    Two ledgers meet here, and each of them has its own reaper.

    The **unified process ledger** (``process_ledger.jsonl``) is the
    branch's: one file, one truth about who owns which process.  The
    killing belongs to :func:`process_reaper.reap_plan` and to nobody
    else.  It checks every pid against the kernel before it signals
    anything (a pid it cannot vouch for is *reported*, never killed),
    it kills children before parents, and it writes down what it did.
    This module used to carry a second copy of those rules — its own
    pid-reuse check, its own declaration matching, its own
    ``stop_service`` call — and two copies of one rule are two rules
    that drift apart.  The question "may I kill this pid?" has to have
    exactly one answer.

    The **retired whole-file ledger** (``managed_services.json``) is
    main's older shape: a plan started before the switch still has one
    on disk, and a backend that cannot read it forgets the services it
    spawned — they are then never reaped.  That shape carries no process
    records, so the reaper has nothing to act on it, and the *service
    view* is what knows it.  What is left there is the part only the
    service view knows:

    * ``reap_on_exit: false`` — the operator's opt-out. The service is
      not signalled, and its entry stays in the ledger.
    * the ports that are still held once the sweep is over. A port held
      by a process that is not ours is **reported**
      (:attr:`ReapReport.foreign_ports`) and never killed: a stranger
      is worse than an orphan.

    And the rules that belong to main's round/owner model — each of
    them can only *prevent* a kill:

      0. The plan's verification round is still running (a fresh
         ``round_liveness.json``) → skip. This is the check that keeps
         one backend process's startup/shutdown sweep from taking the
         services of *another* backend process's running round; see
         :func:`round_is_live`. It does not apply to the plan's own
         round-end reap, which deletes the marker first (see
         ``own_round_end``).
      0b. The service's **lease** names a round that is still running
         → skip. This is the per-service version of the check above:
         the ledger entry says which round started it and whether that
         round is still here. It is what the 2026-10-25 sweep was
         missing — the ledger named the process but carried no owner,
         so the entry read as an orphan and the sweep stopped a live
         round's service. See :func:`lease_state`.
      1. A **live** round has pinned the process → skip, and keep it
         in the ledger (2026-10-25, repair-r1-23). The pin names the
         process itself and does not need an owner token, so it covers
         the case the token could not: the plan's api service came up
         with an empty ``owner_token`` and was stopped three seconds
         later by a sweep that read the entry as an orphan.
      2. The entry belongs to a **live** round other than the caller's
         → skip, and keep it in the ledger (2026-10-24). That round
         reaps its own services when it exits; stopping them here is
         what killed a running round's api server 47s after it came up.
      3. ``reap_on_exit: false`` in the ledger → skip (operator opt-out).
      4. Recorded PID has been recycled → skip. PID reuse is how an
         "orphan sweep" kills something it never started.
      5. The listener is neither the recorded PID, nor in the recorded
         process group, nor a signature match for the declared
         ``start_cmd`` → report as foreign, do not kill. The group is
         what catches ``next dev``, where the port is held by a
         grandchild whose rewritten process title matches nothing.
      6. After stopping, the port is re-probed. Still held, and the
         holder matches the declaration → kill that too (a leaked
         VP-spawned sibling). Still held and unidentified → foreign.

    Every reap is written to the plan's service event log, naming the
    round the service belonged to — a reader must never have to guess
    whose service was stopped.

    ``own_round_end`` says "this is the plan's own round being torn
    down", which is true of a reap that names the plan explicitly (the
    workflow's exit hook is the only caller that does) and false of a
    sweep over every plan's ledger (``reap_all_plans`` names no plan —
    it does not know whose round it is ending). A round-end reap clears
    the round-liveness marker before the checks above, so the teardown
    the round asked for is never blocked by the round's own heartbeat.

    A **cross-round** reap — one whose reason is in
    :data:`CROSS_ROUND_REAP_REASONS` (``server_shutdown``,
    ``startup_sweep``) — is a different animal: the process doing the
    reaping is not the round that owns the services, and it may be
    sharing the plans directory with that round's backend. So it decides
    **per ledger entry**, from the entry's lease:

      * the lease names another round whose heartbeat is still fresh →
        leave the service alone and record the deferral
        (``reap_deferred_live_round``: which process deferred it, whose
        lease it was, how old that lease's heartbeat was);
      * the lease names **this** process, or its heartbeat has expired →
        collect the service as usual.

    A cross-round reap never clears another round's liveness marker:
    it is not ending that round, and clearing the marker would strip a
    running round of the protection it has from the *next* sweep.

    A **round-end** reap — one that names the plan, so it is ending
    *this* plan's round — may only stop what its own round owns. The
    ledger entry's lease says whose the service is:

      * the lease names this round (its owner token names this
        process, or it is the ``owner`` the caller passed in) → the
        service is this round's to stop;
      * the lease names **another** round whose heartbeat is still
        fresh and whose owner is still running → that round is using
        the service right now: leave it alone, keep its lease, and
        record the decision (``lease_owner_mismatch``);
      * the lease names another round whose heartbeat has expired (or
        whose process is gone) → the other round is over, the service
        is an orphan, and collecting it is what stops the leak.

    ``owner`` is the owner token of the round being torn down
    (``<round_id>@<backend_pid>``), when the caller knows it. It only
    ever *adds* ownership: a lease that names this process is this
    process's whatever the caller passed in.
    An entry is reaped when it belongs to the calling round
    (``owner_token``) **or** when its owner is no longer running — the
    second half is what cleans up after a round that died without
    reaping.

    An entry with **no** owner recorded is one this module could not
    attribute: either a ledger written before the ``owner_token`` field
    existed, or one written by a project's own copy of this module that
    predates it (the ledger is written by the *project's*
    ``service_manager``, see
    :func:`verification_agent._load_service_manager`). While a round is
    running, such an entry may belong to that round, so it is left
    alone; once no round is running it is an orphan and gets reaped.

    The ledger is cleared only when nothing failed and no foreign
    holder remains; otherwise the un-reaped entries are written back so
    a later sweep retries them.

    ``caller`` names **who** is doing the reaping — the round's own
    exit, the backend's startup sweep, a manual stop.  It is written to
    the plan's kill event stream before each signal goes out, so a
    service that dies during a reap says on the record that it was a
    reap that stopped it (2026-10-26, repair-r1-49).  Without that
    name, the 2026-10-24 shape — a sweep reading a running round's
    service as an orphan — left nothing behind but a corpse and a
    ``received SIGTERM`` on the service's side.

    Args:
        plan_dir: The plan's directory — where the ledger lives.
        plan_id: The plan's id. Defaults to the directory's name.
        reason: Why the sweep is running. It is written into the
            ledger's events, so a later reader can tell a stop from a
            shutdown from a sweep.
        grace_seconds: How long a process may take to die before the
            reaper escalates to SIGKILL.
        own_round_end: Whether this reap ends the plan's own round.
            ``None`` — the default — means "yes when the reap names the
            plan", which is what a round's own exit hook does and what
            a sweep over every plan's ledger does not.
        owner: The owner token of the round being torn down, when the
            caller knows it. It only ever adds ownership.
        roles: What the sweep may touch. The VP services by default;
            ``None`` means every role in the tree.
        owner_token: The round that is asking. Its own services are
            reapable even while it is running; the services of another
            live round are not.
        caller: Who is doing the reaping. It is written to the plan's
            kill event stream before the signal goes out.

    Returns:
        A :class:`ReapReport`. It does not swallow a failure: the
        tolerance for a broken plan lives in :func:`reap_all_plans`,
        once.
    """
    plan_dir = Path(plan_dir)
    report = ReapReport(plan_id=plan_id or plan_dir.name, reason=reason)

    # --- which round is this -------------------------------------------
    #
    # A cross-round reap is one whose process is not the round that
    # owns the services: it may be sharing the plans directory with
    # that round's backend.  A round-end reap is one that is ending
    # *this* plan's round.  The two are told apart by the reason and
    # by the plan the reap names.
    cross_round = reason in CROSS_ROUND_REAP_REASONS
    if own_round_end is None:
        own_round_end = bool(plan_id)
    if own_round_end and not cross_round:
        # The round is over by definition — its marker goes first, so
        # the guard below cannot block the teardown it asked for.
        #
        # A cross-round reap is NOT ending that round: it is a
        # different backend process sweeping a directory it shares with
        # a round that is still running. The marker stays.
        clear_round_liveness(plan_dir)
    # A cross-round reap reads the marker (it is somebody else's
    # heartbeat), it never clears it and never treats it as "my round
    # is over".
    round_live = (
        False if (own_round_end and not cross_round)
        else round_is_live(plan_dir)
    )

    # The service view, and where it came from: the unified event log
    # (the reaper's business) or the retired whole-file ledger (the
    # service view's business).
    view, source = _read_ledger_view(plan_dir)
    entries = [
        entry for entry in (view.get("services") or [])
        if isinstance(entry, dict)
    ]
    unified = source == "events"

    # --- the round that is asking --------------------------------------
    caller_token = str(owner_token or "")
    live_owners = set(live_service_owners(plan_dir))
    # The pins of the plan: "this round is using these processes right
    # now".  They are read before anything is killed, because the pin —
    # not the owner token — is what says the service is in use.
    pins = live_round_pins(plan_dir)
    released_pins: set = set()

    def _record_reaped(
        entry: Dict[str, Any], name: str, port: int,
    ) -> None:
        """Write down that an address was given back (2026-10-25).

        The reap is the end of an address's life, and the chain has to
        say so — otherwise a reader sees an address appear and never
        sees it go.

        It is **one** event, not two: the service-event log and the
        address-event stream are the same file
        (``logs/service_address_events.jsonl``), so a second line would
        put two ``reaped`` records in front of every reader — and a
        reader who counts them would count two decisions where there
        was one. The single line carries both records' facts: the round
        that owned the service, the port it was given back, the pid and
        boot id behind it, and the decision that was made about it.
        """
        lease = ServiceLease.from_dict(entry.get(LEASE_KEY))
        _record_service_reaped(
            plan_dir,
            report,
            entry,
            (lease.owner if lease else "")
            or str(entry.get("owner_token") or "")
            or caller_token,
            reason=reason,
        )

    # --- what this sweep may not touch ---------------------------------
    #
    # Each of these can only prevent a kill, and none of them may be
    # written off as gone either: the ledger has to keep saying that
    # these processes are still there.
    scoped: List[Tuple[Dict[str, Any], bool]] = []
    for entry in entries:
        name = str(entry.get("name") or "?")
        owner_skip = _owner_skip_reason(
            entry, name=name, caller_token=caller_token,
            live_owners=live_owners,
        )
        if owner_skip is not None:
            report.skipped.append(owner_skip)
            scoped.append((entry, True))
            continue
        # --- the lease rules --------------------------------------------
        #
        # The ledger entry says which round started the service and
        # whether that round is still here.  It is the per-service
        # version of the round-liveness check above, and it is what the
        # 2026-10-25 sweep was missing: the ledger named the process
        # but carried no owner, so the entry read as an orphan and the
        # sweep stopped a live round's service.
        lease = ServiceLease.from_dict(entry.get(LEASE_KEY))
        lease_owner = lease.owner if lease else ""
        owned_by_me = lease_is_owned_by(lease, os.getpid())
        # The round being torn down may name itself; a lease that names
        # it is this round's even when the caller could not derive the
        # owner from the process.
        mine = owned_by_me or (
            bool(owner) and lease is not None and lease.owner == owner
        )
        if own_round_end and not cross_round and lease is not None and not mine:
            # This teardown ends *this* plan's round.  The lease names a
            # different round, so the service is not this round's to
            # stop — and on 2026-10-25 stopping it is what left the
            # round's own api_test with a bare "connection refused".
            #
            # A live lease (fresh heartbeat, owner still running) is
            # somebody else's service in use right now: leave it alone,
            # keep its lease, and write the decision down.
            #
            # A lease that has aged out of its window is not a live
            # round — it is an orphan, and collecting it is what stops
            # the leak.  The same rule the cross-round sweep applies —
            # literally the same judgment, so the two cannot drift.
            if lease_is_held_by_a_live_round(lease):
                _record_lease_owner_mismatch(
                    plan_dir, report, entry, lease,
                    reason=reason, expected_owner=owner,
                )
                scoped.append((entry, True))
                continue
            # The other round's lease has expired, or the round that
            # took it is gone: the service is an orphan.  Fall through
            # and collect it.
        if cross_round and lease is not None and not owned_by_me:
            # This reaper is not the round.  The lease says whose the
            # service is, and the heartbeat says whether that round is
            # still speaking.
            #
            # Both have to hold: the heartbeat says the round is
            # speaking, and the owner being alive says it is still
            # there to be spoken for.  A lease whose owner is provably
            # gone is a round that ended — the service is an orphan
            # then, and collecting it is what stops the leak.
            #
            # The judgment is the one the round-exit path above makes
            # (``lease_is_held_by_a_live_round``): a backend booting
            # (``startup_sweep``) and a backend going down
            # (``server_shutdown``) see the same plans directory, so
            # they must reach the same verdict on the same entry.
            if lease_is_held_by_a_live_round(lease):
                # Another round is using it: leave it alone, and write
                # the deferral down — a deferral nobody can read is a
                # silent failure.
                _record_reap_deferred(
                    plan_dir, report, entry, lease, reason=reason,
                )
                scoped.append((entry, True))
                continue
            # The lease has expired, or the round that took it is gone:
            # the service is an orphan.  Fall through and collect it.
        if round_live and not (cross_round and owned_by_me):
            # The round that owns these services is still running.  The
            # entries stay in the ledger so a later sweep can still
            # find them — this is a deferral, not a release.
            #
            # A cross-round reap of a service this process owns is
            # exempt: the marker is about a round, and this reaper is
            # the one ending it.
            report.skipped.append(
                {"name": name, "reason": "plan-round-live"}
            )
            scoped.append((entry, True))
            continue
        if not own_round_end and not cross_round and lease_state(lease) == "live":
            # The service is leased by a round that is still running —
            # this is the per-service evidence the 2026-10-25 sweep was
            # missing.  The entries stay in the ledger: this is a
            # deferral, not a release.
            report.skipped.append(
                {"name": name, "reason": "lease-live"}
            )
            scoped.append((entry, True))
            continue
        # --- the ledger's own rules --------------------------------------
        skip_reason = _skip_reason(entry)
        if skip_reason is None and unified:
            # A pin only shields a process that is still there: a pin
            # whose process is gone protects nothing.
            pin_index = _pin_covers_entry(entry, pins)
            if pin_index is not None:
                pin = pins[pin_index]
                if _pin_is_in_use(pin, plan_dir, caller_token):
                    # 2026-10-26: the lease answers the question the pin
                    # cannot.
                    #
                    # A pin without a round token names no round, and
                    # the rule for such a pin is that it is releasable by
                    # nobody — it expires on its own, because the round
                    # that wrote it cannot be identified.  The **lease**
                    # identifies it: it names the round that took the
                    # service and carries that round's heartbeat.
                    #
                    # So when the entry carries a lease and that lease
                    # says the round is gone ("dead"), the service is an
                    # orphan and the pin's protection is void.  Without
                    # this the two pieces of evidence disagree in the
                    # direction that leaks: the pin's writer is the
                    # backend process, which outlives the round it
                    # started, so a pin that outlives its round is the
                    # normal case — and the service stays up until the
                    # pin's own TTL runs out.
                    #
                    # A lease-less entry keeps main's rule untouched:
                    # there is no evidence about the round, so the pin
                    # stands.
                    lease_is_dead = (
                        lease is not None and lease_state(lease) == "dead"
                    )
                    if not lease_is_dead:
                        report.skipped.append({
                            "name": name,
                            "reason": "reap_skipped_pinned",
                            "pid": pin.get("pid"),
                            "port": pin.get("port"),
                            "round_token": str(pin.get("round_token") or ""),
                        })
                        report.reap_skipped_pinned.append({
                            "name": name,
                            "pid": pin.get("pid"),
                            "port": pin.get("port"),
                            "round_token": str(pin.get("round_token") or ""),
                            "reason": "reap_skipped_pinned",
                        })
                        scoped.append((entry, True))
                        continue
                # The pin may be released: the round that wrote it is over.
                released_pins.add(pin_index)
        if skip_reason is not None:
            report.skipped.append({
                "name": name,
                "reason": skip_reason,
            })
            scoped.append((entry, True))
            continue
        scoped.append((entry, False))

    # --- the delegation ------------------------------------------------
    #
    # The reaper sweeps every *live* record of the roles it is given, so
    # an entry this sweep may not touch has to be out of the live set
    # while the sweep runs. It is put back immediately afterwards: the
    # process was never signalled, and a ledger that forgot it would
    # leave a running process that nobody owns — and an opt-out that
    # only worked once.
    held: List[process_ledger.ProcessRecord] = []
    live_before = process_ledger.live_records(plan_dir)
    for entry, held_out in scoped:
        if not held_out:
            continue
        pid = _entry_pid(entry)
        record = live_before.get(pid) if pid is not None else None
        if record is None:
            continue
        process_ledger.record_event(
            plan_dir,
            _EVENT_HELD,
            terminal=True,
            pid=record.pid,
            role=record.role,
            plan_id=report.plan_id,
            reason=reason,
            detail="held out of the sweep; not signalled",
        )
        held.append(record)

    # The request goes down before the signal goes out.  The *signalling*
    # belongs to the reaper and to nobody else, but the request is the
    # service view's to write: the plan's kill event stream is where
    # "who asked this service to die" is answered, and a reap that is
    # silent there leaves the very corpse this stream exists for
    # (2026-10-26, repair-r1-49).
    _record_reap_kill_requests(
        plan_dir,
        [entry for entry, held_out in scoped if not held_out],
        caller=caller,
        reason=reason,
        round_token=caller_token,
    )

    try:
        outcome = reap_plan(
            plan_dir,
            report.plan_id,
            reason=reason,
            roles=roles,
            grace_seconds=grace_seconds,
        )
    finally:
        for record in held:
            process_ledger.record_spawn(plan_dir, record)

    # --- what the reaper did -------------------------------------------
    names_by_pid: Dict[int, str] = {}
    for entry in entries:
        pid = _entry_pid(entry)
        if pid is not None:
            names_by_pid.setdefault(pid, str(entry.get("name") or "?"))

    for skipped in outcome.skipped:
        report.skipped.append(_reaper_entry(skipped, names_by_pid))
    for failed in outcome.failed:
        report.failed.append(_reaper_entry(failed, names_by_pid))
    for unknown in outcome.unknown:
        # A process that was found but not identified well enough to
        # kill. It was reported and left alone, which is a leftover of
        # the sweep rather than a decision — so it counts against the
        # sweep being clean.
        report.failed.append({
            "pid": unknown.get("pid"),
            "reason": "holder_unknown: not identified; not killed",
            "tried": unknown.get("tried"),
        })

    survivors: List[Dict[str, Any]] = []
    if unified:
        # --- what is left ------------------------------------------------
        #
        # The ledger is the only answer to "what does this plan still own",
        # so the last word belongs to it: a pid that is still live is ours
        # and still running, whatever the sweep made of it.
        live_after = process_ledger.live_records(plan_dir)
        for entry, held_out in scoped:
            name = str(entry.get("name") or "?")
            if held_out:
                # Nothing was signalled, so it is still there.
                survivors.append(entry)
                continue
            pid = _entry_pid(entry)
            if pid is not None and pid in live_after:
                # Still ours, still running: either the reaper refused to
                # signal a pid it could not vouch for, or the process
                # survived the escalation.
                survivors.append(entry)
                continue
            # The process is gone. The port says what is left of it.
            port = entry.get("port")
            try:
                probe = probe_port(port)
            except Exception as exc:  # noqa: BLE001 - the probe never raises
                report.failed.append({"name": name, "reason": f"probe: {exc}"})
                survivors.append(entry)
                continue
            if not probe.listening:
                report.reaped.append(name)
                _record_reaped(entry, name, port)
                continue
            # The port is held and our process is gone: the holder is
            # somebody else's. It is reported and left alone.
            report.foreign_ports.append(port)
            report.failed.append({
                "name": name,
                "reason": (
                    f"port {port} is held by an unidentified process "
                    f"({'; '.join(probe.cmdlines) or 'cmdline unknown'}); "
                    f"not killed"
                ),
            })
            survivors.append(entry)
    else:
        # --- the retired whole-file ledger --------------------------------
        #
        # This shape carries no process records, so the reaper had nothing
        # to act on; the service view is what knows it, and it is what
        # reaps it — with the round/owner rules that only it knows.
        for entry, held_out in scoped:
            if held_out:
                # A skip decided above: the entry stays in the ledger, so
                # a later sweep retries it and the round that owns it can
                # still find it.
                survivors.append(entry)
                continue
            name = str(entry.get("name") or "?")
            port = entry.get("port")
            entry_owner = str(entry.get("owner_token") or "")
            if _pid_reused(entry):
                report.skipped.append(
                    {"name": name, "reason": "recorded pid was recycled"}
                )
                continue
            decl = _declaration_from_ledger_entry(entry)
            try:
                probe = probe_port(port)
            except Exception as exc:  # noqa: BLE001 - probe never raises
                report.failed.append({"name": name, "reason": f"probe: {exc}"})
                survivors.append(entry)
                continue
            if not probe.listening:
                report.reaped.append(name)  # already gone; nothing to do
                _record_reaped(entry, name, port)
                continue

            # The process is still there.  Is it **in use**?  A live round
            # has pinned it, and the pin does not depend on the owner
            # token — the plan's api service was recorded with an empty
            # token on 2026-10-24, and the sweep that stopped it three
            # seconds after it came up had nothing else to go on.
            pin_index = _pin_covers_entry(entry, pins)
            if pin_index is not None:
                pin = pins[pin_index]
                if _pin_is_in_use(pin, plan_dir, caller_token):
                    report.skipped.append({
                        "name": name,
                        "reason": "reap_skipped_pinned",
                        "pid": pin.get("pid"),
                        "port": pin.get("port"),
                        "round_token": str(pin.get("round_token") or ""),
                    })
                    report.reap_skipped_pinned.append({
                        "name": name,
                        "pid": pin.get("pid"),
                        "port": pin.get("port"),
                        "round_token": str(pin.get("round_token") or ""),
                        "reason": "reap_skipped_pinned",
                    })
                    survivors.append(entry)
                    continue
                # The pin may be released: the round that wrote it is over.
                released_pins.add(pin_index)

            recorded_pid = entry.get("pid")
            recorded_pgid = entry.get("pgid")
            ours = bool(recorded_pid) and recorded_pid in probe.pids
            if not ours and recorded_pgid:
                # 2026-09-23: the listener is often a DESCENDANT of the
                # process the ledger recorded, and then neither check above
                # can see it. ``npx next dev -p N`` spawns ``npm exec`` →
                # ``node .../.bin/next dev`` → ``next-server``; only
                # ``next-server`` binds the port, and it rewrites its own
                # process title, so ``matches_declaration`` has nothing to
                # match either. All three share the group npm created, and
                # the ledger has carried ``pgid`` all along —
                # ``stop_service`` is already group-aware and kills with
                # ``killpg``, it just never got the chance.
                #
                # Residual risk: a recycled pgid could in principle name a
                # stranger's group. It would also have to have bound this
                # exact port, and the ledger only ever records ports the
                # backend itself started. That is a far smaller exposure
                # than the leak it fixes — port 60129 outlived its plan by
                # 3.4 days and would have outlived it indefinitely.
                ours = any(
                    _process_group_of(pid) == recorded_pgid
                    for pid in probe.pids
                )
            if not ours and decl is not None:
                ours = matches_declaration(decl, probe)
            if not ours:
                report.foreign_ports.append(port)
                report.failed.append({
                    "name": name,
                    "reason": (
                        f"port {port} is held by an unidentified process "
                        f"({'; '.join(probe.cmdlines) or 'cmdline unknown'}); "
                        f"not killed"
                    ),
                })
                survivors.append(entry)
                continue

            runtime = ServiceRuntime(
                name=name, port=port, pid=recorded_pid,
                pgid=entry.get("pgid"),
                # When the service started: the ledger recorded it at
                # the spawn, and the stop path's identity gate compares
                # the live process' start time with it (2026-11-03,
                # VP-018).
                start_epoch=entry.get("start_epoch"),
                start_cmd=str(entry.get("start_cmd") or ""),
            )
            stop_info = stop_service(
                runtime, decl, grace_seconds=grace_seconds,
                caller=caller,
                reason=reason or "the plan's ledger says this service is ours",
                round_token=entry_owner or caller_token,
                plan_dir=plan_dir,
            )
            if stop_info.get("port_free"):
                report.reaped.append(name)
                _record_reaped(entry, name, port)
                continue

            # Still held. If the holder still matches the declaration it is
            # a leaked sibling of the same service (a VP that started its
            # own copy) — fair game. Anything else is foreign.
            after = probe_port(port)
            if decl is not None and after.listening and matches_declaration(
                decl, after,
            ):
                sibling = ServiceRuntime(
                    name=name, port=port,
                    pid=after.pids[0] if after.pids else None,
                    pgid=_process_group_of(after.pids[0]) if after.pids else None,
                    # The probe measured when this holder started, so
                    # the identity gate has an anchor to compare the
                    # live process against (2026-11-03, VP-018).
                    start_epoch=after.process_start_epoch,
                    start_cmd=str(entry.get("start_cmd") or ""),
                )
                second = stop_service(
                    sibling, decl, grace_seconds=grace_seconds,
                    caller=caller,
                    reason=(
                        f"{reason or 'the ledger says this service is ours'} "
                        f"— a leaked sibling still holds the port"
                    ),
                    round_token=entry_owner or caller_token,
                    plan_dir=plan_dir,
                )
                if second.get("port_free"):
                    report.reaped.append(name)
                    _record_reaped(entry, name, port)
                    continue
                report.failed.append({
                    "name": name,
                    "reason": f"still held after a second stop: {second.get('detail')}",
                })
            elif after.listening:
                report.foreign_ports.append(port)
                report.failed.append({
                    "name": name,
                    "reason": (
                        f"port {port} was taken over by an unidentified "
                        f"process; not killed"
                    ),
                })
            else:
                report.failed.append({
                    "name": name,
                    "reason": str(stop_info.get("detail") or "stop failed"),
                })
            survivors.append(entry)

    report.ledger_cleared = _finalise_ledger(plan_dir, view, survivors)
    # The pins this reap may drop: the ones whose process is being
    # stopped, and the ones of the round that is going away (the
    # caller's own round — its exit reap is the end of that round).
    _release_pins(plan_dir, pins, released_pins, caller_token)
    return report




def _finalise_ledger(
    plan_dir: Path,
    view: Dict[str, Any],
    survivors: List[Dict[str, Any]],
) -> bool:
    """Close the ledger: the dead services leave it, the survivors stay.

    Every service that is no longer running gets an ``exit`` event, so
    the ledger stops claiming a process that is gone. That is what
    makes :func:`read_ledger` answer "nothing of this plan is still
    up" — and it is what keeps the next sweep from going after a pid
    that has since been recycled.

    The retired whole-file ledger cannot carry events: it is rewritten
    with what is left, or removed when nothing is left.

    Returns ``True`` when the ledger has nothing left to claim.
    """
    path = ledger_path(plan_dir)
    legacy_path = process_ledger.legacy_ledger_path(plan_dir)

    # The retired shape is one whole-file dict. It cannot carry events,
    # so it is rewritten (or removed) rather than appended to.
    retired = {
        candidate: _read_whole_file_ledger(candidate)
        for candidate in (path, legacy_path)
    }
    for candidate, payload in retired.items():
        if payload is None:
            continue
        if survivors:
            payload = dict(payload)
            payload["services"] = survivors
            payload["updated_at"] = datetime.now().isoformat()
            try:
                tmp = candidate.with_suffix(".json.tmp")
                tmp.write_text(
                    json.dumps(payload, indent=2, ensure_ascii=False),
                    encoding="utf-8",
                )
                tmp.replace(candidate)
            except OSError as exc:
                logger.warning(
                    "[service_manager] could not rewrite ledger %s: %s",
                    candidate, exc,
                )
        else:
            try:
                candidate.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                logger.warning(
                    "[service_manager] could not remove ledger %s: %s",
                    candidate, exc,
                )

    # The event log: every service that is gone gets an exit event, so
    # the ledger stops claiming it.
    if retired.get(path) is None:
        survivor_pids = {
            pid for pid in (_entry_pid(entry) for entry in survivors)
            if pid is not None
        }
        for entry in view.get("services") or []:
            if not isinstance(entry, dict):
                continue
            pid = _entry_pid(entry)
            if pid is None or pid in survivor_pids:
                continue
            process_ledger.record_exit(
                plan_dir, pid, detail="the service is no longer running",
            )

    had_ledger = bool(view.get("services")) or any(
        payload is not None for payload in retired.values()
    )
    return had_ledger and not survivors


def _plan_dirs_to_sweep(plans_dir: Path) -> List[Path]:
    """The plan directories that have something to reap.

    Both file names are looked for: a plan started before the switch
    still has the retired ledger, and the services it names have to be
    reaped too. The plan directory is the unit, not the file — a plan
    that has both is swept once.

    A plan whose ledger says it has nothing running is left out: the
    common case is that no plan ever started anything, and a sweep that
    visited every plan in the directory would grow without bound.
    """
    plan_dirs = set()
    for name in (LEDGER_FILENAME, process_ledger.LEGACY_LEDGER_FILENAME):
        for ledger_file in plans_dir.glob(f"*/{name}"):
            plan_dirs.add(ledger_file.parent)

    sweepable: List[Path] = []
    for plan_dir in sorted(plan_dirs):
        if read_ledger(plan_dir).get("services"):
            sweepable.append(plan_dir)
            continue
        # A plan with no services may still own processes from the
        # other layers — the executor, the sub-agents, the tools. They
        # are reaped too, or the shutdown sweep would leave the tree
        # standing.
        if process_ledger.live_records(plan_dir):
            sweepable.append(plan_dir)
    return sweepable


def reap_all_plans(
    plans_dir: Path,
    *,
    reason: str = "",
    grace_seconds: float = 10.0,
    roles: Optional[Sequence[str]] = None,
    release_own_owners: bool = False,
    adopt_scheduler_runs: bool = False,
    caller: str = "service_manager.reap_all_plans",
) -> List[ReapReport]:
    """Sweep every plan's ledger — the one place that looks at plans.

    Used on backend startup, so a crash that left orphans behind is
    cleaned up by the next boot, and on shutdown, so a plan's whole
    tree goes with the backend.

    A plan whose ledger is missing or empty is skipped silently — the
    common case is that no plan ever started a service.

    **The sweep belongs to the backend that owns the plans root.**  A
    process that does not hold that root's instance lock does not sweep
    it: the sweep is refused, one warning line is logged, and no plan is
    touched.  See the comment at the gate below for why that is the
    orphan sweep's owner work and not a loss of it.

    ``release_own_owners=True`` is for the *shutdown* sweep: the
    process doing the sweeping is going away, so the rounds it
    registered are over and their entries must be reapable — otherwise
    the backend exits leaving the services it started on their ports.
    The startup sweep leaves them alone, because another backend
    process may still be running rounds against the same plans tree.

    ``caller`` names who is doing the sweeping — ``"server.startup_sweep"``
    or ``"server.shutdown_sweep"``.  It is written to each plan's kill
    event stream before the signal goes out, so a service that is
    stopped by a sweep says on the record that a sweep stopped it
    (2026-10-26, repair-r1-49).

    Args:
        plans_dir: The directory the plans live in.
        reason: Why the sweep is running; it is written into the
            ledger's events.
        grace_seconds: How long a process may take to die before the
            reaper escalates to SIGKILL.
        roles: What the sweep may touch. ``None`` — the default — means
            every role in the tree: the shutdown sweep has to take the
            executor and the sub-agents with it, and it must not need a
            second way of walking the plan directories to do it.
        release_own_owners: Whether the rounds this process registered
            are over. The shutdown sweep says yes; the startup sweep
            says no.
        adopt_scheduler_runs: Whether a plan the **scheduler** holds is
            left alone. The startup sweep says yes: the scheduler
            adopts a run that outlived the previous backend, and a
            sweep that reaped it would take away a plan that is still
            working. The shutdown sweep says no — the backend is going
            away, and the runs go with it.
        caller: Who is doing the sweeping.

    Returns:
        One report per plan that was swept. A plan that raised is
        logged and skipped: one broken plan must not cost the others
        their sweep, and the tolerance for that lives here and only
        here.
    """
    plans_dir = Path(plans_dir)
    reports: List[ReapReport] = []

    # 2026-11-13: the sweep belongs to the backend that owns this plans
    # root -- not to anybody who merely imports this module.
    #
    # A sweep is a signal sent into a tree of other people's processes,
    # so the question that has to be settled first is "who is the
    # sweeper?".  The instance lock answers it: the backend takes it at
    # boot and drops it only after its own sweep has run, so "holds the
    # lock" is exactly "is the backend of this root".  An importer that
    # merely ran this function -- a test run in a worktree, a one-off
    # script -- does not hold it, and its sweep would reach a tree a
    # live backend owns.
    #
    # This costs the orphan sweep nothing.  Orphans are swept by the
    # process that HOLDS the lock: when the backend dies, the kernel
    # releases the lock with the file descriptor it died holding (that
    # is what flock is for), and the next backend takes the lock first
    # and runs its boot sweeps afterwards.  So the orphans are still
    # collected -- by their owner, not by a passer-by.
    #
    # The judgement here is "who is the sweeper", not "is the target my
    # descendant": the latter is the reaper's own identity check, and it
    # still runs unchanged for every record this sweep does collect.
    if not holds_plans_lock(plans_dir):
        logger.warning(
            "[service_manager] sweep refused for plans root %s: this "
            "process does not hold that root's instance lock (caller=%s)",
            plans_dir,
            caller,
        )
        return []

    if not plans_dir.is_dir():
        return reports
    for plan_dir in _plan_dirs_to_sweep(plans_dir):
        if adopt_scheduler_runs and scheduler_holds(plan_dir.name):
            # The scheduler owns this plan's run: it admitted the plan
            # and it adopts the run that outlived the previous backend
            # (its own recovery re-times the slot from the moment of
            # the restart).  A sweep that reaped the run would take
            # away a plan that is still working — so the whole plan is
            # left alone, tree and all: reaping its children under a
            # live parent would break the run it is meant to protect.
            logger.info(
                "[service_manager] %s is held by the scheduler; left alone",
                plan_dir.name,
            )
            reports.append(
                ReapReport(
                    plan_id=plan_dir.name,
                    reason=reason,
                    skipped=[
                        {
                            "name": "executor",
                            "reason": "scheduler_adopted",
                        }
                    ],
                )
            )
            continue
        if release_own_owners:
            released = release_owners_of_process(plan_dir, os.getpid())
            # The rounds of the process that is going away are over, so
            # their pins go with them — otherwise the services they
            # started would outlive the backend that started them.
            for token in released:
                unpin_services_for_round(plan_dir, token)
        try:
            reports.append(
                reap_services(
                    plan_dir,
                    plan_dir.name,
                    reason=reason,
                    grace_seconds=grace_seconds,
                    roles=roles,
                    # A sweep over every plan's ledger is not the end of
                    # any one plan's round: it does not know whose round
                    # it is ending, so it may not clear that round's
                    # liveness marker or judge its leases as its own.
                    own_round_end=False,
                    caller=caller,
                )
            )
        except Exception as exc:  # noqa: BLE001 - one bad plan must not
            # abort the sweep for the others
            logger.warning(
                "[service_manager] reap failed for %s: %s", plan_dir.name, exc,
            )
    return reports


