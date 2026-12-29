"""
The class-wide sweep requirement in the planning prompts.

Background
----------
A defect found in one place is usually one *instance of a class*: the same
missing field in every write path, the same missing branch in every guard,
the same forgotten argument at every call site, the same field declared
differently in two modules. The framework used to plan against the single
reported instance — the PRD, the architecture design, the test design, the
task list, the verification plan and the repair task each addressed the
place that was mentioned and left the siblings untouched. The fix for one
report then left the same defect live in three other places.

These tests pin the rule that closes that gap: every planning prompt must
require the planner to abstract the finding into a class, sweep the
codebase for the class's other occurrences, and either cover them together
or name them explicitly as out of scope with a reason.

They also pin *where* the sweep has to land, because a requirement nobody
can see is a requirement nobody checks. The PRD prompts carry it in the
decision point's ``impact`` field — the field both renderers (the markdown
writer and the interactive reviewer) actually print, so the sweep reaches
the human. The markdown prompts carry it in a named section. The JSON
prompts carry it in a field the output contract already has, so no new key
is introduced and no consumer of the JSON has to learn one.

Every prompt is read from its own module **inside** the test, never
captured at import time. A value captured at import keeps asserting
whatever the module held at import, so swapping the prompt out (the
negative control for this change) would still pass — the test would be
about the copy, not about the module.

TDD spec
--------
1. ``test_prd_prompts_require_a_class_wide_sweep``: both PRD prompts ask for
   the class to be abstracted, the class's occurrences to be listed with
   ``文件:行号``, and out-of-scope occurrences to be named rather than
   dropped silently.
2. ``test_prd_sweep_carrier_is_rendered_for_the_reader``: the ``impact``
   field the PRD prompt names is printed by both renderers, so the sweep
   the prompt asks for is visible in ``prd.md`` and in the review UI.
3. ``test_arch_prompt_requires_a_class_wide_sweep``: the architecture prompt
   carries the sweep and names the section the results go into.
4. ``test_test_design_prompt_requires_a_class_wide_sweep``: the test-design
   prompt carries the sweep and names its section.
5. ``test_tasks_prompt_requires_a_class_wide_sweep``: the task prompt names
   ``files_to_modify`` and the description's 修改位置 section as carriers.
6. ``test_verification_plan_prompt_requires_a_class_wide_sweep``: the
   verification-plan prompt carries the sweep in ``covers_paths``, and the
   added text introduces no ``{}`` placeholder.
7. ``test_repair_prompt_requires_a_class_wide_sweep``: the repair prompt
   widens the *fix*, and explicitly leaves the acceptance command narrow.
8. ``test_prd_refiner_keeps_the_class_sweep_in_impact``: the refine path,
   which rewrites a rejected decision point, must keep (and re-sweep, when
   the plan changed) the class's occurrences in ``impact``.
9. ``test_sweep_markers_reject_a_prompt_without_the_requirement``: the
   marker helper is not vacuous — a prompt without the sweep fails it.
"""

import os
import sys
from pathlib import Path

import pytest


BACKEND_DIR = Path(__file__).resolve().parents[2] \
    if not os.environ.get("PDT_DEV_REPO") \
    else Path(os.environ["PDT_DEV_REPO"]) / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import arch_generator  # noqa: E402
import prd_generator  # noqa: E402
import prd_refiner  # noqa: E402
import prompts  # noqa: E402
import repair_generator  # noqa: E402
import tasks_generator  # noqa: E402
import test_design_generator  # noqa: E402
from prd_generator import PRDGenerator  # noqa: E402
from prd_review import PRDReviewer  # noqa: E402


#: The phrases every sweep-carrying prompt has to contain. "同类扫描" names
#: the sweep, "一类问题" is the abstraction step that comes before it, and
#: "范围外" is the escape hatch that keeps an out-of-scope sibling from
#: being dropped silently. "文件:行号" is *not* shared: the verification
#: plan's carrier is ``covers_paths``, which lists files, not line numbers —
#: so that one is asserted per prompt where it belongs.
SWEEP_MARKERS = ("同类扫描", "一类问题", "范围外")


def _assert_carries_sweep(prompt: str, label: str) -> None:
    """Assert *prompt* carries the class-wide sweep requirement."""
    for marker in SWEEP_MARKERS:
        assert marker in prompt, (
            f"{label} must carry the class-wide sweep requirement: "
            f"missing {marker!r}. A planning prompt that addresses only the "
            f"reported instance leaves every sibling occurrence unfixed."
        )


