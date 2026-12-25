"""Append-only ledger of the processes a plan owns.

Why this file exists
--------------------
The backend spawns a four-layer process tree — executor, sub-agents,
VP services, helper tools — and every layer detaches from its parent.
The in-memory handles therefore die with the backend process: after a
restart, nothing knows which pids the plan started, and every one of
them is an orphan nobody will ever reap.

The ledger is the durable answer to that question. It is the *only*
answer: there is no second copy to reconcile against, so it has to be
right about three things at once.

**It must be append-only.** The file is JSONL: one JSON object per
line. A crash can leave a torn final line, and it can only ever leave a
torn *final* line, because every write is a single ``O_APPEND`` write
of a complete line. A reader that skips the line it cannot parse still
recovers every event before it. Replacing the file wholesale would make
one bad write destroy the history.

**It must be durable before it is trusted.** A spawn that was recorded
but not flushed is a process nobody owns — exactly the failure this
ledger exists to prevent. So every append is followed by ``fsync``.

**It must distinguish "gone" from "never ours".** A live set is a fold
over the events: a ``spawn`` puts a pid in, an exit takes it out. An
exit for a pid that was never spawned is still recorded (it is evidence
that something happened) but it does not create a phantom live record.

Reading never raises. A missing file is an empty ledger, a corrupt line
is skipped, an unreadable file is an empty ledger. A ledger that cannot
be read must not take the backend down with it — the caller decides
what an unreadable ledger means for *its* decision, and that decision
must not be "crash".

**It must read the old file too.** Plans started before the switch have
a ``managed_services.json`` — one whole-file dict — instead of an
event log. The reader normalises that file into the *same* records the
log produces, so there is one kind of record downstream and one code
path that reaps, instead of a second reader that has to be kept in
step. Once the event log records a spawn, it is the whole truth: a pid
left behind in the old file may have been reaped long ago and may
since have been handed to somebody else.

Scope
-----
This module is the ledger itself: the record schema, the append, the
read, and the fold. It deliberately does **not** spawn, signal or
reap anything — the reaper reads this file and acts on it. Keeping the
writer and the killer apart is what makes the file trustworthy: a
process that is only ever *recorded* here cannot be killed by accident.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from process_identity import executable_identity

#: This module's logger.  The ledger's own failures are reported here
#: and nowhere else: a ledger that could not be compacted is worth a
#: line, but not worth an exception.
logger = logging.getLogger(__name__)

#: Name of the ledger file inside a plan directory.
LEDGER_FILENAME = "process_ledger.jsonl"

#: The line breaks a text reader counts as one.  A ledger is JSONL, so
#: its lines end with ``\n``; the other two are what the text reader
#: would have split on as well, and a ledger read in pieces has to be
#: split the same way a ledger read in one go is.
_LINE_BREAK = re.compile(r"\r\n|\r|\n")

#: Name of the *legacy* ledger file inside a plan directory.
#:
#: Ownership used to be kept in one whole-file dict written by
#: ``service_manager``. Plans started before the switch still have only
#: that file on disk, so the reader has to understand it — a backend
#: that cannot read the old file forgets the processes it spawned, and
#: they are never reaped.
LEGACY_LEDGER_FILENAME = "managed_services.json"

#: The role given to a process found in the legacy ledger. Every
#: service the old ledger recorded was a VP service, so there is
#: nothing else it could have been.
_ROLE_VP_SERVICE = "vp_service"

#: The roles a recorded process may have.
#:
#: A closed set on purpose. The reaper decides what to do with a
#: process by its role, and an unknown role would mean the reaper had
#: to guess — so the guess is refused at the door instead, with a
#: ``ValueError`` naming the offending role.
ROLES = (
    "executor",
    "repair_executor",
    "subagent",
    "vp_service",
    "tool",
)

#: Event written when a process is started.
EVENT_SPAWN = "spawn"

#: Default event written when a process ends.
EVENT_EXIT = "exit"

#: Event names that end a process' life, used when an event does not
#: carry an explicit ``terminal`` flag.
#:
#: This set is what keeps a *non*-terminal annotation — a reaper
#: reporting that it could not identify a process, say — from being
#: mistaken for "the process is gone". Only the reaper knows which
#: names it will use, so the list is the shared vocabulary between the
#: two modules.
TERMINAL_EVENTS = frozenset(
    {
        "exit",
        "killed",
        "reaped",
        "terminated",
        "died",
        "gone",
    }
)

#: ``state`` of a process that is still running.
STATE_ALIVE = "alive"

#: ``state`` of a process that has ended.
STATE_EXITED = "exited"

#: The fields a :class:`ProcessRecord` is made of, in the order the
#: contract fixes them.
_RECORD_FIELDS = (
    "plan_id",
    "role",
    "pid",
    "pgid",
    "create_time",
    "cmdline",
    "cwd",
    "owner_pid",
    "owner_role",
    "epoch",
    "token",
    "state",
    "created_at",
    "ended_at",
    "argv0_alias",
)

#: Serialises appends from concurrent threads (the backend spawns and
#: reaps from several threads at once). POSIX ``O_APPEND`` already
#: makes each individual line atomic with respect to other writers; the
#: lock additionally keeps the open/append/close sequence indivisible
#: for *this* process, so a crash between two appends cannot leave a
#: half-written line behind.
_ledger_lock = threading.Lock()


def _normalise_cmdline(value: Any) -> Tuple[str, ...]:
    """Coerce a command line into a tuple of strings.

    A bare string is a one-element command line, not a sequence of
    characters — ``"python cli.py"`` is one command, and splitting it
    would compare a command against its own characters.
    """
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    return tuple(str(part) for part in value)


def _as_int(value: Any, default: int = 0) -> int:
    """Best-effort int coercion for values read back from disk."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float = 0.0) -> float:
    """Best-effort float coercion for values read back from disk."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


@dataclass
class ProcessRecord:
    """One process the backend started on a plan's behalf.

    The identity fields (``pid`` + ``create_time`` + ``cmdline``) are
    what make it safe to act on later: pids are reused, so the pid
    alone does not identify a process — the kernel's creation time does.
    ``owner_pid`` / ``owner_role`` say who started it, which is what
    lets a shutdown sweep distinguish "our process" from "somebody
    else's process that happens to have the same pid".

    ``epoch`` and ``token`` say **which generation** the process belongs
    to.  They are what makes a fact recognisable as stale: a fact written
    by an older generation is late, not current, and the recovery scan
    and the orphan reaper both find their processes by the token.
    """

    plan_id: str
    role: str
    pid: int
    pgid: int
    create_time: float
    cmdline: Tuple[str, ...]
    cwd: str
    owner_pid: int
    owner_role: str
    epoch: int = 0
    token: str = ""
    state: str = STATE_ALIVE
    created_at: float = field(default_factory=time.time)
    ended_at: Optional[float] = None
    #: The identity of the executable the row registered, independent of
    #: where it lives (``"python"``, ``"pypy"``, ``"bash"``, …).
    #:
    #: The path in ``cmdline[0]`` is not that identity: macOS's
    #: framework launcher rewrites ``argv[0]`` a moment after the exec,
    #: so the same process answers two different paths, and a comparison
    #: made on the spelling alone can never succeed.  The alias is what
    #: the live process is compared against, so both sides are read
    #: under one ruler.
    #:
    #: Rows written before this field existed do not carry it; they are
    #: normalised from the spelling they do carry, when they are read.
    argv0_alias: str = ""

    def __post_init__(self) -> None:
        if self.role not in ROLES:
            raise ValueError(
                "unknown process role %r (expected one of: %s)"
                % (self.role, ", ".join(ROLES))
            )
        # Normalised here rather than at the call site so that every
        # record — however it was built — carries an immutable command
        # line. A mutable list would let a caller change what the
        # ledger says a process was running after the fact.
        self.cmdline = _normalise_cmdline(self.cmdline)
        # The generation is normalised the same way: a record read back
        # from disk may carry anything at all, and a fact whose epoch is
        # not a number cannot be compared with the epoch it expects.
        self.epoch = _as_int(self.epoch)
        self.token = str(self.token or "")
        self.argv0_alias = str(self.argv0_alias or "").strip() or (
            executable_identity(self.cmdline[0]) if self.cmdline else ""
        )

    def to_dict(self) -> Dict[str, Any]:
        """JSON-serialisable form of the record."""
        return asdict(self)


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
def ledger_path(plan_dir: Any) -> Path:
    """Path of the ledger file inside ``plan_dir``."""
    return Path(plan_dir) / LEDGER_FILENAME


def legacy_ledger_path(plan_dir: Any) -> Path:
    """Path of the legacy ledger file inside ``plan_dir``."""
    return Path(plan_dir) / LEGACY_LEDGER_FILENAME


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------
def _append_line(path: Path, payload: Dict[str, Any]) -> None:
    """Append one JSON object as a single line, durably.

    One ``O_APPEND`` write of the whole line, then ``fsync``. The write
    is a single system call so that two writers cannot interleave
    halves of their lines; the ``fsync`` is what makes the line
    survive the machine losing power, which is the case the ledger
    exists for.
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


