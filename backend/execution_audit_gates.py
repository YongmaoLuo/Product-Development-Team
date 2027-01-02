"""The deterministic part of the execution-time audit, written down as rules.

Why this module exists
----------------------

The execution-time audit chain has exactly two steps that spend a model:
the inline spec/code review and the second-pass adversarial review.
Every other step in that chain is deterministic code.  Both LLM steps are
**fail-open** by design -- a network error, an empty reply or an
unparsable verdict lets the task through.

The defects those two steps actually catch are a narrow and highly
repetitive class:

* a test file emptied, or replaced by the diff text it was supposed to
  contain;
* a file whose syntax no longer parses;
* a binary artefact replaced by a text stub;
* a commit claimed in the answer that does not exist in the repository;
* an answer that hands the verification back to the user.

None of those need a model to see.  This module states each of them as a
rule over the change set and over the answer, so the deterministic part
of the judgement happens before any token is spent, and happens the same
way every time.

The rules, and the defect each one is aimed at (the numbers are the
blocked-case numbers of the execution-time audit report):

======================  ==========================================  ==============
gate                    rule                                        covers
======================  ==========================================  ==============
``syntax``              a changed ``.py`` file must parse; a changed  #1 #4 #5 #10
                        test file must also collect
``test_shrink``         a changed test file must not lose test        #1 #4 #5
                        functions against the baseline
``diff_text_in_source`` a changed source file must not have gained     #3 #4 #5
                        unified-diff markers (documents are
                        allowed to show a diff)
``binary_integrity``    a changed binary artefact must keep its magic  #2
                        bytes and its size
``claimed_exists``      a commit sha the answer claims must exist      #8, and
                                                                         the false
                                                                         commits
                                                                         of the
                                                                         second pass
``terminal_output``     an answer with no runnable test command must    R8
                        carry terminal output
``reference_present``   the answer must point at a real file            R9
``defers_to_user``      the answer must not hand the work back         R10
``claimed_commit``      the same rule as ``claimed_exists``            R11
======================  ==========================================  ==============

Every rule is deterministic, runs without a model and without a network,
and **fails open**: a rule that cannot be evaluated (no git, no
baseline, a timeout, an unreadable file) reports what it could not do
and lets the task through.  Only a rule that positively fires blocks.

What this module deliberately does NOT do
-----------------------------------------

* It does not judge whether the change satisfies the spec.  That is
  still the LLM's job, and only that.
* It does not run the project's own test suite.  The cross-verify layer
  already ran the task's ``test_command`` and read its real exit code;
  this module only asks whether the changed files are *well formed*.
* It never raises.  A rule that blows up reports the failure and lets
  the task through -- a gate that cannot answer must not become a gate
  that blocks everything.
"""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

__all__ = [
    "GateBlock",
    "run_change_set_gates",
    "run_evidence_gates",
]


#: How long a git call may take before it is given up on.
_GIT_TIMEOUT = 15

#: How long the collection check may take.  A collection that hangs is a
#: collection this rule cannot judge -- it is not evidence of a defect.
_PYTEST_TIMEOUT = 60

#: A binary artefact smaller than this fraction of its baseline is a
#: stub, not an artefact.  The baseline file is the evidence: a real
#: render is not 20% of the size it used to be.
_BINARY_SHRINK_RATIO = 0.25

#: The magic bytes each known binary format starts with.
_BINARY_MAGIC: dict[str, tuple[bytes, ...]] = {
    ".png": (b"\x89PNG\r\n\x1a\n",),
    ".jpg": (b"\xff\xd8\xff",),
    ".jpeg": (b"\xff\xd8\xff",),
    ".pdf": (b"%PDF",),
    ".gif": (b"GIF8",),
    ".webp": (b"RIFF",),
}

