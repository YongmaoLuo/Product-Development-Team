"""An attempt killed by the wall cap continues its own conversation.

The bug this pins down
----------------------
A VP attempt that the **wall cap** killed (5400s of wall clock, the
dispatch SIGKILLed from the outside) produced this trail in
``plans/20261023-PDT-MiniMax-Code-CLI/logs/vp_attempts/
vp_attempt_VP-163_1798845264501.log``::

    attempt_started    {"attempt": 0, "session_stage": "pinned", "session_id": "d9317c26-..."}
    attempt_exception  {"attempt": 0, "error": "Hard timeout after 5400s of wall clock
                                          (elapsed=5400.6s) — the dispatch was killed by the wall cap"}
    attempt_started    {"attempt": 1, "session_stage": "pinned", "session_id": "e81a3af9-..."}

Attempt 1 started a **brand-new session**: the sidecar that records an
interrupted attempt's session had been cleared, so the retry paid for
the whole verification point a second time.  Across one round, repeated
VP executions cost 33.2% of the VP execution tokens — 48 of 176
conversations re-ran the same VP.

The sidecar is cleared when an attempt **produced a verdict** — because
that conversation has answered, and continuing it would re-read the
answer.  A dispatch the wall cap killed never produced an answer at
all, so that reason does not apply: it is the same class of event as
the service being killed (``asyncio.CancelledError``), which has
always left the record behind.

2027-01-02（B3）：the same reasoning was extended to every attempt that
**did not answer** — a garbled verdict, a watchdog kill, a transport
error.  Only "the answer was proven unusable" clears the record now.

What is pinned here
-------------------
* a wall-cap kill leaves the session behind, and the **next attempt in
  the same run** resumes it (the same id, ``stage="resumed"``);
* the next **run** (the one a later boot makes) resumes it too;
* an ordinary transport failure keeps the record as well — it did not
  answer either;
* a ``CancelledError`` still leaves the record behind — that branch is
  untouched;
* the kill is recorded in the attempt log under its own event, next to
  the ``attempt_exception`` that was always written.

Every test drives the **production entry** —
:meth:`VerificationSubAgent.run`, the method
``verification_agent._delegate_to_sub_agent`` calls — not an internal
method nothing else reaches.

Test command::

    cd backend && python3 -m pytest tests/unit/test_vp_attempt_wallcap_resume.py -v
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

import pytest


_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from coding_tool import HardTimeoutError, current_json_session  # noqa: E402
from plan_sessions import load_session_id  # noqa: E402
from verification_subagent import VerificationSubAgent  # noqa: E402


#: The verification point every test judges.
VP_ID = "VP-001"

#: The round every test runs in.
ROUND = 3

#: The sidecar key the implementation is expected to use, derived here
#: rather than taken from the implementation: the round, then the
#: verification point.
KEY = f"vp:{ROUND}:{VP_ID}"

#: The wall cap that killed the dispatch in the observed trail.
WALL_CAP_SEC = 5400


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


def _wall_cap_error() -> HardTimeoutError:
    """The error a dispatch killed by the wall cap raises.

    ``HardTimeoutError.for_wall_cap`` is what ``coding_tool`` builds
    when the reporter says the dispatch outstayed the ceiling the
    caller set for it.
    """
    return HardTimeoutError.for_wall_cap(WALL_CAP_SEC, WALL_CAP_SEC + 0.6)


class _ScriptedCodingTool:
    """A coding-tool double that plays a scripted sequence of outcomes.

    One outcome per dispatch: a ``dict`` is the payload the sub-agent
    "answered" with, an exception is raised in its place.  The session
    handle is **snapshotted** on the spot rather than kept: the real
    tool writes the live session id back onto the handle after every
    dispatch, and a snapshot is what the dispatch was asked for.
    """

    def __init__(
        self,
        outcomes: List[Union[Dict[str, Any], BaseException]],
    ) -> None:
        self._outcomes = list(outcomes)
        #: One ``(stage, session_id, pinned_session_id)`` per dispatch.
        self.sessions: List[Tuple[Optional[str], Optional[str], Optional[str]]] = []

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
        ))
        if not self._outcomes:
            raise AssertionError(
                "the scripted coding tool ran out of outcomes"
            )
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return dict(outcome)


async def _run(
    tool: _ScriptedCodingTool,
    plan_dir: Path,
    vp_id: str = VP_ID,
    round_no: int = ROUND,
    max_retries: int = 1,
):
    """Drive one full ``run()`` — the production entry — against a double.

    ``VerificationSubAgent.run`` is what
    ``verification_agent._delegate_to_sub_agent`` calls, with the
    plan's own directory and this round's number.
    """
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


class _AlwaysFailingSubAgent(VerificationSubAgent):
    """A sub-agent whose every attempt fails with a plain exception.

    ``_execute_attempt`` is the layer **below** the attempt loop, and it
    catches an ordinary coding-tool failure itself — it turns it into a
    FAILED verdict instead of letting it travel.  The attempt loop's
    own ``except Exception`` arm is therefore only reached by the
    signals that arm is written for: a hard timeout, a quota signal.
    This double raises the plain exception straight out of that layer so
    the arm can be exercised on its own — the attempt loop, the sidecar
    and the log are the real ones.

    The session handle is snapshotted per attempt, the way the real
    dispatch records the session it was asked for.
    """

    def __init__(self, error: BaseException, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.error = error
        #: One ``(stage, session_id, pinned_session_id)`` per attempt.
        self.sessions: List[Tuple[Optional[str], Optional[str], Optional[str]]] = []

    async def _execute_attempt(self, *args: Any, **kwargs: Any) -> Any:
        session = kwargs.get("session")
        self.sessions.append((
            getattr(session, "stage", None),
            getattr(session, "session_id", None),
            getattr(session, "pinned_session_id", None),
        ))
        raise self.error


async def _run_failing(
    error: BaseException,
    plan_dir: Path,
    vp_id: str = VP_ID,
    round_no: int = ROUND,
    max_retries: int = 1,
) -> Tuple[Any, _AlwaysFailingSubAgent]:
    """Drive one full ``run()`` whose attempt fails with ``error``."""
    sub = _AlwaysFailingSubAgent(
        error,
        method="code_review",
        max_retries=max_retries,
        plan_id=plan_dir.name,
    )
    verdict = await sub.run(
        vp_node=_vp_node(vp_id),
        coding_tool=None,
        log_dir=plan_dir / "logs",
        project_dir=plan_dir,
        plan_id=plan_dir.name,
        plan_dir=plan_dir,
        round_no=round_no,
    )
    return verdict, sub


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


@pytest.fixture
def plan_dir(tmp_path: Path) -> Path:
    """The plan's own directory — where the sidecar lives."""
    directory = tmp_path / "plan-20270102-wallcap"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


