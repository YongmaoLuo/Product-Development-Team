"""Unit tests for the terminal judge's **disposition** (2026-12-21).

Why the disposition exists
--------------------------
The terminal judge used to answer ``revise_criterion`` with *"the
criterion must be rewritten"* and leave the rewriting to somebody else.
That is the one conclusion nobody in the loop can act on: the party
that has to write the new criterion is the party that read the
failure, and it is an agent.  So the answer now carries a
**disposition** — which failed points are *obsolete*, which are
*kept*, and which verification points are *added* — and the execution
side carries it out.

What is pinned here
-------------------

1. **The disposition is a partition.**  Every failed point is decided
   exactly once: obsolete or kept, never both and never neither.
2. **The disposition is structurally sound.**  The three lists are
   there; an entry says what it is; an added point is a complete
   verification point (title / expected result / method / reason) and
   its method is one the framework can run.
3. **A revision needs something to revise.**  ``revise_criterion``
   without a disposition is refused — that is the conclusion this
   whole path was built to remove.
4. **The old answers still work.**  An analysis written before the
   disposition existed (an archive, an old fixture) still validates and
   still renders.
5. **The prompt says it.**  The judge is told, in the prompt itself,
   that it is the one who writes the new criterion, and what the
   disposition has to look like.

The module under test is imported inside the test bodies on purpose: a
module that does not exist (or does not export the contract) then shows
up as a test FAILURE carrying the real reason, instead of a collection
ERROR that hides which contract broke.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest


# Ensure backend/ is on sys.path so ``import verification`` works
# regardless of the test runner's entry point.
_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))


def _terminal_analysis():
    """The module under test."""
    try:
        from verification import terminal_analysis
    except ImportError as exc:  # pragma: no cover - the RED phase
        pytest.fail(f"verification.terminal_analysis is not importable: {exc}")
    return terminal_analysis


def _analysis(**overrides):
    """A six-field analysis, with overrides."""
    analysis = {
        "context": "第 3 轮终局停止",
        "problem": "链路无法自愈",
        "evidence": ["VP-3 连续 3 轮失败"],
        "recommendation": "revise_criterion",
        "recommendation_reason": "同一失败重复 3 轮",
        "uncertainty": "缺哪一条事实、去哪读",
    }
    analysis.update(overrides)
    return analysis


def _disposition(**overrides):
    """A disposition over one obsolete point and one kept point."""
    disposition = {
        "obsolete": [{"id": "VP-3", "reason": "判据把整树门禁算进了本 VP"}],
        "keep": [{"id": "VP-4", "reason": "判据仍然成立"}],
        "add": [
            {
                "title": "登录接口的本地契约",
                "related_prd_criteria": "AC-1 登录返回 200",
                "verification_method": "code_review",
                "verification_phase": 1,
                "priority": "high",
                "expected_result": "登录接口的判据只覆盖它自己的契约",
                "reason": "补上被整树门禁吞掉的那条判据",
                "covers_paths": ["backend"],
            }
        ],
    }
    disposition.update(overrides)
    return disposition


_FAILED_IDS = ["VP-3", "VP-4"]


class _FakeTool:
    """A coding tool that answers with a fixture."""

    def __init__(self, response=None, error=None) -> None:
        self.calls = []
        self._response = response
        self._error = error

    def query_json(self, **kwargs):
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error
        return self._response


def _judge(tool):
    module = _terminal_analysis()
    return module.TerminalDecisionJudge(coding_tool=tool)


def _analyze(judge, points=None):
    return judge.analyze(
        plan_id="p1",
        round_number=3,
        stop_reason="repair_execution_failed",
        repair_task_count=0,
        deferred_count=0,
        failed_points=points if points is not None else [
            {"id": "VP-3", "title": "a"},
            {"id": "VP-4", "title": "b"},
        ],
        plan_dir="/tmp/plans/p1",
        project_dir="/tmp/projects/demo",
    )


# ---------------------------------------------------------------------------
# 1. The disposition is a partition
# ---------------------------------------------------------------------------


def test_a_complete_partition_is_accepted():
    """Every failed point decided exactly once — accepted."""
    module = _terminal_analysis()

    analysis, reason = module.validate_analysis_with_reason(
        _analysis(disposition=_disposition()), _FAILED_IDS,
    )

    assert reason == "", f"a complete partition was refused: {reason!r}"
    assert analysis is not None
    disposition = analysis["disposition"]
    assert [entry["id"] for entry in disposition["obsolete"]] == ["VP-3"]
    assert [entry["id"] for entry in disposition["keep"]] == ["VP-4"]
    assert len(disposition["add"]) == 1


def test_an_undecided_failed_point_is_refused():
    """A point that is neither obsolete nor kept — refused, and named."""
    module = _terminal_analysis()

    analysis, reason = module.validate_analysis_with_reason(
        _analysis(disposition=_disposition(keep=[])), _FAILED_IDS,
    )

    assert analysis is None, "an incomplete partition was accepted"
    assert "VP-4" in reason, (
        f"the refusal must name the point it did not decide; got {reason!r}"
    )


def test_a_point_decided_twice_is_refused():
    """Obsolete and kept must not overlap."""
    module = _terminal_analysis()

    analysis, reason = module.validate_analysis_with_reason(
        _analysis(disposition=_disposition(
            keep=[{"id": "VP-3", "reason": "同一处也保留"}],
        )),
        _FAILED_IDS,
    )

    assert analysis is None, "a point that is both obsolete and kept was accepted"
    assert "VP-3" in reason, (
        f"the refusal must name the point decided twice; got {reason!r}"
    )


def test_a_point_that_did_not_fail_is_refused():
    """The disposition may not decide a point that did not fail."""
    module = _terminal_analysis()

    analysis, reason = module.validate_analysis_with_reason(
        _analysis(disposition=_disposition(
            obsolete=[
                {"id": "VP-3", "reason": "a"},
                {"id": "VP-404", "reason": "b"},
            ],
        )),
        _FAILED_IDS,
    )

    assert analysis is None, "a point that did not fail was accepted"
    assert "VP-404" in reason, (
        f"the refusal must name the point that did not fail; got {reason!r}"
    )


def test_the_partition_is_not_checked_without_the_failed_ids():
    """A caller that does not know the failed points gets structure only.

    An archive written years ago carries an analysis; the caller
    reading it back cannot say which points failed that round, and the
    disposition's structure is all it can check.
    """
    module = _terminal_analysis()

    analysis, reason = module.validate_analysis_with_reason(
        _analysis(disposition=_disposition(keep=[])),
    )

    assert reason == "", f"the structure check refused it: {reason!r}"
    assert analysis is not None


# ---------------------------------------------------------------------------
# 2. The disposition is structurally sound
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "disposition",
    [
        "not an object",
        {"obsolete": []},
        {"obsolete": [], "keep": []},
        {"obsolete": "not a list", "keep": [], "add": []},
        {"obsolete": [{"id": "VP-3"}], "keep": [], "add": []},
        {"obsolete": [{"reason": "no id"}], "keep": [], "add": []},
        {"obsolete": [], "keep": [], "add": [{"title": "no reason"}]},
        {
            "obsolete": [],
            "keep": [],
            "add": [
                {
                    "title": "t",
                    "expected_result": "e",
                    "reason": "r",
                }
            ],
        },
        {
            "obsolete": [],
            "keep": [],
            "add": [
                {
                    "title": "t",
                    "expected_result": "e",
                    "reason": "r",
                    "verification_method": "not_a_method",
                }
            ],
        },
    ],
)
def test_a_malformed_disposition_is_refused(disposition):
    """Every way of getting the disposition wrong is refused."""
    module = _terminal_analysis()

    analysis, reason = module.validate_analysis_with_reason(
        _analysis(disposition=disposition), _FAILED_IDS,
    )

    assert analysis is None, f"a malformed disposition was accepted: {disposition!r}"
    assert reason, "the refusal has to say which check failed"


def test_an_added_point_carries_its_method_payload_through():
    """The added point's payload survives the validation untouched."""
    module = _terminal_analysis()

    payload = {
        "method": "GET",
        "url": "{{svc.api.url}}/api/items",
        "headers": {"Accept": "application/json"},
        "body": None,
        "timeout_seconds": 30,
    }
    disposition = _disposition(add=[
        {
            "title": "条目接口",
            "related_prd_criteria": "AC-2",
            "verification_method": "api_test",
            "verification_phase": 1,
            "priority": "high",
            "expected_result": "接口返回 200 且带 id",
            "reason": "本轮漏了这条接口",
            "request": payload,
            "assertions": [{"name": "状态码", "status": 200}],
        },
    ])
    analysis, reason = module.validate_analysis_with_reason(
        _analysis(disposition=disposition), _FAILED_IDS,
    )

    assert reason == "", f"a complete api_test was refused: {reason!r}"
    added = analysis["disposition"]["add"][0]
    assert added["request"] == payload, "the request payload was rewritten"
    assert added["assertions"], "the assertions were dropped"
    assert added["verification_phase"] == 1


