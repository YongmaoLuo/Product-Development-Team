"""Per-attempt private workspaces for task attempts.

The problem this exists for
---------------------------
The executor runs every task of a layer **in the same worktree**.  Two
tasks of one layer therefore write into one tree, and the executor
cannot tell whose change is whose:

* an attempt that times out leaves its edits in the shared tree, and the
  next layer's pre-flight then reads a *dirty* tree, sees the task's
  ``test_command`` exit 0, and marks the task completed without ever
  committing anything;
* a concurrent sibling's edits are counted as *this* attempt's
  undeclared writes and are rolled back — the repair is undone by the
  very mechanism that was supposed to police it.

Both are consequences of the same fact: the attempt has no tree of its
own, so "the change set this attempt produced" is not a thing the
executor can compute.

What this module does
---------------------
It gives every attempt a **private copy** of the project tree, made
with ``git-cow`` (an APFS/clonefile copy-on-write clone): a full,
independent ``.git`` and a full working tree, at a small cost.  The
attempt runs in that copy; the copy is destroyed when the attempt ends.

* **Success** — the copy's change set is exported as a patch and landed
  back into the project tree, where the executor's existing
  ``[task-<id>] ...`` checkpoint commit is written (see
  :func:`land_workspace_patch`).  The checkpoint commit stays in the
  PROJECT's history, because that is where ``rollback_manager`` and
  ``_has_task_commit`` look for it.
* **Failure / timeout** — the copy is deleted and the project tree is
  not touched at all.  No rollback is needed: the overstep went into a
  tree that no longer exists.

Why ``git-cow`` and not ``git clone``
------------------------------------
``git clone`` would give a *linked* repository with a shared object
store, and the copy would then be a worktree of the project rather than
an independent repository.  ``git-cow copy`` produces a **separate
``.git`` directory** with its own object store, which is what makes the
copy safe to commit in and to throw away.

The project's shape decides how the copy is made
------------------------------------------------
``git-cow copy`` REFUSES a linked worktree — one whose ``.git`` is a
FILE — and the executor's project tree very often is exactly that:
the plan worktrees under ``worktrees/`` are ``git worktree`` (or
``git-cow add``) checkouts.  A copy path that only handled an ordinary
repository would therefore never run where it matters.

So there are two paths, and both end at the same place: a directory
with its own ``.git`` DIRECTORY, holding the project's tree at the
project's HEAD.

* An ordinary repository is copied with ``git-cow copy``: the whole
  tree, its own ``.git``, clonefile-cheap.
* A linked worktree is copied with ``git-cow add`` — which clones the
  files and makes a copy-on-write *linked* worktree — and the result
  is then given an independent ``.git`` of its own: a local clone of
  the main repository for the object store and the refs, plus the
  worktree's own ``HEAD`` and ``index``.

Degradation
-----------
``git-cow`` may be missing, may refuse, or the project may not be a
repository at all.  In every one of those cases the caller is told
that isolation is **off** and the attempt runs in the project directory
exactly as it did before.  A missing optimisation must not fail a run.

Layout
------
The workspace lives **outside** the project tree, under the plan
directory's ``.pdt/task_ws/`` when that is possible and under the
system temp directory otherwise.  Outside is not a preference: a
workspace *inside* the project would be swept into the next
``git add -A``, and copying a tree into itself is not a copy.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

log = logging.getLogger(__name__)

#: Environment variable that overrides the ``git-cow`` binary.
GIT_COW_BIN_ENV = "PDT_GIT_COW_BIN"

#: Environment variable that controls whether the per-attempt workspace
#: is used at all.
#:
#: ``0`` (or ``off``/``false``/``no``) — the attempt runs in the
#: project directory, exactly as it did before this feature existed.
#: ``1`` (or ``on``/``true``/``yes``) — the attempt runs in a private
#: copy; a missing ``git-cow`` still degrades, because a missing
#: optimisation must not fail a run.
#: unset — a private copy when ``git-cow`` is available, the project
#: directory otherwise.
#:
#: The knob exists because "is ``git-cow`` installed?" is a property of
#: the MACHINE, and a test suite that inherits it is a suite whose
#: result depends on whose machine it ran on.
WORKSPACE_ENV = "PDT_TASK_WORKSPACE"

#: Where the ``git-cow`` binary is looked for when the environment does
#: not name one.
GIT_COW_BIN_CANDIDATES = ("~/go/bin/git-cow",)

#: How long ``git-cow copy`` may take before it is given up on.  A
#: copy-on-write clone of a large tree is fast, but a cold cache makes
#: it slow enough that a bound is worth having: an unbounded copy is an
#: unbounded attempt.
GIT_COW_COPY_TIMEOUT_SEC = 300

#: How long the landing (applying a patch into the project tree) may
#: take.
LANDING_TIMEOUT_SEC = 120

#: The prefix a work-in-progress commit carries.  It is FIXED, because
#: the reader of the copy — the next attempt, and the test suite — has
#: to be able to recognise such a commit without parsing its message.
WIP_COMMIT_PREFIX = "[task-{task_id}-wip]"

#: The message body that follows the prefix.
WIP_COMMIT_SUBJECT = "attempt {attempt}: checkpoint after hard timeout"

#: The identity a work-in-progress commit is written under when the
#: copy has none of its own.  A copy made from a LINKED WORKTREE is
#: built by cloning, and a clone does not carry the source's local
#: config — so ``user.email`` can be missing there even though the
#: project commits fine.  A work-in-progress commit is a framework
#: artefact in a throwaway copy, so it gets a framework identity.
WIP_COMMIT_NAME = "PDT Task Workspace"
WIP_COMMIT_EMAIL = "pdt-workspace@localhost"

#: In-process lock that serialises landings.  The layer dispatcher runs
#: its tasks in threads of ONE process, so this is what keeps two
#: attempts from writing into the project tree at the same time.
_LANDING_LOCK = threading.Lock()

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


class WorkspacePatchError(RuntimeError):
    """The copy's change set could not be exported.

    Raised instead of returning an empty patch, because "the attempt
    changed nothing" and "the change set could not be read" are
    different answers and only one of them is a legitimate no-op.

    The difference matters: an empty patch is landed as nothing and the
    attempt is recorded as a task with no deliverable — a failure the
    executor can see.  A patch that could not be READ, reported as an
    empty one, is the same silent shape as the accident this whole
    feature exists to prevent: a task marked completed with no commit
    and no work, and nobody able to say why.
    """


def _safe_name(value: str) -> str:
    """A filesystem-safe stem for a task id."""
    return _SAFE_NAME_RE.sub("_", str(value or ""))[:80] or "task"


@dataclass
class TaskWorkspace:
    """One attempt's private working tree.

    ``enabled`` is the whole contract with the caller: when it is
    ``False`` the attempt ran in the project directory and ``path`` is
    ``None``.  ``reason`` says why, so the executor can log it once
    instead of silently behaving as before.
    """

    task_id: str
    attempt: int
    enabled: bool
    reason: str = ""
    path: Optional[Path] = None
    #: The commit the copy started from — the attempt's baseline.
    head: str = ""
    #: The paths the copy changed, relative to the project tree.
    changed_paths: List[str] = field(default_factory=list)
    #: The patch that carried those paths into the project tree.
    #: Kept so that a landing can be UNDONE: if the checkpoint commit
    #: that should have recorded the landing is refused, the project
    #: tree has to go back to what it was before.
    patch: str = ""
    #: Whether this copy is worth CONTINUING rather than throwing
    #: away.
    #:
    #: It is set when the copy holds work that a hard timeout would
    #: otherwise have destroyed — a work-in-progress commit, or an
    #: uncommitted change set that could not be committed.  The next
    #: attempt of the same task then continues from this copy instead
    #: of starting from the project's HEAD again.
    #:
    #: It is cleared as soon as the copy is picked up, so a copy that
    #: is continued and then times out again has to earn the right to
    #: be continued a second time.
    resumable: bool = False

    def destroy(self) -> None:
        """Delete the copy.  Never raises."""
        if not self.path:
            return
        try:
            shutil.rmtree(self.path, ignore_errors=True)
        except Exception:  # noqa: BLE001 - cleanup must not fail an attempt
            pass


# ---------------------------------------------------------------------------
# The plan's sidecar of live workspaces
# ---------------------------------------------------------------------------
#
# An attempt's copy is a directory, and that directory is the only thing
# holding the attempt's work.  While the process lives, the handle in
# ``agent.py`` knows about it.  When the process dies — a stop, a crash, a
# restart — the handle is gone and the copy is an orphan: a directory on
# disk that nobody recognises.  That is how a plan accumulates copies that
# hold work no run will ever read.
#
# The sidecar is the plan's answer to that.  It records, per task, where
# the copy is, which commit it started from and which attempt made it, so
# that the NEXT PROCESS can claim the copy instead of leaving it behind
# and starting from the project's HEAD again.
#
# It is a file next to the plan's other runtime state — the same idea as
# ``.pdt-sessions.json``, which records the session ids — and never the
# plan's database: the database is read-only to this feature, and the
# record has to survive the crash the database did not.
#
# Nothing here raises.  A missing plan directory, an unreadable sidecar
# and a sidecar that cannot be written all degrade to "this plan has no
# recorded workspaces", which is what a plan that never used the
# workspace feature looks like anyway.

#: The sidecar's file name, inside the plan directory.
WORKSPACE_SIDECAR_FILENAME = ".pdt-workspaces.json"

#: The sidecar's schema version.  A sidecar written by another version of
#: this code is ignored rather than half-understood.
WORKSPACE_SIDECAR_VERSION = 1

#: The key the copies live under in the sidecar document.
WORKSPACE_SIDECAR_SECTION = "workspaces"


def workspace_sidecar_path(plan_dir) -> Path:
    """Where the plan's workspace sidecar lives."""
    return Path(plan_dir) / WORKSPACE_SIDECAR_FILENAME


