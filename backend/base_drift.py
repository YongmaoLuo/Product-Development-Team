"""Base-branch drift check — configuration, report shape, event names.

Why this module exists
----------------------
A verification round answers "does the code on this branch still
work?" — but only with respect to the branch it is standing on.  When
the branch has drifted away from its base (``main``) for weeks, the
round verifies a codebase that upstream has already moved past.  The
symptom shows up far away from the cause: a test that used to pass
now fails because the base changed the contract it depends on, and the
round reports "the feature is broken" when the feature was never
touched on this branch.

The real instance that motivated this: a verification branch sat
**53 commits behind** ``main``.  Every round it ran was measuring its
own staleness, not the work under test.

This module holds three layers:

* the **vocabulary** of the check:

  * :class:`BaseDriftConfig` — the three knobs, their safe defaults, and
    how a malformed value falls back.  The knobs come from two layers:
    the process environment, and the plan's own
    ``base_drift.json`` (see :meth:`BaseDriftConfig.from_plan_dir`).
  * :class:`BaseDriftReport` — the JSON-safe shape every outcome is
    reported in, plus the two predicates the caller needs
    (:attr:`~BaseDriftReport.event` and
    :attr:`~BaseDriftReport.blocked`).
  * :data:`EVENT_BY_STATUS` — one stable event name per status.

* the **git plumbing** that measures the drift:
  :func:`run_git`, :func:`resolve_base_ref`, :func:`count_divergence`,
  :func:`check_and_merge_base` and :func:`conflict_files`.

* the **repair task** a conflict turns into:
  :func:`build_conflict_repair_task` — a pure function over the report
  that produces the task dict.  Writing that task belongs to the
  repair channel that already exists; this module only says what the
  task is.

**The vocabulary stays pure; the git calls live below it.**  The
dataclasses and the event map never touch a repository — they can be
imported and exercised without one.  The git plumbing is a separate
layer further down this module: it shells out, it never raises, and it
turns every failure into a report instead of an exception.

Design constraints
------------------
* **A typo must not disable the check.**  Every knob falls back to its
  default instead of raising.  A base-drift check that refuses to
  start because somebody wrote ``PDT_BASE_DRIFT_MODE=repairp`` is a
  check that never runs, and the drift it exists to catch stays
  invisible — the failure mode of a mis-typed knob is "the check is
  quietly off", which is exactly the failure the check was added to
  prevent.  The same rule governs the plan's own configuration file:
  a missing file, a broken one and a key of the wrong type all fall
  back, key by key, to the layer underneath.
* **The base ref belongs to the plan, not to the deployment.**  The
  remotes and default branches of the repositories a deployment hosts
  do not agree with each other, so one environment variable cannot
  name them all.  Each plan says which base is its own
  (``plans/<plan_id>/base_drift.json``), and the environment stays the
  fallback for every plan that says nothing.  Guessing a list of
  candidate names is the alternative this rule exists to rule out: it
  would measure the wrong thing — or nothing at all — while looking
  as though it had worked.
* **The status set is closed.**  Seven statuses, seven event names.
  A status outside the set is reported as ``failed`` — the
  conservative choice, because "something went wrong" is the only
  answer that is never wrong.
* **The report shape is stable.**  ``base_ref`` and ``base_sha`` are
  always present, even when empty.  An absent key and an empty value
  mean different things to whoever reads the event log afterwards: the
  first says "nobody recorded this", the second says "there was
  nothing to record".

Status semantics
----------------
=============  ==========================================================
``none``       The branch is in sync with its base.  Nothing to do.
``merged``     The branch was behind; the base was merged in.
``conflicts``  The merge hit conflicts.  **The only blocking status.**
``dirty_tree`` The merge was refused: uncommitted work is in the way
               of it, and git named the files.  Not an error — the
               round continues.
``failed``     A git call failed.  ``stderr_excerpt`` says why.
``disabled``   The check was switched off by configuration.
``skipped``    The directory is in no git repository at all.  An
               internal condition, *not* a failure — the round
               continues.
=============  ==========================================================
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from repair_generator import format_repair_task_id, next_repair_seq_base

# ── environment knobs ──────────────────────────────────────────────────────
#
# Three knobs, all optional, all with a default that keeps the check
# enabled and read-only.  They are read from the process environment;
# `.env.example` documents them for a deployment.

ENV_ENABLED = "PDT_BASE_DRIFT_ENABLED"
"""Off switch.  ``0`` / ``false`` / ``no`` / ``off`` (any case) turn the
check off; anything else leaves it on."""

ENV_BASE = "PDT_BASE_DRIFT_BASE"
"""The base ref to compare against.  Defaults to ``origin/main``."""

ENV_MODE = "PDT_BASE_DRIFT_MODE"
"""``report`` (read-only, the default) or ``repair`` (act on the
conflicts).  Any other value falls back to ``report``."""

DEFAULT_BASE_REF = "origin/main"
DEFAULT_MODE = "report"
DEFAULT_TIMEOUT_SEC = 120

MODE_REPORT = "report"
MODE_REPAIR = "repair"
VALID_MODES = (MODE_REPORT, MODE_REPAIR)

FALSY_ENABLED_VALUES = frozenset({"0", "false", "no", "off"})
"""The spellings that turn the check off.  Anything else — including a
junk value — leaves it on, because a check that is silently disabled
by a typo is worse than a check that runs with its default
configuration."""

PLAN_CONFIG_FILENAME = "base_drift.json"
"""The name of the per-plan configuration file, inside the plan directory.

A plan lives in ``plans/<plan_id>/``; its base-drift configuration
therefore lives in ``plans/<plan_id>/base_drift.json``.

Why a file and not another environment variable: **the base ref is a
property of the repository, not of the deployment.**  A deployment may
host several plans against several repositories, and those repositories
do not agree on what their base is called — the remote may be
``origin`` or ``github``, the default branch may be ``main`` or
``master``.  One environment variable cannot carry that, and guessing
a list of candidate names would silently check the wrong thing (or
nothing at all) while looking like it worked.

So each plan states its own base, and the deployment's environment
remains the fallback for every plan that says nothing.
"""

# ── statuses ───────────────────────────────────────────────────────────────

STATUS_NONE = "none"
STATUS_MERGED = "merged"
STATUS_CONFLICTS = "conflicts"
STATUS_DIRTY_TREE = "dirty_tree"
STATUS_FAILED = "failed"
STATUS_DISABLED = "disabled"
STATUS_SKIPPED = "skipped"

ALL_STATUSES = (
    STATUS_NONE,
    STATUS_MERGED,
    STATUS_CONFLICTS,
    STATUS_DIRTY_TREE,
    STATUS_FAILED,
    STATUS_DISABLED,
    STATUS_SKIPPED,
)
"""Every status the check can report.  The set is closed."""

# ── event names ────────────────────────────────────────────────────────────

EVENT_BY_STATUS: Dict[str, str] = {
    STATUS_NONE: "base_drift_none",
    STATUS_MERGED: "base_drift_merged",
    STATUS_CONFLICTS: "base_drift_conflicts",
    STATUS_DIRTY_TREE: "base_drift_dirty_tree",
    STATUS_FAILED: "base_drift_failed",
    STATUS_DISABLED: "base_drift_disabled",
    STATUS_SKIPPED: "base_drift_skipped",
}
"""One stable event name per status.  The event log is grepped and
counted, so a name may not change meaning — ``base_drift_none`` means
"the branch was in sync" and always will."""


def _read_env(environ: Mapping[str, str], name: str) -> str:
    """Read one variable as a stripped string (missing → empty)."""
    raw = environ.get(name)
    if raw is None:
        return ""
    return str(raw).strip()


def _enabled_from_env(environ: Mapping[str, str]) -> bool:
    """``False`` only for the explicit off-switch spellings."""
    value = _read_env(environ, ENV_ENABLED)
    if not value:
        return True
    return value.lower() not in FALSY_ENABLED_VALUES


def _base_ref_from_env(environ: Mapping[str, str]) -> str:
    """The configured base ref, or the default when unset/blank."""
    return _read_env(environ, ENV_BASE) or DEFAULT_BASE_REF


def _mode_from_env(environ: Mapping[str, str]) -> str:
    """The configured mode, falling back to ``report`` when unknown.

    ``repair`` is the only mode that acts on the working tree, so an
    unrecognised value must never be handed one.
    """
    value = _read_env(environ, ENV_MODE).lower()
    return value if value in VALID_MODES else DEFAULT_MODE


@dataclass(frozen=True)
class BaseDriftConfig:
    """How the base-drift check is configured.

    The defaults are the ones a deployment gets by configuring
    nothing: the check runs, it compares against ``origin/main``, and
    it only reports — it never touches the working tree on its own.
    """

    enabled: bool = True
    base_ref: str = DEFAULT_BASE_REF
    mode: str = DEFAULT_MODE
    timeout_sec: int = DEFAULT_TIMEOUT_SEC

    @classmethod
    def from_env(
        cls, environ: Optional[Mapping[str, str]] = None
    ) -> "BaseDriftConfig":
        """Build a config from the environment.

        ``environ`` defaults to :data:`os.environ`; tests pass an
        explicit mapping so the result does not depend on the ambient
        shell.  A malformed value never raises — it falls back to the
        default.
        """
        env: Mapping[str, str] = os.environ if environ is None else environ
        return cls(
            enabled=_enabled_from_env(env),
            base_ref=_base_ref_from_env(env),
            mode=_mode_from_env(env),
        )

    @classmethod
    def from_plan_dir(
        cls,
        plan_dir: Any,
        environ: Optional[Mapping[str, str]] = None,
    ) -> "BaseDriftConfig":
        """Build a config from the environment, then let the plan's own
        file override it.

        The plan's file is ``<plan_dir>/base_drift.json`` — see
        :data:`PLAN_CONFIG_FILENAME`.  It is a JSON **object** whose
        keys are the same three knobs the environment carries:

        .. code-block:: json

            {"base_ref": "github/master", "mode": "report", "enabled": true}

        The layering is **environment first, plan file second**: the
        plan file wins, because the plan file is the more specific
        statement.  A plan that says nothing keeps exactly the
        behaviour it had before this file existed — the environment's
        value, or the default.

        **The file never raises.**  A missing file, a file that is not
        JSON, a JSON document that is not an object, a key of the wrong
        type — each of them falls back to the layer underneath, key by
        key.  This is the same stance the environment knobs take, and
        for the same reason: a typo in the configuration must not
        disable the check, and must not break the round that reads it.
        The check that quietly stops running is the failure mode this
        module exists to prevent.

        The key rules:

        * ``enabled`` — a JSON boolean.  Any other type is ignored and
          the environment's value is kept.
        * ``base_ref`` — a non-empty string.  An empty string and a
          non-string are both ignored.
        * ``mode`` — one of :data:`VALID_MODES`.  Anything else is
          ignored, so a misspelled mode falls back to the layer
          underneath rather than being handed the working tree.

        Unknown keys are ignored: a file written for a newer version of
        this module must not break an older one.
        """
        base = cls.from_env(environ)
        overrides = cls._read_plan_overrides(plan_dir)
        return cls(
            enabled=overrides.get("enabled", base.enabled),
            base_ref=overrides.get("base_ref", base.base_ref),
            mode=overrides.get("mode", base.mode),
            timeout_sec=base.timeout_sec,
        )

    @classmethod
    def _read_plan_overrides(cls, plan_dir: Any) -> Dict[str, Any]:
        """The keys the plan's own file overrides, if it has any.

        Returns an empty mapping when the file is missing, unreadable,
        not JSON, not a JSON object, or carries no usable key.  It never
        raises — every failure mode of a configuration file ends in
        "this file says nothing".
        """
        if plan_dir is None:
            return {}
        try:
            path = Path(str(plan_dir)) / PLAN_CONFIG_FILENAME
        except (TypeError, ValueError):
            return {}
        try:
            raw = path.read_text(encoding="utf-8")
        except (OSError, ValueError):
            return {}
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            return {}
        if not isinstance(data, dict):
            return {}

        overrides: Dict[str, Any] = {}

        enabled = data.get("enabled")
        if isinstance(enabled, bool):
            overrides["enabled"] = enabled

        base_ref = data.get("base_ref")
        if isinstance(base_ref, str):
            trimmed = base_ref.strip()
            if trimmed:
                overrides["base_ref"] = trimmed

        mode = data.get("mode")
        if isinstance(mode, str):
            trimmed = mode.strip().lower()
            if trimmed in VALID_MODES:
                overrides["mode"] = trimmed

        return overrides


@dataclass(frozen=True)
class BaseDriftReport:
    """What one base-drift check found.

    The field order is the order the feature talks about them in:
    the base it looked at, how far the branch drifted from it, what
    happened to the working tree, and what the caller should do about
    it.

    ``conflict_files`` holds one entry per conflicting path, shaped
    ``{"path": str, "conflict_blocks": int}`` — the path alone would
    not say whether the conflict was one line or forty.
    """

    status: str
    base_ref: str = ""
    base_sha: str = ""
    behind: int = 0
    ahead: int = 0
    head_before: str = ""
    head_after: str = ""
    merge_commit: str = ""
    conflict_files: List[Dict[str, Any]] = field(default_factory=list)
    stderr_excerpt: str = ""
    mode: str = DEFAULT_MODE
    detail: str = ""

    @property
    def event(self) -> str:
        """The event name for this report's status.

        A status outside the closed set is reported as ``failed``:
        "something went wrong" is the only answer that cannot be
        wrong.
        """
        return EVENT_BY_STATUS.get(self.status, EVENT_BY_STATUS[STATUS_FAILED])

    @property
    def blocked(self) -> bool:
        """True iff this report must stop the verification round.

        Conflicts are the only blocking outcome.  A failed git call, a
        dirty working tree and a directory that is not a work tree all
        leave the round running — the drift is reported and the round
        continues, because a check that blocks on its own problems
        would block for reasons that have nothing to do with the code
        under test.
        """
        return self.status == STATUS_CONFLICTS

    def to_dict(self) -> Dict[str, Any]:
        """JSON-safe payload for the event log.

        ``base_ref`` and ``base_sha`` are always present, even when
        empty — an absent key and an empty value mean different things
        to whoever reads the log afterwards.  The merge metadata
        (``head_before`` / ``head_after`` / ``merge_commit``) is
        included only when it carries something: a report for a branch
        that was never merged has no merge to describe.
        """
        payload: Dict[str, Any] = {
            "status": self.status,
            "base_ref": self.base_ref,
            "base_sha": self.base_sha,
            "behind": self.behind,
            "ahead": self.ahead,
            "stderr_excerpt": self.stderr_excerpt,
            "conflict_files": [
                dict(entry) if isinstance(entry, dict) else entry
                for entry in self.conflict_files
            ],
            "mode": self.mode,
            "detail": self.detail,
        }
        if self.head_before:
            payload["head_before"] = self.head_before
        if self.head_after:
            payload["head_after"] = self.head_after
        if self.merge_commit:
            payload["merge_commit"] = self.merge_commit
        return payload


# ── git plumbing ───────────────────────────────────────────────────────────
#
# Everything below shells out to git.  One rule governs the whole layer:
# **a git call never raises.**  The check exists to *report* drift; a
# check that breaks the round it runs in is worse than no check at all.
# A missing binary, a timeout and a non-zero exit all come back as a
# completed process carrying the reason in ``stderr``, and the report
# above turns that into a status.

STDERR_EXCERPT_LIMIT = 200
"""How much of git's own complaint survives into the report.

