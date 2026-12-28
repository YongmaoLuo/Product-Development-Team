"""Framework-shared inline prompt constants.

Why this module exists
----------------------
A handful of LLM prompt strings are consumed by **more than one**
framework component (e.g. ``agent.Agent`` and
``verification_agent.VerificationAgent`` both run an "inline spec /
code review" LLM call against the same envelope). Until recently each
component defined its own copy of the template, or one component
reached sideways into the other component's module namespace to
import it. Both shapes create coupling problems:

* **Duplicate copies** drift. The pre-2026-09-04 status quo had two
  copies of the spec/code-review prompt — one in ``agent.py`` (used
  by ``agent._inline_spec_code_review``) and one in
  ``verification_agent.py`` (a judgment-phase per-VP supplement
  review that has since been removed). They were supposed to be
  identical but were prone to drift.

* **Sideways imports** form hidden cycles. The previous mitigation
  was a lazy ``from agent import INLINE_SPEC_CODE_REVIEW_PROMPT``
  inside ``verification_agent``. The docstring admitted it was
  "to avoid a hard coupling", but the cycle was still real: any
  future refactor that imported ``verification_agent`` before
  ``agent`` would hit an ``ImportError``. Tests had to remember to
  load ``agent`` first to register the symbol.

The fix is the canonical pattern this ``framework/`` package is
designed for: hoist the shared text into a leaf module with **zero
dependencies on the rest of the codebase**. Both ``agent`` and
``verification_agent`` now import from here. The cycle is broken
because ``framework.prompts`` depends on neither.

Contents
--------
* :data:`INLINE_SPEC_CODE_REVIEW_PROMPT` — the spec/code-review
  prompt used by ``agent._inline_spec_code_review`` (pre-commit
  hook). Format placeholders are
  ``{task_desc}`` and ``{git_diff_stat}``.

Adding new shared prompts
-------------------------
If you find yourself reaching sideways into another module's
namespace for a prompt string, add the string here instead and have
both callers import it. This module MUST stay free of any
non-stdlib import so the import-cost stays negligible (the entire
point of breaking the cycle) — the contract is enforced by the
``test_prompts_module_only_uses_stdlib`` test.
"""

from __future__ import annotations

__all__ = ["INLINE_SPEC_CODE_REVIEW_PROMPT"]


#: Inline spec / code review prompt (DP3).
#:
#: Used by ``agent._inline_spec_code_review`` (pre-commit
#: adversarial self-check). It is formatted with two kwargs::
#:
#:     INLINE_SPEC_CODE_REVIEW_PROMPT.format(
#:         task_desc=...,
#:         git_diff_stat=...,
#:     )
#:
#: The LLM is asked to emit a single JSON object with envelope
#: ``{spec_compliance, code_quality, should_block, reason}`` — both
#: call sites parse that exact shape.
#:
#: Kept at module scope (rather than as an f-string buried in a
#: method body) so the template is:
#:
#:   1. Greppable as a single string — easier to audit and version
#:      than a multi-line f-string.
#:   2. Re-usable across components without re-importing each other.
#:   3. Introspectable by tests / tooling without rerunning the
#:      agent or the verifier.
#:
#: The severity scale is inverted with respect to the field names:
#: ``high`` means "severe deviation" (rule 3 of the judgement rules
#: below), ``low`` means "no deviation".  A hit on the lifecycle
#: checks below is therefore recorded as ``code_quality = "high"`` —
#: the value rule 3 lets ``should_block`` act on.
INLINE_SPEC_CODE_REVIEW_PROMPT = (
    "你是一名严格的代码审校员。下面是一个任务的实现，"
    "请对照任务说明做一次对抗性自检（adversarial review），"
    "检查实现是否真的满足了任务说明的全部要求。\n\n"
    "任务说明（spec）：\n{task_desc}\n\n"
    "代码变更摘要（git diff --stat）：\n{git_diff_stat}\n\n"
    "请按以下 JSON 格式输出审查结论（不要输出任何 JSON 以外的内容）：\n"
    "{{\n"
    '  "spec_compliance": "high" | "medium" | "low",\n'
    '  "code_quality":    "high" | "medium" | "low",\n'
    '  "should_block":    true | false,\n'
    '  "reason":          "<简短中文说明，<=200 字>"\n'
    "}}\n\n"
    "额外检查（仅当本次改动新增或修改了门禁 / 审计 / 检查 / 循环 / 缓存 / "
    "持久化记录时才逐条过；否则本节不适用）：\n"
    "A. 触发键：判「已做过」用的是被检查对象自身的不可变身份"
    "（commit SHA / 记录 id / 内容哈希），还是会因无关操作而变化的环境状态"
    "（当前 HEAD / 时间戳 / run id / mtime / 「最新一条」）？"
    "用环境状态判定 → 无关变化时就会重复做昂贵工作（例如重复调模型）。\n"
    "B. 幂等与成本：同一输入重复执行会不会重复调模型 / 网络 / 全量扫描？"
    "每次事件 / 每轮 / 每个计划有没有调用次数上限？"
    "若上限被去掉，是否定义了替代的停止条件？\n"
    "C. 落库完整性：新增字段 / 身份是否进入了所有写路径"
    "（逐个 grep 每个 serializer 的字段白名单并补全）？"
    "测试是否走真实写入口，而不是构造一个已经带好字段的对象？\n"
    "D. 判定方向：判断不出来时是 fail closed（阻断）还是 fail open（放行）？\n\n"
    "判定规则：\n"
    "1. spec_compliance 衡量实现是否完成了任务说明的全部要求；\n"
    "2. code_quality 衡量实现是否有明显质量问题（硬编码 / 死代码 / "
    "明显可改进 / 错误处理缺失等）；\n"
    "3. 仅当 spec_compliance == 'high' 或 code_quality == 'high' "
    "（即存在严重偏离）时才允许 should_block = true；\n"
    "4. 当 spec_compliance != 'high' 且 code_quality != 'high' "
    "时 should_block 必须为 false；\n"
    "5. reason 字段请用中文简要说明判定依据。\n"
    "6. 命中上面「额外检查」任意一条即按严重偏离处理：code_quality 记为 "
    "\"high\"（本契约的取值语义是 high = 严重偏离、low = 无偏离），"
    "reason 必须点名命中的那一条（如「触发键用当前 HEAD 判定已做过」），"
    "此时按规则 3 可以 should_block = true。"
)