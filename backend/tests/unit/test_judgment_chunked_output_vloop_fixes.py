"""2026-12-23 — judgment output chunking (the "small blocks" fix).

The incident: a round's 98 results went out as three batches (48 / 39
/ 11), and each batch asked the model for **one whole report**.  One
answer of 37-59KB of characters is past the output token limit — two of
the three runs hit it, the CLI resumed, and ``coding_tool``'s
``result_text += block["text"]`` concatenated the truncated first half
with the complete second one.

The parser then cut the first *inner* object it could pair up out of
that broken document (``utils.json_repair._extract_json_slice``), so
the round received ``{"id": ..., "status": ..., "actual_result": ...,
"evidence": ...}`` where it expected a report — and three rounds in a
row died on ``Missing required field: overall_status``.

The fix, in one line: the model answers **one small
block at a time**, and the **framework** assembles the JSON.  A block
that comes back broken costs that block and nothing else.

Covers:
  * the chunking — a round is cut into small chunks, no id lost, none
    twice, every id covered;
  * the assembly — the chunks' verdicts become the round's report, and
    the outer verdict is **derived** by the framework, not taken from
    the model;
  * the extras — the model's own top-level fields travel into the
    report, and the two the framework owns stay the framework's;
  * the per-chunk retry — a bad chunk is asked again **by itself**,
    and the chunks that came back whole keep their verdicts;
  * the exhausted chunk — the round falls back to the deterministic
    report built from the executor's own results, and seals no partial
    judgment;
  * the truncated-and-resumed answer — the concatenation is not read as
    a valid chunk, and the chunk is asked again;
  * the inner object — a verdict-shaped document is not a chunk
    document;
  * the status vocabulary — a made-up status is a bad chunk;
  * the framework's shape guarantee — a verdict that comes back without
    ``actual_result`` / ``evidence`` still lands with both fields.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from utils.json_repair import parse_llm_json  # noqa: E402
from verification_agent import (  # noqa: E402
    JUDGMENT_CHUNK_ALLOWED_STATUSES,
    JUDGMENT_CHUNK_MAX_ATTEMPTS,
    JUDGMENT_CHUNK_MAX_ITEMS,
    JudgmentChunkFailed,
    JudgmentChunkInvalid,
    Orchestrator,
    _validate_judgment_chunk,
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


def _results(count: int, failed: tuple = ()) -> List[Dict[str, Any]]:
    """``count`` execution results; the ids in ``failed`` are FAILED."""
    return [
        {
            "id": "VP-{:03d}".format(index),
            "status": "FAILED" if "VP-{:03d}".format(index) in failed else "PASSED",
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
    The answer is a callable: ``answer(ids, attempt)`` returns the
    payload for the chunk that carries those ids.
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


def _make_agent(tmp_path: Path, tool: Any) -> Orchestrator:
    """Build an orchestrator over throwaway plan/project directories."""
    plan_dir = tmp_path / "plan"
    project_dir = tmp_path / "project"
    plan_dir.mkdir(parents=True, exist_ok=True)
    project_dir.mkdir(parents=True, exist_ok=True)
    return Orchestrator(
        plan_dir=plan_dir,
        project_dir=project_dir,
        coding_tool=tool,
    )


def _answering_tool(failed: tuple = ()) -> _ChunkTool:
    """A tool that answers every chunk with one verdict per id."""

    def _answer(ids: List[str], attempt: int) -> Dict[str, Any]:
        return {
            "verification_results": _verdicts(
                ids, "FAILED" if ids and ids[0] in failed else "PASSED",
            ),
        }

    return _ChunkTool(_answer)


# ---------------------------------------------------------------------------
# 1. The chunking: small chunks, no id lost, none twice.
# ---------------------------------------------------------------------------


def test_a_round_is_cut_into_small_chunks_with_every_id_covered(tmp_path: Path):
    """A round of twelve results goes out as chunks of four.

    The chunk size is what bounds the model's **answer**, and the
    answer is what went wrong: one batch of forty-eight results asked
    for one whole report, and the report did not fit the output token
    limit.
    """
    envelope = _envelope(_results(12))
    tool = _answering_tool()
    agent = _make_agent(tmp_path, tool)

    chunks = agent._judgment_chunks(envelope)

    assert len(chunks) > 1, "the round was supposed to be cut into chunks"
    for _prompt, ids in chunks:
        assert len(ids) <= JUDGMENT_CHUNK_MAX_ITEMS, (
            "a chunk of {} ids is over the chunk size of {} — the model's "
            "answer for it would be the size that ran past the output "
            "token limit".format(len(ids), JUDGMENT_CHUNK_MAX_ITEMS)
        )

    carried = [vp_id for _prompt, ids in chunks for vp_id in ids]
    expected = ["VP-{:03d}".format(index) for index in range(1, 13)]
    assert sorted(carried) == sorted(expected), carried
    assert len(carried) == len(set(carried)), "an id went out twice"

    # And the round is judged **in those chunks** — one call per chunk,
    # each call carrying that chunk's ids and no other.  The chunks are
    # asked at the same time (2026-12-29), so which call comes first is
    # not a thing the test can rely on.
    report = agent.generate_verification_report(envelope)
    assert len(tool.prompts) == len(chunks), tool.calls
    assert sorted(tool.calls) == sorted(
        ids for _prompt, ids in chunks
    ), tool.calls
    ids = [entry["id"] for entry in report["verification_results"]]
    assert ids == expected, ids


def test_a_small_round_is_still_one_chunk_and_one_call(tmp_path: Path):
    """A round that fits a chunk keeps the path it had: one call."""
    envelope = _envelope(_results(3))
    tool = _answering_tool()
    agent = _make_agent(tmp_path, tool)

    chunks = agent._judgment_chunks(envelope)
    assert len(chunks) == 1, chunks

    agent.generate_verification_report(envelope)
    assert len(tool.prompts) == 1, "the judgment phase made more than one call"


def test_an_empty_round_still_asks_once(tmp_path: Path):
    """A round with no results has nothing to judge, but it still asks."""
    envelope = _envelope([])
    tool = _answering_tool()
    agent = _make_agent(tmp_path, tool)

    agent.generate_verification_report(envelope)

    assert len(tool.prompts) == 1, tool.prompts
    assert tool.calls == [[]], tool.calls


def test_the_chunk_prompt_names_the_ids_this_chunk_answers(tmp_path: Path):
    """A chunk's prompt says which ids are its business.

    The prompt's plan section lists the round's **whole** plan — every
    verification point, not only this chunk's — so a model that reads
    it as its work list would judge points this chunk was never asked
    about.  The chunk names its own ids, and says the rest are not its
    business.
    """
    envelope = _envelope(_results(8))
    agent = _make_agent(tmp_path, _answering_tool())

    chunks = agent._judgment_chunks(envelope)
    assert len(chunks) > 1, chunks

    prompt, ids = chunks[0]
    assert "本块要判的验证点" in prompt, prompt[-800:]
    for vp_id in ids:
        assert vp_id in prompt
    # The other chunk's ids are in the plan section (the plan is the
    # whole round's), but they are not in this chunk's list.
    section = prompt.split("## 本块要判的验证点")[-1]
    for other_id in chunks[1][1]:
        assert other_id not in section, section


# ---------------------------------------------------------------------------
# 2. The assembly: the framework builds the report, not the model.
# ---------------------------------------------------------------------------


def test_the_chunks_become_the_rounds_report(tmp_path: Path):
    """Every chunk's verdicts land in the report, in the round's order."""
    envelope = _envelope(_results(9))
    tool = _answering_tool()
    agent = _make_agent(tmp_path, tool)

    report = agent.generate_verification_report(envelope)

    ids = [entry["id"] for entry in report["verification_results"]]
    assert ids == ["VP-{:03d}".format(index) for index in range(1, 10)], ids


def test_the_overall_verdict_is_derived_not_taken_from_the_model(tmp_path: Path):
    """The model does not get to say how the round went.

    The chunk protocol has no ``overall_status`` at all, and the
    framework derives the round's verdict from the entries — the same
    derivation the accounting layer uses.  A model that volunteers a
    verdict anyway does not change it.
    """
    envelope = _envelope(_results(4, failed=("VP-002",)))

    def _answer(ids: List[str], attempt: int) -> Dict[str, Any]:
        return {
            # The old protocol's outer verdict, volunteered anyway.
            "overall_status": "PASSED",
            "summary": "everything is fine",
            "verification_results": [
                {
                    "id": vp_id,
                    "status": "FAILED" if vp_id == "VP-002" else "PASSED",
                    "actual_result": "result of {}".format(vp_id),
                    "evidence": "log line",
                }
                for vp_id in ids
            ],
        }

    tool = _ChunkTool(_answer)
    agent = _make_agent(tmp_path, tool)

    report = agent.generate_verification_report(envelope)

    assert report["overall_status"] == "FAILED", report["overall_status"]
    # And the summary is the framework's — it counts the entries it
    # assembled, not the model's prose.
    assert "everything is fine" not in report.get("summary", "")
    assert "1" in report.get("summary", "")


def test_the_requirements_deviations_of_every_chunk_are_collected(tmp_path: Path):
    """A deviation is reported in the chunk that saw it, and kept."""
    envelope = _envelope(_results(5))

    def _answer(ids: List[str], attempt: int) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"verification_results": _verdicts(ids)}
        if ids and ids[0] == "VP-001":
            payload["requirement_deviations"] = [
                {
                    "verification_point_id": "VP-001",
                    "type": "missing",
                    "description": "the feature is not there",
                    "severity": "high",
                },
            ]
        return payload

    tool = _ChunkTool(_answer)
    agent = _make_agent(tmp_path, tool)

    report = agent.generate_verification_report(envelope)

    deviations = report.get("requirement_deviations") or []
    assert [d.get("verification_point_id") for d in deviations] == ["VP-001"]
    # A deviation is a deviation of the deliverable, so the round is
    # not a passed round (the derivation reads the deviations).
    assert report["overall_status"] == "PARTIAL", report["overall_status"]


def test_the_chunks_extra_fields_land_in_the_report(tmp_path: Path):
    """The model's own extra top-level fields travel with the chunk.

    The chunk protocol asks for verdicts, not for a report about the
    verdicts — but a model that volunteers extra fields
    (``confidence_score``, ``recommendation``) wrote them about the
    round, and something downstream may read them.  The old
    single-report path kept them and the merge still does
    (:func:`_merge_judgment_reports`), so the chunk path must not drop
    them on the way into the report.

    The two fields the **framework** owns are not the model's to write:
    the round's verdict is derived from the entries and the round's
    summary is written by the framework — so a model that volunteers
    them does not change them.
    """
    envelope = _envelope(_results(8, failed=("VP-002",)))

    def _answer(ids: List[str], attempt: int) -> Dict[str, Any]:
        return {
            # The round's verdict and its summary — volunteered anyway.
            "overall_status": "PASSED",
            "summary": "the model says everything is fine",
            # The model's own extra fields.
            "confidence_score": 0.95,
            "recommendation": "ready for deployment",
            "verification_results": [
                {
                    "id": vp_id,
                    "status": "FAILED" if vp_id == "VP-002" else "PASSED",
                    "actual_result": "result of {}".format(vp_id),
                    "evidence": "log line",
                }
                for vp_id in ids
            ],
        }

    tool = _ChunkTool(_answer)
    agent = _make_agent(tmp_path, tool)

    report = agent.generate_verification_report(envelope)

    # The round really was judged in several chunks, so this is the
    # merge path — the one that dropped the extras.
    assert len(tool.calls) > 1, tool.calls

    # The extra fields survive the chunking and the merge.
    assert report.get("confidence_score") == 0.95, report.get("confidence_score")
    assert report.get("recommendation") == "ready for deployment", (
        report.get("recommendation")
    )

    # And the two fields the framework owns are the framework's: the
    # round has a FAILED entry, so the verdict is FAILED — not the
    # model's PASSED — and the summary is the framework's own account of
    # the entries it assembled.
    assert report["overall_status"] == "FAILED", report["overall_status"]
    assert "the model says everything is fine" not in report.get("summary", "")
    assert "FAILED" in report.get("summary", ""), report.get("summary")


# ---------------------------------------------------------------------------
# 3. A bad chunk is asked again — by itself.
# ---------------------------------------------------------------------------


def test_a_bad_chunk_is_asked_again_and_the_other_chunks_are_not(tmp_path: Path):
    """The retry is per chunk: only the bad chunk is asked a second time.

    One of the round's chunks comes back short of the ids it was asked
    about.  The chunk is asked again **with the reason**, and the second
    ask carries the bad chunk's ids and nothing else — the chunk that
    came back whole is not asked again.

    The chunks are asked **at the same time** (2026-12-29), so "the
    chunk that comes back short" is named here rather than "the second
    call": which call comes second is not a thing the test can rely on.
    """
    envelope = _envelope(_results(8))

    bad = ["VP-005", "VP-006", "VP-007", "VP-008"]
    good = ["VP-001", "VP-002", "VP-003", "VP-004"]
    asks: Dict[str, int] = {}

    def _answer(ids: List[str], attempt: int) -> Dict[str, Any]:
        key = ",".join(ids)
        asks[key] = asks.get(key, 0) + 1
        if ids == bad and asks[key] == 1:
            # The chunk that comes back short: one id never answered.
            return {"verification_results": _verdicts(ids)[:2]}
        return {"verification_results": _verdicts(ids)}

    tool = _ChunkTool(_answer)
    agent = _make_agent(tmp_path, tool)

    report = agent.generate_verification_report(envelope)

    assert len(tool.prompts) == 3, tool.calls
    # The bad chunk is asked twice ...
    assert tool.calls.count(bad) == 2, tool.calls
    # ... and the chunk that came back whole is asked once.
    assert tool.calls.count(good) == 1, tool.calls
    # The second ask says what was wrong with the first one.  It is the
    # only prompt that names the contract the answer has to meet.
    retry_prompts = [prompt for prompt in tool.prompts
                     if "verification_results" in prompt]
    assert len(retry_prompts) == 1, tool.prompts
    assert "VP-008" in retry_prompts[0]

    # And the round's report is whole.
    ids = [entry["id"] for entry in report["verification_results"]]
    assert ids == ["VP-{:03d}".format(index) for index in range(1, 9)], ids
    assert report["overall_status"] == "PASSED", report["overall_status"]


def test_a_chunk_that_never_comes_back_whole_falls_back_to_the_executor(
    tmp_path: Path,
):
    """The chunk's own retries ran out: the round falls back, and seals
    no partial judgment.

    The report the round falls back to is the executor's own — whole,
    and authoritative — with the evidence of what never came back
    travelling with it.
    """
    envelope = _envelope(_results(8, failed=("VP-002",)))

    def _answer(ids: List[str], attempt: int) -> Dict[str, Any]:
        if ids == ["VP-005", "VP-006", "VP-007", "VP-008"]:
            # Never whole: one id never answered.
            return {"verification_results": _verdicts(ids)[:2]}
        return {"verification_results": _verdicts(ids)}

    tool = _ChunkTool(_answer)
    agent = _make_agent(tmp_path, tool)

    report = agent.generate_verification_report(envelope)

    # The bad chunk was asked again — by itself, and only twice.
    assert tool.calls.count(["VP-005", "VP-006", "VP-007", "VP-008"]) == (
        JUDGMENT_CHUNK_MAX_ATTEMPTS
    ), tool.calls

    # The report is the executor's own: every id, the FAILED one still
    # failed.  A half-report built on the chunks that survived is not
    # sealed.
    ids = [entry["id"] for entry in report["verification_results"]]
    assert ids == ["VP-{:03d}".format(index) for index in range(1, 9)], ids
    assert report["overall_status"] == "FAILED", report["overall_status"]

    merge = report.get("judgment_merge") or {}
    assert merge.get("merge_result") == "incomplete", merge
    assert "VP-007" in merge.get("missing_ids", []), merge


# ---------------------------------------------------------------------------
# 4. The truncated-and-resumed answer.
# ---------------------------------------------------------------------------


def test_the_truncated_plus_resumed_answer_is_not_read_as_a_chunk(
    tmp_path: Path,
):
    """The CLI's resume concatenates the truncated half with the whole one.

    That is what the coding tool hands the judgment layer, and the
    parser cuts the first *inner* object it can pair up out of it — so
    the answer that arrives is a single verdict, not a chunk document.
    The chunk must not take it for one.
    """
    # The first half: a whole report, cut off mid-way.
    truncated = (
        '{"verification_results": [{"id": "VP-001", "status": "PASSED", '
        '"actual_result": "ok", "evidence": "log line"}, {"id": "VP-002", '
        '"status": "PASSED", "actual_result": "ok", "evi'
    )
    # The second half: the CLI resumed and wrote the whole thing again.
    resumed = (
        '{"verification_results": [{"id": "VP-001", "status": "PASSED", '
        '"actual_result": "ok", "evidence": "log line"}, {"id": "VP-002", '
        '"status": "PASSED", "actual_result": "ok", "evidence": "log line"}]}'
    )
    concatenated = truncated + resumed

    # What the parser makes of it — this is the production path, the
    # same ``parse_llm_json`` the coding tool calls.
    parsed = parse_llm_json(concatenated)
    assert "verification_results" not in parsed, (
        "the parsed answer is not a chunk document — that is the hazard "
        "this test pins: {}".format(parsed)
    )

    def _answer(ids: List[str], attempt: int) -> Dict[str, Any]:
        if attempt == 1:
            # The first answer is the concatenated one, parsed the way
            # the coding tool parses it.
            return parse_llm_json(concatenated)
        return {"verification_results": _verdicts(ids)}

    tool = _ChunkTool(_answer)
    agent = _make_agent(tmp_path, tool)

    report = agent.generate_verification_report(_envelope(_results(2)))

    # The chunk was asked again — the broken answer was not accepted.
    assert len(tool.prompts) == 2, tool.calls
    ids = [entry["id"] for entry in report["verification_results"]]
    assert ids == ["VP-001", "VP-002"], ids


def test_a_verdict_shaped_document_is_normalized_into_a_chunk_document():
    """The inner object is a verdict **about the one id the chunk asked**.

    ``{"id": ..., "status": ..., "actual_result": ..., "evidence": ...}``
    is a verdict, and a chunk that asked about **exactly one** id can be
    answered by exactly that verdict.  It is the same answer as the chunk
    document, without the envelope — so it is normalized into one and
    checked by the ordinary rules (the id must be the chunk's, the status
    must be known, the fields must be text).
    """
    inner = {
        "id": "VP-001",
        "status": "PASSED",
        "actual_result": "ok",
        "evidence": "log line",
    }

    document = _validate_judgment_chunk(inner, ["VP-001"])

    entries = document["verification_results"]
    assert len(entries) == 1, entries
    assert entries[0]["id"] == "VP-001", entries
    assert entries[0]["status"] == "PASSED", entries
    # The verdict's own fields survive the normalization.
    assert entries[0]["actual_result"] == "ok", entries
    assert entries[0]["evidence"] == "log line", entries


def test_a_bare_verdict_for_a_multi_id_chunk_is_still_a_bad_chunk():
    """A multi-id chunk is not answered by one bare verdict.

    A chunk that carries several ids needs a verdict for **each** of
    them.  A bare verdict is what a truncated answer gets cut down to,
    and accepting it for a multi-id chunk would silently drop the other
    ids — the round would seal a judgment about part of its evidence.

    This is the negative control the truncated-and-resumed answer relies
    on: that answer parses into a bare verdict, and the chunk it belongs
    to carries two ids, so it must be refused.
    """
    inner = {
        "id": "VP-001",
        "status": "PASSED",
        "actual_result": "ok",
        "evidence": "log line",
    }

    with pytest.raises(JudgmentChunkInvalid) as excinfo:
        _validate_judgment_chunk(inner, ["VP-001", "VP-002"])

    assert excinfo.value.chunk_ids == ["VP-001", "VP-002"]
    assert "verification_results" in excinfo.value.reason


def test_a_bare_verdict_about_another_id_is_a_bad_chunk():
    """A bare verdict for an id the chunk did not ask about is refused."""
    inner = {
        "id": "VP-009",
        "status": "PASSED",
        "actual_result": "ok",
        "evidence": "log line",
    }

    with pytest.raises(JudgmentChunkInvalid) as excinfo:
        _validate_judgment_chunk(inner, ["VP-001"])

    assert "verification_results" in excinfo.value.reason


def test_a_bare_verdict_without_a_status_is_a_bad_chunk():
    """Without a status there is no verdict to normalize — the chunk is bad."""
    inner = {"id": "VP-001", "actual_result": "ok", "evidence": "log line"}

    with pytest.raises(JudgmentChunkInvalid) as excinfo:
        _validate_judgment_chunk(inner, ["VP-001"])

    assert "verification_results" in excinfo.value.reason


def test_a_bare_verdict_with_a_made_up_status_is_a_bad_chunk():
    """The status vocabulary is unchanged by the normalization.

    A bare verdict is wrapped and then checked by the ordinary rules —
    a status the framework does not know is still a bad chunk.
    """
    inner = {
        "id": "VP-001", "status": "PASS",
        "actual_result": "ok", "evidence": "log line",
    }

    with pytest.raises(JudgmentChunkInvalid) as excinfo:
        _validate_judgment_chunk(inner, ["VP-001"])

    assert "PASS" in str(excinfo.value)


def test_a_top_level_array_is_normalized_into_a_chunk_document():
    """The verdicts without the wrapper are the same answer.

    ``[ {...}, {...} ]`` is what a model writes when it answers with the
    verdicts and forgets the envelope.  It is wrapped into the document
    shape and checked by the ordinary rules.
    """
    payload = _verdicts(["VP-001", "VP-002"])

    document = _validate_judgment_chunk(payload, ["VP-001", "VP-002"])

    entries = document["verification_results"]
    assert [entry["id"] for entry in entries] == ["VP-001", "VP-002"], entries
    assert all(entry["status"] == "PASSED" for entry in entries), entries


def test_an_empty_array_for_a_chunk_with_ids_is_a_bad_chunk():
    """An empty array is not "no verdict" — it is a missing one.

    The chunk was asked about ids; an empty array answers none of them,
    so the missing rule applies.
    """
    with pytest.raises(JudgmentChunkInvalid) as excinfo:
        _validate_judgment_chunk([], ["VP-001"])

    assert excinfo.value.missing_ids == ["VP-001"]


def test_an_empty_array_for_a_chunk_with_nothing_to_judge_is_fine():
    """A chunk with no ids has no verdict to lose — an empty array is legal."""
    document = _validate_judgment_chunk([], [])

    assert document["verification_results"] == [], document


def test_a_list_that_is_not_a_list_of_verdicts_is_a_bad_chunk():
    """Not every array is an array of verdicts."""
    with pytest.raises(JudgmentChunkInvalid):
        _validate_judgment_chunk(["not", "a", "chunk"], ["VP-001"])


def test_the_failed_chunk_carries_the_raw_answer_snippet(tmp_path: Path):
    """A chunk that never came back whole leaves its last answer behind.

    "the answer was the wrong shape" is not enough to locate the problem
    — the operator has to see **what came back**.  The snippet is the
    original answer, truncated, so the log stays readable.
    """
    envelope = _envelope(_results(8, failed=("VP-002",)))

    def _answer(ids: List[str], attempt: int) -> Dict[str, Any]:
        if ids == ["VP-005", "VP-006", "VP-007", "VP-008"]:
            # Never whole: one id never answered.
            return {"verification_results": _verdicts(ids)[:2]}
        return {"verification_results": _verdicts(ids)}

    tool = _ChunkTool(_answer)
    agent = _make_agent(tmp_path, tool)

    # The chunk that carries the four ids — asked with its **real** prompt,
    # so the fake coding tool sees the ids it is supposed to answer for.
    chunks = agent._judgment_chunks(envelope)
    prompt, ids = next(
        (prompt, ids) for prompt, ids in chunks
        if ids == ["VP-005", "VP-006", "VP-007", "VP-008"]
    )

    with pytest.raises(JudgmentChunkFailed) as excinfo:
        agent._query_judgment_chunk(prompt, list(ids))

    failure = excinfo.value
    assert failure.raw_snippet, (
        "a failed chunk must leave the raw answer behind"
    )
    assert len(failure.raw_snippet) <= 800, len(failure.raw_snippet)
    assert "VP-005" in failure.raw_snippet, failure.raw_snippet
    # And the snippet is visible in the message the top level logs.
    assert failure.raw_snippet in str(failure), str(failure)


def test_a_well_formed_chunk_carries_no_snippet():
    """The success path leaves nothing behind — there is nothing to find."""
    document = _validate_judgment_chunk(
        {"verification_results": _verdicts(["VP-001"])}, ["VP-001"],
    )

    assert "raw_snippet" not in document, document


def test_the_raw_snippet_is_truncated_to_a_readable_size():
    """A huge answer must not flood the log."""
    from verification_agent import _raw_snippet

    snippet = _raw_snippet({"verification_results": ["x" * 10000]})

    assert len(snippet) <= 800, len(snippet)


def test_a_document_without_the_verdicts_array_is_a_bad_chunk():
    """The chunk document's own required field is missing."""
    with pytest.raises(JudgmentChunkInvalid):
        _validate_judgment_chunk({"overall_status": "PASSED"}, ["VP-001"])


