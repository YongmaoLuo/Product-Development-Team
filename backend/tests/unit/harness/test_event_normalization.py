"""TDD spec for the mcode event normalization.

What is pinned here
-------------------

``mcode exec --output-format stream-json`` does not speak the claude
stream-json vocabulary. It says ``exec.started``, ``session.started``,
``turn.started``, ``item.started`` / ``item.completed``,
``turn.completed`` and ``exec.completed``; it reports usage as
``inputTokens`` / ``outputTokens`` / ``cacheReadTokens`` /
``totalTokens``. The layer above this one consumes claude-shaped
events, so the adapter has to translate.

The translation is pinned here on four points, each of which is a way
the translation can go wrong in a way that is invisible afterwards:

1. **A message is an assistant event.** One ``item.completed`` carrying
   an ``agent_message`` becomes one ``assistant`` event whose message
   content is the text — not a message that is silently swallowed, and
   not one that is emitted twice.
2. **There is exactly one ``result``, and it is the last event.** A
   stream that ends in two results, or in a result with events after
   it, breaks the reader above: it reads the *last* result as the
   answer, so a second one would overwrite the first.
3. **A missing number stays missing.** mcode never reports cache
   creation tokens. The canonical usage says so with ``None`` and
   marks the count partial; it does not say ``0``, because ``0`` is a
   number that was never counted, and a report that says ``0`` cannot
   be told apart from a report of a run that really did not create a
   cache.
4. **A failed run is an error.** ``exec.completed`` reports a
   ``status``; anything but ``succeeded`` means the run failed, and
   the canonical result says so through ``is_error`` — the claude
   CLI exits zero on a failed answer, so the exit code alone would
   call it a success.

The remaining boundaries of the same translation are pinned
alongside: an event whose type the adapter does not know is kept
rather than dropped — under a type of its own, so that it cannot
stand in for a turn of the conversation — and a stream with no
``exec.completed`` still ends in exactly one ``result``, synthesized
from the turn that did finish or from the terminal envelope the CLI
wrote on its own.

No process is spawned and no ``Popen`` is mocked (test decision point
2): the adapter's job is to turn a recorded stream into events, and
the events are the whole observable.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Iterable, List

import pytest

from harness.mcode import McodeHarness

pytestmark = pytest.mark.unit


#: The session id the CLI mints. Every event of one run carries it.
SESSION_ID = "mvs_0ecaf7d2e4b64d1f9b2c7a5d8e1f043"


def _line(payload: Dict[str, Any]) -> str:
    """One line of the child's output: the payload, as JSON."""
    return json.dumps(payload)


def _lines(*payloads: Dict[str, Any]) -> List[str]:
    """The child's output, one line per payload."""
    return [_line(payload) for payload in payloads]


def _exec_started() -> Dict[str, Any]:
    """The first event of every run."""
    return {"type": "exec.started", "sessionId": SESSION_ID, "runId": "exec_turn_1"}


def _session_started() -> Dict[str, Any]:
    """The event that announces the conversation."""
    return {"type": "session.started", "sessionId": SESSION_ID}


def _turn_started() -> Dict[str, Any]:
    """The event that announces the turn."""
    return {"type": "turn.started", "sessionId": SESSION_ID, "turnId": "turn_1"}


def _item_completed(content: str = "OK") -> Dict[str, Any]:
    """The agent's finished message."""
    return {
        "type": "item.completed",
        "sessionId": SESSION_ID,
        "item": {
            "id": "e53a7798-2893-4959-8c0e-ad2ac4cab933:message",
            "type": "agent_message",
            "content": content,
        },
    }


def _usage() -> Dict[str, Any]:
    """The usage block mcode reports — with no cache-creation field."""
    return {
        "inputTokens": 15095,
        "outputTokens": 3,
        "cacheReadTokens": 1792,
        "totalTokens": 15098,
    }


def _model() -> Dict[str, Any]:
    """The model block mcode reports."""
    return {
        "providerId": "minimax",
        "modelId": "MiniMax-M3.1-Flash",
        "variant": "thinking",
        "providerSource": "provider",
        "providerKind": "minimax-managed",
    }


def _turn_completed() -> Dict[str, Any]:
    """The event that closes the turn, with its usage and model."""
    return {
        "type": "turn.completed",
        "sessionId": SESSION_ID,
        "model": _model(),
        "usage": _usage(),
        "usageSource": "completed_responses",
        "usageIncomplete": False,
        "durationMs": 2348,
    }


def _exec_completed(status: str = "succeeded", output: str = "OK") -> Dict[str, Any]:
    """The last event of a finished run."""
    return {
        "type": "exec.completed",
        "sessionId": SESSION_ID,
        "result": {
            "type": "exec.result",
            "runId": "exec_turn_1",
            "sessionId": SESSION_ID,
            "turnId": "turn_1",
            "status": status,
            "output": output,
            "model": _model(),
            "usage": _usage(),
            "usageSource": "completed_responses",
            "usageIncomplete": False,
            "durationMs": 2348,
        },
    }


