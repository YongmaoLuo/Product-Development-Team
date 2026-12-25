"""A provider refusal on a resume switches provider — it does not start over.

What this pins
--------------
The 2026-12-24 incident: a repair round was continuing a session, the
provider answered 429 (the plan was spent), the machinery switched
provider — and opened a **brand-new session** on the way. The context
was thrown away on the way to the provider that could have served it.

The cause was one catch-all. ``_resume_or_fresh_session`` turned
EVERY failed resume into "the resume did not work", and answered it
with a fresh session and the whole prompt re-sent. The provider
fallback one level up already knew the right answer — it excludes the
provider that refused and re-dispatches with the SAME session id — but
the catch-all got there first.

The contracts these tests hold in place:

1. **A provider refusal keeps the session.** The next provider is
   asked to ``--resume`` the id the failed attempt was using — not a
   new id, and not the prompt re-sent from scratch.
2. **The chain keeps going.** A second refusal is answered by the
   provider after it, still with the same session id. One refusal
   that ends the task is the bug in a different costume.
3. **The session's own failures still degrade.** A transcript that is
   gone ("No conversation found"), an id the CLI has never heard of,
   a pruned session — those are the SESSION's problem, no other
   provider has that conversation either, and the retry is a fresh
   one. That behaviour is unchanged.
4. **Both query paths, and the caller-owned session.** The text path,
   the JSON path, and a caller holding a reusable session
   (``query_in_session`` / ``query_json_in_session``) all keep the
   session across a provider refusal.
5. **The one-dispatch guarantee stands.** The rate-limit backoff asks
   its question of ONE dispatch; a refusal on that dispatch is
   reported, never answered with a second dispatch.

Why the judgement is not a second table of error phrases
--------------------------------------------------------
The repository already classifies a provider failure
(``_classify_provider_failure``: exhausted / rate_limited / fatal /
other, and ``is_capacity_error`` for the capacity statuses). This
file pins that the RESUME path reads that classification instead of
answering every failure the same way — and that the two shapes the
repository already knows stay with the session: a refusal with no
status at all (``"unknown"`` is what the CLI reports when it has no
HTTP status to give, and that is the shape a dead session has), and a
``fatal`` status (the request is wrong, and a fresh session sends a
different — valid — one).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from unittest.mock import MagicMock

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import coding_tool as ct  # noqa: E402
import provider_order  # noqa: E402
from coding_tool import (  # noqa: E402
    ApiError,
    ClaudeCodingTool,
    JsonSession,
    query_in_session,
    query_json_in_session,
)

#: The checkout these tests run in.  Every coding tool built here names
#: it as its working root.
_REPO_ROOT = Path(__file__).resolve().parents[3]

#: The provider chain these tests rotate through.  The mock below picks
#: from it the way the real selection does — first candidate that is
#: neither excluded nor parked — so "the next provider" in an
#: assertion means what it means in production.
_PROVIDERS = ("vendor-a", "vendor-b", "vendor-c")

#: The refusal the 2026-12-24 incident actually produced: a 429 whose
#: wording says the plan's usage cap is reached.
_QUOTA_REFUSAL = (
    "API Error: Request rejected (429) · 已达到 Token Plan 用量上限"
)


@pytest.fixture(autouse=True)
def _no_rate_limit_waits(monkeypatch):
    """The rate-limit backoff's waits are replaced, not served."""
    monkeypatch.setattr(ct, "_rate_limit_sleep", lambda seconds: None)
    monkeypatch.setattr(
        provider_order, "load_provider_quota_map", lambda *a, **k: {},
    )


@pytest.fixture(autouse=True)
def _no_parked_provider_leaks():
    """The shared cooldown is emptied again after each test.

    A capacity refusal PARKS its provider, and the park lives in a
    process-wide ledger.  A provider parked by one test would be
    invisible to the next one — the mock skips parked providers, so the
    chain would start one candidate further down and the assertions
    would be about the wrong provider.
    """
    yield
    from dynamic_provider_concurrency import get_shared_cooldown

    cooldown = get_shared_cooldown()
    for name in _PROVIDERS:
        cooldown.clear(name)


def _pick_provider(excluded):
    """The provider the next dispatch lands on, chosen as production does."""
    from dynamic_provider_concurrency import get_shared_cooldown

    cooldown = get_shared_cooldown()
    for name in _PROVIDERS:
        if name in (excluded or []):
            continue
        if cooldown.is_parked(name):
            continue
        return name
    raise AssertionError(
        f"no provider left in {_PROVIDERS} (excluded={excluded!r})"
    )