# ---------------------------------------------------------------------------
# 1. A wall-cap kill is an interruption: the session survives
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_wall_cap_kill_leaves_the_session_behind(
    plan_dir: Path,
) -> None:
    """The record written **before** the dispatch is still there.

    The dispatch was killed by the cap, so it never answered — the
    record is the only trace of that conversation, and the next
    attempt needs it.
    """
    tool = _ScriptedCodingTool([_wall_cap_error()])

    # ``max_retries=0`` -> one attempt only, so the run ends with the
    # killed attempt as its last one and the sidecar is still visible.
    verdict = await _run(tool, plan_dir, max_retries=0)

    assert verdict.verdict == "FAILED", verdict.reasons
    recorded = load_session_id(plan_dir, KEY)
    assert recorded, (
        "an attempt killed by the wall cap must leave its session behind; "
        "the next attempt has nothing else to continue from"
    )
    assert recorded == tool.sessions[0][2], (
        "the record must name the session the killed attempt was actually "
        f"in: {recorded!r} vs {tool.sessions[0][2]!r}"
    )


@pytest.mark.asyncio
async def test_the_attempt_after_a_wall_cap_kill_resumes_the_same_session(
    plan_dir: Path,
) -> None:
    """The retry continues the conversation instead of starting a new one.

    The handle says so in two ways: ``stage="resumed"`` (the id names a
    session that **exists** and is re-opened, not one that is created)
    and the id itself — the same one, not a fresh uuid.
    """
    tool = _ScriptedCodingTool([_wall_cap_error(), _payload()])

    verdict = await _run(tool, plan_dir)

    assert verdict.verdict == "PASSED", verdict.reasons
    assert len(tool.sessions) == 2, (
        f"the killed attempt must be retried once; the tool was called "
        f"{len(tool.sessions)} times"
    )
    assert tool.sessions[0][0] == "pinned", tool.sessions
    assert tool.sessions[1] == ("resumed", tool.sessions[0][2], None), (
        "the attempt after a wall-cap kill must continue the killed "
        f"attempt's conversation; got {tool.sessions!r}"
    )


@pytest.mark.asyncio
async def test_the_run_after_a_wall_cap_kill_continues_the_same_conversation(
    plan_dir: Path,
) -> None:
    """The whole shape: the cap kills the attempt, the next run continues it.

    This is the shape a later boot makes after the dispatch was killed:
    the second run continues the same conversation instead of paying for
    the whole reading again.
    """
    first = _ScriptedCodingTool([_wall_cap_error()])
    await _run(first, plan_dir, max_retries=0)

    recorded = load_session_id(plan_dir, KEY)
    assert recorded, "the killed attempt left no session behind"

    second = _ScriptedCodingTool([_payload()])
    verdict = await _run(second, plan_dir)

    assert verdict.verdict == "PASSED", verdict.reasons
    assert second.sessions == [("resumed", recorded, None)], (
        "the run after the wall-cap kill must continue the killed "
        f"conversation; got {second.sessions!r}"
    )