#: One lock per sidecar path, so that two threads of one plan do not
#: read-modify-write the same document at the same time.  The tasks of
#: one micro-layer run concurrently, and each of them checkpoints its
#: own copy — without this lock two checkpoints could drop each
#: other's record.
_WRITE_LOCKS: Dict[str, threading.Lock] = {}
_WRITE_LOCKS_GUARD = threading.Lock()


def _lock_for(path: Path) -> threading.Lock:
    key = str(path)
    with _WRITE_LOCKS_GUARD:
        lock = _WRITE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _WRITE_LOCKS[key] = lock
        return lock


def _read_workspace_document(plan_dir) -> Optional[Dict[str, Any]]:
    """The sidecar's whole document, or ``None`` when it is unusable.

    Every failure mode — absent, unreadable, not JSON, JSON but not an
    object, an object whose version is not the one this code writes —
    lands on ``None``, which reads exactly like "this plan has no
    recorded workspaces".
    """
    path = workspace_sidecar_path(plan_dir)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        # ``ValueError`` covers ``json.JSONDecodeError``.  A sidecar torn
        # by a crash mid-write costs a fresh copy and nothing else.
        log.warning(
            "task_workspace_sidecar_unreadable: ignoring unreadable "
            "workspace sidecar %s (%s)", path, type(exc).__name__,
        )
        return None
    if not isinstance(data, dict):
        return None
    if data.get("version") != WORKSPACE_SIDECAR_VERSION:
        return None
    return data


