"""An attempt that did not ANSWER keeps its conversation.

The contract this pins down
---------------------------
The sidecar record that lets an attempt continue its own conversation
used to be cleared for every attempt that did not produce a verdict —
a parse garble, a watchdog kill, a transport error, a stuck agent.  The
reason was "the last answer was no good, so the retry must not re-read
it".  But those four events are not "the answer is no good": they are
"**this attempt never answered**".  There is no answer to re-read, and
there is half a conversation worth keeping.

The owner (2027-01-02):

    「只要是跟我们的修改无关的失败，比如配额、Inline review 拦截、或者
    中途崩溃，那你必须留。」
    「汇总器是用于汇总结论，而不是审核。…… 但汇总器如果只是汇总结论
    的话，那你继承上下文不也是应该的吗，还省去了读的步骤啊。」

So:

* a **stuck** attempt (``StuckAgentError`` — the work clock / wall cap
  killed the sub-agent) is an **interruption**: the retry continues the
  same conversation (``stage="resumed"``), and the summarizer is not
  called while the budget lasts;
* when the budget IS spent, the summarizer takes over — and it
  **inherits that attempt's own conversation** instead of starting a
  fresh tool-less LLM that re-reads the progress log;
* a verdict that could not be parsed (``VerdictParseError``) and a
  watchdog kill are interruptions too;
* an attempt that **produced a verdict** still clears the record (that
  conversation has answered; there is nothing to continue);
* the stale-input guard (VP-045) belongs to the **old route only**: the
  inherited route reads no progress log, so it has no stale input to
  judge — and must not be degraded to UNKNOWN because of one.

Every test drives the **production entry** —
:meth:`VerificationSubAgent.run`, the method
``verification_agent._delegate_to_sub_agent`` calls — not an internal
method nothing else reaches.

Test command::

    cd backend && python3 -m pytest tests/unit/test_vp_attempt_interruption_session.py -v
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

import pytest


_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from coding_tool import current_json_session  # noqa: E402
from plan_sessions import load_session_id  # noqa: E402
from verification_subagent import (  # noqa: E402
    StuckAgentError,
    VerificationSubAgent,
    Verdict,
    WatchdogKilledError,
)


#: The verification point every test judges.
VP_ID = "VP-001"

#: The round every test runs in.
ROUND = 3

#: The sidecar key the implementation is expected to use, derived here
#: rather than taken from the implementation: the round, then the
#: verification point.
KEY = f"vp:{ROUND}:{VP_ID}"

#: A session id in the shape the CLI accepts.
RECORDED_ID = "11111111-2222-3333-4444-555555555555"


def _vp_node(vp_id: str = VP_ID) -> Dict[str, Any]:
    """One verification point.

    ``code_review`` is a **judged** method: it has no deterministic
    runner, so it goes down the LLM path — the path this feature is
    about.
    """
    return {
        "id": vp_id,
        "title": "the module exposes its public API",
        "verification_method": "code_review",
        "expected_result": "the public API is reachable",
    }


def _payload(verdict: str = "PASSED") -> Dict[str, Any]:
    """A well-formed Verdict payload (what ``parse_verdict`` accepts)."""
    return {
        "verdict": verdict,
        "reasons": ["the change looks right"],
        "evidence": ["read the diff"],
    }


#: A payload whose ``verdict`` is a list, not a string — rejected by
#: ``parse_verdict`` (the field must be a str).  It is what the L2
#: retry exists for.
MALFORMED_PAYLOAD: Dict[str, Any] = {"verdict": ["FAILED"]}


class _RecordingCodingTool:
    """A coding-tool double that records the session it was handed.

    ``query_json`` is called on a worker thread (the real coding tool
    blocks), so the handle is **snapshotted** on the spot rather than
    kept: the real tool writes the live session id back onto the
    handle after every dispatch, and a snapshot is what the dispatch
    was asked for.

    The snapshot answers the question this file is about — "was this
    call bound to a session, and which one?" — because
    :func:`coding_tool.query_json_in_session` binds the handle to the
    call it makes, and a plain ``tool.query_json(...)`` call has no
    handle bound at all.
    """

    def __init__(
        self,
        payloads: Optional[List[Dict[str, Any]]] = None,
        error: Optional[BaseException] = None,
    ) -> None:
        self._payloads = list(payloads or [])
        self._error = error
        #: One ``(stage, session_id, pinned_session_id, prompt)`` per call.
        self.sessions: List[Tuple[Optional[str], Optional[str], Optional[str], str]] = []

    def query_json(
        self,
        prompt: Optional[str] = None,
        system_instruction: Optional[str] = None,
        timeout: Optional[int] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        handle = current_json_session()
        self.sessions.append((
            getattr(handle, "stage", None),
            getattr(handle, "session_id", None),
            getattr(handle, "pinned_session_id", None),
            prompt or "",
        ))
        if self._error is not None:
            raise self._error
        if not self._payloads:
            raise AssertionError(
                "the scripted coding tool ran out of payloads"
            )
        return dict(self._payloads.pop(0))


class _ScriptedAttemptSubAgent(VerificationSubAgent):
    """An attempt layer that plays a scripted sequence of outcomes.

    ``_execute_attempt`` is the layer **below** the attempt loop, and
    the two signals this file needs — ``StuckAgentError`` and
    ``WatchdogKilledError`` — are raised *by* that layer and never
    travel out of it.  So the seam has to be cut here: this double
    raises the scripted exception straight out of it, and the attempt
    loop, the sidecar and the log are the real ones.

    The session handle is snapshotted per attempt, the way the real
    dispatch records the session it was asked for.
    """

    def __init__(
        self,
        outcomes: List[Union[Dict[str, Any], Verdict, BaseException]],
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._outcomes = list(outcomes)
        #: One ``(stage, session_id, pinned_session_id)`` per attempt.
        self.sessions: List[Tuple[Optional[str], Optional[str], Optional[str]]] = []

    async def _execute_attempt(self, *args: Any, **kwargs: Any) -> Any:
        session = kwargs.get("session")
        self.sessions.append((
            getattr(session, "stage", None),
            getattr(session, "session_id", None),
            getattr(session, "pinned_session_id", None),
        ))
        if not self._outcomes:
            raise AssertionError(
                "the scripted sub-agent ran out of outcomes"
            )
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        if isinstance(outcome, dict):
            return Verdict(
                verdict=outcome["verdict"],
                reasons=outcome.get("reasons") or [],
                evidence=outcome.get("evidence") or [],
            )
        return outcome


async def _run(
    tool: Any,
    plan_dir: Path,
    vp_id: str = VP_ID,
    round_no: int = ROUND,
    max_retries: int = 1,
    sub: Optional[VerificationSubAgent] = None,
):
    """Drive one full ``run()`` — the production entry — against a double.

    ``VerificationSubAgent.run`` is what
    ``verification_agent._delegate_to_sub_agent`` calls, with the
    plan's own directory and this round's number.
    """
    if sub is None:
        sub = VerificationSubAgent(
            method="code_review",
            max_retries=max_retries,
            plan_id=plan_dir.name,
        )
    return await sub.run(
        vp_node=_vp_node(vp_id),
        coding_tool=tool,
        log_dir=plan_dir / "logs",
        project_dir=plan_dir,
        plan_id=plan_dir.name,
        plan_dir=plan_dir,
        round_no=round_no,
    )


def _stuck(
    output_file: Optional[str] = None,
    started_at: Optional[float] = None,
) -> StuckAgentError:
    """The error a sub-agent killed by the work clock raises."""
    return StuckAgentError(
        elapsed=3600.0,
        threshold=3600.0,
        vp_id=VP_ID,
        output_file=output_file,
        started_at=started_at,
    )


def _events(plan_dir: Path) -> List[Dict[str, Any]]:
    """Every event the attempt log holds, in order."""
    attempts_dir = plan_dir / "logs" / "vp_attempts"
    logs = sorted(attempts_dir.glob("vp_attempt_*.log"))
    assert logs, f"the attempt wrote no log under {attempts_dir}"
    entries: List[Dict[str, Any]] = []
    for path in logs:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            entries.append(json.loads(line))
    return entries


def _names(plan_dir: Path) -> List[str]:
    return [e["event"] for e in _events(plan_dir)]


@pytest.fixture
def plan_dir(tmp_path: Path) -> Path:
    """The plan's own directory — where the sidecar lives."""
    directory = tmp_path / "plan-20270102-interruption"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


