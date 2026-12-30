"""Read a crash report, say where the crash came from, and route it.

What this module is for
------------------------
The 2026-12-27 executor crash: the process died two seconds into its
run, on a transient timeout while asking CC Switch for the provider
chain, and the plan sat in ``hitl_pending`` for three days because the
terminal-state audit blamed a task that had finished twenty minutes
earlier. The crash was a **framework** fault -- a framework file made a
single, un-retried request at startup -- but nothing in the pipeline
could say so, and nothing could route it to the lane that fixes
framework faults.

So this module does two things, and keeps them apart:

* :func:`analyze_crash` is **pure**. It reads a crash report and says
  where the crash came from: the framework, the plan, or nowhere it can
  prove. It answers a question; it changes nothing.
* :func:`route_crash` is the **routing** half. It runs the analysis,
  writes the analysis down where a reader can find it, and -- when the
  crash is a startup crash in framework code -- hands the failure to
  the framework-fix lane, which is the lane that owns framework faults.

The split matters because the first half is the one that has to be
right even when the second half is unavailable: a verdict that cannot
be recomputed is not a verdict.

Where the verdict comes from
-----------------------------
**The traceback's frames.** A frame whose file lives under the
framework checkout is framework code; a frame whose file lives under
the plan's own project directory is plan code; anything else (the
standard library, ``site-packages``) belongs to neither and is ignored.

The frames are walked **innermost first** -- the last frame in a
traceback is the one where the exception was raised -- and the first
frame that belongs to somebody decides. That is the frame a reader
would point at when asking "whose bug is this?".

**Whether a task was running.** A crash with no active task is a
*startup* crash: the process died before it dispatched anything, so
the fault is in the code that starts up, not in the code that runs
tasks. A crash with an active task is a task-time crash, and the plan
that owns the task is the one that has to answer for it.

Neither half of the verdict is a guess. When the traceback is missing,
malformed, or says nothing about the framework or the plan, the
verdict is ``"unknown"`` -- and ``unknown`` is a real answer, not a
failure.

What this module never does
---------------------------
It never raises. A crash has already happened; a second failure while
analysing it is worse than an analysis that says nothing. Every
function here answers "I have nothing" rather than raising, and the
routing half logs a warning and returns ``None`` when it cannot
finish.

This module imports no server and no route. The framework-fix pieces
are imported inside the functions that use them, the way
:mod:`repair_generator` does, so that a reader of this module can be
imported without the server's dependency graph.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

import config_paths
from utils.atomic_io import atomic_write_json

logger = logging.getLogger("crash_analysis")

#: The name of the analysis artifact, written under the plan's own
#: directory next to the crash report it describes.
ARTIFACT_NAME = "crash_analysis.json"

#: A traceback frame: ``  File "<abs path>", line N, in <func>``.
#:
#: The shape is Python's, and it is the only shape this module reads.
#: A traceback that carries frames in another shape is one this module
#: cannot read -- which it says by answering ``"unknown"`` rather than
#: by guessing.
_FRAME_RE = re.compile(
    r'^\s*File "(?P<path>[^"]+)", line (?P<line>\d+), in (?P<func>.*)$'
)

#: The longest first-error line kept in the artifact. A traceback line
#: is evidence, but an evidence field that swallows a paragraph is a
#: field nobody reads.
MAX_FIRST_ERROR_CHARS = 500

#: The three verdicts :func:`analyze_crash` can reach.
ORIGIN_FRAMEWORK = "framework"
ORIGIN_PLAN = "plan"
ORIGIN_UNKNOWN = "unknown"

#: The source recorded on the whole-plan hold this module takes.
HOLD_SOURCE = "startup_crash_analysis"


# ---------------------------------------------------------------------------
# Reading a crash report
# ---------------------------------------------------------------------------


def _traceback_lines(report: Any) -> List[str]:
    """The traceback's lines, whatever shape the report carries it in.

    A crash report's ``traceback`` is a string (that is what
    :mod:`traceback` produces and what the executor writes). A list of
    lines is accepted too, because a report read back from JSON is
    allowed to carry either, and a reader that refused the shape it did
    not expect would answer "unknown" about a crash it could have read.
    """
    if not isinstance(report, Mapping):
        return []
    traceback = report.get("traceback")
    if isinstance(traceback, str):
        return traceback.splitlines()
    if isinstance(traceback, (list, tuple)):
        lines: List[str] = []
        for item in traceback:
            if isinstance(item, str):
                lines.extend(item.splitlines())
        return lines
    return []


def _frames(lines: Sequence[str]) -> List[str]:
    """The file paths of the traceback's frames, in the order they appear."""
    paths: List[str] = []
    for line in lines:
        match = _FRAME_RE.match(line)
        if match is None:
            continue
        path = match.group("path")
        if path:
            paths.append(path)
    return paths


