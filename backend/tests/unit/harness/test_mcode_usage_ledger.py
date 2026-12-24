"""What an mcode run costs, and where that cost is written down.

Three ledgers, three questions
------------------------------

A MiniMax Code run produces a real token count, and this file pins
where that count ends up:

1. **The plan's own ledger** (``plans/<id>/llm_sessions.jsonl``). The
   dispatch records every call there, and the plan's usage report is
   built from it. The mcode count has to reach it in the shape the
   claude count has always had — four keys, the same four keys — or
   the report cannot read it.

2. **The plan's usage report** (``plans/<id>/usage_report.json``). The
   report answers "what did this plan burn, in which scene, on which
   model", and it answers it by joining the registry's session ids
   against CC Switch's own ledger. An mcode run that is recorded but
   not joined is a run the report cannot see.

3. **The sub-agent ledger** (the ``subagent_metrics.db`` file in the
   home directory's ``.pdt`` folder). The
   claude CLI writes a row there itself, from the PostToolUse hook its
   own settings file installs. The MiniMax CLI has no such hook: it
   never runs it, so a MiniMax sub-agent run used to leave no row at
   all -- and a row that is missing is a run whose cost nobody can
   reconcile. This file pins that the MiniMax path writes the row
   itself, from the run's own usage.

What is NOT here
----------------

* The adapter's own view of the count. The MiniMax CLI never reports
  how many tokens it *created* in the cache, so the adapter says so --
  ``None`` and a partial marker -- and that stays true. This file pins
  that the recorded count and the adapter's view are two different
  things, and that only the recorded one is corrected.

* The claude path's hooks. The claude CLI's PostToolUse hook writes
  its own row, and this file pins that the MiniMax path does not
  write a second one over it.

How the run is produced
-----------------------

A real spawn. The fake CLI is a script placed first on the ``PATH``,
and the dispatch runs it the way it runs any other backend -- no
``Popen`` is mocked, because a mocked spawn proves nothing about the
code path that spends the money.
"""

from __future__ import annotations

import copy
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import pytest

import claude_sandbox
import coding_tool
import plan_usage
import usage_registry
from coding_tool import ClaudeCodingTool
from harness import contract
from harness.claude import ClaudeHarness
from harness.mcode import McodeHarness, parse_stream

pytestmark = pytest.mark.unit


#: The adapters' own ``capabilities`` methods, captured when this file
#: was imported -- before any dispatch had a chance to leave a
#: declaration on an adapter's class.
MCODE_CAPABILITIES = McodeHarness.capabilities
CLAUDE_CAPABILITIES = ClaudeHarness.capabilities


# ---------------------------------------------------------------------------
# The numbers the runs below report
# ---------------------------------------------------------------------------

#: The plan the runs below are recorded against.
PLAN_ID = "mcode-usage-plan"

#: The conversation the MiniMax CLI reports. It is its own shape: the
#: claude CLI names a conversation with a UUID, this one with an
#: ``mvs_`` id.
MCODE_SESSION_ID = "mvs_11111111111111111111111111111111"

#: The conversation the claude CLI reports.
CLAUDE_SESSION_ID = "22222222-2222-2222-2222-222222222222"

#: The model the MiniMax CLI reports.
MCODE_MODEL = "MiniMax-M3.1-Flash"

#: The provider the MiniMax CLI reports.
MCODE_PROVIDER = "minimax"

#: The usage the MiniMax CLI reports. It never reports the tokens it
#: created in the cache, so that field is absent.
MCODE_USAGE: Dict[str, Any] = {
    "inputTokens": 16271,
    "outputTokens": 3,
    "cacheReadTokens": 618,
    "totalTokens": 16274,
}

#: The usage the claude CLI reports: all four counts, and every one of
#: them real.
CLAUDE_USAGE: Dict[str, Any] = {
    "input_tokens": 1200,
    "output_tokens": 300,
    "cache_read_input_tokens": 4000,
    "cache_creation_input_tokens": 64,
}

#: The four keys a canonical usage block has. The claude block and the
#: MiniMax block have the same four, or the plan's report cannot read
#: one of them.
CANONICAL_KEYS = {
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
}


# ---------------------------------------------------------------------------
# The streams the two CLIs speak
# ---------------------------------------------------------------------------


def _mcode_stream(usage: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The stream a finished MiniMax run writes.

    The usage rides in the ``exec.completed`` envelope -- the run's own
    account of what it spent -- and nowhere else.

    Args:
        usage: The usage the CLI reports, or ``None`` for a run that
            reported no usage at all.

    Returns:
        The payloads the fake CLI writes, one JSON line each.
    """
    result: Dict[str, Any] = {
        "status": "succeeded",
        "output": "DONE",
        "sessionId": MCODE_SESSION_ID,
        "model": {"providerId": MCODE_PROVIDER, "modelId": MCODE_MODEL},
    }
    if usage is not None:
        result["usage"] = usage

    return [
        {"type": "session.started", "sessionId": MCODE_SESSION_ID},
        {
            "type": "item.completed",
            "sessionId": MCODE_SESSION_ID,
            "item": {"type": "agent_message", "content": "DONE"},
        },
        {
            "type": "turn.completed",
            "sessionId": MCODE_SESSION_ID,
            "status": "succeeded",
            "model": {"providerId": MCODE_PROVIDER, "modelId": MCODE_MODEL},
        },
        {
            "type": "exec.completed",
            "sessionId": MCODE_SESSION_ID,
            "result": result,
        },
    ]


def _claude_stream(usage: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The stream a finished claude run writes.

    Args:
        usage: The usage the CLI reports.

    Returns:
        The payloads the fake CLI writes, one JSON line each.
    """
    return [
        {
            "type": "system",
            "subtype": "init",
            "session_id": CLAUDE_SESSION_ID,
        },
        {
            "type": "assistant",
            "message": {"content": [{"type": "text", "text": "DONE"}]},
        },
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": "DONE",
            "session_id": CLAUDE_SESSION_ID,
            "usage": usage,
            "total_cost_usd": 0.01,
            "num_turns": 1,
        },
    ]


# ---------------------------------------------------------------------------
# The fake CLI
# ---------------------------------------------------------------------------

#: A CLI that reads the prompt to its end and then writes the payloads
#: it was handed. The payloads travel in the environment, so the
#: command line stays the one the adapter built.
_FAKE_CLI = """#!{interpreter}
import json
import os
import sys

sys.stdin.read()
for payload in json.loads(os.environ["PDT_FAKE_STREAM"]):
    sys.stdout.write(json.dumps(payload) + "\\n")
sys.stdout.flush()
"""


def _install_fake_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    payloads: Sequence[Dict[str, Any]],
) -> None:
    """Put a fake CLI first on the ``PATH``.

    Args:
        tmp_path: The directory the fake CLI is written into.
        monkeypatch: The fixture that undoes the change afterwards.
        name: The name of the binary (``mcode`` / ``claude``).
        payloads: The payloads the fake CLI answers with.
    """
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    script = bindir / name
    script.write_text(
        _FAKE_CLI.format(interpreter=sys.executable), encoding="utf-8"
    )
    script.chmod(0o755)

    monkeypatch.setenv(
        "PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}"
    )
    monkeypatch.setenv("PDT_FAKE_STREAM", json.dumps(list(payloads)))


# ---------------------------------------------------------------------------
# The fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def unsandboxed(monkeypatch):
    """Run without the sandbox.

    A configured profile would wrap the command line in
    ``sandbox-exec``, and the child of these tests is the test suite's
    own interpreter. The sandbox is not what this file is about.
    """
    monkeypatch.setattr(
        claude_sandbox, "resolve_sandbox_profile_file", lambda: None
    )


@pytest.fixture
def inherit_mode(monkeypatch):
    """The mode where the providers come from somewhere else.

    The fleet is not what this file is about, and letting the dispatch
    consult it would make the file slow and flaky.
    """
    monkeypatch.setenv("PDT_PROVIDER_MODE", "inherit")


@pytest.fixture
def plans_dir(tmp_path, monkeypatch):
    """The directory the plan's ledgers are written into."""
    target = tmp_path / "plans"
    monkeypatch.setenv("PDT_PLANS_DIR", str(target))
    return target


@pytest.fixture
def metrics_home(tmp_path, monkeypatch):
    """The home the sub-agent ledger lives under."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return home


@pytest.fixture
def mcode_backend(monkeypatch):
    """The process drives the MiniMax backend."""
    monkeypatch.setattr(coding_tool, "_HARNESS", McodeHarness())


@pytest.fixture
def claude_backend(monkeypatch):
    """The process drives the claude backend."""
    from harness.claude import ClaudeHarness

    monkeypatch.setattr(coding_tool, "_HARNESS", ClaudeHarness())


# ---------------------------------------------------------------------------
# The helpers
# ---------------------------------------------------------------------------


def _tool(tmp_path: Path, **kwargs: Any) -> ClaudeCodingTool:
    """A tool whose working root is a scratch directory."""
    return ClaudeCodingTool(cwd=str(tmp_path), **kwargs)


def _dispatch(tool: ClaudeCodingTool, *, scene: str = "execution") -> tuple:
    """Run one dispatch through the path every call goes through.

    This is the path that records the call: ``_run_interactive_resilient``
    is the one that calls ``_record_llm_call``.

    Args:
        tool: The tool that runs the dispatch.
        scene: The scene the call belongs to.

    Returns:
        The dispatch's answer: the text and the conversation.
    """
    return tool._run_interactive_resilient(
        "p",
        None,
        session_id=None,
        resume=False,
        excluded_providers=None,
        total_timeout=None,
        allowed_tools=None,
        scene=scene,
    )


def _recorded_usage(plan_id: str = PLAN_ID) -> List[Dict[str, Any]]:
    """The usage blocks the plan's ledger recorded."""
    return [
        entry["usage"]
        for entry in usage_registry.read_llm_calls(plan_id)
        if entry.get("usage")
    ]


def _legacy_rows(home: Path) -> List[sqlite3.Row]:
    """The rows the sub-agent ledger holds."""
    db = home / ".pdt" / "subagent_metrics.db"
    if not db.exists():
        return []
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(
            "SELECT * FROM subagent_token_usage ORDER BY id"
        ).fetchall()
    finally:
        conn.close()


def _cc_switch_db(tmp_path: Path, rows: Sequence[Dict[str, Any]]) -> Path:
    """A CC Switch ledger holding the rows a proxy would have written.

    The plan's usage report joins the registry's session ids against
    this ledger, so a report that cannot see the MiniMax run is a
    report that never heard of it.

    Args:
        tmp_path: The directory the database is written into.
        rows: The rows the ledger holds.

    Returns:
        The path of the database.
    """
    db = tmp_path / "cc-switch.db"
    conn = sqlite3.connect(str(db))
    try:
        conn.execute(
            "CREATE TABLE proxy_request_logs ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "session_id TEXT, data_source TEXT, provider_id TEXT, "
            "model TEXT, request_model TEXT, input_tokens INTEGER, "
            "output_tokens INTEGER, cache_read_tokens INTEGER, "
            "cache_creation_tokens INTEGER, total_cost_usd REAL, "
            "created_at INTEGER)"
        )
        conn.executemany(
            "INSERT INTO proxy_request_logs (session_id, data_source, "
            "provider_id, model, request_model, input_tokens, "
            "output_tokens, cache_read_tokens, cache_creation_tokens, "
            "total_cost_usd, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    row["session_id"],
                    row["data_source"],
                    row["provider_id"],
                    row["model"],
                    row["request_model"],
                    row["input_tokens"],
                    row["output_tokens"],
                    row["cache_read_tokens"],
                    row["cache_creation_tokens"],
                    row["total_cost_usd"],
                    row["created_at"],
                )
                for row in rows
            ],
        )
        conn.commit()
    finally:
        conn.close()
    return db


def _mcode_row(**overrides: Any) -> Dict[str, Any]:
    """The CC Switch row a proxy would have written for the run."""
    row: Dict[str, Any] = {
        "session_id": MCODE_SESSION_ID,
        "data_source": "proxy",
        "provider_id": MCODE_PROVIDER,
        "model": MCODE_MODEL,
        "request_model": MCODE_MODEL,
        "input_tokens": 16271,
        "output_tokens": 3,
        "cache_read_tokens": 618,
        "cache_creation_tokens": 0,
        "total_cost_usd": 0.01,
        "created_at": 1767225600,
    }
    row.update(overrides)
    return row


# ---------------------------------------------------------------------------
# 1. The recorded count has the claude shape
# ---------------------------------------------------------------------------


def test_a_missing_cache_creation_is_recorded_as_zero(
    tmp_path, monkeypatch, inherit_mode, unsandboxed, mcode_backend,
    plans_dir,
):
    """The MiniMax CLI never counts the tokens it creates in the cache.

    The recorded count is the bill, and a bill with a hole in it is a
    bill nobody can add up. The count that was never reported is
    recorded as zero -- which is what the run cost, because the CLI
    does not create cache entries it cannot count.

    Args:
        tmp_path: The scratch directory.
        monkeypatch: The fixture that undoes the environment changes.
        inherit_mode: The mode where the providers come from elsewhere.
        unsandboxed: Run without the sandbox.
        mcode_backend: The process drives the MiniMax backend.
        plans_dir: The directory the plan's ledgers are written into.
    """
    _install_fake_cli(tmp_path, monkeypatch, "mcode", _mcode_stream(MCODE_USAGE))
    tool = _tool(tmp_path, model=f"{MCODE_PROVIDER}/{MCODE_MODEL}")

    with usage_registry.plan_usage_context(plan_id=PLAN_ID, task_id="1-1"):
        _dispatch(tool)

    usage = _recorded_usage()[0]
    assert set(usage) == CANONICAL_KEYS
    assert usage["input_tokens"] == 16271
    assert usage["output_tokens"] == 3
    assert usage["cache_read_input_tokens"] == 618
    assert usage["cache_creation_input_tokens"] == 0


def test_a_reported_cache_creation_is_kept(
    tmp_path, monkeypatch, inherit_mode, unsandboxed, mcode_backend,
    plans_dir,
):
    """A count the CLI did report is the count that is recorded.

    The correction is about a count that is *missing*. A count that
    came back is kept exactly as it came back.

    Args:
        tmp_path: The scratch directory.
        monkeypatch: The fixture that undoes the environment changes.
        inherit_mode: The mode where the providers come from elsewhere.
        unsandboxed: Run without the sandbox.
        mcode_backend: The process drives the MiniMax backend.
        plans_dir: The directory the plan's ledgers are written into.
    """
    usage = dict(MCODE_USAGE, cacheCreationTokens=64)
    _install_fake_cli(tmp_path, monkeypatch, "mcode", _mcode_stream(usage))
    tool = _tool(tmp_path, model=f"{MCODE_PROVIDER}/{MCODE_MODEL}")

    with usage_registry.plan_usage_context(plan_id=PLAN_ID, task_id="1-1"):
        _dispatch(tool)

    assert _recorded_usage()[0]["cache_creation_input_tokens"] == 64


def test_the_adapter_still_says_the_count_was_partial():
    """The adapter's own view is not corrected.

    The CLI never reported the cache creation count, and the adapter
    says so -- ``None`` and a partial marker. That is the truth about
    the *telemetry*; the zero is what the run *cost*, and the two are
    two different facts about two different things.

    Correcting the adapter would make the recorded count and the
    telemetry agree by making the telemetry lie.
    """
    events = list(parse_stream(
        json.dumps(payload) for payload in _mcode_stream(MCODE_USAGE)
    ))

    result = events[-1]
    assert result.usage["cache_creation_input_tokens"] is None
    assert result.raw["usage_partial"] is True


def test_the_claude_path_records_its_own_usage(
    tmp_path, monkeypatch, inherit_mode, unsandboxed, claude_backend,
    plans_dir,
):
    """The claude count is recorded the way it always was.

    The correction is about a backend that cannot report a count. A
    backend that reported all four has nothing to correct.

    Args:
        tmp_path: The scratch directory.
        monkeypatch: The fixture that undoes the environment changes.
        inherit_mode: The mode where the providers come from elsewhere.
        unsandboxed: Run without the sandbox.
        claude_backend: The process drives the claude backend.
        plans_dir: The directory the plan's ledgers are written into.
    """
    _install_fake_cli(
        tmp_path, monkeypatch, "claude", _claude_stream(CLAUDE_USAGE)
    )
    tool = _tool(tmp_path, model="claude-sonnet-5")

    with usage_registry.plan_usage_context(plan_id=PLAN_ID, task_id="1-1"):
        _dispatch(tool)

    usage = _recorded_usage()[0]
    assert usage == CLAUDE_USAGE


def test_a_backend_without_an_accounting_view_records_the_usage_itself():
    """A backend that has no correction to make is left alone."""
    from harness.claude import ClaudeHarness

    usage = dict(CLAUDE_USAGE)

    assert contract.accounting_usage(ClaudeHarness(), usage) == usage
    assert contract.accounting_usage(ClaudeHarness(), None) is None


# ---------------------------------------------------------------------------
# 2. The plan's usage report carries the MiniMax entry
# ---------------------------------------------------------------------------


def test_the_plan_report_carries_the_mcode_entry(
    tmp_path, monkeypatch, inherit_mode, unsandboxed, mcode_backend,
    plans_dir,
):
    """The run shows up in the plan's report, in its scene and model.

    The report joins the registry's session ids against CC Switch's own
    ledger, so the MiniMax entry is there when both halves are: the
    dispatch recorded the session, and the proxy recorded the request.

    Args:
        tmp_path: The scratch directory.
        monkeypatch: The fixture that undoes the environment changes.
        inherit_mode: The mode where the providers come from elsewhere.
        unsandboxed: Run without the sandbox.
        mcode_backend: The process drives the MiniMax backend.
        plans_dir: The directory the plan's ledgers are written into.
    """
    _install_fake_cli(tmp_path, monkeypatch, "mcode", _mcode_stream(MCODE_USAGE))
    tool = _tool(tmp_path, model=f"{MCODE_PROVIDER}/{MCODE_MODEL}")

    with usage_registry.plan_usage_context(plan_id=PLAN_ID, task_id="1-1"):
        _dispatch(tool)

    db = _cc_switch_db(tmp_path, [_mcode_row()])
    path = plan_usage.write_usage_report(PLAN_ID, db_path=db)

    assert path == plans_dir / PLAN_ID / "usage_report.json"
    report = json.loads(path.read_text(encoding="utf-8"))

    scenes = {item["key"]: item for item in report["by_scene"]}
    assert "execution" in scenes
    assert scenes["execution"]["requests"] == 1
    assert scenes["execution"]["total_tokens"] == 16271 + 3 + 618

    models = {item["key"]: item for item in report["by_model"]}
    assert MCODE_MODEL in models
    assert models[MCODE_MODEL]["requests"] == 1


def test_the_report_reads_the_recorded_count_with_a_zero_cache_creation(
    tmp_path, monkeypatch, inherit_mode, unsandboxed, mcode_backend,
    plans_dir,
):
    """The backend's own numbers in the report carry the zero.

    The report has two halves: what the proxy says it billed, and what
    the backend says the run cost. The second half is the recorded
    count, and it is the half the correction reaches.

    Args:
        tmp_path: The scratch directory.
        monkeypatch: The fixture that undoes the environment changes.
        inherit_mode: The mode where the providers come from elsewhere.
        unsandboxed: Run without the sandbox.
        mcode_backend: The process drives the MiniMax backend.
        plans_dir: The directory the plan's ledgers are written into.
    """
    _install_fake_cli(tmp_path, monkeypatch, "mcode", _mcode_stream(MCODE_USAGE))
    tool = _tool(tmp_path, model=f"{MCODE_PROVIDER}/{MCODE_MODEL}")

    with usage_registry.plan_usage_context(plan_id=PLAN_ID, task_id="1-1"):
        _dispatch(tool)

    db = _cc_switch_db(tmp_path, [_mcode_row()])
    report = plan_usage.build_usage_report(PLAN_ID, db_path=db)

    tokens = report["pdt_side_account"]["tokens"]
    assert tokens["new_input_tokens"] == 16271
    assert tokens["output_tokens"] == 3
    assert tokens["cache_read_tokens"] == 618
    assert tokens["cache_creation_tokens"] == 0
    assert report["pdt_side_account"]["usage_reported"] == 1


# ---------------------------------------------------------------------------
# 3. The sub-agent ledger
# ---------------------------------------------------------------------------


def test_the_legacy_ledger_row_carries_the_real_usage(
    tmp_path, monkeypatch, inherit_mode, unsandboxed, mcode_backend,
    plans_dir, metrics_home,
):
    """The MiniMax path writes the row the claude hook would have written.

    The claude CLI writes this row from the PostToolUse hook its own
    settings file installs. The MiniMax CLI never runs that hook, so
    the row was simply missing -- and a missing row is a sub-agent run
    whose cost nobody can reconcile against the proxy's ledger.

    The values come from the run's own usage. Nothing is invented and
    nothing is zeroed: a row with zeros in it is a row that says the
    run was free.

    Args:
        tmp_path: The scratch directory.
        monkeypatch: The fixture that undoes the environment changes.
        inherit_mode: The mode where the providers come from elsewhere.
        unsandboxed: Run without the sandbox.
        mcode_backend: The process drives the MiniMax backend.
        plans_dir: The directory the plan's ledgers are written into.
        metrics_home: The home the sub-agent ledger lives under.
    """
    _install_fake_cli(tmp_path, monkeypatch, "mcode", _mcode_stream(MCODE_USAGE))
    tool = _tool(
        tmp_path,
        model=f"{MCODE_PROVIDER}/{MCODE_MODEL}",
        hook_stdin={"task_type": "task", "task_summary": "the summary"},
    )

    with usage_registry.plan_usage_context(plan_id=PLAN_ID, task_id="1-1"):
        _dispatch(tool)

    rows = _legacy_rows(metrics_home)
    assert len(rows) == 1
    row = rows[0]
    assert row["task_type"] == "task"
    assert row["task_summary"] == "the summary"
    assert row["input_tokens"] == 16271
    assert row["output_tokens"] == 3
    assert row["started_at"].endswith("Z")
    assert row["ended_at"].endswith("Z")


def test_a_run_without_usage_fails_explicitly(
    tmp_path, monkeypatch, inherit_mode, unsandboxed, mcode_backend,
    plans_dir, metrics_home,
):
    """A run that reported no usage does not get a row of zeros.

    The row says what a sub-agent cost. A run that reported nothing
    has no number to write, and a row with zeros in it would say the
    run was free -- which is a different claim, and a false one.

    So the run fails, by name, instead of writing the row.

    The refusal names the reason and the capability as well, so the
    failure that left the ledger short cannot be read as a run that was
    simply free.

    Args:
        tmp_path: The scratch directory.
        monkeypatch: The fixture that undoes the environment changes.
        inherit_mode: The mode where the providers come from elsewhere.
        unsandboxed: Run without the sandbox.
        mcode_backend: The process drives the MiniMax backend.
        plans_dir: The directory the plan's ledgers are written into.
        metrics_home: The home the sub-agent ledger lives under.
    """
    _install_fake_cli(tmp_path, monkeypatch, "mcode", _mcode_stream(None))
    tool = _tool(
        tmp_path,
        model=f"{MCODE_PROVIDER}/{MCODE_MODEL}",
        hook_stdin={"task_type": "task", "task_summary": "the summary"},
    )

    with usage_registry.plan_usage_context(plan_id=PLAN_ID, task_id="1-1"):
        with pytest.raises(usage_registry.SubagentUsageError) as excinfo:
            _dispatch(tool)

    assert "usage" in str(excinfo.value)
    assert excinfo.value.reason == "capability_missing", (
        "the refusal does not name its reason: %s" % (str(excinfo.value),)
    )
    assert excinfo.value.capability == "hooks_post_tool_use", (
        "the refusal does not name the capability it is missing: %s"
        % (str(excinfo.value),)
    )
    assert _legacy_rows(metrics_home) == []


def test_the_writer_refuses_a_count_that_is_not_there():
    """The writer says what was missing, by name."""
    with pytest.raises(usage_registry.SubagentUsageError) as excinfo:
        usage_registry.record_subagent_usage_row(
            usage=None,
            task_type="task",
            task_summary="the summary",
            started_at="2026-12-15T00:00:00Z",
            ended_at="2026-12-15T00:00:01Z",
        )

    assert "usage" in str(excinfo.value)


def test_the_claude_path_writes_no_row_of_its_own(
    tmp_path, monkeypatch, inherit_mode, unsandboxed, claude_backend,
    plans_dir, metrics_home,
):
    """The claude path keeps its hook, and gains no second writer.

    The claude CLI's PostToolUse hook writes the row. A second writer
    would write a second row for the same run, and a ledger with two
    rows for one task cannot be reconciled against anything.

    Args:
        tmp_path: The scratch directory.
        monkeypatch: The fixture that undoes the environment changes.
        inherit_mode: The mode where the providers come from elsewhere.
        unsandboxed: Run without the sandbox.
        claude_backend: The process drives the claude backend.
        plans_dir: The directory the plan's ledgers are written into.
        metrics_home: The home the sub-agent ledger lives under.
    """
    _install_fake_cli(
        tmp_path, monkeypatch, "claude", _claude_stream(CLAUDE_USAGE)
    )
    tool = _tool(
        tmp_path,
        model="claude-sonnet-5",
        hook_stdin={"task_type": "task", "task_summary": "the summary"},
    )

    with usage_registry.plan_usage_context(plan_id=PLAN_ID, task_id="1-1"):
        _dispatch(tool)

    assert _legacy_rows(metrics_home) == []


def test_a_dispatch_that_is_not_a_sub_agent_writes_no_row(
    tmp_path, monkeypatch, inherit_mode, unsandboxed, mcode_backend,
    plans_dir, metrics_home,
):
    """The sub-agent ledger is about sub-agents.

    A dispatch that is not one has no task type to write, and a row
    without one is a row the ledger cannot group.

    Args:
        tmp_path: The scratch directory.
        monkeypatch: The fixture that undoes the environment changes.
        inherit_mode: The mode where the providers come from elsewhere.
        unsandboxed: Run without the sandbox.
        mcode_backend: The process drives the MiniMax backend.
        plans_dir: The directory the plan's ledgers are written into.
        metrics_home: The home the sub-agent ledger lives under.
    """
    _install_fake_cli(tmp_path, monkeypatch, "mcode", _mcode_stream(MCODE_USAGE))
    tool = _tool(tmp_path, model=f"{MCODE_PROVIDER}/{MCODE_MODEL}")

    with usage_registry.plan_usage_context(plan_id=PLAN_ID, task_id="1-1"):
        _dispatch(tool)

    assert _legacy_rows(metrics_home) == []


# ---------------------------------------------------------------------------
# 4. Which writer owns the row
# ---------------------------------------------------------------------------
#
# Which writer owns the row is not the dispatch's guess: it is the
# backend's own declaration. The claude CLI runs the PostToolUse hook
# that writes the row itself; the MiniMax CLI runs no such hook, and
# the same fact arrives on the run's own stream instead -- in the
# canonical result event, which carries the usage the row is written
# from.
#
# A backend that declares no channel at all has nowhere to write the
# row, and that is said out loud rather than left as a row nobody can
# reconcile: the refusal names the reason and the capability, and it
# happens before a command line exists, so a run that would cost money
# and leave no row behind is never started.
#
# The declaration itself -- the ``hooks_post_tool_use`` field on the
# contract's capability set -- belongs to ``harness/contract.py``,
# which this task does not declare and therefore cannot write. The
# contract's own answer takes over the moment the field lands.
#
# Until then the answer is the *adapter's* own: each backend declares
# the channel it really has on the capability set it hands out -- the
# same way the MiniMax adapter already declares whether it supports
# sub agents -- and the dispatch reads that declaration and acts on
# it. There is one enumeration of the channels and one place that
# decides which one a backend is on, so a reader that asks the adapter
# what it can do and a dispatch that has to write the row are reading
# the same answer (section 5).


def _declaring(caps: Any, channel: str) -> Any:
    """The capability set with a post-tool-use channel declared on it.

    The contract does not carry the field yet, so the declaration is
    put on a copy of the capability set here -- which is what the
    dispatch reads.

    Args:
        caps: The capability set to copy.
        channel: The channel to declare.

    Returns:
        The copy, carrying the declared channel.
    """
    clone = copy.copy(caps)
    object.__setattr__(clone, "hooks_post_tool_use", channel)
    return clone


def test_a_backend_that_declares_no_channel_refuses_the_dispatch_by_name(
    tmp_path, monkeypatch, inherit_mode, unsandboxed, mcode_backend,
    plans_dir, metrics_home,
):
    """A sub-agent run with nowhere to write the row is refused by name.

    The run would cost real money, and the row that says so would never
    be written. The dispatch refuses before a command line exists -- no
    child is spawned -- and the refusal names the reason and the
    capability that is missing.

    Args:
        tmp_path: The scratch directory.
        monkeypatch: The fixture that undoes the environment changes.
        inherit_mode: The mode where the providers come from elsewhere.
        unsandboxed: Run without the sandbox.
        mcode_backend: The process drives the MiniMax backend.
        plans_dir: The directory the plan's ledgers are written into.
        metrics_home: The home the sub-agent ledger lives under.
    """
    original = McodeHarness.capabilities
    monkeypatch.setattr(
        McodeHarness,
        "capabilities",
        lambda self: _declaring(original(self), "unavailable"),
    )

    def _no_command_line(self, req):
        raise AssertionError(
            "the dispatch built a command line for a run that has no "
            "channel to write its cost down by"
        )

    monkeypatch.setattr(McodeHarness, "build_invocation", _no_command_line)

    _install_fake_cli(tmp_path, monkeypatch, "mcode", _mcode_stream(MCODE_USAGE))
    tool = _tool(
        tmp_path,
        model=f"{MCODE_PROVIDER}/{MCODE_MODEL}",
        hook_stdin={"task_type": "task", "task_summary": "the summary"},
    )

    with usage_registry.plan_usage_context(plan_id=PLAN_ID, task_id="1-1"):
        with pytest.raises(contract.HarnessConfigError) as excinfo:
            _dispatch(tool)

    assert excinfo.value.reason == "capability_missing", (
        "the refusal does not name its reason: %s" % (str(excinfo.value),)
    )
    assert excinfo.value.capability == "hooks_post_tool_use", (
        "the refusal does not name the capability it is missing: %s"
        % (str(excinfo.value),)
    )
    assert _legacy_rows(metrics_home) == [], (
        "a run with no channel left a row in the ledger: %r"
        % ([dict(row) for row in _legacy_rows(metrics_home)],)
    )


def test_a_channel_that_nobody_writes_is_refused_by_name(
    tmp_path, monkeypatch, inherit_mode, unsandboxed, mcode_backend,
    plans_dir, metrics_home,
):
    """A backend that claims the channel but writes no row is refused.

    The row is the only trace of what a sub-agent run cost. A backend
    that says it has the channel and then writes nothing leaves the
    ledger short by one row, so the run fails by name instead of
    finishing quietly.

    Args:
        tmp_path: The scratch directory.
        monkeypatch: The fixture that undoes the environment changes.
        inherit_mode: The mode where the providers come from elsewhere.
        unsandboxed: Run without the sandbox.
        mcode_backend: The process drives the MiniMax backend.
        plans_dir: The directory the plan's ledgers are written into.
        metrics_home: The home the sub-agent ledger lives under.
    """
    monkeypatch.delattr(McodeHarness, "record_subagent_usage")

    _install_fake_cli(tmp_path, monkeypatch, "mcode", _mcode_stream(MCODE_USAGE))
    tool = _tool(
        tmp_path,
        model=f"{MCODE_PROVIDER}/{MCODE_MODEL}",
        hook_stdin={"task_type": "task", "task_summary": "the summary"},
    )

    with usage_registry.plan_usage_context(plan_id=PLAN_ID, task_id="1-1"):
        with pytest.raises(usage_registry.SubagentUsageError) as excinfo:
            _dispatch(tool)

    assert excinfo.value.reason == "capability_missing", (
        "the refusal does not name its reason: %s" % (str(excinfo.value),)
    )
    assert excinfo.value.capability == "hooks_post_tool_use", (
        "the refusal does not name the capability it is missing: %s"
        % (str(excinfo.value),)
    )
    assert _legacy_rows(metrics_home) == [], (
        "a run nobody accounted for left a row in the ledger: %r"
        % ([dict(row) for row in _legacy_rows(metrics_home)],)
    )


# ---------------------------------------------------------------------------
# 5. What the capability set says
# ---------------------------------------------------------------------------
#
# The capability set is where a reader looks to learn what a backend can
# do, and "which channel does its post-tool-use accounting travel on" is
# one of those things.  The dispatch acts on an answer, and the answer
# the capability set advertises has to be the same one: a dispatch that
# writes the row on one channel while the capability set names another
# is a run whose cost is written down nowhere.
#
# The contract does not carry the field yet -- ``harness/contract.py`` is
# not this task's file, and the contract's own task grows the field -- so
# each adapter declares the channel it really has on the capability set
# it hands out, and the dispatch reads that declaration.  The contract's
# own answer takes over the moment the field lands.


def test_the_capability_set_names_the_channel_the_run_is_accounted_on(
    tmp_path, monkeypatch, inherit_mode, unsandboxed, mcode_backend,
    plans_dir, metrics_home,
):
    """The MiniMax backend says which channel its accounting travels on.

    The MiniMax CLI runs no hook of its own: the same accounting
    arrives on the run's own stream, in the canonical result event.
    That is the channel the dispatch writes the row on, so that is the
    channel the capability set has to name.

    Args:
        tmp_path: The scratch directory.
        monkeypatch: The fixture that undoes the environment changes.
        inherit_mode: The mode where the providers come from elsewhere.
        unsandboxed: Run without the sandbox.
        mcode_backend: The process drives the MiniMax backend.
        plans_dir: The directory the plan's ledgers are written into.
        metrics_home: The home the sub-agent ledger lives under.
    """
    # The declaration lands on the adapter's class, so the undo has to
    # be registered before the dispatch puts it there.
    monkeypatch.setattr(McodeHarness, "capabilities", McodeHarness.capabilities)

    _install_fake_cli(tmp_path, monkeypatch, "mcode", _mcode_stream(MCODE_USAGE))
    tool = _tool(
        tmp_path,
        model=f"{MCODE_PROVIDER}/{MCODE_MODEL}",
        hook_stdin={"task_type": "task", "task_summary": "the summary"},
    )

    with usage_registry.plan_usage_context(plan_id=PLAN_ID, task_id="1-1"):
        _dispatch(tool)

    caps = McodeHarness().capabilities()
    assert getattr(caps, "hooks_post_tool_use", None) == "stream_equivalent", (
        "the capability set does not name the channel the MiniMax run "
        "was accounted on: %r"
        % (sorted(name for name in dir(caps) if not name.startswith("_")),)
    )


def test_the_claude_capability_set_names_the_hook_that_writes_its_row(
    tmp_path, monkeypatch, inherit_mode, unsandboxed, claude_backend,
    plans_dir, metrics_home,
):
    """The claude backend says which channel its accounting travels on.

    The claude CLI runs the PostToolUse hook its own settings file
    installs, and that hook is what writes the row -- so the channel is
    the backend's own hook, and not this dispatch.

    Args:
        tmp_path: The scratch directory.
        monkeypatch: The fixture that undoes the environment changes.
        inherit_mode: The mode where the providers come from elsewhere.
        unsandboxed: Run without the sandbox.
        claude_backend: The process drives the claude backend.
        plans_dir: The directory the plan's ledgers are written into.
        metrics_home: The home the sub-agent ledger lives under.
    """
    from harness.claude import ClaudeHarness

    # The declaration lands on the adapter's class, so the undo has to
    # be registered before the dispatch puts it there.
    monkeypatch.setattr(
        ClaudeHarness, "capabilities", ClaudeHarness.capabilities
    )

    _install_fake_cli(
        tmp_path, monkeypatch, "claude", _claude_stream(CLAUDE_USAGE)
    )
    tool = _tool(
        tmp_path,
        model="claude-sonnet-5",
        hook_stdin={"task_type": "task", "task_summary": "the summary"},
    )

    with usage_registry.plan_usage_context(plan_id=PLAN_ID, task_id="1-1"):
        _dispatch(tool)

    caps = ClaudeHarness().capabilities()
    assert getattr(caps, "hooks_post_tool_use", None) == "native", (
        "the capability set does not name the hook the claude run was "
        "accounted on: %r"
        % (sorted(name for name in dir(caps) if not name.startswith("_")),)
    )


def test_the_declared_channel_is_the_one_the_dispatch_acts_on(
    tmp_path, monkeypatch, inherit_mode, unsandboxed, mcode_backend,
    plans_dir, metrics_home,
):
    """A backend that declares a channel is taken at its word.

    The declaration is the answer the dispatch acts on. A backend that
    says the native channel has a hook of its own writes no row here,
    even when the backend behind the declaration is one whose own
    channel is the stream.

    Args:
        tmp_path: The scratch directory.
        monkeypatch: The fixture that undoes the environment changes.
        inherit_mode: The mode where the providers come from elsewhere.
        unsandboxed: Run without the sandbox.
        mcode_backend: The process drives the MiniMax backend.
        plans_dir: The directory the plan's ledgers are written into.
        metrics_home: The home the sub-agent ledger lives under.
    """
    original = McodeHarness.capabilities
    monkeypatch.setattr(
        McodeHarness,
        "capabilities",
        lambda self: _declaring(original(self), "native"),
    )

    _install_fake_cli(tmp_path, monkeypatch, "mcode", _mcode_stream(MCODE_USAGE))
    tool = _tool(
        tmp_path,
        model=f"{MCODE_PROVIDER}/{MCODE_MODEL}",
        hook_stdin={"task_type": "task", "task_summary": "the summary"},
    )

    with usage_registry.plan_usage_context(plan_id=PLAN_ID, task_id="1-1"):
        _dispatch(tool)

    assert _legacy_rows(metrics_home) == [], (
        "the dispatch wrote a row on a channel the backend did not "
        "declare: %r"
        % ([dict(row) for row in _legacy_rows(metrics_home)],)
    )


def test_the_adapter_declares_its_channel_before_anything_runs(monkeypatch):
    """The declaration is the backend's own, not the dispatch's.

    Which channel a backend's post-tool-use accounting travels on is a
    fact about that backend, so it is on the capability set the adapter
    hands out -- readable before a run happens, and without the
    dispatch having had to put it there.

    Args:
        monkeypatch: The fixture that undoes the change afterwards.
    """
    # The adapters' own methods are restored first, so that what is
    # read here is what the adapter declares and not what a dispatch
    # may have left on the class.
    monkeypatch.setattr(McodeHarness, "capabilities", MCODE_CAPABILITIES)
    monkeypatch.setattr(ClaudeHarness, "capabilities", CLAUDE_CAPABILITIES)

    mcode_caps = McodeHarness().capabilities()
    assert getattr(mcode_caps, "hooks_post_tool_use", None) == (
        "stream_equivalent"
    ), (
        "the MiniMax adapter does not declare the channel it really has: %r"
        % (sorted(name for name in dir(mcode_caps) if not name.startswith("_")),)
    )

    claude_caps = ClaudeHarness().capabilities()
    assert getattr(claude_caps, "hooks_post_tool_use", None) == "native", (
        "the claude adapter does not declare the hook that writes its row: %r"
        % (sorted(name for name in dir(claude_caps) if not name.startswith("_")),)
    )


def test_the_dispatch_acts_on_the_channel_the_adapter_declares():
    """One decision: the declaration the adapter makes is the answer.

    The dispatch does not work out the channel from the backend's
    type and it does not keep a second answer of its own: it reads
    what the adapter declared, so the row it writes and the answer a
    reader finds on the capability set cannot drift apart.

    Args:
        None.
    """
    assert coding_tool._post_tool_use_channel(McodeHarness()) == (
        "stream_equivalent"
    )
    assert coding_tool._post_tool_use_channel(ClaudeHarness()) == "native"


def test_a_backend_that_declares_nothing_has_no_channel(monkeypatch):
    """The dispatch asks the adapter, and takes no answer for one.

    There is no table of backends in the dispatch layer: a backend that
    declares no channel has none, whatever its type is. A second rule
    -- one that worked the channel out from the backend's type -- could
    disagree with the declaration, and then the row would be written on
    a channel the capability set does not name.

    "Declares no channel" is spelled out now: the contract asks every
    backend to answer the two hook capabilities, and ``unavailable`` is
    the answer that says there is no such channel. So the stand-in
    declares both of them unavailable, and the dispatch still has to
    read the declaration to know that.

    Args:
        monkeypatch: The fixture that undoes the change afterwards.
    """
    def _bare(self):
        """Every capability, and no channel of any kind.

        The contract asks every backend to answer the two hook
        capabilities, and ``unavailable`` is the answer that says
        there is no such channel -- a true answer, not a failure. So
        this stand-in declares both of them unavailable, and the
        dispatch has to read that declaration rather than work the
        channel out from the backend's type.
        """
        return contract.HarnessCapabilities(
            append_system_prompt=True,
            mcp_injection=True,
            tool_whitelist=True,
            stream_events=True,
            usage=True,
            session_create=True,
            session_resume=True,
            subagents=True,
            hooks_pre_tool_use=contract.HOOK_CHANNEL_UNAVAILABLE,
            hooks_post_tool_use=contract.HOOK_CHANNEL_UNAVAILABLE,
        )

    monkeypatch.setattr(ClaudeHarness, "capabilities", _bare)

    assert coding_tool._post_tool_use_channel(ClaudeHarness()) == "unavailable", (
        "the dispatch worked the channel out on its own instead of "
        "reading the declaration"
    )


def _declaring_backend(channel: str) -> Any:
    """A stand-in backend that declares one post-tool-use channel.

    The stand-in hands out the claude capability set with the channel
    declared on it, so the dispatch reads a declaration rather than
    working the channel out from the backend's type.

    Args:
        channel: The channel to declare.

    Returns:
        The stand-in backend.
    """

    class _Declaring:
        """A backend that declares exactly one channel."""

        def capabilities(self) -> Any:
            """The capability set, with the channel declared on it.

            Returns:
                The capability set.
            """
            return _declaring(ClaudeHarness().capabilities(), channel)

    return _Declaring()


def test_the_dispatch_uses_the_contract_s_channel_set():
    """The dispatch's channel set is the contract's, not a copy of it.

    A copy is a second rule, and a second rule is one that can disagree
    with the first. The dispatch used to carry a three-word vocabulary
    of its own, which did not know the ``plugin`` channel: a
    declaration the contract accepts was refused by the dispatch, and
    the refusal named a channel the backend had never declared.

    Args:
        None.
    """
    assert coding_tool.HOOK_CHANNELS is contract.HOOK_CHANNELS, (
        "the dispatch keeps its own copy of the channel set: %r"
        % (sorted(coding_tool.HOOK_CHANNELS),)
    )


def test_the_dispatch_asks_the_contract_about_the_channel(monkeypatch):
    """The dispatch does not decide on the channel itself.

    The question -- does this run's cost have a channel to be written
    down by -- is asked in one place, the contract's, and the dispatch
    asks it there. A dispatch that kept an answer of its own would be a
    second rule, and the two could disagree about the same
    declaration.

    Args:
        monkeypatch: The fixture that undoes the change afterwards.
    """
    asked: List[Any] = []
    original = contract.assert_post_tool_use_channel

    def _recording(caps: Any, **kwargs: Any) -> None:
        """Record the question, then answer it the contract's way.

        Args:
            caps: The capability set the dispatch asked about.
            **kwargs: The rest of the question.

        Returns:
            Nothing.
        """
        asked.append((caps, kwargs))
        return original(caps, **kwargs)

    monkeypatch.setattr(contract, "assert_post_tool_use_channel", _recording)

    coding_tool._check_post_tool_use_channel(
        _declaring_backend(contract.HOOK_CHANNEL_NATIVE), is_sub_agent=True
    )

    assert len(asked) == 1, (
        "the dispatch asked the contract %d times about one channel: %r"
        % (len(asked), asked,)
    )
    assert asked[0][1].get("backend"), (
        "the dispatch asked the contract without saying which backend it "
        "was asking about: %r" % (asked[0][1],)
    )


def test_the_dispatch_agrees_with_the_contract_on_every_channel():
    """One enumeration, one decision.

    For every channel the contract knows, the dispatch has to answer
    the way the contract does. A declaration the contract accepts is
    not refused by the dispatch, and a refusal names the channel the
    backend declared -- never another one, because a refusal that names
    another channel is a misreport, and a misreport is a run that may be
    degraded in silence.

    Args:
        None.
    """
    for channel in sorted(contract.HOOK_CHANNELS):
        caps = _declaring(ClaudeHarness().capabilities(), channel)

        contract_ok = True
        try:
            contract.assert_hook_channels(caps, backend="mcode")
        except contract.HarnessConfigError:
            contract_ok = False

        message = ""
        dispatch_ok = True
        try:
            coding_tool._check_post_tool_use_channel(
                _declaring_backend(channel), is_sub_agent=True
            )
        except contract.HarnessConfigError as exc:
            dispatch_ok = False
            message = str(exc)

        if not contract_ok:
            assert not dispatch_ok, (
                "the contract refuses hooks_post_tool_use=%r, but the "
                "dispatch accepts it: the two places that are supposed to "
                "be one place answer differently" % (channel,)
            )
            continue

        if dispatch_ok:
            continue

        assert channel in message, (
            "the dispatch refuses hooks_post_tool_use=%r, but the refusal "
            "says %r: the channel the backend declared is not the channel "
            "the refusal names" % (channel, message)
        )
