"""Integration tests: the four ways a plan is pulled up all count.

Background
----------
The scheduler promises the operator that at most ``N`` plans work at
the same time, and the tick keeps that promise by asking one question
before every admission: *how many plans are working right now?*

Two sides can answer it, and the answer is their **union**, counted by
plan id:

* the **facts** — the rows: an execution whose subprocess is alive, a
  verification round whose heartbeat is fresh;
* the **process** — the plans this very process is running: the ones
  ``POST /api/system/start_all`` pulled up, the verification rounds
  ``POST /api/verification/{id}/start`` began by hand, the plans a
  restart adopted.

The second side is the one the ledger cannot see: the ledger records
the plans that went through the **admission**, and a plan that was
pulled up outside the scheduler never asked for a slot.  A count taken
from the ledger alone says "there is room" while the machine is full,
and the next plan walks in silently.

What this file holds down
--------------------------
1. **Every pull-up path counts.**  ``start_all``, a verification round
   started by hand, a plan adopted after a restart: each one moves the
   count by one.
2. **The heartbeat's freshness is the boundary.**  A round whose
   heartbeat is 14:59 old still counts; one that is 15:01 old does not.
3. **The admission reads the union.**  The ledger has room and the
   machine does not: the plan is refused.
4. **The negative control is permanent.**  The same world, read through
   the ledger's count instead of the fleet's, admits the plan — so the
   refusal above is the union's doing and nothing else's.
5. **A plan that cannot be read is not a plan that frees a slot.**  The
   fleet names it as stale; the count still holds it.

The world
---------
The cases drive the **production** engine — the store, the ledger, the
facts reader and the command executor are the real ones, on a real
SQLite file with the production schema — and the **real routes**: a
pull-up path is the route an operator uses, not a call into the
engine.  What is the case's own is the clock, the lifecycle (the
commands would go through it) and the sink (it writes the decisions
down and touches nothing else).

The facts reader is built **without** the live set and the engine
**with** it, which is the split the engine's own contract describes:
"the plans this very process is running ... are therefore invisible to
the ledger".  That split is what makes the difference between the two
counts visible at all — in a wiring where the facts reader sees the
live set too, the ledger's count and the fleet's count are the same
number, and nothing can be said about which one the admission reads.

The clock is **injected**, never monkeypatched: ``time.time`` belongs
to the whole process.  It sits an hour ahead of the wall clock, so the
row a route writes — stamped with the wall clock — reads as a
heartbeat that has gone quiet.  That is the real shape of the second
side: a round that is alive and busy, and whose row says nothing.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import pytest
from fastapi.testclient import TestClient

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import server  # noqa: E402

from plan_scheduler.capacity import CapacityLedger  # noqa: E402
from plan_scheduler.commands import CommandExecutor  # noqa: E402
from plan_scheduler.config import SchedulerConfig  # noqa: E402
from plan_scheduler.facts import PlanFactsReader  # noqa: E402
from plan_scheduler.store import SqliteSchedulerStore  # noqa: E402

# The verification plan is borrowed from the shared verification-mode
# fixtures: the plan it builds is a real verification-branch plan (a real
# git baseline, a real machine plan on disk, a real review on disk), and
# that is what ``/start`` needs to be let through its CAS.  Importing the
# fixtures rather than copying them keeps the two suites describing one
# plan.
#
# 2026-11-26 (merge): 这些 fixture 从 ``backend/tests/api/
# test_start_verification_cas.py`` 搬到了 ``tests/fixtures/
# verification_mode.py`` —— main 重写了那个 api 用例文件，把它们移进了
# 共享 fixture 模块。原地址已经不存在 ``git_repo``，从那里导入会让整个
# 套件收集失败（``ImportError``），所以导入源跟着搬家。
from backend.tests.fixtures.verification_mode import (  # noqa: E402
    hermetic_env,
    make_verification_plan,
    no_worker_thread,
)
from tests.fixtures.authority_harness import insert_plan_routing_row  # noqa: E402

client = TestClient(server.app)

#: The capacity the engine is built with: six plans may work at once.
CAPACITY = 6

#: How far ahead of the wall clock the case's clock sits.  An hour is
#: comfortably past the freshness window of a heartbeat (a quarter of an
#: hour), so a row a route wrote — stamped with the wall clock — reads as
#: quiet to the reader.
CLOCK_AHEAD = 3600.0

#: The protection a young run has.  A plan inside its protected window is
#: never interrupted, whatever else is true.
MIN_RUNTIME = 600.0

#: The phase a plan is in while it waits for its turn to run.
QUEUED = "queued"

#: The phase a plan is in while its verification round is working.
VERIFYING = "verification_running"

#: The phase a plan is in while it executes.
EXECUTING = "executing"

#: The batch record a global stop writes and a global start reads.
BATCH_FILENAME = "stop_all_batch.json"


# ---------------------------------------------------------------------------
# The doubles
# ---------------------------------------------------------------------------


class FakeClock:
    """A clock the case moves by hand.

    It is callable, because that is what the ledger, the facts reader
    and the engine ask for: ``clock()`` is "what time is it now".
    """

    def __init__(self, now: float) -> None:
        self._now = float(now)

    def __call__(self) -> float:
        """Return the current moment, in epoch seconds."""
        return self._now

    def advance(self, seconds: float) -> float:
        """Move the clock forward and return the new moment."""
        self._now += float(seconds)
        return self._now


class StaticConfigLoader:
    """A configuration loader that always answers the same snapshot."""

    def __init__(self, **overrides: Any) -> None:
        self.config = SchedulerConfig(**overrides)

    def current(self) -> SchedulerConfig:
        """Return the snapshot."""
        return self.config


class NullLifecycle:
    """The lifecycle the operator's commands would go through.

    The tick does not stop or start anything by itself — it decides,
    and the sink carries the decisions out — so the commands are the
    only thing that would ever reach the lifecycle, and no case here
    asks for one.
    """

    def start_plan(self, plan_id: str, spec: Any = None) -> Any:
        """Start the plan."""
        return None

    def stop_plan(self, plan_id: str, requeue: bool = False) -> Any:
        """Stop the plan."""
        return None

    def pause_plan(self, plan_id: str) -> Any:
        """Park the plan."""
        return None

    def requeue_plan(self, plan_id: str) -> Any:
        """Put the plan back into the waiting phase."""
        return None


class RecordingSink:
    """The exit that only says what it decided — the dry-run one.

    It writes the decisions down and touches nothing else, so a case
    can see what the tick decided without the world moving under it.
    """

    def __init__(self) -> None:
        self.batches: List[List[Dict[str, Any]]] = []

    def apply(self, decisions: Any) -> List[Dict[str, Any]]:
        """Write the decisions down and hand back what they were."""
        batch = [dict(decision) for decision in decisions]
        self.batches.append(batch)
        return batch

    def decisions(self) -> List[Dict[str, Any]]:
        """Every decision the sink was handed, in order."""
        return [decision for batch in self.batches for decision in batch]

    def admits(self) -> List[str]:
        """The plans the tick decided to admit, in order."""
        return [
            str(decision.get("plan_id"))
            for decision in self.decisions()
            if decision.get("action") == "admit"
        ]


class LoadReader:
    """The reader that says how much work each plan carries.

    A plan whose load cannot be read is named by the fleet rather than
    counted as nothing — the reader raises for it, and the fleet's
    aggregation degrades that one plan.
    """

    def __init__(self) -> None:
        self.unreadable: set = set()

    def __call__(self, plan_id: str) -> int:
        """Return the plan's load, or raise when it cannot be read."""
        if plan_id in self.unreadable:
            raise OSError("the load of {0} cannot be read".format(plan_id))
        return 0


