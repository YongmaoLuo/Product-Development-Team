"""「效率要求」的契约测试：唯一文案、唯一组装点、每个 assembly 点都带着它。

被测对象
--------
``backend/agent_efficiency_rules.py`` —— 全仓 LLM 子 agent 的「效率要求」唯一
文案（:data:`EFFICIENCY_REQUIREMENTS`）与唯一组装点（:func:`apply`）。

为什么这几件事需要测试
----------------------
这条要求会出现在**每一个**子 agent 的 system 提示里，所以它的失败模式有两类，
而两类都不会让任何别的东西变红：

1. **文案漂移** —— 有人在某个模块里手抄了一份「效率要求」，改了一处忘了另一处，
   模型看到两份不一样的规则，行为就不一致；
2. **某个 assembly 点漏挂** —— 新加的子 agent 的 system 提示没有这条要求，
   或者组装点被改回直接返回原文。

这里把两件事都钉住：文案只在**一个**文件里出现（不是"看起来只在"，是扫出来
只有一个），以及每一个接上的 assembly 点的 system 提示里**恰好**有一份。

覆盖范围
--------
组装点清单与 ``backend/agent_efficiency_rules.py`` 之外被接上的模块一一对应；
新增一个 assembly 点时，本文件必须同步加一行 —— 这正是"少一处不会报警"要防
的事。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from agent_efficiency_rules import (  # noqa: E402
    EFFICIENCY_REQUIREMENTS,
    apply as apply_efficiency_requirements,
)

#: 仓库根：``backend/tests/unit/x.py`` → ``parents[3]``。
ROOT = Path(__file__).resolve().parents[3]

#: 入库的共享声明文件（repo 共享层）—— **中文版**那一份。
#:
#: 英文原文是 ``docs/development/agent-shared-rules.md``（机制真正读进提示的
#: 是那一份），中文版 ``agent-shared-rules.zh.md`` 带着与代码侧文案**逐字
#: 一致**的那一段 —— 逐字比对钉的是代码侧文案本身，所以钉中文版。
SHARED_RULES_PATH = ROOT / "docs" / "development" / "agent-shared-rules.zh.md"

#: 文案里的一句**特征串** —— 用它扫全仓，判断"还有别处抄了一份吗"。
#:
#: 从常量里现取，不在测试文件里写字面量：测试文件自己带一份文案的话，扫描
#: 就会把它算成"第二处定义"。
NEEDLE = EFFICIENCY_REQUIREMENTS.split("\n")[2]


# ---------------------------------------------------------------------------
# 1. 组装点本身：追加、幂等、空提示
# ---------------------------------------------------------------------------


def test_apply_appends_the_requirement_at_the_end():
    """要求落在 system 提示的**末尾**（模型对最后读到的指令权重更高）。"""
    out = apply_efficiency_requirements("原有 system 提示")

    assert out.startswith("原有 system 提示")
    assert out.endswith(EFFICIENCY_REQUIREMENTS)
    assert out == "原有 system 提示\n\n" + EFFICIENCY_REQUIREMENTS


def test_apply_is_idempotent():
    """追加一次之后再追加一次，结果不变 —— 组装点被调两遍不会多一份。"""
    once = apply_efficiency_requirements("SYS")
    twice = apply_efficiency_requirements(once)

    assert twice == once
    assert once.count("## 效率要求") == 1


def test_apply_does_not_duplicate_a_prompt_that_already_carries_it():
    """提示里已经有这条要求 → 原样返回，不叠加第二份。"""
    already = "SYS\n\n" + EFFICIENCY_REQUIREMENTS

    assert apply_efficiency_requirements(already) == already


def test_apply_leaves_an_empty_prompt_alone():
    """空提示原样返回 —— 没有提示就没有地方挂这条要求。"""
    assert apply_efficiency_requirements(None) is None
    assert apply_efficiency_requirements("") == ""


# ---------------------------------------------------------------------------
# 2. 文案只定义一次
# ---------------------------------------------------------------------------


def test_the_requirement_text_is_defined_in_exactly_one_python_file():
    """全仓（除测试目录）只有 ``agent_efficiency_rules.py`` 带着这份文案。"""
    offenders = []
    for path in sorted((ROOT / "backend").rglob("*.py")):
        if "tests" in path.parts:
            continue
        if NEEDLE in path.read_text(encoding="utf-8"):
            offenders.append(str(path.relative_to(ROOT)))

    assert offenders == ["backend/agent_efficiency_rules.py"], (
        "「效率要求」的文案出现在别处了 —— 它必须只有一份定义："
        f"{offenders}"
    )


def test_every_wired_module_imports_the_single_assembly_point():
    """接上的模块都从 ``agent_efficiency_rules`` 取组装点，不自己拼文案。"""
    wired = sorted(
        p.name
        for p in (ROOT / "backend").glob("*.py")
        if "from agent_efficiency_rules import" in p.read_text(encoding="utf-8")
    )

    assert wired == [
        "arch_generator.py",
        "binary_rebuild_agent.py",
        "config_loader.py",
        "config_registry.py",
        "interviewer.py",
        "merge_audit.py",
        "prd_generator.py",
        "preflight_review.py",
        "prompts.py",
        "repair_generator.py",
        "test_design_generator.py",
        "verification_plan_translator.py",
        "verification_split_llm.py",
        "verification_subagent.py",
    ], (
        "接上组装点的模块清单变了：新增一个 assembly 点，或有模块不再经过它，"
        "本文件都要跟着改"
    )


# ---------------------------------------------------------------------------
# 3. 入库的共享声明与代码侧的文案一致
# ---------------------------------------------------------------------------


def test_the_in_repo_shared_declaration_carries_the_same_text():
    """``docs/development/agent-shared-rules.zh.md`` 与代码侧文案逐字一致。

    钉的是**中文版**那一份：代码侧的文案是中文的，英文原文（机制读进提示的
    是那一份）是它的英文译本。
    """
    assert SHARED_RULES_PATH.is_file(), f"共享声明文件不存在：{SHARED_RULES_PATH}"

    text = SHARED_RULES_PATH.read_text(encoding="utf-8")

    assert EFFICIENCY_REQUIREMENTS in text, (
        "入库的共享声明与代码侧文案不一致 —— 两处漂移会让模型看到两份不一样的"
        "「效率要求」"
    )


# ---------------------------------------------------------------------------
# 4. 每个 assembly 点的 system 提示都带着这条要求
# ---------------------------------------------------------------------------


def _assembly_points() -> list[tuple[str, object]]:
    """返回 ``(标签, 取 system 提示的可调用对象)`` 的清单。

    清单与被接上的模块一一对应。标签写清楚是哪个模块的哪一份提示 —— 失败时
    一眼能看出是哪一处漏挂。
    """
    import arch_generator
    import binary_rebuild_agent
    import config_registry
    import interviewer
    import merge_audit
    import preflight_review
    import prompts
    import prd_generator
    import repair_generator
    import test_design_generator
    import verification_plan_translator
    import verification_split_llm
    import verification_subagent

    live = config_registry.ConfigRegistry.get("coding")
    fallback = config_registry.DEFAULT_CODING_CONFIG

    points: list[tuple[str, object]] = [
        ("prompts.VERIFICATION_PLAN_SYSTEM_PROMPT",
         lambda: prompts.VERIFICATION_PLAN_SYSTEM_PROMPT),
        ("prompts.VERIFICATION_COMMAND_AUDIT_SYSTEM_PROMPT",
         lambda: prompts.VERIFICATION_COMMAND_AUDIT_SYSTEM_PROMPT),
        ("prompts.VP_DEFINITION_CI_AUDIT_SYSTEM_PROMPT",
         lambda: prompts.VP_DEFINITION_CI_AUDIT_SYSTEM_PROMPT),
        ("prompts.VERIFICATION_JUDGMENT_SYSTEM_PROMPT",
         lambda: prompts.VERIFICATION_JUDGMENT_SYSTEM_PROMPT),
    ]

    for method in (
        "code_review",
        "ui_validation",
        "api_test",
        "e2e",
        "full_ci",
        "repo_check",
    ):
        points.append(
            (
                f"verification_subagent.MethodTemplateRegistry[{method}]",
                lambda m=method: verification_subagent.MethodTemplateRegistry.get_template(m),
            )
        )

    for name in (
        "planner_system_prompt",
        "executor_system_prompt",
        "refiner_system_prompt",
    ):
        points.append(
            (f"config_registry.live.{name}", lambda n=name: getattr(live, n))
        )
        points.append(
            (f"config_registry.fallback.{name}", lambda n=name: getattr(fallback, n))
        )

    points += [
        ("repair_generator.REPAIR_CONTENT_SYSTEM_PROMPT",
         lambda: repair_generator.REPAIR_CONTENT_SYSTEM_PROMPT),
        ("repair_generator.TEST_COMMAND_FILL_SYSTEM_PROMPT",
         lambda: repair_generator.TEST_COMMAND_FILL_SYSTEM_PROMPT),
        ("merge_audit.REVIEW_SYSTEM_PROMPT",
         lambda: merge_audit.REVIEW_SYSTEM_PROMPT),
        ("verification_plan_translator._SYSTEM_PROMPT",
         lambda: verification_plan_translator._SYSTEM_PROMPT),
        ("verification_split_llm._LLM_SPLIT_SYSTEM_PROMPT",
         lambda: verification_split_llm._LLM_SPLIT_SYSTEM_PROMPT),
        ("binary_rebuild_agent.build_system_prompt()",
         lambda: binary_rebuild_agent.BinaryRebuildAgent.build_system_prompt(None)),
        ("preflight_review._SYSTEM_PROMPT",
         lambda: preflight_review._SYSTEM_PROMPT),
        ("prd_generator.PRD_PROMPTS[software]",
         lambda: prd_generator.PRD_PROMPTS["software"]),
        ("prd_generator.PRD_PROMPTS[skill]",
         lambda: prd_generator.PRD_PROMPTS["skill"]),
        ("arch_generator.ARCH_SYSTEM_PROMPT",
         lambda: arch_generator.ARCH_SYSTEM_PROMPT),
        ("test_design_generator.TEST_DESIGN_SYSTEM_PROMPT",
         lambda: test_design_generator.TEST_DESIGN_SYSTEM_PROMPT),
        ("interviewer.INTERVIEWER_SYSTEM_PROMPT",
         lambda: interviewer.INTERVIEWER_SYSTEM_PROMPT),
        ("interviewer.SCOPE_PRECHECK_SYSTEM_PROMPT",
         lambda: interviewer.SCOPE_PRECHECK_SYSTEM_PROMPT),
    ]
    return points


ASSEMBLY_POINTS = _assembly_points()


@pytest.mark.parametrize(
    "label,getter",
    ASSEMBLY_POINTS,
    ids=[label for label, _ in ASSEMBLY_POINTS],
)
def test_every_assembly_point_carries_the_requirement_exactly_once(label, getter):
    """每个 assembly 点的 system 提示里**恰好**一份「效率要求」。

    "恰好一份"而不是"至少一份"：挂两遍会让模型看到两条同样的要求，白花 token。
    """
    prompt = getter()

    assert isinstance(prompt, str) and prompt.strip(), f"{label} 不是一份 system 提示"
    assert prompt.count("## 效率要求") == 1, (
        f"{label} 的 system 提示里有 {prompt.count('## 效率要求')} 份「效率要求」，"
        "应当恰好一份"
    )
    assert EFFICIENCY_REQUIREMENTS in prompt, f"{label} 的 system 提示没带上完整文案"