# ---------------------------------------------------------------------------
# 2. The ordinary failures keep their old behaviour
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_plain_failure_keeps_the_session_and_the_retry_resumes_it(
    plan_dir: Path,
) -> None:
    """A plain failure did not answer either: the record stays.

    2027-01-02（B3）：判据换了 —— 只有"**答案被证明不能用**"（出了判决）
    才清会话；传输层炸了是"**没答上来**"，它没有答案，只有半段对话。
    记录因此留着，下一次 attempt 续同一段对话，而不是从头再跑一遍。
    """
    verdict, sub = await _run_failing(RuntimeError("the transport broke"), plan_dir)

    assert verdict.verdict == "FAILED", verdict.reasons
    assert len(sub.sessions) == 2, (
        f"the failed attempt must be retried once; it ran {len(sub.sessions)} times"
    )
    assert sub.sessions[0][0] == "pinned", sub.sessions
    assert sub.sessions[1] == ("resumed", sub.sessions[0][2], None), (
        "the attempt after a plain failure must continue the failed "
        f"attempt's conversation; got {sub.sessions!r}"
    )
    assert load_session_id(plan_dir, KEY), (
        "a plain failure must leave the record behind; the next attempt "
        "has nothing else to continue from"
    )


@pytest.mark.asyncio
async def test_a_plain_tool_failure_leaves_nothing_behind(
    plan_dir: Path,
) -> None:
    """The real coding-tool failure path is untouched by this change.

    An ordinary transport failure is turned into a FAILED verdict by
    ``_execute_attempt`` itself, so the attempt **ends** — and an ended
    attempt leaves no record behind.  This is the everyday path, and
    it must keep behaving exactly as it did.
    """
    tool = _ScriptedCodingTool([RuntimeError("the transport broke"), _payload()])

    verdict = await _run(tool, plan_dir)

    assert verdict.verdict == "FAILED", verdict.reasons
    assert load_session_id(plan_dir, KEY) is None, (
        "an ended attempt must leave no record behind; the next attempt "
        "would otherwise continue that conversation"
    )
    assert len(tool.sessions) == 1, tool.sessions
    assert tool.sessions[0][0] == "pinned", tool.sessions


@pytest.mark.asyncio
async def test_a_cancelled_attempt_still_leaves_the_session_behind(
    plan_dir: Path,
) -> None:
    """The service being killed still leaves the record behind.

    That branch predates this change and must keep behaving exactly as
    it did.
    """
    tool = _ScriptedCodingTool([asyncio.CancelledError()])

    with pytest.raises(asyncio.CancelledError):
        await _run(tool, plan_dir)

    recorded = load_session_id(plan_dir, KEY)
    assert recorded, "a cancelled attempt must leave its session behind"
    assert recorded == tool.sessions[0][2], (
        "the record must name the session the cancelled attempt was "
        f"actually in: {recorded!r} vs {tool.sessions[0][2]!r}"
    )


# ---------------------------------------------------------------------------
# 3. The kill is written to the attempt log
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_wall_cap_kill_is_logged_as_an_interruption(
    plan_dir: Path,
) -> None:
    """The kill has its own event, next to the ``attempt_exception``.

    The operator reading the log needs to be able to tell "the dispatch
    was killed" from "the transport broke" — the two have different
    consequences for the session, and only one of them is an
    interruption.
    """
    tool = _ScriptedCodingTool([_wall_cap_error(), _payload()])

    await _run(tool, plan_dir)

    entries = _events(plan_dir)
    names = [e["event"] for e in entries]

    assert "attempt_exception" in names, (
        "the failure must still be recorded as an exception; got "
        f"{names!r}"
    )
    assert "attempt_interrupted_by_cap" in names, (
        "a wall-cap kill must be recorded as an interruption; got "
        f"{names!r}"
    )

    interruptions = [
        e for e in entries if e["event"] == "attempt_interrupted_by_cap"
    ]
    assert len(interruptions) == 1, interruptions
    assert interruptions[0]["data"]["attempt"] == 0, interruptions[0]
    assert "wall cap" in interruptions[0]["data"]["error"], interruptions[0]

    exceptions = [e for e in entries if e["event"] == "attempt_exception"]
    assert exceptions[0]["data"]["attempt"] == 0, exceptions[0]
    assert "wall clock" in exceptions[0]["data"]["error"], exceptions[0]


@pytest.mark.asyncio
async def test_a_plain_failure_is_not_logged_as_a_cap_interruption(
    plan_dir: Path,
) -> None:
    """Only the cap kill gets the cap event.

    The event is named after the cap for a reason: an operator reading
    the log needs to tell "the dispatch was killed by the cap" from
    "the transport broke".  A plain failure is an interruption too
    (the record is kept), but it is not the cap, and logging it as one
    would make the event mean two different things.
    """
    await _run_failing(RuntimeError("the transport broke"), plan_dir)

    names = [e["event"] for e in _events(plan_dir)]
    assert "attempt_exception" in names, names
    assert "attempt_interrupted_by_cap" not in names, (
        "a plain failure must not be logged as a cap interruption; got "
        f"{names!r}"
    )


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