def load_workspace_records(plan_dir) -> Dict[str, Dict[str, Any]]:
    """The plan's recorded workspaces, keyed by task id.

    An entry that is not a mapping is dropped rather than returned: a
    caller that trusted a malformed record would look for a copy at a
    path that is not one.
    """
    if not plan_dir:
        return {}
    document = _read_workspace_document(plan_dir)
    if not document:
        return {}
    section = document.get(WORKSPACE_SIDECAR_SECTION)
    if not isinstance(section, dict):
        return {}
    return {
        str(key): dict(value)
        for key, value in section.items()
        if isinstance(value, dict)
    }


def save_workspace_record(
    plan_dir, task_id: str, record: Dict[str, Any]
) -> None:
    """Record one task's workspace, leaving the other tasks' records alone.

    The write goes through :func:`utils.atomic_io.atomic_write_json`, so a
    crash mid-write leaves the previous sidecar intact rather than a
    truncated one, and it is serialised by a per-file lock, so two
    threads of one plan do not drop each other's records.  A plan
    directory that cannot be written costs the *record*, never the
    workspace itself.
    """
    if not plan_dir or not task_id:
        return
    from utils.atomic_io import atomic_write_json

    path = workspace_sidecar_path(plan_dir)
    with _lock_for(path):
        records = load_workspace_records(plan_dir)
        records[str(task_id)] = dict(record)
        atomic_write_json(
            path,
            {
                "version": WORKSPACE_SIDECAR_VERSION,
                WORKSPACE_SIDECAR_SECTION: records,
            },
            logger=log,
        )


def drop_workspace_record(plan_dir, task_id: str) -> None:
    """Forget one task's workspace.  Never raises."""
    if not plan_dir or not task_id:
        return
    from utils.atomic_io import atomic_write_json

    path = workspace_sidecar_path(plan_dir)
    with _lock_for(path):
        records = load_workspace_records(plan_dir)
        if str(task_id) not in records:
            return
        records.pop(str(task_id), None)
        atomic_write_json(
            path,
            {
                "version": WORKSPACE_SIDECAR_VERSION,
                WORKSPACE_SIDECAR_SECTION: records,
            },
            logger=log,
        )


def workspace_path_is_owned(root, path) -> bool:
    """Whether ``path`` is inside ``root``.

    The orphan sweep destroys directories, so it has to be sure the
    directory is one of OURS.  A record in the plan's own sidecar is
    already evidence that it is; this is the second, cheaper check that
    keeps a corrupted or hand-edited sidecar from turning into a delete
    of somebody else's work.
    """
    if not root or not path:
        return False
    try:
        root_resolved = Path(root).resolve()
        path_resolved = Path(path).resolve()
    except OSError:
        return False
    return _is_inside(path_resolved, root_resolved)


def workspace_mode() -> str:
    """``"on"``, ``"off"`` or ``"auto"`` — see :data:`WORKSPACE_ENV`."""
    raw = os.environ.get(WORKSPACE_ENV, "").strip().lower()
    if raw in ("0", "off", "false", "no", "disabled", "disable"):
        return "off"
    if raw in ("1", "on", "true", "yes", "enabled", "enable"):
        return "on"
    return "auto"


def resolve_git_cow_bin(explicit: Optional[str] = None) -> Optional[str]:
    """Return the ``git-cow`` binary to use, or ``None`` if there is none.

    The lookup order is: the explicit argument, then
    :data:`GIT_COW_BIN_ENV`, then the well-known install location, then
    ``PATH``.  A name that is set but not executable is treated as
    absent — a broken override must not turn into a failed copy.
    """
    candidates: List[str] = []
    if explicit:
        candidates.append(str(explicit))
    env_value = os.environ.get(GIT_COW_BIN_ENV, "").strip()
    if env_value:
        candidates.append(env_value)
    candidates.extend(
        str(Path(p).expanduser()) for p in GIT_COW_BIN_CANDIDATES
    )
    for candidate in candidates:
        if candidate and os.path.isfile(candidate) and os.access(
            candidate, os.X_OK
        ):
            return candidate
    found = shutil.which("git-cow")
    return found


def _run_git(args: List[str], cwd: Path, timeout: int = 60) -> Tuple[int, str]:
    """Run one git command; return ``(returncode, combined output)``."""
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return 1, f"{type(exc).__name__}: {exc}"
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def _head_sha(repo: Path) -> str:
    code, out = _run_git(["rev-parse", "HEAD"], repo)
    return out.strip() if code == 0 else ""