def _parse(lines: Iterable[str]) -> List[Any]:
    """The events one stream turns into."""
    return list(McodeHarness().parse_stream(lines))


# ---------------------------------------------------------------------------
# 1. A message is an assistant event
# ---------------------------------------------------------------------------


def test_agent_message_to_assistant():
    """One agent message becomes one assistant event carrying the text."""
    events = _parse(_lines(_item_completed("OK")))

    assistants = [event for event in events if event.type == "assistant"]
    assert len(assistants) == 1

    assistant = assistants[0]
    assert assistant.raw["message"] == {
        "content": [{"type": "text", "text": "OK"}]
    }
    assert assistant.text == "OK"


# ---------------------------------------------------------------------------
# 2. Exactly one result, and it is last
# ---------------------------------------------------------------------------


def test_result_is_last_and_unique():
    """A finished stream ends in one result event, and only one."""
    events = _parse(
        _lines(
            _exec_started(),
            _session_started(),
            _turn_started(),
            _item_completed(),
            _turn_completed(),
            _exec_completed(),
        )
    )

    results = [event for event in events if event.type == "result"]
    assert len(results) == 1
    assert events[-1].type == "result"
    assert results[0] is events[-1]


def test_a_run_without_exec_completed_still_ends_in_one_result():
    """A stream cut short before ``exec.completed`` still has a result."""
    events = _parse(
        _lines(
            _exec_started(),
            _session_started(),
            _turn_started(),
            _item_completed(),
            _turn_completed(),
        )
    )

    results = [event for event in events if event.type == "result"]
    assert len(results) == 1
    assert events[-1].type == "result"
    # The result is synthesized from the turn that did finish, so it
    # carries that turn's usage.
    assert results[0].usage == {
        "input_tokens": 15095,
        "output_tokens": 3,
        "cache_read_input_tokens": 1792,
        "cache_creation_input_tokens": None,
    }


# ---------------------------------------------------------------------------
# 3. A number that was never reported stays missing
# ---------------------------------------------------------------------------


def test_usage_partial_without_cache_creation():
    """Cache creation was not reported, so it is ``None`` and the count partial."""
    events = _parse(_lines(_exec_started(), _turn_completed(), _exec_completed()))

    result = events[-1]
    assert result.usage == {
        "input_tokens": 15095,
        "output_tokens": 3,
        "cache_read_input_tokens": 1792,
        "cache_creation_input_tokens": None,
    }
    assert result.raw["usage_partial"] is True


def test_a_reported_cache_creation_is_not_partial():
    """A count that was actually reported is not marked partial."""
    payload = _exec_completed()
    payload["result"]["usage"] = dict(_usage(), cacheCreationTokens=64)

    events = _parse(_lines(payload))

    result = events[-1]
    assert result.usage["cache_creation_input_tokens"] == 64
    assert result.raw["usage_partial"] is False


def test_the_usage_has_exactly_the_four_fields():
    """The canonical usage carries the four fields, and no invented one."""
    events = _parse(_lines(_turn_completed(), _exec_completed()))

    assert set(events[-1].usage) == {
        "input_tokens",
        "output_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
    }


# ---------------------------------------------------------------------------
# 4. A failed run is an error
# ---------------------------------------------------------------------------


def test_failed_status_is_error():
    """A status other than ``succeeded`` makes the result an error."""
    events = _parse(_lines(_exec_completed(status="failed", output="")))

    result = events[-1]
    assert result.type == "result"
    assert result.is_error is True
    assert result.raw["is_error"] is True


def test_a_succeeded_run_is_not_an_error():
    """The normal case is not an error."""
    events = _parse(_lines(_exec_completed()))

    assert events[-1].is_error is False


# ---------------------------------------------------------------------------
# 5. Nothing is thrown away
# ---------------------------------------------------------------------------


def test_an_unknown_event_type_is_kept():
    """An event the adapter does not know survives under a type of its own."""
    events = _parse(
        _lines(
            {"type": "some.future.event", "sessionId": SESSION_ID, "detail": 7},
            _item_completed(),
        )
    )

    kept = [
        event
        for event in events
        if event.type == "unknown"
        and event.raw.get("raw", {}).get("type") == "some.future.event"
    ]
    assert len(kept) == 1
    assert kept[0].raw["raw"]["detail"] == 7


def test_an_unknown_event_is_not_an_assistant_turn():
    """An event the adapter cannot read is not the agent's turn.

    The type label is all the adapter knows about it, and a label is
    not a turn of a conversation: a run that produced nothing but the
    terminal envelope has not streamed, and renaming that envelope
    ``assistant`` would let it pass for a conversation that never
    happened.
    """
    events = _parse(
        _lines({"type": "some.future.event", "sessionId": SESSION_ID})
    )

    assert [event.type for event in events] == ["unknown", "result"]
    assert not [event for event in events if event.type == "assistant"]