# ----- PRD ------------------------------------------------------------------


@pytest.mark.parametrize(
    "attribute,label",
    [
        ("PRD_SYSTEM_PROMPT_SOFTWARE", "PRD_SYSTEM_PROMPT_SOFTWARE"),
        ("PRD_SYSTEM_PROMPT_SKILL", "PRD_SYSTEM_PROMPT_SKILL"),
    ],
)
def test_prd_prompts_require_a_class_wide_sweep(attribute, label):
    """Both PRD prompts require the class to be swept, not just the point."""
    prompt = getattr(prd_generator, attribute)
    _assert_carries_sweep(prompt, label)
    assert "impact" in prompt, (
        f"{label} must say where the sweep results go — the decision "
        f"point's impact field, so the reader of prd.md can see them."
    )
    assert "文件:行号" in prompt, (
        f"{label} must ask for the class's occurrences as file:line — a "
        f"location a reader can go and check, not a description."
    )


def test_prd_sweep_carrier_is_rendered_for_the_reader():
    """The ``impact`` field the PRD prompt names is actually printed.

    The prompt asking for the sweep in ``impact`` is worth nothing if no
    renderer prints that field: the sweep would live in the JSON only,
    where the reviewer never looks. Both renderers are asserted here so
    the carrier cannot quietly stop being rendered.
    """
    dp = {
        "index": 0,
        "title": "同类扫描",
        "context": "c",
        "problem": "p",
        "evidence": "e",
        "action": "a",
        "impact": "同类出现点：backend/foo.py:12、backend/bar.py:34（共 2 处）",
        "alternatives": ["x"],
    }
    markdown = PRDGenerator.decision_point_to_markdown(dp)
    assert "影响范围" in markdown
    assert "backend/foo.py:12" in markdown, (
        "prd.md must carry the sweep's file:line list — otherwise the "
        "requirement is invisible to whoever reviews the PRD."
    )

    review_text = PRDReviewer._render_decision_point(dp)
    assert "影响范围" in review_text
    assert "backend/bar.py:34" in review_text, (
        "the interactive reviewer must carry the sweep's file:line list too."
    )


# ----- Arch / test design ---------------------------------------------------


def test_arch_prompt_requires_a_class_wide_sweep():
    """The architecture prompt sweeps the class and names its section."""
    prompt = arch_generator.ARCH_SYSTEM_PROMPT
    _assert_carries_sweep(prompt, "ARCH_SYSTEM_PROMPT")
    assert "文件:行号" in prompt, (
        "the architecture prompt must ask for the class's call sites as "
        "file:line — a location a reader can go and check."
    )
    output_format = prompt.split("输出格式为 Markdown，结构如下：", 1)
    assert len(output_format) == 2, (
        "the architecture prompt must keep its output-format block — the "
        "sweep section is part of that block's shape."
    )
    assert "## 同类扫描" in output_format[1], (
        "the architecture document's output format must include a "
        "'## 同类扫描' section, or the sweep has nowhere to be seen."
    )


def test_test_design_prompt_requires_a_class_wide_sweep():
    """The test-design prompt sweeps the class and names its section."""
    prompt = test_design_generator.TEST_DESIGN_SYSTEM_PROMPT
    _assert_carries_sweep(prompt, "TEST_DESIGN_SYSTEM_PROMPT")
    assert "文件:行号" in prompt, (
        "the test-design prompt must ask for the class's occurrences as "
        "file:line — a location a reader can go and check."
    )
    output_format = prompt.split("输出格式为 Markdown，结构如下：", 1)
    assert len(output_format) == 2, (
        "the test-design prompt must keep its output-format block — the "
        "sweep section is part of that block's shape."
    )
    assert "## 同类覆盖扫描" in output_format[1], (
        "the test design document's output format must include a "
        "'## 同类覆盖扫描' section, or the sweep has nowhere to be seen."
    )


# ----- Same family: tasks / verification plan / repair ----------------------


