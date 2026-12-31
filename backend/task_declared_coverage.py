"""Does a task's declaration cover the files its own test commands produce?

The rule
--------
A task carries two things that have to agree:

* ``files_to_modify`` — the task's CLAIM on the workspace: "this task may
  write here".  The executor checks every write against it
  (``agent.excess_declared_paths``), and a write outside the claim is an
  ``undeclared_write``: the attempt is rolled back and the task fails.
* ``test_command`` — the task's own verification.  A command that runs a
  pipeline (``render`` / ``build`` / ``export`` / a training step) WRITES
  the files it produces, and a command that names a file the task has not
  made yet is asking for that file to exist.

Nothing compared the two at generation time, so a task could name five
files while its command produced eleven — and the eleven were judged out
of bounds *after* the work was done (2026-12-30: a task's command re-ran
a pipeline that rewrote three rendered PNGs under ``rounds/round36/``
that the declaration never mentioned).

This module is that comparison.  For every path a task's commands name:

* the path is **already on disk** → it is an INPUT, the task reads it and
  owes nothing for it → not reported;
* the path is **absent** → the task is expected to PRODUCE it → the task's
  own ``files_to_modify`` has to cover it, by the same rule the executor
  applies (a file claim, or a directory claim ``dir/`` which covers the
  whole subtree) → otherwise it is reported.

Conservatism
------------
A false report here stops a generation, so the rule reports only what it
can stand behind:

* a token that is not a project-relative path is not a candidate at all —
  a flag, a URL, an absolute path, a variable reference, the program text
  of ``python -c``;
* the directory a command moves into (``cd X``) is where the command RUNS,
  not a path the task produces — so it is not a candidate, and the paths
  that follow it resolve against it;
* a path the runtime owns (``plans/``, ``tmp/``, a virtualenv, a cache
  directory) is never a deliverable — the same exclusion the
  undeclared-write gate applies;
* a glob (``rounds/round36/*.png``) is judged by the DIRECTORY it names:
  the command cannot say which member of the set the task will write, so
  the requirement is that the directory is claimed;
* a task whose declaration is unusable (empty, or one of the sentinels)
  is not checked at all — there is nothing to compare against, and the
  executor treats such a task as claiming nothing.

The filesystem answers two questions this rule needs — "does this path
exist?" and "does this glob match anything?" — and both are asked through
the project directory the task itself carries, so the answer is the
answer for THAT task's checkout.
"""

from __future__ import annotations

import glob as _glob
import os
import re
from dataclasses import dataclass
from typing import Any, Callable, List, Optional, Sequence

import file_claims
from task import is_no_file_changes, is_unknown_modifications
from test_command_quality import commands_of

__all__ = [
    "CoverageGap",
    "declared_coverage_gaps",
]


# ---------------------------------------------------------------------------
# The gap
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CoverageGap:
    """One path a task's command names and the task's declaration misses.

    ``path`` is the project-relative path that has to be covered — the
    file itself for a plain path, the DIRECTORY for a glob, because a
    glob cannot say which of its members the task will write.
    """

    task_id: str
    path: str
    command: str
    suggestion: str
    message: str = ""
    kind: str = "file"

    def as_dict(self) -> dict:
        """The shape the error payload carries."""
        return {
            "task_id": self.task_id,
            "path": self.path,
            "kind": self.kind,
            "command": self.command,
            "message": self.message,
            "suggestion": self.suggestion,
        }


# ---------------------------------------------------------------------------
# What counts as a path token
# ---------------------------------------------------------------------------