def test_a_made_up_status_is_a_bad_chunk():
    """A status the framework does not know is a bad chunk."""
    payload = {"verification_results": [{"id": "VP-001", "status": "PASS"}]}

    with pytest.raises(JudgmentChunkInvalid) as excinfo:
        _validate_judgment_chunk(payload, ["VP-001"])

    assert "PASS" in str(excinfo.value)


def test_the_status_vocabulary_is_the_frameworks_own():
    """The chunk contract uses the framework's vocabulary, not a new one."""
    for status in ("PASSED", "FAILED", "SKIPPED", "PARTIAL"):
        assert status in JUDGMENT_CHUNK_ALLOWED_STATUSES
    # The executor's own words are in it too — the judgment layer may
    # copy an UNKNOWN through.
    assert "UNKNOWN" in JUDGMENT_CHUNK_ALLOWED_STATUSES


# ---------------------------------------------------------------------------
# 5. The framework's shape guarantee.
# ---------------------------------------------------------------------------


def test_a_verdict_without_its_text_fields_still_lands_with_both(tmp_path: Path):
    """The framework guarantees the shape of the record it assembles.

    A verdict that comes back without ``actual_result`` or ``evidence``
    still lands in the report with both fields present, and the
    placeholder says out loud that the judgment layer did not write
    them.  The JSON's shape is the framework's business, not the
    model's.
    """
    envelope = _envelope(_results(2))

    def _answer(ids: List[str], attempt: int) -> Dict[str, Any]:
        return {
            "verification_results": [
                {"id": vp_id, "status": "PASSED"} for vp_id in ids
            ],
        }

    tool = _ChunkTool(_answer)
    agent = _make_agent(tmp_path, tool)

    report = agent.generate_verification_report(envelope)

    for entry in report["verification_results"]:
        assert entry.get("actual_result"), entry
        assert entry.get("evidence"), entry
    # A terse answer is not a bad chunk — the round keeps its verdicts.
    assert len(tool.prompts) == 1, tool.calls