def record_event(
    plan_dir: Any,
    event: str,
    *,
    terminal: bool = False,
    **fields: Any,
) -> Dict[str, Any]:
    """Append an arbitrary event to the ledger.

    The general form of the two named operations below. A non-terminal
    event annotates the ledger without changing the live set — a reaper
    reporting that it could not identify a process belongs here, since
    that process is still running.

    ``terminal=True`` marks the event as ending the process' life;
    without it, an event whose name is not in :data:`TERMINAL_EVENTS`
    leaves the live set untouched.
    """
    payload: Dict[str, Any] = {
        "event": str(event),
        "ts": time.time(),
        "terminal": bool(terminal),
    }
    payload.update(fields)
    with _ledger_lock:
        _append_line(ledger_path(plan_dir), payload)
    return payload


def _coerce_record(record: Any) -> ProcessRecord:
    """Accept a :class:`ProcessRecord` or a mapping describing one."""
    if isinstance(record, ProcessRecord):
        return record
    if isinstance(record, Mapping):
        values = {
            name: record[name]
            for name in _RECORD_FIELDS
            if name in record
        }
        return ProcessRecord(**values)
    raise TypeError(
        "record must be a ProcessRecord or a mapping, got %s"
        % type(record).__name__
    )


def record_spawn(plan_dir: Any, record: Any) -> None:
    """Record that a process was started.

    The event is written before the caller acts on the process, so a
    crash right after the spawn still leaves the pid on record — an
    orphan nobody knows about is the failure this ledger prevents.

    The record is stored as *alive*: a spawn is the statement that the
    process is running, so any stale ``state`` on the object handed in
    is overwritten rather than carried into the ledger.

    The event names the generation — ``role``, ``epoch`` and ``token`` —
    at the top level as well as inside the record.  A reader that wants
    to know "which generation is this process of" must not have to dig
    into a nested dict to find out, and the orphan reaper finds its
    processes by exactly this token.
    """
    live = replace(
        _coerce_record(record),
        state=STATE_ALIVE,
        ended_at=None,
    )
    event = {
        "event": EVENT_SPAWN,
        "ts": time.time(),
        "terminal": False,
        "pid": live.pid,
        "role": live.role,
        "epoch": live.epoch,
        "token": live.token,
        "record": live.to_dict(),
    }
    with _ledger_lock:
        _append_line(ledger_path(plan_dir), event)


