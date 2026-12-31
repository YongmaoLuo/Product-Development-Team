"""Generation-time environment probe for a task list's test commands.

Why this exists
---------------
A task's completion verdict is the cross-verification of the subagent's
``TEST_RESULT`` claim and the **exit code of its ``test_command``**
(``agent._cross_verify_test_result``).  That second signal is only
meaningful when the command can run *at all* in the environment the
executor runs it in.  When it cannot — the interpreter has no
``numpy``, the runner binary is not installed, the script is not
executable — every round of that task fails for a reason no repair can
fix, and the plan burns its retries against a wall.

That wall used to be discovered only at execution time.  The task list
was checked structurally at generation time (``validate_tasks``,
``validate_workspace``, ``harden_for_execution``), but nobody ever
*ran* a ``test_command`` to ask whether the environment can run it.
The result was a plan that was structurally perfect and environmentally
impossible, discovered by the executor, one retry at a time.

This module is the generation-time half of that question: it runs each
command once, in the executor's own environment, and reports the
failures that are **environmental** — as opposed to the failures that
are the *point* of a task (the feature is not implemented yet).

The distinction is the whole design
-----------------------------------
At generation time the feature does not exist yet, so a non-zero exit
is the **normal** state of a task list: ``test -s out/never_built.png``
fails, an ``assert`` fails, ``pytest`` reports a failing test.  None of
those say anything about the environment.  Only a *signature* that names
the environment says something about it.

So the rule this module implements is deliberately narrow:

  * a **plain non-zero exit** is not a failure — it is what an
    unimplemented task looks like;
  * a **timeout** is not a failure — it is the probe running out of
    budget, and the command may be perfectly fine;
  * only an **environment signature** is a failure.

The signatures, and why each one is one
--------------------------------------
1. ``module_not_found`` — ``ModuleNotFoundError: No module named 'X'``
   (or ``ImportError: No module named 'X'``).  The interpreter could
   not find a module *it* was asked to import.  It is reported only
   when ``X`` is a **third-party** name: not a module this plan will
   create (``files_to_modify``) and not a module the repository
   already owns.  A missing ``numpy`` is the environment; a missing
   ``rounds.round36.model`` that this plan is about to write is the
   task, and reporting it would kill a valid plan.
2. ``import_name_missing`` — ``cannot import name 'y' from 'x'``.  The
   base module ``x`` is present but does not have ``y``: a version
   mismatch or an API drift, which is environmental.  Same
   third-party test as above, applied to ``x``.
3. ``command_not_found`` — the shell's ``command not found`` (and the
   exit code 127 that comes with it).  The binary is not installed.
4. ``executable_not_found`` — ``<path>: No such file or directory``
   where ``<path>`` names an *interpreter or a binary* rather than a
   script the plan has yet to write, a data file the plan has yet to
   produce, or a file the command only hands to another program.  A
   missing ``.py``/``.sh`` file is an artifact, not an environment.
5. ``not_executable`` — ``Permission denied``, ``Operation not
   permitted``, ``cannot execute``, ``Exec format error``.  The file is
   there and cannot be run.
6. ``exit_127`` — the shell's exit code for "I could not run that",
   when the output did not name the missing binary.

How a signature is recognised
-----------------------------
A signature is a **runtime error line**, not a phrase that happens to
appear somewhere in the output.  The output of a failing test is full
of the words the environment's errors use — an assertion that expects
a ``Permission denied``, a fixture that prints a shell's complaint —
and a probe that matched those words would refuse a plan whose
feature is simply not written yet.  So every signature is anchored:

* ``ModuleNotFoundError: No module named 'x'`` must be the **line**
  the interpreter wrote it on (a traceback's last line, or pytest's
  ``E   ModuleNotFoundError: …``);
* ``command not found`` must come on a **shell's** line — ``bash: foo:
  command not found``, ``/bin/sh: 1: foo: not found``;
* ``Permission denied`` and its kin must come in the operating
  system's shape — a program complaining about a path, ``sh: 1:
  ./x.sh: Permission denied``;
* and when the output carries the marks of a **test run** (pytest's
  ``FAILED``, its summary, its ``E`` lines), the output is the
  test's own text and no phrase in it is read as an environment
  signature — only pytest's **own** rendering of an exception
  (``E   ModuleNotFoundError: No module named 'x'``, in whatever
  width the traceback style writes it) is.  The runner started, so the
  environment the command needed is there; a captured subprocess's
  complaint (``<python>: No module named 'x'``) is the test asserting
  on an error path, not the environment breaking.

What is deliberately NOT reported
--------------------------------
* **A plain non-zero exit.**  The unimplemented-feature case.  This is
  the common case at generation time and it is never a failure.
* **A command that succeeded.**  It ran, so whatever its output says
  it says nothing about the environment.  (A command that hides a
  failure behind a pipeline — ``pytest … | tee log`` — exits 0 while a
  part of it failed; that is recorded as a warning, never as a
  failure.)
* **A timeout.**  The probe's budget ran out; the command's verdict is
  unknown.  Recorded as a warning.
* **A missing script the plan has not written yet.**  ``bash: harness/
  run_round.sh: No such file or directory`` is the plan's own future,
  not the environment's.
* **A missing data file the plan has not produced.**  ``cat:
  data/missing.csv: No such file or directory`` is the plan's own
  future too: the artifact is simply not built yet.
* **A path the command only hands to another program.**  ``bash
  scripts/run`` names a script for bash to run; the shell was asked to
  run *bash*, and bash is there.  A missing path is the environment's
  only when the shell was asked to execute **that path**.
* **A missing module this plan will create.**  See signature 1.
* **A missing binary a command activates.**  ``source .venv/bin/
  activate && pytest`` — the venv may be created later (the workspace
  gate creates it *after* generation), so a binary that only the
  activated environment provides is not evidence of a broken
  environment.  Such a finding is downgraded to a warning.  A missing
  *module* is not downgraded: the interpreter that reported it is the
  one the command actually ran.

The second pass: a guard that has not been satisfied yet
--------------------------------------------------------
A command usually opens with a precondition — ``test -s rounds/
round36/model.py && bash harness/run_round.sh …``.  At generation time
the artifact does not exist, so the chain **short-circuits** and the
part that would have revealed the environment defect never runs.  The
canonical case this module was written for is exactly that shape: the
``numpy`` import sits behind the guard, so a single run sees nothing.

So when a command's only failure is a precondition on a path that does
not exist yet, the probe runs the command **a second time** with that
one precondition replaced by ``true``.  The rest of the chain runs, the
environment defect surfaces, and the judgement stays signature-based.
Only ``test -s/-f/-e/-d <path>`` guards on a path that is not there are
relaxed; nothing else in the command is touched, and the chain's order
is preserved.

The switches
------------
* ``PDT_TASK_GEN_PROBE=0`` — the probe does not run at all.  Not one
  process is started.
* ``PDT_TASK_GEN_PROBE_TIMEOUT`` — seconds allowed for **one**
  command (default 60).
* ``PDT_TASK_GEN_PROBE_BUDGET`` — seconds allowed for the **whole**
  probe (default 180).  When the budget is exhausted the remaining
  commands are not probed and the report says so; the budget running
  out is never a failure.

Side effects
------------
The probe runs real commands, and a real command can write files (a
render script, a build).  So the probe takes a ``git status
--porcelain`` snapshot of every directory it probes, before and after,
and reports what changed as ``side_effects``.  The changes are **not**
rolled back and they are **not** a failure: the plan's own commands
belong to the plan, and the executor will run them again anyway.  A
directory that is not a git checkout is not snapshotted (there is no
baseline to diff against).

Where the probe runs
--------------------
The command runs in the task's own ``project_dir`` — the directory the
executor will run it in — with the executor's environment (the
backend process's own ``os.environ``).  Two places are off limits and
the probe refuses them rather than guessing:

* the backend's own checkout, because a command run there re-enters
  the backend suite instead of describing a result
  (``test_command_quality.probe_scope_is_usable``);
* the plan's own directory, because the plan's documents live there and
  a command that writes is allowed to write anywhere but there.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import time
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from bounded_subprocess import run_bounded
from test_command_quality import commands_of, probe_scope_is_usable

__all__ = [
    "DEFAULT_PROBE_BUDGET_S",
    "DEFAULT_PROBE_TIMEOUT_S",
    "PROBE_BUDGET_ENV",
    "PROBE_SWITCH_ENV",
    "PROBE_TIMEOUT_ENV",
    "probe_enabled",
    "probe_task_commands",
]


# ---------------------------------------------------------------------------
# The switches
# ---------------------------------------------------------------------------

#: ``PDT_TASK_GEN_PROBE=0`` turns the probe off entirely.
PROBE_SWITCH_ENV = "PDT_TASK_GEN_PROBE"

#: Seconds allowed for one command.
PROBE_TIMEOUT_ENV = "PDT_TASK_GEN_PROBE_TIMEOUT"

#: Seconds allowed for the whole probe.
PROBE_BUDGET_ENV = "PDT_TASK_GEN_PROBE_BUDGET"

#: Per-command budget when the environment says nothing else.
DEFAULT_PROBE_TIMEOUT_S = 60

#: Whole-probe budget when the environment says nothing else.
DEFAULT_PROBE_BUDGET_S = 180

#: How much of a failing command's output the report carries.
OUTPUT_TAIL_LIMIT = 500

#: The values that mean "off".
_FALSEY = {"0", "false", "no", "off", "none"}


# ---------------------------------------------------------------------------
# The signatures
# ---------------------------------------------------------------------------

#: ``No module named 'x'`` — the interpreter could not find a module.
#:
#: Anchored to the **line** the interpreter wrote it on: the last line
#: of a traceback (``ModuleNotFoundError: No module named 'x'``), the
#: interpreter's own line when ``-m`` cannot find the module
#: (``/usr/bin/python3: No module named 'x'``) or pytest's rendering of
#: the same line (``E   ModuleNotFoundError: …``).  A bare substring
#: would also match an assertion that merely *mentions* the phrase —
#: and an assertion is the task, not the environment.
#:
#: The prefix in front of the phrase is what tells the two apart: the
#: interpreter's own name is the environment's, an exception's name is
#: the test's.  ``_INTERPRETER_PREFIX_RE`` holds that rule, so the
#: shape of the prefix — not its mere presence — decides.
_MISSING_MODULE_LINE_RE = re.compile(
    r"^(?:E\s+)?(?:(?:ModuleNotFoundError|ImportError):"
    r"|(?P<interpreter>[^\s:]+):)"
    r" No module named ['\"]?(?P<module>[A-Za-z_][A-Za-z0-9_.]*)['\"]?"
)

#: What an interpreter's own prefix looks like: the name it answers to
#: (``python3``, ``python3.11``), with or without the directory it
#: lives in (``/usr/bin/python3``).  An exception's name
#: (``AssertionError``) is neither — and an exception whose *message*
#: quotes the phrase is the test's own text, not the environment's.
_INTERPRETER_PREFIX_RE = re.compile(
    r"^(?:.*[/\\])?(?:python|pypy)[\d.]*$", re.IGNORECASE
)

#: ``cannot import name 'y' from 'x'`` — the base module is there, the
#: name is not.  Anchored the same way as the missing module above.
_CANNOT_IMPORT_LINE_RE = re.compile(
    r"^(?:E\s+)?ImportError: cannot import name ['\"]?"
    r"(?P<name>[A-Za-z_][A-Za-z0-9_.]*)['\"]?"
    r" from ['\"]?(?P<module>[A-Za-z_][A-Za-z0-9_.]*)['\"]?",
    re.IGNORECASE,
)

#: A program's own error prefix: ``sh:``, ``bash:``, ``/bin/sh:`` …
_SHELL_PREFIX_RE = re.compile(r"^(?P<prog>[^:\s]+):")

#: The names a shell answers to.  A line that starts with one of these
#: is the **shell** talking; a line that starts with anything else
#: (``cat:``, ``E``, ``AssertionError:``) is somebody else.
_SHELL_NAMES = {
    "sh", "bash", "dash", "zsh", "ksh", "ksh93", "mksh", "ash", "busybox",
    "csh", "tcsh", "shell",
}

#: The shell's way of saying the binary is not installed.  Both
#: spellings are recognised: bash's (``bash: foo: command not found``)
#: and dash's (``/bin/sh: 1: foo: not found``).
_COMMAND_NOT_FOUND_RES = (
    re.compile(r"command not found", re.IGNORECASE),
    re.compile(r": not found\b"),
)

#: The binary the shell named in its complaint.
#:
#: The name may be an **absolute path** (``/opt/pdt_missing_tool_xyz``):
#: dash says ``/bin/sh: 1: /opt/pdt_missing_tool_xyz: not found`` and
#: bash says ``bash: /opt/pdt_missing_tool_xyz: No such file or
#: directory``, so a first character that has to be a letter or a digit
#: would capture nothing at all on the shell that spells it that way —
#: and a complaint that does not name the binary is a complaint about
#: nothing.
_SHELL_NOT_FOUND_RES = (
    re.compile(
        r"(?:^|[\s:;])(?P<binary>[A-Za-z0-9_/][A-Za-z0-9_./+-]*): not found\b"
    ),
    re.compile(
        r"(?:^|[\s:;])(?P<binary>[A-Za-z0-9_/][A-Za-z0-9_./+-]*):"
        r" command not found\b",
        re.IGNORECASE,
    ),
)

#: The file is there and cannot be run.  The shape is a program's own
#: complaint — ``sh: 1: ./x.sh: Permission denied`` — with the phrase
#: behind the colon, not a bare phrase anywhere in the output.
_OS_ERROR_RE = re.compile(
    r"^(?P<prog>[A-Za-z0-9_./+-]+):\s+.*\b(?P<phrase>"
    r"Permission denied|Operation not permitted"
    r"|cannot execute(?: binary file)?|Exec format error|is not executable"
    r")\b",
    re.IGNORECASE,
)

#: A line that is **test output**, not a runtime error: pytest's own
#: markers (``E``, ``>   ``), its summary (``FAILED ``) and
#: Python's exception lines (``AssertionError: …``).  A phrase that
#: only ever appears in such a line is the test's own text — the
#: unimplemented feature, which must not be killed.
_TEST_OUTPUT_RE = re.compile(
    r"^\s*(?:[EFWI]\s+|>\s*|\.{3}\s|assert\b|"
    r"[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception)\b|"
    r"FAILED\b|ERROR\b|PASSED\b|SKIPPED\b)"
)

#: The marks a failing test run leaves in its output.
#:
#: A bare ``ModuleNotFoundError:`` line is **not** one of them: that is
#: what any Python program prints when an import fails.  Treating it
#: as the mark of a test run would make the rule it feeds ("only
#: pytest's own rendering is a signature") swallow the interpreter's
#: own complaint — the very finding the probe exists for.
_PYTEST_MARKER_RE = re.compile(
    r"(?m)^(?:=+\s*)?(?:FAILURES|ERRORS)\s*=+$"
    r"|^\s*short test summary info"
    r"|^(?:FAILED|ERROR|PASSED|SKIPPED)\s+\S"
    r"|^\s*E\s+\S"
)

#: pytest's own line in a failure: the letter ``E`` and the gutter the
#: line is written in (``E   ModuleNotFoundError: No module named 'x'``).
#:
#: The gutter is **not** a fixed width.  ``--tb=short`` writes it three
#: spaces wide; the default (long) traceback writes it as wide as the
#: source it quotes is indented — seven spaces for a statement in a
#: function body, fifteen for one nested three levels deep — and a
#: collection error writes it three whatever the style.  A rule that
#: names a width reads one machine's traceback and misses another's:
#: the same command failed on the laptop and passed on the runner
#: because the runner had no traceback style configured.
#:
#: What does not change is the **order**: the exception is the
#: shallowest line of its block, and the continuation of a multi-line
#: assertion message is indented one level deeper than the exception it
#: belongs to (``E     ModuleNotFoundError: …`` against ``E
#: AssertionError: …``).  That difference is the whole difference
#: between "the environment is broken" and "the feature is not written
#: yet".
_PYTEST_E_LINE_RE = re.compile(r"^E(?=\s|$)")

#: An exception's own line, **without** pytest's ``E`` prefix — the
#: shape a collection error takes in a pytest that does not prefix it.
_EXCEPTION_LINE_RE = re.compile(r"^(?:ModuleNotFoundError|ImportError)\b")

#: The marker of a collection error.  pytest writes the header inside
#: a rule of its own (``____ ERROR collecting tests/x.py ____``), so
#: the marker is looked for anywhere in the line.
_COLLECTION_ERROR_RE = re.compile(r"\bERROR collecting\b")

#: ``<path>: No such file or directory``.
_NO_SUCH_FILE_RE = re.compile(
    r"(?P<path>[^\s:]+): No such file or directory"
)

#: A wrapper that could not run the program it was given, **without
#: naming it**.
#:
#: uutils coreutils' ``timeout`` writes ``timeout: failed to execute
#: process: No such file or directory``: the word before the colon is
#: the wrapper's own vocabulary — *process*, not the name of anything.
#: Read as a path it is a bare name in no command position, so the
#: probe would call the missing program a file of the plan's own and
#: lose the exit code that says the environment could not run it.
#:
#: GNU's ``timeout`` names the program instead (``failed to run command
#: 'name'``), which the ordinary ``<path>: No such file or directory``
#: rule reads correctly; this rule must leave that spelling alone.
#:
#: The word after ``execute`` is a **bare** name — no slash, no quotes —
#: so a wrapper that does name its program is still read as a path.
_UNNAMED_WRAPPER_COMPLAINT_RE = re.compile(
    r"failed to execute\s+(?:the\s+)?(?P<what>[A-Za-z][A-Za-z0-9_-]*)\s*:",
)

#: Python's own way of saying the *script* is not there.  That is the
#: plan's future, not the environment's present.
_PYTHON_CANNOT_OPEN_RE = re.compile(r"can't open file", re.IGNORECASE)

#: A command that brings an environment of its own into scope.  A
#: binary such a command provides is not evidence of a broken
#: environment — the venv it activates may be created after this.
_ACTIVATION_MARKERS = (
    "activate",
    "conda ",
    "virtualenv",
    "pipenv",
    "poetry",
    "uv run",
    "nix-shell",
    "docker run",
)


# ---------------------------------------------------------------------------
# The precondition guard
# ---------------------------------------------------------------------------

#: ``test -s/-f/-e/-d <path>`` and the bracket form.  Only these are
#: relaxed.
_GUARD_RE = re.compile(
    r"^\s*(?:test|\[)\s+-(?P<flag>[sfed])\s+(?P<path>[^\s\];|]+)"
    r"\s*(?:\])?\s*$"
)

#: ``bash -c '<script>'`` — the wrapper the executor's commands often
#: use.  The script inside it is what the guard lives in.
_SHELL_WRAPPER_RE = re.compile(
    r"^(?P<prefix>(?:ba|z|k|da)?sh\s+-c\s+)"
    r"(?P<quote>['\"])(?P<script>.*)(?P=quote)$",
    re.DOTALL,
)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def probe_enabled() -> bool:
    """Is the probe switched on?

    The switch is ``PDT_TASK_GEN_PROBE``: anything that is not a
    "falsey" word (``0``, ``false``, ``no``, ``off``, ``none``) leaves
    the probe on.  An **unset** variable means on — the probe is the
    default, and a plan that cannot run its own commands is a plan
    that cannot be executed.
    """
    raw = os.environ.get(PROBE_SWITCH_ENV)
    if raw is None:
        return True
    return raw.strip().lower() not in _FALSEY


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    """An integer from the environment, falling back to ``default``.

    A value that is not an integer, or is below ``minimum``, is
    ignored: a broken switch must not turn a 60-second timeout into
    zero (which would make every command look like a timeout) nor into
    a number large enough to hang the generation.
    """
    raw = os.environ.get(name, "")
    if raw is None or not str(raw).strip():
        return default
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    if value < minimum:
        return default
    return value


def _tail(text: str, limit: int = OUTPUT_TAIL_LIMIT) -> str:
    """The last ``limit`` characters of ``text``."""
    text = text or ""
    if len(text) <= limit:
        return text
    return text[-limit:]


def _module_root(module: str) -> str:
    """The top-level package name of a dotted module path."""
    return (module or "").split(".")[0]


def _planned_names(tasks_data: Mapping[str, Any]) -> Set[str]:
    """Every name this plan's own files could answer to.

    A path in ``files_to_modify`` contributes each of its segments:
    ``rounds/round36/model.py`` contributes ``rounds``, ``round36``,
    ``model.py`` and ``model``.  A missing module whose top-level name
    is one of these is a module **this plan** has not written yet — an
    unimplemented task, not a broken environment.
    """
    names: Set[str] = set()
    tasks = tasks_data.get("tasks") if isinstance(tasks_data, Mapping) else None
    for task in tasks or []:
        if not isinstance(task, Mapping):
            continue
        for raw in task.get("files_to_modify") or []:
            text = str(raw or "").strip().replace("\\", "/")
            if not text:
                continue
            for part in PurePosixPath(text).parts:
                if part in (".", "..", "/"):
                    continue
                part = part.strip()
                if not part:
                    continue
                names.add(part)
                stem = PurePosixPath(part).stem
                if stem and stem != part:
                    names.add(stem)
    return names


def _repo_owns(root: Path, name: str, max_depth: int = 3) -> bool:
    """Does the repository at ``root`` own a module called ``name``?

    Three shapes count, in this order:

    1. ``root/<name>.py`` — a module at the root;
    2. ``root/<name>/`` — a package at the root;
    3. ``root/<something>/<name>/`` — a package under a source
       directory (``src/pkg/``), which is the layout most projects
       use and the one a root-only check misses.

    The search is bounded (depth and directory count) because this runs
    inside a generation: a repository with a million files must not
    turn a probe into a walk.
    """
    if not name:
        return False
    try:
        if (root / f"{name}.py").exists():
            return True
        if (root / name).is_dir():
            return True
    except OSError:
        return False

    seen = 0
    for dirpath, dirnames, _filenames in os.walk(root):
        current = Path(dirpath)
        try:
            depth = len(current.relative_to(root).parts)
        except ValueError:  # pragma: no cover - defensive
            continue
        if depth >= max_depth:
            dirnames[:] = []
            continue
        dirnames[:] = [
            d for d in dirnames
            if not d.startswith(".")
            and d not in {"node_modules", "__pycache__", "venv", ".venv"}
        ]
        if name in dirnames:
            return True
        seen += len(dirnames)
        if seen > 2000:  # pragma: no cover - defensive bound
            return False
    return False


def _is_third_party(
    module: str,
    planned: Set[str],
    roots: Sequence[Path],
) -> bool:
    """Is ``module`` a name only the *environment* could have provided?

    It is third-party when its top-level name is neither a name this
    plan will create (``planned``) nor a name the repository already
    owns (any of ``roots``).  Everything else is the plan's own
    business and is never reported.
    """
    top = _module_root(module)
    if not top:
        return False
    if top in planned:
        return False
    for root in roots:
        if not root:
            continue
        try:
            if not root.is_dir():
                continue
        except OSError:  # pragma: no cover - defensive
            continue
        if _repo_owns(root, top):
            return False
    return True


def _activates_an_environment(command: str) -> bool:
    """Does the command bring an environment of its own into scope?"""
    lowered = (command or "").lower()
    return any(marker in lowered for marker in _ACTIVATION_MARKERS)


#: The extensions that make a missing file a **script** rather than a
#: binary.  A missing script is the plan's future; a missing binary is
#: the environment's present.
_SCRIPT_EXTENSIONS = {
    ".py", ".pyw", ".sh", ".bash", ".zsh", ".fish", ".js", ".mjs", ".cjs",
    ".ts", ".rb", ".pl", ".php", ".ps1", ".bat", ".cmd", ".lua", ".r", ".jl",
}

#: The extensions that make a missing file **data**: something the
#: plan's own commands read or write (``cat data/missing.csv``,
#: ``cat out/report.json``).  A missing one is the plan's future, not
#: the environment's present — the file is simply not built yet.
_DATA_EXTENSIONS = {
    ".csv", ".tsv", ".json", ".jsonl", ".ndjson", ".yaml", ".yml", ".toml",
    ".ini", ".cfg", ".conf", ".env", ".txt", ".md", ".rst", ".log", ".xml",
    ".html", ".htm", ".css", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp",
    ".pdf", ".npz", ".npy", ".pkl", ".pickle", ".parquet", ".db", ".sqlite",
    ".lock", ".bin", ".dat", ".zip", ".tar", ".gz",
}


def _is_data_or_artifact(path: str) -> bool:
    """Is this path a data file or an artifact rather than a program?"""
    name = PurePosixPath(path).name
    if not name:
        return False
    return PurePosixPath(name).suffix.lower() in _DATA_EXTENSIONS


def _is_script(path: str) -> bool:
    """Is this path a script rather than a program?"""
    name = PurePosixPath(path).name
    if not name:
        return False
    return PurePosixPath(name).suffix.lower() in _SCRIPT_EXTENSIONS


def _split_at_top_level(script: str, separators: Sequence[str]) -> List[str]:
    """Split ``script`` on any of ``separators``, ignoring quoted spans.

    Quote-awareness is load-bearing: a ``&&`` inside a string literal
    is data, and splitting there would cut a command in half.  The
    longest separator wins, so ``||`` is not cut at its first ``|``.
    """
    ordered = sorted(set(separators), key=len, reverse=True)
    parts: List[str] = []
    buffer: List[str] = []
    quote: Optional[str] = None
    escaped = False
    index = 0
    while index < len(script):
        char = script[index]
        if escaped:
            buffer.append(char)
            escaped = False
            index += 1
            continue
        if char == "\\" and quote != "'":
            buffer.append(char)
            escaped = True
            index += 1
            continue
        if quote:
            buffer.append(char)
            if char == quote:
                quote = None
            index += 1
            continue
        if char in ("'", '"'):
            quote = char
            buffer.append(char)
            index += 1
            continue
        for separator in ordered:
            if script.startswith(separator, index):
                parts.append("".join(buffer))
                buffer = []
                index += len(separator)
                break
        else:
            buffer.append(char)
            index += 1
            continue
    parts.append("".join(buffer))
    return parts


def _split_top_level(script: str, separator: str = "&&") -> List[str]:
    """Split ``script`` on ``separator``, ignoring quoted spans.

    Quote-awareness is load-bearing: a ``&&`` inside a string literal
    is data, and splitting there would cut a command in half.
    """
    return _split_at_top_level(script, (separator,))


def _split_segments(script: str) -> List[str]:
    """The command segments of ``script``.

    A segment is one command of a chain: the command itself, and each
    command after ``&&``, ``||``, ``;``, ``|`` or a newline.
    """
    return _split_at_top_level(script, ("&&", "||", ";", "|", "\n"))


#: Words that introduce the real command rather than being it.
_COMMAND_WRAPPERS = {
    "sudo", "doas", "env", "time", "nice", "nohup", "command", "exec",
    "xargs",
}

#: The shells that run a **script** they were handed (``bash -c '…'``).
#:
#: A shell in this list is not the program a command runs — it is the
#: door the *script* is read through, and the program that script asks
#: for is the one that may be missing.  So the script has to be read
#: through it, or the shell is the only program the probe ever sees —
#: and the shell is never what went missing.
_SHELL_NAMES = ("bash", "sh", "zsh", "ksh", "dash")

#: ``NAME=value`` — an environment assignment, not the command.
_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

#: ``timeout``'s own argument: the duration it waits (``5``, ``0.5``,
#: ``30s``).
_DURATION_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?[smhd]?$")

#: The options that take an argument **of their own** — a separate
#: token — per wrapper: ``xargs -I {} cat``, ``sudo -u root cat``,
#: ``env -u VAR cat``, ``timeout -s KILL 5 cat``.
#:
#: The spellings are listed **exactly**, because the three ways of
#: writing an option are three different things:
#:
#: * ``nice -n 10 pytest`` — the argument is the **next token**;
#: * ``nice -n10 pytest`` — the argument is **attached**, so the next
#:   token is the command;
#: * ``nice --adjustment=10 pytest`` — the argument is attached, too.
#:
#: A probe that cannot tell those apart eats the command and calls the
#: option's argument the program the command runs.  The missing
#: binary is then "not in command position", the probe reads it as
#: the plan's own future, and the environment's defect goes
#: unreported — a wrapper that hides a missing program, which is the
#: one thing a wrapper must not do.
#:
#: They are listed per wrapper because the same letter means different
#: things to different programs: ``-i`` is an argument to ``xargs`` and
#: a flag to ``env``, and skipping the wrong token loses the command
#: the segment actually runs.
_WRAPPER_OPTIONS_WITH_ARGUMENT = {
    "doas": {"-u", "--user"},
    "env": {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"},
    "nice": {"-n", "--adjustment"},
    "sudo": {
        "-u", "--user", "-g", "--group", "-h", "--host", "-p", "--prompt",
        "-C", "--close-from", "-T", "--command-timeout", "-R", "--chroot",
        "-D", "--chdir", "-U", "--other-user",
    },
    "time": {"-f", "--format", "-o", "--output"},
    "timeout": {"-s", "--signal", "-k", "--kill-after"},
    "xargs": {
        "-I", "--replace", "-L", "--max-lines", "-n", "--max-args",
        "-P", "--max-procs", "-E", "--eof-str", "-s", "--max-replace-arg",
        "-a", "--arg-file", "-d", "--delimiter",
    },
}


def _option_takes_the_next_token(token: str, with_argument: Set[str]) -> bool:
    """Does this option take the **next** token as its argument?

    Three spellings, three answers:

    * ``-n`` — the argument is the next token (``nice -n 10 pytest``);
    * ``-n10`` — the argument is attached, so the next token is the
      command (``nice -n10 pytest``);
    * ``--adjustment=10`` — the argument is attached, too.
    """
    if token in with_argument:
        return True
    if token.startswith("--"):
        # A long option: its argument is either attached (``--unset=FOO``)
        # or it does not take one at all.
        return False
    if len(token) > 2:
        # A cluster of short options (``-Eu``) or a short option with
        # its argument attached (``-n10``).  The argument of the last
        # letter that takes one is the next token only when the cluster
        # ends with that letter; otherwise it is attached to it.
        letters = token[1:]
        for position, letter in enumerate(letters):
            if f"-{letter}" not in with_argument:
                continue
            return position == len(letters) - 1
    return False


def _skip_duration(tokens: List[str], index: int) -> int:
    """Skip ``timeout``'s own arguments — its options and its duration.

    ``timeout`` takes two kinds of argument of its own: its options
    (``-s KILL``, ``--kill-after 1``) and the duration it waits
    (``5``, ``0.5``, ``30s``).  The signal name is neither an option
    nor a duration, so a parser that knows only those two words stops
    on it and calls it the program the command runs.
    """
    with_argument = _WRAPPER_OPTIONS_WITH_ARGUMENT["timeout"]
    while index < len(tokens):
        candidate = tokens[index]
        if candidate.startswith("-"):
            index += 1
            if _option_takes_the_next_token(candidate, with_argument):
                index += 1
            continue
        if _DURATION_RE.match(candidate):
            index += 1
            continue
        break
    return index


def _skip_options(
    tokens: List[str],
    index: int,
    with_argument: Set[str],
) -> int:
    """Skip a wrapper's own options — and the arguments they take."""
    while index < len(tokens):
        candidate = tokens[index]
        if not candidate.startswith("-"):
            break
        index += 1
        if _option_takes_the_next_token(candidate, with_argument):
            index += 1
    return index


