"""An interrupted VP attempt continues its own conversation.

The bug this pins down
----------------------
2026-12-24 22:56.  The backend was SIGTERM'd with three verification
sub-agents in flight.  After the boot the verification round was
re-entered (``resumed=True``): the verification points that had already
answered were reused (``already_concluded_this_round``), and the ones
that were cut off were dispatched **again** — as a brand-new attempt
with a brand-new session.  Everything the interrupted sub-agent had
read and run was paid for twice, and the conversation it had half
finished was thrown away.

The session id an attempt runs in is now recorded in the plan's own
sidecar (``.pdt-sessions.json`` — the same sidecar the judgment chunks
and the executor's tasks use), **before** the dispatch goes out, so an
attempt that is cut off leaves its id behind and the next process
re-opens that conversation.

The one thing the record must not do
------------------------------------
Re-open a conversation that has already **answered**.  A retry exists
because the last answer was no good; continuing that conversation would
re-read the answer that was no good.  So the record is cleared when the
attempt produced a verdict, and what survives into the next process is
only an attempt that never answered.

2027-01-02（B3）：the same distinction was applied to the attempts that
did not answer at all — a garbled verdict, a watchdog kill, a transport
error, a stuck agent.  Those keep their record: there is no answer to
replace, only half a conversation worth continuing.

What is pinned here
-------------------
* an **interrupted** attempt leaves its session behind, and the next
  dispatch **resumes** it (the same id, ``stage="resumed"``);
* a **finished** attempt (one that produced a verdict) leaves
  **nothing** behind, and the next attempt starts a **new** session;
* an in-process **retry** after a garbled answer continues the same
  conversation — that attempt did not answer either;
* a **missing or corrupt** sidecar costs the record, never the
  verification point: a fresh session, no exception;
* the key separates the verification points of one round from each
  other, and one round from the next.

Every test drives the **production entry** —
:meth:`VerificationSubAgent.run`, the method
``verification_agent._delegate_to_sub_agent`` calls — not an internal
method nothing else reaches.

Test command::

    cd backend && python3 -m pytest tests/unit/test_vp_attempt_session_resume.py -v
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest


_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from coding_tool import current_json_session  # noqa: E402
from plan_sessions import (  # noqa: E402
    clear_session_id,
    load_session_id,
    save_session_id,
)
from verification_subagent import VerificationSubAgent  # noqa: E402


#: The verification point every test judges.
VP_ID = "VP-001"

#: The round every test runs in.  A resumed round keeps its number
#: (``routes.verification._resolve_start_round`` hands an interrupted
#: round back unchanged), so the number is part of the key.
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
    """

    def __init__(
        self,
        payloads: Optional[List[Dict[str, Any]]] = None,
        error: Optional[BaseException] = None,
        live_session_id: Optional[str] = None,
    ) -> None:
        self._payloads = list(payloads or [])
        self._error = error
        self._live_session_id = live_session_id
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
        if self._live_session_id and handle is not None:
            # The real tool writes the live session id back onto the
            # handle at every dispatch (``coding_tool._remember``): the
            # id that answered is not always the id the session was
            # created under (a provider fallback may switch it).
            handle.session_id = self._live_session_id
        if self._error is not None:
            raise self._error
        if not self._payloads:
            raise AssertionError(
                "the scripted coding tool ran out of payloads"
            )
        return dict(self._payloads.pop(0))


async def _run(
    tool: _RecordingCodingTool,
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


@pytest.fixture
def plan_dir(tmp_path: Path) -> Path:
    """The plan's own directory — where the sidecar lives."""
    directory = tmp_path / "plan-20261225-resume"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


# ---------------------------------------------------------------------------
# 1. An interrupted attempt is resumed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_interrupted_attempt_leaves_its_session_behind(
    plan_dir: Path,
) -> None:
    """A cut-off attempt keeps its session: nothing cleared it.

    The attempt is interrupted by the process being killed, which is
    what the ``CancelledError`` stands in for here.  The dispatch never
    returned, so the record written **before** it is still the only
    trace of the conversation — and it has to survive, because it is
    what the next process needs.
    """
    tool = _RecordingCodingTool(error=asyncio.CancelledError())

    with pytest.raises(asyncio.CancelledError):
        await _run(tool, plan_dir)

    recorded = load_session_id(plan_dir, KEY)
    assert recorded, (
        "an interrupted attempt must leave its session behind; the next "
        "process has nothing else to resume from"
    )
    assert recorded == tool.sessions[0][2], (
        "the record must name the session the interrupted attempt was "
        f"actually in: {recorded!r} vs {tool.sessions[0][2]!r}"
    )


