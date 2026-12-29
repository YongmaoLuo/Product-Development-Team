"""The judgment's chunks are asked at the same time.

Background
----------
The judgment phase asks the model for a round's verdicts in **chunks**
(:meth:`Orchestrator._query_judgment_prompts`) — a handful of results
per call, each call answering with a small document, because one big
answer ran past the output token limit on 2026-12-23.

The chunking solved that and left the loop over the chunks **serial**.
A chunk carries at most :data:`JUDGMENT_CHUNK_MAX_RESULT_CHARS`
characters of result text, and one verification point's result is
usually bigger than that, so a 129-point round was 129 chunks of one
point each — and at about two minutes a chunk, three and a half hours
of asking questions whose answers do not depend on each other.

So the chunks are asked **concurrently**, at a bounded width
(:data:`JUDGMENT_CHUNK_CONCURRENCY`, moved by
:data:`JUDGMENT_CHUNK_CONCURRENCY_ENV`).

What these tests pin
--------------------
* the chunks really are asked at the same time (a barrier only lets go
  when two of them are in flight, so a serial loop cannot pass);
* the width is **bounded** — a chunk that runs beside another chunk
  does not run beside every chunk;
* the width can be turned down to one, which puts the judgment back
  where it was;
* every chunk that comes back whole is still written down;
* a chunk that never comes back whole costs **that chunk** — the other
  chunks keep their verdicts and their conclusions;
* a chunk that is already on disk is **not** asked again;
* each chunk dispatches on **its own** copy of the coding tool, and the
  copy still shares the provider pool;
* a **fatal** failure — the provider went away, the operator stopped the
  round — ends the round where the serial loop ended it: the chunks
  that have not started are not asked, and what came back whole is kept;
* the width has a **ceiling**: an environment variable may turn it up,
  but not past the number the framework declares.

The negative controls
---------------------
Each of the properties above has a way to go red, and each of
them was run:

* **the chunks run at the same time** — with the width turned down to
  one (``PDT_JUDGMENT_CHUNK_CONCURRENCY=1``) the barrier never lets go
  and ``test_the_chunks_are_asked_at_the_same_time`` fails;
* **a cached chunk is not asked again** — with the cache read removed
  (``_judgment_chunk_cache_read`` answering ``None``) the second pass
  asks every chunk again and
  ``test_a_cached_chunk_is_not_asked_again`` fails;
* **each chunk has its own dispatch state** — with the copy replaced by
  the agent's own tool the chunks share one instance and
  ``test_each_chunk_dispatches_on_its_own_tool`` fails;
* **a fatal failure ends the round** — with the early exit taken away
  (the abort gate, the ``break`` and the cancel sweep) the chunks
  behind the failure are asked as well, and
  ``test_a_fatal_failure_does_not_ask_the_chunks_that_have_not_started``,
  ``test_an_operator_stop_does_not_ask_the_chunks_that_have_not_started``
  and
  ``test_a_chunk_that_came_back_whole_is_kept_when_the_round_ends`` fail;
* **the width has a ceiling** — with the clamp taken away the width
  follows the chunk count, and
  ``test_the_width_is_never_above_the_ceiling`` and
  ``test_the_ceiling_holds_when_the_chunks_are_asked`` fail.
"""

from __future__ import annotations

import json
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from verification_agent import (  # noqa: E402
    JUDGMENT_CHUNK_CACHE_DIRNAME,
    JUDGMENT_CHUNK_CONCURRENCY,
    JUDGMENT_CHUNK_CONCURRENCY_ENV,
    JUDGMENT_CHUNK_CONCURRENCY_MAX,
    Orchestrator,
)
from verification_cancel import VerificationCancelled  # noqa: E402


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


