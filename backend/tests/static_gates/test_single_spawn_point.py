"""One place starts a harness process, and only that place.

Why this gate exists
--------------------
A harness process used to be started from more than one place, and
each copy was slightly different: one built the argv before it knew
which backend it was driving, another read the child's whole stream
into memory before it looked at it, another merged the environment
*after* the sandbox wrapper had already read it.  None of those
differences was visible, because the code that had them was a long
function that also resolved providers and wrote settings files.

The harness layer now has one spawn point:
:mod:`harness.runner`.  It decides the sandbox, merges the
environment, spawns, reads the stream line by line and reaps the
child — in that order, once.

That is a promise about the *shape* of the code, and a promise about
shape needs a gate.  The failure this prevents is not a crash: it is
the slow, invisible return of a second spawn point, one commit at a
time, until the order of the four steps is decided in two places and
the two places disagree.

Two rules, and they are not the same rule
-----------------------------------------

**The harness layer has exactly one spawn point.**  Every module under
``backend/harness/`` other than ``runner.py`` — the contract, the
registry, the two adapters — may not start a process at all.  There is
no allowlist for this rule and there cannot be one: an adapter that
spawns is the defect, not a legacy site.  (The runner itself is the
designated spawn point and is exempt.)

**The rest of the backend keeps its legacy spawn sites, but names
them.**  Thirty-odd modules outside the harness layer start processes
of their own — ``git``, the OS keychain, the service manager's own
children, the ``pytest --collect-only`` that enumerates the tests to
split.  Those are not harness spawns and this gate does not forbid
them; it requires each of them to be *named*, with a reason, in
:data:`ALLOWED_SPAWN_SITES`.  A new module that starts a process is
therefore a red gate until somebody writes down why it has to.

The allowlist is per *(file, API)* and not per file, and that is
deliberate.  ``backend/coding_tool.py`` is allowed to call
``subprocess.run`` — it runs the two legacy CLIs that are not
harnesses — and it is **not** allowed to call ``subprocess.Popen``.
That single omission is the task-18 outcome written down: the harness
spawn used to be a ``Popen`` in that module, and a file-level
allowlist would have let it back in.

The runner may not know which adapter it drives
-----------------------------------------------
``runner.py`` is handed an adapter and an invocation.  It reads the
adapter's ``parse_stream`` and ``classify_exit`` when they are there
and does without them when they are not.  What it may not do is ask
what the adapter *is*: an ``isinstance`` check against
``ClaudeHarness`` or ``McodeHarness`` is a backend branch in the one
module that is supposed to be backend-blind, and it is the branch
that grows a new backend's special case.  The registry is where the
backend is chosen; the runner is where it is *run*.

Why AST rather than a grep
--------------------------
``subprocess.Popen`` appears in annotations
(``proc: subprocess.Popen``), in prose, and in strings, and none of
those start a process.  A gate that flagged them would be flagging
the runner's own type hints — the very module this gate exists to
protect.  This one looks at *calls*: the node that actually starts a
process.

Why the gate looks through an alias
-----------------------------------
``subprocess.Popen`` is not always written where it is called.  Two
modules capture it in a name first — ``_REAL_POPEN = subprocess.Popen``
— and then call it through that name, because a test has to be able to
install a stand-in for ``subprocess.Popen`` and have the stand-in own
the spawn.  A gate that only understood ``subprocess.Popen(...)`` saw
nothing there: the registration it had made for the file went stale,
and the file was free to grow a spawn that nobody was looking at.

So the gate resolves the capture — at module level and inside a
function, and through a class that inherits it — and reports the call
by the API it really is.  A file's registration is therefore keyed by
what it calls, not by the spelling it happens to use that day.

Why a *gate* and not just the fix
---------------------------------
The fix was four steps in one module, and it reads well.  What it does
not do is stop the next commit from adding a fifth step somewhere
else, and the next commit is written by somebody who has not read
this module's docstring.  A gate is the part that keeps the fix.
"""

from __future__ import annotations

import ast
from pathlib import Path

#: The backend directory, derived from this file's location rather than
#: from the process working directory (CI runs the suite with
#: ``working-directory: backend``).
BACKEND_DIR = Path(__file__).resolve().parents[2]

#: The harness layer, relative to :data:`BACKEND_DIR`.
HARNESS_DIR = Path("harness")

#: The one module in the harness layer that may start a process.
SPAWN_POINT = Path("harness/runner.py")

#: The adapter classes the runner may not ask about.
ADAPTER_CLASSES: frozenset[str] = frozenset({"ClaudeHarness", "McodeHarness"})

#: ``subprocess`` members that start a process.
SUBPROCESS_APIS: frozenset[str] = frozenset({
    "Popen",
    "run",
    "call",
    "check_call",
    "check_output",
})

#: ``os`` members that start a process.
OS_APIS: frozenset[str] = frozenset({
    "system",
    "popen",
    "fork",
    "forkpty",
    "posix_spawn",
    "posix_spawnp",
})