def test_a_phase_two_only_method_lands_on_phase_two():
    """``full_ci`` / ``e2e`` are whole-tree gates: Phase 2 by definition."""
    module = _terminal_analysis()

    disposition = _disposition(add=[
        {
            "title": "整仓门禁",
            "related_prd_criteria": "AC-9",
            "verification_method": "full_ci",
            "expected_result": "整仓门禁全绿",
            "reason": "整树门禁要有自己的验证点",
            "ci_entry": "bash scripts/ci_gate.sh",
        },
    ])
    analysis, reason = module.validate_analysis_with_reason(
        _analysis(disposition=disposition), _FAILED_IDS,
    )

    assert reason == "", f"the added point was refused: {reason!r}"
    added = analysis["disposition"]["add"][0]
    assert added["verification_phase"] == 2, (
        "a full_ci point written on Phase 1 would run before the parts "
        f"it gates; got {added['verification_phase']!r}"
    )


# ---------------------------------------------------------------------------
# 3. A revision needs something to revise
# ---------------------------------------------------------------------------


def test_revise_criterion_without_a_disposition_passes_the_structure_check():
    """The validator is permissive; the **judge's** path is the strict one.

    An analysis written before the disposition existed has to keep
    validating (an archive read back years later must still render),
    so the refusal lives in :meth:`TerminalDecisionJudge.analyze` — the
    path a *new* answer comes through.
    """
    module = _terminal_analysis()

    analysis, reason = module.validate_analysis_with_reason(
        _analysis(), _FAILED_IDS,
    )

    assert reason == "", f"an old analysis was refused: {reason!r}"
    assert analysis is not None, (
        "the validator refuses an answer with no disposition — that "
        "breaks the archives written before the disposition existed"
    )


