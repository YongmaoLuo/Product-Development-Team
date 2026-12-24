"""A judgment chunk's session survives the process that asked it.

Background
----------
The judgment phase asks the model for a round's verdicts **one chunk
at a time** (:meth:`Orchestrator._query_judgment_prompts`).  Each
chunk used to be asked in a brand-new conversation: a bare
``coding_tool.query_json`` that left no id behind, so the next chunk
started from nothing and -- worse -- a chunk that was **interrupted**
mid-question had to be asked from nothing again.

On 2026-12-23 a round's judgment ran from 21:50 to 01:00, one chunk
was still being asked when the SIGTERM arrived, and the chunk cache
could not save it: the cache holds a chunk that came back **whole**,
and this one never came back at all.

So the chunk's question now goes out inside a session whose id is
kept in the plan's own sidecar -- the last two of the stages the
executor uses for a task (``agent._make_task_session``).  A chunk that
was interrupted leaves a session behind, and the process that comes
next re-opens that conversation instead of asking the same question
from scratch.

What these tests pin
--------------------
* the first ask is **pinned**: it names a session that does not exist
  yet, and the id lands in the sidecar;
* the ask that follows an interruption **resumes** that session --
  the same id, and the handle says so (``stage="resumed"``);
* the id is written back even when the dispatch **raised** -- that is
  the path the interruption takes;
* a chunk of **another round**, and a chunk whose **results changed**,
  get their own session: the old id is not reused;
* two chunks of one round get **two** sessions;
* a chunk that is already on disk is **not asked again** (the chunk
  cache still answers it), so the session machinery stays out of the
  way of a finished chunk.
"""

from __future__ import annotations

import hashlib
import re
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from coding_tool import current_json_session  # noqa: E402
from plan_sessions import load_session_id  # noqa: E402
from verification_agent import Orchestrator  # noqa: E402


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _ids_in_prompt(prompt: str) -> List[str]:
    """The ids one judgment prompt carries."""
    results = (prompt or "").split("## 执行结果")[-1]
    return re.findall(r"^### (VP-\d+):", results, flags=re.M)


def _envelope(results: List[Dict[str, Any]]) -> Dict[str, Any]:
    """A round envelope carrying the given execution results."""
    return {
        "verification_points": [
            {
                "id": result.get("id"),
                "title": "t",
                "related_prd_criteria": "c",
                "verification_method": "m",
                "priority": "P0",
                "expected_result": "e",
            }
            for result in results
        ],
        "execution_results": results,
    }


def _results(count: int) -> List[Dict[str, Any]]:
    """``count`` execution results, all PASSED."""
    return [
        {
            "id": "VP-{:03d}".format(index),
            "status": "PASSED",
            "actual_result": "result {}".format(index),
            "evidence": "log line",
        }
        for index in range(1, count + 1)
    ]


def _verdicts(ids: List[str], status: str = "PASSED") -> List[Dict[str, Any]]:
    """The verdicts for a chunk's ids."""
    return [
        {
            "id": vp_id,
            "status": status,
            "actual_result": "result of {}".format(vp_id),
            "evidence": "log line",
        }
        for vp_id in ids
    ]


def _session_key(prompt: str, round_number: int) -> str:
    """The sidecar key one chunk's session is recorded under.

    Derived here rather than taken from the implementation, so the test
    pins the *shape* of the key and not the code that happens to
    produce it: the round, and the hash of the chunk's own prompt.
    """
    digest = hashlib.sha256((prompt or "").encode("utf-8")).hexdigest()
    return "judgment:{}:{}".format(round_number, digest[:16])