def test_a_tool_call_item_carries_the_tool_call():
    """An item that names a tool keeps the call in the claude shape.

    The claude stream carries a tool call as a ``tool_use`` block, and
    the layer above reads the conversation through that shape. The
    untouched item rides along under ``raw`` as well, so nothing the
    CLI said is lost even if the item names its tool in a way this
    adapter does not know.
    """
    events = _parse(
        _lines(
            {
                "type": "item.completed",
                "sessionId": SESSION_ID,
                "item": {
                    "type": "tool_call",
                    "id": "call_1",
                    "name": "Bash",
                    "input": {"command": "ls"},
                },
            }
        )
    )

    assistant = events[0]
    assert assistant.type == "assistant"
    assert assistant.raw["message"]["content"] == [
        {"type": "tool_use", "id": "call_1", "name": "Bash",
         "input": {"command": "ls"}},
    ]
    assert assistant.raw["raw"]["item"]["type"] == "tool_call"


def test_an_item_that_names_no_tool_invents_no_tool_call():
    """Nothing is invented for an item the adapter cannot read."""
    events = _parse(
        _lines(
            {
                "type": "item.completed",
                "sessionId": SESSION_ID,
                "item": {"type": "reasoning", "id": "r1"},
            }
        )
    )

    assistant = events[0]
    assert assistant.type == "assistant"
    assert assistant.raw["message"]["content"] == []
    assert assistant.text == ""


def test_an_item_that_carries_its_text_under_text_is_read():
    """The item's text is read wherever the CLI put it.

    An item that is a plain piece of text carries it under ``text``
    rather than under ``content``, and the text it carries is the
    agent's own — a turn of the conversation, not a receipt of it.
    """
    events = _parse(
        _lines(
            {
                "type": "item.completed",
                "sessionId": SESSION_ID,
                "item": {"type": "text", "text": "hello"},
            }
        )
    )

    assistant = events[0]
    assert assistant.type == "assistant"
    assert assistant.text == "hello"
    assert assistant.raw["message"]["content"] == [
        {"type": "text", "text": "hello"}
    ]


# ---------------------------------------------------------------------------
# 6. The terminal envelope on its own
# ---------------------------------------------------------------------------


def _terminal_envelope(status: str = "succeeded", output: str = "ALL DONE"):
    """The envelope mcode writes when it writes nothing else."""
    return {
        "type": "exec.result",
        "sessionId": SESSION_ID,
        "status": status,
        "output": output,
        "usage": {"inputTokens": 100, "outputTokens": 20, "cacheReadTokens": 5},
    }


def test_the_terminal_envelope_alone_becomes_the_result():
    """A CLI that writes only its envelope still gets a result.

    The envelope is the run's own account of itself: its answer, its
    status, its session and what it spent. A result synthesized
    without it would report an empty answer and no usage for a run
    that said both.
    """
    events = _parse(_lines(_terminal_envelope()))

    result = events[-1]
    assert result.type == "result"
    assert result.text == "ALL DONE"
    assert result.session_id == SESSION_ID
    assert result.is_error is False
    assert result.usage == {
        "input_tokens": 100,
        "output_tokens": 20,
        "cache_read_input_tokens": 5,
        "cache_creation_input_tokens": None,
    }
    assert result.raw["usage_partial"] is True


def test_a_failed_terminal_envelope_is_an_error():
    """The envelope's status decides — not a hardcoded success."""
    events = _parse(_lines(_terminal_envelope(status="failed", output="")))

    result = events[-1]
    assert result.is_error is True
    assert result.raw["is_error"] is True


def test_a_synthesized_result_says_that_it_is_one():
    """A consumer can tell a synthesized result from the CLI's own.

    The result the CLI wrote ends a run; the result this adapter
    synthesized says what the run said when it did not write one.
    """
    synthesized = _parse(_lines(_terminal_envelope()))[-1]
    written = _parse(_lines(_item_completed(), _exec_completed()))[-1]

    assert synthesized.raw["synthesized"] is True
    assert synthesized.raw["envelope_only"] is True
    assert written.raw["synthesized"] is False
    assert written.raw["envelope_only"] is False


def test_the_result_carries_the_session_and_the_model():
    """The result names the conversation and the model that ran."""
    events = _parse(_lines(_turn_completed(), _exec_completed()))

    result = events[-1]
    assert result.session_id == SESSION_ID
    assert result.raw["model"] == "minimax/MiniMax-M3.1-Flash"


def test_the_result_carries_the_final_text():
    """The final answer is the text the reader above will hand back."""
    events = _parse(_lines(_item_completed("OK"), _exec_completed(output="OK")))

    assert events[-1].text == "OK"
    assert events[-1].raw["result"] == "OK"
