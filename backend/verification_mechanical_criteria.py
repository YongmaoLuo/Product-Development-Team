"""审计「机械可判的判据」有没有被留成散文（2027-01-01）。

这个模块解决什么
----------------
现场（2027-01-01 的 read-efficiency 计划，17:23–18:26）：37 条 ``code_review``
并发派发，12 条撞 3600 秒墙钟上限被杀。逐条读它们的 transcript，判据
几乎全是**机械可判**的：

* 树里不得有冲突标记（``git diff --check`` / grep ``<<<<<<<`` /
  ``git ls-files -u`` 为空）；
* 两侧的改动都还在（``git diff ours..merge`` 的删除行不得删掉 ours 侧
  新增）；
* sha256 pin 与实测相等（``shasum -a 256``）；
* 行号锚点存在且落在对应条目上；
* 台账条目是两侧的并集。

这些判据**答得出来**，只是答的人是子 agent —— 于是「确认一个文件里没有
``<<<<<<<``」花掉了 295 轮、70.4 万 output token 和 137 次 Bash 调用。

于是判据得**先被写成声明式检查**（:mod:`verification_repo_check_runner`），
由框架自己跑。但提示词说了不等于生成器照做：规划 LLM 仍然会把一条
「合并两侧都保留」的判据写成 ``code_review`` 加一段散文。那条散文随后要
由一个子 agent 去读 295 轮 —— 缺陷原封不动地回到现场。

所以这里加一层**生成侧**的兜底，与既有的 ``api_test`` 断言护栏同一条
重生成回路：merge-preservation 一类的判据若仍被写成纯 ``code_review``
且**没有**机械断言，就判为计划缺陷，打回重生成。

判定口径
--------
* **词族**（:data:`MECHANICAL_CRITERION_FAMILIES`）：每个词族是一类机械
  判据的说法（冲突标记 / 两侧 / 保留 / sha256 pin / 行号锚点 / 台账）。
  词表声明**一次**，提示词（``prompts``）与本模块都从它读 —— 两处各抄一份
  必然漂移。
* **触发条件**：一条 LLM 判据的正文里出现**两个及以上**不同词族，才算
  merge-preservation 一类。单个词族不触发（``行号`` 单独出现是普通代码
  审查；``保留`` 单独出现是普通措辞），两个词族一起出现才是那一类。
* **豁免**：这条判据已经带了 ``mechanical_checks`` → 机械部分已写成声明
  式检查，不判违规（但那些检查本身仍要过运行器的校验器）。
* **纯机械判据**（``verification_method == "repo_check"``）由运行器自己的
  ``validate_vp`` 校验，不在本模块的口径里。

为什么是 fail-closed
---------------------
误报（把一条好的代码审查判据打回）的代价是**一份计划被重生成一次**；
漏报（放过一条本该机械化的判据）的代价是**一整轮验证被 12 个子 agent
的墙钟上限烧掉**。两个代价不对称，所以这一层倾向拦。

但它不是"看见关键词就拦"：词族规则要两个族同时出现才触发，豁免条款
也写在同一处。判不准的东西不静默放过 —— 它被记成一条明确的违规，让
重生成回路去问生成器，而不是由框架替它猜一条"正确的"判据。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

#: The field that carries the mechanical half of a **mixed** criterion:
#: a verification point whose method still needs a model (code_review /
#: ui_validation) but whose mechanical part the framework can decide.
#:
#: It holds the very same assertion vocabulary as a ``repo_check`` point's
#: ``checks`` list, so the runner grades both with one implementation.
MECHANICAL_CHECKS_FIELD = "mechanical_checks"

#: The method whose whole criterion is mechanical.
REPO_CHECK_METHOD = "repo_check"

#: The methods the framework executes itself — a point using one of them
#: never reaches an LLM, so it is never asked for a mechanical half.
FRAMEWORK_METHODS: Tuple[str, ...] = ("api_test", "full_ci", "repo_check")

#: The word families that mark a criterion as **mechanically decidable**.
#:
#: Declared once: the prompt that teaches the planner reads this table to
#: render the vocabulary, and the audit below reads the same table to
#: detect a criterion that stayed prose. Two copies of a vocabulary
#: always drift, and the drift shows up as "the audit stops recognising
#: the thing it was written for".
MECHANICAL_CRITERION_FAMILIES: Dict[str, Tuple[str, ...]] = {
    "conflict_marker": (
        "冲突标记", "冲突残留", "<<<<<<<", ">>>>>>>", "conflict marker",
        "merge residue", "残留标记",
    ),
    "both_sides": (
        "两侧", "两边", "both sides", "ours", "theirs", "合并保留",
        "两侧都", "两支",
    ),
    "preserved": (
        "保留", "仍在", "还在", "未丢失", "没有丢", "still present",
        "not dropped", "kept",
    ),
    "sha256_pin": (
        "sha256", "sha-256", "sha 256", "哈希", "checksum", "摘要 pin",
        "digest",
    ),
    "line_anchor": (
        "行号锚点", "锚点", "line anchor", "指定行", "落在第",
    ),
    "ledger": (
        "台账", "账本", "ledger",
    ),
}

#: How many **distinct** families a criterion's text must mention before
#: it counts as mechanically decidable. One family is not enough: "行号"
#: alone is ordinary code review, and "保留" alone is ordinary wording.
REQUIRED_FAMILY_COUNT = 2

#: The plan-level field the gap is written to.
GAP_FIELD = "mechanical_criteria_gap"


def _text_of(vp: Dict[str, Any]) -> str:
    """The prose a criterion is written in (title + criteria + expectation)."""
    parts = [
        str(vp.get("title") or ""),
        str(vp.get("expected_result") or ""),
        str(vp.get("related_prd_criteria") or ""),
    ]
    return "\n".join(parts).lower()


def matched_families(text: str) -> List[str]:
    """Which mechanical word families ``text`` mentions.

    Returns the family names in declaration order, so the result is
    stable for the same input.
    """
    lowered = str(text or "").lower()
    hits: List[str] = []
    for family, needles in MECHANICAL_CRITERION_FAMILIES.items():
        if any(needle.lower() in lowered for needle in needles):
            hits.append(family)
    return hits


def looks_mechanical(vp: Dict[str, Any]) -> bool:
    """Is this criterion's prose about something the framework can decide?

    Two or more word families → yes. One → no (ordinary wording).
    """
    return len(matched_families(_text_of(vp))) >= REQUIRED_FAMILY_COUNT


def _mechanical_checks_of(vp: Dict[str, Any]) -> List[Any]:
    """The mechanical half a mixed criterion declares."""
    value = vp.get(MECHANICAL_CHECKS_FIELD)
    if isinstance(value, list):
        return list(value)
    return []


def _schema_issues_for_checks(vp_id: str, checks: List[Any]) -> List[str]:
    """The runner's own verdict on a mechanical half.

    The runner owns the vocabulary, so the audit asks the runner rather
    than keeping a second copy of the rules (the same rule the dispatch
    table follows: the checker is the one that will execute the thing).
    """
    try:
        from verification_repo_check_runner import validate_vp
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning(
            "[mechanical_criteria] repo_check validator unavailable: %s", exc,
        )
        return []
    issues = validate_vp({"id": vp_id, "checks": checks})
    return [issue.detail for issue in issues]


def detect_mechanical_criteria_violations(
    plan_data: Any,
) -> List[Dict[str, Any]]:
    """The verification points whose criteria stayed prose when they could not.

    Shaped like the other plan guards (``{"id", "title", "issues"}``) so
    they can ride the same regeneration loop.

    Two kinds of violation:

    * ``mechanical_criteria_unexpressed`` — the criterion reads like a
      merge-preservation check (two or more word families) but the point
      declares no mechanical half at all. Either it becomes a
      ``repo_check`` point, or its mechanical half moves into
      ``mechanical_checks``.
    * ``mechanical_criteria_malformed`` — the point does declare a
      mechanical half, but the runner cannot grade it. A half the runner
      cannot grade is a half that would silently not be checked.
    """
    if not isinstance(plan_data, dict):
        return []
    points = plan_data.get("verification_points")
    if not isinstance(points, list):
        return []

    report: List[Dict[str, Any]] = []
    for vp in points:
        if not isinstance(vp, dict):
            continue
        method = str(vp.get("verification_method") or "").strip()
        if method in FRAMEWORK_METHODS:
            # The whole criterion is already framework-executed (or the
            # runner's own validator owns it) — nothing to say here.
            continue

        vp_id = str(vp.get("id", "unknown"))
        checks = _mechanical_checks_of(vp)
        if checks:
            issues = _schema_issues_for_checks(vp_id, checks)
            if issues:
                report.append({
                    "id": vp_id,
                    "title": str(vp.get("title", "")),
                    "issues": issues,
                })
            continue

        if not looks_mechanical(vp):
            continue
        families = matched_families(_text_of(vp))
        report.append({
            "id": vp_id,
            "title": str(vp.get("title", "")),
            "issues": [
                "这条判据是机械可判的（正文命中词族："
                + "、".join(families)
                + "），但它没有声明任何机械断言，"
                f"也没有用 `verification_method: \"{REPO_CHECK_METHOD}\"`。"
                f"要么整条改成 `{REPO_CHECK_METHOD}`（判据全部机械可判），"
                f"要么把机械部分写进 `{MECHANICAL_CHECKS_FIELD}`，"
                "剩余模糊部分才留 `code_review`。",
            ],
        })
    return report


def render_mechanical_criteria_feedback(
    violations: List[Dict[str, Any]],
) -> str:
    """The section appended to the retry prompt (same shape as the others)."""
    if not violations:
        return ""
    lines = ["### 机械可判的判据没有写成机械断言"]
    for violation in violations:
        lines.append(
            f"  - {violation['id']}「{violation.get('title', '')}」"
            + "".join(
                f"\n      · {issue}" for issue in violation.get("issues", [])
            )
        )
    lines.append(
        "  （这些判据的答案由 git 与文件系统直接给出，不需要模型。"
        f"写成 `{REPO_CHECK_METHOD}` 的 `checks`，或把机械部分写进 "
        f"`{MECHANICAL_CHECKS_FIELD}`；框架会自己跑它们，"
        "判定因此可复跑、可跨轮复用。）"
    )
    return "\n".join(lines)


def annotate_plan(
    plan_data: Any,
    violations: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Write the gap onto the plan (in place) and return it as findings.

    **Annotation, not rejection** — and that is the repo's own rule, not a
    softer version of it: a criterion that stayed prose is still
    **runnable** (a ``code_review`` answers it, just expensively), so
    blocking the plan would trade a slow round for a failed one. The same
    reasoning is why a ``ci_entry`` shape violation is annotated rather
    than rejected (:func:`verification_plan_completeness.annotate_plan`),
    and why an ``api_test`` schema violation — which makes the point
    **guaranteed** FAILED — is rejected instead.

    So the gap is written onto the plan where an operator can see it, and
    the generator is told about it on every regeneration attempt. What the
    annotation buys is that a plan whose round was slow says **why**: the
    criterion that should have been mechanical was not.
    """
    if not isinstance(plan_data, dict):
        return []
    findings = [
        {
            "id": violation.get("id", ""),
            "title": violation.get("title", ""),
            "issues": list(violation.get("issues", [])),
        }
        for violation in (violations or [])
    ]
    if findings:
        plan_data[GAP_FIELD] = {"violations": findings}
    else:
        plan_data.pop(GAP_FIELD, None)
    return findings