def test_revise_criterion_with_an_empty_disposition_is_refused():
    """A revision that retires nothing and adds nothing is not a revision."""
    module = _terminal_analysis()

    analysis, reason = module.validate_analysis_with_reason(
        _analysis(disposition={"obsolete": [], "keep": [], "add": []}),
        [],
    )

    assert analysis is None, "an empty revision was accepted"
    assert "revise" in reason.lower(), (
        f"the refusal must say that there is nothing to revise; got {reason!r}"
    )


def test_the_judge_refuses_a_revise_criterion_without_a_disposition():
    """The judge's own path refuses it and says why."""
    module = _terminal_analysis()
    judge = _judge(_FakeTool(response=_analysis()))

    answer = _analyze(judge)

    assert answer is None, (
        "the judge accepted a revise_criterion answer with no disposition"
    )
    assert judge.last_analysis_error.startswith(
        module.ANALYSIS_ERROR_REJECTED
    ), (
        "the refusal must go down the existing rejection path; got "
        f"{judge.last_analysis_error!r}"
    )
    assert "disposition" in judge.last_analysis_error, (
        "the refusal must name the missing disposition; got "
        f"{judge.last_analysis_error!r}"
    )


def test_the_judge_accepts_a_revise_criterion_with_a_disposition():
    """The judge's own path accepts it, and the disposition comes back."""
    module = _terminal_analysis()
    judge = _judge(_FakeTool(response=_analysis(disposition=_disposition())))

    answer = _analyze(judge)

    assert answer is not None, (
        f"the judge refused a complete disposition: "
        f"{judge.last_analysis_error!r}"
    )
    assert "disposition" in answer, (
        "the disposition did not survive into the analysis the execution "
        "side reads"
    )


