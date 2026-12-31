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
   script the plan has yet to write.  A missing ``.py``/``.sh`` file is
   an artifact, not an environment.
5. ``not_executable`` — ``Permission denied``, ``Operation not
   permitted``, ``cannot execute``, ``Exec format error``.  The file is
   there and cannot be run.
6. ``exit_127`` — the shell's exit code for "I could not run that",
   when the output did not name the missing binary.

What is deliberately NOT reported
--------------------------------
* **A plain non-zero exit.**  The unimplemented-feature case.  This is
  the common case at generation time and it is never a failure.
* **A timeout.**  The probe's budget ran out; the command's verdict is
  unknown.  Recorded as a warning.
* **A missing script the plan has not written yet.**  ``bash: harness/
  run_round.sh: No such file or directory`` is the plan's own future,
  not the environment's.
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
_MISSING_MODULE_RE = re.compile(
    r"No module named ['\"]?(?P<module>[A-Za-z_][A-Za-z0-9_.]*)['\"]?"
)

#: ``cannot import name 'y' from 'x'`` — the base module is there, the
#: name is not.
_CANNOT_IMPORT_RE = re.compile(
    r"cannot import name ['\"]?(?P<name>[A-Za-z_][A-Za-z0-9_.]*)['\"]?"
    r" from ['\"]?(?P<module>[A-Za-z_][A-Za-z0-9_.]*)['\"]?",
    re.IGNORECASE,
)

#: The shell's way of saying the binary is not installed.
_COMMAND_NOT_FOUND_RE = re.compile(r"command not found", re.IGNORECASE)

#: ``dash``'s way of saying the same thing (``sh: 1: foo: not found``).
_SHELL_NOT_FOUND_RE = re.compile(
    r"(?:^|[\s:;])(?P<binary>[A-Za-z0-9_][A-Za-z0-9_./+-]*): not found\b"
)

#: The file is there and cannot be run.
_NOT_EXECUTABLE_RES = (
    re.compile(r"Permission denied", re.IGNORECASE),
    re.compile(r"Operation not permitted", re.IGNORECASE),
    re.compile(r"cannot execute(?: binary file)?", re.IGNORECASE),
    re.compile(r"Exec format error", re.IGNORECASE),
    re.compile(r"is not executable", re.IGNORECASE),
)

#: ``<path>: No such file or directory``.
_NO_SUCH_FILE_RE = re.compile(
    r"(?P<path>[^\s:]+): No such file or directory"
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

#: ``test -s <path>`` and its bracket form.  Only these are relaxed.
_GUARD_RE = re.compile(
    r"^\s*(?:test|\[)\s+-(?P<flag>[sfe])\s+(?P<path>[^\s\];|]+)"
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


def _looks_like_a_binary(path: str) -> bool:
    """Is ``path`` an interpreter or a binary rather than a script?

    A script has a known script extension (``run.sh``, ``model.py``): a
    missing one is the plan's future.  An interpreter or a tool does
    not (``python3``, ``python3.11``, ``/opt/venv/bin/pytest``): a
    missing one is the environment's present.
    """
    if not path:
        return False
    name = PurePosixPath(path).name
    if not name:
        return False
    return PurePosixPath(name).suffix.lower() not in _SCRIPT_EXTENSIONS


def _split_top_level(script: str, separator: str = "&&") -> List[str]:
    """Split ``script`` on ``separator``, ignoring quoted spans.

    Quote-awareness is load-bearing: a ``&&`` inside a string literal
    is data, and splitting there would cut a command in half.
    """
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
        if script.startswith(separator, index):
            parts.append("".join(buffer))
            buffer = []
            index += len(separator)
            continue
        buffer.append(char)
        index += 1
    parts.append("".join(buffer))
    return parts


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
    """
    text = output or ""

    # 1. A module the interpreter could not find.
    match = _MISSING_MODULE_RE.search(text)
    if match:
        module = match.group("module")
        if _is_third_party(module, planned, roots):
            return {
                "signature": "module_not_found",
                "detail": f"No module named '{module}'",
                "module": module,
            }
        # The plan owns it: an unimplemented task, not an environment.

    # 2. A name the environment's module does not carry.
    match = _CANNOT_IMPORT_RE.search(text)
    if match:
        module = match.group("module")
        if _is_third_party(module, planned, roots):
            return {
                "signature": "import_name_missing",
                "detail": (
                    f"cannot import name '{match.group('name')}' from "
                    f"'{module}'"
                ),
                "module": module,
            }

    # 3. A binary that is not installed.
    if _COMMAND_NOT_FOUND_RE.search(text):
        binary = ""
        sh_match = _SHELL_NOT_FOUND_RE.search(text)
        if sh_match:
            binary = sh_match.group("binary")
        return {
            "signature": "command_not_found",
            "detail": (
                f"the shell cannot find '{binary}'"
                if binary else "the shell reports 'command not found'"
            ),
            "binary": binary,
        }

    # 4. A file that is there and cannot be run.
    for pattern in _NOT_EXECUTABLE_RES:
        if pattern.search(text):
            return {
                "signature": "not_executable",
                "detail": pattern.pattern,
            }

    # 5. An interpreter or binary that is not there.  A script that is
    #    not there is the plan's future, so it is not reported.
    if not _PYTHON_CANNOT_OPEN_RE.search(text):
        for match in _NO_SUCH_FILE_RE.finditer(text):
            path = match.group("path")
            if not _looks_like_a_binary(path):
                continue
            if "/" not in path:
                # A bare name is the shell's "not found", which case 3
                # already answered.
                continue
            return {
                "signature": "executable_not_found",
                "detail": f"{path}: No such file or directory",
                "path": path,
            }

    # 6. The shell's exit code for "I could not run that".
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