def _tool(monkeypatch, side_effect):
    """A tool whose ``_run_claude_interactive`` is driven by ``side_effect``.

    ``side_effect(n, tool, call)`` receives the 1-based dispatch index
    and the recorded call, and returns either
    ``(text, session_id, meta)`` or an exception instance to raise.
    """
    tool = ClaudeCodingTool( cwd=_REPO_ROOT)
    tool.EMPTY_RESPONSE_RETRY_BACKOFF_SEC = 0.0
    tool.logger = MagicMock()
    recorded = []

    def _spy(prompt, *args, **kwargs):
        call = {"prompt": prompt, **kwargs}
        recorded.append(call)
        # The real launcher stamps the provider it selected; the
        # fallback handlers key off it.
        tool.current_call_provider = _pick_provider(
            kwargs.get("excluded_providers")
        )
        # The provider this dispatch landed on, as it was AT THE TIME:
        # the cooldown changes under the test (a refusal parks a
        # provider), so it cannot be derived afterwards.
        call["provider"] = tool.current_call_provider
        result = side_effect(len(recorded), tool, call)
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(tool, "_run_claude_interactive", _spy)
    tool._calls = recorded
    return tool


def _refuses(refusal, times):
    """Refuse the first ``times`` dispatches, then answer."""
    def _side(n, tool, call):
        if n <= times:
            return refusal
        return ("done", call["session_id"], {})

    return _side


# ---------------------------------------------------------------------------
# 1. The judgement
# ---------------------------------------------------------------------------


def test_a_capacity_refusal_is_the_providers():
    """429 / 402 / 503 / 529 — the provider cannot serve the call."""
    for status in ("429", "402", "503", "529"):
        assert ct._resume_failure_is_provider_side(
            ApiError("refused", status=status), "vendor-a"
        ), f"a {status} is the provider's refusal"


def test_a_quota_refusal_is_the_providers():
    """The wording says the plan is spent, whatever the status says."""
    assert ct._resume_failure_is_provider_side(
        ApiError(_QUOTA_REFUSAL, status="429"), "vendor-a"
    )


def test_a_5xx_is_the_providers():
    """The provider's own server-side failure."""
    assert ct._resume_failure_is_provider_side(
        ApiError("upstream failure", status="500"), "vendor-a"
    )


def test_a_dead_session_is_not_the_providers():
    """``"unknown"`` is what the CLI reports when it has no status.

    That is the shape a transcript the CLI cannot find has, and no
    other provider has it either.
    """
    assert not ct._resume_failure_is_provider_side(
        ApiError("No conversation found with session ID", status="unknown"),
        "vendor-a",
    )
    assert not ct._resume_failure_is_provider_side(
        ApiError("Claude API returned error status: unknown", status="unknown"),
        "vendor-a",
    )


def test_a_fatal_request_is_not_the_providers():
    """The request is wrong; a fresh session sends a different one."""
    assert not ct._resume_failure_is_provider_side(
        ApiError("malformed request", status="400"), "vendor-a"
    )


def test_a_not_found_is_not_the_providers():
    """404 is the classic "no such session" answer."""
    assert not ct._resume_failure_is_provider_side(
        ApiError("not found", status="404"), "vendor-a"
    )


def test_only_the_api_can_refuse():
    """A timeout, a cancellation and a local failure are nobody's answer."""
    assert not ct._resume_failure_is_provider_side(
        TimeoutError("slow"), "vendor-a"
    )
    assert not ct._resume_failure_is_provider_side(
        FileNotFoundError("[Errno 2] No such file or directory"), "vendor-a"
    )


# ---------------------------------------------------------------------------
# 2. A refusal on a resume keeps the session (the incident)
# ---------------------------------------------------------------------------


def test_a_refusal_on_a_resume_switches_provider_and_keeps_the_session(
    monkeypatch,
):
    """The incident, shape for shape.

    Attempt one is refused, the switch resumes the SAME session, that
    resume is refused too, and the provider after it resumes the same
    session again.  Nothing is re-sent from scratch.
    """
    tool = _tool(
        monkeypatch, _refuses(ApiError(_QUOTA_REFUSAL, status="429"), 2)
    )
    assert tool.query("do the task", timeout=10) == "done"

    assert len(tool._calls) == 3, (
        f"attempt + two provider switches, got {tool._calls!r}"
    )
    first, second, third = tool._calls

    assert first["resume"] is False, "the first attempt opens a session"
    for call in (second, third):
        assert call["resume"] is True, (
            "a provider switch resumes the session; opening a new one "
            "re-pays for every round the sub-agent already did"
        )
        assert call["session_id"] == first["session_id"], (
            "it must resume THAT session — a new id restarts the task "
            "from nothing"
        )

    assert not any(
        c["resume"] is False for c in tool._calls[1:]
    ), (
        "no fresh session after the first attempt: the prompt must not "
        "be re-sent from the top"
    )


