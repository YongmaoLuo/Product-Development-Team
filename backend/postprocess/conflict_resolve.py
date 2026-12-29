"""Resolve a real merge conflict in the finishing stage, like an agent would.

Why this module exists
----------------------
The finishing stage's ``git merge origin/main`` step can stop on a real
content conflict.  Leaving that state to a human breaks the stage's own
resume path: git refuses to run the same merge while ``MERGE_HEAD`` exists,
so the retry round fails exactly the way the first attempt did.  The stage
therefore resolves the conflict the way a careful engineer would — under a
brief whose scope is written down — and lets the item pass only when git
itself confirms the merge is finished.

What the agent may and may not do is in the brief; what counts as done is
**machine-checked**, never taken from the agent's own words:

* ``MERGE_HEAD`` is gone;
* no unmerged path remains;
* ``HEAD`` is a new commit whose first parent is the pre-merge ``HEAD`` and
  whose second parent is the commit ``MERGE_HEAD`` named.

Any other outcome aborts the merge, restores the pre-merge working tree,
and leaves the item failed with the conflict manifest and the agent
transcript as evidence.

Where processes come from
-------------------------
This module starts none of its own.  It is handed the executor's ``run``
callable and uses the same argv shape the executor uses, so the finishing
stage keeps exactly one spawn site (the static boundary gate checks that).

Why the whole payload lands on disk
-----------------------------------
A failed resolution is a human's problem, and the human needs the conflict
manifest and what the agent actually said — not this module's summary of
it.  So the manifest is written next to the plan (and, for a failed
attempt, one transcript file per attempt), and the evidence record names
those files.  The evidence carries the summary line, the manifest, and the
paths; the raw transcript stays in the files instead of being flattened
into a report field.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from postprocess.models import EvidenceRecord


logger = logging.getLogger(__name__)


__all__ = [
    "ATTEMPTS_ENV",
    "ATTEMPTS_DEFAULT",
    "CONFLICT_MARKER",
    "MergeConflictResolver",
    "ConflictManifest",
    "ConflictScanError",
    "ResolutionResult",
    "TIMEOUT_DEFAULT_SECONDS",
    "TIMEOUT_ENV",
    "abort_pending_merge",
    "build_brief",
    "collect_manifest",
    "pending_merge",
    "porcelain_unmerged_paths",
    "unmerged_paths",
    "verify_merge_completed",
]


#: How many resolution attempts one item gets.  A deployment can raise it,
#: but the default is one: an agent that got the merge wrong once is more
#: likely to burn the plan's budget than to get it right on the second try.
ATTEMPTS_ENV: str = "PDT_POSTPROCESS_CONFLICT_ATTEMPTS"
ATTEMPTS_DEFAULT: int = 1

#: The ceiling for one resolution query, in seconds.  ``query(timeout=N)``
#: replaces the tool's own silence/idle windows with this one, so it is the
#: call's hard ceiling rather than a second, softer timer.
TIMEOUT_ENV: str = "PDT_POSTPROCESS_CONFLICT_TIMEOUT"
TIMEOUT_DEFAULT_SECONDS: int = 1800

#: The marker git writes at the start of every unresolved block.
CONFLICT_MARKER: str = "<<<<<<<"

#: The ``git status --porcelain`` status pairs that mean "unmerged".  These
#: are git's own seven: both deleted, added by us/them, deleted by one side,
#: both added, both modified.
UNMERGED_PORCELAIN_STATUSES = frozenset(
    {"DD", "AU", "UD", "UA", "DU", "AA", "UU"}
)

#: The artifact prefix; the rest of the name is a UTC timestamp so two runs
#: never overwrite each other by accident.
ARTIFACT_PREFIX: str = "postprocess_conflicts_"

#: The workflow scene the resolution agent is dispatched under.  The work is
#: code editing, the same class the execution scene already covers; a
#: deployment with no pin for it falls back to the routing default.
AGENT_SCENE: str = "execution"


class ConflictScanError(RuntimeError):
    """A read-only git query the conflict scan depends on failed."""


@dataclass(frozen=True)
class ConflictFile:
    """One unmerged path, and how many conflict blocks it carries.

    Args:
        path: Repository-relative path, as git printed it.
        hunks: The number of lines starting with ``<<<<<<<``.
    """

    path: str
    hunks: int

    def to_dict(self) -> Dict[str, Any]:
        """This file as the manifest spells it."""
        return {"path": self.path, "hunks": self.hunks}


@dataclass(frozen=True)
class ConflictManifest:
    """The structured list of what the merge could not reconcile.

    Args:
        at: When the manifest was collected, UTC ISO-8601.
        files: The unmerged paths, in git's order.
    """

    at: str
    files: Tuple[ConflictFile, ...] = ()

    @property
    def total_files(self) -> int:
        """How many files hold unmerged paths."""
        return len(self.files)

    @property
    def total_hunks(self) -> int:
        """How many conflict blocks the files hold in total."""
        return sum(entry.hunks for entry in self.files)

    def to_dict(self) -> Dict[str, Any]:
        """The manifest's documented shape: ``at`` + ``files`` + totals."""
        return {
            "at": self.at,
            "files": [entry.to_dict() for entry in self.files],
            "total_files": self.total_files,
            "total_hunks": self.total_hunks,
        }


