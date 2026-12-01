"""The task boundary produces facts; the scheduling does not move.

Three properties, one test each:

``test_task_boundary_writes_fact``
    A task that finishes leaves a **fact** in the plan's fact file, and
    that fact is what writes the task's row: one ``plan_tasks`` row, one
    audit row, no phase move.

``test_build_layers_output_unchanged``
    The scheduler's output is layer for layer what it was before the
    boundary changed.  The baseline below is written out, not recomputed
    from the function under test — a baseline that is recomputed cannot
    tell a change from a change in the expectation.

``test_sibling_tasks_do_not_conflict``
    Two siblings in one micro layer that finish at the same moment
    **both** succeed.  The task-level expectation does not compare the
    plan's version, so neither of them refuses the other.

The tests run against a real SQLite file and a real fact file: what is
under test is the behaviour of a transaction and of a file, not the
behaviour of a mock.  The only double here is the subagent, which the
pre-flight gate short-circuits before it is ever reached.
"""

from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import MagicMock

from agent import AutonomousAgent, _build_layers
from executor_facts import read_facts
from task import SubTask, UNKNOWN_MODIFICATIONS_SENTINEL


# ---------------------------------------------------------------------------
# Reading the state the tests assert on
# ---------------------------------------------------------------------------


def _rows(state_db: Path, sql: str, params: tuple = ()) -> List[Dict[str, Any]]:
    """The rows *sql* selects, as dicts.

    A plain ``sqlite3`` connection on purpose: the assertions are about
    what landed in the database, and a reader that goes through the same
    writer would be able to agree with it about a row that is not there.
    """
    conn = sqlite3.connect(str(state_db))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _task_row(state_db: Path, plan_id: str, task_id: str) -> Dict[str, Any]:
    """The plan's row for one task."""
    rows = _rows(
        state_db,
        "SELECT * FROM plan_tasks WHERE plan_id = ? AND task_id = ?",
        (plan_id, task_id),
    )
    assert rows, f"the plan has no row for task {task_id!r}"
    return rows[0]


def _routing_row(state_db: Path, plan_id: str) -> Dict[str, Any]:
    """The plan's routing row."""
    rows = _rows(
        state_db,
        "SELECT * FROM plan_routing WHERE plan_id = ?",
        (plan_id,),
    )
    assert rows, f"the plan has no routing row for {plan_id!r}"
    return rows[0]


def _audit_rows(state_db: Path, plan_id: str) -> List[Dict[str, Any]]:
    """The plan's audit trail."""
    return _rows(
        state_db,
        "SELECT * FROM state_audit WHERE plan_id = ? ORDER BY rowid",
        (plan_id,),
    )


# ---------------------------------------------------------------------------
# The agent and the task
# ---------------------------------------------------------------------------


def _make_agent(project_dir: Path, plan_dir: Path) -> AutonomousAgent:
    """An agent bound to one plan, and to nothing else.

    The boundary needs the plan it is working on and the plan's
    directory (where the fact file lives).  Everything else is left out
    on purpose: the boundary is reached before the subagent is, so a
    test that wants to reach it should not have to build a provider
    stack to get there.
    """
    agent = AutonomousAgent.__new__(AutonomousAgent)
    agent.project_dir = project_dir
    agent.logger = None
    agent.plan_id = plan_dir.name
    agent.config = MagicMock()
    agent.coding_tool = MagicMock()
    # The subagent must never be reached: if it is, the test says so
    # loudly instead of quietly exercising a different path.
    agent.coding_tool.query = MagicMock(
        side_effect=AssertionError("the subagent was reached")
    )
    agent.retry_manager = MagicMock()
    agent.executor = MagicMock()
    agent.executor.had_previous_timeout = MagicMock(return_value=False)
    task_manager = MagicMock()
    task_manager.tasks_file = str(plan_dir / "tasks.json")
    agent.task_manager = task_manager
    return agent


def _make_task(task_id: str, project_dir: Path, files: List[str]) -> SubTask:
    """A task the pre-flight gate short-circuits.

    The pre-flight runs the task's ``test_command`` in the project
    directory; a command that exits 0 means the work is already done,
    so the executor records the task as completed without a subagent.
    That is the seam a boundary test wants: no model, no provider, no
    network — and the task boundary is still the thing that runs.
    """
    return SubTask(
        id=task_id,
        title=f"implement {task_id}",
        description="a small, self-contained change",
        test_command="true",
        project_dir=str(project_dir),
        files_to_modify=list(files),
    )


# ---------------------------------------------------------------------------
# The three properties
# ---------------------------------------------------------------------------