def test_an_id_the_chunk_was_not_asked_about_is_dropped_not_kept(tmp_path: Path):
    """The round's own guardrail decides what happens to an invented id.

    The 2026-12-15 production incident decided it: an invented
    criterion is **dropped**, not a reason to throw the round away.
    The chunk is asked again first — and if the model keeps inventing,
    the invented verdict is dropped and the chunk's own verdicts are
    kept.
    """
    envelope = _envelope(_results(2))

    def _answer(ids: List[str], attempt: int) -> Dict[str, Any]:
        verdicts = _verdicts(ids)
        verdicts.append({
            "id": "VP-999",
            "status": "FAILED",
            "actual_result": "a criterion nobody asked about",
            "evidence": "stale",
        })
        return {"verification_results": verdicts}

    tool = _ChunkTool(_answer)
    agent = _make_agent(tmp_path, tool)

    report = agent.generate_verification_report(envelope)

    ids = [entry["id"] for entry in report["verification_results"]]
    assert ids == ["VP-001", "VP-002"], ids
    assert report["overall_status"] == "PASSED", report["overall_status"]


def test_a_chunk_that_loses_an_id_is_a_bad_chunk():
    """A verdict that never came back is a bad chunk, not a short one."""
    payload = {"verification_results": _verdicts(["VP-001"])}

    with pytest.raises(JudgmentChunkInvalid) as excinfo:
        _validate_judgment_chunk(payload, ["VP-001", "VP-002"])

    assert excinfo.value.missing_ids == ["VP-002"]
    assert excinfo.value.invented_ids == []


