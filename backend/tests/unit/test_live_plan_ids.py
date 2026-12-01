"""The live plan set is one answer for "what is running right now".

Background
----------
Two readers wanted the same answer and each computed it for itself:

* the scheduler's facts reader, which asks the database which plans are
  holding compute, and
* the active endpoint, which asked the two in-memory state tables.

The two rules drifted apart.  The database's rows go quiet when a
verification round stops refreshing them, while the round is very much
still running; the in-memory tables keep resting records forever (a
finished execution keeps its entry, a failed verification keeps its
verdict).  So the capacity panel said a slot was free while the workflow
was working on it — "used" and "active" did not agree, and neither was
wrong on its own terms.

The fix is a single helper: :func:`server._live_plan_ids` names the plans
that are alive right now, and both readers ask it.  It is a **set**, so a
plan that is executing *and* verifying is one plan — it holds one slot,
not two.

What these cases pin
--------------------
* a running verification is alive;
* a terminal verification is not — the process is gone, so the plan is
  not working;
* a plan on both sides appears **once**;
* an empty roster answers with an empty set rather than raising;
* the active endpoint reads the helper (it does not compute its own set);
* the facts reader is handed the helper, so the union actually happens.

How a case is seeded
--------------------
The world these cases build is the **authoritative** one.  The routing
row declares the executor identity — that is what puts a plan on the
roster at all — and a **process** is the witness that the executor is
running: a live handle in the registry, a live pid in the row, or a live
record in the plan's own process ledger.

The old seeding wrote a status string into an in-memory table.  Those
strings are copies of an older moment — a round that has ended leaves
``"running"`` behind — and a reader that trusts one is exactly the
drift this change exists to end.  So the seeding changed; the
assertions did not.
"""

from __future__ import annotations

import ast
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterator, Optional

import pytest

import server


#: The backend package — the module that owns the helper and the tables.
_BACKEND_DIR = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _clean_state() -> Iterator[None]:
    """Both state tables start empty and are left empty.

    They are process globals, so a case that leaves a record behind
    would decide the next case's answer.
    """
    server._execution_state.clear()
    server._verification_state.clear()
    yield
    server._execution_state.clear()
    server._verification_state.clear()


# ---------------------------------------------------------------------------
# The authoritative seeding
# ---------------------------------------------------------------------------


def _declare_executor(
    state_db: Path,
    plan_id: str,
    *,
    role: str,
    pid: Optional[int],
    token: str = "executor-token",
) -> None:
    """Write an executor identity into ``plan_routing`` the way a dispatch does."""
    conn = sqlite3.connect(str(state_db))
    try:
        conn.execute(
            "UPDATE plan_routing "
            "SET executor_role = ?, executor_pid = ?, executor_token = ? "
            "WHERE plan_id = ?",
            (role, pid, token, plan_id),
        )
        conn.commit()
    finally:
        conn.close()


def _record_verification(state_db: Path, plan_id: str, *, status: str) -> None:
    """Write the verdict a verification round rests in."""
    conn = sqlite3.connect(str(state_db))
    try:
        conn.execute(
            "INSERT OR REPLACE INTO plan_verification "
            "(plan_id, verification_status, round, max_rounds, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (plan_id, status, 1, 3, "2026-11-27T00:00:00Z"),
        )
        conn.commit()
    finally:
        conn.close()


def _live_child(isolated_data_root) -> subprocess.Popen:
    """A child process that is still running while the case runs."""
    return isolated_data_root.spawn(
        [sys.executable, "-c", "import time; time.sleep(30)"]
    )


def _dead_pid() -> int:
    """A pid that names no running process."""
    finished = subprocess.Popen([sys.executable, "-c", "pass"])
    finished.wait()
    return finished.pid


def _register_handle(plan_id: str, process: Any) -> None:
    """Put a process handle in the registry, the way a round does.

    The registry holds handles and nothing else: the process, the role,
    the generation, the token and the plan directory.  There is no
    status string in it — the answer comes from the process.
    """
    server._verification_state[plan_id] = {
        "process": process,
        "role": "verification",
        "epoch": 1,
        "token": "handle-token",
        "plan_dir": None,
    }


# ---------------------------------------------------------------------------
# The helper
# ---------------------------------------------------------------------------


