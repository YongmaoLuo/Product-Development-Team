"""The advisor and the effort: what the command line says, and what the run costs.

What is pinned here
-------------------

Two knobs the MiniMax Code backend can take that the claude backend
does not have, and one bill that has to add up:

1. **The command line.** A request that names an advisor and an effort
   gets ``--advisor`` and ``--effort`` on the command line, in the
   order the CLI reads them. A request that names neither gets neither
   flag: a flag with nothing behind it is a different command line, not
   a shorter one.

2. **The default and the off switch.** A run that names no advisor
   consults the default one, and a run that says ``off`` consults
   none. The advisor that was consulted has to be named on the command
   line, so the default is a decision the dispatch makes -- visible in
   the command line -- rather than something the CLI picks silently.

3. **The refusal.** An advisor or an effort nobody knows is refused
   *before* a process is spawned. A run that starts under a setting the
   caller did not ask for is a run whose bill cannot be explained.

4. **The bill.** The advisor's tokens are the run's tokens: they join
   the canonical usage block, and that block is what the plan's usage
   ledger records. A consultation the ledger cannot see is a
   consultation nobody pays for.

Why the usage block has four fields and not five
------------------------------------------------

The canonical usage block is exactly four fields, and a test elsewhere
pins that. The advisor's tokens therefore join the two counts that are
already there -- the input tokens and the output tokens -- rather than
arriving as a fifth field. A fifth field would be a number the plan's
usage report does not read, which is the same as a number nobody
counts.

Why the effort is read from the routing configuration
------------------------------------------------------

The claude side already has a vocabulary for "how hard should this
scene think": the routing configuration maps a scene onto a tier, and a
tier pins a reasoning effort. The MiniMax backend answers the same
question with the same table and the same vocabulary, so a pin means
the same thing on both sides. This file pins that they are the same
vocabulary -- two tables that drift apart would make a pin mean one
thing on one backend and nothing at all on the other.

What is NOT here
----------------

The advisor's own behaviour: which model it consults, what it is
asked, whether its answer is any good. That is the CLI's business.
What is here is the seam: what the dispatch asks for, what the command
line says, and what the ledger is charged.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

import coding_tool
import provider_routing
import usage_registry
from coding_tool import ClaudeCodingTool
from harness.contract import (
    EFFORT_LEVELS,
    HarnessConfigError,
    HarnessOutcome,
    HarnessResult,
    OUTCOME_OK,
    TaskInvocation,
)
from harness.mcode import (
    DEFAULT_ADVISOR,
    McodeHarness,
    parse_stream,
    resolve_advisor,
)
from harness.runner import Runner

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# The request
# ---------------------------------------------------------------------------


def _request(**overrides: Any) -> TaskInvocation:
    """A request for the MiniMax backend, with the fields a test changes."""
    fields: Dict[str, Any] = {
        "prompt": "p",
        "model": "minimax/MiniMax-M3.1-Flash",
    }
    fields.update(overrides)
    return TaskInvocation(**fields)


# ---------------------------------------------------------------------------
# The stream the MiniMax Code CLI speaks
# ---------------------------------------------------------------------------

#: The main model's own count for the run below.
_MAIN_USAGE: Dict[str, Any] = {
    "inputTokens": 1000,
    "outputTokens": 200,
    "cacheReadTokens": 50,
}

#: What the advisor spent on the one call it made.
_ADVISOR_CALL: Dict[str, Any] = {
    "outcome": "ok",
    "providerId": "minimax",
    "modelId": "MiniMax-M4",
    "inputTokens": 120,
    "outputTokens": 40,
    "durationMs": 900,
    "omittedMessages": 0,
}

#: A run that consulted its advisor once: the advisor's tool call, the
#: turn it belongs to, and the summary the finished run carries.
#:
#: The summary is what the CLI writes about the advisor as a whole; the
#: tool call is what it writes about one consultation. Both are in the
#: stream because a stream that carries only one of them is a stream
#: this adapter still has to answer for.
_ADVISOR_STREAM: Tuple[str, ...] = (
    json.dumps({"type": "exec.started"}),
    json.dumps({"type": "session.started", "sessionId": "mvs_advisor"}),
    json.dumps({"type": "turn.started"}),
    json.dumps({
        "type": "item.completed",
        "sessionId": "mvs_advisor",
        "item": {
            "id": "call-advisor-1",
            "type": "tool_call",
            "toolCall": {
                "id": "call-advisor-1",
                "name": "advisor",
                "advisor": _ADVISOR_CALL,
            },
        },
    }),
    json.dumps({
        "type": "item.completed",
        "sessionId": "mvs_advisor",
        "item": {"type": "agent_message", "content": "DONE"},
    }),
    json.dumps({
        "type": "turn.completed",
        "sessionId": "mvs_advisor",
        "status": "succeeded",
        "model": {"providerId": "minimax", "modelId": "MiniMax-M3.1-Flash"},
        "usage": _MAIN_USAGE,
    }),
    json.dumps({
        "type": "exec.completed",
        "sessionId": "mvs_advisor",
        "result": {
            "status": "succeeded",
            "output": "DONE",
            "sessionId": "mvs_advisor",
            "model": {"providerId": "minimax", "modelId": "MiniMax-M3.1-Flash"},
            "usage": _MAIN_USAGE,
            "advisor": {
                "stepCount": 1,
                "toolCallCount": 1,
                "calls": [
                    {
                        "toolCallId": "call-advisor-1",
                        "stepNumber": 1,
                        "toolCallNumber": 1,
                        **_ADVISOR_CALL,
                    }
                ],
            },
        },
    }),
)


def _result_payload(events: List[Any]) -> Dict[str, Any]:
    """The canonical payload of the stream's result event.

    Args:
        events: The events one run produced.

    Returns:
        The result event's payload.

    Raises:
        AssertionError: The stream carried no result event.
    """
    for event in events:
        if event.type == "result":
            return event.raw
    raise AssertionError("the stream carried no result event")


# ---------------------------------------------------------------------------
# The dispatch
# ---------------------------------------------------------------------------


def _tool(monkeypatch, cwd: Any, **kwargs: Any) -> ClaudeCodingTool:
    """A tool whose provider fleet is out of the way.

    The fleet is not what this file is about, and letting the dispatch
    consult it would make the file slow and flaky. The tool is put in
    the mode where the fleet is not consulted -- the mode an operator
    picks when the providers come from somewhere else -- so the command
    line the dispatch builds is the only thing left to observe. The two
    hooks below are cut as well, so a dispatch that ignored the mode
    still cannot reach the network or a real provider row.

    Nothing here touches the advisor or the effort: both are decided
    above the provider walk, so the walk's answer cannot change them.

    Args:
        monkeypatch: The fixture that undoes the cuts afterwards.
        cwd: The working root the tool dispatches in. The tool cannot
            be born without one, so the caller names it.
        kwargs: The tool's own constructor arguments.

    Returns:
        The tool.
    """
    monkeypatch.setenv("PDT_PROVIDER_MODE", "inherit")
    monkeypatch.setattr(
        ClaudeCodingTool,
        "_load_provider_from_db",
        staticmethod(lambda *a, **k: {}),
    )
    monkeypatch.setattr(
        ClaudeCodingTool,
        "_check_provider_availability",
        staticmethod(lambda *a, **k: (False, {})),
    )
    return ClaudeCodingTool(cwd=cwd, **kwargs)


def _recorded_runner(
    monkeypatch, events: Optional[List[Any]] = None
) -> List[Dict[str, Any]]:
    """Replace the runner with a recorder that answers like the CLI.

    Args:
        monkeypatch: The fixture that puts the real runner back.
        events: The events the stub answers with. The advisor stream is
            the default: it is a finished run that carried a
            consultation.

    Returns:
        The list the recorded calls land in.
    """
    calls: List[Dict[str, Any]] = []
    answered = list(events) if events is not None else list(
        parse_stream(_ADVISOR_STREAM)
    )

    def _run(self, harness, invocation, stdin_text=None, **kwargs):
        calls.append({
            "harness": harness,
            "invocation": invocation,
            "stdin": stdin_text,
        })
        return HarnessResult(
            exit_code=0,
            events=tuple(answered),
            final_text="DONE",
            session_id="mvs_advisor",
            sandbox_state="unsandboxed",
            harness="mcode",
            outcome=HarnessOutcome(kind=OUTCOME_OK),
        )

    monkeypatch.setattr(Runner, "run", _run)
    return calls


def _routing_config(tmp_path: Path, body: str) -> Path:
    """A routing configuration on disk, pointed at by the environment.

    Args:
        tmp_path: The directory the file is written into.
        body: The yaml the file holds.

    Returns:
        The path of the file.
    """
    path = tmp_path / "provider_routing.yaml"
    path.write_text(body, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# 1. The command line
# ---------------------------------------------------------------------------


def test_the_advisor_and_the_effort_reach_the_command_line():
    """Both knobs are on the command line, where the CLI reads them."""
    invocation = McodeHarness().build_invocation(
        _request(advisor="minimax/MiniMax-M4", effort="high")
    )

    assert invocation.argv == (
        "mcode",
        "exec",
        "--output-format",
        "stream-json",
        "--permission",
        "full",
        "--prompt-mode",
        "coding",
        "--input",
        "-",
        "--model",
        "minimax/MiniMax-M3.1-Flash",
        "--effort",
        "high",
        "--advisor",
        "minimax/MiniMax-M4",
    )


def test_a_request_that_names_neither_carries_neither_flag():
    """The adapter does not pick a value the caller did not name.

    The default advisor is the *dispatch's* decision -- it is named on
    the command line, so it is on the record. An adapter that invented
    one would make the default invisible.
    """
    invocation = McodeHarness().build_invocation(_request())

    assert "--advisor" not in invocation.argv
    assert "--effort" not in invocation.argv


# ---------------------------------------------------------------------------
# 2. The default and the off switch
# ---------------------------------------------------------------------------


def test_the_default_advisor_is_the_minimax_one():
    """A run that names no advisor consults the default one."""
    assert DEFAULT_ADVISOR == "minimax/MiniMax-M4"
    assert resolve_advisor(None) == DEFAULT_ADVISOR


def test_the_advisor_can_be_switched_off():
    """``off`` is a value, not a missing one: it reaches the command line."""
    assert resolve_advisor("off") == "off"

    invocation = McodeHarness().build_invocation(_request(advisor="off"))

    argv = list(invocation.argv)
    assert "--advisor" in argv
    assert argv[argv.index("--advisor") + 1] == "off"


def test_the_dispatch_asks_for_the_default_advisor(monkeypatch, tmp_path):
    """The dispatch names the advisor, so the default is on the record."""
    calls = _recorded_runner(monkeypatch)
    tool = _tool(
        monkeypatch, cwd=str(tmp_path), model="minimax/MiniMax-M3.1-Flash"
    )

    tool._run_claude_interactive("p", harness=McodeHarness())

    argv = list(calls[0]["invocation"].argv)
    assert argv[argv.index("--advisor") + 1] == DEFAULT_ADVISOR


def test_the_dispatch_can_switch_the_advisor_off(monkeypatch, tmp_path):
    """An operator who wants no advisor says so, and gets no advisor."""
    calls = _recorded_runner(monkeypatch)
    tool = _tool(
        monkeypatch,
        cwd=str(tmp_path),
        model="minimax/MiniMax-M3.1-Flash",
        advisor="off",
    )

    tool._run_claude_interactive("p", harness=McodeHarness())

    argv = list(calls[0]["invocation"].argv)
    assert argv[argv.index("--advisor") + 1] == "off"


# ---------------------------------------------------------------------------
# 3. The refusal, before the spawn
# ---------------------------------------------------------------------------


def test_an_advisor_nobody_knows_is_refused_before_the_spawn():
    """An advisor that names no provider and model is not an advisor."""
    with pytest.raises(HarnessConfigError) as excinfo:
        McodeHarness().build_invocation(_request(advisor="gpt-4"))

    assert "provider/model" in str(excinfo.value)


def test_an_effort_nobody_knows_is_refused_before_the_spawn():
    """An effort outside the vocabulary is refused by name."""
    with pytest.raises(HarnessConfigError) as excinfo:
        McodeHarness().build_invocation(_request(effort="turbo"))

    assert "turbo" in str(excinfo.value)


def test_an_unknown_advisor_never_reaches_a_command_line(monkeypatch, tmp_path):
    """A refused advisor stops the dispatch: no process, no command line."""
    calls = _recorded_runner(monkeypatch)
    tool = _tool(
        monkeypatch,
        cwd=str(tmp_path),
        model="minimax/MiniMax-M3.1-Flash",
        advisor="gpt-4",
    )

    with pytest.raises(HarnessConfigError):
        tool._run_claude_interactive("p", harness=McodeHarness())

    assert calls == [], "a refused request still reached the runner"


# ---------------------------------------------------------------------------
# 4. The effort, read from the routing configuration
# ---------------------------------------------------------------------------

_ROUTING_WITH_EFFORT = (
    "default_tier: medium\n"
    "tiers:\n"
    "  medium:\n"
    "    - pattern: '^minimax'\n"
    "      effort: 'medium'\n"
    "  high:\n"
    "    - pattern: '^minimax'\n"
    "      effort: 'high'\n"
    "scenes:\n"
    "  execution: high\n"
)


def test_the_dispatch_pins_the_effort_the_scene_asks_for(
    monkeypatch, tmp_path
):
    """The effort comes from the routing table the claude side reads."""
    routing = _routing_config(tmp_path, _ROUTING_WITH_EFFORT)
    monkeypatch.setenv("PDT_PROVIDER_ROUTING_FILE", str(routing))

    calls = _recorded_runner(monkeypatch)
    tool = _tool(
        monkeypatch, cwd=str(tmp_path), model="minimax/MiniMax-M3.1-Flash"
    )

    tool._run_claude_interactive(
        "p", harness=McodeHarness(), scene="execution"
    )

    argv = list(calls[0]["invocation"].argv)
    assert argv[argv.index("--effort") + 1] == "high"


def test_the_dispatch_pins_no_effort_when_nothing_is_pinned(
    monkeypatch, tmp_path
):
    """A scene nobody pinned an effort for gets no effort flag."""
    routing = _routing_config(tmp_path, "default_tier: medium\n")
    monkeypatch.setenv("PDT_PROVIDER_ROUTING_FILE", str(routing))

    calls = _recorded_runner(monkeypatch)
    tool = _tool(
        monkeypatch, cwd=str(tmp_path), model="minimax/MiniMax-M3.1-Flash"
    )

    tool._run_claude_interactive(
        "p", harness=McodeHarness(), scene="execution"
    )

    argv = list(calls[0]["invocation"].argv)
    assert "--effort" not in argv


def test_the_effort_vocabulary_is_the_one_the_routing_configuration_uses():
    """Two vocabularies that drift apart would make a pin unusable."""
    assert EFFORT_LEVELS == provider_routing.EFFORT_LEVELS


# ---------------------------------------------------------------------------
# 5. The bill
# ---------------------------------------------------------------------------


def test_the_advisor_tokens_join_the_canonical_usage():
    """The advisor's tokens are the run's tokens."""
    events = list(parse_stream(_ADVISOR_STREAM))
    usage = _result_payload(events)["usage"]

    assert usage == {
        "input_tokens": 1120,
        "output_tokens": 240,
        "cache_read_input_tokens": 50,
        "cache_creation_input_tokens": None,
    }


def test_the_usage_block_still_has_exactly_four_fields():
    """The advisor's tokens join the counts; they do not add a field."""
    events = list(parse_stream(_ADVISOR_STREAM))
    usage = _result_payload(events)["usage"]

    assert set(usage) == {
        "input_tokens",
        "output_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
    }


