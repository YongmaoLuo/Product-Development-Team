#!/usr/bin/env python3
"""A deterministic executor for the scheduler page's end-to-end world.

The backend starts a plan's executor as a **real child process**: the
production seam is the ``PDT_EXECUTOR_CMD`` environment variable, and
whatever it names is spawned, waited for and read.  This file is that
child process for the case that reads the scheduler page.

What it does
------------
It reads the plan's own task file and writes the task rows that file
describes into the state database -- one row per task, with the id,
the status and the title the file gives, and nothing else.

What it deliberately does not do
--------------------------------
It does not sleep, it does not reach the network, and it does not draw
a random number.  A run that waits, asks or guesses produces a result
that cannot be compared with the result of the run before it, and this
file exists to be compared: the case runs it twice over the same plan
directory and asks for the same rows both times.

The moment a row carries is the moment the plan's task file was
written -- the file's own mtime -- so even the timestamp is a function
of the plan directory and of nothing else.

The rows are written with the repository's own schema and its own
migrations, so the database the case reads is a database the backend
itself would have written.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

#: The backend's own directory -- the repository root's ``backend``.  The
#: rows are written with the repository's own schema, so the backend goes
#: on the path first.
BACKEND_DIR = Path(__file__).resolve().parents[3]

if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


def _plans_dir() -> Path:
    """The plans root the backend is serving."""
    raw = (os.environ.get("PDT_PLANS_DIR") or "").strip()
    if raw:
        return Path(raw).expanduser()
    from config_paths import resolve_plans_dir

    return resolve_plans_dir()


def _state_db_path() -> Path:
    """The state database the backend is writing to."""
    raw = (os.environ.get("PDT_STATE_DB_PATH") or "").strip()
    if raw:
        return Path(raw).expanduser()
    from config_paths import resolve_state_db_path

    return resolve_state_db_path()


def _load_tasks(tasks_file: Path) -> List[Dict[str, Any]]:
    """The tasks the plan's own file describes.

    A file that is absent, unreadable or not JSON describes no tasks:
    the executor writes nothing and says so.  The file's shape is the
    one the backend itself writes -- ``{"tasks": [...]}`` -- and a bare
    list is read as the same thing, because a plan written by an older
    version of the backend carried the list on its own.
    """
    try:
        payload = json.loads(tasks_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return []
    if isinstance(payload, dict):
        tasks = payload.get("tasks")
    else:
        tasks = payload
    if not isinstance(tasks, list):
        return []
    return [task for task in tasks if isinstance(task, dict)]


def _task_id(task: Dict[str, Any], index: int) -> str:
    """The id one task carries.

    The file's own id wins; a task without one is named by its place in
    the file, which is the same name the backend gives it.
    """
    for key in ("id", "task_id"):
        raw = task.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return f"task-{index}"


def _stamp(tasks_file: Path) -> str:
    """The moment the row was written: the task file's own mtime.

    The file's mtime is the one moment in this whole file that is a
    function of the plan directory alone, which is what makes two runs
    over the same directory leave the same rows behind.
    """
    try:
        mtime = tasks_file.stat().st_mtime
    except OSError:
        mtime = 0.0
    return datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()


def _write_rows(db_path: Path, plan_id: str, rows: List[Dict[str, Any]]) -> None:
    """Write the task rows, with the repository's own schema."""
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate

    connection = open_db(db_path)
    try:
        migrate(connection)
        for row in rows:
            connection.execute(
                "INSERT OR REPLACE INTO plan_tasks "
                "(plan_id, task_id, status, title, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    plan_id,
                    row["task_id"],
                    row["status"],
                    row["title"],
                    row["updated_at"],
                ),
            )
    finally:
        connection.close()


def main() -> int:
    """Write the plan's task rows, and say what was written."""
    plan_id = (os.environ.get("PDT_PLAN_ID") or "").strip()
    if not plan_id:
        print("[deterministic_executor] PDT_PLAN_ID is not set; nothing to do")
        return 0

    plans_dir = _plans_dir()
    plan_dir = plans_dir / plan_id
    tasks_file = plan_dir / "tasks.json"
    tasks = _load_tasks(tasks_file)

    stamp = _stamp(tasks_file)
    rows: List[Dict[str, Any]] = []
    for index, task in enumerate(tasks, start=1):
        task_id = _task_id(task, index)
        status = task.get("status")
        title = task.get("title")
        rows.append(
            {
                "task_id": task_id,
                "status": str(status).strip() if isinstance(status, str) and status.strip() else "pending",
                "title": str(title).strip() if isinstance(title, str) and title.strip() else task_id,
                "updated_at": stamp,
            }
        )

    if rows:
        _write_rows(_state_db_path(), plan_id, rows)

    print(
        "[deterministic_executor] plan={0} rows={1}".format(plan_id, len(rows))
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
