"""One spawn / wait / kill chain for every executor the backend starts.

Why this file exists
--------------------
Three executors run under a plan: the execution executor, the repair
executor, and — once the state authority lands — the verification
executor.  The first two were already child processes (``Popen``); the
third was a thread, and the difference between the two was not
cosmetic:

* a thread has **no exit code**, so "the verification died" could only be
  inferred from a heartbeat going quiet — and a quiet heartbeat is not a
  fact;
* a thread **cannot be killed**, so a wedged verification could only be
  abandoned;
* the child's ``stdout`` went through a pipe in one place and a file in
  another, and a pipe nobody drains turns a chatty child into a hung
  one.

This module is the one place that decides how an executor process is
started, how its exit becomes a fact, and how it is stopped.  It exists
so the three executors cannot drift apart again: a new executor is a new
:class:`ExecutorSpec`, not a new spawn path.

The four rules it keeps
-----------------------
* **stdout is a file, never a pipe.**  The child's output goes to a log
  file inside the plan directory.  A pipe needs a reader on the other
  end; a reader that stops reading — or a parent that dies — turns a
  chatty child into a hung one.  A file cannot deadlock: the kernel
  appends, and the child never waits for anybody.
* **The child leads its own session.**  ``start_new_session=True`` makes
  the child a session leader, so it gets a process group of its own and
  the kill chain can signal the whole tree instead of only the direct
  child.  The price is that a SIGTERM aimed at the backend does not
  reach it — which is why the kill chain exists, and why the exit fact
  has to be written by the parent.
* **The exit fact is written by the parent, from ``waitpid``.**  The
  child does not decide how it died: it cannot know whether it was
  killed, and it cannot write the fact when it was.  The parent waits,
  reads the real status, and appends the exit to the plan's process
  ledger together with the role, the epoch and the token that identify
  the generation the child belonged to.
* **One fact, one line.**  The exit is written once, however many times
  :func:`wait_and_record` is called; a ledger that answers "how many
  times did this process exit?" has answered nothing.
* **An orphan is found by its token, never by its pid.**  The token travels
  in the child's command line — and in its environment — so a recovery
  scan can find the process group of a generation that outlived the
  backend that started it.  The command line is the channel that
  survives: the environment dies with the process that set it, while the
  process table keeps showing the command line.  The reaper refuses to
  signal a process whose command line does not carry the token: pids are
  recycled, and a remembered pid would take an innocent process down with
  it.

Exit codes
----------
The ledger's ``exit_code`` uses the shell's convention: a child killed
by signal *N* reports ``128 + N`` — ``143`` for SIGTERM, ``137`` for
SIGKILL.  That is the convention the rest of this backend already uses
(``cli._STOP_EXIT_CODE``, ``service_manager.exit_signal_of``), and the
raw status and the signal number are recorded next to it, so a reader
never has to guess which convention produced the number.

What this module deliberately does not do
-----------------------------------------
It does not decide *when* an executor is stopped, and it does not write
any state.  It records what happened to a process: the ledger is a
channel of facts, and the authority that turns a fact into a phase
belongs to the state machine.
"""

from __future__ import annotations

import os
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import (
    Dict,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Set,
    Tuple,
)

import process_identity
import process_ledger


__all__ = [
    "ExecutorSpec",
    "Handle",
    "spawn",
    "wait_and_record",
    "kill_escalating",
    "kill_process_escalating",
    "reap_orphans",
    "ROLE_EXECUTOR",
    "EXIT_CODE_SIGNAL_BASE",
    "DEFAULT_KILL_GRACE_SECONDS",
    "DEFAULT_REAP_TIMEOUT_SECONDS",
    "ENV_TOKEN",
    "ENV_ROLE",
    "ENV_EPOCH",
    "ENV_PLAN_ID",
    "EVENT_KILL",
]


#: The role a spawned executor carries unless the caller says otherwise.
#:
#: It is one of ``process_ledger.ROLES``: the ledger's role vocabulary
#: is a closed set, because the reaper decides what to do with a process
#: by its role and refuses to guess.
ROLE_EXECUTOR = "executor"