# ---------------------------------------------------------------------------
# The shape of the source tree
# ---------------------------------------------------------------------------
#
# The project tree is very often a **linked worktree**: a directory whose
# ``.git`` is a FILE pointing at ``<main>/.git/worktrees/<name>``.  That
# is what the executor's plan worktrees are (``worktrees/<plan>``), and
# it is what makes the copy problem different from the textbook one.
#
# ``git-cow copy`` REFUSES a linked worktree — it says so out loud:
#
#     git-cow: refused: .git in "..." is a file, so this is a linked
#     worktree
#
# So the copy has to be made the other way round for that shape: the
# files are cloned with ``git-cow add`` (which makes a CoW *linked*
# worktree) and the linked worktree is then turned into an
# **independent** repository around those same files.  Both shapes end
# up as the same thing: a directory with its own ``.git`` DIRECTORY,
# holding the project's tree at the project's HEAD.


def git_shape(project: Path) -> str:
    """``"repo"``, ``"worktree"`` or ``"none"``.

    * ``repo`` — ``.git`` is a directory: an ordinary repository.
    * ``worktree`` — ``.git`` is a file: a linked worktree.
    * ``none`` — there is no ``.git`` at all.
    """
    dot_git = project / ".git"
    if dot_git.is_dir():
        return "repo"
    if dot_git.is_file():
        return "worktree"
    return "none"


def linked_worktree_git_dir(project: Path) -> Optional[Path]:
    """The admin directory of a linked worktree, or ``None``.

    ``<worktree>/.git`` holds ``gitdir: <main>/.git/worktrees/<name>``.
    That admin directory holds the worktree's own ``HEAD`` and ``index``
    — the two files an independent repository needs to reproduce the
    worktree's state.
    """
    dot_git = project / ".git"
    try:
        content = dot_git.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in content.splitlines():
        line = line.strip()
        if line.startswith("gitdir:"):
            target = line.split(":", 1)[1].strip()
            if not target:
                return None
            path = Path(target)
            return path if path.is_absolute() else (project / path).resolve()
    return None


def _common_git_dir(git_dir: Path) -> Optional[Path]:
    """The repository's common git dir — the main ``.git``.

    A linked worktree's admin directory says where the shared parts
    live in its ``commondir`` file (``../..``).
    """
    commondir = git_dir / "commondir"
    try:
        content = commondir.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    target = content.strip()
    if not target:
        return None
    path = Path(target)
    return (git_dir / path).resolve() if not path.is_absolute() else path


def _copy_exclude_rules(source_git: Path, destination_git: Path) -> None:
    """Make the copy ignore what the project ignores.

    ``.git/info/exclude`` is the repository's own ignore list — and it
    is where a project's virtualenv usually lives (a ``.gitignore``
    entry covers the *directory name* ``.venv/``, but a virtualenv
    that the project created at a path of its own is excluded here).

    The copy has to inherit it, for two reasons:

    * ``git clean`` in the copy must NOT remove the virtualenv.  A
      real ``test_command`` is ``backend/.venv/bin/python3 -m
      pytest ...``, and a copy without the virtualenv is a copy whose
      tests cannot run at all.
    * the attempt's change set must not contain it.  An ignored file is
      invisible to ``git status`` and to ``git add -A``; an unignored
      one is a file the attempt "wrote", and it would be landed in the
      project with the patch.

    ``git-cow copy`` already carries the file across; the linked
    worktree path builds its ``.git`` by hand and has to copy it.
    """
    for name in ("exclude", "attributes"):
        source = source_git / "info" / name
        if not source.is_file():
            continue
        target = destination_git / "info" / name
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        except OSError:
            continue


def reset_workspace_to_head(workspace: Path) -> str:
    """Put the copy back to ``HEAD`` and drop its untracked files.

    ``git-cow copy`` carries the source's **uncommitted** changes and
    untracked files into the copy — which is exactly what must NOT
    happen here: the attempt has to start from a clean tree at HEAD, or
    the "did this attempt change anything" question has the same answer
    it has today.

    A dirty tree is also how the next layer's pre-flight came to read
    a sibling's leftovers as proof that a task was already done.

    Ignored files are deliberately **kept**: a virtualenv, a
    ``node_modules``, a build cache.  They are not part of the change
    set (``git status`` does not report them), and deleting them would
    take the project's test environment away from the attempt.  They
    stay ignored only if the copy inherits the project's ignore rules
    — see :func:`_copy_exclude_rules`.
    """
    _run_git(["reset", "--hard", "HEAD"], workspace)
    _run_git(["clean", "-fd"], workspace)
    return _head_sha(workspace)