def test_a_run_without_an_advisor_reports_the_main_model_alone():
    """No consultation, no extra tokens."""
    stream = (
        json.dumps({
            "type": "exec.completed",
            "sessionId": "mvs_plain",
            "result": {
                "status": "succeeded",
                "output": "DONE",
                "usage": _MAIN_USAGE,
            },
        }),
    )
    events = list(parse_stream(stream))
    usage = _result_payload(events)["usage"]

    assert usage["input_tokens"] == 1000
    assert usage["output_tokens"] == 200


def test_a_missing_main_count_still_reads_as_partial():
    """The advisor's tokens do not make a missing count look complete."""
    stream = (
        json.dumps({
            "type": "exec.completed",
            "sessionId": "mvs_partial",
            "result": {
                "status": "succeeded",
                "output": "DONE",
                "advisor": {
                    "stepCount": 1,
                    "toolCallCount": 1,
                    "calls": [
                        {
                            "toolCallId": "call-advisor-1",
                            "stepNumber": 1,
                            "toolCallNumber": 1,
                            **_ADVISOR_CALL,
                        }
                    ],
                },
            },
        }),
    )
    events = list(parse_stream(stream))
    payload = _result_payload(events)

    assert payload["usage_partial"] is True
    assert payload["usage"]["input_tokens"] == 120
    assert payload["usage"]["output_tokens"] == 40


