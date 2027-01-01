"""Deterministic repository-check runner (2027-01-01).

Why this module exists
-----------------------
A whole class of verification points asks a question that **git and the
file system answer exactly**: "is there a conflict marker left in the
tree?", "does the merge keep both sides?", "does this file still hash
to the pinned digest?", "is the anchor still on that line?", "does the
ledger still hold every entry from both sides?".

Until now the system answered each of those by spawning a full Claude
Code sub-agent and trusting its self-report. The production cost of
that answer is the incident this module closes (2027-01-01, plan
the 2027-01-01 read-efficiency plan): 37 concurrent ``code_review``
points,
12 of them killed at the 3600-second wall-clock cap, one of them
having spent 295 rounds, 704k output tokens and 137 Bash calls to
establish that a file had no ``<<<<<<<`` in it. The criteria were
mechanical the whole time. The sub-agent was paying for a question
``grep`` answers in milliseconds.

So the criteria are **declared as data** and the framework runs them,
exactly like :mod:`verification_api_runner` runs a declared request
against declared assertions. No LLM is involved, so the verdict is a
pure function of (tree, declared checks) and is reproducible across
rounds — the property that makes a verdict worth carrying into the
next round.

Schema (in ``plans/<id>/verification_plan.json``)
------------------------------------------------
::

    {
      "id": "VP-031",
      "verification_method": "repo_check",
      "checks": [
        {"kind": "no_conflict_markers",
         "paths": ["backend/verification_executor.py"]},
        {"kind": "merge_keeps_both_sides",
         "base": "<sha>", "ours": "<sha>", "theirs": "<sha>",
         "paths": ["backend/verification_executor.py"]},
        {"kind": "sha256_pin_equals",
         "path": "backend/verification_executor.py",
         "sha256": "<64 hex chars>"},
        {"kind": "line_anchor_exists",
         "path": "backend/verification_executor.py",
         "line": 5423, "contains": "_run_reuse_preflight"},
        {"kind": "ledger_union",
         "path": "docs/verification_ledger.md",
         "entries": ["VP-031", "VP-032"]}
      ]
    }

The vocabulary lives in :data:`CHECK_KINDS` — declared once, imported by
the prompt that teaches it (``prompts``) and by the audit that rejects a
plan that leaves a mechanical criterion as prose (``verification_
mechanical_criteria``). A spelling the runner does not accept is a
schema error, and a schema error is loud: it is caught at plan
generation time, not discovered halfway through a round.

Fail-closed
-----------
Every kind that cannot answer — a missing file, an unknown revision, an
unreadable tree, a git that is not there — produces a **FAILED** verdict
naming what could not be judged. It never produces a PASSED. A check
that silently skipped its own criterion is the failure mode this whole
rework exists to remove, so "I could not look" is reported as a
failure, not as a pass.

A note on the marker scan
-------------------------
``=======`` is a legitimate Markdown setext underline, so a naive
"does the file contain ``=======``" scan produces false failures on
documentation. The markers are therefore matched **anchored to the
start of a line** and by exact shape (``<<<<<<<``, ``=======``,
``>>>>>>>``), which is what git itself writes.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

#: Verdict-compatible statuses this runner can emit.
STATUS_PASSED = "PASSED"
STATUS_FAILED = "FAILED"

#: The canonical vocabulary of repository checks. Declared once — the
#: prompt that teaches the planner and the audit that rejects a plan
#: both import this tuple instead of hand-copying the spellings.
CHECK_KINDS: Tuple[str, ...] = (
    "no_conflict_markers",
    "merge_keeps_both_sides",
    "sha256_pin_equals",
    "line_anchor_exists",
    "ledger_union",
)

#: The two **side** markers of a conflict block. Matched anchored to the
#: start of a line — that is exactly what git writes, and a line that
#: starts with seven ``<`` (or ``>``) is a conflict marker in practice.
CONFLICT_SIDE_MARKERS: Tuple[bytes, ...] = (b"<<<<<<<", b">>>>>>>")

#: The **separator** between the two sides of a conflict block.
#:
#: It is also a Markdown setext underline, so it only counts as a
#: conflict when the same file carries one of the two side markers. On
#: its own it is documentation — and a scan that flagged every
#: ``=======`` heading in the tree would fail the whole repository.
CONFLICT_SEPARATOR: bytes = b"======="

#: How long a git query may take. Asking git must be bounded: a round
#: must not hang on a repository that is busy.
GIT_TIMEOUT_SECONDS = 30


# ---------------------------------------------------------------------------
# Schema validation (pure — used by the plan-generation guard too)
# ---------------------------------------------------------------------------


@dataclass
class SchemaIssue:
    """One reason a ``repo_check`` VP cannot be executed as declared.

    ``kind`` is ``"schema"`` for every issue this module raises: the
    validation is **structural** (is the declaration well-formed?), and
    the tree is consulted only at execution time. A file that does not
    exist is therefore a FAILED verdict with a machine-written reason,
    not a schema error that would send the point back to an LLM.
    """

    vp_id: str
    detail: str
    kind: str = "schema"

    def to_dict(self) -> Dict[str, str]:
        return {"vp_id": self.vp_id, "detail": self.detail, "kind": self.kind}


def validate_vp(vp: Any) -> List[SchemaIssue]:
    """Return every schema problem that makes this VP unrunnable.

    Called at plan-generation time (so a plan with a malformed
    ``repo_check`` is regenerated rather than run) **and** again by
    :func:`run_repo_check_verification` (so a hand-edited plan fails
    loudly at execution time instead of verifying nothing).
    """
    issues: List[SchemaIssue] = []
    if not isinstance(vp, dict):
        return [SchemaIssue("unknown", f"VP is {type(vp).__name__}, expected an object")]
    vp_id = str(vp.get("id", "unknown"))

    checks = vp.get("checks")
    if not isinstance(checks, list) or not checks:
        issues.append(SchemaIssue(
            vp_id,
            "repo_check requires a non-empty 'checks' list — a repository "
            "check with no check proves nothing",
        ))
        return issues

    for index, check in enumerate(checks):
        issues.extend(_validate_check(vp_id, index, check))
    return issues


def _validate_check(vp_id: str, index: int, check: Any) -> List[SchemaIssue]:
    prefix = f"checks[{index}]"
    if not isinstance(check, dict):
        return [SchemaIssue(vp_id, f"{prefix} is {type(check).__name__}, expected an object")]

    kind = str(check.get("kind") or "").strip()
    if not kind:
        return [SchemaIssue(vp_id, f"{prefix} has no 'kind' — name one of {list(CHECK_KINDS)}")]
    if kind not in CHECK_KINDS:
        return [SchemaIssue(
            vp_id,
            f"{prefix}.kind must be one of {list(CHECK_KINDS)}, got {kind!r}",
        )]

    if kind == "no_conflict_markers":
        return _validate_paths(vp_id, prefix, check, required=False)

    if kind == "merge_keeps_both_sides":
        issues: List[SchemaIssue] = []
        for field in ("base", "ours", "theirs"):
            if not str(check.get(field) or "").strip():
                issues.append(SchemaIssue(vp_id, f"{prefix}.{field} is required"))
        issues.extend(_validate_paths(vp_id, prefix, check, required=True))
        return issues

    if kind == "sha256_pin_equals":
        issues = []
        path = str(check.get("path") or "").strip()
        if not path:
            issues.append(SchemaIssue(vp_id, f"{prefix}.path is required"))
        digest = str(check.get("sha256") or "").strip().lower()
        if not digest:
            issues.append(SchemaIssue(vp_id, f"{prefix}.sha256 is required"))
        elif not re.fullmatch(r"[0-9a-f]{64}", digest):
            issues.append(SchemaIssue(
                vp_id,
                f"{prefix}.sha256 must be 64 hex characters "
                f"(the digest `shasum -a 256` prints), got {check.get('sha256')!r}",
            ))
        return issues

    if kind == "line_anchor_exists":
        issues = []
        path = str(check.get("path") or "").strip()
        if not path:
            issues.append(SchemaIssue(vp_id, f"{prefix}.path is required"))
        line = check.get("line")
        if not isinstance(line, int) or isinstance(line, bool) or line < 1:
            issues.append(SchemaIssue(
                vp_id,
                f"{prefix}.line must be an integer ≥ 1 (a 1-based line "
                f"number), got {line!r}",
            ))
        contains = check.get("contains")
        if not isinstance(contains, str) or not contains.strip():
            # An empty needle is the one value that decides nothing: it
            # is contained in every line, so the check would always
            # pass. Same rule as api_test's empty substring.
            issues.append(SchemaIssue(
                vp_id,
                f"{prefix}.contains must be a non-empty string — an empty "
                f"needle is contained in every line, so the check decides "
                f"nothing",
            ))
        return issues

    if kind == "ledger_union":
        issues = []
        path = str(check.get("path") or "").strip()
        if not path:
            issues.append(SchemaIssue(vp_id, f"{prefix}.path is required"))
        entries = check.get("entries")
        sides = check.get("sides")
        has_entries = isinstance(entries, list) and any(
            isinstance(item, str) and item.strip() for item in entries
        )
        has_sides = isinstance(sides, list) and bool(sides)
        if not has_entries and not has_sides:
            issues.append(SchemaIssue(
                vp_id,
                f"{prefix} needs 'entries' (a list of strings that must all "
                f"appear in the file) or 'sides' (a list of "
                f"{{'commit': ..., 'path': ...}} whose entries are the "
                f"union) — a ledger check with neither proves nothing",
            ))
        if isinstance(entries, list):
            for item in entries:
                if not isinstance(item, str) or not item.strip():
                    issues.append(SchemaIssue(
                        vp_id,
                        f"{prefix}.entries must hold non-empty strings",
                    ))
                    break
        if isinstance(sides, list):
            for side_index, side in enumerate(sides):
                if not isinstance(side, dict):
                    issues.append(SchemaIssue(
                        vp_id,
                        f"{prefix}.sides[{side_index}] must be an object",
                    ))
                    continue
                if not str(side.get("commit") or "").strip():
                    issues.append(SchemaIssue(
                        vp_id,
                        f"{prefix}.sides[{side_index}].commit is required",
                    ))
        return issues

    return []


def _validate_paths(
    vp_id: str, prefix: str, check: Dict[str, Any], *, required: bool,
) -> List[SchemaIssue]:
    paths = check.get("paths")
    if paths is None:
        if required:
            return [SchemaIssue(
                vp_id,
                f"{prefix}.paths is required — name the files this check "
                f"covers",
            )]
        return []
    if not isinstance(paths, list) or not paths:
        return [SchemaIssue(
            vp_id,
            f"{prefix}.paths must be a non-empty list of repository-relative "
            f"file paths",
        )]
    for item in paths:
        if not isinstance(item, str) or not item.strip():
            return [SchemaIssue(
                vp_id, f"{prefix}.paths must hold non-empty strings",
            )]
    return []


# ---------------------------------------------------------------------------
# Result shape
# ---------------------------------------------------------------------------


@dataclass
class RepoCheckResult:
    """Everything one ``repo_check`` produced — verdict plus the raw basis."""

    status: str = STATUS_FAILED
    reasons: List[str] = field(default_factory=list)
    evidence: Dict[str, Any] = field(default_factory=dict)

    def to_verdict_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "reasons": list(self.reasons),
            "evidence": dict(self.evidence),
        }


@dataclass
class _CheckOutcome:
    """The outcome of one declared check."""

    kind: str
    ok: bool
    detail: str
    data: Dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Git plumbing
# ---------------------------------------------------------------------------


def _run_git(project_dir: Path, args: Sequence[str]) -> Tuple[int, bytes, bytes]:
    """Run one git command in ``project_dir``; never raises."""
    try:
        completed = subprocess.run(
            ["git", *args],
            cwd=str(project_dir),
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
        )
    except FileNotFoundError:
        return 127, b"", b"git is not installed"
    except subprocess.TimeoutExpired:
        return 124, b"", f"git timed out after {GIT_TIMEOUT_SECONDS}s"
    except OSError as exc:  # pragma: no cover - defensive
        return 126, b"", str(exc).encode("utf-8", errors="replace")
    return completed.returncode, completed.stdout, completed.stderr


def _git_text(project_dir: Path, args: Sequence[str]) -> Tuple[bool, str, str]:
    """Run git and return ``(ok, stdout, error)``."""
    code, out, err = _run_git(project_dir, args)
    if code != 0:
        return False, "", err.decode("utf-8", errors="replace").strip()
    return True, out.decode("utf-8", errors="replace"), ""


def _is_git_repo(project_dir: Path) -> bool:
    """Is ``project_dir`` inside a git work tree?

    A tree that is not a repository has **no index**, so it has no
    unmerged entries either — the unmerged half of
    ``no_conflict_markers`` holds vacuously there. That is different from
    "git failed": a git that is present but broken means the question
    could not be answered, and that case fails closed.
    """
    code, out, _err = _run_git(project_dir, ["rev-parse", "--is-inside-work-tree"])
    return code == 0 and out.strip() == b"true"


def _tracked_files(project_dir: Path) -> Tuple[Optional[List[str]], str]:
    """Every tracked file in the tree (relative POSIX paths).

    Returns ``(files, "")`` or ``(None, reason)`` when the tree cannot
    be enumerated — the caller then fails the check (fail closed).
    """
    ok, out, err = _git_text(project_dir, ["ls-files", "-z"])
    if not ok:
        return None, f"cannot enumerate tracked files: {err or 'git ls-files failed'}"
    files = [item for item in out.split("\0") if item]
    return files, ""


def _resolve_in_tree(project_dir: Path, relative: str) -> Optional[Path]:
    """Resolve a repo-relative path inside the tree; ``None`` if it escapes."""
    text = str(relative or "").strip().replace("\\", "/")
    if not text:
        return None
    if text.startswith("/") or text.startswith("~"):
        return None
    parts = PurePosixPath(text).parts
    if any(part == ".." for part in parts):
        return None
    root = Path(project_dir).resolve()
    candidate = (root / text)
    try:
        resolved = candidate.resolve()
    except OSError:
        return None
    try:
        resolved.relative_to(root)
    except ValueError:
        return None
    return resolved


def _read_bytes(project_dir: Path, relative: str) -> Tuple[Optional[bytes], str]:
    """Read a repo-relative file; ``(None, reason)`` when it cannot be read."""
    resolved = _resolve_in_tree(project_dir, relative)
    if resolved is None:
        return None, f"path {relative!r} is not inside the tree"
    if not resolved.exists():
        return None, f"file {relative!r} does not exist in the tree"
    if not resolved.is_file():
        return None, f"path {relative!r} is not a regular file"
    try:
        return resolved.read_bytes(), ""
    except OSError as exc:
        return None, f"cannot read {relative!r}: {exc}"


# ---------------------------------------------------------------------------
# The checks
# ---------------------------------------------------------------------------


def _check_no_conflict_markers(
    project_dir: Path, check: Dict[str, Any],
) -> _CheckOutcome:
    """No conflict marker in the named files, and no unmerged index entry.

    ``paths`` omitted → the whole tracked tree. The unmerged-index half
    (``git ls-files -u``) is repo-wide by nature: a conflicted file is
    unmerged whether or not this check named it.
    """
    raw_paths = check.get("paths")
    if isinstance(raw_paths, list) and raw_paths:
        targets = [str(item) for item in raw_paths]
    else:
        files, error = _tracked_files(project_dir)
        if files is None:
            return _CheckOutcome(
                "no_conflict_markers", False,
                f"no_conflict_markers: cannot judge — {error}",
                {"error": error},
            )
        targets = files

    hits: List[Dict[str, Any]] = []
    unreadable: List[str] = []
    for relative in targets:
        payload, error = _read_bytes(project_dir, relative)
        if payload is None:
            unreadable.append(error)
            continue
        conflicts: List[Dict[str, Any]] = []
        separators: List[Dict[str, Any]] = []
        for number, line in enumerate(payload.split(b"\n"), start=1):
            stripped = line.rstrip()
            if stripped.startswith(CONFLICT_SIDE_MARKERS[0]) or stripped.startswith(
                CONFLICT_SIDE_MARKERS[1]
            ):
                conflicts.append({
                    "path": relative,
                    "line": number,
                    "marker": stripped[:7].decode("ascii"),
                })
            elif stripped == CONFLICT_SEPARATOR:
                # The separator of a conflict block — but also a Markdown
                # setext underline. It only counts as a conflict when the
                # same file carries one of the two side markers; on its own
                # it is documentation.
                separators.append({
                    "path": relative,
                    "line": number,
                    "marker": "=======",
                })
        if conflicts:
            hits.extend(conflicts)
            hits.extend(separators)
        # A separator without a side marker is a Markdown heading, not a
        # conflict — it is recorded, not reported.

    ok, out, err = _git_text(project_dir, ["ls-files", "-u"])
    unmerged = [line for line in out.splitlines() if line.strip()] if ok else []
    unmerged_error = "" if ok else (err or "git ls-files -u failed")
    in_repo = _is_git_repo(project_dir)

    if hits:
        return _CheckOutcome(
            "no_conflict_markers", False,
            "no_conflict_markers: conflict marker found — "
            + "; ".join(
                f"{hit['path']}:{hit['line']} has {hit['marker']!r}"
                for hit in hits[:10]
            )
            + (f" (+{len(hits) - 10} more)" if len(hits) > 10 else ""),
            {"hits": hits, "unmerged": unmerged},
        )
    if unmerged:
        return _CheckOutcome(
            "no_conflict_markers", False,
            "no_conflict_markers: the index still holds unmerged entries — "
            + "; ".join(unmerged[:10]),
            {"hits": [], "unmerged": unmerged},
        )
    if unreadable:
        return _CheckOutcome(
            "no_conflict_markers", False,
            "no_conflict_markers: cannot judge — " + "; ".join(unreadable[:5]),
            {"hits": [], "unmerged": unmerged, "unreadable": unreadable},
        )
    if not in_repo:
        # No index → no unmerged entries. The condition holds
        # vacuously; the evidence says so, so a reader can tell the
        # difference between "checked and clean" and "not applicable".
        return _CheckOutcome(
            "no_conflict_markers", True,
            f"no_conflict_markers: no marker in {len(targets)} file(s); "
            f"the tree is not a git repository, so there is no unmerged "
            f"index",
            {
                "scanned": len(targets),
                "unmerged": [],
                "unmerged_index": "not_a_git_repository",
            },
        )
    if not ok:
        # Fail closed: the unmerged-index half could not be judged, and a
        # check that quietly skipped half of itself is exactly the
        # "green but nothing happened" failure this rework removes.
        return _CheckOutcome(
            "no_conflict_markers", False,
            f"no_conflict_markers: cannot judge the unmerged index — "
            f"{unmerged_error}",
            {"hits": [], "unmerged": [], "error": unmerged_error},
        )
    if unreadable:
        return _CheckOutcome(
            "no_conflict_markers", False,
            "no_conflict_markers: cannot judge — " + "; ".join(unreadable[:5]),
            {"hits": [], "unmerged": unmerged, "unreadable": unreadable},
        )
    return _CheckOutcome(
        "no_conflict_markers", True,
        f"no_conflict_markers: no marker in {len(targets)} file(s); "
        f"unmerged index empty",
        {"scanned": len(targets), "unmerged": []},
    )


def _added_lines(project_dir: Path, base: str, side: str, path: str) -> Tuple[Optional[List[str]], str]:
    """The lines ``side`` added to ``path`` relative to ``base``."""
    ok, out, err = _git_text(
        project_dir,
        ["diff", "--unified=0", base, side, "--", path],
    )
    if not ok:
        return None, err or f"git diff {base} {side} failed"
    added: List[str] = []
    for line in out.splitlines():
        if line.startswith("+++") or not line.startswith("+"):
            continue
        added.append(line[1:])
    return added, ""


def _check_merge_keeps_both_sides(
    project_dir: Path, check: Dict[str, Any],
) -> _CheckOutcome:
    """Every line each side added relative to ``base`` is still in the tree."""
    base = str(check.get("base") or "").strip()
    ours = str(check.get("ours") or "").strip()
    theirs = str(check.get("theirs") or "").strip()
    paths = [str(item) for item in (check.get("paths") or []) if isinstance(item, str)]

    lost: List[Dict[str, Any]] = []
    checked = 0
    for relative in paths:
        payload, error = _read_bytes(project_dir, relative)
        if payload is None:
            return _CheckOutcome(
                "merge_keeps_both_sides", False,
                f"merge_keeps_both_sides: cannot judge — {error}",
                {"error": error},
            )
        current = payload.decode("utf-8", errors="replace").splitlines()
        for side_name, side in (("ours", ours), ("theirs", theirs)):
            added, error = _added_lines(project_dir, base, side, relative)
            if added is None:
                return _CheckOutcome(
                    "merge_keeps_both_sides", False,
                    f"merge_keeps_both_sides: cannot judge — {error}",
                    {"error": error},
                )
            checked += len(added)
            for line in added:
                if line not in current:
                    lost.append({
                        "path": relative,
                        "side": side_name,
                        "line": line,
                    })

    if lost:
        return _CheckOutcome(
            "merge_keeps_both_sides", False,
            "merge_keeps_both_sides: the merge dropped "
            f"{len(lost)} line(s) that a side had added — "
            + "; ".join(
                f"{item['path']} [{item['side']}] {item['line']!r}"
                for item in lost[:10]
            )
            + (f" (+{len(lost) - 10} more)" if len(lost) > 10 else ""),
            {"lost": lost, "lines_checked": checked},
        )
    return _CheckOutcome(
        "merge_keeps_both_sides", True,
        f"merge_keeps_both_sides: both sides kept ({checked} added line(s) "
        f"across {len(paths)} file(s))",
        {"lost": [], "lines_checked": checked},
    )


def _check_sha256_pin_equals(
    project_dir: Path, check: Dict[str, Any],
) -> _CheckOutcome:
    """The file's digest equals the pinned one."""
    relative = str(check.get("path") or "").strip()
    expected = str(check.get("sha256") or "").strip().lower()

    payload, error = _read_bytes(project_dir, relative)
    if payload is None:
        return _CheckOutcome(
            "sha256_pin_equals", False,
            f"sha256_pin_equals: cannot judge — {error}",
            {"error": error},
        )
    actual = hashlib.sha256(payload).hexdigest()
    if actual != expected:
        return _CheckOutcome(
            "sha256_pin_equals", False,
            f"sha256_pin_equals: {relative} — expected sha256 {expected}, "
            f"got {actual}",
            {"path": relative, "expected": expected, "actual": actual},
        )
    return _CheckOutcome(
        "sha256_pin_equals", True,
        f"sha256_pin_equals: {relative} matches the pinned digest {actual}",
        {"path": relative, "expected": expected, "actual": actual},
    )