#: The base a signalled child's exit code is added to: ``128 + signal``.
EXIT_CODE_SIGNAL_BASE = 128

#: How long the kill chain waits for a SIGTERM to be honoured before it
#: escalates to SIGKILL.
DEFAULT_KILL_GRACE_SECONDS = 5.0

#: How long the reaper waits for a killed process to actually be gone.
#:
#: "The signal was sent" and "the process is gone" are two moments, not
#: one: a process the kernel killed becomes a zombie first, and the
#: zombie is taken away afterwards — by ``waitpid`` for a child of ours,
#: by ``init`` for an orphan.
DEFAULT_REAP_TIMEOUT_SECONDS = 10.0

#: How many generations of ancestors the reaper walks when it decides
#: which process groups it must never signal.
_ANCESTOR_DEPTH = 8

#: How often the kill chain asks the child whether it is gone.
_POLL_INTERVAL_SECONDS = 0.02

#: The environment variables the child's identity travels in.
#:
#: The token is the opaque handle of one generation of one plan's
#: executor; the child carries it so that a later sweep can find the
#: processes of a generation that outlived the backend that started it.
ENV_TOKEN = "PDT_EXECUTOR_TOKEN"
ENV_ROLE = "PDT_EXECUTOR_ROLE"
ENV_EPOCH = "PDT_EXECUTOR_EPOCH"
ENV_PLAN_ID = "PDT_EXECUTOR_PLAN_ID"

#: The ledger event a kill chain announces before it signals.
#:
#: The announcement is written **before** the first signal: a kill that
#: leaves no trace is the same failure as an exit that leaves no trace.
#: It names the chain it is about to run; the exit fact says how the
#: chain ended (``143`` — the term was honoured, ``137`` — it was not).
EVENT_KILL = "kill"


# ---------------------------------------------------------------------------
# The specification
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ExecutorSpec:
    """What to start, where its output goes, and which generation it is.

    Attributes:
        argv: The command line.  It is normalised to a tuple, so a spec
            cannot be reshaped after the process was started with it.
        plan_dir: The plan's directory.  The log and the ledger live in
            it, and the plan's id is its name.
        log_name: The log file's name **inside** the plan directory.  A
            name is not a path: a spec that could write outside the
            plan's directory would put the plan's output somewhere the
            plan's own readers never look.
        token: The opaque handle of this generation.  It travels to the
            child in the environment and onto the ledger.
        role: What kind of executor this is.  It must be one of
            ``process_ledger.ROLES``.
        epoch: The generation counter.  A fact written by an older
            generation is recognisable as stale by its epoch.
        cwd: The child's working directory.  ``None`` inherits the
            backend's.
        env: Extra environment for the child, laid **over** the
            backend's environment rather than replacing it.
        plan_id: The plan this executor belongs to.  ``None`` takes the
            plan directory's name.
    """

    argv: Sequence[str]
    plan_dir: Path
    log_name: str
    token: str
    role: str = ROLE_EXECUTOR
    epoch: int = 0
    cwd: Optional[Path] = None
    env: Optional[Mapping[str, str]] = None
    plan_id: Optional[str] = None

    def __post_init__(self) -> None:
        argv = tuple(str(part) for part in self.argv)
        if not argv:
            raise ValueError("an executor needs a command to run")
        object.__setattr__(self, "argv", argv)
        object.__setattr__(self, "plan_dir", Path(self.plan_dir))
        object.__setattr__(self, "epoch", int(self.epoch))

        log_name = str(self.log_name)
        if (
            not log_name
            or log_name in (".", "..")
            or "/" in log_name
            or (os.sep and os.sep in log_name)
            or (os.altsep and os.altsep in log_name)
        ):
            raise ValueError(
                "log_name must be a file name inside the plan directory, "
                "not a path: %r" % (log_name,)
            )
        object.__setattr__(self, "log_name", log_name)

        if self.role not in process_ledger.ROLES:
            raise ValueError(
                "unknown executor role %r (expected one of: %s)"
                % (self.role, ", ".join(process_ledger.ROLES))
            )

        if self.cwd is not None:
            object.__setattr__(self, "cwd", Path(self.cwd))
        if self.plan_id is not None:
            object.__setattr__(self, "plan_id", str(self.plan_id))