#: The characters a project-relative path may be spelled with.  Anything
#: outside this set is not a path: a shell metacharacter, a quote, a
#: variable, an assignment operator, a colon.  The filter is what keeps
#: ``--cov=backend/app``, ``https://example.com/x.json`` and the program
#: text of ``python -c "…"`` out of the candidate set.
_PATH_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.\-/*?]+$")

#: A glob is a path whose last segment carries one of these.
_GLOB_CHARS = ("*", "?")

#: Suffixes that make a slash-less token look like a file a command
#: names.  The list is short on purpose: a token without a slash is only
#: a candidate when it is spelled like a file, and ``python3.11`` or
#: ``app.v2`` are not.
_FILE_SUFFIXES = frozenset({
    # source
    ".py", ".pyi", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".vue",
    ".svelte", ".rs", ".go", ".java", ".kt", ".rb", ".php", ".cs", ".c",
    ".h", ".cpp", ".hpp", ".swift", ".sh", ".bash", ".zsh", ".sql", ".css",
    ".scss", ".html", ".htm", ".ipynb",
    # configuration and data
    ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".txt",
    ".md", ".csv", ".tsv", ".xml", ".lock", ".log",
    # artefacts
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".bmp", ".tiff",
    ".pdf", ".mp4", ".mov", ".webm", ".mp3", ".wav",
    ".glb", ".gltf", ".obj", ".fbx", ".blend", ".stl", ".ply",
    ".npy", ".npz", ".pt", ".pth", ".onnx", ".ckpt", ".safetensors",
})

#: Directory names the runtime or the tooling owns.  A path inside one of
#: them is never a deliverable — the same exclusion the undeclared-write
#: gate applies (``agent._is_runtime_artifact``).
_RUNTIME_SEGMENTS = frozenset({
    ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", ".git",
})

#: Directory prefixes the runtime owns, as prefixes (not segments).
_RUNTIME_PREFIXES = ("plans/", "tmp/", ".pdt/")

#: Files that say how the project runs, never what a task changes: the
#: runner's configuration and the project's manifest.
_READ_ONLY_BASENAMES = frozenset({
    "pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini", "package.json",
    "cargo.toml", "tsconfig.json", "makefile", "dockerfile", ".gitignore",
})

#: ``cd X`` at the head of a command — the directory its relative
#: arguments resolve against.
_CD_PREFIX_RE = re.compile(r"^\s*cd\s+(?P<dir>[^\s;&|]+)")

#: Flags whose argument is a program, not a path.
_PROGRAM_FLAGS = ("-c", "--command")

#: The token that stands for a shell separator (``&&``, ``;``, ``|`` …).
#: It is not a path and never a candidate — it only marks where one
#: segment of a command ends and the next begins.
_SEPARATOR = "\x00separator"


def _tokenize(command: str) -> List[str]:
    """Split a command into words, dropping the quotes.

    A quoted run stays ONE word, so ``python -c "a; b"`` is two words and
    not three — and the word that carries the program text is rejected by
    the path filter below anyway.

    A shell separator (``&&``, ``;``, ``|`` …) becomes the
    :data:`_SEPARATOR` token instead of disappearing.  The words after it
    are a new SEGMENT, and a segment can carry its own ``cd`` — so the
    boundary has to survive tokenization for the ``cd`` rule to know
    which word is the target.
    """
    words: List[str] = []
    current: List[str] = []
    quote: Optional[str] = None
    for char in command or "":
        if quote is not None:
            if char == quote:
                quote = None
            else:
                current.append(char)
            continue
        if char in ("'", '"'):
            quote = char
            continue
        if char in " \t\r\n":
            if current:
                words.append("".join(current))
                current = []
            continue
        if char in "&|;<>()":
            if current:
                words.append("".join(current))
                current = []
            words.append(_SEPARATOR)
            continue
        current.append(char)
    if current:
        words.append("".join(current))
    return words


def _command_base(command: str) -> Optional[str]:
    """The project-relative directory a command's paths resolve against.

    ``""`` means the project root, ``"frontend-app"`` means that
    subdirectory, and ``None`` means the command changed into a directory
    this rule cannot place (an absolute path, a traversal) — the command
    is then skipped rather than judged against the wrong root.

    The directory is normalised the same way every other path in the
    framework is: ``cd ./backend`` and ``cd backend`` name the SAME
    directory, and ``cd .`` names the project root.  A base that keeps its
    ``./`` would make every path under it miss the claim that names it.
    """
    match = _CD_PREFIX_RE.match(command or "")
    if not match:
        return ""
    target = match.group("dir").strip().strip("'\"")
    if not target:
        return None
    if target.startswith("/") or target.startswith("~"):
        return None
    if ".." in target.split("/"):
        return None
    base = file_claims.normalize_path(target).rstrip("/")
    if base in ("", "."):
        # ``cd .`` — the project root, which is what an absent prefix
        # already means.
        return ""
    return base


def _has_known_suffix(token: str) -> bool:
    """Whether a slash-less token is spelled like a file."""
    name = token.rsplit("/", 1)[-1]
    dot = name.rfind(".")
    if dot <= 0:
        return False
    return name[dot:].lower() in _FILE_SUFFIXES


def _is_runtime_path(token: str) -> bool:
    """Whether a path is the runtime's or the tooling's, not a deliverable."""
    if token.startswith(_RUNTIME_PREFIXES):
        return True
    segments = token.split("/")
    if any(segment in _RUNTIME_SEGMENTS for segment in segments):
        return True
    return segments[-1].lower() in _READ_ONLY_BASENAMES


def _as_candidate(token: str) -> Optional[str]:
    """The project-relative path a token names, or ``None``.

    ``None`` means "this token is not a path the task could produce" —
    a flag, a URL, an absolute path, a variable reference, a program.
    """
    if not token or token.startswith("-"):
        return None
    # A pytest node id names a file and a test inside it; the file is the
    # path.
    token = token.split("::", 1)[0]
    if not token or token.startswith("/") or token.startswith("~"):
        return None
    if ".." in token.split("/"):
        return None
    if not _PATH_TOKEN_RE.match(token):
        return None
    if token.startswith("./"):
        token = token[2:]
    if not token:
        return None
    if "/" not in token and not _has_known_suffix(token):
        return None
    if _is_runtime_path(token):
        return None
    return token


def _without_cd_targets(words: List[str]) -> List[str]:
    """The words of a command without the directory each ``cd`` moves into.

    A ``cd`` target is where the command RUNS, not a path the task
    produces — and it is spelled against the checkout root, so counting it
    as a candidate reports it twice: once as itself and once joined onto
    the directory it names (``cd backend/app`` would be judged as
    ``backend/app/backend/app``, a path that exists nowhere).

    A ``cd`` with no target (``cd && pytest …``) has no target to drop,
    so the word after it stays a word.
    """
    kept: List[str] = []
    index = 0
    while index < len(words):
        word = words[index]
        if word == _SEPARATOR:
            kept.append(word)
            index += 1
            continue
        if word == "cd":
            index += 1
            # ``cd`` takes its flags before its target (``cd -P dir``).
            while index < len(words) and words[index].startswith("-"):
                index += 1
            if index < len(words) and words[index] != _SEPARATOR:
                # The target itself — the directory the command runs in.
                index += 1
            continue
        kept.append(word)
        index += 1
    return kept


def _candidate_paths(command: str) -> List[str]:
    """The project-relative path tokens a command names."""
    words = _without_cd_targets(_tokenize(command))
    candidates: List[str] = []
    skip_next = False
    for word in words:
        if word == _SEPARATOR:
            # The boundary between two segments of the command: not a word,
            # and the end of a flag's argument — ``-c`` with no program
            # must not swallow the first word of the next segment.
            skip_next = False
            continue
        if skip_next:
            skip_next = False
            continue
        if word in _PROGRAM_FLAGS:
            # The argument of ``-c`` is a program, not a path.
            skip_next = True
            continue
        candidate = _as_candidate(word)
        if candidate is not None:
            candidates.append(candidate)
    return candidates


# ---------------------------------------------------------------------------
# The filesystem answers
# ---------------------------------------------------------------------------


def _exists(root: str, relative: str) -> bool:
    """Whether a project-relative path exists in the checkout."""
    try:
        return os.path.exists(os.path.join(root, relative))
    except (OSError, ValueError):
        return False


def _glob_matches(root: str, relative: str) -> bool:
    """Whether a project-relative glob matches anything in the checkout."""
    try:
        pattern = os.path.join(root, relative)
        return bool(_glob.glob(pattern, recursive=True))
    except (OSError, ValueError):
        return False


def _static_dir(relative: str) -> Optional[str]:
    """The directory a glob names — everything before its first wildcard.

    ``rounds/round36/*.png`` names ``rounds/round36``.  A glob at the
    project root names no directory at all, and a claim on the project
    root is not a claim on anything.
    """
    kept: List[str] = []
    for segment in relative.split("/"):
        if any(char in segment for char in _GLOB_CHARS):
            break
        kept.append(segment)
    if not kept:
        return None
    return "/".join(kept)


def _is_glob(token: str) -> bool:
    """Whether a path token carries a wildcard."""
    return any(char in token for char in _GLOB_CHARS)


def _is_file_candidate(token: str) -> bool:
    """Whether a candidate names a FILE rather than a place.

    A token spelled like a file (it carries a known suffix) names one
    file; anything else names a directory.  The two are covered
    differently: a file has to be covered by a claim that covers that
    file, while a directory is covered by a claim that reaches INTO it —
    a command naming ``tests/`` says where the task works, not which
    file in there the task writes.
    """
    return _has_known_suffix(token)


# ---------------------------------------------------------------------------
# The rule
# ---------------------------------------------------------------------------


def _declared_entries(files: Any) -> Optional[List[str]]:
    """The declaration entries of a task, or ``None`` when it has none.

    ``None`` means the declaration cannot be used — an empty list, or one
    of the sentinels.  Such a task claims nothing, so there is nothing to
    compare its commands against, and the executor's own gate treats it
    the same way.
    """
    if not isinstance(files, (list, tuple)):
        return None
    entries = [str(entry) for entry in files if isinstance(entry, str)]
    if not entries:
        return None
    if is_unknown_modifications(entries) or is_no_file_changes(entries):
        return None
    return entries


def _suggestion_for_file(path: str) -> str:
    """What to do about a file the declaration misses."""
    if "/" in path:
        parent = path.rsplit("/", 1)[0]
        return f"add the file or the directory claim '{parent}/'"
    return f"add the file '{path}'"


def _suggestion_for_directory(path: str) -> str:
    """What to do about a directory the declaration misses."""
    return f"add the directory claim '{path}/'"


def _message_for_file(task_id: str, path: str, suggestion: str) -> str:
    """The sentence a caller reads when a file is not covered."""
    return (
        f"task {task_id}: test_command references '{path}' (absent now, so "
        f"the task is expected to produce it) but files_to_modify does not "
        f"cover it — {suggestion}"
    )


def _message_for_glob(
    task_id: str, glob: str, directory: str, suggestion: str
) -> str:
    """The sentence a caller reads when a glob is not covered."""
    return (
        f"task {task_id}: test_command references '{glob}' (matches nothing "
        f"now, so the task is expected to produce it) but files_to_modify "
        f"does not cover the directory '{directory}' — {suggestion}"
    )


def _covers_directory(claims: Sequence[file_claims.Claim], directory: str) -> bool:
    """Whether a declaration reaches into a directory.

    Two ways it can, and both are accepted:

    * a claim that covers the directory itself — a directory claim on it
      or on one of its ancestors (``out/`` covers ``out/sub/``);
    * a claim on a file INSIDE it — a task that declares
      ``tests/test_x.py`` has said where it works, and a command naming
      ``tests/`` does not name a file the task owes something for.
    """
    if file_claims.any_covers(claims, directory):
        return True
    prefix = directory.rstrip("/") + "/"
    return any(path.startswith(prefix) for _kind, path in claims)


def declared_coverage_gaps(
    tasks: Sequence[Any],
    *,
    project_dir_of: Callable[[Any], Optional[str]],
) -> List[CoverageGap]:
    """Every path a task's commands produce that its declaration misses.

    Args:
        tasks: the task list, as dicts (or anything ``commands_of`` reads).
        project_dir_of: resolves a task to the checkout it works in.  A
            task whose directory cannot be resolved is not checked — the
            rule has no checkout to ask about existence.

    Returns:
        The gaps, one per (task, path).  Empty when every task's
        declaration covers what its commands name.
    """
    gaps: List[CoverageGap] = []
    for task in tasks or []:
        if not isinstance(task, dict) and not hasattr(task, "files_to_modify"):
            continue
        entries = _declared_entries(_field(task, "files_to_modify"))
        if entries is None:
            continue
        project_dir = project_dir_of(task)
        if not project_dir:
            continue
        root = str(project_dir)
        if not os.path.isdir(root):
            continue
        probe = file_claims.dir_probe(root)
        claims = [
            file_claims.classify_entry(entry, is_existing_dir=probe)
            for entry in entries
        ]
        task_id = str(_field(task, "id") or "")
        for command in commands_of(task):
            base = _command_base(command)
            if base is None:
                continue
            for candidate in _candidate_paths(command):
                relative = f"{base}/{candidate}" if base else candidate
                # The path a command names, spelled the way the framework
                # spells every path: ``./backend/x.py`` and
                # ``backend/x.py`` are one file, and a claim that names it
                # has to be recognised as naming it.
                relative = file_claims.normalize_path(relative)
                gap = _gap_for(
                    root, claims, relative, candidate, command, task_id,
                )
                if gap is not None:
                    gaps.append(gap)
    return gaps


def _field(task: Any, name: str) -> Any:
    """One field of a task, read from a dict or an attribute."""
    if isinstance(task, dict):
        return task.get(name)
    return getattr(task, name, None)


def _gap_for(
    root: str,
    claims: Sequence[file_claims.Claim],
    relative: str,
    candidate: str,
    command: str,
    task_id: str,
) -> Optional[CoverageGap]:
    """The gap one candidate makes, or ``None`` when there is none."""
    if _is_glob(candidate):
        if _glob_matches(root, relative):
            # The glob already matches files on disk: it reads them.
            return None
        directory = _static_dir(relative)
        if directory is None:
            return None
        # The same criterion the plain-directory branch uses: a claim that
        # reaches INTO the directory covers it, because a glob says where
        # the task works, not which member of the set it writes.
        if _covers_directory(claims, directory):
            return None
        suggestion = _suggestion_for_directory(directory)
        return CoverageGap(
            task_id=task_id,
            path=directory,
            command=command,
            suggestion=suggestion,
            message=_message_for_glob(
                task_id, relative, directory, suggestion,
            ),
            kind="directory",
        )
    if _exists(root, relative):
        # The path is on disk: it is an input, not something the task
        # produces.
        return None
    if _is_file_candidate(candidate):
        if file_claims.any_covers(claims, relative):
            return None
        suggestion = _suggestion_for_file(relative)
        kind = "file"
    else:
        if _covers_directory(claims, relative):
            # A directory the task works in: a claim that reaches into it
            # is enough — the command did not name a file in there.
            return None
        suggestion = (
            f"add the directory claim '{relative.rstrip('/')}/' or a file "
            f"inside it"
        )
        kind = "directory"
    return CoverageGap(
        task_id=task_id,
        path=relative,
        command=command,
        suggestion=suggestion,
        message=_message_for_file(task_id, relative, suggestion),
        kind=kind,
    )