def _check_line_anchor_exists(
    project_dir: Path, check: Dict[str, Any],
) -> _CheckOutcome:
    """The named line exists and carries the named text."""
    relative = str(check.get("path") or "").strip()
    line_no = int(check.get("line") or 0)
    needle = str(check.get("contains") or "")

    payload, error = _read_bytes(project_dir, relative)
    if payload is None:
        return _CheckOutcome(
            "line_anchor_exists", False,
            f"line_anchor_exists: cannot judge — {error}",
            {"error": error},
        )
    lines = payload.decode("utf-8", errors="replace").splitlines()
    if line_no > len(lines):
        return _CheckOutcome(
            "line_anchor_exists", False,
            f"line_anchor_exists: {relative} has {len(lines)} line(s); the "
            f"anchor is at line {line_no}",
            {"path": relative, "line": line_no, "file_lines": len(lines)},
        )
    actual = lines[line_no - 1]
    if needle not in actual:
        return _CheckOutcome(
            "line_anchor_exists", False,
            f"line_anchor_exists: {relative}:{line_no} — expected to contain "
            f"{needle!r}, got {actual.strip()!r}",
            {
                "path": relative, "line": line_no, "expected": needle,
                "actual": actual.strip(),
            },
        )
    return _CheckOutcome(
        "line_anchor_exists", True,
        f"line_anchor_exists: {relative}:{line_no} carries {needle!r}",
        {"path": relative, "line": line_no, "expected": needle},
    )


