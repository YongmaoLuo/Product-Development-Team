"""验证计划提示词里的「判据的写法」五条规矩。

背景
----
验证点的**判据**就是 ``expected_result`` 里写给执行者与判官逐条核对的那几句话。
同一个计划上（2026-12-31 ~ 2027-01-01）反复咬人的是三类写法：一条 VP 已经按
最新裁决改成「顶 / 左 / 右 gating、底弧仅报告」，同计划另一条 VP 还写着旧的四向
gating —— 两条判据互斥；判据拿行号当锚点（``STATE.md:80`` 指向
``qa/ring_check.py:55-56``，真实行号早已漂到 75-76），文件一改判据就变成假缺陷；
还有「文档与实现一致」这种既没写权威源也没写期望值的判据 —— 执行者无从判定。
那个计划 6 条 HITL 里有 5 条是判据过期或自相矛盾引出来的。

所以这套经验要沉淀进 PDT 的流水线（**写判据的提示词**），以后不再犯。

三块
----
1. **生成提示词** —— ``prompts.VERIFICATION_PLAN_SYSTEM_PROMPT`` 必须带上五条，
   且那一节里不许出现花括号（该提示词由字符串替换拼装，既有测试也钉了这一点）。
2. **增量提示词** —— ``verification_plan_delta.DELTA_SYSTEM_PROMPT`` 必须带上
   同一套规矩：增量新增的判据与生成时同标准。
3. **负控** —— 一条不带要求的提示词必须被辅助函数拒掉；否则上面的断言可能
   只是在校验标记本身，而不是在校验规矩。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest


BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import prompts  # noqa: E402
import verification_plan_delta  # noqa: E402


#: The phrases a criteria-carrying prompt has to contain.  "只写当前生效的口径"
#: is the new-ruling-first rule, "判据之间不得自相矛盾" the no-two-contradicting-
#: criteria rule, "gating 与信息项分开写" the rule that keeps an informational
#: item out of the exit decision, "不用易漂的细节作锚点" the rule that forbids
#: line numbers as anchors, and "权威源" the rule that "consistent with X" has
#: to name its authoritative source.
CRITERIA_RULE_MARKERS = (
    "只写当前生效的口径",
    "判据之间不得自相矛盾",
    "gating 与信息项分开写",
    "不用易漂的细节作锚点",
    "权威源",
)


def _assert_carries_criteria_rules(prompt: str, label: str) -> None:
    """Assert *prompt* carries the five criteria-writing rules."""
    for marker in CRITERIA_RULE_MARKERS:
        assert marker in prompt, (
            f"{label} must carry the criteria-writing rules: missing "
            f"{marker!r}. A prompt that does not teach these five leaves "
            f"every criterion open to stale wording, self-contradiction, "
            f"drifting anchors and unjudgeable 'consistent with' claims."
        )


def test_verification_plan_prompt_carries_criteria_writing_rules() -> None:
    """The plan generator teaches the five criteria-writing rules."""
    prompt = prompts.VERIFICATION_PLAN_SYSTEM_PROMPT
    _assert_carries_criteria_rules(prompt, "VERIFICATION_PLAN_SYSTEM_PROMPT")

    section = prompt[prompt.index("判据的写法"): prompt.index("**验证点的范围")]
    assert "{" not in section and "}" not in section, (
        "the criteria-writing section must not introduce a brace — this "
        "prompt is assembled by string replacement and its module docstring "
        "records that callers ``.format`` it, so a stray brace raises at "
        "dispatch time."
    )


def test_delta_prompt_carries_criteria_writing_rules() -> None:
    """The delta prompt writes new criteria by the same five rules."""
    _assert_carries_criteria_rules(
        verification_plan_delta.DELTA_SYSTEM_PROMPT,
        "DELTA_SYSTEM_PROMPT",
    )


def test_criteria_rule_markers_reject_a_prompt_without_the_requirement() -> None:
    """A prompt without the rules fails the marker helper.

    The negative control: without it the two assertions above could pass on a
    helper that accepts anything.
    """
    prompt = (
        "你是一位资深测试架构师。根据材料生成验证点。每条验证点写一个 "
        "expected_result。"
    )
    with pytest.raises(AssertionError):
        _assert_carries_criteria_rules(prompt, "a prompt without the rules")


def test_criteria_rules_sit_next_to_the_verification_point_sections() -> None:
    """The rules live where the model reads them while writing criteria.

    Placement is part of the requirement: a rule parked at the end of the
    prompt is read after the criteria are already written.
    """
    plan = prompts.VERIFICATION_PLAN_SYSTEM_PROMPT
    assert plan.index("判据的写法") < plan.index("**验证点的范围"), (
        "the criteria-writing section has to sit before the "
        "verification-point-scope section, next to the other sections that "
        "describe how a verification point is written."
    )

    delta = verification_plan_delta.DELTA_SYSTEM_PROMPT
    assert delta.index("12. **新增的验证点要声明") < delta.index(
        "13. **新增判据的写法"
    ), (
        "the criteria-writing rule has to follow the covers_paths rule — the "
        "delta prompt's hard rules are read in order."
    )
    assert delta.index("13. **新增判据的写法") < delta.index(
        "输出必须是**纯 JSON**"
    ), (
        "the criteria-writing rule has to sit before the output contract, so "
        "it is read while the new criteria are written."
    )