class EndedExecutor:
    """An executor that has already exited.

    The start hands this process out and writes ``running`` next to its
    pid; the process is gone before the monitor thread that would have
    noticed gets to run.  The row the start wrote therefore says
    ``running`` and names a pid that names nothing — the shape of a plan
    the rows cannot vouch for.

    The process's own record still says ``running`` with no
    ``ended_at``, so the server's own predicate — "has not exited and
    was never ended" — calls it in flight, and the union counts it.
    """

    def __init__(self, pid: int) -> None:
        self.pid = int(pid)
        self.returncode = 1

    def poll(self) -> int:
        """The process has exited."""
        return self.returncode

    def wait(self, timeout: Any = None) -> int:
        """The process is gone; there is nothing to wait for."""
        return self.returncode

    def terminate(self) -> None:
        """Nothing to terminate."""
        return None

    def kill(self) -> None:
        """Nothing to kill."""
        return None


# ---------------------------------------------------------------------------
# The helpers
# ---------------------------------------------------------------------------


def _iso(epoch: float) -> str:
    """Return the moment the way the state database writes timestamps."""
    return (
        datetime.fromtimestamp(epoch, tz=timezone.utc)
        .replace(microsecond=0)
        .strftime("%Y-%m-%dT%H:%M:%SZ")
    )