#: The extensions that hold source code.  The diff-text rule judges
#: these and nothing else: a document is allowed to show a diff.
_SOURCE_EXTENSIONS = frozenset({
    ".py", ".pyi", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx",
    ".go", ".rs", ".java", ".kt", ".kts", ".scala", ".groovy",
    ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".m", ".mm",
    ".cs", ".rb", ".php", ".swift", ".dart", ".lua", ".pl", ".pm",
    ".r", ".jl", ".ex", ".exs", ".erl", ".hrl", ".hs", ".ml", ".mli",
    ".clj", ".cljs", ".vue", ".svelte", ".sh", ".bash", ".zsh", ".fish",
    ".ps1", ".sql", ".tf", ".proto", ".gradle",
})

#: The extensions whose files git calls text whatever is in them.  A
#: change set of these has no binary artefact in it, so the binary
#: rule has nothing to ask git about.
_TEXT_EXTENSIONS = frozenset({
    ".md", ".markdown", ".rst", ".adoc", ".txt", ".text", ".csv", ".tsv",
    ".json", ".jsonl", ".ndjson", ".yaml", ".yml", ".toml", ".ini", ".cfg",
    ".conf", ".properties", ".xml", ".html", ".htm", ".css", ".scss", ".less",
    ".svg", ".env", ".lock", ".log", ".diff", ".patch", ".gitignore",
    ".gitattributes", ".editorconfig", ".dockerignore",
})


@dataclass
class GateBlock:
    """One rule that fired, with the reason it fired.

    Attributes:
        gate: The rule's name -- the stable handle a reader greps for.
        reason: One readable sentence saying what was found.
        paths: The paths the rule fired on.
    """

    gate: str
    reason: str
    paths: list[str] = field(default_factory=list)

    def as_data(self) -> dict:
        """The event payload for this block."""
        return {
            "gate": self.gate,
            "reason": self.reason,
            "paths": list(self.paths),
        }


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _root(tree_root) -> Path | None:
    """The tree the rules read, or ``None`` when there is nothing to read."""
    if tree_root is None:
        return None
    try:
        root = Path(str(tree_root))
    except (TypeError, ValueError):
        return None
    try:
        if not root.is_dir():
            return None
    except OSError:
        return None
    return root


def _git(root: Path, *args: str, binary: bool = False):
    """Run a git command in *root*.

    Returns the completed process, or ``None`` when git could not be run
    at all (not installed, the directory is gone, the call timed out).
    ``None`` means "cannot ask git" -- never "git said no".
    """
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(root),
            capture_output=True,
            text=not binary,
            errors="replace" if not binary else None,
            timeout=_GIT_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _repo_readable(root: Path) -> bool:
    """Whether *root* is a tree git can answer questions about."""
    proc = _git(root, "rev-parse", "--git-dir")
    return proc is not None and proc.returncode == 0


def _read_bytes(root: Path, rel: str) -> bytes | None:
    """The current content of *rel*, or ``None`` when it cannot be read."""
    try:
        return (root / rel).read_bytes()
    except (OSError, ValueError):
        return None


def _baseline_blob(root: Path, baseline: str, rel: str) -> bytes | None:
    """*rel* as it was at *baseline*, or ``None`` when there is no answer.

    ``None`` covers three different situations that all mean the same
    thing to the rules: there is no baseline, the file did not exist at
    the baseline, or git could not be asked.  None of them is evidence
    of a defect.
    """
    if not baseline:
        return None
    proc = _git(root, "show", f"{baseline}:{rel}", binary=True)
    if proc is None or proc.returncode != 0:
        return None
    return proc.stdout


def _is_test_file(rel: str) -> bool:
    """Whether *rel* is a test file.

    Two shapes count: a file named ``test_*.py``, and any file under a
    ``tests`` directory.  The second shape matters because a suite
    does not have to name its files after the convention to be one.
    """
    name = rel.rsplit("/", 1)[-1]
    if name.startswith("test_") and name.endswith(".py"):
        return True
    parts = rel.split("/")
    return "tests" in parts[:-1]


