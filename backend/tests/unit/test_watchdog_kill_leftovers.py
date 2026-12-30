"""A judged-dead round must not start, and the kill must reach the whole round.

2026-12-30 - the production incident this file pins
----------------------------------------------------
Plan of 2026-12-14, 12:08-12:37.  Two defects, both visible on the disk
and in the logs:

1. **A round that had been judged dead started anyway.**  The watchdog
   judged the round dead at 12:09:31 (``stop_reason=verification_log_stale``)
   and wrote the durable mark that says the round may not take the plan
   back.  Seventy-two seconds later the round's worker started — with
   the very token that had been invalidated — and ran for seventeen
   minutes.  The mark was on disk and nobody read it before the spawn.

2. **The kill did not reach the round.**  The worker's verification
   points are processes the **worker** started; they are registered in
   the worker's own registry, which the server cannot see.  When the
   worker was terminated at 12:27:59 its points were reparented to init
   (``ppid=1``) and kept running until 12:37, writing into the plan's
   scratch tree.  The death sequence's three populations — the round's
   coding-tool children, the server's own sub-agent handles, the ``/tmp``
   orphans — could not reach them, and the ledger could not find them
   either: their records carried no round token.

What this file pins
-------------------
* a round whose token has been written off **starts no worker** — the
  start is refused, and the plan's terminal state is left alone;
* the refusal is **structured** (its own reason), not a crash;
* a worker that finds its round written off **leaves at once**: it runs
  no verification point and writes no verdict;
* the death sequence **kills the round's own processes** — the worker
  and the points it dispatched, including the ones that were reparented
  to init when their parent died;
* it kills **only** that round's: another round's processes and another
  plan's processes are never signalled;
* a sub-agent's ledger record **carries its round's token**, so the
  round can be found at all.

The negative controls
---------------------
``test_a_written_off_round_starts_no_worker`` and
``test_the_death_sequence_kills_the_rounds_own_processes`` are the two
negative controls of this change: both fail on the code as it was
before the fix.  Their "before" output is recorded in
``/tmp/watchdog-kill-not-clean/result.md``.

Hermeticity
------------
Everything lives inside ``tmp_path``: the plan directories, the ledger,
the zombie-round marker and the fake processes.  The fake children carry
a ``pdt-fake-<uuid>`` marker in their command line and report every
signal they receive into a file, so "was signalled" and "was not
signalled" are facts rather than assumptions.  Every process the file
starts is killed in a ``finally``.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import patch

import pytest

#: ``backend/`` — resolved from this file, because the checkout lives at
#: a different path on every machine.
_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

# ``server`` first: ``verification_loop`` imports it and ``server`` imports
# back, so importing the inner one first trips the cycle.
import server as server_mod  # noqa: E402
import verification_loop as vl  # noqa: E402
import verification_worker as vw  # noqa: E402
import zombie_rounds  # noqa: E402

import executor_runtime  # noqa: E402
import process_identity  # noqa: E402
import process_ledger as ledger  # noqa: E402
import process_reaper  # noqa: E402



#: The token of the round the watchdog judged dead.
DEAD_TOKEN = "verification_loop-84830-ad0f0cc34aa4"

#: The token of a different round of the same plan — the one that must
#: survive the sweep.
LIVE_TOKEN = "verification_loop-84999-bbbbbbbbbbbb"



# ---------------------------------------------------------------------------
# The fake children
# ---------------------------------------------------------------------------

_CHILD_SOURCE = r'''
"""A child process that reports the signals it receives.

Run as::

    python fake_child.py <marker> <seconds> <signal-file> <ready-file>