def _plans_root() -> Path:
    """The plans tree the facts reader reads."""
    override = os.environ.get("PDT_PLANS_DIR")
    if override:
        return Path(override)
    return Path(server.PLANS_DIR)


def _open_db(path: Path) -> Any:
    """Open a connection to the case's database with the production contract."""
    from state_machine.db.connection import open as open_db

    return open_db(path)


def _routing(conn: Any, plan_id: str, phase: str, now: float) -> None:
    """Write the plan's routing fact: the phase it is in."""
    # 路由行由权威 harness 写 —— 测试树里只有它写权威行。
    insert_plan_routing_row(
        conn,
        plan_id,
        replace=True,
        current_phase=phase,
        updated_at=_iso(now),
    )


def _verification(conn: Any, plan_id: str, now: float) -> None:
    """Write the plan's verification fact: the round is running."""
    conn.execute(
        "INSERT OR REPLACE INTO plan_verification "
        "(plan_id, verification_status, round, updated_at) "
        "VALUES (?, 'running', 1, ?)",
        (plan_id, _iso(now)),
    )


def _execution(
    conn: Any,
    plan_id: str,
    now: float,
    *,
    exec_pid: Optional[int] = None,
    exec_status: Optional[str] = None,
) -> None:
    """Write the plan's execution fact: the subprocess and its state."""
    conn.execute(
        "INSERT OR REPLACE INTO plan_execution "
        "(plan_id, project_dir, next_run_at, exec_pid, exec_status, updated_at) "
        "VALUES (?, NULL, NULL, ?, ?, ?)",
        (plan_id, exec_pid, exec_status, _iso(now)),
    )


def _slots(conn: Any) -> List[str]:
    """The plans that hold a slot, in the order the table gives them."""
    return [
        str(row[0])
        for row in conn.execute(
            "SELECT plan_id FROM scheduler_slot ORDER BY plan_id"
        ).fetchall()
    ]


def _dead_pid() -> int:
    """Return the pid of a process that has already ended.

    A process that has exited leaves a pid that names nothing.  The
    executor a start hands out may be one of those: the run is over and
    the row the start wrote still says ``running``, because the monitor
    that would have noticed has not run yet.
    """
    finished = subprocess.Popen([sys.executable, "-c", "pass"])
    finished.wait()
    return finished.pid


def _write_execution_checkpoint(plan: Any) -> Path:
    """The pause checkpoint a stopped plan leaves behind.

    The checkpoint is the durable half of a stop: it carries the
    directory the work was happening in, so the resume continues where
    the work left off instead of somewhere else.
    """
    import pause_state

    pause_state.write_pause_checkpoint(
        plan.plan_dir,
        kind="execution",
        project_dir=str(plan.project_dir),
        reason="user_requested",
        interrupted_tasks=[
            {
                "task_id": "1",
                "status": "in_progress",
                "phase": "execution",
                "session_id": "sess-1",
                "paused_at": None,
                "strategy": "session_resume",
                "reason": "session_id_available",
            },
        ],
        unfinished_tasks=[{"task_id": "2", "status": "pending"}],
    )
    return plan.plan_dir


def _write_stop_all_batch(world: "World", plan_ids: List[str]) -> Path:
    """The batch record a global stop would have written.

    It lives next to the state database — the directory the backend
    already owns — because that is where the global start looks for it.
    """
    path = world.db_path.parent / BATCH_FILENAME
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "written_at": "2026-11-01T12:00:00+00:00",
                "plan_ids": list(plan_ids),
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return path


def _stub_the_executor(
    world: "World",
    monkeypatch: pytest.MonkeyPatch,
    plan: Any,
) -> EndedExecutor:
    """Replace the executor spawn with a process that has already ended.

    The spawn is the one step of a start that would really run
    something; the case is about what the start *means* for the count,
    not about the executor's work.
    """
    process = EndedExecutor(_dead_pid())
    log_path = plan.plan_dir / "executor.log"
    monkeypatch.setattr(
        server,
        "_spawn_executor_subprocess",
        lambda **kwargs: (process, log_path),
    )
    return process