@pytest.fixture
def progress_log(plan_dir: Path) -> Path:
    """The tee'd pytest log a stuck attempt would have written."""
    path = plan_dir / "vp_VP-001_progress.log"
    path.write_text(
        "FAILED tests/test_x.py::test_a - assert 1 == 2\n"
        "= 1 failed, 2 passed in 1.00s =\n",
        encoding="utf-8",
    )
    return path


# ---------------------------------------------------------------------------
# 1. A stuck attempt is an interruption: the retry continues it
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_stuck_attempt_is_retried_on_the_same_conversation(
    plan_dir: Path,
) -> None:
    """The stuck attempt did not answer, so its conversation is kept.

    The handle says so in two ways: ``stage="resumed"`` (the id names a
    session that **exists** and is re-opened, not one that is created)
    and the id itself — the same one, not a fresh uuid.
    """
    sub = _ScriptedAttemptSubAgent(
        [_stuck(), _payload()],
        method="code_review",
        max_retries=1,
        plan_id=plan_dir.name,
    )
    tool = _RecordingCodingTool()

    verdict = await _run(tool, plan_dir, sub=sub)

    assert verdict.verdict == "PASSED", verdict.reasons
    assert len(sub.sessions) == 2, (
        f"the stuck attempt must be retried once; the attempt layer ran "
        f"{len(sub.sessions)} times"
    )
    assert sub.sessions[0][0] == "pinned", sub.sessions
    assert sub.sessions[1] == ("resumed", sub.sessions[0][2], None), (
        "the attempt after a stuck one must continue the stuck attempt's "
        f"conversation; got {sub.sessions!r}"
    )