200 characters is enough to name the failing command and the ref it
tripped over; more than that is a log, not an event field."""

CONFLICT_MARKER = "<<<<<<< "
"""The first line of a conflict block.

Git writes the marker with a trailing space (``<<<<<<< HEAD``), so the
marker is matched with one — a line that merely starts with seven
angle brackets is not a conflict block.
"""


def run_git(
    project_dir: Any,
    args: Sequence[str],
    timeout_sec: int = DEFAULT_TIMEOUT_SEC,
) -> subprocess.CompletedProcess:
    """Run ``git`` inside ``project_dir`` and return the completed process.

    ``shell=False`` with an argv list: the arguments come from
    configuration, and a shell would hand them a second grammar to
    escape into.

    Never raises.  A timeout or an OS error becomes a completed
    process with a non-zero return code and the reason in ``stderr``,
    so the caller only ever asks one question — "did this git call
    work?" — and never has to catch anything.
    """
    argv = ["git", "-C", str(project_dir), *[str(arg) for arg in args]]
    env = dict(os.environ)
    # A git call that needs a credential must fail fast instead of
    # blocking on a prompt that nobody is there to answer.
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        return subprocess.run(
            argv,
            shell=False,
            text=True,
            capture_output=True,
            timeout=timeout_sec,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            argv,
            128,
            "",
            f"git {' '.join(str(arg) for arg in args)} timed out after {timeout_sec}s",
        )
    except OSError as exc:
        return subprocess.CompletedProcess(
            argv, 128, "", f"git could not be executed: {exc}"
        )


def resolve_base_ref(base_ref: str) -> str:
    """Normalise a configured base ref into the ref git should compare with.

    A ref that already names a remote (``origin/main``,
    ``upstream/main``) is used as it stands.  A bare name (``main``) is
    normalised to ``origin/main``.

    The normalisation is deliberately one-way: a bare ``main`` must
    never fall back to the *local* branch ``main``, because the local
    branch is the thing whose drift is being measured.  Comparing HEAD
    with the local ``main`` reports "no drift" on a branch that never
    fetched — exactly the blindness this check was added to remove.
    """
    ref = (base_ref or "").strip()
    if not ref:
        return DEFAULT_BASE_REF
    if "/" in ref:
        return ref
    return f"origin/{ref}"


def _excerpt(text: str, limit: int = STDERR_EXCERPT_LIMIT) -> str:
    """Git's own complaint, stripped and cut to ``limit`` characters."""
    return (text or "").strip()[:limit]


MAX_DETAIL_PATHS = 10
"""How many paths a detail line names before it says "and more"."""


def _path_list(paths: Sequence[str], limit: int = MAX_DETAIL_PATHS) -> str:
    """The paths for a detail line, cut short with an ellipsis.

    A detail line is read in an event log, so it names a handful of
    paths and — when there are more — says so with an ellipsis.  The
    count next to it is always the true one.
    """
    shown = ", ".join(list(paths)[:limit])
    if len(paths) > limit:
        shown += ", ..."
    return shown


def _never_raise(runner: Any) -> Any:
    """Wrap a git runner so that a failing subprocess never escapes.

    :func:`run_git` already turns a timeout or an OS error into a
    completed process; a runner injected by a caller — a test, or a
    caller with its own transport — need not.  The check must not
    raise either way: a drift check that breaks the round it runs in
    is worse than a drift check that reports nothing at all.
    """

    def safe(
        project_dir: Any, args: Sequence[str], timeout_sec: int
    ) -> subprocess.CompletedProcess:
        try:
            return runner(project_dir, args, timeout_sec)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return subprocess.CompletedProcess(
                ["git", *[str(arg) for arg in args]],
                128,
                "",
                f"git {' '.join(str(arg) for arg in args)} failed: {exc}",
            )

    return safe


def _git_metadata_present(path: Path) -> bool:
    """True when ``path`` carries the markers of a git repository.

    A normal clone keeps them in a ``.git`` *directory*; a linked
    worktree keeps a ``.git`` *file* that points at the real git
    directory; a bare repository — and the ``.git`` directory itself —
    carries ``HEAD``, ``objects`` and ``refs`` directly.

    The ``.git`` entry is looked up with ``lexists``: a *broken*
    symlink still says "this is meant to be a repository", and git
    will say the same thing.
    """
    if os.path.lexists(path / ".git"):
        return True
    return (
        (path / "HEAD").is_file()
        and (path / "objects").is_dir()
        and (path / "refs").is_dir()
    )


def _belongs_to_repository(project_dir: Any) -> bool:
    """True when ``project_dir`` sits inside — or is — a git repository.

    This is what separates "there is no repository here" from "git
    could not answer": both make ``git rev-parse --is-inside-work-tree``
    exit non-zero, and only the first is a fact about the directory.

    The search walks *up* from the directory, because a repository is
    reached through its ancestors — a subdirectory of a clone belongs
    to that clone.
    """
    try:
        start = Path(str(project_dir)).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return False
    for candidate in (start, *start.parents):
        if _git_metadata_present(candidate):
            return True
    return False


def _parse_status_paths(stdout: str) -> List[str]:
    """The paths in a ``git status --porcelain`` listing.

    Porcelain v1 prints two status characters, a space and the path:
    ``"?? untracked.txt"``, ``" M changed.txt"``.  Everything after the
    status columns is kept as it stands — a rename is printed as
    ``"R  old -> new"``, and splitting that further would throw away
    information the caller may want.
    """
    paths: List[str] = []
    for line in (stdout or "").splitlines():
        if not line.strip():
            continue
        paths.append(line[3:] if len(line) > 3 else line.strip())
    return paths


class _DirtyPaths(List[str]):
    """The paths that make the working tree dirty.

    A plain list, with one addition: ``stderr`` carries git's own
    complaint when the **status command itself** failed.  An empty list
    then means "the working tree is clean" only while ``stderr`` is
    empty — a status command that failed must never be read as "clean",
    because the next step would merge into a tree nobody inspected.
    """

    def __init__(self, paths: Sequence[str] = (), stderr: str = "") -> None:
        super().__init__(paths)
        self.stderr = stderr


def _dirty_paths(
    project_dir: Any,
    timeout_sec: int = DEFAULT_TIMEOUT_SEC,
    git_runner: Any = None,
) -> List[str]:
    """The paths that make the working tree dirty.

    An empty list means the working tree is clean — *unless* the
    returned list carries a ``stderr``: then the status command failed
    and the tree was never inspected at all.  The two cases look the
    same to a caller that only looks at the paths, which is exactly
    why they must not be the same value.
    """
    runner = run_git if git_runner is None else git_runner
    completed = _never_raise(runner)(
        project_dir, ["status", "--porcelain"], timeout_sec
    )
    if completed.returncode != 0:
        return _DirtyPaths(
            stderr=_excerpt(
                completed.stderr or completed.stdout or "git status failed"
            )
        )
    return _DirtyPaths(_parse_status_paths(completed.stdout))