# ---------------------------------------------------------------------------
# The world
# ---------------------------------------------------------------------------


class World:
    """What a case drives: the engine, and the routes around it.

    Attributes:
        engine: the engine under test.
        store: the scheduler store the case reads through.
        sink: the sink the tick's decisions go through.
        ledger: the capacity ledger — the authority on who holds compute.
        clock: the clock the case moves by hand.
        conn: the case's own connection — a **second** one on the same
            file as the engine's, so the case reads what the engine
            committed and never joins the engine's transaction.
        plan_factory: the factory that materialises a plan directory.
        db_path: the file the case's state lives in.
        plans_root: the tree the plans live in.
        load_reader: the reader that says how much work each plan carries.
    """

    def __init__(
        self,
        engine: Any,
        store: Any,
        sink: RecordingSink,
        ledger: Any,
        clock: FakeClock,
        conn: Any,
        plan_factory: Any,
        db_path: Path,
        plans_root: Path,
        load_reader: LoadReader,
    ) -> None:
        self.engine = engine
        self.store = store
        self.sink = sink
        self.ledger = ledger
        self.clock = clock
        self.conn = conn
        self.plan_factory = plan_factory
        self.db_path = db_path
        self.plans_root = plans_root
        self.load_reader = load_reader

    def state(self) -> Dict[str, Any]:
        """The state the tick decides on, read at this moment."""
        return self.engine._read_state()

    def plan_count(self) -> int:
        """How many plans are working — the union, one plan counted once."""
        return len(self.state()["live_plan_ids"])

    def used(self) -> int:
        """The number the admission decides on.

        It is the count of the working plans, and it is a number of its
        own: it is not read off the ledger and it is not read off the
        set of ids.  A count that were computed from either of those
        would be a second answer to the same question.
        """
        return int(self.state()["used"])

    def live_plan_ids(self) -> List[str]:
        """The ids of the working plans, in the order the state gives them."""
        return list(self.state()["live_plan_ids"])

    def ledger_used(self) -> int:
        """How many of the working plans went through the admission."""
        return int(self.state()["ledger_used"])


