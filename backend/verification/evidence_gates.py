"""The machinery behind the three "do not be fooled by fake evidence" gates.

Why this module exists
----------------------
Three separate places in the verification loop were willing to believe a
claim that nothing had checked:

1. **A repair task was dispatched on the strength of a ``test_command``
   nobody had ever seen fail.**  The executor's own pre-flight runs that
   command before spawning a subagent and skips the task when it is
   green — so a command that is green *before* the repair proves the task
   can never verify the defect it claims to fix.  The gate here is the
   **negative control**: run the command on the pre-repair tree, and
   refuse to dispatch the task when it was already green.
2. **The termination gate counted "the same failure repeated N times"
   without ever asking whether the repairs in those rounds had actually
   landed.**  A round whose repair task was completed by a pre-flight
   skip has no commit, so nothing was repaired; counting it as a spent
   attempt makes "we tried three times" a false premise.  The gate here
   builds the **stuck evidence** and decides whether every round in it
   was a genuine repair.
3. **The report mirrored the database verbatim**, so a row that said
   ``status=completed`` next to an empty ``commit_sha`` read exactly like
   a row that had really shipped.  The gate here only *labels* the
   contradiction (see :data:`CONTRADICTION_COMPLETED_WITHOUT_COMMIT`).

Everything in this module is a pure decision or a bounded side effect:
no database writes, no state-machine transitions, no notifications.  The
orchestrator owns *when* a gate runs; this module owns *what it says*.

The three verdicts of a negative control
----------------------------------------
A negative control answers one question — "does this command reproduce
the failure the task claims to fix?" — and it can only answer it three
ways:

``red``
    The command exited non-zero on the pre-repair tree.  It reproduces
    the failure, so the task is credible and is dispatched.
``green``
    The command exited 0 on the pre-repair tree (or cannot report a
    failure at all).  It does not cover the defect, so the task
    definition is wrong and must not be dispatched.
``inconclusive``
    The command never got to answer: no command, no working directory,
    a timeout, or an environment that could not start it.  This is
    **neither** red nor green — the environment's failure is not a
    statement about the task, so the task is still dispatched and
    carries the marker.

The distinction between ``green`` and ``inconclusive`` is the whole
point of the boundary: swallowing a task because the machine was busy
would be a worse bug than the one this gate closes.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set

__all__ = [
    "CONTRADICTION_COMPLETED_WITHOUT_COMMIT",
    "DEFAULT_NEGATIVE_CONTROL_TIMEOUT_SEC",
    "END_REASON_COMMITTED",
    "END_REASON_COMMIT_NOT_IN_HISTORY",
    "END_REASON_CRASHED",
    "END_REASON_NO_COMMIT_RECORDED",
    "END_REASON_NO_REPAIR_TASK",
    "END_REASON_NOT_COMPLETED",
    "END_REASON_PREFLIGHT_SKIPPED",
    "MARKER_NEGATIVE_CONTROL_INCONCLUSIVE",
    "NEGATIVE_CONTROL_GREEN",
    "NEGATIVE_CONTROL_INCONCLUSIVE",
    "NEGATIVE_CONTROL_RED",
    "STATUS_REJECTED_UNVERIFIABLE",
    "NegativeControlResult",
    "build_stuck_evidence",
    "count_uncommitted_changes",
    "evidence_item_is_genuine",
    "run_negative_control",
    "stuck_evidence_is_genuine",
]


# ---------------------------------------------------------------------------
# Gate 1 — the negative control
# ---------------------------------------------------------------------------

#: The command exited non-zero on the pre-repair tree: it reproduces the
#: failure the task claims to fix, so the task is credible.
NEGATIVE_CONTROL_RED = "red"

#: The command exited 0 on the pre-repair tree: it does not cover the
#: defect, so the task definition is wrong.
NEGATIVE_CONTROL_GREEN = "green"

#: The command never got to answer (no command, no directory, a timeout,
#: an environment that could not start it).  Neither red nor green.
NEGATIVE_CONTROL_INCONCLUSIVE = "inconclusive"

#: The status a rejected repair task carries instead of being dispatched.
STATUS_REJECTED_UNVERIFIABLE = "rejected_unverifiable"

#: The marker an inconclusive negative control stamps on a task that is
#: dispatched anyway.  The task is *not* dropped: an environment problem
#: is not a statement about the task.
MARKER_NEGATIVE_CONTROL_INCONCLUSIVE = "negative_control_inconclusive"

#: How long one negative control may run.  A command that needs longer
#: than this on the pre-repair tree is not a command this gate can
#: judge, so it is ``inconclusive`` rather than a guess either way.
DEFAULT_NEGATIVE_CONTROL_TIMEOUT_SEC = 120.0

#: Shell exit codes that mean "the command never ran": 126 is
#: "found but not executable", 127 is "command not found".  Both are
#: environment answers, not test answers, so they are ``inconclusive``
#: rather than ``red`` — a red verdict would claim the command reproduces
#: a failure it never even attempted.
_NON_RUNNING_EXIT_CODES = frozenset({126, 127})

#: The suffix strip that keeps an ``echo TEST_RESULT`` tail from turning
#: every exit code into 0.  The same shape
#: ``AutonomousAgent._clean_test_command`` removes, kept here so this
#: module does not have to import the executor to run a command.
_ECHO_RESULT_SUFFIX = re.compile(
    r"""\s*[;|&]+\s*echo\s+["']?TEST_RESULT:[^"']*["']?"""
)


@dataclass
class NegativeControlResult:
    """One negative control's answer, and the evidence behind it."""

    verdict: str
    exit_code: Optional[int] = None
    reason: str = ""
    command: str = ""
    cwd: str = ""
    #: How many uncommitted changes were in the tree when the control
    #: ran.  ``None`` means "not a git tree / could not be read".  The
    #: control **records** this and never acts on it: a half-finished
    #: repair left in the tree is the operator's to deal with, and
    #: tidying it up would change the very tree the control measures.
    uncommitted_changes: Optional[int] = None

    def as_dict(self) -> Dict[str, Any]:
        return {
            "verdict": self.verdict,
            "exit_code": self.exit_code,
            "reason": self.reason,
            "command": self.command,
            "cwd": self.cwd,
            "uncommitted_changes": self.uncommitted_changes,
        }