def _split_ref(resolved_ref: str) -> tuple:
    """Split a resolved base ref into ``(remote, branch)``.

    ``origin/main`` is fetched as ``git fetch origin main``: everything
    before the first slash names the remote, everything after it names
    the branch.  A resolved ref always carries a slash —
    :func:`resolve_base_ref` guarantees it — but a ref that somehow
    does not is passed on whole, which git rejects loudly instead of
    quietly fetching the wrong thing.
    """
    ref = (resolved_ref or "").strip()
    if "/" not in ref:
        return ref, ""
    remote, branch = ref.split("/", 1)
    return remote, branch


def _head_sha(
    project_dir: Any,
    timeout_sec: int = DEFAULT_TIMEOUT_SEC,
    git_runner: Any = None,
) -> str:
    """The SHA ``HEAD`` points at, or ``""`` when it cannot be read.

    It is the anchor of the merge: the commit before it and the commit
    after it are what makes "the base was merged in" a statement about
    the repository rather than about the check's own bookkeeping.
    """
    runner = run_git if git_runner is None else git_runner
    completed = _never_raise(runner)(project_dir, ["rev-parse", "HEAD"], timeout_sec)
    if completed.returncode != 0:
        return ""
    lines = (completed.stdout or "").strip().splitlines()
    return lines[0].strip() if lines else ""


def _current_branch(
    project_dir: Any,
    timeout_sec: int = DEFAULT_TIMEOUT_SEC,
    git_runner: Any = None,
) -> str:
    """The branch the working tree is on, or ``HEAD`` when unknown.

    The name is only used to label the merge commit.  When it cannot
    be read the merge still happens — a merge commit that says
    ``HEAD`` is a smaller problem than no merge at all.
    """
    runner = run_git if git_runner is None else git_runner
    completed = _never_raise(runner)(
        project_dir, ["rev-parse", "--abbrev-ref", "HEAD"], timeout_sec
    )
    if completed.returncode != 0:
        return "HEAD"
    return (completed.stdout or "").strip() or "HEAD"


def _resolve_base_commit(
    project_dir: Any,
    resolved_ref: str,
    runner: Any,
    timeout_sec: int,
) -> tuple:
    """Return ``(sha, stderr)`` for the resolved base ref.

    An empty sha with a non-empty stderr means "the ref does not
    resolve".  The ``^{commit}`` suffix asks git for a commit
    specifically, so a tag pointing at a tree is not mistaken for one.
    """
    completed = runner(
        project_dir,
        ["rev-parse", "--verify", f"{resolved_ref}^{{commit}}"],
        timeout_sec,
    )
    if completed.returncode != 0:
        return "", _excerpt(completed.stderr or completed.stdout or "")
    lines = (completed.stdout or "").strip().splitlines()
    sha = lines[0].strip() if lines else ""
    if not sha:
        return "", _excerpt(
            completed.stderr or f"git rev-parse returned no commit for {resolved_ref}"
        )
    return sha, ""


def _parse_counts(stdout: str) -> Optional[tuple]:
    """Parse the two numbers ``rev-list --left-right --count`` prints."""
    parts = (stdout or "").strip().split()
    if len(parts) < 2:
        return None
    try:
        return int(parts[0]), int(parts[1])
    except ValueError:
        return None


def _divergence(
    project_dir: Any,
    resolved_ref: str,
    runner: Any,
    timeout_sec: int,
) -> tuple:
    """Return ``(behind, ahead, base_sha, stderr)`` for the base ref.

    The base is resolved first: without a commit to compare against
    there is no count to report, and a count of zero would read as
    "no drift" — the one answer that must never be guessed.
    """
    base_sha, stderr = _resolve_base_commit(
        project_dir, resolved_ref, runner, timeout_sec
    )
    if stderr:
        return 0, 0, "", stderr

    completed = runner(
        project_dir,
        ["rev-list", "--left-right", "--count", f"HEAD...{resolved_ref}"],
        timeout_sec,
    )
    if completed.returncode != 0:
        return (
            0,
            0,
            base_sha,
            _excerpt(completed.stderr or completed.stdout or ""),
        )

    counts = _parse_counts(completed.stdout)
    if counts is None:
        return (
            0,
            0,
            base_sha,
            _excerpt(
                completed.stdout
                or f"unexpected rev-list output for {resolved_ref}"
            ),
        )

    # ``git rev-list --left-right --count HEAD...<base>`` prints the
    # LEFT side first.  The left side of ``HEAD...<base>`` is HEAD, so
    # the first column counts the commits only HEAD has — that is
    # *ahead* — and the second column counts the commits only the base
    # has — that is *behind*.
    ahead, behind = counts
    return behind, ahead, base_sha, ""


def count_divergence(
    project_dir: Any,
    base_ref: str,
    *,
    timeout_sec: int = DEFAULT_TIMEOUT_SEC,
    git_runner: Any = None,
) -> tuple:
    """How far ``HEAD`` has drifted from ``base_ref``.

    Returns ``(behind, ahead, stderr)``.  The base ref is resolved
    first, so a bare name is compared against its remote-tracking ref.

    ``stderr`` is empty when the counts are meaningful and carries
    git's complaint (cut to 200 characters) when they are not; a failed
    count answers ``(0, 0)`` rather than a number nobody should trust.
    """
    runner = run_git if git_runner is None else git_runner
    resolved = resolve_base_ref(base_ref)
    behind, ahead, _base_sha, stderr = _divergence(
        project_dir, resolved, runner, timeout_sec
    )
    return behind, ahead, stderr


def _repo_toplevel(
    project_dir: Any,
    timeout_sec: int,
    runner: Any,
) -> str:
    """The root of the work tree, or ``""`` when it cannot be read.

    Git prints the paths of a diff relative to the top of the work
    tree, so that is where a conflicted file has to be read from.  An
    empty answer leaves the caller with the project directory as the
    only other candidate — the paths are then looked for in both
    places.
    """
    completed = runner(project_dir, ["rev-parse", "--show-toplevel"], timeout_sec)
    if completed.returncode != 0:
        return ""
    return (completed.stdout or "").strip()


def _count_conflict_blocks(project_dir: Any, toplevel: str, path: str) -> int:
    """How many conflict blocks one conflicted file holds.

    A conflict block starts at a ``<<<<<<< `` marker line.  The count
    is taken from the working tree, where the markers are — which is
    why it has to be taken *before* the merge is aborted: afterwards
    the markers are gone and every file would count as zero.

    A file that cannot be read — a binary one, or one that was deleted
    on one side — counts as zero blocks.  The path is still reported:
    the file is still unmerged, and hiding it would hide a conflict the
    operator still has to resolve.
    """
    candidates: List[Path] = []
    if toplevel:
        candidates.append(Path(toplevel) / path)
    candidates.append(Path(project_dir) / path)
    for candidate in candidates:
        try:
            text = candidate.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            continue
        return sum(
            1 for line in text.splitlines() if line.startswith(CONFLICT_MARKER)
        )
    return 0


def conflict_files(
    project_dir: Any,
    *,
    timeout_sec: int = DEFAULT_TIMEOUT_SEC,
    git_runner: Any = None,
) -> List[Dict[str, Any]]:
    """The paths a conflicted merge left unmerged, with their block counts.

    One entry per path, shaped ``{"path": str, "conflict_blocks": int}``.
    The path alone would not say whether the conflict was one line or
    forty.

    The paths are read **NUL separated** (``git diff --name-only
    --diff-filter=U -z``): a path with a space in it has to survive
    the trip in one piece, and a line-separated listing cannot promise
    that.

    Never raises.  A listing that cannot be read answers an empty list:
    "no unmerged path was found" and "the unmerged paths could not be
    found" must not look alike to the caller — the caller decides what
    an empty list means, it never guesses.
    """
    runner = _never_raise(run_git if git_runner is None else git_runner)
    completed = runner(
        project_dir,
        ["diff", "--name-only", "--diff-filter=U", "-z"],
        timeout_sec,
    )
    if completed.returncode != 0:
        return []
    paths = [path for path in (completed.stdout or "").split("\0") if path]
    if not paths:
        return []
    toplevel = _repo_toplevel(project_dir, timeout_sec, runner)
    return [
        {
            "path": path,
            "conflict_blocks": _count_conflict_blocks(project_dir, toplevel, path),
        }
        for path in paths
    ]


def _conflict_complaint(completed: subprocess.CompletedProcess) -> str:
    """Git's complaint about a conflicted merge, without the progress.

    Git prints ``Auto-merging <path>`` while it works and the complaint
    itself — ``CONFLICT (content): Merge conflict in <path>`` — when it
    cannot finish.  The excerpt exists to name the failure, so the
    progress lines are dropped and the complaint is kept, cut to 200
    characters.
    """
    lines: List[str] = []
    for part in (completed.stderr or "", completed.stdout or ""):
        for line in part.splitlines():
            if not line.strip():
                continue
            if line.startswith("Auto-merging"):
                continue
            lines.append(line)
    return _excerpt("\n".join(lines))


DIRTY_REFUSAL_MARKERS = (
    "would be overwritten by",
)
"""The phrase that marks a git complaint as a dirty-tree refusal.

Git refuses a merge that would overwrite uncommitted work, and it
always says it the same way — "… would be overwritten by merge" —
whether the blocking files are locally modified or untracked.  Matching
that tail catches both refusals and nothing else: no other complaint
git prints contains it.
"""


def _dirty_refusal_paths(complaint: str) -> Optional[List[str]]:
    """The paths git named when it refused to merge over a dirty tree.

    A refusal is not a conflict.  A conflict means two histories
    disagree and somebody has to resolve it; a refusal means the
    **working tree** disagrees with the merge — there is uncommitted
    work in the way, and git will not touch it::

        error: Your local changes to the following files would be
        overwritten by merge:
        \ta.txt
        Please commit your changes or stash them before you merge.

    Both end in a non-zero exit code, so the exit code alone cannot
    tell them apart — only git's own complaint can.

    The three answers are deliberately different values:

    * ``None`` — this is **not** a refusal.  The caller goes on looking
      for a conflict, or for a plain failure.
    * ``[]`` — git refused but named no path.  Still a refusal, and
      still the caller's to report; only the names are missing.
    * a list of paths — the files git named, in the order it named
      them.

    "Not a refusal" and "a refusal without names" must not look alike:
    they send the caller down different paths, and collapsing them
    would let a dirty tree be reported as a conflict.

    The paths sit on the lines right below the complaint's head, each
    one indented by a tab.  The first line that is not indented ends
    the list.

    This function only reads: it runs no git and touches no working
    tree.  The complaint is the whole input.
    """
    if not complaint:
        return None
    lines = complaint.splitlines()
    head = None
    for index, line in enumerate(lines):
        if any(marker in line for marker in DIRTY_REFUSAL_MARKERS):
            head = index
            break
    if head is None:
        return None
    paths: List[str] = []
    for line in lines[head + 1:]:
        if not line.startswith("\t"):
            break
        path = line[1:].strip()
        if path:
            paths.append(path)
    return paths


