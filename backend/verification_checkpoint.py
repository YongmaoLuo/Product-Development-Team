"""Round-local checkpoints for the cross-verify budget ladder.

What this is for
----------------
The cross-verify step runs a task's own ``test_command`` on a ladder
of budgets (see :mod:`verify_budget`).  When the first rung times out,
the next rung starts **from zero**: every command runs again and every
test node that already passed runs again.  The work the first rung
finished is thrown away, and the only thing the second rung learns from
it is "it did not finish".

That is the waste this module removes.  A checkpoint remembers what a
run **already finished**, so the next rung can skip it and spend its
budget on what is left.

The key is ``(command, tree_sha)``
----------------------------------
A checkpoint is only worth reusing when it describes **the same
command on the same tree**:

* the **command** is the command text, verbatim — a checkpoint is
  never applied to a different command, and the command is never
  rewritten to "narrower" (no ``files_to_modify`` targeting);
* the **tree sha** is the HEAD of the tree the command ran against.  A
  different sha means different code, so every result the checkpoint
  holds describes code that is no longer there.

Either half failing means the checkpoint does not apply.  A tree sha
that cannot be read at all is the same answer: the checkpoint is not
used.  Failing closed is the only safe direction — a checkpoint that
cannot be trusted must never be read as if it could.

What lives in a checkpoint directory
------------------------------------
``progress.jsonl``
    One row per finished command attempt: the command text, the tree
    sha, the attempt number, the exit code, whether the command timed
    out, and where its output was written.

``nodes.jsonl``
    One row per pytest node that finished: the node id, its status,
    how long it took and when it was seen.  The rows are written by the
    **child** pytest process (through the hook in
    ``backend/tests/conftest.py``), which is the only party that knows
    which node finished.

``output.log``
    The output of every attempt, **appended** — never overwritten.  A
    second attempt therefore cannot erase what the first one produced,
    and a reader can still recover the earlier attempt's output after
    the later one has run.

Damage
------
A checkpoint that cannot be read is not a checkpoint.  A truncated
JSONL line, a line that is not JSON at all, or a row whose tree sha
does not match the tree being verified now: the **whole** checkpoint is
discarded and every command runs again from scratch.  A half-believed
checkpoint is worse than none — it would let a result that describes
some other tree, or a truncated record, count as evidence.

Lifecycle
---------
A checkpoint belongs to **one** verification upgrade chain — one call
of ``AutonomousAgent._cross_verify_test_result``.  The directory is
therefore per chain, and it is removed when the chain ends: a verdict
was reached, or the ladder was exhausted.  The next chain, and the
next round instance, start with nothing to read.  Reuse across chains
is not a degraded mode of this feature; it does not exist.

The directory lives under the **plan** directory, never inside the
verified tree: the tree being verified is the thing whose state the
verification is a statement about, and a checkpoint written into it
would be a change to the very thing being measured.

Writes never fail a run
-----------------------
Everything this module writes is **best effort**.  A checkpoint is a
record of what happened; the disk it lands on is not part of what is
being measured, and a full disk must not turn into a failed
verification.  A write that cannot be made is skipped, the attempt is
simply not recorded, and the run continues — the next rung then runs
that command again, which is always correct, just slower.

The attempt number
------------------
Every recorded attempt is numbered from **1**, which is the numbering
the ``command_timed`` fact uses (``verification_worker`` clamps it to
``max(1, ...)``).  This path does **not** emit that fact: the fact
writer belongs to the verification-worker path, and this module only
records what the cross-verify chain itself did.  The attempt number of
a chain is therefore asserted through ``progress.jsonl`` and the
cross-verify events, and the two agree with the ``command_timed``
convention.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

__all__ = [
    "CHECKPOINT_DIR_NAME",
    "MAX_NARROW_FLAG_CHARS",
    "NODE_LOG_ENV",
    "NODE_COMMAND_ENV",
    "CommandRecord",
    "CheckpointState",
    "VerificationCheckpoint",
    "append_node_result",
    "record_pytest_report",
    "read_jsonl",
    "narrow_to_pending_nodes",
    "is_inside",
    "path_is_ignored",
]


#: The directory the checkpoints of a plan live in.
CHECKPOINT_DIR_NAME = "verification_checkpoints"

#: The environment variable that tells a pytest run where to append
#: its per-node results.  Unset means "no checkpoint" — the hook that
#: reads it is inert, and nothing is written.
NODE_LOG_ENV = "PDT_VERIFICATION_CHECKPOINT_NODE_LOG"

#: The environment variable that tells the pytest run **which** command
#: it is running, so that a node result can be attributed to it.  The
#: rows of one ``nodes.jsonl`` therefore carry the command they belong
#: to, and two commands of the same chain do not share their nodes.
NODE_COMMAND_ENV = "PDT_VERIFICATION_CHECKPOINT_COMMAND"

#: The file the finished commands are recorded in.
PROGRESS_FILE = "progress.jsonl"

#: The file the per-node results are appended to.
NODES_FILE = "nodes.jsonl"

#: The file the output of every attempt is appended to.
OUTPUT_FILE = "output.log"


# ---------------------------------------------------------------------------
# The per-node side of the protocol
# ---------------------------------------------------------------------------


def append_node_result(
    path: Any,
    nodeid: str,
    status: str,
    *,
    duration: Optional[float] = None,
    timestamp: Optional[float] = None,
    command: str = "",
) -> Dict[str, Any]:
    """Append one pytest node result to the JSONL file at ``path``.

    The file is opened, written and closed per result: the process
    that writes it is a child that may be **killed** the moment it
    runs out of budget, and a result that stayed in a buffer would be
    lost exactly when it matters most.

    Returns the row that was written.
    """
    row: Dict[str, Any] = {
        "nodeid": str(nodeid),
        "status": str(status),
        "duration": None if duration is None else float(duration),
        "timestamp": time.time() if timestamp is None else float(timestamp),
        "command": str(command or ""),
    }
    target = Path(str(path))
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True))
        handle.write("\n")
    return row


def record_pytest_report(report: Any) -> Optional[Dict[str, Any]]:
    """Record one pytest report as a node result — when a log is named.

    The hook is **inert by default**: with ``NODE_LOG_ENV`` unset there
    is nowhere to write, so nothing is written and nothing is created.
    A whole test suite runs through here, so the hook has to be free
    when it is not asked for.

    Only the ``call`` phase is recorded.  A setup error is not a test
    that ran, and a teardown error is not a test that failed — the
    node is simply left unrecorded, which means the next attempt runs
    it again.  That is the safe direction: an unrecorded node is run
    again, a wrongly recorded one would be skipped.

    Never raises.  A checkpoint that cannot be written is a fact about
    the disk, and it must not fail the run that was being measured.
    """
    path = os.environ.get(NODE_LOG_ENV)
    if not path:
        return None
    try:
        when = str(getattr(report, "when", "") or "")
        if when != "call":
            return None
        nodeid = str(getattr(report, "nodeid", "") or "")
        if not nodeid:
            return None
        outcome = str(getattr(report, "outcome", "") or "")
        raw_duration = getattr(report, "duration", None)
        duration = None if raw_duration is None else float(raw_duration)
        return append_node_result(
            path,
            nodeid,
            outcome,
            duration=duration,
            command=os.environ.get(NODE_COMMAND_ENV, ""),
        )
    except Exception:  # noqa: BLE001 - a checkpoint never fails a run
        return None


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def read_jsonl(path: Any) -> Tuple[List[Dict[str, Any]], bool]:
    """The rows of the JSONL file at ``path``, and whether it is damaged.

    A file that cannot be read, a line that is not JSON, a line that is
    JSON but not an object, and a file that ends in the middle of a
    line are all the same thing: the file cannot be trusted.  The
    second element of the return value says so, and the caller discards
    the whole checkpoint rather than believing part of it.
    """
    target = Path(str(path))
    if not target.exists():
        return [], False
    try:
        text = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return [], True
    rows: List[Dict[str, Any]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            row = json.loads(stripped)
        except (TypeError, ValueError):
            return [], True
        if not isinstance(row, dict):
            return [], True
        rows.append(row)
    return rows, False


# ---------------------------------------------------------------------------
# The state
# ---------------------------------------------------------------------------


@dataclass
class CommandRecord:
    """What one command attempt finished with."""

    command: str
    tree_sha: str
    attempt: int
    exit_code: Optional[int]
    timed_out: bool
    output_path: str
    output_offset: int
    output_length: int
    timestamp: float

    @property
    def completed(self) -> bool:
        """Whether the command finished with an exit code of its own."""
        return not self.timed_out and self.exit_code is not None

    @property
    def passed(self) -> bool:
        """Whether the command finished **and** it exited zero."""
        return self.completed and self.exit_code == 0

    def to_row(self) -> Dict[str, Any]:
        """The row this record is written as."""
        return {
            "command": self.command,
            "tree_sha": self.tree_sha,
            "attempt": self.attempt,
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
            "completed": self.completed,
            "output_path": self.output_path,
            "output_offset": self.output_offset,
            "output_length": self.output_length,
            "timestamp": self.timestamp,
        }

    @classmethod
    def from_row(cls, row: Dict[str, Any]) -> "CommandRecord":
        """The record a row describes — a row of the wrong shape is skipped."""
        exit_code = row.get("exit_code")
        if exit_code is not None:
            try:
                exit_code = int(exit_code)
            except (TypeError, ValueError):
                exit_code = None
        try:
            attempt = int(row.get("attempt", 0))
        except (TypeError, ValueError):
            attempt = 0
        try:
            offset = int(row.get("output_offset", 0))
        except (TypeError, ValueError):
            offset = 0
        try:
            length = int(row.get("output_length", 0))
        except (TypeError, ValueError):
            length = 0
        try:
            timestamp = float(row.get("timestamp", 0.0))
        except (TypeError, ValueError):
            timestamp = 0.0
        return cls(
            command=str(row.get("command") or ""),
            tree_sha=str(row.get("tree_sha") or ""),
            attempt=attempt,
            exit_code=exit_code,
            timed_out=bool(row.get("timed_out")),
            output_path=str(row.get("output_path") or ""),
            output_offset=offset,
            output_length=length,
            timestamp=timestamp,
        )


@dataclass
class CheckpointState:
    """What a checkpoint holds, as read back from disk."""

    #: The finished command attempts, keyed by the command text.
    records: Dict[str, CommandRecord] = field(default_factory=dict)

    #: The pytest node results, keyed by the command text.
    nodes: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)

    #: Whether the files were damaged and the whole checkpoint was dropped.
    corrupt: bool = False

    #: Whether the checkpoint described another tree and was dropped.
    stale: bool = False

    def record_for(self, command: str) -> Optional[CommandRecord]:
        """The record of ``command``, or ``None``."""
        return self.records.get(str(command))

    def passed_nodes(self, command: str) -> List[str]:
        """The node ids of ``command`` that are known to have passed."""
        seen: List[str] = []
        for row in self.nodes.get(str(command), []):
            nodeid = str(row.get("nodeid") or "")
            status = str(row.get("status") or "")
            if nodeid and status == "passed" and nodeid not in seen:
                seen.append(nodeid)
        return seen


# ---------------------------------------------------------------------------
# The checkpoint
# ---------------------------------------------------------------------------


class VerificationCheckpoint:
    """The checkpoint of one verification upgrade chain.

    The directory is created lazily: a chain that never writes anything
    leaves no directory behind, and a chain whose tree has no sha never
    gets one at all.
    """

    def __init__(self, directory: Any, tree_sha: str) -> None:
        self.directory = Path(str(directory))
        self.tree_sha = str(tree_sha or "")
        self.state = CheckpointState()

    # -- the files ---------------------------------------------------------

    @property
    def progress_path(self) -> Path:
        """Where the finished command attempts are recorded."""
        return self.directory / PROGRESS_FILE

    @property
    def nodes_path(self) -> Path:
        """Where the pytest node results are appended."""
        return self.directory / NODES_FILE

    @property
    def output_path(self) -> Path:
        """Where the output of every attempt is appended."""
        return self.directory / OUTPUT_FILE

    # -- reading -----------------------------------------------------------

    def load(self) -> CheckpointState:
        """Read the checkpoint, dropping it whole when it cannot be trusted.

        The tree sha is part of the read: a checkpoint written against
        another tree describes code that is no longer here, so it is
        dropped whole rather than partly believed.

        A tree sha that is **not known** is the same answer as a tree
        sha that does not match.  A checkpoint whose key cannot be
        completed is not a checkpoint: with no sha there is nothing to
        compare the stored rows against, so nothing in them may be
        believed — the check is skipped only when there is something
        to check against, and a missing sha means there is not.
        """
        state = CheckpointState()
        if not self.tree_sha:
            state.stale = True
            self.discard()
            self.state = state
            return state
        rows, corrupt = read_jsonl(self.progress_path)
        if corrupt:
            state.corrupt = True
            self.discard()
            self.state = state
            return state
        node_rows, corrupt = read_jsonl(self.nodes_path)
        if corrupt:
            state.corrupt = True
            self.discard()
            self.state = state
            return state

        for row in rows:
            record = CommandRecord.from_row(row)
            if not record.command:
                continue
            if record.tree_sha != self.tree_sha:
                state.stale = True
                self.discard()
                self.state = state
                return state
            state.records[record.command] = record

        for row in node_rows:
            command = str(row.get("command") or "")
            if not command:
                continue
            state.nodes.setdefault(command, []).append(row)

        self.state = state
        return state

    def record_for(self, command: str) -> Optional[CommandRecord]:
        """The record of ``command`` in the state read last."""
        return self.state.record_for(command)

    def passed_nodes(self, command: str) -> List[str]:
        """The node ids of ``command`` that are known to have passed."""
        return self.state.passed_nodes(command)

    # -- writing -----------------------------------------------------------

    def record_command(
        self,
        command: str,
        *,
        attempt: int,
        exit_code: Optional[int],
        timed_out: bool,
        output: str = "",
    ) -> Optional[CommandRecord]:
        """Record what one attempt of ``command`` finished with.

        The output is appended to the output log and the row points at
        the place it was written, so a later attempt can still read
        what this one produced.

        Never raises.  A checkpoint that cannot be written is a fact
        about the disk, not about the code being verified, and it must
        not fail the run that was being measured.  Returns ``None``
        when the attempt could not be recorded — the caller then knows
        that nothing about this attempt may be believed, which is the
        safe direction: the next rung runs the command again.
        """
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            written = self.append_output(output)
            if written is None:
                return None
            offset, length = written
            record = CommandRecord(
                command=str(command),
                tree_sha=self.tree_sha,
                attempt=int(attempt),
                exit_code=exit_code,
                timed_out=bool(timed_out),
                output_path=str(self.output_path),
                output_offset=offset,
                output_length=length,
                timestamp=time.time(),
            )
            with open(self.progress_path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(record.to_row(), ensure_ascii=False, sort_keys=True))
                handle.write("\n")
        except OSError:
            return None
        self.state.records[record.command] = record
        return record

    def append_output(self, text: str) -> Optional[Tuple[int, int]]:
        """Append ``text`` to the output log; return its offset and length.

        The log is **appended** to, never rewritten: the output of an
        earlier attempt stays readable after a later one has run.

        Returns ``None`` when the output could not be appended.  A
        checkpoint that cannot be written must not fail the run that
        was being measured, so the failure is swallowed here and the
        attempt goes unrecorded.
        """
        payload = str(text or "").encode("utf-8")
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            with open(self.output_path, "ab") as handle:
                handle.write(b"\n")
                offset = handle.tell()
                handle.write(payload)
        except OSError:
            return None
        return offset, len(payload)

    def read_output(self, record: Optional[CommandRecord]) -> str:
        """The output a record points at — empty when it cannot be read."""
        if record is None:
            return ""
        if not record.output_path or record.output_length <= 0:
            return ""
        try:
            with open(record.output_path, "rb") as handle:
                handle.seek(record.output_offset)
                data = handle.read(record.output_length)
        except OSError:
            return ""
        return data.decode("utf-8", errors="replace")

    # -- removal -----------------------------------------------------------

    def discard(self) -> None:
        """Drop the contents of the checkpoint, keeping the directory.

        The next attempt rebuilds them.  This is what a damaged or
        stale checkpoint gets: the whole thing, not the part that
        happened to parse.
        """
        for path in (self.progress_path, self.nodes_path, self.output_path):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                pass

    def cleanup(self) -> None:
        """Remove the checkpoint directory.  The chain is over."""
        self.state = CheckpointState()
        shutil.rmtree(self.directory, ignore_errors=True)


# ---------------------------------------------------------------------------
# Where a checkpoint may live
# ---------------------------------------------------------------------------


def is_inside(path: Any, ancestor: Any) -> bool:
    """Whether ``path`` is ``ancestor`` or lies inside it."""
    try:
        target = Path(str(path)).resolve()
        root = Path(str(ancestor)).resolve()
    except OSError:
        return False
    return target == root or root in target.parents


def path_is_ignored(repo_root: Any, path: Any) -> bool:
    """Whether git ignores ``path`` inside ``repo_root``.

    A directory the repository's own ignore rules cover does not make
    the working tree dirty — the plan directory is such a directory in
    production, and that is why the checkpoint may live there without
    changing the tree the verification is a statement about.

    A git that cannot answer says **no**: an unknown path is treated as
    one that would show up, which is the direction that keeps the
    verified tree clean.
    """
    try:
        result = subprocess.run(
            ["git", "check-ignore", "-q", "--", str(path)],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
        )
    except (OSError, ValueError):
        return False
    return result.returncode == 0


# ---------------------------------------------------------------------------
# Narrowing a command to the nodes that are left
# ---------------------------------------------------------------------------


def _last_segment(command: str) -> str:
    """The last segment of a shell pipeline — what the flags land on."""
    parts = str(command or "").split("&&")
    for separator in ("||", ";", "|"):
        expanded: List[str] = []
        for part in parts:
            expanded.extend(part.split(separator))
        parts = expanded
    for part in reversed(parts):
        stripped = part.strip()
        if stripped:
            return stripped
    return ""


#: The most characters the appended ``--deselect`` flags may take.
#:
#: The flags are appended to the command text, and the whole text is
#: handed to a shell — so it counts against the operating system's
#: argument limit.  A suite with thousands of finished nodes would
#: otherwise produce a command the operating system refuses to start,
#: and a runner that cannot start is a runner error, which would read
#: as a failed verification rather than as a command that was too long.
#:
#: A command that cannot be narrowed within the limit is simply not
#: narrowed: the whole command runs again, which is always correct,
#: just slower.
MAX_NARROW_FLAG_CHARS = 32768


def narrow_to_pending_nodes(
    command: str, passed_nodes: Sequence[str]
) -> Optional[Tuple[str, List[str]]]:
    """``command`` with the nodes that already passed deselected.

    Returns ``None`` when the command cannot be narrowed safely, and
    the caller then runs the command whole — which is always correct,
    just slower.

    The narrowing is refused unless the command's **last** segment is a
    pytest invocation: appending flags to the end of a pipeline that
    ends in something else (``| tee log``) would put them in the wrong
    place, and a command that redirects its output would have its
    redirection broken.  The command text itself is never rewritten —
    the flags are appended, and the command the checkpoint is keyed by
    and the one that is reported stays the original.

    The flags are also capped: a command whose flags would grow past
    :data:`MAX_NARROW_FLAG_CHARS` is not narrowed at all.
    """
    if not passed_nodes:
        return None
    segment = _last_segment(command)
    if not segment:
        return None
    if "pytest" not in segment:
        return None
    if any(character in segment for character in "<>"):
        return None
    flags = " ".join(
        "--deselect {0}".format(shlex.quote(str(nodeid)))
        for nodeid in passed_nodes
    )
    if len(flags) > MAX_NARROW_FLAG_CHARS:
        return None
    return "{0} {1}".format(command, flags), [str(nodeid) for nodeid in passed_nodes]
