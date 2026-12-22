"""2026-12-20 — judgment merge completeness gate (defect 5, merge side).

Task 11 sharded the round's judgment prompts.  This closes the other
half of the same defect: the **merge** back.

A sharded round is judged in several prompts, and the batches are
merged into one verdict set.  A merge that comes back **short** — a
verdict that never arrived, an id that arrived twice, an id the round
never asked about — is a verdict over part of the evidence, and it is
exactly how a round comes back green over a deliverable whose four
FAILED entries went missing.

So the merge is checked before the report is sealed:

  * the verdicts must cover the round's results exactly — one verdict
    per result, no id twice, no id the round never asked about;
  * a merge that fails the check does not seal a partial report: the
    round falls back to the deterministic report built from the
    executor's own results — whole, and authoritative — with the
    evidence of what went missing travelling with it, so the refusal is
    never silent;
  * the round says what it did — how many batches, which verification
    points each batch carried, and whether the merge came back whole;
  * and the derivation itself refuses to call a truncated verdict set
    PASSED — the second line of defence behind the gate.

Covers:
  * ``_merge_judgment_verdicts`` — a partial merge is refused;
  * ``_merge_judgment_verdicts`` — a duplicate id and an unknown id
    are refused, not silently deduplicated;
  * ``_merge_judgment_verdicts`` — 82 verdicts with 4 FAILED merge
    whole;
  * the agent — a refused merge falls back to the fallback report, and
    no partial report is sealed;
  * the agent — the merge is observable (batch count, per-batch ids,
    merge result);
  * ``_derive_overall_status`` — a truncated verdict set is unjudged,
    never PASSED.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from verification_agent import (
    JUDGMENT_PROMPT_CHAR_BUDGET,
    JudgmentMergeIncomplete,
    Orchestrator,
    _derive_overall_status,
    _merge_judgment_verdicts,
)


# ---------------------------------------------------------------------------
# The incident's own shape
# ---------------------------------------------------------------------------

#: How many results the incident's round had.
INCIDENT_RESULT_COUNT = 82

#: The four that went missing.  Their positions are the tail of the
#: round — the place a truncated prompt used to cut.
INCIDENT_FAILED_IDS = ("VP-059", "VP-071", "VP-077", "VP-080")


def _expected_ids(count: int = INCIDENT_RESULT_COUNT) -> List[str]:
    """The round's result ids, in order."""
    return [f"VP-{index:03d}" for index in range(1, count + 1)]


def _verdicts(
    ids: List[str],
    failed_ids: Any = (),
    status: str = "PASSED",
) -> List[Dict[str, Any]]:
    """One verdict entry per id."""
    failed = set(failed_ids)
    return [
        {
            "id": vp_id,
            "status": "FAILED" if vp_id in failed else status,
            "actual_result": "result",
            "evidence": "evidence",
        }
        for vp_id in ids
    ]


# ---------------------------------------------------------------------------
# The agent seam
# ---------------------------------------------------------------------------


