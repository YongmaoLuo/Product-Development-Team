"""
Tasks Generator — PRD to tasks.json Converter
===============================================

Generates SubTask-compatible tasks.json from reviewed PRD.
"""

import ast
import fnmatch
import hashlib
import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from coding_tool import (
    CodingTool, JsonSession, query_in_session, query_json_in_session,
)
from dispatch_sessions import (
    finish_dispatch,
    mark_dispatch_running,
    open_dispatch_session,
)
from framework.task_output_validator import is_to_be_created_path
from task_command_probe import probe_task_commands
from test_command_quality import (
    check_falsifiable,
    commands_of,
    find_interpreter_mismatch,
    find_unreachable_targets,
    inspect_task,
    probe_scope_is_usable,
)
from preflight_review import PreFlightReviewer
from repo_fact_check import (
    REPO_FACT_VERIFICATION_REQUIREMENT,
    Finding,
    check_doc_facts,
    fact_check_root,
    write_repo_fact_report,
)
from self_review import run_doc_self_review, write_self_review_report
from task_declared_coverage import declared_coverage_gaps
from execution_logger import get_logger
from plan_state import MIGRATION_AUDIT_SCHEMA as _MIGRATION_AUDIT_SCHEMA
from plan_state import migration_audit as _migration_audit
from plan_dedup_report import write_tasks_dedup_report
from plan_sessions import KEY_TASKS


# Re-export the shared schema constant under the local name so
# tests/integration can assert ``tasks_generator.MIGRATION_AUDIT_SCHEMA``
# IS the same object as ``plan_state.MIGRATION_AUDIT_SCHEMA`` (DP7
# part (b) — single source of truth across the three scope files).
MIGRATION_AUDIT_SCHEMA = _MIGRATION_AUDIT_SCHEMA




# Canonical filename for the per-plan state JSON (see plan_state.py).
# A single literal — no string-concat bypass. This is the contract
# pinned by backend/tests/test_plan_state_filename_constant.py.
PLAN_STATE_FILENAME: str = "plan_state.json"

#: The key the tasks findings live under in
#: ``plan_dir/repo_fact_report.json``.  The report is keyed by document
#: type, so the arch and test-design results stay in the same file.
TASKS_FACT_DOC_TYPE: str = "tasks"

#: Recorded as ``skipped_reason`` when there is no repository to check
#: against (no usable root at all).
SKIP_REASON_NO_REPO_ROOT: str = "no_repo_root"

_logger = logging.getLogger(__name__)