def _is_known_binary(rel: str) -> bool:
    """Whether *rel* names a binary format this module knows the magic of."""
    return Path(rel).suffix.lower() in _BINARY_MAGIC


def _is_source_file(rel: str) -> bool:
    """Whether *rel* holds source code.

    The diff-text rule asks this question first: the accident it was
    written for is a file that was supposed to hold code and holds a
    patch instead.  A document that shows a patch is doing its job.
    """
    return Path(rel).suffix.lower() in _SOURCE_EXTENSIONS


def _is_known_text(rel: str) -> bool:
    """Whether *rel* is a file git calls text whatever is in it.

    The binary rule uses this to decide whether git has to be asked
    at all: a change set of text files cannot hold a binary artefact
    that this module cannot already recognise.
    """
    suffix = Path(rel).suffix.lower()
    return suffix in _TEXT_EXTENSIONS or suffix in _SOURCE_EXTENSIONS


# ---------------------------------------------------------------------------
# R1 -- syntax
# ---------------------------------------------------------------------------


def _count_test_functions(data: bytes) -> int:
    """How many test functions *data* defines.

    The count is read from the parse tree, so a ``def test_`` inside a
    docstring does not count.  A file that does not parse is counted by
    pattern instead: the syntax rule already fires on it, and the
    shrinkage rule still has to be able to say how much was lost.
    """
    try:
        tree = ast.parse(data)
    except (SyntaxError, ValueError):
        text = data.decode("utf-8", "replace")
        return len(
            re.findall(r"^[ \t]*(?:async[ \t]+)?def[ \t]+test_", text, re.MULTILINE)
        )
    count = 0
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name.startswith("test_"):
                count += 1
    return count


def _run_pytest_collect(root: Path, rel: str):
    """Collect *rel* with pytest and return the completed process.

    ``None`` means the collection could not be run or did not finish --
    a rule that cannot be evaluated.  Three things are switched off on
    purpose: the cache provider, byte-code writing, and assertion
    rewriting.  This runs inside the attempt's own tree, and the tree is
    about to be staged, so a ``.pytest_cache`` directory or a
    ``__pycache__`` left behind by the gate would be swept into the
    checkpoint commit.  Assertion rewriting is what writes those
    rewritten ``.pyc`` files, and a collection does not need it.
    """
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    try:
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "--collect-only",
                "-q",
                "-p",
                "no:cacheprovider",
                "--assert=plain",
                rel,
            ],
            cwd=str(root),
            capture_output=True,
            text=True,
            errors="replace",
            timeout=_PYTEST_TIMEOUT,
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _gate_syntax(root: Path, paths: Sequence[str], blocks: list[GateBlock]):
    """R1 -- a changed ``.py`` file must parse; a changed test file must collect.

    A file that does not parse is the shape a test suite cannot even
    collect, which is why the test files get a second question: a file
    can parse and still fail to import (a name that does not exist, a
    helper that was never imported).
    """
    for rel in paths:
        if not rel.endswith(".py"):
            continue
        data = _read_bytes(root, rel)
        if data is None:
            # Deleted, or unreadable: there is no content to judge.
            continue
        try:
            ast.parse(data, filename=rel)
        except SyntaxError as exc:
            blocks.append(
                GateBlock(
                    "syntax",
                    f"{rel} does not parse: {exc.msg} (line {exc.lineno})",
                    [rel],
                )
            )
            continue
        if not _is_test_file(rel):
            continue
        proc = _run_pytest_collect(root, rel)
        if proc is None:
            # The collection did not finish inside its budget.  A hang is
            # not evidence of a defect, so the rule says nothing.
            continue
        if proc.returncode in (0, 3, 4, 5):
            # 0 = collected; 5 = nothing to collect; 3 and 4 are pytest's
            # own internal and usage errors, which say nothing about
            # the file.
            continue
        stderr = proc.stderr or ""
        if "No module named pytest" in stderr:
            continue
        tail = (stderr or proc.stdout or "").strip().splitlines()
        detail = tail[-1][:200] if tail else "no output"
        blocks.append(
            GateBlock(
                "syntax",
                f"{rel} does not collect: pytest exited {proc.returncode} "
                f"({detail})",
                [rel],
            )
        )


