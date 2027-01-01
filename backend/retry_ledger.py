"""Eight terminal states for a task, and the brake on re-launching one.

Why this module exists
----------------------
A task's persisted status is not a statement about what happened to it.
``status='completed'`` is written by the executor on its way out of an
attempt, and an executor that is killed half way through a task has
already written whatever the attempt had reached.  The row then says
"completed", ``commit_sha`` is ``NULL``, no ``[task-<id>]`` commit
exists, and every later reader concludes the work was done — or, when
the same failure comes round again, that the repair made no progress.
Both readings are wrong: the attempt did not finish, it was cut off.

So the framework needs to answer a question the status column cannot:
**what actually happened to this task, and what should happen next?**
That is eight states, and this module is where they are named, decided
and acted on.

The eight states
----------------
============================ =========================================
``completed``                output evidence exists — carry on
``completed_empty``          it ran and produced nothing — re-dispatch
``completed_unverified``     the execution records cannot be read, so
                             nothing can be concluded — the recorded
                             completion stands, marked for audit
``stopped_expected``         a declared stop — hold, no alert
``killed_unexpected``        a signal nobody declared — re-launch once
``stalled``                  the watchdog killed a stall — re-launch once
                             with a shorter timeout
``crashed``                  not signalled, it failed — ask a human
``agent_aborted``            the executor lived; the sub-agent quit — ask
                             a human
``never_started``            it was never dispatched — re-dispatch
============================ =========================================

**Output evidence is the only thing that makes a task ``completed``.**
A ``[task-<id>]`` commit, or a non-empty ``commit_sha``; a **green
pre-flight** — the task's own ``test_command`` run against the current
tree and exiting 0, which says the work is already there and already
passing, so there is no commit because there was nothing to change; and
for a task that does not produce a commit — an audit task, a
``verification_only`` task, a ``report`` deliverable — the deliverable
itself.  Nothing else counts.  In particular the absence of a
``task_started`` fact is **not** evidence against completion: a task
skipped by the pre-flight ``test_command`` check never had one, and that
skip is legitimate.  So ``never_started`` is never decided from a
missing ``task_started``, and a pre-flight skip is never re-classified
as one.

**"No output evidence found" is not "evidence of no output."**
``completed_empty`` re-dispatches, so it is only reached when the plan's
own execution records were readable and show an attempt that produced
nothing.  When those records cannot be read at all there is nothing to
judge, and a task the framework recorded as completed is left completed
and marked ``completed_unverified`` rather than put back in the schedule
on a guess.  Re-running a finished task double-writes its git checkpoint
and re-executes work that is already done.

The brake
---------
Re-launching an unexpectedly killed task is right once.  Doing it in a
loop is how a plan burns a day.  The brake has five parts, and each one
closes a way round the others:

* **The window is measured from the first kill of the run, not from the
  re-launch.**  Measured from the re-launch, "killed, re-launched, ran
  for 40 minutes, killed again" would look like a fresh first kill every
  time and the brake would never trip.
* **The count is per ``task_id``.**  A kill on another task is another
  task's problem and must not spend this task's allowance.
* **The count is consecutive.**  Two kills with a success between them
  are two separate incidents, not one run of bad luck; the success
  clears the count.
* **The count is on disk.**  Every executor is a new process, so a
  counter held in memory resets exactly when it matters.
* **There is an absolute cap of three.**  The window alone lets a task
  that dies every 31 minutes re-launch forever.

A brake that trips does not silently stop: it logs an alert and asks a
human, through the one channel a decision is written down by
(``hitl.models.DecisionRequest`` + ``hitl.service.create_decision``).
An answered decision clears the count, so a human saying "go on" is not
overridden by arithmetic.

Re-launching does not touch the workspace
-----------------------------------------
A re-launch is a **continuation**, not a redo.  The half-finished work
of the attempt that died is the most valuable thing on disk and the
re-launched attempt is meant to inherit it.  So nothing here stashes,
checks out, resets or patches.

The git commands this module runs are **read-only**, and there are
exactly two of them:

* ``git status --porcelain`` — to *count* what the re-launch
  inherited, so the audit trail can say so;
* ``git log`` — to *read* whether a ``[task-<id>]`` commit exists.
  :func:`task_commits_present` asks that question for a whole plan in
  one call, because asking it per task means one ``git log`` per task
  and a plan with two hundred completed tasks pays for two hundred
  repository walks before it can dispatch anything.

Neither writes anything: ``git log`` opens no index, and ``git
status`` only reports.

Nothing here raises
-------------------
Every function answers "no evidence" rather than raising.  The callers
are a dispatcher deciding what to do next and a run that has already
lost an executor; a ledger that throws would turn a classification
question into a second failure.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set

logger = logging.getLogger(__name__)

__all__ = [
    # the eight states
    "STATE_COMPLETED",
    "STATE_COMPLETED_EMPTY",
    "STATE_STOPPED_EXPECTED",
    "STATE_KILLED_UNEXPECTED",
    "STATE_STALLED",
    "STATE_CRASHED",
    "STATE_AGENT_ABORTED",
    "STATE_NEVER_STARTED",
    "TERMINAL_STATES",
    # the actions
    "ACTION_CONTINUE",
    "ACTION_REDISPATCH",
    "ACTION_RETRY_ONCE",
    "ACTION_RETRY_ONCE_SHORTER_TIMEOUT",
    "ACTION_HOLD_FOR_RESUME",
    "ACTION_HITL",
    "ACTION_ALERT_AND_HITL",
    # the brake
    "BRAKE_NOT_APPLICABLE",
    "BRAKE_FIRST_KILL",
    "BRAKE_WINDOW",
    "BRAKE_ABSOLUTE_CAP",
    "BRAKE_HUMAN_DECISION",
    "TERMINAL_ANSWER_SKIP",
    "TERMINAL_ANSWER_RELAUNCH",
    "TERMINAL_ANSWER_ABORT_PLAN",
    "TERMINAL_SETTLING_ANSWERS",
    "RETRY_WINDOW_SECONDS",
    "RETRY_ABSOLUTE_CAP",
    "RETRY_LEDGER_FILENAME",
    # the values
    "TaskEvidence",
    "TerminalVerdict",
    "BrakeDecision",
    # the functions
    "classify_terminal_state",
    "has_output_evidence",
    "read_retry_records",
    "retry_ledger_path",
    "read_ledger",
    "read_task_entry",
    "record_executor_kill",
    "note_task_success",
    "note_hitl_answered",
    "note_terminal_state_answer",
    "apply_retry_brake",
    "count_uncommitted_changes",
    "task_commit_exists",
    "task_commits_present",
    "record_retry",
    "read_crash_records",
    "death_class_for_task",
    "FactsIndex",
    "build_facts_index",
]


# ---------------------------------------------------------------------------
# the eight states
# ---------------------------------------------------------------------------

#: Output evidence exists.  The task is done; carry on.
STATE_COMPLETED = "completed"

#: It ran to the end and produced nothing at all.  Not a completion.
STATE_COMPLETED_EMPTY = "completed_empty"

#: The plan's own execution records could not be read, so nothing can be
#: concluded about the attempt.  **Not** ``completed_empty``: finding no
#: output evidence is not evidence that nothing was produced, and a task
#: the framework recorded as completed is not re-dispatched on a guess.
#: The recorded completion stands and carries this marker for audit.
STATE_COMPLETED_UNVERIFIED = "completed_unverified"

#: A stop was declared for the pid through a PDT mechanism.  Expected.
STATE_STOPPED_EXPECTED = "stopped_expected"

#: A signal killed it and nobody declared it.  Unexpected.
STATE_KILLED_UNEXPECTED = "killed_unexpected"

#: The watchdog killed it for a stall.
STATE_STALLED = "stalled"

#: It was not signalled: it exited non-zero, or it left a traceback.
STATE_CRASHED = "crashed"

#: The executor stayed up and the sub-agent quit on its own error.
STATE_AGENT_ABORTED = "agent_aborted"

#: It was never dispatched at all.
STATE_NEVER_STARTED = "never_started"

#: Every state this module can answer with, in decision order.
TERMINAL_STATES = (
    STATE_COMPLETED,
    STATE_COMPLETED_EMPTY,
    STATE_COMPLETED_UNVERIFIED,
    STATE_STOPPED_EXPECTED,
    STATE_KILLED_UNEXPECTED,
    STATE_STALLED,
    STATE_CRASHED,
    STATE_AGENT_ABORTED,
    STATE_NEVER_STARTED,
)


# ---------------------------------------------------------------------------
# the actions
# ---------------------------------------------------------------------------

#: Nothing to do; the task is finished.
ACTION_CONTINUE = "continue"

#: Put the task back in the schedule.
ACTION_REDISPATCH = "redispatch"

#: Re-launch the executor once for this task.
ACTION_RETRY_ONCE = "retry_once"

#: Re-launch once, with a shorter timeout than the attempt that stalled.
ACTION_RETRY_ONCE_SHORTER_TIMEOUT = "retry_once_shorter_timeout"

#: Do not re-launch and do not alert; wait for the run to be resumed.
ACTION_HOLD_FOR_RESUME = "hold_for_resume"

#: Do not re-launch; ask a human.
ACTION_HITL = "hitl"

#: The brake tripped: log an alert and ask a human.
ACTION_ALERT_AND_HITL = "alert_and_hitl"


# ---------------------------------------------------------------------------
# the brake
# ---------------------------------------------------------------------------

#: Why the brake did not stop a re-launch.
BRAKE_FIRST_KILL = "first_kill"

#: The window brake tripped: killed again inside the window.
BRAKE_WINDOW = "window"

#: The absolute cap tripped: three consecutive kills.
BRAKE_ABSOLUTE_CAP = "absolute_cap"

#: The state is not one the brake governs.
BRAKE_NOT_APPLICABLE = "not_applicable"

#: The brake did not trip: a **human** already decided about this task.
#:
#: The brake is the framework's own arithmetic — how many times a task
#: was killed, inside which window.  A human's answer is not
#: arithmetic, and it outranks it: the answer says what happens to the
#: task, and the brake reads it before it counts anything.
BRAKE_HUMAN_DECISION = "human_decision"

#: The answer that says "this task does not run again".
TERMINAL_ANSWER_SKIP = "skip"

#: The answer that says "run this task one more time".
TERMINAL_ANSWER_RELAUNCH = "relaunch"

#: The answer that says "give the plan up".
TERMINAL_ANSWER_ABORT_PLAN = "abort_plan"

#: The answers that say the task is **settled**: it is not re-launched
#: and nobody is asked about it again.
TERMINAL_SETTLING_ANSWERS = frozenset({
    TERMINAL_ANSWER_SKIP,
    TERMINAL_ANSWER_ABORT_PLAN,
})

#: How long after the **first** kill of a consecutive run a second kill
#: counts as the same incident.  Measured from the first kill, never
#: from the re-launch — see the module docstring.
RETRY_WINDOW_SECONDS = 30 * 60

#: How many consecutive kills a task may accumulate before the brake
#: stops re-launching it, whatever the gaps between them.
RETRY_ABSOLUTE_CAP = 3

#: The file a plan's retry ledger lives in, beside the plan's own state.
RETRY_LEDGER_FILENAME = "retry_ledger.json"

#: How long a writer waits for the ledger's file lock before giving up.
_LOCK_TIMEOUT_SECONDS = 2.0

#: How long a writer sleeps between lock attempts.
_LOCK_POLL_SECONDS = 0.02

#: How many crash reports :func:`read_crash_records` reads at most.  A
#: plan that has crashed thousands of times does not need every report
#: scanned to answer "how did this task die".
_MAX_CRASH_RECORDS = 500

#: The prefix of a crash report's file name, as
#: :mod:`crash_forensics` writes it.
_CRASH_FILE_PREFIX = "executor_crash_"


# ---------------------------------------------------------------------------
# the evidence a classification is made from
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TaskEvidence:
    """The facts a terminal state is decided from.

    Every field is a fact somebody else established; this module decides
    from them and never gathers them on its own except through the two
    read-only git helpers below.  A field left at its default means "not
    known", and "not known" never counts as evidence *for* anything.

    Attributes
    ----------
    task_id:
        The task the evidence is about.
    commit_sha:
        The per-task commit sha recorded for the task, if any.
    has_task_commit:
        Whether a ``[task-<id>]`` commit exists in the repository.
    deliverable:
        ``"code"`` or ``"report"`` — what this task hands back.
    report_path:
        Where a ``report`` task writes its deliverable.
    report_exists:
        Whether that file is actually there.
    verification_only:
        Whether the task is declared as producing no file diff.
    no_file_changes:
        Whether the task **declares** that it changes no file at all —
        ``files_to_modify`` is exactly ``["__NO_FILE_CHANGES__"]``.

        Such a task hands back an answer, not a diff: it has no commit
        to make and no report file to write, so "there is no commit"
        says nothing at all about whether it did its work.  The empty
        diff was already accepted for it at the gate that reads the
        same sentinel (``backend/agent.py``); refusing to call it
        ``completed`` here would re-dispatch a task that was told to
        change nothing and did exactly that.

        Only the exact sentinel counts.  A task that declares the
        *unknown* sentinel (``["__UNKNOWN_MODIFICATIONS__"]``), or a
        task that names real files, keeps the old verdict.
    deliverable_present:
        Whether an audit-style deliverable was recorded for the task.
    death_class:
        The ``death_class`` of the crash record that names this task —
        one of the four :mod:`stop_intent` constants.  This module reads
        the field; it does not classify a death itself.
    agent_aborted:
        The executor stayed up and the sub-agent quit on its own error.
    ever_dispatched:
        Whether the task was ever handed to an executor.
    preflight_skipped:
        Whether the pre-flight ``test_command`` check skipped the task.
        A skip is legitimate and must never read as ``never_started``.
    preflight_passed:
        Whether the pre-flight check **ran the task's own
        ``test_command`` against the current tree and it exited 0** — the
        gate's own verdict that the work the task was supposed to do is
        already on disk in a passing state.  The task was therefore
        completed without a sub-agent and without a commit, because
        there was nothing left to change.

        This is output evidence in its own right, not a hint: the
        command that passed is the task's own acceptance gate, run
        against the tree the task was going to work in.  A task that
        reaches ``completed`` this way has nothing to re-dispatch, and
        re-dispatching it is what produced the closed loop of
        "pre-flight green → completed → judged empty → re-dispatched →
        pre-flight green → …" that could never drain.
    dispatch_records_available:
        Whether the plan's own execution records (the fact file) could be
        read **at all**.  ``False`` means "we cannot tell what happened",
        which is a different thing from "the records show it produced
        nothing" — see :data:`STATE_COMPLETED_UNVERIFIED`.  Defaults to
        ``True`` so evidence assembled by a caller that has already
        established the facts is judged on those facts.
    """

    task_id: str
    commit_sha: Optional[str] = None
    has_task_commit: bool = False
    deliverable: str = "code"
    report_path: Optional[str] = None
    report_exists: bool = False
    verification_only: bool = False
    no_file_changes: bool = False
    deliverable_present: bool = False
    death_class: Optional[str] = None
    agent_aborted: bool = False
    ever_dispatched: bool = True
    preflight_skipped: bool = False
    preflight_passed: bool = False
    dispatch_records_available: bool = True


@dataclass(frozen=True)
class TerminalVerdict:
    """What state a task is in, and what that state asks for.

    ``action`` is the state's own action — the table in the module
    docstring.  It is **not** yet subject to the brake: the two states
    that re-launch (``killed_unexpected`` and ``stalled``) have to have
    their kill recorded first, which is what :func:`apply_retry_brake`
    does.
    """

    task_id: str
    state: str
    action: str
    reason: str
    shorter_timeout: bool = False
    retry_subject_to_brake: bool = False
    evidence: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class BrakeDecision:
    """Whether a kill may be answered with a re-launch, and why."""

    task_id: str
    state: str
    retry: bool
    brake: str
    action: str
    consecutive_kills: int
    first_killed_at: Optional[float]
    last_killed_at: Optional[float]
    alert: bool
    hitl_required: bool
    shorter_timeout: bool
    reason: str


# ---------------------------------------------------------------------------
# classification
# ---------------------------------------------------------------------------


def _non_empty_text(value: Any) -> bool:
    """Whether ``value`` is a string with something other than space."""
    return isinstance(value, str) and bool(value.strip())


def has_output_evidence(evidence: TaskEvidence) -> bool:
    """Whether ``evidence`` shows the task produced something.

    This is the **whole** of the ``completed`` test.  Four shapes
    count:

    * a commit — a non-empty ``commit_sha``, or a ``[task-<id>]``
      commit in the repository;
    * a **green pre-flight** — the task's own ``test_command`` was run
      against the current tree and exited 0, which is the gate saying
      the work is already on disk in a passing state.  There is no
      commit because there was nothing to change, and the absence of a
      commit is not evidence of anything: the pre-flight *is* the
      evidence.  This is what makes "the test gate is green" a
      terminal state instead of a reason to look for a commit that will
      never arrive;
    * for a task that does not produce a commit (an audit task, a
      ``verification_only`` task, a ``report`` deliverable) — the
      deliverable itself;
    * a task that **declares** that it changes no file at all
      (``files_to_modify == ["__NO_FILE_CHANGES__"]``).  Its output is
      the answer, not a diff, so there is no commit to find and no
      report file to look for: the declaration is the evidence.  The
      empty diff was already accepted for such a task at the gate that
      reads the same sentinel, and a terminal state that cannot tell a
      read-only task from a task that produced nothing is what turns a
      finished task into a re-dispatch.

    Nothing else counts, and nothing else is consulted.  In particular
    the absence of a ``task_started`` fact is not evidence against
    output: a task the pre-flight check skipped never had one.
    """
    if _non_empty_text(evidence.commit_sha):
        return True
    if evidence.has_task_commit:
        return True
    if evidence.preflight_passed:
        return True
    if bool(getattr(evidence, "no_file_changes", False)):
        # The read-only sentinel is its own branch rather than one more
        # member of the audit-shaped family: the audit-shaped branch
        # still asks whether a **deliverable file** is there, and a
        # read-only task has no deliverable file by construction.  Its
        # declaration is the evidence.
        return True
    audit_shaped = bool(evidence.verification_only) or evidence.deliverable == "report"
    if audit_shaped:
        return bool(evidence.report_exists or evidence.deliverable_present)
    return False


def _verdict(
    evidence: TaskEvidence,
    state: str,
    action: str,
    reason: str,
    *,
    shorter_timeout: bool = False,
    retry_subject_to_brake: bool = False,
) -> TerminalVerdict:
    """Build a verdict, carrying the evidence that produced it."""
    return TerminalVerdict(
        task_id=str(getattr(evidence, "task_id", "") or ""),
        state=state,
        action=action,
        reason=reason,
        shorter_timeout=shorter_timeout,
        retry_subject_to_brake=retry_subject_to_brake,
        evidence={
            "commit_sha": evidence.commit_sha,
            "has_task_commit": bool(evidence.has_task_commit),
            "deliverable": evidence.deliverable,
            "report_exists": bool(evidence.report_exists),
            "verification_only": bool(evidence.verification_only),
            "no_file_changes": bool(
                getattr(evidence, "no_file_changes", False)
            ),
            "deliverable_present": bool(evidence.deliverable_present),
            "death_class": evidence.death_class,
            "agent_aborted": bool(evidence.agent_aborted),
            "ever_dispatched": bool(evidence.ever_dispatched),
            "preflight_skipped": bool(evidence.preflight_skipped),
            "preflight_passed": bool(evidence.preflight_passed),
            "dispatch_records_available": bool(
                getattr(evidence, "dispatch_records_available", True)
            ),
        },
    )


def classify_terminal_state(evidence: TaskEvidence) -> TerminalVerdict:
    """Name the state ``evidence`` puts the task in, and its action.

    The order is the order the facts are strongest in:

    1. **Output evidence** — a task that committed its work is
       ``completed`` whatever else happened to the executor afterwards.
       Re-launching it would redo committed work, and escalating it
       would ask a human about a task that is already done.  A task
       whose pre-flight ``test_command`` came back green is in the
       same place: the work is on disk and its own acceptance gate
       passes, so there is nothing to re-dispatch.
    2. **The crash record's ``death_class``** — read, never re-derived.
       ``stopped_expected`` holds, ``killed_unexpected`` and ``stalled``
       re-launch once, ``crashed`` asks a human.
    3. **``agent_aborted``** — the executor lived, so nothing was killed;
       the sub-agent quit on its own error and a human decides.
    4. **``never_started``** — no output, no death, no abort, and the
       task was never dispatched.  A pre-flight skip is excluded here:
       it never had a ``task_started`` and that is legitimate.
    5. **``completed_unverified``** — no output, no death, no abort, and
       the plan's execution records could not be read at all.  Nothing
       can be concluded, so the recorded completion stands.
    6. **``completed_empty``** — the records were readable and show it
       ran, and there is no output evidence at all.  This is a
       re-dispatch, never a completion.

    **Never raises.**
    """
    try:
        if has_output_evidence(evidence):
            return _verdict(
                evidence,
                STATE_COMPLETED,
                ACTION_CONTINUE,
                "output evidence exists for this task",
            )

        death_class = evidence.death_class
        if death_class == STATE_STOPPED_EXPECTED:
            return _verdict(
                evidence,
                STATE_STOPPED_EXPECTED,
                ACTION_HOLD_FOR_RESUME,
                "a declared stop ended the executor; nothing to re-launch "
                "and nothing to alert about",
            )
        if death_class == STATE_KILLED_UNEXPECTED:
            return _verdict(
                evidence,
                STATE_KILLED_UNEXPECTED,
                ACTION_RETRY_ONCE,
                "a signal nobody declared killed the executor",
                retry_subject_to_brake=True,
            )
        if death_class == STATE_STALLED:
            return _verdict(
                evidence,
                STATE_STALLED,
                ACTION_RETRY_ONCE_SHORTER_TIMEOUT,
                "the watchdog killed a stall; re-launch once with a "
                "shorter timeout",
                shorter_timeout=True,
                retry_subject_to_brake=True,
            )
        if death_class == STATE_CRASHED:
            return _verdict(
                evidence,
                STATE_CRASHED,
                ACTION_HITL,
                "the executor was not signalled and failed on its own; "
                "a human decides",
            )

        if evidence.agent_aborted:
            return _verdict(
                evidence,
                STATE_AGENT_ABORTED,
                ACTION_HITL,
                "the executor stayed up and the sub-agent quit on its own "
                "error; a human decides",
            )

        if not evidence.ever_dispatched and not evidence.preflight_skipped:
            return _verdict(
                evidence,
                STATE_NEVER_STARTED,
                ACTION_REDISPATCH,
                "the task was never dispatched",
            )

        if not getattr(evidence, "dispatch_records_available", True):
            # The plan's execution records could not be read, so there is
            # no record of an attempt to judge.  "We cannot find output
            # evidence" is not "we have evidence it produced nothing": a
            # task the framework recorded as completed is not put back in
            # the schedule on the strength of a missing file.  The
            # completion stands and carries this marker instead.
            return _verdict(
                evidence,
                STATE_COMPLETED_UNVERIFIED,
                ACTION_CONTINUE,
                "the plan's execution records could not be read, so there "
                "is no evidence this attempt produced nothing; the "
                "recorded completion stands and is marked for audit",
            )

        return _verdict(
            evidence,
            STATE_COMPLETED_EMPTY,
            ACTION_REDISPATCH,
            "the task ran and left no output evidence at all",
        )
    except Exception:  # noqa: BLE001 — a classifier must never raise
        logger.warning(
            "[retry_ledger] classifying a task failed task_id=%s",
            getattr(evidence, "task_id", None), exc_info=True,
        )
        return TerminalVerdict(
            task_id=str(getattr(evidence, "task_id", "") or ""),
            state=STATE_COMPLETED_EMPTY,
            action=ACTION_REDISPATCH,
            reason="the evidence could not be read; re-dispatching is the "
                   "safe side",
        )


# ---------------------------------------------------------------------------
# reading the crash records
# ---------------------------------------------------------------------------


def read_crash_records(plan_dir: Any) -> List[Dict[str, Any]]:
    """The plan's crash reports, newest first.

    A report that is not JSON, or is not a JSON object, is skipped
    rather than failing the read: one unreadable report must not hide
    the readable ones beside it.

    **Never raises.**
    """
    try:
        logs_dir = Path(plan_dir) / "logs"
        names = sorted(
            (p.name for p in logs_dir.iterdir()
             if p.name.startswith(_CRASH_FILE_PREFIX) and p.name.endswith(".json")),
            reverse=True,
        )
    except (OSError, TypeError, AttributeError):
        return []

    records: List[Dict[str, Any]] = []
    for name in names[:_MAX_CRASH_RECORDS]:
        try:
            parsed = json.loads((logs_dir / name).read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            continue
        if isinstance(parsed, dict):
            parsed.setdefault("_file", name)
            records.append(parsed)
    return records


def _parse_timestamp(value: Any) -> Optional[datetime]:
    """``value`` as an aware datetime, or ``None`` when it cannot be read.

    Two shapes are on disk and they are not the same: a crash record
    carries an ISO-8601 stamp with an offset
    (``2026-12-26T10:30:46.226842+00:00``) and a fact carries a
    second-resolution UTC stamp (``2026-12-26T10:48:34Z``).  A stamp
    that is neither is **not read** — the caller falls back to the old
    behaviour rather than guessing which is later.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    try:
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
    except (AttributeError, ValueError):
        return None
    return parsed