def _program_index(tokens: Sequence[str]) -> int:
    """The index of the token that is the program of this segment.

    The program is the token :func:`_head_token` returns — the wrapper
    is unwrapped, because the program a wrapper runs is the program the
    segment runs.  ``-1`` when the segment names no program at all.
    """
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if not token:
            continue
        if _ASSIGNMENT_RE.match(token):
            continue
        lowered = token.lower()
        if lowered == "timeout":
            index = _skip_duration(tokens, index)
            continue
        if lowered in _COMMAND_WRAPPERS:
            index = _skip_options(
                tokens,
                index,
                _WRAPPER_OPTIONS_WITH_ARGUMENT.get(lowered, set()),
            )
            continue
        if token.startswith("-"):
            continue
        return index - 1
    return -1


def _head_token(segment: str) -> str:
    """The first word of a command segment — the program it runs.

    A wrapper is unwrapped, because the program a wrapper runs is the
    program the segment runs: ``timeout 5 pytest`` runs ``pytest``,
    ``xargs -0 pytest`` runs ``pytest``.  A wrapper that carries its own
    arguments (``timeout``'s duration, ``xargs``' options, ``sudo``'s
    user) must not be mistaken for the command either.
    """
    try:
        tokens = shlex.split(segment)
    except ValueError:
        tokens = segment.split()
    index = _program_index(tokens)
    if index < 0:
        return ""
    return tokens[index]