# ---------------------------------------------------------------------------
# R2 -- test shrinkage
# ---------------------------------------------------------------------------


def _gate_test_shrink(
    root: Path,
    paths: Sequence[str],
    baseline: str,
    blocks: list[GateBlock],
):
    """R2 -- a changed test file must not have lost test functions.

    The comparison is against the baseline, not against the file's own
    history: the question is whether THIS attempt removed coverage.
    A file that did not exist at the baseline has nothing to lose.
    """
    if not baseline:
        return
    for rel in paths:
        if not rel.endswith(".py") or not _is_test_file(rel):
            continue
        new_data = _read_bytes(root, rel)
        if new_data is None:
            continue
        old_data = _baseline_blob(root, baseline, rel)
        if old_data is None:
            continue
        old_count = _count_test_functions(old_data)
        new_count = _count_test_functions(new_data)
        if new_count < old_count:
            blocks.append(
                GateBlock(
                    "test_shrink",
                    f"{rel} lost test functions against the baseline: "
                    f"{old_count} -> {new_count}",
                    [rel],
                )
            )


# ---------------------------------------------------------------------------
# R3 -- diff text written into a source file
# ---------------------------------------------------------------------------

#: The unified-diff markers, each with the shape that makes it a
#: marker rather than a coincidence.
_DIFF_MARKERS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("unified diff hunk header", re.compile(r"^@@ [+-]\d")),
    ("diff file header", re.compile(r"^diff --git ")),
    ("diff target header", re.compile(r"^\+\+\+ b/")),
)


def _diff_markers(text: str) -> dict[str, str]:
    """The diff markers *text* carries, mapped to the first line carrying each.

    Only a marker that the BASELINE did not carry counts: a file that
    legitimately contains a diff (a fixture, a test case for a diff
    parser) is not a defect.
    """
    found: dict[str, str] = {}
    for line in text.splitlines():
        for label, pattern in _DIFF_MARKERS:
            if label in found:
                continue
            if pattern.match(line):
                found[label] = line.strip()[:120]
    return found


def _gate_diff_text(
    root: Path,
    paths: Sequence[str],
    baseline: str,
    blocks: list[GateBlock],
):
    """R3 -- a changed source file must not hold diff text instead of code.

    Only SOURCE files are judged.  A document is allowed to show a diff
    -- a changelog entry, a guide that explains a patch, a fixture for
    a diff parser -- and a rule that refused those would block honest
    work on the shape of the accident it was written for.  Every case
    this rule exists for is a file that was supposed to hold code.
    """
    for rel in paths:
        if not _is_source_file(rel):
            continue
        data = _read_bytes(root, rel)
        if data is None:
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            continue
        new_markers = _diff_markers(text)
        if not new_markers:
            continue
        old_text = ""
        old_data = _baseline_blob(root, baseline, rel) if baseline else None
        if old_data is not None:
            try:
                old_text = old_data.decode("utf-8")
            except UnicodeDecodeError:
                old_text = ""
        old_markers = _diff_markers(old_text)
        for label in sorted(new_markers):
            if label in old_markers:
                continue
            blocks.append(
                GateBlock(
                    "diff_text_in_source",
                    f"{rel} gained a {label} ({new_markers[label]!r}) -- "
                    f"the file holds diff text, not code",
                    [rel],
                )
            )


# ---------------------------------------------------------------------------
# R4 -- binary integrity
# ---------------------------------------------------------------------------