WORK_TREE_ALIGNED = "aligned"
"""The directory is inside a git work tree — there is a tree here."""

WORK_TREE_BROKEN = "broken"
"""The directory is **not** a work tree (a bare repository, or ``.git``)."""

WORK_TREE_NO_REPOSITORY = "no_repository"
"""The directory belongs to no repository at all — there is no tree here."""

WORK_TREE_UNKNOWN = "unknown"
"""git could not answer, and the directory does belong to a repository."""


def classify_work_tree(
    project_dir: Any,
    inside: Optional[subprocess.CompletedProcess] = None,
    timeout_sec: int = DEFAULT_TIMEOUT_SEC,
    git_runner: Any = None,
) -> str:
    """What kind of tree is this directory?  One answer, one meaning.

    This is the **single** place that decides it.  The base-drift check
    and every caller that has to answer the same question use this
    function, so there is exactly one rule in the codebase and not one
    rule per caller.

    Four answers:

    * ``aligned`` — git answered and the directory **is** inside a work
      tree;
    * ``broken`` — git answered and the directory is **not** a work
      tree (a bare repository, or the ``.git`` directory itself);
    * ``no_repository`` — git could not answer **and** the directory
      belongs to no repository at all: neither itself nor any ancestor
      of it carries the markers of one.  There is no branch and no
      base here, so there is nothing to be stale;
    * ``unknown`` — git could not answer and the directory **does**
      belong to a repository (a missing git binary, a timeout, a
      refused repository, broken metadata).  The tree is a git tree (or
      should be) and nothing proves it is aligned.

    The decision is made from git's **exit code** and from the
    filesystem, never from git's own wording: a git that speaks
    another language says "not a git repository" in that language, and
    a gate that reads English would refuse the very case it is
    supposed to let through.

    ``inside`` is the completed ``git rev-parse --is-inside-work-tree``
    process, when the caller already has one — the caller may run git
    with a budget of its own.  When it is ``None``, git is run here.
    """
    if inside is None:
        runner = run_git if git_runner is None else git_runner
        inside = runner(
            project_dir, ["rev-parse", "--is-inside-work-tree"], timeout_sec
        )
    if inside.returncode == 0:
        # git answered.  The answer is "you are inside a work tree" or
        # "you are not" (a bare repository, or the ``.git`` directory
        # itself) — and the second one is a tree that is not there.
        if (inside.stdout or "").strip() == "true":
            return WORK_TREE_ALIGNED
        return WORK_TREE_BROKEN
    if _belongs_to_repository(project_dir):
        # git could not answer, and there *is* a repository here: the
        # git call failed.
        return WORK_TREE_UNKNOWN
    # No repository anywhere up the tree: there is no tree here, and
    # that is a fact about the directory rather than a failure.
    return WORK_TREE_NO_REPOSITORY


def _work_tree_report(
    project_dir: Any,
    inside: subprocess.CompletedProcess,
    inside_stdout: str,
    resolved: str,
    mode: str,
) -> Optional[BaseDriftReport]:
    """The report for a ``rev-parse`` that did not say "true".

    Two very different things hide behind one non-zero exit: the
    directory is not in a repository (a fact about the directory) and
    the git call itself did not work (a fact about the machine).  Only
    the second one is a failure, and only the second one has a
    complaint worth quoting.

    The two used to be the same report — ``skipped``, with an empty
    excerpt and a fixed sentence standing in for git's own words.  A
    checkout whose git was missing, timing out or broken then looked
    exactly like a directory with nothing to check, and the event log
    said "nothing to do" where the truth was "the check could not
    run".

    The classification itself belongs to :func:`classify_work_tree` —
    this function only turns that answer into a report.

    ``None`` means "this *is* a work tree — carry on".
    """
    state = classify_work_tree(project_dir, inside)
    if state == WORK_TREE_NO_REPOSITORY:
        # No repository anywhere up the tree: there is nothing to check
        # here, and that is a fact about the directory rather than a
        # failure.  The round continues.
        return BaseDriftReport(
            status=STATUS_SKIPPED,
            base_ref=resolved,
            mode=mode,
            detail=f"{project_dir} is not a git work tree",
        )

    if state == WORK_TREE_UNKNOWN:
        # git could not answer, and there *is* a repository here: the
        # git call failed.  A missing binary, a timeout and a broken
        # ``.git`` all end up here — and all of them used to be
        # reported as "not a work tree", with git's complaint thrown
        # away.  The complaint is the whole point of the event: it is
        # what says what is actually wrong.
        return BaseDriftReport(
            status=STATUS_FAILED,
            base_ref=resolved,
            mode=mode,
            stderr_excerpt=(
                _excerpt(inside.stderr)
                or _excerpt(inside.stdout)
                or (
                    "git rev-parse --is-inside-work-tree exited with "
                    f"code {inside.returncode}"
                )
            ),
            detail=(
                "git rev-parse --is-inside-work-tree failed for "
                f"{project_dir}"
            ),
        )

    # git answered, and the answer was "not a work tree".  git knows the
    # directory — it says the directory is not a work tree (a bare
    # repository, for instance).  That is not "there is nothing to
    # check": the check merges a base *into a work tree*, and there is
    # none here.
    #
    # ``WORK_TREE_ALIGNED`` cannot reach this branch — the one caller
    # of this function only calls it when git did **not** say "true" —
    # and it is folded in here anyway, because "git answered" is what
    # this report is about.
    return BaseDriftReport(
        status=STATUS_FAILED,
        base_ref=resolved,
        mode=mode,
        stderr_excerpt=(
            _excerpt(inside.stderr)
            or (
                "git rev-parse --is-inside-work-tree reported "
                f"'{inside_stdout}' instead of 'true'"
            )
        ),
        detail=(
            "git rev-parse --is-inside-work-tree did not report a "
            f"work tree for {project_dir}"
        ),
    )


MISSING_REVISION_MARKER = "Needed a single revision"
"""Git's own wording when a rev names no single revision.

``git rev-parse --verify <ref>^{commit}`` fails with exactly this when
the ref does not exist.  It is the one failure this module can do
something useful about: the base ref is a *name*, and the repository
knows which names it has.
"""

REMOTE_REF_PREFIX = "refs/remotes/"
"""Where git keeps the remote-tracking refs.  Stripped off to get the
short name a ``base_ref`` is written with."""


def _remote_names(
    project_dir: Any,
    timeout_sec: int,
    runner: Any,
) -> List[str]:
    """The remotes this repository has configured.

    Read from the repository rather than guessed: a repository whose
    remote is called ``github`` cannot be served by a check that
    assumes ``origin``.
    """
    completed = runner(project_dir, ["remote"], timeout_sec)
    if completed.returncode != 0:
        return []
    return [
        line.strip()
        for line in (completed.stdout or "").splitlines()
        if line.strip()
    ]


def _remote_tracking_refs(
    project_dir: Any,
    timeout_sec: int,
    runner: Any,
) -> List[str]:
    """The remote-tracking refs this repository knows about.

    ``origin/HEAD`` is a pointer to another ref, not a base anybody can
    merge, so it is left out — what is left is a list of names that
    could really be compared against.

    The **full** refname is asked for and the prefix is stripped here
    rather than in the format string: ``%(refname:short)`` shortens
    ``refs/remotes/github/HEAD`` to plain ``github``, which would look
    like a remote name and would slip past the ``/HEAD`` filter.
    """
    completed = runner(
        project_dir,
        ["for-each-ref", "--format=%(refname)", "refs/remotes"],
        timeout_sec,
    )
    if completed.returncode != 0:
        return []
    refs: List[str] = []
    for line in (completed.stdout or "").splitlines():
        full = line.strip()
        if not full.startswith(REMOTE_REF_PREFIX):
            continue
        name = full[len(REMOTE_REF_PREFIX):]
        if not name or name.endswith("/HEAD"):
            continue
        refs.append(name)
    return refs


def _base_ref_hint(
    project_dir: Any,
    timeout_sec: int,
    runner: Any,
) -> str:
    """A readable hint about which base ref this repository can use.

    Never raises and never decides: the remotes and the
    remote-tracking refs are read from the repository, and the hint
    *lists* them rather than picking one.  Choosing is the plan's
    business — a hint that silently picked a remote would be the
    guessing this whole feature exists to avoid.

    Returns an empty string when the repository says nothing, so the
    caller can append it unconditionally.
    """
    remotes = _remote_names(project_dir, timeout_sec, runner)
    refs = _remote_tracking_refs(project_dir, timeout_sec, runner)
    if not remotes and not refs:
        return (
            "; this repository has no remote configured, so there is no "
            "base ref to compare against"
        )

    parts: List[str] = []
    if remotes:
        parts.append("the remotes here are: " + ", ".join(remotes))
    if refs:
        parts.append("the remote-tracking refs here are: " + ", ".join(refs))
        example = refs[0]
    else:
        example = f"{remotes[0]}/<branch>"
    parts.append(
        f"a base_ref must name one of them (for example {example})"
    )
    parts.append(
        "and it can be set per plan in plans/<plan_id>/base_drift.json"
    )
    return "; " + "; ".join(parts)


def _resolution_hint(
    project_dir: Any,
    stderr: str,
    timeout_sec: int,
    runner: Any,
) -> str:
    """The hint to append when the base ref simply does not exist.

    Empty for every other git complaint: a timeout or a missing binary
    says nothing about which base ref the plan should use.
    """
    if MISSING_REVISION_MARKER not in (stderr or ""):
        return ""
    return _base_ref_hint(project_dir, timeout_sec, runner)