# ---------------------------------------------------------------------------
# The handle
# ---------------------------------------------------------------------------
@dataclass
class Handle:
    """A spawned executor: the process, the facts about it, its log.

    The handle is what the parent holds between the spawn and the exit:
    it carries the process itself, the ledger record that identifies it,
    and the path of the log its output went to.  ``exit_code`` is
    ``None`` until :func:`wait_and_record` has read the real status.

    ``fact_seq_start`` is where the plan's fact channel stood when this
    executor was started: the facts it writes continue the plan's
    history from there, and the parent's pump starts from the same
    number — so a round's facts are applied once and an earlier round's
    facts are not applied a second time.
    """

    spec: ExecutorSpec
    process: subprocess.Popen
    log_path: Path
    record: process_ledger.ProcessRecord
    spawned_at: float
    exit_code: Optional[int] = None
    fact_seq_start: int = 0

    @property
    def pid(self) -> int:
        """The child's process id."""
        return int(self.process.pid)

    @property
    def pgid(self) -> int:
        """The child's process group.

        The child leads its own session, so the group is its own pid;
        the recorded group is preferred because it was read from the
        kernel rather than assumed.
        """
        return int(self.record.pgid or self.process.pid)

    @property
    def exited(self) -> bool:
        """Whether the child is already gone."""
        return self.process.poll() is not None


# ---------------------------------------------------------------------------
# Spawning
# ---------------------------------------------------------------------------
def spawn(spec: ExecutorSpec) -> Handle:
    """Start the executor and put it on the plan's process ledger.

    The spawn puts the child's ``stdout`` and ``stderr`` into the plan's
    log file and starts it in a session of its own, so a later kill can
    reach the whole tree.  The ledger entry is written before this
    returns: a process that was started but never recorded is an orphan
    nobody knows about, which is the failure the ledger exists to
    prevent.
    """
    plan_dir = Path(spec.plan_dir)
    plan_dir.mkdir(parents=True, exist_ok=True)
    log_path = plan_dir / spec.log_name
    plan_id = spec.plan_id or plan_dir.name

    environment = dict(os.environ)
    environment.update(spec.env or {})
    environment[ENV_TOKEN] = str(spec.token)
    environment[ENV_ROLE] = str(spec.role)
    environment[ENV_EPOCH] = str(spec.epoch)
    environment[ENV_PLAN_ID] = str(plan_id)

    log = open(log_path, "ab")
    try:
        # ``subprocess.Popen`` is called through the module, by name, so
        # that the exact kwargs a spawn used can be observed from a test
        # — the fd redirection and the session are the invariants here,
        # and only the real call proves them.
        process = subprocess.Popen(
            list(spec.argv),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            cwd=str(spec.cwd) if spec.cwd is not None else None,
            env=environment,
            start_new_session=True,
        )
    finally:
        # The child holds its own descriptor; ours is not needed.
        log.close()

    record = _describe(process, spec, plan_id)
    process_ledger.record_spawn(plan_dir, record)

    return Handle(
        spec=spec,
        process=process,
        log_path=log_path,
        record=record,
        spawned_at=time.time(),
    )