def _first_error_line(lines: Sequence[str]) -> str:
    """The last non-blank line of the traceback, stripped and capped.

    The *last* line is the one that names the error: everything before
    it is the road the exception took to get there. A traceback that
    ends in a blank line still has an answer -- blank lines are
    skipped, not treated as the end of the evidence.
    """
    for line in reversed(lines):
        text = line.strip()
        if not text:
            continue
        if len(text) > MAX_FIRST_ERROR_CHARS:
            return text[:MAX_FIRST_ERROR_CHARS]
        return text
    return ""


def _error_class_of(line: str) -> str:
    """The exception's class name, as the error line names it.

    The last line of a traceback reads
    ``provider_order.ProviderOrderError: api_unreachable: ...``: the
    text before the first colon names the exception, and the last
    dot-separated component of that text is the class. A line that is
    not an error line -- a frame, say -- names no class.
    """
    if not line:
        return ""
    if line.lstrip().startswith("File \""):
        return ""
    head = line.split(":", 1)[0].strip()
    if not head:
        return ""
    return head.split(".")[-1].strip()


def _resolve(path: Any) -> Optional[Path]:
    """``path`` as an absolute, symlink-resolved path, or ``None``."""
    if path is None:
        return None
    try:
        return Path(os.path.realpath(str(path)))
    except (TypeError, ValueError, OSError):
        return None


def _is_under(child: Optional[Path], parent: Optional[Path]) -> bool:
    """Is ``child`` ``parent`` or somewhere beneath it?"""
    if child is None or parent is None:
        return False
    try:
        child.relative_to(parent)
    except ValueError:
        return False
    return True


def _relative_to(path: Any, root: Any) -> Optional[str]:
    """``path`` relative to ``root``, or ``None`` when it is not under it."""
    resolved = _resolve(path)
    base = _resolve(root)
    if resolved is None or base is None:
        return None
    try:
        return str(resolved.relative_to(base))
    except ValueError:
        return None


def _unique(paths: Sequence[str]) -> List[str]:
    """``paths`` without repeats, in the order they first appeared."""
    seen = set()
    kept: List[str] = []
    for path in paths:
        if path in seen:
            continue
        seen.add(path)
        kept.append(path)
    return kept


# ---------------------------------------------------------------------------
# The analysis
# ---------------------------------------------------------------------------


def analyze_crash(
    report: Mapping[str, Any],
    *,
    framework_root: Any,
    project_dir: Optional[Any] = None,
) -> Dict[str, Any]:
    """Say where the crash came from.

    Args:
        report: a crash report (the document
            :mod:`crash_forensics` writes).
        framework_root: the framework checkout's root. A frame under it
            is framework code.
        project_dir: the plan's own project directory. A frame under it
            is plan code. ``None`` means the plan declared none.

    Returns:
        A plain, JSON-able dict with these keys:

        * ``origin`` -- ``"framework"``, ``"plan"`` or ``"unknown"``.
        * ``startup`` -- ``True`` when the crashed process had no active
          task, i.e. it died before it dispatched anything.
        * ``error_class`` -- the exception's class name, or ``""``.
        * ``first_error_line`` -- the error line, capped.
        * ``framework_files`` -- repo-relative paths of the framework
          files in the traceback, in traceback order, without repeats.
        * ``project_files`` -- the same for the plan's own files.
        * ``reason`` -- one line saying what the verdict means.

        A malformed report yields the ``"unknown"`` verdict, not an
        exception.
    """
    try:
        return _analyze(report, framework_root=framework_root, project_dir=project_dir)
    except Exception:  # noqa: BLE001 — a crash must not be analysed into a crash
        logger.warning("crash_analysis_failed", exc_info=True)
        return _unknown_analysis()


def _unknown_analysis() -> Dict[str, Any]:
    """The verdict for a report nobody could read."""
    return {
        "origin": ORIGIN_UNKNOWN,
        "startup": False,
        "error_class": "",
        "first_error_line": "",
        "framework_files": [],
        "project_files": [],
        "reason": "The crash report could not be read, so the crash was not attributed to anybody.",
    }