#: ``os`` member prefixes that start a process: ``os.execv``,
#: ``os.execlp``, ``os.spawnve`` and their relatives.
OS_API_PREFIXES: tuple[str, ...] = ("exec", "spawn")

#: Directory names that are never production source.
_SKIP_DIRS = frozenset({"tests", "__pycache__", ".venv", "node_modules", "logs"})

#: The legacy spawn sites outside the harness layer, each named with the
#: reason it exists.  A new one is a red gate until it is written down
#: here — which is the point: the reason is the part a reviewer needs.
#:
#: Keys are paths relative to :data:`BACKEND_DIR`; values map the API
#: that file may call to why that file calls it.  A file that calls an
#: API that is not listed for it is a violation, so the granularity is
#: the *(file, API)* pair and not the file.
ALLOWED_SPAWN_SITES: dict[str, dict[str, str]] = {
    "agent.py": {
        "subprocess.run": "the self-review's own git commands (git log, git add -A)",
    },
    "attempt_rollback.py": {
        "subprocess.run": (
            "the git plumbing that records an attempt-level rollback: "
            "rev-parse --show-toplevel and --git-dir to find the "
            "repository, cat-file -e and rev-parse --verify to check the "
            "baseline commit, diff --binary to capture the stray mutation "
            "as a patch, and rm --cached / checkout / check-ignore to put "
            "the tree back. It asks about the repository's own history "
            "and about no command line at all, so there is no harness "
            "invocation for harness/runner.py to own; it is not a harness "
            "run"
        ),
    },
    "background_manager.py": {
        "subprocess.Popen": "the background manager starts the plan's own child process",
    },
    "base_drift.py": {
        "subprocess.run": (
            "the git plumbing that measures the drift — rev-parse, "
            "rev-list --left-right --count and diff --diff-filter=U "
            "against the base ref. These are read-only questions about "
            "the repository's own history, asked before a backend is "
            "chosen and about no command line at all, so there is no "
            "harness invocation for harness/runner.py to own; it is not a "
            "harness run"
        ),
    },
    "binary_freshness.py": {
        "subprocess.run": "the freshness probe that runs the binary to see what it is",
    },
    "bounded_subprocess.py": {
        "subprocess.Popen": "the bounded-subprocess helper is itself the spawn it bounds",
    },
    "ci_process_guard.py": {
        "subprocess.run": "the ps -A probe that looks for processes this run leaked",
    },
    "claude_sandbox.py": {
        "subprocess.run": "the sandbox-exec probes that ask the kernel whether it accepts the profile",
    },
    "coding_tool.py": {
        "subprocess.run": (
            "the two legacy CLIs that are not harnesses (vendor-c, opencode); "
            "the harness spawn belongs to harness/runner.py, so subprocess.Popen "
            "is deliberately NOT allowed here"
        ),
    },
    "context_pack.py": {
        "subprocess.run": "the lsof probe that lists the ports this run holds — a read-only probe, not a harness run",
    },
    "credentials.py": {
        "subprocess.run": "the OS keychain commands (security, the keychain helper)",
    },
    "effect_report.py": {
        "subprocess.run": "the git log that reads the commit subjects inside the report's window",
    },
    "executor.py": {
        "subprocess.Popen": "the executor's own throttled child",
    },
    "executor_runtime.py": {
        "subprocess.Popen": (
            "the executor's own child process: the execution, repair and "
            "verification executors are started here, each in a session of "
            "its own with its stdout on a log file, and the parent writes "
            "the child's exit to the plan's process ledger. It is the "
            "plan's own executor, not a backend, so there is no harness "
            "invocation for harness/runner.py to own; it is not a harness "
            "run"
        ),
        "subprocess.run": (
            "the single ps -axww that asks the operating system for the "
            "whole process table, which the orphan reaper scans for the "
            "token of a dead generation. It asks about processes that "
            "already exist and starts no backend of its own, so there is "
            "no harness invocation for harness/runner.py to own; it is not "
            "a harness run"
        ),
    },
    "framework/task_output_validator.py": {
        "subprocess.run": "the git log that finds when a file was deleted",
    },
    "hooks/dispatcher.py": {
        "subprocess.Popen": "the hook command the dispatcher runs for a lifecycle event, in its own session so its children die with it",
    },
    "hooks/session_send.py": {
        "subprocess.Popen": "the cc-connect send the session hook runs to deliver its event",
    },
    "kill_audit.py": {
        "subprocess.run": (
            "the ps census that asks the operating system which processes "
            "are still alive in the group this run killed — a read-only "
            "probe of processes that already exist, and not a harness run"
        ),
    },
    "log_guardian.py": {
        "subprocess.Popen": (
            "the log-budget guardian: a child process that watches the "
            "run's log file and releases it when it grows past the budget, "
            "so a runaway child cannot fill the disk. It is a protection, "
            "not a backend"
        ),
    },
    "mcode_profiles.py": {
        "subprocess.run": "the mcode-profile listing that enumerates the operator's profiles",
    },
    "orphan_reaper.py": {
        "subprocess.run": "the ps/lstart probes and the reap helper that collect processes a dead run left behind",
        "subprocess.Popen": (
            "the same probe spawned through the _REAL_POPEN snapshot. The "
            "capture is what lets a test install a stand-in for "
            "subprocess.Popen and have the stand-in own the spawn, and it "
            "is the call through that capture that starts the ps child"
        ),
    },
    "process_identity.py": {
        "subprocess.run": (
            "the ps -o pid=,pgid=,lstart=,command= -p <pid> fallback that "
            "reads a pid's start time when psutil is not installed. It "
            "asks the kernel about a process that already exists and "
            "starts nothing, so it has no argv for the runner to spawn "
            "and is not a harness run"
        ),
        "subprocess.Popen": (
            "the same census taken through the _REAL_POPEN snapshot that "
            "was captured at import time, so a test that replaces "
            "subprocess.Popen cannot take the reading away. It asks the "
            "kernel about a process that already exists and starts "
            "nothing, so it has no argv for the runner to spawn and it is "
            "not a harness run"
        ),
    },
    "postprocess/executor.py": {
        "subprocess.run": (
            "the read-only git probes behind the product-diff guard: "
            "rev-parse --show-toplevel to find the repository root, and "
            "the git commands that read what the run changed. They ask "
            "about the repository's own history and start no backend, so "
            "there is no harness invocation for harness/runner.py to own; "
            "it is not a harness run"
        ),
    },
    "retry_ledger.py": {
        "subprocess.run": (
            "the two read-only git questions a re-launch inherits: git "
            "status --porcelain to count the uncommitted lines the next "
            "attempt is meant to inherit, and git log --all --grep for the "
            "[task-<id>] commit to see whether the task already landed. "
            "Both ask about the repository's own history and start no "
            "backend, so there is no harness invocation for "
            "harness/runner.py to own; it is not a harness run"
        ),
    },
    "rollback_manager.py": {
        "subprocess.run": "the git commands that roll a change back",
    },
    "routes/execution.py": {
        "subprocess.Popen": "the legacy plan-execution spawn, predating the harness layer",
    },
    "secret_launcher.py": {
        "os.execv": "the launcher replaces this process image with the credential-carrying child",
    },
    "service_freshness.py": {
        "subprocess.run": "the lsof/ps freshness probes",
    },
    "service_manager.py": {
        "subprocess.run": "the service manager's own start/stop commands",
        "subprocess.Popen": "the service manager's own children",
    },
    "service_restart_agent.py": {
        "subprocess.run": "the restart agent's own probes",
        "subprocess.Popen": "the restart agent's own children",
    },
    "tree_snapshot.py": {
        "subprocess.run": (
            "the git ls-files and rev-parse --is-inside-work-tree calls "
            "that enumerate the tracked and untracked files a snapshot "
            "hashes. It measures a working tree that some other process "
            "is writing to and starts no backend of its own, so there "
            "is no harness invocation for the runner to own; it is not a "
            "harness run"
        ),
    },
    "utils/secret_sweep.py": {
        "subprocess.run": "the ps probe that finds the live --settings paths to redact",
    },
    "verification/evidence_gates.py": {
        "subprocess.run": (
            "the git reads and the negative control of the evidence gates: "
            "git status --porcelain to count the paths the gate is about, "
            "git log --all --format=%s to see which [task-<id>] commits are "
            "in history, and the task's own test command, run on the "
            "pre-repair tree, to prove the command can still report a "
            "failure. The two git calls ask about the repository's own "
            "history and the control runs a test command rather than a "
            "backend, so there is no harness invocation for "
            "harness/runner.py to own; it is not a harness run"
        ),
    },
    "verification_evidence.py": {
        "subprocess.run": "the git command behind the tree fingerprint the evidence check compares",
    },
    "verification_loop.py": {
        "subprocess.run": "the pgrep probe that finds a verification already running",
    },
    "verification_plan_delta.py": {
        "subprocess.run": (
            "the git rev-parse that records the commit a delta's VP "
            "definitions were written at — a read-only probe of the "
            "project's HEAD, the same kind of git read the rules and the "
            "rollback manager make, and not a harness run"
        ),
    },
    "verification_quarantine.py": {
        "subprocess.run": (
            "the git add -N, diff --binary HEAD, reset, checkout and clean "
            "calls that save a stray mutation as a patch and then put the "
            "tree back. It runs after the fact against a repository that "
            "is not a backend, so nothing here is a harness invocation "
            "and nothing here is a harness run"
        ),
    },
    "verification_rules.py": {
        "subprocess.run": "the git log a rule is evaluated against",
    },
    "verification_round_scope.py": {
        "subprocess.run": (
            "the read-only git probes that record this round's HEAD and "
            "the change set against the previous round's HEAD (rev-parse / "
            "diff). They ask about the repository's own history and start "
            "no backend, so there is no harness invocation for "
            "harness/runner.py to own; it is not a harness run"
        ),
    },
    "verification_scope_backfill.py": {
        "subprocess.run": (
            "the read-only git ls-files -z that asks the repository which "
            "files it tracks, so the backfill can list the paths a task is "
            "allowed to touch; when git is unavailable or times out it "
            "falls back to walking the file tree. It asks the repository "
            "about its own tracked file list and builds no backend command "
            "line at all, so there is no harness invocation for "
            "harness/runner.py to own; it is not a harness run"
        ),
    },
    "verification_tree_guard.py": {
        "subprocess.run": (
            "the git ls-files, rev-parse --verify HEAD, diff --binary and "
            "check-ignore calls behind the tree guard's fingerprint — the "
            "evidence a PreToolUse/PostToolUse hook writes about the tree "
            "it observed. It measures a tree, it does not run a backend, "
            "so there is no harness invocation for the runner to own; it "
            "is not a harness run"
        ),
    },
    "verification_write_guard.py": {
        "subprocess.run": (
            "the file-lock broker client: sys.executable <lock cli> acquire "
            "--task --path --timeout, whose exit code carries the broker's "
            "answer (0 releases the edit, 3 the path is held by another "
            "task, 5 a lock deadlock). It speaks PDT's own locking "
            "protocol to a helper of this codebase, not to a backend: it "
            "builds no backend command line, so there is no harness "
            "invocation for harness/runner.py to own; it is not a harness "
            "run. The runner cannot own it either: the runner's contract "
            "is to start a backend child from an adapter's invocation and "
            "read that child's stream, while this call's result is an "
            "exit code under a lock protocol the runner knows nothing "
            "about"
        ),
    },
    "vp_split.py": {
        "subprocess.run": "the pytest --collect-only that enumerates the tests to split",
    },
}