def _describe(
    process: subprocess.Popen, spec: ExecutorSpec, plan_id: str
) -> process_ledger.ProcessRecord:
    """The ledger record of a just-started process.

    The facts are read from the kernel where the kernel can be asked:
    the process group comes from ``getpgid`` (the child leads its own
    session, so the group is its own pid), and the start time and the
    command line come from the identity probe.  A pid on its own does
    not identify a process — pids are recycled — so a record without a
    start time is a record nobody may safely signal later.

    A child that is already gone cannot be probed; the record then
    carries no start time, which is the safe direction: the reaper
    refuses to signal a process whose identity it cannot confirm.

    The generation — the role, the epoch and the token — comes from the
    spec rather than from the kernel: the kernel does not know which
    generation a process belongs to, and a fact that cannot be placed in
    a generation cannot be recognised as stale.
    """
    identity = None
    if process.poll() is None:
        try:
            identity = process_identity.probe(int(process.pid))
        except Exception:  # noqa: BLE001 — the probe is best-effort
            identity = None

    pgid = 0
    create_time = 0.0
    cmdline: Tuple[str, ...] = tuple(spec.argv)
    if identity is not None:
        if identity.pgid:
            pgid = int(identity.pgid)
        if identity.create_time:
            create_time = float(identity.create_time)
        if identity.cmdline:
            cmdline = tuple(identity.cmdline)
    if not pgid:
        pgid = int(process.pid)

    return process_ledger.ProcessRecord(
        plan_id=plan_id,
        role=spec.role,
        pid=int(process.pid),
        pgid=pgid,
        create_time=create_time,
        cmdline=cmdline,
        cwd=str(spec.cwd) if spec.cwd is not None else os.getcwd(),
        owner_pid=os.getpid(),
        owner_role="backend",
        epoch=int(spec.epoch),
        token=str(spec.token),
    )


# ---------------------------------------------------------------------------
# Waiting
# ---------------------------------------------------------------------------
def wait_and_record(handle: Handle) -> int:
    """Wait for the child and write its exit fact to the ledger.

    Returns the exit code the ledger records: the child's own code for
    a process that exited on its own, and ``128 + signal`` for one the
    kernel killed.  The raw status and the signal number are written
    next to it, so a reader never has to guess which convention
    produced the number.

    Calling this twice returns the same code and writes **one** line:
    the exit is one fact, and a ledger that cannot say how many times
    a process exited has answered nothing.
    """
    if handle.exit_code is not None:
        return handle.exit_code

    returncode = int(handle.process.wait())
    exit_code, signal_number = _interpret_exit(returncode)
    ended_at = time.time()
    record = handle.record

    process_ledger.record_event(
        handle.spec.plan_dir,
        process_ledger.EVENT_EXIT,
        terminal=True,
        pid=record.pid,
        role=record.role,
        epoch=int(handle.spec.epoch),
        token=str(handle.spec.token),
        exit_code=exit_code,
        returncode=returncode,
        signal=signal_number,
        plan_id=record.plan_id,
        pgid=record.pgid,
        cmdline=list(record.cmdline),
        cwd=record.cwd,
        create_time=record.create_time,
        owner_pid=record.owner_pid,
        owner_role=record.owner_role,
        started_at=handle.spawned_at,
        ended_at=ended_at,
        duration=max(0.0, ended_at - handle.spawned_at),
        log_path=str(handle.log_path),
    )

    handle.exit_code = exit_code
    return exit_code


def _interpret_exit(returncode: int) -> Tuple[int, Optional[int]]:
    """The exit code to record, and the signal that caused it.

    A child the kernel killed reports a negative status — ``-15`` for
    SIGTERM — and the shell's convention turns that into ``128 +
    signal``.  A child that exited on its own reports its own code, and
    no signal.
    """
    if returncode < 0:
        signal_number = -int(returncode)
        return EXIT_CODE_SIGNAL_BASE + signal_number, signal_number
    return int(returncode), None


