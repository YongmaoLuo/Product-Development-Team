"""Deterministic repository-fact checker for generated documents.

Plan R1.3 / R1.4 of the generation-grounding work: the arch / test-design
/ tasks generators must not *invent* repository facts.  This module is the
deterministic half of that guarantee — it reads a document and the
repository and reports the high-confidence references that cannot
resolve.  It never calls a model, so its verdict is reproducible and
cheap enough to run on every generated draft.

Checked references (high confidence only)
-----------------------------------------
(a) **Path references carrying a line number** — ``path/to/file.py:26``
    or ``path/to/file.py:26-59``.  The file must exist inside the
    repository and *both* line numbers must be <= EOF.

    The path is matched *whole*, leading dot included:
    ``.github/workflows/ci.yml:26`` resolves against the file of that
    name, not against ``github/workflows/ci.yml``.

    A *bare* path (``path/to/file.py``) is never checked: architecture and
    test-design documents legitimately cite files the plan is about to
    create, so judging them would produce false positives.

    A path *without a file extension* (``Makefile:12``,
    ``backend/tests/fixtures/bin/gh:12``) is checked as well — but only
    when the repository itself proves the token is a path reference:
    either the whole path resolves to a real file inside the repository,
    or its first segment is a real directory inside the repository.
    Without that evidence the token cannot be told apart from prose
    (``TODO:12``, ``e.g.:12``, ``3.11:2``) and is left alone.  The
    checker reports only what it can prove; it never reports what it
    merely guesses.

(b) **pytest markers** — ``pytest.mark.X`` where X may contain ``-`` and
    ``_``.  The marker must be registered in the ``markers`` section of
    ``pytest.ini``, or be one of pytest's built-in markers
    (``parametrize`` / ``skip`` / ``skipif`` / ``xfail`` / ``usefixtures``
    / ``filterwarnings``).

Skipped references
------------------
* **URLs** (``https://...``) and **absolute paths** — they are not
  repository-relative, so there is nothing to resolve against the root.
* **No usable repository root** — :func:`fact_check_root` returns
  ``None`` and the caller records a skip reason instead of guessing.
* **Missing ``pytest.ini``** — only path references are checked; the
  marker registry cannot be read, so no marker is judged.

Artefact
--------
:func:`write_repo_fact_report` persists the outcome to
``<plan_dir>/repo_fact_report.json``.  The report is keyed by ``doc_type``
so the arch, test-design and tasks results coexist in one file, and it is
replaced atomically (``tempfile`` + ``os.replace``) so a reader never
sees a half-written document.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple


__all__ = [
    "BUILTIN_PYTEST_MARKERS",
    "Finding",
    "REPO_FACT_REPORT_FILENAME",
    "REPO_FACT_VERIFICATION_REQUIREMENT",
    "check_doc_facts",
    "fact_check_root",
    "format_findings_for_review",
    "write_repo_fact_report",
]


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: Canonical file name of the per-plan fact-check artefact.
REPO_FACT_REPORT_FILENAME: str = "repo_fact_report.json"

#: The verification obligation injected into the generator prompts (R1.2).
#: Kept next to the checker that enforces it so the two cannot drift.
REPO_FACT_VERIFICATION_REQUIREMENT: str = (
    "【仓库事实核验义务】凡引用仓库事实（pytest 标记、文件路径、"
    "Python 版本、函数/行号），必须先用 Read/Grep 核实，"
    "并在文中标注 file:line；无法核实的不得写成事实（宁可不写）。"
    "文档写盘前会由确定性检查器复核这些引用，"
    "与仓库不符的引用会被判为 high 级问题并要求改写。"
)

#: pytest's own markers — valid without being registered in ``pytest.ini``.
BUILTIN_PYTEST_MARKERS: frozenset = frozenset(
    {
        "parametrize",
        "skip",
        "skipif",
        "xfail",
        "usefixtures",
        "filterwarnings",
    }
)

#: Every finding this module produces is a high-confidence reference that
#: could not be resolved — the checker never guesses.
_SEVERITY_HIGH: str = "high"

#: Finding kinds.
_KIND_PATH_REFERENCE: str = "path_reference"
_KIND_PYTEST_MARKER: str = "pytest_marker"


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Finding:
    """One unresolvable repository reference.

    Attributes:
        kind: ``"path_reference"`` or ``"pytest_marker"``.
        reference: The citation exactly as it appears in the document.
        severity: Always ``"high"`` — the checker only reports references
            it can prove are wrong.
        message: Human-readable explanation of what did not resolve.
    """

    kind: str
    reference: str
    severity: str
    message: str


# ---------------------------------------------------------------------------
# Regexes
# ---------------------------------------------------------------------------

# ``path/to/file.py:26`` / ``path/to/file.py:26-59``.  The extension must
# start with a letter so that version numbers ("Python 3.9") and bare
# numbers never look like a file reference, and it must be at least two
# characters long so that prose abbreviations ("e.g.:12") do not either.
# The line number is optional in the pattern — a match without one is a
# bare path and is skipped.  A leading "./" or "../" is part of the path
# so that a reference pointing outside the repository is caught.
#
# A leading dot is part of the path too: dot-prefixed paths (".github/
# workflows/ci.yml", ".claude/skills/x/SKILL.md") are real tracked
# files, and a document citing one with a line number is a *true*
# reference.  The first component may therefore start with a dot — but
# only when the dot is followed by a name character, so that the
# "..." of an ellipsis is not mistaken for the start of a path.
#
# The extension requirement is *not* a blanket skip: a path that has no
# extension at all ("Makefile:12") is just as much a path reference, and
# is picked up by the matcher below.
_PATH_REF_RE = re.compile(
    r"(?P<path>(?:\.{1,2}/)*(?:[A-Za-z0-9_]|\.[A-Za-z0-9_])[A-Za-z0-9_./\-]*"
    r"\.[A-Za-z][A-Za-z0-9]{1,7})"
    r"(?::(?P<start>\d+)(?:-(?P<end>\d+))?)?"
)

# ``Makefile:12`` / ``backend/tests/fixtures/bin/gh:26-59`` — a path
# reference whose file has no extension.  The line number is mandatory
# here (a bare path is never judged, extensionless or not).
#
# A token of this shape cannot be told apart from prose by its shape
# alone ("TODO:12", "e.g.:12", "3.11:2"), so it is only *judged* when the
# repository provides evidence for it — see :func:`_has_repository_evidence`.
# A path that does carry an extension belongs to the matcher above and is
# skipped here, so the two channels never report the same citation twice.
_EXTENSIONLESS_PATH_REF_RE = re.compile(
    r"(?P<path>(?:\.{1,2}/)*(?:[A-Za-z0-9_]|\.[A-Za-z0-9_])[A-Za-z0-9_./\-]*)"
    r":(?P<start>\d+)(?:-(?P<end>\d+))?"
)

# ``pytest.mark.X`` where X may contain dashes and underscores.
_MARKER_RE = re.compile(r"pytest\.mark\.(?P<name>[A-Za-z0-9_\-]+)")

# Spans that are not repository-relative and must not be judged.
_URL_RE = re.compile(r"(?:https?|ftp|file)://\S+", re.IGNORECASE)
_WINDOWS_ABS_RE = re.compile(r"[A-Za-z]:[\\/][^\s]*")
_UNIX_ABS_RE = re.compile(r"(?<![\w.])/(?:[\w.\-]+/)*[\w.\-]+")

# ``key = value`` / ``key: value`` inside a pytest.ini section.
_INI_KEY_RE = re.compile(r"^(?P<key>[A-Za-z0-9_\-]+)\s*[:=](?P<rest>.*)$")

# A marker name: letters, digits, dashes and underscores.
_MARKER_NAME_RE = re.compile(r"^[A-Za-z0-9_\-]+$")


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def fact_check_root(
    repo_root: Optional[Path],
    plan_dir: Optional[Path],
) -> Optional[Path]:
    """Resolve the directory the fact checker may treat as the repository.

    Args:
        repo_root: The candidate repository root (typically the plan's
            declared workspace or the execution-time ``project_dir``).
        plan_dir: The plan directory the check is being run for.

    Returns:
        The repository root to check against, or ``None`` when there is
        no usable root.  A root is unusable when it is missing, is not a
        directory, or *is* the plan directory itself — the plan directory
        holds the plan's own artefacts, not the repository, so every
        reference would be reported as missing.
    """
    if repo_root is None:
        return None

    root = Path(repo_root)
    if not root.is_dir():
        return None

    if plan_dir is not None:
        try:
            if root.resolve() == Path(plan_dir).resolve():
                return None
        except OSError:  # pragma: no cover — unresolvable path
            return None

    return root


def check_doc_facts(
    doc_text: str,
    repo_root: Optional[Path],
) -> List[Finding]:
    """Check the high-confidence repository references in ``doc_text``.

    Args:
        doc_text: The document body to inspect.
        repo_root: The repository the references are relative to.  When
            it is ``None`` (or not a directory) nothing is checked.

    Returns:
        The findings, in the order the references appear in the
        document.  Duplicate references (same kind and same citation)
        are reported once.
    """
    if not doc_text or repo_root is None:
        return []

    root = Path(repo_root)
    if not root.is_dir():
        return []

    text = _mask_unresolvable_spans(doc_text)

    line_counts: Dict[str, Optional[int]] = {}
    markers = _registered_markers(root)
    root_resolved = _resolved_root(root)

    candidates: List[Tuple[int, Finding]] = []

    for match in _PATH_REF_RE.finditer(text):
        start_text = match.group("start")
        if start_text is None:
            # A bare path — the plan may be about to create the file.
            continue
        finding = _check_path_reference(
            root=root,
            path=match.group("path"),
            start=int(start_text),
            end=int(match.group("end")) if match.group("end") else None,
            reference=match.group(0),
            line_counts=line_counts,
        )
        if finding is not None:
            candidates.append((match.start(), finding))

    for match in _EXTENSIONLESS_PATH_REF_RE.finditer(text):
        path = match.group("path")
        if path.endswith("/"):
            # A directory has no line to point at.
            continue
        if not _has_no_extension(path):
            # A path with an extension belongs to the matcher above.
            continue
        if not _has_repository_evidence(root, root_resolved, path):
            # The repository knows nothing about this token — it is
            # prose ("TODO:12"), not a path reference.
            continue
        finding = _check_path_reference(
            root=root,
            path=path,
            start=int(match.group("start")),
            end=int(match.group("end")) if match.group("end") else None,
            reference=match.group(0),
            line_counts=line_counts,
        )
        if finding is not None:
            candidates.append((match.start(), finding))

    if markers is not None:
        for match in _MARKER_RE.finditer(text):
            name = match.group("name")
            if name in markers or name in BUILTIN_PYTEST_MARKERS:
                continue
            reference = match.group(0)
            candidates.append(
                (
                    match.start(),
                    Finding(
                        kind=_KIND_PYTEST_MARKER,
                        reference=reference,
                        severity=_SEVERITY_HIGH,
                        message=(
                            "pytest 标记 %s 未在 pytest.ini 的 markers 段注册，"
                            "也不是 pytest 内置标记" % reference
                        ),
                    ),
                )
            )

    candidates.sort(key=lambda item: item[0])

    findings: List[Finding] = []
    seen: Set[Tuple[str, str]] = set()
    for _, finding in candidates:
        key = (finding.kind, finding.reference)
        if key in seen:
            continue
        seen.add(key)
        findings.append(finding)
    return findings


def format_findings_for_review(findings: Sequence[Finding]) -> str:
    """Render the findings as a block for the self-review prompt.

    Returns an empty string when there is nothing to report, so a caller
    can inject the result unconditionally.
    """
    if not findings:
        return ""

    lines = [
        "## 仓库事实核验（确定性检查结果）",
        "",
        "下列引用无法在仓库中核实，属于高置信度错误。"
        "请逐条改写为已核实的事实，或直接删除该引用；"
        "不要把未核实的断言留在文档里。",
        "",
    ]
    for finding in findings:
        lines.append(
            "- [%s] %s `%s` — %s"
            % (
                finding.severity,
                finding.kind,
                finding.reference,
                finding.message,
            )
        )
    return "\n".join(lines)


def write_repo_fact_report(
    plan_dir: Path,
    doc_type: str,
    findings: Sequence[Finding],
    skipped_reason: Optional[str] = None,
) -> Path:
    """Merge this ``doc_type``'s findings into the plan's fact report.

    The report is keyed by ``doc_type``, so writing the arch result and
    then the test-design result keeps both — writing one never clears
    the other.  The file is replaced atomically.

    Args:
        plan_dir: The plan directory that owns the artefact.
        doc_type: The document the findings belong to (``"arch"``,
            ``"test"``, ``"tasks"``, ...).
        findings: The findings for this document.
        skipped_reason: When given, the check could not run and this is
            the reason why.

    Returns:
        The path of the report artefact.
    """
    plan_path = Path(plan_dir)
    plan_path.mkdir(parents=True, exist_ok=True)
    report_path = plan_path / REPO_FACT_REPORT_FILENAME

    document = _load_report_document(report_path)

    serialised = [asdict(finding) for finding in findings]
    document[doc_type] = {
        "doc_type": doc_type,
        "findings": serialised,
        "findings_count": len(serialised),
        "high_count": sum(
            1 for finding in findings if finding.severity == _SEVERITY_HIGH
        ),
        "skipped": skipped_reason is not None,
        "skipped_reason": skipped_reason,
    }

    _atomic_write_json(report_path, document)
    return report_path


# ---------------------------------------------------------------------------
# Internal — reference checking
# ---------------------------------------------------------------------------


def _check_path_reference(
    root: Path,
    path: str,
    start: int,
    end: Optional[int],
    reference: str,
    line_counts: Dict[str, Optional[int]],
) -> Optional[Finding]:
    """Return a finding when the cited path/line does not resolve."""
    try:
        resolved = (root / path).resolve()
        root_resolved = root.resolve()
    except OSError:  # pragma: no cover — unresolvable path
        return None

    try:
        resolved.relative_to(root_resolved)
    except ValueError:
        return Finding(
            kind=_KIND_PATH_REFERENCE,
            reference=reference,
            severity=_SEVERITY_HIGH,
            message="引用的路径不在仓库内：%s" % path,
        )

    if not resolved.is_file():
        return Finding(
            kind=_KIND_PATH_REFERENCE,
            reference=reference,
            severity=_SEVERITY_HIGH,
            message="引用的文件在仓库中不存在：%s" % path,
        )

    eof = _line_count(resolved, line_counts)
    if eof is None:
        # Unreadable file — the checker does not guess.
        return None

    if start > eof:
        return Finding(
            kind=_KIND_PATH_REFERENCE,
            reference=reference,
            severity=_SEVERITY_HIGH,
            message="引用的行号超出文件末尾：%s 共 %d 行，引用第 %d 行"
            % (path, eof, start),
        )

    if end is not None and end > eof:
        return Finding(
            kind=_KIND_PATH_REFERENCE,
            reference=reference,
            severity=_SEVERITY_HIGH,
            message="引用的行号范围超出文件末尾：%s 共 %d 行，引用第 %d-%d 行"
            % (path, eof, start, end),
        )

    return None


def _has_no_extension(path: str) -> bool:
    """Whether the path's last component carries no file extension.

    A leading dot belongs to the name (``.gitignore``), so it is stripped
    before the test — a dot-file has no extension either.
    """
    last = path.rsplit("/", 1)[-1]
    if last.startswith("."):
        last = last[1:]
    return "." not in last


def _has_repository_evidence(
    root: Path,
    root_resolved: Optional[Path],
    path: str,
) -> bool:
    """Whether the repository proves that ``path`` names a file.

    Two kinds of evidence count:

    * the whole path resolves to a real file inside the repository, or
    * the first segment of the path is a real directory inside the
      repository.

    Anything else is left alone.  A colon-carrying token without
    repository evidence cannot be told apart from prose ("TODO:12"), so
    judging it would be a guess — and this module reports only what it
    can prove.
    """
    if root_resolved is None:
        return False

    try:
        resolved = (root / path).resolve()
    except (OSError, RuntimeError):  # pragma: no cover — unresolvable path
        return False

    if _is_inside(resolved, root_resolved) and resolved.is_file():
        return True

    first = _first_path_segment(path)
    if not first:
        return False

    try:
        candidate = (root / first).resolve()
    except (OSError, RuntimeError):  # pragma: no cover — unresolvable path
        return False

    return _is_inside(candidate, root_resolved) and candidate.is_dir()


def _resolved_root(root: Path) -> Optional[Path]:
    """The resolved repository root, or ``None`` when it cannot be resolved."""
    try:
        return root.resolve()
    except (OSError, RuntimeError):  # pragma: no cover — unresolvable path
        return None


def _is_inside(path: Path, root: Path) -> bool:
    """Whether ``path`` lies inside ``root``."""
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _first_path_segment(path: str) -> str:
    """The first directory segment of a relative path.

    ``./backend/x`` and ``backend/x`` both yield ``backend``.  A path
    that climbs out of the repository (``../x``) yields ``x``, which is
    resolved against the root like any other segment — the repository
    still proves what the segment names.
    """
    trimmed = path
    while trimmed.startswith("./"):
        trimmed = trimmed[2:]
    if trimmed.startswith("../"):
        trimmed = trimmed[3:]

    segment = trimmed.split("/", 1)[0]
    if segment in ("", ".", ".."):
        return ""
    return segment


def _line_count(path: Path, cache: Dict[str, Optional[int]]) -> Optional[int]:
    """Count the lines of ``path`` (EOF line number), or ``None``."""
    key = str(path)
    if key in cache:
        return cache[key]

    count: Optional[int]
    try:
        with path.open("rb") as handle:
            total = 0
            tail = b""
            for chunk in iter(lambda: handle.read(65536), b""):
                total += chunk.count(b"\n")
                tail = chunk[-1:]
            if tail and tail != b"\n":
                total += 1
        count = total
    except OSError:
        count = None

    cache[key] = count
    return count


# ---------------------------------------------------------------------------
# Internal — pytest.ini marker registry
# ---------------------------------------------------------------------------


def _registered_markers(root: Path) -> Optional[Set[str]]:
    """Read the marker names registered in ``<root>/pytest.ini``.

    Returns ``None`` when the ini file is absent — the registry cannot
    be read, so no marker is judged.
    """
    ini_path = root / "pytest.ini"
    if not ini_path.is_file():
        return None
    try:
        text = ini_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return _parse_marker_names(text)


def _parse_marker_names(text: str) -> Set[str]:
    """Parse the ``markers`` section of a pytest.ini body.

    The ``markers`` option is a multi-line value; every entry looks like
    ``name: description`` and the name is the text before the *first*
    colon.  Comments and entries that do not look like a marker name are
    ignored.
    """
    names: Set[str] = set()
    in_pytest_section = False
    in_markers_block = False

    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        if stripped.startswith("["):
            in_pytest_section = stripped.strip("[]").strip().lower() == "pytest"
            in_markers_block = False
            continue

        indented = raw_line[:1].isspace()
        if in_markers_block:
            if indented:
                _collect_marker_names(stripped, names)
                continue
            # A new top-level key ends the markers block.
            in_markers_block = False

        if not in_pytest_section:
            continue

        match = _INI_KEY_RE.match(stripped)
        if not match:
            continue
        if match.group("key").lower() != "markers":
            continue

        in_markers_block = True
        rest = match.group("rest").strip()
        if rest:
            _collect_marker_names(rest, names)

    return names


def _collect_marker_names(entry: str, names: Set[str]) -> None:
    """Add the marker names declared by one ini entry to ``names``."""
    for piece in entry.split(","):
        piece = piece.strip()
        if not piece:
            continue
        name = piece.split(":", 1)[0].strip()
        if name and _MARKER_NAME_RE.match(name):
            names.add(name)


# ---------------------------------------------------------------------------
# Internal — text masking
# ---------------------------------------------------------------------------


def _mask_unresolvable_spans(text: str) -> str:
    """Blank out URLs and absolute paths.

    They are not repository-relative, so there is nothing to resolve
    them against.  The spans are replaced by spaces so that the offsets
    of the remaining text (and therefore the document order of the
    findings) are preserved.
    """
    masked = _URL_RE.sub(lambda m: " " * len(m.group(0)), text)
    masked = _WINDOWS_ABS_RE.sub(lambda m: " " * len(m.group(0)), masked)
    masked = _UNIX_ABS_RE.sub(lambda m: " " * len(m.group(0)), masked)
    return masked


# ---------------------------------------------------------------------------
# Internal — report persistence
# ---------------------------------------------------------------------------


def _load_report_document(path: Path) -> Dict[str, Any]:
    """Read the existing report, tolerating a missing or broken file."""
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return {}
    try:
        document = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(document, dict):
        return {}
    return {str(key): value for key, value in document.items()}


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    """Write ``payload`` to ``path`` atomically (temp file + ``os.replace``)."""
    handle, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=".%s." % path.name, suffix=".tmp"
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise
