#!/usr/bin/python3
"""PreToolUse hook: log every tool invocation to a per-subagent activity log
so operators can detect stuck subagents by checking the log mtime.

Also logs ANTHROPIC_BASE_URL from $CLAUDE_SETTINGS_PATH for provider
isolation verification.

Runs as one process that starts no child processes: the old shell version
forked several interpreters plus utility binaries per tool call, which
dominated the hook's wall-clock cost in the subagent sandbox.
"""

import datetime
import json
import os
import sys

LOG_FILE = os.environ.get("PDT_SUBAGENT_LOG_FILE") or "/tmp/subagent_activity.log"
SUBAGENT_UUID = os.environ.get("PDT_SUBAGENT_UUID") or "unknown"
SETTINGS_FILE = os.environ.get("CLAUDE_SETTINGS_PATH") or ""


def utc_timestamp():
    """UTC ISO8601 timestamp truncated to seconds, e.g. 2026-12-31T08:02:57Z."""
    now = datetime.datetime.now(datetime.timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%SZ")


def extract_tool(payload):
    """Return the tool name carried by the SDK payload, or 'unknown'."""
    try:
        data = json.loads(payload.decode("utf-8"))
    except Exception:
        return "unknown"
    if not isinstance(data, dict):
        return "unknown"
    for key in ("tool_name", "tool", "name"):
        value = data.get(key)
        if value:
            return str(value)
    return "unknown"


def append_activity_log(row):
    """Append one JSON heartbeat line to the activity log."""
    directory = os.path.dirname(LOG_FILE)
    if directory:
        os.makedirs(directory, exist_ok=True)
    with open(LOG_FILE, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def provider_base_url():
    """Return env.ANTHROPIC_BASE_URL from the settings file.

    Returns None when there is no settings file to read, otherwise the base
    url string ('unknown' when the key or the file content is unusable).
    """
    if not SETTINGS_FILE or not os.path.isfile(SETTINGS_FILE):
        return None
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as handle:
            data = json.load(handle)
        env = data.get("env") or {}
        return str(env.get("ANTHROPIC_BASE_URL", "unknown"))
    except Exception:
        return "unknown"


def main():
    # Read the SDK's stdin payload once so we can inspect it and forward it
    # unchanged (pre_tool_use hooks may optionally transform the payload).
    payload = sys.stdin.buffer.read()
    timestamp = utc_timestamp()

    # Structured activity heartbeat. This is the primary signal used by
    # stuck-subagent detection: if the mtime of this log is older than N
    # minutes, the subagent is likely hung inside an LLM call.
    try:
        append_activity_log({
            "ts": timestamp,
            "phase": "PRE",
            "subagent_uuid": SUBAGENT_UUID,
            "tool": extract_tool(payload),
            "settings_file": SETTINGS_FILE,
        })
    except Exception:
        pass

    # Legacy provider isolation logging: emit provider base_url to stderr so
    # the backend's execution.log can capture it.
    try:
        base_url = provider_base_url()
        if base_url is None:
            sys.stderr.write(
                "[SUBAGENT_PROVIDER] settings_file=missing timestamp=%s\n" % timestamp
            )
        else:
            sys.stderr.write(
                "[SUBAGENT_PROVIDER] base_url=%s timestamp=%s\n" % (base_url, timestamp)
            )
    except Exception:
        pass

    # Forward the original stdin payload unchanged so the SDK can continue
    # processing the tool call.
    sys.stdout.buffer.write(payload)
    sys.stdout.buffer.flush()


try:
    main()
except Exception:
    # A hook must never fail the tool call it observes.
    pass

sys.exit(0)