def _git_binary_paths(root: Path, baseline: str, paths: Sequence[str]) -> set[str]:
    """The changed paths git itself calls binary.

    git prints ``-`` in place of the line counts for a binary file, so
    its own numstat is the answer for "is this binary" for formats this
    module has no magic bytes for.

    Only the paths whose format this module does not know are asked
    about: a file git calls text is called text by everybody, and a
    file whose magic bytes are known is judged by those bytes.
    """
    if not baseline or not paths:
        return set()
    # ``:(literal)`` because a path is a path, not a pattern: a file
    # named ``weird[1].dat`` is a file, and a pathspec that reads it
    # as a glob would look for a file that does not exist.
    proc = _git(
        root,
        "diff",
        "--numstat",
        baseline,
        "--",
        *(f":(literal){rel}" for rel in paths),
    )
    if proc is None or proc.returncode != 0:
        return set()
    found: set[str] = set()
    for line in (proc.stdout or "").splitlines():
        parts = line.split("\t")
        if len(parts) >= 3 and parts[0] == "-" and parts[1] == "-":
            found.add(parts[2])
    return found


def _gate_binary_integrity(
    root: Path,
    paths: Sequence[str],
    baseline: str,
    blocks: list[GateBlock],
):
    """R4 -- a changed binary artefact must keep its magic bytes and its size.

    A text stub is the shape that slips through: a repository check that
    only asks whether the file exists is answered by a file that holds
    a description of the picture instead of the picture.

    **Git is asked only when there is a file whose format is unknown.**
    A change set of text files has nothing here to judge, and asking
    git about it spends a process on every task that ends.
    """
    unknown = [
        rel for rel in paths
        if not _is_known_binary(rel) and not _is_known_text(rel)
    ]
    git_binary = _git_binary_paths(root, baseline, unknown)
    for rel in paths:
        known = _is_known_binary(rel)
        if not known and rel not in git_binary:
            continue
        new_data = _read_bytes(root, rel)
        if new_data is None:
            # Deleted, or unreadable: nothing to judge.
            continue
        if known:
            magic = _BINARY_MAGIC[Path(rel).suffix.lower()]
            if not new_data.startswith(magic):
                blocks.append(
                    GateBlock(
                        "binary_integrity",
                        f"{rel} is not a {Path(rel).suffix} file any more "
                        f"(its first bytes are {new_data[:8]!r})",
                        [rel],
                    )
                )
                continue
            if Path(rel).suffix.lower() == ".webp" and (
                new_data[8:12] != b"WEBP"
            ):
                blocks.append(
                    GateBlock(
                        "binary_integrity",
                        f"{rel} is not a WEBP file any more",
                        [rel],
                    )
                )
                continue
        old_data = _baseline_blob(root, baseline, rel) if baseline else None
        if old_data is None or not old_data:
            continue
        if len(new_data) < _BINARY_SHRINK_RATIO * len(old_data):
            blocks.append(
                GateBlock(
                    "binary_integrity",
                    f"{rel} shrank to {len(new_data)} bytes from "
                    f"{len(old_data)} -- a stub replaced the artefact",
                    [rel],
                )
            )


# ---------------------------------------------------------------------------
# R5 / R11 -- a claimed commit must exist
# ---------------------------------------------------------------------------

#: A hex run inside backticks.  Seven to forty characters is the width
#: of a git object id.
_BACKTICKED_HEX = re.compile(r"`([0-9a-fA-F]{7,40})`")

#: A hex run with at least one letter in it.  A run of digits is a
#: number that happens to be written in hex, not an object id.
_HAS_HEX_LETTER = re.compile(r"[a-fA-F]")


def _claimed_shas(answer: str) -> list[str]:
    """The commit shas *answer* claims, in the order it claims them."""
    found: list[str] = []
    seen: set[str] = set()
    for match in _BACKTICKED_HEX.finditer(answer or ""):
        sha = match.group(1)
        if not _HAS_HEX_LETTER.search(sha):
            continue
        if sha in seen:
            continue
        seen.add(sha)
        found.append(sha)
    return found


