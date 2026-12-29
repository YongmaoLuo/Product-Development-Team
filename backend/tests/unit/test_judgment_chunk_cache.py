"""A judged chunk that was written down can be read back.

Background
----------
The judgment phase asks the model for the round's verdicts **at the same
time** (:meth:`Orchestrator._query_judgment_prompts`), and every
chunk that comes back whole is checked against the chunk contract
before it is used.

Those conclusions used to live in RAM only -- in the ``parts`` list of
that method.  A round whose judgment was interrupted (the server went
down, the worker was killed) lost every chunk it had already paid for,
and the next attempt asked the model for all of them again.  On
2026-12-23 a round's judgment ran from 21:50 to 01:00, the worker was
SIGTERMed at the end of it, and all of it was gone.

So a chunk that passed the validation is now written down under the
plan's own directory and can be read back when the judgment is entered
again in the same round.

What these tests pin
--------------------
* a judged chunk is written down, and the entry says which round it
  belongs to;
* a second pass over the same plan and the same round asks the model
  **nothing** -- the conclusions are on disk;
* an interrupted judgment asks only the chunks that are missing: the
  ones that came back whole before the interruption are not paid for
  twice;
* a chunk from **another round** is not used: the prompt says nothing
  about the round it was asked in, so the round is checked;
* a chunk whose **results changed** is not used: the prompt carries the
  results, so a changed result is a changed prompt;
* a chunk that never came back whole is **not** written down;
* an entry that does not hold up against the chunk contract any more
  (a tampered file) is not used: the chunk is asked instead.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from verification_agent import (  # noqa: E402
    JUDGMENT_CHUNK_CACHE_DIRNAME,
    JUDGMENT_CHUNK_MAX_ITEMS,
    Orchestrator,
)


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


class _ChunkTool:
    """A coding tool that answers one judgment chunk at a time.

    It records every prompt it was given, so a test can assert both
    HOW MANY calls the judgment phase made and WHAT each prompt held.
    """

    def __init__(self, answer: Any) -> None:
        self.prompts: List[str] = []
        self.calls: List[List[str]] = []
        self._answer = answer

    def query_json(
        self,
        prompt: Optional[str] = None,
        system_instruction: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        self.prompts.append(prompt or "")
        ids = _ids_in_prompt(prompt or "")
        self.calls.append(ids)
        payload = self._answer(ids, len(self.calls))
        if isinstance(payload, BaseException):
            raise payload
        return payload


def _answering_tool() -> _ChunkTool:
    """A tool that answers every chunk with one verdict per id."""

    def _answer(ids: List[str], attempt: int) -> Dict[str, Any]:
        return {"verification_results": _verdicts(ids)}

    return _ChunkTool(_answer)


def _make_agent(tmp_path: Path, tool: Any) -> Orchestrator:
    """Build an orchestrator over throwaway plan/project directories.

    The plan directory is the one the cache is written into, so a second
    agent over the same ``tmp_path`` sees what the first one wrote --
    which is what a restart sees.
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
    # The round the agent is judging -- the cache records it beside
    # every conclusion, so a conclusion from another round cannot be
    # mistaken for this one's.
    agent._current_round = 3
    return agent


def _cache_dir(tmp_path: Path) -> Path:
    """Where the judged chunks are written."""
    return tmp_path / "plan" / JUDGMENT_CHUNK_CACHE_DIRNAME


def _cache_entries(tmp_path: Path) -> List[Path]:
    """The cached chunks, in a stable order."""
    cache_dir = _cache_dir(tmp_path)
    if not cache_dir.exists():
        return []
    return sorted(cache_dir.glob("*.json"))


# ---------------------------------------------------------------------------
# 1. The chunk is written down.
# ---------------------------------------------------------------------------


def test_a_judged_chunk_is_written_down(tmp_path: Path):
    """Every chunk that came back whole reaches the disk."""
    envelope = _envelope(_results(8))
    agent = _make_agent(tmp_path, _answering_tool())

    agent.generate_verification_report(envelope)

    entries = _cache_entries(tmp_path)
    assert len(entries) == 2, entries
    document = json.loads(entries[0].read_text(encoding="utf-8"))
    assert document["version"] == 1
    assert document["round"] == 3
    assert document["chunk_ids"], document
    assert document["document"]["verification_results"], document


def test_the_cache_lives_under_the_plan_directory(tmp_path: Path):
    """The conclusion outlives the process that reached it.

    The plan directory is the one place a chunk's conclusion can live
    that survives the round: the worker's sandbox is deleted with the
    handle, and the repository's tree is not this plan's to write into.
    """
    envelope = _envelope(_results(8))
    agent = _make_agent(tmp_path, _answering_tool())

    agent.generate_verification_report(envelope)

    assert _cache_dir(tmp_path).is_dir()
    assert not (tmp_path / "project" / JUDGMENT_CHUNK_CACHE_DIRNAME).exists()


# ---------------------------------------------------------------------------
# 2. The second pass does not pay for the same chunk twice.
# ---------------------------------------------------------------------------


def test_a_second_pass_over_the_same_plan_asks_nothing(tmp_path: Path):
    """The conclusions are on disk, so the model is not asked again."""
    envelope = _envelope(_results(8))
    first_tool = _answering_tool()
    first = _make_agent(tmp_path, first_tool)

    report = first.generate_verification_report(envelope)
    assert len(first_tool.calls) == 2, first_tool.calls

    second_tool = _answering_tool()
    second = _make_agent(tmp_path, second_tool)

    again = second.generate_verification_report(envelope)

    assert second_tool.calls == [], (
        "the cached chunks must not be asked again: {}".format(second_tool.calls)
    )
    assert again["verification_results"] == report["verification_results"]
    assert again["overall_status"] == report["overall_status"]