def _shell_script(tokens: Sequence[str], index: int) -> Optional[str]:
    """The script a shell at ``index`` was asked to run.

    ``bash -c 'timeout 5 ./run.sh'`` hands the shell a **script**, and
    the program the shell was asked to run is the one *inside* it.  The
    script is the token that follows the ``-c``.
    """
    if index < 0 or index >= len(tokens):
        return None
    if tokens[index].lower() not in _SHELL_NAMES:
        return None
    if index + 2 >= len(tokens) or tokens[index + 1] != "-c":
        return None
    return tokens[index + 2]


def _expand_shell_wrappers(segment: str, depth: int = 3) -> List[str]:
    """The segment, and the scripts the shell wrappers in it were given.

    A shell wrapper does not run a program of its own — it runs the
    **script** it was handed (``bash -c 'timeout 5 ./run.sh'``), and the
    program that script asks for is the one that may be missing.  So a
    caller that looks for the programs a command was asked to run has to
    look inside those scripts too: otherwise the shell is the only
    program it ever sees, and the shell is never what went missing.

    The scripts are read **through the shell**, one level at a time,
    and the depth is bounded — a shell inside a shell inside a shell is
    as deep as this goes.
    """
    pieces = [segment]
    if depth <= 0:
        return pieces
    try:
        tokens = shlex.split(segment)
    except ValueError:
        return pieces
    script = _shell_script(tokens, _program_index(tokens))
    if not script:
        return pieces
    for inner in _split_segments(script):
        pieces.extend(_expand_shell_wrappers(inner, depth - 1))
    return pieces