class _ParallelTool:
    """A coding tool that answers chunks and records what it saw.

    Thread-safe on purpose: the judgment asks several chunks at the
    same time, and a double that was not thread-safe would fail for
    the wrong reason.

    The recorded state lives in a **dict**, not in attributes: the
    framework hands every chunk a COPY of the tool (one dispatch's
    state per copy), so a counter kept as an attribute would be copied
    per chunk and the test would count nothing.  A dict is shared by
    the copy; the lock and the dict are the two things every copy
    shares.
    """

    def __init__(
        self,
        never_whole: Optional[List[str]] = None,
        barrier: Optional[threading.Barrier] = None,
        hold: float = 0.0,
    ) -> None:
        self.state: Dict[str, Any] = {
            "calls": [],
            "prompts": [],
            "tools": [],
            "in_flight": 0,
            "max_in_flight": 0,
            "barrier_broken": False,
        }
        self.lock = threading.Lock()
        self.never_whole = list(never_whole or [])
        self.barrier = barrier
        self.hold = hold

    def query_json(
        self,
        prompt: Optional[str] = None,
        system_instruction: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        ids = _ids_in_prompt(prompt or "")
        with self.lock:
            self.state["calls"].append(ids)
            self.state["prompts"].append(prompt or "")
            self.state["tools"].append(self)
            self.state["in_flight"] += 1
            self.state["max_in_flight"] = max(
                self.state["max_in_flight"], self.state["in_flight"],
            )
        try:
            if self.barrier is not None:
                # The barrier only lets go when TWO chunks are in
                # flight at the same time.  A serial loop leaves the
                # first one waiting, the barrier breaks, and the test
                # says so.
                try:
                    self.barrier.wait()
                except threading.BrokenBarrierError:
                    with self.lock:
                        self.state["barrier_broken"] = True
            if self.hold:
                # Hold the slot, so the width is observable.
                time.sleep(self.hold)
            if ids == self.never_whole:
                # Never whole: one id never answered.
                return {"verification_results": _verdicts(ids)[:1]}
            return {"verification_results": _verdicts(ids)}
        finally:
            with self.lock:
                self.state["in_flight"] -= 1


def _make_agent(tmp_path: Path, tool: Any) -> Orchestrator:
    """Build an orchestrator over throwaway plan/project directories."""
    plan_dir = tmp_path / "plan"
    project_dir = tmp_path / "project"
    plan_dir.mkdir(parents=True, exist_ok=True)
    project_dir.mkdir(parents=True, exist_ok=True)
    agent = Orchestrator(
        plan_dir=plan_dir,
        project_dir=project_dir,
        coding_tool=tool,
    )
    agent._current_round = 3
    return agent


def _cache_entries(tmp_path: Path) -> List[Path]:
    """The cached chunks, in a stable order."""
    cache_dir = tmp_path / "plan" / JUDGMENT_CHUNK_CACHE_DIRNAME
    if not cache_dir.exists():
        return []
    return sorted(cache_dir.glob("*.json"))


# ---------------------------------------------------------------------------
# 1. The chunks are asked at the same time.
# ---------------------------------------------------------------------------


def test_the_chunks_are_asked_at_the_same_time(tmp_path: Path, monkeypatch):
    """Two chunks are in flight at once — a serial loop cannot pass this.

    The barrier is the proof and not a sleep: it only lets go when two
    chunks are inside the dispatch at the same time, so a loop that
    asked one chunk at a time would leave the first one waiting until
    the barrier broke.
    """
    monkeypatch.setenv(JUDGMENT_CHUNK_CONCURRENCY_ENV, "4")
    barrier = threading.Barrier(2, timeout=10)
    tool = _ParallelTool(barrier=barrier)
    agent = _make_agent(tmp_path, tool)

    report = agent.generate_verification_report(_envelope(_results(24)))

    assert not tool.state["barrier_broken"], (
        "two chunks must be in flight at the same time: the barrier never "
        "let go, so the chunks were asked one after the other"
    )
    assert tool.state["max_in_flight"] >= 2, tool.state["max_in_flight"]
    ids = [entry["id"] for entry in report["verification_results"]]
    assert ids == ["VP-{:03d}".format(index) for index in range(1, 25)], ids


def test_the_width_is_bounded(tmp_path: Path, monkeypatch):
    """A chunk does not run beside EVERY chunk — the width is a ceiling."""
    monkeypatch.setenv(JUDGMENT_CHUNK_CONCURRENCY_ENV, "2")
    tool = _ParallelTool(hold=0.05)
    agent = _make_agent(tmp_path, tool)

    agent.generate_verification_report(_envelope(_results(24)))

    assert len(tool.state["calls"]) == 6, tool.state["calls"]
    assert tool.state["max_in_flight"] <= 2, (
        "the width is a ceiling: {}".format(tool.state["max_in_flight"])
    )


def test_the_width_can_be_turned_down_to_one(tmp_path: Path, monkeypatch):
    """A width of one puts the judgment back where it was before 2026-12-29."""
    monkeypatch.setenv(JUDGMENT_CHUNK_CONCURRENCY_ENV, "1")
    tool = _ParallelTool()
    agent = _make_agent(tmp_path, tool)

    agent.generate_verification_report(_envelope(_results(8)))

    assert tool.state["max_in_flight"] == 1, tool.state["max_in_flight"]
    assert len(tool.state["calls"]) == 2, tool.state["calls"]


def test_a_width_that_is_not_a_number_is_the_default(tmp_path: Path, monkeypatch):
    """A width nobody chose is not a reason to ask more questions."""
    monkeypatch.setenv(JUDGMENT_CHUNK_CONCURRENCY_ENV, "many")
    tool = _ParallelTool()
    agent = _make_agent(tmp_path, tool)

    assert agent._judgment_chunk_concurrency() == JUDGMENT_CHUNK_CONCURRENCY


def test_the_width_is_never_below_one(tmp_path: Path, monkeypatch):
    """Zero is not a width: it would ask no chunk at all."""
    monkeypatch.setenv(JUDGMENT_CHUNK_CONCURRENCY_ENV, "0")
    tool = _ParallelTool()
    agent = _make_agent(tmp_path, tool)

    assert agent._judgment_chunk_concurrency() == 1


def test_the_width_is_never_above_the_ceiling(tmp_path: Path, monkeypatch):
    """A width nobody bounded is not a width anybody should pay for.

    The environment variable may turn the width up, but only up to the
    ceiling the framework declares: a round of 129 points is 129
    chunks, and a width of 129 would put 129 tool-using dispatches in
    flight at once.
    """
    monkeypatch.setenv(JUDGMENT_CHUNK_CONCURRENCY_ENV, "100000")
    tool = _ParallelTool()
    agent = _make_agent(tmp_path, tool)

    assert agent._judgment_chunk_concurrency() == JUDGMENT_CHUNK_CONCURRENCY_MAX


def test_the_ceiling_holds_when_the_chunks_are_asked(tmp_path: Path, monkeypatch):
    """The ceiling is the width the round actually runs at.

    Seventeen chunks are one more than the ceiling allows, so the
    width is the ceiling and not the number of chunks.
    """
    monkeypatch.setenv(JUDGMENT_CHUNK_CONCURRENCY_ENV, "100000")
    tool = _ParallelTool(hold=0.2)
    agent = _make_agent(tmp_path, tool)

    agent.generate_verification_report(_envelope(_results(68)))

    assert len(tool.state["calls"]) == 17, tool.state["calls"]
    assert tool.state["max_in_flight"] <= JUDGMENT_CHUNK_CONCURRENCY_MAX, (
        "the width is a ceiling: {}".format(tool.state["max_in_flight"])
    )


# ---------------------------------------------------------------------------
# 2. Every chunk is still written down.
# ---------------------------------------------------------------------------


def test_every_chunk_that_came_back_whole_is_written_down(tmp_path: Path):
    """The parallel path writes the same conclusions the serial one did."""
    tool = _ParallelTool()
    agent = _make_agent(tmp_path, tool)

    agent.generate_verification_report(_envelope(_results(24)))

    entries = _cache_entries(tmp_path)
    assert len(entries) == 6, entries
    written = set()
    for entry in entries:
        document = json.loads(entry.read_text(encoding="utf-8"))
        written.update(document["chunk_ids"])
    assert written == {"VP-{:03d}".format(index) for index in range(1, 25)}, (
        sorted(written)
    )


def test_a_chunk_that_never_came_back_whole_costs_only_that_chunk(
    tmp_path: Path,
):
    """The other chunks keep their verdicts — and their conclusions.

    The failing chunk is named, not "whichever call came second": the
    chunks are asked at the same time, so the order of the calls is not
    a thing the test can rely on.
    """
    bad = ["VP-005", "VP-006", "VP-007", "VP-008"]
    tool = _ParallelTool(never_whole=bad)
    agent = _make_agent(tmp_path, tool)

    report = agent.generate_verification_report(_envelope(_results(8)))

    # The chunk that came back whole is on disk; the one that never did
    # is not.
    entries = _cache_entries(tmp_path)
    assert len(entries) == 1, entries
    document = json.loads(entries[0].read_text(encoding="utf-8"))
    assert document["chunk_ids"] == [
        "VP-001", "VP-002", "VP-003", "VP-004",
    ], document["chunk_ids"]

    # And the round fell back to the executor's own report: every id is
    # there, and no partial judgment was sealed.
    ids = [entry["id"] for entry in report["verification_results"]]
    assert ids == ["VP-{:03d}".format(index) for index in range(1, 9)], ids


# ---------------------------------------------------------------------------
# 3. What may not be asked again.
# ---------------------------------------------------------------------------


def test_a_cached_chunk_is_not_asked_again(tmp_path: Path):
    """The cache answers the chunks it already holds — on the parallel path too."""
    envelope = _envelope(_results(24))
    first_tool = _ParallelTool()
    first = _make_agent(tmp_path, first_tool)

    first_report = first.generate_verification_report(envelope)
    assert len(first_tool.state["calls"]) == 6, first_tool.state["calls"]

    second_tool = _ParallelTool()
    second = _make_agent(tmp_path, second_tool)

    again = second.generate_verification_report(envelope)

    assert second_tool.state["calls"] == [], (
        "the cached chunks must not be asked again: {}".format(
            second_tool.state["calls"]
        )
    )
    assert again["verification_results"] == first_report["verification_results"]
    assert again["overall_status"] == first_report["overall_status"]


# ---------------------------------------------------------------------------
# 4. Each chunk dispatches on its own tool.
# ---------------------------------------------------------------------------


def test_each_chunk_dispatches_on_its_own_tool(tmp_path: Path):
    """One tool instance can only describe one dispatch at a time.

    The tool's per-dispatch state — the subprocess handle, the provider
    label, the reporter — lives on the instance, so two chunks on one
    instance overwrite each other's state and the timeout path kills the
    wrong child.
    """
    tool = _ParallelTool()
    agent = _make_agent(tmp_path, tool)

    agent.generate_verification_report(_envelope(_results(24)))

    seen = tool.state["tools"]
    assert len(seen) == 6, len(seen)
    assert all(seen_tool is not tool for seen_tool in seen), (
        "a chunk must not dispatch on the agent's own tool"
    )
    assert len({id(seen_tool) for seen_tool in seen}) == 6, (
        "each chunk must dispatch on its own copy: {}".format(seen)
    )


def test_the_copy_still_shares_the_provider_pool(tmp_path: Path):
    """The copy is shallow: the provider pool is a process fact.

    A copy that carried its own pool would stop counting the
    dispatches this phase makes, and the pool is what bounds how many
    of them reach a provider at once.

    The real tool is the one that has a pool, so this is where the real
    tool is asked.
    """
    from coding_tool import ClaudeCodingTool

    tool = ClaudeCodingTool(cwd=str(tmp_path), scene="verification")
    agent = _make_agent(tmp_path, tool)

    clone = agent._judgment_chunk_tool()

    assert clone is not None, "the tool must be copyable"
    assert clone is not tool
    assert clone._concurrency_tracker is tool._concurrency_tracker
    # The dispatch state is the copy's own.
    assert clone._excluded_provider_kinds is not tool._excluded_provider_kinds
    assert clone._quota_readmitted_providers is not tool._quota_readmitted_providers
    assert clone._current_process is None


# ---------------------------------------------------------------------------
# 5. A fatal failure ends the round.
# ---------------------------------------------------------------------------


class _FatalTool:
    """A tool whose first chunk dies fatally; the other chunks answer.

    The chunk that dies and the chunk that runs beside it meet at a
    **barrier** before either goes on, so both of them are inside the
    dispatch when the failure happens.  That is what turns the test
    into a proof and not a race:

    * the chunk beside the failing one is **already running** when the
      failure lands, so the round's early exit cannot skip it — it
      answers, and its answer is on disk;
    * the chunks behind them are the ones the early exit has to stop,
      and they are stopped because the failing chunk's worker closes
      the gate before it goes back to the pool for another chunk.

    The recorded state is a **dict**, for the reason
    :class:`_ParallelTool` gives: every chunk dispatches on a COPY of
    the tool, so an attribute counter would be copied per chunk and the
    test would count nothing.
    """

    def __init__(
        self,
        fatal_ids: List[str],
        fatal_error: BaseException,
        wait_ids: Optional[List[str]] = None,
    ) -> None:
        self.fatal_ids = list(fatal_ids)
        self.fatal_error = fatal_error
        self.wait_ids = list(wait_ids or [])
        self.state: Dict[str, Any] = {"calls": []}
        self.lock = threading.Lock()
        self.barrier = threading.Barrier(2, timeout=10)

    def query_json(
        self,
        prompt: Optional[str] = None,
        system_instruction: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        ids = _ids_in_prompt(prompt or "")
        with self.lock:
            self.state["calls"].append(list(ids))
        if ids in (self.fatal_ids, self.wait_ids):
            # The failing chunk and the chunk beside it meet here, so
            # both are inside the dispatch before either goes on.
            try:
                self.barrier.wait()
            except threading.BrokenBarrierError:
                pass
        if ids == self.fatal_ids:
            raise self.fatal_error
        if ids == self.wait_ids:
            # The chunk beside the failing one holds its slot a little
            # longer, so the round has certainly noticed the failure by
            # the time it is done.
            time.sleep(0.25)
        return {"verification_results": _verdicts(ids)}


def test_a_fatal_failure_does_not_ask_the_chunks_that_have_not_started(
    tmp_path: Path,
    monkeypatch,
):
    """The provider went away: the round ends there, as it did before.

    The serial loop raised on the first fatal failure and never asked
    the chunks behind it.  The parallel loop used to ask **every**
    chunk before it read a single result, so one provider outage cost
    the round its whole fan-out: six chunks here, and one chunk per
    point on a real 129-point round.

    The proof is the count.  With a width of two, only the two chunks
    that were already in flight may be asked — the four behind them
    are never asked at all.
    """
    monkeypatch.setenv(JUDGMENT_CHUNK_CONCURRENCY_ENV, "2")
    tool = _FatalTool(
        fatal_ids=["VP-001", "VP-002", "VP-003", "VP-004"],
        wait_ids=["VP-005", "VP-006", "VP-007", "VP-008"],
        fatal_error=RuntimeError("the provider went away"),
    )
    agent = _make_agent(tmp_path, tool)

    agent.generate_verification_report(_envelope(_results(24)), retry_llm=1)

    asked = tool.state["calls"]
    assert len(asked) == 2, (
        "only the chunks that were already in flight may be asked: "
        "{}".format(asked)
    )
    asked_ids = sorted(vp_id for ids in asked for vp_id in ids)
    assert asked_ids == [
        "VP-001", "VP-002", "VP-003", "VP-004",
        "VP-005", "VP-006", "VP-007", "VP-008",
    ], asked_ids


def test_an_operator_stop_does_not_ask_the_chunks_that_have_not_started(
    tmp_path: Path,
    monkeypatch,
):
    """A /stop is a fatal failure too: the queue behind it is not asked.

    The cancellation is not a chunk failure — it is the round's end —
    so the chunks that have not started are not asked, exactly as they
    are not asked when the provider goes away.
    """
    monkeypatch.setenv(JUDGMENT_CHUNK_CONCURRENCY_ENV, "2")
    tool = _FatalTool(
        fatal_ids=["VP-001", "VP-002", "VP-003", "VP-004"],
        wait_ids=["VP-005", "VP-006", "VP-007", "VP-008"],
        fatal_error=VerificationCancelled("plan-under-test"),
    )
    agent = _make_agent(tmp_path, tool)

    agent.generate_verification_report(_envelope(_results(24)), retry_llm=1)

    asked = tool.state["calls"]
    assert len(asked) == 2, (
        "only the chunks that were already in flight may be asked: "
        "{}".format(asked)
    )
    asked_ids = sorted(vp_id for ids in asked for vp_id in ids)
    assert asked_ids == [
        "VP-001", "VP-002", "VP-003", "VP-004",
        "VP-005", "VP-006", "VP-007", "VP-008",
    ], asked_ids


def test_a_chunk_that_came_back_whole_is_kept_when_the_round_ends(
    tmp_path: Path,
    monkeypatch,
):
    """The chunk that answered before the fatal is still written down.

    The early exit costs the round the chunks it has not paid for yet
    and nothing else: what came back whole is on disk, so the retry
    does not pay for it twice.
    """
    monkeypatch.setenv(JUDGMENT_CHUNK_CONCURRENCY_ENV, "2")
    tool = _FatalTool(
        fatal_ids=["VP-001", "VP-002", "VP-003", "VP-004"],
        wait_ids=["VP-005", "VP-006", "VP-007", "VP-008"],
        fatal_error=RuntimeError("the provider went away"),
    )
    agent = _make_agent(tmp_path, tool)

    agent.generate_verification_report(_envelope(_results(24)), retry_llm=1)

    entries = _cache_entries(tmp_path)
    assert len(entries) == 1, entries
    document = json.loads(entries[0].read_text(encoding="utf-8"))
    assert document["chunk_ids"] == [
        "VP-005", "VP-006", "VP-007", "VP-008",
    ], document["chunk_ids"]