def test_task_boundary_writes_fact(isolated_data_root, make_plan, tmp_path):
    """A finished task leaves a fact, and the fact writes the row.

    The boundary says what happened (one fact line) and the authority
    turns that claim into state (one ``plan_tasks`` row, one audit
    row).  The phase does not move: a task boundary is not a workflow
    transition.
    """
    plan_id = make_plan(phase="executing", version=0, epoch=7, tasks=["1-1"])
    plan_dir = isolated_data_root.plan_dir(plan_id)
    project_dir = tmp_path / "project"
    project_dir.mkdir()

    agent = _make_agent(project_dir, plan_dir)
    task = _make_task("1-1", project_dir, ["src/one.py"])

    assert agent._execute_task_with_retry(task) is True

    # 1. The fact: what the boundary said.
    facts = list(read_facts(plan_dir))
    assert len(facts) == 1, f"the boundary said {facts!r}"
    fact = facts[0]
    assert fact["kind"] == "task_completed"
    assert fact["task_id"] == "1-1"
    assert fact["epoch"] == 7, "the fact belongs to the plan's generation"
    assert fact["seq"] == 1, "the first fact of a plan is fact number one"

    # 2. The row the fact asked for.
    row = _task_row(isolated_data_root.state_db, plan_id, "1-1")
    assert row["status"] == "completed"

    # 3. The write went through the authority: it is audited, and the
    #    audit row says what was written and what was checked.
    audits = _audit_rows(isolated_data_root.state_db, plan_id)
    assert len(audits) == 1, f"the boundary left {len(audits)} audit rows"
    audit = audits[0]
    assert audit["outcome"] == "applied"
    assert audit["reason_code"] is None
    detail = json.loads(audit["detail"])
    assert detail["tables"] == ["plan_tasks"]
    expect = json.loads(audit["expect"])
    assert expect["version"] is None, (
        "a task-level write must not compare the plan's version: two "
        "siblings that finish at the same moment would refuse each other"
    )

    # 4. The phase did not move, and the write went through the door.
    routing = _routing_row(isolated_data_root.state_db, plan_id)
    assert routing["current_phase"] == "executing"
    assert routing["version"] == 1, "the authority bumps the version once"


def test_build_layers_output_unchanged():
    """The scheduler's output is layer for layer what it was.

    The baseline is written out.  A test that recomputed the expectation
    from the function under test would pass whatever the function did.
    """
    sentinel = list(UNKNOWN_MODIFICATIONS_SENTINEL)

    def _task(task_id, depends_on=(), files=()):
        return SubTask(
            id=task_id,
            title=f"task {task_id}",
            description="a small change",
            test_command="true",
            depends_on=list(depends_on),
            files_to_modify=list(files),
        )

    tasks = [
        _task("1", [], ["src/a.py"]),
        _task("1-1", ["1"], ["src/b.py"]),
        _task("1-2", ["1"], ["src/c.py"]),
        _task("2", ["1-1"], ["src/b.py"]),
        _task("2-1", ["2"], sentinel),
        _task("2-2", ["2"], sentinel),
    ]

    baseline = [
        [["1"]],
        [["1-1", "1-2"]],
        [["2"]],
        [["2-1", "2-2"]],
    ]
    observed = [
        [[task.id for task in micro] for micro in outer]
        for outer in _build_layers(tasks)
    ]

    assert observed == baseline, (
        "the scheduler's output changed: the task boundary must not "
        "move the scheduling"
    )

    # The sentinel means "the files are not known yet", not "this task
    # touches every file" — so two sentinel tasks do not conflict with
    # each other and run in the same micro layer.
    sentinels = [_task("2-1", [], sentinel), _task("2-2", [], sentinel)]
    assert [
        [[task.id for task in micro] for micro in outer]
        for outer in _build_layers(sentinels)
    ] == [[["2-1", "2-2"]]]

    # ... while two tasks that name the same file do conflict, and are
    # serialised into separate micro layers.
    conflicting = [_task("a", [], ["src/x.py"]), _task("b", [], ["src/x.py"])]
    assert [
        [[task.id for task in micro] for micro in outer]
        for outer in _build_layers(conflicting)
    ] == [[["a"], ["b"]]]


def test_sibling_tasks_do_not_conflict(isolated_data_root, make_plan, tmp_path):
    """Two siblings that finish at the same moment both succeed.

    They are siblings in one micro layer, so the scheduler says they may
    run at the same time.  The write path must not say otherwise: the
    task-level expectation compares the fact's sequence number, not the
    plan's version, so neither completion refuses the other.
    """
    plan_id = make_plan(phase="executing", version=0, epoch=7, tasks=["1-1", "1-2"])
    plan_dir = isolated_data_root.plan_dir(plan_id)
    project_dir = tmp_path / "project"
    project_dir.mkdir()

    agent = _make_agent(project_dir, plan_dir)
    tasks = [
        _make_task("1-1", project_dir, ["src/one.py"]),
        _make_task("1-2", project_dir, ["src/two.py"]),
    ]

    # The scheduler really does put them in one micro layer.
    assert [
        [[task.id for task in micro] for micro in outer]
        for outer in _build_layers(tasks)
    ] == [[["1-1", "1-2"]]]

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(agent._execute_task_with_retry, tasks))

    assert results == [True, True], "a sibling's completion refused the other"

    for task in tasks:
        row = _task_row(isolated_data_root.state_db, plan_id, task.id)
        assert row["status"] == "completed", f"task {task.id} was not recorded"

    audits = _audit_rows(isolated_data_root.state_db, plan_id)
    assert not [
        row for row in audits if row["reason_code"] == "VERSION_CONFLICT"
    ], "the task-level write compared the plan's version"
    assert [row["outcome"] for row in audits] == ["applied", "applied"]

    # The version moves once per write — so the second sibling applied
    # against a version the first one had already bumped, and was not
    # refused for it.  That is the whole difference between a task-level
    # expectation (no version) and a workflow one (version compared).
    routing = _routing_row(isolated_data_root.state_db, plan_id)
    assert routing["version"] == 2, "each task-level write bumps the version once"

    # Both facts are there, and they are numbered in the order they were
    # applied — a fact whose number is behind the plan's would be taken
    # for a replay and its row would never be written.
    facts = list(read_facts(plan_dir))
    assert sorted(fact["task_id"] for fact in facts) == ["1-1", "1-2"]
    assert [fact["seq"] for fact in facts] == [1, 2]
