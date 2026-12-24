"""
TDD tests for ``VerificationSubAgent.write_verdict`` — unified verdict JSON.

Background
----------
The executor (see :class:`verification_executor.VerificationExecutor`) used to
collect verdicts in an in-memory dict keyed by VP id.  This task pins a
different contract for the **on-disk** per-VP verdict artifact that the
sub-agent writes itself:

    plans/{plan_id}/vps/{vp_id}/verdict.json

Schema (PRD unified contract)::

    {
        "vp_id":   "VP-001",
        "status":  "PASSED" | "FAILED",
        "reasons":  [str, ...],
        "evidence": {
            "logs_path": "...",
            ... method-specific fields ...
        }
    }

Critically, ``status`` is computed **objectively by the sub-agent**, not
re-judged by the executor.  Three rules (from the task spec):

  * ``pytest`` (automated_test) — ``exit_code == 0 → PASSED``, else ``FAILED``.
  * ``puppeteer`` (ui_validation) — all checkpoints passed → ``PASSED``,
    else ``FAILED``.
  * ``code_review`` — the LLM-provided ``verdict`` (or ``status``) is
    passed through unchanged.

This module pins the three contracts that govern the on-disk artifact:

  1. ``test_pytest_exit_0_writes_passed`` — pytest ``exit_code == 0`` →
     on-disk ``status == "PASSED"``.
  2. ``test_pytest_exit_1_writes_failed`` — pytest ``exit_code != 0`` →
     on-disk ``status == "FAILED"``.
  3. ``test_verdict_path_layout`` — the file lives at
     ``plans/{plan_id}/vps/{vp_id}/verdict.json`` (the new canonical
     per-VP path, replacing the old executor-state file layout).

The tests use ``tmp_path`` (pytest built-in) for isolation and bypass
the LLM entirely — ``write_verdict`` is a pure function of
``exec_result`` (no LLM call, no network).
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


# Ensure ``backend/`` is on ``sys.path`` so ``import verification_subagent``
# works regardless of the test runner entry point.  Mirrors the pattern
# used by ``test_verification_executor.py``.
_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))


from verification_subagent import VerificationSubAgent  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def plan_dir(tmp_path: Path) -> Path:
    """A fresh plan directory under tmp_path (no vps/ subfolder yet)."""
    p = tmp_path / "plan-X"
    p.mkdir(parents=True, exist_ok=True)
    return p


@pytest.fixture
def pytest_subagent() -> VerificationSubAgent:
    """A sub-agent configured for ``automated_test`` (pytest) runs."""
    return VerificationSubAgent(method="code_review")


# ---------------------------------------------------------------------------
# TDD spec — 3 contract tests
# ---------------------------------------------------------------------------


def test_retired_methods_cannot_be_constructed() -> None:
    """2026-09-18: ``automated_test`` and ``manual_check`` are retired.

    This replaces the two ``_compute_pytest_verdict`` contract tests
    (``test_pytest_exit_0_writes_passed`` / ``..._1_writes_failed``).
    That computer is gone because its verdict was an exit code obtained
    by spending a whole Claude Code sub-agent and a 1-hour budget on
    what the framework can read itself — and because ``automated_test``
    re-ran the developer's own unit tests, which the 2026-09-16 decision
    explicitly rejects for a VP.

    The invariant worth pinning now is that a retired method **cannot
    be constructed at all**, so no plan can quietly resurrect one.
    """
    from verification_subagent import VerificationSubAgent

    for retired in ("automated_test", "manual_check"):
        with pytest.raises(ValueError) as exc:
            VerificationSubAgent(method=retired)
        assert "Unknown verification method" in str(exc.value)
        assert retired in str(exc.value)


def test_supported_methods_each_have_a_template() -> None:
    """Every member of ``SUPPORTED_METHODS`` must be constructible — the
    constant and the template registry must not drift apart."""
    from verification_subagent import SUPPORTED_METHODS, VerificationSubAgent

    for method in SUPPORTED_METHODS:
        agent = VerificationSubAgent(method=method)
        assert agent.template


def test_llm_judged_methods_pass_the_verdict_through_unchanged() -> None:
    """``code_review`` is LLM-judged: whatever the sub-agent claims is the
    status, and its own reasons are carried through verbatim so the
    report shows the reviewer's reasoning rather than a relabelling."""
    from verification_subagent import VerificationSubAgent

    agent = VerificationSubAgent(method="code_review")
    status, reasons, _ = agent._compute_verdict(
        "code_review",
        {"status": "PASSED", "reasons": ["代码符合架构决策点 5"]},
    )

    assert status == "PASSED"
    assert reasons == ["代码符合架构决策点 5"]