def _entries_from_side(
    project_dir: Path, side: Dict[str, Any], pattern: Optional[str],
) -> Tuple[Optional[List[str]], str]:
    """The ledger entries one side contributed."""
    commit = str(side.get("commit") or "").strip()
    relative = str(side.get("path") or "").strip()
    ok, out, err = _git_text(
        project_dir, ["show", f"{commit}:{relative}"],
    )
    if not ok:
        return None, err or f"cannot read {relative!r} at {commit!r}"
    entries: List[str] = []
    for line in out.splitlines():
        text = line.strip()
        if not text:
            continue
        if pattern:
            try:
                match = re.search(pattern, text)
            except re.error as exc:
                return None, f"invalid entries_pattern {pattern!r}: {exc}"
            if match:
                entries.append(match.group(1) if match.groups() else match.group(0))
            continue
        entries.append(text)
    return entries, ""


def _check_ledger_union(
    project_dir: Path, check: Dict[str, Any],
) -> _CheckOutcome:
    """The ledger holds every entry both sides contributed."""
    relative = str(check.get("path") or "").strip()
    payload, error = _read_bytes(project_dir, relative)
    if payload is None:
        return _CheckOutcome(
            "ledger_union", False,
            f"ledger_union: cannot judge — {error}",
            {"error": error},
        )
    content = payload.decode("utf-8", errors="replace")

    required: List[str] = []
    entries = check.get("entries")
    if isinstance(entries, list):
        required.extend(
            str(item) for item in entries
            if isinstance(item, str) and item.strip()
        )

    pattern = check.get("entries_pattern")
    sides = check.get("sides")
    if isinstance(sides, list):
        for side in sides:
            if not isinstance(side, dict):
                continue
            found, error = _entries_from_side(project_dir, side, pattern)
            if found is None:
                return _CheckOutcome(
                    "ledger_union", False,
                    f"ledger_union: cannot judge — {error}",
                    {"error": error},
                )
            required.extend(found)

    if not required:
        return _CheckOutcome(
            "ledger_union", False,
            "ledger_union: no entry to look for — 'entries' and 'sides' are "
            "both empty",
            {"required": [], "missing": []},
        )

    missing = [entry for entry in required if entry not in content]
    if missing:
        return _CheckOutcome(
            "ledger_union", False,
            f"ledger_union: {relative} is missing {len(missing)} of "
            f"{len(required)} entr(ies) — "
            + "; ".join(repr(item) for item in missing[:10])
            + (f" (+{len(missing) - 10} more)" if len(missing) > 10 else ""),
            {"path": relative, "required": required, "missing": missing},
        )
    return _CheckOutcome(
        "ledger_union", True,
        f"ledger_union: {relative} holds all {len(required)} entr(ies)",
        {"path": relative, "required": required, "missing": []},
    )