def test_a_rerun_answer_needs_no_disposition():
    """A rerun changes nothing in the plan, so it carries no disposition."""
    module = _terminal_analysis()
    judge = _judge(_FakeTool(response=_analysis(
        recommendation="rerun_this_round",
        recommendation_reason="环境偶发失败",
    )))

    answer = _analyze(judge)

    assert answer is not None, (
        f"a rerun answer was refused: {judge.last_analysis_error!r}"
    )
    assert "disposition" not in answer, (
        "an answer that carried no disposition must not grow one"
    )


# ---------------------------------------------------------------------------
# 4. The old answers still work
# ---------------------------------------------------------------------------


def test_an_analysis_without_a_disposition_still_validates():
    """An archive written before the disposition existed still reads."""
    module = _terminal_analysis()

    analysis, reason = module.validate_analysis_with_reason(_analysis())

    assert reason == "", f"an old analysis was refused: {reason!r}"
    assert analysis is not None
    assert "disposition" not in analysis, (
        "an answer that carried no disposition must not grow one"
    )


def test_an_analysis_without_a_disposition_still_renders():
    """The report of an old analysis is unchanged."""
    module = _terminal_analysis()

    rendered = module.render_analysis(_analysis())

    assert rendered, "an old analysis rendered as nothing"
    assert "处置（D）" not in rendered, (
        "an analysis without a disposition must not grow an empty "
        "disposition section"
    )


# ---------------------------------------------------------------------------
# 5. The prompt says it
# ---------------------------------------------------------------------------


def test_the_system_prompt_makes_the_judge_the_author():
    """The prompt says the judge writes the new criterion."""
    module = _terminal_analysis()
    system = module.TerminalDecisionJudge(coding_tool=object()).build_system_prompt()

    assert "disposition" in system, (
        "the system prompt does not mention the disposition at all"
    )
    assert "作废" in system and "新增" in system, (
        "the system prompt does not tell the judge what the disposition's "
        "two halves are"
    )
    assert "由人重写" not in system, (
        "the system prompt still hands the rewriting to a human — that is "
        "the conclusion this change removes"
    )


def test_the_system_prompt_names_the_method_rules():
    """The prompt teaches the method payload rules it cannot copy."""
    module = _terminal_analysis()
    system = module.TerminalDecisionJudge(coding_tool=object()).build_system_prompt()

    assert "api_test" in system, "the prompt does not name the methods"
    assert "ci_entry" in system, (
        "the prompt does not teach that a full_ci point carries its entry"
    )
    assert "assertions" in system, (
        "the prompt does not teach that an api_test point carries its "
        "assertions"
    )
    # The guard header is read from the module that owns it, not copied.
    from verification_plan_delta import GUARD_HEADER_SPEC

    assert GUARD_HEADER_SPEC in system, (
        "the prompt does not name the mandatory guard header; an api_test "
        "point without it can never hold its assertion"
    )


def test_the_prompt_carries_the_disposition_output_contract():
    """The prompt's JSON template carries the disposition."""
    module = _terminal_analysis()
    judge = module.TerminalDecisionJudge(coding_tool=object())

    prompt = judge.build_prompt(
        plan_id="p1",
        round_number=3,
        stop_reason="repair_execution_failed",
        repair_task_count=0,
        deferred_count=0,
        failed_points=[{"id": "VP-3", "title": "a"}],
    )

    assert '"disposition"' in prompt, (
        "the output template does not carry the disposition"
    )
    assert "obsolete" in prompt and "keep" in prompt and "add" in prompt, (
        "the output template does not carry the disposition's three lists"
    )
    assert "每一个" in prompt, (
        "the prompt does not say that every failed point has to be decided"
    )