def _command_heads(command: str) -> Set[str]:
    """The tokens the shell was asked to execute.

    A token is in **command position** when it heads a command segment:
    the first word of the command, of a segment after ``&&``, ``||``,
    ``;`` or ``|``, and the first word after a wrapper (``sudo``,
    ``env``, ``time``).  Every other word is an *argument* — a file the
    command reads, a script it is handed — and a missing argument is
    the plan's business, not the environment's.
    """
    script = (command or "").strip()
    match = _SHELL_WRAPPER_RE.match(script)
    if match:
        script = match.group("script")
    heads: Set[str] = set()
    for segment in _split_segments(script):
        for piece in _expand_shell_wrappers(segment):
            head = _head_token(piece)
            if head:
                heads.add(head)
    return heads


def _starts_with_a_wrapper(tokens: Sequence[str]) -> bool:
    """Does this command segment begin with a wrapper?

    ``timeout`` is not in :data:`_COMMAND_WRAPPERS` — it is unwrapped
    by its own rule, which also knows its duration — so it is named
    here.
    """
    for token in tokens:
        if not token or _ASSIGNMENT_RE.match(token):
            continue
        lowered = token.lower()
        return lowered == "timeout" or lowered in _COMMAND_WRAPPERS
    return False


def _wrapper_programs(command: str) -> List[str]:
    """The programs the wrappers of this command were asked to run.

    A wrapper's complaint is about **one** program — the one it was
    handed — so the program in question is the head of the segment that
    *begins* with a wrapper.  The heads of the whole command would mix
    in the heads of the segments that have nothing to do with the
    complaint: in ``cd somewhere && timeout 5 ./run.sh`` the head of
    the first segment is ``cd``, a program of the environment, and it
    would drown the plan's own ``./run.sh``.

    A shell wrapper is read **through**: ``timeout 5 bash -c 'timeout 5
    ./run.sh'`` asks the outer wrapper for ``bash`` and the inner one
    for ``./run.sh``, and the program that may be missing is the inner
    one.  Collecting only ``bash`` would answer the complaint with the
    shell — a program that is there — and hide the plan's own script
    behind it.
    """
    script = (command or "").strip()
    match = _SHELL_WRAPPER_RE.match(script)
    if match:
        script = match.group("script")
    programs: List[str] = []
    for segment in _split_segments(script):
        for piece in _expand_shell_wrappers(segment):
            try:
                tokens = shlex.split(piece)
            except ValueError:
                tokens = piece.split()
            if not _starts_with_a_wrapper(tokens):
                continue
            program = _head_token(piece)
            if program:
                programs.append(program)
    return programs