def _is_os_spawn(name: str) -> bool:
    """True when the ``os`` member *name* starts a process."""
    return name in OS_APIS or name.startswith(OS_API_PREFIXES)


def _spawn_api(node: ast.AST) -> str | None:
    """The process-start API *node* names, or ``None``.

    ``subprocess.Popen`` names ``"subprocess.Popen"`` and ``os.execv``
    names ``"os.execv"``.  Anything else — an annotation, a bare name,
    a mention in prose — names nothing, and a name that is not a call
    starts nothing either.

    Args:
        node: The expression to read.

    Returns:
        The API name, or ``None`` when *node* does not name one.
    """
    if not isinstance(node, ast.Attribute) or not isinstance(node.value, ast.Name):
        return None
    module, name = node.value.id, node.attr
    if module == "subprocess" and name in SUBPROCESS_APIS:
        return f"subprocess.{name}"
    if module == "os" and _is_os_spawn(name):
        return f"os.{name}"
    return None


def _imported_apis(tree: ast.AST) -> dict[str, str]:
    """The imported names that start a process, keyed by local name.

    Args:
        tree: The parsed module.

    Returns:
        A mapping from the name the module calls the API by to the API
        it really is.
    """
    imported: dict[str, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom) or node.module not in ("subprocess", "os"):
            continue
        for alias in node.names:
            # The *original* name decides whether this is a spawn; the
            # local name (the alias, when there is one) is the name the
            # module calls it by.
            original = alias.name
            local = alias.asname or original
            if node.module == "subprocess" and original in SUBPROCESS_APIS:
                imported[local] = f"subprocess.{original}"
            elif node.module == "os" and _is_os_spawn(original):
                imported[local] = f"os.{original}"
    return imported