def test_the_switch_asks_a_different_provider(monkeypatch):
    """The refusal is the PROVIDER's, so the next one is asked."""
    tool = _tool(
        monkeypatch, _refuses(ApiError(_QUOTA_REFUSAL, status="429"), 2)
    )
    tool.query("do the task", timeout=10)

    providers = [c["provider"] for c in tool._calls]
    assert len(set(providers)) == len(providers), (
        f"each dispatch must land on a provider of its own: {providers!r}"
    )


def test_the_switch_does_not_re_send_the_prompt(monkeypatch):
    """The restored conversation carries the prompt already."""
    tool = _tool(
        monkeypatch, _refuses(ApiError(_QUOTA_REFUSAL, status="429"), 2)
    )
    tool.query("do the task", timeout=10)

    first = tool._calls[0]
    for call in tool._calls[1:]:
        assert first["prompt"] not in call["prompt"], (
            "the original prompt is already in the resumed conversation; "
            "sending it again pays for it twice"
        )


def test_a_5xx_switches_provider_and_keeps_the_session(monkeypatch):
    """The provider's own server-side failure, not a quota one."""
    tool = _tool(monkeypatch, _refuses(ApiError("boom", status="500"), 1))
    assert tool.query("do the task", timeout=10) == "done"

    first, second = tool._calls
    assert second["resume"] is True
    assert second["session_id"] == first["session_id"]
    assert "vendor-a" in (second.get("excluded_providers") or []), (
        "the provider that refused is excluded — that is what makes the "
        "next dispatch a different provider"
    )


# ---------------------------------------------------------------------------
# 3. The JSON path, and a caller that holds a session
# ---------------------------------------------------------------------------


def test_the_json_path_switches_provider_and_keeps_the_session(monkeypatch):
    def _side(n, tool, call):
        if n <= 2:
            return ApiError(_QUOTA_REFUSAL, status="429")
        return (json.dumps({"verdict": "pass"}), call["session_id"], {})

    tool = _tool(monkeypatch, _side)
    assert tool.query_json("produce a verdict", timeout=10) == {
        "verdict": "pass"
    }

    first, second, third = tool._calls
    assert second["resume"] is True
    assert third["resume"] is True
    assert second["session_id"] == first["session_id"]
    assert third["session_id"] == first["session_id"]


def test_a_caller_holding_a_session_keeps_it_across_a_refusal(monkeypatch):
    """The executor drives one task per session (``query_in_session``).

    Round two re-opens that session; the provider refuses; the next
    provider re-opens the SAME session.  The handle still names it.
    """
    def _side(n, tool, call):
        if n == 2:
            return ApiError(_QUOTA_REFUSAL, status="429")
        return ("ok", call["session_id"], {})

    tool = _tool(monkeypatch, _side)
    session = JsonSession()

    query_in_session(tool, session, "round one")
    first_sid = session.session_id
    assert first_sid

    query_in_session(tool, session, "round two")

    resumed = [c for c in tool._calls if c["resume"]]
    assert len(resumed) == 2, (
        f"both the round-two re-open and the switch after it are resumes, "
        f"got {tool._calls!r}"
    )
    assert all(c["session_id"] == first_sid for c in resumed), (
        "the session the caller holds is the session the switch resumes"
    )
    assert session.session_id == first_sid, (
        "the handle must still name the session that exists"
    )


def test_a_json_caller_holding_a_session_keeps_it_across_a_refusal(monkeypatch):
    def _side(n, tool, call):
        if n == 2:
            return ApiError(_QUOTA_REFUSAL, status="429")
        return (json.dumps({"ok": True}), call["session_id"], {})

    tool = _tool(monkeypatch, _side)
    session = JsonSession()

    query_json_in_session(tool, session, prompt="round one")
    first_sid = session.session_id
    query_json_in_session(tool, session, prompt="round two")

    resumed = [c for c in tool._calls if c["resume"]]
    assert all(c["session_id"] == first_sid for c in resumed)
    assert session.session_id == first_sid