def record_exit(
    plan_dir: Any,
    pid: int,
    event: str = EVENT_EXIT,
    *,
    exit_code: Optional[int] = None,
    detail: Optional[str] = None,
) -> bool:
    """Record that a process ended.

    Returns ``True`` when the pid was a live record and is now gone,
    ``False`` when the ledger never knew about it. The distinction
    matters: "we started it and it ended" and "something else on this
    machine happens to have that pid" are different facts, and the
    second must not be reported as the first.

    The event is appended either way — an exit for an unknown pid is
    still evidence, and dropping it would leave the ledger unable to
    explain what happened.

    The generation — ``role``, ``epoch`` and ``token`` — is carried over
    from the live record, so an exit says which generation it ended and
    not merely which pid stopped.
    """
    pid = _as_int(pid)
    record = live_records(plan_dir).get(pid)
    ended_at = time.time()

    payload: Dict[str, Any] = {
        "event": str(event),
        "ts": ended_at,
        "terminal": True,
        "pid": pid,
        "exit_code": exit_code,
        "detail": detail,
        "ended_at": ended_at,
    }
    if record is not None:
        payload.update(
            {
                "plan_id": record.plan_id,
                "role": record.role,
                "epoch": record.epoch,
                "token": record.token,
                "pgid": record.pgid,
                "cmdline": list(record.cmdline),
                "cwd": record.cwd,
                "create_time": record.create_time,
                "owner_pid": record.owner_pid,
                "owner_role": record.owner_role,
                "started_at": record.created_at,
            }
        )
        if record.create_time > 0:
            payload["duration"] = max(0.0, ended_at - record.create_time)

    with _ledger_lock:
        _append_line(ledger_path(plan_dir), payload)
    return record is not None


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------
def _read_jsonl_events(path: Path) -> List[Dict[str, Any]]:
    """Every readable event in an event log, oldest first.

    A missing ledger reads as no events, and a line that cannot be
    parsed is skipped rather than fatal: one torn tail line from a
    crash must not cost the events that came before it.
    """
    try:
        handle = path.open("r", encoding="utf-8", errors="replace")
    except OSError:
        return []

    events: List[Dict[str, Any]] = []
    with handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except (TypeError, ValueError):
                continue  # a torn line; the rest of the ledger still reads
            if isinstance(parsed, dict):
                events.append(parsed)
    return events


def _read_jsonl_events_range(
    path: Path, offset: int, size: int
) -> Tuple[List[Dict[str, Any]], int]:
    """The events between two offsets, and the offset the reader may keep.

    Only the **complete** lines are read.  A line whose newline has not
    been written yet is a torn tail: it is left where it is, the offset
    stops at the end of the last line that was complete, and the next
    call reads the tail again — whole, once the rest of it has arrived.

    The lines are split the way the text reader splits them (on ``\\n``,
    on ``\\r`` and on ``\\r\\n``), so a ledger read in pieces and a
    ledger read in one go are the same ledger.  A line that cannot be
    parsed is skipped, exactly as the whole-file reader skips it.
    """
    global _LIVE_RECORDS_BYTES_READ
    if size <= offset:
        return [], offset
    try:
        with path.open("rb") as handle:
            handle.seek(offset)
            chunk = handle.read(size - offset)
    except OSError:
        return [], offset
    _LIVE_RECORDS_BYTES_READ += len(chunk)
    if not chunk:
        return [], offset

    # The last line that is **complete** ends at the last line break.
    # The bytes after it are a line that is still being written.
    end = max(chunk.rfind(b"\n"), chunk.rfind(b"\r"))
    if end < 0:
        return [], offset
    consumed = offset + end + 1
    text = chunk[: end + 1].decode("utf-8", errors="replace")

    events: List[Dict[str, Any]] = []
    for line in _LINE_BREAK.split(text):
        line = line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except (TypeError, ValueError):
            continue  # a torn line; the rest of the ledger still reads
        if isinstance(parsed, dict):
            events.append(parsed)
    return events, consumed