def _is_environment_executable(
    path: str,
    command: str,
    planned: Set[str],
) -> bool:
    """Could this missing path be a program the environment should have?

    A missing path is the **environment's** only when all of these
    hold:

    1. it is not a data file or artifact (``.csv``, ``.json``, …) —
       something the plan's own commands read or write;
    2. it is not a script (``.py``, ``.sh``, …) — a missing script is
       the plan's future;
    3. it is not a path this plan will create (``files_to_modify``);
    4. it is in **command position** — the shell was asked to execute
       it, not to hand it to another program (``cat data/x.csv`` and
       ``bash scripts/run`` name a file, not a program);
    5. it is an **absolute** path or a bare name — a relative path with
       a directory of its own (``./scripts/run``) is a file of the
       repository's, and the repository is the plan's.
    """
    if not path:
        return False
    if _is_data_or_artifact(path) or _is_script(path):
        return False
    name = PurePosixPath(path).name
    stem = PurePosixPath(name).stem
    if name in planned or (stem and stem in planned):
        return False
    heads = _command_heads(command)
    if heads and path not in heads:
        return False
    if not path.startswith("/") and "/" in path:
        return False
    return True


def _relax_guards(script: str, cwd: Path) -> Optional[str]:
    """Replace a precondition on a path that is not there with ``true``.

    Returns the relaxed script, or ``None`` when there was nothing to
    relax (no guard, or every guard is already satisfied).
    """
    segments = _split_top_level(script, "&&")
    changed = False
    relaxed: List[str] = []
    for segment in segments:
        match = _GUARD_RE.match(segment)
        if match:
            raw_path = match.group("path").strip("'\"")
            candidate = Path(raw_path)
            if not candidate.is_absolute():
                candidate = cwd / candidate
            if not candidate.exists():
                relaxed.append("true")
                changed = True
                continue
        relaxed.append(segment)
    if not changed:
        return None
    return " && ".join(relaxed)


def _relaxed_command(command: str, cwd: Path) -> Optional[str]:
    """The command with its unsatisfied preconditions relaxed.

    The wrapper (``bash -c '…'``) is preserved: the script inside it is
    relaxed and the wrapper is rebuilt around it, because the guard
    lives inside the script.
    """
    match = _SHELL_WRAPPER_RE.match((command or "").strip())
    if match:
        relaxed_script = _relax_guards(match.group("script"), cwd)
        if relaxed_script is None:
            return None
        quote = match.group("quote")
        return f"{match.group('prefix')}{quote}{relaxed_script}{quote}"
    return _relax_guards(command or "", cwd)


# ---------------------------------------------------------------------------
# The judgement
# ---------------------------------------------------------------------------


def _is_test_output_line(line: str) -> bool:
    """Is this line the test's own text rather than a runtime error?"""
    return bool(_TEST_OUTPUT_RE.match(line))


def _is_shell_error_line(line: str) -> bool:
    """Is this line a shell's own complaint?

    A shell prefixes its errors with its name (``sh:``, ``bash:``,
    ``/bin/sh:``).  A program prefixes its own (``cat:``), a test
    framework prefixes its (``E``), and Python prefixes its
    (``AssertionError:``) — only the first group is the shell.
    """
    match = _SHELL_PREFIX_RE.match(line.strip())
    if not match:
        return False
    prog = PurePosixPath(match.group("prog")).name.lower()
    return prog in _SHELL_NAMES