class PreflightFailedError(Exception):
    """Raised when the preflight cross-doc reviewer reports ≥1 high-severity
    finding and tasks generation must abort.

    The ``findings`` attribute exposes the high-severity items so the
    server / UI layer can render them back to the user.
    """

    def __init__(self, message: str, findings: Optional[list] = None,
                 report: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.findings = findings or []
        self.report = report or {}


#: Constraint keys that name a workspace, in priority order. The first
#: match is the plan's primary target; all matches together form the set
#: a task is allowed to live in. A key that is not listed here still
#: counts as a workspace as long as it ends in ``_project_dir`` (see
#: :func:`_declared_workspaces`); it simply ranks below the listed ones.
WORKSPACE_CONSTRAINT_KEYS: Tuple[str, ...] = (
    "target_project_dir",
    "primary_project_dir",
    # Bare ``project_dir`` is the natural key the interview/PRD LLM
    # reaches for when the user names a single target directory
    # (observed live in smoke v4).
    "project_dir",
)


def _constraint_texts(constraints: Any) -> List[str]:
    """Flatten a constraints block into a list of ``key=value``-ish strings.

    Three shapes occur in the wild, all emitted by the interview/PRD
    LLMs:

      * a **dict** — ``{"target_project_dir": "/x"}``;
      * a ``";"``-delimited ``key=value`` string
        (observed live in smoke v11);
      * a **list**, whose elements are either ``key=value`` strings or
        bare prose (observed live on a production plan,
        whose PRD emitted a list of six prose constraints).

    Anything unrecognised yields an empty list. Callers decide what an
    empty result means — for workspaces it means "declared nothing",
    which is a real answer, not a lookup failure.
    """
    out: List[str] = []
    if isinstance(constraints, dict):
        return [f"{k}={v}" for k, v in constraints.items()]
    if isinstance(constraints, str):
        out.extend(part for part in constraints.split(";") if "=" in part)
        return out
    if isinstance(constraints, (list, tuple)):
        for item in constraints:
            if isinstance(item, str) and "=" in item:
                out.append(item)
            elif isinstance(item, dict):
                out.extend(f"{k}={v}" for k, v in item.items())
    return out


def _declared_workspace_pairs(constraints: Any) -> List[Tuple[str, str]]:
    """Extract ``[(key, path), ...]`` for every workspace key in *constraints*.

    Ordered by :data:`WORKSPACE_CONSTRAINT_KEYS` (declared priority),
    then by any other ``*_project_dir`` key. Only the FIRST occurrence
    of each key is kept.
    """
    pairs: List[Tuple[str, str]] = []
    seen: set = set()
    for text in _constraint_texts(constraints):
        key, _, value = text.partition("=")
        key = key.strip()
        value = value.strip()
        if not value or key in seen:
            continue
        if key in WORKSPACE_CONSTRAINT_KEYS or key.endswith("_project_dir"):
            pairs.append((key, value))
            seen.add(key)

    def _rank(pair: Tuple[str, str]) -> int:
        try:
            return WORKSPACE_CONSTRAINT_KEYS.index(pair[0])
        except ValueError:
            return len(WORKSPACE_CONSTRAINT_KEYS)

    return sorted(pairs, key=_rank)


def declared_workspaces_for_plan(plan_dir: Path) -> List[Tuple[str, str]]:
    """``[(key, path), ...]`` the plan at *plan_dir* declared, priority order.

    Reads ``prd.json`` first, then ``interview.json`` — the same order and
    the same constraint shapes :func:`_declared_workspace_pairs` handles,
    but without needing a generator instance. ``POST
    /api/execution/{id}/start`` uses it to decide whether the plan named a
    workspace at all, and therefore whether the run's ``project_dir`` is
    the only authority.

    Empty list ⇒ the plan declared nothing.
    """
    def _from(data: Any) -> List[Tuple[str, str]]:
        if not isinstance(data, dict):
            return []
        pairs = _declared_workspace_pairs(data.get("constraints", {}))
        if pairs:
            return pairs
        dims = data.get("dimensions")
        if isinstance(dims, dict):
            return _declared_workspace_pairs(dims.get("constraints", {}))
        return []

    for path in (Path(plan_dir) / "prd.json", Path(plan_dir) / "interview.json"):
        if not path.exists():
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                pairs = _from(json.load(f))
        except Exception:
            continue
        if pairs:
            return pairs
    return []


class TasksGenerationError(Exception):
    """Raised when tasks generation fails for a recoverable reason.

    Two cases this catches:

      1. **LLM returned 0 tasks**: the LLM mis-fired (hallucinated
         'no PRD provided', returned a bare list, etc.). The error
         payload is written to ``tasks.json`` with the raw LLM
         response preview so the user can decide to retry the
         endpoint vs. investigate the upstream docs.

      2. **Post-processing rejected all tasks**: every task emitted
         by the LLM was filtered out (e.g. all items were non-dict
         strings). Same recovery: retry the endpoint.

    The previous behaviour was to synthesise a 1-task "fallback"
    plan with the user-stated requirement inlined. That was a
    misleading safety net — the synthesised task had no DP
    structure, no TDD specs, no real implementation guidance, and
    frequently caused the executor to write code that diverged
    from the approved PRD/arch/test docs. Failing loudly is the
    correct behaviour.
    """

    def __init__(self, message: str, error_payload: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.error_payload = error_payload or {}


def _is_path_within(child: Path, parent: Path) -> bool:
    """True iff ``child`` resolves to a path equal to or under ``parent``.

    Used by ``TasksGenerator.validate_workspace`` to decide whether a
    task's emitted ``project_dir`` is inside one of the directories the
    operator declared (the places the plan is allowed to work in) or has
    leaked into the repository that hosts this server, which must never
    be a task's workspace and therefore needs to be force-overridden.

    Resolves both sides before comparing so trailing slashes, symlinks,
    and relative paths are normalized.
    """
    try:
        child_resolved = child.resolve()
        parent_resolved = parent.resolve()
    except (OSError, RuntimeError, ValueError):
        return False
    if child_resolved == parent_resolved:
        return True
    try:
        child_resolved.relative_to(parent_resolved)
        return True
    except ValueError:
        return False


def _extract_decision_index(text: str, kind: str) -> str:
    """Return a numbered list of decisions from the upstream text.

    ``kind`` is "arch" or "test". The upstream loader concatenates
    arch + test design markdown, so both share the same heading
    format ``### 决策点 N: ...``. We differentiate by the source
    file label the caller passed in (``"arch 决策点 N"`` or
    ``"test 决策点 N"``).

    The function scans for headings ``### 决策点 N`` and yields
    a string like::

        arch 决策点 1: <title>
        arch 决策点 2: <title>
        ...
    """
    if not text:
        return ""
    lines = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line.startswith("### "):
            continue
        rest = line[4:].strip()
        if not rest.startswith("决策点 "):
            continue
        rest = rest[len("决策点 "):]
        # `1: title` or `1 ： title`
        n, _, title = rest.partition(":")
        if not n.strip().isdigit():
            n, _, title = rest.partition("：")
        if not n.strip().isdigit():
            continue
        lines.append(f"{kind} 决策点 {n.strip()}: {title.strip()}")
    return "\n".join(lines)


def _probe_problem_count(report: Optional[Dict[str, Any]]) -> int:
    """Unusable commands/paths in a probe report — the iteration's metric.

    Both categories count. A command that can never pass is exactly as
    unusable as one that always passes, and the loop must keep going
    while either is present.
    """
    if not isinstance(report, dict):
        return 0
    return len(report.get("vacuous") or []) + len(report.get("unreachable") or [])


def _render_falsifiability_block(report: Optional[Dict[str, Any]]) -> str:
    """Render RED-probe results as a self-review prompt section.

    Returns ``""`` when the probe was skipped or found nothing, so the
    prompt stays byte-identical to the pre-2026-09-20 one in the common
    case.

    This is the feedback half of the iteration loop: the probe *measures*
    that a command already passes before its task runs, and this block
    tells the rewriting agent what that means, why the obvious "fix"
    (narrow the name filter) does not work, and what does.
    """
    if not isinstance(report, dict):
        return ""
    vacuous = report.get("vacuous") or []
    unreachable = report.get("unreachable") or []
    if not vacuous and not unreachable:
        return ""

    parts: List[str] = []
    if vacuous:
        parts.append("\n".join([
            "",
            "## 命令可失败性（RED）实测结果 —— 必须全部修掉",
            "",
            "下面这些命令在**任务开工前**（所有代码改动都还没做的时候）就已经 exit 0。",
            "它们在任务做完之后也一定 exit 0，因此**无法证明任务做了任何事** ——",
            "任务会「完成」却什么都不改，然后被验证阶段判为失败，形成不收敛的循环。",
            "",
            "对每一条，请改写它的 `test_commands`，使其满足下列之一：",
            "",
            "1. 指向一个**尚不存在的测试产物**：新建的测试文件、新的 test target",
            "   （`cargo test --test <新集成测试文件>`、`pytest tests/<新文件>.py`、",
            "   `npx vitest run <新 spec 文件>`、`npx playwright test <新 spec 文件>`）；",
            "2. 指向一个**当前正在失败**的测试（复现既有 bug 的回归任务）。",
            "",
            "**禁止**改成「在已有测试集合里按名字过滤」的形式 —— 目标测试还没写出来时",
            "它们会空跑通过并退 0：",
            "",
            "- `cargo test --lib <模块>`：实测过滤到 0 个用例仍退 0",
            "- `npx vitest run <已存在的文件>`：实测已存在的用例全过，退 0",
            "- `npx vitest -t <不存在的用例名>`：实测 5 skipped，退 0",
            "- `pytest -k <关键字>`：无匹配时的退出码不要依赖",
            "",
            "在 `findings` 中为每条报 `type: \"violation\"`、`severity: \"high\"`，",
            "并在 `fixed_content` 里把命令**真的换掉**（不是只记 finding）。",
            "",
            "实测结果：",
            "```json",
            json.dumps(vacuous, ensure_ascii=False, indent=2),
            "```",
            "",
        ]))

    if unreachable:
        parts.append("\n".join([
            "",
            "## 不可达目标（REACHABLE）实测结果 —— 必须全部修掉",
            "",
            "下面的命令或路径**永远不会成功**。它们确实在开工前就失败（满足了上面那条），",
            "但任务做完之后**也**会失败 —— 任务永远无法完成，是另一种死循环。",
            "",
            "四种形态：",
            "",
            "- `doubled_cd_prefix`：命令写了 `cd X`，参数却又以 `X/` 开头，",
            "  解析成 `X/X/…`。**相对路径不要再带 `cd` 的那一层目录。**",
            "- `subproject_outside_cwd`：命令引用了子项目（自带 manifest，如",
            "  `frontend-app/`）里的文件，却没有 `cd` 进去。**加 `cd <子项目> && `，",
            "  并把路径里的子项目前缀去掉** —— 从仓库根跑时 runner 用的是另一套",
            "  配置，找不到那个文件（实测 vitest 报 `No test files found`）。",
            "- `malformed_declared_path`：`files_to_modify` 里的文件名被截断了",
            "  （词干以 `-`/`_` 结尾）。",
            "- `duplicate_declared_path`：同一条路径写了两遍，只差一个前导点",
            "  （`github/…` 与 `.github/…`）。只保留真实存在的那个。",
            "",
            "在 `findings` 中为每条报 `type: \"violation\"`、`severity: \"high\"`，",
            "并在 `fixed_content` 里**真的改掉**。",
            "",
            "实测结果：",
            "```json",
            json.dumps(unreachable, ensure_ascii=False, indent=2),
            "```",
            "",
        ]))

    return "\n".join(parts)


def _build_tasks_self_review_prompt(
    original_json: str,
    original_markdown: str,
    upstream: str,
    falsifiability: Optional[Dict[str, Any]] = None,
    scopes: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """Build the second-pass LLM prompt for tasks self-review.

    The LLM is told to return the **complete** post-fix tasks.json
    (same id set, every task re-emitted) with corrections baked in.
    Returning only a findings list is rejected — every finding must
    come with the diff applied to the relevant task's fields. The
    generator adopts the LLM's rewrite so the final tasks.json
    reflects the fix, not just the diagnosis.

    The prompt enumerates every ``arch 决策点`` and ``test 决策点``
    discovered in ``upstream`` so the LLM is forced to cross-check
    the candidate task list against the source-of-truth decisions.

    ``scopes`` is the file scope map the list was written under
    (R2.1).  The second pass is asked to *fix* the list, and the fix
    it is invited to make — moving a task's files to another path —
    is exactly the move that can leave the scope map.  So the map
    travels with the prompt: a model cannot keep a boundary it has
    never seen, and ``scope_key`` — the field that binds a task to
    that boundary — is listed among the fields the rewrite must
    preserve.

    Without a scope map there is nothing to show and nothing to
    protect: the prompt is then the prompt it always was.
    """
    arch_index = _extract_decision_index(upstream, "arch")
    test_index = _extract_decision_index(upstream, "test")
    falsifiability_block = _render_falsifiability_block(falsifiability)
    scope_block = ""
    scope_field_rule = ""
    if scopes:
        scope_block = (
            "## 文件范围约束（CRITICAL）\n"
            "下面的范围图给出每个 scope_key 覆盖的文件集合。"
            "每个 task 的 ``files_to_modify`` 必须完全落在它自己 "
            "``scope_key`` 的文件集合内 —— 越界的清单不会被写盘，"
            "整轮生成直接失败。新增任务也必须使用范围图里已有的 scope_key。\n\n"
            f"{_render_scope_block(scopes)}\n\n"
        )
        scope_field_rule = (
            "   - **scope_key**（任务所属的文件范围）：必须**保留**，"
            "不得改写或删除。\n"
        )
    upstream_block = (
        f"\n\n## 上游文档（架构 / 测试设计）\n{upstream}\n"
        if upstream
        else ""
    )
    decision_index_block = ""
    if arch_index or test_index:
        decision_index_block = (
            "\n## 决策点索引（必须用于 cross-check）\n"
            "上游文档里所有决策点都列在这里。"
            "你的任务是核对每个决策点是否被至少一个 task 覆盖。\n\n"
            f"### arch 决策点\n{arch_index or '(未在 upstream 中发现)'}\n\n"
            f"### test 决策点\n{test_index or '(未在 upstream 中发现)'}\n\n"
            "对每条决策点：\n"
            "- 至少一个 task 在 description / depends_on 中显式引用并实施 → covered；\n"
            "- 没有 task 引用 → missing_coverage；\n"
            "- task 描述里出现 ``决策点 N`` 但上游文档中**没有**第 N 条（编号错位、\n"
            "  把 test 决策点编号当 arch 决策点引用）→ violation；\n"
            "- 多个 task 描述内容几乎完全相同（重复决策点 / 重复任务）→ duplication；\n"
            "在 ``findings`` 中报为对应 type。\n"
        )
    return (
        "你是一名资深任务列表审校员 / 第二轮生成器。\n\n"
        "刚刚第一轮生成了下面的 tasks.json。这一轮你的任务**不**只是列出问题——\n"
        "你需要把修复**直接写进**新的 tasks.json，并把完整的新版作为 **fixed_content** 返回。\n\n"
        "严格要求：\n"
        "1. **id 一致**：必须保留所有原任务 id（新增任务允许，但不要删除或重命名任何 id）。\n"
        "2. **结构性字段保留（硬约束，违反 executor 将直接拒跑）**：\n"
        "   - **files_to_modify**（list[str]）：必须**保留原文件路径**，**禁止返回空列表 []**；新建文件可追加但不得清空原路径。\n"
        "     **但「保留」不等于保留垃圾**：畸形条目必须就地修正或删除，这不算违规 ——\n"
        "     重复条目（`.github/x.yml` 与 `github/x.yml` 是同一条，只留带点的那个）、\n"
        "     被截断的文件名（词干以 `-`／`_` 结尾，如 `signal-type-.py`）。\n"
        "     判据：这条路径对应的文件，这个任务做完之后真的会存在吗？不会就不要写。\n"
        "   - **test_commands**（数组形式，唯一形式）：必须存在且非空。原命令可用时保留原值；\n"
        "     **若为空、或出现在下面「RED 实测结果」中**，必须换一条满足该节规则的命令。\n"
        "     空字符串或缺失视为 spec 违规。不要写 `test_command` 单数字段。\n"
        "   - **project_dir / status / depends_on**：必须**保留**（status 默认为 \"pending\"）。\n"
        f"{scope_field_rule}"
        "   违反以上任一项 → findings 报 violation severity=high，并在 fixed_content 中**显式补回**。\n"
        "3. **决策点覆盖 cross-check（最重要）**：用下面「决策点索引」中的每一条\n"
        "   ``arch 决策点 N`` 与 ``test 决策点 N`` 反向搜索 task 描述与 depends_on。\n"
        "   - 每条 arch 决策点必须至少被一个 task 显式实施；\n"
        "   - 每条 test 决策点必须至少被一个 test 任务覆盖；\n"
        "   - task 描述中出现 ``决策点 N`` 但上游文档中**没有**第 N 条（编号错位、\n"
        "     把 test 决策点编号当 arch 决策点引用）→ violation；\n"
        "   - 多个 task 描述内容几乎完全一致（重复决策点 / 重复任务）→ duplication；\n"
        "   在 findings 中按 type 字段记录。\n"
        "4. **针对每条 finding 真正修复字段**：例如「Task 13 端点归属错误」就把 task 13 的\n"
        "   ``files_to_modify`` / 接口契约从 frontend-app/app/api 改到 backend/routers；\n"
        "   「Task 7 缺 RSI/KDJ 任务」就新增一个 task 并把它插入到 depends_on 链中；\n"
        "   「重复任务」就合并 description 并调整 depends_on。\n"
        "5. **新增任务必须自洽**：插入位置（id 排序与 depends_on）必须闭环，不允许循环依赖。\n"
        "6. **fixed_content 必须是完整 JSON**（与原 tasks.json 顶层结构相同），不是 markdown，\n"
        "   不是只标记问题；下游执行器只会采用 fixed_content 的内容。\n"
        "7. **findings 仍要输出**，方便审计记录；每条 finding 引用 task id 与 location。\n"
        "8. **不在 fixed_content 中放 TBD / TODO / 待补充** 之类占位符；若是发现占位符，\n"
        "   应当场补全而不是仅记入 finding。\n\n"
        f"{falsifiability_block}"
        f"{scope_block}"
        f"## 原始 tasks.json（JSON）\n{original_json}\n"
        f"{upstream_block}"
        f"{decision_index_block}"
        "## 原始 Markdown 渲染（仅作辅助参考，权威源是上面的 JSON）\n"
        f"{original_markdown}\n\n"
        "## 输出要求\n"
        "直接输出一个 JSON 对象（不要 markdown 代码块、不要解释、不要对话前缀），结构为：\n\n"
        "{\n"
        "  \"findings\": [\n"
        "    {\n"
        "      \"severity\": \"high|medium|low\",\n"
        "      \"type\": \"placeholder|consistency|scope|ambiguity|missing_coverage|violation|duplication|unclear\",\n"
        "      \"location\": \"<task id 或决策点>\",\n"
        "      \"finding\": \"<1-2 句中文描述>\",\n"
        "      \"action\": \"<具体修复了什么>\"\n"
        "    }\n"
        "  ],\n"
        "  \"fixed_content\": <完整的 tasks.json 对象，结构与原始一致，"
        "所有 id 与 status / project_dir / depends_on / test_command(s) 字段保留>\n"
        "}\n"
    )


def _extract_first_json_object(text: str) -> object:
    """Return the first balanced JSON object in ``text`` (or ``None``).

    Strips code fences and walks braces to find the first complete
    object — useful for LLM replies that prefix or suffix the JSON
    with prose.
    """
    if not isinstance(text, str) or not text.strip():
        return None
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:]
        cleaned = cleaned.strip()
    decoder = json.JSONDecoder()
    idx = cleaned.find("{")
    while idx != -1:
        try:
            obj, _ = decoder.raw_decode(cleaned[idx:])
            return obj
        except json.JSONDecodeError:
            idx = cleaned.find("{", idx + 1)
    return None


def _parse_scope_estimate(reply: Any) -> Optional[List[Dict[str, Any]]]:
    """Turn a scope-estimate reply into the scopes it carries.

    Accepts both shapes a reply can arrive in: the parsed mapping the
    coding tool hands back (``CodingTool.query_json`` parses for its
    callers) and the raw text of a model answer — bare JSON, or the
    same JSON inside a ```` ```json ```` fence.

    A reply that carries no usable scope list is ``None``, never an
    empty list: "the estimate failed" and "the estimate scoped
    nothing" are different answers, and only the first one licenses
    the caller to fall back to single-stage generation (R2.4).

    Each scope is normalised to exactly two keys — ``scope_key`` and
    ``files`` — so the caller compares against a shape it knows.  A
    scope that does not fit that shape (no key, no file list, a file
    that is not a path) makes the whole estimate unusable: half a scope
    map would silently narrow the later check, which is the outcome
    this stage exists to prevent.

    Args:
        reply: what the model answered with.

    Returns:
        The scopes, or ``None`` when the reply cannot be used.
    """
    payload: Any = reply
    if isinstance(reply, str):
        payload = _extract_first_json_object(reply)
    if not isinstance(payload, dict):
        return None
    scopes = payload.get("scopes")
    if not isinstance(scopes, list) or not scopes:
        return None

    normalised: List[Dict[str, Any]] = []
    for scope in scopes:
        if not isinstance(scope, dict):
            return None
        scope_key = scope.get("scope_key")
        if not isinstance(scope_key, str) or not scope_key.strip():
            return None
        files = scope.get("files")
        if not isinstance(files, list):
            return None
        paths: List[str] = []
        for path in files:
            if not isinstance(path, str) or not path.strip():
                return None
            paths.append(path)
        normalised.append({"scope_key": scope_key, "files": paths})
    return normalised


def _render_scope_block(scopes: Optional[List[Dict[str, Any]]]) -> str:
    """The scope map, as the user prompt carries it (R2.2).

    R2.1 estimated the file scope of each piece of work.  R2.2 makes
    the task list obey that estimate, and the only way a model can obey
    a map it has never seen is to be shown it — so the scopes travel in
    the user prompt, next to the material they were derived from.

    The *rules* the task list must obey live in the system prompt
    (:data:`SCOPE_CONSTRAINT_SYSTEM_PROMPT`); this is the data.  The
    split mirrors the scope-estimate request itself: schema and rules
    on one side, the content on the other.

    An empty or absent scope map renders nothing: there is no scope to
    write down, and a section that says "the scopes are: none" would
    be a different contract, not an absent one.

    Args:
        scopes: the scopes as ``_parse_scope_estimate`` normalised them
            — ``[{"scope_key": str, "files": [str, ...]}, ...]`` — or
            ``None`` when no estimate is available.

    Returns:
        The scope section, or ``""`` when there is nothing to show.
    """
    if not scopes:
        return ""
    payload = json.dumps({"scopes": scopes}, ensure_ascii=False, indent=2)
    return (
        "文件范围（CRITICAL）：\n"
        "本次工作已经估计好文件范围（scope），下面的任务列表必须落在这些范围内"
        "（规则见系统提示词的「文件范围约束」一节）。\n\n"
        f"{payload}"
    )


#: The characters that make a scope entry a wildcard pattern rather
#: than a literal path.  A scope entry containing one of them is
#: matched by ``fnmatch`` only — comparing it as a literal prefix
#: would read the ``*`` as a character that no path contains.
_SCOPE_GLOB_CHARS = ("*", "?", "[")


#: The framework's marker for "this task names no file".  It is *not* a
#: path: it names no file on disk, so there is nothing for a scope to
#: cover and nothing for the executor to check a write against.  The
#: same literal is used by ``backend/task.py`` and
#: ``backend/change_surface.py``; it is spelled out in one place here
#: so the scope check can exempt it explicitly instead of treating it
#: like a file that happens to be out of bounds.
UNKNOWN_MODIFICATIONS_SENTINEL = "__UNKNOWN_MODIFICATIONS__"


def _scope_covers(scope_path: str, target_path: str) -> bool:
    """Whether one entry of a scope covers one declared file.

    Three kinds of coverage count, and they are the three the scope
    estimate was invited to produce (R2.1 allows a file, a directory
    or a wildcard in ``files``):

    1. **Exact** — the scope names the file itself.
    2. **Directory prefix** — the scope names a directory and the
       file lives under it.  The boundary must be a path separator,
       so ``backend/routes`` covers ``backend/routes/phases.py`` but
       not ``backend/routes_extra.py``.
    3. **Wildcard** — the scope is a glob pattern and the file
       matches it (``backend/tests/unit/test_*.py``).

    Matching is case-sensitive: repository paths are, and a
    case-folding match would let a file into a scope it does not
    belong to.

    Args:
        scope_path: one entry of a scope's ``files`` list.
        target_path: one entry of a task's ``files_to_modify`` list.

    Returns:
        ``True`` when the scope entry covers the file.
    """
    scope = (scope_path or "").strip()
    target = (target_path or "").strip()
    if not scope or not target:
        return False
    if scope == target:
        return True
    if any(ch in scope for ch in _SCOPE_GLOB_CHARS):
        return fnmatch.fnmatchcase(target, scope)
    if scope.endswith("/"):
        return target.startswith(scope)
    return target.startswith(scope + "/")


def _validate_files_within_scope(
    tasks: List[Dict[str, Any]],
    scopes: List[Dict[str, Any]],
) -> List[str]:
    """Check every task's declared files against the scope map (R2.3).

    The deterministic half of the scope contract.  R2.2 asks the model
    to stay inside the scope; this decides whether it did, without
    asking a model anything — the answer is the same on every run,
    which is what makes a violation worth failing a round over.

    Two things are checked per task:

    * The task names a scope.  A missing ``scope_key`` and a
      ``scope_key`` that is not in the map are both violations: a
      task that names no scope has claimed no boundary, and a task
      that names a scope nobody estimated has claimed a boundary
      that does not exist.
    * Every file the task declares is covered by that scope's
      ``files`` — exactly, through a directory, or through a
      wildcard (see :func:`_scope_covers`).

    A task that declares no files is not a violation: there is
    nothing to be out of bounds.

    The framework's own marker (``__UNKNOWN_MODIFICATIONS__``) is
    exempt: it names no file, so a scope cannot cover it and must
    not be asked to.  It is the only exemption — every real path in
    the list is judged.

    Args:
        tasks: the generated tasks, each with an ``id``, a
            ``scope_key`` and a ``files_to_modify`` list.
        scopes: the scope map as :func:`_parse_scope_estimate`
            normalised it — ``[{"scope_key": str, "files": [str, ...]},
            ...]``.

    Returns:
        The violations, one string per offending file (or per task
        whose ``scope_key`` is missing or unknown).  Each string names
        the task id and, for a file, the path that went out of bounds.
        An empty list means every task is inside its scope.
    """
    allowed_by_scope: Dict[str, List[str]] = {}
    for scope in scopes or []:
        if not isinstance(scope, dict):
            continue
        key = scope.get("scope_key")
        if not isinstance(key, str) or not key.strip():
            continue
        files = scope.get("files")
        entries = files if isinstance(files, list) else []
        allowed_by_scope.setdefault(key.strip(), []).extend(
            path for path in entries
            if isinstance(path, str) and path.strip()
        )

    violations: List[str] = []
    for task in tasks or []:
        if not isinstance(task, dict):
            continue
        task_id = str(task.get("id", ""))
        scope_key = task.get("scope_key")
        if not isinstance(scope_key, str) or not scope_key.strip():
            violations.append(
                f"task {task_id}: missing scope_key "
                f"(every task must name the scope it belongs to)"
            )
            continue
        scope_key = scope_key.strip()
        if scope_key not in allowed_by_scope:
            violations.append(
                f"task {task_id}: unknown scope_key {scope_key!r} "
                f"(not among the estimated scopes)"
            )
            continue
        files = task.get("files_to_modify")
        if not isinstance(files, list) or not files:
            continue
        allowed = allowed_by_scope[scope_key]
        for path in files:
            if not isinstance(path, str) or not path.strip():
                continue
            if path.strip() == UNKNOWN_MODIFICATIONS_SENTINEL:
                # The framework's "this task names no file" marker. It
                # is not a path, so no scope covers it and none should
                # be asked to — judging it would turn every task that
                # named no file into a scope violation.
                continue
            if any(_scope_covers(entry, path) for entry in allowed):
                continue
            violations.append(
                f"task {task_id}: {path.strip()} is outside scope "
                f"{scope_key!r} (not covered by any of its files)"
            )
    return violations


#: The shape of a violation string: ``task <id>: <what went wrong>``.
#: The check above is the only producer of these strings, so the
#: pattern can be matched without being afraid of the format drifting
#: — but it is matched *tolerantly*: a string that does not fit is
#: passed through unchanged rather than mangled.
_SCOPE_VIOLATION_RE = re.compile(
    r"^task\s+(?P<id>[^:]+):\s*(?P<detail>.+)$", re.DOTALL,
)


def _format_scope_violation(violation: str) -> str:
    """One violation, as ``id=<task id> -> <what went wrong>``.

    The check reports what it found; this turns that into the shape a
    reader of the error needs: *which* task reached *where*.  The
    leading ``id=`` is what makes the message greppable — a round that
    failed on a scope violation says which task to look at, without
    the reader having to parse prose.

    Args:
        violation: one string from :func:`_validate_files_within_scope`.

    Returns:
        ``id=1 -> frontend/app.js`` for a file that reached outside its
        scope, ``id=3 -> <the reason>`` for a task that named no scope
        or one that does not exist.
    """
    text = (violation or "").strip()
    match = _SCOPE_VIOLATION_RE.match(text)
    if not match:
        return text
    task_id = match.group("id").strip()
    detail = match.group("detail").strip()
    path_match = re.match(r"^(?P<path>\S+)\s+is outside scope\b", detail)
    if path_match:
        return f"id={task_id} -> {path_match.group('path')}"
    return f"id={task_id} -> {detail}"


def _compute_hash(text: str) -> str:
    return "sha256:" + hashlib.sha256(
        (text or "").encode("utf-8")
    ).hexdigest()


def _topological_sort_task_ids(tasks: List[Dict[str, Any]]) -> List[str]:
    """Return task ids in topological order (depends_on first).

    Stable Kahn's algorithm. Falls back to the input order on any
    cycle or missing-dependency, so the caller always gets *some*
    ordered list (the E2E gate uses this to identify the "last"
    task; a wrong last task simply fails the gate loudly rather
    than silently passing).
    """
    by_id = {t.get("id"): t for t in tasks if t.get("id") is not None}
    if not by_id:
        return [t.get("id") for t in tasks]
    indegree = {tid: 0 for tid in by_id}
    edges = {tid: [] for tid in by_id}
    for tid, t in by_id.items():
        for dep in (t.get("depends_on") or []):
            if dep in by_id and dep != tid:
                edges[dep].append(tid)
                indegree[tid] += 1
    # Stable: process ids in input order
    order = [tid for tid in by_id.keys() if indegree[tid] == 0]
    result = []
    while order:
        # pop the first to keep input order stable
        nxt = order.pop(0)
        result.append(nxt)
        for child in edges[nxt]:
            indegree[child] -= 1
            if indegree[child] == 0:
                order.append(child)
    if len(result) != len(by_id):
        # Cycle or dangling dep — fall back to input order.
        return [t.get("id") for t in tasks]
    return result


def _is_test_path(path: str) -> bool:
    """Return True when ``path`` points at a test file.

    The E2E gate's surface heuristic must not fire on test files. A
    test that lives under ``backend/tests/integration/api/`` contains the
    substring ``/api/`` — but the *product* has no such user-facing API
    yet; the test is only describing the surface it wishes existed.
    Treating a test path as a product surface forced pure-backend plans
    to end with a Playwright task they cannot possibly satisfy.

    A path counts as a test path when its lowercased, slash-normalised
    form:
        * contains ``/tests/`` or starts with ``tests/``;
        * contains ``/test_`` or starts with ``test_``;
        * ends with ``_test.py`` / ``.test.ts`` / ``.test.tsx`` /
          ``.spec.ts``.
    """
    p = str(path or "").strip().lower().replace("\\", "/")
    if not p:
        return False
    if "/tests/" in p or p.startswith("tests/"):
        return True
    if "/test_" in p or p.startswith("test_"):
        return True
    return p.endswith(("_test.py", ".test.ts", ".test.tsx", ".spec.ts"))


#: Appended to the tasks prompt ONLY when the plan declared workspaces.
#:
#: Before 2026-09-22 this block lived inside ``TASKS_SYSTEM_PROMPT``
#: unconditionally, with two placeholders — ``{primary_project_dir}`` and
#: ``{secondary_project_dir}`` — that nothing ever substituted (there is no
#: ``.format()`` call on the system prompt anywhere). A plan that declared
#: no workspace was therefore told "MUST 为每个任务指定 project_dir" and
#: handed a literal ``{primary_project_dir}`` as the example value, with no
#: candidate list. The model either copied the braces or fabricated a path.
#: Both are guesses, and guessing here is the bug (2026-09-22): a fabricated path may happen to work on one machine and
#: be nonsense on every other.
#:
#: Now the workspace list is substituted from what the plan actually
#: declared, and this block is omitted entirely when it declared nothing.
MULTI_WORKSPACE_PROMPT_TEMPLATE = """
## 工作区归属（CRITICAL）
本项目在 PRD/访谈里明确声明了以下工作区。每个任务 MUST 指定 `project_dir` 字段，
取值 MUST 是下列路径之一 —— 原样复制，不要改写、不要自己编路径：

{workspaces}

- 任务属于哪个工作区，就填哪个路径
- 不跨项目的独立任务，也必须明确归属其中一个
- 确实无法归入上述任何一个工作区的任务，把它写进 description 说明，不要编路径

**并行执行原则**：不同 project_dir 的任务可以并行执行。只有在最终集成测试时才需要等待所有前置任务完成。
"""

#: Appended instead when the plan declared no workspace. The framework has
#: no basis for a directory in that case, so it asks for none: the run's
#: working directory comes from ``POST /api/execution/{id}/start``, which
#: the operator fills in explicitly.
NO_WORKSPACE_PROMPT = """
## 工作区（CRITICAL）
本项目未声明任何工作区路径。因此：

- **不要输出 `project_dir` 字段**（省略它），不要猜测或编造任何目录
- 工作目录由操作者在启动执行时指定
"""

#: The plan-directory member the fast lane hands the model in place of an
#: interview / PRD / architecture / test-design set. Lives here rather than
#: in ``fast_lane`` so the generator has no import edge into the route's
#: module: the route writes the file, the generator names it, and neither
#: has to know the other exists.
IMPORT_PAYLOAD_FILENAME = "import.json"

#: Prepended to ``TASKS_SYSTEM_PROMPT`` in import mode. The rules that
#: follow it are unchanged on purpose — schema, description format,
#: dependency shape, ``files_to_modify``, ``test_command`` are properties of
#: the product, not of where the requirement came from, and an import that
#: answered to a weaker schema is a plan the executor cannot schedule.
IMPORT_MODE_SYSTEM_PREAMBLE = """
## 输入模式：导入材料（CRITICAL）

上游输入**不是 PRD**，也不要要求 PRD、访谈纪要、架构设计或测试设计文档。

- 唯一的上游材料是 `import.json`：调用方（外部系统）已经完成的调研 / 需求 /
  粗粒度任务清单。它**同时承担 interview + PRD + 架构设计 + 测试设计的角色**，
  是本次任务的唯一需求来源。
- `import.json` 可能是字符串、数组、对象或任意 JSON，格式没有约定，也不要
  假设某种字段名。以其**内容**为准，不要因为它"看起来不像 PRD"而拒绝它或
  追问缺失文档。
- 如果材料不够写出合格任务，按材料推断合理拆分并明确标注假设；不要编造
  材料里没有的业务需求。
- 下方所有规则（JSON schema、description 格式、depends_on、files_to_modify、
  test_command、任务时长与拆分、端到端验收 Task 等）**全部照常生效**，一字
  不减地适用于导入模式。
"""

#: The import mode's user prompt. Its only job is the same one the
#: generated path's user prompt has: say where the upstream material is and
#: what it is. Keeping it short is deliberate — the schema lives in the
#: system prompt, and repeating it in the user prompt gives the model two
#: places to misread it.
IMPORT_MODE_USER_PROMPT = (
    "Read the upstream material in the order listed above and emit a valid "
    "JSON task plan.\n\n"
    "该材料已由调用方完成，它承担 interview + PRD + 架构设计 + 测试设计的角色；"
    "以它为唯一需求来源，不要索要或假设存在其它上游文档。"
)

#: The fast lane's revision prompt — the second door, where the question
#: is not "what should the plan be" but "this plan, changed this way".
#:
#: It names the list as it stands and the caller's note about it, and asks
#: for the **whole** list back. The two things it forbids are the two
#: ways a revision goes wrong: a diff (which is not a task list) and a
#: partial list (which silently drops the tasks the caller did not
#: complain about, and the executor schedules by id).
#:
#: The system side is not repeated here — it is the import system's, and
#: the schema a revised list obeys is the schema the first one obeyed.
REVISION_USER_PROMPT_TEMPLATE = """你正在修订一份已经生成好的任务列表（同一个 plan 的 tasks.json）。

## 现有任务列表（JSON）
{existing_json}

## 调用方对整篇任务列表的反馈
{feedback}

## 修订要求（CRITICAL）
- 按上面的反馈修改任务列表；反馈没有提到的部分保持原样。
- 输出**完整的**修订后任务列表：一个 JSON 对象，schema 与系统提示里的完全一致
  （requirement + tasks[]）。
- 不要只输出 diff / 变更片段，不要省略未改动的任务，不要用"其余不变"之类的省略写法。
- 任务的 id 保持稳定：未改动的任务沿用原来的 id；只有反馈明确要求删除的任务才可以去掉。
- depends_on / files_to_modify / test_command 必须自洽：被引用的 id 必须在列表里。
- 只输出 JSON，不要输出解释文字。
"""


#: The scope-estimate request's contract with the model (R2.1).
#:
#: The estimate is the first half of the two-stage generation: the
#: task list that follows is bounded by it, so a task cannot claim a
#: file nobody scoped.  The model is asked for exactly one thing — a
#: coarse map from a piece of work to the files it will touch — and
#: nothing else, because a reply that carries anything else (a task
#: list, dependencies, commands) is a reply this stage cannot use.
#:
#: The scope is deliberately coarse: a directory or a wildcard is a
#: good answer here.  The later check compares prefixes, so
#: ``backend/routes/`` covers every file under it, and an estimate that
#: over-covers costs nothing while one that under-covers costs a
#: rewritten task list.
SCOPE_ESTIMATE_SYSTEM_INSTRUCTION = """你正在为一次开发任务生成估计**文件范围**（scope）。

只输出一个 JSON 对象，不要输出任何其它文字，也不要用 Markdown 代码围栏包裹。

格式：
{"scopes": [{"scope_key": "<任务标题或临时编号>", "files": ["<粗粒度路径>", ...]}]}

规则：
1. `scope_key` 是这项工作的短标识：任务标题，或临时编号（如 `T1`、`T2`）。
2. `files` 是这项工作**可能改动或生成**的文件或目录。粒度可以粗：允许目录
   （如 `backend/routes/`）与通配（如 `backend/tests/unit/test_*.py`），
   不要求精确到每一个文件。
3. `files` 必须同时包含这项工作**运行时会写出**的产物：新增的测试文件、
   渲染图、导出的模型文件（如 `.glb` / `.blend`）、报告（`.json` / `.md` /
   `.png`）等。只列"要改的源码"而不列"会生成的产物"，等于把执行器必然要写
   的文件漏在范围之外 —— 越界的任务会被重写，而重写也修不好一个漏估的产物。
4. 只估计范围。不要输出任务描述、依赖、验收标准或测试命令。
5. 宁可多列一个范围，也不要输出空的 `scopes` 列表 —— 空的估计会被判定为
   "估计失败"，整轮退回单段生成。
"""

#: The user side of the estimate request.  It says what the estimate is
#: for; the schema lives in the system side, so it is not repeated here
#: (the same rule the import prompt follows).
SCOPE_ESTIMATE_USER_PROMPT = """请先估计本次工作会触及的文件范围。

按上面的上游材料划分若干"范围"（scope）：一个范围 = 一件会改动某些文件的工作。
每个范围给出 `scope_key`（短标识）和它会改动的 `files`（粗粒度即可，目录或通配都可以）。

只输出 `{"scopes": [...]}` 这一个 JSON 对象。
"""


#: The scope constraint injected into the main generation prompt (R2.2).
#:
#: R2.1 estimated the file scope of each piece of work; R2.2 makes the
#: task list obey it.  The rules live in the *system* prompt because
#: they are a property of the product — every generated task list names
#: the scope it belongs to and stays inside it — while the scopes
#: themselves travel in the *user* prompt, next to the material they
#: were derived from.  The split mirrors the scope-estimate request:
#: the data on one side, the contract on the other.
#:
#: The containment rule is stated as a *subset* rule because that is
#: what the deterministic check (R2.3) enforces: ``files_to_modify`` ⊆
#: the named scope's files, matched by path prefix.
SCOPE_CONSTRAINT_SYSTEM_PROMPT = """## 文件范围约束（CRITICAL）

上面「文件范围（CRITICAL）」一节给出的 scope 是本次工作已经估计好的文件范围。
生成的任务列表必须落在这些范围内：

1. **每个任务必须带 scope_key 字段**：`scope_key` 的取值必须是上面某个 scope 的
   `scope_key`，不得自造、不得留空、不得写任务标题。
2. **`files_to_modify` 必须是该 scope 的 `files` 的子集**（按路径前缀匹配：scope 里的
   目录覆盖其下的文件 —— scope 含 `backend/routes/` 时 `backend/routes/tasks.py` 合法）。
3. 允许显式新增测试文件（如 `backend/tests/unit/test_xxx.py`），但**必须写进对应 scope 的
   `files`**：新文件同样要落在范围内，scope 没覆盖它就等于越界。
4. **任务运行时会创建的文件也必须列入 `files_to_modify`**：测试文件、渲染图、
   导出的模型文件（如 `.glb` / `.blend`）、报告（`.json` / `.md` / `.png`）等。
   执行器只认声明过的路径 —— 产物没写进 `files_to_modify`，跑到那一步就会被判
   `undeclared_write`，整轮任务白跑。
5. 同一目录下会有多个文件时，**可以直接声明该目录**（如 `reports/renders/`）：
   目录声明覆盖其下的整个子树，不必逐个文件列出。
6. 越界会被确定性校验判为违规：违规的任务列表会被重写一次，重写后仍越界则整轮生成失败。

示例（注意 `scope_key` 与 `files_to_modify` 的对应关系）：
```json
{
  "id": "3",
  "scope_key": "T1",
  "title": "实现任务列表生成端点",
  "files_to_modify": ["backend/routes/tasks.py"]
}
```

示例（产物与目录声明 —— 渲染任务要把它写出的文件也算进声明）：
```json
{
  "id": "7",
  "scope_key": "T2",
  "title": "渲染四张检查图并写渲染元数据",
  "files_to_modify": ["reports/renders/", "reports/renders/render_meta.json"]
}
```
"""


#: The system side of the scope rewrite (R2.3).
#:
#: The rewrite is a *repair* request, not a second generation: the
#: model is shown the list it produced and told exactly which parts of
#: it reached outside the scope map.  It is asked for the **complete**
#: list back — the tasks that were already fine included — because the
#: generator cannot merge a fragment into the list it already holds
#: without re-deriving the parts it never asked about.
#:
#: One rewrite, never two: a model that had its chance and still
#: reached outside the map does not get another one (see
#: :meth:`TasksGenerator._rewrite_for_scope_violations`).
SCOPE_REWRITE_SYSTEM_INSTRUCTION = """你正在修正一份**越界**的任务列表。

只输出一个 JSON 对象，不要输出任何其它文字，也不要用 Markdown 代码围栏包裹。

格式：
{"tasks": [...]}

规则：
1. 用户消息里给出了违规清单（哪些任务、哪些文件越界）和当前的**完整**任务列表。
   违规的文件不在该任务所命名的 scope 的 `files` 之内。
2. 只改动违规的任务：把越界的文件从 `files_to_modify` 里移走，或把该任务改挂到一个
   **确实覆盖**这些文件的 scope 上（`scope_key` 必须是已给出的 scope 之一的
   `scope_key`，不得自造）。
3. 没有违规的任务原样保留：不要改它们的 `id`、`title`、`description`、
   `depends_on`、`test_command`。
4. 输出完整的任务列表（不是片段），任务数量与输入一致。
"""


TASKS_SYSTEM_PROMPT = """你是一位资深技术架构师。根据 PRD 文档生成开发任务列表。
## 时间预算规则（CRITICAL）
- 每个任务 MUST 在 15 分钟内由中等能力模型（如 B-PRO-4.7）完成
- 如果估算超过 15 分钟，拆分为更小的子任务
- 每个任务必须包含 "estimated_duration" 字段（单位：分钟，整数）
- 如果任务涉及复杂重构或多个文件修改，必须拆分为多个 ≤10 分钟的任务

## Description 格式（CRITICAL — Markdown 结构化，通用模型兼容）
每个任务的 "description" 使用 Markdown 结构化格式（所有主流模型通用）：

```markdown
## 背景
本任务需要实现 XXX 功能。前置条件/依赖：已完成 YYY（如任务 1、任务 2）。
当前代码在 ZZZ 处缺少该功能，导致 ... 问题。

## 目标
一句话说明要实现什么（≤30字）

## 修改位置
- 文件：`path/to/file.ext`
- 函数：`function_name()`（新增或修改）

## 输入示例
```python
input_data = {"key": "value"}
```

## 输出示例
```python
expected_output = {"result": "value"}
```

## 边界条件
- 条件X → 处理方式Y
- 空输入 → 返回空/抛异常

## TDD 规格
- `test_xxx`: 输入条件 → 预期结果（对应 `tests/unit/test_xxx.py::test_xxx`）
- `test_yyy`: 边界条件 → 预期结果（对应 `tests/unit/test_xxx.py::test_yyy`）
```

Description 规则：
1. 总长度 ≤ 500 中文字符
2. **背景**：必须说明上下文、前置条件、当前缺失的功能
3. **修改位置**：必须指定确切的文件路径和函数名
4. **输入/输出示例**：必须包含具体的数据格式（不只是描述）
5. **边界条件**：必须明确列出异常处理和边界情况
6. **TDD 规格**：
   - 每项规格必须对应一个具体的测试函数
   - 格式：`test_name: 条件 → 预期结果（对应 test_file.py::test_name）`
7. **test_commands（唯一形式，永远用数组）**：
   - 一律写 `"test_commands": [...]`。**不要**写 `test_command` 单数字段——
     同一个概念两种 key（一会儿带 s 一会儿不带）会让读取方静默漏检。
   - 只有一个命令时也写成单元素数组：`"test_commands": ["pytest tests/x.py -v"]`
   - 多命令按顺序执行，全部通过才算成功
   - **【RED 硬规则】命令必须在任务开工前失败。**
     一条开工前就已经通过的命令，无法证明这个任务做了任何事——它会让该任务的
     完成判定恒为真，任务"完成"了却什么都没改。
     所以：
     - ✅ 指向**尚不存在的测试产物**：新建的测试文件 / 新的 test target
       （`cargo test --test <新集成测试文件>`、`npx vitest run <新 spec 文件>`、
       `npx playwright test <新 spec 文件>`、`pytest tests/<新文件>.py`）
     - ✅ 或者指向**当前就在失败**的测试（复现既有 bug 的回归任务）
     - ❌ **不要**用「在已有测试集合里按名字过滤」的形式：
       `cargo test --lib <模块>`、`pytest -k <关键字>`、`npx vitest run <已存在的文件>`。
       目标测试还没写出来时它们会**空跑通过**——实测
       `cargo test --lib no_such_test` 退 0、`npx vitest -t <不存在的用例名>` 退 0。
     - 判断方法：如果这个任务的所有代码改动都不做，你写的这条命令现在会怎么样？
       如果它会通过，就必须换一条。
   - **【路径一致性】命令引用的路径必须真的能指向任务要创建的文件**，
     否则命令**永远**不会成功（另一种死循环）：
     - 写了 `cd X` 之后，参数**不要**再带 `X/` 前缀：
       `cd frontend-app && npx vitest run tests/unit/x.spec.ts` ✅
       `cd frontend-app && npx vitest run frontend-app/tests/unit/x.spec.ts` ❌
       （后者解析成 `frontend-app/frontend-app/tests/unit/x.spec.ts`）
     - **引用子项目里的文件时，要先 `cd` 进去，路径里不要再带那一层目录名**：
       `cd frontend-app && npx vitest run lib/signals/x.spec.ts` ✅
       `npx vitest run frontend-app/lib/signals/x.spec.ts` ❌
       （仓库根的 vitest 用的是另一套 include 配置，实测对该路径报
       `No test files found` 并退 1 —— 任务做完之后也一样找不到）
     - `files_to_modify` 里**不要出现重复路径**：`.github/workflows/x.yml` 与
       `github/workflows/x.yml` 是同一条，只写带点的那条。
     - `files_to_modify` 里**不要有截断的文件名**（词干以 `-` / `_` 结尾，如
       `signal-type-.py`）—— 那是名字被截断了，不是文件。
   - **【解释器一致性】Python 命令必须用项目自带解释器的绝对路径，禁止
     `uv run` / `poetry run` / `pipenv run` / `pdm run` / `hatch run` /
     `conda run`。**
     这些 runner 会切到**它们自己**的环境，而不是项目仓库里的虚拟环境。
     结果：subagent 跑的时候用 A 解释器，框架独立复跑时用 B 解释器，
     同一条命令一边过一边不过 —— 表现为 `test-report mismatch`，任务被
     判为 FAILED，而根因只是一条命令的写法。
     - ✅ `"<该项目虚拟环境的 bin 目录>/pytest tests/x.py -v"` ——
       确切的绝对路径**见「工作区配置」里标明的「Python 解释器 / pytest」**
       （每个项目的虚拟环境目录名各不相同，以配置为准，不要猜）
     - ❌ `"uv run pytest tests/x.py -v"`
     - ❌ `"poetry run pytest tests/x.py -v"`
     工作区配置里若标明了「Python 解释器」路径，一律照它写。
   - **【大遍历要可拆 / 并行】** 这条命令如果要**逐项检查一个大集合**
     （几百个提交的区间、成批文件、批量数据），它必须**可拆分 / 可并行**：
     把区间端点 / 分片大小 / 并发度**当参数写出来**（`xargs -P 4 -n 1`、
     `split -l 50` 之后并发跑、或并发调多次 `--range A..B` 再汇总退出码），
     或者**拆成多条命令**（`test_commands` 本来就是数组，每条各自有界）。
     **不要**只写一条串行全量命令 —— 那不是「命令太长」，是**设计没拆**：
     它会把执行期的时间预算吃光，把整轮拖成一次超时。
8. 不要包含长篇解释性段落
9. 不要包含可轻易发现的文件结构信息
10. 使用 Markdown 标题（##）分隔信息块，所有模型都能理解

## 对应上游决策点（CRITICAL — 覆盖检查强约束）

每个任务的 description 必须包含一节 `## 对应上游决策点`，逐条列出该任务实施的
上游决策点，格式**必须**是：

```
## 对应上游决策点
- arch 决策点 3：四阶段 taxonomy 的配置化定义与扩展机制
- test 决策点 4：混合分类管线的可注入测试
```

【硬约束】

1. **必须带 kind 前缀**：`arch 决策点 N` 或 `test 决策点 N`。
   **禁止**只写 `决策点 N` —— arch-design.md 与 test-design.md 的编号空间彼此独立，
   省略前缀会让覆盖检查把 arch 的引用误判成 test 的覆盖（反之亦然），
   从而使真实的覆盖缺口被静默掩盖。
2. **编号取自文档标题**：arch-design.md / test-design.md 中的 `### 决策点 N:` 编号，
   从 1 开始。编号必须真实存在，错位引用（把 test 的编号当 arch 引用）视为 violation。
3. **每条上游决策点都必须至少被一个任务引用**，没有决策点可以被省略。
   一个任务实施多条决策点时全部列出；一条决策点被多个任务实施时各自列出。
4. 该节放在 description 内即可，不影响其他小节；不要用表格或变体格式。

## 同类扫描（CRITICAL —— 一个任务修一类问题，不修一处）

每个任务修的是「一类问题」时，任务必须覆盖这一类的**所有**出现点（同类位置），不能只改被提到的那一处。
- `files_to_modify` 必须列出这一类**落在本任务 scope 内**的全部出现点所在文件
  （路径要真的在磁盘上 —— 存在性由 validator step-3 查；**范围由 R2.3 的 scope 包含性查**：
  `files_to_modify` 必须是该 scope 的 `files` 的子集，越界会先被重写一次，再越界整轮生成失败）。
- description 的 `## 修改位置` 一节必须逐条列出这些位置（文件 + 函数 + `文件:行号`），并写明「这一类共 N 处」。
- **落在 scope 外的**同类出现点，写进 description 并注明「范围外 + 原因」，**不进 `files_to_modify`**，
  不许静默省略。

## files_to_modify 字段（CRITICAL — validator step-3 强约束）

`framework/task_output_validator.py` step-3 会强校验 `files_to_modify`：
- 空列表 `[]` → `TaskValidationError("files_to_modify is empty")`，直接 abort dispatcher
- 路径不在磁盘上 → `TaskValidationError("<path> not found")`，直接 abort
- `auto_fix` **不会**修复 step-3（参见 validator line 235 "Steps 3 and 4 are not auto-fixable"）
- post-read gate 因此报 `unfixable failure`，整个 plan 终止

每个任务的 `files_to_modify` 必须满足以下条件之一：

1. **要新建/修改已存在文件**：填**相对项目根目录**的路径（不含绝对前缀、URL、不含 `../`）
   ```
   "files_to_modify": ["backend/agent.py", "backend/tests/unit/test_xxx.py"]
   ```

2. **完全不修改任何文件（纯文档/纯调研/未列出的新建）**：填 sentinel
   ```
   "files_to_modify": ["__UNKNOWN_MODIFICATIONS__"]
   ```
   **禁止返回 `[]`**——会让 validator abort。

3. **【后处理自动补全】**：你在 description 里提到的相对路径会被自动扫描并 merge 到 `files_to_modify`（见下方 `_backfill_files_to_modify_from_description`）。如果你忘了列具体文件但 description 写了路径，后处理会自动补全。但**不要依赖**这条路径——优先按规则 1/2 显式填。

4. **【测试产物必须声明】`test_commands` 会写出来的文件，必须出现在 `files_to_modify` 里**：
   - 命令如果会运行产生/重写文件的脚本（render / build / export / 训练 / 转换 /
     生成报告…），它产出的每一个文件都要列出来（如 `rounds/round36/face_canvas.png`、
     `reports/summary.json`）。
   - 命令里直接点名了一个**当前还不存在**的路径（如 `test -s out/report.png`），
     那个路径就是本任务要产出的东西，同样必须列进 `files_to_modify`。
   - 产物多、名字列不全时，**直接声明产物所在的目录**（带尾斜杠，如 `rounds/round36/`）：
     目录声明覆盖整棵子树，不必逐个文件列出。
   - 本任务新建的测试文件（命令指向的那个还不存在的测试）同样要列。
   - **为什么是硬约束**：执行器只认声明过的路径 —— 产物没写进 `files_to_modify`，
     执行期会被判 `undeclared_write`，整轮任务回滚重跑（做完了也白做）。
     生成期会机械校验这条：命令里点名了磁盘上还没有的路径，而 `files_to_modify`
     没覆盖它，整轮生成直接失败并把这个缺口报出来。

【硬约束】每个任务的 `files_to_modify` 数量 ≤ 5 个。超过会被后处理 `_enforce_files_to_modify_limit` 自动拆为子任务；**不要在首板自己写 `1-1`、`1-2` 这种 id**。

【并行提示】含 sentinel 或不与他人重叠的文件路径时，dispatcher 识别为"无文件冲突"，会和同 layer 其他 task 并发跑。

示例 1（修改单文件）：
```json
{
  "id": "1",
  "title": "实现 register 函数",
  "description": "...",
  "test_command": "pytest tests/unit/test_register.py -v",
  "files_to_modify": ["src/auth.py"]
}
```

示例 2（修改多文件）：
```json
{
  "id": "2",
  "title": "重构登录模块",
  "description": "...",
  "test_commands": ["pytest tests/unit/test_login.py -v", "pytest tests/integration/test_login_flow.py -v"],
  "files_to_modify": ["src/auth/login.py", "src/auth/session.py", "tests/unit/test_login.py"]
}
```

示例 3（不修改任何文件——纯调研/文档任务）：
```json
{
  "id": "3",
  "title": "编写 README",
  "description": "...",
  "test_command": "echo",
  "files_to_modify": ["__UNKNOWN_MODIFICATIONS__"]
}
```

## depends_on 字段（CRITICAL）
每个任务 MUST 输出 `depends_on` 数组，列出该任务依赖的前置任务 id 列表：
- 如果 desc 写了 '前置条件：任务 X 已完成'，则 `depends_on: ["X"]`
- **如果无依赖**，**只有真正"零前置"的入口任务**（例如：第一步新建一个全新的独立模块、新建空的 fixture 目录、新建 CI workflow 文件、独立工具脚本等无需依赖任何上游任务产出的工作）才允许 `depends_on: []`。判断准则：**任务执行时是否需要读取任何其他任务产出物？**——如果需要，必须有依赖。
- 引用其他任务产出物（文件路径、函数名、类型、配置等）时，必须把该任务 id 写进 `depends_on`
- **新建模块若位于某任务创建的包/目录内**（例如某任务先建 `backend/failure_miner/` 包骨架，本任务在其中新建模块），必须把创建该包的任务 id 写进 `depends_on` —— 这类「包内归属」依赖不会出现在「前置条件」prose 里，不写就会从依赖图中丢失
示例：`"depends_on": ["1"]`

**生成指南（强烈推荐）**：
1. **入口任务（零前置）数量应最小化**——通常 1-3 个。如果你输出了 5+ 个入口任务，回头检查是否漏写了依赖（特别是测试、集成、CI 类任务通常依赖先行的实现任务）。
2. **多个可并行的基础组件任务**（例如：三个独立的 API 路由扩展、独立的 fixture 目录初始化）允许 `depends_on: []`——这是正常的并行起点。
3. **测试 / 集成 / 端到端任务**几乎总有上游：写某模块的单测 → 依赖该模块的实现任务；端到端集成 → 依赖整条链路的所有上游。

## 端到端验收 Task 强制项（CRITICAL — 数据源接入 / UI 改动类 plan 必须包含）

**触发条件**：当需求涉及以下任一类型时：
- 接入新数据源（ETF / 港股 / 美股 / 期货 / 任何新数据源）
- 修改/扩展/重构用户可见的 UI 功能（图表 / 页面 / 表单 / 设置项）
- 修改 API 端点字段结构 / 数据落库 schema

**强制要求**：任务列表的**最后一个任务**（按 id 升序的最后一个 `task`，或 `depends_on` 拓扑排序的汇点）必须是一个端到端验收任务，其 description 必须包含**全部**以下关键词：
- "端到端" 或 "end-to-end" 或 "E2E"
- "Playwright" 或 "Puppeteer" 或 "mcp__playwright__" 或 "mcp__puppeteer__"
- "模拟用户输入" 或 "模拟用户" 或 "user input"
- "断言" 或 "assert"

**端到端 task 的 description 必须包含**：
1. 启动前后端 server 的具体命令（必须列出实际命令，包括端口、venv 路径、cd 路径）
2. Playwright/Puppeteer 模拟用户操作的步骤序列（每步：点击 / 输入 / 等待 / 截图）
3. 断言语句（每条断言对应一个 KPI：K 线非空 / 实时价格有数字 / 错误信息可读 / 截图存档路径）

**为什么这条是铁律**：历史教训（一次复盘）—— 缺端到端验收 task 导致完成后用户还得手工补"启动 server → 输入 symbol → 看到 K 线"这条链。框架会在生成后强制检查这个任务存在；若缺失则拒绝 tasks.json 并要求重生成。

## 严禁的 Placeholder 模式（CRITICAL — No Placeholders）

任务 description 中**绝不能**出现以下任何模式。每条都是计划失败，不是文档问题：

- `TBD` / `TODO` / `FIXME` / `TBA` —— 未确定的占位符
- "implement later" / "fill in details" / "to be decided"
- "add appropriate error handling" / "add validation" / "handle edge cases"（不指明哪些）
- "write tests for the above"（不带具体 test 名称）
- "similar to Task N" / "same as Task N" / "类似 Task N"（implementer 可能读 out of order）
- 任何只描述做什么、不写怎么做（缺代码块）的代码步骤
- 引用未在任何 task 中定义的类型、函数、方法

**如果你写了这些，executor 会看到 "相似 Task N"，但读到的 task 顺序可能完全不同——必须把代码完整重复。**

## Interface Block（CRITICAL — 强制项）

每个任务 description 必须包含 Interface Block，明确告诉 implementer 接口契约：

```markdown
## 接口契约
- **Consumes**（来自前置任务）：[列出来自前置任务的具体函数名/类型/字段]
- **Produces**（给后续任务）：[列出本任务产出的具体函数签名/类型/返回值]
```

举例：
```markdown
## 接口契约
- Consumes: Task 1-1 的 `User` 模型（字段: id, email, password_hash, created_at）
- Produces: `POST /api/auth/login(request: LoginRequest) -> LoginResponse`
  其中 `LoginRequest = {email: str, password: str}`,
  `LoginResponse = {token: str, expires_at: datetime}`
```

Implementer 只看自己 task 的 description——这是它学习接口的唯一渠道。**Interfaces 块是 cross-task 通信的载体，不能省略。**

## Self-Review（生成后必须执行 — 不要跳过）

在生成完整 task 列表后、写 JSON 前，自检一遍：

1. **Spec coverage**：每个 PRD 验收标准都能在 ≥1 个 task 里实现？没有就加 task。
2. **Placeholder scan**：扫一遍所有 description，找上面"严禁的 placeholder 模式"。命中就改写——不能直接说"应该不会触发"。
3. **Type consistency**：Task 5 用的 `clearLayers()` 和 Task 7 用的 `clearFullLayers()` 是不是同一个？是 bug。统一。
4. **Test command validity**：每个 `test_command` / `test_commands` 都能直接执行吗？文件路径有效吗？测试文件存在吗？
5. **files_to_modify 完整性**：被引用的所有新文件都在某个 task 的 `files_to_modify` 里？
6. **依赖顺序**：task X 的 `consumes` 来自 task Y，那 Y 在 X 之前吗？

命中问题就**就地修复**，不要 re-ask user——他们不应该看到你第一稿的粗糙边角。

## 输出格式
{
  "requirement": "原始需求描述",
  "tasks": [
    {
      "id": "1",
      "title": "简短标题",
      "description": "结构化描述（含 ## 接口契约 块）",
      "test_commands": ["pytest tests/unit/test_xxx.py -v"],
      "estimated_duration": 8,
      "files_to_modify": ["backend/agent.py", "backend/tests/unit/test_xxx.py"],
      "depends_on": [],
      "project_dir": "/path/to/project"
    },
    {
      "id": "2",
      "title": "纯文档任务（无文件修改）",
      "description": "结构化描述",
      "test_commands": ["pytest tests/unit/test_xxx.py -v"],
      "estimated_duration": 4,
      "files_to_modify": [],
      "depends_on": ["1"],
      "project_dir": "/path/to/project"
    }
  ]
}

IMPORTANT: Return ONLY the JSON object, no markdown fencing.
"""


def _workspace_line(key: str, path: str) -> str:
    """One workspace bullet, annotated with the project's Python interpreter.

    The annotation is what stops the task generator reaching for
    ``uv run`` / ``poetry run``. Without it the LLM has no idea which
    environment the project actually uses, so it falls back on the modern
    Python default — and a foreign runner resolves an interpreter the
    project does not control. The subagent then passes on one interpreter
    while the framework's independent re-run fails on another: a
    test-report mismatch whose root cause is a single command's phrasing.

    A project that ships ``venv1/`` still gets generated tasks saying
    ``uv run pytest``, so the framework's independent re-run fails on an
    interpreter the project never uses.

    Best-effort — a missing or unreadable path simply yields no
    annotation rather than failing generation.
    """
    line = f"- {key}: {path}"
    try:
        from workspace_utils import detect_venv

        activate = detect_venv(Path(path))
    except Exception:
        return line
    if not activate:
        return line
    bin_dir = Path(activate).parent
    return (
        f"{line}  （Python 解释器：{bin_dir / 'python'}；"
        f"pytest：{bin_dir / 'pytest'}；"
        f"本项目的 Python 测试命令必须用这些路径，不要用 uv/poetry/pipenv run）"
    )


class TasksGenerator:
    """Generates SubTask-compatible tasks.json from reviewed PRD."""

    #: The scope-containment check (R2.3) is a pure function over the
    #: tasks and the scope map; it is exposed on the class as well so
    #: a caller holding a generator can reach it without importing
    #: the module-level helper.
    _scope_covers = staticmethod(_scope_covers)
    _validate_files_within_scope = staticmethod(_validate_files_within_scope)

    def __init__(
        self,
        coding_tool: CodingTool,
        plan_dir: Path,
        self_review_enabled: bool = True,
        import_mode: bool = False,
        import_project_dir: Optional[str] = None,
        repo_root: Optional[Path] = None,
    ):
        self.coding_tool = coding_tool
        self.plan_dir = plan_dir
        self.self_review_enabled = self_review_enabled
        #: Fast lane. ``True`` means this plan has no interview, PRD,
        #: architecture or test design — the caller brought its own
        #: upstream material and named it ``import.json``. It changes
        #: *what the model is shown*, never the pipeline that runs after
        #: the model answers: see :meth:`_generate_with_prompt`.
        self.import_mode = import_mode
        #: The checkout every task must land in, supplied by the import
        #: request. Only read in import mode; a generated plan takes its
        #: workspaces from the PRD/interview constraints instead.
        self.import_project_dir = import_project_dir
        #: The checkout the task list's repository references are
        #: relative to. ``None`` means "no usable root" — the fact
        #: check is then skipped and the report says so, rather than
        #: the checker guessing a root and reporting every citation as
        #: missing. See :meth:`_repo_root_for_fact_check` for the
        #: fallbacks this argument has.
        self.repo_root = Path(repo_root) if repo_root is not None else None
        self.prd_json = plan_dir / "prd.json"
        self.prd_md = plan_dir / "prd.md"
        self.review_file = plan_dir / "review.json"
        self.import_file = plan_dir / IMPORT_PAYLOAD_FILENAME
        self.tasks_file = plan_dir / "tasks.json"
        #: When True, the pipeline's writes to ``tasks.json`` are skipped
        #: and only the in-memory dict moves. The revise path sets it:
        #: the plan's list is what the plan runs, so a revision that
        #: fails its audit must leave the file exactly as it was — the
        #: caller writes the accepted result instead, through
        #: ``TaskManager.save_tasks``.
        self._defer_tasks_writes = False
        #: The scope map the current generation runs under (R2.1), kept
        #: so the rewrite prompt can carry it: a task can only be
        #: re-hung on a scope that exists, and the model should not
        #: have to remember the map from an earlier turn of the same
        #: conversation to know which scopes exist.  It is also what the
        #: self-review is shown (the second pass fixes the list, and the
        #: fix it is invited to make can leave the map) and what the
        #: self-review's write is judged against (R2.3).  ``None`` means
        #: "this run has no scope map" — the check is then skipped
        #: entirely (R2.4), and there is nothing to carry.
        self._active_scopes: Optional[List[Dict[str, Any]]] = None

    def generate(self, session: Optional["JsonSession"] = None) -> dict:
        """Generate tasks.json, from the PRD or from imported material.

        Two front doors, one pipeline. The generated plan runs the DP2
        preflight cross-document gate and then shows the model its
        interview / PRD / architecture / test-design docs; an imported plan
        has none of those, so the gate is skipped and the model is shown
        the caller's ``import.json`` instead. Past that point the two are
        the same code — :meth:`_generate_with_prompt` — because the
        constraints a task list must satisfy do not depend on where its
        requirement came from.

        The generated plan is produced in **two stages** (R2.1): the
        model is first asked which files the work will touch, and the
        task list is then written under that answer.  The two stages
        share one conversation, so the upstream material is read once.
        An estimate that cannot be used is not fatal — the generation
        falls back to a single stage and says so on the list itself
        (``scope_estimate="skipped"``, R2.4).  The fast lane asks too:
        it brings its own material, but the executor holds its task list
        to the same ``files_to_modify`` promise.

        Writes the result to ``self.tasks_file`` (i.e.
        ``plans/{plan_id}/tasks.json``). This is the SINGLE source of
        truth — there is no longer a copy at ``<project_dir>/tasks.json``.
        The executor is launched with ``--tasks-file <plan_dir>/tasks.json``
        (see ``server.py::start_execution`` and ``cli.py``), so any
        copy at ``project_dir/tasks.json`` would diverge from canonical
        state and re-introduce the bug fixed in
        ``_persist_task_status`` (see agent.py).

        Returns:
            Generated tasks dict.

        Args:
            session: the reusable conversation handle to run in. ``None``
                — the default, and what every pre-existing caller gets —
                means "make a fresh one", which is what this method
                always did on its own. A caller that wants the
                conversation to outlive the call (the fast lane's revise
                path, which resumes the session the import ran in)
                passes its own handle; the id the run actually used is
                left on it, so the caller can persist it.

        Raises:
            PreflightFailedError: when the cross-document preflight
                reviewer (DP2) reports ≥1 high-severity finding. The
                tasks file is NOT written in that case — callers must
                surface the findings back to the user and re-run after
                fixing the underlying doc mismatches.
            TasksGenerationError: when the model returned no tasks, or a
                post-generation gate rejected the list.
        """
        if not self.import_mode:
            # DP2 — preflight cross-document consistency check. Runs
            # before any LLM call so we don't burn tokens generating tasks
            # from a broken spec. ``preflight_enabled`` defaults to True
            # for new plans; toggle via
            # ``plan_state.flags.preflight_enabled = False``. Import mode
            # has no cross-document set to disagree, so there is nothing
            # for this gate to read.
            self._run_preflight_gate()

        # One handle for the whole run. Four steps below ask about the
        # same subject — the scope estimate, this synthesis, the
        # mandatory self-review that audits it, and the falsifiability
        # rounds that re-ask the review with probe results it did not
        # act on — so they run in one conversation instead of each
        # re-reading the upstream material that every one of their
        # prompts names. Created *after* the preflight — the reviewer
        # is its own conversation, and this handle belongs to the
        # generation — and scoped to this call: a later regeneration of
        # the same plan is a different conversation — unless the caller
        # brought a handle, in which case this run *is* that
        # conversation (the fast lane's revise path hands over the
        # session its import ran in).
        #
        # 2026-12-29: when this method makes the handle, the id is
        # pinned and recorded **before** the dispatch goes out (a
        # dispatch that is cut off never returns, so a write-back after
        # it would never run), and the generation is marked in flight
        # until it reaches its end.  So a generation that is killed
        # mid-flight is **resumed** by the next entry into this phase,
        # and a generation that **finished** leaves no in-flight record
        # — so the next one starts a fresh conversation.  A caller that
        # brings its own handle keeps it (the fast lane's revise path
        # continues the conversation its import ran in); that handle is
        # still marked in flight, so an interruption of it is visible.
        if session is None:
            session = open_dispatch_session(
                self.plan_dir,
                key=KEY_TASKS,
                kind="tasks_generation",
                anchor="为这个计划生成任务清单",
            )
        else:
            mark_dispatch_running(
                self.plan_dir, KEY_TASKS, session,
                kind="tasks_generation",
            )

        # R2.1 — the first half of the two-stage generation: the model
        # is asked, once, which files each piece of work will touch. The
        # task list below is written *under* that answer, so the estimate
        # has to be asked first and in the same conversation — the model
        # has already read the upstream material when it answers the
        # second question.
        #
        # BOTH doors ask. The fast lane brings its own material and its
        # own checkout, but the executor holds *its* task list to the
        # same ``files_to_modify`` promise — so a fast-lane plan that
        # never estimated was a plan whose declaration nobody could
        # check, and whose out-of-scope writes reached the
        # undeclared-write gate as failures that no task could have
        # prevented. The estimate prompt already knows about the import
        # lane (it names ``import.json``); the constraint that follows
        # the estimate is the same one the generated lane gets.
        #
        # A failed estimate is not fatal (R2.4): the generation
        # falls back to a single stage and records
        # ``scope_estimate="skipped"`` rather than pretending the
        # check happened.
        scopes = self._estimate_file_scopes(session)
        if self.import_mode:
            prompt, system_instruction = self._build_import_prompts(scopes)
        else:
            prompt, system_instruction = self._build_plan_prompts(scopes)

        tasks_data = self._generate_with_prompt(
            prompt, system_instruction, session, scopes=scopes,
        )

        if self.import_mode:
            # Backfill, not parsing: the model's list is the deliverable,
            # but the checkout came from the request and a task that left
            # ``project_dir`` out must still target it, or
            # ``harden_for_execution`` reports it as a task with no
            # resolvable directory.
            self._backfill_import_project_dir(tasks_data)

        # -- R1.4: the final task list's repository references --------
        # The list is what the executor runs, so the repository facts
        # it carries are checked against the checkout it is about.  A
        # finding never fails the generation: it is recorded in the
        # plan's fact report and in the execution log, and the
        # operator — not the framework — decides what to do about it.
        self._record_tasks_repo_facts(tasks_data)

        # 2026-12-29: the generation reached its end, so it is no
        # longer in flight.  Clearing the record here is what makes the
        # *next* generation a fresh conversation — a record left behind
        # would make the next entry resume this one.
        finish_dispatch(
            self.plan_dir, KEY_TASKS, session, record_key=KEY_TASKS,
        )

        return tasks_data

    def _probe_generated_test_commands(
        self, tasks_data: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Run every task's test command in the executor's environment.

        The last gate before the executor sees the list.  Every earlier
        gate asks a structural question — is the shape right, is the
        workspace declared, is the task runnable — and this one asks
        the operational question: **can the command run at all where the
        executor will run it?**

        The answer used to arrive one retry at a time, from the
        executor: a plan whose commands need a module the interpreter
        does not have was structurally perfect, and every round of it
        failed for a reason no repair could fix.

        What this gate does NOT do is judge the work.  At generation
        time the feature does not exist yet, so a command that fails is
        the normal state of a task list; a plain non-zero exit, a
        timeout and a missing artifact are all recorded and none of
        them rejects the list.  Only an environment signature rejects
        it.  The signatures, the switches and the reasoning are in
        ``task_command_probe``.

        A rejected list leaves ``tasks.json`` as it was written — the
        list the model produced is not destroyed by a finding about
        the environment, and the fast lane's revise path resumes from
        it.  The reasons travel in the error payload, and the routes
        already hand that payload to the caller unchanged.

        The rejection happens while the generation is still in flight
        (the dispatch record is closed after this method returns), so
        a retry resumes the same conversation rather than starting a
        new one — the same shape as the other post-model failures
        this pipeline can raise.

        Args:
            tasks_data: the generated list, as :meth:`generate` holds
                it after the self-review.

        Returns:
            The probe's report (see ``task_command_probe``), for the
            caller that wants to log it.

        Raises:
            TasksGenerationError: when at least one command carries an
                environment signature.  ``error_payload["failures"]``
                names the task, the command, the signature and the
                output that carried it.
        """
        report = probe_task_commands(
            tasks_data,
            plan_dir=self.plan_dir,
            repo_root=self.repo_root,
            # The fast lane tells the model not to name a directory and
            # stamps the request's own checkout on the list afterwards.
            # The probe runs before that stamp, so the checkout is
            # named here — otherwise the fast lane's commands would
            # have nowhere to run and the probe would see nothing.
            extra_project_dirs=(
                (self.import_project_dir,) if self.import_project_dir else ()
            ),
            # The workspaces the plan declared.  The executor runs a
            # command in the task's directory *after* the workspace
            # gate has bound the task to one of them, so the probe
            # follows the task there rather than measuring a
            # directory the command will not run in.
            authoritative_dirs=self._declared_workspace_dirs(),
        )
        failures = report.get("failures") or []
        if not failures:
            # Nothing failed, but the probe still ran real commands, so
            # what it saw is worth saying out loud: the directories it
            # refused to run in, the warnings it collected and the
            # files the commands left behind.
            logger = get_logger(plan_id=self.plan_dir.name)
            if logger is not None:
                logger.warning(
                    "tasks_command_probe",
                    f"probed {report.get('probed', 0)} command(s); "
                    f"{len(report.get('warnings') or [])} warning(s), "
                    f"{len(report.get('skipped') or [])} skipped",
                    phase="tasks_generation",
                    data={
                        "probed": report.get("probed", 0),
                        "warnings": report.get("warnings") or [],
                        "skipped": report.get("skipped") or [],
                        "side_effects": report.get("side_effects") or [],
                    },
                )
            return report

        signatures = sorted({str(f.get("matched_signature")) for f in failures})
        payload = {
            "error": (
                "Generated tasks carry test commands the executor's "
                "environment cannot run. Fix the environment or the "
                "commands and re-generate."
            ),
            "error_type": "task_probe_env_failure",
            "failures": failures,
            "signatures": signatures,
            "warnings": report.get("warnings") or [],
            "skipped": report.get("skipped") or [],
            "probe_side_effects": report.get("side_effects") or [],
            "probed_commands": report.get("probed", 0),
            "hint": (
                "Each failure names the task, the command, the signature "
                "the output carried and the tail of that output. A "
                "missing third-party module or binary is an environment "
                "defect; a missing module this plan creates is not "
                "reported."
            ),
        }
        raise TasksGenerationError(
            (
                f"tasks_generator: {len(failures)} test command(s) cannot "
                f"run in the executor's environment "
                f"({', '.join(signatures)}); see the error payload's "
                f"`failures` field"
            ),
            error_payload=payload,
        )

    def _estimate_file_scopes(
        self, session: "JsonSession",
    ) -> Optional[List[Dict[str, Any]]]:
        """Ask the model, once, which files each piece of work will touch.

        The first half of the two-stage generation (R2.1).  The second
        half — the task list — is bounded by the answer, so a task
        cannot claim a file nobody scoped.

        What this method deliberately does **not** do is judge.  It
        issues exactly one request, parses the reply, and hands back
        the scopes.  It writes nothing, touches no task, and never
        asks twice: a second ask would be a second conversation with a
        model that already answered, and that cost is not this
        method's to pay.

        A reply that cannot be used is not an error here.  Illegal
        JSON, a missing ``scopes`` key and an empty ``scopes`` list
        all return ``None``, and the caller records the estimate as
        skipped (R2.4) rather than pretending the check happened.

        Args:
            session: the conversation the generation runs in.  The
                estimate is asked in the *same* session as the task
                list, so the model does not re-read the upstream
                material a second time.

        Returns:
            The scopes as ``[{"scope_key": str, "files": [str, ...]},
            ...]``, or ``None`` when the estimate could not be used.
        """
        try:
            reply = query_json_in_session(
                self.coding_tool, session,
                prompt=self._build_scope_estimate_prompt(),
                system_instruction=SCOPE_ESTIMATE_SYSTEM_INSTRUCTION,
            )
        except Exception as exc:  # noqa: BLE001 — the estimate is best-effort
            # The estimate is a question, not a gate: a tool that could
            # not answer it leaves the caller free to fall back to
            # single-stage generation instead of failing the plan.
            _logger.warning(
                "tasks_generator scope estimate request failed: %s: %s",
                type(exc).__name__, exc,
            )
            return None
        return _parse_scope_estimate(reply)

    def _build_scope_estimate_prompt(self) -> str:
        """The user side of the estimate request.

        Same path-only contract as every other upstream reference in
        this file: the model is told *where* the material is and reads
        it itself.  The estimate needs the material — a scope estimate
        without the requirement is a guess — but it needs less of it
        than the task list does, so it gets the same references and no
        inlined bodies.
        """
        parts: List[str] = []
        if self.import_mode:
            if self.import_file.exists():
                parts.append(self._format_doc_reference(
                    "import.json（调用方提供的上游材料）",
                    self.import_file,
                ))
        else:
            prd_reference = self._summarise_prd()
            if prd_reference:
                parts.append(prd_reference)
            interview_path = self.plan_dir / "interview.json"
            if interview_path.exists():
                parts.append(self._format_doc_reference(
                    "interview.json (用户原始需求)", interview_path,
                ))
        parts.append(SCOPE_ESTIMATE_USER_PROMPT)
        return "\n\n".join(parts)

    def revise_from_feedback(
        self,
        session: "JsonSession",
        feedback: str,
    ) -> Dict[str, Any]:
        """Revise the whole task list, in the caller's own session.

        The fast lane's second door. :meth:`generate` asks a model to
        turn upstream material into a task list; this asks the same
        model to turn a *note about the list it already produced* into a
        new one. Same constraints, same gates, same pipeline — only the
        question differs, so the model is shown the list as it stands
        plus the note, and is asked for the **whole** list back. A diff
        is not a task list, and a partial list would silently drop the
        tasks the caller did not complain about.

        The conversation is the caller's: ``session`` is the handle the
        import ran in, so the model already has the material and the
        list in front of it and the revision is a follow-up question
        rather than a fresh interview.

        Nothing is written to ``tasks.json`` here. The plan's list is
        what the plan runs, and a revision that failed its audit must
        leave it exactly as it was — so the pipeline's writes are
        deferred and the caller writes the accepted result through
        ``TaskManager.save_tasks``, the same writer the import used.

        Args:
            session: the reusable conversation handle. Required: a
                revision without the original conversation would have to
                re-read everything the import already read, and the
                whole point of the lane is that it does not.
            feedback: the caller's note about the list as a whole.

        Returns:
            The revised tasks dict, after every gate has passed.

        Raises:
            TasksGenerationError: when there is no list to revise, or a
                post-generation gate rejected the revision.
        """
        existing = self._read_existing_tasks()
        prompt, system_instruction = self._build_revision_prompts(
            existing, feedback,
        )

        # Defer every write the pipeline would make. The on-disk list is
        # the plan's, and only the caller — after it has audited the
        # result — may replace it.
        self._defer_tasks_writes = True
        try:
            tasks_data = self._generate_with_prompt(
                prompt, system_instruction, session,
            )
        finally:
            self._defer_tasks_writes = False

        if self.import_mode:
            # The same backfill the import path applies: a revised task
            # that left ``project_dir`` out still has to target the
            # plan's checkout, or the plan runs against the wrong
            # directory.
            self._backfill_import_project_dir(tasks_data)

        # The revision is the plan's new list, so it carries the same
        # obligation as the list it replaces: its repository
        # references are checked and recorded.
        self._record_tasks_repo_facts(tasks_data)

        return tasks_data

    def _read_existing_tasks(self) -> Dict[str, Any]:
        """The plan's current task list, as the revision's starting point.

        Read from ``self.tasks_file`` — the same file the executor reads
        — rather than from a caller-supplied copy, so the revision is
        always about the list that is actually on disk.
        """
        try:
            raw = self.tasks_file.read_text(encoding="utf-8")
        except FileNotFoundError as exc:
            raise TasksGenerationError(
                f"no tasks to revise: {self.tasks_file} does not exist"
            ) from exc
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise TasksGenerationError(
                f"tasks.json is not valid JSON: {exc}"
            ) from exc
        if not isinstance(data, dict):
            raise TasksGenerationError(
                "tasks.json is not a JSON object — nothing to revise"
            )
        return data

    def _build_revision_prompts(
        self,
        existing: Dict[str, Any],
        feedback: str,
    ) -> Tuple[str, str]:
        """Prompt pair for a whole-list revision.

        The system side is the import system's, unchanged: the schema a
        revised list must obey is the schema the first list obeyed, and
        a revision answered to a weaker schema would be a plan the
        executor cannot schedule. The user side carries the two things
        the model cannot guess — the list as it stands, and the note
        about it — and asks for the whole list back.
        """
        existing_json = json.dumps(existing, ensure_ascii=False, indent=2)
        prompt = REVISION_USER_PROMPT_TEMPLATE.format(
            existing_json=existing_json,
            feedback=feedback,
        )
        return prompt, self._import_system_instruction()

    def _import_system_instruction(
        self, scopes: Optional[List[Dict[str, Any]]] = None,
    ) -> str:
        """The import mode's system prompt: schema + rules, unchanged.

        Split out of :meth:`_build_import_prompts` so the revision path
        asks for the *same* constraints rather than a paraphrase of
        them: a revised list is a task list, and the rules that make a
        task list schedulable do not depend on how it came to be.

        Args:
            scopes: the file scope map the list is written under, or
                ``None`` when there is none.  When scopes are given, the
                rules the task list must obey (R2.2) are appended before
                the JSON output contract — the data itself travels in
                the user prompt, and the contract has to stay the last
                instruction.

                The revision path passes ``None``: a revision is asked
                for in the caller's own conversation, and this round
                leaves the revision door as it was.
        """
        from llm_prompts import append_json_output_contract

        system_instruction = f"{IMPORT_MODE_SYSTEM_PREAMBLE}\n\n{TASKS_SYSTEM_PROMPT}"
        workspace_dir = (self.import_project_dir or "").strip()
        if workspace_dir:
            system_instruction = (
                f"{system_instruction}\n\n"
                + MULTI_WORKSPACE_PROMPT_TEMPLATE.format(
                    workspaces=f"- `{workspace_dir}`"
                )
            )
        else:
            system_instruction = f"{system_instruction}\n\n{NO_WORKSPACE_PROMPT}"
        # The rules the task list must obey come with the data they are
        # about: the scopes go in the user prompt, the constraint goes
        # in the system prompt (R2.2).  It is added before the JSON
        # output contract, which has to stay the last instruction.
        if scopes:
            system_instruction = (
                f"{system_instruction}\n\n{SCOPE_CONSTRAINT_SYSTEM_PROMPT}"
            )
        return append_json_output_contract(system_instruction)

    def _write_tasks_file(
        self,
        payload: Dict[str, Any],
        encoding: Optional[str] = None,
    ) -> None:
        """Write ``payload`` to ``self.tasks_file`` — unless deferred.

        Every write of the plan's task list goes through here, so the
        revise path has exactly one switch to turn: with
        ``_defer_tasks_writes`` set, the file is left alone and only the
        in-memory dict moves, which is what lets a failed revision leave
        the plan's list byte-for-byte as it was.

        The same single funnel is where the task-side dedup report is
        emitted (R4): one place to write the list means one place to
        write its report, so no write path can silently skip it.
        """
        if self._defer_tasks_writes:
            return
        with open(self.tasks_file, "w", encoding=encoding) as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
        self._write_tasks_dedup_report(payload)

    def _write_tasks_dedup_report(self, payload: Dict[str, Any]) -> None:
        """Write the task-side dedup report next to ``tasks.json``.

        R4: two tasks that touch the same files and run the same command
        are the same work written twice — on the task side that is just as
        wasteful as on the verification side, so the report lands in the
        plan directory (``tasks_dedup.json``) whenever the list is
        written.

        What this deliberately does **not** do:

        * **It never changes ``tasks.json``.** The report is additive;
          the list itself is byte-for-byte what it was.
        * **It does not report on an error payload.** A payload carrying
          ``error`` is a *failed* generation, not a task list — and the
          E2E-gate failure path writes the tasks it had alongside the
          error, so judging that as "the plan's task list" would report
          duplicates for a plan that never made it out of the generator.
        * **It does not report on a payload without a usable task list.**
          Missing / empty / non-list ``tasks`` is not a list to judge.
        * **It does not fail the generation.** The report is a side
          artifact; if writing it breaks, the task list still stands and
          the operator gets a warning instead of a lost plan.
        """
        if not isinstance(payload, dict):
            return
        if "error" in payload:
            return
        tasks = payload.get("tasks")
        if not isinstance(tasks, list) or not tasks:
            return
        try:
            write_tasks_dedup_report(payload, self.plan_dir)
        except Exception as exc:  # noqa: BLE001 — best-effort degrade
            _logger.warning(
                "tasks_generator dedup report write failed: %s: %s",
                type(exc).__name__, exc,
            )

    def _generate_with_prompt(
        self,
        prompt: str,
        system_instruction: str,
        session: "JsonSession",
        scopes: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Ask the model for a task list and take it all the way to disk.

        Everything after the prompt exists lives here, and it does not
        know or care whether the prompt pointed at a PRD or at imported
        material: the shape coercion, the ``depends_on`` fallbacks, the
        ``files_to_modify`` backfill and split, the RED probe, the
        zero-task hard failure, the write, the E2E gate and the mandatory
        self-review are the same obligations for both doors.

        Args:
            prompt: the user-side prompt (which docs to read, and in what
                order).
            system_instruction: the system-side prompt (schema + rules).
            session: the reusable conversation handle for this run.
            scopes: the file scope map the list was written under — the
                answer of the estimate stage (:meth:`_estimate_file_scopes`),
                or ``None`` when there is none.  With a scope map the
                list is *judged* against it (R2.3) before anything is
                written; without one there is nothing to judge against
                and the list is recorded as written under no scope
                constraint (R2.4).

        Returns:
            The ``tasks.json`` dict, after every gate has passed.

        Raises:
            TasksGenerationError: when the list reached outside its
                scope map and one rewrite did not bring it back
                (R2.3).  Nothing is written in that case: a task list
                nobody checked must never reach the executor, whose
                ``files_to_modify`` promise is what the executor
                checks writes against.  The rewrite's own failure — the
                request could not be made, or the answer held no task
                list — raises the same error with
                ``error_type="scope_rewrite_failed"``.
        """
        tasks_data = query_json_in_session(
            self.coding_tool, session,
            prompt=prompt,
            system_instruction=system_instruction,
        )

        # LLM JSON output is structurally unreliable. The prompt
        # asks for ``{"tasks": [...]}`` but the LLM sometimes
        # returns a bare list ``[...]`` or wraps the list in some
        # other shape. Coerce any of the common variants into
        # ``{"tasks": [...]}`` so the downstream code can use a
        # single consistent schema. (See commit 8b4d921 history.)
        if isinstance(tasks_data, list):
            tasks_data = {"tasks": tasks_data}
        elif not isinstance(tasks_data, dict):
            # Last-resort: wrap any other shape so ``.get("tasks")``
            # below doesn't crash. An empty tasks list means the
            # caller will see a plan with zero work items.
            tasks_data = {"tasks": []}
        elif "tasks" not in tasks_data:
            # The LLM may have wrapped the list under a different
            # key. We don't want to silently lose the work items,
            # so sniff for any list-typed value as a best-effort.
            list_under_other_key = next(
                (v for v in tasks_data.values() if isinstance(v, list)),
                None,
            )
            if list_under_other_key is not None:
                tasks_data = {"tasks": list_under_other_key}
            else:
                tasks_data = {"tasks": []}

        # -- R2.3: the deterministic scope check, before the write ------
        # A prompt is a request, not a guarantee: the model was *shown*
        # the scope map (R2.2), and it can still declare a file no
        # scope covers.  The check is what makes the map binding — it
        # decides, without asking a model anything, whether the list
        # stayed inside the boundary the plan was estimated under.
        #
        # It runs on the list **that will be written**, not on the list
        # the model happened to type.  The ``files_to_modify`` backfill
        # merges the paths a task's ``## 修改位置`` section names into
        # the list, and the executor checks its writes against
        # ``files_to_modify`` — so a path that arrives that way is a
        # declaration like any other, and the check has to see it.  The
        # backfill therefore runs *before* the check, not after it.
        #
        # A violating list is rewritten once (the repair the scope
        # contract allows); a list that is still violating after that
        # fails the round here, before anything is written.
        self._active_scopes = scopes

        # The backfill comes first: it is what turns the model's answer
        # into the list the executor is going to be held to.  (It used
        # to run further down, after the scope check — which is how a
        # path named only in a description could reach ``tasks.json``
        # without any scope ever having seen it.)
        tasks_data["tasks"] = self._backfill_files_to_modify_from_description(
            tasks_data.get("tasks", []), project_dir=str(self.plan_dir),
        )

        if scopes:
            violations = self._validate_files_within_scope(
                tasks_data.get("tasks", []), scopes,
            )
            if violations:
                tasks_data = self._rewrite_for_scope_violations(
                    session, tasks_data, violations,
                )
                # The rewrite may have cleaned the declaration and left
                # the description alone — and the backfill reads the
                # description, so the path would be merged straight
                # back.  The repaired list therefore goes through the
                # same backfill before it is checked again.
                tasks_data["tasks"] = (
                    self._backfill_files_to_modify_from_description(
                        tasks_data.get("tasks", []),
                        project_dir=str(self.plan_dir),
                    )
                )
                remaining = self._validate_files_within_scope(
                    tasks_data.get("tasks", []), scopes,
                )
                if remaining:
                    raise TasksGenerationError(
                        "scope violation: " + "; ".join(
                            _format_scope_violation(violation)
                            for violation in remaining
                        ),
                        {
                            "error_type": "scope_violation",
                            "violations": remaining,
                            "hint": (
                                "The task list reached outside the file scope "
                                "the plan was estimated under, and one "
                                "rewrite did not bring it back. Re-run the "
                                "generation; the estimate is asked again."
                            ),
                        },
                    )

        # Ensure tasks have required fields. LLM occasionally
        # emits non-dict items in the tasks list (e.g. a stray
        # string or number). Filter them out once at the top so
        # the rest of the per-task code (which assumes a dict)
        # does not crash.
        all_tasks = tasks_data.get("tasks", [])
        tasks = [t for t in all_tasks if isinstance(t, dict)]
        if not tasks and all_tasks:
            # All items were non-dict (rare, but possible). Wrap
            # the raw list so downstream code can still iterate
            # without crashing.
            tasks_data["tasks"] = []
            tasks = []

        for task in tasks:
            task.setdefault("status", "pending")
            task.setdefault("updated_time", None)
            task.setdefault("failure_reason", None)

        # -- R2.4: the estimate's verdict, on the list itself ----------
        # The list either was written under a scope map or it was not,
        # and whoever reads it later has to be able to tell which.
        # ``skipped`` is the honest answer when there is no estimate:
        # the list was then written *without* a scope constraint, and
        # saying nothing would leave the plan looking as if its file
        # scope had been checked — the silent pretend this field
        # exists to prevent.
        #
        # Both doors record it.  The fast lane estimates too (R2.1), so
        # it has a verdict to report; a fast-lane list written under no
        # scope constraint and a fast-lane list written under one have
        # to be tellable apart, exactly as they are in the generated
        # lane.
        tasks_data["scope_estimate"] = "ok" if scopes else "skipped"

        # Post-processing for ``depends_on`` (3-tier fallback).
        #
        # The prompt explicitly asks the LLM to emit ``depends_on``,
        # but LLM output formatting is unreliable: the field may be
        # missing, empty, or fail JSON parsing. To guarantee the
        # downstream executor (``agent._build_layers``) always sees
        # a well-formed ``depends_on`` array, we run a 3-tier
        # fallback on every task — see ``_postprocess_depends_on``.
        #
        # The plan's full id set is handed to the desc parser: it is
        # what tells a hierarchical id ("1-2", an id of this plan) from
        # a range ("1-4", which names four tasks).
        known_ids = {
            str(task.get("id"))
            for task in tasks
            if task.get("id") is not None
        }
        self._postprocess_depends_on(tasks, known_ids=known_ids)

        # Enforce ``files_to_modify`` count limit (max 5 per task).
        #
        # Audit 2026-07-18: LLM sometimes emits one task with 10+ files
        # (prior plan's Stage 2 had 30 files; a single test failure rolled back
        # 30 file changes together). To guarantee each task is small enough
        # to fail/retry independently, we post-process: any task with > 5
        # entries in ``files_to_modify`` is split into child tasks using the
        # existing ``<parent>-N`` id convention. The parent's ``depends_on``
        # is preserved on each child; each child inherits the parent's other
        # fields (title prefix, description, test_command, etc.).
        #
        # Runs AFTER the per-task depends_on loop above so that:
        #   1. The parent's depends_on has already been resolved by the
        #      3-tier fallback, and we just copy that resolved list onto
        #      every child.
        #   2. The new children don't need a second pass through the
        #      depends_on post-processor — their id is hierarchical
        #      (``<parent>-N``) so ``_postprocess_infer_from_id`` would
        #      anyway want to set ``depends_on = [parent_id]``, which is
        #      wrong: children run in parallel with their siblings,
        #      so they must depend on the parent's upstream deps, not
        #      on the parent itself.
        # Principle 2 (2026-08-19 audit): BEFORE the limit split,
        # backfill any empty ``files_to_modify`` with sentinel and
        # merge description-extracted paths. Without this step,
        # ``framework/task_output_validator.py`` step-3 rejects the
        # whole plan with ``unfixable failure`` and aborts the
        # dispatcher abort trace).
        #
        # The backfill itself runs *above*, next to the scope check:
        # the paths it merges out of a description are declarations the
        # scope has to judge, so it cannot run after the check.  It is
        # still before this split — the split only partitions an
        # already-backfilled list.
        # 2026-09-15: wire semantic "package ownership" dependencies that
        # prose never states (a module created inside a package depends
        # on the task that creates the package). Runs AFTER the file
        # backfill so real paths exist to match against, and BEFORE
        # the files-limit split so children inherit the resolved deps.
        tasks = self._infer_package_dependencies(tasks)
        tasks_data["tasks"] = self._enforce_files_to_modify_limit(
            tasks, max_per_task=5
        )
        # 2026-09-20: run the RED step for the whole plan. A command that
        # already exits 0 on the untouched tree cannot certify a fix, and
        # until now nothing asked the question: `inspect_command` reads
        # shape only, and `_preflight_test_command_skip` (agent.py) turns
        # a pre-passing command into a *skipped task* rather than a
        # suspect one. Runs after the split/limit passes so every command
        # in the final list is probed.
        #
        # The result is not just recorded — it is fed back into the
        # self-review pass below, which rewrites the offenders, and the
        # probe is re-run afterwards. See `_iterate_on_falsifiability`.
        falsifiability = self.probe_falsifiability(tasks_data["tasks"])

        # LLM returned no tasks: this is a hard failure. The previous
        # behaviour synthesised a "fallback" task with the user-stated
        # requirement inlined, but that was a misleading safety net —
        # the synthesised task had no Decision-Point structure, no TDD
        # specs, no real implementation guidance, and frequently
        # caused the executor to write code that diverged from the
        # approved PRD/arch/test docs.
        #
        # The correct behaviour is to fail loudly: surface the LLM
        # response to the user, write the failure to disk as a
        # well-formed error JSON so the caller (server.py / FastAPI
        # endpoint) can surface a clear error message, and let the
        # user re-run the endpoint. Smoke v13 showed the LLM
        # rejection rate at ~33% — acceptable as a transient failure
        # that the user retries, NOT acceptable as a "synthesise
        # something anyway" path.
        if not tasks_data["tasks"]:
            error_payload = {
                "error": (
                    "tasks_generator: LLM returned 0 tasks. "
                    "Re-run /api/tasks/{plan_id}/generate; the "
                    "synthesis will retry."
                ),
                "error_type": "llm_returned_zero_tasks",
                "raw_llm_response_preview": str(tasks_data)[:2000],
                "tasks": [],
            }
            self.plan_dir.mkdir(parents=True, exist_ok=True)
            self._write_tasks_file(error_payload)
            raise TasksGenerationError(
                "LLM returned 0 tasks; re-run the endpoint to retry. "
                "See tasks.json's `error` field for the raw LLM "
                "response preview."
            )

        # Save to plan directory (CANONICAL — single source of truth)
        self.plan_dir.mkdir(parents=True, exist_ok=True)
        self._write_tasks_file(tasks_data)

        # -- DP0: end-to-end verification task gate (CRITICAL) ----------
        # Trigger: this plan touches data sources, UI, or API surface
        # (per the prompt's "端到端验收 Task 强制项" section). Enforce
        # that the **last** task (by id) is an E2E verification task
        # whose description includes Playwright/Puppeteer + assertion
        # keywords. Without this gate the omission recurs (no E2E task →
        # executor stops at code-only completion → someone runs the
        # server and smoke-tests by hand → bug).
        try:
            self._enforce_e2e_task_gate(tasks_data)
        except TasksGenerationError as e:
            # Replace the just-written tasks.json with an error payload
            # so the UI surfaces the gate failure instead of silently
            # accepting a plan without an E2E task.
            error_payload = {
                "requirement": tasks_data.get("requirement", ""),
                "error": str(e),
                "error_type": "missing_e2e_verification_task",
                "hint": (
                    "The last task's description must contain 端到端 (or "
                    "end-to-end/E2E) + Playwright/Puppeteer + 断言/assert "
                    "+ 模拟用户输入. Re-run /api/tasks/{plan_id}/generate; "
                    "the synthesis will retry."
                ),
                "raw_llm_response_preview": json.dumps(tasks_data, ensure_ascii=False)[:2000],
                "tasks": tasks_data.get("tasks", []),
            }
            self._write_tasks_file(error_payload)
            raise

        # -- DP1: mandatory second-pass self-review on tasks.json ---------
        # Render the canonical tasks.json into a Markdown form, run the
        # shared second LLM pass, then parse the rewrite back to JSON.
        # Failures abort the generator so the executor never sees a
        # tasks.json that the second LLM has not reviewed.
        if self.self_review_enabled:
            self._run_tasks_self_review(
                tasks_data, falsifiability=falsifiability,
                session=session,
            )
            falsifiability = self._iterate_on_falsifiability(
                tasks_data, falsifiability,
                session=session,
            )

        # -- the environment probe -------------------------------------
        # The list is written and the model has nothing left to say
        # about it, so this is the last gate before the executor sees
        # it.  It asks the question every earlier gate asks
        # structurally — "can the executor run this?" — by actually
        # running each command once, in the executor's own environment.
        #
        # It is here, at the end of the shared pipeline, and not in a
        # route, because this is the one place all three doors go
        # through: the generated lane (:meth:`generate`), the fast
        # lane's import (:meth:`generate` in import mode) and the fast
        # lane's revise (:meth:`revise_from_feedback`, which reaches
        # this method directly).  A route-level hook would have
        # covered one door and left the other two able to ship a plan
        # whose commands cannot run.
        #
        # The probe's verdict is about the ENVIRONMENT, not about the
        # work: a command that fails because the feature does not exist
        # yet is what an unimplemented task looks like, and it is never
        # a rejection.  Only a signature that names the environment —
        # a module the interpreter cannot find, a binary the shell
        # cannot find, a file that cannot be executed — is.  See
        # ``task_command_probe`` for the list and its reasoning.
        self._probe_generated_test_commands(tasks_data)

        return tasks_data

    def _rewrite_for_scope_violations(
        self,
        session: "JsonSession",
        tasks_data: Dict[str, Any],
        violations: List[str],
    ) -> Dict[str, Any]:
        """Ask the model to bring the task list back inside the scope map.

        The one repair the scope contract allows (R2.3).  The task list
        reached outside the boundary the plan was estimated under, and
        the boundary is not negotiable — it is what the executor's
        ``files_to_modify`` promise is checked against, and a promise
        the plan cannot keep costs the round.  So the list is corrected
        once, and the correction is asked for explicitly: the model is
        shown what went wrong and the list it produced.

        **One rewrite, never two.**  A second attempt would be a second
        chance for a model that already had one, and the failure mode
        it protects against — a plan that keeps reaching outside its
        own scope map — is a plan that should fail loudly rather than
        be nursed along.  The caller re-checks the answer; if it is
        still violating, the round fails (see
        :meth:`_generate_with_prompt`).

        **A rewrite that could not be made fails the round here.**  The
        request failed, or the answer carried no task list: no repair
        was attempted, so there is nothing for the caller's re-check to
        judge.  Returning the original list would collapse that failure
        into the "still violating" one — the caller's re-check would
        find the same violations and report them as if the model had
        rewritten and failed, and the real cause (the request itself
        blew up) would stay in a log line.  So this method raises
        ``TasksGenerationError`` instead, with an error type of its own
        so the two failures stay apart: ``scope_rewrite_failed`` here,
        ``scope_violation`` over there.

        Args:
            session: the conversation the generation runs in.  The
                rewrite is a follow-up question in the *same*
                conversation, so the model does not re-read the upstream
                material a second time.
            tasks_data: the task list as it stands, ``{"tasks": [...]}``.
            violations: what the check found, one string per
                offending file (or per task whose ``scope_key`` is
                missing or unknown).

        Returns:
            The rewritten task list.  Either way the caller re-checks
            it — this method does not decide whether the repair worked.

        Raises:
            TasksGenerationError: when no repair could be made at all —
                the rewrite request failed, or the answer carried no
                task list.  Nothing is written in that case.
        """
        prompt = self._build_scope_rewrite_prompt(tasks_data, violations)
        try:
            reply = query_json_in_session(
                self.coding_tool, session,
                prompt=prompt,
                system_instruction=SCOPE_REWRITE_SYSTEM_INSTRUCTION,
            )
        except Exception as exc:  # noqa: BLE001 — the rewrite is the last chance
            # The rewrite is a repair, and a repair that could not be
            # attempted is simply not a repair.  There is no answer to
            # re-check, so the round fails here — with the cause
            # attached, because "the list is still out of bounds" is a
            # different fact and a different owner.
            _logger.warning(
                "tasks_generator scope rewrite request failed: %s: %s",
                type(exc).__name__, exc,
            )
            raise TasksGenerationError(
                "scope rewrite failed: the rewrite request failed: "
                f"{type(exc).__name__}: {exc}",
                {
                    "error_type": "scope_rewrite_failed",
                    "reason": "request_failed",
                    "cause_type": type(exc).__name__,
                    "cause": str(exc),
                    "violations": list(violations),
                    "hint": (
                        "The task list reached outside the file scope the "
                        "plan was estimated under, and the one rewrite "
                        "could not be requested. Nothing was written; "
                        "re-run the generation."
                    ),
                },
            ) from exc

        rewritten = self._extract_rewritten_task_list(reply)
        if not rewritten:
            # A reply with no task list in it is not a repair — there is
            # nothing to re-check, and keeping the original list would
            # hide the fact that the rewrite never happened behind a
            # "still out of bounds" failure that has a different owner.
            _logger.warning(
                "tasks_generator scope rewrite returned no task list"
            )
            raise TasksGenerationError(
                "scope rewrite failed: the rewrite reply carried no task list",
                {
                    "error_type": "scope_rewrite_failed",
                    "reason": "no_task_list",
                    "violations": list(violations),
                    "hint": (
                        "The task list reached outside the file scope the "
                        "plan was estimated under, and the one rewrite "
                        "answered without a task list. Nothing was "
                        "written; re-run the generation."
                    ),
                },
            )
        return {**tasks_data, "tasks": rewritten}

    def _build_scope_rewrite_prompt(
        self,
        tasks_data: Dict[str, Any],
        violations: List[str],
    ) -> str:
        """The user side of the rewrite request.

        Three things travel in it:

        * the **violations** — which task reached where, and which
          scope it claimed.  Without them the model would have to
          guess which of its own declarations were the problem;
        * the **complete task list** — so the tasks that were fine are
          carried over as they are instead of being rewritten blind,
          and the model can see the whole plan it is repairing;
        * the **scope map** — a task can only be re-hung on a scope
          that exists, and the model should not have to remember the
          map from an earlier turn of this conversation to know which
          scopes exist.

        One instruction is added on top, because a violation can name
        a path the model never *declared*: the ``## 修改位置`` section
        of a description is read back into ``files_to_modify``, so a
        repair that only drops the entry from the list leaves the path
        in the description — and the path comes straight back.  The
        repair has to remove the mention, not just the entry.

        Args:
            tasks_data: the task list as it stands.
            violations: what the check found.

        Returns:
            The rewrite prompt.
        """
        violation_block = "\n".join(f"- {violation}" for violation in violations)
        tasks_block = json.dumps(
            tasks_data.get("tasks", []), ensure_ascii=False, indent=2,
        )
        parts = [
            "上一次生成的任务列表越出了已估计的文件范围（scope）。",
            "违规清单：\n" + violation_block,
            "当前任务列表（完整）：\n" + tasks_block,
        ]
        scope_block = _render_scope_block(self._active_scopes)
        if scope_block:
            parts.append(scope_block)
        parts.append(
            "请只修正违规清单里点名的任务，其余任务原样保留；"
            "输出完整的任务列表 JSON。"
        )
        parts.append(
            "违规清单里的路径可能只出现在任务的「修改位置」小节里——"
            "该小节写下的路径会被合并进 files_to_modify。"
            "所以必须同时从 description 的「修改位置」小节里删掉这个路径，"
            "只从 files_to_modify 里删掉是不够的。"
        )
        return "\n\n".join(parts)

    @staticmethod
    def _extract_rewritten_task_list(reply: Any) -> List[Dict[str, Any]]:
        """The task list out of a rewrite reply.

        Model replies are structurally unreliable in the same way the
        synthesis reply is: a bare list, an object under ``tasks``, or
        an object with the list under some other key.  All of them are
        accepted here; a reply that carries no list of task objects at
        all is empty, and the caller treats that as "no repair".

        Args:
            reply: what the model answered with.

        Returns:
            The task objects, in the order they came.
        """
        payload: Any = reply
        if isinstance(reply, str):
            payload = _extract_first_json_object(reply)
        items: Any = None
        if isinstance(payload, list):
            items = payload
        elif isinstance(payload, dict):
            for key in ("tasks", "rewritten_tasks", "task_list"):
                value = payload.get(key)
                if isinstance(value, list):
                    items = value
                    break
            if items is None:
                items = next(
                    (v for v in payload.values() if isinstance(v, list)), [],
                )
        if not isinstance(items, list):
            return []
        return [task for task in items if isinstance(task, dict)]

    def _backfill_import_project_dir(self, tasks_data: Dict[str, Any]) -> None:
        """Give every imported task the checkout the request named.

        A backfill, not a constraint on the input: a task that left
        ``project_dir`` out is given the request's, and a task that named a
        *different* one keeps it — silently rewriting that would turn a
        real mistake (one task aimed at the wrong checkout) into a plan
        that runs the wrong command, so the disagreement is left visible
        for ``fast_lane.validate_tasks`` to report instead.
        """
        target = (self.import_project_dir or "").strip()
        if not target:
            return
        for task in tasks_data.get("tasks") or []:
            if not isinstance(task, dict):
                continue
            own = task.get("project_dir")
            if own is None or not str(own).strip():
                task["project_dir"] = target

    # ------------------------------------------------------------------
    # Repository-fact check (R1.4)
    # ------------------------------------------------------------------

    def _repo_root_for_fact_check(self) -> Optional[Path]:
        """The checkout the task list's repository references are about.

        The base is **the tree the generation agent read** — the one
        the coding tool's ``cwd`` named — and never a different one:

        1. **the constructor's ``repo_root``** — the caller said which
           tree the list is about;
        2. **the import request's ``project_dir``** — the fast lane
           brought its own checkout;
        3. **the plan's first declared workspace that exists on disk**
           — the declaration the plan itself made, and the base only
           when the caller named neither of the two above.

        A tree the caller named is the **only** candidate: the search
        stops there, usable or not.  When it cannot be used, the
        result is ``None`` — the check is skipped and the report says
        so — instead of another tree being tried.

        Why the search must not continue: the citations in the list
        are relative to the tree the agent read.  Judged against a
        different tree, every citation of the real one is reported as
        missing and every citation of the other one as present — a
        check that is not merely useless but wrong, and a clean report
        that is not clean.  "Cannot be checked" is the honest verdict
        when the tree the list is about cannot be reached.

        ``None`` means there is no repository to check against: the
        check is then skipped and the report says so, rather than the
        checker guessing a root and reporting every citation as
        missing.
        """
        plan_dir = getattr(self, "plan_dir", None)

        repo_root = getattr(self, "repo_root", None)
        if repo_root is not None:
            return fact_check_root(Path(repo_root), plan_dir)

        import_project_dir = getattr(self, "import_project_dir", None)
        named = str(import_project_dir or "").strip()
        if named:
            return fact_check_root(Path(named).expanduser(), plan_dir)

        if plan_dir is not None:
            for _key, raw in declared_workspaces_for_plan(
                Path(plan_dir)
            ):
                if not raw or not raw.strip():
                    continue
                try:
                    candidate = Path(raw.strip()).expanduser()
                except (OSError, RuntimeError, ValueError):
                    continue
                # A relative declaration would resolve against the
                # backend server's own working directory — the one
                # tree a check must never be run against.
                if not candidate.is_absolute():
                    continue
                # A declaration is a claim, and a claim that does not
                # resolve must not become the root.
                if not candidate.is_dir():
                    continue
                return fact_check_root(candidate, plan_dir)
        return None

    def _check_tasks_repo_facts(
        self, tasks_data: Dict[str, Any]
    ) -> List[Finding]:
        """Check the task list's repository references against the repo.

        Only the fields that carry repository facts are read: the
        task's ``description`` and its test commands (``test_command``
        and ``test_commands``).  Every other field — the title, the
        changed files, the ids — is prose or bookkeeping that the
        checker has no business judging.

        Returns an empty list when there is no repository to check
        against; the caller records that as a skip.
        """
        root = self._repo_root_for_fact_check()
        if root is None:
            return []

        parts: List[str] = []
        for task in (tasks_data or {}).get("tasks") or []:
            if not isinstance(task, dict):
                continue
            description = task.get("description")
            if isinstance(description, str) and description.strip():
                parts.append(description)
            parts.extend(commands_of(task))

        return list(check_doc_facts("\n".join(parts), root))

    def _record_tasks_repo_facts(self, tasks_data: Dict[str, Any]) -> None:
        """Check the final task list and persist the outcome.

        The findings never fail the generation: a task list that cites
        an unresolvable reference is still a task list, and the
        operator — not the framework — decides what to do about it.  So
        the outcome is recorded twice: in the plan's fact report (the
        artefact the next reader opens) and in the execution log (the
        audit trail of the run).
        """
        root = self._repo_root_for_fact_check()
        findings = self._check_tasks_repo_facts(tasks_data)
        skipped_reason = (
            None if root is not None else SKIP_REASON_NO_REPO_ROOT
        )
        write_repo_fact_report(
            self.plan_dir,
            TASKS_FACT_DOC_TYPE,
            findings,
            skipped_reason=skipped_reason,
        )

        if not findings:
            return
        logger = get_logger(plan_id=self.plan_dir.name)
        if logger is not None:
            logger.warning(
                "tasks_repo_fact",
                f"tasks cite {len(findings)} unresolvable repository "
                f"reference(s); they are recorded in the fact report",
                phase="tasks_generation",
                data={
                    "doc_type": TASKS_FACT_DOC_TYPE,
                    "findings_count": len(findings),
                    "references": [
                        finding.reference for finding in findings
                    ],
                },
            )

    def _build_import_prompts(
        self, scopes: Optional[List[Dict[str, Any]]] = None,
    ) -> Tuple[str, str]:
        """Prompt pair for the fast lane: imported material, no PRD.

        Same path-only contract as every other upstream doc here — the
        caller handed PDT a document, the model reads it, and PDT does not
        inline it. The difference is what the document *is*: one file
        standing where interview, PRD, architecture and test design
        normally stand, written by the caller rather than generated here.
        So the user prompt says exactly that, and the system prompt
        reuses ``TASKS_SYSTEM_PROMPT`` unchanged — every rule about
        descriptions, dependencies, ``files_to_modify`` and
        ``test_command`` applies identically, because the constraints are a
        property of the product and not of where the requirement came from
        — with an import preamble in front of it and the import checkout
        named where the generated path names declared workspaces.

        Args:
            scopes: the file scope map estimated by
                :meth:`_estimate_file_scopes` (R2.1), or ``None`` when no
                estimate is available.  When scopes are given, the user
                prompt carries them and the system prompt carries the
                rules the task list must obey (R2.2) — the same data and
                the same rules the generated lane gets, because the
                executor holds a fast-lane task list to the same
                ``files_to_modify`` promise.

                ``None`` means "no scope constraint", and the prompt is
                then byte for byte the one this method has always sent:
                a fast-lane import whose estimate failed falls back to
                generating as before, not to generating under a different
                contract.
        """
        prompt_parts: List[str] = []
        if self.import_file.exists():
            prompt_parts.append(self._format_doc_reference(
                "import.json（调用方提供的上游材料）",
                self.import_file,
            ))
        prompt_parts.append(IMPORT_MODE_USER_PROMPT.strip())
        prompt = "\n\n".join(prompt_parts)

        # The scope map (R2.2) rides in the user prompt, after the
        # material reference, so nothing that was there changes
        # meaning.  Without it the estimate from R2.1 is decoration: the
        # model would declare ``files_to_modify`` freely and the
        # executor would find an ``undeclared_write`` for a file nobody
        # scoped.  No scopes means no section at all.
        scope_block = _render_scope_block(scopes)
        if scope_block:
            prompt += f"\n\n{scope_block}"

        return prompt, self._import_system_instruction(scopes)

    def _build_plan_prompts(
        self, scopes: Optional[List[Dict[str, Any]]] = None,
    ) -> Tuple[str, str]:
        """Prompt pair for a generated plan: PRD + arch + test design.

        Split out of :meth:`generate` so the two front doors can differ in
        their prompt and share their pipeline; the wording here is the one
        the ``/api/tasks/{plan_id}/generate`` endpoint has always sent.

        Args:
            scopes: the file scope map estimated by
                :meth:`_estimate_file_scopes` (R2.1), or ``None`` when no
                estimate is available.  When scopes are given, the user
                prompt carries them and the system prompt carries the
                rules the task list must obey (R2.2): every task names
                the scope it belongs to, and its ``files_to_modify`` is
                a subset of that scope's files.

                ``None`` means "no scope constraint", and the prompt is
                then byte for byte the one this method has always sent:
                a plan whose estimate failed falls back to generating as
                before, not to generating under a different contract.
        """
        prd_content = self._summarise_prd()
        review_context = self._load_review_context()
        domain_knowledge = self._load_domain_knowledge()
        arch_content = self._summarise_arch_design()
        test_content = self._summarise_test_design()
        workspace_context = self._load_workspace_context()
        # Always include the user's original requirement (from
        # interview.json's dimensions) as a leading, unambiguous
        # requirement block. Smoke v11/v12 surfaced a non-determinism
        # where the LLM sometimes hallucinated "no PRD provided" even
        # with the PRD/arch/test docs inlined (12 KB+ of upstream
        # content). The fix was to pin the user-stated requirement
        # at the very top of the prompt as a JSON block.
        #
        # v15 (path-only with M1) reverts this: interview.json is
        # also referenced by path, not inlined. The LLM in
        # interactive mode can Read it itself. (interview.json is
        # the smallest upstream doc — ~3 KB — so this is a
        # negligible cost.) All three upstream docs + interview
        # follow the same path-only contract.
        interview_path = self.plan_dir / "interview.json"
        prompt_parts = []
        if interview_path.exists():
            prompt_parts.append(self._format_doc_reference(
                "interview.json (用户原始需求)",
                interview_path,
            ))
        if workspace_context:
            prompt_parts.append(f"工作区配置（CRITICAL）：\n{workspace_context}")
        if domain_knowledge:
            prompt_parts.append(f"领域知识：\n{domain_knowledge}")
        if test_content:
            prompt_parts.append(f"测试设计文档（最高优先级）：\n{test_content}")
        if arch_content:
            prompt_parts.append(f"架构设计文档：\n{arch_content}")
        if prd_content:
            prompt_parts.append(prd_content)
        if review_context:
            prompt_parts.append(f"审阅批注（rejected 的决策点需调整方案）：\n{review_context}")
        skip_notice = self._load_skip_notice()
        if skip_notice:
            prompt_parts.append(skip_notice)

        prompt = "\n\n".join(prompt_parts)
        # v15.2 minimal user prompt: the giant footer was confusing
        # the LLM into thinking I wanted test commands or step-by-step
        # instructions. Smoke v15.1 emitted `["python3 -c ..."]`
        # consistently. The fix is to KEEP THE PROMPT SMALL — the
        # TASKS_SYSTEM_PROMPT (passed via system_instruction) already
        # has the full JSON schema + rules. Repeating it in the user
        # prompt just gives the LLM more text to misread.
        #
        # The user prompt's only responsibility is now: tell the LLM
        # WHERE the upstream docs are and WHICH ONE to start with.
        prompt += (
            "\n\nRead the upstream docs in the order listed above and emit a valid JSON task plan."
        )

        # The repository-fact obligation (R1.2) rides in the user prompt,
        # after the numbered/ordered instructions above, so nothing that
        # was there changes meaning.  The wording lives in
        # ``repo_fact_check`` so the prompt and the deterministic checker
        # that re-reads these citations cannot drift apart.  The import
        # lane (``_build_import_prompts``) is a different door with a
        # different contract and is deliberately left alone.
        prompt += (
            "\n\n仓库事实核验（CRITICAL）：\n"
            f"{REPO_FACT_VERIFICATION_REQUIREMENT}"
        )

        # The scope map (R2.2) rides in the user prompt, after the
        # obligations above, so nothing that was there changes meaning.
        # Without it the estimate from R2.1 is decoration: the model
        # would declare ``files_to_modify`` freely and the executor
        # would find an ``undeclared_write`` for a file nobody scoped.
        # No scopes means no section at all — see the method docstring.
        scope_block = _render_scope_block(scopes)
        if scope_block:
            prompt += f"\n\n{scope_block}"

        # Append the JSON output contract to the system prompt so
        # the LLM sees "your reply must be a JSON object" as the
        # very last instruction. Smoke v5 surfaced silent empty
        # replies from tasks_generator — this is the lowest-cost
        # mitigation.
        from llm_prompts import append_json_output_contract

        system_instruction = TASKS_SYSTEM_PROMPT
        # Workspace ownership is declared by the plan, never guessed by the
        # framework: ask for `project_dir` only when the plan actually named
        # a workspace, and give the model exactly those paths. A plan that
        # named none is told to omit the field — see the constants' docs.
        declared_dirs = self._declared_workspace_dirs()
        if declared_dirs:
            system_instruction = (
                f"{system_instruction}\n\n"
                + MULTI_WORKSPACE_PROMPT_TEMPLATE.format(
                    workspaces="\n".join(f"- `{d}`" for d in declared_dirs)
                )
            )
        else:
            system_instruction = f"{system_instruction}\n\n{NO_WORKSPACE_PROMPT}"
        # The rules the task list must obey come with the data they are
        # about: the scopes go in the user prompt, the constraint goes
        # in the system prompt (R2.2).  It is added before the JSON
        # output contract, which has to stay the last instruction.
        if scope_block:
            system_instruction = (
                f"{system_instruction}\n\n{SCOPE_CONSTRAINT_SYSTEM_PROMPT}"
            )
        system_instruction = append_json_output_contract(system_instruction)

        return prompt, system_instruction

    def _iterate_on_falsifiability(
        self,
        tasks_data: Dict[str, Any],
        falsifiability: Dict[str, Any],
        session: Optional["JsonSession"] = None,
    ) -> Dict[str, Any]:
        """Re-run the self-review while commands still pass before their task.

        The first self-review gets the probe results in its prompt. This
        checks whether that landed and, if not, hands the *new* results
        back for another pass — the same diagnose → retry shape the task
        executor uses on failure, applied one level up.

        Bounded on three sides:

        * ``FALSIFIABILITY_MAX_ROUNDS`` caps the total number of
          self-review passes (the one already run counts).
        * The loop stops early when a round does not reduce the count of
          vacuous commands — repeating a rewrite that did not help only
          burns tokens.
        * Any probe failure degrades to "stop", never to "raise": the
          plan is still usable, and the surviving findings are in
          ``falsifiability_report.json`` for an operator.

        Returns the last probe report.

        ``session`` is the caller's reusable-session handle: one handle
        for every round, since round N+1 is round N plus the probe
        results it did not act on. ``generate()`` passes the handle that
        already carried the synthesis and the first review, so the whole
        ``generate()`` is one conversation. ``None`` (the default) opens
        a fresh handle here, which is what a caller driving this method
        on its own — the loop is still reusable by itself — gets.
        """
        # One session for the loop rather than one per round: round N+1
        # is round N plus the probe results it did not act on, and the
        # prompt names the upstream architecture / test design by path
        # rather than inlining them, so a fresh session per round
        # re-reads all of them every round.
        if session is None:
            session = JsonSession()

        for _ in range(max(0, self.FALSIFIABILITY_MAX_ROUNDS - 1)):
            if falsifiability.get("skipped") or not _probe_problem_count(falsifiability):
                return falsifiability

            before = _probe_problem_count(falsifiability)
            try:
                self._run_tasks_self_review(
                    tasks_data, falsifiability=falsifiability,
                    session=session,
                    # Round 2+ resumes the session the first review
                    # already filled with the upstream documents, so
                    # re-inlining them here would only re-send text the
                    # model can still see.
                    include_upstream=False,
                )
            except Exception as exc:  # noqa: BLE001 — must not abort generation
                print(
                    f"[TasksGenerator] falsifiability iteration stopped: "
                    f"{type(exc).__name__}: {exc}"
                )
                return falsifiability

            falsifiability = self.probe_falsifiability(tasks_data["tasks"])
            after = _probe_problem_count(falsifiability)
            print(
                f"[TasksGenerator] falsifiability iteration: "
                f"{before} -> {after} command(s)/path(s) still unusable"
            )
            if after >= before:
                return falsifiability

        return falsifiability

    def _enforce_e2e_task_gate(self, tasks_data: Dict[str, Any]) -> None:
        """Gate: ensure the LAST task is an end-to-end verification task.

        Trigger condition (the plan likely touches data sources / UI / API):
            * Plan requirement mentions 接入 / 数据源 / API / 端点 / 前端 /
              UI / 页面 / 图表 / 路由 / K 线 / 信号 / 数据 — any of these
              signals an externally-visible surface that the user must be
              able to exercise.
            * OR: any task's files_to_modify touches frontend/, api/, routes,
              page.tsx, app.py, api_server, routes/, etc.

        Test paths (``tests/``, ``test_*``, ``*_test.py``, etc.) never
        participate in the surface decision — a test says nothing about
        whether the *product* has a user-facing surface; where the test
        file happens to live does not decide that.

        When triggered, the last task (by id) must be an E2E task whose
        description contains ALL of these keyword groups:
            * "端到端" / "end-to-end" / "E2E"
            * "Playwright" / "Puppeteer" / "mcp__playwright__" /
              "mcp__puppeteer__"
            * "断言" / "assert"
            * "模拟用户" / "user input" / "输入"

        Raises TasksGenerationError when any of these is missing.
        """
        tasks = tasks_data.get("tasks") or []
        if not tasks:
            # Already caught earlier (zero-task guard); nothing to gate.
            return

        requirement_text = (tasks_data.get("requirement") or "").lower()
        # Use word-boundary-aware matching via regex so short keywords
        # like 'ui' / 'api' don't trigger on substrings inside unrelated
        # English words (e.g. "require*ment*" — wait, that's not the case,
        # but "requ*ui*rement" / "m*api*" must not trigger). Chinese
        # keywords (e.g. '接入', '数据源') have no word boundary issue.
        trigger_keywords = (
            "接入", "数据源", "端点", "前端", "页面",
            "图表", "信号", "数据",
            "frontend", "endpoint",
        )
        plan_touches_surface = any(
            kw in requirement_text for kw in trigger_keywords
        )
        if not plan_touches_surface:
            # Word-boundary regex for short ambiguous English keywords.
            import re
            short_kws = ("api", "ui", "路由", "route")
            for kw in short_kws:
                if re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", requirement_text):
                    plan_touches_surface = True
                    break
        if not plan_touches_surface:
            # Heuristic fallback: any task writes to a UI/API file.
            surface_path_hints = (
                "frontend/", "/api/", "routes.py", "page.tsx",
                "app.py", "api_server", "handlers/", "routers/",
            )
            for t in tasks:
                for f in (t.get("files_to_modify") or []):
                    if _is_test_path(f):
                        # A test file is not a product surface — skip it
                        # before matching the hints below.
                        continue
                    fl = str(f).lower()
                    if any(h in fl for h in surface_path_hints):
                        plan_touches_surface = True
                        break
                if plan_touches_surface:
                    break
        if not plan_touches_surface:
            # Pure backend / data layer plan: E2E gate does not apply.
            return

        # Identify the "last" task. Prefer topological sort by depends_on;
        # fall back to id order.
        try:
            sorted_ids = _topological_sort_task_ids(tasks)
        except Exception:
            sorted_ids = [t.get("id") for t in tasks]
        last_id = sorted_ids[-1] if sorted_ids else None
        last_task = next(
            (t for t in tasks if t.get("id") == last_id),
            tasks[-1],
        )
        desc = (last_task.get("description") or "") + " " + (
            last_task.get("title") or ""
        )

        e2e_kw = ("端到端", "end-to-end", "e2e")
        browser_kw = (
            "playwright", "puppeteer",
            "mcp__playwright__", "mcp__puppeteer__",
        )
        assert_kw = ("断言", "assert")
        user_kw = ("模拟用户", "user input", "输入", "type(", "fill(", "click(")

        missing = []
        if not any(k in desc.lower() for k in e2e_kw):
            missing.append("端到端/end-to-end/E2E")
        if not any(k in desc.lower() for k in browser_kw):
            missing.append("Playwright/Puppeteer")
        if not any(k in desc.lower() for k in assert_kw):
            missing.append("断言/assert")
        if not any(k in desc.lower() for k in user_kw):
            missing.append("模拟用户输入 (user input / fill / click / 输入)")

        if missing:
            raise TasksGenerationError(
                "E2E verification task gate failed: last task (id="
                f"{last_id}, title={last_task.get('title','')!r}) is "
                "not a valid end-to-end verification task. Missing "
                f"keyword groups: {missing}. The plan touches a "
                "user-facing surface (data source / UI / frontend / "
                "API), so its last task MUST be an E2E task with "
                "Playwright/Puppeteer steps + assertions + simulated "
                "user input. See the '端到端验收 Task 强制项' section "
                "in the TASKS_SYSTEM_PROMPT for the required "
                "description structure."
            )

    def _run_tasks_self_review(
        self,
        tasks_data: Dict[str, Any],
        falsifiability: Optional[Dict[str, Any]] = None,
        session: Optional["JsonSession"] = None,
        include_upstream: bool = True,
    ) -> None:
        """Run the mandatory second LLM pass on tasks.json.

        The first pass emitted a canonical ``tasks.json``. The second
        pass reads the JSON **and** the upstream architecture / test
        design, then returns the **complete post-fix tasks.json** so
        the generator can apply the rewrite to disk — not just a
        findings list. The LLM is told to return the *whole* JSON
        (same id set, same task count) with corrections baked in.

        We bypass the generic ``run_doc_self_review`` here because
        the tasks contract needs the LLM to return JSON
        (not markdown), so we drive the coding tool directly with a
        custom prompt and run our own parse / apply path.

        ``session`` is the caller's reusable-session handle. ``generate()``
        passes one handle for the synthesis, this first review and every
        falsifiability round, since all three ask about the same task
        plan; a caller that runs this pass on its own and passes nothing
        gets the fresh-session-per-call behaviour this method has always
        had.

        ``include_upstream`` decides whether the architecture / test design
        are inlined into this pass's prompt. Only the **first** pass needs
        them: every pass after it resumes the same session, which already
        carries that text, so re-reading both files and re-sending ~6k
        characters per file buys nothing. Defaults to ``True`` so a caller
        driving this method on its own keeps the behaviour it always had.
        """
        # Round-trip JSON so the LLM sees the same canonical shape
        # we plan to write back. ``ensure_ascii=False`` keeps
        # Chinese characters readable.
        original_json_text = json.dumps(
            tasks_data, ensure_ascii=False, indent=2,
        )
        original_markdown = self._tasks_to_markdown(tasks_data)
        upstream = (
            self._load_tasks_upstream_block() if include_upstream else ""
        )

        prompt = _build_tasks_self_review_prompt(
            original_json=original_json_text,
            original_markdown=original_markdown,
            upstream=upstream,
            falsifiability=falsifiability,
            scopes=self._active_scopes,
        )

        # Drive the coding tool directly. ``mandatory=True``
        # semantics: any failure here must surface; the generator
        # cannot promote an unaudited draft.
        try:
            if session is not None:
                llm_reply = query_in_session(
                    self.coding_tool, session, prompt=prompt,
                )
            else:
                llm_reply = self.coding_tool.query(prompt=prompt)
        except Exception as exc:  # noqa: BLE001 — mandatory path
            raise RuntimeError(
                f"tasks second-pass LLM call failed: "
                f"{type(exc).__name__}: {exc}"
            ) from exc

        # Findings live on the *wrapper*, the tasks dict it carries does
        # not have that key — so read them off the raw reply. Losing them
        # was the other half of the 2026-09-21 bug: a reply that followed
        # the prompt schema reported `findings: []`, which is why the
        # discarded rewrite left no trace anywhere.
        wrapper_findings: List[Any] = []
        reply_object = _extract_first_json_object(llm_reply)
        if isinstance(reply_object, dict) and isinstance(
            reply_object.get("findings"), list
        ):
            wrapper_findings = list(reply_object["findings"])

        rewritten = self._extract_rewritten_tasks(
            llm_reply,
            fallback=tasks_data,
        )

        # Programmatic cross-check: the LLM keeps returning
        # ``findings: []`` for real coverage gaps, so we emit the
        # missing_coverage findings ourselves and merge them with
        # whatever the LLM returned. This guarantees the audit
        # surfaces real decision-vs-task gaps even when the LLM
        # is lazy.
        programmatic_findings = self._compute_decision_coverage_findings(
            tasks_data
        )
        llm_findings = wrapper_findings or (
            rewritten.get("findings")
            if isinstance(rewritten, dict)
            else None
        )
        if not isinstance(llm_findings, list):
            llm_findings = []
        merged_findings = list(llm_findings) + list(programmatic_findings)
        rewritten = dict(rewritten) if isinstance(rewritten, dict) else {}
        rewritten["findings"] = merged_findings

        report: Dict[str, Any] = {
            "doc_type": "tasks",
            "attempted": True,
            "succeeded": True,
            "rewrote": rewritten != tasks_data,
            "findings": merged_findings,
            "input_content_hash": _compute_hash(original_json_text),
            "fixed_content_hash": _compute_hash(
                json.dumps(rewritten, ensure_ascii=False)
            ),
            "error": None,
            "mandatory": True,
        }

        applied = self._apply_tasks_rewrite(
            tasks_data=tasks_data,
            rewritten=rewritten,
            original_markdown=original_markdown,
            report=report,
        )
        report["applied"] = applied
        report["fixed_tasks"] = rewritten if applied else None

        try:
            write_self_review_report(self.plan_dir, "tasks", report)
        except Exception as exc:  # noqa: BLE001 — best-effort degrade
            _logger.warning(
                "tasks_generator self-review audit write failed: %s: %s",
                type(exc).__name__, exc,
            )

        logger = get_logger(plan_id=self.plan_dir.name)
        if logger is not None:
            logger.info(
                "tasks_self_review",
                f"tasks self-review applied={bool(applied)}; "
                f"tasks={len((rewritten or {}).get('tasks', []))}",
                phase="tasks_generation",
                data={
                    "doc_type": "tasks",
                    "findings_count": 0,
                    "rewrote": bool(report.get("rewrote")),
                    "applied": bool(applied),
                    "succeeded": True,
                },
            )

        if not applied:
            raise RuntimeError(
                "tasks self-review did not produce an applicable "
                "rewrite — refusing to promote the unaudited draft"
            )

    def _load_tasks_upstream_block(self) -> str:
        """Load architecture / test design as one upstream context.

        The LLM uses the upstream to verify task 13's API endpoint
        ownership, task 7's indicator scope, etc. Each section is
        optional — missing files are skipped silently.

        Import mode has neither of those documents. It does have the
        caller's ``import.json``, which stands in their place, so the
        review pass is shown that instead: a review that audits the task
        list against an upstream the reader cannot see is the model
        agreeing with itself.
        """
        if self.import_mode:
            return self._load_import_upstream_block()

        chunks: List[str] = []
        for label, path in (
            ("架构设计 arch-design.md", self.plan_dir / "arch-design.md"),
            ("测试设计 test-design.md", self.plan_dir / "test-design.md"),
        ):
            if not path.exists():
                continue
            try:
                body = path.read_text(encoding="utf-8")
            except OSError:
                continue
            chunks.append(
                f"## {label}\n{body[:6000]}\n"
            )
        return "\n".join(chunks)

    def _load_import_upstream_block(self) -> str:
        """The caller's material, as the review pass's upstream.

        Same truncation as the generated path's block — the first pass
        already read the whole file through ``Read``, and this pass only
        needs enough to check the rewrite against.
        """
        if not self.import_file.exists():
            return ""
        try:
            body = self.import_file.read_text(encoding="utf-8")
        except OSError:
            return ""
        return f"## 导入材料 import.json\n{body[:6000]}\n"

    def _collect_upstream_decisions(self) -> List[Tuple[str, int, str]]:
        """Instance method that walks the plan dir for arch / test
        design markdown and returns ``(kind, n, title)`` tuples.
        """
        results: List[Tuple[str, int, str]] = []
        for kind, name in (("arch", "arch-design.md"),
                            ("test", "test-design.md")):
            path = self.plan_dir / name
            if not path.exists():
                continue
            try:
                body = path.read_text(encoding="utf-8")
            except OSError:
                continue
            pat = re.compile(
                r"^###\s*决策点\s*(\d+)\s*[:：]\s*(.+?)$", re.M
            )
            for n, title in pat.findall(body):
                try:
                    results.append((kind, int(n), title.strip()))
                except ValueError:
                    continue
        return results

    def _compute_decision_coverage_findings(
        self, tasks_data: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        """Programmatically detect decision points that no task
        references and emit missing_coverage findings.

        The LLM self-review keeps returning 0 findings even when
        there are real coverage gaps; this deterministic check is
        the trustworthy fallback. The findings are merged into the
        LLM's own report so the operator sees the union.
        """
        decisions = self._collect_upstream_decisions()
        if not decisions:
            return []

        decision_to_tasks: Dict[Tuple[str, int], List[str]] = {}
        for t in tasks_data.get("tasks", []) or []:
            if not isinstance(t, dict):
                continue
            desc = t.get("description", "") or ""
            for kind, n, _title in decisions:
                # 2026-09-15: match on the kind prefix.
                #
                # The original bare pattern ``决策点\s*{n}`` did not
                # distinguish the two upstream documents, which number
                # their decision points independently. An ``arch 决策点 3``
                # citation therefore also satisfied ``test 决策点 3``, so a
                # genuine gap on the test side could be silently masked by
                # an unrelated arch reference — the check reported coverage
                # it had not actually verified. The generation prompt now
                # requires the kind-prefixed citation form
                # (``arch 决策点 N`` / ``test 决策点 N``), so this regex
                # matches the same contract the generator is told to honour.
                if re.search(rf"{kind}\s*决策点\s*{n}\b", desc):
                    decision_to_tasks.setdefault(
                        (kind, n), []
                    ).append(str(t.get("id")))

        findings: List[Dict[str, Any]] = []
        for kind, n, title in decisions:
            covered = decision_to_tasks.get((kind, n), [])
            if covered:
                continue
            findings.append({
                "severity": "high",
                "type": "missing_coverage",
                "location": f"{kind} 决策点 {n}",
                "finding": (
                    f"上游文档的 {kind} 决策点 {n}（{title}）没有任何 task 引用或实施。"
                    "second-pass LLM 持续漏报此类 missing_coverage，"
                    "本 finding 由 generator 程序化检测补全。"
                ),
                "action": (
                    f"新增至少一个 task 描述 {kind} 决策点 {n} 的实施，"
                    "并接到 depends_on 链。"
                ),
            })
        return findings

    @staticmethod
    def _extract_rewritten_tasks(
        llm_reply: str,
        fallback: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Pull the post-fix tasks dict out of the LLM reply.

        Accepted shapes (in priority order):
          1. A wrapper carrying the fix under ``fixed_content`` — **what
             the prompt actually asks for** — or the older ``fixed_tasks``.
          2. The reply is itself a valid tasks dict.
          3. The reply is markdown rendered by the LLM — fall back
             to ``_markdown_to_tasks`` (legacy contract).

        Shape 1 was missing until 2026-09-21: the extractor looked for
        ``tasks`` / ``fixed_tasks`` only, so a reply that followed the
        documented schema (``{"findings": […], "fixed_content": {…}}``)
        fell through to the ``"findings" in candidate`` branch and
        returned the *input unchanged*. The self-review then looked like
        a clean pass — ``rewrote: False``, ``findings: []`` — while
        silently discarding both the fix and the findings. Every
        iteration of the falsifiability loop was a no-op because of it.
        """
        if not isinstance(llm_reply, str) or not llm_reply.strip():
            return fallback

        candidate = _extract_first_json_object(llm_reply)
        if isinstance(candidate, dict):
            for key in ("fixed_content", "fixed_tasks"):
                inner = candidate.get(key)
                if isinstance(inner, dict) and isinstance(
                    inner.get("tasks"), list
                ):
                    return inner
            if "tasks" in candidate and isinstance(candidate["tasks"], list):
                # Either {"tasks":[...]} or {"requirement":..., "tasks":[...]}
                return candidate
            if "fixed_tasks" in candidate and isinstance(
                candidate["fixed_tasks"], dict
            ):
                return candidate["fixed_tasks"]
            if "findings" in candidate:
                # Wrapper without a fix — nothing to apply.
                return fallback

        # Fall back to the legacy markdown parser so we still pick
        # up older second-pass replies.
        try:
            return TasksGenerator._markdown_to_tasks(llm_reply, fallback)
        except Exception:
            return fallback

    def _apply_tasks_rewrite(
        self,
        tasks_data: Dict[str, Any],
        rewritten: Dict[str, Any],
        original_markdown: str,
        report: Dict[str, Any],
    ) -> bool:
        """Validate the rewrite and persist it.

        Returns True when tasks.json was actually overwritten with
        a valid rewrite (so the audit / log can record the apply
        step). Returns True for an idempotent "no changes" rewrite
        as well — the LLM reviewed the doc and found it clean.
        Raises on a structurally broken rewrite (no ``tasks`` key,
        id-set mismatch), and on a rewrite that reached outside the
        scope map the list was written under (R2.3) — the list that
        reaches the disk is the one that has to be inside it.
        """
        if not isinstance(rewritten, dict):
            raise RuntimeError(
                "tasks self-review rewrite is not a JSON object"
            )
        if "tasks" not in rewritten or not isinstance(rewritten["tasks"], list):
            raise RuntimeError(
                "tasks self-review rewrite is missing the tasks[] "
                "array — refusing to overwrite tasks.json"
            )

        # 1:1 id-set preservation. The LLM may add new tasks, but
        # we never accept a rewrite that drops an existing task —
        # the executor depends on the id set.
        original_ids = {
            str(t.get("id"))
            for t in tasks_data.get("tasks", [])
            if isinstance(t, dict) and t.get("id") is not None
        }
        rewritten_ids = {
            str(t.get("id"))
            for t in rewritten["tasks"]
            if isinstance(t, dict) and t.get("id") is not None
        }
        if original_ids and not original_ids.issubset(rewritten_ids):
            missing = sorted(original_ids - rewritten_ids)
            raise RuntimeError(
                f"tasks self-review rewrite dropped task ids: {missing!r}"
            )

        # Idempotent rewrite: same id set, same task count. The
        # LLM reviewed the draft and found it clean. Treat the
        # ``apply`` step as successful but a no-op so the generator
        # does not raise. This also covers the legacy passthrough
        # path where the test fixture's first-pass emit produces an
        # empty task list (e.g. ``{"tasks": []}``) — the second
        # pass through, with no changes, should still succeed.
        if (
            rewritten.get("tasks") == tasks_data.get("tasks")
            and (rewritten.get("requirement") or tasks_data.get("requirement"))
            == (tasks_data.get("requirement") or rewritten.get("requirement"))
        ):
            report["rewrote"] = False
            report["fixed_content_hash"] = report.get(
                "input_content_hash"
            )
            return True

        # Sanity: rewritten has the same top-level shape so callers
        # of tasks_data (e.g. _run_tasks_self_review's caller) keep
        # their expectations.
        merged: Dict[str, Any] = dict(tasks_data)
        merged["tasks"] = list(rewritten["tasks"])
        if "requirement" in rewritten and rewritten["requirement"]:
            merged["requirement"] = rewritten["requirement"]

        # -- R2.3: the scope check on the list that is about to be written
        # The self-review is the **last** writer of ``tasks.json``, and it
        # is a model: the fix it is invited to make — moving a task's
        # files to another path — is the very move that can leave the
        # scope map.  The first pass was checked; this one was not, so
        # the boundary the plan was estimated under was optional for the
        # writer that had the last word.
        #
        # The same deterministic check therefore runs here, on the list
        # that is about to reach the disk.  A violation fails the round
        # instead of being written: a task list nobody checked must
        # never reach the executor, whose ``files_to_modify`` promise
        # is what the executor checks writes against.
        #
        # No scope map means no check and no error — the fast lane
        # estimates nothing (R2.4), and there is then nothing to judge
        # the list against.  Note that nothing merges description paths
        # into ``files_to_modify`` on this path, so the list's own
        # ``files_to_modify`` *is* the declaration the check judges.
        scopes = self._active_scopes
        if scopes:
            violations = self._validate_files_within_scope(
                merged.get("tasks", []), scopes,
            )
            if violations:
                raise TasksGenerationError(
                    "scope violation: " + "; ".join(
                        _format_scope_violation(violation)
                        for violation in violations
                    ),
                    {
                        "error_type": "scope_violation",
                        "violations": violations,
                        "hint": (
                            "The self-review moved a task outside the file "
                            "scope the plan was estimated under. The rewrite "
                            "was not written; re-run the generation."
                        ),
                    },
                )

        self._write_tasks_file(merged, encoding="utf-8")

        # Reflect the rewrite in the in-memory dict so the caller
        # of ``generate()`` sees the post-fix tasks.
        tasks_data.clear()
        tasks_data.update(merged)
        report["rewrote"] = True
        return True

    @staticmethod
    def _tasks_to_markdown(tasks_data: Dict[str, Any]) -> str:
        """Render tasks.json into a Markdown form for the second LLM pass."""
        lines = [f"# 任务列表 — {tasks_data.get('requirement', '未命名需求')}", ""]
        for idx, task in enumerate(tasks_data.get("tasks", []) or []):
            if not isinstance(task, dict):
                continue
            task_id = task.get("id", str(idx + 1))
            title = task.get("title", "未命名任务")
            lines.append(f"### Task {task_id}: {title}")
            lines.append("")
            description = task.get("description", "")
            if description:
                lines.append(description)
                lines.append("")
            commands = task.get("test_commands") or (
                [task["test_command"]] if task.get("test_command") else []
            )
            if commands:
                lines.append(
                    "**Test commands:** " + "; ".join(commands)
                )
            files = task.get("files_to_modify") or []
            if files:
                lines.append(
                    "**Files to modify:** " + ", ".join(files)
                )
            depends = task.get("depends_on") or []
            if depends:
                lines.append(
                    "**Depends on:** " + ", ".join(depends)
                )
            lines.append("")
        return "\n".join(lines)

    @staticmethod
    def _markdown_to_tasks(
        markdown_text: str,
        original_tasks: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Parse a rewritten Markdown block back into tasks.json.

        Splits on ``### Task N`` headings, then matches each block to
        the original task by ``id`` and patches editable fields. Task
        order is preserved (we copy fields into the original dict
        in-place, never reorder). New tasks that the LLM introduces
        are dropped — the executor matches by id and an id we did
        not generate is unschedulable.
        """
        if not isinstance(markdown_text, str) or not markdown_text.strip():
            raise ValueError("self-review rewrite returned empty content")

        # Split on `### Task <id>: <title>` headings.
        blocks = re.split(r"(?m)^###\s+Task\s+([^:\n]+):\s*([^\n]*)\n", markdown_text)
        # blocks layout: [preamble, id1, title1, body1, id2, title2, body2, ...]
        parsed_tasks: Dict[str, Dict[str, Any]] = {}
        if len(blocks) >= 4:
            iterator = iter(blocks[1:])
            for task_id_raw, _title, body in zip(iterator, iterator, iterator):
                task_id = task_id_raw.strip()
                parsed_tasks[task_id] = TasksGenerator._parse_task_block(
                    task_id, body
                )

        patched_tasks: List[Dict[str, Any]] = []
        for original in original_tasks.get("tasks", []) or []:
            if not isinstance(original, dict):
                continue
            original_id = str(original.get("id", "")).strip()
            if original_id in parsed_tasks:
                merged = dict(original)
                merged.update(parsed_tasks[original_id])
                patched_tasks.append(merged)
            else:
                patched_tasks.append(original)

        if not patched_tasks:
            raise ValueError(
                "self-review rewrite lost every task — refusing to "
                "overwrite tasks.json"
            )

        patched = dict(original_tasks)
        patched["tasks"] = patched_tasks
        return patched

    @staticmethod
    def _parse_task_block(task_id: str, body: str) -> Dict[str, Any]:
        """Extract editable fields from a single task block.

        Captures ``test_commands`` / ``test_command`` and
        ``files_to_modify`` from the ``**Key:** value`` lines. The
        description block is taken verbatim from everything that is
        not a recognised metadata line. Structural fields (``id``,
        ``priority``, ``category``, ``status``, ``depends_on``,
        ``project_dir``) are intentionally preserved from the
        original tasks.json — the second LLM is not allowed to
        mutate them.
        """
        if not isinstance(body, str):
            return {}

        editable: Dict[str, Any] = {"id": task_id}

        # Extract structured "Key: value" lines.
        for key in ("test_commands", "test_command", "files_to_modify",
                    "depends_on"):
            pattern = re.compile(
                rf"(?m)^\s*\*\*{re.escape(key)}\*\*:\s*(.+?)\s*$"
            )
            match = pattern.search(body)
            if not match:
                continue
            raw = match.group(1).strip()
            if key == "test_commands":
                commands = [
                    part.strip().rstrip(";")
                    for part in re.split(r"[;,]\s*", raw)
                    if part.strip()
                ]
                editable["test_commands"] = commands
                editable.pop("test_command", None)
            elif key == "test_command":
                editable["test_command"] = raw
                editable.pop("test_commands", None)
            elif key == "files_to_modify":
                files = [
                    part.strip().rstrip(",")
                    for part in re.split(r"[;,]\s*", raw)
                    if part.strip()
                ]
                editable["files_to_modify"] = files
            elif key == "depends_on":
                deps = [
                    part.strip().rstrip(",")
                    for part in re.split(r"[;,]\s*", raw)
                    if part.strip()
                ]
                editable["depends_on"] = deps

        # Description: every line NOT matching a metadata key.
        description_lines: List[str] = []
        _meta_re = re.compile(
            r"^\s*\*\*(?:test_commands?|test_command|"
            r"files_to_modify|depends_on)\*\*:"
        )
        for line in body.splitlines():
            if _meta_re.match(line):
                continue
            description_lines.append(line.rstrip())
        description = "\n".join(description_lines).strip()
        if description:
            editable["description"] = description

        return editable

    def _run_preflight_gate(self) -> None:
        """Run the DP2 preflight cross-document consistency check.

        Behavior:
          * ``plan_state.flags.preflight_enabled == False`` → skip
            entirely (no LLM call, no report written).
          * Otherwise, invoke ``PreFlightReviewer.run`` with the plan
            id resolved from ``plan_dir.name``.
          * If the reviewer reports ``high_count >= 1`` → raise
            ``PreflightFailedError`` and DO NOT write tasks.json.
          * If the reviewer itself raises → log a warning and treat
            as degraded pass (do NOT block task generation, per the
            spec boundary condition).

        The reviewer's ``plans_root`` is set to ``plan_dir.parent`` so
        the canonical ``plans/<plan_id>/preflight_report.json`` path
        continues to work whether the caller passes a ``plans/<id>``
        directory or a project-relative plan directory.
        """
        if not self._is_preflight_enabled():
            return

        plans_root = self.plan_dir.parent
        plan_id = self.plan_dir.name

        reviewer = PreFlightReviewer(self.coding_tool, plans_root=plans_root)
        try:
            report = reviewer.run(plan_id)
        except Exception as exc:
            # Per spec: preflight throwing → log warning, treat as
            # degraded pass. Do NOT block task generation.
            _logger.warning(
                "Preflight reviewer raised %s for plan %s; "
                "treating as degraded pass: %s",
                type(exc).__name__, plan_id, exc,
            )
            return

        high_count = int(report.get("high_count", 0)) if isinstance(report, dict) else 0
        if high_count > 0:
            findings = report.get("findings", []) if isinstance(report, dict) else []
            high_findings = [f for f in findings if isinstance(f, dict) and f.get("severity") == "high"]
            raise PreflightFailedError(
                f"Preflight cross-document review found {high_count} high-severity "
                f"mismatch(es); aborting tasks generation. "
                f"Fix the highlighted gaps in PRD / arch / test design and re-run.",
                findings=high_findings,
                report=report,
            )

    def _is_preflight_enabled(self) -> bool:
        """Read the ``preflight_enabled`` flag from ``plan-state sidecar``.

        Defaults to ``True`` when the file is missing or the flag is
        absent, matching the DP2 contract that preflight is opt-out
        (the gate runs unless explicitly disabled).
        """
        state_file = self.plan_dir / PLAN_STATE_FILENAME
        if not state_file.exists():
            return True
        try:
            with open(state_file, "r", encoding="utf-8") as fp:
                state = json.load(fp)
        except (OSError, ValueError):
            # Corrupt or unreadable state — fall back to the safe default
            # (preflight runs). This matches the ``PreFlightReviewer``'s
            # own tolerance for missing plan-state sidecar.
            return True
        if not isinstance(state, dict):
            return True
        flags = state.get("flags", {})
        if not isinstance(flags, dict):
            return True
        return bool(flags.get("preflight_enabled", True))

    def _load_prd(self) -> str:
        if self.prd_json.exists():
            from prd_generator import PRDGenerator
            with open(self.prd_json, "r", encoding="utf-8") as f:
                prd_data = json.load(f)
            return PRDGenerator.prd_to_markdown(prd_data)
        with open(self.prd_md, "r") as f:
            return f.read()

    # ---- Upstream-doc references (path-only, v15 with M1) ---------
    # Governing principle: pass the path, not the content — let the
    # agent Read one decision point (DP) at a time.
    #
    # v11 (commit 19a5c30) tried this with --print mode but
    # failed — --print does NOT expose tool definitions, so the
    # LLM cannot actually Read the file. The LLM saw "PRD at
    # /path" + "请根据以上内容生成开发任务列表" and returned
    # ``{tasks: []}`` because it had no requirement information.
    #
    # v12 (commit bfb2587) re-introduced inline bodies so the LLM
    # had the upstream content directly.
    #
    # M1 (commit 3fb6517) migrated query_json to interactive mode,
    # which exposes the full Read/Bash/Edit tool set. With M1, the
    # original v11 path-only approach works: the LLM can now
    # ``Read`` the upstream docs and emit informed tasks.
    #
    # v15 contract: every upstream doc is referenced by PATH ONLY.
    # We provide a structured hint (doc_label, file path) plus an
    # explicit instruction to Read one DP at a time. No body
    # content is inlined. The LLM must use Read tool to fetch
    # the actual content; this is the whole point of M1.
    @staticmethod
    def _format_doc_reference(doc_label: str, path: Path) -> str:
        """Format a one-line upstream-doc reference.

        Emits an explicit hint that the LLM should Read the path
        one DP at a time, so the LLM never has to load the full
        doc into its context window at once.
        """
        return (
            f"{doc_label}（路径：{path}）：\n"
            f"  请使用 Read 工具**逐步**阅读本文档，"
            f"一次只读一个决策点（DP），不要一次性 Read 全文。"
        )

    def _summarise_prd(self) -> str:
        """Path-only reference for the PRD.

        Governing rule: do not inline the PRD text. Tell
        the LLM where the file is and to Read one DP at a time so
        the LLM never has to load the full PRD into its context
        window at once. Works because M1's interactive mode
        exposes the Read tool to the LLM.
        """
        if self.prd_json.exists():
            path = self.prd_json
        elif self.prd_md.exists():
            path = self.prd_md
        else:
            return ""  # No PRD on disk; let the LLM fall back to interview.
        return self._format_doc_reference("PRD 文档", path)

    def _summarise_arch_design(self) -> Optional[str]:
        """Path-only reference for the architecture design."""
        arch_file = self.plan_dir / "arch-design.md"
        if not arch_file.exists():
            return None
        return self._format_doc_reference("架构设计文档", arch_file)

    def _summarise_test_design(self) -> Optional[str]:
        """Path-only reference for the test design."""
        test_file = self.plan_dir / "test-design.md"
        if not test_file.exists():
            return None
        return self._format_doc_reference("测试设计文档", test_file)

    def _load_review_context(self) -> Optional[str]:
        if not self.review_file.exists():
            return None
        with open(self.review_file, "r") as f:
            review = json.load(f)

        rejected = [item for item in review.get("items", []) if item.get("status") == "rejected"]
        if not rejected:
            return None

        lines = []
        for item in rejected:
            lines.append(f"- [{item['title']}] 拒绝原因: {item.get('note', '无')}")
        return "\n".join(lines)

    def _load_domain_knowledge(self) -> Optional[str]:
        """Load domain knowledge from config if available."""
        try:
            from config_loader import load_config_by_name
            config = load_config_by_name("coding")
            if config and config.domain_knowledge:
                return config.domain_knowledge
        except Exception:
            pass
        return None

    def _load_arch_design(self) -> Optional[str]:
        """Load architecture design if available."""
        arch_file = self.plan_dir / "arch-design.md"
        if arch_file.exists():
            with open(arch_file, "r", encoding="utf-8") as f:
                return f.read()
        return None

    def _load_test_design(self) -> Optional[str]:
        """Load test design if available."""
        test_file = self.plan_dir / "test-design.md"
        if test_file.exists():
            with open(test_file, "r", encoding="utf-8") as f:
                return f.read()
        return None

    def _load_skip_notice(self) -> Optional[str]:
        """Build a skip notice from BOTH PRD review and test review, if any.

        Aggregation strategy:
        - PRD review status=skipped → user explicitly said this PRD decision point
          should not propagate to arch / test / tasks.
        - Test review status=skipped → user explicitly said this test decision point
          should not become a task.
        - Both lists are surfaced to the LLM so it doesn't generate tasks implementing
          or testing the skipped topics.
        """
        import json
        sections = []

        # PRD review skips
        if self.review_file.exists():
            try:
                with open(self.review_file, "r", encoding="utf-8") as f:
                    review = json.load(f)
                prd_skipped = [
                    i for i in review.get("items", []) if i.get("status") == "skipped"
                ]
                if prd_skipped:
                    bullet = "\n".join(
                        f"  - 决策点 {i['index']}: {i.get('title', '') or '(无标题)'}"
                        for i in prd_skipped
                    )
                    sections.append(
                        f"以下 {len(prd_skipped)} 个 PRD 决策点已被用户 SKIP(在 PRD review 阶段):\n"
                        f"{bullet}\n不得为这些主题生成任何开发任务(包括代码修改、CLI 工具、"
                        f"回测脚本、报告生成等)。"
                    )
            except Exception:
                pass

        # Test review skips
        test_review_file = self.plan_dir / "test-review.json"
        if test_review_file.exists():
            try:
                with open(test_review_file, "r", encoding="utf-8") as f:
                    test_review = json.load(f)
                test_skipped = [
                    i for i in test_review.get("items", []) if i.get("status") == "skipped"
                ]
                if test_skipped:
                    bullet = "\n".join(
                        f"  - {i.get('title', '') or '(无标题)'}"
                        for i in test_skipped
                    )
                    sections.append(
                        f"以下 {len(test_skipped)} 个测试决策点已被用户 SKIP(在 test review 阶段):\n"
                        f"{bullet}\n不得为这些被 SKIP 的测试生成任何实现任务。"
                    )
            except Exception:
                pass

        if not sections:
            return None
        return (
            "## ⚠️ 重要:用户已 SKIP 的决策点(必须遵守)\n"
            + "\n\n".join(sections)
        )

    @staticmethod
    def _postprocess_extract_from_desc(
        description: str,
        known_ids: Optional[set[str]] = None,
    ) -> list:
        """Extract ``depends_on`` task ids from a task description.

        **Only a brace group declares a prerequisite** (2026-11-04).
        The trigger word still says "this sentence declares
        prerequisites"; the braces say which ids it declares.  Text
        outside the braces is prose and is never read as an id.

        Recognised patterns:

          - ``前置条件：任务 {1} 已完成。``
          - ``前置条件：任务 {1-4} 已完成。``  (range → 1, 2, 3, 4)
          - ``依赖：任务 {2,5} 已完成``         (list → 2 and 5)
          - ``前置条件/依赖：已完成 任务 {1-2}。``
          - ``前置条件：任务 1-4 已完成。``      (bare → prose, ignored)

        The function returns the list of task ids parsed from the
        description, e.g. ``['1','2','3','4']`` for
        ``"前置条件：任务 {1-4} 已完成"``.  Returns ``[]`` when no
        recognised trigger word is found, when the trigger sentence
        carries no brace group, or when no task id can be parsed.

        Args:
            description: The task description to scan.
            known_ids: The ids that exist in the plan.  Used to tell a
                hierarchical id ("1-2") from a range ("1-4"): a known id
                is kept whole, an unknown two-segment token is expanded.
                ``None`` means "unknown plan" — every token is then kept
                literal.

        Boundary cases:

          - ``description`` is empty / ``None`` / non-string -> ``[]``
          - no trigger word ("前置条件" / "依赖" + a colon) -> ``[]``
          - trigger word but no brace group in that sentence -> ``[]``
          - a brace group outside the trigger's sentence (a fenced code
            block further down the description) -> not parsed

        Implementation note: the validator
        (``backend/agent.py::_extract_desc_dep_ids``) is the reference
        implementation of this rule — it enforces that the desc and the
        data agree, while this function *creates* the data.  Two
        hand-written parsers would drift apart (and did: the generator
        used to read a bare "1-4" as one literal id), so the generator
        calls the validator's parser instead of copying it.  The import
        is local because ``agent`` pulls in the whole executor stack
        and the generator needs nothing else from it.
        """
        from agent import _extract_desc_dep_ids

        return _extract_desc_dep_ids(description, known_ids=known_ids)

    @staticmethod
    def _postprocess_depends_on(
        tasks: list,
        known_ids: Optional[set[str]] = None,
    ) -> None:
        """Resolve ``depends_on`` for every task (3-tier fallback).

        The prompt explicitly asks the LLM to emit ``depends_on``, but
        LLM output formatting is unreliable: the field may be missing,
        empty, or fail JSON parsing.  To guarantee the downstream
        executor (``agent._build_layers``) always sees a well-formed
        ``depends_on`` array, we run a 3-tier fallback on every task:

          1. If the LLM emitted a non-empty ``depends_on`` list, keep it
             as-is.
          2. Otherwise try to extract ids from the description's
             "前置条件/依赖" hint via ``_postprocess_extract_from_desc``.
          3. Otherwise infer from the task id (e.g. "1-2" -> ["1"]) via
             ``_postprocess_infer_from_id``.

        ``setdefault('depends_on', [])`` guarantees the field is always
        present, even when both extraction and inference yield an empty
        list (top-level tasks).

        Args:
            tasks: The task dicts to fix up — mutated in place.
            known_ids: The plan's full id set, handed to the desc parser
                so it can tell a hierarchical id from a range.  ``None``
                derives the set from ``tasks`` itself.
        """
        if known_ids is None:
            known_ids = {
                str(task.get("id"))
                for task in tasks
                if task.get("id") is not None
            }

        for task in tasks:
            existing = task.get("depends_on")
            if not existing or not isinstance(existing, list) or len(existing) == 0:
                desc = task.get("description", "") or ""
                extracted = TasksGenerator._postprocess_extract_from_desc(
                    desc, known_ids=known_ids
                )
                if extracted:
                    task["depends_on"] = extracted
                else:
                    task["depends_on"] = TasksGenerator._postprocess_infer_from_id(
                        task.get("id", "")
                    )
            task.setdefault("depends_on", [])

    @staticmethod
    def _postprocess_infer_from_id(task_id: str) -> list:
        """Infer ``depends_on`` from a hierarchical task id.

        Convention: a task whose id is a flat number ("1", "2") has
        no parent — returns ``[]``. A hierarchical id like "1-2"
        depends on its direct parent ("1"). Deeper hierarchies like
        "1-2-3" depend on the immediate parent ("1-2").

        Boundary cases:

          - empty / ``None`` task id -> ``[]``
          - flat id "1" / "2" -> ``[]`` (no parent)
          - "1-2" -> ``["1"]``
          - "1-2-3" -> ``["1-2"]``
          - "2-3" -> ``["2"]``

        The function deliberately returns only the **direct** parent
        (not the full ancestor chain) because (a) the prompt asks the
        LLM to keep ``depends_on`` minimal, and (b) the executor's
        layer builder walks transitive closures anyway.
        """
        if not task_id or not isinstance(task_id, str):
            return []
        if "-" not in task_id:
            return []
        parts = task_id.split("-")
        if len(parts) < 2:
            return []
        return ["-".join(parts[:-1])]

    #: The extensions a description path may end in.
    _PATH_EXTENSIONS = (
        r"(?:py|js|ts|jsx|tsx|java|kt|go|rs|"
        r"c|cpp|h|hpp|cs|rb|php|swift|m|mm|sh|bash|"
        r"yaml|yml|json|toml|md)"
    )

    # Regex for backfilling files_to_modify from description text.
    #
    # 2026-12-21: two branches, one capture group.
    #
    # * Branch 1 (unchanged): ``\b`` + path body + extension. It cannot
    #   start at a dot — the word boundary in ``.github/workflows/ci.yml``
    #   sits between ``.`` and ``g``, so the match began at ``g`` and
    #   produced ``github/workflows/ci.yml``: a path that exists nowhere
    #   in the repo, which the scope check then rejects (422
    #   ``scope_violation``).
    # * Branch 2 (new): a path that *starts* with a dot, matched whole.
    #   Its lookbehind refuses a dot that follows a path character, so a
    #   dotted spelling is only taken on its own — ``foo/.github/x.yml``
    #   stays branch 1's business (branch 1 already matches it whole).
    #   Its lookahead refuses a dot that is followed by ``/`` or ``.``:
    #   ``./backend/main.py`` / ``../scripts/run.sh`` / ``...main.py``
    #   are *relative-path prefixes*, not directories whose name starts
    #   with a dot.  The prefix belongs to the way the path was written,
    #   not to the path: a scope entry names ``backend/main.py``, and
    #   ``./backend/main.py`` would cover nothing.  Those fall back to
    #   branch 1, which drops the prefix (see below).
    #
    # The optional prefix outside the capture group (2026-12-21) is what
    # makes that fallback reach ``files_to_modify``: ``./backend/main.py``
    # is matched *with* its prefix — so the match no longer starts right
    # after a ``/`` and the caller's "the match is preceded by a slash"
    # guard (which is there for absolute paths) does not drop it — but
    # the prefix is outside the group, so group 1 is the bare path
    # ``backend/main.py``.  Without it the guard would read the ``/`` of
    # ``./`` as the root of an absolute path and drop the file.
    #
    # Branch 1 is deliberately left intact: it is what makes an absolute
    # path come back *without* its leading slash (``/Users/x/y.py`` →
    # ``Users/x/y.py``), which the caller's "the match is preceded by a
    # slash" guard drops. Both branches live inside one capture group, so
    # ``match.group(1)`` is the path either way.
    _PATH_REGEX = re.compile(
        r"(?:\.{1,2}/)?"
        r"(\b[a-zA-Z0-9_./-]+\." + _PATH_EXTENSIONS + r"\b"
        r"|(?<![A-Za-z0-9_./-])\.(?![/.])[a-zA-Z0-9_./-]*\."
        + _PATH_EXTENSIONS + r"\b)"
    )

    # 2026-09-15: extensionless module paths (``backend/failure_miner/
    # normalizer``) written by the generator in its 修改位置 sections.
    # ``_PATH_REGEX`` above requires a file extension, so module-style
    # references extracted 0 paths and every task degraded to the
    # ``__UNKNOWN_MODIFICATIONS__`` sentinel.
    #
    # The lookahead rejects the shapes the caller must not mistake for
    # a module:
    #   * a trailing ``/`` (``backend/failure_miner/``) — the directory
    #     itself, not a file inside it;
    #   * a trailing ``.<ext>`` (``scripts/runners/run_x.sh``) — a real
    #     file whose extension ``_PATH_REGEX`` already extracted, so
    #     guessing ``.py`` would invent a path that does not exist (and
    #     would still pass validator step-3 via the "parent exists →
    #     file to be created" rule, so the executor would build the
    #     wrong artefact).
    #
    # 2026-12-28: the lookahead also refuses to continue into the SAME
    # token. It used to be ``(?![./])``, which refused only ``.`` and
    # ``/``: on ``docs/framework-map/annotations.json`` the engine
    # backtracked the last segment down to ``docs/framework-`` (the
    # ``-`` is a non-word character, so the trailing ``\b`` still
    # held), and pass 2b appended ``.py`` → ``docs/framework-.py``.
    # ``docs/`` exists, so the "parent exists → file to be created"
    # rule accepted it, and the scope check then killed the plan with
    # ``scope violation: id=13 -> docs/framework-.py``.
    #
    # Refusing every further path character (``[A-Za-z0-9_./-]``) means
    # a match can only ever END at a real token boundary — it can never
    # be a prefix of a longer path.
    _MODULE_PATH_REGEX = re.compile(
        r"\b((?:backend|frontend|tools|scripts|tests|docs)"
        r"(?:/[A-Za-z0-9_-]+)+)\b(?![A-Za-z0-9_./-])"
    )

    #: The last character of a module-path segment must be an
    #: identifier character. The module regex above matches ASCII
    #: segments only, so a segment ending in ``-`` (``docs/framework-``)
    #: is a truncated token — the path was cut off mid-word — and
    #: ``docs/framework-.py`` is a fabricated path. The regex boundary
    #: cannot always see the continuation (a CJK character right after
    #: the path does not trip the ASCII-only lookahead), so pass 2b
    #: checks the tail itself.
    _MODULE_SEGMENT_TAIL_RE = re.compile(r"[A-Za-z0-9_]\Z")

    # 2026-09-15: "creates a package / package directory" statements in
    # the 修改位置 section, e.g. ``新建包目录 `backend/failure_miner/```.
    # Used by ``_infer_package_dependencies`` to wire the semantic
    # dependency "modules inside the package depend on the task that
    # creates the package" — a dependency prose never states (task
    # descriptions say 前置条件：无 for such tasks).
    _PKG_DIR_REGEX = re.compile(
        r"新建包(?:目录)?\s*[`'\"]?([A-Za-z0-9_./-]+?)[`'\"]?(?=[，,。；;\s)]|$)"
    )

    # Test-file candidates for the test_command backfill: any path
    # under a ``tests/`` directory, with or without the ``.py``
    # suffix (the generator writes them extensionless).
    _TEST_FILE_REGEX = re.compile(
        r"\b((?:[A-Za-z0-9_.-]+/)*tests?/[A-Za-z0-9_./-]*)\b(?!/)"
    )

    # Body of the ``## 修改位置`` section, up to the next ``##`` heading.
    _MOD_SECTION_RE = re.compile(
        r"^##\s*修改位置\s*$(.*?)(?=^##\s|\Z)", re.M | re.S
    )

    def _extraction_scope(self, description: str) -> str:
        """Return the text the path / module / test-file extractors scan.

        The ``## 修改位置`` section is the authoritative declaration of
        what a task creates and modifies. Prose elsewhere in the
        description (背景 / 输入示例 / 边界条件) routinely mentions files
        that are NOT deliverables — an operator's absolute path, a shared
        cron file that lives outside the repo — and scanning the whole
        description turned those into ``files_to_modify`` entries. An
        absolute path was the worst case: the leading ``/`` is not part
        of the regex match, so ``/Users/x/y.py`` came back as the bogus
        repo-relative ``Users/x/y.py``.

        Falls back to the whole description when the section is absent,
        preserving the behaviour earlier callers rely on.
        """
        m = self._MOD_SECTION_RE.search(description or "")
        return m.group(1) if m else (description or "")

    #: Wall-clock ceiling for one command's pre-work probe. Short on
    #: purpose: a vacuous command returns in milliseconds — it only reads
    #: a file — so anything still running after a minute is a real test
    #: and the probe already has its answer. The probe never waits for a
    #: real suite to finish, so its cost is bounded by "distinct commands
    #: x timeout", not by the suite's runtime.
    FALSIFIABILITY_TIMEOUT_S = 60

    #: Set to a non-empty value to skip the probe. Needed when the target
    #: project cannot execute in the current environment (missing
    #: toolchain, offline): every command would otherwise look vacuous
    #: and the whole plan would be reported as unverifiable.
    FALSIFIABILITY_ENV = "PDT_DISABLE_FALSIFIABILITY_PROBE"

    #: Total number of self-review passes allowed while trying to make
    #: every command falsifiable, *including* the mandatory first one.
    #: Three is enough for the rewrite to land in practice; each extra
    #: round is a full LLM round-trip over the whole tasks.json, so this
    #: is a cost cap as much as a quality one.
    FALSIFIABILITY_MAX_ROUNDS = 3

    #: Path-looking tokens inside a command. Used only for the
    #: "does the command point at something that already exists?"
    #: discriminator below — not for deciding anything on its own.
    _PATH_TOKEN_RE = re.compile(
        r"[\w][\w./-]*\.(?:py|rs|ts|tsx|js|jsx|mjs|cjs|json|toml|ya?ml|css|sh)"
    )

    _CD_RE = re.compile(r"^\s*cd\s+(?P<dir>[^\s&;|]+)")

    def _effective_cwd(self, command: str, project_dir: Path) -> Path:
        """Directory ``command`` actually runs in, honouring a leading ``cd``.

        Path tokens in ``cd frontend-app && npx vitest run a/b.spec.ts``
        resolve against ``frontend-app``, not the project root. Without
        this the existence hint is wrong for every command that changes
        directory — which is most of them. The hint then reports "no such
        file" for spec files that *do* exist, which flips the task's
        ``likely`` label.
        """
        match = self._CD_RE.match(command)
        if match is None:
            return project_dir
        target = match.group("dir").strip("\"'")
        home = str(Path.home())
        if target == "$HOME" or target.startswith("$HOME/"):
            target = home + target[len("$HOME"):]
        candidate = Path(target)
        return candidate if candidate.is_absolute() else project_dir / candidate

    def _existing_paths_in(self, command: str, project_dir: Path) -> List[str]:
        """Path-looking tokens of ``command`` that exist under its cwd."""
        cwd = self._effective_cwd(command, project_dir)
        found: List[str] = []
        for token in self._PATH_TOKEN_RE.findall(command):
            if token in found:
                continue
            try:
                if (cwd / token).exists():
                    found.append(token)
            except OSError:
                continue
        return found

    def probe_falsifiability(
        self, tasks: list, timeout: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Report which task commands already pass *before* the work runs.

        A task's completion verdict cross-checks the subagent's
        ``TEST_RESULT`` claim against the command's exit code. That
        second signal is worth nothing unless the command can fail:
        if it already exits 0 on the untouched tree, it will exit 0
        whatever the subagent does. This is the RED step of TDD,
        applied to generated tasks.

        **This reports, it does not reject.** Three different situations
        produce the same "exit 0 before the work", and they need
        different resolutions:

        * **A — the feature already exists.** The task is redundant and
          should be dropped. (Either an earlier task implemented it, or
          it predates the plan — in which case the plan was generated
          without reconciling against the current codebase.)
        * **B — the command targets an artifact that already exists and
          does not cover this task's change.** The classic shape is
          "append cases to an existing spec file": that file passes
          before and after, so its exit code never moves. The task is
          real; the command is wrong.
        * **C — the command is vacuous by construction.** Self-referential
          probes, ``echo pass``, reading a file and comparing strings.

        The probe cannot tell them apart on its own — every one of them
        looks like ``exit 0``. What it can add is the mechanical half of
        the discriminator: whether the command's path-like arguments
        already exist. A command that points *only* at pre-existing
        artifacts is B or C; one that points at something not yet on
        disk and still exits 0 is more likely A (or a runner that
        passed with nothing to run). ``likely`` in the report is that
        heuristic, labelled as such — the resolution stays a decision,
        not a silent edit.

        Results are written to ``plan_dir/falsifiability_report.json``
        and returned.
        """
        report: Dict[str, Any] = {
            "plan_id": self.plan_dir.name,
            "timeout_seconds": timeout or self.FALSIFIABILITY_TIMEOUT_S,
            "skipped": False,
            "checked": 0,
            "vacuous": [],
            "unreachable": [],
            # Commands the probe refused to execute because no workspace
            # was declared for them. See the guard in the task loop.
            "not_probed": [],
        }
        if os.environ.get(self.FALSIFIABILITY_ENV) not in (None, "", "0"):
            report["skipped"] = True
            report["skip_reason"] = f"{self.FALSIFIABILITY_ENV} is set"
            return report

        probe_timeout = timeout or self.FALSIFIABILITY_TIMEOUT_S
        cache: Dict[str, Tuple[bool, str]] = {}

        for task in tasks:
            if not isinstance(task, dict):
                continue
            project_dir = task.get("project_dir") or ""
            cwd = str(project_dir) if project_dir else None

            for reference, issue in find_unreachable_targets(task):
                report["unreachable"].append({
                    "task_id": str(task.get("id", "<no-id>")),
                    "title": str(task.get("title", ""))[:120],
                    "code": issue.code,
                    "detail": issue.detail,
                    "reference": str(reference)[:200],
                })

            for command in commands_of(task):
                # 2026-09-22 — never execute with an inherited cwd.
                #
                # With no declared workspace, ``cwd`` was ``None``, which
                # ``subprocess.run`` reads as "inherit the current
                # working directory" — i.e. the backend's own checkout. Two things
                # are wrong with that:
                #
                #   1. The verdict describes nothing. A command's exit
                #      code only means something relative to the tree it
                #      runs in; running it in the backend's cwd answers a question
                #      nobody asked.
                #   2. It EXECUTES an LLM-authored shell command inside
                #      the this repositorysitory.
                #
                # (2) is not hypothetical. the backend's own unit fixture emits
                # ``test_command="pytest tests/ -v"``; with no
                # ``project_dir`` declared, the probe ran it in
                # ``backend/`` — a nested pytest over the entire suite,
                # which re-entered this very test. The outer runner's
                # 60s timeout killed its own process but left the child
                # pytest running, and the recursive orphans starved the
                # GitHub runner until it lost communication with the
                # server 48 minutes later (runs 35725371222 / 35077046987
                # — identical signature, no logs uploaded).
                #
                # 2026-09-23: the rule now lives in the shared
                # ``probe_scope_is_usable`` predicate so the repair-side
                # probe (``RepairTaskGenerator._passes_falsifiability``)
                # cannot drift away from it — which is exactly what it
                # did when this guard was first added here alone.
                usable, unusable_reason = probe_scope_is_usable(project_dir)
                if not usable:
                    report["not_probed"].append({
                        "task_id": str(task.get("id", "<no-id>")),
                        "title": str(task.get("title", ""))[:120],
                        "command": command,
                        "detail": (
                            f"refusing to execute this command: "
                            f"{unusable_reason}"
                        ),
                    })
                    continue
                if command not in cache:
                    cache[command] = check_falsifiable(
                        command, cwd=cwd, timeout=probe_timeout,
                    )
                ok, detail = cache[command]
                report["checked"] += 1
                if ok:
                    continue
                existing = (
                    self._existing_paths_in(command, Path(project_dir))
                    if project_dir else []
                )
                report["vacuous"].append({
                    "task_id": str(task.get("id", "<no-id>")),
                    "title": str(task.get("title", ""))[:120],
                    "command": command,
                    "detail": detail,
                    "existing_paths": existing,
                    # Observed fact, not a verdict. Both values describe
                    # *why the command cannot express this task's delta*:
                    # it either points at something already on disk, or
                    # names no artifact at all — the shape of a
                    # module-wide runner filter (`cargo test --lib x`,
                    # `pytest -k y`) that passes with zero tests
                    # collected: `cargo test --lib no_such_test` exits 0.
                    "likely": (
                        "references_existing_artifact" if existing
                        else "references_no_new_artifact"
                    ),
                })

        if report["vacuous"]:
            print(
                f"[TasksGenerator] {len(report['vacuous'])} command(s) already "
                f"exit 0 BEFORE the work is done — they cannot certify a fix:"
            )
            for item in report["vacuous"]:
                print(
                    f"[TasksGenerator]   task {item['task_id']} "
                    f"({item['likely']}): {item['command'][:140]}"
                )
                if item["existing_paths"]:
                    print(
                        f"[TasksGenerator]     points at existing artifact(s): "
                        f"{', '.join(item['existing_paths'][:3])}"
                    )

        if report["unreachable"]:
            print(
                f"[TasksGenerator] {len(report['unreachable'])} unreachable "
                f"target(s) — the command or the declared path can never work:"
            )
            for item in report["unreachable"]:
                print(
                    f"[TasksGenerator]   task {item['task_id']} "
                    f"({item['code']}): {item['reference'][:140]}"
                )

        try:
            out = Path(self.plan_dir) / "falsifiability_report.json"
            out.write_text(
                json.dumps(report, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError as exc:  # pragma: no cover - disk full / perms
            print(f"[TasksGenerator] could not write falsifiability report: {exc}")

        return report

    def _backfill_files_to_modify_from_description(
        self, tasks: list, project_dir: Optional[str] = None
    ) -> list:
        """Replace empty ``files_to_modify`` with sentinel and merge
        description-extracted paths so the framework validator's step-3
        never rejects.

        Two passes per task:
          1. ``files_to_modify=[]`` or missing → sentinel
             ``["__UNKNOWN_MODIFICATIONS__"]`` so validator step-3
             accepts the task.
          2. Scan the task's description for relative source-file
             paths (e.g. ``backend/agent.py``, ``tests/test_foo.py``)
             and merge into ``files_to_modify``. Salvages LLM output
             that forgot to list files explicitly but did write them
             in the description.

        Path hygiene (each candidate is skipped if):
          - empty
          - contains ``://`` (URL)
          - starts with ``/`` (absolute path — never valid here)
          - equals the sentinel itself
          - already in the existing set

        Hard cap: sentinel + at most 5 paths per task. Tasks that
        exceed this are split downstream by
        ``_enforce_files_to_modify_limit``.

        Args:
          tasks: Raw task dicts from the LLM (pre-validator).
          project_dir: Optional project root. Currently unused —
            kept for future per-workspace backfill (e.g. skipping
            paths that do not exist on disk).

        Returns:
          The same list, mutated in place.
        """
        sentinel = UNKNOWN_MODIFICATIONS_SENTINEL
        # 2026-09-15: repo root for the pass-2b parent-exists guard.
        repo_root = self._find_repo_root()
        for task in tasks:
            if not isinstance(task, dict):
                continue
            existing = task.get("files_to_modify")
            # Pass 1: empty / missing → sentinel.
            if not existing:
                task["files_to_modify"] = [sentinel]
                existing = [sentinel]
            # Pass 2: scan description for paths.
            description = task.get("description") or ""
            if not description:
                continue
            # 2026-09-15: restrict all three extraction passes to the
            # 修改位置 section (whole description when absent) — see
            # ``_extraction_scope``.
            scope = self._extraction_scope(description)
            seen: set = set(existing)
            merged = list(existing)
            extracted_paths: list[str] = []
            for match in self._PATH_REGEX.finditer(scope):
                path = match.group(1).strip()
                if (
                    not path
                    or "://" in path
                    or path.startswith("/")
                    or path == sentinel
                    or path in seen
                ):
                    continue
                # ``/Users/x/y.py`` matches from ``Users`` onward (no word
                # boundary before ``/``), so the leading-slash guard above
                # misses it. A match preceded by ``/`` is the tail of an
                # absolute path, not a repo-relative one.
                if match.start() > 0 and scope[match.start() - 1] == "/":
                    continue
                seen.add(path)
                extracted_paths.append(path)
            # Pass 2b (2026-09-15): extensionless module paths → ``.py``,
            # but only when the parent directory already exists in the
            # repo at generation time. A speculative path whose parent
            # does not exist yet would fail validator step-3 at dispatch
            # time (steps 3/4 are not auto-fixable — an abort, not a
            # heal), so for not-yet-created packages the safe fallback
            # is to keep the sentinel and let the dispatcher's fill loop
            # determine the real files.
            if repo_root is not None:
                for match in self._MODULE_PATH_REGEX.finditer(scope):
                    mod = match.group(1).strip()
                    if (
                        not mod
                        or any(seg.startswith(".") for seg in mod.split("/"))
                        or mod in seen
                    ):
                        continue
                    # A path introduced as a directory ("新建包目录 X",
                    # with or without a trailing slash) is not a module
                    # file — guessing ``X.py`` would fabricate a path.
                    line_start = scope.rfind("\n", 0, match.start()) + 1
                    if "目录" in scope[line_start : match.start()]:
                        continue
                    # 2026-12-28: belt and suspenders for the module
                    # regex. A candidate whose last segment does not end
                    # in an identifier character is a truncated token
                    # (``docs/framework-``), never a module name; the
                    # regex boundary cannot see every continuation (a
                    # CJK character right after the path does not trip
                    # its ASCII-only lookahead). Guessing ``.py`` for it
                    # fabricates a path no scope covers.
                    last_segment = mod.rsplit("/", 1)[-1]
                    if not self._MODULE_SEGMENT_TAIL_RE.search(last_segment):
                        continue
                    # 2026-12-28: the candidate is an existing
                    # DIRECTORY (``docs/framework-map``), not a module
                    # inside it — ``docs/framework-map.py`` would be a
                    # sibling file that exists nowhere, and the scope
                    # check would reject it exactly like the truncated
                    # ``docs/framework-.py`` did.
                    if (repo_root / mod).is_dir():
                        continue
                    py_path = f"{mod}.py"
                    if py_path in seen:
                        continue
                    if not (repo_root / py_path).parent.is_dir():
                        continue
                    seen.add(py_path)
                    extracted_paths.append(py_path)
            # Pass 2c (2026-12-21): drop the dot-less twin of a dotted
            # path.
            #
            # ``.github/workflows/ci.yml`` and ``github/workflows/ci.yml``
            # name the same file; the second spelling is the corrupted
            # form the scanner used to produce for the first one (the
            # ``\b`` left boundary could not sit on a dot). When one
            # description carries both spellings, the dotted one is the
            # path that exists on disk and the dot-less one is a path no
            # scope covers — the scope check would reject it and the
            # round would die on ``scope_violation``.
            #
            # Only *extracted* paths are dropped. An entry the model
            # wrote into ``files_to_modify`` itself is its own
            # declaration and is never rewritten here (same rule as the
            # cap below).
            dotted_twins = {
                path[1:] for path in extracted_paths if path.startswith(".")
            }
            if dotted_twins:
                extracted_paths = [
                    path
                    for path in extracted_paths
                    if path.startswith(".") or path not in dotted_twins
                ]
            # Cap ONLY the extracted paths (defensive — LLM may have
            # written 50 paths in description). Already-explicit
            # ``files_to_modify`` entries are NEVER truncated by this
            # helper; ``_enforce_files_to_modify_limit`` downstream
            # splits tasks with >5 explicit files into children.
            if len(extracted_paths) > 5:
                extracted_paths = extracted_paths[:5]
            merged.extend(extracted_paths)
            task["files_to_modify"] = merged

        # Pass 3 (2026-09-15): backfill a missing test_command.
        #
        # A task can ship with no test command at all, which silently
        # disables the command-line half of the dual-signal completion
        # rule. The generator's prompt requires the field, but nothing
        # enforced it: ``SubTask.test_command`` defaults to "" (so
        # validator step-1's ``is None`` check can never fire) and
        # validator step-4 no-ops on empty input. When the task's
        # TDD 规格 / 修改位置 sections name the test files, synthesising
        # ``pytest <files> -v`` is a pure mechanical step — the mirror
        # of pass 2 above. Runs BEFORE the verification_only tagging
        # loop below so the tag sees the backfilled command.
        for task in tasks:
            if not isinstance(task, dict):
                continue
            if (task.get("test_command") or "").strip():
                continue
            if task.get("test_commands"):
                continue
            test_files = self._extract_test_files_from_description(
                task.get("description") or ""
            )
            if test_files:
                task["test_command"] = (
                    "backend/.venv/bin/python3 -m pytest "
                    + " ".join(test_files)
                    + " -v"
                )

        # Pass 4 (2026-09-16): detect structurally-unpassable test
        # commands. Detection moved to pass 5 below, which also acts on
        # the result; the history of why this check exists is kept
        # there. See ``test_command_quality`` for what is and is not
        # flagged.

        # 2026-09-15 audit: when a task's ``files_to_modify`` is purely
        # the sentinel (no concrete paths were extracted from the
        # description) and the task carries a non-empty test command,
        # the subagent is expected to validate runtime behaviour without
        # checking in any file diff. Tag the task ``verification_only``
        # so the empty-output gate (agent.py) does not block the
        # completion path. Perf-benchmark / smoke / harness tasks
        # generated by prior LLM rounds (e.g. an earlier plan
        # task #26 ``test_micro_bench.py``) used to fail with
        # ``task_empty_output_blocked`` because the sentinel-only
        # declaration triggered the gate despite a passing test run.
        for task in tasks:
            if not isinstance(task, dict):
                continue
            files = task.get("files_to_modify") or []
            if files == [sentinel]:
                test_cmds = task.get("test_commands") or []
                test_cmd = task.get("test_command") or ""
                if test_cmds or test_cmd:
                    if not task.get("verification_only"):
                        task["verification_only"] = True

        # Pass 5 (2026-09-20): clear — not merely warn about — the
        # commands the detector flags.
        #
        # Why the check exists (2026-09-16): a generated task can ship
        # with
        #
        #   cd … && grep -n 'TODO' … && ls -la … 2>/dev/null \
        #     && ls -la …/*.so 2>/dev/null && source … && python3 -c "…"
        #
        # ``ls``/``grep`` return non-zero when they find nothing —
        # ``2>/dev/null`` hides the message, not the status — and ``&&``
        # short-circuits, so the command could never exit 0 no matter how
        # good the code was. The gate then scored the subagent's
        # ``TEST_RESULT: PASSED`` as a lie and the task burned two retry
        # cycles plus a refiner pass before anyone looked at the command.
        #
        # Why clear rather than warn (2026-09-20): the warning-only
        # stance was argued from "blocking here would strand a plan
        # whose author could have fixed the command". That argument is
        # about *blocking the plan*, and it still holds — generation
        # must produce a task list. It is not an argument for shipping
        # the command. ``repair_generator`` already treats a flagged
        # command as absent, for the reason its own docstring gives: a
        # structurally-unpassable command is worse than none, because it
        # scores every honest ``TEST_RESULT: PASSED`` as a lie, whereas
        # an empty command degrades to the audit second pass — which can
        # actually pass. Same trade here.
        #
        # Deliberately a separate loop, after the ``verification_only``
        # tagging above: that tag keys on the task *having* a command, so
        # clearing first would silently un-tag sentinel-only tasks and
        # let the empty-output gate block them.
        cleared: List[str] = []
        # Interpreter contract (2026-09-21). A command that delegates to a
        # foreign env manager while its project ships its own virtualenv
        # is the test-report-mismatch shape: the runner resolves an
        # interpreter the project does not control, so the subagent and
        # the framework's re-run can disagree. ``_rewrite_cmd`` already
        # rewrites those onto the venv binaries; anything still carrying a
        # runner reached this point by a path that skipped that rewrite,
        # so clear it rather than ship a command that resolves the wrong
        # interpreter. See ``test_command_quality.find_foreign_env_runner``.
        _venv_by_dir: Dict[str, Optional[str]] = {}
        for task in tasks:
            if not isinstance(task, dict):
                continue
            bad = inspect_task(task)
            project_dir = str(task.get("project_dir") or "")
            if project_dir:
                if project_dir not in _venv_by_dir:
                    try:
                        from workspace_utils import detect_venv

                        _venv_by_dir[project_dir] = detect_venv(Path(project_dir))
                    except Exception:
                        _venv_by_dir[project_dir] = None
                bad = bad + find_interpreter_mismatch(task, _venv_by_dir[project_dir])
            if not bad:
                continue
            task_id = str(task.get("id", "<no-id>"))
            offenders = {command for command, _ in bad}
            codes = sorted({issue.code for _, issue in bad})
            cleared.append(f"{task_id}:{','.join(codes)}")
            for command, issue in bad:
                print(
                    f"[TasksGenerator] Clearing a {issue.code} "
                    f"test_command on task {task_id} — {issue.detail}"
                )
                print(f"[TasksGenerator]   was: {command[:200]}")
            # Drop the offenders from both schema forms. A task may
            # carry `test_commands` (list, canonical) and/or
            # `test_command` (string, legacy) and the two are written by
            # different code paths, so clearing only one leaves the other
            # to be run.
            if task.get("test_commands"):
                task["test_commands"] = [
                    c for c in (task.get("test_commands") or [])
                    if str(c or "").strip() not in offenders
                ]
            if str(task.get("test_command") or "").strip() in offenders:
                task["test_command"] = ""
        if cleared:
            print(
                f"[TasksGenerator] {len(cleared)} task(s) had a "
                f"test_command cleared and will self-verify instead: "
                f"{cleared}"
            )
        return tasks

    # ------------------------------------------------------------------
    # 2026-09-15 — repo-root / test-file / package-dependency helpers
    # ------------------------------------------------------------------

    def _find_repo_root(self) -> Optional[Path]:
        """Best-effort repo root for generation-time existence checks.

        ``plan_dir`` is ``<repo>/plans/<plan_id>``; the repo root is the
        first ancestor that looks like one (has ``.git`` or a ``backend/``
        directory). Returns ``None`` when neither candidate qualifies —
        callers then skip the parent-exists guard and keep the sentinel.

        ``getattr``-defensive: unit tests construct the generator via
        ``TasksGenerator.__new__`` without ``__init__``.
        """
        plan_dir = getattr(self, "plan_dir", None)
        if plan_dir is None:
            return None
        for cand in (plan_dir.parent, plan_dir.parent.parent):
            if (cand / ".git").exists() or (cand / "backend").is_dir():
                return cand
        return None

    def _extract_test_files_from_description(self, description: str) -> List[str]:
        """Ordered, deduped, ``.py``-normalised test files from a task
        description (修改位置 / TDD 规格 sections).

        The generator writes test files extensionless
        (``backend/tests/unit/test_foo``); normalise to ``.py``.

        Only real pytest modules qualify: this repo's ``pytest.ini``
        declares ``python_files = test_*.py``, so the last path segment
        must start with ``test_`` (or be ``conftest``). That keeps
        fixture directories (``backend/tests/fixtures/failure_miner/``)
        and helper modules (``backend/tests/e2e/failure_miner_helpers``)
        out of the synthesized command — pytest would collect nothing
        from them and the task's command-line signal would be useless.
        """
        files: List[str] = []
        seen: set = set()
        scope = self._extraction_scope(description)
        for match in self._TEST_FILE_REGEX.finditer(scope):
            raw = match.group(1).strip().strip("`'\"")
            if not raw or raw in seen:
                continue
            last = raw.rsplit("/", 1)[-1]
            if not last.startswith("test_") and last not in ("conftest",):
                continue
            # Directory mentions (``…/tests/fixtures/x/`` 目录) are not files.
            line_start = scope.rfind("\n", 0, match.start()) + 1
            if "目录" in scope[line_start : match.start()]:
                continue
            path = raw if "." in last else f"{raw}.py"
            if path in seen:
                continue
            seen.add(path)
            files.append(path)
        return files[:5]

    def _infer_package_dependencies(self, tasks: list) -> list:
        """Wire the semantic dependency "modules inside a package depend
        on the task that creates the package" (2026-09-15).

        Motivation: dependency inference is prose-driven (LLM field →
        前置条件 extraction → id fallback), so a dependency the prose
        never states is lost. Task descriptions routinely say
        前置条件：无 for tasks that create modules inside a package
        another task creates (包骨架 first, then normalizer.py,
        taxonomy.py, …). Under the sequential executor this is masked
        (ids run in order); under parallel dispatch or re-planning such
        tasks can run before the package exists.

        Rule: a task that *creates a package* — its description matches
        新建包[目录] <dir>, or its ``files_to_modify`` contains
        ``<pkg>/__init__.py`` — is the provider of <dir>; every other
        task whose ``files_to_modify`` contains a file under ``<dir>/``
        gets the provider appended to its ``depends_on`` (cycle-guarded).
        """
        if not tasks:
            return tasks
        by_id = {
            str(t.get("id")): t
            for t in tasks
            if isinstance(t, dict) and t.get("id")
        }
        # (dir, provider task id), deduped.
        providers: List[Tuple[str, str]] = []
        seen_prov: set = set()
        for t in tasks:
            if not isinstance(t, dict):
                continue
            tid = str(t.get("id"))
            desc = t.get("description") or ""
            dirs: List[str] = []
            for m in self._PKG_DIR_REGEX.finditer(desc):
                d = m.group(1).strip().strip("`'\"").strip("/").strip()
                if d:
                    dirs.append(d)
            for f in t.get("files_to_modify") or []:
                if isinstance(f, str) and f.endswith("/__init__.py"):
                    dirs.append(f[: -len("/__init__.py")])
            for d in dirs:
                if (d, tid) not in seen_prov:
                    seen_prov.add((d, tid))
                    providers.append((d, tid))
        if not providers:
            return tasks
        for t in tasks:
            if not isinstance(t, dict):
                continue
            tid = str(t.get("id"))
            files = [
                f for f in (t.get("files_to_modify") or [])
                if isinstance(f, str)
            ]
            # Consumers are matched on declared files AND on module paths
            # mentioned in the 修改位置 section: the pass-2b parent guard
            # keeps not-yet-created package files OUT of
            # ``files_to_modify``, but the dependency "my module lives
            # inside that package" is real regardless of whether the
            # directory exists yet.
            desc = self._extraction_scope(t.get("description") or "")
            for m in self._MODULE_PATH_REGEX.finditer(desc):
                mod = m.group(1).strip()
                if not mod or any(
                    seg.startswith(".") for seg in mod.split("/")
                ):
                    continue
                py_path = f"{mod}.py"
                if py_path not in files:
                    files.append(py_path)
            if not files:
                continue
            deps = t.setdefault("depends_on", [])
            for d, pid in providers:
                if pid == tid or pid in deps:
                    continue
                if not any(f.startswith(d + "/") for f in files):
                    continue
                if self._depends_on_would_cycle(by_id, tid, pid):
                    continue
                deps.append(pid)
        return tasks

    @staticmethod
    def _depends_on_would_cycle(
        by_id: Dict[str, dict], child_id: str, new_dep_id: str
    ) -> bool:
        """True when making ``child_id`` depend on ``new_dep_id`` closes a
        cycle (``new_dep_id`` already transitively depends on
        ``child_id``)."""
        stack = [new_dep_id]
        visited: set = set()
        while stack:
            cur = stack.pop()
            if cur == child_id:
                return True
            if cur in visited:
                continue
            visited.add(cur)
            deps = (by_id.get(cur) or {}).get("depends_on") or []
            stack.extend(d for d in deps if isinstance(d, str))
        return False


    def _enforce_files_to_modify_limit(
        self, tasks: list, max_per_task: int = 5
    ) -> list:
        """Split any task with > ``max_per_task`` files into child tasks.

        Audit 2026-07-18: an LLM emitted a single task with 30 files
        in ``files_to_modify``; a test failure on that one task rolled
        back all 30 file changes together, and the recovery was
        painful because the diff had to be manually partitioned. To
        guarantee each task is small enough to fail/retry
        independently, this method post-processes the LLM output:

          - A task whose ``files_to_modify`` has ≤ ``max_per_task``
            entries is passed through unchanged.
          - A task whose ``files_to_modify`` has > ``max_per_task``
            entries is split into ⌈N/max⌉ children, each carrying a
            chunk of files. Children are appended in place of the
            parent; their position in the returned list is the same
            as the parent's position so downstream consumers (agent
            layer-builder, verification DAG) don't see ordering
            shifts.

        Id convention: a parent with id ``"2-3"`` produces children
        ``"2-3-1"`` and ``"2-3-2"``. A parent with id ``"5"`` produces
        ``"5-1"`` and ``"5-2"``. This matches the existing hierarchical
        id scheme used throughout the executor (see
        ``_postprocess_infer_from_id``) so the layer builder keeps
        working without changes.

        Field inheritance: every child task inherits ALL other fields
        from the parent (``title``, ``description``, ``test_command``,
        ``depends_on``, ``project_dir``, etc.). The child's title is
        rewritten to ``"<parent title> [part N/M]"`` so the operator
        can see the split at a glance. The child's ``depends_on`` is
        a copy of the parent's — children of the same parent are
        siblings and run in parallel, so they do NOT depend on each
        other.

        Boundary cases:

          - ``tasks`` is empty or ``None`` → returns ``[]`` or the
            input as-is.
          - Task has no ``files_to_modify`` key or its value is
            ``None`` → treated as ``[]``, task passes through.
          - Task's ``files_to_modify`` is not a list (e.g. a single
            string) → passed through unchanged; the field validation
            layer (``agent._load_tasks``) is responsible for raising
            a structured error in that case.
          - Task's ``files_to_modify`` has ≤ ``max_per_task`` entries
            → passed through unchanged (the common case).
          - ``max_per_task <= 0`` → treated as 1 (defensive: never
            produce an empty-child degenerate case).
        """
        if not tasks:
            return list(tasks) if tasks is not None else []
        if max_per_task <= 0:
            max_per_task = 1

        result: list = []
        for task in tasks:
            files = task.get("files_to_modify")
            # No field, None, non-list, or within budget: pass through.
            if not isinstance(files, list) or len(files) <= max_per_task:
                result.append(task)
                continue

            # Split into chunks of max_per_task. The parent task is
            # replaced by ⌈len(files) / max_per_task⌉ children.
            parent_id = str(task.get("id", ""))
            parent_title = str(task.get("title", ""))
            num_children = (len(files) + max_per_task - 1) // max_per_task
            for chunk_idx in range(num_children):
                start = chunk_idx * max_per_task
                end = start + max_per_task
                chunk = files[start:end]
                # ``copy()`` so each child is independent; a later
                # refactor that mutates a child must not bleed into
                # the parent or the next sibling.
                child = task.copy()
                child["id"] = f"{parent_id}-{chunk_idx + 1}"
                child["title"] = f"{parent_title} [part {chunk_idx + 1}/{num_children}]"
                child["files_to_modify"] = list(chunk)
                result.append(child)
        return result

    def _declared_workspaces(self) -> List[Tuple[str, str]]:
        """``[(key, path), ...]`` declared by the plan, in priority order.

        Reads PRD constraints first, then interview constraints. An empty
        list means the plan declared **no** workspace — which is a real,
        actionable answer (see :meth:`validate_workspace`), not a lookup
        that failed.
        """
        return declared_workspaces_for_plan(self.plan_dir)

    def _load_workspace_context(self) -> Optional[str]:
        """Load workspace configuration from PRD or interview.json.

        Returns a prompt block naming every declared workspace, or
        ``None`` when the plan declared none. ``None`` is deliberate: the
        caller must NOT synthesise a workspace for a plan that has not
        named one (see :meth:`validate_workspace`).

        Constraints we look for (in priority order):
          * ``target_project_dir`` — explicit user target (smoke-test / new-project)
          * ``primary_project_dir`` — main development workspace
          * any other ``*_project_dir`` field, including keys older plans
            used before ``target_project_dir`` was introduced
        """
        pairs = self._declared_workspaces()
        if not pairs:
            return None
        lines = [_workspace_line(key, value) for key, value in pairs]
        return (
            "本项目涉及以下工作区，任务必须明确归属其中一个：\n"
            + "\n".join(lines)
        )

    def _declared_workspace_dirs(self) -> List[str]:
        """Resolved paths of every workspace the plan declared, priority order.

        Duplicates collapse; unparseable values are skipped. Empty list ⇒
        the plan declared nothing.
        """
        out: List[str] = []
        for _key, value in self._declared_workspaces():
            value = value.strip() if isinstance(value, str) else ""
            if not value:
                continue
            try:
                resolved = str(Path(value).expanduser().resolve())
            except (OSError, RuntimeError, ValueError):
                continue
            if resolved not in out:
                out.append(resolved)
        return out

    def validate_workspace(
        self,
        tasks_data: dict,
        search_dirs: list = None,
        formal_repo_dir: Optional[Path] = None,
    ) -> dict:
        """Bind every task to a workspace the PLAN declared — never a guess.

        Contract
        ------------------------------------
        Where work happens is the plan's call, not the framework's:

          1. **The plan declared workspace(s)** — ``target_project_dir`` /
             ``primary_project_dir`` / any other ``*_project_dir`` in the
             PRD's or interview's ``constraints``.
             That declaration is the ONLY authority:
               * one declared workspace → every task is placed in it;
               * several → each task must sit inside one of them (the
                 generation prompt lists exactly those, so the LLM's own
                 choice IS the routing decision — it is only verified);
                 a task that cannot be placed fails generation rather than
                 silently landing somewhere else.
          2. **The plan declared nothing** → do not guess. No filesystem
             scan, no candidate router, no ``-dev`` sibling heuristic.
             Tasks keep whatever ``project_dir`` they carry (usually none)
             and ``POST /api/execution/{id}/start`` supplies the working
             directory for the run.

        Why (2026-09-22): this project is meant to be published and used
        by other people, so a rule must not depend on this machine. A rule
        that reads the local filesystem —
        ``~/work``, ``-dev`` siblings — is meaningful on exactly
        one machine; for everyone else the "adaptive" behaviour is an
        inexplicable one.

        History this replaces: the method used to scan the user's home for
        marker files (``Cargo.toml`` / ``setup.py`` / ...) and hand the hits
        to an LLM router, then run a ``map_to_dev_repo`` pass that rewrote
        any path with a ``-dev`` / ``-exec`` / ``-workspace`` sibling. On
        a production plan that machinery put all 14
        tasks on the production checkout ``the production checkout``
        — the plan declared nothing, so the router picked from whatever
        happened to be on disk. Guessing is the bug, not the fix.

        The one thing the framework still refuses is targeting
        ``formal_repo_dir`` — the checkout running the backend server. That is a
        property of the framework itself, not of the user's layout, so it
        holds on every machine, and it is expressed as an EXCLUSION (never
        a redirect to some sibling directory).

        Args:
            tasks_data: tasks dict as produced by generate(), shape
                {"requirement": str, "tasks": [list of task dicts]}.
            search_dirs: accepted for backwards compatibility; unused. The
                candidate set is the plan's declaration, not a filesystem
                scan.
            formal_repo_dir: the checkout running the orchestration
                server. Never a valid target.

        Returns:
            Updated tasks_data (same dict, mutated in place and returned).

        Raises:
            TasksGenerationError: when workspaces were declared and at
                least one task cannot be placed inside any of them.
        """
        tasks = tasks_data.get("tasks", [])
        if not isinstance(tasks, list):
            return tasks_data

        declared = self._declared_workspace_dirs()
        if not declared:
            self._drop_formal_repo_targets(tasks, formal_repo_dir)
            return tasks_data

        primary = declared[0]
        if len(declared) == 1:
            for task in tasks:
                if not isinstance(task, dict):
                    continue
                old_dir = (task.get("project_dir") or "").strip()
                # A task already inside the declared tree keeps its sub-path
                # (``declared/native_ext`` is a real place inside the
                # declared repo); everything else is placed at the root.
                if not old_dir or not _is_path_within(Path(old_dir), Path(primary)):
                    task["project_dir"] = primary
                    task["_workspace_validated"] = True
                    task["_workspace_reason"] = (
                        f"declared workspace: {primary}"
                        + (f" (was {old_dir})" if old_dir else "")
                    )
                self._ensure_project_venv(task, task["project_dir"])
            return tasks_data

        # Several declared workspaces — verify, do not re-route.
        unplaceable: List[Dict[str, Any]] = []
        for task in tasks:
            if not isinstance(task, dict):
                continue
            old_dir = (task.get("project_dir") or "").strip()
            if not old_dir:
                task["project_dir"] = primary
                task["_workspace_validated"] = True
                task["_workspace_reason"] = (
                    "no project_dir emitted; defaulted to the primary "
                    f"declared workspace: {primary}"
                )
            elif not any(_is_path_within(Path(old_dir), Path(d)) for d in declared):
                unplaceable.append({"id": task.get("id"), "project_dir": old_dir})
                continue
            else:
                task["_workspace_validated"] = True
            self._ensure_project_venv(task, task["project_dir"])

        if unplaceable:
            raise TasksGenerationError(
                f"{len(unplaceable)} task(s) point outside the declared "
                f"workspaces {declared}",
                error_payload={
                    "failures": unplaceable,
                    "declared_workspaces": declared,
                    "hint": (
                        "Every task must live inside one of the plan's "
                        "declared workspaces. Fix the constraint or the "
                        "task, then re-run "
                        "POST /api/tasks/{plan_id}/generate."
                    ),
                },
            )
        return tasks_data

    def _drop_formal_repo_targets(self, tasks: list, formal_repo_dir) -> None:
        """Clear ``project_dir`` on tasks that point into the backend server checkout.

        With no declared workspace the framework has no opinion about where
        work happens — except that it will not write into the repository
        that is running the server. An empty ``project_dir`` means "whatever
        the run was started with", which is the operator's explicit choice,
        not a framework guess.
        """
        if not formal_repo_dir:
            return
        try:
            formal = Path(formal_repo_dir).resolve()
        except (OSError, RuntimeError, ValueError):
            return
        for task in tasks:
            if not isinstance(task, dict):
                continue
            old_dir = (task.get("project_dir") or "").strip()
            if not old_dir or not _is_path_within(Path(old_dir), formal):
                continue
            task["project_dir"] = ""
            task["_workspace_validated"] = True
            task["_workspace_reason"] = (
                f"refused formal-repo target {old_dir}; falling back to the "
                f"project_dir the run was started with"
            )

    def _ensure_project_venv(self, task: dict, project_dir: str) -> None:
        """Point the task's test commands at ``project_dir``'s own virtualenv.

        This is not a guess about *where* to work — the directory is already
        decided. It is a fact about the directory that was chosen: when it
        ships a virtualenv, a bare ``pytest`` resolves some other
        interpreter, and the subagent and the framework's independent re-run
        then disagree about whether the command passed. Observed live
        2026-09-21 on a production plan: the project ships
        ``venv1/``, six generated tasks said ``uv run pytest``.

        Best-effort: an unreadable or absent directory simply yields no
        annotation rather than failing generation.
        """
        if not project_dir:
            return
        try:
            from workspace_utils import detect_venv

            venv_path = detect_venv(Path(project_dir))
        except Exception:
            return
        if not venv_path:
            return
        for key in ("test_commands", "test_command"):
            value = task.get(key)
            if isinstance(value, list):
                task[key] = [
                    self._rewrite_cmd(c, project_dir, project_dir, venv_path)
                    if isinstance(c, str)
                    else c
                    for c in value
                ]
            elif isinstance(value, str) and value:
                task[key] = self._rewrite_cmd(
                    value, project_dir, project_dir, venv_path
                )
        task["_venv_injected"] = venv_path

    #: Sentinel the LLM emits when it intended a file modification but
    #: never listed the files. ``framework.task_output_validator`` step-3
    #: rejects it by design, so :meth:`harden_for_execution` reports it as
    #: a warning rather than a hard failure (see the method).
    UNRESOLVED_FILES_SENTINEL = "__UNKNOWN_MODIFICATIONS__"

    def harden_for_execution(self, tasks_data: dict) -> Dict[str, Any]:
        """Hard-validate every task against ITS OWN ``project_dir``.

        This is the ONLY place the 4-step ``TaskOutputValidator`` runs
        (2026-09-21). The execution side used to run it too — a "pre-run
        gate" in ``agent._load_tasks`` that aborted the whole run when it
        failed. That gate had three problems: it fired *after* the
        operator had been told the run started; it validated the whole
        snapshot against a single run-level ``project_dir`` while every
        task carries its own; and it therefore rejected perfectly good
        plans (a production plan: five tasks creating the
        first file in a directory that did not exist yet). Everything must be validated at task-generation time: once a plan is
executable, starting it should succeed immediately.

        Steps:

          1. Partition out tasks whose ``files_to_modify`` is the
             unresolved sentinel — they cannot be validated (and cannot
             be resolved without repo inspection, which no longer happens
             at execution time). They are returned as a warning.
          2. Group the rest by their declared ``project_dir`` (falling
             back to the single declared directory when the plan has
             exactly one). A task with no resolvable directory is
             reported, not silently dropped.
          3. Run ``framework.task_output_validator`` per group:
             ``auto_fix`` then ``validate``. Only ``depends_on`` is
             auto-fixable, and it is copied back surgically so the
             caller's dicts keep every field the validator does not
             model (``_workspace_validated``, ``_venv_injected``, ...).
          4. Any group still failing raises
             :class:`TasksGenerationError`, which the endpoint surfaces
             as HTTP 422 — the operator fixes the cause and re-generates.
             A ``tasks.json`` is never written in a state the executor
             would refuse.
          5. The declared-coverage gate: every path a task's own
             ``test_commands`` name that the checkout does not have yet
             is a path that task is expected to produce, so the task's
             ``files_to_modify`` has to cover it — by a file claim, or by
             a directory claim (``dir/``).  A path the command produces
             and the declaration misses is an ``undeclared_write``
             waiting for the attempt to finish, and finding that out
             after the work is done is the expensive way to find it out
             (see :mod:`task_declared_coverage`).  A gap raises
             :class:`TasksGenerationError` with
             ``error_type="declared_coverage_gap"``, which the endpoint
             surfaces as HTTP 422 as well.

        Args:
            tasks_data: The shape returned by :meth:`generate`
                (``{"requirement": ..., "tasks": [...]}``), already
                workspace-validated.

        Returns:
            The same ``tasks_data``, with ``depends_on`` auto-fixes
            applied and, when applicable, a ``harden_warnings`` entry.

        Raises:
            TasksGenerationError: When at least one task cannot be made
                runnable. ``error_payload["failures"]`` carries the
                validator's per-project_dir reasons.
        """
        from framework.task_output_validator import TaskOutputValidator
        from task import SubTask, is_unknown_modifications

        tasks = tasks_data.get("tasks")
        if not isinstance(tasks, list) or not tasks:
            return tasks_data

        declared: list = []
        unresolved: list = []
        for task in tasks:
            if not isinstance(task, dict):
                continue
            if is_unknown_modifications(task.get("files_to_modify") or []):
                unresolved.append(task.get("id"))
            else:
                declared.append(task)

        declared_dirs = {
            str(t["project_dir"]) for t in declared if t.get("project_dir")
        }
        # A plan with exactly one declared workspace may have tasks that
        # did not repeat it; inherit rather than skip them.
        inherited = next(iter(declared_dirs)) if len(declared_dirs) == 1 else None

        groups: Dict[str, list] = {}
        no_dir: list = []
        for task in declared:
            pd = task.get("project_dir") or inherited
            if not pd:
                no_dir.append(task.get("id"))
                continue
            groups.setdefault(str(pd), []).append(task)

        failures: List[Dict[str, Any]] = []
        for project_dir, group in groups.items():
            root = Path(project_dir)
            if not root.is_dir():
                failures.append({
                    "project_dir": project_dir,
                    "task_ids": [t.get("id") for t in group],
                    "reasons": [f"project_dir does not exist: {project_dir}"],
                })
                continue

            validator = TaskOutputValidator(root)
            fixed = validator.auto_fix([SubTask(**t) for t in group])
            report = validator.validate(fixed)
            if report.status != "passed":
                failures.append({
                    "project_dir": project_dir,
                    "task_ids": sorted(set(report.failed_task_ids)),
                    "reasons": list(report.reasons),
                    "failed_steps": list(report.failed_steps),
                })
                continue

            # Surgical copy-back: ``auto_fix`` only rewrites
            # ``depends_on``, and re-serialising the SubTask would drop
            # the bookkeeping keys the caller added.
            for original, subtask in zip(group, fixed):
                fixed_deps = list(subtask.depends_on or [])
                if fixed_deps != list(original.get("depends_on") or []):
                    original["depends_on"] = fixed_deps

        if failures:
            payload = {
                "error": (
                    "Generated tasks are not runnable; fix the cause and "
                    "re-generate. Validation runs at generation time so "
                    "that POST /api/execution/{id}/start always succeeds."
                ),
                "error_type": "tasks_not_runnable",
                "failures": failures,
                "unresolved_files_to_modify": unresolved,
                "tasks_without_project_dir": no_dir,
            }
            raise TasksGenerationError(
                (
                    f"tasks_generator: {len(failures)} project workspace(s) "
                    f"produced tasks the executor would refuse "
                    f"({sum(len(f['task_ids']) for f in failures)} task(s)); "
                    f"see tasks.json's `failures` field"
                ),
                error_payload=payload,
            )

        # -- the declared-coverage gate -------------------------------
        # The validator above asks "does every declared path exist?".
        # This asks the other half: "does the declaration cover what the
        # task's OWN commands produce?"  A command that names a path the
        # checkout does not have yet is asking for that path to be
        # written, and the executor checks every write against the
        # declaration — so a path the command produces and the
        # declaration misses is an ``undeclared_write`` waiting for the
        # attempt to finish (2026-12-30: a task's command re-ran a
        # pipeline that rewrote three rendered PNGs the declaration
        # never mentioned, and the task failed after doing the work).
        #
        # It runs HERE because this is the one gate both doors run, on
        # the list that is about to be written, with each task's own
        # ``project_dir`` resolved — which is what "does this path exist
        # yet" has to be asked against.
        gaps = declared_coverage_gaps(
            declared,
            project_dir_of=lambda task: (
                str(task.get("project_dir") or inherited) or None
            ),
        )
        if gaps:
            raise TasksGenerationError(
                (
                    f"tasks_generator: {len(gaps)} path(s) that the tasks' "
                    f"own test commands expect to produce are not covered "
                    f"by their files_to_modify; see the error payload"
                ),
                error_payload={
                    "error": (
                        "A task's test command names a path the checkout "
                        "does not have yet, so the task is expected to "
                        "produce it — and files_to_modify has to cover it, "
                        "or the executor judges the write undeclared and "
                        "rolls the attempt back."
                    ),
                    "error_type": "declared_coverage_gap",
                    "gaps": [gap.as_dict() for gap in gaps],
                    "hint": (
                        "Add the file to the task's files_to_modify, or "
                        "declare the directory it belongs to with a "
                        "trailing slash ('dir/')."
                    ),
                },
            )

        warnings: Dict[str, Any] = {}
        if unresolved:
            warnings["unresolved_files_to_modify"] = unresolved
        if no_dir:
            warnings["tasks_without_project_dir"] = no_dir
        if warnings:
            tasks_data["harden_warnings"] = warnings

        return tasks_data

    def _extract_user_target_dir(self, _tasks_data=None) -> Optional[str]:
        """The plan's primary declared workspace, resolved, or ``None``.

        Thin wrapper over :meth:`_declared_workspaces` — the highest
        priority declared key wins (``target_project_dir`` >
        ``primary_project_dir`` > any other ``*_project_dir`` >
        bare ``project_dir``).

        Returns ``None`` when the plan declared no workspace at all. We
        deliberately do NOT fall back to a scan of the user's filesystem
        or to the formal repo: for a plan that named nothing, guessing a
        directory is worse than leaving it unset. See
        :meth:`validate_workspace`.
        """
        for _key, value in self._declared_workspaces():
            value = value.strip() if isinstance(value, str) else ""
            if not value:
                continue
            try:
                return str(Path(value).expanduser().resolve())
            except (OSError, RuntimeError, ValueError):
                continue
        return None

    def _extract_user_requirement(self) -> Optional[str]:
        """Best-effort extract of the user's stated requirement from interview.json.

        Smoke v12 surfaced a non-determinism where the LLM sometimes
        hallucinated "no PRD provided" even with 12 KB+ of inlined PRD/arch/test
        content. The fix pins the user-stated requirement (extracted from
        interview.json's ``dimensions`` field) as the leading block of the
        tasks prompt — the LLM cannot misread it as "missing".

        Contract (see tests/unit/test_tasks_generator_user_requirement.py):
          * Missing interview.json            → return None
          * interview.json without dimensions → return None
          * interview.json with dimensions    → return JSON, capped at
            4000 chars + ``…`` ellipsis if longer
          * Malformed interview.json          → return None (graceful degrade)
        """
        interview_path = self.plan_dir / "interview.json"
        if not interview_path.exists():
            return None
        try:
            with open(interview_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        dims = data.get("dimensions")
        if not isinstance(dims, dict) or not dims:
            return None
        try:
            rendered = json.dumps(dims, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            return None
        if len(rendered) > 4000:
            rendered = rendered[:4000] + "…"
        return rendered

    @staticmethod
    def _rewrite_cmd(cmd: str, old_dir: str, new_dir: str, venv_path: str = None) -> str:
        """If old_dir appears anywhere in the command, replace with new_dir.

        If the command targets a Python venv-less project and a venv_path
        is provided, inject `source <venv_path> && ` at the front so pytest
        / flask / etc. resolve without manual activation.

        A foreign env runner (``uv run`` / ``poetry run`` / …) is
        rewritten onto the project venv's own binaries *before* the
        injection check — see :meth:`_normalize_python_runner` for why
        leaving it in place is a defect rather than a convenience.

        Handles `cd /old && ...` and `/old/...` style references.
        """
        if not cmd:
            return cmd
        if old_dir and old_dir != new_dir and old_dir in cmd:
            cmd = cmd.replace(old_dir, new_dir)
        if venv_path:
            cmd = TasksGenerator._normalize_python_runner(cmd, venv_path)
        if (
            venv_path
            and not TasksGenerator._already_uses_venv(cmd, venv_path)
            and TasksGenerator._needs_venv(cmd, project_has_venv=True)
        ):
            cmd = f"source {venv_path} && {cmd}"
        return cmd

    @staticmethod
    def _already_uses_venv(cmd: str, venv_path: str) -> bool:
        """True when ``cmd`` already names a binary inside ``venv_path``'s bin/.

        Such a command resolves the project interpreter by absolute path,
        so prefixing ``source <venv>/bin/activate`` adds nothing but
        noise — and noise in a command is what makes the next reader
        misjudge which interpreter actually runs.
        """
        try:
            bin_dir = str(Path(venv_path).parent)
        except Exception:  # pragma: no cover - venv_path is a str in practice
            return False
        return bool(bin_dir) and bin_dir in cmd

    #: Env managers that run a command inside an environment *they* own.
    #: Mirrors ``test_command_quality.FOREIGN_ENV_RUNNERS``; kept local so
    #: this module does not import the validator at import time.
    _FOREIGN_ENV_RUNNERS = (
        "uv run", "poetry run", "pipenv run", "pdm run",
        "hatch run", "rye run", "conda run",
    )

    @staticmethod
    def _normalize_python_runner(cmd: str, venv_path: Optional[str]) -> str:
        """Rewrite ``<foreign runner> run <tool> …`` to ``<venv>/bin/<tool> …``.

        Only applied when the project ships its own virtualenv. Left
        alone, the runner resolves an interpreter *it* owns rather than
        the project's, so the subagent and the framework's independent
        re-run can disagree about whether the command passes — a
        test-report mismatch whose root cause is one command's phrasing.

        Returns ``cmd`` unchanged when there is no project venv (a repo
        that owns none may legitimately use ``uv``), when no runner
        prefix is present, or when the token after the runner is a flag
        (``uv run --python 3.11 pytest``) — that shape is left to the
        validator to flag rather than guessed at here.
        """
        if not cmd or not venv_path:
            return cmd
        stripped = cmd.lstrip()
        lead = cmd[: len(cmd) - len(stripped)]
        for runner in TasksGenerator._FOREIGN_ENV_RUNNERS:
            if not stripped.startswith(runner + " "):
                continue
            parts = stripped[len(runner) + 1:].split(None, 1)
            if not parts or parts[0].startswith("-"):
                return cmd
            tool, tail = parts[0], (parts[1] if len(parts) > 1 else "")
            resolved = str(Path(venv_path).parent / tool)
            return f"{lead}{resolved} {tail}".rstrip()
        return cmd

    @staticmethod
    def _needs_venv(cmd: str, project_has_venv: bool = False) -> bool:
        """Heuristic: does this command need Python venv activation?

        Returns True if the command runs pytest / python / pip / flask /
        django-admin / sphinx / etc. AND does NOT already have a `source`
        or `conda activate` prefix (which would already handle env
        activation).

        ``project_has_venv`` — when the project ships its own virtualenv,
        a foreign env manager (``uv run`` / ``poetry run`` / …) is NOT a
        valid "env already handled" marker: it swaps in an interpreter
        the project does not control. Those prefixes therefore keep the
        venv requirement set instead of clearing it.

        Defaults to ``False`` so callers with no project context keep the
        pre-existing generic behaviour.
        """
        if not cmd:
            return False
        stripped = cmd.lstrip()
        # Foreign env managers only count as "already activated" when the
        # project has no venv of its own. With one, they are the defect.
        if any(stripped.startswith(p) for p in TasksGenerator._FOREIGN_ENV_RUNNERS):
            return bool(project_has_venv)
        # Already-activated patterns → skip
        skip_prefixes = ("source ", "conda activate", "venv ")
        if any(stripped.startswith(p) for p in skip_prefixes):
            return False
        # Python tooling that lives in venv
        py_tools = ("pytest", "python ", "python3", "py.test", "pip ",
                    "flask ", "django-admin", "sphinx-", "sphinx ", "tox ",
                    "mypy ", "black ", "ruff ", "isort ", "coverage ")
        return any(t in cmd for t in py_tools)

    @staticmethod
    def _rewrite_python_cmd_with_venv(cmd: str, venv_path: Optional[str]) -> str:
        """Public hook: normalize a foreign runner, then add venv prefix."""
        if venv_path:
            cmd = TasksGenerator._normalize_python_runner(cmd, venv_path)
        if (
            venv_path
            and not TasksGenerator._already_uses_venv(cmd, venv_path)
            and TasksGenerator._needs_venv(cmd, project_has_venv=True)
        ):
            return f"source {venv_path} && {cmd}"
        return cmd