def _last_complete_offset(path: Path, size: int) -> int:
    """Where the last **complete** line of the ledger ends, in bytes.

    A ledger whose last line was only half written has no line break at
    its end, and the half line is not consumed: it is read again when
    the rest of it arrives.  The search runs backwards so that a ledger
    of any size is answered without reading all of it.
    """
    if size <= 0:
        return 0
    window = 65536
    position = size
    try:
        handle = path.open("rb")
    except OSError:
        return 0
    with handle:
        while position > 0:
            start = max(0, position - window)
            handle.seek(start)
            chunk = handle.read(position - start)
            index = max(chunk.rfind(b"\n"), chunk.rfind(b"\r"))
            if index >= 0:
                return start + index + 1
            position = start
    return 0


def _legacy_cmdline(value: Any) -> Tuple[str, ...]:
    """Command line from a legacy entry, normalised to a tuple.

    The old ledger wrote the command as a string, but the same field
    turns up as a token list in some places, so both shapes are
    accepted. A bare string is one command — not a sequence of
    characters — so ``"python cli.py"`` stays one element.
    """
    if isinstance(value, str):
        return (value,)
    if isinstance(value, (list, tuple)):
        return tuple(str(part) for part in value)
    return ()


def _legacy_record(
    entry: Mapping[str, Any], plan_id: str
) -> Optional[ProcessRecord]:
    """Build a record from one entry of the legacy ledger.

    ``None`` when the entry carries no usable pid: a service that never
    came up has no process to act on, and inventing one would put a
    phantom into the live set — a worse failure than a missing entry,
    because a phantom is a pid the reaper may act on.
    """
    pid = _as_int(entry.get("pid"), 0)
    if pid <= 0:
        return None
    return ProcessRecord(
        # The entry names its own plan when it knows it; the file's
        # plan id is the fallback for the entries that do not.
        plan_id=str(entry.get("plan_id") or plan_id),
        role=_ROLE_VP_SERVICE,
        pid=pid,
        # An absent pgid stays unknown (0) rather than being guessed
        # from the pid: killing a group the process is not in is worse
        # than killing the single process.
        pgid=_as_int(entry.get("pgid"), 0),
        create_time=_as_float(entry.get("start_epoch"), 0.0),
        cmdline=_legacy_cmdline(entry.get("start_cmd")),
        cwd=str(entry.get("cwd") or ""),
        # The old file names the process that started the service, so
        # that pid is kept. Its role is the backend's: the backend is
        # what wrote the file in the first place.
        owner_pid=_as_int(entry.get("owner_pid"), 0),
        owner_role="backend",
    )


def _read_legacy_events(plan_dir: Any) -> List[Dict[str, Any]]:
    """Events synthesised from the legacy ledger file.

    Every service in the old file becomes one ``spawn`` event, so the
    fold in :func:`live_records` sees the same shape of history
    whichever file the plan happens to have. Never raises: a damaged
    legacy file must not take the backend down, by the same rule the
    event log follows.
    """
    path = legacy_ledger_path(plan_dir)
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return []
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return []  # a corrupt file is an empty ledger, never an error
    if not isinstance(payload, Mapping):
        return []
    services = payload.get("services")
    if not isinstance(services, (list, tuple)):
        return []

    plan_id = str(payload.get("plan_id") or "")
    events: List[Dict[str, Any]] = []
    for entry in services:
        if not isinstance(entry, Mapping):
            continue
        record = _legacy_record(entry, plan_id)
        if record is None:
            continue
        events.append(
            {
                "event": EVENT_SPAWN,
                "ts": record.created_at,
                "terminal": False,
                "pid": record.pid,
                "role": record.role,
                "record": record.to_dict(),
            }
        )
    return events


def read_events(plan_dir: Any) -> List[Dict[str, Any]]:
    """Every readable event in the ledger, oldest first.

    The ledger may be in either shape: the append-only event log, or
    the whole-file dict the backend wrote before the switch. Both are
    read, and the legacy file is read only when the event log has
    nothing to say — once the event log records a spawn, it is the
    whole truth, because a pid left behind in the old file may have
    been reaped long ago and may since have been handed to somebody
    else.

    A missing ledger reads as no events, and a line that cannot be
    parsed is skipped rather than fatal: one torn tail line from a
    crash must not cost the events that came before it.
    """
    events = _read_jsonl_events(ledger_path(plan_dir))
    if any(event.get("event") == EVENT_SPAWN for event in events):
        return events

    legacy = _read_legacy_events(plan_dir)
    if not legacy:
        return events
    # The old file is the earlier of the two histories, so its events
    # come first: an exit recorded in the event log still takes a
    # legacy process out of the live set.
    return legacy + events