def test_a_verdict_that_came_back_twice_is_a_bad_chunk():
    """One id, two verdicts: the merge would have to pick one."""
    payload = {
        "verification_results": _verdicts(["VP-001"]) + _verdicts(["VP-001"]),
    }

    with pytest.raises(JudgmentChunkInvalid) as excinfo:
        _validate_judgment_chunk(payload, ["VP-001"])

    assert excinfo.value.duplicate_ids == ["VP-001"]


def test_a_chunk_document_that_is_not_json_is_a_bad_chunk():
    """The answer is not even an object — a bad chunk, asked again."""
    with pytest.raises(JudgmentChunkInvalid):
        _validate_judgment_chunk(["not", "a", "chunk"], ["VP-001"])


# ---------------------------------------------------------------------------
# 6. The chunk's own size is a constant, not a magic number.
# ---------------------------------------------------------------------------


def test_the_chunk_size_is_a_named_constant():
    """The chunk size is tunable, and it says what it bounds."""
    assert JUDGMENT_CHUNK_MAX_ITEMS >= 1
    assert JUDGMENT_CHUNK_MAX_ATTEMPTS >= 1
    # The four-item chunk keeps a small round to a single call — the
    # behaviour the round had before the chunking.
    assert JUDGMENT_CHUNK_MAX_ITEMS >= 4