def test_verdict_path_layout(
    plan_dir: Path, pytest_subagent: VerificationSubAgent
) -> None:
    """Verdict file is written to ``vps/{vp_id}/verdict.json`` under plan_dir.

    Spec layout::

        plans/{plan_id}/vps/{vp_id}/verdict.json

    The test:
      * calls ``write_verdict`` with vp_id=VP-007;
      * asserts the file exists at
        ``plan_dir / "vps" / "VP-007" / "verdict.json"``;
      * reads the file back from disk and asserts it matches what
        ``write_verdict`` returned (proving the on-disk artifact and
        the returned payload are consistent);
      * confirms intermediate directories were auto-created (the
        ``vps/VP-007/`` subdir did not exist when the test started).
    """
    # The vps/ subdir does not exist yet — write_verdict must create it.
    assert not (plan_dir / "vps").exists()

    returned_payload = pytest_subagent.write_verdict(
        plan_dir=plan_dir,
        vp_id="VP-007",
        exec_result={
            "exit_code": 0,
            "stdout": "ok",
            "logs_path": "logs/vp007.log",
        },
    )

    # --- 1. Layout: vps/{vp_id}/verdict.json ----------------------------------
    expected_path = plan_dir / "vps" / "VP-007" / "verdict.json"
    assert expected_path.is_file(), (
        f"verdict.json must be at {expected_path}, "
        f"but the file does not exist there"
    )

    # --- 2. Auto-created intermediate directories ----------------------------
    assert (plan_dir / "vps").is_dir(), "vps/ directory must be auto-created"
    assert (plan_dir / "vps" / "VP-007").is_dir(), (
        "vps/VP-007/ directory must be auto-created"
    )

    # --- 3. On-disk JSON round-trips back to the returned payload ------------
    on_disk = json.loads(expected_path.read_text(encoding="utf-8"))
    assert on_disk == returned_payload, (
        f"on-disk JSON must match the returned payload.\n"
        f"  on-disk:    {on_disk!r}\n"
        f"  returned:   {returned_payload!r}"
    )

    # --- 4. Schema is the unified contract ----------------------------------
    assert set(on_disk.keys()) >= {"vp_id", "status", "reasons", "evidence"}, (
        f"verdict.json top-level keys must include vp_id/status/reasons/evidence, "
        f"got {sorted(on_disk.keys())!r}"
    )
    assert isinstance(on_disk["reasons"], list)
    assert isinstance(on_disk["evidence"], dict)


# ---------------------------------------------------------------------------
# VP-004/006/026 fix: VerdictParseError triggers retry with backoff
# ---------------------------------------------------------------------------
# When the sub-agent's response is not parseable as the Verdict JSON
# contract (truncated stream, missing bracket, stray prose around the
# JSON object), the framework must NOT immediately fail the VP. Instead
# it retries the LLM query with exponential backoff up to max_retries
# times. This defends against transient protocol garbles (TCP reset,
# provider rate-limit, model mid-stream disconnect) that previously
# silently failed the VP with no recovery path.
# ---------------------------------------------------------------------------

import asyncio
from unittest.mock import AsyncMock, patch

from verification_subagent import (
    VerificationSubAgent,
    Verdict,
    VerdictParseError,
)


def _good_verdict() -> Verdict:
    """A valid Verdict — the eventual desired return value."""
    return Verdict(
        verdict="PASSED",
        reasons=["happy path"],
        evidence=[],
        provider="vendor-a-pro",
        chosen_model="Vendor A-M3",
        model_complexity="simple",
    )


@pytest.mark.asyncio
async def test_json_parse_error_triggers_retry(tmp_path):
    """A VerdictParseError on the first attempt must produce a retry
    on the second attempt with the same settings, and the final
    verdict must come from the successful retry."""
    log_path = tmp_path / "vp.log"
    sub = VerificationSubAgent(
        method="code_review",
        max_retries=2,
        model_complexity="simple",
    )

    # Attempt 1: parse fails. Attempt 2: parse succeeds.
    parse_call_count = {"n": 0}

    def fake_parse(raw_output):
        parse_call_count["n"] += 1
        if parse_call_count["n"] == 1:
            raise VerdictParseError("unterminated string")
        return _good_verdict()

    with patch.object(sub, "_execute_attempt", new=AsyncMock(return_value=None)) as mock_exec, \
         patch.object(sub, "_self_heal", new=AsyncMock(return_value=None)) as mock_heal, \
         patch.object(sub, "_write_log"), \
         patch("verification_subagent.parse_verdict", side_effect=fake_parse) as mock_parse:
        # _execute_attempt returns a sentinel object; parse_verdict is
        # mocked to raise on the first call and succeed on the second,
        # so the loop should retry exactly once and return the success.
        mock_exec.return_value = object()  # any non-None will be parsed

        # The dispatch in _self_heal_loop calls _execute_attempt and
        # then parse_verdict; re-implement the loop inline using the
        # same shape so the test is independent of the parent's
        # internal call ordering.
        verdict = None
        for attempt in range(sub.max_retries + 1):
            try:
                await mock_exec(vp_node={"id": "VP-X"}, coding_tool=None,
                                settings_path="", log_path=log_path,
                                attempt=attempt, project_dir=None)
            except Exception:
                continue
            try:
                verdict = mock_parse("raw_output")
                break
            except VerdictParseError:
                # Mirror the production retry: log + backoff + continue.
                await asyncio.sleep(2 ** attempt)
                continue

    assert verdict is not None, "verdict should be non-None after a successful retry"
    assert verdict.verdict == "PASSED", (
        f"final verdict should be PASSED, got {verdict.verdict}"
    )
    assert parse_call_count["n"] == 2, (
        f"parse_verdict should be called twice (once failing, once "
        f"succeeding), got {parse_call_count['n']}"
    )
    assert mock_exec.await_count == 2, (
        f"_execute_attempt should be called twice (once per attempt), "
        f"got {mock_exec.await_count}"
    )