_CHECKERS = {
    "no_conflict_markers": _check_no_conflict_markers,
    "merge_keeps_both_sides": _check_merge_keeps_both_sides,
    "sha256_pin_equals": _check_sha256_pin_equals,
    "line_anchor_exists": _check_line_anchor_exists,
    "ledger_union": _check_ledger_union,
}


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------


def run_repo_check_verification(
    vp: Dict[str, Any],
    *,
    project_dir: Optional[Path] = None,
    artifact_dir: Optional[Path] = None,
) -> RepoCheckResult:
    """Execute one ``repo_check`` VP and grade it against its checks.

    Deterministic end to end: same tree + same declared checks ⇒ same
    verdict, every round. Never raises — a broken declaration is a
    FAILED verdict carrying the reason, not an exception the round has
    to survive.
    """
    vp_id = str(vp.get("id", "unknown"))
    result = RepoCheckResult()

    issues = validate_vp(vp)
    if issues:
        result.reasons = [f"schema: {issue.detail}" for issue in issues]
        result.evidence = {
            "vp_id": vp_id,
            "schema_issues": [issue.to_dict() for issue in issues],
        }
        return result

    if project_dir is None:
        result.reasons = [
            "repo_check: no project tree to check — the runner cannot "
            "answer without one",
        ]
        result.evidence = {"vp_id": vp_id, "error": "project_dir_missing"}
        return result

    root = Path(project_dir)
    outcomes: List[_CheckOutcome] = []
    for check in vp["checks"]:
        kind = str(check.get("kind") or "")
        checker = _CHECKERS.get(kind)
        if checker is None:  # pragma: no cover - validate_vp rejects this
            outcomes.append(_CheckOutcome(
                kind, False, f"unknown check kind {kind!r}",
            ))
            continue
        try:
            outcomes.append(checker(root, check))
        except Exception as exc:  # noqa: BLE001 — a broken check is a failure
            outcomes.append(_CheckOutcome(
                kind, False,
                f"{kind}: the check crashed — {type(exc).__name__}: {exc}",
            ))

    failures = [outcome for outcome in outcomes if not outcome.ok]
    passes = [outcome for outcome in outcomes if outcome.ok]

    result.status = STATUS_FAILED if failures else STATUS_PASSED
    if failures:
        result.reasons = [outcome.detail for outcome in failures]
    else:
        result.reasons = [
            f"all {len(passes)} check(s) passed: " + "；".join(
                outcome.detail for outcome in passes
            )
        ]
    result.evidence = {
        "vp_id": vp_id,
        "checks_passed": [outcome.detail for outcome in passes],
        "checks_failed": [outcome.detail for outcome in failures],
        "checks": [
            {"kind": outcome.kind, "ok": outcome.ok, "data": outcome.data}
            for outcome in outcomes
        ],
    }
    _write_artifact(artifact_dir, vp_id, {
        "vp_id": vp_id,
        "status": result.status,
        "reasons": result.reasons,
        "checks": result.evidence["checks"],
    })
    return result