class RecordingTool:
    """A coding tool that answers a judgment prompt with one entry per
    result block the prompt carries.

    It records every prompt it was given, so a test can assert both
    HOW MANY calls the judgment phase made and WHAT each prompt held.
    """

    def __init__(self, drop_ids: Any = ()) -> None:
        self.drop_ids = set(drop_ids)
        self.prompts: List[str] = []

    def query_json(
        self,
        prompt: Optional[str] = None,
        system_instruction: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        self.prompts.append(prompt or "")
        # Only the results section carries verdicts; the plan section
        # above it lists the same ids as headings.
        results = (prompt or "").split("## 执行结果")[-1]
        entries = []
        for vp_id, status in re.findall(
            r"^### (VP-\d+): (\S+)$", results, flags=re.M
        ):
            if vp_id in self.drop_ids:
                # The defect this gate exists for: a verdict that never
                # comes back.
                continue
            entries.append({"id": vp_id, "status": status})
        failed = any(entry["status"] == "FAILED" for entry in entries)
        return {
            "overall_status": "FAILED" if failed else "PASSED",
            "verification_results": entries,
        }


def _make_agent(tmp_path: Path, tool: Any = None) -> Orchestrator:
    """Build an orchestrator over throwaway plan/project directories."""
    plan_dir = tmp_path / "plan"
    project_dir = tmp_path / "project"
    plan_dir.mkdir(parents=True, exist_ok=True)
    project_dir.mkdir(parents=True, exist_ok=True)
    return Orchestrator(
        plan_dir=plan_dir,
        project_dir=project_dir,
        coding_tool=tool or RecordingTool(),
    )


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


def _oversized_envelope(
    agent: Orchestrator,
    count: int = 4,
    failed_ids: Any = (),
) -> Dict[str, Any]:
    """An envelope whose results do NOT fit into one judgment prompt.

    The size is derived from the agent's own budget, so the test does
    not hard-code the ceiling: it asks the agent how much room one
    prompt has and makes the round bigger than that.  The round is then
    judged in several batches — which is the path the merge lives on.
    """
    probe = _envelope(
        [{"id": "VP-001", "status": "PASSED", "actual_result": "x", "evidence": "e"}]
    )
    budget = JUDGMENT_PROMPT_CHAR_BUDGET - agent._judgment_prompt_overhead(probe)
    per_result = budget // 2 + 1
    failed = set(failed_ids)
    results = [
        {
            "id": f"VP-{index:03d}",
            "status": "FAILED" if f"VP-{index:03d}" in failed else "PASSED",
            "actual_result": ("R" * per_result),
            "evidence": "e",
        }
        for index in range(1, count + 1)
    ]
    return _envelope(results)


def _report_on_disk(agent: Orchestrator) -> Dict[str, Any]:
    """The report the round sealed."""
    path = agent.plan_dir / "verification_report.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _single_batch_envelope(
    count: int = 4,
    failed_ids: Any = (),
) -> Dict[str, Any]:
    """An envelope whose results fit into ONE judgment prompt.

    The gate this file's sixth test exercises lives on the **single
    batch** path: a round that fits the budget is judged in one prompt,
    and the payload that comes back used to be sealed as it was.  The
    envelope is deliberately small, so the round is judged in one
    prompt — the size is checked by the test itself, through
    ``_judgment_batches``.
    """
    failed = set(failed_ids)
    return _envelope(
        [
            {
                "id": f"VP-{index:03d}",
                "status": "FAILED" if f"VP-{index:03d}" in failed else "PASSED",
                "actual_result": "result",
                "evidence": "evidence",
            }
            for index in range(1, count + 1)
        ]
    )