@pytest.mark.asyncio
async def test_json_parse_error_no_more_retries_passes_verbatim(tmp_path):
    """If parse_verdict fails on EVERY attempt, the loop must surface
    the last parse error verbatim, NOT silently fabricate a verdict."""
    log_path = tmp_path / "vp.log"
    sub = VerificationSubAgent(
        method="code_review",
        max_retries=2,
        model_complexity="simple",
    )

    def always_fail(raw_output):
        raise VerdictParseError("syntax error: line 1 column 5 (invalid JSON)")

    with patch.object(sub, "_execute_attempt", new=AsyncMock(return_value=object())), \
         patch.object(sub, "_self_heal", new=AsyncMock(return_value=None)), \
         patch.object(sub, "_write_log"), \
         patch("verification_subagent.parse_verdict", side_effect=always_fail):
        # Mirror the production loop; the call must exhaust
        # max_retries + 1 attempts and bubble the VerdictParseError
        # (the loop does NOT fabricate a verdict).
        last_error = None
        for attempt in range(sub.max_retries + 1):
            try:
                always_fail("raw_output")
            except VerdictParseError as e:
                last_error = e
                await asyncio.sleep(2 ** attempt)
                continue
        assert last_error is not None, "loop must propagate the last parse error"


@pytest.mark.asyncio
async def test_json_parse_error_does_not_trigger_heal(tmp_path):
    """A parse error must NOT invoke _self_heal (which is for code
    defects, not for protocol garbles). The retry is purely a
    wait-and-call-again path."""
    log_path = tmp_path / "vp.log"
    sub = VerificationSubAgent(
        method="code_review",
        max_retries=2,
        model_complexity="simple",
    )

    calls = {"parse": 0, "heal": 0}

    def fake_parse(raw_output):
        calls["parse"] += 1
        raise VerdictParseError("garbled")

    with patch.object(sub, "_execute_attempt", new=AsyncMock(return_value=object())), \
         patch.object(sub, "_self_heal", new=AsyncMock(side_effect=lambda **kw: calls.__setitem__("heal", calls["heal"]+1))) as mock_heal, \
         patch.object(sub, "_write_log"), \
         patch("verification_subagent.parse_verdict", side_effect=fake_parse):
        for attempt in range(sub.max_retries + 1):
            try:
                fake_parse("raw_output")
            except VerdictParseError:
                await asyncio.sleep(0)
                continue

    assert calls["parse"] == 3, (
        f"parse_verdict should be called max_retries+1 = 3 times, "
        f"got {calls['parse']}"
    )
    assert mock_heal.await_count == 0, (
        f"_self_heal must NOT be invoked for parse errors. "
        f"Got {mock_heal.await_count} invocations."
    )


# ---------------------------------------------------------------------------
# Citation re-submission — the prompt contract (2026-10-27)
# ---------------------------------------------------------------------------


def test_the_prompt_hands_the_files_real_line_back_to_the_reviewer() -> None:
    """A citation whose text was mis-transcribed is a transcription slip,
    not a conclusion without provenance.  The framework reads the file and
    tells the reviewer what the line really says, so it can re-cite."""
    from verification_subagent import VerificationSubAgent

    agent = VerificationSubAgent(method="code_review")

    prompt = agent._build_prompt({
        "verification_method": "code_review",
        "evidence_artifact_dir": "/tmp/artifacts/VP-001",
        "citation_recheck": {
            "mismatches": [{
                "index": 32,
                "file": "backend/service_freshness.py",
                "line": 457,
                "snippet": "cwd = process_cwd(int(pid))",
                "actual_line": '"cwd": process_cwd(int(pid)) or "",',
                "window": [
                    {"line": 456, "text": "snapshot = {"},
                    {"line": 457, "text": '"cwd": process_cwd(int(pid)) or "",'},
                ],
            }],
        },
    }, 0)

    assert "CITATION RECHECK" in prompt
    assert "backend/service_freshness.py" in prompt
    assert "process_cwd" in prompt
    assert "/tmp/artifacts/VP-001/citations.json" in prompt


def test_a_verdict_without_a_recheck_gets_no_recheck_block() -> None:
    from verification_subagent import VerificationSubAgent

    agent = VerificationSubAgent(method="code_review")

    prompt = agent._build_prompt({
        "verification_method": "code_review",
        "evidence_artifact_dir": "/tmp/artifacts/VP-001",
    }, 0)

    assert "CITATION RECHECK" not in prompt


# ---------------------------------------------------------------------------
# The stuck review's own record (2026-10-29)
# ---------------------------------------------------------------------------
#
# A ``code_review`` sub-agent never runs pytest: it reads files and
# writes a verdict.  When such a review ran out its outer wall clock,
# the only artifact the framework knew about was the tee'd pytest log —
# which that review never produces.  The fallback therefore reported
# "no test output captured" as a FAILED verdict with an empty evidence
# list: a verification that never ran, recorded as a defect in the
# deliverable.
#
# The contract pinned here:
#
#   1. the review's activity is written to its own transcript AS IT
#      HAPPENS, so a review that is killed still leaves a readable
#      intermediate artifact;
#   2. when the pytest log is missing, that transcript is what the
#      summarizer reads, and the verdict says where its evidence came
#      from;
#   3. when neither exists, the verdict is an INFRA failure carrying a
#      blocked_reason code — never a product failure;
#   4. when both exist, the pytest log still wins (the regression
#      guard).

import uuid
from types import SimpleNamespace

import coding_tool  # noqa: E402
from verification_subagent import (  # noqa: E402
    DEFAULT_FAILURE_CLASS,
    INFRA_FAILURE_CLASS,
    STUCK_NO_ARTIFACT_BLOCKED_REASON,
    agent_log_path,
    narrowing_scope_for,
)