def _has_pytest_markers(text: str) -> bool:
    """Does this output carry the marks of a test run?

    A test run that failed is the *task*, not the environment: the
    runner itself started, so the environment the command needed is
    there.  Whatever such an output says — an assertion message, a
    captured subprocess's complaint — is the test's own text, and a
    phrase in it must not be read as an environment signature.
    """
    return bool(_PYTEST_MARKER_RE.search(text or ""))


def _e_gutter_width(line: str) -> int:
    """How wide is the gutter pytest wrote this line in?

    The width of the ``E`` gutter — the spaces between the letter and
    the text — is what tells an exception from the continuation of the
    message it carries, but only *relative* to the other lines of the
    same block: the gutter is three spaces wide under ``--tb=short``
    and as wide as the quoted source is indented under the default
    traceback.
    """
    body = line[1:].lstrip()
    return len(line) - len(body) - 1


def _pytest_exception_lines(lines: Sequence[str]) -> Set[int]:
    """The lines pytest wrote an **exception** on.

    pytest writes the exception of a failure on a line of its own, in
    the ``E`` gutter, and indents the continuation of a multi-line
    assertion message one level **deeper** than that line.  The gutter
    is not a fixed width — three spaces under ``--tb=short``, as wide
    as the quoted source is indented under the default traceback — so
    the exception is found by its place in the block: it is the
    **shallowest** line of the block it belongs to, and the message's
    continuation is deeper.

    The blocks are the runs of ``E`` lines pytest writes for one
    failure: the exception, the continuation of its message, the
    assertion's own detail (``E       assert False``).

    A line that is **not** pytest's rendering is not the interpreter's
    traceback either, inside a test run: it is the test's own captured
    output — the complaint of a subprocess the test ran, say.  A
    failing test that runs ``python -m <missing>`` and asserts on the
    result is the *task*, not the environment, and the captured
    ``<python>: No module named <x>`` must not be read as the
    environment's complaint.

    One more section writes an exception on a line of its own: the
    collection error, which pytest writes without the ``E`` in front
    of it (``ModuleNotFoundError: No module named 'x'``).  Nowhere
    else in a test run's output does one stand on its own.
    """
    blocks: List[List[int]] = []
    block: List[int] = []
    for index, line in enumerate(lines):
        if _PYTEST_E_LINE_RE.match(line):
            block.append(index)
        elif block:
            blocks.append(block)
            block = []
    if block:
        blocks.append(block)

    exception_lines: Set[int] = set()
    for block in blocks:
        shallowest = min(_e_gutter_width(lines[i]) for i in block)
        exception_lines.update(
            i for i in block if _e_gutter_width(lines[i]) == shallowest
        )

    if any(_COLLECTION_ERROR_RE.search(line) for line in lines):
        exception_lines.update(
            index
            for index, line in enumerate(lines)
            if _EXCEPTION_LINE_RE.match(line)
        )
    return exception_lines


def _text_signature(
    text: str,
    *,
    command: str,
    planned: Set[str],
    roots: Sequence[Path],
) -> Tuple[Optional[Dict[str, str]], bool]:
    """The environment signature this text carries.

    Returns ``(signature, explains_exit)``:

    * ``signature`` is the finding, or ``None``;
    * ``explains_exit`` is ``True`` when the output **named** the thing
      the shell could not find and that thing belongs to the plan — a
      script it has not written, a data file it has not produced.  An
      exit code the output already explains is the plan's business, not
      the environment's.
    """
    lines = (text or "").splitlines()
    pytest_output = _has_pytest_markers(text)
    #: The lines pytest wrote an exception on — the only lines of a
    #: test run's output that may be read as the environment's
    #: complaint.
    exception_lines = (
        _pytest_exception_lines(lines) if pytest_output else set()
    )

    # 1. A module the interpreter could not find.  The line is the
    #    interpreter's own, not a phrase the test happens to print.
    for index, line in enumerate(lines):
        match = _MISSING_MODULE_LINE_RE.match(line)
        if not match:
            continue
        if match.group("interpreter") is not None:
            # The interpreter's own line (``/usr/bin/python3: No module
            # named 'x'``) — the shape ``-m`` fails in.  An exception
            # that merely *quotes* the phrase is the test's text.
            if not _INTERPRETER_PREFIX_RE.match(match.group("interpreter")):
                continue
        if pytest_output and index not in exception_lines:
            # A continuation of a multi-line assertion message.
            continue
        module = match.group("module")
        if not _is_third_party(module, planned, roots):
            # The plan owns it: an unimplemented task, not an environment.
            continue
        return ({
            "signature": "module_not_found",
            "detail": f"No module named '{module}'",
            "module": module,
        }, False)

    # 2. A name the environment's module does not carry.
    for index, line in enumerate(lines):
        match = _CANNOT_IMPORT_LINE_RE.match(line)
        if match:
            if pytest_output and index not in exception_lines:
                continue
            module = match.group("module")
            if _is_third_party(module, planned, roots):
                return ({
                    "signature": "import_name_missing",
                    "detail": (
                        f"cannot import name '{match.group('name')}' from "
                        f"'{module}'"
                    ),
                    "module": module,
                }, False)

    # 3. A binary that is not installed.  The shell's own complaint,
    #    on a line that is not a test's own text.
    if not pytest_output:
        for line in lines:
            if not _is_shell_error_line(line) or _is_test_output_line(line):
                continue
            if not any(
                pattern.search(line) for pattern in _COMMAND_NOT_FOUND_RES
            ):
                continue
            binary = ""
            for pattern in _SHELL_NOT_FOUND_RES:
                named = pattern.search(line)
                if named:
                    binary = named.group("binary")
                    break
            if binary and not _is_environment_executable(
                binary, command, planned,
            ):
                # The shell named something of the plan's own: its future,
                # not the environment's present.
                return (None, True)
            return ({
                "signature": "command_not_found",
                "detail": (
                    f"the shell cannot find '{binary}'"
                    if binary else "the shell reports 'command not found'"
                ),
                "binary": binary,
            }, False)

    # 4. A file that is there and cannot be run.  The shape is the
    #    operating system's: a program complaining about a path.
    if not pytest_output:
        for line in lines:
            if _is_test_output_line(line):
                continue
            match = _OS_ERROR_RE.match(line)
            if match:
                return ({
                    "signature": "not_executable",
                    "detail": match.group("phrase"),
                }, False)

    # 5. An interpreter or binary that is not there.  A data file, a
    #    script or a path the plan owns is not the environment's.
    if not _PYTHON_CANNOT_OPEN_RE.search(text):
        # A wrapper that could not run its program **without naming
        # it** — uutils coreutils' ``timeout`` writes ``failed to
        # execute process: No such file or directory``.  The word
        # before the colon is the wrapper's own vocabulary, not a
        # path: it must never be read as one, and it must never take
        # the exit code away from the environment.
        #
        # A test run's own text is never read as the environment's
        # complaint, so the rule does not apply to one.
        complaint = (
            None
            if pytest_output
            else _UNNAMED_WRAPPER_COMPLAINT_RE.search(text)
        )
        explained_by_the_plan = False
        if complaint:
            programs = _wrapper_programs(command)
            if programs and any(
                not _is_environment_executable(
                    program, command, planned,
                )
                for program in programs
            ):
                # The complaint names nothing, so it does not say **which**
                # wrapper's program went missing.  When one of the
                # programs a wrapper was asked to run is the plan's own,
                # that one is a possible answer — and the gate refuses
                # only what is *clearly* the environment's.  So the
                # missing program may be the plan's own script, and the
                # exit code is the plan's business.
                #
                # This is the ambiguous case, and it is read fail-open:
                # a command that chains two wrapped commands
                # (``timeout 5 python3 -c '…' && timeout 5
                # ./scripts/run.sh``) must not be refused because the
                # *other* wrapper runs a program of the environment.
                # Only when **every** program a wrapper was asked to run
                # is a program of the environment does the exit code
                # say the environment could not run the command.
                explained_by_the_plan = True
        for match in _NO_SUCH_FILE_RE.finditer(text):
            if complaint is not None and (
                complaint.start() <= match.start("path")
                and match.end("path") <= complaint.end()
            ):
                # The wrapper's own word — the thing it could not
                # execute, unnamed.  It is not a path.
                continue
            # A wrapper quotes the name it could not run (``timeout:
            # failed to run command 'pytest': No such file or
            # directory``), and the quotes are not part of the name.
            path = match.group("path").strip("'\"‘’“”")
            if "/" not in path:
                # A bare name: either the shell's own "not found" (case
                # 3 answered it) or a wrapper's complaint about the
                # command it was asked to run.  When the name is in
                # **command position** it is a program the environment
                # does not carry, and the exit code says exactly that;
                # only the plan's own file may take the exit code away.
                if _is_environment_executable(path, command, planned):
                    continue
                explained_by_the_plan = True
                continue
            if not _is_environment_executable(path, command, planned):
                explained_by_the_plan = True
                continue
            return ({
                "signature": "executable_not_found",
                "detail": f"{path}: No such file or directory",
                "path": path,
            }, False)
        if explained_by_the_plan:
            # What the shell could not find — or the program a wrapper
            # was asked to run — belongs to the plan: the non-zero exit
            # is the plan's own business, not the environment's.
            return (None, True)

    return (None, False)