# ---------------------------------------------------------------------------
# Killing
# ---------------------------------------------------------------------------
def kill_escalating(
    handle: Handle, *, grace_seconds: float = DEFAULT_KILL_GRACE_SECONDS
) -> None:
    """Stop the child: SIGTERM first, SIGKILL when the term is ignored.

    The escalation is the point.  A child that is shutting down cleanly
    gets the term and leaves on its own; a child that ignores it — or
    that is wedged in a syscall it cannot leave — is still there after
    the grace window, and only SIGKILL ends it.

    The chain is announced to the ledger **before** the first signal: a
    kill that leaves no trace is the same failure as an exit that leaves
    no trace.  The announcement names the chain it is about to run; the
    exit fact says how the chain ended.
    """
    kill_process_escalating(
        handle.process,
        plan_dir=handle.spec.plan_dir,
        token=str(handle.spec.token),
        epoch=int(handle.spec.epoch),
        role=str(handle.record.role),
        plan_id=str(handle.record.plan_id),
        pgid=handle.pgid,
        grace_seconds=grace_seconds,
    )


def kill_process_escalating(
    process: subprocess.Popen,
    *,
    plan_dir: Path,
    token: str = "",
    epoch: int = 0,
    role: str = ROLE_EXECUTOR,
    plan_id: str = "",
    pgid: Optional[int] = None,
    grace_seconds: float = DEFAULT_KILL_GRACE_SECONDS,
) -> None:
    """Stop a child process, by the pieces rather than by its handle.

    The handle table keeps **handle fields only** — the process, the
    token, the generation — so a caller that knows a child by those
    fields cannot hand a whole :class:`Handle` to
    :func:`kill_escalating`.  This is the same kill chain, taking the
    pieces: SIGTERM, then SIGKILL when the grace window runs out, and
    the whole process group when the child leads its own session.

    The ledger still hears about it: the chain is announced before the
    first signal, exactly as :func:`kill_escalating` announces it.
    """
    if process.poll() is not None:
        # Already gone.  Signalling it now would signal a recycled pid.
        return

    process_ledger.record_event(
        Path(plan_dir),
        EVENT_KILL,
        terminal=False,
        pid=int(getattr(process, "pid", 0) or 0),
        role=role,
        epoch=int(epoch),
        token=str(token),
        first_signal=signal.Signals.SIGTERM.name,
        chain=[signal.Signals.SIGTERM.name, signal.Signals.SIGKILL.name],
        detail="kill chain announced before the first signal",
    )

    _signal_process_group(process, pgid, signal.SIGTERM)
    if _wait_for_exit(process, grace_seconds):
        return

    _signal_process_group(process, pgid, signal.SIGKILL)
    _wait_for_exit(process, grace_seconds)


def _signal_process_group(
    process: subprocess.Popen, pgid: Optional[int], signum: int
) -> bool:
    """Signal the child's process group; fall back to the child itself.

    The child leads its own session, so its group holds everything it
    started and one signal reaches the whole tree.  The group is only
    signalled when it is not the caller's own group — signalling our own
    group would signal the backend, and under pytest the whole session.
    """
    group = int(pgid) if pgid else int(getattr(process, "pid", 0) or 0)
    if group > 0 and group != os.getpgrp():
        try:
            os.killpg(group, signum)
            return True
        except OSError:
            # The group is gone (or was never ours): fall through to the
            # child, which is the narrower target anyway.
            pass
    try:
        if signum == signal.SIGKILL:
            process.kill()
        else:
            process.terminate()
    except OSError:
        return False
    return True