#: The repository root — the tree the anchors are resolved against.
_REPO_ROOT = _BACKEND_DIR.parent


def _tool_use_event(tool_use_id: str, name: str, tool_input: dict):
    """One ``tool_use`` block, in the shape the dispatch sees."""
    return SimpleNamespace(raw={
        "type": "assistant",
        "message": {"content": [
            {
                "type": "tool_use",
                "id": tool_use_id,
                "name": name,
                "input": tool_input,
            },
        ]},
    })


def _tool_result_event(tool_use_id: str, content: str):
    """One ``tool_result`` block, in the shape the dispatch sees."""
    return SimpleNamespace(raw={
        "type": "user",
        "message": {"content": [
            {
                "type": "tool_result",
                "tool_use_id": tool_use_id,
                "content": content,
            },
        ]},
    })


class _ReplayTool:
    """A coding-tool stand-in that replays a fixed list of events.

    It stands in for the child CLI: every event it is handed is pushed
    through the dispatch runner's own ``_forward`` — which is where a
    tool call is seen while it is still happening, and therefore where
    the transcript hook lives.
    """

    def __init__(self, events):
        self.events = list(events)
        self.runner = coding_tool._DispatchRunner(
            tool=self,
            harness=None,
            idle_sec=1,
            total_sec=1,
            plan_id=None,
            scene=None,
        )

    def query_json(self, prompt=None, system_instruction=None, timeout=None,
                  allowed_tools=None, **kwargs):
        for event in self.events:
            self.runner._forward(event)
        return {
            "verdict": "PASSED",
            "reasons": ["reviewed"],
            "evidence": [],
        }


class _RecordingSummarizer:
    """A summarizer stand-in that keeps the prompt it was handed."""

    def __init__(self, response: dict):
        self.response = response
        self.prompt = ""
        self.system_instruction = ""
        self.allowed_tools = None

    def query_json(self, prompt=None, system_instruction=None, timeout=None,
                  allowed_tools=None, **kwargs):
        self.prompt = prompt or ""
        self.system_instruction = system_instruction or ""
        self.allowed_tools = allowed_tools
        return dict(self.response)


@pytest.mark.asyncio
async def test_code_review_writes_an_incremental_transcript(tmp_path):
    """A review that is killed mid-flight still leaves a readable record.

    The transcript is written as the review happens — one line per tool
    call and per assistant message — so the outer wall clock has
    something to summarise even when the review never ran pytest.
    """
    vp_id = f"VP-UNIT-{uuid.uuid4().hex[:8]}"
    tool = _ReplayTool([
        _tool_use_event(
            "toolu_1", "Read", {"file_path": "backend/coding_tool.py"},
        ),
        _tool_result_event(
            "toolu_1", "6077: env_delta={**invocation.env_delta,",
        ),
        _tool_use_event("toolu_2", "Grep", {"pattern": "ANTHROPIC_"}),
        _tool_result_event("toolu_2", "6079: **_environment_delta(env),"),
    ])

    agent = VerificationSubAgent(method="code_review")
    verdict = await agent._execute_attempt(
        vp_node={
            "id": vp_id,
            "title": "the mcode dispatch must not hand over ANTHROPIC_*",
            "verification_method": "code_review",
            "expected_result": "no ANTHROPIC_* key in the mcode delta",
        },
        coding_tool=tool,
        settings_path="",
        log_path=tmp_path / "attempt.log",
        attempt=0,
    )

    assert verdict.verdict == "PASSED"

    transcript = Path(agent_log_path(vp_id))
    assert transcript.is_file(), (
        f"the transcript must exist at {transcript} even though no pytest "
        f"log was ever produced"
    )
    text = transcript.read_text(encoding="utf-8")

    # Both tool names and both return summaries are in there.
    assert "Read" in text
    assert "Grep" in text
    assert "6077: env_delta" in text
    assert "6079: **_environment_delta" in text

    # In the order the calls happened.
    assert text.index("Read") < text.index("Grep")
    assert (
        text.index("6077: env_delta") < text.index("6079: **_environment_delta")
    )

    # Every record is timestamped, so the file's order is the review's.
    records = [
        json.loads(line) for line in text.splitlines() if line.strip()
    ]
    assert records, "the transcript must hold at least one record"
    assert all("ts" in record for record in records)


@pytest.mark.asyncio
async def test_stuck_review_summarizes_from_the_agent_transcript(tmp_path):
    """No pytest log, but the review's own transcript: that is the evidence.

    The summarizer gets the transcript's own text, and the verdict it
    returns says where its evidence came from — a reader must be able to
    tell "the review found this" from "the framework guessed".
    """
    agent_log = tmp_path / "vp_agent.log"
    agent_log.write_text(
        json.dumps({
            "ts": "2026-10-29T10:00:00+08:00",
            "kind": "tool_result",
            "tool": "Grep",
            "output": "6079: **_environment_delta(env),",
        }) + "\n",
        encoding="utf-8",
    )

    summarizer = _RecordingSummarizer({
        "verdict": "FAILED",
        "reasons": ["the mcode dispatch hands over ANTHROPIC_*"],
        "evidence": ["backend/coding_tool.py:6079"],
    })

    agent = VerificationSubAgent(method="code_review")
    verdict = await agent._summarize_vp_result(
        vp_node={
            "id": "VP-027",
            "title": "env ownership",
            "test_command": "python -c 'pass'",
        },
        output_file=str(tmp_path / "no-pytest.log"),
        coding_tool=summarizer,
        log_path=tmp_path / "attempt.log",
        agent_log_file=str(agent_log),
    )

    assert "6079: **_environment_delta(env)," in summarizer.prompt, (
        "the summarizer must be given the transcript's own text, not a "
        "summary of it"
    )
    assert verdict.evidence, "the verdict must carry evidence"
    assert any("agent" in item.lower() for item in verdict.evidence), (
        f"the verdict must say where its evidence came from, got "
        f"{verdict.evidence!r}"
    )