def _is_terminal(event: Mapping[str, Any]) -> bool:
    """Whether an event ends the life of the pid it names.

    An explicit ``terminal`` flag wins; otherwise the event name is
    matched against :data:`TERMINAL_EVENTS`.
    """
    flag = event.get("terminal")
    if isinstance(flag, bool):
        return flag
    return str(event.get("event") or "") in TERMINAL_EVENTS


def _record_from_event(event: Mapping[str, Any]) -> Optional[ProcessRecord]:
    """Rebuild a record from a spawn event, or ``None`` if unusable.

    A spawn event carries the record under ``record``; an event that
    spells the fields out flat is accepted too. Values are coerced
    rather than trusted — the file is written by another process, and a
    ledger that raises while being read is a ledger nobody can read
    during an incident.
    """
    payload = event.get("record")
    if not isinstance(payload, Mapping):
        payload = event

    ended_at = payload.get("ended_at")
    try:
        return ProcessRecord(
            plan_id=str(payload.get("plan_id") or ""),
            role=str(payload.get("role") or ""),
            pid=_as_int(payload.get("pid")),
            pgid=_as_int(payload.get("pgid")),
            create_time=_as_float(payload.get("create_time")),
            cmdline=payload.get("cmdline") or (),
            cwd=str(payload.get("cwd") or ""),
            owner_pid=_as_int(payload.get("owner_pid")),
            owner_role=str(payload.get("owner_role") or ""),
            epoch=_as_int(payload.get("epoch")),
            token=str(payload.get("token") or ""),
            state=str(payload.get("state") or STATE_ALIVE),
            created_at=_as_float(payload.get("created_at"), time.time()),
            ended_at=(
                None if ended_at is None else _as_float(ended_at)
            ),
            # A row written before the alias existed does not carry one;
            # the record normalises it from the spelling it does carry.
            argv0_alias=str(payload.get("argv0_alias") or ""),
        )
    except (TypeError, ValueError):
        # An unknown role or an unusable field makes the record
        # unreadable; skipping it is safer than raising, and safer
        # than pretending the process is ours.
        return None


def _fold_event(live: Dict[int, ProcessRecord], event: Mapping[str, Any]) -> None:
    """Apply one event to a live set.

    The rule is the one the fold has always had: a **spawn** puts the
    record in (a later spawn of the same pid replaces it), an **exit**
    takes it out, and every other event leaves the set alone.  An exit
    for a pid that was never spawned takes nothing out — it is evidence
    that something happened, not a live process.
    """
    if event.get("event") == EVENT_SPAWN:
        record = _record_from_event(event)
        if record is None or record.pid <= 0:
            return
        live[record.pid] = record
        return
    if not _is_terminal(event):
        return
    pid = event.get("pid")
    if pid is None:
        nested = event.get("record")
        pid = nested.get("pid") if isinstance(nested, Mapping) else None
    if pid is None:
        return
    live.pop(_as_int(pid, -1), None)


# ---------------------------------------------------------------------------
# The live set's cache
# ---------------------------------------------------------------------------
#
# The ledger is append-only and the reader asked the same question over
# and over.  On 2026-12-19 the largest ledgers were 45MB, and every
# ``live_records()`` read all of it — line by line, ``json.loads`` per
# line — to answer "which pids are still running".  The scheduler's tick
# asks that question for every plan on its roster, several times a
# second, and the answer does not change between two of the asks: so the
# cost was paid again and again for the same answer.
#
# The cache below keeps the **fold** instead of the file.  A fold over
# an append-only stream can be carried forward: only the bytes that
# were appended since the last read are read, and the fold is applied
# to them.  The answer is the same answer — the fold is the same fold,
# over the same events, in the same order.
#
# The rule that keeps this honest: the cached fold is the fold of the
# bytes that were actually read.  A file that is rewritten in place, a
# file that shrinks, a file that is replaced by another one — none of
# them is an append, and none of them may be folded onto the old
# answer.  Each of them drops the cache, and the ledger is read again
# from the beginning.


#: How many bytes of the ledger's head are kept, to notice a rewrite.
#:
#: The size and the mtime catch most rewrites; the head catches the
#: rest — a file that was replaced by a *longer* one, for instance,
#: which would otherwise look like an append.
_HEAD_BYTES = 256

#: How many bytes in front of the consumed offset are kept, to notice a
#: rewrite that the head cannot see.
#:
#: A page.  The head covers the start of the file; this covers the end
#: of what has been consumed.  Together they are the two edges a
#: rewrite has to keep identical to pass for an append — and a rewrite
#: that keeps **both** edges identical while changing the middle is
#: still possible (see the report's uncertainty section).
_ANCHOR_BYTES = 4096