#: The fact kinds this module reads out of the plan's fact file.  They
#: are the wire vocabulary of :mod:`executor_facts`: a ``task_started``
#: says the executor began the task, a ``task_completed`` says it
#: finished it (and carries the pre-flight flag when the completion went
#: through the gate).
_FACT_KIND_TASK_STARTED = "task_started"
_FACT_KIND_TASK_COMPLETED = "task_completed"

#: "The caller did not pre-read this."  It is NOT ``None``: ``None`` is a
#: real answer ("there is no completion"), and the two must not be
#: confused — a ``None`` that silently fell through to a disk read would
#: be the bug this index exists to remove.
_NOT_PRE_READ = object()


class FactsIndex:
    """The plan's fact file, read **once** and indexed by task id.

    Why this exists
    ---------------
    The terminal-state audit asks the same question about every task the
    plan claims is ``completed``, and the answer for most of them comes
    out of the plan's fact file.  Reading that file per task is how a
    plan with a long history spends minutes before it dispatches
    anything: the file of a plan that has run for weeks is hundreds of
    megabytes, and the audit walked it once per task — a hundred and
    eighty times over the same bytes.

    So the file is read **once**, here, and what the audit needs to know
    about each task is kept in a map keyed by task id.  The answers are
    the same ones the per-task reader gave; they are just obtained
    without re-reading the file.

    What the index holds
    ---------------------
    Per task: whether it was ``started``, whether it was ``completed``,
    whether its completion came through the pre-flight gate, and when it
    last completed.  File-wide: ``records_available`` — whether the fact
    file could be read **at all**.

    ``records_available`` is the distinction the whole audit rests on:
    "the records show nothing" and "the records could not be read" are
    different answers, and collapsing them re-dispatches every task of a
    plan whose fact file is missing.  A file that exists and holds no
    fact whatsoever proves nothing either way, so it counts as
    unavailable.

    **Never raises.**  A fact file that cannot be read answers "no
    evidence", not a crash.
    """

    __slots__ = ("records_available", "_tasks")

    def __init__(
        self,
        records_available: bool = False,
        tasks: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> None:
        self.records_available = bool(records_available)
        self._tasks: Dict[str, Dict[str, Any]] = tasks or {}

    def entry(self, task_id: Any) -> Dict[str, Any]:
        """What the index holds about ``task_id`` — empty when it holds nothing."""
        return self._tasks.get(str(task_id), {})

    def started(self, task_id: Any) -> bool:
        """Whether the task was ever started."""
        return bool(self.entry(task_id).get("started"))

    def completed(self, task_id: Any) -> bool:
        """Whether the task was ever completed."""
        return bool(self.entry(task_id).get("completed"))

    def preflight_passed(self, task_id: Any) -> bool:
        """Whether the completion came through the pre-flight gate."""
        return bool(self.entry(task_id).get("preflight_passed"))

    def latest_completed_ts(self, task_id: Any) -> Optional[datetime]:
        """When the task last completed, as the fact file records it."""
        value = self.entry(task_id).get("latest_completed_ts")
        return value if isinstance(value, datetime) else None


def build_facts_index(plan_dir: Any) -> FactsIndex:
    """Read the plan's fact file **once** and index it by task id.

    One pass over the file, one map out.  The map answers, for every
    task, the questions the terminal-state audit asks:

    * was it started?
    * was it completed?
    * did that completion come through the pre-flight gate?
    * when did it last complete?

    A damaged line is skipped, exactly as :func:`executor_facts.read_facts`
    skips it — one broken byte must not stop the reader.  A file that
    cannot be read at all yields an index whose ``records_available`` is
    ``False``: "we cannot tell", which is a different answer from "the
    records show nothing".

    **Never raises.**
    """
    tasks: Dict[str, Dict[str, Any]] = {}
    saw_any_fact = False
    try:
        from executor_facts import read_facts

        for fact in read_facts(plan_dir):
            if not isinstance(fact, dict):
                continue
            # Any fact at all makes the file *available*: it records
            # something, so its silence about a task is meaningful.
            saw_any_fact = True
            kind = str(fact.get("kind") or "")
            if kind not in (_FACT_KIND_TASK_STARTED, _FACT_KIND_TASK_COMPLETED):
                continue
            task_id = str(fact.get("task_id") or "")
            entry = tasks.setdefault(task_id, {
                "started": False,
                "completed": False,
                "preflight_passed": False,
                "latest_completed_ts": None,
            })
            if kind == _FACT_KIND_TASK_STARTED:
                entry["started"] = True
                continue
            entry["completed"] = True
            if fact.get("preflight_passed"):
                entry["preflight_passed"] = True
            moment = _parse_timestamp(fact.get("ts"))
            if moment is None:
                # A stamp that cannot be read is not evidence of a time;
                # the other rows of the task's history still are.
                continue
            latest = entry["latest_completed_ts"]
            if latest is None or moment > latest:
                entry["latest_completed_ts"] = moment
    except Exception:  # noqa: BLE001 — an unreadable fact file is not a verdict
        return FactsIndex()
    return FactsIndex(records_available=saw_any_fact, tasks=tasks)


def _latest_completion(
    plan_dir: Any,
    task_id: str,
    latest_completed_ts: Any = _NOT_PRE_READ,
) -> Optional[datetime]:
    """When the task last completed, as the plan's own fact file records it.

    The fact file is the plan's record of what the executor did: one
    ``task_completed`` row per finished task.  A row whose timestamp
    cannot be read is skipped rather than guessed at, and a file that
    cannot be read at all answers ``None`` — "we do not know", which
    leaves the caller on its old behaviour.

    ``latest_completed_ts`` is the **pre-read** answer: a caller that
    has already indexed the fact file hands it down instead of paying
    for another read of the same file.  It is ``None`` when the index
    knows of no completion — a real answer, and not the same thing as
    "not pre-read", which is what the default means.
    """
    if latest_completed_ts is not _NOT_PRE_READ:
        return latest_completed_ts
    try:
        from executor_facts import read_facts

        latest: Optional[datetime] = None
        for fact in read_facts(plan_dir):
            if not isinstance(fact, dict):
                continue
            if str(fact.get("kind") or "") != "task_completed":
                continue
            if str(fact.get("task_id") or "") != str(task_id):
                continue
            moment = _parse_timestamp(fact.get("ts"))
            if moment is None:
                continue
            if latest is None or moment > latest:
                latest = moment
        return latest
    except Exception:  # noqa: BLE001 - an unreadable fact file is not a verdict
        return None


def _death_is_stale(
    plan_dir: Any,
    task_id: str,
    record: Dict[str, Any],
    latest_completed_ts: Any = _NOT_PRE_READ,
) -> bool:
    """Whether this crash record was overtaken by the task's own completion.

    A crash record says the executor died **while this task was
    running**.  It says nothing about what happened to the task
    afterwards — and the task may well have been finished by a later
    run of the same executor.  Reading the old record as the task's
    death is what turns a finished task into a re-dispatch: the
    terminal-state audit takes the crash's ``death_class`` at face
    value, and a record that says ``killed_unexpected`` sends the task
    back to the queue, again and again, until the brake trips.

    So a record whose ``crashed_at`` is **older** than a
    ``task_completed`` fact for the same task is stale, and this
    module answers "no death class" for it.

    A stamp that cannot be read — on either side — leaves the old
    behaviour in place: the record is used as it always was.  A record
    with no ``crashed_at`` at all cannot be placed on the timeline, so
    it is not treated as stale.

    ``latest_completed_ts`` is the **pre-read** completion time (see
    :func:`_latest_completion`): a caller that has already indexed the
    fact file hands it down instead of reading the same file again.
    """
    crashed_at = _parse_timestamp(record.get("crashed_at"))
    if crashed_at is None:
        return False
    completed_at = _latest_completion(
        plan_dir, task_id, latest_completed_ts=latest_completed_ts,
    )
    if completed_at is None:
        return False
    return completed_at > crashed_at


def death_class_for_task(
    plan_dir: Any,
    task_id: Any,
    *,
    crash_records: Optional[List[Dict[str, Any]]] = None,
    latest_completed_ts: Any = _NOT_PRE_READ,
) -> Optional[str]:
    """The ``death_class`` of the newest crash record naming ``task_id``.

    ``None`` means no crash record names this task, or none of them
    carries a ``death_class`` — or the record that names it was
    **overtaken by the task's own completion** (see
    :func:`_death_is_stale`): the executor died while the task was
    running, and a later run finished the task anyway, so the death is
    not this task's ending.  The field is **read**, never re-derived:
    :mod:`stop_intent` already classified the death and this module must
    not second-guess it.

    ``crash_records`` and ``latest_completed_ts`` are the **pre-read**
    answers.  Both default to "not pre-read", and in that case this
    function reads the disk exactly as it always did — so every other
    caller and every other test is unaffected.  A caller that asks the
    same question about two hundred tasks hands the crash records down
    once instead of reading the same directory two hundred times.

    **Never raises.**
    """
    if not _non_empty_text(task_id):
        return None
    wanted = str(task_id)
    records = (
        read_crash_records(plan_dir)
        if crash_records is None
        else list(crash_records)
    )
    for record in records:
        if not isinstance(record, dict):
            continue
        active = record.get("active_task_id")
        if not _non_empty_text(active) or str(active) != wanted:
            continue
        death_class = record.get("death_class")
        if not _non_empty_text(death_class):
            return None
        if _death_is_stale(
            plan_dir, wanted, record, latest_completed_ts=latest_completed_ts,
        ):
            return None
        return str(death_class)
    return None


# ---------------------------------------------------------------------------
# the ledger on disk
# ---------------------------------------------------------------------------


def retry_ledger_path(plan_dir: Any) -> Path:
    """Return the path of ``plan_dir``'s retry ledger."""
    return Path(plan_dir) / RETRY_LEDGER_FILENAME


def _empty_document() -> Dict[str, Any]:
    """The shape of a ledger that has never been written."""
    return {"version": 1, "tasks": {}, "retries": []}


def _read_document(plan_dir: Any) -> Dict[str, Any]:
    """Read the ledger, tolerating every way it can fail to be a ledger."""
    try:
        raw = retry_ledger_path(plan_dir).read_text(encoding="utf-8")
    except (OSError, ValueError, TypeError):
        return _empty_document()

    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return _empty_document()
    if not isinstance(parsed, dict):
        return _empty_document()

    document = _empty_document()
    tasks = parsed.get("tasks")
    if isinstance(tasks, dict):
        for task_id, entry in tasks.items():
            if isinstance(task_id, str) and isinstance(entry, dict):
                document["tasks"][task_id] = entry
    retries = parsed.get("retries")
    if isinstance(retries, list):
        document["retries"] = [r for r in retries if isinstance(r, dict)]
    return document


def _write_document(plan_dir: Any, document: Dict[str, Any]) -> bool:
    """Write the ledger atomically.  ``False`` means it was not written."""
    try:
        from utils.atomic_io import atomic_write_json

        path = retry_ledger_path(plan_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(path, document, reraise=True)
        return True
    except Exception:  # noqa: BLE001 — a ledger is not worth a crash
        return False


class _LedgerLock:
    """An advisory lock around the ledger's read-modify-write.

    Two executors of one plan can die at once, and a dispatcher can be
    auditing a plan while its executor writes.  Where ``fcntl`` is not
    available the lock degrades to a no-op rather than to a failure —
    the worst case is a lost update, and a lost update leaves the count
    lower, which re-launches rather than silently stopping a plan.
    """

    def __init__(self, plan_dir: Any) -> None:
        self._path = Path(plan_dir) / (RETRY_LEDGER_FILENAME + ".lock")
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


def _coerce_seconds(value: Any) -> Optional[float]:
    """``value`` as epoch seconds, or ``None``."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except (TypeError, ValueError):
            return None
    return None


def _coerce_count(value: Any) -> int:
    """``value`` as a non-negative integer count, or ``0``."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


def _normalise_entry(entry: Any) -> Dict[str, Any]:
    """``entry`` as a ledger entry with every field present."""
    if not isinstance(entry, dict):
        entry = {}
    return {
        "consecutive_kills": _coerce_count(entry.get("consecutive_kills")),
        "first_killed_at": _coerce_seconds(entry.get("first_killed_at")),
        "last_killed_at": _coerce_seconds(entry.get("last_killed_at")),
        "total_kills": _coerce_count(entry.get("total_kills")),
        "hitl_decision_id": (
            str(entry["hitl_decision_id"])
            if _non_empty_text(entry.get("hitl_decision_id"))
            else None
        ),
        "terminal_state_answer": _normalise_terminal_state_answer(
            entry.get("terminal_state_answer")
        ),
    }


def _normalise_terminal_state_answer(answer: Any) -> Optional[Dict[str, Any]]:
    """The recorded human answer, or ``None``.

    The answer is only usable when it names an **option** and the
    **state** it was given for: an answer about a crash says nothing
    about a stall, and the brake compares the two before it acts on it.
    """
    if not isinstance(answer, dict):
        return None
    option = str(answer.get("option") or "").strip()
    state = str(answer.get("state") or "").strip()
    if not option or not state:
        return None
    decision_id = str(answer.get("decision_id") or "").strip()
    return {
        "option": option,
        "state": state,
        "decision_id": decision_id or None,
        "at": _coerce_seconds(answer.get("at")),
        "granted": bool(answer.get("granted")),
    }


def read_ledger(plan_dir: Any) -> Dict[str, Any]:
    """The plan's whole retry ledger, normalised.  Never raises."""
    return _read_document(plan_dir)


def read_task_entry(plan_dir: Any, task_id: Any) -> Dict[str, Any]:
    """One task's ledger entry, normalised.  Never raises.

    An entry that was never written reads as a zeroed entry, which is
    the same thing as "no kills yet".
    """
    document = _read_document(plan_dir)
    entry = document["tasks"].get(str(task_id)) if _non_empty_text(task_id) else None
    return _normalise_entry(entry)


# ---------------------------------------------------------------------------
# the brake
# ---------------------------------------------------------------------------


def _mutate_entry(
    plan_dir: Any, task_id: str, mutate: Any,
) -> Dict[str, Any]:
    """Read-modify-write one task's entry under the ledger lock.

    ``mutate`` receives the normalised entry and returns the entry to
    store.  The stored entry is returned; on a write that failed, the
    entry that *would* have been stored is returned anyway, so a caller
    reading a decision is never handed a stale count because the disk
    was full.
    """
    stored: Dict[str, Any] = {}
    try:
        with _LedgerLock(plan_dir):
            document = _read_document(plan_dir)
            entry = _normalise_entry(document["tasks"].get(task_id))
            stored = mutate(dict(entry))
            document["tasks"][task_id] = stored
            if not _write_document(plan_dir, document):
                logger.warning(
                    "[retry_ledger] could not write the ledger "
                    "plan_dir=%s task_id=%s; the decision below is what "
                    "this call computed",
                    plan_dir, task_id,
                )
    except Exception:  # noqa: BLE001 — a ledger must never raise
        logger.warning(
            "[retry_ledger] updating the ledger failed plan_dir=%s "
            "task_id=%s",
            plan_dir, task_id, exc_info=True,
        )
    return stored


def record_executor_kill(
    plan_dir: Any,
    task_id: Any,
    *,
    state: str = STATE_KILLED_UNEXPECTED,
    killed_at: Optional[float] = None,
    shorter_timeout: bool = False,
) -> BrakeDecision:
    """Record that ``task_id`` was killed, and decide whether to re-launch.

    The three questions, in order:

    1. **Is this the first kill of a run?**  Then it re-launches.  The
       run's clock starts here, at this kill.
    2. **Was there a preceding kill in this run, and is this one inside
       :data:`RETRY_WINDOW_SECONDS` of the *first* kill of the run?**
       Then the window brake trips: no re-launch, an alert, and a human
       is asked.  The window is anchored at the first kill of the run,
       so a re-launch that ran for 40 minutes cannot reset it.
    3. **Has the run reached :data:`RETRY_ABSOLUTE_CAP` consecutive
       kills?**  Then the cap trips, whatever the gaps were — this is
       what stops a task that dies every 31 minutes from re-launching
       forever.

    The count is per ``task_id``: a kill on another task touches another
    entry and spends nothing here.

    **Never raises.**
    """
    wanted = str(task_id) if _non_empty_text(task_id) else ""
    now = _coerce_seconds(killed_at)
    if now is None:
        now = time.time()

    def _mutate(entry: Dict[str, Any]) -> Dict[str, Any]:
        run_length = _coerce_count(entry.get("consecutive_kills"))
        first = _coerce_seconds(entry.get("first_killed_at"))
        if run_length <= 0 or first is None:
            # The first kill of a run: this kill starts the clock.
            first = now
        entry["consecutive_kills"] = run_length + 1
        entry["first_killed_at"] = first
        entry["last_killed_at"] = now
        entry["total_kills"] = _coerce_count(entry.get("total_kills")) + 1
        return entry

    stored = _mutate_entry(plan_dir, wanted, _mutate) if wanted else {}
    if not stored:
        stored = _mutate(_normalise_entry(None))

    consecutive = _coerce_count(stored.get("consecutive_kills"))
    first = _coerce_seconds(stored.get("first_killed_at"))
    last = _coerce_seconds(stored.get("last_killed_at"))
    preceding = consecutive - 1

    window_tripped = (
        preceding >= 1
        and first is not None
        and (now - first) <= RETRY_WINDOW_SECONDS
    )
    cap_tripped = consecutive >= RETRY_ABSOLUTE_CAP

    if window_tripped:
        brake = BRAKE_WINDOW
        retry = False
        reason = (
            f"task {wanted!r} was killed again "
            f"{max(0.0, now - (first if first is not None else now)):.0f}s "
            f"after the first kill of this run, inside the "
            f"{RETRY_WINDOW_SECONDS}s window; not re-launching"
        )
    elif cap_tripped:
        brake = BRAKE_ABSOLUTE_CAP
        retry = False
        reason = (
            f"task {wanted!r} has been killed {consecutive} times in a "
            f"row, at the absolute cap of {RETRY_ABSOLUTE_CAP}; not "
            f"re-launching"
        )
    else:
        brake = BRAKE_FIRST_KILL
        retry = True
        reason = (
            f"task {wanted!r} has been killed {consecutive} time(s) in a "
            f"row; re-launching"
        )

    action = ACTION_RETRY_ONCE if retry else ACTION_ALERT_AND_HITL
    if retry and shorter_timeout:
        action = ACTION_RETRY_ONCE_SHORTER_TIMEOUT

    return BrakeDecision(
        task_id=wanted,
        state=state,
        retry=retry,
        brake=brake,
        action=action,
        consecutive_kills=consecutive,
        first_killed_at=first,
        last_killed_at=last,
        alert=not retry,
        hitl_required=not retry,
        shorter_timeout=bool(shorter_timeout),
        reason=reason,
    )


def apply_retry_brake(
    plan_dir: Any,
    verdict: TerminalVerdict,
    *,
    now: Optional[float] = None,
) -> BrakeDecision:
    """Turn a verdict into a final action, recording the kill if it is one.

    Only the two re-launching states — ``killed_unexpected`` and
    ``stalled`` — reach the brake.  Every other state is returned as it
    was classified, with ``retry=False``: a declared stop, a crash, an
    aborted sub-agent, a re-dispatch and a completion all have their own
    answer and none of them is "re-launch the executor".

    **A human's answer comes first.**  The brake is the framework's own
    arithmetic — how many times a task was killed, inside which window
    — and a human's answer to *"what should happen to this task?"* is
    not arithmetic.  When the task's ledger carries that answer for
    this state, it decides:

    * ``skip`` / ``abort_plan`` — the task is **settled**: it is not
      re-launched, nobody is asked about it again, and the standing
      answer stays in force;
    * ``relaunch`` — the task gets **exactly one** more attempt.  The
      attempt is granted once; when it has been granted, the answer is
      spent, and the task is settled the same way ``skip`` settles it.

    So the same crash evidence is never asked about twice: the answer
    that settled it is still in the ledger, and the brake reads it.

    **Never raises.**
    """
    try:
        task_id = str(getattr(verdict, "task_id", "") or "")
        state = str(getattr(verdict, "state", "") or "")
        decided = _apply_terminal_state_answer(plan_dir, task_id, state)
        if decided is not None:
            return decided
        if not getattr(verdict, "retry_subject_to_brake", False):
            entry = read_task_entry(plan_dir, task_id)
            return BrakeDecision(
                task_id=task_id,
                state=state,
                retry=False,
                brake=BRAKE_NOT_APPLICABLE,
                action=str(getattr(verdict, "action", ACTION_HITL) or ACTION_HITL),
                consecutive_kills=_coerce_count(entry.get("consecutive_kills")),
                first_killed_at=_coerce_seconds(entry.get("first_killed_at")),
                last_killed_at=_coerce_seconds(entry.get("last_killed_at")),
                alert=False,
                hitl_required=(
                    str(getattr(verdict, "action", ACTION_HITL) or ACTION_HITL)
                    == ACTION_HITL
                ),
                shorter_timeout=bool(getattr(verdict, "shorter_timeout", False)),
                reason=str(getattr(verdict, "reason", "") or ""),
            )
        return record_executor_kill(
            plan_dir,
            getattr(verdict, "task_id", ""),
            state=getattr(verdict, "state", STATE_KILLED_UNEXPECTED),
            killed_at=now,
            shorter_timeout=bool(getattr(verdict, "shorter_timeout", False)),
        )
    except Exception:  # noqa: BLE001 — a brake must never raise
        logger.warning(
            "[retry_ledger] applying the brake failed task_id=%s",
            getattr(verdict, "task_id", None), exc_info=True,
        )
        return BrakeDecision(
            task_id=str(getattr(verdict, "task_id", "") or ""),
            state=str(getattr(verdict, "state", "") or ""),
            retry=False,
            brake=BRAKE_NOT_APPLICABLE,
            action=ACTION_HITL,
            consecutive_kills=0,
            first_killed_at=None,
            last_killed_at=None,
            alert=True,
            hitl_required=True,
            shorter_timeout=False,
            reason="the brake could not be read; asking a human is the "
                   "safe side",
        )


def _apply_terminal_state_answer(
    plan_dir: Any, task_id: str, state: str,
) -> Optional[BrakeDecision]:
    """What the human's answer to the terminal-state question says now.

    ``None`` means "the answer does not apply": there is none, it was
    given for another state, or the one attempt it authorised has
    already been granted.
    """
    if not task_id or not state:
        return None
    entry = read_task_entry(plan_dir, task_id)
    answer = entry.get("terminal_state_answer")
    if not isinstance(answer, dict):
        return None
    if str(answer.get("state") or "") != state:
        return None
    option = str(answer.get("option") or "")
    granted = bool(answer.get("granted"))

    def _settled(reason: str) -> BrakeDecision:
        return BrakeDecision(
            task_id=task_id,
            state=state,
            retry=False,
            brake=BRAKE_HUMAN_DECISION,
            action=ACTION_HOLD_FOR_RESUME,
            consecutive_kills=_coerce_count(entry.get("consecutive_kills")),
            first_killed_at=_coerce_seconds(entry.get("first_killed_at")),
            last_killed_at=_coerce_seconds(entry.get("last_killed_at")),
            alert=False,
            hitl_required=False,
            shorter_timeout=False,
            reason=reason,
        )

    if option in TERMINAL_SETTLING_ANSWERS:
        return _settled(
            "the human answered the terminal-state question with "
            f"{option!r}: this task is not re-launched and is not asked "
            "about again"
        )

    if option != TERMINAL_ANSWER_RELAUNCH:
        return None

    if granted:
        # The one attempt this answer authorised has been given.  The
        # answer is spent, and the task is settled: it is not
        # re-launched again and nobody is asked about it again.
        return _settled(
            "the human authorised one more attempt with "
            f"{option!r}, and that attempt has been given; this task is "
            "not re-launched and is not asked about again"
        )

    # The answer authorises exactly one more attempt.  It is marked as
    # granted here, so the next brake read does not grant a second one.
    def _grant(entry_to_update: Dict[str, Any]) -> Dict[str, Any]:
        recorded = entry_to_update.get("terminal_state_answer")
        if isinstance(recorded, dict):
            recorded = dict(recorded)
            recorded["granted"] = True
            entry_to_update["terminal_state_answer"] = recorded
        return entry_to_update

    _mutate_entry(plan_dir, task_id, _grant)
    return BrakeDecision(
        task_id=task_id,
        state=state,
        retry=True,
        brake=BRAKE_HUMAN_DECISION,
        action=ACTION_RETRY_ONCE,
        consecutive_kills=_coerce_count(entry.get("consecutive_kills")),
        first_killed_at=_coerce_seconds(entry.get("first_killed_at")),
        last_killed_at=_coerce_seconds(entry.get("last_killed_at")),
        alert=False,
        hitl_required=False,
        shorter_timeout=False,
        reason=(
            "the human answered the terminal-state question with "
            f"{option!r}: one more attempt is granted"
        ),
    )


def note_task_success(plan_dir: Any, task_id: Any) -> bool:
    """Clear ``task_id``'s consecutive kill count.  Never raises.

    The count is **consecutive**, so a success is what ends a run of
    kills.  Two kills with a success between them are two incidents, and
    the second one starts from zero — including for the absolute cap.
    """
    wanted = str(task_id) if _non_empty_text(task_id) else ""
    if not wanted:
        return False

    def _mutate(entry: Dict[str, Any]) -> Dict[str, Any]:
        entry["consecutive_kills"] = 0
        entry["first_killed_at"] = None
        entry["last_killed_at"] = None
        return entry

    _mutate_entry(plan_dir, wanted, _mutate)
    return True


def note_hitl_answered(
    plan_dir: Any, task_id: Any, *, decision_id: Optional[str] = None,
) -> bool:
    """Clear ``task_id``'s count because a human answered.  Never raises.

    A human saying "go on" is not overridden by arithmetic: the count
    starts again from zero, and the decision that cleared it is
    recorded on the entry so a reader can see *why* it was cleared.
    """
    wanted = str(task_id) if _non_empty_text(task_id) else ""
    if not wanted:
        return False

    def _mutate(entry: Dict[str, Any]) -> Dict[str, Any]:
        entry["consecutive_kills"] = 0
        entry["first_killed_at"] = None
        entry["last_killed_at"] = None
        if _non_empty_text(decision_id):
            entry["hitl_decision_id"] = str(decision_id)
        return entry

    _mutate_entry(plan_dir, wanted, _mutate)
    return True


def note_terminal_state_answer(
    plan_dir: Any,
    task_id: Any,
    *,
    option: Any,
    state: Any,
    decision_id: Optional[str] = None,
) -> bool:
    """Record what a human answered to the terminal-state question.

    The question the framework asks a human about a task that died is
    *"what should happen to it?"* — and the answer is **the only** thing
    that says what happens to it.  Without this record the answer sat
    in the decision table and nothing ever read it: the same crash was
    asked again and again, and ``skip`` and ``relaunch`` had exactly
    the same effect, which was none.

    The answer is recorded **against the state it was given for**: an
    answer about a crash says nothing about a stall, and the brake
    compares the two before it acts.

    **An answer is recorded once.**  The same decision is written again
    by every audit that reads it, and a re-write must not undo what the
    first write settled — in particular it must not hand back a
    re-launch that was already granted.  So an answer that is already
    there, under the same decision, is left exactly as it is.

    Never raises.
    """
    wanted = str(task_id) if _non_empty_text(task_id) else ""
    if not wanted:
        return False
    chosen = str(option or "").strip()
    answered_state = str(state or "").strip()
    if not chosen or not answered_state:
        return False
    asked = str(decision_id or "").strip() or None

    def _mutate(entry: Dict[str, Any]) -> Dict[str, Any]:
        recorded = entry.get("terminal_state_answer")
        if isinstance(recorded, dict):
            same_decision = (
                asked is not None
                and str(recorded.get("decision_id") or "") == asked
            )
            if same_decision:
                # Already recorded — leave the grant alone.
                return entry
        entry["terminal_state_answer"] = {
            "option": chosen,
            "state": answered_state,
            "decision_id": asked,
            "at": time.time(),
            "granted": False,
        }
        return entry

    _mutate_entry(plan_dir, wanted, _mutate)
    return True


# ---------------------------------------------------------------------------
# the workspace a re-launch inherits
# ---------------------------------------------------------------------------


def count_uncommitted_changes(project_dir: Any) -> int:
    """How many lines ``git status --porcelain`` prints for ``project_dir``.

    **This is the only git command that writes nothing, and the only one
    this module runs against the working tree.**  A re-launch is a
    continuation: the half-finished work of the attempt that died is the
    most valuable thing on disk, and the next attempt is meant to inherit
    it.  So nothing here stashes, checks out, resets, cleans or patches —
    the number is *counted*, never acted on.

    ``0`` is returned when there is no directory, no git repository, or a
    git that cannot be run: "nothing to report" is an answer, and a
    missing count must never become a reason to touch the tree.

    **Never raises.**
    """
    try:
        completed = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(project_dir),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except Exception:  # noqa: BLE001 — a missing git is not a failure
        return 0
    if completed.returncode != 0:
        return 0
    return sum(1 for line in (completed.stdout or "").splitlines() if line.strip())


def task_commit_exists(project_dir: Any, task_id: Any) -> bool:
    """Whether a ``[task-<id>]`` commit exists in ``project_dir``.

    Read-only: ``git log`` opens no index and writes nothing.  The grep
    is a fixed string because ``[task-<id>]`` is a character class to a
    regular expression and would match every commit.

    **Never raises.**
    """
    if not _non_empty_text(task_id):
        return False
    try:
        completed = subprocess.run(
            [
                "git", "log", "--all", "--format=%H",
                "--fixed-strings", "--grep", f"[task-{task_id}]",
            ],
            cwd=str(project_dir),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except Exception:  # noqa: BLE001 — a missing git is not a failure
        return False
    if completed.returncode != 0:
        return False
    return bool((completed.stdout or "").strip())


#: The ``[task-<id>]`` marker inside a commit message.  It is matched as
#: a **literal**: to a regular expression ``[task-x]`` is a character
#: class, and it would match every commit whose message happens to
#: contain one of those letters.
_TASK_MARKER_RE = re.compile(r"\[task-([^\]\n]*)\]")


def task_commits_present(
    project_dir: Any, task_ids: Iterable[Any],
) -> Set[str]:
    """Which of ``task_ids`` have a ``[task-<id>]`` commit in ``project_dir``.

    The same question :func:`task_commit_exists` asks, asked of a whole
    plan in **one** ``git log``.  Asking it per task means one
    repository walk per task, and the terminal-state audit asks it about
    every task the plan claims is ``completed`` — on a plan with a long
    history that is hundreds of walks before the executor can dispatch
    anything.

    The answer is the same one the single-task reader gives, because it
    is the same test: ``[task-<id>]`` appears in a commit message, as a
    literal substring.  ``git log --grep`` searches the whole message —
    subject and body — so reading ``%B`` (subject plus body) and looking
    for the marker answers exactly the same question.

    A git that fails, times out, or is not there answers **"none of
    them"**: the same answer :func:`task_commit_exists` gives, and the
    same answer a missing repository gives.  **Never raises.**
    """
    wanted: List[str] = []
    for task_id in task_ids or ():
        if not _non_empty_text(task_id):
            continue
        text = str(task_id)
        if text not in wanted:
            wanted.append(text)
    if not wanted:
        return set()
    try:
        completed = subprocess.run(
            # ``%H`` and ``%B`` are separated by NUL so that a commit
            # message cannot run into the next one; the NULs become
            # newlines below, which no marker contains, so a marker can
            # never be split across two commits.
            ["git", "log", "--all", "--format=%H%x00%B%x00"],
            cwd=str(project_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            check=False,
        )
    except Exception:  # noqa: BLE001 — a missing git is not a failure
        return set()
    if completed.returncode != 0:
        return set()
    output = completed.stdout or ""
    if not output.strip():
        return set()

    haystack = output.replace("\x00", "\n")
    markers = set(_TASK_MARKER_RE.findall(haystack))
    found: Set[str] = set()
    for task_id in wanted:
        if task_id in markers:
            found.add(task_id)
        elif "]" in task_id or "\n" in task_id:
            # An id the marker pattern cannot express — it contains the
            # closing bracket itself.  Fall back to the literal test
            # ``task_commit_exists`` uses, so the two agree on every id.
            if f"[task-{task_id}]" in haystack:
                found.add(task_id)
    return found


def record_retry(
    plan_dir: Any,
    task_id: Any,
    *,
    state: str,
    action: str,
    project_dir: Any = None,
    brake: str = BRAKE_NOT_APPLICABLE,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Write down that a re-launch happened, and what it inherited.

    The record is an audit trail, and the sentence it carries is the one
    an operator needs when they ask "what did the second attempt start
    from?": **this re-launch inherited N uncommitted changes.**  N is the
    number of lines ``git status --porcelain`` printed at the moment the
    re-launch was decided.

    The workspace is **not** touched to produce that number — see
    :func:`count_uncommitted_changes`.  The record is returned so a
    caller can log it without re-reading the file.

    **Never raises.**
    """
    wanted = str(task_id) if _non_empty_text(task_id) else ""
    moment = _coerce_seconds(now)
    if moment is None:
        moment = time.time()

    inherited = (
        count_uncommitted_changes(project_dir) if project_dir is not None else 0
    )
    record = {
        "task_id": wanted,
        "state": str(state or ""),
        "action": str(action or ""),
        "brake": str(brake or BRAKE_NOT_APPLICABLE),
        "recorded_at": moment,
        "inherited_uncommitted_changes": inherited,
        "workspace_touched": False,
        "note": (
            f"本次重拉继承了 {inherited} 个未提交改动"
            if inherited
            else "本次重拉继承了 0 个未提交改动"
        ),
    }

    try:
        with _LedgerLock(plan_dir):
            document = _read_document(plan_dir)
            document["retries"].append(record)
            if not _write_document(plan_dir, document):
                logger.warning(
                    "[retry_ledger] could not record the re-launch "
                    "plan_dir=%s task_id=%s",
                    plan_dir, wanted,
                )
    except Exception:  # noqa: BLE001 — a ledger must never raise
        logger.warning(
            "[retry_ledger] recording a re-launch failed plan_dir=%s "
            "task_id=%s",
            plan_dir, wanted, exc_info=True,
        )
    return record


def read_retry_records(plan_dir: Any) -> List[Dict[str, Any]]:
    """Every re-launch this plan has recorded, oldest first.  Never raises."""
    return list(_read_document(plan_dir)["retries"])