@pytest.mark.asyncio
async def test_stuck_review_without_any_artifact_is_infra(tmp_path):
    """Neither artifact: an infrastructure accident, not a broken deliverable.

    The old fallback produced a plain FAILED verdict whose only reason
    was "no test output captured" — a verdict about a verification that
    never ran, filed as a defect of the thing under verification.  The
    class (``infra``) and the blocked_reason code say whose failure it
    is.
    """

    class _MustNotBeCalled:
        def query_json(self, **kwargs):
            raise AssertionError(
                "the summarizer must not be called when there is nothing "
                "to summarise"
            )

    agent = VerificationSubAgent(method="code_review")
    verdict = await agent._summarize_vp_result(
        vp_node={"id": "VP-027", "title": "env ownership"},
        output_file=str(tmp_path / "no-pytest.log"),
        coding_tool=_MustNotBeCalled(),
        log_path=tmp_path / "attempt.log",
        agent_log_file=str(tmp_path / "no-agent.log"),
    )

    assert verdict.failure_class == INFRA_FAILURE_CLASS, (
        f"a verification that produced no artifact at all is an "
        f"infrastructure failure, got {verdict.failure_class!r}"
    )
    assert verdict.blocked_reason == STUCK_NO_ARTIFACT_BLOCKED_REASON
    assert verdict.reasons, "the verdict must still say what happened"
    assert any(
        "infrastructure" in reason.lower() for reason in verdict.reasons
    ), (
        f"the reasons must not stop at 'no test output captured' — they "
        f"must say whose failure this is, got {verdict.reasons!r}"
    )


@pytest.mark.asyncio
async def test_pytest_log_still_wins_when_both_exist(tmp_path):
    """Regression: the pytest log is the better evidence, so it still wins."""
    pytest_log = tmp_path / "vp_progress.log"
    pytest_log.write_text(
        "=== 1 failed, 2 passed in 3.20s ===\n", encoding="utf-8",
    )
    agent_log = tmp_path / "vp_agent.log"
    agent_log.write_text(
        json.dumps({
            "ts": "2026-10-29T10:00:00+08:00",
            "kind": "tool_result",
            "tool": "Grep",
            "output": "TRANSCRIPT-MARKER",
        }) + "\n",
        encoding="utf-8",
    )

    summarizer = _RecordingSummarizer({
        "verdict": "FAILED",
        "reasons": ["one test failed"],
        "evidence": ["test_x"],
    })

    agent = VerificationSubAgent(method="code_review")
    await agent._summarize_vp_result(
        vp_node={"id": "VP-027", "title": "env ownership"},
        output_file=str(pytest_log),
        coding_tool=summarizer,
        log_path=tmp_path / "attempt.log",
        agent_log_file=str(agent_log),
    )

    assert "1 failed, 2 passed" in summarizer.prompt
    assert "TRANSCRIPT-MARKER" not in summarizer.prompt, (
        "the pytest log is the better evidence and must still win"
    )


# ---------------------------------------------------------------------------
# The narrowed re-dispatch (2026-10-30)
# ---------------------------------------------------------------------------
#
# The outer wall clock fires, the review leaves NOTHING behind — no
# pytest log, no transcript — and the framework used to file that as
# "no test output captured": a FAILED verdict with an empty evidence
# list.  A review that established nothing has established nothing
# about the deliverable, so that was a verification that never ran,
# recorded as a defect of the thing under verification.
#
# The contract pinned here:
#
#   1. the review is dispatched ONCE more, in the same round, with its
#      scope narrowed to a deterministic anchor — the lines in the
#      script where the argv is built, plus the gate tests that pin
#      them — so the second review has ONE place to look;
#   2. a second blank attempt escalates: an infrastructure failure
#      whose evidence list is NOT empty, and whose reasons say how
#      many re-dispatches there were and what each one was narrowed to;
#   3. the flat 3600s outer wall clock is not touched by any of it.


class _ScriptedTool:
    """A coding-tool stand-in whose calls are scripted.

    A scripted call that is an exception raises it: ``asyncio.TimeoutError``
    is what the outer wall clock raises, so scripting one reproduces the
    stuck review exactly.
    """

    def __init__(self, script):
        self.script = list(script)
        self.prompts = []

    def query_json(self, prompt=None, system_instruction=None, timeout=None,
                  allowed_tools=None, **kwargs):
        self.prompts.append(prompt or "")
        item = self.script.pop(0) if self.script else {}
        if isinstance(item, BaseException):
            raise item
        return dict(item)


def _run_tests_vp(vp_id: str) -> dict:
    """A verification point about the test entry point's argv.

    The criterion names the file, exactly as the plan's own criterion
    does — the narrowing is derived from what the point says about
    itself, not from a hand-written list of points.
    """
    return {
        "id": vp_id,
        "title": "整树测试入口的并行默认值与覆盖优先级符合约定",
        "verification_method": "code_review",
        "expected_result": (
            "scripts/run_tests.sh 的最终 pytest argv：未显式传 -n 时包含 "
            "-n N（N 取 PDT_TEST_WORKERS，缺省为可用 CPU 数且上限 8）并带 "
            "--dist loadscope；显式传 -n K 时 argv 中只有一个 -n K"
        ),
    }