def _classify(
    output: str,
    exit_code: Optional[int],
    *,
    command: str,
    planned: Set[str],
    roots: Sequence[Path],
) -> Optional[Dict[str, str]]:
    """The environment signature this output carries, or ``None``.

    ``None`` means "this failure says nothing about the environment" —
    which is the answer for an unimplemented task, and the answer the
    gate needs in order not to kill a valid plan.

    A command that **succeeded** carries no signature at all: it ran,
    so whatever its output says, it says nothing about the environment.
    """
    if exit_code == 0:
        # The command ran.  A successful command's output is its own
        # business — a test that prints "Permission denied" is a test,
        # not an environment defect.
        return None

    signature, explains_exit = _text_signature(
        output, command=command, planned=planned, roots=roots,
    )
    if signature is not None:
        return signature
    if explains_exit:
        return None

    # The shell's exit code for "I could not run that", when the output
    # did not name the missing binary.
    if exit_code == 127:
        return {
            "signature": "exit_127",
            "detail": "the shell exited 127 (command not found / not executable)",
        }
    if exit_code == 126:
        return {
            "signature": "not_executable",
            "detail": "the shell exited 126 (found, but not executable)",
        }

    return None


# ---------------------------------------------------------------------------
# Side effects
# ---------------------------------------------------------------------------


def _git_status(cwd: Path) -> Optional[Set[str]]:
    """The working tree's status as a set of ``path -> state`` lines.

    ``None`` when the directory is not a git checkout, or when git
    could not answer — there is no baseline to diff against in either
    case, and a probe must not invent one.
    """
    try:
        completed = subprocess.run(  # nosec B603 - fixed argv, no shell
            ["git", "-C", str(cwd), "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return {
        line.strip() for line in (completed.stdout or "").splitlines()
        if line.strip()
    }


def _side_effects(before: Optional[Set[str]], after: Optional[Set[str]]) -> List[str]:
    """What the probe changed, relative to the snapshot taken before it.

    Only *new* lines count.  A path that was already dirty before the
    probe ran is not the probe's doing, and reporting it as such would
    point the operator at the wrong thing.
    """
    if before is None or after is None:
        return []
    return sorted(after - before)


# ---------------------------------------------------------------------------
# The probe
# ---------------------------------------------------------------------------


def _within_any(path: Path, roots: Sequence[str]) -> bool:
    """Is ``path`` inside one of ``roots``?"""
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError):  # pragma: no cover - defensive
        return False
    for root in roots:
        try:
            candidate = Path(root).resolve()
        except (OSError, RuntimeError):  # pragma: no cover - defensive
            continue
        if resolved == candidate or candidate in resolved.parents:
            return True
    return False


def _resolve_cwd(
    task: Mapping[str, Any],
    repo_root: Optional[Path],
    extra_project_dirs: Sequence[str] = (),
    authoritative_dirs: Sequence[str] = (),
) -> Tuple[Optional[Path], str]:
    """Where this task's command would run, and why not if it cannot.

    The task's own ``project_dir`` is the answer — it is the directory
    the executor will run the command in.  Two corrections apply to
    that answer, because the executor runs the command **after** the
    workspace gate has bound the task to a workspace:

    * when the plan declared a workspace and the task's own directory
      is not inside one of them, the workspace gate will move the task
      to the declared workspace — so the probe runs there, which is
      where the executor will run it;
    * the fallbacks are for a task that declares no directory at all:
      the import lane's checkout (the fast lane tells the model not to
      name a directory and stamps the request's own on the list
      afterwards), and the generator's ``repo_root``.
    """
    declared = str(task.get("project_dir") or "").strip()
    if declared:
        path = Path(declared)
        if authoritative_dirs and not _within_any(path, authoritative_dirs):
            return Path(authoritative_dirs[0]), ""
        return path, ""
    for extra in extra_project_dirs:
        text = str(extra or "").strip()
        if text:
            return Path(text), ""
    if authoritative_dirs:
        return Path(authoritative_dirs[0]), ""
    if repo_root is not None:
        return Path(repo_root), ""
    return None, "no project_dir declared"


def probe_task_commands(
    tasks_data: Mapping[str, Any],
    *,
    plan_dir: Optional[Path] = None,
    repo_root: Optional[Path] = None,
    extra_project_dirs: Sequence[str] = (),
    authoritative_dirs: Sequence[str] = (),
    timeout: Optional[int] = None,
    budget: Optional[int] = None,
) -> Dict[str, Any]:
    """Probe every task's test command in the executor's environment.

    Args:
        tasks_data: the generated task list (``{"tasks": [...]}``).
        plan_dir: the plan's own directory.  A command is never run
            there — the plan's documents live there.
        repo_root: the fallback working directory for a task that
            declares no ``project_dir``.
        extra_project_dirs: further fallbacks, in order, for a task
            that declares none (the fast lane's checkout).
        authoritative_dirs: the workspaces the plan declared.  A task
            outside them is moved into one by the workspace gate
            before the executor runs it, so the probe follows the task
            there instead of probing a directory it will not run in.
        timeout: seconds for one command.  Defaults to
            ``PDT_TASK_GEN_PROBE_TIMEOUT`` (60).
        budget: seconds for the whole probe.  Defaults to
            ``PDT_TASK_GEN_PROBE_BUDGET`` (180).

    Returns:
        A report::

            {
              "enabled": bool,
              "failures": [{"task_id", "command", "matched_signature",
                            "detail", "output_tail", "cwd", "exit_code"}],
              "warnings": [{"command", "detail"}],
              "skipped":  [{"task_id", "command", "detail"}],
              "side_effects": [{"cwd", "paths": [...]}],
              "probed": int,
            }

        ``failures`` is empty unless a command carried an environment
        signature.  A non-zero exit on its own never produces one.
    """
    report: Dict[str, Any] = {
        "enabled": probe_enabled(),
        "failures": [],
        "warnings": [],
        "skipped": [],
        "side_effects": [],
        "probed": 0,
    }
    if not report["enabled"]:
        return report

    per_command_timeout = (
        timeout if timeout is not None
        else _env_int(PROBE_TIMEOUT_ENV, DEFAULT_PROBE_TIMEOUT_S)
    )
    total_budget = (
        budget if budget is not None
        else _env_int(PROBE_BUDGET_ENV, DEFAULT_PROBE_BUDGET_S)
    )

    tasks = tasks_data.get("tasks") if isinstance(tasks_data, Mapping) else None
    if not isinstance(tasks, list) or not tasks:
        return report

    planned = _planned_names(tasks_data)
    started = time.monotonic()
    plan_root = Path(plan_dir).resolve() if plan_dir else None

    # One execution per (directory, command): two tasks that share a
    # command share its verdict, and the command is run once.
    verdicts: Dict[Tuple[str, str], Optional[Dict[str, Any]]] = {}
    snapshots: Dict[str, Optional[Set[str]]] = {}

    for task in tasks:
        if not isinstance(task, Mapping):
            continue
        task_id = str(task.get("id", "<no-id>"))
        for command in commands_of(task):
            cwd, why = _resolve_cwd(
                task, repo_root, extra_project_dirs, authoritative_dirs,
            )
            if cwd is None:
                report["skipped"].append({
                    "task_id": task_id,
                    "command": command,
                    "detail": why,
                })
                continue

            try:
                resolved = cwd.resolve()
            except (OSError, RuntimeError):  # pragma: no cover - defensive
                report["skipped"].append({
                    "task_id": task_id,
                    "command": command,
                    "detail": f"project_dir {cwd} could not be resolved",
                })
                continue

            if plan_root is not None and (
                resolved == plan_root or plan_root in resolved.parents
            ):
                report["skipped"].append({
                    "task_id": task_id,
                    "command": command,
                    "detail": (
                        "the plan's own directory is not a workspace; the "
                        "command was not run there"
                    ),
                })
                continue

            usable, unusable_reason = probe_scope_is_usable(resolved)
            if not usable:
                report["skipped"].append({
                    "task_id": task_id,
                    "command": command,
                    "detail": f"refusing to execute: {unusable_reason}",
                })
                continue

            key = (str(resolved), command)
            if key not in verdicts:
                verdicts[key] = _probe_one(
                    command,
                    resolved,
                    planned=planned,
                    roots=[resolved] + ([Path(repo_root)] if repo_root else []),
                    timeout=per_command_timeout,
                    started=started,
                    budget=total_budget,
                    report=report,
                    snapshots=snapshots,
                )
            verdict = verdicts[key]
            if verdict and verdict.get("failure"):
                report["failures"].append({
                    "task_id": task_id,
                    "command": command,
                    "matched_signature": verdict["failure"]["signature"],
                    "detail": verdict["failure"].get("detail", ""),
                    "output_tail": verdict.get("output_tail", ""),
                    "cwd": str(resolved),
                    "exit_code": verdict.get("exit_code"),
                })

    # What the probe changed, per directory it probed.
    for cwd_text, before in snapshots.items():
        after = _git_status(Path(cwd_text))
        changed = _side_effects(before, after)
        if changed:
            report["side_effects"].append({
                "cwd": cwd_text,
                "paths": changed,
            })

    return report