def _run_git_cow(
    binary: str,
    args: List[str],
    *,
    cwd: Optional[Path] = None,
    timeout: int = GIT_COW_COPY_TIMEOUT_SEC,
) -> Tuple[int, str]:
    """Run ``git-cow``; return ``(returncode, combined output)``."""
    try:
        proc = subprocess.run(
            [binary, *args],
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return 1, f"{type(exc).__name__}: {exc}"
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def _last_line(text: str, fallback: str) -> str:
    lines = [line for line in (text or "").strip().splitlines() if line]
    return lines[-1] if lines else fallback


def _copy_repo_with_git_cow(
    project: Path, destination: Path, binary: str
) -> Tuple[bool, str]:
    """Copy an ordinary repository with ``git-cow copy``.

    The copy has its own ``.git`` DIRECTORY with its own object store,
    so it can be committed in and thrown away.
    """
    code, out = _run_git_cow(
        binary,
        [
            "copy",
            "--require-cow",
            "--json",
            str(project),
            str(destination),
        ],
    )
    if code != 0:
        return False, _last_line(out, f"git-cow copy exited {code}")
    # ``git-cow copy`` carries the repository's ``info/exclude`` across
    # with the rest of ``.git``; making that explicit keeps the two
    # copy paths honest about the same contract.
    _copy_exclude_rules(project / ".git", destination / ".git")
    return True, ""


def _materialise_independent_git(
    destination: Path, admin: Path, main_git: Path
) -> Tuple[bool, str]:
    """Give the copy its own ``.git`` DIRECTORY.

    The files are already there — ``git-cow add`` cloned them — and the
    worktree they came from has its own ``HEAD`` and ``index`` in its
    admin directory.  All that is missing is a repository of its own to
    hold them, so one is built:

    * a local clone of the main repository supplies an independent
      ``.git`` directory with its own (hard-linked, so free) object
      store and its own refs — a commit made in the copy moves the
      COPY's ref, never the project's;
    * the worktree's ``HEAD`` and ``index`` go in, so the copy's
      history and its staged state are the worktree's;
    * the repository's ``info/exclude`` and ``info/attributes`` go in,
      because they decide what git ignores, and the copy must ignore
      what the project ignores — the virtualenv the task's
      ``test_command`` runs with is excluded there and nowhere else.

    The linked worktree this came from is then unregistered, so the
    repository's worktree list does not grow with every attempt.
    """
    main_worktree = main_git.parent
    source = main_worktree if main_worktree.is_dir() else main_git
    staging = destination.with_name(destination.name + ".gittmp")
    shutil.rmtree(staging, ignore_errors=True)
    code, out = _run_git(
        [
            "clone",
            "--local",
            "--no-checkout",
            "--quiet",
            str(source),
            str(staging),
        ],
        staging.parent,
        timeout=GIT_COW_COPY_TIMEOUT_SEC,
    )
    if code != 0:
        shutil.rmtree(staging, ignore_errors=True)
        return False, (
            f"the independent .git could not be built: "
            f"{_last_line(out, f'git clone exited {code}')}"
        )
    clone_git = staging / ".git"
    try:
        for name in ("HEAD", "index"):
            source_file = admin / name
            if source_file.is_file():
                shutil.copyfile(source_file, clone_git / name)
        # The repository's own ignore rules: the copy must ignore what
        # the project ignores, or ``git clean`` takes the virtualenv
        # away from the attempt and the attempt's patch carries it.
        _copy_exclude_rules(main_git, clone_git)
        dot_git = destination / ".git"
        if dot_git.is_file():
            dot_git.unlink()
        shutil.move(str(clone_git), str(dot_git))
    except OSError as exc:
        shutil.rmtree(staging, ignore_errors=True)
        return False, (
            f"the independent .git could not be built: "
            f"{type(exc).__name__}: {exc}"
        )
    shutil.rmtree(staging, ignore_errors=True)
    # Unregister the linked worktree this came from.  Its directory
    # still holds the copied files, so ``git worktree remove`` would
    # delete them; removing the admin directory is what ``git worktree
    # prune`` does for an abandoned worktree.
    shutil.rmtree(admin, ignore_errors=True)
    return True, ""


def _copy_untracked_files(source: Path, destination: Path) -> None:
    """Copy the source's own files into the copy.

    ``git-cow add --untracked`` does this with clonefile; the fallback
    path (``git worktree add``) does not, so it is done here.  The
    files are the attempt's ENVIRONMENT — a virtualenv the task's
    ``test_command`` runs with is not in git — and they are not part of
    the change set.

    A plain copy, so it costs disk rather than blocks.  It is the rare
    path: the copy is normally made with clonefile.
    """
    paths: List[str] = []
    for extra in ([], ["--ignored"]):
        code, out = _run_git(
            [
                "ls-files",
                "--others",
                *extra,
                "--exclude-standard",
                "--directory",
            ],
            source,
        )
        if code == 0:
            paths.extend(
                line.strip() for line in out.splitlines() if line.strip()
            )
    for rel in dict.fromkeys(paths):
        src = source / rel.rstrip("/")
        dst = destination / rel.rstrip("/")
        if dst.exists():
            continue
        try:
            if src.is_dir():
                shutil.copytree(src, dst, symlinks=True)
            elif src.is_symlink() or src.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst, follow_symlinks=False)
        except OSError:
            continue