#: The cached folds, by the plan directory's real path.
_LIVE_RECORDS_CACHE: Dict[str, "_LiveRecordsCacheEntry"] = {}

#: The lock that guards the cache's bookkeeping.  It is held for the
#: bookkeeping only — never while a ledger is being read, which takes a
#: third of a second on a ledger of this size.
_LIVE_RECORDS_LOCK = threading.Lock()

#: How many ledgers the cache keeps.  A backend that serves thousands
#: of plans must not keep thousands of folds alive for ever, and the
#: least recently used ones are the ones that will be asked for last.
_LIVE_RECORDS_CACHE_LIMIT = 64

#: How many bytes the readers have read, in total.  It is a diagnostic
#: only: it is what makes "the ledger is not read from the beginning
#: any more" a fact that can be asserted rather than believed.
_LIVE_RECORDS_BYTES_READ = 0


class _LiveRecordsCacheEntry:
    """One ledger's fold: where the reader is, and what it has folded.

    ``live`` is the fold of the **event log alone**; ``live_with_legacy``
    is the fold of the legacy file's events followed by the event log's.
    Both are kept, because which one is the answer depends on the event
    log: once it records a spawn it is the whole truth, and the legacy
    file's processes — which may have been reaped long ago — are no
    longer part of the live set.

    The lock is the entry's own: two threads asking about the same
    ledger take turns, and two threads asking about two different
    ledgers do not wait for each other at all.
    """

    __slots__ = (
        "lock",
        "ready",
        "dev",
        "ino",
        "head",
        "anchor",
        "offset",
        "seen_size",
        "seen_mtime_ns",
        "has_spawn",
        "live",
        "live_with_legacy",
        "legacy_sig",
        "used_at",
    )

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.ready = False
        self.dev = 0
        self.ino = 0
        self.head = b""
        self.anchor = b""
        self.offset = 0
        self.seen_size = 0
        self.seen_mtime_ns = 0
        self.has_spawn = False
        self.live: Dict[int, ProcessRecord] = {}
        self.live_with_legacy: Dict[int, ProcessRecord] = {}
        self.legacy_sig: Tuple[Any, ...] = ()
        self.used_at = 0.0

    def answer(self) -> Dict[int, ProcessRecord]:
        """The live set the ledger says is true."""
        return self.live if self.has_spawn else self.live_with_legacy

    def reset(self) -> None:
        """Forget everything: there is no ledger to fold."""
        self.ready = False
        self.dev = 0
        self.ino = 0
        self.head = b""
        self.anchor = b""
        self.offset = 0
        self.seen_size = 0
        self.seen_mtime_ns = 0
        self.has_spawn = False
        self.live = {}
        self.live_with_legacy = {}
        self.legacy_sig = ()


def _live_records_key(plan_dir: Any) -> str:
    """The cache key of one plan's live set: the directory's real path."""
    try:
        return os.path.realpath(str(plan_dir))
    except (OSError, TypeError, ValueError):
        return str(plan_dir)


def _prune_live_records_cache(keep: str = "") -> None:
    """Drop the least recently used folds; the cache must not grow for ever.

    Called with the cache's lock held.
    """
    if len(_LIVE_RECORDS_CACHE) <= _LIVE_RECORDS_CACHE_LIMIT:
        return
    stale = sorted(
        (key for key in _LIVE_RECORDS_CACHE if key != keep),
        key=lambda key: _LIVE_RECORDS_CACHE[key].used_at,
    )
    for key in stale[: len(_LIVE_RECORDS_CACHE) - _LIVE_RECORDS_CACHE_LIMIT]:
        _LIVE_RECORDS_CACHE.pop(key, None)


def _live_records_entry(key: str) -> _LiveRecordsCacheEntry:
    """The entry one plan's fold is kept in, created when it is not there."""
    with _LIVE_RECORDS_LOCK:
        entry = _LIVE_RECORDS_CACHE.get(key)
        if entry is None:
            entry = _LiveRecordsCacheEntry()
            _LIVE_RECORDS_CACHE[key] = entry
        entry.used_at = time.monotonic()
        _prune_live_records_cache(keep=key)
        return entry


def _legacy_signature(plan_dir: Any) -> Tuple[Any, ...]:
    """A fingerprint of the legacy ledger file.

    The legacy file is a whole-file dict, not an append-only log, so it
    is not folded forward: when it changes, the fold that used it is
    rebuilt from the beginning.
    """
    path = legacy_ledger_path(plan_dir)
    try:
        status = path.stat()
    except OSError:
        return ()
    return (status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns)


def _read_head(path: Path) -> bytes:
    """The first bytes of the ledger, as far as it has them."""
    try:
        with path.open("rb") as handle:
            return handle.read(_HEAD_BYTES)
    except OSError:
        return b""