def check_and_merge_base(
    project_dir: Any,
    *,
    config: Optional[BaseDriftConfig] = None,
    git_runner: Any = None,
) -> BaseDriftReport:
    """Compare ``HEAD`` with the configured base and report the drift.

    Never raises.  The outcomes, in the order they are decided:

    ``disabled``   the check is switched off — no git call at all,
    ``skipped``    the directory is in no git repository at all — a
                   fact about the directory, not a failure,
    ``failed``     the base ref does not resolve, or a git call failed
                   (a missing binary, a timeout, a broken ``.git``).
                   Git's own complaint is in ``stderr_excerpt``,
    ``none``       the branch is in sync with its base — nothing to do.
                   The base is read again after the fetch, so a base
                   that caught up with ``HEAD`` while the fetch was
                   running lands here too,
    ``conflicts``  the merge left unmerged paths behind — the only
                   blocking outcome.  The conflicting files are listed
                   with their block counts, and the merge attempt is
                   aborted, so the working tree is clean again,
    ``dirty_tree`` the merge was **refused**: uncommitted work is in
                   the way of it.  Git names the files, and the report
                   names them too.  Nothing was merged and nothing was
                   started — the round continues,
    ``merged``     the base was merged into the branch; the report
                   carries the merge commit and the HEAD before and
                   after it.

    A branch that is *behind* its base is measured here; merging it in
    takes a fetch that works and a merge that works.  Every one of
    those two can fail, and every failure is reported with git's own
    complaint rather than guessed at.

    A working tree with uncommitted changes is **not** a reason to
    skip the merge.  Git knows whether that work is in the way of the
    merge, and it says so in its own words when it is; the merge is
    therefore attempted and git decides.  Work the merge does not
    touch is left exactly as it was.
    """
    cfg = BaseDriftConfig.from_env() if config is None else config
    runner = _never_raise(run_git if git_runner is None else git_runner)
    timeout_sec = cfg.timeout_sec

    if not cfg.enabled:
        return BaseDriftReport(
            status=STATUS_DISABLED,
            base_ref=cfg.base_ref,
            mode=cfg.mode,
            detail="the base-drift check is switched off by configuration",
        )

    resolved = resolve_base_ref(cfg.base_ref)

    inside = runner(
        project_dir, ["rev-parse", "--is-inside-work-tree"], timeout_sec
    )
    inside_stdout = (inside.stdout or "").strip()
    if inside.returncode != 0 or inside_stdout != "true":
        work_tree = _work_tree_report(
            project_dir, inside, inside_stdout, resolved, cfg.mode
        )
        if work_tree is not None:
            return work_tree

    behind, ahead, base_sha, stderr = _divergence(
        project_dir, resolved, runner, timeout_sec
    )
    if stderr:
        return BaseDriftReport(
            status=STATUS_FAILED,
            base_ref=resolved,
            base_sha=base_sha,
            behind=behind,
            ahead=ahead,
            stderr_excerpt=stderr,
            mode=cfg.mode,
            detail=(
                f"could not compare HEAD with {resolved}"
                + _resolution_hint(project_dir, stderr, timeout_sec, runner)
            ),
        )

    if behind == 0:
        return BaseDriftReport(
            status=STATUS_NONE,
            base_ref=resolved,
            base_sha=base_sha,
            behind=0,
            ahead=ahead,
            mode=cfg.mode,
            detail=f"HEAD is in sync with {resolved}",
        )

    # ── the branch is behind its base ──
    #
    # The working tree does not have to be clean to merge into it.
    # Git refuses a merge only when the uncommitted work is *in the
    # way* — when the merge would overwrite it — and it refuses in its
    # own words, naming the files.  So the tree is asked about, not
    # judged: the merge is attempted and git decides.  Uncommitted work
    # that the merge does not touch survives it untouched, and a branch
    # that really is behind does not stay behind for the sake of a file
    # nobody touched.

    dirty = _dirty_paths(project_dir, timeout_sec, runner)
    if dirty.stderr:
        # The status command itself failed.  This is *not* "the tree is
        # clean": nobody looked at the tree, so nothing may be merged.
        return BaseDriftReport(
            status=STATUS_FAILED,
            base_ref=resolved,
            base_sha=base_sha,
            behind=behind,
            ahead=ahead,
            stderr_excerpt=dirty.stderr,
            mode=cfg.mode,
            detail="could not read the working tree status",
        )

    # ── fetch the base ──
    #
    # The remote and the branch come from the *resolved* ref, so a
    # bare ``main`` is fetched from ``origin`` — never from a local
    # branch of the same name, which is the very thing whose drift is
    # being measured.

    remote, branch = _split_ref(resolved)
    fetched = runner(project_dir, ["fetch", remote, branch], timeout_sec)
    if fetched.returncode != 0:
        return BaseDriftReport(
            status=STATUS_FAILED,
            base_ref=resolved,
            base_sha=base_sha,
            behind=behind,
            ahead=ahead,
            stderr_excerpt=_excerpt(fetched.stderr or fetched.stdout or ""),
            mode=cfg.mode,
            detail=f"could not fetch {branch} from {remote}",
        )

    # ── read the base again ──
    #
    # The fetch may have moved the base, and the drift measured before
    # it is then a statement about a commit that is no longer the base.
    # So the base is resolved *again* — with the same normalisation, so
    # a bare ``main`` still means ``origin/main`` and never the local
    # branch of the same name — and the drift is counted again.
    #
    # A base that caught up with HEAD leaves nothing to merge: the
    # branch is in sync after all, and merging anyway would put a merge
    # commit into a branch that had nothing to merge.

    resolved = resolve_base_ref(cfg.base_ref)
    behind, ahead, base_sha, stderr = _divergence(
        project_dir, resolved, runner, timeout_sec
    )
    if stderr:
        return BaseDriftReport(
            status=STATUS_FAILED,
            base_ref=resolved,
            base_sha=base_sha,
            behind=behind,
            ahead=ahead,
            stderr_excerpt=stderr,
            mode=cfg.mode,
            detail=(
                f"could not compare HEAD with {resolved} after the fetch"
                + _resolution_hint(project_dir, stderr, timeout_sec, runner)
            ),
        )

    if behind == 0:
        return BaseDriftReport(
            status=STATUS_NONE,
            base_ref=resolved,
            base_sha=base_sha,
            behind=0,
            ahead=ahead,
            mode=cfg.mode,
            detail=f"HEAD is in sync with {resolved}",
        )

    # ── merge the base in ──
    #
    # The merge names the base *commit*, not the ref: a ref that moves
    # under a concurrent fetch would merge something else than the
    # base this report is about.

    head_before = _head_sha(project_dir, timeout_sec, runner)
    merge_message = (
        f"Merge {resolved} into {_current_branch(project_dir, timeout_sec, runner)}"
    )
    merged = runner(
        project_dir,
        ["merge", "--no-ff", "-m", merge_message, base_sha],
        timeout_sec,
    )
    if merged.returncode != 0:
        # ── did git refuse to start the merge? ──
        #
        # A refusal is not a conflict.  Git refuses when the merge would
        # overwrite uncommitted work, and it says so in its own words,
        # naming the files that are in the way.  Nothing was merged and
        # nothing was started: there is no MERGE_HEAD, no unmerged
        # path, and nothing to abort.
        #
        # So the refusal is read *first*, before the conflict lookup:
        # a conflict lookup would find nothing (a refusal leaves no
        # unmerged path behind) and an abort would fail (a refusal
        # never wrote a MERGE_HEAD).  Reading the refusal first is
        # what keeps the two failures apart.
        complaint = merged.stderr or merged.stdout or ""
        refusal_paths = _dirty_refusal_paths(complaint)
        if refusal_paths is not None:
            # Git named the files that are in the way; when it named
            # none — git's single-file variants carry no tab-indented
            # list — the working tree is asked which files are dirty.
            paths = list(refusal_paths) or list(
                _dirty_paths(project_dir, timeout_sec, runner)
            )
            if paths:
                return BaseDriftReport(
                    status=STATUS_DIRTY_TREE,
                    base_ref=resolved,
                    base_sha=base_sha,
                    behind=behind,
                    ahead=ahead,
                    head_before=head_before,
                    stderr_excerpt=_excerpt(complaint),
                    mode=cfg.mode,
                    detail=(
                        f"the working tree has {len(paths)} uncommitted "
                        f"change(s) ({_path_list(paths)}) that {resolved} "
                        f"would overwrite; {resolved} was not merged"
                    ),
                )
            # The complaint carried the marker, but there is nothing
            # uncommitted in the tree that a merge could overwrite:
            # there is no dirty tree to report, so this goes on to be
            # an ordinary failure like any other.

        # A failed merge comes in two kinds.  Only one of them leaves
        # unmerged paths behind; the others leave nothing behind and
        # must not be dressed up as a conflict — a conflict stops the
        # round, a failed merge that is not a conflict does not.
        conflicts = conflict_files(
            project_dir, timeout_sec=timeout_sec, git_runner=runner
        )
        if conflicts:
            # ── the merge conflicts ──
            #
            # The conflicting files are listed, and the merge is then
            # aborted: the abort rolls back *this* merge attempt and
            # nothing else — the branch keeps its own commits and stays
            # where it was, so the next round runs into the same
            # conflict again until somebody resolves it.  The check
            # keeps no memory of the attempt: a conflict that was
            # reported once is still a conflict.
            #
            # The block counts were taken *before* the abort, while
            # the markers were still in the files.
            aborted = runner(project_dir, ["merge", "--abort"], timeout_sec)
            detail = (
                f"{resolved} could not be merged: {len(conflicts)} file(s) "
                f"conflict"
            )
            if aborted.returncode != 0:
                detail += (
                    "; the merge could not be aborted: "
                    + _excerpt(aborted.stderr or aborted.stdout or "")
                )
            return BaseDriftReport(
                status=STATUS_CONFLICTS,
                base_ref=resolved,
                base_sha=base_sha,
                behind=behind,
                ahead=ahead,
                head_before=head_before,
                conflict_files=conflicts,
                stderr_excerpt=_conflict_complaint(merged),
                mode=cfg.mode,
                detail=detail,
            )
        return BaseDriftReport(
            status=STATUS_FAILED,
            base_ref=resolved,
            base_sha=base_sha,
            behind=behind,
            ahead=ahead,
            stderr_excerpt=_excerpt(merged.stderr or merged.stdout or ""),
            mode=cfg.mode,
            detail=f"{resolved} could not be merged",
        )

    # The base was merged in.  The merge commit is the HEAD the merge
    # left behind — unless the merge reported success without moving
    # HEAD, in which case there is no merge commit to name and the
    # field stays empty.
    head_after = _head_sha(project_dir, timeout_sec, runner)
    merge_commit = head_after if head_after and head_after != head_before else ""

    return BaseDriftReport(
        status=STATUS_MERGED,
        base_ref=resolved,
        base_sha=base_sha,
        behind=behind,
        ahead=ahead,
        head_before=head_before,
        head_after=head_after,
        merge_commit=merge_commit,
        mode=cfg.mode,
        detail=f"{resolved} was merged into the branch",
    )


# ── repair tasks ───────────────────────────────────────────────────────────
#
# In ``repair`` mode a conflict is not merely reported: it is turned
# into one executable task.  The builder below is a **pure function** —
# a report goes in, a task dict comes out, and nothing is written.  The
# repair channel that already exists owns persistence; a second owner
# for one row is a second set of rules for it.

BASE_DRIFT_VP_ID = "__base_drift__"
"""The verification point a base-drift conflict is filed under.

The drift is not a verification point of its own — it is a property of
the branch the round stands on.  The repair task still has to name the
point it repairs, and ``__base_drift__`` is the name that says "the
base moved, not the code under test".
"""

REPAIR_TASK_GROUP = "repair"
"""The group a base-drift repair task belongs to.

The executor recognises a repair task by its ``repair-r<round>-<seq>``
id shape and, as a fallback, by a group that starts with ``repair``.
A task under any other group is a task the executor does not pick up.
"""

REPAIR_TASK_PRIORITY = "P0"
"""A conflict with the base blocks the whole round, so its repair is
the most urgent task in the queue."""