@pytest.mark.asyncio
async def test_a_stuck_attempt_does_not_reach_the_summarizer_while_budget_lasts(
    plan_dir: Path,
) -> None:
    """The summarizer is the **last resort**, not the first response.

    A stuck attempt that still has budget is retried on its own
    conversation; handing it to a summarizer would throw away the half
    conversation the agent already had.
    """
    sub = _ScriptedAttemptSubAgent(
        [_stuck(), _payload()],
        method="code_review",
        max_retries=1,
        plan_id=plan_dir.name,
    )
    called: List[Dict[str, Any]] = []

    async def _spy(*args: Any, **kwargs: Any) -> Any:
        called.append(kwargs)
        raise AssertionError(
            "the summarizer must not be called while the budget lasts"
        )

    sub._summarize_vp_result = _spy  # type: ignore[method-assign]

    verdict = await _run(_RecordingCodingTool(), plan_dir, sub=sub)

    assert verdict.verdict == "PASSED", verdict.reasons
    assert not called, f"the summarizer was called: {called!r}"
    names = _names(plan_dir)
    assert "stuck_sub_agent_routed_to_summarizer" not in names, (
        f"the routing event must only be written when the summarizer "
        f"really runs; got {names!r}"
    )
    assert "attempt_interrupted_by_work_clock" in names, (
        f"the interruption must be recorded; got {names!r}"
    )


@pytest.mark.asyncio
async def test_the_stuck_interruption_is_recorded_with_its_facts(
    plan_dir: Path,
) -> None:
    """The event carries what an operator needs to read the incident.

    ``attempt``, ``vp_id``, ``elapsed``, ``threshold`` and ``killed`` —
    the same shape as the wall-cap interruption event, so one reader
    understands both.
    """
    sub = _ScriptedAttemptSubAgent(
        [_stuck(), _payload()],
        method="code_review",
        max_retries=1,
        plan_id=plan_dir.name,
    )

    await _run(_RecordingCodingTool(), plan_dir, sub=sub)

    interruptions = [
        e for e in _events(plan_dir)
        if e["event"] == "attempt_interrupted_by_work_clock"
    ]
    assert len(interruptions) == 1, interruptions
    data = interruptions[0]["data"]
    assert data["attempt"] == 0, data
    assert data["vp_id"] == VP_ID, data
    assert data["elapsed"] == 3600.0, data
    assert data["threshold"] == 3600.0, data
    assert data["killed"] is False, data


@pytest.mark.asyncio
async def test_a_stuck_attempt_leaves_its_session_behind(
    plan_dir: Path,
) -> None:
    """The record written **before** the dispatch is still there.

    The dispatch was killed by the work clock, so it never answered —
    the record is the only trace of that conversation, and the next
    attempt needs it.
    """
    sub = _ScriptedAttemptSubAgent(
        [_stuck()],
        method="code_review",
        max_retries=0,
        plan_id=plan_dir.name,
    )
    tool = _RecordingCodingTool([_payload("FAILED")])

    await _run(tool, plan_dir, max_retries=0, sub=sub)

    recorded = load_session_id(plan_dir, KEY)
    assert recorded, (
        "an attempt killed by the work clock must leave its session "
        "behind; the next attempt has nothing else to continue from"
    )
    assert recorded == sub.sessions[0][2], (
        "the record must name the session the stuck attempt was actually "
        f"in: {recorded!r} vs {sub.sessions[0][2]!r}"
    )