# ---------------------------------------------------------------------------
# 4. The session's own failures still degrade
# ---------------------------------------------------------------------------


def test_a_session_that_cannot_be_reopened_still_degrades(monkeypatch):
    """The transcript is gone: a fresh session is the only retry that works."""
    def _side(n, tool, call):
        if n == 1:
            return ApiError("upstream failure", status="500")
        if call["resume"]:
            # A session with no transcript re-opens like this.
            return ApiError("No conversation found", status="unknown")
        return ("recovered", call["session_id"], {})

    tool = _tool(monkeypatch, _side)
    assert tool.query("do the task", timeout=10) == "recovered"

    resumed = [c for c in tool._calls if c["resume"]]
    assert len(resumed) == 1, "the switch tried to resume once"
    fallback = tool._calls[-1]
    assert fallback["resume"] is False, (
        "and then fell back to a fresh session"
    )
    assert fallback["session_id"] != resumed[0]["session_id"], (
        "the fallback needs its own session — resuming the same dead id "
        "again would fail the same way"
    )


def test_the_degradation_is_still_logged_as_a_fresh_session(monkeypatch):
    """A silent degradation is indistinguishable from a resume that worked."""
    def _side(n, tool, call):
        if n == 1:
            return ApiError("upstream failure", status="500")
        if call["resume"]:
            return ApiError("No conversation found", status="unknown")
        return ("recovered", call["session_id"], {})

    tool = _tool(monkeypatch, _side)
    tool.query("do the task", timeout=10)

    events = [
        call for call in tool.logger.warning.call_args_list
        if call[0] and call[0][0] == "coding_resume_fallback"
    ]
    assert events, "a degradation has to leave a trace"
    data = events[0][1]["data"]
    assert data["fallback"] == "fresh_session"
    assert data["resume"] is True


# ---------------------------------------------------------------------------
# 5. The refusal is logged as what it is
# ---------------------------------------------------------------------------


def test_a_refusal_is_logged_as_a_provider_switch(monkeypatch):
    """A refusal ON a resume is the one this file is about.

    The first attempt opens the session; the resume that follows it is
    refused — and that refusal is a provider switch, not a
    degradation.
    """
    def _side(n, tool, call):
        if n == 1:
            # The attempt that opens the session fails, so the retry
            # resumes it — and THAT resume is the refusal.
            return ApiError("upstream failure", status="500")
        if n == 2:
            return ApiError(_QUOTA_REFUSAL, status="429")
        return ("done", call["session_id"], {})

    tool = _tool(monkeypatch, _side)
    tool.query("do the task", timeout=10)

    events = [
        call for call in tool.logger.warning.call_args_list
        if call[0] and call[0][0] == "coding_resume_provider_refusal"
    ]
    assert events, (
        "a refusal that switches provider has to leave a trace — the "
        "log is what says the context was kept"
    )
    data = events[0][1]["data"]
    assert data["fallback"] == "provider_switch"
    assert data["resume"] is True
    assert data["error"]
    assert data["session_id"]

    degradations = [
        call for call in tool.logger.warning.call_args_list
        if call[0] and call[0][0] == "coding_resume_fallback"
    ]
    assert not degradations, (
        "a provider refusal is not a degradation; logging it as one "
        "would say the context was dropped when it was not"
    )


# ---------------------------------------------------------------------------
# 6. The one-dispatch guarantee of the rate-limit backoff
# ---------------------------------------------------------------------------


def test_the_rate_limit_backoff_still_asks_one_dispatch(monkeypatch):
    """A refusal during the backoff is reported, not answered with a retry.

    The backoff's question is "what did the provider say this time?",
    and it has to be asked of ONE dispatch: a fresh-session fallback
    would answer it with a second dispatch, and the count would be of
    refusals the provider never gave.
    """
    tool = _tool(
        monkeypatch, _refuses(ApiError("rate limited", status="429"), 2)
    )
    tool.query("do the task", timeout=10)

    assert not any(
        c["resume"] is False for c in tool._calls[1:]
    ), (
        "no fresh session after the first attempt — the backoff asks the "
        "provider again, it does not start a new conversation"
    )
    resumed = [c for c in tool._calls[1:]]
    assert all(c["resume"] is True for c in resumed)
    assert len({c["session_id"] for c in resumed}) == 1, (
        "every dispatch of the backoff resumes the same session"
    )