@pytest.mark.asyncio
async def test_the_next_dispatch_resumes_the_interrupted_session(
    plan_dir: Path,
) -> None:
    """The dispatch after an interruption continues the same conversation.

    The handle says so in two ways: ``stage="resumed"`` (the id names a
    session that **exists** and is re-opened, not one that is created)
    and the id itself — the same one, not a fresh uuid.
    """
    save_session_id(plan_dir, KEY, RECORDED_ID)
    tool = _RecordingCodingTool([_payload()])

    verdict = await _run(tool, plan_dir)

    assert verdict.verdict == "PASSED", verdict.reasons
    assert tool.sessions == [("resumed", RECORDED_ID, None)], (
        "the dispatch must re-open the recorded session, not start a new "
        f"one; got {tool.sessions!r}"
    )


@pytest.mark.asyncio
async def test_an_interrupted_attempt_is_resumed_by_the_next_run(
    plan_dir: Path,
) -> None:
    """The whole shape: interrupt, then re-enter the round and continue.

    The first run is cut off; the second run — the one the boot after
    the SIGTERM makes — continues the same conversation instead of
    paying for the whole reading again.
    """
    first = _RecordingCodingTool(error=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await _run(first, plan_dir)

    recorded = load_session_id(plan_dir, KEY)
    assert recorded, "the interrupted attempt left no session behind"

    second = _RecordingCodingTool([_payload()])
    verdict = await _run(second, plan_dir)

    assert verdict.verdict == "PASSED", verdict.reasons
    assert second.sessions == [("resumed", recorded, None)], (
        "the run after the interruption must continue the interrupted "
        f"conversation; got {second.sessions!r}"
    )


@pytest.mark.asyncio
async def test_the_record_names_the_session_that_actually_ran(
    plan_dir: Path,
) -> None:
    """The record holds the id the dispatch was **really** in.

    The id written before the dispatch is the id the session was
    *created* under; a provider fallback may switch it while the
    dispatch runs.  The id that answered is the one a resume has to
    name, so the interruption path writes it back.
    """
    live = "22222222-3333-4444-5555-666666666666"
    tool = _RecordingCodingTool(
        error=asyncio.CancelledError(), live_session_id=live,
    )

    with pytest.raises(asyncio.CancelledError):
        await _run(tool, plan_dir)

    recorded = load_session_id(plan_dir, KEY)
    assert recorded == live, (
        "the record must name the session the dispatch was really in; got "
        f"{recorded!r}, expected {live!r}"
    )


# ---------------------------------------------------------------------------
# 2. A finished attempt is NOT continued by the next one
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_finished_attempt_leaves_nothing_behind(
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
        "a finished attempt must leave no record behind; the next "
        "attempt would otherwise continue its conversation"
    )


@pytest.mark.asyncio
async def test_the_attempt_after_a_finished_one_starts_a_new_session(
    plan_dir: Path,
) -> None:
    """The next attempt is a **new** conversation, not the old one.

    This is the shape a re-run of a finished verification point has:
    the previous attempt's answer is not re-used.
    """
    first = _RecordingCodingTool([_payload()])
    await _run(first, plan_dir)

    second = _RecordingCodingTool([_payload()])
    await _run(second, plan_dir)

    assert first.sessions[0][0] == "pinned", first.sessions
    assert second.sessions[0][0] == "pinned", (
        "the attempt after a finished one must start a new session; got "
        f"{second.sessions!r}"
    )
    assert second.sessions[0][2] != first.sessions[0][2], (
        "the new attempt must carry a new session id; got "
        f"{second.sessions[0][2]!r} and {first.sessions[0][2]!r}"
    )


@pytest.mark.asyncio
async def test_a_retry_continues_the_garbled_attempt(
    plan_dir: Path,
) -> None:
    """The garbled-answer retry continues the same conversation.

    2027-01-02（B3）：判据换了 —— 只有"**答案被证明不能用**"（出了判决）
    才另开一段。判决 JSON 解析不了是"**没答上来**"：那一轮已经把测试跑
    过、把该读的读了，重新开一段等于把这些再付一遍。记录因此留着，
    重试续同一段对话。
    """
    tool = _RecordingCodingTool([MALFORMED_PAYLOAD, _payload()])

    verdict = await _run(tool, plan_dir)

    assert verdict.verdict == "PASSED", verdict.reasons
    assert len(tool.sessions) == 2, (
        f"the garbled answer must be retried once; the tool was called "
        f"{len(tool.sessions)} times"
    )
    assert tool.sessions[0][0] == "pinned", tool.sessions
    assert tool.sessions[1] == ("resumed", tool.sessions[0][2], None), (
        "the retry must continue the garbled attempt's conversation; got "
        f"{tool.sessions!r}"
    )


# ---------------------------------------------------------------------------
# 3. A missing or corrupt sidecar costs the record, not the VP
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_corrupt_sidecar_costs_the_record_not_the_verification_point(
    plan_dir: Path,
) -> None:
    """A sidecar that cannot be read is a fresh session, not a failure."""
    (plan_dir / ".pdt-sessions.json").write_text(
        "{ this is not json", encoding="utf-8",
    )
    tool = _RecordingCodingTool([_payload()])

    verdict = await _run(tool, plan_dir)

    assert verdict.verdict == "PASSED", verdict.reasons
    assert tool.sessions[0][0] == "pinned", (
        "an unreadable sidecar means 'no id recorded'; got "
        f"{tool.sessions!r}"
    )


@pytest.mark.asyncio
async def test_a_missing_sidecar_is_a_fresh_session(
    plan_dir: Path,
) -> None:
    """A plan that never ran before has no sidecar — and no problem."""
    tool = _RecordingCodingTool([_payload()])

    verdict = await _run(tool, plan_dir)

    assert verdict.verdict == "PASSED", verdict.reasons
    assert tool.sessions[0][0] == "pinned", tool.sessions


# ---------------------------------------------------------------------------
# 4. The key separates the verification points and the rounds
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_another_verification_point_does_not_resume_this_one(
    plan_dir: Path,
) -> None:
    """One round's other verification point has its own session.

    Two verification points of the same round run side by side; a
    conversation about one of them must never be re-opened for the
    other.
    """
    save_session_id(plan_dir, KEY, RECORDED_ID)
    tool = _RecordingCodingTool([_payload()])

    await _run(tool, plan_dir, vp_id="VP-002")

    assert tool.sessions[0][0] == "pinned", (
        "another verification point must not resume this one's session; "
        f"got {tool.sessions!r}"
    )
    assert tool.sessions[0][2] != RECORDED_ID, tool.sessions


@pytest.mark.asyncio
async def test_another_round_does_not_resume_this_one(
    plan_dir: Path,
) -> None:
    """The next round starts its own conversation.

    The round is part of the key because a resumed round **keeps its
    number** — so the number is what tells "the same round, cut off"
    apart from "the next round".
    """
    save_session_id(plan_dir, KEY, RECORDED_ID)
    tool = _RecordingCodingTool([_payload()])

    await _run(tool, plan_dir, round_no=ROUND + 1)

    assert tool.sessions[0][0] == "pinned", (
        "another round must not resume this round's session; got "
        f"{tool.sessions!r}"
    )
    assert tool.sessions[0][2] != RECORDED_ID, tool.sessions


# ---------------------------------------------------------------------------
# 5. The sidecar's delete API
# ---------------------------------------------------------------------------


def test_clearing_a_record_leaves_the_other_keys_alone(tmp_path: Path) -> None:
    """``clear_session_id`` removes one key and nothing else.

    The sidecar is shared: the planning phases, the judgment chunks and
    the executor's tasks each carry their own key in it.  Forgetting one
    of them must not forget the rest.
    """
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir(parents=True, exist_ok=True)
    save_session_id(plan_dir, "vp:3:VP-001", "aaaaaaaa-0000-0000-0000-000000000000")
    save_session_id(plan_dir, "vp:3:VP-002", "bbbbbbbb-0000-0000-0000-000000000000")

    clear_session_id(plan_dir, "vp:3:VP-001")

    assert load_session_id(plan_dir, "vp:3:VP-001") is None
    assert load_session_id(plan_dir, "vp:3:VP-002") == (
        "bbbbbbbb-0000-0000-0000-000000000000"
    )


def test_clearing_a_record_that_is_not_there_creates_no_file(
    tmp_path: Path,
) -> None:
    """Nothing to forget -> no sidecar is written.

    A plan that never ran has no sidecar, and forgetting a key it never
    had must not put a file in its directory.
    """
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir(parents=True, exist_ok=True)

    clear_session_id(plan_dir, "vp:3:VP-001")

    assert not (plan_dir / ".pdt-sessions.json").exists(), (
        "clearing a key that was never recorded must not create a sidecar"
    )


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
