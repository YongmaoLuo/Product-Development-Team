"""2026-12-20 — judgment prompt sharding (defect 5).

The incident: a round whose results add up to ~540K characters went out
as **one** judgment prompt.  ``CodingTool._compact_prompt``'s Layer 3
(last-resort hard truncation — ``MAX_PROMPT_TOKENS * 3`` characters,
``backend/coding_tool.py``) cut the middle out of it, and the four
FAILED entries that lived there went with it: the round came back green
over a red deliverable.

The fix shards the round's results over several prompts, and the
sharding rule is deliberately not "everything gets cut equally":

  * a **must-include** entry (FAILED / DEFERRED) is never truncated —
    it goes out whole, and one that is bigger than the whole budget
    takes a batch of its own rather than a cut;
  * an entry that does not fit the current batch starts the next one;
  * an entry bigger than the whole budget that is *not* must-include is
    summarized, so one huge passing entry cannot push the round's
    failures out of the prompt.

And a round that fits the budget keeps the path it had: one prompt,
one call, byte for byte the prompt the framework built before the
sharding existed.

Covers:
  * ``_shard_judgment_items`` — must-include text survives whole;
  * ``_shard_judgment_items`` — an oversized must-include entry is not
    truncated;
  * the in-budget path — one prompt, one call, the old prompt;
  * the empty round — one prompt, one call, the old behaviour;
  * an oversized entry that is not must-include — summarized, and no id
    goes missing;
  * every shard of the split — fits the compact layer's budget on its
    own, which is the bound the incident turns on;
  * the merged verdict — derived from the merged entries, not from one
    batch's own summary;
  * a sharding that loses an id — refused, not believed;
  * ``CodingTool.MAX_PROMPT_TOKENS`` — the ceiling the budget is
    derived from stays where it is (this fix shards; it does not raise
    the ceiling).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from coding_tool import ClaudeCodingTool
from verification_agent import (
    JUDGMENT_PROMPT_CHAR_BUDGET,
    Orchestrator,
    _merge_judgment_reports,
    _shard_judgment_items,
)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

#: The character budget the compact layer enforces on one prompt
#: (``MAX_PROMPT_TOKENS`` tokens at the framework's own
#: 3-chars-per-token estimate).  A prompt that stays under it is never
#: truncated.
PROMPT_CHAR_BUDGET = ClaudeCodingTool.MAX_PROMPT_TOKENS * 3


def _item(vp_id: str, status: str, text: str) -> Dict[str, Any]:
    """One judgment item: the id, the status and the text it carries."""
    return {"id": vp_id, "status": status, "text": text}


def _texts_by_id(batches: List[List[Dict[str, Any]]]) -> Dict[str, str]:
    """The text every batch carries, keyed by the id it belongs to."""
    return {
        str(item.get("id")): str(item.get("text"))
        for batch in batches
        for item in batch
    }


class RecordingTool:
    """A coding tool that answers a judgment prompt with one entry per
    result block the prompt carries.

    It records every prompt it was given, so a test can assert both
    HOW MANY calls the judgment phase made and WHAT each prompt held.
    """

    def __init__(self) -> None:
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
            entries.append({"id": vp_id, "status": status})
        failed = any(e["status"] == "FAILED" for e in entries)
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


# ---------------------------------------------------------------------------
# 1. The must-include entries survive whole.
# ---------------------------------------------------------------------------


def test_shard_keeps_failed_and_deferred_full_text():
    """A FAILED / DEFERRED entry reaches the judgment LLM whole.

    The budget here is small enough that the three entries cannot share
    one batch, so the sharding has to split — and the split must not be
    where the round's failures get cut.
    """
    failed_text = "F" * 400
    deferred_text = "D" * 400
    items = [
        _item("VP-001", "PASSED", "p" * 400),
        _item("VP-002", "FAILED", failed_text),
        _item("VP-003", "DEFERRED", deferred_text),
    ]

    batches = _shard_judgment_items(items, budget_chars=500)

    assert len(batches) > 1, "the budget was supposed to force a split"
    kept = _texts_by_id(batches)
    assert kept["VP-002"] == failed_text, "the FAILED entry was cut"
    assert kept["VP-003"] == deferred_text, "the DEFERRED entry was cut"


# ---------------------------------------------------------------------------
# 2. An oversized must-include entry is not truncated.
# ---------------------------------------------------------------------------


def test_shard_oversized_must_have_is_not_truncated():
    """A must-include entry bigger than the whole budget is not cut.

    It cannot fit — so it takes a batch of its own and goes out whole.
    Cutting it is the defect this fix exists for: a truncated failure
    is a failure nobody can read.
    """
    text = "F" * 5000
    items = [
        _item("VP-001", "PASSED", "p" * 100),
        _item("VP-002", "FAILED", text),
    ]

    batches = _shard_judgment_items(items, budget_chars=1000)

    kept = _texts_by_id(batches)
    assert kept["VP-002"] == text, "the oversized must-include entry was cut"

    # And it does not drag anything else into its batch: the round's
    # other entries still fit the budget on their own.
    owner = [
        batch for batch in batches
        if any(str(item.get("id")) == "VP-002" for item in batch)
    ]
    assert len(owner) == 1
    assert len(owner[0]) == 1, owner


# ---------------------------------------------------------------------------
# 3. A round that fits the budget keeps the path it had.
# ---------------------------------------------------------------------------


def test_in_budget_single_shot_path_unchanged(tmp_path: Path):
    """In budget: one prompt, one call, the prompt the framework built
    before the sharding existed.

    The shard function returns a single batch, and the agent sends it
    as the one prompt it would have sent anyway — byte for byte.
    """
    results = [
        {
            "id": "VP-001",
            "status": "FAILED",
            "actual_result": "boom",
            "evidence": "log line",
        },
    ]
    envelope = _envelope(results)

    items = [
        {
            "id": "VP-001",
            "status": "FAILED",
            "text": "### VP-001: FAILED\n- 实际结果: boom\n- 判定依据: log line\n",
        },
    ]
    batches = _shard_judgment_items(items, budget_chars=PROMPT_CHAR_BUDGET)
    assert len(batches) == 1, batches
    assert [str(i.get("id")) for i in batches[0]] == ["VP-001"]

    tool = RecordingTool()
    agent = _make_agent(tmp_path, tool)

    prompts = agent._judgment_prompts(envelope)
    assert len(prompts) == 1
    assert prompts[0] == agent._build_judgment_prompt(envelope)

    report = agent.generate_verification_report(envelope)
    assert len(tool.prompts) == 1, "the judgment phase made more than one call"
    assert tool.prompts[0] == prompts[0]
    assert [e["id"] for e in report["verification_results"]] == ["VP-001"]


# ---------------------------------------------------------------------------
# 4. An over-budget round: several prompts, no truncation, no lost entry.
# ---------------------------------------------------------------------------


def test_over_budget_round_shards_and_keeps_every_entry(tmp_path: Path):
    """The defect's own shape: a round too big for one prompt.

    Three results of ~200K characters each — the size that used to
    reach the compact layer and get its middle cut out.  The round now
    goes out as several prompts, every one of them inside the budget
    the compact layer enforces (so none of them is truncated), the
    FAILED entries whole, and the report carries all three.
    """
    failed_body = "VP-001-FAILED-" + "F" * 199_980
    third_body = "VP-003-FAILED-" + "F" * 199_980
    results = [
        {
            "id": "VP-001",
            "status": "FAILED",
            "actual_result": failed_body,
            "evidence": "log line",
        },
        {
            "id": "VP-002",
            "status": "PASSED",
            "actual_result": "P" * 200_000,
            "evidence": "log line",
        },
        {
            "id": "VP-003",
            "status": "FAILED",
            "actual_result": third_body,
            "evidence": "log line",
        },
    ]
    envelope = _envelope(results)

    tool = RecordingTool()
    agent = _make_agent(tmp_path, tool)
    report = agent.generate_verification_report(envelope)

    assert len(tool.prompts) > 1, "the round was supposed to be sharded"
    for prompt in tool.prompts:
        assert len(prompt) <= PROMPT_CHAR_BUDGET, (
            f"a prompt of {len(prompt)} chars is over the compact layer's "
            f"budget — it would be truncated"
        )

    # The failures went out whole: not truncated, not summarized.
    assert any(failed_body in prompt for prompt in tool.prompts)
    assert any(third_body in prompt for prompt in tool.prompts)

    # And the round's report carries every entry — the failures did not
    # go missing on the way.
    ids = [entry["id"] for entry in report["verification_results"]]
    assert sorted(ids) == ["VP-001", "VP-002", "VP-003"], ids
    assert report["overall_status"] == "FAILED", report["overall_status"]


def test_every_shard_of_an_over_budget_round_fits_the_budget_on_its_own(
    tmp_path: Path,
):
    """Each shard of the split fits the compact layer's budget alone.

    The defect was never that the round was too big — it was that the
    round went out as **one** prompt, so the compact layer cut the
    middle out of it.  The split is the fix, and the split is only a
    fix if every piece of it fits on its own.

    So the bound is per shard, not per round.  A sharding that packed
    one shard to the brim and pushed the rest into a second one would
    still be truncated, and the entries that live in the middle would
    still go missing.

    The round here is the incident's shape: many small entries that add
    up to more than the budget, so the split is decided by the
    *packing* — and a packing that ignored the budget would show up
    here.  The entries are small on purpose: a greedy packer fills a
    shard up to the budget and leaves the slack of one entry, so the
    entries have to be small next to the budget for the bound to bite.
    """
    results = [
        {
            "id": "VP-%03d" % index,
            "status": "PASSED",
            "actual_result": ("r%03d " % index) * 1_460,
            "evidence": "log line",
        }
        for index in range(100)
    ]
    envelope = _envelope(results)
    agent = _make_agent(tmp_path)

    batches = agent._judgment_batches(envelope)

    assert len(batches) > 1, (
        "the round was supposed to be over the budget, so it had to be "
        "split; it came back as %d shard(s)" % len(batches)
    )
    for prompt, _ids in batches:
        assert len(prompt) <= PROMPT_CHAR_BUDGET, (
            "a shard of %d characters is over the compact layer's budget "
            "of %d — the layer cuts the middle out of it, and the middle "
            "is where the round's failures live"
            % (len(prompt), PROMPT_CHAR_BUDGET)
        )


# ---------------------------------------------------------------------------
# 5. A round with no results keeps the path it had.
# ---------------------------------------------------------------------------


def test_empty_execution_results_keeps_the_old_single_call_path(tmp_path: Path):
    """No results: one prompt, one call — the old behaviour.

    An empty round has nothing to shard, so the sharding must not turn
    it into a different call pattern than the one it had before.
    """
    envelope = _envelope([])

    tool = RecordingTool()
    agent = _make_agent(tmp_path, tool)

    batches = agent._judgment_batches(envelope)
    assert len(batches) == 1, batches
    assert batches[0][0] == agent._build_judgment_prompt(envelope)

    report = agent.generate_verification_report(envelope)
    assert len(tool.prompts) == 1, "the judgment phase made more than one call"
    assert report["verification_results"] == [], report["verification_results"]


# ---------------------------------------------------------------------------
# 6. A huge entry that is not must-include is summarized, not dropped.
# ---------------------------------------------------------------------------


def test_oversized_non_must_include_is_summarized_and_must_include_ids_survive():
    """The huge passing entry is summarized; the failure goes out whole.

    One oversized entry must not push the round's failures out of the
    prompt — so the oversized entry that is *not* must-include is
    summarized, and no id goes missing on the way.
    """
    failed_text = "F" * 5000
    passed_text = "P" * 5000
    items = [
        _item("VP-001", "FAILED", failed_text),
        _item("VP-002", "PASSED", passed_text),
    ]

    batches = _shard_judgment_items(items, budget_chars=1000)

    kept = _texts_by_id(batches)
    assert set(kept) == {"VP-001", "VP-002"}, sorted(kept)
    assert kept["VP-001"] == failed_text, "the FAILED entry was cut"
    assert kept["VP-002"] != passed_text, "the huge passing entry was not summarized"
    assert kept["VP-002"].startswith("P" * 100), (
        "the summary dropped the head of the text — a summary that keeps "
        "nothing is a deletion"
    )
    assert len(kept["VP-002"]) <= 1000, len(kept["VP-002"])


# ---------------------------------------------------------------------------
# 7. The merged verdict comes from the merged entries.
# ---------------------------------------------------------------------------


def test_merged_overall_status_comes_from_the_merged_entries():
    """The round's verdict is derived from the entries, not from a batch.

    The first batch saw only passing entries, so its own summary says
    PASSED; the failure lives in the second batch.  A round that took
    the first batch's word for it would be green over a red
    deliverable — the very shape of the incident this fix exists for.
    """
    reports = [
        {
            "overall_status": "PASSED",
            "verification_results": [{"id": "VP-001", "status": "PASSED"}],
        },
        {
            "overall_status": "FAILED",
            "verification_results": [{"id": "VP-002", "status": "FAILED"}],
        },
    ]

    merged = _merge_judgment_reports(reports, [["VP-001"], ["VP-002"]])

    assert merged["overall_status"] == "FAILED", merged["overall_status"]
    assert [entry["id"] for entry in merged["verification_results"]] == [
        "VP-001",
        "VP-002",
    ], merged["verification_results"]


# ---------------------------------------------------------------------------
# 8. A sharding that loses an id is refused, not believed.
# ---------------------------------------------------------------------------


def test_sharding_that_loses_an_id_is_refused(tmp_path: Path, monkeypatch):
    """The round refuses a sharding that dropped a result.

    A lost id is a lost verdict, and a lost FAILED verdict is the
    incident this fix exists for — so the round says so instead of
    reporting on the results that happened to survive.
    """
    import verification_agent

    original = verification_agent._shard_judgment_items

    def lossy(items, budget_chars):
        batches = original(items, budget_chars)
        return [
            [item for item in batch if str(item.get("id")) != "VP-002"]
            for batch in batches
        ]

    monkeypatch.setattr(
        verification_agent, "_shard_judgment_items", lossy
    )

    envelope = _envelope([
        {
            "id": "VP-001",
            "status": "PASSED",
            "actual_result": "a" * 300_000,
            "evidence": "e",
        },
        {
            "id": "VP-002",
            "status": "FAILED",
            "actual_result": "b" * 300_000,
            "evidence": "e",
        },
    ])
    agent = _make_agent(tmp_path)

    with pytest.raises(ValueError) as excinfo:
        agent._judgment_batches(envelope)
    assert "lost" in str(excinfo.value).lower(), str(excinfo.value)


# ---------------------------------------------------------------------------
# 9. The ceiling is not moved by this fix.
# ---------------------------------------------------------------------------


def test_max_prompt_tokens_stays_180000():
    """``MAX_PROMPT_TOKENS`` stays at 180K.

    Sharding is the fix; raising the ceiling would be a different one
    (and would only push the hard truncation further out).

    The ceiling lives on the concrete tool class — ``ClaudeCodingTool``
    is where ``_compact_prompt`` reads it from — and the sharding
    budget is derived from that very number, so both are pinned here.
    """
    assert ClaudeCodingTool.MAX_PROMPT_TOKENS == 180_000
    assert JUDGMENT_PROMPT_CHAR_BUDGET == ClaudeCodingTool.MAX_PROMPT_TOKENS * 3