def test_tasks_prompt_requires_a_class_wide_sweep():
    """A task that fixes one member of a class must carry the whole class."""
    prompt = tasks_generator.TASKS_SYSTEM_PROMPT
    _assert_carries_sweep(prompt, "TASKS_SYSTEM_PROMPT")
    assert "同类位置" in prompt, (
        "TASKS_SYSTEM_PROMPT must name the concept that carries the "
        "class's occurrences."
    )
    assert "文件:行号" in prompt, (
        "the task prompt must ask for the class's occurrences as file:line "
        "— a location the implementer can go and check."
    )
    assert "`files_to_modify` 必须列出这一类**落在本任务 scope 内**的全部出现点所在文件" in prompt, (
        "the task prompt must require files_to_modify to carry every "
        "occurrence of the class *that falls inside the task's scope* — "
        "that list is what the task actually edits."
    )
    assert "**范围由 R2.3 的 scope 包含性查**" in prompt, (
        "the task prompt must name the real gate on files_to_modify: "
        "R2.3's scope containment, not only validator step-3's existence "
        "check. A task that lists an out-of-scope file is rewritten once "
        "and then fails the whole generation round."
    )
    assert "**落在 scope 外的**同类出现点" in prompt and "**不进 `files_to_modify`**" in prompt, (
        "an out-of-scope occurrence goes into the description as "
        "'out of scope + reason' and stays out of files_to_modify — the "
        "two bullets must not contradict each other."
    )


def test_verification_plan_prompt_requires_a_class_wide_sweep():
    """The verification plan covers a class, not the reported instance."""
    prompt = prompts.VERIFICATION_PLAN_SYSTEM_PROMPT
    _assert_carries_sweep(prompt, "VERIFICATION_PLAN_SYSTEM_PROMPT")
    assert "`covers_paths` 必须逐条列出这一类全部出现点" in prompt, (
        "the verification-plan prompt must require covers_paths to carry "
        "every occurrence of the class — that list is the verified scope."
    )
    sweep_start = prompt.index("同类扫描")
    sweep_end = prompt.index("输出格式（纯 JSON）：")
    sweep_text = prompt[sweep_start:sweep_end]
    assert "{" not in sweep_text and "}" not in sweep_text, (
        "the sweep text must not introduce a brace — this prompt is "
        "assembled by string replacement and its module docstring records "
        "that callers ``.format`` it, so a stray brace raises at dispatch "
        "time."
    )


def test_repair_prompt_requires_a_class_wide_sweep():
    """A repair widens the fix; the acceptance command stays narrow."""
    prompt = repair_generator.REPAIR_CONTENT_SYSTEM_PROMPT
    _assert_carries_sweep(prompt, "REPAIR_CONTENT_SYSTEM_PROMPT")
    assert "`files_to_modify` 必须包含这一类全部出现点所在文件" in prompt, (
        "the repair prompt must require files_to_modify to carry every "
        "occurrence of the class — a repair that touches one site leaves "
        "the same defect live in its siblings."
    )
    assert "扩的是修复面，不是判据面" in prompt, (
        "the repair prompt must say the sweep widens the fix and NOT the "
        "acceptance command — the narrow-criterion rule keeps every "
        "command costing minutes instead of an hour."
    )


# ----- The refine path must not drop the sweep ------------------------------


def test_prd_refiner_keeps_the_class_sweep_in_impact():
    """A rejected decision point is rewritten — the sweep must survive it.

    The refiner rewrites only the rejected decision points. If its prompt
    does not say "keep the class's occurrences in ``impact``", a rewrite
    can silently drop the sweep — the same shape this whole change exists
    to remove ("one place was fixed, the siblings were not"), reproduced on
    the refine path.
    """
    prompt = prd_refiner.REFINER_SYSTEM_PROMPT
    assert "保留并更新 `impact` 里的同类扫描结果" in prompt, (
        "REFINER_SYSTEM_PROMPT must require the rejected decision point's "
        "impact to keep (and, when the plan changed, re-sweep) the class's "
        "occurrences."
    )
    assert "不许因为重写这个决策点就把同类扫描结果丢掉" in prompt, (
        "the rule must say what it is for: dropping the sweep on a rewrite "
        "reintroduces the defect this change removes."
    )


# ----- The helper is not vacuous ------------------------------------------


def test_sweep_markers_reject_a_prompt_without_the_requirement():
    """A gate that scans nothing passes vacuously — this is the negative case."""
    prompt_without_sweep = (
        "你是一位资深产品经理。根据需求访谈结果和已有代码分析，生成结构化的 PRD 文档。\n"
        "决策点只针对被提到的那一处。\n"
    )
    with pytest.raises(AssertionError):
        _assert_carries_sweep(prompt_without_sweep, "a prompt without the sweep")