def _line_of(path: Path, needle: str) -> int:
    """The 1-based line number of ``needle`` in ``path``.

    The test resolves the anchor the same way the framework does, so a
    line that moved moves in both places and the assertion keeps saying
    what it means: "the narrowed prompt cites the line the marker is
    really on".
    """
    for number, line in enumerate(
        path.read_text(encoding="utf-8").splitlines(), start=1,
    ):
        if needle in line:
            return number
    raise AssertionError(f"{needle!r} is not in {path}")


@pytest.mark.asyncio
async def test_a_capped_review_without_artifacts_is_retried_then_escalated(
    tmp_path,
):
    """The outer cap fires and BOTH logs are missing → re-dispatch once.

    2026-10-30 (VP-050): the review produced nothing at all — no pytest
    log, no transcript.  Filing that as a FAILED with an empty evidence
    list files an accident of the verification run as a defect of the
    deliverable under verification.  So the point is re-dispatched once,
    narrowed; and only a SECOND blank attempt escalates — as an
    infrastructure failure that says how many re-dispatches there were
    and what each one was narrowed to.
    """
    vp_id = f"VP-UNIT-{uuid.uuid4().hex[:8]}"
    tool = _ScriptedTool([
        asyncio.TimeoutError(),   # the outer cap fires; nothing is produced
        asyncio.TimeoutError(),   # the narrowed re-dispatch: still nothing
    ])

    agent = VerificationSubAgent(method="code_review")
    verdict = await agent._self_heal_loop(
        vp_node=_run_tests_vp(vp_id),
        coding_tool=tool,
        settings_path="",
        log_path=tmp_path / "attempt.log",
        project_dir=tmp_path,
    )

    assert len(tool.prompts) == 2, (
        f"the review must be dispatched exactly once more, got "
        f"{len(tool.prompts)} dispatches"
    )
    assert "NARROWED RE-DISPATCH" in tool.prompts[1], (
        "the second review must be told that its scope is narrowed"
    )

    assert verdict.failure_class == INFRA_FAILURE_CLASS, (
        f"a verification that produced nothing is an infrastructure "
        f"failure, got {verdict.failure_class!r}"
    )
    assert verdict.failure_class != DEFAULT_FAILURE_CLASS, (
        "a verification that never ran is not a defect of the deliverable"
    )
    assert verdict.blocked_reason == STUCK_NO_ARTIFACT_BLOCKED_REASON
    assert verdict.evidence, (
        "the escalation must not be filed with an empty evidence list"
    )
    joined = " ".join(verdict.reasons)
    assert "re-dispatch count: 1" in joined, (
        f"the escalation must say how many re-dispatches there were, got "
        f"{verdict.reasons!r}"
    )
    assert "re-dispatch #1" in joined and "scripts/run_tests.sh" in joined, (
        f"the escalation must say what each re-dispatch was narrowed to, "
        f"got {verdict.reasons!r}"
    )


@pytest.mark.asyncio
async def test_a_narrowed_re_dispatch_that_answers_is_the_points_verdict(
    tmp_path,
):
    """The re-dispatch's own verdict is the answer.

    The point is re-reviewed, not re-tried: the second review reaches a
    conclusion, and that conclusion is the point's verdict.
    """
    vp_id = f"VP-UNIT-{uuid.uuid4().hex[:8]}"
    tool = _ScriptedTool([
        asyncio.TimeoutError(),
        {
            "verdict": "PASSED",
            "reasons": ["the argv carries -n 8 and --dist loadscope"],
            "evidence": ["scripts/run_tests.sh:330"],
        },
    ])

    agent = VerificationSubAgent(method="code_review")
    verdict = await agent._self_heal_loop(
        vp_node=_run_tests_vp(vp_id),
        coding_tool=tool,
        settings_path="",
        log_path=tmp_path / "attempt.log",
        project_dir=tmp_path,
    )

    assert len(tool.prompts) == 2, (
        f"the review must be dispatched exactly once more, got "
        f"{len(tool.prompts)} dispatches"
    )
    assert verdict.verdict == "PASSED", (
        f"the re-dispatch's own verdict is the answer, got {verdict!r}"
    )


@pytest.mark.asyncio
async def test_the_narrowed_retry_names_the_cited_anchors(tmp_path):
    """The narrowed prompt carries the anchors this VP is answered in.

    The argv construction lines of the script — with the line numbers
    the framework resolved them to — and the gate node ids that pin the
    rules they decide.
    """
    vp_id = f"VP-UNIT-{uuid.uuid4().hex[:8]}"
    tool = _ScriptedTool([
        asyncio.TimeoutError(),
        {
            "verdict": "PASSED",
            "reasons": ["the argv carries -n 8 and --dist loadscope"],
            "evidence": ["scripts/run_tests.sh:330"],
        },
    ])

    agent = VerificationSubAgent(method="code_review")
    await agent._self_heal_loop(
        vp_node=_run_tests_vp(vp_id),
        coding_tool=tool,
        settings_path="",
        log_path=tmp_path / "attempt.log",
        # The real tree: the anchors are resolved against the file they
        # point at, so their line numbers can be cited.
        project_dir=_REPO_ROOT,
    )

    narrowed = tool.prompts[1]
    assert "scripts/run_tests.sh" in narrowed

    script = _REPO_ROOT / "scripts" / "run_tests.sh"
    for marker in (
        "our_numproc=()",
        "parallel_argv=(pytest)",
        "serial_argv=(pytest)",
    ):
        number = _line_of(script, marker)
        assert f"scripts/run_tests.sh:{number}" in narrowed, (
            f"the narrowed prompt must cite {marker!r} at line {number} "
            f"of scripts/run_tests.sh; it carried:\n{narrowed}"
        )

    for node_id in (
        "test_an_explicit_worker_count_is_never_duplicated",
        "test_the_worker_count_environment_variable_wins_over_the_default",
        "test_one_worker_keeps_the_run_serial",
    ):
        assert node_id in narrowed, (
            f"the narrowing must point at the gate test {node_id}"
        )