def test_live_ids_include_running_verification(
    isolated_data_root, make_plan
) -> None:
    """A verification round that is running is alive.

    The row declares the executor and the round's worker is a live
    process whose handle is in the registry.  The kernel is asked, and
    it says the process is there.
    """
    plan_id = make_plan(phase="verification_running", version=3, epoch=1)
    child = _live_child(isolated_data_root)
    _declare_executor(
        isolated_data_root.state_db, plan_id, role="verification", pid=child.pid,
    )
    _register_handle(plan_id, child)

    assert plan_id in server._live_plan_ids()


def test_live_ids_exclude_terminal_verification(
    isolated_data_root, make_plan
) -> None:
    """A round that has ended is not alive, even though its record stays.

    The worker has exited: the handle is still in the registry, the
    pid is still in the row, and both of them name a process that is
    gone.  The plan is not working — the round's verdict is not the
    fact, the process is.
    """
    plan_id = make_plan(phase="verification_running", version=3, epoch=1)
    finished = subprocess.Popen([sys.executable, "-c", "pass"])
    finished.wait()
    _declare_executor(
        isolated_data_root.state_db, plan_id, role="verification", pid=finished.pid,
    )
    _register_handle(plan_id, finished)

    assert plan_id not in server._live_plan_ids()


def test_live_ids_dedup(isolated_data_root, make_plan) -> None:
    """A plan on both sides is one plan.

    It holds one slot, not two.  The answer is a set, so the two sides
    cannot report it twice — and the scheduler, which counts plans
    against a capacity limit, must not charge it twice.
    """
    plan_id = make_plan(phase="verification_running", version=3, epoch=1)
    child = _live_child(isolated_data_root)
    _declare_executor(
        isolated_data_root.state_db, plan_id, role="verification", pid=child.pid,
    )
    _register_handle(plan_id, child)
    # The execution side of the same plan, with a handle of its own.
    server._execution_state[plan_id] = {"process": child, "ended_at": None}

    live = server._live_plan_ids()

    assert live == {plan_id}
    assert len(live) == 1


def test_live_ids_empty_state() -> None:
    """An empty roster answers with an empty set.

    The common case — a server that has just started, or one that has
    just finished everything — must answer, not raise.
    """
    assert server._live_plan_ids() == set()


def test_live_ids_include_running_execution(
    isolated_data_root, make_plan
) -> None:
    """An execution whose subprocess is alive is alive.

    The row names the executor and the pid it names is still running:
    the kernel is asked about that pid, and it says yes.
    """
    plan_id = make_plan(phase="executing", version=3, epoch=1)
    child = _live_child(isolated_data_root)
    _declare_executor(
        isolated_data_root.state_db, plan_id, role="execution", pid=child.pid,
    )

    assert plan_id in server._live_plan_ids()


def test_live_ids_exclude_finished_execution(
    isolated_data_root, make_plan
) -> None:
    """An execution that has ended is not alive.

    The row still names the executor, but the pid it names is gone:
    the row outlives the process, and the process is the fact.
    """
    plan_id = make_plan(phase="executing", version=3, epoch=1)
    _declare_executor(
        isolated_data_root.state_db, plan_id, role="execution", pid=_dead_pid(),
    )

    assert plan_id not in server._live_plan_ids()


def test_live_ids_exclude_resting_verification_statuses(
    isolated_data_root, make_plan
) -> None:
    """Every resting verdict is a resting verdict.

    ``passed`` / ``failed`` / ``loop_stopped`` / ``not_started`` are the
    verdicts a verification round rests in, and the authority records
    them.  None of them is a witness: the round is over when its
    process is gone, and the verdict is what the round left behind.
    """
    for status in ("passed", "failed", "loop_stopped", "not_started"):
        plan_id = make_plan(phase="verification_running", version=3, epoch=1)
        _record_verification(isolated_data_root.state_db, plan_id, status=status)
        _declare_executor(
            isolated_data_root.state_db,
            plan_id,
            role="verification",
            pid=_dead_pid(),
        )

        assert plan_id not in server._live_plan_ids(), status


# ---------------------------------------------------------------------------
# The wiring
# ---------------------------------------------------------------------------