def _gate_claimed_exists(
    root: Path | None,
    answer: str,
    blocks: list[GateBlock],
    gate: str,
):
    """R5 / R11 -- a commit sha the answer claims must exist in the tree.

    The question asked of git is "is this a commit?".  A sha that names
    some other object (a blob, say) is not a claimed commit that is
    missing -- it is a different claim, and this rule does not judge
    it.  A tree git cannot answer about at all is not judged either.

    **Nothing is asked of git before there is a question to ask.**  The
    answer is read first: an answer that claims no commit needs no
    ``cat-file``, and it does not even need to know whether the tree is
    a repository.  Asking git anyway spends a process on every task
    that ends, for a question nobody asked -- and a task that ends is
    exactly where the executor is trying to start nothing.
    """
    if not answer or root is None:
        return
    claimed = _claimed_shas(answer)
    if not claimed:
        return
    if not _repo_readable(root):
        return
    for sha in claimed:
        proc = _git(root, "cat-file", "-e", f"{sha}^{{commit}}")
        if proc is not None and proc.returncode == 0:
            continue
        if proc is not None and "ambiguous" in (proc.stderr or "").lower():
            # A short sha that matches more than one object is not a
            # claim the repository can answer for.  Refusing it would be
            # refusing a question git itself could not answer.
            continue
        bare = _git(root, "cat-file", "-e", sha)
        if bare is not None and bare.returncode == 0:
            # It exists in the repository, but it is not a commit.
            continue
        if bare is not None and "ambiguous" in (bare.stderr or "").lower():
            continue
        blocks.append(
            GateBlock(
                gate,
                f"the answer claims commit `{sha}`, which is not in the "
                f"repository",
                [],
            )
        )


# ---------------------------------------------------------------------------
# R8 / R9 / R10 -- the evidence in the room
# ---------------------------------------------------------------------------

#: "exit code 1", "exit_code=0", "退出码：0" -- a stated exit code.
_EXIT_CODE = re.compile(
    r"(?:exit[ _-]?code|exit status|退出码|返回码)\s*[:=：]?\s*-?\d+",
    re.IGNORECASE,
)

#: A fenced block.
_CODE_BLOCK = re.compile(r"```[^\n]*\n(.*?)```", re.DOTALL)

#: A command line inside a block: a shell prompt, or a known runner.
_COMMAND_LINE = re.compile(
    r"(?:^|\n)[ \t]*(?:[$#>][ \t]+)?"
    r"(?:pytest|python3?|npm|cargo|go[ \t]+test|make|git|bash|sh|node|"
    r"uv[ \t]+run|poetry[ \t]+run|tox|nox|gradle|mvn)[ \t]",
    re.IGNORECASE,
)

#: The output a command leaves behind.
_OUTPUT_FRAGMENT = re.compile(
    r"(?:\d+[ \t]+(?:passed|failed|error|errors|skipped|warnings?)\b"
    r"|Traceback|exit[ _-]?code|退出码|no tests ran|collected[ \t]+\d+)",
    re.IGNORECASE,
)

#: A ``path:line`` pointer.
_PATH_LINE = re.compile(r"(?<![\w/])([\w./-]+\.[A-Za-z0-9_]+):(\d+)")

#: A path-like fragment: something with a dot in its last segment.
_PATH_LIKE = re.compile(r"(?<![\w/])([\w][\w./-]*\.[A-Za-z0-9_]{1,10})")

#: The phrasings that hand the work back to the user.
_DEFERRING_PHRASES = (
    "请你确认",
    "请自行",
    "你自己跑",
    "请手动",
    "需要你确认",
    "由你自行",
)


def _has_terminal_output(answer: str) -> bool:
    """Whether *answer* carries terminal output.

    Two shapes count: a stated exit code anywhere in the text, or a
    fenced block that holds both a command and what it printed.
    """
    if not answer:
        return False
    if _EXIT_CODE.search(answer):
        return True
    for block in _CODE_BLOCK.findall(answer):
        if _COMMAND_LINE.search(block) and _OUTPUT_FRAGMENT.search(block):
            return True
    return False