BASE_DRIFT_MERGE_SCENE = "base_drift_merge"
"""The provider-routing scene a base-drift merge runs under.

Merging a base is a different kind of work from fixing product code:
it wants a different budget of attention and, when it fails, a
different response.  Giving it its own scene is what makes that
possible.

Only the **name** lives here.  Which tier the scene resolves to is a
configuration decision (``provider_routing.yaml``), so re-tiering the
merge is a config change and not a code change — a tier literal in this
module would silently override the operator's configuration.
"""

BASE_MERGE_TASK_TYPE = "任务类型: base 合并"
"""The line that marks a repair task as a **base merge**.

A base-merge repair task's deliverable is not a set of edited files:
it is a MERGE COMMIT — a commit with two parents, the second one the
base — and the round's probe asks whether the base is an **ancestor**
of HEAD.  The executor has to be able to tell such a task apart,
because a task whose deliverable is a merge cannot be run in a private
copy: a copy's change set comes back as a patch, and a patch applied
to the project tree produces an ordinary one-parent commit, so the
ancestry the probe asks about is gone.

Why a description line and not a field: the executor receives the task
as a ``SubTask``, and ``SubTask`` keeps only the fields it knows — the
base-drift channel's own marker (``failed_vp_id``) is dropped on the
way — so the description is what crosses that boundary.  It is also
the one place the description builder already states, in its own
words, what kind of task this is.

The merge-**audit** repair task is a different task and says so in a
different line (``任务类型: 合并结果审计未通过``): its deliverable is a
content fix on a merge that is already in the tree, not a merge.  It
is deliberately NOT covered by this marker.
"""


def is_base_merge_task_description(description: Any) -> bool:
    """Whether this task's description says the task is a base merge.

    The mark is the line the description builder writes (see
    :data:`BASE_MERGE_TASK_TYPE`), not the task's title: a title is
    prose, and the wording of it is not part of any contract.
    """
    if not isinstance(description, str):
        return False
    return BASE_MERGE_TASK_TYPE in description


def _report_field(report: Any, name: str, default: Any = None) -> Any:
    """Read one field of a report — an object or a mapping."""
    if isinstance(report, Mapping):
        return report.get(name, default)
    return getattr(report, name, default)


def _conflict_entries(report: Any) -> List[Dict[str, Any]]:
    """The conflicting files of a report, normalised to path + blocks.

    The report's own shape is ``{"path": str, "conflict_blocks": int}``,
    but a bare path is accepted too: a file is still a file to resolve
    even when nobody counted its blocks.
    """
    entries: List[Dict[str, Any]] = []
    for raw in _report_field(report, "conflict_files", []) or []:
        if isinstance(raw, Mapping):
            path = str(raw.get("path") or "").strip()
            try:
                blocks = int(raw.get("conflict_blocks") or 0)
            except (TypeError, ValueError):
                blocks = 0
        else:
            path = str(raw or "").strip()
            blocks = 0
        if not path:
            continue
        entries.append({"path": path, "conflict_blocks": blocks})
    return entries


def _conflict_repair_title(
    base_ref: str, base_sha: str, file_count: int,
    *, merge_audit: Any = None, attempt: Optional[int] = None,
) -> str:
    """The one-line name of the task.

    A task without a title is not a task the executor runs: the loader
    that reconciles orphan rows merges a row's real content only when a
    title *and* a description are both there
    (``orphan_rules.MERGE_REQUIRED_FIELDS``), and substitutes a
    content-free placeholder otherwise.  So the title is not decoration
    — it is the difference between the merge running and the merge being
    silently skipped while the round reports the repair batch drained.

    It names the base and how many files are in conflict, because that
    is what tells a reader of the queue that this row is a merge rather
    than any other repair.  The ref is the friendlier name; a report
    that only carries a commit still names the base by that commit, and
    a report that carries neither still says "base" rather than nothing.

    **The base commit is part of the name, and it has to be.**  The
    downstream dispatcher decides "this repair was already done and the
    problem came back" by comparing titles for equality
    (``TaskManager.find_completed_duplicate``); a title match is what
    stops the run with ``loop_detected``.  Merging a drifting base is a
    *repeatable* maintenance action: the same base ref drifts again and
    again, and the number of conflicting files is often the same both
    times.  A title of "the ref plus the file count" therefore cannot
    tell "the same merge, still broken" from "a new merge against a
    base that moved on" — and the second one is stopped before it runs
    a single line, while the conflict is still in the working tree.

    Naming the base commit makes the two cases distinguishable: the same
    merge against the same commit keeps the same name, a later drift
    against a later commit gets a different one.  The commit is
    abbreviated because the title is read by humans in a queue; eight
    hex digits are enough to tell two bases apart and short enough to
    keep the line readable.

    **A merge that failed the audit gets its own title** (2026-12-24).
    An audit failure is not a git conflict: the merge is *done*, and
    what is wrong is its **content**.  A title of "merge <base>:
    resolve N conflicting files" would be a lie about the work, and it
    would also collide with the plain conflict task for the very same
    base — the dispatcher reads a title match as "this repair already
    ran", and would refuse the audit repair as a loop before it ran a
    line.  So the audit repair says what it is, and carries the
    attempt number: the same merge, audited and rejected twice, is a
    **second attempt**, not a repeat of the first one.
    """
    ref = (base_ref or "").strip()
    sha = (base_sha or "").strip()
    short_sha = sha[:8]
    if ref and sha:
        base = f"{ref}@{short_sha}"
    elif ref:
        base = ref
    elif sha:
        base = short_sha
    else:
        base = "base"
    if merge_audit:
        try:
            attempt_no = int(attempt or 1)
        except (TypeError, ValueError):
            attempt_no = 1
        if attempt_no < 1:
            attempt_no = 1
        return (
            f"合并结果审计未通过 {base}："
            f"修正 {file_count} 个文件的合并结果（第 {attempt_no} 次）"
        )
    return f"合并 {base}：解决 {file_count} 个文件的冲突"


def _merge_probe_command(merge_target: str) -> str:
    """The command that answers "is the merge done?" — and only that.

    Two facts have to hold: the base commit is now an ancestor of HEAD
    (the base was really merged in, not merely fetched), and no path is
    left unmerged (the conflicts were resolved, not just staged away).
    The command says exactly that, so a reviewer reading it knows what
    a green result means for this task.

    **Those two facts are the whole criterion for a CONFLICT repair**
    (2026-12-27).  The task's deliverable *is* the merge: the base is
    in, and the conflicts are resolved.  Nothing else has to be true
    about the tree for the task to be done.

    **They are NOT the criterion for a task whose deliverable is the
    CONTENT of a merge.**  A merge whose result the audit rejected was
    already "done" the moment the task was born: the base was in and
    nothing was left unmerged.  So a probe that asks only the two
    questions above is **green on the very tree the task has to fix** —
    the pre-flight (``agent.py::_preflight_test_command_skip``) reads
    green as "already done", skips the subagent, writes no commit, and
    the next round builds the very same repair task again.  That is the
    2026-12-27 loop: 123 rounds of "the merge is done" on a merge
    whose *result* was wrong.

    The task that fixes an audited merge therefore carries a **completed
    probe**: :func:`_merge_audit_probe_command`, which asks the two
    questions above **and** the audit's own verdict on the current HEAD.
    """
    return (
        f'git merge-base --is-ancestor {merge_target} HEAD '
        '&& test -z "$(git ls-files -u)"'
    )


#: The name of the merge audit's record inside a plan directory.
#:
#: It is spelled out here rather than imported: ``merge_audit`` imports
#: this module, so importing it back would close the cycle.  The name is
#: ``merge_audit.RECORD_FILENAME`` — the two are asserted to be the same
#: string by the regression test that runs the probe.
MERGE_AUDIT_RECORD_FILENAME = "merge_audit.json"

#: The statuses an audit entry may carry and still mean "this merge is
#: right".  Anything else — ``review_failed``, ``inconclusive`` — is a
#: red light, and so is the absence of an entry altogether.
_MERGE_AUDIT_PASSING_STATUSES = ("review_passed", "auto_passed")

#: The same list as a Python literal, for the probe script below.  It is
#: built from the tuple so the two cannot drift apart: a status that is
#: in the tuple and missing from the script would be a status the probe
#: calls a failure.
_MERGE_AUDIT_PASSING_STATUSES_LITERAL = (
    "(" + ", ".join(repr(status) for status in _MERGE_AUDIT_PASSING_STATUSES) + ")"
)

#: The script the audit probe runs.
#:
#: It answers ONE question: **does the audit's own record say that the
#: tree at the current HEAD passed?**  The record is the audit's own
#: conclusion, so it is the only thing that can say whether *this*
#: task's deliverable is there.
#:
#: It is **fail-closed by construction**: a record that is missing, a
#: record that cannot be read, a record with no entry for the current
#: HEAD, an entry whose status is not a passing one, and an entry that
#: is not a dict at all — every one of them leaves ``ok`` false and
#: exits non-zero.  A probe that cannot read its evidence must not say
#: "done".
#:
#: The record's path arrives as ``sys.argv[1]`` rather than inside the
#: script, so the shell quoting of the path is the shell's business and
#: a path with a quote in it cannot break the command.
_MERGE_AUDIT_PROBE_SCRIPT = (
    "import json, subprocess, sys\n"
    "try:\n"
    "    head = subprocess.run(\n"
    "        [\"git\", \"rev-parse\", \"HEAD\"],\n"
    "        capture_output=True, text=True,\n"
    "    ).stdout.strip()\n"
    "    record = json.load(open(sys.argv[1], encoding=\"utf-8\"))\n"
    "    merges = (record or {}).get(\"merges\") or {}\n"
    "    entries = [\n"
    "        entry for entry in merges.values()\n"
    "        if isinstance(entry, dict)\n"
    "        and str(entry.get(\"head\") or \"\") == head\n"
    "    ]\n"
    "    ok = bool(entries) and all(\n"
    "        str(entry.get(\"status\") or \"\") in "
    + _MERGE_AUDIT_PASSING_STATUSES_LITERAL
    + "\n"
    "        for entry in entries\n"
    "    )\n"
    "except Exception:\n"
    "    ok = False\n"
    "sys.exit(0 if ok else 1)\n"
)


def _merge_audit_probe_command(merge_target: str, plan_dir: Any) -> str:
    """The probe for a task whose deliverable is a merge's **content**.

    It is :func:`_merge_probe_command` — the merge is in and nothing is
    left unmerged — **and** the audit's verdict on the tree at the
    current HEAD.

    The second half is what makes the probe this task's own completion
    criterion.  The audit records one entry per merge, and each entry
    carries the ``head`` it was reviewed against and the ``status`` the
    audit reached.  So "the audit says this tree is fine" is exactly
    "there is an entry for the current HEAD whose status is
    ``review_passed`` or ``auto_passed``".

    The sequence this produces is the one the loop needs:

    * the task is born: the entry for the current HEAD says
      ``review_failed`` → the probe is **red** → the pre-flight does
      not skip it → the fixer runs;
    * the fixer commits: the HEAD moves, so the old entry no longer
      speaks about the tree that is on disk → the probe is still red;
    * the next round audits the new HEAD and passes it → the entry for
      the new HEAD says ``review_passed`` → the probe is **green** →
      the pre-flight may skip the task, because the thing the task was
      for has been done.

    The fail-closed rule is what keeps the middle step honest: no
    entry for the current HEAD is a red light, so a task can never be
    "done" on the strength of a record that never looked at the tree
    the work was done on.

    ``plan_dir`` is the directory the record lives in.  ``None`` means
    "no record to read" — the caller must then not hang a probe on the
    task at all (see :func:`build_conflict_repair_task`).
    """
    record = Path(plan_dir) / MERGE_AUDIT_RECORD_FILENAME
    python = sys.executable or "python3"
    return (
        f'{_merge_probe_command(merge_target)} '
        f'&& {shlex.quote(python)} -c {shlex.quote(_MERGE_AUDIT_PROBE_SCRIPT)} '
        f'{shlex.quote(str(record))}'
    )