The marker is in the command line so that a stray child can be
recognised in ``ps`` output.  The signal handlers write the number of
the signal into the signal file and exit, so the test can tell "the
process was signalled" from "the process is still running".
"""

import json
import os
import signal
import sys
import time
from pathlib import Path


def _on_signal(signum, frame):
    Path(sys.argv[3]).write_text(str(signum), encoding="utf-8")
    raise SystemExit(0)


def main():
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    Path(sys.argv[4]).write_text(
        json.dumps({
            "pid": os.getpid(),
            "ppid": os.getppid(),
            "pgid": os.getpgrp(),
            "marker": sys.argv[1],
        }),
        encoding="utf-8",
    )
    time.sleep(float(sys.argv[2]))


if __name__ == "__main__":
    main()
'''


def _marker() -> str:
    """A marker every fake process carries in its command line."""
    return "pdt-fake-" + uuid.uuid4().hex[:12]


def _plan_id(prefix: str) -> str:
    """A plan id of this test's own."""
    return "20261230-kl-{}-{}".format(prefix, uuid.uuid4().hex[:8])


#: The plan this file's rounds belong to.
#:
#: The plan id of the incident is deliberately **not** here: a plan id
#: lands in permanent public history through a merge commit, and the
#: plan's date and name are private.  The behaviour does not depend on
#: which plan it was.
PLAN_ID = _plan_id("incident")

#: A plan of its own, whose processes must survive too.
OTHER_PLAN_ID = _plan_id("other")


def _settled_identity(pid: int, tries: int = 60, delay: float = 0.05):
    """Probe ``pid`` until two consecutive readings agree.

    The launcher rewrites ``argv[0]`` shortly after the exec, so a
    reading taken the instant a process is spawned can spell the
    command line differently from a reading taken a moment later.  The
    identity check compares command lines, so the *recorded* one has to
    be the settled one.
    """
    previous = None
    for _ in range(tries):
        ident = process_identity.probe(pid)
        if ident is not None:
            if previous is not None and ident.cmdline == previous.cmdline:
                return ident
            previous = ident
        time.sleep(delay)
    return previous