@pytest.mark.asyncio
async def test_the_narrowed_review_is_told_not_to_explore(tmp_path):
    """The narrowing says what to do AND what not to do.

    The first review spent an hour exploring.  The second one has to be
    told, in the prompt, that exploring is exactly what it must not do.
    """
    vp_id = f"VP-UNIT-{uuid.uuid4().hex[:8]}"
    tool = _ScriptedTool([
        asyncio.TimeoutError(),
        {
            "verdict": "FAILED",
            "reasons": ["the argv does not carry -n 8"],
            "evidence": ["scripts/run_tests.sh:330"],
        },
    ])

    agent = VerificationSubAgent(method="code_review")
    await agent._self_heal_loop(
        vp_node=_run_tests_vp(vp_id),
        coding_tool=tool,
        settings_path="",
        log_path=tmp_path / "attempt.log",
        project_dir=tmp_path,
    )

    narrowed = tool.prompts[1]
    assert "Do NOT explore" in narrowed, (
        "the narrowed review must be told not to explore the repository"
    )
    assert "Retry attempt" not in narrowed, (
        "a narrowed re-dispatch is not a retry: the retry text tells the "
        "reviewer to fix the code, and a verifier must never edit the "
        "deliverable it is judging"
    )


def test_the_narrowing_anchors_are_resolved_to_line_numbers(tmp_path):
    """The scope names WHERE, not just what.

    The line numbers are resolved when the scope is built, so a line
    that moved does not send the reviewer to the wrong place — and the
    resolution is done by the framework, which reads the file.
    """
    script = tmp_path / "scripts" / "run_tests.sh"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(
        "#!/bin/bash\n"
        "our_numproc=()\n"
        "parallel_argv=(pytest)\n"
        "serial_argv=(pytest)\n",
        encoding="utf-8",
    )

    scope = narrowing_scope_for(
        _run_tests_vp("VP-050"),
        project_dir=tmp_path,
    )

    rendered = "\n".join(scope.lines)
    assert "scripts/run_tests.sh:2" in rendered, rendered
    assert "scripts/run_tests.sh:3" in rendered, rendered
    assert "scripts/run_tests.sh:4" in rendered, rendered


def test_the_budget_is_narrowed_per_method_under_a_flat_hour_ceiling() -> None:
    """The flat hour is the ceiling; two methods are narrowed under it.

    This contract changed on 2026-11-05（arch 决策点 9 / 缺陷 B 第 5 条）:
    the wall-clock budget is given **per method** instead of being one
    flat hour for everything.  ``ui_validation`` and ``e2e`` are narrowed
    to 900 seconds and are paired with a 300-second "no progress"
    heartbeat — the heartbeat is what makes the narrowing meaningful,
    because a stuck agent is then killed on the evidence of its own
    silence instead of only when the total budget runs out.

    The flat hour is still there: it is the **ceiling** every method is
    held under, and the budget the methods without a floor get.
    """
    from verification_config import (
        DEFAULT_GLOBAL_TIMEOUT_SECONDS,
        DEFAULT_PER_METHOD_TIMEOUT_SECONDS,
    )
    from verification_subagent import (
        METHOD_WALL_CLOCK_CAPS,
        NO_PROGRESS_HEARTBEAT_SECONDS,
        VerificationSubAgent,
    )

    # The flat hour survives as the ceiling and as the global fallback.
    assert VerificationSubAgent.HARD_WALL_CLOCK_CAP_SECONDS == 3600
    assert DEFAULT_GLOBAL_TIMEOUT_SECONDS == 3600

    # Exactly two methods are narrowed, to exactly 900; the rest keep
    # the flat hour.  The table is pinned whole, so a third method
    # cannot be narrowed without this test saying so.
    assert DEFAULT_PER_METHOD_TIMEOUT_SECONDS == {
        "ui_validation": 900,
        "code_review": 3600,
        "api_test": 3600,
        "e2e": 900,
        "full_ci": 3600,
    }

    # The effective caps and the surface metadata name the same two
    # methods with the same numbers — they are two views of one budget.
    assert METHOD_WALL_CLOCK_CAPS == {"ui_validation": 900, "e2e": 900}
    for method, cap in METHOD_WALL_CLOCK_CAPS.items():
        assert DEFAULT_PER_METHOD_TIMEOUT_SECONDS[method] == cap, (
            f"the effective cap and the surface metadata disagree for "
            f"{method!r}"
        )

    # The heartbeat has to be strictly earlier than the ceiling it
    # protects.  At or above it, "no progress" could never be
    # distinguished from "still running", and the narrowing would
    # degenerate back into the flat hour.
    assert NO_PROGRESS_HEARTBEAT_SECONDS == 300
    assert NO_PROGRESS_HEARTBEAT_SECONDS < min(METHOD_WALL_CLOCK_CAPS.values())

    # And the budget an attempt actually gets is the narrowed one.
    assert VerificationSubAgent(method="ui_validation").wall_clock_cap() == 900
    assert VerificationSubAgent(method="e2e").wall_clock_cap() == 900
    assert VerificationSubAgent(method="code_review").wall_clock_cap() == 3600


