"""The JSONL fact channel between a child executor and its parent.

Why this file exists
--------------------
A child executor does not get to open the state database.  It runs in
its own process, it may be killed at any moment, and the authority
that owns the database is the one thing that must never be written
from two directions at once.  So the child is not allowed to *apply*
anything: it is only allowed to say **what happened**, and the way it
says it is one line of JSON appended to the plan's fact file
(``plans/<id>/executor_facts.jsonl``).

The parent reads those lines in order and turns them into state.  That
is the whole protocol: there is no broker, no queue, no socket, and no
second implementation of the state machine.

What a fact row looks like
--------------------------
One JSON object per line::

    {"epoch": 2, "seq": 1, "kind": "task_completed", "task_id": "1", "ts": "..."}

* ``epoch`` is the generation the fact belongs to.  A fact from a
  superseded generation is recognisable as stale by its epoch, which is
  what lets the parent refuse it without guessing.
* ``seq`` is the fact's position in the plan's fact history.  It starts
  at one and grows by one; it is the fact's identity, and it is what
  makes a replay idempotent.
* ``kind`` and the rest of the fields are the fact itself — the child
  says what happened and nothing else.
* ``ts`` is when the fact was written, in UTC, second resolution.

The four guarantees
-------------------
* **One fact is one line, written whole.**  The line is handed to
  ``os.write`` in a single call and flushed to the disk before the
  call returns, so a reader never meets half a fact and a process that
  dies mid-write leaves the previous lines intact.
* **The sequence number only ever grows.**  An emitter numbers its
  facts ``seq_start + 1``, ``seq_start + 2``, ...  The parent keeps the
  sequence number of the last fact it applied (``last_applied_seq``)
  and hands it back when the child restarts, so a restart continues the
  history instead of starting a second one.
* **The child writes facts and nothing else.**  This module imports
  the standard library only: no ``state_authority``, no
  ``state_machine``, no ``sqlite3``.  The file is the only route a
  child's fact can take to the authority.
* **A damaged line is skipped, not fatal.**  A line that is not valid
  JSON — the tail of a file whose writer was killed, a byte that did
  not survive the disk — is logged and passed over.  The pump that
  applies the facts must not stop because one line is broken.

What this module deliberately does not do
-----------------------------------------
It does not apply anything, and it does not decide whether a fact is
acceptable.  The authority owns both: a fact is a *claim*, and turning
a claim into state is the authority's job alone.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, Mapping


__all__ = [
    "FACTS_FILENAME",
    "FactEmitter",
    "facts_path",
    "read_facts",
]


#: The fact file's name **inside** the plan's directory.
#:
#: It is a name, not a path: the fact file belongs to one plan and
#: lives where that plan's other artefacts live.
FACTS_FILENAME = "executor_facts.jsonl"


_LOG = logging.getLogger(__name__)


#: Serialises the appends of one process.
#:
#: The write itself is atomic (one ``os.write`` of the whole line on a
#: file opened ``O_APPEND``), so two emitters cannot interleave halves
#: of their lines even without this lock.  The lock is here for the
#: other half of the story: it keeps the sequence number a caller
#: receives and the bytes on the disk in one order.
_APPEND_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# Paths and timestamps
# ---------------------------------------------------------------------------


def facts_path(plan_dir: Any) -> Path:
    """The path of the fact file inside ``plan_dir``."""
    return Path(plan_dir) / FACTS_FILENAME


def _now_iso() -> str:
    """The current UTC time, in the shape the authority's rows carry."""
    return (
        datetime.now(tz=timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _append_line(path: Path, payload: Mapping[str, Any]) -> None:
    """Append one JSON object as a single line, durably.

    One ``O_APPEND`` write of the whole line, then ``fsync``.  The write
    is a single system call, so two writers cannot interleave halves of
    their lines, and a writer that dies mid-write leaves the previous
    lines untouched — the file is a list of whole facts, never a fact
    in halves.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (
        json.dumps(payload, ensure_ascii=False, default=str) + "\n"
    ).encode("utf-8")
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        written = 0
        while written < len(data):
            written += os.write(fd, data[written:])
        os.fsync(fd)
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------
# The emitter
# ---------------------------------------------------------------------------


class FactEmitter:
    """Appends fact rows to one plan's fact file.

    An emitter belongs to one generation of one plan: it carries that
    generation's ``epoch``, and it numbers its facts from
    ``seq_start + 1``.  The parent hands the emitter the sequence
    number of the last fact it applied, so an emitter that is created
    after a restart continues the plan's fact history instead of
    starting a second one over the same file.

    Attributes:
        plan_dir: The plan's directory.  The fact file lives in it.
        epoch: The generation the facts belong to.
        seq_start: The sequence number the plan's facts have reached.
            The first fact this emitter writes is ``seq_start + 1``.
    """

    def __init__(self, plan_dir: Any, epoch: int, seq_start: int = 0) -> None:
        self._plan_dir = Path(plan_dir)
        self._path = facts_path(self._plan_dir)
        self._epoch = int(epoch)
        self._next_seq = int(seq_start) + 1

    @property
    def plan_dir(self) -> Path:
        """The plan's directory."""
        return self._plan_dir

    @property
    def path(self) -> Path:
        """The fact file this emitter appends to."""
        return self._path

    @property
    def epoch(self) -> int:
        """The generation the facts belong to."""
        return self._epoch

    @property
    def next_seq(self) -> int:
        """The sequence number the next fact will carry."""
        return self._next_seq

    def emit(self, fact: Mapping[str, Any]) -> int:
        """Append one fact and return the sequence number it got.

        The fact's own fields are written after the emitter's
        ``epoch`` and ``seq``, and the timestamp last.  The emitter
        owns ``epoch`` and ``seq``: a fact that carries its own would be
        a second source of truth for the two fields the authority
        compares, so the emitter's values are the ones that are written.

        Raises:
            TypeError: The fact is not a mapping of fields.
        """
        if not isinstance(fact, Mapping):
            raise TypeError(
                "a fact must be a mapping of fields, not %s"
                % type(fact).__name__
            )
        with _APPEND_LOCK:
            seq = self._next_seq
            _append_line(self._path, self._row(fact, seq))
            self._next_seq = seq + 1
        return seq

    def _row(self, fact: Mapping[str, Any], seq: int) -> Dict[str, Any]:
        """The row as it is written: the emitter's fields, then the fact's."""
        row: Dict[str, Any] = {"epoch": self._epoch, "seq": seq}
        for key, value in fact.items():
            name = str(key)
            if name in ("epoch", "seq"):
                continue
            row[name] = value
        row.setdefault("ts", _now_iso())
        return row


# ---------------------------------------------------------------------------
# The reader
# ---------------------------------------------------------------------------


def read_facts(path: Any) -> Iterator[Dict[str, Any]]:
    """Yield the fact rows of ``path``, in the order they were written.

    ``path`` is the fact file itself; a plan's directory is accepted
    too, and the fact file inside it is read.  A file that does not
    exist yields nothing — a plan that has produced no fact yet is not
    an error.

    A line that is not a JSON object is skipped and logged: the tail of
    a file whose writer was killed must not stop the reader that is
    applying the facts before it.
    """
    target = Path(path)
    if target.is_dir():
        target = target / FACTS_FILENAME
    if not target.is_file():
        return
    # A file that was cut in the middle of a byte sequence is damaged,
    # not unreadable: the damaged line is skipped like any other.
    with target.open("r", encoding="utf-8", errors="replace") as handle:
        for raw in handle:
            line = raw.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                _LOG.warning("skipping a damaged fact line in %s", target)
                continue
            if not isinstance(row, dict):
                _LOG.warning(
                    "skipping a fact line that is not an object in %s", target
                )
                continue
            yield row