def test_the_prompt_says_the_judge_writes_the_criterion():
    """The 可选动作 section says who revises the criterion."""
    module = _terminal_analysis()
    judge = module.TerminalDecisionJudge(coding_tool=object())

    prompt = judge.build_prompt(
        plan_id="p1",
        round_number=3,
        stop_reason="repair_execution_failed",
        repair_task_count=0,
        deferred_count=0,
        failed_points=[{"id": "VP-3", "title": "a"}],
    )

    assert "由操作者另行补充" not in prompt, (
        "the prompt still hands the writing of the criterion to the "
        "operator"
    )
    assert "同时" in prompt and "disposition" in prompt, (
        "the prompt does not say that revise_criterion comes with a "
        "disposition"
    )


def test_the_prompt_json_template_is_valid_json():
    """The template the judge is shown parses — a broken one teaches nothing."""
    module = _terminal_analysis()
    judge = module.TerminalDecisionJudge(coding_tool=object())

    prompt = judge.build_prompt(
        plan_id="p1",
        round_number=3,
        stop_reason="repair_execution_failed",
        repair_task_count=0,
        deferred_count=0,
        failed_points=[{"id": "VP-3", "title": "a"}],
    )

    start = prompt.index('{"context"')
    end = prompt.rindex("}") + 1
    template = prompt[start:end]
    # The template carries placeholders in angle brackets; they are still
    # JSON strings, so the whole thing has to parse.
    payload = json.loads(template)
    assert "disposition" in payload, (
        "the JSON template the judge is shown has no disposition"
    )
    for key in ("obsolete", "keep", "add"):
        assert key in payload["disposition"], (
            f"the disposition template has no {key!r} list"
        )


# ---------------------------------------------------------------------------
# 6. The production path: the disposition reaches the execution side
# ---------------------------------------------------------------------------
#
# The disposition is only worth anything if it survives the trip from the
# judge's answer to the code that acts on it.  The trip is: the judge
# answers → the orchestrator keeps the analysis → the card is rendered
# from it → the sidecar record is written → the execution side reads
# the disposition out of the record.


def test_the_card_and_the_record_carry_the_disposition(tmp_path, monkeypatch):
    """The card shows it and the record keeps it."""
    from unittest.mock import Mock

    from verification.orchestrator import (
        TERMINAL_DEFAULT_OPTION,
        VerificationOrchestrator,
    )

    analysis = _analysis(disposition=_disposition())
    judge = _FakeJudge(analysis)

    monkeypatch.setattr(
        "verification.orchestrator.VerificationAgent",
        lambda *args, **kwargs: Mock(),
    )
    monkeypatch.setattr(
        "verification.orchestrator.RepairTaskGenerator",
        lambda *args, **kwargs: Mock(),
    )
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    orchestrator = VerificationOrchestrator(
        plan_dir=plan_dir,
        project_dir=tmp_path,
        coding_tool=Mock(),
        terminal_judge=judge,
    )

    report = {"verification_results": [{"id": "VP-3", "status": "FAILED"}]}
    payload = orchestrator._terminal_decision_question(
        report, 2, ["VP-3"], 0,
    )

    # The card says what the advice is about to do.
    assert "处置：作废 1 / 保留 1 / 新增 1" in payload["question"], (
        f"the card does not carry the disposition's counts:\n"
        f"{payload['question']}"
    )
    # The judge's recommendation is the one the round follows.
    assert payload["default_option"] == "revise_criterion", (
        "the round must follow the judge's recommendation; got "
        f"{payload['default_option']!r}"
    )
    assert payload["default_option"] != TERMINAL_DEFAULT_OPTION

    # The record keeps the disposition: that is what the execution side
    # reads when it carries the decision out.
    orchestrator._record_terminal_decision_session(
        decision_id="d1",
        analysis=analysis,
        report=report,
        round_number=2,
        failed_vp_ids=["VP-3"],
    )
    record = json.loads(
        (plan_dir / "terminal_decision_session.json").read_text(
            encoding="utf-8",
        )
    )
    assert record["analysis"]["disposition"]["obsolete"][0]["id"] == "VP-3", (
        "the disposition did not reach the sidecar record the execution "
        f"side reads; the record holds {record['analysis']!r}"
    )


class _FakeJudge:
    """A judge that answers with a fixed thing, whatever it is asked."""

    def __init__(self, result):
        self.result = result
        self.kwargs = None

    def analyze(self, **kwargs):
        self.kwargs = kwargs
        return self.result
