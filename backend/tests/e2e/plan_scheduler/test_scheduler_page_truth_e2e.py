"""The scheduler page's own truth, end to end.

What is real here
-----------------
* the server is a **child process** started through ``backend/server.py``'s
  own ``__main__`` entry — the port backoff, the request guard's own
  self-check and the lifespan all run for real;
* the state is a **real SQLite file** under the case's temporary
  directory, and the plans are **real directories** under the case's
  plans root;
* the executor is a **real child process** — the deterministic executor
  this suite installs through the production seam ``PDT_EXECUTOR_CMD``;
* the page is a **real browser** (Playwright + Chromium).

What is deliberately not here
-----------------------------
The main flow does **not** use ``page.route`` and does **not**
monkeypatch a backend module: every answer the page draws comes from the
server this suite started, over the same HTTP the operator uses.

The skip policy is task 29's: a browser that cannot be driven is a
**failure** in CI (``CI`` or ``PDT_REQUIRE_PLAYWRIGHT=1``) and a **skip**
anywhere else, and the skip says out loud that the case is not evidence.
"""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

from tests.e2e.plan_scheduler.scheduler_truth_world import (
    EXECUTOR_PATH,
    RESIDUAL_PLAN_IDS,
    TASKS_ONLY_PLAN_ID,
    VENV_PYTHON,
    _SchedulerTruthWorld,
)

pytestmark = [pytest.mark.e2e]


#: The phase text the page draws: a Chinese label and the raw phase
#: value, side by side — 「标签（原始相位）」.  The label carries **no
#: Latin letters** (the label is Chinese), and the raw value is the
#: machine's own identifier.
PHASE_TEXT = re.compile(r"^(?P<label>[^A-Za-z（）]+)（(?P<raw>[a-z_]+)）$")

#: The plan that is alive for the whole case: its executor is the test
#: process itself, so the fleet's plan count is never zero and the two
#: endpoints are never compared over an idle machine.
LIVE_PLAN_ID = "pdt-td-exec-live"

#: The plan the batch endpoint starts.
START_ALL_PLAN_ID = "pdt-td-exec-startall"


# ---------------------------------------------------------------------------
# The world
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory):
    """One real world for the whole module: a server, a database, a tree.

    The world is module-scoped on purpose.  Every case reads the same
    server, and a case that booted its own would pay the boot twice for
    a state that has to be the same anyway — the plans are launched
    once, and the cases read what the launch produced.
    """
    root = tmp_path_factory.mktemp("scheduler-truth")
    instance = _SchedulerTruthWorld(root)
    instance.seed_all()
    instance.start()
    try:
        instance.launch_plans()
        yield instance
    finally:
        instance.stop()


# ---------------------------------------------------------------------------
# The cases
# ---------------------------------------------------------------------------


def test_server_boots_from_main_entry(world: _SchedulerTruthWorld) -> None:
    """The server is a real process, started through ``server.py``.

    The process is alive, it said on which port it listens, and the state
    database it was pointed at is a real file on disk.
    """
    assert world.proc is not None, "the world never started a server"
    assert world.proc.poll() is None, "the server process is not alive"

    log = (world.artifacts_dir / "server.log").read_text(
        encoding="utf-8", errors="replace"
    )
    assert "[backend server] Starting uvicorn on" in log, (
        "the server did not announce the port it listens on"
    )
    assert f"127.0.0.1:{world.port}" in log, (
        "the server did not listen on the port the world was told to use"
    )

    assert world.db_path.exists(), "the state database was not created"
    assert world.db_path.stat().st_size > 0, "the state database is empty"

    status, _ = world.get("/health")
    assert status == 200, f"the server did not answer /health: {status}"