@dataclass
class ResolutionResult:
    """What one attempt to resolve the merge conflict became.

    Args:
        attempted: Whether an agent was dispatched at all.
        resolved: Whether the machine checks confirmed the merge finished.
        manifest: The conflict manifest, when it could be collected.
        attempts: How many agent attempts were made.
        verification: The last machine check's per-fact result.
        abort: The abort's exit code and post-abort checks.
        errors: One line per thing that went wrong, in order.
        agent_outputs: The agent's answer, per attempt, oldest first.
        manifest_path: Where the artifact was written.
        agent_log_paths: Where each attempt's raw transcript was written.
    """

    attempted: bool = False
    resolved: bool = False
    manifest: Optional[ConflictManifest] = None
    attempts: int = 0
    verification: Dict[str, Any] = field(default_factory=dict)
    abort: Dict[str, Any] = field(default_factory=dict)
    errors: List[str] = field(default_factory=list)
    agent_outputs: List[str] = field(default_factory=list)
    manifest_path: str = ""
    agent_log_paths: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        """The artifact's resolution section — paths, not raw transcripts."""
        receipt = self.agent_outputs[-1] if self.agent_outputs else ""
        return {
            "attempted": self.attempted,
            "resolved": self.resolved,
            "attempts": self.attempts,
            "verification": dict(self.verification),
            "abort": dict(self.abort),
            "errors": list(self.errors),
            "manifest_path": self.manifest_path,
            "agent_logs": list(self.agent_log_paths),
            "agent_receipt": _clip(receipt, 2000),
        }

    def evidence_text(self) -> str:
        """The lines the executor appends to the item's evidence.

        The manifest itself goes in — it is small, and a reader of the
        report must be able to see which files were involved without
        opening another file.  The agent's answer is clipped here; the
        full transcript is at :attr:`agent_log_paths`.
        """
        if not self.attempted:
            if not self.errors:
                return ""
            return (
                "[postprocess] merge conflict auto-resolution skipped: "
                + "; ".join(self.errors)
            )

        lines: List[str] = [
            "[postprocess] merge conflict auto-resolution: "
            f"resolved={str(self.resolved).lower()} "
            f"attempts={self.attempts} "
            f"manifest={self.manifest_path or '<not written>'}"
        ]
        if self.resolved:
            lines.append(
                "[postprocess] resolution receipt: merge commit verified "
                f"head={self.verification.get('head', '')} "
                f"first_parent={self.verification.get('first_parent', '')} "
                f"second_parent={self.verification.get('second_parent', '')}"
            )
        else:
            # The failure verdict comes before the manifest: the report's
            # excerpt is clipped at 500 characters, and "which check
            # failed" is the fact a reader needs from it.
            lines.append(
                "[postprocess] resolution failed: "
                + ("; ".join(self.errors) or "the merge did not complete")
            )
            lines.append(
                "[postprocess] abort: "
                + json.dumps(self.abort, ensure_ascii=False, separators=(",", ":"))
            )
        if self.manifest is not None:
            lines.append(
                "[postprocess] conflict manifest: "
                + json.dumps(
                    self.manifest.to_dict(),
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
            )
        if self.agent_log_paths:
            lines.append(
                "[postprocess] resolution agent output: "
                + ", ".join(self.agent_log_paths)
            )
        if self.agent_outputs and self.agent_outputs[-1].strip():
            lines.append(
                "[postprocess] resolution agent receipt: "
                + _clip(self.agent_outputs[-1], 1000)
            )
        return "\n".join(lines)


class MergeConflictResolver:
    """Resolve an upstream-merge conflict under a written-down scope.

    Args:
        plan_id: The plan the finishing stage is running.
        plan_dir: The plan's own directory — where the manifest and the
            agent transcripts are written.
        agent_factory: Builds the resolution agent for a workspace.  The
            default is the repository's own coding-tool factory, so a real
            run goes through the same dispatch, routing, spawn gate and
            watchdog registration as every other agent; tests inject a
            fake here.
    """

    def __init__(
        self,
        *,
        plan_id: str,
        plan_dir: Any,
        agent_factory: Optional[Callable[[Path], Any]] = None,
    ) -> None:
        self._plan_id = str(plan_id)
        self._plan_dir = Path(plan_dir)
        self._agent_factory = agent_factory or _default_agent_factory

    def resolve(
        self,
        *,
        item: Any,
        workspace: Any,
        run: Callable[..., Any],
        exit_code: Optional[int] = None,
    ) -> ResolutionResult:
        """Try to finish the merge, and verify it before believing it.

        Args:
            item: The requirement-book entry whose command failed.
            workspace: The repository the merge runs in.
            run: The executor's process runner; every git query below goes
                through it.
            exit_code: The merge command's exit code, when the caller has
                one.  It only makes the evidence read correctly; the
                conflict scan decides whether there is work to do.

        Returns:
            What happened.  This method does not raise: a failure to scan,
            dispatch or verify becomes an ``attempted=false`` result (for
            the scan) or a failed result with the error recorded.
        """
        root = Path(workspace)
        result = ResolutionResult()
        try:
            manifest = collect_manifest(run, root)
        except Exception as exc:  # noqa: BLE001 — reported, never raised
            result.errors.append(f"could not collect the conflict manifest: {exc}")
            return result

        result.manifest = manifest
        if manifest.total_files == 0:
            # The command failed, but it did not leave unmerged paths.  That
            # is not a content conflict, and there is nothing to resolve.
            return result

        result.attempted = True
        old_head = _git_text(run, root, "rev-parse", "HEAD")
        merge_head = _git_text(run, root, "rev-parse", "--verify", "MERGE_HEAD")
        attempts = _env_int(ATTEMPTS_ENV, ATTEMPTS_DEFAULT, minimum=1)
        timeout = _env_int(TIMEOUT_ENV, TIMEOUT_DEFAULT_SECONDS, minimum=1)
        stamp = _utc_stamp()
        self._plan_dir.mkdir(parents=True, exist_ok=True)

        agent: Any = None
        # 2026-12-29: the resolution agent now runs in a session that is
        # pinned and recorded **before** the dispatch goes out, and the
        # resolution is marked in flight until it reaches its end.
        # Before this the call passed no session at all: an agent that
        # was cut off mid-resolution lost everything it had read, and
        # the next attempt started from nothing.
        #
        # The imports are lazy on purpose — this module is import-light
        # and the finishing package must not drag the whole tool stack
        # into import time (see ``_default_agent_factory``).
        from coding_tool import query_in_session
        from dispatch_sessions import (
            finish_dispatch,
            open_dispatch_session,
        )
        from plan_sessions import KEY_POSTPROCESS_CONFLICT

        # The key names **this conflict**, not the plan.  A plan can
        # have several conflicts to resolve, and a session that carried
        # one conflict's context must not carry another's: the second
        # conflict would be asked inside the first one's conversation.
        # The merge head is the conflict's identity (the same idea the
        # merge audit uses for its per-merge keys); the requirement-book
        # entry's id is the fallback for a conflict whose merge head
        # could not be read.
        conflict_id = str(merge_head or "").strip() or str(
            _field(item, "id") or ""
        ).strip() or "unknown"
        conflict_key = "{}:{}".format(KEY_POSTPROCESS_CONFLICT, conflict_id)

        resolution_session = open_dispatch_session(
            self._plan_dir,
            key=conflict_key,
            kind="postprocess_conflict",
            anchor="解决合并冲突 {}".format(conflict_id),
        )
        for attempt in range(1, attempts + 1):
            result.attempts = attempt
            brief = build_brief(
                item,
                manifest,
                plan_id=self._plan_id,
                plan_dir=self._plan_dir,
                old_head=old_head,
                merge_head=merge_head,
            )
            try:
                if agent is None:
                    agent = self._agent_factory(root)
                output = query_in_session(
                    agent, resolution_session, brief, timeout=timeout,
                )
            except Exception as exc:  # noqa: BLE001 — reported, never raised
                result.errors.append(
                    f"attempt {attempt}: the resolution agent failed: {exc}"
                )
                result.agent_outputs.append("")
                continue

            text = str(output or "")
            result.agent_outputs.append(text)
            log_path = self._write_agent_log(stamp, attempt, text)
            if log_path is not None:
                result.agent_log_paths.append(str(log_path))

            verification = verify_merge_completed(
                run, root, old_head=old_head, merge_head=merge_head
            )
            result.verification = verification
            if _verification_passed(verification):
                result.resolved = True
                # 2026-12-29: the conflict is resolved, so the agent's
                # work reached its end — it must not look interrupted to
                # the next process.
                finish_dispatch(
                    self._plan_dir, conflict_key,
                    resolution_session,
                )
                break
            result.errors.append(
                f"attempt {attempt}: the merge did not complete "
                f"(merge_head_absent={verification['merge_head_absent']}, "
                f"no_unmerged_paths={verification['no_unmerged_paths']}, "
                f"new_merge_commit={verification['new_merge_commit']})"
            )

        if not result.resolved:
            try:
                abort_state, _ = _abort(run, root)
            except Exception as exc:  # noqa: BLE001 — the failure is evidence
                abort_state = {
                    "command": ["git", "merge", "--abort"],
                    "ok": False,
                    "error": f"git merge --abort crashed: {exc}",
                }
            result.abort = abort_state
            if not abort_state.get("ok"):
                result.errors.append(
                    "git merge --abort did not restore the worktree: "
                    + json.dumps(
                        abort_state, ensure_ascii=False, separators=(",", ":")
                    )
                )

        artifact = self._write_artifact(
            stamp,
            item,
            manifest,
            result,
            old_head=old_head,
            merge_head=merge_head,
            exit_code=exit_code,
        )
        if artifact is not None:
            result.manifest_path = str(artifact)
        return result

    # -- files ---------------------------------------------------------

    def _write_artifact(
        self,
        stamp: str,
        item: Any,
        manifest: ConflictManifest,
        result: ResolutionResult,
        *,
        old_head: str,
        merge_head: str,
        exit_code: Optional[int],
    ) -> Optional[Path]:
        """Write the manifest + resolution document; ``None`` on failure."""
        path = self._plan_dir / f"{ARTIFACT_PREFIX}{stamp}.json"
        # Recorded before the document is built, so the file names itself.
        result.manifest_path = str(path)
        document = {
            **manifest.to_dict(),
            "plan_id": self._plan_id,
            "item_id": _text_field(item, "id"),
            "command": list(_field(item, "command") or []),
            "merge_exit_code": exit_code,
            "old_head": old_head,
            "merge_head": merge_head,
            "resolution": result.to_dict(),
        }
        return self._write_json(path, document)

    def _write_agent_log(
        self, stamp: str, attempt: int, text: str
    ) -> Optional[Path]:
        """Write one attempt's raw transcript; ``None`` on failure."""
        path = (
            self._plan_dir
            / f"{ARTIFACT_PREFIX}{stamp}.attempt{attempt}.log"
        )
        try:
            path.write_text(text, encoding="utf-8")
        except OSError as exc:
            logger.warning(
                "[postprocess] plan=%s: could not write %s (%s)",
                self._plan_id,
                path,
                exc,
            )
            return None
        return path

    def _write_json(
        self, path: Path, document: Dict[str, Any]
    ) -> Optional[Path]:
        """Write one JSON document; ``None`` on failure (logged, not raised)."""
        try:
            path.write_text(
                json.dumps(document, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        except OSError as exc:
            logger.warning(
                "[postprocess] plan=%s: could not write %s (%s)",
                self._plan_id,
                path,
                exc,
            )
            return None
        return path


# ---------------------------------------------------------------------------
# Git facts
# ---------------------------------------------------------------------------


def _run_git(
    run: Callable[..., Any], workspace: Path, argv: Sequence[str]
) -> Any:
    """Run one git argv through the executor's process runner."""
    return run(
        list(argv),
        cwd=str(workspace),
        shell=False,
        capture_output=True,
        text=True,
    )


def _returncode(completed: Any) -> Optional[int]:
    """The completed process's exit code, or ``None`` when it has none."""
    return getattr(completed, "returncode", None)


def _stream_text(completed: Any, name: str) -> str:
    """One output stream of a completed process, as text."""
    value = getattr(completed, name, None)
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _git_text(run: Callable[..., Any], workspace: Path, *args: str) -> str:
    """A git query's stdout; empty string when the query failed."""
    completed = _run_git(run, workspace, ["git", *args])
    if _returncode(completed) != 0:
        return ""
    return _stream_text(completed, "stdout").strip()


def pending_merge(run: Callable[..., Any], workspace: Any) -> bool:
    """Whether the workspace is in the middle of a merge.

    ``MERGE_HEAD``'s path comes from git itself (``--git-path``), so a
    linked worktree — where ``.git`` is a file, not a directory — resolves
    to the right place.

    Args:
        run: The process runner.
        workspace: The repository.

    Returns:
        ``True`` when ``MERGE_HEAD`` exists.  A git query that cannot run
        is reported as "no merge", because the caller's next action for
        "unknown" would be the same as for "no merge": leave the state be.
    """
    root = Path(workspace)
    completed = _run_git(
        run, root, ["git", "rev-parse", "--git-path", "MERGE_HEAD"]
    )
    if _returncode(completed) != 0:
        return False
    raw = _stream_text(completed, "stdout").strip()
    if not raw:
        return False
    path = Path(raw)
    if not path.is_absolute():
        path = root / path
    return path.is_file()


def unmerged_paths(run: Callable[..., Any], workspace: Any) -> List[str]:
    """The paths git still reports as unmerged, by the diff query.

    Args:
        run: The process runner.
        workspace: The repository.

    Returns:
        Repository-relative paths, in git's order.

    Raises:
        ConflictScanError: The query itself failed — an empty answer would
            be indistinguishable from "no conflicts", which is the one
            wrong answer this function must not give.
    """
    completed = _run_git(
        run,
        Path(workspace),
        ["git", "diff", "--name-only", "--diff-filter=U"],
    )
    if _returncode(completed) != 0:
        raise ConflictScanError(
            "git diff --name-only --diff-filter=U failed: "
            + _stream_text(completed, "stderr").strip()
        )
    return [
        line.strip()
        for line in _stream_text(completed, "stdout").splitlines()
        if line.strip()
    ]


def porcelain_unmerged_paths(
    run: Callable[..., Any], workspace: Any
) -> List[str]:
    """The unmerged paths as ``git status --porcelain`` reports them.

    This is the machine check's spelling (the manifest uses the diff query
    the requirement names).  Both answer the same question; keeping the
    check on porcelain means "no unmerged path remains" is decided by the
    same surface a human sees when they run ``git status``.

    Args:
        run: The process runner.
        workspace: The repository.

    Returns:
        Repository-relative paths with an unmerged status pair.

    Raises:
        ConflictScanError: The query failed.
    """
    completed = _run_git(
        run,
        Path(workspace),
        ["git", "status", "--porcelain", "-z", "--untracked-files=no"],
    )
    if _returncode(completed) != 0:
        raise ConflictScanError(
            "git status --porcelain failed: "
            + _stream_text(completed, "stderr").strip()
        )
    fields = [
        field
        for field in _stream_text(completed, "stdout").split("\0")
        if field
    ]
    paths: List[str] = []
    index = 0
    while index < len(fields):
        field = fields[index]
        index += 1
        if len(field) < 4:
            continue
        status = field[:2]
        if status in UNMERGED_PORCELAIN_STATUSES:
            paths.append(field[3:])
        if "R" in status or "C" in status:
            # A rename/copy occupies two fields; the old path is not a
            # separate entry.
            index += 1
    return paths


def collect_manifest(
    run: Callable[..., Any], workspace: Any
) -> ConflictManifest:
    """Collect the unmerged paths and count each file's conflict blocks.

    Args:
        run: The process runner.
        workspace: The repository.

    Returns:
        The manifest.  ``total_files == 0`` means the failed command did
        not leave a content conflict.

    Raises:
        ConflictScanError: The unmerged-path query failed.
    """
    root = Path(workspace)
    files: List[ConflictFile] = []
    for relative in unmerged_paths(run, root):
        try:
            text = (root / relative).read_text(
                encoding="utf-8", errors="replace"
            )
        except OSError:
            # A delete/modify conflict has no file on one side; the path is
            # still unmerged, and its block count is genuinely zero.
            text = ""
        hunks = sum(
            1
            for line in text.splitlines()
            if line.startswith(CONFLICT_MARKER)
        )
        files.append(ConflictFile(path=relative, hunks=hunks))
    return ConflictManifest(
        at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        files=tuple(files),
    )


def verify_merge_completed(
    run: Callable[..., Any],
    workspace: Any,
    *,
    old_head: str,
    merge_head: str,
) -> Dict[str, Any]:
    """Check the three facts that mean "this merge is really finished".

    Args:
        run: The process runner.
        workspace: The repository.
        old_head: ``HEAD`` before the resolution agent ran.
        merge_head: The commit ``MERGE_HEAD`` named, when it could be read.

    Returns:
        One key per fact, plus the observed commit and parents.  The
        per-fact keys are always present, so a caller can log a partial
        result without another branch.
    """
    root = Path(workspace)
    verification: Dict[str, Any] = {
        "merge_head_absent": False,
        "no_unmerged_paths": False,
        "new_merge_commit": False,
        "new_head": "",
        "first_parent": "",
        "second_parent": "",
        "expected_first_parent": old_head,
        "expected_merge_head": merge_head,
    }
    try:
        verification["merge_head_absent"] = not pending_merge(run, root)
        verification["no_unmerged_paths"] = not porcelain_unmerged_paths(
            run, root
        )
    except ConflictScanError as exc:
        verification["error"] = str(exc)

    head = _git_text(run, root, "rev-parse", "HEAD")
    verification["head"] = head
    if not head or head == old_head:
        return verification

    parents_text = _git_text(run, root, "rev-list", "--parents", "-n", "1", head)
    tokens = parents_text.split()
    parents = tokens[1:] if tokens and tokens[0] == head else []
    if parents:
        verification["first_parent"] = parents[0]
    if len(parents) >= 2:
        verification["second_parent"] = parents[1]
    verification["new_merge_commit"] = bool(
        len(parents) >= 2
        and parents[0] == old_head
        and (not merge_head or parents[1] == merge_head)
    )
    return verification


def _verification_passed(verification: Dict[str, Any]) -> bool:
    """Whether all three machine facts hold."""
    return bool(
        verification.get("merge_head_absent")
        and verification.get("no_unmerged_paths")
        and verification.get("new_merge_commit")
    )


def _abort(
    run: Callable[..., Any], workspace: Any
) -> Tuple[Dict[str, Any], Any]:
    """Abort the pending merge and verify the working tree came back.

    Args:
        run: The process runner.
        workspace: The repository.

    Returns:
        ``(state, completed)`` — the abort's exit code, the two checks that
        matter after it, and the raw process result.
    """
    root = Path(workspace)
    completed = _run_git(run, root, ["git", "merge", "--abort"])
    state: Dict[str, Any] = {
        "command": ["git", "merge", "--abort"],
        "exit_code": _returncode(completed),
        "merge_head_absent": False,
        "unmerged_paths": [],
        "ok": False,
    }
    try:
        state["merge_head_absent"] = not pending_merge(run, root)
        state["unmerged_paths"] = porcelain_unmerged_paths(run, root)
    except ConflictScanError as exc:
        state["error"] = str(exc)
        return state, completed
    state["ok"] = bool(
        state["exit_code"] == 0
        and state["merge_head_absent"]
        and not state["unmerged_paths"]
    )
    return state, completed


def abort_pending_merge(
    *, run: Callable[..., Any], workspace: Any
) -> Optional[EvidenceRecord]:
    """Abort a merge a killed run left behind, as an evidence record.

    This is the resume path's cleanup: the next run must not start by
    re-running a merge git will refuse.  ``None`` means there was nothing
    to abort — that is a normal answer, not a failure.

    Args:
        run: The process runner.
        workspace: The repository.

    Returns:
        An evidence record naming the abort command, its exit code, and the
        two post-abort checks; ``None`` when no merge was pending.
    """
    root = Path(workspace)
    if not pending_merge(run, root):
        return None

    state, completed = _abort(run, root)
    detail = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
    stdout = _stream_text(completed, "stdout")
    stdout = (stdout.rstrip("\n") + "\n" if stdout.strip() else "") + detail
    exit_code = state["exit_code"]
    if not isinstance(exit_code, int) or exit_code == 0 and not state["ok"]:
        exit_code = 1
    return EvidenceRecord(
        item_id="",
        command=["git", "merge", "--abort"],
        exit_code=exit_code,
        stdout=stdout,
        stderr=_stream_text(completed, "stderr"),
    )


# ---------------------------------------------------------------------------
# The brief
# ---------------------------------------------------------------------------


def build_brief(
    item: Any,
    manifest: ConflictManifest,
    *,
    plan_id: str,
    plan_dir: Any,
    old_head: str,
    merge_head: str,
) -> str:
    """The resolution agent's brief — its whole authorization.

    The scope is stated as hard limits, because the verification cannot
    tell a legitimate upstream change from an out-of-scope edit: both land
    inside the merge commit.  The brief is therefore where "do not touch
    anything else" is made explicit.

    Args:
        item: The requirement-book entry whose command failed.
        manifest: The conflict manifest.
        plan_id: The plan being finished.
        plan_dir: The plan's directory — off limits to the agent.
        old_head: ``HEAD`` before the merge.
        merge_head: The commit the merge was merging, when known.

    Returns:
        The brief text handed to the coding tool.
    """
    item_id = _text_field(item, "id")
    action = _text_field(item, "action")
    command = list(_field(item, "command") or [])
    file_lines = "\n".join(
        f"- {entry.path} ({entry.hunks} conflict block(s))"
        for entry in manifest.files
    )
    # Quoted for the shell command the agent is told to run: a path with a
    # space must stay one argv token.
    paths = " ".join(
        json.dumps(entry.path, ensure_ascii=False) for entry in manifest.files
    )
    expected = (
        f"HEAD must be a new merge commit whose first parent is {old_head}"
        + (f" and whose second parent is {merge_head}" if merge_head else "")
    )
    return f"""\
You are the merge-conflict resolution agent for the finishing stage (收尾)
of plan {plan_id}.

Repository (your working directory): the plan's project worktree.
The stage ran the requirement item {item_id!r} ({action}):
    {' '.join(command)}
It stopped on a real content conflict. Your job is to finish THAT merge,
carefully, and then stop.

HARD SCOPE — violating any of these fails the stage and your work is
discarded:
- Resolve conflicts ONLY in the files listed below, and only the
  `<<<<<<<` / `=======` / `>>>>>>>` blocks inside them. Do not edit any
  other file.
- Do not read or write the plan directory `{plan_dir}`. It belongs to the
  stage, not to you.
- Do not push, amend, rebase, reset, or force anything. Do not create a
  commit other than the merge commit itself.
- Do not refactor, add features, or "fix" anything unrelated. Keep the
  intent of BOTH sides: the result must be what the two branches meant
  together, not a choice of one side.
- Use the existing project tests only as a check; do not change them to
  make them pass.

Conflicted files:
{file_lines}

Steps:
1. Resolve every conflict block in every listed file; remove all conflict
   markers.
2. Stage exactly the listed files:
       git add -- {paths}
3. Check your work: run the narrowest test that covers the touched files.
   If no relevant test can be identified, at minimum run
   `git diff --check` plus a syntax check for the touched file types, and
   say what you ran.
4. Finish the merge with:
       git commit --no-edit
5. Stop. Do not push and do not create another commit.

"Done" means ALL of these are true, and the framework checks them itself:
- `.git/MERGE_HEAD` no longer exists;
- `git status --porcelain` shows no unmerged paths;
- {expected}.
"""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _default_agent_factory(workspace: Path) -> Any:
    """Build the production resolution agent through the normal dispatch.

    The import is lazy so this module stays import-light and the finishing
    package never drags the whole tool stack into import time.  Going
    through ``create_coding_tool`` is what gives the call the configured
    provider routing, the stop/spawn gate and the watchdog registration.
    """
    from coding_tool import create_coding_tool

    return create_coding_tool(
        scene=AGENT_SCENE,
        cwd=str(workspace),
    )


def _field(item: Any, name: str) -> Any:
    """One field of an item — by key or by attribute."""
    if isinstance(item, dict):
        return item.get(name)
    return getattr(item, name, None)


def _text_field(item: Any, name: str) -> str:
    """One text field of an item, empty when absent."""
    value = _field(item, name)
    return str(value) if value is not None else ""


def _env_int(name: str, default: int, *, minimum: int) -> int:
    """Read a positive integer from the environment, clamped to ``minimum``."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning(
            "[postprocess] ignoring non-integer %s=%r; using %s",
            name,
            raw,
            default,
        )
        return default
    return max(minimum, value)


def _utc_stamp() -> str:
    """A filename-safe UTC timestamp: ``20261130T123456Z``."""
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _clip(text: str, limit: int) -> str:
    """Shorten text from the right, keeping it a contiguous slice."""
    if len(text) <= limit:
        return text
    return text[:limit]