def _scope_aliases(body: list[ast.stmt], inherited: dict[str, str]) -> dict[str, str]:
    """The names this scope binds to a process-start API.

    Three bindings count, and all three are a way of writing
    ``subprocess.X(...)`` without writing it:

    * ``name = subprocess.X`` — a capture, at module level or inside a
      function;
    * ``class C(subprocess.X)`` — a class that inherits the API;
    * ``class C(name)``, where *name* is a capture — a class that
      inherits the API through the capture.

    The capture exists so that a test can install a stand-in for
    ``subprocess.Popen`` and have the stand-in own the spawn.  That is
    exactly why the gate has to look through it: a gate that only
    understood ``subprocess.X(...)`` would be switched off by one line
    of assignment, and the registration it made for that file would go
    stale without anybody noticing.

    Args:
        body: The statements of the scope.
        inherited: What an enclosing scope binds, by name.

    Returns:
        What this scope binds itself, by name.  A name bound here
        shadows the same name bound outside.
    """
    aliases: dict[str, str] = {}
    for stmt in body:
        api: str | None = None
        targets: tuple[ast.expr, ...] = ()
        if isinstance(stmt, ast.Assign):
            api = _spawn_api(stmt.value)
            targets = tuple(stmt.targets)
        elif isinstance(stmt, ast.AnnAssign):
            api = _spawn_api(stmt.value)
            targets = (stmt.target,)
        if api is not None:
            for target in targets:
                if isinstance(target, ast.Name):
                    aliases[target.id] = api
            continue
        if isinstance(stmt, ast.ClassDef):
            base = _inherited_api(stmt, inherited, aliases)
            if base is not None:
                aliases[stmt.name] = base
    return aliases