def test_deterministic_executor_writes_expected_rows(tmp_path: Path) -> None:
    """The executor writes the task rows the plan directory describes.

    The executor is run directly, over a temporary plan directory, and
    the rows it leaves in the state database are read back.  It is run
    twice over the same directory: the second run has to leave exactly
    the same rows, because a deterministic executor that is not
    deterministic is a different executor.
    """
    plan_id = "pdt-td-executor-direct"
    plans_dir = tmp_path / "plans"
    plan_dir = plans_dir / plan_id
    plan_dir.mkdir(parents=True)
    (plan_dir / "tasks.json").write_text(
        json.dumps(
            {
                "tasks": [
                    {"id": "task-1", "title": "the first task", "status": "pending"},
                    {"id": "task-2", "title": "the second task", "status": "pending"},
                ]
            }
        ),
        encoding="utf-8",
    )
    db_path = tmp_path / "state.db"

    def run() -> List[Dict[str, Any]]:
        result = subprocess.run(
            [str(VENV_PYTHON), "-u", str(EXECUTOR_PATH)],
            env={
                "PATH": "/usr/bin:/bin",
                "PDT_PLAN_ID": plan_id,
                "PDT_PLANS_DIR": str(plans_dir),
                "PDT_STATE_DB_PATH": str(db_path),
            },
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert result.returncode == 0, (
            f"the executor failed (exit {result.returncode}): {result.stderr}"
        )
        return _task_rows(db_path, plan_id)

    rows = run()
    assert rows == [
        {"task_id": "task-1", "status": "pending", "title": "the first task"},
        {"task_id": "task-2", "status": "pending", "title": "the second task"},
    ], f"the executor wrote rows that are not the ones the plan describes: {rows!r}"

    assert run() == rows, "the executor is not deterministic"


def test_start_all_plan_not_in_snapshot_running(world: _SchedulerTruthWorld) -> None:
    """The batch endpoint's plan runs outside the scheduler's own line.

    ``POST /api/system/start_all`` starts the plan the batch record
    names, without the scheduler ever admitting it: the plan holds no
    slot, and the read model does not list it as running.  The executor
    really ran — its task rows are in the database — so the plan was
    started and finished, and it was never one of the scheduler's.
    """
    # The batch endpoint really answered, and it really answered about
    # this plan -- otherwise "the plan is not running" would prove
    # nothing at all.
    answer = world.start_all_response
    assert answer is not None, "the batch endpoint was never called"
    results = {str(row.get("plan_id")): row for row in answer.get("results", [])}
    assert START_ALL_PLAN_ID in results, (
        f"the batch endpoint did not report on the plan: {answer!r}"
    )
    assert results[START_ALL_PLAN_ID].get("ok") is True, (
        f"the batch endpoint could not start the plan: {results[START_ALL_PLAN_ID]!r}"
    )

    state = world.scheduler_state()
    running = {str(row.get("plan_id")) for row in state.get("running", [])}
    assert START_ALL_PLAN_ID not in running, (
        "the plan the batch endpoint started is listed as running: the "
        "scheduler admitted a plan it never claimed"
    )
    assert START_ALL_PLAN_ID not in world.slot_plan_ids(), (
        "the plan the batch endpoint started holds a scheduler slot"
    )

    rows = world.task_rows(START_ALL_PLAN_ID)
    assert [row["task_id"] for row in rows] == ["task-1", "task-2"], (
        f"the executor did not write the plan's task rows: {rows!r}"
    )

    # The negative control: the read model is not empty, and a plan
    # that really is working *is* listed as running.  Without this the
    # assertion above would also hold on a machine where nothing runs
    # and nothing is ever drawn.
    assert LIVE_PLAN_ID in running, (
        "the live plan is not listed as running: the read model is empty, "
        "so 'the batch plan is not in it' proves nothing"
    )


def test_both_endpoints_report_same_plan_count(world: _SchedulerTruthWorld) -> None:
    """The scheduler and the active endpoint count the same plans.

    The two answers are read one after the other from the same server,
    and the number they carry has to be the same number.  The count is
    also checked to be **non-zero**: two endpoints that both say zero
    are not evidence that they agree, they are evidence that nothing was
    running.
    """
    state = world.scheduler_state()
    active = world.active()

    assert state["fleet"]["plan_count"] == active["plan_count"], (
        "the two endpoints counted the plans differently: "
        f"{state['fleet']['plan_count']} against {active['plan_count']}"
    )
    assert active["plan_count"] > 0, (
        "the count is zero: an idle machine makes the two endpoints agree "
        "without proving they read the same thing"
    )
    assert state["capacity"]["used"] == active["plan_count"], (
        "the capacity bar's number is not the number of working plans"
    )


def test_residuals_hidden_and_tasks_only_visible(
    world: _SchedulerTruthWorld,
) -> None:
    """The page draws the plans that are real and hides the leftovers.

    The six residual shapes — plans that left files behind but carry no
    task, no execution and no verification — are not on the scheduler
    page.  The plan that has tasks and has never run is.
    """
    page = world.open_scheduler_page()
    visible = _visible_plan_ids(page)

    for residual in RESIDUAL_PLAN_IDS:
        assert residual not in visible, (
            f"the residual plan {residual!r} is drawn on the scheduler page"
        )
    assert TASKS_ONLY_PLAN_ID in visible, (
        "the plan that has tasks and has never run is not on the page"
    )


def test_phase_text_is_label_with_raw_value(world: _SchedulerTruthWorld) -> None:
    """Every phase on the page is a Chinese label and the raw value.

    The page shows 「标签（原始相位）」 and never a bare English phase:
    the label carries no Latin letters at all, so a raw value that
    escaped into the label is caught here.
    """
    page = world.open_scheduler_page()
    texts = _phase_texts(page)
    assert texts, "the page drew no phase at all"

    for text in texts:
        matched = PHASE_TEXT.fullmatch(text)
        assert matched is not None, (
            f"the phase text is not 「标签（原始相位）」: {text!r}"
        )
        assert not any(ch.isascii() and ch.isalpha() for ch in matched.group("label")), (
            f"the phase label carries an English word: {text!r}"
        )

    live = [card for card in page["cards"] if card["plan_id"] == LIVE_PLAN_ID]
    assert live, f"the live plan {LIVE_PLAN_ID!r} is not drawn on the page"
    assert live[0]["phase_text"] == "执行中（executing）", (
        f"the live plan's phase is drawn as {live[0]['phase_text']!r}"
    )


def test_steps_nav_hidden_on_scheduler_view(world: _SchedulerTruthWorld) -> None:
    """The scheduler view does not show the creation steps.

    The step indicator belongs to the creation views; the scheduler view
    is not one of them, so the indicator is hidden and **none** of its
    steps is on the screen.

    The indicator is measured by what is *visible*, not by what the
    document carries: the steps are built once and kept, and hiding a
    container does not empty it.  So the case asks three things — the
    indicator is not visible, no step of it is visible, and there are
    steps in it after all, so the two answers above are not vacuous.
    """
    page = world.open_scheduler_page()

    assert page["scheduler_view_visible"] is True, (
        "the scheduler view was not opened"
    )
    assert page["steps_nav_visible"] is False, (
        "the creation steps are drawn on the scheduler view"
    )
    assert page["steps_visible_count"] == 0, (
        f"{page['steps_visible_count']} creation steps are on the screen"
    )
    assert page["steps_nav_step_count"] > 0, (
        "the page carries no creation steps at all: the two answers above "
        "say nothing about the scheduler view"
    )


# ---------------------------------------------------------------------------
# The helpers
# ---------------------------------------------------------------------------


def _task_rows(db_path: Path, plan_id: str) -> List[Dict[str, Any]]:
    """The task rows the database holds for one plan."""
    connection = sqlite3.connect(str(db_path))
    try:
        try:
            cursor = connection.execute(
                "SELECT task_id, status, title FROM plan_tasks "
                "WHERE plan_id = ? ORDER BY task_id",
                (plan_id,),
            )
            rows = cursor.fetchall()
        except sqlite3.OperationalError:
            rows = []
    finally:
        connection.close()
    return [
        {"task_id": row[0], "status": row[1], "title": row[2]} for row in rows
    ]


def _visible_plan_ids(page: Dict[str, Any]) -> set:
    """Every plan id the scheduler page draws."""
    ids = {str(card["plan_id"]) for card in page.get("cards", [])}
    ids |= {str(row["plan_id"]) for row in page.get("attention_rows", [])}
    return ids


def _phase_texts(page: Dict[str, Any]) -> List[str]:
    """Every phase text the scheduler page draws."""
    texts = [str(card["phase_text"]) for card in page.get("cards", [])]
    texts += [str(row["phase_text"]) for row in page.get("attention_rows", [])]
    return [text for text in texts if text]
