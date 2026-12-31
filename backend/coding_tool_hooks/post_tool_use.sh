#!/usr/bin/python3
"""PostToolUse hook: record subagent token usage and append a per-subagent
activity log entry so operators can detect stuck subagents by log mtime.

Reads a single JSON object from stdin with fields:
  task_type (str, required), task_summary (str, optional),
  input_tokens (int, required), output_tokens (int, required),
  started_at (str ISO8601, required), ended_at (str ISO8601, required)

Inserts one row into $HOME/.pdt/subagent_metrics.db subagent_token_usage
(SQLite at $HOME chosen so per-plan /tmp jsonl doesn't get cleaned up and
metrics aggregate across plans).

Also appends a JSON line to $PDT_SUBAGENT_LOG_FILE (fallback
/tmp/subagent_activity.log) so external watchdogs can monitor liveness.

Boundary cases (decision-4 acceptance):
  - $HOME/.pdt missing -> created on the fly
  - DB file missing -> schema created here (same schema as
    init_metrics_db.sh), no external initializer is started
  - stdin JSON missing required field -> reject INSERT, log to stderr
  - stdin JSON malformed -> reject INSERT, log to stderr
  - any failure (sqlite3 error, mkdir failure) -> log, exit 0 (do not block)
  - the activity heartbeat is always appended, even when the INSERT was
    rejected

Runs as one process that starts no child processes: the SQLite write goes
through the standard library module, so the hook no longer forks an
interpreter plus the sqlite3 command line tool per tool call.
"""

import datetime
import json
import os
import sqlite3
import sys

LOG_FILE = os.environ.get("PDT_SUBAGENT_LOG_FILE") or "/tmp/subagent_activity.log"
SUBAGENT_UUID = os.environ.get("PDT_SUBAGENT_UUID") or "unknown"
HOME_DIR = os.environ.get("HOME") or os.path.expanduser("~")
DB_PATH = os.path.join(HOME_DIR, ".pdt", "subagent_metrics.db")

REQUIRED_FIELDS = [
    "task_type",
    "input_tokens",
    "output_tokens",
    "started_at",
    "ended_at",
]

# Same schema as backend/coding_tool_hooks/init_metrics_db.sh.
SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS subagent_token_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_type TEXT NOT NULL,
    task_summary TEXT,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    started_at TIMESTAMP NOT NULL,
    ended_at TIMESTAMP NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_task_type ON subagent_token_usage(task_type);
CREATE INDEX IF NOT EXISTS idx_started_at ON subagent_token_usage(started_at);
"""

INSERT_SQL = (
    "INSERT INTO subagent_token_usage "
    "(task_type, task_summary, input_tokens, output_tokens, started_at, ended_at) "
    "VALUES (?, ?, ?, ?, ?, ?)"
)


def utc_timestamp():
    """UTC ISO8601 timestamp truncated to seconds, e.g. 2026-12-31T08:02:57Z."""
    now = datetime.datetime.now(datetime.timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%SZ")


def append_activity_log(row):
    """Append one JSON heartbeat line to the activity log."""
    directory = os.path.dirname(LOG_FILE)
    if directory:
        os.makedirs(directory, exist_ok=True)
    with open(LOG_FILE, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def reject(reason):
    """Report a rejected payload on stderr without inserting anything."""
    sys.stderr.write("[post_tool_use] rejected: %s\n" % reason)


def insert_usage(payload):
    """Validate the payload and insert one usage row. Never raises."""
    try:
        data = json.loads(payload.decode("utf-8"))
    except Exception as exc:
        reject("invalid JSON: %s" % exc)
        return

    if not isinstance(data, dict):
        reject("top-level JSON must be an object, got %s" % type(data).__name__)
        return

    missing = [field for field in REQUIRED_FIELDS if field not in data]
    if missing:
        reject("missing required fields: %s" % missing)
        return

    try:
        task_type = str(data["task_type"])
        task_summary = str(data.get("task_summary", ""))
        input_tokens = int(data["input_tokens"])
        output_tokens = int(data["output_tokens"])
        started_at = str(data["started_at"])
        ended_at = str(data["ended_at"])
    except (TypeError, ValueError) as exc:
        reject("type coercion failed: %s" % exc)
        return

    try:
        os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
        connection = sqlite3.connect(DB_PATH)
        try:
            connection.executescript(SCHEMA_SQL)
            connection.execute(
                INSERT_SQL,
                (
                    task_type,
                    task_summary,
                    input_tokens,
                    output_tokens,
                    started_at,
                    ended_at,
                ),
            )
            connection.commit()
        finally:
            connection.close()
    except Exception:
        # Failure is non-fatal - log it so a transient DB issue never blocks
        # the agent.
        sys.stderr.write(
            "[post_tool_use] WARNING: sqlite3 insert failed for task_type='%s'\n"
            % task_type
        )


def main():
    payload = sys.stdin.buffer.read()
    timestamp = utc_timestamp()

    try:
        insert_usage(payload)
    except Exception:
        pass

    # Append activity-log heartbeat so watchdogs can see this subagent is
    # alive. This runs whether or not the INSERT above was accepted.
    try:
        append_activity_log({
            "ts": timestamp,
            "phase": "POST",
            "subagent_uuid": SUBAGENT_UUID,
        })
    except Exception:
        pass


try:
    main()
except Exception:
    # A hook must never fail the tool call it observes.
    pass

sys.exit(0)