def _analyze(
    report: Any,
    *,
    framework_root: Any,
    project_dir: Optional[Any],
) -> Dict[str, Any]:
    """The analysis itself. See :func:`analyze_crash`."""
    if not isinstance(report, Mapping):
        return _unknown_analysis()

    lines = _traceback_lines(report)
    frames = _frames(lines)

    framework_root_path = _resolve(framework_root)
    project_dir_path = _resolve(project_dir)

    def _kind_of(frame_path: str) -> Optional[str]:
        resolved = _resolve(frame_path)
        if _is_under(resolved, framework_root_path):
            return ORIGIN_FRAMEWORK
        if _is_under(resolved, project_dir_path):
            return ORIGIN_PLAN
        return None

    # Innermost first: the last frame is where the exception was raised.
    origin = ORIGIN_UNKNOWN
    for frame_path in reversed(frames):
        kind = _kind_of(frame_path)
        if kind is not None:
            origin = kind
            break

    framework_files = _unique(
        [
            relative
            for relative in (
                _relative_to(frame_path, framework_root_path) for frame_path in frames
            )
            if relative is not None
        ]
    )
    project_files = _unique(
        [
            relative
            for relative in (
                _relative_to(frame_path, project_dir_path) for frame_path in frames
            )
            if relative is not None
        ]
    )

    first_error_line = _first_error_line(lines)
    error_class = _error_class_of(first_error_line)

    # No active task means the process died before it dispatched
    # anything: a startup crash, whatever else it was.
    startup = report.get("active_task_id") is None

    return {
        "origin": origin,
        "startup": startup,
        "error_class": error_class,
        "first_error_line": first_error_line,
        "framework_files": framework_files,
        "project_files": project_files,
        "reason": _reason_of(origin, startup),
    }


def _reason_of(origin: str, startup: bool) -> str:
    """One line saying what the verdict means."""
    if origin == ORIGIN_FRAMEWORK and startup:
        return (
            "The crash happened inside the framework before any task "
            "started, so the framework itself needs the fix."
        )
    if origin == ORIGIN_FRAMEWORK:
        return (
            "The crash happened inside the framework while a task was "
            "running, so the framework itself needs the fix."
        )
    if origin == ORIGIN_PLAN:
        return (
            "The crash happened in the plan's own code, so the plan owns "
            "it and the framework-fix lane does not."
        )
    return (
        "The crash could not be attributed to the framework or to the "
        "plan, so no lane was asked to fix it."
    )


# ---------------------------------------------------------------------------
# The routing
# ---------------------------------------------------------------------------


def _crash_report_name(plan_dir: Any) -> str:
    """The name of the newest crash report under ``plan_dir``.

    A crash report carries no path of its own -- it stays a document --
    so the name of the file it was written to is read back from the
    directory. No report there means no name.
    """
    try:
        logs = Path(plan_dir) / "logs"
        candidates = sorted(
            logs.glob("executor_crash_*.json"), key=lambda item: item.name
        )
    except (OSError, TypeError, ValueError):
        return ""
    return candidates[-1].name if candidates else ""


def _verification_round(plan_dir: Any) -> int:
    """The verification round the plan is on, or ``0``.

    Read from the plan's own state file. A plan whose file is missing,
    unreadable, or carries no round is on round ``0`` -- the number is
    bookkeeping for the hold, and a hold on the wrong round is still a
    hold.
    """
    try:
        path = Path(plan_dir) / "plan_state.json"
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError):
        return 0
    if not isinstance(data, dict):
        return 0
    verification = data.get("verification")
    if not isinstance(verification, dict):
        return 0
    try:
        return int(verification.get("round", 0))
    except (TypeError, ValueError):
        return 0


def _build_hit(plan_id: str, analysis: Mapping[str, Any]) -> Any:
    """The failure hit this crash hands to the framework-fix lane.

    ``out_of_scope_change`` is ``True`` because the repair has to touch
    framework files, which are outside any task's declared write scope
    -- that is what makes the decision blocking without a reproduction
    on a clean main. ``acceptance_critical`` is ``True`` because a
    crash that stops the plan from running at all is about as critical
    as a failure gets.
    """
    from framework_fix.classifier import FailureHit

    return FailureHit(
        vp_id=None,
        plan_id=plan_id,
        error_class=str(analysis.get("error_class") or "UnknownError"),
        first_error_line=str(
            analysis.get("first_error_line") or analysis.get("reason") or ""
        ),
        framework_files=list(analysis.get("framework_files") or []),
        acceptance_critical=True,
        out_of_scope_change=True,
    )