def _copy_linked_worktree(
    project: Path, destination: Path, binary: str
) -> Tuple[bool, str]:
    """Copy a LINKED WORKTREE into an independent repository.

    ``git-cow copy`` refuses a linked worktree outright, so the files
    are cloned with ``git-cow add`` (which makes a copy-on-write
    *linked* worktree at the project's HEAD, untracked files included)
    and the result is then given an independent ``.git`` of its own.

    ``git-cow add`` refuses a source whose TRACKED files are dirty.
    That is not a rare accident here: the project's tracked files are
    dirty for the moment between an attempt's landing and its
    checkpoint commit, and an attempt that starts in that window must
    not fall back to the shared tree — the shared tree is the accident
    this whole feature exists to prevent.  So plain ``git worktree
    add`` does the job instead: it reads the COMMIT and not the
    working tree, so a dirty source does not matter to it.
    """
    head = _head_sha(project)
    if not head:
        return False, "the project worktree has no HEAD commit"
    code, out = _run_git_cow(
        binary,
        [
            "-C",
            str(project),
            "add",
            "--require-cow",
            "--detach",
            "--untracked",
            str(destination),
            head,
        ],
    )
    if code != 0:
        # git-cow declined.  Plain git does the same job, and it does
        # not care what the working tree looks like.
        plain_code, plain_out = _run_git(
            ["worktree", "add", "--detach", str(destination), head],
            project,
            timeout=GIT_COW_COPY_TIMEOUT_SEC,
        )
        if plain_code != 0:
            shutil.rmtree(destination, ignore_errors=True)
            return False, (
                f"git-cow add refused ({_last_line(out, 'no detail')}) and "
                f"git worktree add failed too "
                f"({_last_line(plain_out, 'no detail')})"
            )
        _copy_untracked_files(project, destination)
    admin = linked_worktree_git_dir(destination)
    if admin is None or not admin.is_dir():
        shutil.rmtree(destination, ignore_errors=True)
        return False, (
            "the copy produced no linked worktree to start from"
        )
    main_git = _common_git_dir(admin)
    if main_git is None or not main_git.is_dir():
        shutil.rmtree(destination, ignore_errors=True)
        return False, (
            "the linked worktree's repository could not be located"
        )
    ok, detail = _materialise_independent_git(
        destination, admin, main_git
    )
    if not ok:
        shutil.rmtree(destination, ignore_errors=True)
        return False, detail
    return True, ""


def create_task_workspace(
    project_dir,
    workspace_root,
    task_id: str,
    attempt: int,
    *,
    git_cow_bin: Optional[str] = None,
) -> TaskWorkspace:
    """Copy ``project_dir`` into a private workspace for one attempt.

    Returns a :class:`TaskWorkspace`.  When ``enabled`` is ``False``
    the attempt must run in ``project_dir`` instead, and ``reason``
    says why — the caller logs it and carries on.
    """
    project = Path(project_dir)
    if not project.is_dir():
        return TaskWorkspace(
            task_id=task_id,
            attempt=attempt,
            enabled=False,
            reason=f"project dir does not exist: {project}",
        )
    mode = workspace_mode()
    if mode == "off":
        return TaskWorkspace(
            task_id=task_id,
            attempt=attempt,
            enabled=False,
            reason=(
                f"the per-attempt workspace is disabled by "
                f"{WORKSPACE_ENV}=off; the attempt runs in the project "
                "directory"
            ),
        )
    binary = resolve_git_cow_bin(git_cow_bin)
    if not binary:
        return TaskWorkspace(
            task_id=task_id,
            attempt=attempt,
            enabled=False,
            reason=(
                "git-cow is not available (looked at "
                f"{GIT_COW_BIN_ENV}, "
                f"{', '.join(GIT_COW_BIN_CANDIDATES)} and PATH); "
                "the attempt runs in the project directory"
            ),
        )

    root = Path(workspace_root)
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return TaskWorkspace(
            task_id=task_id,
            attempt=attempt,
            enabled=False,
            reason=f"workspace root is not writable ({exc}); "
            "the attempt runs in the project directory",
        )

    destination = root / (
        f"{_safe_name(task_id)}_{attempt}_{uuid.uuid4().hex[:8]}"
    )
    shape = git_shape(project)
    if shape == "repo":
        ok, detail = _copy_repo_with_git_cow(
            project, destination, binary
        )
    elif shape == "worktree":
        ok, detail = _copy_linked_worktree(
            project, destination, binary
        )
    else:
        shutil.rmtree(destination, ignore_errors=True)
        return TaskWorkspace(
            task_id=task_id,
            attempt=attempt,
            enabled=False,
            reason=(
                f"{project} is not a git repository; the attempt runs in "
                "the project directory"
            ),
        )
    if not ok:
        shutil.rmtree(destination, ignore_errors=True)
        return TaskWorkspace(
            task_id=task_id,
            attempt=attempt,
            enabled=False,
            reason=(
                f"the copy of the project tree failed ({detail}); the "
                "attempt runs in the project directory"
            ),
        )
    if not (destination / ".git").is_dir():
        shutil.rmtree(destination, ignore_errors=True)
        return TaskWorkspace(
            task_id=task_id,
            attempt=attempt,
            enabled=False,
            reason=(
                "the copy produced no independent .git directory; "
                "the attempt runs in the project directory"
            ),
        )

    head = reset_workspace_to_head(destination)
    return TaskWorkspace(
        task_id=task_id,
        attempt=attempt,
        enabled=True,
        reason="",
        path=destination,
        head=head,
    )