class InventingTool(RecordingTool):
    """A judge that answers every result **and** adds a criterion.

    The 2026-12-15 production incident: the judgment layer has the tool
    access to read the plan file and the previous round's report off
    disk, and it wrote entries for three criteria the round never
    asked about.  Those entries are **dropped** further up the chain
    (:func:`_drop_unasked_verdicts`) — they are not a missing verdict,
    so the completeness gate must not refuse the round because of them.
    """

    def query_json(
        self,
        prompt: Optional[str] = None,
        system_instruction: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        payload = super().query_json(
            prompt=prompt, system_instruction=system_instruction, **kwargs,
        )
        payload["verification_results"] = list(
            payload.get("verification_results") or []
        ) + [{"id": "VP-999", "status": "FAILED"}]
        return payload


# ---------------------------------------------------------------------------
# 1. The gate itself: a partial merge is refused.
# ---------------------------------------------------------------------------


def test_merge_rejects_partial_and_falls_back_to_fallback_report(
    tmp_path: Path, capsys: Any,
):
    """A merge that comes back short does not seal a partial report.

    The round's judge answers one batch short — one verdict never comes
    back.  The round must not publish a report built on the verdicts
    that happened to survive: it falls back to the deterministic report
    built from the executor's own results, which is whole, and the
    evidence of what went missing travels with it.
    """
    tool = RecordingTool(drop_ids={"VP-003"})
    agent = _make_agent(tmp_path, tool)
    envelope = _oversized_envelope(agent, count=4, failed_ids={"VP-003"})

    batches = agent._judgment_batches(envelope)
    assert len(batches) > 1, "the round was supposed to be sharded"

    report = agent.generate_verification_report(envelope)

    # The fallback report is whole: the executor's own results, every
    # one of them — not the short verdict set the judge returned.
    ids = [entry["id"] for entry in report["verification_results"]]
    assert ids == ["VP-001", "VP-002", "VP-003", "VP-004"], ids

    # The round's verdict is the executor's, not a partial judgment's.
    assert report["overall_status"] == "FAILED", report["overall_status"]

    # The evidence of the refused merge travels with the degraded
    # report: which verdict never came back.
    merge = report["judgment_merge"]
    assert merge["merge_result"] == "incomplete", merge
    assert merge["missing_ids"] == ["VP-003"], merge
    assert merge["expected_count"] == 4, merge
    assert merge["actual_count"] == 3, merge

    # And nothing partial was sealed on disk either.
    on_disk = _report_on_disk(agent)
    assert len(on_disk["verification_results"]) == 4, on_disk["verification_results"]
    assert on_disk["overall_status"] == "FAILED", on_disk["overall_status"]

    # The degraded report says which verdicts never came back — on disk
    # too, so whoever reads the file can tell.
    assert on_disk["judgment_merge"]["missing_ids"] == ["VP-003"], (
        on_disk["judgment_merge"]
    )

    # A round whose judgment was refused says so — even when the
    # executor's own results found nothing wrong.  The verdict is still
    # the executor's (that is the fallback path's contract, and it is
    # unchanged: the executor's results decide, whether the judgment
    # call crashed or came back short), but a report that does not say
    # the judgment was refused is indistinguishable from one the judge
    # wrote in full — and the reader has no way to tell "nothing was
    # wrong" from "the verdict set never came back whole".
    green_agent = _make_agent(
        tmp_path / "green", RecordingTool(drop_ids={"VP-003"}),
    )
    green_envelope = _oversized_envelope(green_agent, count=4, failed_ids=())
    green_report = green_agent.generate_verification_report(green_envelope)
    green_merge = green_report["judgment_merge"]
    assert green_merge["merge_result"] == "incomplete", green_merge
    assert green_merge["missing_ids"] == ["VP-003"], green_merge
    assert "判定合并被拒" in green_report["summary"], green_report["summary"]
    assert len(green_report["verification_results"]) == 4, (
        green_report["verification_results"]
    )
    assert green_report["overall_status"] == "PASSED", (
        green_report["overall_status"]
    )

    # The round said so where an operator can read it.
    printed = capsys.readouterr().out
    assert "judgment_merge" in printed, printed[-2000:]
    assert "merge_result=incomplete" in printed, printed[-2000:]


# ---------------------------------------------------------------------------
# 2. The gate itself: a duplicate id and an unknown id are refused.
# ---------------------------------------------------------------------------


def test_merge_rejects_duplicate_and_unknown_ids():
    """A duplicate id and an unknown id are refused, not deduplicated.

    A duplicate means one criterion was judged twice — which batch owns
    it is not a question the merge may answer by picking one.  An
    unknown id means the judge wrote a verdict about a criterion the
    round never asked about.  Neither is a merge; both are refused.
    """
    ids = _expected_ids(4)

    with pytest.raises(JudgmentMergeIncomplete) as duplicate:
        _merge_judgment_verdicts(
            _verdicts(ids) + [_verdicts(["VP-002"])[0]],
            ids,
        )
    assert duplicate.value.duplicate_ids == ["VP-002"], (
        duplicate.value.duplicate_ids
    )
    assert duplicate.value.expected_count == 4, duplicate.value.expected_count

    with pytest.raises(JudgmentMergeIncomplete) as unknown:
        _merge_judgment_verdicts(
            _verdicts(ids) + [_verdicts(["VP-999"])[0]],
            ids,
        )
    assert unknown.value.unknown_ids == ["VP-999"], unknown.value.unknown_ids
    assert unknown.value.missing_ids == [], unknown.value.missing_ids

    # A short merge names what is missing and how much.
    with pytest.raises(JudgmentMergeIncomplete) as partial:
        _merge_judgment_verdicts(_verdicts(ids[:-1]), ids)
    assert partial.value.missing_ids == ["VP-004"], partial.value.missing_ids
    assert partial.value.expected_count == 4, partial.value.expected_count
    assert partial.value.actual_count == 3, partial.value.actual_count
    assert "VP-004" in str(partial.value), str(partial.value)


# ---------------------------------------------------------------------------
# 3. The gate itself: the incident's complete round merges whole.
# ---------------------------------------------------------------------------


def test_merge_accepts_exact_82_verdicts_with_4_failed():
    """82 verdicts, 4 of them FAILED — the merge comes back whole.

    This is the shape the incident should have produced: every result
    of the round has a verdict, and the four failures are among them.
    """
    ids = _expected_ids()
    entries = _verdicts(ids, INCIDENT_FAILED_IDS)

    merged = _merge_judgment_verdicts(entries, ids)

    assert len(merged) == INCIDENT_RESULT_COUNT, len(merged)
    failed = sorted(
        vp_id for vp_id, entry in merged.items()
        if entry.get("status") == "FAILED"
    )
    assert failed == sorted(INCIDENT_FAILED_IDS), failed
    assert sorted(merged) == sorted(ids)


# ---------------------------------------------------------------------------
# 4. The merge is observable.
# ---------------------------------------------------------------------------


def test_merge_observability_logs_batch_vp_ids(tmp_path: Path, capsys: Any):
    """The round says how many batches it judged in, and which ids.

    An operator reading a round that went wrong needs three things:
    how many batches the round was judged in, which verification points
    each batch carried, and whether the merge came back whole.  The
    last one is what turns "the round was green" into "the round was
    green over 78 of 82 verdicts".
    """
    tool = RecordingTool()
    agent = _make_agent(tmp_path, tool)
    envelope = _oversized_envelope(agent, count=4, failed_ids={"VP-003"})

    batches = agent._judgment_batches(envelope)
    assert len(batches) > 1, "the round was supposed to be sharded"

    report = agent.generate_verification_report(envelope)

    printed = capsys.readouterr().out
    assert "judgment_merge" in printed, printed[-2000:]
    assert f"batch_count={len(batches)}" in printed, printed[-2000:]
    assert "merge_result=complete" in printed, printed[-2000:]

    # Every batch's ids are named — the operator can see which
    # verification points each batch carried.
    for _prompt, ids in batches:
        for vp_id in ids:
            assert vp_id in printed, f"{vp_id} is missing from the merge log"

    # And the report carries the same three facts, so the numbers can be
    # checked without the log.
    merge = report["judgment_merge"]
    assert merge["batch_count"] == len(batches), merge
    assert merge["batch_vp_ids"] == [list(ids) for _p, ids in batches], merge
    assert merge["merge_result"] == "complete", merge
    assert merge["verdict_count"] == 4, merge
    assert merge["expected_count"] == 4, merge


# ---------------------------------------------------------------------------
# 5. The second line of defence: the derivation itself.
# ---------------------------------------------------------------------------


def test_derive_overall_status_refuses_passed_on_a_truncated_verdict_set():
    """A verdict set that does not cover the round's results is unjudged.

    The merge gate is the first line of defence — it refuses the merge
    before the report is sealed.  This is the second one: even if a
    short verdict set reached the derivation, the derivation refuses to
    call it PASSED.  It is **unjudged**, and an unjudged round says
    SKIPPED — the same word the framework already uses for a round that
    could not judge a point.

    The expectation is what makes the check possible at all: the
    derivation cannot tell a truncated set from a complete one unless it
    is told how many points the round was supposed to judge.
    """
    entries = _verdicts(["VP-001", "VP-002"])

    # Two verdicts for a round of three: the round did not judge the
    # third point, so it did not pass it.
    assert _derive_overall_status(
        entries, expected_ids=["VP-001", "VP-002", "VP-003"],
    ) == "SKIPPED"

    # The same two verdicts for a round of two: judged, and passed.
    assert _derive_overall_status(
        entries, expected_ids=["VP-001", "VP-002"],
    ) == "PASSED"

    # Without an expectation the derivation reads the entries alone — the
    # old behaviour, unchanged for the callers that know no better.
    assert _derive_overall_status(entries) == "PASSED"


# ---------------------------------------------------------------------------
# 6. The single-batch path's own completeness gate.
# ---------------------------------------------------------------------------
#
# A round that fits the budget is judged in **one** prompt.  The merge
# gate above lives on the sharded path; the single-batch path had no
# gate at all — the payload the judge returned was sealed as it was, so
# a judge that answered three of the round's four results sealed a
# three-verdict report, said PASSED, and the FAILED result that went
# missing went with it.


def test_single_batch_judgment_refuses_a_short_verdict_set(
    tmp_path: Path, capsys: Any,
):
    """A single-batch round that comes back short does not seal a partial report.

    The judge answers three of the round's four results — VP-003, the
    one the executor marked FAILED, never comes back.  The round must
    not seal the three verdicts that survived and call the round passed:
    it falls back to the deterministic report built from the executor's
    own results — whole, and authoritative — and the evidence of what
    went missing travels with it, on disk too.
    """
    tool = RecordingTool(drop_ids={"VP-003"})
    agent = _make_agent(tmp_path, tool)
    envelope = _single_batch_envelope(count=4, failed_ids={"VP-003"})

    batches = agent._judgment_batches(envelope)
    assert len(batches) == 1, "the round was supposed to be judged in one prompt"

    report = agent.generate_verification_report(envelope)

    # The fallback report is whole: the executor's own results, every
    # one of them — not the short verdict set the judge returned.
    ids = [entry["id"] for entry in report["verification_results"]]
    assert ids == ["VP-001", "VP-002", "VP-003", "VP-004"], ids

    # The round's verdict is the executor's: the FAILED result that went
    # missing is still a failure.  A round whose judgment was refused
    # is never published as passed.
    assert report["overall_status"] == "FAILED", report["overall_status"]

    # The evidence of the refused merge travels with the degraded
    # report: which verdict never came back, and how many.
    merge = report["judgment_merge"]
    assert merge["merge_result"] == "incomplete", merge
    assert merge["missing_ids"] == ["VP-003"], merge
    assert merge["expected_count"] == 4, merge
    assert merge["actual_count"] == 3, merge
    assert merge["batch_count"] == 1, merge
    assert merge["batch_vp_ids"] == [["VP-001", "VP-002", "VP-003", "VP-004"]], merge

    # The report says out loud that the judgment was refused — a report
    # that does not say so is indistinguishable from one the judge wrote
    # in full.
    assert "判定合并被拒" in report["summary"], report["summary"]

    # And nothing partial was sealed on disk either.
    on_disk = _report_on_disk(agent)
    assert len(on_disk["verification_results"]) == 4, on_disk["verification_results"]
    assert on_disk["overall_status"] == "FAILED", on_disk["overall_status"]
    assert on_disk["judgment_merge"]["missing_ids"] == ["VP-003"], (
        on_disk["judgment_merge"]
    )

    # The round said so where an operator can read it.
    printed = capsys.readouterr().out
    assert "judgment_merge" in printed, printed[-2000:]
    assert "merge_result=incomplete" in printed, printed[-2000:]
    assert "missing_ids=VP-003" in printed, printed[-2000:]


def test_single_batch_judgment_keeps_a_whole_verdict_set(tmp_path: Path):
    """A whole verdict set is sealed unchanged — the gate costs nothing.

    The negative control for the gate above: when the judge answers
    every result the round asked about, the report is the judge's own
    payload, exactly as it was before the gate existed — no merge
    evidence, no degraded report, no second verdict.
    """
    tool = RecordingTool()
    agent = _make_agent(tmp_path, tool)
    envelope = _single_batch_envelope(count=4, failed_ids={"VP-003"})

    report = agent.generate_verification_report(envelope)

    ids = [entry["id"] for entry in report["verification_results"]]
    assert ids == ["VP-001", "VP-002", "VP-003", "VP-004"], ids
    assert "judgment_merge" not in report, report.get("judgment_merge")
    assert report["overall_status"] == "FAILED", report["overall_status"]
    assert "判定合并被拒" not in report.get("summary", ""), report.get("summary")


def test_single_batch_judgment_does_not_refuse_an_invented_criterion(
    tmp_path: Path,
):
    """An id the round never asked about is dropped, not refused.

    The 2026-12-15 production incident decided how an invented
    criterion is handled: it is **dropped**
    (:func:`_drop_unasked_verdicts`), because one retired criterion's
    stale verdict must not decide the round.  The completeness gate
    must not overturn that decision by refusing the round instead — it
    is about verdicts that **never came back**, not about verdicts that
    came back about something else.
    """
    tool = InventingTool()
    agent = _make_agent(tmp_path, tool)
    envelope = _single_batch_envelope(count=4, failed_ids=())

    report = agent.generate_verification_report(envelope)

    # The invented criterion is dropped, and the round is judged on the
    # round's own results.
    ids = [entry["id"] for entry in report["verification_results"]]
    assert ids == ["VP-001", "VP-002", "VP-003", "VP-004"], ids
    assert "judgment_merge" not in report, report.get("judgment_merge")
    assert report["overall_status"] == "PASSED", report["overall_status"]