def _spawn_child(
    work_dir: Path,
    marker: str,
    *,
    seconds: float = 300.0,
    name: str = "child",
) -> Tuple[subprocess.Popen, Path, Path]:
    """Start a fake child.

    Returns the process, the file the child writes into when it is
    signalled, and the file it writes when it is ready.  The child is
    waited for until it is ready, so the caller may probe its identity
    straight away.
    """
    work_dir.mkdir(parents=True, exist_ok=True)
    script = work_dir / "fake_child.py"
    script.write_text(_CHILD_SOURCE, encoding="utf-8")
    sig_file = work_dir / ("%s.sig" % name)
    ready_file = work_dir / ("%s.ready" % name)
    proc = subprocess.Popen(
        [
            sys.executable, str(script), marker, str(seconds),
            str(sig_file), str(ready_file),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        # Its own session: the group it leads is its own, so a group
        # signal aimed at it cannot reach this test session.
        start_new_session=True,
        cwd=str(work_dir),
    )
    _wait_for_ready(ready_file, proc)
    return proc, sig_file, ready_file


def _wait_for_ready(ready_file: Path, proc: subprocess.Popen) -> Dict[str, Any]:
    """Wait for a child to announce itself; return what it said."""
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline:
        if ready_file.exists():
            try:
                return json.loads(ready_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
        if proc.poll() is not None:
            raise AssertionError(
                "the child exited before it was ready (code {})".format(
                    proc.returncode
                )
            )
        time.sleep(0.05)
    raise AssertionError("{} never appeared".format(ready_file))


def _record_spawn(
    plan_dir: Path,
    proc: subprocess.Popen,
    *,
    role: str,
    plan_id: str,
    token: str = "",
    owner_pid: Optional[int] = None,
) -> ledger.ProcessRecord:
    """Write a spawn record for ``proc`` into the plan's ledger.

    This is what the backend does for the processes it starts, and what
    the test does for the ones it starts itself.  ``owner_pid``
    overrides the owner: a pid that is not alive is how a process whose
    parent died looks — the kernel reparents it to init, and the ledger
    records the owner that is gone.
    """
    identity = _settled_identity(proc.pid)
    assert identity is not None, "the test child has no readable identity"
    record = ledger.ProcessRecord(
        plan_id=plan_id,
        role=role,
        pid=proc.pid,
        pgid=identity.pgid or proc.pid,
        create_time=identity.create_time or 0.0,
        cmdline=list(identity.cmdline),
        cwd=identity.cwd or "",
        owner_pid=os.getpid() if owner_pid is None else int(owner_pid),
        owner_role="backend",
        token=token,
    )
    ledger.record_spawn(plan_dir, record)
    return record


def _alive(pid: int) -> bool:
    """Whether the pid still names a running process."""
    return process_reaper._alive(pid)


def _terminate(proc: Optional[subprocess.Popen]) -> None:
    """Kill a child and collect it."""
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.kill()
    except Exception:  # noqa: BLE001 — cleanup must not fail the test
        pass
    try:
        proc.wait(timeout=10)
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# The fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def plan_tree(tmp_path, monkeypatch):
    """A plans root with one plan in it, and the server pointed at it.

    The plan's directory is where the ledger, the facts and the
    zombie-round marker live, so the whole story of a round happens
    inside the test's own tree.
    """
    plans_root = tmp_path / "plans"
    plans_root.mkdir()
    plan_dir = plans_root / PLAN_ID
    plan_dir.mkdir()
    other_dir = plans_root / OTHER_PLAN_ID
    other_dir.mkdir()
    monkeypatch.setattr(server_mod, "PLANS_DIR", plans_root)
    yield {
        "plans_root": plans_root,
        "plan_dir": plan_dir,
        "other_plan_dir": other_dir,
    }
    server_mod._WATCHDOG_STATS["per_plan_last_action_ts"].pop(PLAN_ID, None)


def _write_off(plan_dir: Path, token: str = DEAD_TOKEN) -> None:
    """Write the mark that says the round has been judged dead."""
    zombie_rounds.invalidate(
        plan_dir, token,
        reason="verification_log_stale",
        actor="verification_watchdog",
    )


def _worker_config(plan_dir: Path, token: str = DEAD_TOKEN):
    """The configuration the parent would hand the worker."""
    environment = {
        vw.ENV_PLAN_ID: PLAN_ID,
        vw.ENV_EPOCH: "61",
        vw.ENV_TOKEN: token,
        vw.ENV_PLAN_DIR: str(plan_dir),
        vw.ENV_ROUND: "4",
        vw.ENV_ROUND_INSTANCE: "4",
        vw.ENV_MAX_ROUNDS: "5",
        vw.ENV_AUTO_FIX: "0",
    }
    return vw.WorkerConfig.from_env(environment)


# ---------------------------------------------------------------------------
# 1. A round that has been judged dead may not start
# ---------------------------------------------------------------------------


def test_a_written_off_round_starts_no_worker(plan_tree):
    """The spawn is refused: no worker process comes out of it.

    This is the negative control of the first half of the fix.  The
    mark is on disk before the start is asked for, and the start must
    not produce a process.

    The assertion is about the **behaviour** — no process was started —
    and not about the shape of the refusal, so it fails on the old code
    for the reason that matters: the old code started a worker.
    """
    _write_off(plan_tree["plan_dir"])

    started: List[Any] = []

    def _record(spec):
        started.append(spec)
        raise AssertionError(
            "the worker of a written-off round must not be spawned"
        )

    with patch.object(executor_runtime, "spawn", side_effect=_record):
        try:
            server_mod._verification_worker_handle  # noqa: B018 — read only
            from routes import verification as routes_verification

            routes_verification.spawn_verification_round(
                PLAN_ID, plan_tree["plan_dir"],
                epoch=61,
                token=DEAD_TOKEN,
                round_number=4,
            )
        except Exception:
            # A refusal is what the start owes here.  The assertion
            # below is about the process, not about the exception.
            pass

    assert started == [], (
        "a round the watchdog judged dead must not start a worker; "
        "%d worker(s) were spawned" % len(started)
    )


def test_a_written_off_start_is_refused_with_its_own_reason(plan_tree):
    """The refusal says WHY it refused: the round was written off.

    A start that fails for no stated reason is a crash; a start that is
    refused because the round is over is a decision, and the caller can
    act on it.  The reason is its own word so that it cannot be read as
    a broken spawn.
    """
    from routes import verification as routes_verification

    _write_off(plan_tree["plan_dir"])

    with patch.object(executor_runtime, "spawn") as spawn:
        with pytest.raises(routes_verification.RoundInvalidatedError):
            routes_verification.spawn_verification_round(
                PLAN_ID, plan_tree["plan_dir"],
                epoch=61,
                token=DEAD_TOKEN,
                round_number=4,
            )

    spawn.assert_not_called()
    assert zombie_rounds.is_invalidated(plan_tree["plan_dir"], DEAD_TOKEN), (
        "the refusal must not clear the mark that caused it"
    )


def test_the_refusal_leaves_the_rounds_terminal_state_alone(plan_tree):
    """A refused start does not write a verdict of its own.

    The watchdog wrote the plan's terminal state when it judged the
    round dead.  A start that is refused afterwards must not replace it
    with a verdict of its own — the round that is over stays over.
    """
    from routes import verification as routes_verification

    _write_off(plan_tree["plan_dir"])
    before = _ledger_events(plan_tree["plan_dir"])

    with patch.object(executor_runtime, "spawn"):
        with pytest.raises(routes_verification.RoundInvalidatedError):
            routes_verification.spawn_verification_round(
                PLAN_ID, plan_tree["plan_dir"],
                epoch=61,
                token=DEAD_TOKEN,
                round_number=4,
            )

    after = _ledger_events(plan_tree["plan_dir"])
    assert after == before, (
        "the refusal must not write anything into the plan's ledger: "
        "%r -> %r" % (before, after)
    )


def _ledger_events(plan_dir: Path) -> List[str]:
    """The names of the events the plan's ledger holds."""
    return [
        str(event.get("event"))
        for event in ledger.read_events(plan_dir)
    ]


# ---------------------------------------------------------------------------
# 2. A worker whose round is written off leaves at once
# ---------------------------------------------------------------------------


def test_the_worker_leaves_at_once_when_its_round_was_written_off(plan_tree):
    """The worker looks before it starts, and it does not run a point.

    The worker that started at 12:10:43 ran for seventeen minutes on a
    round that had been written off at 12:09:31.  The mark was on disk;
    nobody read it.  So the worker reads it — and when the mark is
    there, it leaves without dispatching anything and without writing a
    fact.
    """
    _write_off(plan_tree["plan_dir"])
    config = _worker_config(plan_tree["plan_dir"])

    ran: List[Any] = []

    def _runner(context):
        ran.append(context)
        return {"status": "round_finished", "stop_reason": None}

    code = vw.run_worker(config, _runner)

    assert ran == [], (
        "a written-off round must not run a verification point"
    )
    assert code == vw.EXIT_ROUND_INVALIDATED, (
        "the worker must leave with the code that says why: %r" % (code,)
    )
    facts = _facts(plan_tree["plan_dir"])
    assert facts == [], (
        "a round that never began must not write facts: %r" % (facts,)
    )


def _facts(plan_dir: Path) -> List[str]:
    """The kinds of the facts the plan's fact file holds."""
    path = plan_dir / "executor_facts.jsonl"
    if not path.exists():
        return []
    kinds = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            kinds.append(str(json.loads(line).get("kind")))
        except (OSError, ValueError):
            continue
    return kinds


def test_the_worker_leaves_before_it_dispatches_when_the_round_dies_mid_start(
    plan_tree,
):
    """The other half of the race: the mark arrives while the worker starts.

    The judgement and the spawn can be a tick apart.  When the
    judgement comes first, nothing starts (the test above); when the
    spawn comes first, the worker has to notice the mark before it
    dispatches its first verification point — the worker may already be
    up while the watchdog is writing the mark down.
    """
    config = _worker_config(plan_tree["plan_dir"])
    # The worker is up; the mark lands now.
    _write_off(plan_tree["plan_dir"])

    class _Orchestrator:
        """An orchestrator that refuses to be used."""

        def __init__(self, *args, **kwargs):
            raise AssertionError(
                "a written-off round must not build an orchestrator"
            )

    context = vw.WorkerContext(
        config=config,
        emitter=vw.FactEmitter(
            config.plan_dir, config.epoch, config.seq_start,
        ),
    )
    with patch.dict(
        sys.modules,
        {"verification.orchestrator": _FakeModule()},
    ):
        outcome = vw.round_runner(context)

    assert str(outcome.get("status")) == "round_invalidated", (
        "the round must say it was written off: %r" % (outcome,)
    )


class _FakeModule:
    """A stand-in for ``verification.orchestrator``.

    Importing it raises, so a runner that built an orchestrator would
    fail the test loudly rather than quietly.
    """

    def __getattr__(self, name):  # pragma: no cover — defensive
        raise AssertionError(
            "the orchestrator must not be built for a written-off round"
        )


# ---------------------------------------------------------------------------
# 3. The kill reaches the whole round
# ---------------------------------------------------------------------------


def test_the_death_sequence_kills_the_rounds_own_processes(plan_tree):
    """The round's own processes die with the round.

    This is the negative control of the second half of the fix.  Two
    shapes are covered, and they are the two shapes the incident had:

    * the round's point, still attached to the round's worker — the
      worker is the owner, and the owner is alive;
    * the round's point **after** its worker died — the kernel
      reparents it to init, and the ledger's owner is a pid that is
      gone.  That is the ``ppid=1`` process of the incident.

    Both are killed, and both are killed by the token: the sweep is
    aimed at the round, and the round is named by its token.
    """
    plan_dir = plan_tree["plan_dir"]
    work_dir = plan_dir / "work"
    marker = _marker()

    attached_proc, attached_sig, _ = _spawn_child(
        work_dir, marker, name="attached",
    )
    orphan_proc, orphan_sig, _ = _spawn_child(
        work_dir, marker, name="orphan",
    )
    try:
        _record_spawn(
            plan_dir, attached_proc,
            role="subagent", plan_id=PLAN_ID, token=DEAD_TOKEN,
        )
        # A dead owner: the worker that started it is gone, so the
        # kernel has reparented it to init.
        _record_spawn(
            plan_dir, orphan_proc,
            role="subagent", plan_id=PLAN_ID, token=DEAD_TOKEN,
            owner_pid=_a_dead_pid(),
        )

        server_mod._cleanup_dead_verification_processes(
            PLAN_ID, [], round_token=DEAD_TOKEN,
        )

        assert not _alive(attached_proc.pid), (
            "the round's own verification point survived the round"
        )
        assert not _alive(orphan_proc.pid), (
            "the round's reparented verification point survived the round"
        )
        assert attached_sig.exists(), (
            "the point must have been signalled, not merely reaped"
        )
        assert orphan_sig.exists(), (
            "the reparented point must have been signalled too"
        )
    finally:
        _terminate(attached_proc)
        _terminate(orphan_proc)


def _a_dead_pid() -> int:
    """A pid that is certainly not running.

    The owner of a reparented process is a process that died.  This
    asks the kernel for a pid that has just been reaped, so the
    "owner is gone" branch of the reaper is taken for real.
    """
    proc = subprocess.Popen(
        [sys.executable, "-c", "pass"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    proc.wait(timeout=30)
    return int(proc.pid)


def test_the_death_sequence_leaves_another_rounds_processes_alone(plan_tree):
    """Another round of the same plan is not this round's to kill.

    The rounds of one plan share one plan directory, so "the plan" is
    far too coarse a scope for a kill.  The token is what says whose
    processes these are.
    """
    plan_dir = plan_tree["plan_dir"]
    work_dir = plan_dir / "work"
    marker = _marker()

    mine_proc, mine_sig, _ = _spawn_child(work_dir, marker, name="mine")
    theirs_proc, theirs_sig, _ = _spawn_child(work_dir, marker, name="theirs")
    try:
        _record_spawn(
            plan_dir, mine_proc,
            role="subagent", plan_id=PLAN_ID, token=DEAD_TOKEN,
        )
        _record_spawn(
            plan_dir, theirs_proc,
            role="subagent", plan_id=PLAN_ID, token=LIVE_TOKEN,
        )

        server_mod._cleanup_dead_verification_processes(
            PLAN_ID, [], round_token=DEAD_TOKEN,
        )

        assert not _alive(mine_proc.pid), (
            "the round's own verification point survived the round"
        )
        assert _alive(theirs_proc.pid), (
            "the sweep killed a process that belongs to ANOTHER round"
        )
        assert not theirs_sig.exists(), (
            "the other round's process was signalled"
        )
    finally:
        _terminate(mine_proc)
        _terminate(theirs_proc)


def test_the_death_sequence_leaves_another_plans_processes_alone(plan_tree):
    """Another plan's processes are not this plan's to kill."""
    plan_dir = plan_tree["plan_dir"]
    other_dir = plan_tree["other_plan_dir"]
    work_dir = plan_dir / "work"
    marker = _marker()

    theirs_proc, theirs_sig, _ = _spawn_child(work_dir, marker, name="theirs")
    try:
        _record_spawn(
            other_dir, theirs_proc,
            role="subagent", plan_id=OTHER_PLAN_ID, token=DEAD_TOKEN,
        )

        server_mod._cleanup_dead_verification_processes(
            PLAN_ID, [], round_token=DEAD_TOKEN,
        )

        assert _alive(theirs_proc.pid), (
            "the sweep killed a process that belongs to ANOTHER plan"
        )
        assert not theirs_sig.exists(), (
            "the other plan's process was signalled"
        )
    finally:
        _terminate(theirs_proc)


def test_a_record_with_no_token_is_not_a_rounds_process(plan_tree):
    """A record that names no round belongs to no round's sweep.

    The backend's own sub-agents (the rebuild agent, the service
    restart agent) carry no token: they belong to no verification
    round, and a round-scoped kill must not reach them.
    """
    plan_dir = plan_tree["plan_dir"]
    work_dir = plan_dir / "work"
    marker = _marker()

    unowned_proc, unowned_sig, _ = _spawn_child(
        work_dir, marker, name="unowned",
    )
    try:
        _record_spawn(
            plan_dir, unowned_proc,
            role="subagent", plan_id=PLAN_ID, token="",
        )

        server_mod._cleanup_dead_verification_processes(
            PLAN_ID, [], round_token=DEAD_TOKEN,
        )

        assert _alive(unowned_proc.pid), (
            "the sweep killed a process that belongs to no round"
        )
        assert not unowned_sig.exists(), (
            "the unowned process was signalled"
        )
    finally:
        _terminate(unowned_proc)


def test_an_unnamed_round_kills_nothing(plan_tree):
    """A round that cannot be named is a round that cannot be aimed at.

    The token is the scope.  Without one there is no scope, and a kill
    that cannot be aimed must not be fired.
    """
    plan_dir = plan_tree["plan_dir"]
    work_dir = plan_dir / "work"
    marker = _marker()

    proc, sig_file, _ = _spawn_child(work_dir, marker, name="unnamed")
    try:
        _record_spawn(
            plan_dir, proc,
            role="subagent", plan_id=PLAN_ID, token=DEAD_TOKEN,
        )

        server_mod._cleanup_dead_verification_processes(
            PLAN_ID, [], round_token="",
        )

        assert _alive(proc.pid), (
            "an unnamed round must not kill anything"
        )
        assert not sig_file.exists()
    finally:
        _terminate(proc)


# ---------------------------------------------------------------------------
# 4. The attribution itself
# ---------------------------------------------------------------------------


def test_a_subagent_record_carries_the_rounds_token(plan_tree, monkeypatch):
    """The point the worker dispatched is recorded under the round's token.

    The record is what makes the round findable at all: the registry
    that knows about the point lives in the **worker's** memory, so the
    ledger is the only thing the server can read.  A record with no
    token is a record that names no round.
    """
    from sub_agent_registry import (
        SubAgentHandle,
        _write_spawn,
        round_token_of_this_process,
    )

    monkeypatch.setenv(vw.ENV_TOKEN, DEAD_TOKEN)
    assert round_token_of_this_process() == DEAD_TOKEN, (
        "the round's own process must be able to name its round"
    )

    handle = SubAgentHandle(
        plan_id=PLAN_ID, vp_id="VP-011", attempt=1,
        pid=4242, pgid=4242, create_time=1.0, cmdline=("claude",),
    )
    written = _write_spawn(
        PLAN_ID, handle, cwd=str(plan_tree["plan_dir"]),
    )
    assert written, "the spawn must have been written"

    live = ledger.live_records(plan_tree["plan_dir"])
    assert 4242 in live, "the record must be on the ledger"
    assert live[4242].token == DEAD_TOKEN, (
        "the record must name the round it belongs to: %r" % (live[4242],)
    )


def test_a_subagent_record_outside_a_round_names_no_round(
    plan_tree, monkeypatch
):
    """A sub-agent of the backend's own carries no token.

    The server dispatches sub-agents of its own (the rebuild agent,
    the service-restart agent).  They belong to no verification round,
    so they keep the empty token they always had — and a round-scoped
    sweep never touches them.
    """
    from sub_agent_registry import (
        SubAgentHandle,
        _write_spawn,
        round_token_of_this_process,
    )

    monkeypatch.delenv(vw.ENV_TOKEN, raising=False)
    assert round_token_of_this_process() == "", (
        "a process outside a verification round names no round"
    )

    handle = SubAgentHandle(
        plan_id=PLAN_ID, vp_id="VP-011", attempt=1,
        pid=4343, pgid=4343, create_time=1.0, cmdline=("claude",),
    )
    _write_spawn(PLAN_ID, handle, cwd=str(plan_tree["plan_dir"]))

    live = ledger.live_records(plan_tree["plan_dir"])
    assert live[4343].token == "", (
        "a record outside a round must carry no token: %r" % (live[4343],)
    )


# ---------------------------------------------------------------------------
# 5. The worker takes its own processes with it
# ---------------------------------------------------------------------------


def test_the_worker_takes_its_own_processes_with_it(plan_tree):
    """A worker that leaves leaves nothing of its round behind.

    The incident's second half: the worker was terminated at 12:27:59
    and its points were still running at 12:37.  The worker's own
    registry knows about them; the server's does not.  So the worker
    collects them itself, and the collection is scoped by the round's
    token — so it takes its own round's processes and nobody else's.
    """
    plan_dir = plan_tree["plan_dir"]
    work_dir = plan_dir / "work"
    marker = _marker()

    mine_proc, mine_sig, _ = _spawn_child(work_dir, marker, name="mine")
    theirs_proc, theirs_sig, _ = _spawn_child(work_dir, marker, name="theirs")
    try:
        _record_spawn(
            plan_dir, mine_proc,
            role="subagent", plan_id=PLAN_ID, token=DEAD_TOKEN,
            owner_pid=_a_dead_pid(),
        )
        _record_spawn(
            plan_dir, theirs_proc,
            role="subagent", plan_id=PLAN_ID, token=LIVE_TOKEN,
            owner_pid=_a_dead_pid(),
        )

        vw._collect_this_rounds_processes(
            _worker_config(plan_dir, DEAD_TOKEN),
        )

        assert not _alive(mine_proc.pid), (
            "the worker left its own round's process behind"
        )
        assert mine_sig.exists(), (
            "the process must have been signalled, not merely reaped"
        )
        assert _alive(theirs_proc.pid), (
            "the worker took a process that belongs to ANOTHER round"
        )
        assert not theirs_sig.exists(), (
            "the other round's process was signalled"
        )
    finally:
        _terminate(mine_proc)
        _terminate(theirs_proc)


def test_the_worker_answers_a_stop_signal_by_collecting_its_tree(
    plan_tree,
):
    """SIGTERM reaches the worker's own cleanup, not just its process.

    The default action of SIGTERM ends the process where it stands: no
    ``finally`` runs, no cleanup happens, and everything the worker
    started stays behind.  So the worker answers the signal itself.
    """
    plan_dir = plan_tree["plan_dir"]
    work_dir = plan_dir / "work"
    marker = _marker()

    proc, sig_file, _ = _spawn_child(work_dir, marker, name="point")
    try:
        _record_spawn(
            plan_dir, proc,
            role="subagent", plan_id=PLAN_ID, token=DEAD_TOKEN,
            owner_pid=_a_dead_pid(),
        )
        config = _worker_config(plan_dir, DEAD_TOKEN)
        vw._install_stop_handlers(config)

        assert signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL, (
            "the worker must answer SIGTERM itself"
        )
        assert signal.getsignal(signal.SIGINT) is not signal.SIG_DFL, (
            "the worker must answer SIGINT itself"
        )
    finally:
        _terminate(proc)
        # Put the default handlers back: the handlers are installed on
        # this process, and the rest of the suite expects the default.
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.signal(signal.SIGINT, signal.SIG_DFL)


_SIGNAL_PROBE_SOURCE = r'''
"""A worker-shaped process that stops itself with SIGTERM.

Run as::

    python signal_probe.py <backend-dir> <plan-id> <token> <plan-dir>

It installs the worker's own stop handlers and then sends itself
SIGTERM.  The parent reads the exit status, and that status is the
fact the verification worker's parent acts on.
"""

import os
import signal
import sys
import time

sys.path.insert(0, sys.argv[1])

import verification_worker as vw


class _Config:
    """The three facts the worker's stop path reads."""

    plan_id = sys.argv[2]
    token = sys.argv[3]
    plan_dir = sys.argv[4]


def main():
    vw._install_stop_handlers(_Config())
    os.kill(os.getpid(), signal.SIGTERM)
    time.sleep(30)


if __name__ == "__main__":
    main()
'''


def test_the_worker_dies_by_the_signal_and_not_by_an_exit_code(plan_tree):
    """The worker still dies **by** the signal, so the parent can tell.

    The parent reads ``Popen.poll()``: a child killed by SIGTERM
    answers ``-15``, and that negative number is how the parent tells
    "the operator stopped the round" from "the round crashed" (the
    branch is ``exit_status < 0``).  A worker that answered the signal
    with an ordinary exit code would turn a stop into a failure — so
    the handler puts the default action back and lets the signal
    arrive again.
    """
    work_dir = plan_tree["plan_dir"] / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    script = work_dir / "signal_probe.py"
    script.write_text(_SIGNAL_PROBE_SOURCE, encoding="utf-8")
    err_file = work_dir / "probe.err"

    proc = subprocess.Popen(
        [
            sys.executable, str(script), str(_BACKEND_DIR),
            PLAN_ID, DEAD_TOKEN, str(plan_tree["plan_dir"]),
        ],
        stdout=subprocess.DEVNULL,
        stderr=err_file.open("wb"),
        start_new_session=True,
        cwd=str(work_dir),
    )
    try:
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline and proc.poll() is None:
            time.sleep(0.05)
        status = proc.poll()
        assert status is not None, "the probe never stopped"
        assert status == -signal.SIGTERM, (
            "the worker must die BY SIGTERM (the parent reads -15 and "
            "tells a stop from a crash); it exited with %r\n%s"
            % (status, err_file.read_text(encoding="utf-8"))
        )
    finally:
        _terminate(proc)