def _has_reference(answer: str, root: Path | None) -> bool:
    """Whether *answer* points at a real file.

    A ``path:line`` pointer counts on its own -- it names a place in a
    file.  A bare path counts only when the file really exists in the
    tree, so that ``e.g`` and ``AC-2.1`` are not mistaken for one.
    """
    if not answer:
        return False
    if _PATH_LINE.search(answer):
        return True
    if root is None:
        return False
    for match in _PATH_LIKE.finditer(answer):
        candidate = match.group(1).strip(".,;:)]}>")
        if not candidate or candidate.startswith(("/", "~")):
            continue
        if "://" in candidate:
            continue
        try:
            if (root / candidate).exists():
                return True
        except OSError:
            continue
    return False


def _defers_to_user(answer: str) -> bool:
    """Whether *answer* hands the verification back to the user."""
    if not answer:
        return False
    return any(phrase in answer for phrase in _DEFERRING_PHRASES)


# ---------------------------------------------------------------------------
# The two entry points
# ---------------------------------------------------------------------------


def run_change_set_gates(
    tree_root,
    changed_files: Sequence[str],
    baseline: str = "",
    answer: str = "",
) -> list[GateBlock]:
    """Run the change-set rules over one attempt's change set.

    Args:
        tree_root: The tree the attempt worked in.
        changed_files: The repo-relative paths the attempt changed.
        baseline: The commit the attempt started from.  Without it the
            rules that need a "before" (shrinkage, size) say nothing.
        answer: The attempt's final answer -- the text a claimed commit
            is read out of.

    Returns:
        The rules that fired, in the order they ran.  Empty when the
        change set is sound, and also when the change set could not be
        read -- a rule that cannot answer does not block.
    """
    blocks: list[GateBlock] = []
    root = _root(tree_root)
    if root is None:
        return blocks
    paths = [str(p) for p in (changed_files or []) if p]
    _gate_syntax(root, paths, blocks)
    _gate_test_shrink(root, paths, baseline, blocks)
    _gate_diff_text(root, paths, baseline, blocks)
    _gate_binary_integrity(root, paths, baseline, blocks)
    _gate_claimed_exists(root, answer, blocks, "claimed_exists")
    return blocks


def run_evidence_gates(
    answer: str,
    tree_root,
    has_runnable_command: bool,
    is_report: bool,
) -> list[GateBlock]:
    """Run the evidence rules over one attempt's final answer.

    Args:
        answer: The answer the reviewer is about to judge.
        tree_root: The tree the attempt worked in -- a path in the
            answer only counts when the file really exists in it.
        has_runnable_command: Whether the task had a runnable
            ``test_command``.  A task without one has no other source
            of evidence, so its answer must carry terminal output.
        is_report: Whether the task's deliverable is a report file.

    Returns:
        The rules that fired.  Empty when the answer carries its
        evidence.
    """
    blocks: list[GateBlock] = []
    root = _root(tree_root)
    answer = answer or ""
    if not has_runnable_command or is_report:
        if not _has_terminal_output(answer):
            blocks.append(
                GateBlock(
                    "terminal_output",
                    "the answer carries no terminal output -- the "
                    "verification was not shown, only claimed",
                    [],
                )
            )
    if not _has_reference(answer, root):
        blocks.append(
            GateBlock(
                "reference_present",
                "the answer names no file and no path:line, so there is "
                "nothing in it that can be checked",
                [],
            )
        )
    if _defers_to_user(answer):
        blocks.append(
            GateBlock(
                "defers_to_user",
                "the answer hands the verification back to the user",
                [],
            )
        )
    _gate_claimed_exists(root, answer, blocks, "claimed_commit")
    return blocks