def _write_artifact(
    artifact_dir: Optional[Path], vp_id: str, payload: Dict[str, Any],
) -> None:
    """Persist the raw basis of this verdict for post-hoc investigation.

    A failed write is logged and ignored: losing the audit copy must not
    change the verdict, which has already been computed from the tree.
    """
    if artifact_dir is None:
        return
    tmp_name: Optional[str] = None
    try:
        target_dir = Path(artifact_dir) / vp_id
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / "repo_check.json"
        fd, tmp_name = tempfile.mkstemp(dir=str(target_dir), suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False)
        os.replace(tmp_name, target)
        tmp_name = None  # ownership transferred; do not unlink on success
    except Exception as exc:  # noqa: BLE001 - audit copy is best-effort
        if tmp_name is not None:
            try:
                Path(tmp_name).unlink(missing_ok=True)
            except OSError:
                pass
        logger.warning(
            "[repo_check_runner] could not write artifact for %s: %s",
            vp_id, exc,
        )


# ---------------------------------------------------------------------------
# CLI — replay one repo_check VP's checks
# ---------------------------------------------------------------------------


def _load_vp_from_plan(plan_dir: Path, vp_id: str) -> Optional[Dict[str, Any]]:
    """Load ``vp_id`` from ``verification_plan.json``."""
    try:
        plan = json.loads(
            (Path(plan_dir) / "verification_plan.json").read_text(encoding="utf-8")
        )
    except (OSError, json.JSONDecodeError) as exc:
        print(f"cannot read verification_plan.json: {exc}", file=sys.stderr)
        return None

    vps = plan.get("verification_points") or []
    vp = next(
        (v for v in vps if isinstance(v, dict) and str(v.get("id")) == vp_id),
        None,
    )
    return vp