#: The criterion for "the affected tests" — one list, two descriptions
#: (2026-12-26).
#:
#: "只跑受影响的测试/门禁，不跑全仓" was a slogan, not a criterion, and
#: the agents that ran these repair tasks read it as "run the whole
#: directory": one of them ran ``pytest tests/static_gates/`` twice
#: (177 files, 1500+ cases, 10-25 minutes each), hit the 60-minute
#: hard timeout, and spent 130 minutes on a five-file conflict; another
#: ran ``tests/static_gates`` (1504 passed) *and* the whole
#: ``backend/tests/unit`` (14756 passed) in its first attempt.
#:
#: A fixer cannot enumerate "affected" from a slogan, so the criterion
#: says what counts (three classes), how to find the second one
#: (``grep -rl`` against the static gates), what is forbidden by name,
#: how long a single run may take, and what to do with a red light
#: that belongs to somebody else's merge.
#:
#: Both descriptions extend this one list, so the two step-lists cannot
#: drift apart — the sentence they used to share was duplicated by hand.
_AFFECTED_TEST_SCOPE_LINES = [
    "   判定块 —— 「受影响」只有下面三类，跑之前先列清单，"
    "再把清单、命令、退出码写进报告：",
    "     (a) 冲突文件本身：清单里的测试文件直接跑它；"
    "生成物（如 `docs/framework-map/graph.json`）跑它的生成器 `--check`；"
    "文档/账本文件（如 `CHANGELOG*.md`）跑引用它的门禁。",
    "     (b) 直接覆盖冲突文件的测试：与冲突的源文件同名的测试"
    "（`backend/x.py` → `backend/tests/**/test_x*.py`），"
    "以及点名/钉住该文件路径或哈希的静态门禁 —— "
    "用 `grep -rl <冲突文件路径> backend/tests/static_gates/` 找。"
    "（实测：`CHANGELOG.md` 命中 2 个文件，"
    "`backend/plan_visibility.py` 命中 3 个，"
    "`graph.json` 命中 1 个；该目录共 177 个文件，"
    "所以这个映射很窄。）",
    "     (c) 本任务的 `test_command`（必跑 —— 任务带了它就必须跑）。",
    "   只有冲突文件对应的这三类。合并自动带进来的其它文件是 base 自己"
    "合入的提交，不查。",
    "   不算受影响、不许跑的命令（逐条点名）："
    "`pytest backend/tests/static_gates`（整目录）、"
    "`pytest backend/tests/unit`、`pytest backend/tests/integration`、"
    "`pytest backend/tests`、裸 `pytest`、`scripts/run_tests.sh`、完整 CI。"
    "理由：这些目录是 1500+ / 14000+ 个用例，对一次合并没有对应关系，"
    "跑一遍要 10–25 分钟，会把任务拖到 60 分钟硬超时。",
    "   上限：一条 pytest 命令超过 5 分钟、或一次收集到的用例超过 50 条 "
    "→ 立即停下，缩小到具体测试文件再跑。",
    "   不许写轮询循环等大跑结束"
    "（如 `for i in $(seq 1 60); do pgrep ...; sleep 10; done`）。"
    "直接前台跑选定的几个测试文件。",
    "   范围外的红灯：不修，也不为了「证明它是既有问题」去跑全仓，"
    "只在报告里写一句「不在本次合并范围内」。"
    "只有确实要证明某一个红灯是既有问题时，才对**那一个测试文件**"
    "做 baseline A/B（`git archive <ours>` 或 detached worktree 里"
    "跑同一个文件），不要扫目录。",
]


def _conflict_repair_description(
    *,
    plan_id: str,
    base_ref: str,
    base_sha: str,
    behind: int,
    entries: List[Dict[str, Any]],
    project_dir: Any,
    merge_target: str,
    merge_audit: Any = None,
) -> str:
    """The text the fixer reads: the evidence, then the steps.

    The **first line** carries the plan id — it is the only place the
    plan id lands, because the task row has no column for it and a
    fixer that does not know which plan the conflict belongs to cannot
    report the outcome anywhere.

    The **second line** says what kind of task this is: a merge of the
    base, not a fix of product code.  Without it the agent picks the
    task up looking for a bug that does not exist — or "resolves" a
    conflict by dropping one side of it.

    The rest is the evidence a correct resolution needs: which base was
    merged (ref *and* commit), how far the branch drifted, which files
    conflict and how many blocks each of them holds — followed by the
    steps, because "resolve the conflict" is not an instruction.  Which
    commit to merge, how much conflict there is, and what a good
    resolution looks like are all things the fixer would otherwise have
    to guess.

    **The steps are a method, not a slogan** (2026-12-26).  "Resolve
    the conflict" is not an instruction — a fixer that reads only
    "resolve block by block, keep both sides" opens each file, picks
    a side, and declares victory.  So the steps say how to *read* a
    conflict before touching it (the three index stages, the
    ``zdiff3`` conflict file, ``git log --merge``), how to *resolve*
    it (block by block, never whole-file, never a third version),
    and how to *prove* the resolution is right afterwards — the
    leftover-marker check, the per-block ``--remerge-diff`` count,
    the two parent-to-result diffs, the semantic checks that live
    outside a hunk, and the generator's own ``--check``.

    **A merge that failed the audit gets different steps** (2026-12-24).
    The audit failure is not a conflict-marker problem: the merge is
    finished, the tree is clean, and what is wrong is the **content**
    of the files the merge produced.  A fixer that reads the ordinary
    steps would run ``git merge`` (a no-op — the merge is already in),
    look for conflict markers (there are none), and declare victory
    without touching the file the audit rejected.  So the audit
    description names the rejected files, says what the independent
    auditor found wrong with each, and says what the fix is: re-resolve
    those files against base/ours/theirs, keep **both** sides' intent,
    and do not invent content neither side wrote.

    **"The affected tests" is a criterion, not a slogan** (2026-12-26).
    The last step used to say "只跑受影响的测试/门禁，不跑全仓", which
    the agents running these tasks read as "run the whole directory" —
    one of them ran the whole ``static_gates`` tree twice and hit the
    60-minute hard timeout, another ran ``static_gates`` *and* the
    whole ``backend/tests/unit`` in its first attempt.  The step now
    carries :data:`_AFFECTED_TEST_SCOPE_LINES`: the three classes that
    count, how to find the second one, the commands that are forbidden
    by name, the size ceiling that stops a run before it eats the
    task's budget, and what to do with a red light that belongs to
    somebody else's merge.
    """
    evidence = [
        f"base_ref: {base_ref}",
        f"base_sha: {base_sha}",
        f"behind: {behind}",
    ]
    if project_dir is not None:
        evidence.append(f"project_dir: {project_dir}")

    if merge_audit:
        return _merge_audit_repair_description(
            plan_id=plan_id,
            merge_audit=merge_audit,
            evidence=evidence,
        )

    lines = [
        f"plan={plan_id}",
        f"{BASE_MERGE_TASK_TYPE}（不是产品代码修复）",
        "; ".join(evidence),
        "冲突文件："
        + "; ".join(
            f"{entry['path']} 冲突块 {entry['conflict_blocks']}"
            for entry in entries
        ),
        "修复步骤：",
        f"1. git merge {merge_target} —— 把 base 合并进当前分支",
        "2. 先读意图再动手（每个冲突文件都要做一遍）：",
        "   - 三份内容：`git show :1:<path>` 是 base、`:2:<path>` 是 ours、"
        "`:3:<path>` 是 theirs；"
        "或 `git checkout --conflict=zdiff3 -- <path>` 让冲突块带上 base 段"
        "（<<<<<<< ours / ||||||| base / ======= / >>>>>>> theirs）；"
        "`git log --merge -p -- <path>` 看两侧各自为什么改。",
        "   - 每个冲突文件先用**一句话**写出 ours 想做什么、theirs 想做什么，"
        "写进报告；读不出来就先别改。",
        "3. 逐块解决冲突标记（<<<<<<< / ======= / >>>>>>>）："
        "每一块在 ours / theirs / 两者都留（语义合并）里选一个，"
        "**不许整文件选边**。",
        "   - 两者都留时删掉重复的部分（重复 import、重复调用、重复注册、重复键）。",
        "   - 不许出现两侧都没写过的第三份内容。",
        "   - 生成物（如 docs/framework-map/graph.json 或任何生成器产物）"
        "冲突不要手拼，用它的生成器重新生成。",
        "   - 两侧语义互斥、实在解不了就停下，把冲突原文写进报告，"
        "不要瞎选一边。",
        "4. 保留双方意图：两侧的改动都要留下，不要只保留一侧",
        "5. 解完必须自证（先把这次合并提交掉：冲突解完、每个文件都 git add 过、"
        "然后 commit；下面每条都把命令和原样输出写进报告，不许只写「已解决」）：",
        "   - 无残留：`git diff --check HEAD^1 HEAD` 没有 leftover conflict marker"
        "（退出码 0）；`git ls-files -u` 为空。",
        "   - 逐块不漏：`git show --remerge-diff <merge-sha> -- <path> | "
        "grep -cE '^-<<<<<<< '` 的数与上面写的冲突块数一致"
        "（<merge-sha> 是你刚提交的那次合并；--remerge-diff 需要 git ≥ 2.38）。",
        "   - 两侧改动都在：`git diff <ours> HEAD -- <path>` 的 `-` 行里"
        "不该出现 ours 相对 base 新增的内容；"
        "`git diff <theirs> HEAD -- <path>` 的 `-` 行里"
        "不该出现 theirs 相对 base 新增的内容。"
        "（<ours> = `git rev-parse HEAD^1`，<theirs> = `git rev-parse HEAD^2`）",
        "   - 语义层（hunk 之外）：被重命名/删除的符号没有悬空引用；"
        "一侧改了签名/默认值/返回类型时，另一侧的调用点跟着改。",
        "   - 生成物：重跑它的生成器并跑生成器的 --check"
        "（如 `python3 scripts/generate_framework_map.py --check`）。",
        "   - 受影响的测试/门禁按判定块的三类跑，不跑全仓。",
        "6. 跑受影响测试，确认合并之后没有回归（只跑受影响的，不跑全仓）：",
    ]
    lines.extend(_AFFECTED_TEST_SCOPE_LINES)
    return "\n".join(lines)