# ---------------------------------------------------------------------------
# 2. The budget is spent: the summarizer inherits that attempt's session
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_summarizer_inherits_the_stuck_attempts_session(
    plan_dir: Path,
    progress_log: Path,
) -> None:
    """The summarizer asks **that** conversation for the verdict.

    The tool double sees a session handle bound to the call — that is
    what :func:`coding_tool.query_json_in_session` does, and a plain
    ``tool.query_json(...)`` call would see none.  The prompt is the
    one-sentence ask, not the old "you are a verdict summarizer, read
    the log below" block.
    """
    sub = _ScriptedAttemptSubAgent(
        [_stuck(str(progress_log)), _stuck(str(progress_log))],
        method="code_review",
        max_retries=1,
        plan_id=plan_dir.name,
    )
    tool = _RecordingCodingTool([_payload("FAILED")])

    verdict = await _run(tool, plan_dir, sub=sub)

    assert verdict.verdict == "FAILED", verdict.reasons
    assert len(tool.sessions) == 1, (
        f"only the summarizer may call the tool; it was called "
        f"{len(tool.sessions)} times"
    )
    stage, session_id, _pinned, prompt = tool.sessions[0]
    assert stage == "resumed", (
        f"the summarizer must inherit the attempt's own session; got "
        f"{tool.sessions!r}"
    )
    assert session_id == sub.sessions[0][2], (
        "the inherited session must be the conversation the stuck "
        f"attempt was in: {session_id!r} vs {sub.sessions[0][2]!r}"
    )
    assert "= 1 failed, 2 passed in 1.00s =" not in prompt, (
        "the inherited route must not rebuild the old 'read the log "
        f"below' prompt; got {prompt!r}"
    )
    assert "用你上一轮的对话汇总" in prompt, prompt

    events = _events(plan_dir)
    started = [e for e in events if e["event"] == "summarizer_started"]
    assert started, events
    assert started[-1]["data"]["session"] == "inherited", started[-1]
    returned = [
        e for e in events if e["event"] == "summarizer_returned_verdict"
    ]
    assert returned, events
    assert returned[-1]["data"]["session"] == "inherited", returned[-1]


@pytest.mark.asyncio
async def test_the_summarizer_falls_back_to_the_log_when_no_session_can_be_resumed(
    plan_dir: Path,
    progress_log: Path,
) -> None:
    """No resumable session → the old route, unchanged.

    A first attempt that is killed before the tool ever names a session
    has only the id it *asked* for — there is no conversation to re-open
    yet.  The old route (read the log tail, ask a fresh LLM) is then the
    only thing left, and it must behave exactly as it did.
    """
    sub = _ScriptedAttemptSubAgent(
        [_stuck(str(progress_log))],
        method="code_review",
        max_retries=0,
        plan_id=plan_dir.name,
    )
    tool = _RecordingCodingTool([_payload("FAILED")])

    await _run(tool, plan_dir, max_retries=0, sub=sub)

    assert len(tool.sessions) == 1, tool.sessions
    stage, session_id, _pinned, prompt = tool.sessions[0]
    assert stage is None, (
        f"the old route must not bind a session; got {tool.sessions!r}"
    )
    assert session_id is None, tool.sessions
    assert "= 1 failed, 2 passed in 1.00s =" in prompt, (
        f"the old route must read the log tail; got {prompt!r}"
    )

    events = _events(plan_dir)
    started = [e for e in events if e["event"] == "summarizer_started"]
    assert started, events
    assert started[-1]["data"]["session"] == "fresh", started[-1]


# ---------------------------------------------------------------------------
# 3. The other "did not answer" arms keep the conversation too
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_verdict_that_could_not_be_parsed_is_resumed(
    plan_dir: Path,
) -> None:
    """The parse garble did not answer the question either.

    This is the **production** path: the tool answers with something
    that is not a Verdict, ``_execute_attempt`` turns it into a
    ``VerdictParseError``, and the attempt loop retries.
    """
    tool = _RecordingCodingTool([MALFORMED_PAYLOAD, _payload()])

    verdict = await _run(tool, plan_dir)

    assert verdict.verdict == "PASSED", verdict.reasons
    assert len(tool.sessions) == 2, (
        f"the garbled answer must be retried once; the tool was called "
        f"{len(tool.sessions)} times"
    )
    assert tool.sessions[0][0] == "pinned", tool.sessions[0][:3]
    assert tool.sessions[1][:3] == ("resumed", tool.sessions[0][2], None), (
        "the attempt after a garbled answer must continue the same "
        f"conversation; got {tool.sessions[1][:3]!r}"
    )