def workspace_patch(
    workspace: TaskWorkspace, baseline: str
) -> Tuple[str, List[str]]:
    """Export the copy's change set as a patch.

    The diff is taken against ``baseline`` — the commit the copy
    started from — and not against the copy's current ``HEAD``: a
    sub-agent that committed its own deliverable moved ``HEAD``, and
    the change set the executor has to land is the difference between
    the baseline and the *tree*, committed or not.

    Returns ``(patch_text, changed_paths)``.  An empty patch means the
    attempt changed nothing.

    Raises:
        WorkspacePatchError: when the change set could not be exported.
            An unreadable change set is NOT an empty one — see that
            class for why the difference has to be visible.
    """
    if not workspace.enabled or not workspace.path:
        return "", []
    repo = workspace.path
    # Stage everything first, so that a file the attempt CREATED is in
    # the diff — ``git diff`` does not mention untracked files.
    code, out = _run_git(["add", "-A"], repo)
    if code != 0:
        raise WorkspacePatchError(
            "the copy's change set could not be staged: "
            f"{_last_line(out, f'git add exited {code}')}"
        )
    base = baseline or workspace.head
    if not base:
        raise WorkspacePatchError(
            "the copy has no baseline commit, so its change set cannot be "
            "computed"
        )
    code, patch = _run_git(
        ["diff", "--cached", "--binary", base], repo, timeout=LANDING_TIMEOUT_SEC
    )
    if code != 0:
        raise WorkspacePatchError(
            "the copy's change set could not be exported: "
            f"{_last_line(patch, f'git diff exited {code}')}"
        )
    code, names = _run_git(
        ["diff", "--cached", "--name-only", base], repo, timeout=LANDING_TIMEOUT_SEC
    )
    if code != 0:
        raise WorkspacePatchError(
            "the copy's change set could not be listed: "
            f"{_last_line(names, f'git diff exited {code}')}"
        )
    paths = [line for line in names.splitlines() if line.strip()]
    workspace.changed_paths = paths
    workspace.patch = patch
    return patch, paths


def workspace_has_changes(workspace: TaskWorkspace) -> bool:
    """Whether the copy holds changes that are not committed.

    This is what tells a copy worth CONTINUING from a copy worth
    throwing away: a copy with nothing in it carries nothing forward,
    and a fresh copy of the project *as it is now* is a better
    baseline than a stale one.

    Never raises — a copy that cannot be read is a copy whose state
    is unknown, and "unknown" is not "has changes".
    """
    if not workspace.enabled or not workspace.path:
        return False
    code, out = _run_git(["status", "--porcelain"], Path(workspace.path))
    if code != 0:
        return False
    return bool(out.strip())


def checkpoint_workspace(
    workspace: TaskWorkspace, *, task_id: str, attempt: int
) -> str:
    """Commit the copy's current state, so the next attempt can keep it.

    A hard timeout used to throw away an hour of work.  The copy was
    destroyed when the attempt ended, and the next attempt started from
    the project's HEAD again — the same work, done twice.  This commits
    the copy's current state instead, so that the next attempt of the
    SAME task can continue from it.

    The commit lands in the COPY, which is an independent repository of
    its own, so the project's history is not touched at all.

    Returns the commit's sha, or ``""`` when there was nothing to
    commit and when the commit could not be written.  Never raises: a
    checkpoint that fails must not break the retry it was meant to
    protect.
    """
    if not workspace.enabled or not workspace.path:
        return ""
    repo = Path(workspace.path)
    # Stage everything first, so that a file the attempt CREATED is in
    # the commit — ``git diff`` does not mention untracked files.
    code, out = _run_git(["add", "-A"], repo)
    if code != 0:
        log.warning(
            "task_workspace_wip_stage_failed: %s",
            _last_line(out, f"git add exited {code}"),
        )
        return ""
    # Nothing staged means nothing to commit.  An empty commit is not
    # a checkpoint: it would only make the copy's history longer.
    code, names = _run_git(["diff", "--cached", "--name-only"], repo)
    if code != 0:
        log.warning(
            "task_workspace_wip_inspect_failed: %s",
            _last_line(names, f"git diff exited {code}"),
        )
        return ""
    if not names.strip():
        return ""
    message = (
        WIP_COMMIT_PREFIX.format(task_id=task_id)
        + " "
        + WIP_COMMIT_SUBJECT.format(attempt=attempt)
    )
    args = ["commit", "-m", message]
    # The copy may have no identity of its own — see WIP_COMMIT_NAME.
    # ``git var`` answers the question without touching anything.
    code, _out = _run_git(["var", "GIT_COMMITTER_IDENT"], repo)
    if code != 0:
        args = [
            "-c", f"user.name={WIP_COMMIT_NAME}",
            "-c", f"user.email={WIP_COMMIT_EMAIL}",
            *args,
        ]
    code, out = _run_git(args, repo)
    if code != 0:
        log.warning(
            "task_workspace_wip_commit_failed: %s",
            _last_line(out, f"git commit exited {code}"),
        )
        return ""
    code, out = _run_git(["rev-parse", "HEAD"], repo)
    if code != 0:
        log.warning(
            "task_workspace_wip_rev_parse_failed: %s",
            _last_line(out, f"git rev-parse exited {code}"),
        )
        return ""
    return out.strip()