def kill_group_by_token(
    token: str,
    *,
    plan_dir: Path,
    plan_id: str = "",
    epoch: int = 0,
    role: str = ROLE_EXECUTOR,
    grace_seconds: float = DEFAULT_KILL_GRACE_SECONDS,
) -> int:
    """Kill the process group that carries ``token`` on its command line.

    The token is the identity; a pid is not.  Pids are recycled, so a
    remembered pid may belong to a stranger by the time the kill runs —
    and killing that stranger is the worst failure this function could
    have.  The token, on the other hand, is written into the command
    line of the process it belongs to, and the command line stays
    readable from the process table long after the process that set the
    environment is gone.

    So the group is **found** by the token, not remembered: the process
    table is scanned, the rows whose command line mentions the token
    are collected, and *their* group is signalled.  The whole group
    goes, with the escalation the rest of this module uses (SIGTERM
    first, SIGKILL when the grace window runs out), because the other
    members of the group are exactly the leftovers nobody is waiting
    for.

    The caller's own group and its ancestors are never signalled: a
    recovery scan is often started from a command line that carries the
    token, and the process that started the scan is not an orphan.

    Returns the number of processes that were signalled.  A token that
    matches nothing kills nothing and returns ``0`` — "there was
    nothing to do" is a normal outcome, not a failure.
    """
    token = str(token or "").strip()
    if not token:
        return 0

    rows = _scan_processes()
    protected_pids, protected_groups = _protected(rows)

    groups: Dict[int, List[int]] = {}
    for row in rows:
        if row.pid in protected_pids or row.pgid in protected_groups:
            continue
        if row.pgid <= 1:
            continue
        if token not in row.args:
            continue
        groups.setdefault(row.pgid, []).append(row.pid)

    if not groups:
        return 0

    # The chain is announced before the first signal: a kill that leaves
    # no trace is the same failure as an exit that leaves no trace.
    process_ledger.record_event(
        Path(plan_dir),
        EVENT_KILL,
        terminal=False,
        pid=0,
        role=role,
        epoch=int(epoch),
        token=token,
        first_signal=signal.Signals.SIGTERM.name,
        chain=[signal.Signals.SIGTERM.name, signal.Signals.SIGKILL.name],
        detail=(
            "kill chain announced before the first signal; the group was "
            "found by the token on the command line"
        ),
    )

    signalled = 0
    for pgid, pids in sorted(groups.items()):
        signalled += _kill_group_escalating(pgid, pids, grace_seconds)
    return signalled


def _kill_group_escalating(
    pgid: int, pids: Sequence[int], grace_seconds: float
) -> int:
    """SIGTERM the group, then SIGKILL whatever is left of it."""
    try:
        os.killpg(pgid, signal.SIGTERM)
    except OSError:
        # The group is gone, or it is not ours to signal.
        return 0

    deadline = time.monotonic() + max(0.0, float(grace_seconds))
    while time.monotonic() < deadline:
        if not any(_pid_alive(pid) for pid in pids):
            break
        time.sleep(_POLL_INTERVAL_SECONDS)

    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        # The group is already gone: the term was honoured.
        pass
    return len(pids)


def _wait_for_exit(process: subprocess.Popen, timeout: float) -> bool:
    """Whether the child is gone within ``timeout`` seconds."""
    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        if process.poll() is not None:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(_POLL_INTERVAL_SECONDS)


# ---------------------------------------------------------------------------
# Reaping orphans
# ---------------------------------------------------------------------------
class _ProcessRow(NamedTuple):
    """One row of the process table: who it is and what it is running."""

    pid: int
    ppid: int
    pgid: int
    args: str


def reap_orphans(token: str) -> int:
    """Reap the processes whose command line carries ``token``.

    The executor token travels in the child's command line on purpose —
    and in its environment too, but the command line is the channel that
    survives.  An environment variable dies with the process that set it,
    while the command line stays readable from the process table — so a
    recovery scan can find the process group of a generation that
    outlived the backend that started it, and the group can be killed as
    a whole.

    Only the groups whose command line mentions the token are touched,
    and only their own group is signalled.  A pid on its own never
    authorises a kill: pids are recycled, so a remembered pid may belong
    to a stranger by the time the reaper runs, and killing that stranger
    is the worst failure this function could have.

    The group is signalled with ``SIGKILL``.  An orphan is a process
    nobody is waiting for, so there is no shutdown to negotiate and no
    exit code worth collecting.  Its members are waited for afterwards:
    ``waitpid`` for the ones that are this process' children, a watch on
    the process table for the ones that were reparented to ``init``.

    Returns the number of processes reaped.  A token that matches nothing
    reaps nothing and returns ``0``: the reaper runs inside a recovery
    scan, and "there was nothing to do" is a normal outcome, not a
    failure.
    """
    token = str(token or "").strip()
    if not token:
        return 0

    rows = _scan_processes()
    protected_pids, protected_groups = _protected(rows)

    groups: Dict[int, List[int]] = {}
    for row in rows:
        if row.pid in protected_pids or row.pgid in protected_groups:
            continue
        if row.pgid <= 1:
            continue
        if token not in row.args:
            continue
        groups.setdefault(row.pgid, []).append(row.pid)

    reaped = 0
    for pgid, pids in sorted(groups.items()):
        reaped += _reap_group(pgid, pids)
    return reaped