@pytest.mark.asyncio
async def test_a_watchdog_kill_is_resumed(
    plan_dir: Path,
) -> None:
    """A killed sub-agent never handed over a verdict.

    It is a **process-class** malfunction — there is no answer to
    replace — so the retry continues the conversation instead of
    starting a new one.
    """
    sub = _ScriptedAttemptSubAgent(
        [
            WatchdogKilledError(kill_count=1, original_exc=RuntimeError("killed")),
            _payload(),
        ],
        method="code_review",
        max_retries=1,
        plan_id=plan_dir.name,
    )

    verdict = await _run(_RecordingCodingTool(), plan_dir, sub=sub)

    assert verdict.verdict == "PASSED", verdict.reasons
    assert len(sub.sessions) == 2, sub.sessions
    assert sub.sessions[0][0] == "pinned", sub.sessions
    assert sub.sessions[1] == ("resumed", sub.sessions[0][2], None), (
        "the attempt after a watchdog kill must continue the same "
        f"conversation; got {sub.sessions!r}"
    )


# ---------------------------------------------------------------------------
# 4. A verdict still clears the record
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_attempt_that_answered_leaves_nothing_behind(
    plan_dir: Path,
) -> None:
    """The attempt answered, so its session is not up for grabs.

    A record that survived a **finished** attempt would be re-opened by
    the next attempt — and that attempt would continue a conversation
    that has already answered.
    """
    tool = _RecordingCodingTool([_payload()])

    verdict = await _run(tool, plan_dir)

    assert verdict.verdict == "PASSED", verdict.reasons
    assert load_session_id(plan_dir, KEY) is None, (
        "an attempt that answered must leave no record behind; the next "
        "attempt would otherwise continue its conversation"
    )


# ---------------------------------------------------------------------------
# 5. The stale guard belongs to the old route only
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_stale_guard_does_not_judge_the_inherited_route(
    plan_dir: Path,
    progress_log: Path,
) -> None:
    """A stale log must not degrade the inherited verdict to UNKNOWN.

    The stale guard (VP-045) answers "is the input I am about to read
    this attempt's output?".  The inherited route reads **no** log, so
    there is no stale input to judge — and the guard must not fire.
    """
    # The log belongs to an EARLIER attempt: its mtime predates this one.
    old = time.time() - 3600
    os.utime(progress_log, (old, old))

    sub = _ScriptedAttemptSubAgent(
        [_stuck(str(progress_log), started_at=time.time()),
         _stuck(str(progress_log), started_at=time.time())],
        method="code_review",
        max_retries=1,
        plan_id=plan_dir.name,
    )
    tool = _RecordingCodingTool([_payload("FAILED")])

    verdict = await _run(tool, plan_dir, sub=sub)

    assert verdict.verdict == "FAILED", verdict.reasons
    assert verdict.verdict != "UNKNOWN", (
        "the inherited route reads no log, so the stale guard must not "
        "fire; got the stale verdict"
    )
    assert "stale" not in " ".join(verdict.reasons or []).lower(), (
        f"the stale guard fired on the inherited route: {verdict.reasons!r}"
    )


@pytest.mark.asyncio
async def test_the_stale_guard_still_judges_the_old_route(
    plan_dir: Path,
    progress_log: Path,
) -> None:
    """The old route keeps its guard: a stale log is UNKNOWN there.

    This is the behaviour the inherited route must not have weakened —
    a summarizer that reads an earlier attempt's output must not answer
    for this one.
    """
    old = time.time() - 3600
    os.utime(progress_log, (old, old))

    sub = _ScriptedAttemptSubAgent(
        [_stuck(str(progress_log), started_at=time.time())],
        method="code_review",
        max_retries=0,
        plan_id=plan_dir.name,
    )
    tool = _RecordingCodingTool([_payload("FAILED")])

    verdict = await _run(tool, plan_dir, max_retries=0, sub=sub)

    assert verdict.verdict == "UNKNOWN", (
        f"the old route must still refuse a stale input; got "
        f"{verdict.verdict!r} / {verdict.reasons!r}"
    )
    assert not tool.sessions, (
        "the stale route must not call the model at all"
    )


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