class _SessionTool:
    """A coding tool that behaves like the real one about sessions.

    The real dispatcher writes the id of the session that is in flight
    onto the handle **before** the dispatch starts
    (``coding_tool._remember``), so a dispatch that dies half way
    still leaves the handle naming a session that exists.  The double
    does the same, because the write-back after an interrupted
    dispatch depends on it.
    """

    def __init__(self, fail_first: bool = False) -> None:
        self.handles: List[Any] = []
        self.prompts: List[str] = []
        self.calls = 0
        self.fail_first = fail_first

    def query_json(
        self,
        prompt: Optional[str] = None,
        system_instruction: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        self.calls += 1
        handle = current_json_session()
        self.handles.append(handle)
        self.prompts.append(prompt or "")
        if handle is not None and not getattr(handle, "session_id", None):
            pinned = getattr(handle, "pinned_session_id", None)
            handle.session_id = pinned or str(uuid.uuid4())
        if self.fail_first and self.calls == 1:
            raise RuntimeError("the provider went away")
        ids = _ids_in_prompt(prompt or "")
        return {"verification_results": _verdicts(ids)}


class _ShortAnswerTool(_SessionTool):
    """Answers the first ask with too few verdicts, the second properly.

    The first answer does not cover the chunk, so the chunk is asked
    again -- which is the chunk's own retry, inside one process.
    """

    def query_json(
        self,
        prompt: Optional[str] = None,
        system_instruction: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        self.calls += 1
        handle = current_json_session()
        self.handles.append(handle)
        self.prompts.append(prompt or "")
        if handle is not None and not getattr(handle, "session_id", None):
            pinned = getattr(handle, "pinned_session_id", None)
            handle.session_id = pinned or str(uuid.uuid4())
        ids = _ids_in_prompt(prompt or "")
        if self.calls == 1:
            return {"verification_results": _verdicts(ids)[:1]}
        return {"verification_results": _verdicts(ids)}


def _make_agent(
    tmp_path: Path, tool: Any, round_number: int = 3,
) -> Orchestrator:
    """Build an orchestrator over throwaway plan/project directories.

    A second agent over the same ``tmp_path`` sees what the first one
    wrote -- which is what a restart sees.
    """
    plan_dir = tmp_path / "plan"
    project_dir = tmp_path / "project"
    plan_dir.mkdir(parents=True, exist_ok=True)
    project_dir.mkdir(parents=True, exist_ok=True)
    agent = Orchestrator(
        plan_dir=plan_dir,
        project_dir=project_dir,
        coding_tool=tool,
    )
    agent._current_round = round_number
    return agent


def _plan_dir(tmp_path: Path) -> Path:
    """The plan directory the sidecar lives in."""
    return tmp_path / "plan"


# ---------------------------------------------------------------------------
# 1. The first ask is pinned, and the id is recorded.
# ---------------------------------------------------------------------------


def test_the_first_ask_is_pinned(tmp_path: Path):
    """A chunk nobody has asked before names the session it will create.

    ``pinned`` and ``resumed`` are two different meanings of "the same
    session": the CLI's ``--session-id`` creates one, its ``--resume``
    re-opens one.  The handle says which one this is.
    """
    tool = _SessionTool()
    agent = _make_agent(tmp_path, tool)

    agent.generate_verification_report(_envelope(_results(4)))

    assert tool.handles, "the chunk must be asked inside a session"
    handle = tool.handles[0]
    assert handle is not None, "the chunk must be asked inside a session"
    assert handle.stage == "pinned", handle
    assert handle.pinned_session_id, handle
    assert handle.session_id == handle.pinned_session_id, handle


def test_the_pinned_id_is_recorded_in_the_sidecar(tmp_path: Path):
    """The id is on disk before the next process needs it."""
    tool = _SessionTool()
    agent = _make_agent(tmp_path, tool)

    agent.generate_verification_report(_envelope(_results(4)))

    key = _session_key(tool.prompts[0], 3)
    recorded = load_session_id(_plan_dir(tmp_path), key)
    assert recorded, "the chunk's session id must be recorded"
    assert recorded == tool.handles[0].session_id, recorded


def test_the_session_carries_an_anchor(tmp_path: Path):
    """A session says what it is deciding.

    A dispatch that *continues* a session sends "carry on" instead of
    the question, so the session has to say what it is carrying on
    with -- otherwise the restored conversation answers about the
    wrong subject.
    """
    tool = _SessionTool()
    agent = _make_agent(tmp_path, tool)

    agent.generate_verification_report(_envelope(_results(4)))

    anchor = tool.handles[0].resume_anchor
    assert anchor, "a session must carry an anchor"
    assert "VP-001" in anchor, anchor


def test_each_chunk_gets_its_own_session(tmp_path: Path):
    """Two chunks of one round are two conversations."""
    tool = _SessionTool()
    agent = _make_agent(tmp_path, tool)

    agent.generate_verification_report(_envelope(_results(8)))

    assert len(tool.handles) == 2, tool.handles
    first, second = tool.handles
    assert first.session_id != second.session_id, (first, second)
    assert first.pinned_session_id != second.pinned_session_id, (first, second)


# ---------------------------------------------------------------------------
# 2. The interruption: the next process resumes the same session.
# ---------------------------------------------------------------------------


def test_the_id_is_recorded_even_when_the_dispatch_raises(tmp_path: Path):
    """An interrupted chunk leaves a session behind.

    This is the path the SIGTERM takes: the dispatch raised, so nothing
    came back, and the only thing worth keeping is the session the
    model was in.
    """
    tool = _SessionTool(fail_first=True)
    agent = _make_agent(tmp_path, tool)

    agent.generate_verification_report(_envelope(_results(4)), retry_llm=1)

    assert tool.calls == 1, tool.calls
    key = _session_key(tool.prompts[0], 3)
    recorded = load_session_id(_plan_dir(tmp_path), key)
    assert recorded, "the interrupted dispatch must leave its session behind"
    assert recorded == tool.handles[0].pinned_session_id, recorded


def test_a_restart_resumes_the_same_session(tmp_path: Path):
    """The incident: the chunk was interrupted, and the next process
    asks it in the same conversation.

    The interrupted chunk wrote no conclusion down, so the next
    process asks it again -- and the ask goes out in the session the
    interrupted one was having, not in a new one.
    """
    first_tool = _SessionTool(fail_first=True)
    first = _make_agent(tmp_path, first_tool)

    first.generate_verification_report(_envelope(_results(4)), retry_llm=1)

    recorded = first_tool.handles[0].session_id
    key = _session_key(first_tool.prompts[0], 3)
    assert load_session_id(_plan_dir(tmp_path), key) == recorded

    second_tool = _SessionTool()
    second = _make_agent(tmp_path, second_tool)

    second.generate_verification_report(_envelope(_results(4)))

    assert len(second_tool.handles) == 1, second_tool.handles
    handle = second_tool.handles[0]
    assert handle.stage == "resumed", handle
    assert handle.session_id == recorded, handle


def test_a_rejected_chunk_is_asked_again_in_the_same_session(tmp_path: Path):
    """The chunk's own retry continues the conversation.

    A chunk whose answer did not hold up against the contract is asked
    again, with the reason.  It is the **same** chunk, so it belongs to
    the same session -- a session per attempt would throw away the
    transcript the first attempt built.
    """
    tool = _ShortAnswerTool()
    agent = _make_agent(tmp_path, tool)

    agent.generate_verification_report(_envelope(_results(4)))

    assert len(tool.handles) == 2, tool.handles
    first, second = tool.handles
    assert first.stage == "pinned", first
    assert second.stage == "resumed", second
    assert second.session_id == first.session_id, (first, second)


# ---------------------------------------------------------------------------
# 3. What may not be reused.
# ---------------------------------------------------------------------------


def test_another_round_does_not_reuse_the_session(tmp_path: Path):
    """The prompt says nothing about the round, so the round is checked."""
    first_tool = _SessionTool(fail_first=True)
    first = _make_agent(tmp_path, first_tool)
    first.generate_verification_report(_envelope(_results(4)), retry_llm=1)

    recorded = first_tool.handles[0].session_id
    first_key = _session_key(first_tool.prompts[0], 3)

    tool = _SessionTool()
    agent = _make_agent(tmp_path, tool, round_number=4)

    agent.generate_verification_report(_envelope(_results(4)))

    handle = tool.handles[0]
    assert handle.stage == "pinned", handle
    assert handle.session_id != recorded, handle
    assert load_session_id(_plan_dir(tmp_path), first_key) == recorded, (
        "the earlier round's record must stay untouched"
    )
    new_key = _session_key(tool.prompts[0], 4)
    assert new_key != first_key, (new_key, first_key)
    assert load_session_id(_plan_dir(tmp_path), new_key) == handle.session_id


def test_changed_results_do_not_reuse_the_session(tmp_path: Path):
    """A changed result is a changed prompt -- and a changed session."""
    first_tool = _SessionTool(fail_first=True)
    first = _make_agent(tmp_path, first_tool)
    first.generate_verification_report(_envelope(_results(4)), retry_llm=1)

    recorded = first_tool.handles[0].session_id

    changed = _results(4)
    changed[0]["status"] = "FAILED"
    changed[0]["actual_result"] = "the result changed"

    tool = _SessionTool()
    agent = _make_agent(tmp_path, tool)

    agent.generate_verification_report(_envelope(changed))

    handle = tool.handles[0]
    assert handle.stage == "pinned", handle
    assert handle.session_id != recorded, handle
    assert _session_key(tool.prompts[0], 3) != _session_key(
        first_tool.prompts[0], 3
    ), "a changed result is a changed prompt"


# ---------------------------------------------------------------------------
# 4. The chunk cache still answers a finished chunk.
# ---------------------------------------------------------------------------


def test_a_chunk_already_on_disk_is_not_asked_again(tmp_path: Path):
    """The session machinery stays out of the way of a finished chunk."""
    tool = _SessionTool()
    agent = _make_agent(tmp_path, tool)

    agent.generate_verification_report(_envelope(_results(4)))
    assert tool.calls == 1, tool.calls

    second_tool = _SessionTool()
    second = _make_agent(tmp_path, second_tool)

    second.generate_verification_report(_envelope(_results(4)))

    assert second_tool.calls == 0, (
        "the cached chunk must not be asked again: {}".format(
            second_tool.calls
        )
    )
    assert second_tool.handles == [], second_tool.handles