def _inherited_api(
    node: ast.ClassDef,
    inherited: dict[str, str],
    aliases: dict[str, str],
) -> str | None:
    """The process-start API a class inherits, if any.

    Args:
        node: The class definition.
        inherited: What an enclosing scope binds, by name.
        aliases: What this scope binds so far, by name.

    Returns:
        The inherited API, or ``None`` when the class inherits nothing
        that starts a process.
    """
    for base in node.bases:
        api = _spawn_api(base)
        if api is not None:
            return api
        if isinstance(base, ast.Name):
            api = aliases.get(base.id) or inherited.get(base.id)
            if api is not None:
                return api
    return None


def _call_api(
    call: ast.Call,
    aliases: dict[str, str],
    imported: dict[str, str],
) -> str | None:
    """The API a call starts, or ``None`` when it starts nothing.

    Args:
        call: The call to read.
        aliases: The names the current scope binds to an API.
        imported: The imported names that start a process.

    Returns:
        The API the call starts, by its original name.
    """
    func = call.func
    if isinstance(func, ast.Name):
        if func.id in imported:
            return imported[func.id]
        if func.id in aliases:
            return aliases[func.id]
        return None
    return _spawn_api(func)


def _scan_scope(
    body: list[ast.stmt],
    aliases: dict[str, str],
    imported: dict[str, str],
    found: list[tuple[int, str]],
) -> None:
    """Report the process starts in one scope's body.

    Args:
        body: The statements of the scope.
        aliases: The names visible in the enclosing scope.
        imported: The imported names that start a process.
        found: The accumulator the hits are appended to.
    """
    effective = dict(aliases)
    effective.update(_scope_aliases(body, aliases))
    for stmt in body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            _scan_definition(stmt, effective, imported, found)
            continue
        _scan_node(stmt, effective, imported, found)


def _scan_definition(
    node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef,
    aliases: dict[str, str],
    imported: dict[str, str],
    found: list[tuple[int, str]],
) -> None:
    """Report the process starts of a nested definition.

    The body of a definition is a scope of its own: a capture inside it
    does not leak out, and a capture outside it is visible inside it.
    Everything *around* the body — the decorators, the default values,
    the annotations — belongs to the enclosing scope.

    Args:
        node: The definition.
        aliases: The names visible in the enclosing scope.
        imported: The imported names that start a process.
        found: The accumulator the hits are appended to.
    """
    body = node.body
    for child in ast.iter_child_nodes(node):
        if child in body:
            continue
        _scan_node(child, aliases, imported, found)
    _scan_scope(body, aliases, imported, found)


def _scan_node(
    node: ast.AST,
    aliases: dict[str, str],
    imported: dict[str, str],
    found: list[tuple[int, str]],
) -> None:
    """Report the calls in *node* that belong to the current scope.

    Args:
        node: The node to walk.
        aliases: The names the current scope binds to an API.
        imported: The imported names that start a process.
        found: The accumulator the hits are appended to.
    """
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            _scan_definition(child, aliases, imported, found)
            continue
        if isinstance(child, ast.Call):
            api = _call_api(child, aliases, imported)
            if api is not None:
                found.append((child.lineno, api))
        _scan_node(child, aliases, imported, found)


def find_process_starts(source: str) -> list[tuple[int, str]]:
    """Return ``(lineno, api)`` for every process-start *call* in *source*.

    A call is what starts a process; a mention is not.  The runner's
    own annotations (``proc: subprocess.Popen``) and the prose in its
    docstring are mentions, and neither is reported.

    Three spellings of the call are recognised, and a gate that
    understood only the first would be a gate that one line could
    switch off:

    * the module attribute — ``subprocess.Popen(...)``;
    * the imported name — ``from subprocess import Popen`` …
      ``Popen(...)``;
    * a name the module bound to the API itself — ``_REAL_POPEN =
      subprocess.Popen`` … ``_REAL_POPEN(...)``, at module level or
      inside a function, and the same through a class that inherits
      the capture.

    The API reported is always the *original* one, so a file's
    registration is keyed by the API it really calls and not by the
    spelling it happens to use that day.

    Args:
        source: The text of the module to scan.

    Returns:
        One ``(lineno, api)`` pair per call, in source order, where
        ``api`` is ``"subprocess.<name>"`` or ``"os.<name>"``.
    """
    tree = ast.parse(source)
    imported = _imported_apis(tree)
    found: list[tuple[int, str]] = []
    _scan_scope(tree.body, {}, imported, found)
    found.sort(key=lambda hit: hit[0])
    return found