def _scan_processes() -> List[_ProcessRow]:
    """Every process on the machine: pid, parent, group, command line.

    The whole table is asked for in one ``ps`` call: a per-process probe
    would cost one ``ps`` per pid, and the table has hundreds of rows.

    The command line comes back as one string, which is what the token
    match needs — the token is one element of the command line, and a
    containment test over the line finds it whatever quoting was used.
    """
    try:
        completed = subprocess.run(
            ["ps", "-axww", "-o", "pid=,ppid=,pgid=,args="],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=DEFAULT_REAP_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        # No process table, no orphans.  The reaper reports "nothing
        # found" rather than raising: it runs inside a recovery scan, and
        # a scan that cannot look must not turn into a crash.
        return []

    rows: List[_ProcessRow] = []
    for line in completed.stdout.decode("utf-8", "replace").splitlines():
        parts = line.strip().split(None, 3)
        if len(parts) < 4:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
            pgid = int(parts[2])
        except ValueError:
            continue
        rows.append(_ProcessRow(pid=pid, ppid=ppid, pgid=pgid, args=parts[3]))
    return rows


def _protected(rows: Sequence[_ProcessRow]) -> Tuple[Set[int], Set[int]]:
    """The pids and process groups the reaper must never signal.

    The caller's own group is the obvious one: signalling it would signal
    the backend — and, under pytest, the whole session.  The ancestors
    are the subtler one: a recovery scan is often started from a command
    line that carries the token, and the process that started the scan is
    not an orphan.
    """
    parents = {row.pid: row.ppid for row in rows}
    groups = {row.pid: row.pgid for row in rows}

    protected_pids = {os.getpid()}
    pid = os.getpid()
    for _ in range(_ANCESTOR_DEPTH):
        pid = parents.get(pid, 0)
        if pid <= 1:
            break
        protected_pids.add(pid)

    protected_groups = {os.getpgrp()}
    for pid in protected_pids:
        pgid = groups.get(pid)
        if pgid:
            protected_groups.add(pgid)
    return protected_pids, protected_groups


def _reap_group(pgid: int, pids: Sequence[int]) -> int:
    """SIGKILL a process group and wait for its members to go away.

    The whole group is signalled, not only the members whose command
    line carried the token: the point of the group is that the members
    of a killed executor's group are the leftovers nobody is waiting
    for, and they are exactly the processes that keep a plan's resources
    busy.

    Returns the number of members that were seen to go away.
    """
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        # The group is gone, or it is not ours to signal: nothing was
        # reaped by us.
        return 0

    deadline = time.monotonic() + DEFAULT_REAP_TIMEOUT_SECONDS
    return sum(1 for pid in pids if _await_gone(pid, deadline))


def _await_gone(pid: int, deadline: float) -> bool:
    """Wait for one process to be gone; reap it when it is our child.

    ``waitpid`` is the only way to learn a child's real status, and the
    only way to take a zombie away.  A process that was reparented to
    ``init`` is not ours to wait for: it is watched on the process table
    instead, and ``init`` does the reaping.
    """
    while True:
        try:
            reaped, _status = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            # Not our child: nobody may wait for it.
            break
        except OSError:
            return not _pid_alive(pid)
        if reaped == pid:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(_POLL_INTERVAL_SECONDS)

    while True:
        if not _pid_alive(pid):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(_POLL_INTERVAL_SECONDS)


def _pid_alive(pid: int) -> bool:
    """Whether a pid still exists.  A zombie still does."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True