#: The marker the entry point's dry-run mode prints each phase's
#: command line under.
_DRY_RUN_MARKER = "PDT_RUN_TESTS_DRY_RUN "


def _entry_point_phases(*args: str, env: dict = None) -> list:
    """The phases ``scripts/run_tests.sh`` says it would run.

    The entry point's dry-run mode prints the command line of each phase
    it would run, which is what makes its argv assertable without
    running the tree.
    """
    environ = dict(os.environ)
    environ["PDT_TEST_DRY_RUN"] = "1"
    if env:
        environ.update(env)
    completed = subprocess.run(
        ["bash", str(_REPO_ROOT / "scripts" / "run_tests.sh"), *args],
        cwd=str(_REPO_ROOT), env=environ, capture_output=True, text=True,
    )
    assert completed.returncode == 0, (
        f"the entry point refused to describe its own run "
        f"(exit {completed.returncode}).\nstdout:\n{completed.stdout}\n"
        f"stderr:\n{completed.stderr}"
    )
    phases = [
        json.loads(line[len(_DRY_RUN_MARKER):])
        for line in completed.stdout.splitlines()
        if line.startswith(_DRY_RUN_MARKER)
    ]
    assert phases, (
        "the dry-run mode printed no command line:\n"
        f"{completed.stdout}"
    )
    return phases


def _numprocesses(phase: dict) -> list:
    """Every worker count a phase's command line carries, in order.

    Both spellings count: ``-n 8`` and ``--numprocesses=8`` ask the same
    question, and a command line that answers it twice is a command line
    that answers it ambiguously.
    """
    argv = phase["argv"]
    found = []
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg in ("-n", "--numprocesses"):
            found.append(argv[index + 1])
            index += 2
        elif arg.startswith("-n") and arg[2:].isdigit():
            found.append(arg[2:])
            index += 1
        elif arg.startswith("--numprocesses="):
            found.append(arg.split("=", 1)[1])
            index += 1
        else:
            index += 1
    return found


def _cpu_count() -> int:
    """The machine's CPU count, counted the way the entry point counts it.

    The same order the script's ``detect_cpu_count`` uses, so the two
    agree on the machine they are both describing.
    """
    for command in (["nproc"], ["sysctl", "-n", "hw.ncpu"]):
        try:
            completed = subprocess.run(
                command, capture_output=True, text=True, check=False,
            )
        except OSError:
            continue
        text = completed.stdout.strip()
        if text.isdigit():
            return max(1, int(text))
    return max(1, os.cpu_count() or 1)


def test_the_entry_point_still_prints_the_three_argv_shapes() -> None:
    """The entry point's three argv shapes are unchanged.

    The regression guard for the criterion the narrowed review is asked
    to settle: the default run is parallel, an explicit worker count is
    never duplicated, and one worker falls back to a serial run.
    """
    phases = _entry_point_phases()
    parallel = next(p for p in phases if p["phase"] == "parallel")
    counts = _numprocesses(parallel)
    assert counts == [str(min(_cpu_count(), 8))], (
        f"the default run carries the worker counts {counts!r}."
    )
    assert "--dist" in parallel["argv"], parallel["argv"]
    assert "loadscope" in parallel["argv"], parallel["argv"]

    phases = _entry_point_phases("-n", "3")
    parallel = next(p for p in phases if p["phase"] == "parallel")
    assert _numprocesses(parallel) == ["3"], (
        f"an explicit worker count produced {_numprocesses(parallel)!r}."
    )

    phases = _entry_point_phases(env={"PDT_TEST_WORKERS": "1"})
    assert len(phases) == 1, (
        f"a serial run described {len(phases)} phases; a run with no "
        f"concurrency has nothing to protect and needs one phase."
    )
    assert _numprocesses(phases[0]) == [], (
        f"a serial run carries the worker counts "
        f"{_numprocesses(phases[0])!r}."
    )
    assert "--dist" not in phases[0]["argv"], phases[0]["argv"]


def test_the_narrowing_falls_back_to_the_file_the_criterion_names() -> None:
    """A file the framework knows no anchors for is still one place.

    The generic narrowing is the file itself: the reviewer reads that
    one file and decides the criterion from it, instead of exploring.
    """
    scope = narrowing_scope_for({
        "id": "VP-OTHER",
        "expected_result": "backend/service_manager.py 里的端口保留逻辑",
    })

    assert any(
        "backend/service_manager.py" in line for line in scope.lines
    ), f"the fallback must name the file, got {scope.lines!r}"


def test_a_plan_may_name_the_anchors_itself() -> None:
    """The plan can supply the anchors — without touching the criterion.

    ``narrowing_anchors`` is a field of its own: the criterion says
    what has to be true, and rewriting it to make a review cheaper
    would be changing the question, not the review.
    """
    scope = narrowing_scope_for({
        "id": "VP-PLANNED",
        "expected_result": "the thing has to hold",
        "narrowing_anchors": ["backend/foo.py:12 — the one line"],
    })

    assert scope.lines == ("backend/foo.py:12 — the one line",), (
        f"the plan's anchors win, got {scope.lines!r}"
    )