def _dispatch(
    plan_id: str,
    plan_dir: Any,
    analysis: Mapping[str, Any],
    framework_root: Any,
) -> Dict[str, Any]:
    """Hand the crash to the framework-fix lane.

    Returns the dispatcher's answer plus the hold that was taken (if
    one was). An empty ``fix_plan_id`` means no plan was created, and
    then nothing is held.
    """
    from framework_fix.spawner import dispatch_hit

    result = dispatch_hit(
        hit=_build_hit(plan_id, analysis),
        reproduction=None,
        repo=str(framework_root),
    )

    outcome: Dict[str, Any] = {
        "action": str((result or {}).get("action") or ""),
        "fix_plan_id": str((result or {}).get("fix_plan_id") or ""),
        "fingerprint": str((result or {}).get("fingerprint") or ""),
        "held": False,
    }

    if not outcome["fix_plan_id"]:
        return outcome

    from framework_fix.lifecycle import hold

    hold(
        plan_id=plan_id,
        vp_id="",
        fingerprint=outcome["fingerprint"],
        round_no=_verification_round(plan_dir),
        source=HOLD_SOURCE,
    )
    outcome["held"] = True
    return outcome


def route_crash(
    plan_id: str,
    plan_dir: Any,
    project_dir: Any,
    report: Mapping[str, Any],
    *,
    framework_root: Optional[Any] = None,
) -> Optional[Dict[str, Any]]:
    """Analyse a crash and, when it is a framework startup crash, route it.

    The analysis is written to ``<plan_dir>/crash_analysis.json`` before
    anything else happens, so a reader can always see what was concluded
    -- including when the routing itself failed.

    When the crash is a **startup crash in framework code**, the failure
    is handed to the framework-fix lane and the whole plan is held
    (``vp_id=""``) until the fix lands. Any other crash is recorded with
    ``action="none"`` and nothing else happens: a crash in the plan's
    own code is the plan's to answer for, and a crash with a task
    running is a task-time crash that the existing lanes already read.

    Args:
        plan_id: the plan the crash belongs to.
        plan_dir: the plan's own directory.
        project_dir: the plan's project directory (the plan's own code).
        report: the crash report.
        framework_root: the framework checkout's root. Defaults to the
            running framework's own root.

    Returns:
        The artifact that was written, or ``None`` when the routing
        failed outright. **Never raises.**
    """
    try:
        root = (
            Path(framework_root)
            if framework_root is not None
            else Path(config_paths.PROJECT_ROOT)
        )
        analysis = analyze_crash(
            report, framework_root=root, project_dir=project_dir
        )

        artifact: Dict[str, Any] = {
            "plan_id": plan_id,
            "analyzed_at": datetime.now(timezone.utc).isoformat(),
            "crash_report": _crash_report_name(plan_dir),
            "origin": analysis.get("origin"),
            "startup": analysis.get("startup"),
            "error_class": analysis.get("error_class"),
            "first_error_line": analysis.get("first_error_line"),
            "framework_files": list(analysis.get("framework_files") or []),
            "project_files": list(analysis.get("project_files") or []),
            "reason": analysis.get("reason"),
            "routing": {
                "action": "pending",
                "fix_plan_id": "",
                "fingerprint": "",
                "held": False,
            },
        }

        # The analysis goes down **before** the routing is attempted, so
        # a reader can always see what was concluded -- including when
        # the routing itself could not finish.
        _write_artifact(plan_dir, artifact)

        if analysis.get("origin") == ORIGIN_FRAMEWORK and analysis.get("startup"):
            artifact["routing"] = _dispatch(plan_id, plan_dir, analysis, root)
        else:
            artifact["routing"] = {
                "action": "none",
                "fix_plan_id": "",
                "fingerprint": "",
                "held": False,
            }

        _write_artifact(plan_dir, artifact)
        return artifact
    except Exception:  # noqa: BLE001 — a crash must not be analysed into a crash
        logger.warning("crash_analysis_route_failed plan=%s", plan_id, exc_info=True)
        return None


def _write_artifact(plan_dir: Any, artifact: Mapping[str, Any]) -> None:
    """Write the analysis artifact under ``plan_dir``.

    Atomic (a sibling tempfile, then a rename), because a reader that
    finds a half-written analysis has found nothing at all.
    """
    target = Path(plan_dir) / ARTIFACT_NAME
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(target, dict(artifact), reraise=True)