@pytest.fixture
def world(db_factory: Any, plan_factory: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The world the cases drive.

    The facts reader is built **without** the live set and the engine
    **with** it: the ledger knows the plans the rows vouch for, and the
    engine knows the plans the process is running.  The two are
    unioned by the engine, which is the count the admission reads.

    The engine is mounted on the app, so the operator's own endpoint —
    ``GET /api/scheduler/state`` — reads the very engine the cases
    drive.
    """
    from plan_scheduler.engine import PlanSchedulerEngine

    database = db_factory()
    conn = _open_db(database.path)
    clock = FakeClock(int(time.time()) + CLOCK_AHEAD)
    plans_root = _plans_root()
    store = SqliteSchedulerStore()
    facts = PlanFactsReader(conn, plans_root, clock=clock)
    ledger = CapacityLedger(store, facts, clock, conn=conn)
    config_loader = StaticConfigLoader(
        enabled=True,
        capacity=CAPACITY,
        min_runtime_seconds=MIN_RUNTIME,
        tick_seconds=0.01,
        command_timeout_seconds=10.0,
    )
    commands = CommandExecutor(
        store,
        ledger,
        NullLifecycle(),
        facts=facts,
        conn=conn,
        capacity=CAPACITY,
        min_runtime_seconds=MIN_RUNTIME,
        clock=clock,
        config_provider=config_loader,
    )
    sink = RecordingSink()
    load_reader = LoadReader()

    engine = PlanSchedulerEngine(
        config_loader=config_loader,
        store=store,
        facts=facts,
        ledger=ledger,
        commands=commands,
        sink=sink,
        clock=clock,
        conn=conn,
        plans_dir=plans_root,
        # The plans that are working **in this process**: the ones that
        # never went through the scheduler's admission.
        process_plan_ids=server._live_plan_ids,
        load_reader=load_reader,
    )
    engine._config = engine._read_config()
    monkeypatch.setattr(
        server.app.state, "scheduler_engine", engine, raising=False
    )

    case = World(
        engine,
        store,
        sink,
        ledger,
        clock,
        conn,
        plan_factory,
        database.path,
        plans_root,
        load_reader,
    )
    try:
        yield case
    finally:
        try:
            conn.close()
        except Exception:  # pragma: no cover - defensive
            pass


# ---------------------------------------------------------------------------
# The shared scenario
# ---------------------------------------------------------------------------


def _four_ledger_plans(world: World) -> None:
    """Four plans the ledger can see.

    They are working on the verification side: a running round with a
    heartbeat that is fresh, which is all a working plan needs.
    """
    for plan_id in ("p_l1", "p_l2", "p_l3", "p_l4"):
        world.plan_factory(plan_id=plan_id)
        _routing(world.conn, plan_id, VERIFYING, world.clock())
        _verification(world.conn, plan_id, world.clock())


def _start_all_plan(world: World, monkeypatch: pytest.MonkeyPatch) -> str:
    """Pull a plan up the way the global start does.

    The plan is resumed from a pause checkpoint by the route that owns
    the checkpoint's kind, and the batch record is what says the resume
    belongs to this restart.
    """
    plan = world.plan_factory(plan_id="p_startall")
    _routing(world.conn, "p_startall", QUEUED, world.clock())
    _write_execution_checkpoint(plan)
    _write_stop_all_batch(world, ["p_startall"])
    _stub_the_executor(world, monkeypatch, plan)

    response = client.post("/api/system/start_all")
    assert response.status_code == 200, response.text
    rows = response.json()["results"]
    assert [row["ok"] for row in rows] == [True], rows
    return "p_startall"


def _direct_verification(world: World, plan_id: str) -> None:
    """Start a verification round the way an operator does — by hand."""
    response = client.post(
        f"/api/verification/{plan_id}/start",
        json={"max_rounds": 1, "auto_fix": False},
    )
    assert response.status_code == 200, response.text


def _queue_the_line(world: World, plan_ids: Iterable[str]) -> None:
    """Put the named plans in the queue, waiting for a slot."""
    for plan_id in plan_ids:
        world.plan_factory(plan_id=plan_id)
        _routing(world.conn, plan_id, QUEUED, world.clock())


# ---------------------------------------------------------------------------
# 1 — start_all
# ---------------------------------------------------------------------------


def test_start_all_plan_enters_plan_count(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    no_worker_thread: None,
) -> None:
    """A plan pulled up by ``start_all`` is working, and it counts.

    ``POST /api/system/start_all`` resumes the batch a global stop
    recorded.  The plan never asked the scheduler for a slot — the
    resume goes straight to the executor — and it holds compute all
    the same.

    The count therefore goes up by one, while the ledger's own count
    does not: the ledger records the plans that went through the
    admission, and this one did not.  The gap between the two numbers
    is the whole reason the count is a union.

    The executor the start handed out has already ended, and the
    monitor that would have noticed has not run — so the row says
    ``running`` and names a pid that names nothing, and only the
    process's own record still holds the plan.  That is the shape this
    file is about: the rows cannot vouch for a plan, and the count may
    not depend on the rows alone.
    """
    plan = world.plan_factory(plan_id="p_startall")
    _routing(world.conn, "p_startall", QUEUED, world.clock())
    _write_execution_checkpoint(plan)
    _write_stop_all_batch(world, ["p_startall"])
    _stub_the_executor(world, monkeypatch, plan)

    assert world.plan_count() == 0
    assert world.ledger_used() == 0

    response = client.post("/api/system/start_all")
    assert response.status_code == 200, response.text
    rows = response.json()["results"]
    assert rows == [
        {"plan_id": "p_startall", "type": "execution", "ok": True}
    ], rows

    assert world.plan_count() == 1, (
        "the plan the global start pulled up is working, so it counts: "
        "{0}".format(world.plan_count())
    )
    assert world.used() == 1, (
        "the number the admission decides on has to move with it: "
        "{0}".format(world.used())
    )
    assert world.live_plan_ids() == ["p_startall"]
    assert world.ledger_used() == 0, (
        "the plan never went through the admission, so the ledger's own "
        "count must not have moved: {0}".format(world.ledger_used())
    )

    # And the number the operator's panel shows is the same one.
    panel = client.get("/api/scheduler/state")
    assert panel.status_code == 200, panel.text
    assert panel.json()["capacity"]["used"] == 1


# ---------------------------------------------------------------------------
# 2 — a verification round started by hand
# ---------------------------------------------------------------------------


def test_direct_verification_enters_plan_count(
    world: World,
    make_verification_plan: Any,
    no_worker_thread: None,
) -> None:
    """A verification round started by hand is working, and it counts.

    ``POST /api/verification/{id}/start`` begins a round with no
    scheduler involved: no queue row, no slot row, no admission.  The
    round holds compute all the same, and the count has to say so.

    Its own row says nothing: the route stamps it with the wall clock,
    and the reader's clock is an hour further on, so the heartbeat reads
    as quiet — which is what a round that is alive and busy looks like
    to the reader.  What holds the count is the process's own record.

    And when the round is stopped — through the route that owns it —
    the count comes back down.  But not before the stop is *over*: a
    stop is a process (2026-11-20, G2/G3), so the answer says
    ``stopping``, the plan keeps its slot until the background layer
    confirms the silence, and only then does the count come down.
    """
    plan = make_verification_plan()

    assert world.plan_count() == 0

    started = client.post(
        f"/api/verification/{plan.plan_id}/start",
        json={"max_rounds": 1, "auto_fix": False},
    )
    assert started.status_code == 200, started.text

    assert world.plan_count() == 1, (
        "the round the operator started by hand is working, so it counts: "
        "{0}".format(world.plan_count())
    )
    assert world.used() == 1, (
        "the number the admission decides on has to move with it: "
        "{0}".format(world.used())
    )
    assert world.live_plan_ids() == [plan.plan_id]
    assert world.ledger_used() == 0, (
        "the round never went through the admission, so the ledger's own "
        "count must not have moved: {0}".format(world.ledger_used())
    )
    assert plan.plan_id in server._live_plan_ids()

    stopped = client.post(f"/api/verification/{plan.plan_id}/stop")
    assert stopped.status_code == 200, stopped.text
    stop_body = stopped.json()

    # 2026-11-20 (G2/G3): a stop is a process, not an instant.  The
    # answer says the work is on its way down — ``stopping``, not
    # ``stopped`` — and the phase is NOT flipped on the request thread.
    assert stop_body["status"] == "stopping", stop_body

    status = client.get(f"/api/verification/{plan.plan_id}/status")
    assert status.status_code == 200, status.text
    status_body = status.json()
    assert status_body["stopping"] is True, status_body
    assert status_body["verification_status"] == "stopping", status_body

    # The plan is stopping, so it is still working: a stop that has not
    # been confirmed quiet must not hand the slot to somebody else while
    # its own worker is still running.  The two numbers are asserted
    # separately — they are two answers, not one field read twice.
    assert world.plan_count() == 1, (
        "a plan that is stopping still holds its slot — the count must "
        "not come down before the background layer confirms the "
        "silence: {0}".format(world.plan_count())
    )
    assert world.used() == 1, (
        "the number the admission decides on has to move with it: "
        "{0}".format(world.used())
    )
    assert world.ledger_used() == 0, (
        "the round never went through the admission, so the ledger's own "
        "count must not have moved: {0}".format(world.ledger_used())
    )

    # The background layer's verdict — driven here, because this case
    # runs without the supervisor thread: the finalize callback is what
    # parks the phase and clears the stop, and nothing else does.
    from routes import verification as routes_verification

    routes_verification._finalize_verification_stop(plan.plan_id)

    assert world.plan_count() == 0, (
        "the round is over, so the plan is not working any more: "
        "{0}".format(world.plan_count())
    )
    assert world.used() == 0
    assert world.ledger_used() == 0, (
        "the ledger's count never moved at all: "
        "{0}".format(world.ledger_used())
    )


# ---------------------------------------------------------------------------
# 3 — a plan a restart adopted
# ---------------------------------------------------------------------------


def test_resume_row_counts_as_live(world: World) -> None:
    """A plan the rows still vouch for counts as live after a restart.

    A backend that comes back finds the plans it was running in the
    rows: an execution row that says ``running`` with a pid that is
    still alive.  That row is the trace of a plan that holds compute,
    and the count has to include it — a restart must not hand the
    machine's plans back.
    """
    world.plan_factory(plan_id="p_resume")
    _routing(world.conn, "p_resume", EXECUTING, world.clock())
    # The pid is this very process, which is alive by definition.
    _execution(
        world.conn,
        "p_resume",
        world.clock(),
        exec_pid=os.getpid(),
        exec_status="running",
    )

    assert world.plan_count() == 1, (
        "the execution row vouches for the plan, so it counts: "
        "{0}".format(world.plan_count())
    )
    assert world.live_plan_ids() == ["p_resume"]
    assert world.used() == 1
    assert world.ledger_used() == 1


# ---------------------------------------------------------------------------
# 4 — the heartbeat's freshness is the boundary
# ---------------------------------------------------------------------------


def test_verification_heartbeat_freshness_boundary(world: World) -> None:
    """A round that beat 14:59 ago counts; one that beat 15:01 does not.

    The reader trusts a heartbeat only while it is fresh: a round whose
    row has not been refreshed for a quarter of an hour belongs to a
    thread that died, and a slot nobody can release is worse than a
    slot given back one tick early.

    The window is a boundary, not a slope, and this pins both sides of
    it: the round whose heartbeat is a minute inside the window is
    working, and the round whose heartbeat is a minute outside it is
    not.
    """
    fresh, quiet = "p_fresh", "p_quiet"
    for plan_id in (fresh, quiet):
        world.plan_factory(plan_id=plan_id)
        _routing(world.conn, plan_id, VERIFYING, world.clock())

    # 14:59 — a minute inside the window.
    _verification(world.conn, fresh, world.clock() - 899.0)
    # 15:01 — a minute outside it.
    _verification(world.conn, quiet, world.clock() - 901.0)

    assert world.live_plan_ids() == [fresh], (
        "the round whose heartbeat is 14:59 old is still working, and "
        "the one whose heartbeat is 15:01 old is not: {0}".format(
            world.live_plan_ids()
        )
    )
    assert world.plan_count() == 1
    assert world.used() == 1
    assert world.ledger_used() == 1

    # The plan whose heartbeat expired stopped **counting**, but it did
    # not **disappear**.  The count and the list are two different
    # questions: a round that died is not working any more, but the plan
    # is still the operator's business, and a plan the panel cannot show
    # is a plan nobody can act on.
    listed = [
        str(card.get("plan_id")) for card in world.engine.snapshot()["plans"]
    ]
    assert listed == [fresh, quiet], (
        "the expired round's plan is still on the panel's list: {0}".format(
            listed
        )
    )


# ---------------------------------------------------------------------------
# 5 — the admission reads the union
# ---------------------------------------------------------------------------


def test_admission_refuses_when_ledger_has_room(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    make_verification_plan: Any,
    no_worker_thread: None,
) -> None:
    """The ledger has room; the machine does not.  Nobody is admitted.

    Six plans are working: four the ledger can see, plus the plan
    ``start_all`` pulled up and the round the operator started by hand.
    The ledger's count is four and says there is room for two more; the
    fleet's count is six, and six is the whole capacity.

    A plan that asks the scheduler to start it is therefore refused —
    and the refusal has to hold for the **whole line**: the scheduler
    does not skip anybody, so the fifth plan in the queue waits behind
    the fourth exactly as the fourth waits behind the third.
    """
    _four_ledger_plans(world)
    _start_all_plan(world, monkeypatch)

    verification = make_verification_plan()
    _direct_verification(world, verification.plan_id)

    assert world.ledger_used() == 4, (
        "the ledger knows the four plans it saw: {0}".format(
            world.ledger_used()
        )
    )
    assert world.plan_count() == 6, (
        "six plans are working: {0}".format(world.plan_count())
    )
    assert world.used() == 6, (
        "the number the admission decides on has to be the union too: "
        "{0}".format(world.used())
    )

    _queue_the_line(world, ["p_q1", "p_q2", "p_q3", "p_q4", "p_q5"])

    world.engine._run_tick()

    assert world.sink.admits() == [], (
        "the machine is full — six plans are working out of six slots — "
        "so nobody may be admitted: {0}".format(world.sink.admits())
    )
    slots = _slots(world.conn)
    assert [slot for slot in slots if slot.startswith("p_q")] == [], (
        "no waiting plan may have taken a slot: {0}".format(slots)
    )

    # The line is held, and it says why: every slot is taken and nobody
    # may be interrupted.
    state = world.state()
    assert [row["plan_id"] for row in state["queue"]] == [
        "p_q1",
        "p_q2",
        "p_q3",
        "p_q4",
        "p_q5",
    ], state["queue"]
    assert state["queue"][0]["reason"] == "waiting_for_slot", state["queue"]
    assert state["queue"][4]["reason"] == "waiting_for_slot", state["queue"]

    # And the fifth plan in the line is still where it was.
    phase = world.conn.execute(
        "SELECT current_phase FROM plan_routing WHERE plan_id = ?", ("p_q5",)
    ).fetchone()
    assert phase is not None and phase[0] == QUEUED, phase


# ---------------------------------------------------------------------------
# 6 — the negative control
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("metrics_source", ["fleet", "ledger"])
def test_permanent_negative_control_metric_source(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    make_verification_plan: Any,
    no_worker_thread: None,
    metrics_source: str,
) -> None:
    """The same world, read through two numbers, gives two answers.

    This is the negative control that says the refusal above is the
    **union's** doing and nothing else's:

    * ``fleet`` — the count the tick decides on: the facts and the
      process, unioned.  Six plans are working, the capacity is six,
      and the plan in the queue is refused.
    * ``ledger`` — the count the ledger's own slot table would give:
      four plans went through the admission.  Four is below the
      capacity, so the same plan is let in.

    The only thing that changes between the two arms is which number
    the admission reads.  A world in which both arms refused would say
    nothing about the union — it would only say the capacity is small.
    """
    _four_ledger_plans(world)
    _start_all_plan(world, monkeypatch)

    verification = make_verification_plan()
    _direct_verification(world, verification.plan_id)

    _queue_the_line(world, ["p_waiting"])

    if metrics_source == "ledger":
        # The ledger's own count: the process's plans are not in it.
        monkeypatch.setattr(
            world.engine, "_process_plan_ids", lambda: []
        )
        assert world.plan_count() == 4
        assert world.used() == 4
        assert world.ledger_used() == 4
    else:
        assert world.plan_count() == 6
        assert world.used() == 6
        assert world.ledger_used() == 4

    world.engine._run_tick()

    if metrics_source == "ledger":
        assert world.sink.admits() == ["p_waiting"], (
            "with room in the ledger the plan is let in: {0}".format(
                world.sink.admits()
            )
        )
        assert "p_waiting" in _slots(world.conn)
    else:
        assert world.sink.admits() == [], (
            "the fleet's count says the machine is full: {0}".format(
                world.sink.admits()
            )
        )
        assert "p_waiting" not in _slots(world.conn)


# ---------------------------------------------------------------------------
# 7 — a plan that cannot be read is not a plan that frees a slot
# ---------------------------------------------------------------------------


def test_stale_plan_does_not_relax_admission(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    make_verification_plan: Any,
    no_worker_thread: None,
) -> None:
    """A plan whose load cannot be read is still a plan that holds one.

    The fleet reads how much work each working plan carries, and a
    plan whose load cannot be read is degraded rather than fatal: it
    counts zero and it is **named**, so the operator sees that a part
    of the reading is missing instead of seeing a fleet that carries
    nothing.

    The degradation is about the **load**, not about the count.  The
    plan is still working, so it still holds a slot, and the admission
    still refuses — a reading that could not be taken is not a slot
    that has been given back.
    """
    _four_ledger_plans(world)
    _start_all_plan(world, monkeypatch)

    verification = make_verification_plan()
    _direct_verification(world, verification.plan_id)

    _queue_the_line(world, ["p_waiting"])

    # One of the working plans cannot be read.
    world.load_reader.unreadable.add("p_l1")

    snapshot = world.engine.snapshot()
    assert list(snapshot["fleet"]["stale_plans"]) == ["p_l1"], snapshot["fleet"]
    assert snapshot["fleet"]["plan_count"] == 6, snapshot["fleet"]

    world.engine._run_tick()

    assert world.sink.admits() == [], (
        "a plan that cannot be read is still a plan that holds a slot: "
        "{0}".format(world.sink.admits())
    )
    assert "p_waiting" not in _slots(world.conn)
    assert world.plan_count() == 6
    assert world.used() == 6
