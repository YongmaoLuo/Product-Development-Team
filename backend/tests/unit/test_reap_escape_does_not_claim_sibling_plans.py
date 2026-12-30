"""The escape scan must not claim another plan's executor as ours.

The 2026-12-30 incident (12:18–12:19)
--------------------------------------
Seven plans were running at once, the scheduler made room by stopping
two of them, and **both** stops answered ``kill_incomplete`` — "the
plan's tree did not die".  The pids it named were not the stopped
plan's at all: they were the executors, the verification workers and
the repair executor of the *other* plans that were running at the
time.

The reason is one line of the reaper.  The escape scan asks "is this
candidate one of ours?", and the answer used to be "yes, when an
ancestor of the candidate is the process that **owns the plan**".  The
owner is the backend, and the backend starts *every* plan's executor as
a direct child — so the answer was "yes" for every other plan's
process as well.  The shape matched too: the same program, the same
working directory, born after the stopped plan's executor, in a
different process group.  Six processes from five other plans were
reported as one plan's escapees.

A stop that names a survivor it does not have is a stop that never
finishes.  The execution row goes back to ``running``, the plan is not
marked stopped, the verification round is not converged (2026-12-29,
#393) and the pause checkpoint is not written.  That is what the
incident did to two plans, on a backend where several plans run at once
as a matter of course.

What is pinned here:

* a sibling plan's process is **not** this plan's escapee — the scan
  answers for *this plan's* tree, not for the backend's;
* a **real** escapee — a descendant of one of this plan's own
  processes that left its group — is still reported, because it is
  still this plan's business;
* the owner is not the plan: the backend runs many plans, and "the
  backend started it" is not "this plan owns it";
* and the consequence is pinned end to end: the stop of one plan
  converges while another plan is running.

Test command::

    cd backend && ./.venv/bin/python -m pytest \
        tests/unit/test_reap_escape_does_not_claim_sibling_plans.py -v
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import process_identity  # noqa: E402
import process_ledger as ledger  # noqa: E402
import process_reaper as reaper  # noqa: E402


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

#: The program both plans' executors run.  It has to be the **same**
#: program: the escape scan compares the live command line against the
#: recorded one, and a sibling that ran something else would never be a
#: candidate at all — the test would prove nothing.
_SLEEPER_CODE = "import time\ntime.sleep(300)\n"

#: The code of a child that leaves its parent's process group — the
#: shape of an escapee.
_ESCAPEE_CODE = (
    "import os, time\n"
    "os.setsid()\n"
    "open({ready!r}, 'w').write('escaped')\n"
    "time.sleep(300)\n"
)

#: The code of a process that starts an escapee and then stays alive.
#: The escapee is its **child**, so the ancestry passes through it.
#:
#: The pid is published the way this repository publishes every value
#: that is read from the outside: written to a temporary file and
#: renamed into place, so a reader that waits for the path can never
#: read half of it.
_EXECUTOR_CODE = (
    "import os, subprocess, sys, time\n"
    "child = subprocess.Popen([sys.executable, '-c', {code!r}])\n"
    "while not os.path.exists({ready!r}):\n"
    "    time.sleep(0.02)\n"
    "tmp = {pidfile!r} + '.tmp'\n"
    "open(tmp, 'w').write(str(child.pid))\n"
    "os.replace(tmp, {pidfile!r})\n"
    "time.sleep(300)\n"
)


def _spawn(argv, cwd=None):
    """Start a real child process in its own session, like PDT's layers."""
    return subprocess.Popen(
        list(argv),
        cwd=str(cwd) if cwd is not None else None,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _cleanup(*procs):
    """Kill and reap every child the test started."""
    for proc in procs:
        if proc is None:
            continue
        try:
            if proc.poll() is None:
                proc.kill()
        except Exception:  # noqa: BLE001 - cleanup must not fail the test
            pass
        try:
            proc.wait(timeout=10)
        except Exception:  # noqa: BLE001
            pass


def _stable_identity(pid, tries=40, delay=0.05):
    """Probe ``pid`` until two consecutive readings agree.

    On macOS the framework launcher rewrites ``argv[0]`` shortly after
    the exec, so a reading taken the instant a process is spawned spells
    the command line differently from a reading taken a moment later.
    The identity check compares command lines, so the recorded one has
    to be the settled one.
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


def _record(plan_dir, role, proc, *, plan_id):
    """Write a spawn record for ``proc`` into the ledger at ``plan_dir``."""
    ident = _stable_identity(proc.pid)
    assert ident is not None, "the test child has no readable identity"
    record = ledger.ProcessRecord(
        plan_id=plan_id,
        role=role,
        pid=proc.pid,
        pgid=ident.pgid if ident.pgid else proc.pid,
        create_time=ident.create_time,
        cmdline=list(ident.cmdline),
        cwd=ident.cwd or "",
        owner_pid=os.getpid(),
        owner_role="backend",
    )
    ledger.record_spawn(plan_dir, record)
    return record


def _sleeper(cwd):
    """A process that does nothing for five minutes, in ``cwd``."""
    return _spawn([sys.executable, "-c", _SLEEPER_CODE], cwd=cwd)


def _wait_for_pid(path, timeout=10.0):
    """Wait until ``path`` holds a complete pid."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            text = path.read_text(encoding="utf-8").strip()
        except OSError:
            text = ""
        if text.isdigit():
            return int(text)
        time.sleep(0.02)
    return None


def _executor_with_an_escapee(cwd, ready_name, pidfile_name):
    """An executor that leaves behind a child that left its group.

    The escapee is a **descendant** of the executor — the executor is
    what started it — and it called ``setsid``, so it is not in the
    group the reaper signals.  That is the shape of an escapee, and it
    is the shape this file's escape tests are about.

    Returns ``(executor, escapee_pid)``.
    """
    ready = cwd / ready_name
    pidfile = cwd / pidfile_name
    executor = _spawn(
        [
            sys.executable,
            "-c",
            _EXECUTOR_CODE.format(
                code=_ESCAPEE_CODE.format(ready=str(ready)),
                ready=str(ready),
                pidfile=str(pidfile),
            ),
        ],
        cwd=cwd,
    )
    return executor, _wait_for_pid(pidfile)


def _plan_dirs(root: Path):
    """Two plan directories under ``root`` — plan A and plan B."""
    plan_a = root / "plan-a"
    plan_b = root / "plan-b"
    plan_a.mkdir(parents=True, exist_ok=True)
    plan_b.mkdir(parents=True, exist_ok=True)
    return plan_a, plan_b


# ---------------------------------------------------------------------------
# 1) the main regression: a sibling plan's process is not our escapee
# ---------------------------------------------------------------------------


def test_a_sibling_plan_executor_is_not_this_plans_escapee(tmp_path):
    """Another plan's executor is not this plan's escapee.

    The two processes are the same shape: the same program, the same
    working directory, both direct children of the same owner (the
    backend), and the second one born after the first.  That is exactly
    what an escapee looks like — and the difference is the only thing
    that tells them apart: the second one belongs to **another plan**.

    The sweep of plan A must therefore say nothing about plan B's
    executor, and plan A's tree is clean once its own executor is gone.
    """
    plan_a, plan_b = _plan_dirs(tmp_path / "plans")
    executor_a = _sleeper(tmp_path)
    executor_b = _sleeper(tmp_path)
    try:
        _record(plan_a, "executor", executor_a, plan_id="plan-a")
        _record(plan_b, "executor", executor_b, plan_id="plan-b")

        outcome = reaper.reap_plan(
            plan_a, "plan-a", reason="stop", grace_seconds=1.0
        )

        # Plan A's own executor was collected — the sweep did its job.
        assert outcome.reaped == [executor_a.pid]

        # Plan B's executor is not plan A's escapee.
        reported = [entry["pid"] for entry in outcome.unknown]
        assert reported == [], (
            f"the sweep of plan A claimed plan B's executor: {reported!r}"
        )
        assert executor_b.pid not in reported

        # And the sweep is clean: nothing of plan A is left running.
        assert outcome.clean() is True

        # Nobody touched it: it was never plan A's to touch.
        assert executor_b.poll() is None
    finally:
        _cleanup(executor_a, executor_b)


# ---------------------------------------------------------------------------
# 2) the cross-plan ledger: the other plan's ledger is not consulted
#    for the verdict, and its absence changes nothing
# ---------------------------------------------------------------------------


def test_a_sibling_recorded_in_the_other_ledger_is_not_reported(tmp_path):
    """A sibling on the other plan's ledger is still not our escapee.

    The other plan's ledger says the pid is *its* — which is the
    strongest possible evidence that it is not ours.  The scan does not
    need it: the verdict comes from the ancestry, and the ancestry says
    "the backend started this, not plan A".
    """
    plan_a, plan_b = _plan_dirs(tmp_path / "plans")
    executor_a = _sleeper(tmp_path)
    executor_b = _sleeper(tmp_path)
    try:
        _record(plan_a, "executor", executor_a, plan_id="plan-a")
        _record(plan_b, "executor", executor_b, plan_id="plan-b")

        # The other plan's ledger holds it, and it is live there.
        assert executor_b.pid in ledger.live_records(plan_b)
        assert executor_b.pid not in ledger.live_records(plan_a)

        outcome = reaper.reap_plan(
            plan_a, "plan-a", reason="stop", grace_seconds=1.0
        )

        assert [entry["pid"] for entry in outcome.unknown] == []
        assert outcome.clean() is True
        assert executor_b.poll() is None
    finally:
        _cleanup(executor_a, executor_b)


def test_a_sibling_in_no_ledger_at_all_is_not_reported(tmp_path):
    """A sibling that is on nobody's ledger is still not our escapee.

    This is the escape scan of **plan A**, so the question it answers
    is "did something escape *plan A's* tree?" — and the answer for
    another plan's process is no, whether or not any ledger mentions
    it.  A scan that looked into the other plans' directories to find
    out would be a scan that reads other plans' business to decide this
    plan's stop.
    """
    plan_a, _plan_b = _plan_dirs(tmp_path / "plans")
    executor_a = _sleeper(tmp_path)
    sibling = _sleeper(tmp_path)
    try:
        _record(plan_a, "executor", executor_a, plan_id="plan-a")

        # The sibling is on no ledger at all.
        assert sibling.pid not in ledger.live_records(plan_a)

        outcome = reaper.reap_plan(
            plan_a, "plan-a", reason="stop", grace_seconds=1.0
        )

        assert [entry["pid"] for entry in outcome.unknown] == []
        assert outcome.clean() is True
        assert sibling.poll() is None
    finally:
        _cleanup(executor_a, sibling)


# ---------------------------------------------------------------------------
# 3) a real escapee is still reported
# ---------------------------------------------------------------------------


def test_a_setsid_grandchild_of_this_plans_executor_is_still_reported(
    tmp_path,
):
    """The escapee that really is ours is still reported.

    The scan must not be blunted into uselessness: a descendant of this
    plan's own process that left its process group is this plan's
    business, and it is reported — never killed, because a heuristic may
    not guess.
    """
    plan_a, _plan_b = _plan_dirs(tmp_path / "plans")
    executor, escapee_pid = _executor_with_an_escapee(
        tmp_path, "escapee.ready", "escapee.pid"
    )
    try:
        assert escapee_pid is not None, "the fixture never reported its escapee"
        _record(plan_a, "executor", executor, plan_id="plan-a")

        outcome = reaper.reap_plan(
            plan_a, "plan-a", reason="stop", grace_seconds=1.0
        )

        assert [entry["pid"] for entry in outcome.unknown] == [escapee_pid]
        entry = outcome.unknown[0]
        assert entry["holder_unknown"] is True
        assert entry["tried"] == ["pgid", "cwd+cmdline+create_time"]

        # Reported, not killed: a heuristic may not guess.
        assert outcome.clean() is False
        try:
            os.kill(escapee_pid, 0)
        except OSError:
            raise AssertionError("the escapee was killed, not reported")
    finally:
        _cleanup(executor)
        if escapee_pid is not None:
            try:
                os.kill(escapee_pid, signal.SIGKILL)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# 4) the boundaries: the owner is not the plan
# ---------------------------------------------------------------------------


class _FakeProcess:
    """One process of a tree that answers the way the kernel does."""

    def __init__(self, pid, parents):
        self._pid = pid
        self._parents = parents

    def ppid(self):
        if self._pid not in self._parents:
            raise KeyError(self._pid)
        return self._parents[self._pid]


class _FakeProcessTree:
    """A process tree, read the way psutil reads one.

    ``parents`` maps a pid to its parent.  A pid that is not in it has
    gone — and a process that cannot be read is a process that has
    gone.
    """

    def __init__(self, parents):
        self._parents = parents

    def Process(self, pid):  # noqa: N802 - the psutil spelling
        return _FakeProcess(pid, self._parents)


def test_an_ancestor_that_is_the_owner_is_not_ours():
    """The owner is not the plan — that is the whole fix.

    The backend starts every plan's executor, so "an ancestor of the
    candidate is the owner" is true of every other plan's processes as
    well.  The set of pids that are "ours" is the plan's **own**
    processes, and the owner is not one of them: the chain that reaches
    the owner and goes on to the top of the tree without passing through
    one of ours belongs to somebody else.
    """
    owner = os.getpid()
    tree = _FakeProcessTree({100: owner, owner: 1})
    assert reaper._attributable(tree, 100, known=set()) is False


def test_an_ancestor_that_is_one_of_the_plans_own_processes_is_ours():
    """A chain that reaches one of the plan's own processes is ours.

    This is the other half of the rule, and it is the half that keeps
    the scan useful: the escapee's ancestry passes through the plan's
    own executor, so the escapee is ours.
    """
    tree = _FakeProcessTree({100: 200, 200: 42})
    assert reaper._attributable(tree, 100, known={42}) is True


def test_the_owners_own_pid_is_neither_reaped_nor_reported(tmp_path):
    """The owner is not a target: it is the process doing the asking.

    Its own pid is in the ledger — a backend that recorded itself — and
    the sweep must neither signal it nor report it as an escapee of the
    plan it owns.
    """
    plan_a, _plan_b = _plan_dirs(tmp_path / "plans")
    ident = _stable_identity(os.getpid())
    assert ident is not None
    ledger.record_spawn(plan_a, ledger.ProcessRecord(
        plan_id="plan-a",
        role="tool",
        pid=os.getpid(),
        pgid=os.getpgrp(),
        create_time=ident.create_time,
        cmdline=list(ident.cmdline),
        cwd=ident.cwd or "",
        owner_pid=os.getpid(),
        owner_role="backend",
    ))

    outcome = reaper.reap_plan(
        plan_a, "plan-a", reason="stop", grace_seconds=0.5
    )

    assert outcome.reaped == []
    assert os.getpid() not in [
        entry["pid"] for entry in outcome.unknown
    ]
    skipped = {entry["pid"]: entry["reason"] for entry in outcome.skipped}
    assert skipped.get(os.getpid()) == "own_pid"


# ---------------------------------------------------------------------------
# 5) the consequence: the stop of one plan converges while another runs
# ---------------------------------------------------------------------------


def test_the_stop_converges_while_another_plan_is_running(
    tmp_path, monkeypatch
):
    """The stop of plan A is not truncated by plan B's running process.

    This is the shape of the incident at the level it hurt: the sweep
    is clean, so the stop goes on to converge the verification round
    (2026-12-29, #393) and to write the pause checkpoint.  Before the
    fix the sweep was never clean, the stop answered
    ``kill_incomplete``, the execution row was put back to ``running``,
    and both of those steps were skipped.
    """
    import server as server_mod
    from pause_state import checkpoint_path
    from routes import execution as routes_execution
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.execution_repository import (
        ExecutionRepository,
    )

    plans_dir = tmp_path / "plans"
    db_path = tmp_path / "state.db"
    plan_a, plan_b = _plan_dirs(plans_dir)
    monkeypatch.setattr(server_mod, "_state_db_path", lambda *a, **k: db_path)

    conn = open_db(db_path)
    try:
        migrate(conn)
        ExecutionRepository(conn).insert(
            plan_id="plan-a",
            project_dir=str(plan_a / "project"),
            exec_status="running",
            exec_pid=None,
        )
    finally:
        conn.close()

    executor_a = _sleeper(plans_dir)
    executor_b = _sleeper(plans_dir)
    try:
        _record(plan_a, "executor", executor_a, plan_id="plan-a")
        _record(plan_b, "executor", executor_b, plan_id="plan-b")

        converged = []
        monkeypatch.setattr(
            server_mod,
            "_converge_stopped_verification_round",
            lambda plan_id, reason="": converged.append((plan_id, reason)),
        )

        state = {
            "status": "running",
            "stop_reason": None,
            "ended_at": None,
            "project_dir": str(plan_a / "project"),
        }
        status, survivors = routes_execution._stop_running_execution(
            "plan-a", plan_a, state, None, discard=False,
        )

        # The stop held: nothing of plan A is left running.
        assert status == "stopped", (status, survivors)
        assert survivors == []

        # So the verification round this stop interrupted was converged…
        assert converged, (
            "the stop did not converge the verification round it interrupted"
        )
        assert converged[0][0] == "plan-a"

        # …and the pause checkpoint was written.
        assert checkpoint_path(plan_a).exists(), (
            "the stop wrote no pause checkpoint"
        )

        # And plan B's executor is none of plan A's business.
        assert executor_b.poll() is None
    finally:
        _cleanup(executor_a, executor_b)