def _merge_audit_repair_description(
    *,
    plan_id: str,
    merge_audit: Any,
    evidence: List[str],
) -> str:
    """The text the fixer reads when a merge **failed the audit**.

    The ordinary conflict description would send the fixer looking for
    conflict markers that are not there.  This one says what is
    actually wrong: the merge is done, and its *content* was rejected
    by an independent auditor.

    The last step is the **self-proof** (2026-12-26): the same checks
    the ordinary conflict description ends with, pointed at the three
    blobs the audit compared — the two parent-to-result diffs, the
    leftover-marker check against the audited merge, the per-block
    ``--remerge-diff`` count, and the generator's own ``--check``.
    A fixer that rewrites a file and reports "fixed" has proved
    nothing; these commands are what turns that into evidence.

    **The affected-test criterion is the same one** (2026-12-26): the
    audit-failed fixer runs the same three classes and is bound by the
    same 5-minute / 50-case ceiling as the conflict fixer, because it
    is the same kind of task — a merge that has to be checked, not a
    release that has to be certified.  Both descriptions extend
    :data:`_AFFECTED_TEST_SCOPE_LINES`, so the two cannot drift apart.
    """
    payload = merge_audit if isinstance(merge_audit, Mapping) else {}
    merge_sha = str(payload.get("merge_sha") or "")
    parents = payload.get("parents") or []
    base_of_merge = str(payload.get("base") or "")
    verdict = str(payload.get("verdict") or "")
    reason = str(payload.get("reason") or "")
    summary = str(payload.get("summary") or "")
    files = [
        item for item in (payload.get("files") or [])
        if isinstance(item, Mapping)
    ]

    lines = [
        f"plan={plan_id}",
        "任务类型: 合并结果审计未通过（不是 git 冲突标记问题 —— "
        "合并已经做完了，坏的是合并出来的**内容**）",
        "; ".join(evidence),
    ]
    if merge_sha:
        lines.append(
            "被审计的合并: {} (parents: {}; merge base: {})".format(
                merge_sha,
                ", ".join(str(item) for item in parents) or "(未知)",
                base_of_merge or "(未知)",
            )
        )
    lines.append(
        "审计结论: {}{}".format(
            verdict or "fail",
            f" (原因: {reason})" if reason else "",
        )
    )
    if summary:
        lines.append(f"审计摘要: {summary}")
    lines.append("审计点名的文件：")
    if files:
        for item in files:
            problems = item.get("problems") or []
            lines.append(
                "  - {}{}".format(
                    item.get("path") or "(未知路径)",
                    " —— 分类: {}".format(item.get("category") or "")
                    if item.get("category") else "",
                )
            )
            for problem in problems:
                lines.append("      问题: {}".format(problem))
            evidence_text = str(item.get("evidence") or "")
            if evidence_text:
                lines.append("      依据: {}".format(evidence_text))
    else:
        lines.append("  - (审计没有点名具体文件)")
    lines.extend([
        "修复步骤：",
        "1. 不要重新 merge —— 合并已经在树里了，重新 merge 是空操作。"
        "要改的是**这些文件的内容**",
        "2. 逐个打开被点名的文件，对照 base / ours / theirs 三份内容"
        "（用 `git show <sha>:<path>` 取），重新解这个合并",
        "3. 保留双方的意图：两侧的改动都要留下，不要只保留一侧，"
        "也不要把某一侧整个丢掉",
        "4. 不要凭空造内容：两侧都没有的东西（尤其是生成器/普查脚本的"
        "产物）不能替换掉人工策展的内容",
        "5. 跑受影响测试，确认修改之后没有回归（只跑受影响的，不跑全仓）：",
    ])
    lines.extend(_AFFECTED_TEST_SCOPE_LINES)
    lines.extend([
        "6. 改完必须自证（下面每条都把命令和原样输出写进报告，"
        "不许只写「已解决」）：",
        "   - 两侧都在：`git diff <ours> HEAD -- <path>` 的 `-` 行里"
        "不该出现 ours 相对 base 新增的内容；"
        "`git diff <theirs> HEAD -- <path>` 的 `-` 行里"
        "不该出现 theirs 相对 base 新增的内容。"
        "（<ours> = `git rev-parse <merge-sha>^1`，"
        "<theirs> = `git rev-parse <merge-sha>^2`）",
        "   - 无残留：`git diff --check <merge-sha> HEAD` 没有 leftover "
        "conflict marker（退出码 0）；`git ls-files -u` 为空。",
        "   - 逐块不漏：`git show --remerge-diff <merge-sha> -- <path> | "
        "grep -cE '^-<<<<<<< '` 的数与该文件的冲突块数一致"
        "（--remerge-diff 需要 git ≥ 2.38）。",
        "   - 生成物：重跑它的生成器并跑生成器的 --check"
        "（如 `python3 scripts/generate_framework_map.py --check`）。",
        "   - 受影响的测试/门禁按判定块的三类跑，不跑全仓。",
    ])
    return "\n".join(lines)


def build_conflict_repair_task(
    report: Any,
    *,
    plan_id: str,
    project_dir: Any,
    round_number: int,
    seq: Optional[int] = None,
    existing_task_ids: Optional[Sequence[str]] = None,
    attempt: Optional[int] = None,
    plan_dir: Any = None,
) -> Optional[Dict[str, Any]]:
    """Turn a conflicting base-drift report into one executable task.

    The task is what the ``repair`` mode owes the round: a conflict the
    report named, turned into a task that names the files to resolve
    and says how to resolve them.  Nothing is written — the dict is the
    deliverable, and the repair channel that already exists puts it in
    the database.

    Returns ``None`` when the report names no conflicting file: there
    is nothing to repair, and a task without a change scope sends the
    executor off to "fix" files that were never in conflict.

    The id is the shape the repair round writes — ``repair-<seq>``
    — because the executor recognises a repair task by that shape (and by
    a group starting with ``repair``).  A task whose id falls outside it
    is a task the executor never picks up: the round would report "the
    repair batch drained" while the repair is still queued.

    The sequence number is zero-padded: ``repair-03`` is the shape the
    rest of the repair chain writes and parses back, so a task written
    here occupies a number the sequence allocator can see.

    **The sequence number is allocated, not hard-coded.**  Passing
    ``seq`` explicitly keeps the old behaviour (the number the caller
    wants).  Leaving it out means the number comes from
    :func:`repair_generator.next_repair_seq_base` — the same allocator
    the ordinary repair tasks and the root-cause tasks use — reading
    ``existing_task_ids``.

    Why this matters (2026-11-02, post-mortem).  ``plan_tasks`` is
    keyed on ``(plan_id, task_id)``, and its upsert updates the static
    columns only: a row that already exists **keeps** its runtime
    state.  A hard-coded ``repair-r<round>-01`` therefore collides
    with the row a *previous* month wrote for the same round number,
    and the fresh task is born ``completed``.  The executor sees a
    terminal status and skips the task as ``superseded`` — silently.
    A plan whose round counter resets to 1 every cycle then burns its
    rounds doing nothing at all.

    Every key it emits is on the task table's static allow-list, and
    ``status`` is not among them: the status belongs to whoever writes
    the row, and a payload carrying one is rejected outright.

    The task carries a **title** and a **test command** because it has
    to be executable, not merely writable: the loader that reconciles
    orphan rows merges a row's real content only when a title and a
    description are both present, and the round needs a command that
    says "the merge is done" rather than one that passes by default.

    **``plan_dir`` is the plan's own directory** — the one the merge
    audit's record (``merge_audit.json``) lives in.  It is what lets an
    audit repair carry a probe that says something about the *audit's*
    verdict (2026-12-27); without it the task carries no probe at all,
    which is the safe side: no probe means the pre-flight cannot skip
    the task.
    """
    entries = _conflict_entries(report)
    if not entries:
        return None

    round_no = int(round_number)
    if seq is None:
        # The allocator lives in ``repair_generator`` — one allocation
        # rule for the whole repair chain, so a base-drift task cannot
        # pick a number another repair task already owns.
        seq_no = next_repair_seq_base(
            list(existing_task_ids or ()), round_no,
        )
    else:
        seq_no = int(seq)
    plan = str(plan_id or "").strip()
    base_ref = str(_report_field(report, "base_ref", "") or "")
    base_sha = str(_report_field(report, "base_sha", "") or "")
    try:
        behind = int(_report_field(report, "behind", 0) or 0)
    except (TypeError, ValueError):
        behind = 0

    # The merge target is the commit, not the ref: a ref that moves
    # under a concurrent fetch would merge something else than the base
    # this report is about.  Without a commit the ref is the best
    # answer left.
    merge_target = base_sha or base_ref

    files: List[str] = []
    for entry in entries:
        if entry["path"] not in files:
            files.append(entry["path"])

    # A report that carries a ``merge_audit`` payload is not a conflict
    # report: it is a merge whose **content** an independent auditor
    # rejected.  The task is built from the same channel, but it says
    # what the audit found and what the fix is (2026-12-24).
    merge_audit = _report_field(report, "merge_audit", None)

    description = _conflict_repair_description(
        plan_id=plan,
        base_ref=base_ref,
        base_sha=base_sha,
        behind=behind,
        entries=entries,
        project_dir=project_dir,
        merge_target=merge_target,
        merge_audit=merge_audit,
    )

    task: Dict[str, Any] = {
        "id": format_repair_task_id(seq_no),
        "task_group": REPAIR_TASK_GROUP,
        "failed_vp_id": BASE_DRIFT_VP_ID,
        "round": round_no,
        "priority": REPAIR_TASK_PRIORITY,
        "files_to_modify": files,
        "title": _conflict_repair_title(
            base_ref, base_sha, len(files),
            merge_audit=merge_audit, attempt=attempt,
        ),
        "description": description,
    }

    # The probe is only worth running when there is something to probe:
    # an empty target makes the ancestor check vacuously true, and a
    # command that always passes is worse than no command at all.
    #
    # **Which** probe depends on what the task is for (2026-12-27).
    #
    # A conflict repair is done when the merge is in and nothing is left
    # unmerged — that is the whole of its criterion, and
    # :func:`_merge_probe_command` says exactly that.
    #
    # An audit repair is done when **the audit's verdict on the current
    # HEAD is no longer "failed"**.  "The merge is in and nothing is
    # unmerged" was already true when this task was born, so a probe
    # that only says that is green on the tree the task has to fix: the
    # pre-flight reads green as "already done", skips the subagent, and
    # the round writes the same task again (the 123-round loop).
    #
    # When the plan directory is not known there is no record to read,
    # and a probe that cannot read its evidence must not be hung on the
    # task: **no probe at all** is the honest answer, and a task with no
    # ``test_command`` is never skipped by the pre-flight — which is the
    # safe side, because the work then gets done instead of being
    # declared done.
    if merge_target:
        if merge_audit:
            if plan_dir:
                task["test_command"] = _merge_audit_probe_command(
                    merge_target, plan_dir,
                )
        else:
            task["test_command"] = _merge_probe_command(merge_target)

    return task