def _dotted_name(node: ast.AST) -> str:
    """The dotted name of a reference, e.g. ``"ClaudeHarness"``."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _dotted_name(node.value)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    return ""


def find_adapter_type_checks(source: str) -> list[tuple[int, str]]:
    """Return ``(lineno, name)`` for every ``isinstance`` against an adapter.

    Asking what an adapter *is* is a backend branch.  The runner is
    handed an adapter and an invocation and is supposed to use the
    contract; a type check against one of the two concrete adapters is
    the branch this gate forbids there.

    Args:
        source: The text of the module to scan.

    Returns:
        One ``(lineno, name)`` pair per check, in source order.
    """
    tree = ast.parse(source)
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if not isinstance(node.func, ast.Name) or node.func.id != "isinstance":
            continue
        if len(node.args) != 2:
            continue
        name = _dotted_name(node.args[1])
        if name.rsplit(".", 1)[-1] in ADAPTER_CLASSES:
            found.append((node.lineno, name))
    found.sort(key=lambda hit: hit[0])
    return found


def _production_sources():
    """Yield ``(relative_path, absolute_path)`` for every production module."""
    for path in sorted(BACKEND_DIR.rglob("*.py")):
        rel = path.relative_to(BACKEND_DIR)
        if any(part in _SKIP_DIRS for part in rel.parts):
            continue
        yield rel, path


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_single_spawn_point() -> None:
    """The harness layer spawns in one module; every other spawn is named.

    Three claims, all of them structural:

    1. inside ``backend/harness/``, only ``runner.py`` starts a process;
    2. outside it, every process-start call is covered by an explicit
       allowlist entry that names the API as well as the file;
    3. the gate can fail — an injected spawn is reported.

    The third claim is what makes the first two worth anything: a gate
    that cannot fail is indistinguishable from a passing one.
    """
    offenders: list[str] = []

    for rel, path in _production_sources():
        try:
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):  # pragma: no cover - unreadable file
            continue
        try:
            starts = find_process_starts(source)
        except SyntaxError:  # pragma: no cover - a broken file is another test's problem
            continue
        if not starts:
            continue

        in_harness = HARNESS_DIR.name in rel.parts
        if in_harness:
            # Rule 1: the harness layer has exactly one spawn point.
            if rel == SPAWN_POINT:
                continue
            for lineno, api in starts:
                offenders.append(
                    f"{rel}:{lineno}: {api} — the harness layer spawns in "
                    f"{SPAWN_POINT} and nowhere else"
                )
            continue

        # Rule 2: every other spawn site is named, with its API.
        allowed = ALLOWED_SPAWN_SITES.get(str(rel), {})
        for lineno, api in starts:
            if api not in allowed:
                offenders.append(
                    f"{rel}:{lineno}: {api} — a process start outside the "
                    f"harness layer has to be named in ALLOWED_SPAWN_SITES "
                    f"with the reason it exists"
                )

    assert not offenders, (
        "a process start is not accounted for. The harness layer spawns in "
        "harness/runner.py and nowhere else; every other spawn site is a "
        "legacy one and has to be named in ALLOWED_SPAWN_SITES with the "
        "reason it exists.\n  " + "\n  ".join(offenders)
    )

    # The gate has to be able to fail.
    injected = find_process_starts(
        "import subprocess\n"
        "\n"
        "def start(argv):\n"
        "    return subprocess.Popen(argv)\n"
    )
    assert injected, (
        "the gate did not report an injected process start, so it cannot "
        "fail and the assertion above proves nothing"
    )


def test_the_gate_catches_every_process_start_shape() -> None:
    """Each spelling of a process start is reported, and mentions are not.

    The mentions matter as much as the calls: the runner's own type
    annotations (``proc: subprocess.Popen``) name the spawn without
    performing it, and a gate that flagged those would flag the very
    module this gate exists to protect.
    """
    shapes = {
        "subprocess.Popen": "import subprocess\nsubprocess.Popen(argv)\n",
        "subprocess.run": "import subprocess\nsubprocess.run(argv)\n",
        "os.system": "import os\nos.system('ls')\n",
        "os.execv": "import os\nos.execv(bin, argv)\n",
        "os.spawnv": "import os\nos.spawnv(os.P_WAIT, bin, argv)\n",
        "imported Popen": "from subprocess import Popen\nPopen(argv)\n",
        "aliased Popen": "from subprocess import Popen as spawn\nspawn(argv)\n",
    }
    for label, source in shapes.items():
        assert find_process_starts(source), (
            f"the gate did not report the {label} shape"
        )

    allowed = {
        "annotation": "def f(proc: subprocess.Popen) -> None:\n    pass\n",
        "docstring": '"""The runner calls subprocess.Popen."""\n',
        "attribute read": "spawner = subprocess.Popen\n",
    }
    for label, source in allowed.items():
        assert not find_process_starts(source), (
            f"the gate reported the {label} shape"
        )


def test_the_gate_sees_module_level_alias_capture() -> None:
    """A module-level capture of the spawn API must not hide the call.

    A module that captures the spawn API in a name first —
    ``_REAL_POPEN = subprocess.Popen`` — and then calls it through that
    name starts a process just as surely as ``subprocess.Popen(...)``
    does.  The capture exists for a good reason: a test that replaces
    ``subprocess.Popen`` has to be able to replace *the call*, not just
    the attribute read, and a module-level snapshot is what makes that
    possible.  That same reason is why the gate has to look through the
    capture.  A gate that only understood ``subprocess.X(...)`` would be
    switched off by one line of assignment, and the registration it made
    for that file would go stale without anybody noticing.

    The reported API is the *original* one, so a file's registration is
    keyed by the API it really calls and not by the spelling it happens
    to use that day.
    """
    source = (
        "import subprocess\n"
        "\n"
        "_REAL_POPEN = subprocess.Popen\n"
        "\n"
        "def start(argv):\n"
        "    return _REAL_POPEN(argv)\n"
    )
    found = find_process_starts(source)
    assert found, (
        "the gate did not report the module-level capture, so a spawn "
        "hidden behind one name would be invisible"
    )
    assert "subprocess.Popen" in {api for _, api in found}, (
        f"the module-level capture was reported as something other than "
        f"subprocess.Popen: {found}"
    )


def test_the_gate_sees_local_alias_and_subclass() -> None:
    """A capture inside a function, and a class that inherits one.

    The second shape is the one the legacy executor route uses: the
    class inherits the captured ``Popen`` so that the child's output can
    be pumped into a bounded log, and the class is what the route
    instantiates.  Neither the capture nor the inheritance is a call;
    the call is the instantiation, and the gate has to see it as the
    spawn it is.
    """
    shapes = {
        "function-level capture": (
            "import subprocess\n"
            "\n"
            "def start(argv):\n"
            "    current = subprocess.Popen\n"
            "    return current(argv)\n",
            "subprocess.Popen",
        ),
        "os capture": (
            "import os\n"
            "\n"
            "def start(command):\n"
            "    spawn = os.system\n"
            "    return spawn(command)\n",
            "os.system",
        ),
        "class inheriting from a capture": (
            "import subprocess\n"
            "\n"
            "_STDLIB_POPEN = subprocess.Popen\n"
            "\n"
            "class _BoundedLogPopen(_STDLIB_POPEN):\n"
            "    pass\n"
            "\n"
            "def start(argv):\n"
            "    return _BoundedLogPopen(argv)\n",
            "subprocess.Popen",
        ),
        "class inheriting from the module": (
            "import subprocess\n"
            "\n"
            "class _BoundedLogPopen(subprocess.Popen):\n"
            "    pass\n"
            "\n"
            "def start(argv):\n"
            "    return _BoundedLogPopen(argv)\n",
            "subprocess.Popen",
        ),
    }
    for label, (source, api) in shapes.items():
        found = find_process_starts(source)
        assert found, f"the gate did not report the {label} shape"
        assert api in {reported for _, reported in found}, (
            f"the {label} shape was reported as something other than "
            f"{api}: {found}"
        )

    # A capture that is never called starts nothing.  The capture is a
    # mention; only the call is a spawn.
    assert not find_process_starts(
        "import subprocess\n"
        "\n"
        "spawner = subprocess.Popen\n"
    ), (
        "the gate reported a capture that is never called; a capture is a "
        "mention, not a spawn"
    )


def test_the_aliased_spawn_sites_are_visible_again() -> None:
    """The two registrations that went stale when the source grew an alias.

    ``orphan_reaper.py`` and ``routes/execution.py`` capture the spawn
    API in a name before they call it, so that a test can install a
    stand-in for ``subprocess.Popen`` and have the stand-in own the
    spawn.  A gate that only understood ``subprocess.X(...)`` saw
    nothing at either site, which left the registrations for those two
    files describing a call that was no longer there.

    The registrations are the reason those two files are allowed to
    spawn at all, so the gate has to see the call they were written for.
    """
    for name, api in (
        ("orphan_reaper.py", "subprocess.run"),
        ("routes/execution.py", "subprocess.Popen"),
    ):
        path = BACKEND_DIR / name
        assert path.is_file(), f"{name} is missing, so the gate would scan nothing"
        reported = {found for _, found in find_process_starts(path.read_text(encoding="utf-8"))}
        assert api in reported, (
            f"{name} calls {api} through a captured name, and the gate "
            f"cannot see it. The registration for that file would go "
            f"stale, and the next process start in it would find itself "
            f"already allowed.\n  reported: {sorted(reported)}"
        )


def test_the_adapter_modules_do_not_start_a_process() -> None:
    """An adapter builds a command line; the runner starts it.

    The two adapters are the modules that know what a backend's command
    line looks like.  A process start in one of them would put the
    spawn back into the layer the runner owns, and it would be a spawn
    whose ordering the runner cannot see.
    """
    offenders: list[str] = []
    for adapter in ("harness/claude.py", "harness/mcode.py"):
        path = BACKEND_DIR / adapter
        assert path.is_file(), f"{adapter} is missing, so the gate would scan nothing"
        starts = find_process_starts(path.read_text(encoding="utf-8"))
        for lineno, api in starts:
            offenders.append(f"{adapter}:{lineno}: {api}")

    assert not offenders, (
        "an adapter module starts a process. The adapter builds the argv; "
        "harness/runner.py starts the child, so that the sandbox decision, "
        "the environment merge and the spawn stay in one order.\n  "
        + "\n  ".join(offenders)
    )


def test_the_runner_does_not_ask_what_the_adapter_is() -> None:
    """The runner is backend-blind.

    An ``isinstance`` check against ``ClaudeHarness`` or
    ``McodeHarness`` inside the runner is a backend branch in the one
    module that must not have one: the registry chooses the backend,
    the runner runs whatever it is handed.
    """
    runner = BACKEND_DIR / SPAWN_POINT
    assert runner.is_file(), f"{SPAWN_POINT} is missing, so the gate would scan nothing"
    checks = find_adapter_type_checks(runner.read_text(encoding="utf-8"))
    assert not checks, (
        "the runner asks what the adapter is. It is handed an adapter and "
        "an invocation and uses the contract; the backend is chosen by "
        "harness.registry. A type check here is a second selection "
        "point.\n  "
        + "\n  ".join(f"{SPAWN_POINT}:{lineno}: isinstance(..., {name})" for lineno, name in checks)
    )


def test_the_spawn_point_actually_spawns() -> None:
    """The designated spawn point must still spawn.

    Without this, a gate that forbade *every* process start in the
    backend would pass, and the harness would have no way to run at
    all.  The exemption for ``runner.py`` is only worth having while
    the exemption is used.
    """
    runner = BACKEND_DIR / SPAWN_POINT
    starts = find_process_starts(runner.read_text(encoding="utf-8"))
    assert starts, (
        f"{SPAWN_POINT} starts no process, so the harness cannot run; the "
        "exemption this gate grants it is not being used"
    )


def test_the_allowlist_names_no_harness_module() -> None:
    """The allowlist may not excuse the harness layer.

    The harness layer's rule has no exceptions on purpose.  An
    allowlist entry for a harness module would turn "there is exactly
    one spawn point" into "there is one spawn point plus whatever the
    allowlist says", which is the rule this gate exists to keep.
    """
    offenders = [
        f"{name}: {apis}"
        for name, apis in ALLOWED_SPAWN_SITES.items()
        if Path(name).parts and Path(name).parts[0] == HARNESS_DIR.name
    ]
    assert not offenders, (
        "ALLOWED_SPAWN_SITES names a harness module. The harness layer has "
        "exactly one spawn point and no allowlist.\n  "
        + "\n  ".join(offenders)
    )


def test_every_allowlist_entry_is_used_and_explained() -> None:
    """No stale entries, and no entry without a reason.

    A stale entry is a hole: the file stops calling that API, the
    entry stays, and the next person to write the API finds it already
    allowed.  An entry without a reason is a hole with a worse shape,
    because nobody can tell whether it is still true.
    """
    used: set[tuple[str, str]] = set()
    for rel, path in _production_sources():
        try:
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):  # pragma: no cover - unreadable file
            continue
        try:
            starts = find_process_starts(source)
        except SyntaxError:  # pragma: no cover - a broken file is another test's problem
            continue
        for _, api in starts:
            used.add((str(rel), api))

    stale = [
        f"{name}: {api}"
        for name, apis in ALLOWED_SPAWN_SITES.items()
        for api in apis
        if (name, api) not in used
    ]
    assert not stale, (
        "ALLOWED_SPAWN_SITES names a (file, API) pair that no longer "
        "exists. A stale entry is a hole: the API comes back and finds "
        "itself already allowed.\n  " + "\n  ".join(stale)
    )

    unexplained = [
        f"{name}: {api}"
        for name, apis in ALLOWED_SPAWN_SITES.items()
        for api, reason in apis.items()
        if not reason.strip()
    ]
    assert not unexplained, (
        "ALLOWED_SPAWN_SITES has an entry without a reason. The reason is "
        "the part a reviewer needs; an entry without one cannot be "
        "checked.\n  " + "\n  ".join(unexplained)
    )


def test_the_gate_reads_the_real_tree() -> None:
    """The scan target must be the backend, and it must not be empty.

    A gate whose scan root has moved reads nothing and passes
    vacuously, which is how the original defect shipped: the paths
    were there and the check was not running.
    """
    modules = list(_production_sources())
    assert modules, (
        "the backend production tree came back empty, so the gate would "
        "scan nothing and pass vacuously"
    )
    assert any(rel == SPAWN_POINT for rel, _ in modules), (
        f"{SPAWN_POINT} is not in the scanned tree, so the spawn point "
        "would not be exempted"
    )