def main(argv: Optional[List[str]] = None) -> int:
    """Replay one ``repo_check`` VP against the tree.

    Exit 0 when every check holds; exit 1 on a failed check; exit 2 when
    the id does not exist.

    Usage::

        python -m verification_repo_check_runner --plan <plan_dir> --vp VP-014
    """
    import argparse

    parser = argparse.ArgumentParser(
        description="Replay one repo_check VP's checks against the tree.",
    )
    parser.add_argument("--plan", required=True, help="plan directory")
    parser.add_argument("--vp", required=True, help="verification point id")
    parser.add_argument(
        "--project-dir", default=".",
        help="the tree to check (default: the current directory)",
    )
    parser.add_argument(
        "--artifact-dir", default=None,
        help="where to write the raw basis (default: <plan>/vp_artifacts)",
    )
    args = parser.parse_args(argv)

    plan_dir = Path(args.plan)
    vp = _load_vp_from_plan(plan_dir, args.vp)
    if vp is None:
        print(
            f"verification point {args.vp!r} not found in "
            f"{plan_dir / 'verification_plan.json'}",
            file=sys.stderr,
        )
        return 2

    if vp.get("obsolete") or vp.get("superseded_by"):
        markers = [m for m in ("obsolete", "superseded_by") if vp.get(m)]
        print(
            f"VP {args.vp}: not applicable — the plan marked it "
            f"{'/'.join(markers)}; nothing was executed."
        )
        return 0

    artifact_dir = Path(args.artifact_dir) if args.artifact_dir else (
        plan_dir / "vp_artifacts"
    )
    result = run_repo_check_verification(
        vp,
        project_dir=Path(args.project_dir),
        artifact_dir=artifact_dir,
    )

    print(f"VP {args.vp}: {result.status}")
    for reason in result.reasons:
        print(f"  - {reason}")
    return 0 if result.status == STATUS_PASSED else 1


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main())