# ---------------------------------------------------------------------------
# 6. The plan's usage ledger
# ---------------------------------------------------------------------------


@pytest.fixture
def plans_dir(tmp_path, monkeypatch):
    """The directory the plan's usage ledger is written into."""
    target = tmp_path / "plans"
    monkeypatch.setattr(usage_registry, "repo_plans_dir", lambda: target)
    return target


def test_the_advisor_tokens_reach_the_plan_ledger(
    plans_dir, monkeypatch, tmp_path
):
    """The ledger records what the run cost, consultation included."""
    monkeypatch.setattr(coding_tool, "current_harness", lambda: McodeHarness())
    _recorded_runner(monkeypatch)
    tool = _tool(
        monkeypatch, cwd=str(tmp_path), model="minimax/MiniMax-M3.1-Flash"
    )

    with usage_registry.plan_usage_context(
        plan_id="plan-advisor", task_id="1-1"
    ):
        tool._run_interactive_resilient(
            "p",
            None,
            session_id="mvs_advisor",
            resume=False,
            excluded_providers=None,
            total_timeout=None,
            allowed_tools=None,
            scene="execution",
        )

    entries = usage_registry.read_llm_calls("plan-advisor")
    assert len(entries) == 1
    assert entries[0]["usage"]["input_tokens"] == 1120
    assert entries[0]["usage"]["output_tokens"] == 240
    assert entries[0]["usage"]["cache_read_input_tokens"] == 50
