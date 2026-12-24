"""TDD spec for the mcode exit codes, the quota classification and the
account rotation.

What is pinned here
-------------------

An mcode run that fails has to say *what kind* of failure it was, and
the layer above the dispatch has to be able to act on that answer
without knowing which CLI produced the run:

1. **The exit code is mapped into the shared vocabulary.** The codes the
   contract names are mapped onto the shared outcome kinds; a code
   nothing names is ``unknown`` -- and ``unknown`` is never a success.
2. **mcode's own refusal wording is classified into the categories the
   capacity policy already knows** -- ``rate_limited``, ``quota``,
   ``window`` and ``unknown`` -- so the wait that follows is the wait
   the policy already prescribes rather than a second, parallel one.
3. **A quota failure rotates to the next account.** It is not a claude
   429: the account that ran out is not the provider, and the answer is
   another account, not another minute. The rotation is recorded, so
   "which account ran this" is answerable after the fact.
4. **No account left is an explicit failure.** A rotation that has
   nowhere to go says so; it does not fall back into a wait that will
   never end, and it does not fall back into the claude capacity path.
5. **The call site hands the task book over.** The retry policy only
   carries the task book if the caller gives it one: the JSON format
   retry sends a rewritten hint, and a retry that rotates onto another
   account -- a conversation with no history -- has to be given the
   original task book as well. The retry that stays in the same
   conversation keeps the hint.

No process is spawned and no ``Popen`` is mocked (test decision point
2): the accounts are handed to the rotation as data.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from capacity_wait import (
    MCODE_QUOTA_KIND,
    MCODE_RATE_LIMIT_KIND,
    MCODE_WINDOW_KIND,
    RATE_LIMIT_WAIT_SEC,
    WAIT_RATE_LIMITED,
    WAIT_UNKNOWN,
    classify_mcode_capacity_failure,
    resolve_mcode_quota_wait,
)
from harness.contract import OUTCOME_KINDS
from harness.exit_codes import classify_exit
from harness.mcode import (
    McodeHarness,
    McodeProfileExhausted,
    McodeQuotaFailure,
    classify_mcode_quota_failure,
    mcode_failure_text,
    rotate_mcode_profile,
)
from mcode_profiles import ProfileBinding

pytestmark = pytest.mark.unit


#: The exit codes the contract names, and the verdict each one carries.
#:
#: ``0``/``1``/``2``/``124``/``130``/``143`` are the shared table's; mcode
#: adds ``3`` (the CLI rejected its configuration) and ``4`` (the run
#: failed at runtime). A code that is not in the table is ``unknown``.
MCODE_EXIT_CODES = (
    (0, "ok"),
    (1, "model_error"),
    (2, "config_error"),
    (3, "config_error"),
    (4, "model_error"),
    (124, "timeout"),
    (130, "signaled"),
    (143, "signaled"),
)

#: A code nothing describes. The CLI has more of its own -- ``6`` is a
#: timeout, ``7`` a step limit, ``70`` an internal error -- but a code
#: the shared table does not name stays unknown, because guessing a
#: verdict is how a run that failed comes out as a run that succeeded.
UNMAPPED_MCODE_CODES = (5, 6, 7, 9, 42, 70, 141)


def _exec_completed(
    status: str = "succeeded",
    output: str = "OK",
    error: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """The last event of a finished mcode run."""
    result: Dict[str, Any] = {
        "type": "exec.result",
        "status": status,
        "output": output,
        "model": {"providerId": "minimax", "modelId": "MiniMax-M3.1-Flash"},
    }
    if error is not None:
        result["error"] = error
    return {
        "type": "exec.completed",
        "sessionId": "mvs_1",
        "result": result,
    }


def _mcode_events(*payloads: Dict[str, Any]) -> List[Any]:
    """The events an mcode stream turns into."""
    lines = [json.dumps(payload) for payload in payloads]
    return list(McodeHarness().parse_stream(lines))


def _profile(name: str) -> ProfileBinding:
    """An account, pointed at a placeholder home directory."""
    return ProfileBinding(name=name, home=f"/profile/{name}/home")


# ---------------------------------------------------------------------------
# 1. The exit code is mapped into the shared vocabulary
# ---------------------------------------------------------------------------


def test_every_mcode_exit_code_carries_its_verdict():
    """The codes the contract names are mapped onto the shared kinds."""
    for code, expected in MCODE_EXIT_CODES:
        outcome = classify_exit(code, backend="mcode")

        assert outcome.kind == expected, (
            f"mcode exit code {code} was classified as {outcome.kind!r}, "
            f"expected {expected!r}"
        )
        assert outcome.kind in OUTCOME_KINDS


def test_exit_code_four_is_a_failed_run():
    """mcode's runtime failure is a failed run, not a success.

    Exit code 4 is what the CLI exits with when the run failed while it
    was running -- a provider refusal, a broken tool bridge, an answer
    that could not be used. Reading the code as "anything but ok" is the
    whole point: a quota refusal leaves the process through this code,
    and a run that called it a success would be called a success by
    everything downstream.
    """
    outcome = classify_exit(4, backend="mcode")

    assert outcome.kind == "model_error"
    assert outcome.kind != "ok"


def test_an_unmapped_mcode_code_is_unknown_and_never_a_success():
    """A code nothing describes is not guessed at."""
    for code in UNMAPPED_MCODE_CODES:
        outcome = classify_exit(code, backend="mcode")

        assert outcome.kind == "unknown", (
            f"mcode exit code {code} was classified as {outcome.kind!r}"
        )
        assert outcome.kind != "ok"


def test_the_mcode_codes_do_not_change_the_claude_verdicts():
    """The claude adapter keeps its own answers.

    The codes are backend-scoped on purpose: claude's exit code 3 means
    nothing to anybody, and giving it a meaning because mcode's code 3
    has one would hand the layer above a verdict it cannot act on.
    """
    for code in (3, 4):
        assert classify_exit(code, backend="claude").kind == "unknown"


def test_the_adapter_answers_the_same_way():
    """``McodeHarness.classify_exit`` is the shared classifier."""
    events = _mcode_events(_exec_completed(status="failed", output=""))

    from_adapter = McodeHarness().classify_exit(4, events)
    from_function = classify_exit(4, backend="mcode")

    assert from_adapter.kind == from_function.kind
    assert from_adapter.kind == "model_error"


def test_an_unmapped_code_keeps_the_envelope():
    """The payload that came with the run is not thrown away."""
    events = _mcode_events(_exec_completed(status="failed", output="boom"))

    outcome = classify_exit(7, backend="mcode", envelope=events[-1].raw)

    assert outcome.kind == "unknown"
    assert "boom" in outcome.message


# ---------------------------------------------------------------------------
# 2. mcode's own wording is classified into the categories the policy knows
# ---------------------------------------------------------------------------

#: The refusals the MiniMax runtime prints, word for word.
RATE_LIMIT_REFUSALS = (
    "LLM provider rate limited the request",
    "LLM provider token rate limit reached",
    "LLM provider is overloaded",
)

QUOTA_REFUSALS = (
    "LLM usage limit reached",
    "LLM credits exhausted",
    "out of budget",
    "insufficient balance",
)

WINDOW_REFUSALS = (
    "Your limit will reset at 2026-01-01 00:00:00 UTC",
    "try again in 42 minutes",
)

NOT_CAPACITY_REFUSALS = (
    "LLM provider authentication failed",
    "LLM provider rejected the request",
    "LLM provider resource not found",
    "LLM request was cancelled",
)


def test_a_rate_limit_refusal_is_rate_limited():
    """A provider asking us to slow down is the short wait."""
    for text in RATE_LIMIT_REFUSALS:
        assert classify_mcode_capacity_failure(text) == MCODE_RATE_LIMIT_KIND


def test_a_spent_budget_is_a_quota():
    """The budget being gone is the quota, not the rate limit."""
    for text in QUOTA_REFUSALS:
        assert classify_mcode_capacity_failure(text) == MCODE_QUOTA_KIND


def test_a_refusal_that_names_a_moment_is_a_window():
    """A refusal that says when the budget comes back is a window."""
    for text in WINDOW_REFUSALS:
        assert classify_mcode_capacity_failure(text) == MCODE_WINDOW_KIND


def test_a_refusal_that_is_not_about_capacity_is_unknown():
    """A refusal with nothing to do with capacity is not a capacity fact."""
    for text in NOT_CAPACITY_REFUSALS:
        assert classify_mcode_capacity_failure(text) == "unknown"


def test_an_empty_refusal_is_unknown():
    """Nothing said, so nothing is classified."""
    assert classify_mcode_capacity_failure("") == "unknown"


def test_the_wait_reuses_the_existing_policy():
    """A rate limit waits what a rate limit always waits."""
    wait = resolve_mcode_quota_wait("LLM provider rate limited the request")

    assert wait.kind == WAIT_RATE_LIMITED
    assert wait.seconds == RATE_LIMIT_WAIT_SEC
    assert wait.needs_manual_topup is False


def test_a_refusal_that_is_not_about_capacity_is_not_a_quota_failure():
    """Only a capacity refusal is a quota failure.

    An authentication refusal has to travel on as itself: turning it
    into "the account is empty" would rotate to the next account and
    fail there too, for a reason nobody could see.
    """
    assert classify_mcode_quota_failure("LLM provider authentication failed") is None
    assert classify_mcode_quota_failure("LLM usage limit reached") is not None


def test_the_quota_failure_is_not_a_claude_capacity_error():
    """The quota failure does not enter the claude 429 path.

    The claude capacity wait answers "this provider is busy, wait".
    An mcode account that ran out is a different fact, and it is
    answered by another account. Raising the claude error here would
    park the run for minutes on a provider that was never involved.

    The refusal says "usage limit", which the claude text classifier
    reads as a quota exhaustion -- so the refusal has to be excluded
    by its TYPE, before any wording is read. A wording-only guard
    would keep working only for as long as the message happens to
    use a word the claude vocabulary does not know.

    And the exclusion has to cover every kind the capacity vocabulary
    names, not just the quota one: ``quota``, ``rate_limited``,
    ``window`` and ``unknown`` are all refusals of an account, and
    all of them have to stay out of the claude 429 path. Each of them
    is built with wording the claude text classifier DOES read as an
    exhaustion ("quota"), so the assertion is load-bearing: drop the
    type guard and every one of the four turns red.
    """
    from coding_tool import ApiError, is_capacity_error

    failure = classify_mcode_quota_failure("LLM usage limit reached")

    assert failure is not None
    assert not isinstance(failure, ApiError)
    assert isinstance(failure, McodeQuotaFailure)
    assert not is_capacity_error(failure)

    for kind in (MCODE_QUOTA_KIND, MCODE_RATE_LIMIT_KIND, MCODE_WINDOW_KIND, WAIT_UNKNOWN):
        refusal = McodeQuotaFailure(kind, text="quota")
        assert not is_capacity_error(refusal), kind


def test_a_quota_refusal_of_every_kind_is_not_a_claude_capacity_error():
    """Every mcode refusal kind stays out of the claude capacity path.

    The kind is the mcode classifier's own vocabulary; the claude
    classifier has no word for "this account is empty". Each of the
    kinds is judged by its type, so the answer does not depend on how
    the refusal happens to be worded.

    The kinds are taken from ``capacity_wait`` rather than spelled out
    here, so a kind the capacity policy adds is not silently left
    untested. Every one of them carries wording the claude text
    classifier reads as an exhaustion, so the assertion is load-bearing:
    drop the type guard and the four turn red together.
    """
    from coding_tool import ApiError, is_capacity_error

    for kind in (MCODE_QUOTA_KIND, MCODE_RATE_LIMIT_KIND, MCODE_WINDOW_KIND, WAIT_UNKNOWN):
        failure = McodeQuotaFailure(kind, text="quota")
        assert not isinstance(failure, ApiError), kind
        assert not is_capacity_error(failure), kind


def test_the_claude_capacity_errors_are_still_capacity_errors():
    """The mcode exclusion does not widen the claude answer.

    The claude side keeps its own semantics: 429/402/503/529 and the
    0921 wording are capacity failures, and a bad request is not.
    """
    from coding_tool import ApiError, is_capacity_error

    assert is_capacity_error(ApiError("slow down", status="429"))
    assert is_capacity_error(ApiError("x", status="402"))
    assert is_capacity_error(ApiError("x", status="503"))
    assert is_capacity_error(ApiError("x", status="529"))
    assert not is_capacity_error(ApiError("invalid api key", status="401"))
    assert not is_capacity_error(ApiError("bad request", status="400"))


def test_the_failure_names_the_account_and_the_category():
    """The failure says which account ran out and how."""
    failure = classify_mcode_quota_failure(
        "LLM provider rate limited the request", profile="acc2"
    )

    assert failure is not None
    assert failure.kind == MCODE_RATE_LIMIT_KIND
    assert failure.profile == "acc2"


def test_the_failure_text_is_read_out_of_the_envelope():
    """The CLI's own error message is where the refusal is.

    The canonical result event carries the run's answer, not the
    refusal: a failed run has no answer, so the message the runtime
    printed lives in the envelope the event was built from.
    """
    events = _mcode_events(
        _exec_completed(
            status="failed",
            output="",
            error={
                "category": "runtime",
                "code": "exec.runtime",
                "message": "LLM usage limit reached",
                "retryable": False,
            },
        )
    )

    text = mcode_failure_text(events[-1].raw)

    assert "LLM usage limit reached" in text
    assert classify_mcode_quota_failure(text) is not None


# ---------------------------------------------------------------------------
# 3. A quota failure rotates to the next account
# ---------------------------------------------------------------------------


def test_the_rotation_moves_to_the_next_account():
    """The next account is the one after the current one."""
    profiles = [_profile("acc1"), _profile("acc2"), _profile("acc3")]

    rotated = rotate_mcode_profile("acc1", profiles)

    assert rotated.name == "acc2"


def test_the_rotation_follows_the_provider_to_profile_mapping():
    """The mapping says which accounts the run may use, and in what order.

    The accounts are the ones the mapping routes to, in the order the
    mapping names them: rotating onto an account no provider is routed
    to would spend a budget nobody chose.
    """
    profiles = [_profile("acc1"), _profile("acc2")]
    mapping = {"shared-account": "acc2", "other-account": "acc1"}

    rotated = rotate_mcode_profile("acc2", profiles, mapping)

    assert rotated.name == "acc1"


def test_the_rotation_from_an_unknown_account_starts_at_the_first():
    """A run that named no account rotates onto the first one."""
    profiles = [_profile("acc1"), _profile("acc2")]

    rotated = rotate_mcode_profile(None, profiles)

    assert rotated.name == "acc1"


def test_the_rotation_is_recorded(caplog):
    """Which account ran which is answerable after the fact."""
    profiles = [_profile("acc1"), _profile("acc2")]

    with caplog.at_level(logging.INFO, logger="harness.mcode"):
        rotate_mcode_profile("acc1", profiles, reason=MCODE_QUOTA_KIND)

    records = [r for r in caplog.records if r.name == "harness.mcode"]
    assert records, "the rotation was not recorded"

    # The audit payload rides in the record's ``data`` attribute, which
    # is the convention the start-up audit event already uses.
    payload = records[-1].data
    assert payload["harness"] == "mcode"
    assert payload["from_profile"] == "acc1"
    assert payload["to_profile"] == "acc2"
    assert payload["reason"] == MCODE_QUOTA_KIND


def test_the_account_the_run_uses_is_the_one_that_was_rotated_to():
    """The rotation moves the backend onto the next account.

    The account is part of the run's environment (``MCODE_PROFILE`` and
    the home that goes with it), so a rotation that did not move it
    would run the next attempt on the account that just ran out.
    """
    from harness.contract import TaskInvocation

    harness = McodeHarness()
    assert harness.profile is None

    harness.use_profile(_profile("acc2"))

    assert harness.profile == "acc2"
    invocation = harness.build_invocation(TaskInvocation(prompt="p"))
    assert invocation.env_delta["MCODE_PROFILE"] == "acc2"


# ---------------------------------------------------------------------------
# 4. The dispatch asks the adapter, and rotates on its answer
# ---------------------------------------------------------------------------


def _refused_result_payload() -> Dict[str, Any]:
    """The canonical payload of a run that refused because it ran out."""
    events = _mcode_events(
        _exec_completed(
            status="failed",
            output="",
            error={
                "category": "runtime",
                "code": "exec.runtime",
                "message": "LLM usage limit reached",
                "retryable": False,
            },
        )
    )

    return events[-1].raw


def test_the_dispatch_turns_the_refusal_into_the_adapters_failure():
    """The dispatch asks the adapter what the refusal means.

    The decision belongs to the adapter: it owns the wording, so it
    owns the reading of it. The dispatch only asks.
    """
    from coding_tool import _mcode_quota_failure

    failure = _mcode_quota_failure(
        McodeHarness(), _refused_result_payload(), "unknown"
    )

    assert failure is not None
    assert isinstance(failure, McodeQuotaFailure)


def test_the_claude_path_is_not_asked_about_a_refusal():
    """A claude run's refusal is not read as a MiniMax account's."""
    from coding_tool import _mcode_quota_failure
    from harness.claude import ClaudeHarness

    failure = _mcode_quota_failure(
        ClaudeHarness(), _refused_result_payload(), "unknown"
    )

    assert failure is None


def test_the_dispatch_rotates_onto_the_next_account(monkeypatch):
    """The dispatch moves the backend and says which account it moved to."""
    import mcode_profiles
    from coding_tool import _rotate_mcode_account

    profiles = [_profile("acc1"), _profile("acc2")]
    monkeypatch.setattr(mcode_profiles, "list_profiles", lambda *a, **k: profiles)
    monkeypatch.setattr(
        mcode_profiles, "load_startup_mapping", lambda *a, **k: {}
    )

    harness = McodeHarness()
    harness.use_profile(_profile("acc1"))
    failure = classify_mcode_quota_failure(
        "LLM usage limit reached", profile="acc1"
    )

    rotated = _rotate_mcode_account(harness, failure)

    assert rotated == "acc2"
    assert harness.profile == "acc2"


def test_the_dispatch_fails_when_no_account_is_left(monkeypatch):
    """The end of the account list is the final answer.

    The dispatch must not fall back into the claude capacity path
    here: that path waits, and there is nothing to wait for.
    """
    import mcode_profiles
    from coding_tool import _rotate_mcode_account

    monkeypatch.setattr(
        mcode_profiles, "list_profiles", lambda *a, **k: [_profile("acc1")]
    )
    monkeypatch.setattr(
        mcode_profiles, "load_startup_mapping", lambda *a, **k: {}
    )

    harness = McodeHarness()
    harness.use_profile(_profile("acc1"))
    failure = classify_mcode_quota_failure(
        "LLM usage limit reached", profile="acc1"
    )

    with pytest.raises(McodeProfileExhausted):
        _rotate_mcode_account(harness, failure)


# ---------------------------------------------------------------------------
# 4. No account left is an explicit failure
# ---------------------------------------------------------------------------


def test_the_last_account_has_no_next_one():
    """The end of the list is a failure, not a silent repeat."""
    with pytest.raises(McodeProfileExhausted) as excinfo:
        rotate_mcode_profile("acc1", [_profile("acc1")])

    assert "acc1" in str(excinfo.value)


def test_no_account_at_all_is_a_failure():
    """An empty list of accounts is a failure too."""
    with pytest.raises(McodeProfileExhausted):
        rotate_mcode_profile("acc1", [])


def test_the_exhausted_rotation_is_not_a_claude_capacity_error():
    """The exhausted rotation is the final answer.

    It derives from ``RuntimeError`` and not from ``coding_tool.ApiError``
    on purpose: the agent catches ``ApiError`` and treats a capacity
    failure as "rotate to another provider and try again", which is
    exactly the loop this failure has to stop.

    And it is not a claude capacity failure either: the rotation ran
    out of MiniMax accounts, and the claude capacity path would park
    a claude provider for minutes to answer a MiniMax account problem.
    """
    from coding_tool import ApiError, is_capacity_error

    with pytest.raises(McodeProfileExhausted) as excinfo:
        rotate_mcode_profile("acc1", [_profile("acc1")])

    assert not isinstance(excinfo.value, ApiError)
    assert isinstance(excinfo.value, RuntimeError)
    assert not is_capacity_error(excinfo.value)


# ---------------------------------------------------------------------------
# 5. The retry after an account rotation carries the task book
# ---------------------------------------------------------------------------
#
# Two paths, two different conversations:
#
# * the **claude** path continues ONE conversation. The retry resumes
#   the session that is already there, so the continuation cue still
#   describes a turn the model can see, and the prompt that made sense
#   in that conversation still makes sense.
# * the **mcode** path moves to ANOTHER ACCOUNT, and an account has its
#   own store: the conversation the refusal happened in is not the
#   conversation the retry runs in. The retry opens a new conversation,
#   which has no history — so the continuation cue describes a
#   conversation that does not exist, and the model is left guessing
#   what the task was.
#
# The retry after a rotation therefore has to carry the TASK BOOK, the
# same way the fresh-session retry of the empty-response path does.

#: The checkout these tests run in — the working root every coding tool
#: built in this file names.
_REPO_ROOT = Path(__file__).resolve().parents[3]

#: The task book the new conversation has to receive.
_TASK_BOOK = "TASK: verify endpoint X"

#: The continuation cue the resumed conversation was sent. It names a
#: previous turn — which is exactly what the new account does not have.
_CONTINUATION_CUE = "Your previous turn was cut off. Continue the task."


def _accounts(count: int) -> List[ProfileBinding]:
    """The accounts this machine has, in the order a rotation may use."""
    return [
        ProfileBinding(name=f"acct-{index}", home=f"/profile/acct-{index}/home")
        for index in range(count)
    ]


def _quota_refusal(profile: str = "acct-0") -> McodeQuotaFailure:
    """The refusal of an account whose budget is gone."""
    return McodeQuotaFailure(
        kind="quota",
        text="LLM usage limit reached",
        profile=profile,
    )


def _mcode_tool(monkeypatch, side_effect, accounts):
    """A tool whose dispatches run on a pool of MiniMax accounts.

    Every dispatch is recorded as ``prompt`` / ``resume`` /
    ``session_id`` — the three things the retry policy is allowed to
    change — and the waits between the accounts are recorded too, so
    the backoff can be asserted without the test waiting for it.
    """
    import time

    import coding_tool
    import mcode_profiles
    from coding_tool import ClaudeCodingTool

    monkeypatch.setattr(
        mcode_profiles, "list_profiles", lambda *a, **k: list(accounts)
    )
    monkeypatch.setattr(
        mcode_profiles, "load_startup_mapping", lambda *a, **k: {}
    )
    monkeypatch.setattr(
        coding_tool, "_HARNESS", McodeHarness(binding=accounts[0])
    )

    tool = ClaudeCodingTool(cwd=str(_REPO_ROOT))
    calls: List[Dict[str, Any]] = []
    waits: List[float] = []

    def _spy(prompt, *args, **kwargs):
        calls.append({
            "prompt": prompt,
            "resume": kwargs.get("resume"),
            "session_id": kwargs.get("session_id"),
        })
        result = side_effect(len(calls), calls[-1])
        # A side effect that *returns* an exception means "raise it".
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(tool, "_run_claude_interactive", _spy)

    def _sleep(seconds=0.0, *args, **kwargs):
        waits.append(seconds)

    monkeypatch.setattr(time, "sleep", _sleep)
    tool._calls = calls
    tool._waits = waits
    return tool


def _resilient(tool, prompt, **overrides):
    """The dispatch, with the arguments every caller of it uses."""
    kwargs = dict(
        session_id="mvs_first",
        resume=True,
        excluded_providers=None,
        total_timeout=30,
        allowed_tools=None,
        scene="verification",
    )
    kwargs.update(overrides)
    return tool._run_interactive_resilient(prompt, "sys", **kwargs)


def test_the_retry_after_a_rotation_carries_the_task_book(monkeypatch):
    """A new account means a new conversation — the task book travels with it.

    The retry used to keep sending the prompt the old conversation was
    sent: a continuation cue that names a previous turn the new account
    cannot see. The model was left guessing what the task was, and a
    model guessing may answer a different question than the one it was
    asked.
    """
    def _side(n, call):
        if n == 1:
            raise _quota_refusal()
        return ("ok", "mvs_rotated", {})

    tool = _mcode_tool(monkeypatch, _side, _accounts(2))
    _resilient(tool, _CONTINUATION_CUE, fresh_prompt=_TASK_BOOK)

    first, second = tool._calls
    assert first["prompt"] == _CONTINUATION_CUE, (
        "the first dispatch sends the prompt it was given"
    )
    assert second["prompt"] == _TASK_BOOK, (
        "the retry after the rotation must carry the original task book: "
        "the new account's conversation has no history, so a continuation "
        "cue leaves the model guessing what the task was"
    )
    assert second["resume"] is False, (
        "the retry opens a new conversation — the old one belongs to the "
        "account that refused"
    )


def test_the_retry_after_a_rotation_keeps_the_task_book_on_the_next_one(monkeypatch):
    """A second refusal rotates again — and the task book travels again.

    The rotation is not a one-off: every account in the pool can refuse,
    and every one of those refusals moves the dispatch onto a
    conversation that has no history.
    """
    def _side(n, call):
        if n <= 2:
            raise _quota_refusal(profile=f"acct-{n - 1}")
        return ("ok", "mvs_rotated", {})

    tool = _mcode_tool(monkeypatch, _side, _accounts(3))
    _resilient(tool, _CONTINUATION_CUE, fresh_prompt=_TASK_BOOK)

    assert len(tool._calls) == 3
    for call in tool._calls[1:]:
        assert call["prompt"] == _TASK_BOOK, (
            "every retry after a rotation carries the task book, not the "
            "cue the conversation that refused was sent"
        )
        assert call["resume"] is False


def test_the_quota_retry_has_a_written_down_budget(monkeypatch):
    """The bound is a decision of this policy, not an accident of the machine.

    The bound used to be "until the account pool runs out", which is a
    property of the machine rather than of the retry policy. The pool on
    this machine and the pool on the next one differ, so the same
    refusal could be retried twice or twenty times.
    """
    from coding_tool import ClaudeCodingTool

    tool = _mcode_tool(
        monkeypatch, lambda n, call: _quota_refusal(), _accounts(5)
    )

    with pytest.raises(McodeQuotaFailure):
        _resilient(tool, _CONTINUATION_CUE, fresh_prompt=_TASK_BOOK)

    assert len(tool._calls) == 1 + ClaudeCodingTool.MAX_MCODE_QUOTA_RETRIES, (
        "the quota retry is bounded by MAX_MCODE_QUOTA_RETRIES"
    )


def test_the_quota_retry_waits_between_the_accounts(monkeypatch):
    """The wait between two accounts is written down too.

    Symmetric with the empty-response retry, which waits before its
    next attempt: a retry that fires the instant the refusal came back
    asks the next account for the same thing at the same moment.
    """
    from coding_tool import ClaudeCodingTool

    def _side(n, call):
        if n == 1:
            raise _quota_refusal()
        return ("ok", "mvs_rotated", {})

    tool = _mcode_tool(monkeypatch, _side, _accounts(2))
    _resilient(tool, _CONTINUATION_CUE, fresh_prompt=_TASK_BOOK)

    assert tool._waits == [ClaudeCodingTool.MCODE_QUOTA_RETRY_BACKOFF_SEC], (
        "the retry waits the quota backoff before it runs on the next "
        "account"
    )


def test_the_rotation_still_fails_when_no_account_is_left(monkeypatch):
    """An empty account pool is still an explicit failure.

    The budget above is a bound on the retries; it is not a way of
    turning "there is no account left" into a silent repeat.
    """
    tool = _mcode_tool(
        monkeypatch, lambda n, call: _quota_refusal(), _accounts(1)
    )

    with pytest.raises(McodeProfileExhausted):
        _resilient(tool, _CONTINUATION_CUE, fresh_prompt=_TASK_BOOK)


def test_the_claude_path_is_not_touched_by_the_rotation(monkeypatch):
    """The claude path continues one conversation — its prompt is its own.

    The empty-response retry is not the rotation path: the session it
    opens is fresh, but the dispatch never moved to another account, so
    the prompt the caller gave is still the prompt to send unless the
    caller supplied a task book for the fresh session.
    """
    from coding_tool import EmptyResponseError

    def _side(n, call):
        if n == 1:
            raise EmptyResponseError(
                "empty #1", provider="Vendor A Pro", returncode=0
            )
        return ("ok", call["session_id"], {})

    tool = _mcode_tool(monkeypatch, _side, _accounts(2))
    _resilient(tool, "the task book itself")

    first, second = tool._calls
    assert first["prompt"] == "the task book itself"
    assert second["prompt"] == "the task book itself", (
        "without a task book the empty-response retry keeps sending the "
        "caller's prompt, exactly as before"
    )
    assert second["resume"] is False


def test_the_two_paths_are_named_in_the_code():
    """The difference between the two paths is written down, not implied.

    A retry policy that keeps "which conversation is this?" in its head
    is a policy nobody can check: the two paths look the same in the
    code until the moment they are not.
    """
    import inspect

    from coding_tool import ClaudeCodingTool

    doc = inspect.getdoc(ClaudeCodingTool._run_interactive_resilient) or ""

    assert "rotation" in doc.lower(), (
        "the docstring has to name the account rotation: it is the path "
        "that moves the dispatch onto another conversation"
    )
    assert "task book" in doc.lower(), (
        "the docstring has to name the task book: it is what a "
        "conversation without history has to be given"
    )


# ---------------------------------------------------------------------------
# 6. The production call site: the format retry carries the task book
# ---------------------------------------------------------------------------
#
# The retry policy above is only half of the contract. The other half is
# the CALL SITE: the dispatch that follows an unparseable answer sends a
# rewritten hint -- "your last reply could not be parsed, answer with a
# JSON object" -- and that hint only makes sense inside the conversation
# it was written for.
#
# A retry that stays in that conversation is fine: the model can still
# see the turn the hint refers to. A retry that moves to another
# conversation is not: an mcode account that runs out of budget rotates
# the dispatch onto another account, and that account keeps its OWN
# conversations -- the one the hint was written for does not exist there.
# The hint then names a turn the new conversation does not have, and the
# model is left guessing what the task was.
#
# The call site therefore hands the shared retry layer BOTH prompts: the
# hint for the conversation that is still there, and the original task
# book for a conversation that is not.


#: The task book the JSON query was asked to do.
_FORMAT_RETRY_TASK_BOOK = "TASK BOOK: repair the failing verification point."


def _unparseable_then_refused(n, call):
    """The answers of a run whose format retry moves to another account.

    The first answer is prose, so the format retry is dispatched. The
    second answer is refused -- the account has no budget left -- so the
    retry rotates onto another account, whose conversation has no
    history. The third answer is the JSON the caller asked for.
    """
    if n == 1:
        return ("this answer is not a JSON object", None, {})
    if n == 2:
        raise _quota_refusal()
    return ("{}", None, {})


def test_the_format_retry_carries_the_task_book_onto_another_account(monkeypatch):
    """A retry that lands in another conversation is given the whole task.

    The format retry sends a rewritten hint, and that hint only makes
    sense inside the conversation it was written for. An mcode account
    that runs out of budget rotates the dispatch onto another account,
    and that account keeps its own conversations: the hint names a turn
    the new conversation does not have, so the model is left guessing
    what the task was.
    """
    tool = _mcode_tool(monkeypatch, _unparseable_then_refused, _accounts(2))
    tool.query_json(_FORMAT_RETRY_TASK_BOOK)

    assert len(tool._calls) >= 3, (
        "the format retry was never dispatched: %r" % (tool._calls,)
    )
    rotated = tool._calls[2]
    assert rotated["resume"] is False, (
        "the retry after the rotation opens a new conversation -- the old "
        "one belongs to the account that refused"
    )
    assert _FORMAT_RETRY_TASK_BOOK in rotated["prompt"], (
        "the retry after the account rotation has to carry the original "
        "task book: the new account's conversation has no history, so the "
        "rewritten hint leaves the model guessing what the task was"
    )


def test_the_format_retry_in_the_same_conversation_still_sends_the_hint(monkeypatch):
    """The retry that stays in the conversation keeps the hint, not the book.

    The same-conversation retry keeps its old behaviour: that
    conversation holds the turn the hint refers to, so the hint is the
    right thing to send -- and the whole task book would be paid for
    twice.
    """
    def _side(n, call):
        if n == 1:
            return ("this answer is not a JSON object", None, {})
        return ("{}", None, {})

    tool = _mcode_tool(monkeypatch, _side, _accounts(2))
    tool.query_json(_FORMAT_RETRY_TASK_BOOK)

    first, hint = tool._calls[0], tool._calls[1]
    assert hint["resume"] is True, (
        "the format retry continues the conversation the first answer came "
        "from"
    )
    assert hint["session_id"] == first["session_id"], (
        "the format retry resumes the very session the first answer came "
        "from"
    )
    assert _FORMAT_RETRY_TASK_BOOK not in hint["prompt"], (
        "the retry that stays in the conversation sends the hint: that "
        "conversation already holds the task, and re-sending the whole "
        "book would pay for it twice"
    )


def test_the_call_site_says_which_prompt_is_which():
    """The difference between the two prompts is written down where it is used.

    A call site that hands over a prompt without saying what it is
    cannot be checked: the next reader has to guess whether the prompt
    is the task book or the hint, and the two behave differently.
    """
    import inspect

    from coding_tool import ClaudeCodingTool

    source = inspect.getsource(ClaudeCodingTool._query_json_internal)

    assert "task book" in source.lower(), (
        "the format-retry dispatch has to name the original task book in "
        "prose: it hands a different prompt than the one it sends into the "
        "conversation that is still there, and that difference is what makes "
        "the retry correct on another account"
    )


# ---------------------------------------------------------------------------
# 7. The resume path answers a MiniMax refusal like the direct path does
# ---------------------------------------------------------------------------
#
# The resume path is the provider-switch path: the previous attempt died
# on one provider and this one runs on another. Two of the failures it
# can meet are MiniMax ACCOUNT failures, and neither of them is the
# claude capacity failure:
#
# * the pool ran out -- there is no account left to run on. That is the
#   final answer. The fresh-session fallback must not answer it with a
#   second dispatch: the binding never moved, so that dispatch runs on
#   the very account that has just refused.
# * an account refused because its budget is gone. The answer is
#   another account, not another minute: the dispatch moves onto the
#   next account, and the work travels with it, because the next
#   account keeps its OWN conversations and the one that refused is not
#   there.
#
# The two paths answer the same refusal, so they record it the same way:
# one event, one implementation.

#: The session the previous attempt left off on.
_PREV_SESSION_ID = "mvs_previous"


def _resume(tool, **overrides):
    """The provider-switch entry point, as the caller invokes it."""
    kwargs = dict(
        prev_session_id=_PREV_SESSION_ID,
        resume_prompt=_CONTINUATION_CUE,
        fresh_prompt=_TASK_BOOK,
        system_instruction=None,
        excluded_providers=None,
        total_timeout=30,
        allowed_tools=None,
        scene="verification",
    )
    kwargs.update(overrides)
    return tool._resume_or_fresh_session(**kwargs)


class _AuditLog:
    """The execution logger, reduced to the events it records."""

    def __init__(self) -> None:
        self.events: List[Dict[str, Any]] = []

    def _record(self, event: str, message: str, data=None) -> None:
        self.events.append({"event": event, "data": dict(data or {})})

    def info(self, event, message, data=None):
        self._record(event, message, data)

    def warning(self, event, message, data=None):
        self._record(event, message, data)

    def debug(self, event, message, data=None):
        self._record(event, message, data)

    def error(self, event, message, data=None):
        self._record(event, message, data)

    def rotations(self) -> List[Dict[str, Any]]:
        """The account rotations this log recorded."""
        return [
            entry
            for entry in self.events
            if entry["event"] == "coding_mcode_account_rotation"
        ]


def test_the_resume_path_does_not_dispatch_again_on_an_exhausted_account(monkeypatch):
    """An empty pool is the final answer, not a failed resume.

    The fresh-session fallback answers "the resume did not work". For
    an exhausted pool that answer is a second dispatch -- and the
    binding never moved, so the work is sent again to the very account
    that has just refused. The caller is told "the resume failed"
    rather than "there is no MiniMax account left".
    """
    tool = _mcode_tool(
        monkeypatch, lambda n, call: _quota_refusal(), _accounts(2)
    )
    tool.current_call_provider = "MiniMax"
    dispatches: List[Dict[str, Any]] = []

    def _refusing(prompt, *args, **kwargs):
        dispatches.append({"prompt": prompt})
        raise McodeProfileExhausted(
            tried=["acct-0", "acct-1"], current="acct-1"
        )

    monkeypatch.setattr(tool, "_run_interactive_resilient", _refusing)

    with pytest.raises(McodeProfileExhausted):
        _resume(tool)

    assert len(dispatches) == 1, (
        "the resume path answered an exhausted account with %d dispatches: "
        "the fresh-session fallback re-sends the work to the very account "
        "that has just refused" % len(dispatches)
    )


def test_the_resume_path_rotates_onto_the_next_account(monkeypatch):
    """A refused account is answered with another account.

    The account that ran out is not the provider: the answer is another
    account rather than another minute, and the fresh-session fallback
    would have re-sent the work to the account whose budget is gone.

    The retry opens a new conversation -- the next account keeps its
    own -- so the task book travels with it, the same way it travels
    after the direct path's rotation.
    """
    import coding_tool

    tool = _mcode_tool(
        monkeypatch, lambda n, call: ("ok", "mvs_x", {}), _accounts(2)
    )
    tool.current_call_provider = "MiniMax"
    dispatches: List[Dict[str, Any]] = []

    def _refusing_first(prompt, *args, **kwargs):
        dispatches.append({
            "prompt": prompt,
            "resume": kwargs.get("resume"),
            "session_id": kwargs.get("session_id"),
        })
        if len(dispatches) == 1:
            raise _quota_refusal(profile="acct-0")
        return ("ok", "mvs_rotated")

    monkeypatch.setattr(tool, "_run_interactive_resilient", _refusing_first)

    text, sid = _resume(tool)

    assert len(dispatches) == 2, (
        "the refusal has to be answered with one rotation onto the next "
        "account, not with a repeat of the account that refused: %r"
        % (dispatches,)
    )
    first, second = dispatches

    assert first["prompt"] == _CONTINUATION_CUE, (
        "the resume is sent the prompt it was given"
    )
    assert second["prompt"] == _TASK_BOOK, (
        "the retry after the rotation must carry the original task book: "
        "the next account's conversation has no history, so a continuation "
        "cue leaves the model guessing what the task was"
    )
    assert second["resume"] is False, (
        "the retry opens a new conversation -- the old one belongs to the "
        "account that refused"
    )
    assert second["session_id"] != _PREV_SESSION_ID, (
        "the retry is a fresh session: a new id, never a resume"
    )
    assert coding_tool.current_harness().profile == "acct-1", (
        "the dispatch has to move onto the next account: re-sending the "
        "work to the account whose budget is gone answers nothing"
    )
    assert text == "ok"


def test_the_resume_path_names_the_account_that_is_missing(monkeypatch):
    """No account left is an explicit failure, and it names the account.

    The acceptance is that the run ends with a failure that says WHICH
    account is missing -- not with a silent repeat of the account that
    has already refused.
    """
    tool = _mcode_tool(
        monkeypatch, lambda n, call: ("ok", "mvs_x", {}), _accounts(1)
    )
    tool.current_call_provider = "MiniMax"
    dispatches: List[Dict[str, Any]] = []

    def _refusing(prompt, *args, **kwargs):
        dispatches.append({"prompt": prompt})
        raise _quota_refusal(profile="acct-0")

    monkeypatch.setattr(tool, "_run_interactive_resilient", _refusing)

    with pytest.raises(McodeProfileExhausted) as excinfo:
        _resume(tool)

    assert "acct-0" in str(excinfo.value), (
        "the failure has to name the account that is missing: %r"
        % str(excinfo.value)
    )
    assert len(dispatches) == 1, (
        "the work must not be sent again to the account that has already "
        "refused: %r" % (dispatches,)
    )


def test_both_paths_record_the_rotation_in_the_same_event(monkeypatch):
    """One event, one shape -- the two paths cannot drift apart.

    The audit event is the answer to "which account ran this". The
    direct path and the resume path answer the same refusal, so they
    have to record it the same way: the same event name and the same
    fields, or the two trails cannot be read together.
    """
    audit = _AuditLog()
    tool = _mcode_tool(
        monkeypatch,
        lambda n, call: (
            _quota_refusal() if n == 1 else ("ok", "mvs_x", {})
        ),
        _accounts(3),
    )
    tool.logger = audit
    _resilient(tool, _CONTINUATION_CUE, fresh_prompt=_TASK_BOOK)

    resumed_audit = _AuditLog()
    resumed_tool = _mcode_tool(
        monkeypatch, lambda n, call: ("ok", "mvs_x", {}), _accounts(3)
    )
    resumed_tool.logger = resumed_audit
    resumed_tool.current_call_provider = "MiniMax"
    dispatches: List[Dict[str, Any]] = []

    def _refusing_first(prompt, *args, **kwargs):
        dispatches.append({"prompt": prompt})
        if len(dispatches) == 1:
            raise _quota_refusal(profile="acct-0")
        return ("ok", "mvs_rotated")

    monkeypatch.setattr(
        resumed_tool, "_run_interactive_resilient", _refusing_first
    )
    _resume(resumed_tool)

    direct = audit.rotations()
    resumed = resumed_audit.rotations()

    assert direct, "the direct path records no rotation at all"
    assert resumed, "the resume path records no rotation at all"
    assert direct[0]["event"] == resumed[0]["event"], (
        "the two paths record different events: %r and %r"
        % (direct[0]["event"], resumed[0]["event"])
    )
    assert direct[0]["event"] == "coding_mcode_account_rotation"
    assert set(direct[0]["data"]) == set(resumed[0]["data"]), (
        "the two paths record the same event with different fields: %r "
        "and %r" % (direct[0]["data"], resumed[0]["data"])
    )
    assert {"from_profile", "to_profile", "reason"} <= set(direct[0]["data"]), (
        "the rotation event has to say which account it moved from, which "
        "account it moved to and why: %r" % (direct[0]["data"],)
    )


def test_the_rotation_event_is_written_down_in_one_place():
    """One implementation, so the two paths cannot drift apart.

    Two copies of the audit event are two answers to "which account ran
    this", and the second one is the one that drifts. The event name
    therefore appears in the module exactly once: the helper both paths
    call.
    """
    import inspect

    import coding_tool

    source = inspect.getsource(coding_tool)

    assert source.count('"coding_mcode_account_rotation"') == 1, (
        "the rotation event must be produced by ONE place in the module: "
        "the direct path and the resume path call the same helper, so the "
        "event cannot grow a second, drifting copy"
    )