def _read_anchor(path: Path, offset: int) -> bytes:
    """The bytes that end at ``offset`` — the window the reader stopped at.

    The head says what the file **starts** with; the anchor says what it
    ended with, up to where the reader was.  A file rewritten in place
    can keep its head byte for byte and still differ further down — the
    2026-12-19 incident: a regenerated spawn event whose ``created_at``
    float grew a digit, 382 bytes into the file, so the first 256 bytes
    were identical and the file only *looked* like an append.  The fold
    was then carried forward from an offset that no longer fell on a
    line boundary, and one event was **silently dropped**.

    The anchor is what catches that: the window in front of the offset
    is compared on every call, and a rewrite that moved it is a
    rewrite.  Reading it costs one seek and one window — never the
    whole file, which is the cost this reader exists to avoid.
    """
    if offset <= 0:
        return b""
    start = max(0, offset - _ANCHOR_BYTES)
    try:
        with path.open("rb") as handle:
            handle.seek(start)
            return handle.read(offset - start)
    except OSError:
        return b""


def _live_records_rebuild(
    plan_dir: Any, entry: _LiveRecordsCacheEntry, status: Any
) -> None:
    """Read the ledger from the beginning and fold it again.

    The whole-file reader is used, so the answer is the answer the
    uncached reader gave — event for event, in the same order.  A
    ``status`` of ``None`` means there is no event log at all: the
    legacy file is then the only history there is.
    """
    global _LIVE_RECORDS_BYTES_READ
    path = ledger_path(plan_dir)
    if status is None:
        events: List[Dict[str, Any]] = []
        size = 0
        dev = 0
        ino = 0
        mtime_ns = 0
        head = b""
    else:
        _LIVE_RECORDS_BYTES_READ += int(status.st_size)
        events = _read_jsonl_events(path)
        size = int(status.st_size)
        dev = status.st_dev
        ino = status.st_ino
        mtime_ns = status.st_mtime_ns
        head = _read_head(path)
    has_spawn = any(event.get("event") == EVENT_SPAWN for event in events)

    legacy_live: Dict[int, ProcessRecord] = {}
    legacy_sig: Tuple[Any, ...] = ()
    if not has_spawn:
        # The legacy file is only the truth while the event log has
        # nothing to say; once the log records a spawn it is the whole
        # truth and the old file's processes may have been reaped long
        # ago.
        for event in _read_legacy_events(plan_dir):
            _fold_event(legacy_live, event)
        legacy_sig = _legacy_signature(plan_dir)

    live: Dict[int, ProcessRecord] = {}
    with_legacy: Dict[int, ProcessRecord] = dict(legacy_live)
    for event in events:
        _fold_event(live, event)
        _fold_event(with_legacy, event)

    entry.ready = True
    entry.dev = dev
    entry.ino = ino
    entry.head = head
    entry.offset = _last_complete_offset(path, size) if status else 0
    entry.anchor = _read_anchor(path, entry.offset)
    entry.seen_size = size
    entry.seen_mtime_ns = mtime_ns
    entry.has_spawn = has_spawn
    entry.live = live
    entry.live_with_legacy = with_legacy
    entry.legacy_sig = legacy_sig


def _live_records_extend(
    plan_dir: Any, entry: _LiveRecordsCacheEntry, status: Any
) -> None:
    """Read the bytes that were appended since the last read, and fold them.

    Only the **complete** lines are consumed: the offset stops at the
    end of the last line that was whole, and a half-written line is
    read again — and read whole — once the rest of it has arrived.
    """
    path = ledger_path(plan_dir)
    events, consumed = _read_jsonl_events_range(
        path, entry.offset, status.st_size
    )
    for event in events:
        _fold_event(entry.live, event)
        _fold_event(entry.live_with_legacy, event)
        if event.get("event") == EVENT_SPAWN:
            entry.has_spawn = True
    entry.offset = consumed
    entry.anchor = _read_anchor(path, entry.offset)
    entry.seen_size = status.st_size
    entry.seen_mtime_ns = status.st_mtime_ns
    entry.head = _read_head(path)