def test_active_endpoint_reads_the_live_helper(
    monkeypatch, isolated_data_root, make_plan
) -> None:
    """The active endpoint must ask the helper, not compute its own set.

    The helper is emptied here while the world still holds a working
    plan.  An endpoint that computed its own set would report that
    plan; an endpoint that asks the helper reports nothing.  The second
    answer is the one this change is about: the two readers must not be
    able to disagree.
    """
    plan_id = make_plan(phase="verification_running", version=3, epoch=1)
    child = _live_child(isolated_data_root)
    _declare_executor(
        isolated_data_root.state_db, plan_id, role="verification", pid=child.pid,
    )
    _register_handle(plan_id, child)

    monkeypatch.setattr(server, "_live_plan_ids", lambda: set())

    payload = server.get_active_tasks()

    assert payload["total_active"] == 0
    assert payload["details"] == []


def test_active_endpoint_agrees_with_the_live_helper(
    isolated_data_root, make_plan
) -> None:
    """The endpoint and the helper must name the same plans.

    The endpoint counts *agents* — a plan that is executing and
    verifying at the same time drives two — but the *plans* it names
    are the helper's plans.  Both sides read the same roster, so they
    cannot disagree; this case is what keeps that true.
    """
    exec_plan = make_plan(phase="executing", version=3, epoch=1)
    done_plan = make_plan(phase="executing", version=3, epoch=1)
    ver_plan = make_plan(phase="verification_running", version=3, epoch=1)
    failed_plan = make_plan(phase="verification_running", version=3, epoch=1)
    child = _live_child(isolated_data_root)
    _declare_executor(
        isolated_data_root.state_db, exec_plan, role="execution", pid=child.pid,
    )
    _declare_executor(
        isolated_data_root.state_db, done_plan, role="execution", pid=_dead_pid(),
    )
    _declare_executor(
        isolated_data_root.state_db, ver_plan, role="verification", pid=child.pid,
    )
    _declare_executor(
        isolated_data_root.state_db, failed_plan, role="verification", pid=_dead_pid(),
    )
    _register_handle(ver_plan, child)

    live = server._live_plan_ids()
    payload = server.get_active_tasks()

    assert live == {exec_plan, ver_plan}
    assert {detail["plan_id"] for detail in payload["details"]} == live


def test_active_endpoint_reports_the_live_plans(
    isolated_data_root, make_plan
) -> None:
    """The endpoint still says what is running, and still says it twice.

    The endpoint counts *agents*, not plans: an execution and a
    verification are two agents, and the panel that shows the
    parallel-agent count is right to say so.  What changed is where the
    set comes from, not what the endpoint reports.
    """
    exec_plan = make_plan(phase="executing", version=3, epoch=1)
    ver_plan = make_plan(phase="verification_running", version=3, epoch=1)
    child = _live_child(isolated_data_root)
    _declare_executor(
        isolated_data_root.state_db, exec_plan, role="execution", pid=child.pid,
    )
    _declare_executor(
        isolated_data_root.state_db, ver_plan, role="verification", pid=child.pid,
    )
    _register_handle(ver_plan, child)

    payload = server.get_active_tasks()

    assert payload["execution_running"] == 1
    assert payload["verification_running"] == 1
    assert payload["total_active"] == 2
    assert {detail["plan_id"] for detail in payload["details"]} == {
        exec_plan,
        ver_plan,
    }


def test_scheduler_engine_injects_the_live_helper() -> None:
    """The facts reader must be handed the helper.

    Without the callback the reader answers from the database's rows
    alone, and the union this change exists for never happens: a round
    that has gone quiet still vanishes from the active set.  The engine
    is not callable from a unit test — it opens the database and starts
    a worker — so the wiring is pinned structurally.
    """
    tree = ast.parse((_BACKEND_DIR / "server.py").read_text(encoding="utf-8"))
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "PlanFactsReader"
    ]

    assert len(calls) == 1, (
        f"expected exactly one PlanFactsReader construction, found {len(calls)}"
    )

    keyword = next(
        (kw for kw in calls[0].keywords if kw.arg == "live_plan_ids"), None
    )
    assert keyword is not None, (
        "PlanFactsReader is built without live_plan_ids=..., so the reader "
        "answers from the database's rows alone and the live set is never "
        "unioned with them."
    )
    assert isinstance(keyword.value, ast.Name), (
        f"live_plan_ids= must be the helper itself, got {ast.dump(keyword.value)}"
    )
    assert keyword.value.id == "_live_plan_ids"