def count_uncommitted_changes(cwd: Any) -> Optional[int]:
    """How many paths git reports as changed in ``cwd``.

    ``None`` when ``cwd`` is not a git work tree or git could not be
    run.  A count nobody can read is a count nobody may act on, and this
    one is only ever recorded — never used to decide anything.
    """
    if not cwd:
        return None
    try:
        completed = subprocess.run(  # nosec B603 - fixed argv, no shell
            ["git", "status", "--porcelain"],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return len([line for line in (completed.stdout or "").splitlines() if line.strip()])


def _clean_command(command: str) -> str:
    """Drop an ``echo TEST_RESULT`` tail so the exit code is the test's."""
    return _ECHO_RESULT_SUFFIX.sub("", command).rstrip(" ;&|")


def _command_cannot_report_failure(command: str) -> Optional[str]:
    """Why ``command`` can never report a failure, or ``None``.

    Delegates to :func:`test_command_quality.inspect_command`.  A
    command that structurally cannot exit non-zero is *green whatever the
    tree looks like* — so it is the strongest possible "this task does
    not verify anything" answer, and the negative control reports it as
    ``green`` rather than ``inconclusive``.  The import is deferred so
    this module stays importable on its own.
    """
    try:
        from test_command_quality import inspect_command
    except Exception:  # noqa: BLE001 — a missing inspector is not a verdict
        return None
    try:
        issues = inspect_command(command)
    except Exception:  # noqa: BLE001 — the inspector is defensive by contract
        return None
    if not issues:
        return None
    first = issues[0]
    return f"{getattr(first, 'code', 'unusable_command')}: {getattr(first, 'detail', '')}"


def _output_is_a_vacuous_pass(output: str) -> Optional[str]:
    """Why ``output`` says "green" without having run anything, or ``None``."""
    try:
        from test_command_quality import find_vacuous_pass
    except Exception:  # noqa: BLE001
        return None
    try:
        found = find_vacuous_pass(output)
    except Exception:  # noqa: BLE001
        return None
    if found is None:
        return None
    return f"{getattr(found, 'code', 'vacuous_pass')}: {getattr(found, 'detail', '')}"


def run_negative_control(
    command: Any,
    cwd: Any,
    *,
    timeout: float = DEFAULT_NEGATIVE_CONTROL_TIMEOUT_SEC,
) -> NegativeControlResult:
    """Run ``command`` on the pre-repair tree and say what it proves.

    The tree is **not** touched: no stash, no checkout, no clean.  A
    control that tidied the tree up first would be measuring a tree the
    repair round never sees, and a half-finished repair in the working
    directory is the operator's business.  The count of uncommitted
    changes is recorded on the result instead.

    Parameters
    ----------
    command:
        The repair task's ``test_command``.  Empty means the task has
        none, which is ``inconclusive`` — the control has nothing to run
        and must not invent an answer.
    cwd:
        The tree the repair will run in.  Missing means ``inconclusive``.
    timeout:
        Seconds the command may take.  A timeout is ``inconclusive``: a
        slow machine is not a statement about the task.

    Returns
    -------
    :class:`NegativeControlResult` — never raises.
    """
    text = str(command or "").strip()
    directory = str(cwd or "").strip()
    uncommitted = count_uncommitted_changes(directory) if directory else None

    if not text:
        return NegativeControlResult(
            verdict=NEGATIVE_CONTROL_INCONCLUSIVE,
            reason="no test_command on the task",
            cwd=directory,
            uncommitted_changes=uncommitted,
        )
    if not directory or not Path(directory).exists():
        return NegativeControlResult(
            verdict=NEGATIVE_CONTROL_INCONCLUSIVE,
            reason=f"the tree to run in does not exist: {directory or '(none)'}",
            command=text,
            cwd=directory,
            uncommitted_changes=uncommitted,
        )

    cleaned = _clean_command(text)

    unusable = _command_cannot_report_failure(cleaned)
    if unusable is not None:
        # A command that cannot report a failure is green on every tree.
        # That is not an environment problem, so it is the gate's
        # ``green``: the task definition is what is wrong.
        return NegativeControlResult(
            verdict=NEGATIVE_CONTROL_GREEN,
            reason=f"the command cannot report a failure ({unusable})",
            command=text,
            cwd=directory,
            uncommitted_changes=uncommitted,
        )

    try:
        completed = subprocess.run(  # nosec B602 - task-authored shell pipeline
            cleaned,
            shell=True,
            cwd=directory,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return NegativeControlResult(
            verdict=NEGATIVE_CONTROL_INCONCLUSIVE,
            reason=f"the command did not finish within {timeout:g}s",
            command=text,
            cwd=directory,
            uncommitted_changes=uncommitted,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return NegativeControlResult(
            verdict=NEGATIVE_CONTROL_INCONCLUSIVE,
            reason=f"the command could not be started ({type(exc).__name__}: {exc})",
            command=text,
            cwd=directory,
            uncommitted_changes=uncommitted,
        )

    code = completed.returncode
    if code in _NON_RUNNING_EXIT_CODES:
        return NegativeControlResult(
            verdict=NEGATIVE_CONTROL_INCONCLUSIVE,
            exit_code=code,
            reason=(
                f"the shell reported exit {code} — the command never ran, "
                f"so it neither reproduced nor cleared the failure"
            ),
            command=text,
            cwd=directory,
            uncommitted_changes=uncommitted,
        )
    if code != 0:
        return NegativeControlResult(
            verdict=NEGATIVE_CONTROL_RED,
            exit_code=code,
            reason=f"the command failed on the pre-repair tree (exit {code})",
            command=text,
            cwd=directory,
            uncommitted_changes=uncommitted,
        )

    output = (completed.stdout or "") + "\n" + (completed.stderr or "")
    vacuous = _output_is_a_vacuous_pass(output)
    return NegativeControlResult(
        verdict=NEGATIVE_CONTROL_GREEN,
        exit_code=0,
        reason=(
            f"the command exited 0 without running anything ({vacuous})"
            if vacuous is not None
            else "the command already passed on the pre-repair tree"
        ),
        command=text,
        cwd=directory,
        uncommitted_changes=uncommitted,
    )


# ---------------------------------------------------------------------------
# Gate 2 — the stuck evidence
# ---------------------------------------------------------------------------

#: A repair task produced a commit that is in the repository's history.
END_REASON_COMMITTED = "committed"

#: The row names a commit, but no ``[task-<id>]`` commit is in history.
END_REASON_COMMIT_NOT_IN_HISTORY = "commit_not_in_history"

#: The row says ``completed`` and names no commit.  This is the shape a
#: pre-flight skip leaves behind, and it is what makes "we repaired this
#: three times" a false premise.
END_REASON_NO_COMMIT_RECORDED = "no_commit_recorded"

#: The executor's own log says the pre-flight passed and the subagent was
#: never invoked.
END_REASON_PREFLIGHT_SKIPPED = "preflight_skipped"

#: A crash report names this task.
END_REASON_CRASHED = "crashed"

#: The round failed and no repair task was ever written for it.
END_REASON_NO_REPAIR_TASK = "no_repair_task"

#: The row exists but is not in a completed state.
END_REASON_NOT_COMPLETED = "not_completed"

#: The end reasons that are **not** a genuine repair, with the reason a
#: reader needs.  Any one of them in any round refuses the termination.
#:
#: Every entry here is *positive evidence of a false claim*: a row that
#: says the repair finished while nothing landed.  That is the only thing
#: this gate is about, and the distinction matters — the two end reasons
#: that are deliberately **absent** are honest statements, not lies:
#:
#: * ``no_repair_task`` — the round failed and nothing was generated for
#:   it.  There is no claim to contradict.  Refusing here would make a
#:   round that legitimately produced no repair task uncountable, and
#:   would turn the repair budget into an open loop.
#: * ``not_completed`` — the row says the task did not complete.  The
#:   repair ran and failed, which is exactly what the counter is for:
#:   "we tried three times and it still fails".
#:
#: So the gate refuses on the accident's shape — completed with no
#: commit, a commit that is not in history, a pre-flight skip, a crash
#: record — and stays out of the way of a round that told the truth.
_NOT_GENUINE_REASONS: Dict[str, str] = {
    END_REASON_PREFLIGHT_SKIPPED: (
        "the executor's pre-flight passed and skipped the subagent, so "
        "nothing was repaired"
    ),
    END_REASON_NO_COMMIT_RECORDED: (
        "the task is recorded completed but produced no commit, so there "
        "is no repair to count"
    ),
    END_REASON_COMMIT_NOT_IN_HISTORY: (
        "the row names a commit that is not in the repository's history"
    ),
    END_REASON_CRASHED: "a crash report names this task",
}

#: The deliverable that is not expected to produce a commit.
_REPORT_DELIVERABLE = "report"


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _row_round(row: Mapping[str, Any]) -> int:
    return _as_int(row.get("round"), 0)


def _row_vp(row: Mapping[str, Any]) -> str:
    for key in ("failed_vp_id", "vp_id"):
        value = str(row.get(key) or "").strip()
        if value:
            return value
    return ""


def _row_id(row: Mapping[str, Any]) -> str:
    for key in ("id", "task_id"):
        value = str(row.get(key) or "").strip()
        if value:
            return value
    return ""


def build_stuck_evidence(
    vp_ids: Sequence[str],
    plan_tasks: Mapping[str, Mapping[str, Any]],
    rounds_by_vp: Mapping[str, Iterable[int]],
    *,
    preflight_skipped_task_ids: Iterable[str] = (),
    crashed_task_ids: Iterable[str] = (),
    committed_task_ids: Iterable[str] = (),
) -> List[Dict[str, Any]]:
    """The raw evidence behind "this failure repeated N times".

    One item per (round, verification point) that the same-cause counter
    is counting, carrying the repair task that round wrote, the row's
    ``status`` and ``commit_sha``, and why that round ended the way it
    did.  Nothing here is inferred from the counter: the counter says
    "three rounds", this says what happened in each of them.

    Parameters
    ----------
    vp_ids:
        The verification points whose same-cause count reached the cap.
    plan_tasks:
        ``task_id -> row`` as read from ``plan_tasks``.
    rounds_by_vp:
        ``vp_id -> the rounds that point failed in``.  A round with no
        row at all is itself evidence and is reported as
        :data:`END_REASON_NO_REPAIR_TASK`.
    preflight_skipped_task_ids:
        Task ids the executor's log says were skipped by a passing
        pre-flight.
    crashed_task_ids:
        Task ids a crash report names.
    committed_task_ids:
        Task ids that have a ``[task-<id>]`` commit in history.

    Returns
    -------
    A list of dicts, sorted by ``(vp_id, round)``.  Every item carries
    ``round`` / ``vp_id`` / ``repair_task_id`` / ``task_status`` /
    ``commit_sha`` / ``end_reason``, plus ``genuine`` and
    ``not_genuine_reasons`` so a refusal is auditable.
    """
    preflight = {str(item) for item in preflight_skipped_task_ids or ()}
    crashed = {str(item) for item in crashed_task_ids or ()}
    committed = {str(item) for item in committed_task_ids or ()}

    rows_by_vp_round: Dict[str, Dict[int, List[Mapping[str, Any]]]] = {}
    for task_id, row in (plan_tasks or {}).items():
        if not isinstance(row, Mapping):
            continue
        vp_id = _row_vp(row)
        if not vp_id:
            continue
        bucket = rows_by_vp_round.setdefault(vp_id, {}).setdefault(_row_round(row), [])
        bucket.append(row if _row_id(row) else {**row, "id": str(task_id)})

    evidence: List[Dict[str, Any]] = []
    for vp_id in sorted({str(item) for item in vp_ids or () if str(item)}):
        rounds = {_as_int(item) for item in (rounds_by_vp or {}).get(vp_id, ())}
        rounds |= set(rows_by_vp_round.get(vp_id, {}))
        rounds.discard(0)
        if not rounds:
            rounds = {0}
        for round_number in sorted(rounds):
            rows = rows_by_vp_round.get(vp_id, {}).get(round_number, [])
            if not rows:
                evidence.append(
                    _evidence_item(
                        round_number=round_number,
                        vp_id=vp_id,
                        task_id="",
                        status="",
                        commit_sha="",
                        deliverable="",
                        end_reason=END_REASON_NO_REPAIR_TASK,
                    )
                )
                continue
            # The newest row wins when a round wrote more than one task
            # for the same point; the row that carried the point is the
            # one the counter is about.
            row = sorted(rows, key=lambda item: str(_row_id(item)))[-1]
            task_id = _row_id(row)
            commit_sha = str(row.get("commit_sha") or "")
            status = str(row.get("status") or "")
            deliverable = str(row.get("deliverable") or "")
            evidence.append(
                _evidence_item(
                    round_number=round_number,
                    vp_id=vp_id,
                    task_id=task_id,
                    status=status,
                    commit_sha=commit_sha,
                    deliverable=deliverable,
                    end_reason=_end_reason(
                        task_id=task_id,
                        status=status,
                        commit_sha=commit_sha,
                        deliverable=deliverable,
                        preflight=preflight,
                        crashed=crashed,
                        committed=committed,
                    ),
                )
            )
    evidence.sort(key=lambda item: (item["vp_id"], item["round"]))
    return evidence


def _end_reason(
    *,
    task_id: str,
    status: str,
    commit_sha: str,
    deliverable: str,
    preflight: Set[str],
    crashed: Set[str],
    committed: Set[str],
) -> str:
    """Why this round's repair ended the way it did."""
    if task_id and task_id in crashed:
        return END_REASON_CRASHED
    if task_id and task_id in preflight:
        return END_REASON_PREFLIGHT_SKIPPED
    if commit_sha and task_id and task_id in committed:
        return END_REASON_COMMITTED
    if commit_sha:
        # A report task delivers a file, not a commit, so it never has a
        # ``[task-<id>]`` commit to find.
        if deliverable == _REPORT_DELIVERABLE:
            return END_REASON_COMMITTED
        return END_REASON_COMMIT_NOT_IN_HISTORY
    if status == "completed":
        if deliverable == _REPORT_DELIVERABLE:
            return END_REASON_COMMITTED
        return END_REASON_NO_COMMIT_RECORDED
    return END_REASON_NOT_COMPLETED


def _evidence_item(
    *,
    round_number: int,
    vp_id: str,
    task_id: str,
    status: str,
    commit_sha: str,
    deliverable: str,
    end_reason: str,
) -> Dict[str, Any]:
    reasons: List[str] = []
    disqualifying = _NOT_GENUINE_REASONS.get(end_reason)
    if disqualifying:
        reasons.append(disqualifying)
    return {
        "round": int(round_number),
        "vp_id": vp_id,
        "repair_task_id": task_id,
        "task_status": status,
        "commit_sha": commit_sha,
        "end_reason": end_reason,
        "deliverable": deliverable,
        "genuine": not reasons,
        "not_genuine_reasons": reasons,
    }


def evidence_item_is_genuine(item: Mapping[str, Any]) -> bool:
    """Whether one round in the evidence really spent a repair attempt."""
    if not isinstance(item, Mapping):
        return False
    return bool(item.get("genuine"))


def stuck_evidence_is_genuine(evidence: Sequence[Mapping[str, Any]]) -> bool:
    """Whether **every** round in the evidence really spent a repair.

    An empty list is genuine: there is no row claiming anything, so
    there is no false claim to refuse the stop over.  This gate is about
    evidence that lies, not about evidence that is absent — the repair
    budget's own "this round produced nothing to dispatch" case must
    keep reaching its terminal verdict.
    """
    return all(evidence_item_is_genuine(item) for item in evidence)


# ---------------------------------------------------------------------------
# Gate 3 — the report's contradiction label
# ---------------------------------------------------------------------------

#: ``status == "completed"`` next to an empty ``commit_sha``.
CONTRADICTION_COMPLETED_WITHOUT_COMMIT = "completed_without_commit"


def repair_record_contradiction(status: Any, commit_sha: Any) -> str:
    """The contradiction a repair row carries, or ``""``.

    Only **labels**: the record keeps mirroring the database's
    ``status`` and ``commit_sha`` verbatim.  Rewriting the status would
    hide the row's own claim, and the claim is the evidence.
    """
    if str(status or "").strip().lower() != "completed":
        return ""
    if str(commit_sha or "").strip():
        return ""
    return CONTRADICTION_COMPLETED_WITHOUT_COMMIT


# ---------------------------------------------------------------------------
# Reading the plan's own records (read-only; never writes)
# ---------------------------------------------------------------------------

#: The executor log line that says the pre-flight skipped a subagent.
PREFLIGHT_SKIPPED_PATTERN = re.compile(
    r"Pre-flight test_command passed for task \[(?P<task_id>[^\]]+)\]"
)

#: The commit subject marker a task's commit carries.
TASK_COMMIT_MARKER = "[task-{task_id}]"


def preflight_skipped_task_ids(plan_dir: Any) -> Set[str]:
    """Task ids the plan's executor logs say were skipped by a pre-flight.

    Best effort and read-only: an unreadable log contributes nothing, and
    nothing here raises.  A missing log is a missing piece of evidence,
    and the ``status=completed`` / empty-``commit_sha`` shape still
    catches the same round.
    """
    found: Set[str] = set()
    try:
        logs_dir = Path(plan_dir) / "logs"
        candidates = sorted(logs_dir.glob("executor_*.log"))
    except (OSError, TypeError, ValueError):
        return found
    for path in candidates:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for match in PREFLIGHT_SKIPPED_PATTERN.finditer(text):
            found.add(match.group("task_id").strip())
    return found


def crashed_task_ids(plan_dir: Any) -> Set[str]:
    """Task ids the plan's crash reports name.

    Reads ``logs/executor_crash_*.json`` and takes ``active_task_id``
    from each.  Nothing here imports the forensics module's writer: the
    files are read as JSON, so this stays a reader.
    """
    found: Set[str] = set()
    try:
        logs_dir = Path(plan_dir) / "logs"
        candidates = sorted(logs_dir.glob("executor_crash_*.json"))
    except (OSError, TypeError, ValueError):
        return found
    for path in candidates:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        task_id = str(payload.get("active_task_id") or "").strip()
        if task_id:
            found.add(task_id)
    return found


def committed_task_ids(task_ids: Iterable[str], repo_dir: Any) -> Set[str]:
    """Which of ``task_ids`` have a ``[task-<id>]`` commit in history.

    ``git log --all --format=%s`` is read once and every marker looked up
    in it, so the cost does not grow with the number of tasks.  An
    unreadable repository answers "none of them" — which refuses the
    termination rather than permitting it, the safe direction.
    """
    wanted = {str(item) for item in task_ids or () if str(item)}
    if not wanted or not repo_dir:
        return set()
    try:
        completed = subprocess.run(  # nosec B603 - fixed argv, no shell
            ["git", "log", "--all", "--format=%s"],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    if completed.returncode != 0:
        return set()
    subjects = completed.stdout or ""
    return {
        task_id
        for task_id in wanted
        if TASK_COMMIT_MARKER.format(task_id=task_id) in subjects
    }