def live_records(plan_dir: Any) -> Dict[int, ProcessRecord]:
    """The processes the ledger says are still running, keyed by pid.

    A fold over the event stream: a spawn puts the record in (a later
    spawn of the same pid replaces it), an exit takes it out. The
    result is the answer to "what is still running for this plan" —
    the question that in-memory handles could only answer until the
    backend restarted.
    The fold is **carried forward** rather than recomputed: the ledger
    is append-only, so the events that were folded last time are still
    there, and only the events that were appended since are read.  The
    answer is the same answer — the same events, folded in the same
    order — and a ledger that was rewritten rather than appended to is
    read from the beginning again.

    The caller gets its **own** dictionary: the fold is the cache's,
    and a caller that changed it would change it for everybody else.
    The records in it are shared, which is safe because every caller
    reads the records and never writes to them.
    """
    key = _live_records_key(plan_dir)
    entry = _live_records_entry(key)
    with entry.lock:
        path = ledger_path(plan_dir)
        try:
            status = path.stat()
        except OSError:
            status = None

        if status is None:
            # No event log at all.  The legacy file is then the only
            # history there is, and it is read whenever it changes.
            if (
                entry.ready
                and entry.dev == 0
                and _legacy_signature(plan_dir) == entry.legacy_sig
            ):
                return dict(entry.answer())
            _live_records_rebuild(plan_dir, entry, None)
            return dict(entry.answer())

        head = _read_head(path)
        # The window in front of the offset: a rewrite that moved it is
        # a rewrite, even when the head is byte for byte the same.
        anchor = _read_anchor(path, entry.offset)
        if (
            not entry.ready
            or entry.dev != status.st_dev
            or entry.ino != status.st_ino
            or head[: len(entry.head)] != entry.head
            or anchor != entry.anchor
            or status.st_size < entry.seen_size
            or (
                status.st_size == entry.seen_size
                and status.st_mtime_ns != entry.seen_mtime_ns
            )
            or (
                not entry.has_spawn
                and _legacy_signature(plan_dir) != entry.legacy_sig
            )
        ):
            # Not an append: another file, a shorter file, a file
            # rewritten in place, or a legacy file that changed.  Each
            # of them is read again from the beginning.
            _live_records_rebuild(plan_dir, entry, status)
        elif status.st_size > entry.seen_size:
            _live_records_extend(plan_dir, entry, status)
        return dict(entry.answer())


# ---------------------------------------------------------------------------
# Compaction
# ---------------------------------------------------------------------------
#
# The ledger is append-only, and nothing ever took the history off it.
# A plan that ran a few dozen rounds keeps every spawn, every exit and
# every reaper's note forever: 2026-12-25 measured 120 ledgers holding
# 550 MB in total, 91 of them over 100 KB.  The file is read whole on a
# cold cache (the fold is carried forward, but the *first* fold is not),
# so a ledger that only grows is a ledger that gets slower to read for
# every round it will never run again.
#
# The history is only worth keeping while something in it is **alive**.
# A ledger whose live set is empty says one thing — "nothing of ours is
# running" — and that one thing does not need 40 MB of history to say.
# So a dead ledger over the size threshold is emptied, and a ledger with
# anything alive in it is left exactly as it is.

#: A ledger is compacted only when it is **larger** than this.  Below
#: it the file is not worth a rewrite, and a rewrite is not free: it
#: costs a write, an fsync and a rename.
COMPACT_MIN_BYTES = 1024 * 1024


def compact_if_dead(plan_dir: Any) -> Tuple[int, int]:
    """Empty a plan's ledger when nothing in it is alive and it is big.

    Returns ``(before_bytes, after_bytes)`` — the same pair, twice, when
    nothing was compacted.  The caller can therefore tell "compacted"
    from "left alone" by comparing the two numbers, without this
    function having to say so in a second channel.

    The rewrite is atomic: a temporary file in the **same directory**
    (so the rename cannot cross a filesystem) is written empty, fsynced
    and then moved over the ledger with :func:`os.replace`.  A reader
    therefore sees either the old ledger or the new one, never half of
    either.

    The ledger's own lock is held across the check and the rewrite, so
    a spawn that races the compaction is either **in** the file that was
    checked (and the live set says so — nothing is compacted) or
    **after** the rewrite (and lands in the new, empty file).  It is
    never lost between the two.

    The reader's cache is dropped afterwards: the compacted file is a
    different file (a different inode), so the fold that was carried
    forward over the old bytes must not be carried forward over the new
    ones.

    Never raises.  A ledger that cannot be compacted is left as it is,
    with a warning: the history is worth less than the sweep that is
    trying to collect the orphans, and a failed compaction is not worth
    a failed boot.
    """
    path = ledger_path(plan_dir)
    try:
        before = path.stat().st_size
    except OSError:
        return (0, 0)
    if before <= COMPACT_MIN_BYTES:
        # Too small to be worth a rewrite.
        return (before, before)

    with _ledger_lock:
        try:
            if live_records(plan_dir):
                # Something of ours is still alive: the history is the
                # evidence of it, and the file is left alone.
                return (before, before)
        except Exception:  # noqa: BLE001 — an unreadable ledger is left alone
            logger.warning(
                "[process_ledger] cannot read %s; leaving it alone", path
            )
            return (before, before)

        try:
            before = path.stat().st_size
        except OSError:
            return (0, 0)
        if before <= COMPACT_MIN_BYTES:
            return (before, before)

        tmp = path.with_name(path.name + ".compact.tmp")
        try:
            with open(tmp, "wb") as handle:
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
        except OSError as exc:
            logger.warning(
                "[process_ledger] cannot compact %s: %s — left as it is",
                path,
                exc,
            )
            try:
                tmp.unlink()
            except OSError:
                pass
            return (before, before)

    # The file the cache folded is not the file that is there now: the
    # fold is dropped, so the next reader reads the new ledger from the
    # beginning.
    with _LIVE_RECORDS_LOCK:
        _LIVE_RECORDS_CACHE.pop(_live_records_key(plan_dir), None)

    try:
        after = path.stat().st_size
    except OSError:
        after = 0
    return (before, after)