@contextlib.contextmanager
def landing_scope(lock_file: Optional[Path] = None):
    """Hold the project tree for one short, exclusive operation.

    The project tree is ONE tree, and two attempts of one layer must
    not write into it at the same time.  The in-process lock covers the
    threads of one executor; the file lock covers a second executor
    process pointed at the same plan.

    Two operations need it, and they need it SEPARATELY:

    * landing a patch (the copy's change set into the working tree), and
    * writing the checkpoint commit (staging the landed paths and
      committing them).

    They are separate because the checkpoint commit happens after the
    attempt's verification, which can take minutes — holding a lock
    across that would serialise the whole layer.  But each of them has
    to be atomic on its own: if one attempt staged its paths while
    another staged its own, the first commit would carry the second
    attempt's files, and one task's checkpoint would record another
    task's work.
    """
    with _LANDING_LOCK:
        with contextlib.ExitStack() as stack:
            if lock_file:
                try:
                    lock_file.parent.mkdir(parents=True, exist_ok=True)
                    handle = stack.enter_context(
                        open(lock_file, "a+")  # noqa: SIM115
                    )
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                except OSError:
                    # No cross-process lock available: the in-process
                    # lock above still holds.
                    pass
            yield


def land_workspace_patch(
    project_dir,
    patch: str,
    paths: List[str],
    *,
    lock_file: Optional[Path] = None,
) -> Tuple[bool, str]:
    """Apply a workspace's patch to the project tree.

    **Serialised.**  Two attempts of one layer must not write into the
    project tree at the same time: the tree is one tree, and a patch
    applied under another patch's feet is a corrupted checkpoint.  The
    in-process lock covers the threads of one executor; the file lock
    covers a second executor process pointed at the same plan.

    Returns ``(ok, detail)``.  ``ok`` is ``False`` when the patch could
    not be applied — the caller treats that as a failed attempt, and
    the project tree is left as it was.
    """
    if not patch:
        return False, "the attempt produced no patch to land"
    project = Path(project_dir)
    with landing_scope(lock_file):
        return _apply_patch(project, patch, paths)


def _apply_patch(project: Path, patch: str, paths: List[str]) -> Tuple[bool, str]:
    """Apply the patch to the project's WORKING TREE, and to nothing else.

    Two properties are wanted here, and they are why this is a plain
    ``git apply``:

    * **Nothing is staged.**  The index of the project tree is shared
      state: a task that staged its change set there would put a
      sibling's staged change into its own checkpoint commit.  The
      commit stages exactly the paths the landing touched, so the two
      never meet.
    * **Nothing is half-applied.**  ``git apply`` checks the whole
      patch before it writes anything, so a patch that does not fit
      leaves the tree exactly as it was.  There is no conflict marker
      to clean up and no foreign change to undo.

    A patch that does not fit is a conflict with a sibling that moved
    the same file, and the answer is a failed attempt: the next
    attempt gets a fresh copy of the project as it is NOW.
    """
    return _run_git_apply(project, patch, paths, reverse=False)


def _run_git_apply(
    project: Path,
    patch: str,
    paths: List[str],
    *,
    reverse: bool,
) -> Tuple[bool, str]:
    """Run ``git apply`` on ``patch`` in ``project``; forward or reverse."""
    args = ["git", "apply"]
    if reverse:
        args.append("--reverse")
    args.append("-")
    try:
        proc = subprocess.run(
            args,
            cwd=str(project),
            input=patch,
            capture_output=True,
            text=True,
            timeout=LANDING_TIMEOUT_SEC,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, f"git apply failed to run: {type(exc).__name__}: {exc}"
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        return False, detail or f"git apply exited {proc.returncode}"
    return True, ""


def revert_workspace_patch(
    project_dir,
    patch: str,
    paths: List[str],
    *,
    lock_file: Optional[Path] = None,
) -> Tuple[bool, str]:
    """Undo a landing: put the project tree back the way it was.

    The landing applies a patch to the project tree's working tree.
    When the checkpoint commit that should have recorded that landing
    is refused — the repository's own commit-message rule rejects the
    message — the landed files would be ORPHANED: the project tree
    would hold a change set that no commit records and that no later
    commit picks up, because the later commit stages only its own
    paths.

    So the landing is undone.  ``git apply --reverse`` is the exact
    inverse of the forward application, because the forward one was
    checked against this very tree: a file the patch created is
    removed again, a file the patch deleted is put back, and a file
    the patch changed goes back to what it was.

    **Serialised**, like the landing it undoes: the project tree is
    one tree, and a revert that ran under another attempt's landing
    would undo the wrong thing.

    Returns ``(ok, detail)``.  ``ok`` is ``False`` when the revert
    could not be applied — the project tree is then left as it is,
    which is reported rather than swallowed.
    """
    if not patch:
        return False, "there is no patch to revert"
    project = Path(project_dir)
    with landing_scope(lock_file):
        return _run_git_apply(project, patch, paths, reverse=True)


def default_workspace_root(plan_dir, project_dir) -> Path:
    """Where the workspaces of one plan go.

    The plan directory's ``.pdt/task_ws/`` is the natural home: it is
    runtime state of the plan, next to the plan's other runtime state.
    It is used only when it is **outside** the project tree — a
    workspace inside the project would be copied into the next
    attempt's workspace, and swept into the next ``git add -A``.
    """
    project = Path(project_dir).resolve()
    if plan_dir:
        candidate = Path(plan_dir) / ".pdt" / "task_ws"
        try:
            resolved = candidate.resolve()
        except OSError:
            resolved = candidate
        if not _is_inside(resolved, project):
            return candidate
    return Path(tempfile.gettempdir()) / "pdt-task-ws"


def _is_inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False