def test_an_interrupted_judgment_asks_only_what_is_missing(tmp_path: Path):
    """The incident itself: the round is interrupted, and picks up where it was.

    One chunk came back whole and was written down; the provider died on
    the other one.  The next attempt pays for the dead chunk only -- the
    one that came back whole is already on disk.

    The provider dies on the chunk that carries VP-005..VP-008 --
    named, not "whichever call came second": the chunks are asked at
    the same time (2026-12-29), so which call comes second is not a
    thing the test can rely on.
    """

    class _InterruptedTool:
        """Answers one chunk; the provider goes away on the other."""

        def __init__(self) -> None:
            self.calls: List[List[str]] = []

        def query_json(self, prompt=None, system_instruction=None, **kwargs):
            ids = _ids_in_prompt(prompt or "")
            self.calls.append(ids)
            if ids == ["VP-005", "VP-006", "VP-007", "VP-008"]:
                raise RuntimeError("the provider went away")
            return {"verification_results": _verdicts(ids)}

    tool = _InterruptedTool()
    agent = _make_agent(tmp_path, tool)

    agent.generate_verification_report(_envelope(_results(8)), retry_llm=1)

    assert len(tool.calls) == 2, tool.calls
    assert len(_cache_entries(tmp_path)) == 1, _cache_entries(tmp_path)

    second_tool = _answering_tool()
    second = _make_agent(tmp_path, second_tool)

    report = second.generate_verification_report(_envelope(_results(8)))

    assert second_tool.calls == [
        ["VP-005", "VP-006", "VP-007", "VP-008"]
    ], second_tool.calls
    ids = [entry["id"] for entry in report["verification_results"]]
    assert ids == ["VP-{:03d}".format(index) for index in range(1, 9)], ids


# ---------------------------------------------------------------------------
# 3. What may not be reused.
# ---------------------------------------------------------------------------


def test_a_chunk_from_another_round_is_not_used(tmp_path: Path):
    """The prompt says nothing about the round, so the round is checked."""
    envelope = _envelope(_results(8))
    first = _make_agent(tmp_path, _answering_tool())
    first.generate_verification_report(envelope)

    tool = _answering_tool()
    second = _make_agent(tmp_path, tool)
    second._current_round = 4

    second.generate_verification_report(envelope)

    assert len(tool.calls) == 2, (
        "another round's conclusion is not this round's: {}".format(tool.calls)
    )


def test_a_chunk_whose_results_changed_is_not_used(tmp_path: Path):
    """A changed result is a changed prompt -- and only for its own chunk.

    The chunk's prompt carries the round's plan and **its own** results,
    so a result that changed changes that chunk's prompt and leaves the
    other chunk's prompt alone.
    """
    envelope = _envelope(_results(8))
    first = _make_agent(tmp_path, _answering_tool())
    first.generate_verification_report(envelope)

    changed = _results(8)
    changed[0]["status"] = "FAILED"
    changed[0]["actual_result"] = "the result changed"

    tool = _answering_tool()
    second = _make_agent(tmp_path, tool)

    second.generate_verification_report(_envelope(changed))

    assert tool.calls == [["VP-001", "VP-002", "VP-003", "VP-004"]], tool.calls


def test_a_chunk_that_never_came_back_whole_is_not_written_down(
    tmp_path: Path,
):
    """A bad chunk costs that chunk -- and nothing is written for it."""

    def _answer(ids: List[str], attempt: int) -> Dict[str, Any]:
        if ids == ["VP-005", "VP-006", "VP-007", "VP-008"]:
            # Never whole: one id never answered.
            return {"verification_results": _verdicts(ids)[:2]}
        return {"verification_results": _verdicts(ids)}

    tool = _ChunkTool(_answer)
    agent = _make_agent(tmp_path, tool)

    agent.generate_verification_report(_envelope(_results(8)))

    entries = _cache_entries(tmp_path)
    assert len(entries) == 1, entries
    document = json.loads(entries[0].read_text(encoding="utf-8"))
    assert document["chunk_ids"] == [
        "VP-001", "VP-002", "VP-003", "VP-004",
    ], document["chunk_ids"]


def test_an_entry_that_does_not_hold_up_is_not_used(tmp_path: Path):
    """A tampered entry is asked again, not trusted."""
    envelope = _envelope(_results(8))
    agent = _make_agent(tmp_path, _answering_tool())
    agent.generate_verification_report(envelope)

    # Tamper with one entry: it no longer covers the chunk it belongs to.
    entry_path = _cache_entries(tmp_path)[0]
    entry = json.loads(entry_path.read_text(encoding="utf-8"))
    entry["document"]["verification_results"] = []
    entry_path.write_text(json.dumps(entry), encoding="utf-8")

    tool = _answering_tool()
    second = _make_agent(tmp_path, tool)

    second.generate_verification_report(envelope)

    assert len(tool.calls) == 1, (
        "the tampered chunk must be asked again: {}".format(tool.calls)
    )


def test_the_chunk_size_is_not_the_cache_size(tmp_path: Path):
    """The round is still cut into chunks -- the cache does not merge them."""
    envelope = _envelope(_results(12))
    tool = _answering_tool()
    agent = _make_agent(tmp_path, tool)

    agent.generate_verification_report(envelope)

    assert len(tool.calls) == 3, tool.calls
    for ids in tool.calls:
        assert len(ids) <= JUDGMENT_CHUNK_MAX_ITEMS, ids
    assert len(_cache_entries(tmp_path)) == 3, _cache_entries(tmp_path)