def _note_a_signature_in_a_success(
    report: Dict[str, Any],
    command: str,
    output: str,
    *,
    planned: Set[str],
    roots: Sequence[Path],
) -> None:
    """Record a signature in a **successful** command's output.

    A command that exits 0 ran, so its output is not an environment
    failure — but a pipeline (``pytest … | tee log``) hides a failed
    part behind a successful exit.  The finding is recorded as a
    warning and is never held against the plan.
    """
    signature, _explains_exit = _text_signature(
        output, command=command, planned=planned, roots=roots,
    )
    if signature is None:
        return
    report["warnings"].append({
        "command": command,
        "detail": (
            f"{signature['signature']}: {signature.get('detail', '')} — the "
            f"command exited 0, so this is not held against the plan"
        ),
    })


def _probe_one(
    command: str,
    cwd: Path,
    *,
    planned: Set[str],
    roots: Sequence[Path],
    timeout: int,
    started: float,
    budget: int,
    report: Dict[str, Any],
    snapshots: Dict[str, Optional[Set[str]]],
) -> Dict[str, Any]:
    """Run one command (twice, if a guard stood in the way) and judge it.

    Returns a verdict dict: ``{"failure": <signature>|None, ...}``.
    """
    elapsed = time.monotonic() - started
    if elapsed >= budget:
        report["warnings"].append({
            "command": command,
            "detail": (
                f"probe budget of {budget}s exhausted; this command was "
                f"not probed"
            ),
        })
        return {"failure": None}

    remaining = max(1, int(budget - elapsed))
    per_run = min(timeout, remaining)

    if str(cwd) not in snapshots:
        snapshots[str(cwd)] = _git_status(cwd)

    try:
        completed = run_bounded(
            command,
            cwd=str(cwd),
            timeout=per_run,
            env=dict(os.environ),
        )
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout if isinstance(exc.stdout, str) else ""
        stderr = exc.stderr if isinstance(exc.stderr, str) else ""
        report["warnings"].append({
            "command": command,
            "detail": (
                f"still running after {per_run}s — the probe's budget ran "
                f"out, which says nothing about the environment"
            ),
        })
        return {
            "failure": None,
            "output_tail": _tail(f"{stdout}\n{stderr}"),
            "exit_code": None,
        }
    except OSError as exc:
        report["warnings"].append({
            "command": command,
            "detail": f"could not start: {exc}",
        })
        return {"failure": None, "exit_code": None}

    report["probed"] += 1
    output = f"{completed.stdout or ''}\n{completed.stderr or ''}"
    if completed.returncode == 0:
        # A command that succeeded cannot be an environment failure.
        _note_a_signature_in_a_success(
            report, command, output, planned=planned, roots=roots,
        )
    verdict = _classify(
        output,
        completed.returncode,
        command=command,
        planned=planned,
        roots=roots,
    )

    if verdict is not None:
        # A command that brings an environment of its own into scope can
        # be missing a binary that the environment provides — the venv
        # it activates may be created after this.  Such a finding is a
        # warning, not a rejection.  A missing *module* is not
        # downgraded: the interpreter that reported it is the one the
        # command ran.
        if verdict["signature"] in {
            "command_not_found", "executable_not_found", "exit_127",
            "not_executable",
        } and _activates_an_environment(command):
            report["warnings"].append({
                "command": command,
                "detail": (
                    f"{verdict['signature']}: {verdict.get('detail', '')} — "
                    f"the command activates an environment of its own, so "
                    f"this is not held against the plan"
                ),
            })
            return {
                "failure": None,
                "output_tail": _tail(output),
                "exit_code": completed.returncode,
            }
        return {
            "failure": verdict,
            "output_tail": _tail(output),
            "exit_code": completed.returncode,
        }

    # The command failed without an environment signature.  If it
    # stopped at a precondition on a path that does not exist yet, the
    # part that would have shown the environment defect never ran — so
    # the probe runs it once more with that precondition relaxed.
    if completed.returncode != 0:
        relaxed = _relaxed_command(command, cwd)
        if relaxed and relaxed != command:
            elapsed = time.monotonic() - started
            if elapsed < budget:
                try:
                    second = run_bounded(
                        relaxed,
                        cwd=str(cwd),
                        timeout=min(timeout, max(1, int(budget - elapsed))),
                        env=dict(os.environ),
                    )
                except subprocess.TimeoutExpired:
                    report["warnings"].append({
                        "command": command,
                        "detail": (
                            "the relaxed second run timed out — the probe's "
                            "budget ran out"
                        ),
                    })
                    return {
                        "failure": None,
                        "output_tail": _tail(output),
                        "exit_code": completed.returncode,
                    }
                except OSError as exc:  # pragma: no cover - defensive
                    report["warnings"].append({
                        "command": command,
                        "detail": f"the relaxed second run could not start: {exc}",
                    })
                    return {
                        "failure": None,
                        "output_tail": _tail(output),
                        "exit_code": completed.returncode,
                    }

                report["probed"] += 1
                second_output = f"{second.stdout or ''}\n{second.stderr or ''}"
                if second.returncode == 0:
                    _note_a_signature_in_a_success(
                        report, command, second_output,
                        planned=planned, roots=roots,
                    )
                second_verdict = _classify(
                    second_output,
                    second.returncode,
                    command=command,
                    planned=planned,
                    roots=roots,
                )
                if second_verdict is not None:
                    if second_verdict["signature"] in {
                        "command_not_found", "executable_not_found",
                        "exit_127", "not_executable",
                    } and _activates_an_environment(command):
                        report["warnings"].append({
                            "command": command,
                            "detail": (
                                f"{second_verdict['signature']}: "
                                f"{second_verdict.get('detail', '')} — the "
                                f"command activates an environment of its "
                                f"own, so this is not held against the plan"
                            ),
                        })
                    else:
                        return {
                            "failure": second_verdict,
                            "output_tail": _tail(second_output),
                            "exit_code": second.returncode,
                        }

    return {
        "failure": None,
        "output_tail": _tail(output),
        "exit_code": completed.returncode,
    }
